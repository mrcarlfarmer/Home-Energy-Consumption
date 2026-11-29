from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from app.analytics.battery_savings import status
from app.db.store import Store, one
from app.main import create_app
from app.models import ConfigUpdate, TariffRate, tariff_source
from app.settings import Settings
from app.storage import DAY_US
from conftest import DEVICE
from pydantic import SecretStr

SERIAL = "BATTERY-TEST"
STEP = 300_000_000
START = 100 * DAY_US


async def setup_tracker(store: Store, rates: list[TariffRate]) -> None:
    config = await store.config()
    await store.save_config(
        ConfigUpdate(
            expected_revision=config["revision"],
            foxess_serial=SERIAL,
            foxess_api_key=SecretStr("test"),
            foxess_enabled=True,
            tariff_pricing_enabled=True,
        )
    )
    config = await store.config()
    await store.save_tariff_rates(config, START, START + 10 * STEP, rates, {})
    async with store.write() as conn:
        await conn.execute(
            "INSERT INTO battery_savings"
            "(singleton,serial,source,start_us,cursor_us,investment_pence,opening_pence) "
            "VALUES(1,?,?,?,?,?,?)",
            (SERIAL, tariff_source("A-TEST", DEVICE), START, START, 10_000, 1_000),
        )
        await conn.executemany(
            "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?)",
            [
                (SERIAL, START, 30, 1000, 0, None, None),
                (SERIAL, START + STEP, 40, 0, 1000, None, None),
                (SERIAL, START + 2 * STEP, 30, 0, 0, None, None),
            ],
        )


def rate(start: int, end: int, price: str) -> TariffRate:
    return TariffRate(start, end, Decimal(price), "test", "STANDARD")


async def test_tariff_savings_and_archive_preserve_totals(store: Store) -> None:
    await setup_tracker(
        store, [rate(START, START + STEP, "10"), rate(START + STEP, START + 2 * STEP, "30")]
    )
    before = await status(store, START + 2 * STEP)
    assert before["charge_kwh"] == pytest.approx(1 / 12)
    assert before["discharge_kwh"] == pytest.approx(1 / 12)
    assert before["charge_cost_gbp"] == pytest.approx(1 / 120)
    assert before["avoided_cost_gbp"] == pytest.approx(1 / 40)
    assert before["tracked_savings_gbp"] == pytest.approx(1 / 60)
    assert before["total_savings_gbp"] == pytest.approx(10 + 1 / 60)
    assert before["roi_pct"] == pytest.approx(-89.9833333333)
    assert before["coverage_pct"] == before["price_coverage_pct"] == 100
    assert before["breakeven_at"] is not None
    assert before["payback_days"] == pytest.approx((100 - 10 - 1 / 60) * 600 / (1 / 60) / 86400)

    await store.compact(at=START + store.policy.raw_days * DAY_US + 2 * STEP)
    after = await status(store, START + 2 * STEP)
    assert after == before
    async with store.read() as conn:
        assert (await one(conn, "SELECT count(*) FROM battery_readings WHERE serial=?", (SERIAL,)))[
            0
        ] == 1
        assert (await one(conn, "SELECT cursor_us FROM battery_savings"))[0] == START + 2 * STEP


async def test_missing_prices_and_gaps_are_not_treated_as_zero(store: Store) -> None:
    await setup_tracker(store, [rate(START, START + STEP, "10")])
    async with store.write() as conn:
        await conn.execute(
            "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?)",
            (SERIAL, START + 7 * STEP, 30, 0, 0, None, None),
        )
    result = await status(store, START + 7 * STEP)
    assert result["coverage_pct"] == pytest.approx(200 / 7)
    assert result["price_coverage_pct"] == 50
    assert result["tracked_savings_gbp"] == pytest.approx(-1 / 120)
    assert result["breakeven_at"] is None
    assert result["payback_days"] is None


async def test_unpriced_archived_history_is_not_repriced_or_reported_as_zero(store: Store) -> None:
    await setup_tracker(store, [])
    before = await status(store, START + 2 * STEP)
    assert before["available"] is False
    assert before["total_savings_gbp"] is None
    await store.compact(at=START + store.policy.raw_days * DAY_US + 2 * STEP)
    config = await store.config()
    await store.save_tariff_rates(
        config, START, START + 2 * STEP, [rate(START, START + 2 * STEP, "20")], {}
    )
    after = await status(store, START + 2 * STEP)
    assert after["total_savings_gbp"] is None
    assert after["coverage_pct"] == 100 and after["price_coverage_pct"] == 0


async def test_recovered_data_recalculates_before_expiry(store: Store) -> None:
    await setup_tracker(store, [rate(START, START + 2 * STEP, "20")])
    original = await status(store, START + 2 * STEP)
    async with store.write() as conn:
        await conn.execute(
            "UPDATE battery_readings SET charge_w=2000 WHERE serial=? AND at_us=?",
            (SERIAL, START),
        )
    updated = await status(store, START + 2 * STEP)
    assert updated["charge_cost_gbp"] == pytest.approx(2 * original["charge_cost_gbp"])
    assert updated["tracked_savings_gbp"] < original["tracked_savings_gbp"]


async def test_rate_boundary_and_archive_boundary_preserve_context(store: Store) -> None:
    await setup_tracker(
        store,
        [rate(START, START + STEP // 2, "10"), rate(START + STEP // 2, START + 2 * STEP, "30")],
    )
    before = await status(store, START + 2 * STEP)
    assert before["charge_cost_gbp"] == pytest.approx((10 + 30) / 2 / 12 / 100)
    await store.compact(at=START + store.policy.raw_days * DAY_US + STEP)
    after = await status(store, START + 2 * STEP)
    assert after == before
    async with store.read() as conn:
        assert (await one(conn, "SELECT count(*) FROM battery_readings WHERE serial=?", (SERIAL,)))[
            0
        ] == 2


async def test_settings_validate_and_detect_source_changes(tmp_path: Path) -> None:
    app = create_app(
        Settings(
            database=tmp_path / "data.sqlite3",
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
        client.headers["X-CSRF-Token"] = (await client.get("/api/auth/session")).json()[
            "csrf_token"
        ]
        payload = {"expected_revision": 1, "investment_gbp": "1000.00", "opening_gbp": "50.00"}
        assert (await client.post("/api/battery/savings", json=payload)).status_code == 422
        saved = await client.post(
            "/api/config",
            json={
                "expected_revision": 1,
                "api_key": "test",
                "account_number": "A-TEST",
                "active_device_id": DEVICE,
                "tariff_pricing_enabled": True,
                "foxess_serial": SERIAL,
                "foxess_api_key": "test",
                "foxess_enabled": True,
            },
        )
        assert saved.status_code == 200
        payload["expected_revision"] = saved.json()["revision"]
        assert (
            await client.post("/api/battery/savings", json={**payload, "investment_gbp": 0})
        ).status_code == 422
        result = await client.post("/api/battery/savings", json=payload)
        assert result.status_code == 200
        assert result.json()["configured"] and not result.json()["available"]
        assert (
            await client.post("/api/battery/savings", json={**payload, "expected_revision": 1})
        ).status_code == 409
        changed = await client.post(
            "/api/config",
            json={
                "expected_revision": payload["expected_revision"],
                "foxess_serial": "OTHER",
            },
        )
        assert changed.status_code == 200
        response = await client.get("/api/battery/savings")
        assert response.json()["available"] is False
        assert "differs" in response.json()["warning"]
        assert (
            await client.post(
                "/api/battery/savings",
                json={
                    **payload,
                    "expected_revision": changed.json()["revision"],
                },
            )
        ).status_code == 409
        reset = await client.post(
            "/api/battery/savings",
            json={
                **payload,
                "expected_revision": changed.json()["revision"],
                "reset": True,
            },
        )
        assert reset.status_code == 200 and "warning" not in reset.json()
