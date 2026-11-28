import asyncio
import logging
from dataclasses import astuple
from typing import Any

import aiosqlite

from app.db.store import Conflict, Store, one
from app.foxess import FoxESS, FoxESSError
from app.models import iso, now_us
from app.storage import StoragePressure

log = logging.getLogger(__name__)
FRESH_US = 15 * 60 * 1_000_000
INTERVAL_SECONDS = 300


class BatteryCollector:
    def __init__(self, store: Store, client: FoxESS) -> None:
        self.store, self.client = store, client
        self.changed = asyncio.Event()
        self.inflight: asyncio.Task[None] | None = None
        self.health: dict[str, Any] = {
            "state": "disabled",
            "error_code": None,
            "last_success_at": None,
            "reported_at": None,
        }

    def reconfigure(self) -> None:
        self.changed.set()
        if self.inflight is not None:
            self.inflight.cancel()
        self.health.update(
            state="disabled", error_code=None, last_success_at=None, reported_at=None
        )

    async def collect(self, config: dict[str, Any]) -> None:
        if (await self.store.capacity())["storage_paused"]:
            raise StoragePressure("Storage capacity exhausted")
        reading = await self.client.realtime(config["foxess_api_key"], config["foxess_serial"])
        if now_us() - reading.at_us > FRESH_US:
            raise FoxESSError("foxess_stale_reading", retryable=True)
        async with self.store.write() as conn:
            current = await one(conn, "SELECT revision FROM app_config WHERE singleton=1")
            if current["revision"] != config["revision"]:
                raise Conflict("Settings changed during FoxESS collection")
            await conn.execute(
                "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(serial,at_us) DO UPDATE SET "
                "soc_pct=COALESCE(excluded.soc_pct,battery_readings.soc_pct),"
                "charge_w=COALESCE(excluded.charge_w,battery_readings.charge_w),"
                "discharge_w=COALESCE(excluded.discharge_w,battery_readings.discharge_w),"
                "export_w=COALESCE(excluded.export_w,battery_readings.export_w),"
                "import_w=COALESCE(excluded.import_w,battery_readings.import_w)",
                (config["foxess_serial"], *astuple(reading)),
            )
        self.health.update(
            state="running",
            error_code=None,
            last_success_at=iso(now_us()),
            reported_at=iso(reading.at_us),
        )

    async def run(self) -> None:
        failures = 0
        while True:
            self.changed.clear()
            config = await self.store.config()
            delay = 0
            if config["foxess_enabled"]:
                delay = INTERVAL_SECONDS
                self.health["state"] = "collecting"
                try:
                    self.inflight = asyncio.create_task(self.collect(config))
                    await self.inflight
                    failures = 0
                except asyncio.CancelledError:
                    if not self.changed.is_set():
                        raise
                    continue
                except Conflict:
                    continue
                except FoxESSError as exc:
                    failures = min(failures + 1, 6)
                    delay = (
                        max(exc.delay, min(3600, INTERVAL_SECONDS * 2 ** (failures - 1)))
                        if exc.retryable
                        else 0
                    )
                    self.health.update(
                        state="backoff" if exc.retryable else "configuration_error",
                        error_code=exc.code,
                    )
                    log.warning("FoxESS collection failed: code=%s", exc.code)
                except StoragePressure:
                    self.health.update(state="storage_paused", error_code="storage_limit_reached")
                except aiosqlite.Error:
                    self.health.update(state="storage_error", error_code="storage_unavailable")
                    log.exception("FoxESS storage failed")
                finally:
                    self.inflight = None
            else:
                self.health.update(state="disabled", error_code=None)
            try:
                if delay:
                    await asyncio.wait_for(self.changed.wait(), delay)
                else:
                    await self.changed.wait()
            except TimeoutError:
                pass
