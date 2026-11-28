import asyncio
import hashlib
import json
import re
import time
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

from app.models import iso, now_us

REALTIME_PATH = "/op/v1/device/real/query"
VARIABLES = ("SoC", "batChargePower", "batDischargePower", "feedinPower", "gridConsumptionPower")


class FoxESSError(Exception):
    def __init__(self, code: str, *, retryable: bool = False) -> None:
        super().__init__(code)
        self.code, self.retryable = code, retryable


@dataclass(frozen=True)
class BatteryReading:
    at_us: int
    soc: float | None
    charge_w: float | None
    discharge_w: float | None
    export_w: float | None
    import_w: float | None


def parse_time(value: object) -> int:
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
                raise ValueError("Missing UTC offset")
        at = int(dt.timestamp() * 1_000_000)
    except (ValueError, OverflowError, OSError) as exc:
        raise FoxESSError("foxess_invalid_timestamp") from exc
    if at < 0 or at > now_us() + 60_000_000:
        raise FoxESSError("foxess_invalid_timestamp")
    return at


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
    values: dict[str, float] = {}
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
        value = row.get("value")
        if value is None:
            continue
        if isinstance(value, bool):
            raise FoxESSError("foxess_invalid_measurement")
        unit = row.get("unit")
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
        values[name] = float(number)
    if not values:
        raise FoxESSError("foxess_no_measurements", retryable=True)
    return BatteryReading(
        at,
        values.get("SoC"),
        values.get("batChargePower"),
        values.get("batDischargePower"),
        values.get("feedinPower"),
        values.get("gridConsumptionPower"),
    )


class FoxESS:
    def __init__(self, http: httpx.AsyncClient | None = None) -> None:
        self.http = http or httpx.AsyncClient(
            timeout=httpx.Timeout(20, connect=5),
            limits=httpx.Limits(max_connections=1, max_keepalive_connections=1),
            follow_redirects=False,
        )

    async def close(self) -> None:
        await self.http.aclose()

    async def realtime(self, token: str, serial: str) -> BatteryReading:
        timestamp = str(int(time.time() * 1000))
        signed = rf"{REALTIME_PATH}\r\n{token}\r\n{timestamp}"
        signature = hashlib.md5(signed.encode(), usedforsecurity=False).hexdigest()
        try:
            async with (
                asyncio.timeout(25),
                self.http.stream(
                    "POST",
                    "https://www.foxesscloud.com" + REALTIME_PATH,
                    headers={
                        "token": token,
                        "timestamp": timestamp,
                        "signature": signature,
                        "lang": "en",
                        "User-Agent": "Home-Energy-Monitor/1.0",
                    },
                    json={"sns": [serial], "variables": list(VARIABLES)},
                    follow_redirects=False,
                ) as response,
            ):
                if response.status_code in (401, 403):
                    raise FoxESSError("foxess_access_denied")
                if response.status_code == 429 or response.status_code >= 500:
                    raise FoxESSError("foxess_unavailable", retryable=True)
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
            raise FoxESSError("foxess_rate_limited", retryable=True)
        if code != 0:
            raise FoxESSError("foxess_api_error")
        return parse_reading(payload.get("result"), serial)


def public_reading(reading: BatteryReading) -> dict[str, Any]:
    return {
        "read_at": iso(reading.at_us),
        "soc_pct": reading.soc,
        "charge_w": reading.charge_w,
        "discharge_w": reading.discharge_w,
        "export_w": reading.export_w,
        "import_w": reading.import_w,
    }
