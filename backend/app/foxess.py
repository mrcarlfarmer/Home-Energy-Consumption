import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.kraken import KrakenError, retry_after
from app.models import EPOCH, iso, now_us

REALTIME_PATH = "/op/v1/device/real/query"
HISTORY_PATH = "/op/v0/device/history/query"
VARIABLES = ("SoC", "batChargePower", "batDischargePower", "feedinPower", "gridConsumptionPower")
MAX_HISTORY_POINTS = 20_000
DAY_US = 86_400_000_000


class FoxESSError(Exception):
    def __init__(self, code: str, *, retryable: bool = False, delay: float = 0) -> None:
        super().__init__(code)
        self.code, self.retryable, self.delay = code, retryable, delay


@dataclass(frozen=True)
class BatteryReading:
    at_us: int
    soc: float | None
    charge_w: float | None
    discharge_w: float | None
    export_w: float | None
    import_w: float | None


def parse_time(value: object, *, naive_utc: bool = False) -> int:
    if not isinstance(value, str):
        raise FoxESSError("foxess_invalid_timestamp")
    # FoxESS uses strings such as "2026-04-07 10:44:04 BST+0100".
    match = re.fullmatch(r"(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d)\s+[A-Za-z]+([+-]\d{4})", value)
    try:
        if match:
            dt = datetime.strptime(match.group(1) + match.group(2), "%Y-%m-%d %H:%M:%S%z")
        else:
            dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                if not naive_utc:
                    raise ValueError("Missing UTC offset")
                dt = dt.replace(tzinfo=UTC)
        delta = dt.astimezone(UTC) - EPOCH
        at = (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds
    except (ValueError, OverflowError, OSError) as exc:
        raise FoxESSError("foxess_invalid_timestamp") from exc
    if at < 0 or at > now_us() + 60_000_000:
        raise FoxESSError("foxess_invalid_timestamp")
    return at


def measurement(name: str, value: object, unit: object) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise FoxESSError("foxess_invalid_measurement")
    if (name == "SoC" and unit != "%") or (name != "SoC" and unit not in ("W", "kW")):
        raise FoxESSError("foxess_invalid_unit")
    try:
        number = Decimal(str(value))
        if not number.is_finite() or number < 0 or number > (100 if name == "SoC" else 200_000):
            raise ValueError("Out of range")
        if name != "SoC" and unit == "kW":
            number *= 1000
        if name != "SoC" and number > 200_000:
            raise ValueError("Out of range")
    except (InvalidOperation, ValueError) as exc:
        raise FoxESSError("foxess_invalid_measurement") from exc
    return float(number)


def reading_from_values(at: int, values: dict[str, float | None]) -> BatteryReading:
    return BatteryReading(
        at,
        values.get("SoC"),
        values.get("batChargePower"),
        values.get("batDischargePower"),
        values.get("feedinPower"),
        values.get("gridConsumptionPower"),
    )


def parse_reading(result: object, serial: str) -> BatteryReading:
    if not isinstance(result, list) or len(result) != 1 or not isinstance(result[0], dict):
        raise FoxESSError("foxess_invalid_response")
    device = result[0]
    if device.get("deviceSN", device.get("sn")) != serial:
        raise FoxESSError("foxess_device_mismatch")
    at = parse_time(device.get("time"))
    rows = device.get("datas")
    if not isinstance(rows, list) or len(rows) > 100:
        raise FoxESSError("foxess_invalid_response")
    values: dict[str, float | None] = {}
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            raise FoxESSError("foxess_invalid_response")
        name = row.get("variable")
        if name not in VARIABLES:
            continue
        if name in seen:
            raise FoxESSError("foxess_invalid_response")
        seen.add(name)
        value = measurement(name, row.get("value"), row.get("unit"))
        if value is not None:
            values[name] = value
    if not values:
        raise FoxESSError("foxess_no_measurements", retryable=True)
    return reading_from_values(at, values)


def parse_history(result: object, serial: str, start: int, end: int) -> list[BatteryReading]:
    if not isinstance(result, list) or len(result) > 1:
        raise FoxESSError("foxess_invalid_history")
    if not result:
        return []
    device = result[0]
    if not isinstance(device, dict) or device.get("deviceSN", device.get("sn")) != serial:
        raise FoxESSError("foxess_device_mismatch")
    blocks = device.get("datas")
    if not isinstance(blocks, list) or len(blocks) > 100:
        raise FoxESSError("foxess_invalid_history")
    points: dict[int, dict[str, float | None]] = {}
    seen: set[str] = set()
    count = 0
    for block in blocks:
        if not isinstance(block, dict):
            raise FoxESSError("foxess_invalid_history")
        name = block.get("variable")
        if name not in VARIABLES:
            continue
        if name in seen:
            raise FoxESSError("foxess_invalid_history")
        seen.add(name)
        data = block.get("data")
        if not isinstance(data, list):
            raise FoxESSError("foxess_invalid_history")
        count += len(data)
        if count > MAX_HISTORY_POINTS:
            raise FoxESSError("foxess_response_too_large")
        for point in data:
            if not isinstance(point, dict):
                raise FoxESSError("foxess_invalid_history")
            at = parse_time(point.get("time"), naive_utc=True)
            # The API may include the right endpoint, but stored ranges are half-open.
            if at == end:
                continue
            if not start <= at < end:
                raise FoxESSError("foxess_history_outside_range")
            value = measurement(name, point.get("value"), block.get("unit"))
            values = points.setdefault(at, {})
            if name in values:
                raise FoxESSError("foxess_invalid_history")
            values[name] = value
    return [
        reading_from_values(at, values)
        for at, values in sorted(points.items())
        if any(value is not None for value in values.values())
    ]


class FoxESS:
    def __init__(self, http: httpx.AsyncClient | None = None) -> None:
        self.http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(20, connect=5),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            follow_redirects=False,
        )
        self.lock = asyncio.Lock()
        self.next_request = 0.0
        self.cooldowns: dict[str, tuple[float, str]] = {}

    async def close(self) -> None:
        await self.http.aclose()

    async def realtime(self, token: str, serial: str) -> BatteryReading:
        result = await self._request(
            token, serial, REALTIME_PATH, {"sns": [serial], "variables": list(VARIABLES)}
        )
        return parse_reading(result, serial)

    async def history(self, token: str, serial: str, start: int, end: int) -> list[BatteryReading]:
        if not 0 <= start < end or end - start > DAY_US:
            raise ValueError("FoxESS history requests must be at most 24 hours")
        begin_ms, end_ms = start // 1000, (end + 999) // 1000
        if end_ms - begin_ms > DAY_US // 1000:
            raise ValueError("FoxESS history range exceeds 24 hours at millisecond precision")
        result = await self._request(
            token,
            serial,
            HISTORY_PATH,
            {"sn": serial, "variables": list(VARIABLES), "begin": begin_ms, "end": end_ms},
        )
        # Millisecond rounding can include a point immediately outside the exact interval.
        readings = parse_history(result, serial, begin_ms * 1000, end_ms * 1000 + 1)
        return [reading for reading in readings if start <= reading.at_us < end]

    async def _request(self, token: str, serial: str, path: str, body: dict[str, Any]) -> Any:
        async with self.lock:
            now = time.monotonic()
            self.cooldowns = {key: value for key, value in self.cooldowns.items() if value[0] > now}
            cooldown = self.cooldowns.get(serial)
            if cooldown:
                raise FoxESSError(cooldown[1], retryable=True, delay=cooldown[0] - now)
            await asyncio.sleep(max(0, self.next_request - time.monotonic()))
            self.next_request = time.monotonic() + 2
            try:
                return await self._send(token, path, body)
            except FoxESSError as exc:
                if exc.retryable and exc.delay > 0:
                    self.cooldowns[serial] = (time.monotonic() + exc.delay, exc.code)
                raise

    async def _send(self, token: str, path: str, body: dict[str, Any]) -> Any:
        timestamp = str(int(time.time() * 1000))
        signed = rf"{path}\r\n{token}\r\n{timestamp}"
        signature = hashlib.md5(signed.encode(), usedforsecurity=False).hexdigest()
        try:
            async with (
                asyncio.timeout(25),
                self.http.stream(
                    "POST",
                    "https://www.foxesscloud.com" + path,
                    headers={
                        "token": token,
                        "timestamp": timestamp,
                        "signature": signature,
                        "lang": "en",
                        "User-Agent": "Home-Energy-Monitor/1.0",
                    },
                    json=body,
                    follow_redirects=False,
                ) as response,
            ):
                if response.status_code in (401, 403):
                    raise FoxESSError("foxess_access_denied")
                if response.status_code == 429 or response.status_code >= 500:
                    try:
                        delay = min(retry_after(response.headers.get("Retry-After")), 365 * 86400)
                    except KrakenError as exc:
                        raise FoxESSError(
                            "foxess_invalid_retry_after", retryable=True, delay=300
                        ) from exc
                    if response.status_code == 429:
                        raise FoxESSError(
                            "foxess_rate_limited", retryable=True, delay=max(60, delay)
                        )
                    raise FoxESSError("foxess_unavailable", retryable=True, delay=delay)
                if response.status_code != 200:
                    raise FoxESSError("foxess_http_error")
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > 1_048_576:
                        raise FoxESSError("foxess_response_too_large")
                    content.extend(chunk)
                try:
                    payload: Any = json.loads(content)
                except (ValueError, UnicodeDecodeError) as exc:
                    raise FoxESSError("foxess_invalid_json") from exc
        except (httpx.HTTPError, TimeoutError) as exc:
            raise FoxESSError("foxess_network_error", retryable=True) from exc
        if not isinstance(payload, dict) or type(payload.get("errno")) is not int:
            raise FoxESSError("foxess_invalid_response")
        code = payload["errno"]
        if code in (41807, 41808, 41809):
            raise FoxESSError("foxess_access_denied")
        if code == 40400:
            raise FoxESSError("foxess_rate_limited", retryable=True, delay=60)
        if code != 0:
            raise FoxESSError("foxess_api_error")
        return payload.get("result")


def public_reading(reading: BatteryReading) -> dict[str, Any]:
    return {
        "read_at": iso(reading.at_us),
        "soc_pct": reading.soc,
        "charge_w": reading.charge_w,
        "discharge_w": reading.discharge_w,
        "export_w": reading.export_w,
        "import_w": reading.import_w,
    }
