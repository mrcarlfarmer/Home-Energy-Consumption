import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from app.battery_collector import BatteryCollector
from app.battery_recovery import BatteryRecovery
from app.db.store import Store, one
from app.foxess import HISTORY_PATH, REALTIME_PATH, BatteryReading, FoxESS
from app.main import create_app
from app.models import ConfigUpdate, iso, now_us, timestamp_us
from app.settings import Settings
from app.storage import DAY_US
from pydantic import SecretStr

SERIAL = "H1-TEST"


@pytest.fixture
async def battery_store(tmp_path: Path) -> AsyncIterator[Store]:
    store = Store(tmp_path / "battery.sqlite3")
    await store.open()
    await store.save_config(
        ConfigUpdate(
            expected_revision=1,
            foxess_api_key=SecretStr("fixture-key"),
            foxess_serial=SERIAL,
            foxess_enabled=True,
        )
    )
    try:
        yield store
    finally:
        await store.close()


async def wait_for_state(recovery: BatteryRecovery, state: str) -> dict[str, object]:
    async with asyncio.timeout(4):
        while True:
            current = await recovery.state(SERIAL)
            if current is not None and current["status"] == state:
                return current
            await asyncio.sleep(0.01)


async def test_chunks_resume_and_fill_only_missing_live_fields(battery_store: Store) -> None:
    at = now_us() // 1_000_000 * 1_000_000
    start, end = at - 2 * DAY_US, at - 600_000_000
    sample_at = start + 60_000_000
    calls: list[dict[str, object]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path == HISTORY_PATH
        data = json.loads(request.content)
        calls.append(data)
        assert data["end"] - data["begin"] <= DAY_US // 1000
        if len(calls) > 1:
            return httpx.Response(200, json={"errno": 0, "result": []})
        sample = iso(sample_at)
        return httpx.Response(
            200,
            json={
                "errno": 0,
                "result": [
                    {
                        "deviceSN": SERIAL,
                        "datas": [
                            {
                                "variable": "SoC",
                                "unit": "%",
                                "data": [{"time": sample, "value": 50}],
                            },
                            {
                                "variable": "batChargePower",
                                "unit": "kW",
                                "data": [{"time": sample, "value": 1.2}],
                            },
                            {
                                "variable": "feedinPower",
                                "unit": "W",
                                "data": [{"time": sample, "value": 100}],
                            },
                        ],
                    }
                ],
            },
        )

    client = FoxESS(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    try:
        config = await battery_store.config()
        async with battery_store.write() as conn:
            await conn.execute(
                "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?)",
                (SERIAL, sample_at, 91, None, None, 450, None),
            )
        recovery = BatteryRecovery(battery_store, client)
        await recovery.request(start, end, config["revision"])
        state = await recovery.state(SERIAL)
        assert state is not None
        await recovery.process_chunk(config, state)
        status = await recovery.status(SERIAL)
        assert status is not None
        assert status["state"] == "pending"
        assert timestamp_us(status["cursor"]) == start + DAY_US
        assert status["samples_received"] == 1
        async with battery_store.read() as conn:
            row = await one(
                conn,
                "SELECT soc_pct,charge_w,export_w FROM battery_readings WHERE at_us=?",
                (sample_at,),
            )
            assert tuple(row) == (91, 1200, 450)

        await battery_store.close()
        await battery_store.open()
        recovery = BatteryRecovery(battery_store, client)
        state = await recovery.state(SERIAL)
        assert state is not None and state["cursor_us"] == start + DAY_US
        client.next_request = 0
        await recovery.process_chunk(await battery_store.config(), state)
        status = await recovery.status(SERIAL)
        assert status is not None
        assert status["state"] == "complete"
        assert timestamp_us(status["cursor"]) == end
        assert status["samples_received"] == 1 and status["empty_windows"] == 1
        assert calls[0]["end"] == calls[1]["begin"]
    finally:
        await client.close()


async def test_overlapping_requests_and_configuration_changes_fence_writes(
    battery_store: Store,
) -> None:
    at = now_us() // 1_000_000 * 1_000_000
    start, end = at - 3 * 3600_000_000, at - 600_000_000
    client = FoxESS()
    try:
        recovery = BatteryRecovery(battery_store, client)
        config = await battery_store.config()
        await recovery.request(start, end, config["revision"])
        original = await recovery.state(SERIAL)
        assert original is not None
        merged = await recovery.request(start - 3600_000_000, end, config["revision"])
        assert timestamp_us(merged["cursor"]) == start - 3600_000_000
        reading = BatteryReading(start + 60_000_000, 50, 100, None, None, None)
        await recovery.finish_chunk(config, start, start, end, [reading], queried=True)
        async with battery_store.read() as conn:
            assert (await one(conn, "SELECT count(*) FROM battery_readings"))[0] == 0

        await battery_store.save_config(
            ConfigUpdate(expected_revision=config["revision"], foxess_serial="H1-OTHER")
        )
        cursor = timestamp_us(merged["cursor"])
        await recovery.finish_chunk(config, cursor, cursor, end, [reading], queried=True)
        async with battery_store.read() as conn:
            assert (await one(conn, "SELECT count(*) FROM battery_readings"))[0] == 0
        state = await recovery.state(SERIAL)
        assert state is not None and state["cursor_us"] == cursor
        await battery_store.save_config(ConfigUpdate(expected_revision=3, foxess_serial=SERIAL))
        assert (await recovery.state(SERIAL))["cursor_us"] == cursor
    finally:
        await client.close()


async def test_retention_advances_during_history_request_without_resurrecting_data(
    battery_store: Store, monkeypatch: pytest.MonkeyPatch
) -> None:
    at = now_us()
    monkeypatch.setattr("app.battery_recovery.now_us", lambda: at)
    start = at - battery_store.policy.raw_days * DAY_US + 5_000_000
    end = start + 600_000_000
    client = FoxESS()
    try:
        recovery = BatteryRecovery(battery_store, client)
        config = await battery_store.config()
        await recovery.request(start, end, config["revision"])
        monkeypatch.setattr("app.battery_recovery.now_us", lambda: at + 20_000_000)
        old = BatteryReading(start + 1_000_000, 10, None, None, None, None)
        retained = BatteryReading(start + 30_000_000, 20, None, None, None, None)
        await recovery.finish_chunk(config, start, start, end, [old, retained], queried=True)
        async with battery_store.read() as conn:
            async with conn.execute("SELECT at_us FROM battery_readings") as cur:
                assert [row[0] for row in await cur.fetchall()] == [retained.at_us]
        status = await recovery.status(SERIAL)
        assert status is not None and status["state"] == "complete" and status["expired"]
    finally:
        await client.close()


async def test_retry_backoff_survives_restart_and_can_be_requeued(battery_store: Store) -> None:
    calls = 0
    healthy = False

    def handler(_: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if not healthy:
            return httpx.Response(429, headers={"Retry-After": "120"})
        return httpx.Response(200, json={"errno": 0, "result": []})

    client = FoxESS(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    task: asyncio.Task[None] | None = None
    try:
        at = now_us() // 1_000_000 * 1_000_000
        start, end = at - 3600_000_000, at - 600_000_000
        config = await battery_store.config()
        recovery = BatteryRecovery(battery_store, client)
        await recovery.request(start, end, config["revision"])
        task = asyncio.create_task(recovery.run())
        async with asyncio.timeout(4):
            while True:
                state = await recovery.state(SERIAL)
                if state and state["error_code"]:
                    break
                await asyncio.sleep(0.01)
        assert state["status"] == "pending" and state["error_code"] == "foxess_rate_limited"
        assert state["retry_at_us"] > now_us() + 119_000_000
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        task = None
        await battery_store.close()
        await battery_store.open()

        recovery = BatteryRecovery(battery_store, client)
        task = asyncio.create_task(recovery.run())
        await asyncio.sleep(0.1)
        assert calls == 1
        healthy = True
        client.next_request = 0
        await recovery.request(start, end, config["revision"])
        await asyncio.sleep(0.1)
        assert calls == 1
        async with battery_store.write() as conn:
            await conn.execute(
                "UPDATE battery_recovery_state SET retry_at_us=? WHERE serial=?",
                (now_us() - 1, SERIAL),
            )
        client.cooldowns.clear()
        recovery.notify()
        completed = await wait_for_state(recovery, "complete")
        assert completed["empty_windows"] == 1 and calls == 2
    finally:
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
        await client.close()


async def test_history_error_pauses_only_recovery_not_live_collection(battery_store: Store) -> None:
    at = now_us() // 1_000_000 * 1_000_000

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == HISTORY_PATH:
            return httpx.Response(403)
        assert request.url.path == REALTIME_PATH
        return httpx.Response(
            200,
            json={
                "errno": 0,
                "result": [
                    {
                        "deviceSN": SERIAL,
                        "time": datetime.fromtimestamp(at / 1_000_000, UTC).isoformat(),
                        "datas": [{"variable": "SoC", "unit": "%", "value": 60}],
                    }
                ],
            },
        )

    client = FoxESS(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    recovery = BatteryRecovery(battery_store, client)
    config = await battery_store.config()
    await recovery.request(at - 3600_000_000, at - 600_000_000, config["revision"])
    task = asyncio.create_task(recovery.run())
    try:
        paused = await wait_for_state(recovery, "paused")
        assert paused["error_code"] == "foxess_access_denied"
        client.next_request = 0
        collector = BatteryCollector(battery_store, client)
        await collector.collect(config)
        assert collector.health["state"] == "running"
        async with battery_store.read() as conn:
            assert (await one(conn, "SELECT soc_pct FROM battery_readings"))[0] == 60
    finally:
        task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await task
        await client.close()


async def test_api_worker_recovers_history_while_collecting_live(tmp_path: Path) -> None:
    at = now_us() // 1_000_000 * 1_000_000
    historical = at - 2 * 3600_000_000
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.path)
        if request.url.path == REALTIME_PATH:
            result = [
                {
                    "deviceSN": SERIAL,
                    "time": iso(at),
                    "datas": [{"variable": "SoC", "unit": "%", "value": 80}],
                }
            ]
        else:
            assert request.url.path == HISTORY_PATH
            result = [
                {
                    "deviceSN": SERIAL,
                    "datas": [
                        {
                            "variable": "SoC",
                            "unit": "%",
                            "data": [{"time": iso(historical), "value": 25}],
                        },
                        {
                            "variable": "batChargePower",
                            "unit": "kW",
                            "data": [{"time": iso(historical), "value": 1.5}],
                        },
                    ],
                }
            ]
        return httpx.Response(200, json={"errno": 0, "result": result})

    upstream = FoxESS(httpx.AsyncClient(transport=httpx.MockTransport(handler)))
    app = create_app(
        Settings(
            database=tmp_path / "worker.sqlite3",
            auth_required=False,
            secure=False,
            start_workers=True,
            allowed_hosts=("testserver",),
            allowed_origins=("http://testserver",),
        )
    )
    app.state.battery_collector.client = upstream
    app.state.battery_recovery.client = upstream
    try:
        async with (
            app.router.lifespan_context(app),
            httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app),
                base_url="http://testserver",
                headers={"Origin": "http://testserver"},
            ) as client,
        ):
            client.headers["X-CSRF-Token"] = (await client.get("/api/auth/session")).json()[
                "csrf_token"
            ]
            saved = await client.post(
                "/api/config",
                json={
                    "expected_revision": 1,
                    "foxess_enabled": True,
                    "foxess_serial": SERIAL,
                    "foxess_api_key": "fixture-key",
                },
            )
            assert saved.status_code == 200 and not saved.json()["polling_enabled"]
            start, end = at - 3 * 3600_000_000, at - 3600_000_000
            queued = await client.post(
                "/api/battery/recovery",
                json={
                    "expected_revision": 2,
                    "from": iso(start),
                    "to": iso(end),
                },
            )
            assert queued.status_code == 202
            async with asyncio.timeout(10):
                while True:
                    data = (
                        await client.get(
                            "/api/battery",
                            params={
                                "from": iso(start),
                                "to": iso(end),
                            },
                        )
                    ).json()
                    if (
                        data["recovery"]["state"] == "complete"
                        and data["latest"] is not None
                        and data["latest"]["soc_pct"] == 80
                        and data["readings"]
                    ):
                        break
                    await asyncio.sleep(0.05)
            assert [row["soc_pct"] for row in data["readings"]] == [25]
            assert data["readings"][0]["charge_w"] == 1500
            assert data["recovery"]["samples_received"] == 1
            assert HISTORY_PATH in calls and REALTIME_PATH in calls
            assert not app.state.fatal
    finally:
        await upstream.close()


async def test_battery_recovery_api_and_historical_range_are_independent(tmp_path: Path) -> None:
    app = create_app(
        Settings(
            database=tmp_path / "api.sqlite3",
            auth_required=False,
            secure=False,
            start_workers=False,
            allowed_hosts=("testserver",),
            allowed_origins=("http://testserver",),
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
        at = now_us() // 1_000_000 * 1_000_000
        payload = {"expected_revision": 1, "from": iso(at - 2 * DAY_US), "to": iso(at)}
        assert (await client.post("/api/battery/recovery", json=payload)).status_code == 403
        client.headers["X-CSRF-Token"] = (await client.get("/api/auth/session")).json()[
            "csrf_token"
        ]
        assert (await client.post("/api/battery/recovery", json=payload)).status_code == 422
        configured = await client.post(
            "/api/config",
            json={
                "expected_revision": 1,
                "foxess_enabled": True,
                "foxess_serial": SERIAL,
                "foxess_api_key": "fixture-key",
            },
        )
        assert configured.status_code == 200 and not configured.json()["polling_enabled"]
        assert (await client.post("/api/battery/recovery", json=payload)).status_code == 409
        payload["expected_revision"] = 2
        response = await client.post("/api/battery/recovery", json=payload)
        assert response.status_code == 202
        assert response.json()["state"] == "pending"
        assert timestamp_us(response.json()["to"]) <= now_us() - 179_000_000
        assert "fixture-key" not in response.text
        assert (await client.get("/api/battery/recovery")).json()["recovery"]["state"] == "pending"
        too_old = {**payload, "from": iso(at - 32 * DAY_US), "to": iso(at - 31 * DAY_US)}
        assert (await client.post("/api/battery/recovery", json=too_old)).status_code == 422

        store = app.state.store
        async with store.write() as conn:
            await conn.executemany(
                "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?)",
                [
                    (SERIAL, at - 2 * DAY_US, 25, None, None, 100, None),
                    (SERIAL, at - 3600_000_000, 80, 0, None, None, None),
                ],
            )
        params = {"from": iso(at - 3 * DAY_US), "to": iso(at - DAY_US)}
        history = (await client.get("/api/battery", params=params)).json()
        assert [row["soc_pct"] for row in history["readings"]] == [25]
        assert history["latest"]["soc_pct"] == 80
        assert (await client.get("/api/battery")).json()["readings"][0]["soc_pct"] == 80
        assert (
            await client.get("/api/battery", params={"from": params["from"]})
        ).status_code == 422
        assert (
            await client.get(
                "/api/battery",
                params={
                    "from": iso(at - 32 * DAY_US),
                    "to": iso(at),
                },
            )
        ).status_code == 422
        assert (
            await client.get(
                "/api/battery",
                params={
                    "from": "0001-01-01T00:00:00+14:00",
                    "to": "0001-01-02T00:00:00+14:00",
                },
            )
        ).status_code == 422
        assert (
            await client.post(
                "/api/battery/recovery",
                json={
                    **payload,
                    "from": "0001-01-01T00:00:00+14:00",
                    "to": "0001-01-02T00:00:00+14:00",
                },
            )
        ).status_code == 422
        async with store.read() as conn:
            assert (await one(conn, "SELECT count(*) FROM recovery_state"))[0] == 0


async def test_history_range_limit_reports_truncation(tmp_path: Path) -> None:
    app = create_app(
        Settings(
            database=tmp_path / "limit.sqlite3",
            auth_required=False,
            secure=False,
            start_workers=False,
            allowed_hosts=("testserver",),
            allowed_origins=("http://testserver",),
        )
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client,
    ):
        store = app.state.store
        await store.save_config(
            ConfigUpdate(
                expected_revision=1,
                foxess_api_key=SecretStr("fixture-key"),
                foxess_serial=SERIAL,
                foxess_enabled=True,
            )
        )
        at = now_us() // 1_000_000 * 1_000_000
        async with store.write() as conn:
            await conn.executemany(
                "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?)",
                [
                    (SERIAL, at - (5001 - i) * 1_000_000, 50, None, None, None, None)
                    for i in range(5001)
                ],
            )
        data = (await client.get("/api/battery")).json()
        assert data["truncated"] and len(data["readings"]) == 5000
        assert data["readings"][0]["read_at"] == iso(at - 5000 * 1_000_000)
        assert data["latest"]["read_at"] == iso(at - 1_000_000)
