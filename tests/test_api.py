import json
import time
from pathlib import Path

import httpx
import pytest
from app.export import ExportReport
from app.kraken import Kraken
from app.main import create_app
from app.models import tariff_source, timestamp_us
from app.settings import Settings
from app.streaming import Hub


async def test_export_history_checks_range_and_meter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def history(self, config, start, end):
        return [{"from": "2026-01-01T00:00:00Z", "to": "2026-01-01T00:30:00Z", "energy_kwh": 0.1}]

    monkeypatch.setattr(ExportReport, "history", history)
    app = create_app(
        Settings(
            database=tmp_path / "export.sqlite3",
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
        device = "AA-BB-CC-DD-EE-FF-00-11"
        response = await client.post(
            "/api/config",
            json={
                "expected_revision": 1,
                "api_key": "test-key",
                "account_number": "A-TEST",
                "active_device_id": device,
            },
        )
        assert response.status_code == 200
        params = {"from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z", "device_id": device}
        response = await client.get("/api/export/history", params=params)
        assert response.status_code == 200
        assert response.json()["slots"][0]["energy_kwh"] == 0.1
        assert (
            await client.get("/api/export/history", params={**params, "device_id": "other"})
        ).status_code == 422
        assert (
            await client.get("/api/export/history", params={**params, "to": "2026-02-02T00:00:00Z"})
        ).status_code == 422
        start = timestamp_us(params["from"])
        source = tariff_source("A-TEST", device)
        async with app.state.store.write() as conn:
            await conn.execute(
                "INSERT INTO battery_savings(singleton,serial,source,start_us,cursor_us,"
                "investment_pence,opening_pence) VALUES(1,?,?,?,?,?,?)",
                ("battery", source, start, start, 10000, 0),
            )
            await conn.execute(
                "INSERT INTO export_tracking(singleton,source,start_us,cursor_us,revisit_us,meter) "
                "VALUES(1,?,?,?,?,?)",
                (source, start, start, start, "export-meter"),
            )
            await conn.executemany(
                "INSERT INTO export_intervals VALUES(?,?,?,?,?)",
                [
                    (source, "export-meter", start, "0", "10"),
                    (source, "export-meter", start + 3_600_000_000, "0.5", "20"),
                ],
            )
        response = await client.get("/api/export/history", params=params)
        assert [row["energy_kwh"] for row in response.json()["slots"]] == [0, 0.5]


async def test_login_config_redaction_csrf_and_bounds(tmp_path: Path) -> None:
    secret = tmp_path / "password"
    secret.write_text("a-long-test-password")
    app = create_app(
        Settings(
            database=tmp_path / "data.sqlite3",
            password_file=secret,
            allowed_hosts=("testserver",),
            allowed_origins=("http://testserver",),
            secure=False,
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
        assert (await client.get("/api/config")).status_code == 401
        response = await client.post(
            "/api/auth/login", json={"username": "admin", "password": "a-long-test-password"}
        )
        assert response.status_code == 200, response.text
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        data = {
            "expected_revision": 1,
            "api_key": "private-key",
            "account_number": "A-TEST",
            "active_device_id": "AA-BB-CC-DD-EE-FF-00-11",
            "polling_enabled": True,
        }
        saved = await client.post("/api/config", json=data)
        assert saved.status_code == 200, saved.text
        assert "private-key" not in saved.text
        assert saved.json()["has_api_key"]
        assert saved.json()["thresholds_w"] == [6000]
        summary = await client.get(
            "/api/analytics/summary",
            params={"from": "2026-01-01T00:00:00Z", "to": "2026-01-02T00:00:00Z"},
        )
        assert summary.status_code == 200
        assert [row["threshold_w"] for row in summary.json()["thresholds"]] == [6000]
        assert (await client.post("/api/config", json=data)).status_code == 409
        client.headers["X-CSRF-Token"] = "wrong"
        assert (await client.post("/api/config", json={"expected_revision": 2})).status_code == 403
        bad = await client.get(
            "/api/analytics/history",
            params={
                "from": "2026-01-01T00:00:00Z",
                "to": "2037-03-01T00:00:00Z",
            },
        )
        assert bad.status_code == 422
        assert (await client.get("/healthz")).status_code == 200
        schema = (await client.get("/api/openapi.json")).json()
        assert "from" in schema["components"]["schemas"]["Summary"]["properties"]
        body = await client.post("/api/config", content=b"x" * 16385)
        assert body.status_code == 413
        assert (
            await client.post("/api/config", json={"api_key": "never-echo-this"})
        ).status_code == 403
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        rejected = await client.post("/api/config", json={"api_key": "never-echo-this"})
        assert rejected.status_code == 422
        assert "never-echo-this" not in rejected.text


def test_hub_coalesces_and_limits() -> None:
    hub = Hub()
    queues = [hub.subscribe() for _ in range(4)]
    import pytest

    with pytest.raises(OverflowError):
        hub.subscribe()
    for i in range(1000):
        hub.publish({"value": i})
    assert all(q.qsize() == 1 and q.get_nowait()[1] == {"value": 999} for q in queues)


async def test_draft_connectivity_is_rate_limited_without_saving(tmp_path: Path) -> None:
    calls = 0

    def upstream(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if "ObtainToken" in json.loads(request.content)["query"]:
            return httpx.Response(
                200,
                json={
                    "data": {
                        "obtainKrakenToken": {
                            "token": "fixture",
                            "payload": {"exp": time.time() + 3600},
                        }
                    }
                },
            )
        return httpx.Response(200, json={"data": {"account": {"electricityAgreements": []}}})

    secret = tmp_path / "password"
    secret.write_text("fixture-password-only")
    app = create_app(
        Settings(
            database=tmp_path / "db.sqlite3",
            password_file=secret,
            allowed_hosts=("testserver",),
            allowed_origins=("http://testserver",),
            secure=False,
            start_workers=False,
        ),
        Kraken(httpx.AsyncClient(transport=httpx.MockTransport(upstream))),
    )
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app),
            base_url="http://testserver",
            headers={"Origin": "http://testserver"},
        ) as client,
    ):
        login = await client.post(
            "/api/auth/login", json={"username": "admin", "password": "fixture-password-only"}
        )
        client.headers["X-CSRF-Token"] = login.json()["csrf_token"]
        draft = {"account_number": "A-FIXTURE", "api_key": "never-saved"}
        first = await client.post("/api/config/test", json=draft)
        assert first.status_code == 200
        assert first.json()["selection_required"]
        assert (await client.post("/api/config/test", json=draft)).status_code == 429
        assert calls == 2
        assert not (await client.get("/api/config")).json()["has_api_key"]
