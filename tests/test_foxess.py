import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from app.battery_collector import BatteryCollector
from app.db.store import Conflict, Store, one
from app.foxess import REALTIME_PATH, FoxESS, FoxESSError, parse_reading
from app.main import create_app
from app.models import ConfigUpdate
from app.settings import Settings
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
        await collector.collect(config)
        async with store.read() as conn:
            row = await one(conn, "SELECT count(*), max(charge_w) FROM battery_readings")
            assert tuple(row) == (1, 1250)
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
