import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from app.battery_collector import BatteryCollector
from app.db.store import Conflict, Store, one
from app.foxess import (
    HISTORY_PATH,
    REALTIME_PATH,
    VARIABLES,
    FoxESS,
    FoxESSError,
    parse_history,
    parse_reading,
)
from app.main import create_app
from app.models import ConfigUpdate, timestamp_us
from app.settings import Settings
from app.storage import DAY_US
from pydantic import SecretStr


def result(at: datetime) -> list[dict[str, object]]:
    return [
        {
            "deviceSN": "H1-TEST",
            "time": at.strftime("%Y-%m-%d %H:%M:%S UTC+0000"),
            "datas": [
                {"variable": "SoC", "value": 55, "unit": "%"},
                {"variable": "batChargePower", "value": 1.25, "unit": "kW"},
                {"variable": "batDischargePower", "value": 0, "unit": "kW"},
                {"variable": "feedinPower", "value": None, "unit": "kW"},
            ],
        }
    ]


async def test_signed_realtime_request_and_normalization() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == REALTIME_PATH
        assert request.headers["token"] == "private-key"
        timestamp = request.headers["timestamp"]
        expected = hashlib.md5(
            rf"{REALTIME_PATH}\r\nprivate-key\r\n{timestamp}".encode(), usedforsecurity=False
        ).hexdigest()
        assert request.headers["signature"] == expected
        assert json.loads(request.content)["sns"] == ["H1-TEST"]
        return httpx.Response(200, json={"errno": 0, "result": result(datetime.now(UTC))})

    client = FoxESS(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        reading = await client.realtime("private-key", "H1-TEST")
        assert reading.soc == 55
        assert reading.charge_w == 1250
        assert reading.discharge_w == 0
        assert reading.export_w is None
        assert reading.import_w is None
    finally:
        await client.close()


async def test_signed_history_joins_partial_series_and_preserves_dst_offsets() -> None:
    start = timestamp_us("2024-10-27T00:00:00Z")
    end = timestamp_us("2024-10-27T02:00:00Z")

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == HISTORY_PATH
        timestamp = request.headers["timestamp"]
        expected = hashlib.md5(
            rf"{HISTORY_PATH}\r\nprivate-key\r\n{timestamp}".encode(), usedforsecurity=False
        ).hexdigest()
        assert request.headers["signature"] == expected
        assert json.loads(request.content) == {
            "sn": "H1-TEST",
            "variables": list(VARIABLES),
            "begin": start // 1000,
            "end": end // 1000,
        }
        return httpx.Response(
            200,
            json={
                "errno": 0,
                "result": [
                    {
                        "deviceSN": "H1-TEST",
                        "datas": [
                            {
                                "variable": "SoC",
                                "unit": "%",
                                "data": [
                                    {"time": "2024-10-27 01:30:00 BST+0100", "value": 44},
                                    {"time": "2024-10-27 01:30:00 GMT+0000", "value": 45},
                                    {"time": "2024-10-27 02:00:00 UTC+0000", "value": 46},
                                ],
                            },
                            {
                                "variable": "batChargePower",
                                "unit": "kW",
                                "data": [{"time": "2024-10-27T00:30:00Z", "value": 1.25}],
                            },
                            {
                                "variable": "feedinPower",
                                "unit": "kW",
                                "data": [{"time": "2024-10-27 01:30:00", "value": 0.3}],
                            },
                        ],
                    }
                ],
            },
        )

    client = FoxESS(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        readings = await client.history("private-key", "H1-TEST", start, end)
        assert [row.at_us for row in readings] == [
            timestamp_us("2024-10-27T00:30:00Z"),
            timestamp_us("2024-10-27T01:30:00Z"),
        ]
        assert (readings[0].soc, readings[0].charge_w, readings[0].export_w) == (44, 1250, None)
        assert (readings[1].soc, readings[1].charge_w, readings[1].export_w) == (45, None, 300)
        with pytest.raises(ValueError, match="24 hours"):
            await client.history("private-key", "H1-TEST", start, start + DAY_US + 1)
        with pytest.raises(ValueError, match="millisecond"):
            await client.history("private-key", "H1-TEST", start + 1, start + DAY_US + 1)
    finally:
        await client.close()


async def test_history_rate_limit_is_shared_with_realtime() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(429, headers={"Retry-After": "120"})
        assert json.loads(request.content)["sns"] == ["H1-OTHER"]
        rows = result(datetime.now(UTC))
        rows[0]["deviceSN"] = "H1-OTHER"
        return httpx.Response(200, json={"errno": 0, "result": rows})

    client = FoxESS(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        start = timestamp_us("2024-10-27T00:00:00Z")
        with pytest.raises(FoxESSError, match="foxess_rate_limited") as limited:
            await client.history("private-key", "H1-TEST", start, start + 3600_000_000)
        assert limited.value.delay >= 120
        with pytest.raises(FoxESSError, match="foxess_rate_limited") as shared:
            await client.realtime("private-key", "H1-TEST")
        assert shared.value.retryable and shared.value.delay > 119
        assert calls == 1
        client.next_request = 0
        assert (await client.realtime("private-key", "H1-OTHER")).soc == 55
        assert calls == 2
    finally:
        await client.close()


def test_history_rejects_mismatched_malformed_and_out_of_range_data() -> None:
    start = timestamp_us("2024-10-27T00:00:00Z")
    end = timestamp_us("2024-10-27T02:00:00Z")
    block = {
        "variable": "SoC",
        "unit": "%",
        "data": [{"time": "2024-10-27T00:30:00Z", "value": 50}],
    }
    with pytest.raises(FoxESSError, match="foxess_device_mismatch"):
        parse_history([{"deviceSN": "OTHER", "datas": [block]}], "H1-TEST", start, end)
    with pytest.raises(FoxESSError, match="foxess_invalid_history"):
        parse_history([{"deviceSN": "H1-TEST", "datas": [block, block]}], "H1-TEST", start, end)
    invalid_unit = {**block, "unit": "kWh"}
    with pytest.raises(FoxESSError, match="foxess_invalid_unit"):
        parse_history([{"deviceSN": "H1-TEST", "datas": [invalid_unit]}], "H1-TEST", start, end)
    outside = {**block, "data": [{"time": "2024-10-26T23:59:59Z", "value": 50}]}
    with pytest.raises(FoxESSError, match="foxess_history_outside_range"):
        parse_history([{"deviceSN": "H1-TEST", "datas": [outside]}], "H1-TEST", start, end)


def test_invalid_measurements_and_unidentified_device_are_rejected() -> None:
    rows = result(datetime.now(UTC))
    with pytest.raises(FoxESSError, match="foxess_device_mismatch"):
        parse_reading(rows, "OTHER")
    rows[0]["datas"] = [{"variable": "SoC", "value": 101, "unit": "%"}]
    with pytest.raises(FoxESSError, match="foxess_invalid_measurement"):
        parse_reading(rows, "H1-TEST")
    rows[0]["datas"] = [{"variable": "batChargePower", "value": 1, "unit": "kWh"}]
    with pytest.raises(FoxESSError, match="foxess_invalid_unit"):
        parse_reading(rows, "H1-TEST")


async def test_collector_rejects_stale_and_revision_changes(tmp_path: Path) -> None:
    payload = result(datetime.now(UTC) - timedelta(minutes=16))
    client = FoxESS(
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"errno": 0, "result": payload})
            )
        )
    )
    store = Store(tmp_path / "test.sqlite3")
    await store.open()
    try:
        await store.save_config(
            ConfigUpdate(
                expected_revision=1,
                foxess_api_key=SecretStr("secret"),
                foxess_serial="H1-TEST",
                foxess_enabled=True,
            )
        )
        config = await store.config()
        collector = BatteryCollector(store, client)
        with pytest.raises(FoxESSError, match="foxess_stale_reading"):
            await collector.collect(config)
        payload[:] = result(datetime.now(UTC))
        await store.save_config(ConfigUpdate(expected_revision=2, foxess_serial="H1-OTHER"))
        with pytest.raises(Conflict):
            await collector.collect(config)
        async with store.read() as conn:
            assert (await one(conn, "SELECT count(*) FROM battery_readings"))[0] == 0
    finally:
        await client.close()
        await store.close()


async def test_collector_upserts_timestamped_samples(tmp_path: Path) -> None:
    payload = result(datetime.now(UTC))
    client = FoxESS(
        httpx.AsyncClient(
            transport=httpx.MockTransport(
                lambda _: httpx.Response(200, json={"errno": 0, "result": payload})
            )
        )
    )
    store = Store(tmp_path / "test.sqlite3")
    await store.open()
    try:
        await store.save_config(
            ConfigUpdate(
                expected_revision=1,
                foxess_api_key=SecretStr("secret"),
                foxess_serial="H1-TEST",
                foxess_enabled=True,
            )
        )
        config = await store.config()
        collector = BatteryCollector(store, client)
        await collector.collect(config)
        payload[0]["datas"] = [
            {"variable": "SoC", "value": None, "unit": "%"},
            {"variable": "batDischargePower", "value": 0.5, "unit": "kW"},
        ]
        await collector.collect(config)
        async with store.read() as conn:
            row = await one(
                conn,
                "SELECT count(*),max(soc_pct),max(charge_w),max(discharge_w) FROM battery_readings",
            )
            assert tuple(row) == (1, 55, 1250, 500)
        assert collector.health["state"] == "running"
    finally:
        await client.close()
        await store.close()


async def test_settings_redact_key_and_require_complete_configuration(tmp_path: Path) -> None:
    app = create_app(
        Settings(
            database=tmp_path / "db.sqlite3",
            auth_required=False,
            secure=False,
            allowed_hosts=("testserver",),
            allowed_origins=("http://testserver",),
            start_workers=False,
        )
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"Origin": "http://testserver"},
        ) as client,
    ):
        auth = (await client.get("/api/auth/session")).json()
        client.headers["X-CSRF-Token"] = auth["csrf_token"]
        response = await client.post(
            "/api/config",
            json={
                "expected_revision": 1,
                "foxess_enabled": True,
                "foxess_serial": "H1-TEST",
            },
        )
        assert response.status_code == 422
        response = await client.post(
            "/api/config",
            json={
                "expected_revision": 1,
                "foxess_enabled": True,
                "foxess_serial": "H1-TEST",
                "foxess_api_key": "private-key",
            },
        )
        assert response.status_code == 200
        assert "private-key" not in response.text
        assert response.json()["has_foxess_api_key"]
        assert (await client.get("/api/battery")).json()["readings"] == []
