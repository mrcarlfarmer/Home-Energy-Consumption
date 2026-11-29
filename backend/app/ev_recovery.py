import asyncio
import logging
from typing import Any

import aiosqlite

from app.db.store import Conflict, Store, one
from app.home_assistant import HomeAssistant, HomeAssistantError, ev_source
from app.models import iso, now_us
from app.storage import DAY_US, StoragePressure

log = logging.getLogger(__name__)


class EVRecovery:
    def __init__(self, store: Store, client: HomeAssistant) -> None:
        self.store, self.client = store, client
        self.changed = asyncio.Event()
        self.inflight: asyncio.Task[None] | None = None
        self.runtime_error: str | None = None

    def reconfigure(self) -> None:
        self.changed.set()
        if self.inflight is not None:
            self.inflight.cancel()

    async def request(self, start: int, end: int, revision: int) -> dict[str, Any]:
        at = now_us()
        async with self.store.write() as conn:
            config = dict(await one(conn, "SELECT * FROM app_config WHERE singleton=1"))
            if config["revision"] != revision:
                raise Conflict("Settings changed; reload before requesting recovery")
            if not config["home_assistant_enabled"] or not config["active_device_id"]:
                raise ValueError("Enable Ohme collection and select a meter before recovery")
            earliest = max(0, at - min(self.store.policy.raw_days, 31) * DAY_US)
            if start < earliest - 60_000_000 or end - start > 31 * DAY_US:
                raise ValueError(
                    "Select an Ohme recovery range within retained raw history (at most 31 days)"
                )
            expired = int(start < earliest)
            start, end = max(start, earliest), min(end, at - 180_000_000)
            if not 0 <= start < end:
                raise ValueError("Select a historical range ending at least three minutes ago")
            source = ev_source(config)
            async with conn.execute(
                "SELECT * FROM ev_recovery_state WHERE source=?", (source,)
            ) as cur:
                previous = await cur.fetchone()
            incomplete = attempts = 0
            error = retry_at = None
            cursor = start
            if previous and previous["status"] in ("pending", "paused"):
                start = min(start, previous["start_us"])
                cursor = min(cursor, previous["cursor_us"])
                end = max(end, previous["target_us"])
                incomplete = previous["incomplete_windows"]
                expired = max(expired, previous["expired"])
                if previous["status"] == "pending":
                    error, retry_at, attempts = (
                        previous["error_code"],
                        previous["retry_at_us"],
                        previous["attempts"],
                    )
            await conn.execute(
                "INSERT INTO ev_recovery_state VALUES(?,?,?,?,'pending',?,?,?,?,?) "
                "ON CONFLICT(source) DO UPDATE SET start_us=excluded.start_us,"
                "cursor_us=excluded.cursor_us,target_us=excluded.target_us,status='pending',"
                "incomplete_windows=excluded.incomplete_windows,expired=excluded.expired,"
                "error_code=excluded.error_code,retry_at_us=excluded.retry_at_us,"
                "attempts=excluded.attempts",
                (source, start, cursor, end, incomplete, expired, error, retry_at, attempts),
            )
        self.changed.set()
        result = await self.status(config)
        assert result is not None
        return result

    async def state(self, config: dict[str, Any]) -> dict[str, Any] | None:
        async with (
            self.store.read() as conn,
            conn.execute(
                "SELECT * FROM ev_recovery_state WHERE source=?", (ev_source(config),)
            ) as cur,
        ):
            row = await cur.fetchone()
            return dict(row) if row else None

    async def status(self, config: dict[str, Any]) -> dict[str, Any] | None:
        state = await self.state(config)
        if state is None:
            return None
        return {
            "state": state["status"],
            "from": iso(state["start_us"]),
            "cursor": iso(state["cursor_us"]),
            "to": iso(state["target_us"]),
            "incomplete_windows": state["incomplete_windows"],
            "expired": bool(state["expired"]),
            "error_code": state["error_code"],
            "retry_at": iso(state["retry_at_us"]) if state["retry_at_us"] else None,
            "worker_error": self.runtime_error,
        }

    async def process_chunk(self, config: dict[str, Any], state: dict[str, Any]) -> None:
        if (await self.store.capacity())["storage_paused"]:
            raise StoragePressure("Storage capacity exhausted")
        cursor, target = state["cursor_us"], state["target_us"]
        start = max(cursor, now_us() - self.store.policy.raw_days * DAY_US, 0)
        if start >= target:
            async with self.store.write() as conn:
                await conn.execute(
                    "UPDATE ev_recovery_state SET cursor_us=target_us,status='complete',expired=1,"
                    "error_code=NULL,retry_at_us=NULL WHERE source=? AND cursor_us=? "
                    "AND status='pending' AND EXISTS"
                    "(SELECT 1 FROM app_config WHERE singleton=1 AND revision=? AND home_assistant_enabled=1)",
                    (ev_source(config), cursor, config["revision"]),
                )
            return
        end = min(start + 900_000_000, target)
        intervals = await self.client.history(config, start, end)
        await self.store.save_ev_history(config, start, end, intervals, recovery_cursor=cursor)

    async def record_failure(
        self, config: dict[str, Any], state: dict[str, Any], code: str, retryable: bool
    ) -> None:
        attempts = min(state["attempts"] + 1, 7)
        retry_at = now_us() + min(3600, 60 * 2 ** (attempts - 1)) * 1_000_000 if retryable else None
        async with self.store.write() as conn:
            await conn.execute(
                "UPDATE ev_recovery_state SET status=?,error_code=?,retry_at_us=?,attempts=? "
                "WHERE source=? AND cursor_us=? AND status='pending' "
                "AND EXISTS(SELECT 1 FROM app_config WHERE singleton=1 AND revision=?)",
                (
                    "pending" if retryable else "paused",
                    code,
                    retry_at,
                    attempts,
                    ev_source(config),
                    state["cursor_us"],
                    config["revision"],
                ),
            )

    async def run(self) -> None:
        while True:
            self.changed.clear()
            delay: float | None = None
            try:
                config = await self.store.config()
                state = await self.state(config)
                if config["home_assistant_enabled"] and state and state["status"] == "pending":
                    retry_at = state["retry_at_us"] or 0
                    if retry_at > now_us():
                        delay = (retry_at - now_us()) / 1_000_000
                    else:
                        try:
                            self.inflight = asyncio.create_task(self.process_chunk(config, state))
                            await self.inflight
                            self.runtime_error = None
                            delay = 15
                        except asyncio.CancelledError:
                            task = asyncio.current_task()
                            if task is not None and task.cancelling():
                                raise
                            if self.changed.is_set():
                                continue
                            raise
                        except HomeAssistantError as exc:
                            log.warning("Ohme history recovery failed: code=%s", exc.code)
                            await self.record_failure(config, state, exc.code, exc.retryable)
                            delay = 0
                        except StoragePressure:
                            await self.record_failure(config, state, "storage_limit_reached", True)
                            delay = 0
                        finally:
                            self.inflight = None
            except aiosqlite.Error:
                self.runtime_error = "storage_unavailable"
                log.exception("Ohme history recovery storage failed")
                delay = 60
            try:
                if delay is None:
                    await self.changed.wait()
                elif delay > 0:
                    await asyncio.wait_for(self.changed.wait(), delay)
            except TimeoutError:
                pass
