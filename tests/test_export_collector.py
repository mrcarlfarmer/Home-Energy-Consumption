import sqlite3
from unittest.mock import patch

import pytest
from app.db.store import Store, one
from app.export_collector import ExportCollector
from app.kraken import KrakenError
from app.models import ConfigUpdate, iso, tariff_source
from app.storage import DAY_US
from conftest import DEVICE
from pydantic import SecretStr

START = 100 * DAY_US


async def test_backfill_revisits_gaps_and_updates_corrections(store: Store) -> None:
    config = await store.config()
    await store.save_config(
        ConfigUpdate(
            expected_revision=config["revision"],
            foxess_serial="BATTERY",
            foxess_api_key=SecretStr("key"),
            foxess_enabled=True,
        )
    )
    source = tariff_source("A-TEST", DEVICE)
    async with store.write() as conn:
        await conn.execute(
            "INSERT INTO battery_savings(singleton,serial,source,start_us,cursor_us,"
            "investment_pence,opening_pence) VALUES(1,?,?,?,?,?,?)",
            ("BATTERY", source, START, START, 10000, 0),
        )

    class Report:
        meter = "export-meter"
        value = 1.0
        price: float | None = None

        async def today(self, config, day, *, tracking):
            assert config["display_timezone"] == "UTC" and tracking
            start = START if day == "1970-04-11" else START + DAY_US
            return {
                "meter": self.meter,
                "pricing_error": self.price is None,
                "slots": [
                    {"from": iso(start), "energy_kwh": self.value, "rate_pence_per_kwh": self.price}
                ],
            }

    report = Report()
    collector = ExportCollector(store, report)  # type: ignore[arg-type]
    with patch("app.export_collector.now_us", return_value=START + 2 * DAY_US):
        assert await collector.collect()
        assert await collector.collect()
        async with store.read() as conn:
            assert (await one(conn, "SELECT count(*) FROM export_intervals"))[0] == 2
            assert (await one(conn, "SELECT error_code FROM export_tracking"))[
                0
            ] == "export_rates_unavailable"
        report.value, report.price = 1.5, 20
        assert not await collector.collect()
        async with store.read() as conn:
            row = await one(
                conn,
                "SELECT energy_kwh,rate_pence FROM export_intervals WHERE start_us=?",
                (START,),
            )
            assert (row["energy_kwh"], row["rate_pence"]) == ("1.5", "20")
        report.meter = "different-meter"
        with pytest.raises(KrakenError, match="export_meter_changed"):
            await collector.collect()
        async with store.read() as conn:
            assert (await one(conn, "SELECT count(*) FROM export_intervals"))[0] == 2


async def test_collector_without_tracker_is_idle(store: Store) -> None:
    class Report:
        async def today(self, *args, **kwargs):
            raise AssertionError("Must not call supplier without a tracker")

    collector = ExportCollector(store, Report())  # type: ignore[arg-type]
    assert not await collector.collect()


async def test_upgrade_preserves_existing_savings_and_marks_export_cost_unknown(
    store: Store,
) -> None:
    async with store.write() as conn:
        await conn.execute(
            "INSERT INTO battery_savings(singleton,serial,source,start_us,cursor_us,"
            "investment_pence,opening_pence,charge_gbp,avoided_gbp) VALUES(1,?,?,?,?,?,?,?,?)",
            (
                "BATTERY",
                tariff_source("A-TEST", DEVICE),
                START,
                START + DAY_US,
                10000,
                200,
                "3.45",
                "8.90",
            ),
        )
    await store.close()
    with sqlite3.connect(store.path) as conn:
        conn.execute("DROP TABLE export_intervals")
        conn.execute("DROP TABLE export_tracking")
        for field in ("export_charge_gbp", "export_cost_incomplete", "include_export"):
            conn.execute(f"ALTER TABLE battery_savings DROP COLUMN {field}")
        conn.execute("PRAGMA user_version=17")
    await store.open()
    async with store.read() as conn:
        row = await one(conn, "SELECT * FROM battery_savings WHERE singleton=1")
        assert row["charge_gbp"] == "3.45"
        assert row["avoided_gbp"] == "8.90"
        assert row["export_cost_incomplete"] == 1
        assert row["include_export"] == 0
