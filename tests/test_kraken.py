import asyncio
import json
import time
from datetime import UTC, datetime, timedelta
from email.utils import format_datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from app.kraken import (
    MAX_TELEMETRY_BYTES,
    MAX_TELEMETRY_ROWS,
    TELEMETRY,
    Kraken,
    KrakenError,
    retry_after,
)


async def test_single_flight_refresh_and_epoch_expiry() -> None:
    inputs = []

    def handler(request: httpx.Request) -> httpx.Response:
        inputs.append(json.loads(request.content)["variables"]["input"])
        return httpx.Response(
            200,
            json={
                "data": {
                    "obtainKrakenToken": {
                        "token": f"token-{len(inputs)}",
                        "payload": {"exp": time.time() + 3600},
                        "refreshToken": "refresh",
                        "refreshExpiresIn": int(time.time() + 86400),
                    }
                }
            },
        )

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        results = await asyncio.gather(*(client.token("secret") for _ in range(5)))
        assert results == ["token-1"] * 5
        client.expires = time.time() + 30
        await client.token("secret")
        assert inputs == [{"APIKey": "secret"}, {"refreshToken": "refresh"}]
        assert client.refresh_expires > time.time()
    finally:
        await client.close()


async def test_telemetry_accepts_large_bounded_recovery_responses() -> None:
    client = Kraken()
    mock = AsyncMock(return_value={"smartMeterTelemetry": [{"demand": 4000}] * 1001})
    client.authenticated = mock  # type: ignore[method-assign]
    try:
        assert len(await client.telemetry("key", "device", "start", "end")) == 1001
        client.next_telemetry = 0
        mock.return_value = {"smartMeterTelemetry": [{}] * (MAX_TELEMETRY_ROWS + 1)}
        with pytest.raises(KrakenError, match="upstream_response_too_large"):
            await client.telemetry("key", "device", "start", "end")
    finally:
        await client.close()


async def test_large_telemetry_responses_remain_byte_bounded() -> None:
    payload = b'{"data":{"smartMeterTelemetry":[]}, "padding":"' + b"x" * 1_100_000 + b'"}'
    client = Kraken(
        httpx.AsyncClient(
            transport=httpx.MockTransport(lambda _: httpx.Response(200, content=payload))
        )
    )
    try:
        assert await client.execute(TELEMETRY, {}) == {"smartMeterTelemetry": []}
        payload = b"x" * (MAX_TELEMETRY_BYTES + 1)
        with pytest.raises(KrakenError, match="upstream_response_too_large"):
            await client.execute(TELEMETRY, {})
    finally:
        await client.close()


async def test_graphql_throttle_and_cooldown() -> None:
    count = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal count
        count += 1
        return httpx.Response(
            200,
            json={
                "errors": [
                    {
                        "extensions": {"errorCode": "KT-GB-4042"},
                    }
                ],
                "data": {"smartMeterTelemetry": []},
            },
        )

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        for _ in range(2):
            with pytest.raises(KrakenError) as exc:
                await client.execute("query{}", {})
            assert exc.value.retryable and exc.value.delay > 0
        assert count == 1
    finally:
        await client.close()


@pytest.mark.parametrize("graphql", [False, True])
async def test_throttle_slows_shared_telemetry_and_gradually_recovers(
    monkeypatch: pytest.MonkeyPatch, graphql: bool
) -> None:
    clock = [1000.0]
    monkeypatch.setattr("app.kraken.time", SimpleNamespace(monotonic=lambda: clock[0]))
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls <= 2:
            if graphql:
                return httpx.Response(
                    200,
                    headers={"Retry-After": "900"},
                    json={"errors": [{"extensions": {"errorCode": "KT-GB-4042"}}]},
                )
            return httpx.Response(429, headers={"Retry-After": "900"})
        return httpx.Response(200, json={"data": {"smartMeterTelemetry": []}})

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    client.token = AsyncMock(return_value="token")  # type: ignore[method-assign]
    try:
        with pytest.raises(KrakenError) as first:
            await client.telemetry("key", "device", "start", "end", 300)
        assert first.value.delay == 900
        assert client.effective_interval(300) == 600
        with pytest.raises(KrakenError):
            await client.telemetry("key", "device", "start", "end", 300)
        assert calls == 1
        clock[0] += 900
        with pytest.raises(KrakenError):
            await client.telemetry("key", "device", "start", "end", 300)
        assert client.effective_interval(300) == 1200
        clock[0] += 1200
        for _ in range(12):
            await client.telemetry("key", "device", "start", "end", 300)
            clock[0] = client.next_telemetry
        assert client.effective_interval(300) == 600
        for _ in range(12):
            await client.telemetry("key", "device", "start", "end", 300)
            clock[0] = client.next_telemetry
        assert client.effective_interval(300) == 300
        assert calls == 26
    finally:
        await client.close()


async def test_telemetry_service_availability_error_is_retryable() -> None:
    client = Kraken(
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(
                    200,
                    headers={"Retry-After": "900"},
                    json={
                        "errors": [
                            {
                                "extensions": {
                                    "errorType": "SERVICE_AVAILABILITY",
                                    "errorCode": "KT-GB-4039",
                                }
                            }
                        ]
                    },
                )
            )
        )
    )
    try:
        with pytest.raises(KrakenError) as exc:
            await client.execute(TELEMETRY, {})
        assert exc.value.code == "graphql_KT-GB-4039"
        assert exc.value.retryable and exc.value.delay == 900
    finally:
        await client.close()


@pytest.mark.parametrize("graphql", [False, True])
async def test_one_authentication_retry(graphql: bool) -> None:
    tokens, queries = 0, 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tokens, queries
        body = json.loads(request.content)
        if "ObtainToken" in body["query"]:
            tokens += 1
            return httpx.Response(
                200,
                json={
                    "data": {
                        "obtainKrakenToken": {
                            "token": str(tokens),
                            "payload": {"exp": time.time() + 3600},
                        }
                    }
                },
            )
        queries += 1
        if graphql:
            return httpx.Response(
                200,
                json={"errors": [{"extensions": {"errorCode": "KT-CT-1143"}}]},
            )
        return httpx.Response(401)

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        with pytest.raises(KrakenError) as exc:
            await client.authenticated("secret", "query Test{}", {})
        assert exc.value.code == "token_rejected" and exc.value.auth
        assert (tokens, queries) == (2, 2)
    finally:
        await client.close()


async def test_graphql_invalid_credential_renews_token_and_recovers_telemetry() -> None:
    tokens = 0
    credentials: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tokens
        body = json.loads(request.content)
        if "ObtainToken" in body["query"]:
            tokens += 1
            return httpx.Response(
                200,
                json={
                    "data": {
                        "obtainKrakenToken": {
                            "token": f"token-{tokens}",
                            "payload": {"exp": time.time() + 3600},
                        }
                    }
                },
            )
        credentials.append(request.headers["Authorization"])
        if len(credentials) == 1:
            return httpx.Response(
                200,
                json={
                    "errors": [
                        {
                            "extensions": {
                                "errorType": "AUTHORIZATION",
                                "errorCode": "KT-CT-1143",
                            }
                        }
                    ],
                    "data": {"smartMeterTelemetry": None},
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {
                    "smartMeterTelemetry": [{"readAt": "2026-10-29T22:00:00Z", "demand": 4000}]
                }
            },
        )

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        await client.token("secret")
        rows = await client.telemetry(
            "secret",
            "test-device",
            "2026-10-29T21:59:00Z",
            "2026-10-29T22:01:00Z",
        )
        assert rows == [{"readAt": "2026-10-29T22:00:00Z", "demand": 4000}]
        assert tokens == 2
        assert credentials == ["JWT token-1", "JWT token-2"]
    finally:
        await client.close()


def test_retry_after_numeric_and_http_date() -> None:
    assert retry_after("900000") == 900000
    assert 55 <= retry_after(format_datetime(datetime.now(UTC) + timedelta(seconds=60))) <= 60
    with pytest.raises(KrakenError):
        retry_after("inf")


async def test_short_tokens_are_reused_and_partial_errors_rejected() -> None:
    tokens = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal tokens
        if "ObtainToken" in json.loads(request.content)["query"]:
            tokens += 1
            return httpx.Response(
                200,
                json={
                    "data": {
                        "obtainKrakenToken": {
                            "token": "short",
                            "payload": {"exp": time.time() + 50},
                        }
                    }
                },
            )
        return httpx.Response(
            200,
            json={
                "data": {"smartMeterTelemetry": [{"demand": 4000}]},
                "errors": [{"extensions": {"errorCode": ["malformed"]}}],
            },
        )

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        await client.token("secret")
        await client.token("secret")
        assert tokens == 1
        with pytest.raises(KrakenError, match="graphql_error"):
            await client.authenticated("secret", "query Test{}", {})
    finally:
        await client.close()
