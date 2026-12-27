import asyncio
import logging
import math
import os
import secrets
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import asdict
from datetime import datetime, time
from decimal import Decimal
from typing import Annotated, Any, cast
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import aiosqlite
import uvicorn
from fastapi import Depends, FastAPI, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.sse import EventSourceResponse, ServerSentEvent
from starlette.middleware.trustedhost import TrustedHostMiddleware
from starlette.staticfiles import StaticFiles
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from app.analytics.battery_savings import matches as battery_savings_matches
from app.analytics.battery_savings import status as battery_savings_status
from app.analytics.day import daily_analysis
from app.analytics.service import Analytics, Rebuilding, bounds
from app.api_models import (
    AuthState,
    Connectivity,
    DailyPeaks,
    DayAnalysis,
    History,
    HomeAssistantConnectivity,
    PublicConfig,
    RecoveryStatus,
    Snapshot,
    Summary,
    TariffStatus,
)
from app.auth import COOKIE, SESSION_SECONDS, Auth, Session, hash_password
from app.battery_collector import BatteryCollector
from app.battery_recovery import BatteryRecovery
from app.db.store import Conflict, Store, one
from app.diagnostics import Diagnostics
from app.ev_collector import EVCollector
from app.ev_recovery import EVRecovery
from app.export import ExportReport
from app.export_collector import ExportCollector
from app.foxess import FoxESS
from app.home_assistant import HomeAssistant, HomeAssistantError
from app.kraken import Kraken, KrakenError
from app.models import (
    BatteryRecoveryRequest,
    BatterySavingsUpdate,
    ConfigUpdate,
    EVRecoveryRequest,
    HomeAssistantTest,
    Login,
    Reading,
    RecoveryRequest,
    TariffRefresh,
    TestConfig,
    iso,
    now_us,
    tariff_source,
    timestamp_us,
)
from app.poller import Poller
from app.settings import Settings
from app.storage import DAY_US, StoragePressure
from app.streaming import Hub
from app.tariffs import TariffPricing

log = logging.getLogger(__name__)


class Problem(Exception):
    def __init__(self, status: int, code: str, detail: str, retry: int | None = None) -> None:
        self.status, self.code, self.detail, self.retry = status, code, detail, retry


def problem_response(status: int, code: str, detail: str, retry: int | None = None) -> JSONResponse:
    return JSONResponse(
        {
            "type": f"urn:energy-monitor:{code}",
            "title": code.replace("_", " "),
            "status": status,
            "code": code,
            "detail": detail,
            "request_id": uuid.uuid4().hex,
        },
        status_code=status,
        media_type="application/problem+json",
        headers={"Retry-After": str(retry)} if retry is not None else None,
    )


class SecurityMiddleware:
    def __init__(self, app: ASGIApp, settings: Settings) -> None:
        self.app, self.settings = app, settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers = dict(scope["headers"])
        if scope["method"] in ("POST", "PUT", "PATCH", "DELETE"):
            origin = headers.get(b"origin", b"").decode("latin1")
            if origin not in self.settings.allowed_origins:
                await problem_response(403, "origin_denied", "Request origin is not trusted")(
                    scope, receive, send
                )
                return
            body = bytearray()
            while True:
                message = await receive()
                if message["type"] == "http.disconnect":
                    return
                body.extend(message.get("body", b""))
                if len(body) > 16384:
                    await problem_response(413, "body_too_large", "Request body exceeds 16 KiB")(
                        scope, receive, send
                    )
                    return
                if not message.get("more_body", False):
                    break
            original_receive = receive
            consumed = False

            async def buffered() -> Message:
                nonlocal consumed
                if consumed:
                    return await original_receive()
                consumed = True
                return {"type": "http.request", "body": bytes(body), "more_body": False}

            receive = buffered

        async def secured(message: Message) -> None:
            if message["type"] == "http.response.start":
                additions = [
                    (b"x-content-type-options", b"nosniff"),
                    (b"referrer-policy", b"no-referrer"),
                    (
                        b"content-security-policy",
                        b"default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; connect-src 'self'; img-src 'self' data:; frame-ancestors 'none'; base-uri 'none'; form-action 'self'",
                    ),
                ]
                if self.settings.secure:
                    additions.append((b"strict-transport-security", b"max-age=31536000"))
                if scope["path"].startswith("/api/"):
                    additions.append((b"cache-control", b"no-store"))
                elif scope["path"].startswith("/assets/"):
                    additions.append((b"cache-control", b"public, max-age=31536000, immutable"))
                message["headers"] = list(message.get("headers", [])) + additions
            if scope["path"] == "/api/telemetry/live" and message["type"] == "http.response.body":
                async with asyncio.timeout(10):
                    await send(message)
            else:
                await send(message)

        await self.app(scope, receive, secured)


def create_app(
    settings: Settings,
    client: Kraken | None = None,
    home_client: HomeAssistant | None = None,
) -> FastAPI:
    store, hub = Store(settings.database), Hub()
    kraken = client or Kraken()
    poller, analytics = Poller(store, kraken, hub), Analytics(store)
    home_assistant = home_client or HomeAssistant()
    ev_collector = EVCollector(store, home_assistant, poller.publish)
    ev_recovery = EVRecovery(store, home_assistant)
    tariff_pricing = TariffPricing(store, kraken, poller.publish)
    export_report = ExportReport(kraken)
    export_collector = ExportCollector(store, export_report)
    foxess = FoxESS()
    battery_collector = BatteryCollector(store, foxess)
    battery_recovery = BatteryRecovery(store, foxess)
    poller.ev_health = ev_collector.health
    analysis_lock, test_lock = asyncio.Lock(), asyncio.Lock()
    next_test = 0.0
    recovery_request_lock = asyncio.Lock()
    next_recovery_request = 0.0
    anonymous_csrf = secrets.token_urlsafe(32)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await store.open()
        tasks: list[asyncio.Task[None]] = []
        closing = False
        diagnostics = Diagnostics(store)
        app_logger = logging.getLogger("app")
        previous_level = app_logger.level
        app_logger.setLevel(logging.INFO)
        app_logger.addHandler(diagnostics)
        app.state.diagnostics = diagnostics
        diagnostics_task = asyncio.create_task(diagnostics.run())
        tasks.append(diagnostics_task)
        try:
            app.state.auth = None
            if settings.auth_required:
                encoded = await store.password_hash()
                if encoded is None:
                    if settings.password_file is None:
                        raise RuntimeError("First startup requires APP_ADMIN_PASSWORD_FILE")
                    password = settings.password_file.read_text(encoding="utf-8").rstrip("\r\n")
                    encoded = await asyncio.to_thread(hash_password, password)
                    await store.set_password(encoded)
                app.state.auth = Auth(store, encoded)
                await app.state.auth.restore_sessions()
            else:
                await store.clear_sessions()
                log.warning(
                    "Login disabled: anyone who can reach this service can view data and "
                    "change settings. Restrict access to a trusted network."
                )
            app.state.fatal = False
            await poller.publish()

            def finished(task: asyncio.Task[None]) -> None:
                if closing or task.cancelled():
                    return
                error = task.exception()
                log.critical("Background worker stopped unexpectedly: %s", type(error).__name__)
                app.state.fatal = True
                callback = getattr(app.state, "stop_server", None)
                if callback:
                    callback()

            if settings.start_workers:
                tasks.extend(
                    [
                        asyncio.create_task(poller.run()),
                        asyncio.create_task(store.maintenance()),
                        asyncio.create_task(poller.health_timer()),
                        asyncio.create_task(ev_collector.run()),
                        asyncio.create_task(ev_collector.run_live()),
                        asyncio.create_task(ev_recovery.run()),
                        asyncio.create_task(tariff_pricing.run()),
                        asyncio.create_task(battery_collector.run()),
                        asyncio.create_task(battery_recovery.run()),
                        asyncio.create_task(export_collector.run()),
                    ]
                )
                if settings.auth_required:
                    tasks.append(asyncio.create_task(app.state.auth.watch_password()))
                for task in tasks:
                    task.add_done_callback(finished)
            yield
        finally:
            closing = True
            for task in tasks:
                if task is not diagnostics_task:
                    task.cancel()
            diagnostics.stopped.set()
            await asyncio.gather(*tasks, return_exceptions=True)
            app_logger.removeHandler(diagnostics)
            app_logger.setLevel(previous_level)
            await diagnostics.close_events()
            await kraken.close()
            await home_assistant.close()
            await foxess.close()
            await store.close()

    app = FastAPI(
        title="Home Energy Monitor",
        version="0.1.0",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    app.state.store, app.state.poller, app.state.hub = store, poller, hub
    app.state.ev_collector = ev_collector
    app.state.ev_recovery = ev_recovery
    app.state.tariff_pricing = tariff_pricing
    app.state.battery_collector = battery_collector
    app.state.battery_recovery = battery_recovery
    app.add_middleware(SecurityMiddleware, settings=settings)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=list(settings.allowed_hosts))

    @app.exception_handler(Problem)
    async def problem_handler(request: Request, exc: Problem) -> JSONResponse:
        log.warning("Request failed: code=%s status=%s", exc.code, exc.status)
        return problem_response(exc.status, exc.code, exc.detail, exc.retry)

    @app.exception_handler(RequestValidationError)
    async def validation_handler(request: Request, exc: RequestValidationError) -> JSONResponse:
        # Pydantic errors include raw inputs; never echo credential/password values.
        log.warning("Request validation failed")
        return problem_response(
            422, "validation_error", "; ".join(str(e["msg"]) for e in exc.errors())
        )

    @app.exception_handler(aiosqlite.Error)
    async def storage_handler(request: Request, exc: aiosqlite.Error) -> JSONResponse:
        log.error("Database request failed: %s", type(exc).__name__)
        return problem_response(
            503, "storage_unavailable", "Database operation failed; inspect server logs"
        )

    def current_session(request: Request) -> Session | None:
        auth: Auth | None = app.state.auth
        return auth.session(request.cookies.get(COOKIE)) if auth is not None else None

    async def require(request: Request) -> Session | None:
        session = current_session(request)
        if settings.auth_required and session is None:
            raise Problem(401, "session_required", "Sign in to continue")
        if request.method not in ("GET", "HEAD"):
            csrf = session.csrf if session is not None else anonymous_csrf
            if not secrets.compare_digest(request.headers.get("X-CSRF-Token", ""), csrf):
                raise Problem(403, "csrf_denied", "Refresh the page and retry")
        return session

    SessionDep = Annotated[Session | None, Depends(require)]

    @app.post("/api/auth/login", response_model=AuthState)
    async def login(data: Login, request: Request, response: Response) -> dict[str, Any]:
        if not settings.auth_required:
            raise Problem(409, "authentication_disabled", "Login is disabled for this deployment")
        address = request.client.host if request.client else "unknown"
        if not app.state.auth.allowed(address):
            raise Problem(429, "login_throttled", "Too many login attempts", 60)
        result = await app.state.auth.login(
            data.password.get_secret_value(),
            identity_valid=secrets.compare_digest(
                data.username.encode(), settings.admin_username.encode()
            ),
        )
        if result is None:
            raise Problem(401, "invalid_credentials", "Invalid username or password")
        token, session = result
        response.set_cookie(
            COOKIE,
            token,
            max_age=SESSION_SECONDS,
            httponly=True,
            secure=settings.secure,
            samesite="strict",
        )
        return {
            "authenticated": True,
            "authentication_required": True,
            "csrf_token": session.csrf,
        }

    @app.get("/api/auth/session", response_model=AuthState)
    async def session_info(session: SessionDep) -> dict[str, Any]:
        return {
            "authenticated": session is not None,
            "authentication_required": settings.auth_required,
            "csrf_token": session.csrf if session is not None else anonymous_csrf,
        }

    @app.post("/api/auth/logout")
    async def logout(response: Response, session: SessionDep) -> dict[str, bool]:
        if session is None:
            raise Problem(409, "authentication_disabled", "Login is disabled for this deployment")
        await app.state.auth.logout(session)
        response.delete_cookie(COOKIE, secure=settings.secure, httponly=True, samesite="strict")
        return {"ok": True}

    @app.get("/api/config", response_model=PublicConfig)
    async def configuration(session: SessionDep) -> dict[str, Any]:
        return await store.public_config()

    @app.get("/api/export/today")
    async def export_today(session: SessionDep, date: str | None = None) -> dict[str, Any]:
        config = await store.config()
        try:
            result = await export_report.today(config, date)
        except KrakenError as exc:
            raise Problem(
                422 if exc.code == "export_invalid_date" else 503,
                exc.code,
                f"Export data unavailable: {exc.code.replace('_', ' ')}",
            ) from exc
        if (await store.config())["revision"] != config["revision"]:
            raise Problem(409, "config_conflict", "Settings changed while loading export data")
        return result

    @app.get("/api/export/history")
    async def export_history(
        session: SessionDep,
        start: Annotated[str, Query(alias="from")],
        to: str,
        device_id: str,
    ) -> dict[str, Any]:
        try:
            left, right = bounds(start, to)
            if right - left > 31 * DAY_US:
                raise ValueError("Export history is limited to 31 days")
        except (ValueError, OverflowError) as exc:
            raise Problem(422, "invalid_export_range", str(exc)) from exc
        config = await store.config()
        if not config["active_device_id"] or device_id != config["active_device_id"]:
            raise Problem(
                422, "export_meter_mismatch", "Export is available for the active meter only"
            )
        async with store.read() as conn:
            async with conn.execute(
                "SELECT e.source,e.meter FROM export_tracking e JOIN battery_savings b "
                "ON e.source=b.source AND e.start_us=b.start_us WHERE e.singleton=1"
            ) as cur:
                tracked = await cur.fetchone()
            if tracked is not None and tracked["source"] == tariff_source(
                config["account_number"] or "", config["active_device_id"] or ""
            ):
                async with conn.execute(
                    "SELECT start_us,energy_kwh FROM export_intervals WHERE source=? AND meter=? "
                    "AND start_us<? AND start_us+?>? ORDER BY start_us",
                    (tracked["source"], tracked["meter"], right, 1_800_000_000, left),
                ) as cur:
                    slots = [
                        {
                            "from": iso(row["start_us"]),
                            "to": iso(row["start_us"] + 1_800_000_000),
                            "energy_kwh": float(row["energy_kwh"]),
                        }
                        async for row in cur
                    ]
            else:
                slots = None
        if slots is None:
            try:
                slots = await export_report.history(config, left, right)
            except KrakenError as exc:
                raise Problem(
                    503, exc.code, f"Export data unavailable: {exc.code.replace('_', ' ')}"
                ) from exc
        if (await store.config())["revision"] != config["revision"]:
            raise Problem(409, "config_conflict", "Settings changed while loading export data")
        return {"from": iso(left), "to": iso(right), "slots": slots}

    @app.get("/api/diagnostics")
    async def diagnostics_history(
        session: SessionDep,
        before: Annotated[int | None, Query(ge=1)] = None,
        limit: Annotated[int, Query(ge=1, le=100)] = 100,
    ) -> dict[str, Any]:
        return await cast(Diagnostics, app.state.diagnostics).results(before, limit)

    @app.post("/api/config", response_model=PublicConfig)
    async def configure(data: ConfigUpdate, session: SessionDep) -> dict[str, Any]:
        try:
            await store.save_config(data)
        except Conflict as exc:
            raise Problem(409, "config_conflict", str(exc)) from exc
        except ValueError as exc:
            raise Problem(422, "invalid_config", str(exc)) from exc
        await poller.reconfigure()
        await ev_collector.reconfigure()
        ev_recovery.reconfigure()
        await tariff_pricing.reconfigure()
        battery_collector.reconfigure()
        battery_recovery.reconfigure()
        export_collector.reconfigure()
        return await store.public_config()

    @app.get("/api/home-assistant/recovery")
    async def ev_recovery_status(session: SessionDep) -> dict[str, Any]:
        config = await store.config()
        return {
            "enabled": bool(config["home_assistant_enabled"]),
            "config_revision": config["revision"],
            "recovery": await ev_recovery.status(config),
        }

    @app.post("/api/home-assistant/recovery", status_code=202)
    async def request_ev_recovery(data: EVRecoveryRequest, session: SessionDep) -> dict[str, Any]:
        try:
            start, end = bounds(data.from_, data.to)
            if (await store.capacity())["storage_paused"]:
                raise StoragePressure("Storage capacity exhausted")
            return await ev_recovery.request(start, end, data.expected_revision)
        except Conflict as exc:
            raise Problem(409, "config_conflict", str(exc)) from exc
        except (ValueError, OverflowError) as exc:
            raise Problem(422, "invalid_ev_recovery_range", str(exc)) from exc
        except StoragePressure as exc:
            raise Problem(507, "storage_limit_reached", str(exc)) from exc

    @app.get("/api/battery")
    async def battery_data(
        session: SessionDep,
        start: Annotated[str | None, Query(alias="from")] = None,
        to: str | None = None,
    ) -> dict[str, Any]:
        at = now_us()
        try:
            if (start is None) != (to is None):
                raise ValueError("Supply both from and to for battery history")
            left, right = (
                bounds(start, to) if start is not None and to is not None else (at - DAY_US, at)
            )
            if right - left > 31 * DAY_US:
                raise ValueError("Battery history ranges are limited to 31 days")
        except (ValueError, OverflowError) as exc:
            raise Problem(422, "invalid_battery_range", str(exc)) from exc
        config = await store.config()
        serial = config["foxess_serial"]
        rows: list[dict[str, Any]] = []
        latest: dict[str, Any] | None = None
        retained_from = max(0, at - store.policy.raw_days * DAY_US)
        truncated = False

        def public_row(row: aiosqlite.Row) -> dict[str, Any]:
            return {
                "read_at": iso(row["at_us"]),
                **{
                    name: row[name]
                    for name in ("soc_pct", "charge_w", "discharge_w", "export_w", "import_w")
                },
            }

        if serial:
            async with store.read() as conn:
                async with conn.execute(
                    "SELECT at_us,soc_pct,charge_w,discharge_w,export_w,import_w "
                    "FROM battery_readings WHERE serial=? AND at_us>=? AND at_us<? "
                    "ORDER BY at_us DESC LIMIT 5001",
                    (serial, max(left, retained_from), right),
                ) as cursor:
                    result = list(await cursor.fetchall())
                truncated = len(result) > 5000
                rows = [public_row(row) for row in reversed(result[:5000])]
                async with conn.execute(
                    "SELECT at_us,soc_pct,charge_w,discharge_w,export_w,import_w "
                    "FROM battery_readings WHERE serial=? AND at_us>=? "
                    "ORDER BY at_us DESC LIMIT 1",
                    (serial, retained_from),
                ) as cursor:
                    latest_row = await cursor.fetchone()
                    latest = public_row(latest_row) if latest_row else None
        return {
            "enabled": bool(config["foxess_enabled"]),
            "config_revision": config["revision"],
            "health": dict(battery_collector.health),
            "from": iso(left),
            "to": iso(right),
            "retained_from": iso(retained_from),
            "truncated": truncated,
            "latest": latest,
            "readings": rows,
            "recovery": await battery_recovery.status(serial),
        }

    @app.get("/api/battery/savings")
    async def battery_savings(session: SessionDep) -> dict[str, Any]:
        return await battery_savings_status(store)

    @app.post("/api/battery/savings")
    async def save_battery_savings(
        data: BatterySavingsUpdate, session: SessionDep
    ) -> dict[str, Any]:
        async with store.write() as conn:
            config = dict(await one(conn, "SELECT * FROM app_config WHERE singleton=1"))
            if config["revision"] != data.expected_revision:
                raise Problem(409, "config_conflict", "Settings changed; reload before saving")
            if not all(
                config[key]
                for key in (
                    "foxess_enabled",
                    "foxess_serial",
                    "tariff_pricing_enabled",
                    "account_number",
                    "active_device_id",
                )
            ):
                raise Problem(
                    422,
                    "missing_battery_savings_config",
                    "Enable FoxESS collection and tariff pricing for a saved account and meter first",
                )
            async with conn.execute("SELECT * FROM battery_savings WHERE singleton=1") as cur:
                row = await cur.fetchone()
            investment = int(data.investment_gbp * 100)
            opening = int(data.opening_gbp * 100)
            start = timestamp_us(
                datetime.combine(
                    data.start_date, time.min, tzinfo=ZoneInfo("Europe/London")
                ).isoformat()
            )
            if start > now_us():
                raise Problem(
                    422, "invalid_battery_start", "Battery start date cannot be in the future"
                )
            if row is not None and data.reset:
                await conn.execute("DELETE FROM battery_savings WHERE singleton=1")
                await conn.execute("DELETE FROM export_tracking WHERE singleton=1")
                row = None
            if row is not None:
                if not battery_savings_matches(dict(row), config):
                    raise Problem(
                        409,
                        "battery_savings_source_changed",
                        "The saved battery or meter differs from the savings tracker",
                    )
                if (
                    row["accounting_version"] != 2
                    or row["start_us"] != start
                    or Decimal(row["capacity_kwh"]) != data.capacity_kwh
                    or Decimal(row["efficiency_pct"]) != data.efficiency_pct
                ):
                    raise Problem(
                        409,
                        "battery_savings_reset_required",
                        "Restart savings tracking to change the start date, capacity or efficiency "
                        "or to switch from the old accounting method.",
                    )
                await conn.execute(
                    "UPDATE battery_savings SET investment_pence=?,opening_pence=?,"
                    "include_export=COALESCE(?,include_export) WHERE singleton=1",
                    (investment, opening, data.include_export),
                )
            else:
                await conn.execute(
                    "INSERT INTO battery_savings"
                    "(singleton,serial,source,start_us,cursor_us,investment_pence,opening_pence,"
                    "accounting_version,capacity_kwh,efficiency_pct,export_cost_incomplete,include_export) "
                    "VALUES(1,?,?,?,?,?,?,2,?,?,0,?)",
                    (
                        config["foxess_serial"],
                        tariff_source(config["account_number"], config["active_device_id"]),
                        start,
                        start,
                        investment,
                        opening,
                        str(data.capacity_kwh),
                        str(data.efficiency_pct),
                        int(bool(data.include_export)),
                    ),
                )
        export_collector.reconfigure()
        return await battery_savings_status(store)

    @app.get("/api/battery/recovery")
    async def battery_recovery_status(session: SessionDep) -> dict[str, Any]:
        config = await store.config()
        return {
            "enabled": bool(config["foxess_enabled"]),
            "config_revision": config["revision"],
            "recovery": await battery_recovery.status(config["foxess_serial"]),
        }

    @app.post("/api/battery/recovery", status_code=202)
    async def request_battery_recovery(
        data: BatteryRecoveryRequest, session: SessionDep
    ) -> dict[str, Any]:
        try:
            start, end = bounds(data.from_, data.to)
            if (await store.capacity())["storage_paused"]:
                raise StoragePressure("Storage capacity exhausted")
            return await battery_recovery.request(start, end, data.expected_revision)
        except Conflict as exc:
            raise Problem(409, "config_conflict", str(exc)) from exc
        except (ValueError, OverflowError) as exc:
            raise Problem(422, "invalid_battery_recovery_range", str(exc)) from exc
        except StoragePressure as exc:
            raise Problem(507, "storage_limit_reached", str(exc)) from exc

    @app.get("/api/tariff", response_model=TariffStatus)
    async def tariff_status(
        session: SessionDep,
        start: Annotated[str | None, Query(alias="from")] = None,
        to: str | None = None,
        device_id: str | None = None,
    ) -> dict[str, Any]:
        try:
            if (start is None) != (to is None):
                raise ValueError("Supply both from and to for historical tariff indicators")
            interval = bounds(start, to) if start is not None and to is not None else None
        except ValueError as exc:
            raise Problem(422, "invalid_tariff_range", str(exc)) from exc
        return await tariff_pricing.status(interval, device_id)

    @app.post("/api/recovery", response_model=RecoveryStatus, status_code=202)
    async def request_recovery(data: RecoveryRequest, session: SessionDep) -> dict[str, Any]:
        nonlocal next_recovery_request
        if recovery_request_lock.locked():
            raise Problem(429, "recovery_busy", "A historical recovery request is being saved", 1)
        async with recovery_request_lock:
            remaining = next_recovery_request - asyncio.get_running_loop().time()
            if remaining > 0:
                raise Problem(
                    429,
                    "recovery_throttled",
                    "Recovery was requested recently",
                    math.ceil(remaining),
                )
            try:
                start, end = bounds(data.from_, data.to)
                if (await store.capacity())["storage_paused"]:
                    raise StoragePressure("Storage capacity exhausted")
                result = await store.request_recovery(
                    data.device_id, start, end, data.expected_revision
                )
            except Conflict as exc:
                raise Problem(409, "config_conflict", str(exc)) from exc
            except ValueError as exc:
                raise Problem(422, "invalid_recovery_range", str(exc)) from exc
            except StoragePressure as exc:
                raise Problem(507, "storage_limit_reached", str(exc)) from exc
            next_recovery_request = asyncio.get_running_loop().time() + 60
            await poller.reconfigure()
            return result

    @app.post("/api/tariff/refresh", response_model=TariffStatus)
    async def refresh_tariff(data: TariffRefresh, session: SessionDep) -> dict[str, Any]:
        try:
            await tariff_pricing.refresh(data.expected_revision)
        except Conflict as exc:
            raise Problem(409, "config_conflict", str(exc)) from exc
        except ValueError as exc:
            raise Problem(422, "missing_tariff_config", str(exc)) from exc
        except StoragePressure as exc:
            raise Problem(507, "storage_limit_reached", str(exc)) from exc
        except KrakenError as exc:
            throttled = exc.code in (
                "tariff_refresh_busy",
                "tariff_refresh_throttled",
                "rate_limited",
            )
            raise Problem(
                429 if throttled else 503 if exc.retryable else 422,
                exc.code,
                f"Octopus tariff pricing refresh failed: {exc.code.replace('_', ' ')}",
                math.ceil(exc.delay) if exc.delay else None,
            ) from exc
        return await tariff_pricing.status()

    @app.post("/api/home-assistant/test", response_model=HomeAssistantConnectivity)
    async def test_home_assistant(data: HomeAssistantTest, session: SessionDep) -> dict[str, Any]:
        nonlocal next_test
        if test_lock.locked():
            raise Problem(429, "test_busy", "A connectivity test is already running", 30)
        async with test_lock:
            at = asyncio.get_running_loop().time()
            if next_test > at:
                raise Problem(
                    429,
                    "test_throttled",
                    "Please wait before another connectivity test",
                    math.ceil(next_test - at),
                )
            config = await store.config()
            for field in data.model_fields_set:
                value = getattr(data, field)
                config[field] = (
                    value.get_secret_value()
                    if field == "home_assistant_token" and value is not None
                    else value
                )
            if not all(
                config[x]
                for x in ("home_assistant_url", "home_assistant_token", "home_assistant_entity")
            ):
                raise Problem(
                    422,
                    "missing_home_assistant_config",
                    "Home Assistant URL, token and power entity are required",
                )
            next_test = at + 45
            try:
                latest = await home_assistant.latest(config)
                end = now_us()
                intervals = await home_assistant.history(config, max(0, end - 180_000_000), end)
                available = any(row.power_mw is not None for row in intervals)
                warnings = []
                if not latest["fresh"]:
                    warnings.append(
                        "Power is unavailable or not reported within the last two minutes"
                    )
                if not available:
                    warnings.append("No usable recent power history; check Home Assistant Recorder")
                return {**latest, "history_available": available, "warnings": warnings}
            except HomeAssistantError as exc:
                if exc.code == "home_assistant_freshness_access_denied":
                    raise Problem(
                        422,
                        exc.code,
                        "Home Assistant denied the freshness check; verify the token and "
                        "administrator access, then save settings",
                    ) from exc
                raise Problem(
                    503 if exc.retryable else 422,
                    exc.code,
                    "Home Assistant connectivity test failed",
                ) from exc

    @app.post("/api/config/test", response_model=Connectivity)
    async def test_config(data: TestConfig, session: SessionDep) -> dict[str, Any]:
        nonlocal next_test
        if test_lock.locked():
            raise Problem(429, "test_busy", "A connectivity test is already running", 30)
        async with test_lock:
            remaining = next_test - asyncio.get_running_loop().time()
            if remaining > 0:
                raise Problem(
                    429,
                    "test_throttled",
                    "Please wait before another connectivity test",
                    math.ceil(remaining),
                )
            saved = await store.config()
            key = data.api_key.get_secret_value() if data.api_key else saved["octopus_api_key"]
            account = (
                data.account_number
                if "account_number" in data.model_fields_set
                else saved["account_number"]
            )
            device = (
                data.active_device_id
                if "active_device_id" in data.model_fields_set
                else saved["active_device_id"]
            )
            if not key or not account:
                raise Problem(422, "missing_credentials", "An API key and account are required")
            start = asyncio.get_running_loop().time()
            next_test = start + 45
            try:
                candidates = await kraken.devices(key, account)
                if device and device not in [x["device_id"] for x in candidates]:
                    raise Problem(
                        422, "wrong_device", "Selected device is not in this electricity account"
                    )
                rows = (
                    await kraken.telemetry(key, device, iso(now_us() - 180_000_000), iso(now_us()))
                    if device
                    else []
                )
                try:
                    samples = [Reading.from_kraken(row, now_us()) for row in rows]
                except ValueError as exc:
                    raise Problem(
                        502, "invalid_telemetry", "Octopus returned malformed telemetry"
                    ) from exc
                latest = max(samples, key=lambda row: row.read_at_us) if samples else None
                available = latest is not None and latest.demand_mw is not None
                warnings = [] if available else ["Select a meter or check recent usable telemetry"]
                if latest and now_us() - latest.read_at_us > 135_000_000:
                    warnings.append("The latest source reading is stale")
                if (
                    saved["polling_enabled"]
                    and key == saved["octopus_api_key"]
                    and account == saved["account_number"]
                    and device == saved["active_device_id"]
                ):
                    await poller.reconfigure()
                result = {
                    "ok": bool(device),
                    "authenticated": True,
                    "device_accessible": bool(device),
                    "selection_required": not bool(device),
                    "telemetry_available": available,
                    "latest_read_at": latest.read_at if latest else None,
                    "latency_ms": round((asyncio.get_running_loop().time() - start) * 1000),
                    "devices": candidates,
                    "warnings": warnings,
                }
                return result
            except KrakenError as exc:
                status = 429 if exc.code == "rate_limited" else 503 if exc.retryable else 422
                raise Problem(
                    status,
                    exc.code,
                    "Octopus connectivity test failed",
                    math.ceil(exc.delay) if exc.delay else None,
                ) from exc

    async def subscription(
        request: Request, session: SessionDep
    ) -> AsyncIterator[asyncio.Queue[tuple[str, dict[str, Any]]]]:
        try:
            queue = hub.subscribe()
        except OverflowError as exc:
            raise Problem(429, "stream_limit", str(exc), 30) from exc
        try:
            yield queue
        finally:
            hub.clients.discard(queue)

    @app.get("/api/telemetry/live", response_class=EventSourceResponse)
    async def live(
        request: Request,
        queue: Annotated[asyncio.Queue[tuple[str, dict[str, Any]]], Depends(subscription)],
    ) -> AsyncIterator[ServerSentEvent]:
        while not settings.auth_required or current_session(request) is not None:
            try:
                event_id, snapshot = await asyncio.wait_for(queue.get(), 15)
                if settings.auth_required and current_session(request) is None:
                    return
                yield ServerSentEvent(
                    event="snapshot",
                    id=event_id,
                    retry=5000,
                    data=Snapshot.model_validate(snapshot),
                )
            except TimeoutError:
                yield ServerSentEvent(comment="session heartbeat")

    async def analytical(operation: Callable[[], Awaitable[dict[str, Any]]]) -> dict[str, Any]:
        try:
            async with asyncio.timeout(1):
                await analysis_lock.acquire()
        except TimeoutError as exc:
            raise Problem(503, "analytics_busy", "Another analytical query is running", 2) from exc
        try:
            async with asyncio.timeout(10):
                return await operation()
        except (ValueError, LookupError, ZoneInfoNotFoundError) as exc:
            raise Problem(422, "invalid_range", str(exc)) from exc
        except Rebuilding as exc:
            raise Problem(503, "analytics_rebuilding", str(exc), 5) from exc
        except TimeoutError as exc:
            raise Problem(504, "analytics_timeout", "Try a shorter historical range") from exc
        finally:
            analysis_lock.release()

    @app.get("/api/analytics/summary", response_model=Summary)
    async def summary(
        session: SessionDep,
        start: Annotated[str, Query(alias="from")],
        to: str,
        timezone: str = "Europe/London",
        device_id: str | None = None,
        exclude_ev: bool = False,
    ) -> dict[str, Any]:
        async def operation() -> dict[str, Any]:
            a, b = bounds(start, to)
            return await analytics.summary(a, b, timezone, device_id, exclude_ev)

        return await analytical(operation)

    @app.get("/api/analytics/history", response_model=History)
    async def history(
        session: SessionDep,
        start: Annotated[str, Query(alias="from")],
        to: str,
        interval: str = "auto",
        max_points: int = 1500,
        device_id: str | None = None,
        exclude_ev: bool = False,
    ) -> dict[str, Any]:
        async def operation() -> dict[str, Any]:
            a, b = bounds(start, to)
            return await analytics.history(a, b, interval, max_points, device_id, exclude_ev)

        return await analytical(operation)

    @app.get("/api/analytics/daily-peaks", response_model=DailyPeaks)
    async def daily_peaks(
        session: SessionDep,
        to: str,
        timezone: str = "Europe/London",
        device_id: str | None = None,
        exclude_ev: bool = False,
    ) -> dict[str, Any]:
        async def operation() -> dict[str, Any]:
            end = timestamp_us(to)
            return await analytics.daily_peaks(end, timezone, device_id, exclude_ev)

        return await analytical(operation)

    @app.get("/api/analytics/day", response_model=DayAnalysis)
    async def day_analysis(
        session: SessionDep,
        date: str,
        timezone: str = "Europe/London",
        device_id: str | None = None,
        exclude_ev: bool = False,
    ) -> dict[str, Any]:
        return await analytical(
            lambda: daily_analysis(analytics, tariff_pricing, date, timezone, device_id, exclude_ev)
        )

    @app.get("/api/openapi.json")
    async def openapi(session: SessionDep) -> dict[str, Any]:
        return app.openapi()

    @app.get("/api/storage")
    async def storage_status(session: SessionDep, device_id: str | None = None) -> dict[str, Any]:
        config = await store.config()
        device = device_id or config["active_device_id"]
        async with store.read() as conn:
            retained = await store.retention(conn, device) if device else None
            async with conn.execute(
                "SELECT start_us,end_us,reason FROM recovery_gaps WHERE device_id=? "
                "ORDER BY start_us DESC LIMIT 100",
                (device,),
            ) as cur:
                gaps = [dict(row) for row in await cur.fetchall()]
        return {
            "policy": asdict(store.policy),
            "capacity": await store.capacity(),
            "retention": retained,
            "recovery": await store.recovery_health(device),
            "gaps": gaps,
        }

    @app.get("/healthz")
    async def health() -> dict[str, bool]:
        if app.state.fatal:
            raise Problem(503, "worker_failed", "A background worker stopped")
        return {"ok": True}

    @app.get("/readyz")
    async def ready() -> dict[str, bool]:
        if app.state.fatal:
            raise Problem(503, "worker_failed", "A background worker stopped")
        async with store.read() as conn:
            await one(conn, "SELECT 1")
        return {"ok": True}

    if (settings.static / "assets").is_dir():
        app.mount("/assets", StaticFiles(directory=settings.static / "assets"), name="assets")

    @app.get("/", include_in_schema=False)
    async def index() -> FileResponse:
        if not (settings.static / "index.html").is_file():
            raise Problem(
                503, "frontend_not_built", "Build the frontend before starting the server"
            )
        return FileResponse(settings.static / "index.html", headers={"Cache-Control": "no-cache"})

    return app


def run() -> None:
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings.from_env()
    if not settings.secure:
        log.warning(
            "HTTP mode enabled: browser credentials and sessions are unencrypted. "
            "Restrict access to a trusted network; do not expose this port publicly."
        )
    app = create_app(settings)
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="0.0.0.0",
            port=8443,
            workers=1,
            http="h11",
            proxy_headers=False,
            ssl_certfile=str(settings.certificate) if settings.certificate else None,
            ssl_keyfile=str(settings.private_key) if settings.private_key else None,
            limit_concurrency=16,
            backlog=64,
            timeout_keep_alive=5,
            timeout_graceful_shutdown=25,
            access_log=False,
        )
    )
    app.state.stop_server = lambda: setattr(server, "should_exit", True)
    server.run()
    if not server.started or getattr(app.state, "fatal", False):
        raise SystemExit(1)


if __name__ == "__main__":
    run()
