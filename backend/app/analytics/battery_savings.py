from dataclasses import dataclass
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import aiosqlite

from app.analytics.effective_rates import effective_rates
from app.db.store import one
from app.models import iso, now_us, tariff_source
from app.storage import DAY_US

if TYPE_CHECKING:
    from app.db.store import Store

MAX_GAP_US = 15 * 60 * 1_000_000
KWH_DIVISOR = Decimal(3_600_000_000_000)


@dataclass
class Totals:
    observed_us: int = 0
    priced_us: int = 0
    charge_kwh: Decimal = Decimal(0)
    discharge_kwh: Decimal = Decimal(0)
    charge_gbp: Decimal = Decimal(0)
    avoided_gbp: Decimal = Decimal(0)

    def add(self, other: "Totals") -> None:
        self.observed_us += other.observed_us
        self.priced_us += other.priced_us
        self.charge_kwh += other.charge_kwh
        self.discharge_kwh += other.discharge_kwh
        self.charge_gbp += other.charge_gbp
        self.avoided_gbp += other.avoided_gbp


def matches(tracker: dict[str, Any], config: dict[str, Any]) -> bool:
    return bool(
        tracker["serial"] == config["foxess_serial"]
        and tracker["source"]
        == tariff_source(config["account_number"] or "", config["active_device_id"] or "")
    )


async def integrate(
    store: "Store",
    conn: aiosqlite.Connection,
    tracker: dict[str, Any],
    config: dict[str, Any],
    end: int,
) -> tuple[Totals, int | None]:
    start = tracker["cursor_us"]
    totals = Totals()
    if end <= start:
        return totals, None
    snapshot = (
        await store.tariff_snapshot(conn, config) if config["tariff_pricing_enabled"] else None
    )
    rates = (
        (
            await effective_rates(
                store, conn, config, config["active_device_id"], start, end, snapshot
            )
        ).rates
        if snapshot
        else []
    )
    index = 0
    previous: aiosqlite.Row | None = None
    last: int | None = None
    async with conn.execute(
        "SELECT at_us,charge_w,discharge_w FROM battery_readings "
        "WHERE serial=? AND at_us>=? AND at_us<=? ORDER BY at_us",
        (tracker["serial"], start, end),
    ) as cur:
        async for right in cur:
            left, previous = previous, right
            if left is None:
                continue
            a, b = left["at_us"], right["at_us"]
            last = int(b)
            if b - a > MAX_GAP_US or any(
                row[field] is None for row in (left, right) for field in ("charge_w", "discharge_w")
            ):
                continue
            duration = b - a
            charge, discharge = Decimal(str(left["charge_w"])), Decimal(str(left["discharge_w"]))
            totals.observed_us += duration
            totals.charge_kwh += charge * duration / KWH_DIVISOR
            totals.discharge_kwh += discharge * duration / KWH_DIVISOR
            while index < len(rates) and rates[index].end <= a:
                index += 1
            j = index
            while j < len(rates) and rates[j].start < b:
                rate = rates[j]
                length = min(b, rate.end) - max(a, rate.start)
                if length > 0:
                    totals.priced_us += length
                    totals.charge_gbp += charge * length / KWH_DIVISOR * rate.pence_per_kwh / 100
                    totals.avoided_gbp += (
                        discharge * length / KWH_DIVISOR * rate.pence_per_kwh / 100
                    )
                j += 1
    return totals, last


def archived(tracker: dict[str, Any]) -> Totals:
    return Totals(
        tracker["observed_us"],
        tracker["priced_us"],
        Decimal(tracker["charge_kwh"]),
        Decimal(tracker["discharge_kwh"]),
        Decimal(tracker["charge_gbp"]),
        Decimal(tracker["avoided_gbp"]),
    )


async def archive_before(
    store: "Store", conn: aiosqlite.Connection, cutoff: int
) -> tuple[str, int] | None:
    async with conn.execute("SELECT * FROM battery_savings WHERE singleton=1") as cur:
        row = await cur.fetchone()
    if row is None:
        return None
    tracker = dict(row)
    config = dict(await one(conn, "SELECT * FROM app_config WHERE singleton=1"))
    if matches(tracker, config):
        delta, cursor = await integrate(store, conn, tracker, config, cutoff)
        if cursor is not None:
            total = archived(tracker)
            total.add(delta)
            await conn.execute(
                "UPDATE battery_savings SET cursor_us=?,observed_us=?,priced_us=?,"
                "charge_kwh=?,discharge_kwh=?,charge_gbp=?,avoided_gbp=? WHERE singleton=1",
                (
                    cursor,
                    total.observed_us,
                    total.priced_us,
                    str(total.charge_kwh),
                    str(total.discharge_kwh),
                    str(total.charge_gbp),
                    str(total.avoided_gbp),
                ),
            )
            tracker["cursor_us"] = cursor
        else:
            latest = (
                await one(
                    conn,
                    "SELECT max(at_us) FROM battery_readings WHERE serial=? AND at_us<? AND at_us>=?",
                    (tracker["serial"], cutoff, tracker["cursor_us"]),
                )
            )[0]
            if latest is not None:
                return tracker["serial"], int(latest)
    return tracker["serial"], tracker["cursor_us"]


async def status(store: "Store", at: int | None = None) -> dict[str, Any]:
    at = now_us() if at is None else at
    async with store.read() as conn:
        async with conn.execute("SELECT * FROM battery_savings WHERE singleton=1") as cur:
            row = await cur.fetchone()
        if row is None:
            return {"configured": False}
        tracker = dict(row)
        config = dict(await one(conn, "SELECT * FROM app_config WHERE singleton=1"))
        if not matches(tracker, config):
            return {
                "configured": True,
                "available": False,
                "warning": "The configured battery or meter differs from the savings tracker.",
                "investment_gbp": tracker["investment_pence"] / 100,
                "opening_gbp": tracker["opening_pence"] / 100,
                "from": iso(tracker["start_us"]),
            }
        total = archived(tracker)
        live, _ = await integrate(store, conn, tracker, config, at)
        total.add(live)
    elapsed = max(0, at - tracker["start_us"])
    net = total.avoided_gbp - total.charge_gbp
    opening = Decimal(tracker["opening_pence"]) / 100
    investment = Decimal(tracker["investment_pence"]) / 100
    savings = opening + net
    available = total.priced_us > 0
    remaining = max(Decimal(0), investment - savings)
    days: float | None = None
    date: str | None = None
    if available and remaining == 0:
        days = 0
    elif available and net > 0 and elapsed > 0:
        estimate_us = remaining * Decimal(elapsed) / net
        # Avoid overflow for very slow or negative projected savings.
        if estimate_us <= Decimal(36525 * DAY_US):
            days = float(estimate_us / DAY_US)
            date = iso(at + int(estimate_us))
    return {
        "configured": True,
        "available": available,
        "from": iso(tracker["start_us"]),
        "to": iso(at),
        "investment_gbp": float(investment),
        "opening_gbp": float(opening),
        "charge_kwh": float(total.charge_kwh),
        "discharge_kwh": float(total.discharge_kwh),
        "charge_cost_gbp": float(total.charge_gbp) if available else None,
        "avoided_cost_gbp": float(total.avoided_gbp) if available else None,
        "tracked_savings_gbp": float(net) if available else None,
        "total_savings_gbp": float(savings) if available else None,
        "roi_pct": float((savings - investment) / investment * 100) if available else None,
        "remaining_gbp": float(remaining) if available else None,
        "payback_days": days,
        "breakeven_at": date,
        "coverage_pct": 100 * total.observed_us / elapsed if elapsed else 0,
        "price_coverage_pct": 100 * total.priced_us / total.observed_us if total.observed_us else 0,
    }
