from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from app.analytics.battery_savings import Inventory, status
from app.db.store import Store, one
from app.home_assistant import ev_source
from app.main import create_app
from app.models import ConfigUpdate, TariffRate, iso, tariff_source
from app.settings import Settings
from app.storage import DAY_US
from app.tariffs import HALF_HOUR_US
from conftest import DEVICE
from pydantic import SecretStr

SERIAL = "BATTERY-TEST"
STEP = 300_000_000
START = 100 * DAY_US


async def setup_tracker(
    store: Store,
    *,
    opening_soc: int = 0,
    efficiency: str = "100",
    ev_power: int | None = 0,
    export: int | None = 0,
) -> None:
    config = await store.config()
    await store.save_config(
        ConfigUpdate(
            expected_revision=config["revision"],
            foxess_serial=SERIAL,
            foxess_api_key=SecretStr("test"),
            foxess_enabled=True,
            tariff_pricing_enabled=True,
            home_assistant_url="http://ha.fixture",
            home_assistant_entity="sensor.ohme_power",
            home_assistant_token=SecretStr("test"),
            home_assistant_enabled=True,
        )
    )
    config = await store.config()
    await store.save_tariff_rates(
        config,
        START,
        START + 2 * STEP,
        [
            TariffRate(START, START + STEP, Decimal("7"), "test", "ECO7_NIGHT"),
            TariffRate(START + STEP, START + 2 * STEP, Decimal("30"), "test", "ECO7_DAY"),
        ],
        {},
    )
    async with store.write() as conn:
        await conn.execute(
            "INSERT INTO battery_savings"
            "(singleton,serial,source,start_us,cursor_us,investment_pence,opening_pence,"
            "accounting_version,capacity_kwh,efficiency_pct,include_export) VALUES(1,?,?,?,?,?,?,2,?,?,1)",
            (SERIAL, tariff_source("A-TEST", DEVICE), START, START, 10_000, 0, "20", efficiency),
        )
        await conn.executemany(
            "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?)",
            [
                (
                    SERIAL,
                    START,
                    opening_soc,
                    180_000 if opening_soc == 0 else 120_000,
                    0,
                    export,
                    0,
                ),
                (SERIAL, START + STEP, 75, 0, 144_000, export, 0),
                (SERIAL, START + 2 * STEP, 15, 0, 0, export, 0),
            ],
        )
        await conn.execute(
            "INSERT INTO ev_intervals VALUES(?,?,?,?,?)",
            (ev_source(config), DEVICE, START, START + 2 * STEP, ev_power),
        )


async def test_allocates_only_discharged_energy_and_preserves_inventory_on_archive(
    store: Store,
) -> None:
    await setup_tracker(store)
    charging = await status(store, START + STEP)
    assert charging["tracked_savings_gbp"] == 0
    result = await status(store, START + 2 * STEP)
    assert result["charge_kwh"] == pytest.approx(15)
    assert result["discharge_kwh"] == pytest.approx(12)
    assert result["charge_cost_gbp"] == pytest.approx(0.84)
    assert result["avoided_cost_gbp"] == pytest.approx(3.60)
    assert result["tracked_savings_gbp"] == pytest.approx(2.76)
    assert result["roi_pct"] == pytest.approx(-97.24)
    await store.compact(at=START + store.policy.raw_days * DAY_US + 2 * STEP)
    assert await status(store, START + 2 * STEP) == result
    async with store.read() as conn:
        assert (await one(conn, "SELECT cursor_us FROM battery_savings"))[0] == START + 2 * STEP


async def test_efficiency_and_unknown_opening_are_allocated_proportionally(store: Store) -> None:
    await setup_tracker(store, opening_soc=25, efficiency="90")
    async with store.write() as conn:
        await conn.execute("UPDATE battery_savings SET opening_pence=20000")
    result = await status(store, START + 2 * STEP)
    # 5 kWh unknown plus 9 kWh attributable after charging 10 kWh at 90% efficiency.
    assert result["avoided_cost_gbp"] == pytest.approx(12 * 9 / 14 * 0.30)
    assert result["charge_cost_gbp"] == pytest.approx(0.70 * 12 / 14)
    assert result["attribution_incomplete"]
    assert result["payback_days"] is None


@pytest.fixture
async def forecast_store(store: Store) -> Store:
    await setup_tracker(store)
    async with store.write() as conn:
        await conn.execute(
            "UPDATE battery_savings SET avoided_gbp='18',charge_gbp='4',opening_pence=2000,"
            "inventory_json=?",
            (Inventory(uncertain=True).dump(),),
        )
        source = tariff_source("A-TEST", DEVICE)
        await conn.execute(
            "INSERT INTO export_tracking(singleton,source,start_us,cursor_us,revisit_us,meter) "
            "VALUES(1,?,?,?,?,?)",
            (source, START, START, START, "export-meter"),
        )
        await conn.executemany(
            "INSERT INTO export_intervals VALUES(?,?,?,?,?)",
            [(source, "export-meter", START + i * HALF_HOUR_US, "0", "0") for i in range(7 * 48)],
        )
    return store


@pytest.mark.parametrize(
    ("elapsed", "evidence_shortfall", "blocked_by"),
    [
        (7 * DAY_US, 0, None),
        (7 * DAY_US, 1, "80%"),
        (7 * DAY_US - 1, 0, "7 days"),
    ],
)
async def test_payback_evidence_thresholds(
    forecast_store: Store, elapsed: int, evidence_shortfall: int, blocked_by: str | None
) -> None:
    at = START + elapsed
    async with forecast_store.write() as conn:
        await conn.execute(
            "UPDATE battery_savings SET cursor_us=?,observed_us=?,priced_us=?",
            (at, elapsed * 9 // 10, elapsed * 4 // 5 - evidence_shortfall),
        )
    result = await status(forecast_store, at)
    assert result["attribution_incomplete"]
    assert result["total_savings_gbp"] == 34
    if blocked_by:
        assert result["payback_days"] is None
        assert result["breakeven_at"] is None
        assert blocked_by in result["forecast_note"]
    else:
        # GBP 66 still to recover; GBP 14 tracked over 7 elapsed days, not 5.6 evidence days.
        assert result["payback_days"] == 33
        assert result["breakeven_at"] == iso(at + 33 * DAY_US)


@pytest.mark.parametrize(
    ("avoided", "investment_pence", "expected_days", "note"),
    [
        ("4", 10_000, None, "not positive"),
        ("4.01", 10_000, None, "100 years"),
        ("18", 3000, 0, None),
    ],
)
async def test_payback_handles_unusable_rates_and_already_reached_payback(
    forecast_store: Store,
    avoided: str,
    investment_pence: int,
    expected_days: int | None,
    note: str | None,
) -> None:
    at = START + 7 * DAY_US
    async with forecast_store.write() as conn:
        await conn.execute(
            "UPDATE battery_savings SET cursor_us=?,observed_us=?,priced_us=?,"
            "avoided_gbp=?,investment_pence=?",
            (at, 7 * DAY_US, 6 * DAY_US, avoided, investment_pence),
        )
    result = await status(forecast_store, at)
    assert result["payback_days"] == expected_days
    assert result["breakeven_at"] is None
    if note:
        assert note in result["forecast_note"]


@pytest.mark.parametrize("measured_soc", [90, None])
async def test_capacity_overflow_uses_measured_soc_without_erasing_known_cost(
    store: Store, measured_soc: int | None
) -> None:
    await setup_tracker(store, opening_soc=25)
    config = await store.config()
    switch = START + STEP - 10_000_000
    await store.save_tariff_rates(
        config,
        START,
        START + 2 * STEP,
        [
            TariffRate(START, switch, Decimal("7"), "test", "ECO7_NIGHT"),
            TariffRate(switch, START + STEP, Decimal("10"), "test", "ECO7_NIGHT"),
            TariffRate(START + STEP, START + 2 * STEP, Decimal("30"), "test", "ECO7_DAY"),
        ],
        {},
    )
    async with store.write() as conn:
        await conn.execute("UPDATE battery_readings SET charge_w=192000 WHERE at_us=?", (START,))
        await conn.execute(
            "UPDATE battery_readings SET soc_pct=? WHERE at_us=?", (measured_soc, START + STEP)
        )
    result = await status(store, START + 2 * STEP)
    assert result["attribution_incomplete"]
    if measured_soc is None:
        assert result["tracked_savings_gbp"] == 0
    else:
        # Reconcile 16 kWh known and 5 kWh unknown to 18 kWh, then discharge 12 kWh.
        assert result["avoided_cost_gbp"] == pytest.approx(12 * 16 / 21 * 0.30)
        assert result["charge_cost_gbp"] == pytest.approx(16 * (29 * 0.07 + 0.10) / 30 * 12 / 18)
        assert result["price_coverage_pct"] == 100
    await store.compact(at=START + store.policy.raw_days * DAY_US + STEP)
    assert await status(store, START + 2 * STEP) == result


async def test_remaining_energy_carries_into_next_cycle_and_survives_expiry(store: Store) -> None:
    await setup_tracker(store)
    config = await store.config()
    await store.save_tariff_rates(
        config,
        START,
        START + 4 * STEP,
        [
            TariffRate(START, START + STEP, Decimal("7"), "test", "ECO7_NIGHT"),
            TariffRate(START + STEP, START + 2 * STEP, Decimal("30"), "test", "ECO7_DAY"),
            TariffRate(START + 2 * STEP, START + 3 * STEP, Decimal("7"), "test", "ECO7_NIGHT"),
            TariffRate(START + 3 * STEP, START + 4 * STEP, Decimal("30"), "test", "ECO7_DAY"),
        ],
        {},
    )
    async with store.write() as conn:
        await conn.execute(
            "UPDATE battery_readings SET charge_w=144000 WHERE at_us=?", (START + 2 * STEP,)
        )
        await conn.executemany(
            "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?)",
            [
                (SERIAL, START + 3 * STEP, 75, 0, 144_000, 0, 0),
                (SERIAL, START + 4 * STEP, 15, 0, 0, 0, 0),
            ],
        )
        await conn.execute("UPDATE ev_intervals SET end_us=?", (START + 4 * STEP,))
    before = await status(store, START + 4 * STEP)
    assert before["tracked_savings_gbp"] == pytest.approx(5.52)
    await store.compact(at=START + store.policy.raw_days * DAY_US + 2 * STEP)
    assert await status(store, START + 4 * STEP) == before


async def test_off_peak_discharge_is_removed_from_inventory_without_being_credited(
    store: Store,
) -> None:
    await setup_tracker(store)
    config = await store.config()
    await store.save_tariff_rates(
        config,
        START,
        START + 2 * STEP,
        [
            TariffRate(START, START + 2 * STEP, Decimal("7"), "test", "ECO7_NIGHT"),
        ],
        {},
    )
    result = await status(store, START + 2 * STEP)
    assert result["available"]
    assert result["tracked_savings_gbp"] == 0


async def test_unpriced_charge_cannot_be_credited_as_free_energy(store: Store) -> None:
    await setup_tracker(store)
    config = await store.config()
    await store.save_tariff_rates(
        config,
        START,
        START + 2 * STEP,
        [
            TariffRate(START + STEP, START + 2 * STEP, Decimal("30"), "test", "ECO7_DAY"),
        ],
        {},
    )
    result = await status(store, START + 2 * STEP)
    assert result["tracked_savings_gbp"] == 0
    assert result["attribution_incomplete"]
    assert result["price_coverage_pct"] == 50


async def test_flat_rate_has_no_identifiable_peak_period(store: Store) -> None:
    await setup_tracker(store)
    config = await store.config()
    await store.save_tariff_rates(
        config,
        START,
        START + 2 * STEP,
        [
            TariffRate(START, START + 2 * STEP, Decimal("30"), "test", "STANDARD"),
        ],
        {},
    )
    result = await status(store, START + 2 * STEP)
    assert not result["available"]
    assert result["attribution_incomplete"]


async def test_retention_keeps_sample_before_installation_boundary(store: Store) -> None:
    await setup_tracker(store)
    async with store.write() as conn:
        await conn.execute("DELETE FROM battery_readings")
        await conn.executemany(
            "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?)",
            [
                (SERIAL, START - 4 * 60_000_000, 0, 1000, 0, 0, 0),
                (SERIAL, START + 8 * 60_000_000, 1, 0, 0, 0, 0),
            ],
        )
    before = await status(store, START + 8 * 60_000_000)
    assert before["charge_kwh"] == pytest.approx(8 / 60)
    await store.compact(at=START + store.policy.raw_days * DAY_US + STEP)
    after = await status(store, START + 8 * 60_000_000)
    assert after == before


@pytest.mark.parametrize(("ev_power", "export"), [(7_000_000, 0), (None, 0), (0, None)])
async def test_unidentifiable_ev_or_export_does_not_create_savings(
    store: Store, ev_power: int | None, export: int | None
) -> None:
    await setup_tracker(store, ev_power=ev_power, export=export)
    result = await status(store, START + 2 * STEP)
    assert not result["available"]
    assert result["total_savings_gbp"] is None
    assert result["attribution_incomplete"]


async def test_exported_discharge_cost_is_allocated_and_supplier_value_is_credited(
    store: Store,
) -> None:
    await setup_tracker(store, export=36_000)
    source = tariff_source("A-TEST", DEVICE)
    async with store.write() as conn:
        await conn.execute(
            "INSERT INTO export_tracking(singleton,source,start_us,cursor_us,revisit_us,meter) "
            "VALUES(1,?,?,?,?,?)",
            (source, START, START, START, "export-meter"),
        )
        await conn.execute(
            "INSERT INTO export_intervals VALUES(?,?,?,?,?)",
            (source, "export-meter", START, "3", "20"),
        )
    result = await status(store, START + 2 * STEP)
    assert result["export_charge_cost_gbp"] == pytest.approx(0.21)
    assert result["tracked_savings_gbp"] == pytest.approx(1.86)
    result = await status(store, START + HALF_HOUR_US)
    assert result["export_kwh"] == 3
    assert result["export_value_gbp"] == pytest.approx(0.6)
    assert result["tracked_savings_gbp"] == pytest.approx(2.46)
    assert result["export_incomplete"]
    async with store.write() as conn:
        await conn.execute("UPDATE battery_savings SET include_export=0")
    excluded = await status(store, START + HALF_HOUR_US)
    assert excluded["export_kwh"] == 3
    assert excluded["tracked_savings_gbp"] == pytest.approx(2.07)
    async with store.write() as conn:
        await conn.execute("UPDATE battery_savings SET include_export=1")
    await store.compact(at=START + store.policy.raw_days * DAY_US + 2 * STEP)
    assert await status(store, START + HALF_HOUR_US) == result


async def test_forecast_requires_export_coverage(forecast_store: Store) -> None:
    async with forecast_store.write() as conn:
        await conn.execute("DELETE FROM export_intervals")
        await conn.execute(
            "UPDATE battery_savings SET cursor_us=?,observed_us=?,priced_us=?",
            (START + 7 * DAY_US, 7 * DAY_US, 7 * DAY_US),
        )
    result = await status(forecast_store, START + 7 * DAY_US)
    assert result["payback_days"] is None
    assert "priced supplier export" in result["forecast_note"]


async def test_unpriced_and_negative_export_rates_remain_distinct(store: Store) -> None:
    await setup_tracker(store)
    source = tariff_source("A-TEST", DEVICE)
    async with store.write() as conn:
        await conn.execute(
            "INSERT INTO export_tracking(singleton,source,start_us,cursor_us,revisit_us,meter) "
            "VALUES(1,?,?,?,?,?)",
            (source, START, START, START, "export-meter"),
        )
        await conn.executemany(
            "INSERT INTO export_intervals VALUES(?,?,?,?,?)",
            [
                (source, "export-meter", START, "1", "-10"),
                (source, "export-meter", START + HALF_HOUR_US, "2", None),
            ],
        )
    result = await status(store, START + 2 * HALF_HOUR_US)
    assert result["export_kwh"] == 3
    assert result["export_value_gbp"] == pytest.approx(-0.1)
    assert result["export_priced_slots"] == 1
    assert result["export_incomplete"]


async def test_gap_resets_known_inventory_and_is_not_reported_as_savings(store: Store) -> None:
    await setup_tracker(store)
    async with store.write() as conn:
        await conn.execute("DELETE FROM battery_readings WHERE at_us=?", (START + STEP,))
        await conn.execute(
            "UPDATE battery_readings SET at_us=? WHERE at_us=?",
            (START + 4 * STEP, START + 2 * STEP),
        )
    result = await status(store, START + 4 * STEP)
    assert result["attribution_incomplete"]
    assert result["coverage_pct"] == 0
    assert not result["available"]


async def test_settings_validate_and_require_restart(tmp_path: Path) -> None:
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
        payload = {
            "expected_revision": saved.json()["revision"],
            "investment_gbp": "1000",
            "opening_gbp": "50",
            "start_date": "2026-11-26",
            "capacity_kwh": "20",
            "efficiency_pct": "90",
        }
        # The installation date must not be in the future on the host running the test.
        payload["start_date"] = "2024-11-26"
        result = await client.post("/api/battery/savings", json=payload)
        assert result.status_code == 200
        assert result.json()["start_date"] == "2024-11-26"
        assert not result.json()["include_export"]
        result = await client.post("/api/battery/savings", json={**payload, "include_export": True})
        assert result.status_code == 200 and result.json()["include_export"]
        result = await client.post("/api/battery/savings", json=payload)
        assert result.status_code == 200 and result.json()["include_export"]
        assert (
            await client.post("/api/battery/savings", json={**payload, "efficiency_pct": 0})
        ).status_code == 422
        assert (
            await client.post("/api/battery/savings", json={**payload, "capacity_kwh": 21})
        ).status_code == 409
        reset = await client.post(
            "/api/battery/savings", json={**payload, "capacity_kwh": 21, "reset": True}
        )
        assert reset.status_code == 200
        assert reset.json()["capacity_kwh"] == 21
