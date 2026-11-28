import asyncio
import logging
from dataclasses import astuple
from typing import Any

import aiosqlite

from app.db.store import Conflict, Store, one
from app.foxess import BatteryReading, FoxESS, FoxESSError
from app.models import iso, now_us
from app.storage import DAY_US, StoragePressure

log = logging.getLogger(__name__)
CHUNK_DELAY_SECONDS = 15


class BatteryRecovery:
    def __init__(self, store: Store, client: FoxESS) -> None:
        self.store, self.client = store, client
        self.changed = asyncio.Event()
        self.inflight: asyncio.Task[None] | None = None
        self.runtime_error: str | None = None

    def notify(self) -> None:
        self.changed.set()

    def reconfigure(self) -> None:
        self.changed.set()
        if self.inflight is not None:
            self.inflight.cancel()

    async def request(self, start: int, end: int, revision: int) -> dict[str, Any]:
        at = now_us()
        async with self.store.write() as conn:
            config = await one(conn, "SELECT * FROM app_config WHERE singleton=1")
            if config["revision"] != revision:
                raise Conflict("Settings changed; reload before requesting recovery")
            if not config["foxess_enabled"]:
                raise ValueError("Enable FoxESS collection before requesting battery recovery")
            serial = config["foxess_serial"]
            earliest = max(0, at - min(self.store.policy.raw_days, 31) * DAY_US)
            if start < earliest - 60_000_000:
                raise ValueError(
                    "Select a battery recovery range within retained raw history (at most 31 days)"
                )
            expired = int(start < earliest)
            start = max(start, earliest)
            end = min(end, at - 180_000_000)
            if not 0 <= start < end:
                raise ValueError("Select a historical range ending at least three minutes ago")
            async with conn.execute(
                "SELECT * FROM battery_recovery_state WHERE serial=?", (serial,)
            ) as cur:
                previous = await cur.fetchone()
            samples = empty = 0
            cursor = start
            error_code = retry_at = last_attempt = None
            attempts = 0
            if previous and previous["status"] in ("pending", "paused"):
                cursor = min(start, previous["cursor_us"])
                start = min(start, previous["start_us"])
                end = max(end, previous["target_us"])
                samples, empty = previous["samples_received"], previous["empty_windows"]
                expired = max(expired, previous["expired"])
                last_attempt = previous["last_attempt_us"]
                if previous["status"] == "pending":
                    error_code, retry_at = previous["error_code"], previous["retry_at_us"]
                    attempts = previous["attempts"]
            await conn.execute(
                "INSERT INTO battery_recovery_state"
                "(serial,start_us,cursor_us,target_us,status,samples_received,empty_windows,expired,"
                "error_code,retry_at_us,attempts,last_attempt_us) "
                "VALUES(?,?,?,?,'pending',?,?,?,?,?,?,?) ON CONFLICT(serial) DO UPDATE SET "
                "start_us=excluded.start_us,cursor_us=excluded.cursor_us,"
                "target_us=excluded.target_us,status='pending',"
                "samples_received=excluded.samples_received,empty_windows=excluded.empty_windows,"
                "expired=excluded.expired,error_code=excluded.error_code,"
                "retry_at_us=excluded.retry_at_us,attempts=excluded.attempts,"
                "last_attempt_us=excluded.last_attempt_us",
                (
                    serial,
                    start,
                    cursor,
                    end,
                    samples,
                    empty,
                    expired,
                    error_code,
                    retry_at,
                    attempts,
                    last_attempt,
                ),
            )
        self.notify()
        status = await self.status(serial)
        assert status is not None
        return status

    async def state(self, serial: str | None) -> dict[str, Any] | None:
        if not serial:
            return None
        async with (
            self.store.read() as conn,
            conn.execute("SELECT * FROM battery_recovery_state WHERE serial=?", (serial,)) as cur,
        ):
            row = await cur.fetchone()
            return dict(row) if row else None

    async def status(self, serial: str | None) -> dict[str, Any] | None:
        state = await self.state(serial)
        if state is None:
            return None
        return {
            "state": state["status"],
            "from": iso(state["start_us"]),
            "cursor": iso(state["cursor_us"]),
            "to": iso(state["target_us"]),
            "samples_received": state["samples_received"],
            "empty_windows": state["empty_windows"],
            "expired": bool(state["expired"]),
            "error_code": state["error_code"],
            "retry_at": iso(state["retry_at_us"]) if state["retry_at_us"] else None,
            "last_attempt_at": iso(state["last_attempt_us"]) if state["last_attempt_us"] else None,
            "worker_error": self.runtime_error,
        }

    async def process_chunk(self, config: dict[str, Any], state: dict[str, Any]) -> None:
        if (await self.store.capacity())["storage_paused"]:
            raise StoragePressure("Storage capacity exhausted")
        cursor, target = state["cursor_us"], state["target_us"]
        start = max(cursor, now_us() - self.store.policy.raw_days * DAY_US)
        if start >= target:
            await self.finish_chunk(config, cursor, start, target, [], queried=False)
            return
        end = min(target, start // 1000 * 1000 + DAY_US)
        readings = await self.client.history(
            config["foxess_api_key"], config["foxess_serial"], start, end
        )
        await self.finish_chunk(config, cursor, start, end, readings, queried=True)

    async def finish_chunk(
        self,
        config: dict[str, Any],
        cursor: int,
        start: int,
        end: int,
        readings: list[BatteryReading],
        *,
        queried: bool,
    ) -> None:
        async with self.store.write() as conn:
            current = await one(conn, "SELECT * FROM app_config WHERE singleton=1")
            if (
                current["revision"] != config["revision"]
                or not current["foxess_enabled"]
                or current["foxess_serial"] != config["foxess_serial"]
            ):
                return
            async with conn.execute(
                "SELECT * FROM battery_recovery_state WHERE serial=?",
                (config["foxess_serial"],),
            ) as cur:
                state = await cur.fetchone()
            if not state or state["status"] != "pending" or state["cursor_us"] != cursor:
                return
            cutoff = now_us() - self.store.policy.raw_days * DAY_US
            retained = [reading for reading in readings if cutoff <= reading.at_us < end]
            await conn.executemany(
                "INSERT INTO battery_readings VALUES(?,?,?,?,?,?,?) "
                "ON CONFLICT(serial,at_us) DO UPDATE SET "
                "soc_pct=COALESCE(battery_readings.soc_pct,excluded.soc_pct),"
                "charge_w=COALESCE(battery_readings.charge_w,excluded.charge_w),"
                "discharge_w=COALESCE(battery_readings.discharge_w,excluded.discharge_w),"
                "export_w=COALESCE(battery_readings.export_w,excluded.export_w),"
                "import_w=COALESCE(battery_readings.import_w,excluded.import_w)",
                [(config["foxess_serial"], *astuple(reading)) for reading in retained],
            )
            await conn.execute(
                "UPDATE battery_recovery_state SET cursor_us=?,"
                "status=CASE WHEN ?>=target_us THEN 'complete' ELSE 'pending' END,"
                "samples_received=samples_received+?,empty_windows=empty_windows+?,"
                "expired=MAX(expired,?),error_code=NULL,retry_at_us=NULL,attempts=0,"
                "last_attempt_us=? WHERE serial=? AND cursor_us=?",
                (
                    end,
                    end,
                    len(readings),
                    int(queried and not readings),
                    int(start > cursor or cutoff > start),
                    now_us(),
                    config["foxess_serial"],
                    cursor,
                ),
            )

    async def record_failure(
        self,
        config: dict[str, Any],
        state: dict[str, Any],
        code: str,
        retryable: bool,
        delay: float = 0,
    ) -> None:
        at = now_us()
        attempts = min(state["attempts"] + 1, 7)
        retry_at = (
            at + int(max(delay, min(3600, 60 * 2 ** (attempts - 1))) * 1_000_000)
            if retryable
            else None
        )
        async with self.store.write() as conn:
            await conn.execute(
                "UPDATE battery_recovery_state SET status=?,error_code=?,retry_at_us=?,"
                "attempts=?,last_attempt_us=? WHERE serial=? AND cursor_us=? AND status='pending' "
                "AND EXISTS(SELECT 1 FROM app_config WHERE singleton=1 AND revision=? "
                "AND foxess_enabled=1 AND foxess_serial=?)",
                (
                    "pending" if retryable else "paused",
                    code,
                    retry_at,
                    attempts,
                    at,
                    config["foxess_serial"],
                    state["cursor_us"],
                    config["revision"],
                    config["foxess_serial"],
                ),
            )

    async def run(self) -> None:
        while True:
            self.changed.clear()
            delay: float | None = None
            try:
                config = await self.store.config()
                state = await self.state(config["foxess_serial"])
                if config["foxess_enabled"] and state and state["status"] == "pending":
                    retry_at = state["retry_at_us"] or 0
                    if retry_at > now_us():
                        delay = (retry_at - now_us()) / 1_000_000
                    else:
                        try:
                            self.inflight = asyncio.create_task(self.process_chunk(config, state))
                            await self.inflight
                            self.runtime_error = None
                            delay = CHUNK_DELAY_SECONDS
                        except asyncio.CancelledError:
                            task = asyncio.current_task()
                            if task is not None and task.cancelling():
                                raise
                            if self.changed.is_set():
                                continue
                            raise
                        except FoxESSError as exc:
                            log.warning("FoxESS battery recovery failed: code=%s", exc.code)
                            await self.record_failure(
                                config, state, exc.code, exc.retryable, delay=exc.delay
                            )
                            delay = 0
                        except StoragePressure:
                            await self.record_failure(
                                config, state, "storage_limit_reached", retryable=True
                            )
                            delay = 0
                        finally:
                            self.inflight = None
            except aiosqlite.Error:
                self.runtime_error = "storage_unavailable"
                log.exception("FoxESS battery recovery storage failed")
                delay = 60
            try:
                if delay is None:
                    await self.changed.wait()
                elif delay > 0:
                    await asyncio.wait_for(self.changed.wait(), delay)
            except TimeoutError:
                pass
