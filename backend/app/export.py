import asyncio
import json
import re
from datetime import date, datetime, time, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from app.kraken import Kraken, KrakenError
from app.models import iso, now_us, timestamp_us
from app.tariffs import HALF_HOUR_US, OctopusTariffs


class ExportReport:
    def __init__(self, client: Kraken) -> None:
        self.client = client
        self.tariffs = OctopusTariffs(client)
        self.lock = asyncio.Lock()

    async def get(self, path: str, key: str, params: dict[str, str] | None = None) -> Any:
        try:
            async with (
                asyncio.timeout(20),
                self.client.http.stream(
                    "GET",
                    f"https://api.octopus.energy/v1/{path}",
                    auth=(key, ""),
                    params=params,
                    follow_redirects=False,
                ) as response,
            ):
                if response.status_code != 200:
                    raise KrakenError("export_supplier_http_error")
                content = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(content) + len(chunk) > 1_048_576:
                        raise KrakenError("export_supplier_response_too_large")
                    content.extend(chunk)
                return json.loads(content, parse_float=Decimal)
        except (httpx.HTTPError, TimeoutError) as exc:
            raise KrakenError("export_supplier_unavailable") from exc
        except (ValueError, UnicodeDecodeError) as exc:
            raise KrakenError("export_supplier_invalid_json") from exc

    async def meter(self, config: dict[str, Any]) -> tuple[str, str, dict[str, Any]]:
        account, key = config["account_number"], config["octopus_api_key"]
        if not account or not key:
            raise KrakenError("export_account_not_configured")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", account):
            raise KrakenError("export_invalid_account")
        data = await self.get(f"accounts/{account}/", key)
        try:
            properties = data["properties"]
            if not isinstance(properties, list) or len(properties) > 100:
                raise ValueError
            points = []
            for prop in properties:
                if not isinstance(prop, dict) or not isinstance(
                    prop.get("electricity_meter_points"), list
                ):
                    raise ValueError
                for point in prop["electricity_meter_points"]:
                    if not isinstance(point, dict):
                        raise ValueError
                    if point.get("is_export") is True:
                        points.append(point)
            if len(points) != 1:
                raise KrakenError("export_meter_not_found_or_ambiguous")
            point = points[0]
            mpan, meters = point["mpan"], point["meters"]
            if (
                not isinstance(mpan, str)
                or not re.fullmatch(r"\d{13}", mpan)
                or not isinstance(meters, list)
                or len(meters) != 1
            ):
                raise KrakenError("export_meter_not_found_or_ambiguous")
            serial = meters[0]["serial_number"]
            if not isinstance(serial, str) or not re.fullmatch(r"[A-Za-z0-9-]{1,64}", serial):
                raise ValueError
        except (KeyError, TypeError, ValueError) as exc:
            raise KrakenError("export_supplier_invalid_account") from exc
        return mpan, serial, point

    async def history(self, config: dict[str, Any], start: int, end: int) -> list[dict[str, Any]]:
        async with self.lock:
            mpan, serial, _ = await self.meter(config)
            key = config["octopus_api_key"]
            result: dict[int, tuple[int, Decimal]] = {}
            left = start // HALF_HOUR_US * HALF_HOUR_US
            for page in range(1, 4):
                readings = await self.get(
                    f"electricity-meter-points/{mpan}/meters/{serial}/consumption/",
                    key,
                    {
                        "period_from": iso(left),
                        "period_to": iso(end),
                        "page_size": "1500",
                        "page": str(page),
                        "order_by": "period",
                    },
                )
                try:
                    rows, next_page = readings["results"], readings["next"]
                    if (
                        not isinstance(rows, list)
                        or len(rows) > 1500
                        or (next_page is not None and not isinstance(next_page, str))
                    ):
                        raise ValueError
                    for row in rows:
                        a, b = (
                            timestamp_us(row["interval_start"]),
                            timestamp_us(row["interval_end"]),
                        )
                        value = Decimal(str(row["consumption"]))
                        if (
                            isinstance(row["consumption"], bool)
                            or not value.is_finite()
                            or not 0 <= value <= 1000
                            or b - a != HALF_HOUR_US
                            or a % HALF_HOUR_US
                            or a in result
                        ):
                            raise ValueError
                        if a < end and b > start and b <= now_us():
                            result[a] = (b, value)
                except (KeyError, TypeError, ValueError, OverflowError, InvalidOperation) as exc:
                    raise KrakenError("export_supplier_invalid_readings") from exc
                if next_page is None:
                    return [
                        {"from": iso(a), "to": iso(b), "energy_kwh": float(value)}
                        for a, (b, value) in sorted(result.items())
                    ]
            raise KrakenError("export_supplier_pagination_limit")

    async def today(
        self, config: dict[str, Any], requested_date: str | None = None, *, tracking: bool = False
    ) -> dict[str, Any]:
        account, key = config["account_number"], config["octopus_api_key"]
        if not account or not key:
            raise KrakenError("export_account_not_configured")
        if not re.fullmatch(r"[A-Za-z0-9-]{1,64}", account):
            raise KrakenError("export_invalid_account")
        zone = ZoneInfo(config["display_timezone"])
        today = datetime.now(zone).date()
        if requested_date is None:
            day = today
        else:
            try:
                if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", requested_date):
                    raise ValueError
                day = date.fromisoformat(requested_date)
                if day.year < 1970 or day > today:
                    raise ValueError
            except ValueError as exc:
                raise KrakenError("export_invalid_date") from exc
        start = timestamp_us(datetime.combine(day, time.min, zone).isoformat())
        end = timestamp_us(datetime.combine(day + timedelta(days=1), time.min, zone).isoformat())
        if start % HALF_HOUR_US or end % HALF_HOUR_US:
            raise KrakenError("export_timezone_not_aligned")
        async with self.lock:
            mpan, serial, point = await self.meter(config)
            try:
                agreements = point["agreements"]
                if not isinstance(agreements, list) or len(agreements) > 100:
                    raise ValueError
            except (KeyError, TypeError, ValueError) as exc:
                raise KrakenError("export_supplier_invalid_account") from exc
            readings = await self.get(
                f"electricity-meter-points/{mpan}/meters/{serial}/consumption/",
                key,
                {"period_from": iso(start), "period_to": iso(end), "page_size": "100"},
            )
            try:
                rows = readings["results"]
                if not isinstance(rows, list) or len(rows) > 100 or readings["next"] is not None:
                    raise ValueError
                slots: dict[int, tuple[int, Decimal]] = {}
                for row in rows:
                    a, b = timestamp_us(row["interval_start"]), timestamp_us(row["interval_end"])
                    value = Decimal(str(row["consumption"]))
                    if (
                        isinstance(row["consumption"], bool)
                        or not value.is_finite()
                        or not 0 <= value <= 1000
                        or b - a != HALF_HOUR_US
                        or a % HALF_HOUR_US
                        or a in slots
                    ):
                        raise ValueError
                    if start <= a and b <= end and b <= now_us():
                        slots[a] = (b, value)
            except (KeyError, TypeError, ValueError, OverflowError, InvalidOperation) as exc:
                raise KrakenError("export_supplier_invalid_readings") from exc

            prices: list[tuple[int, int, Decimal]] = []
            pricing_error = False
            try:
                for agreement in agreements:
                    code = agreement["tariff_code"]
                    match = re.fullmatch(r"E-1R-([A-Z0-9][A-Z0-9-]{0,99})-[A-P]", code)
                    if not match:
                        raise ValueError
                    a = max(start, timestamp_us(agreement["valid_from"]))
                    b = (
                        min(end, timestamp_us(agreement["valid_to"]))
                        if agreement["valid_to"]
                        else end
                    )
                    if a < b:
                        prices.extend(
                            (rate.start, rate.end, rate.pence_per_kwh)
                            for rate in await self.tariffs.rates(match[1], code, "STANDARD", a, b)
                        )
            except (KeyError, TypeError, ValueError, OverflowError, KrakenError):
                prices, pricing_error = [], True
            result = []
            total_value = Decimal(0)
            unpriced = False
            for a, (b, energy) in sorted(slots.items()):
                if not energy and not tracking:
                    continue
                matches = [price for left, right, price in prices if left <= a and b <= right]
                price = matches[0] if len(matches) == 1 else None
                if price is None:
                    unpriced = True
                else:
                    total_value += energy * price / 100
                result.append(
                    {
                        "from": iso(a),
                        "to": iso(b),
                        "energy_kwh": float(energy),
                        "rate_pence_per_kwh": float(price) if price is not None else None,
                        "value_gbp": float(energy * price / 100) if price is not None else None,
                    }
                )
            report = {
                "date": day.isoformat(),
                "timezone": zone.key,
                "available_slots": len(slots),
                "expected_slots": max(
                    0, min((now_us() - start) // HALF_HOUR_US, (end - start) // HALF_HOUR_US)
                ),
                "energy_kwh": (
                    float(sum((energy for _, energy in slots.values()), Decimal(0)))
                    if slots
                    else None
                ),
                "value_gbp": float(total_value) if slots and not unpriced else None,
                "pricing_error": pricing_error,
                "slots": result,
            }
            if tracking:
                report["meter"] = f"{mpan}:{serial}"
            return report
