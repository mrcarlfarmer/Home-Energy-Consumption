import asyncio
import logging
from datetime import UTC, datetime

import aiosqlite

from app.analytics.battery_savings import matches
from app.db.store import Store, one
from app.export import ExportReport
from app.kraken import KrakenError
from app.models import now_us, timestamp_us
from app.storage import DAY_US, StoragePressure

log = logging.getLogger(__name__)


class ExportCollector:
    def __init__(self, store: Store, report: ExportReport) -> None:
        self.store, self.report = store, report
        self.changed = asyncio.Event()
        self.inflight: asyncio.Task[bool] | None = None

    def reconfigure(self) -> None:
        self.changed.set()
        if self.inflight is not None:
            self.inflight.cancel()

    async def collect(self, *, recent: bool = False) -> bool:
        async with self.store.write() as conn:
            config = dict(await one(conn, "SELECT * FROM app_config WHERE singleton=1"))
            async with conn.execute("SELECT * FROM battery_savings WHERE singleton=1") as cur:
                row = await cur.fetchone()
            if row is None or not matches(dict(row), config) or not config["octopus_api_key"]:
                return False
            tracker = dict(row)
            async with conn.execute("SELECT * FROM export_tracking WHERE singleton=1") as cur:
                row = await cur.fetchone()
            if (
                row is None
                or row["source"] != tracker["source"]
                or row["start_us"] != tracker["start_us"]
            ):
                start = tracker["start_us"] // DAY_US * DAY_US
                await conn.execute(
                    "INSERT INTO export_tracking(singleton,source,start_us,cursor_us,revisit_us) "
                    "VALUES(1,?,?,?,?) ON CONFLICT(singleton) DO UPDATE SET "
                    "source=excluded.source,start_us=excluded.start_us,cursor_us=excluded.cursor_us,"
                    "revisit_us=excluded.revisit_us,meter=NULL,last_success_us=NULL,error_code=NULL",
                    (tracker["source"], tracker["start_us"], start, start),
                )
                state = {
                    "source": tracker["source"],
                    "start_us": tracker["start_us"],
                    "cursor_us": start,
                    "revisit_us": start,
                    "meter": None,
                }
            else:
                state = dict(row)

        if (await self.store.capacity())["storage_paused"]:
            raise StoragePressure("Storage capacity exhausted")
        today = now_us() // DAY_US * DAY_US
        backfill = bool(state["cursor_us"] < today)
        start = state["cursor_us"] if backfill else today if recent else state["revisit_us"]
        start = min(start, today)
        day = datetime.fromtimestamp(start / 1_000_000, UTC).date().isoformat()
        report_config = {**config, "display_timezone": "UTC"}
        report = await self.report.today(report_config, day, tracking=True)
        if state["meter"] is not None and state["meter"] != report["meter"]:
            raise KrakenError("export_meter_changed")
        rows = [
            (
                state["source"],
                report["meter"],
                timestamp_us(slot["from"]),
                str(slot["energy_kwh"]),
                str(slot["rate_pence_per_kwh"]) if slot["rate_pence_per_kwh"] is not None else None,
            )
            for slot in report["slots"]
            if timestamp_us(slot["from"]) >= state["start_us"]
        ]
        async with self.store.write() as conn:
            current = await one(conn, "SELECT revision FROM app_config WHERE singleton=1")
            async with conn.execute(
                "SELECT source,start_us FROM battery_savings WHERE singleton=1"
            ) as cur:
                tracker_now = await cur.fetchone()
            if (
                current["revision"] != config["revision"]
                or tracker_now is None
                or tracker_now["source"] != state["source"]
                or tracker_now["start_us"] != state["start_us"]
            ):
                return True
            await conn.executemany(
                "INSERT INTO export_intervals(source,meter,start_us,energy_kwh,rate_pence) "
                "VALUES(?,?,?,?,?) ON CONFLICT(source,meter,start_us) DO UPDATE SET "
                "energy_kwh=excluded.energy_kwh,rate_pence=excluded.rate_pence",
                rows,
            )
            next_revisit = start + DAY_US if start < today else state["start_us"] // DAY_US * DAY_US
            await conn.execute(
                "UPDATE export_tracking SET meter=?,cursor_us=?,revisit_us=?,"
                "last_success_us=?,error_code=? WHERE singleton=1 AND source=? AND start_us=?",
                (
                    report["meter"],
                    start + DAY_US if backfill else state["cursor_us"],
                    state["revisit_us"] if backfill or recent else next_revisit,
                    now_us(),
                    "export_rates_unavailable" if report["pricing_error"] else None,
                    state["source"],
                    state["start_us"],
                ),
            )
        return backfill

    async def run(self) -> None:
        while True:
            self.changed.clear()
            delay = 900
            try:
                self.inflight = asyncio.create_task(self.collect())
                if await self.inflight:
                    delay = 5
                else:
                    self.inflight = asyncio.create_task(self.collect(recent=True))
                    await self.inflight
            except asyncio.CancelledError:
                if not self.changed.is_set():
                    raise
                continue
            except (KrakenError, StoragePressure, aiosqlite.Error) as exc:
                code = (
                    exc.code
                    if isinstance(exc, KrakenError)
                    else (
                        "storage_limit_reached"
                        if isinstance(exc, StoragePressure)
                        else "storage_unavailable"
                    )
                )
                log.warning("Export collection failed: code=%s", code)
                try:
                    async with self.store.write() as conn:
                        await conn.execute(
                            "UPDATE export_tracking SET error_code=? WHERE singleton=1", (code,)
                        )
                except aiosqlite.Error:
                    log.exception("Could not record export collection error")
            finally:
                self.inflight = None
            try:
                await asyncio.wait_for(self.changed.wait(), delay)
            except TimeoutError:
                pass
