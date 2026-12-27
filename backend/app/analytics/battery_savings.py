import json
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import TYPE_CHECKING, Any
from zoneinfo import ZoneInfo

import aiosqlite

from app.analytics.effective_rates import effective_rates
from app.analytics.intervals import ev_exclusion_intervals
from app.db.store import one
from app.home_assistant import ev_source
from app.models import iso, now_us, tariff_source
from app.storage import DAY_US
from app.tariffs import HALF_HOUR_US

if TYPE_CHECKING:
    from app.db.store import Store

MAX_GAP_US = 15 * 60 * 1_000_000
KWH_DIVISOR = Decimal(3_600_000_000_000)
MIN_FORECAST_DAYS = 7
MIN_FORECAST_EVIDENCE_PCT = 80


@dataclass
class Inventory:
    known: Decimal = Decimal(0)
    unknown: Decimal = Decimal(0)
    cost: Decimal = Decimal(0)
    initialized: bool = False
    uncertain: bool = False

    @classmethod
    def load(cls, value: str | None) -> "Inventory":
        if not value:
            return cls()
        data = json.loads(value)
        return cls(
            Decimal(data["known"]),
            Decimal(data["unknown"]),
            Decimal(data["cost"]),
            data["initialized"],
            data["uncertain"],
        )

    def dump(self) -> str:
        return json.dumps(
            {
                "known": str(self.known),
                "unknown": str(self.unknown),
                "cost": str(self.cost),
                "initialized": self.initialized,
                "uncertain": self.uncertain,
            }
        )

    def reset(self, soc: float | None, capacity: Decimal) -> None:
        self.known = self.cost = Decimal(0)
        self.unknown = capacity * Decimal(str(soc)) / 100 if soc is not None else Decimal(0)
        self.initialized = soc is not None
        self.uncertain |= soc is None or soc > 0


@dataclass
class Totals:
    observed_us: int = 0
    priced_us: int = 0
    charge_kwh: Decimal = Decimal(0)
    discharge_kwh: Decimal = Decimal(0)
    charge_gbp: Decimal = Decimal(0)
    avoided_gbp: Decimal = Decimal(0)
    export_charge_gbp: Decimal = Decimal(0)
    export_cost_incomplete: bool = False

    def add(self, other: "Totals") -> None:
        self.observed_us += other.observed_us
        self.priced_us += other.priced_us
        self.charge_kwh += other.charge_kwh
        self.discharge_kwh += other.discharge_kwh
        self.charge_gbp += other.charge_gbp
        self.avoided_gbp += other.avoided_gbp
        self.export_charge_gbp += other.export_charge_gbp
        self.export_cost_incomplete |= other.export_cost_incomplete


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
            if (
                b - a > MAX_GAP_US
                or any(
                    row[field] is None
                    for row in (left, right)
                    for field in ("charge_w", "discharge_w")
                )
                or (left["charge_w"] > 0 and left["discharge_w"] > 0)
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


async def integrate_attributed(
    store: "Store",
    conn: aiosqlite.Connection,
    tracker: dict[str, Any],
    config: dict[str, Any],
    end: int,
    inventory: Inventory,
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
    ev = ev_exclusion_intervals(
        await store.ev_rows(conn, ev_source(config), max(0, start - 60_000_000), end + 60_000_000)
        if config["home_assistant_enabled"]
        else []
    )
    capacity = Decimal(tracker["capacity_kwh"])
    efficiency = Decimal(tracker["efficiency_pct"]) / 100
    rate_index = ev_index = 0
    previous: aiosqlite.Row | None = None
    last: int | None = None
    async with conn.execute(
        "SELECT at_us,soc_pct,charge_w,discharge_w,export_w FROM battery_readings "
        "WHERE serial=? AND at_us>=COALESCE((SELECT max(at_us) FROM battery_readings "
        "WHERE serial=? AND at_us<=?),?) AND at_us<=? ORDER BY at_us",
        (tracker["serial"], tracker["serial"], start, start, end),
    ) as cur:
        async for right in cur:
            left, previous = previous, right
            if left is None:
                continue
            a, b = int(left["at_us"]), int(right["at_us"])
            if b <= start:
                continue
            last = b
            if b - a > MAX_GAP_US or any(
                row[field] is None for row in (left, right) for field in ("charge_w", "discharge_w")
            ):
                inventory.reset(right["soc_pct"], capacity)
                inventory.uncertain = True
                totals.export_cost_incomplete = True
                continue
            a = max(a, start)
            if not inventory.initialized:
                inventory.reset(left["soc_pct"], capacity)
            if not inventory.initialized:
                continue
            charge = Decimal(str(left["charge_w"]))
            discharge = Decimal(str(left["discharge_w"]))
            if (
                left["export_w"] is None
                or right["export_w"] is None
                or Decimal(str(left["export_w"])) > discharge
            ):
                totals.export_cost_incomplete = True
            duration = b - a
            totals.observed_us += duration
            totals.charge_kwh += charge * duration / KWH_DIVISOR
            totals.discharge_kwh += discharge * duration / KWH_DIVISOR
            while a < b:
                while rate_index < len(rates) and rates[rate_index].end <= a:
                    rate_index += 1
                while ev_index < len(ev) and ev[ev_index].end <= a:
                    ev_index += 1
                rate = rates[rate_index] if rate_index < len(rates) else None
                ev_row = ev[ev_index] if ev_index < len(ev) else None
                rate_active = rate is not None and rate.start <= a < rate.end
                ev_active = ev_row is not None and ev_row.start <= a < ev_row.end
                boundaries = [b]
                if rate is not None:
                    boundaries.append(rate.end if rate_active else rate.start)
                if ev_row is not None:
                    boundaries.append(ev_row.end if ev_active else ev_row.start)
                stop = min(boundaries)
                length = stop - a
                charged = charge * length / KWH_DIVISOR
                discharged = discharge * length / KWH_DIVISOR
                if charged:
                    deliverable = charged * efficiency
                    if rate_active and rate is not None:
                        inventory.known += deliverable
                        inventory.cost += charged * rate.pence_per_kwh / 100
                    else:
                        inventory.unknown += deliverable
                        inventory.uncertain = True
                stored = inventory.known + inventory.unknown
                if discharged:
                    fraction = min(Decimal(1), discharged / stored) if stored > 0 else Decimal(0)
                    known = inventory.known * fraction
                    cost = inventory.cost * fraction
                    if discharged > stored:
                        inventory.uncertain = True
                    inventory.known -= known
                    inventory.unknown *= 1 - fraction
                    inventory.cost -= cost
                    export_known = left["export_w"] is not None and right["export_w"] is not None
                    if export_known:
                        exported = min(
                            discharged, Decimal(str(left["export_w"])) * length / KWH_DIVISOR
                        )
                        totals.export_charge_gbp += cost * exported / discharged
                        if exported > 0 and known < discharged:
                            totals.export_cost_incomplete = True
                    else:
                        totals.export_cost_incomplete = True
                    eligible = (
                        rate_active
                        and rate is not None
                        and rate.band == "ECO7_DAY"
                        and ev_active
                        and ev_row is not None
                        and ev_row.power_mw == 0
                        and export_known
                    )
                    if eligible and rate is not None:
                        household_fraction = (discharged - exported) / discharged
                        totals.charge_gbp += cost * household_fraction
                        totals.avoided_gbp += known * household_fraction * rate.pence_per_kwh / 100
                    elif (
                        not rate_active
                        or (
                            rate is not None
                            and rate.band not in ("ECO7_DAY", "ECO7_NIGHT", "EV_BONUS")
                        )
                        or (rate is not None and rate.band == "ECO7_DAY" and not eligible)
                    ):
                        inventory.uncertain = True
                if (
                    rate_active
                    and rate is not None
                    and rate.band in ("ECO7_DAY", "ECO7_NIGHT", "EV_BONUS")
                    and ev_active
                    and ev_row is not None
                    and ev_row.power_mw == 0
                    and left["export_w"] is not None
                    and right["export_w"] is not None
                ):
                    totals.priced_us += length
                a = stop
            stored = inventory.known + inventory.unknown
            if stored > capacity * Decimal("1.02"):
                soc = right["soc_pct"]
                if soc is not None and soc > 0:
                    # The measured charge still cost the same even if less energy is deliverable.
                    scale = capacity * Decimal(str(soc)) / (100 * stored)
                    inventory.known *= scale
                    inventory.unknown *= scale
                else:
                    inventory.reset(soc, capacity)
                inventory.uncertain = True
    return totals, last


def archived(tracker: dict[str, Any]) -> Totals:
    return Totals(
        tracker["observed_us"],
        tracker["priced_us"],
        Decimal(tracker["charge_kwh"]),
        Decimal(tracker["discharge_kwh"]),
        Decimal(tracker["charge_gbp"]),
        Decimal(tracker["avoided_gbp"]),
        Decimal(tracker["export_charge_gbp"]),
        bool(tracker["export_cost_incomplete"]),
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
        inventory = Inventory.load(tracker["inventory_json"])
        if tracker["accounting_version"] == 2:
            delta, cursor = await integrate_attributed(
                store, conn, tracker, config, cutoff, inventory
            )
        else:
            delta, cursor = await integrate(store, conn, tracker, config, cutoff)
        if cursor is not None:
            total = archived(tracker)
            total.add(delta)
            await conn.execute(
                "UPDATE battery_savings SET cursor_us=?,observed_us=?,priced_us=?,"
                "charge_kwh=?,discharge_kwh=?,charge_gbp=?,avoided_gbp=?,inventory_json=?,"
                "export_charge_gbp=?,export_cost_incomplete=? WHERE singleton=1",
                (
                    cursor,
                    total.observed_us,
                    total.priced_us,
                    str(total.charge_kwh),
                    str(total.discharge_kwh),
                    str(total.charge_gbp),
                    str(total.avoided_gbp),
                    inventory.dump() if tracker["accounting_version"] == 2 else None,
                    str(total.export_charge_gbp),
                    int(total.export_cost_incomplete),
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
            if tracker["accounting_version"] == 2:
                boundary = (
                    await one(
                        conn,
                        "SELECT max(at_us) FROM battery_readings "
                        "WHERE serial=? AND at_us<=? AND at_us>=?",
                        (
                            tracker["serial"],
                            tracker["cursor_us"],
                            tracker["cursor_us"] - MAX_GAP_US,
                        ),
                    )
                )[0]
                if boundary is not None:
                    return tracker["serial"], int(boundary)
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
        start_date = (
            datetime.fromisoformat(iso(tracker["start_us"]))
            .astimezone(ZoneInfo("Europe/London"))
            .date()
            .isoformat()
        )
        settings = {
            "investment_gbp": tracker["investment_pence"] / 100,
            "opening_gbp": tracker["opening_pence"] / 100,
            "from": iso(tracker["start_us"]),
            "start_date": start_date,
            "include_export": bool(tracker["include_export"]),
            "capacity_kwh": float(tracker["capacity_kwh"]) if tracker["capacity_kwh"] else None,
            "efficiency_pct": float(tracker["efficiency_pct"])
            if tracker["efficiency_pct"]
            else None,
        }
        if not matches(tracker, config):
            return {
                "configured": True,
                "available": False,
                "warning": "The configured battery or meter differs from the savings tracker.",
                **settings,
            }
        if tracker["accounting_version"] != 2:
            return {
                "configured": True,
                "available": False,
                "warning": "Restart savings tracking with a start date, capacity and efficiency to use the new accounting method. Old archived savings cannot be converted.",
                **settings,
            }
        total = archived(tracker)
        inventory = Inventory.load(tracker["inventory_json"])
        live, _ = await integrate_attributed(store, conn, tracker, config, at, inventory)
        total.add(live)
        async with conn.execute(
            "SELECT * FROM export_tracking WHERE singleton=1 AND source=? AND start_us=?",
            (tracker["source"], tracker["start_us"]),
        ) as cur:
            export_state = await cur.fetchone()
        export_kwh = Decimal(0)
        export_value = Decimal(0)
        export_slots = export_priced_slots = 0
        if export_state is not None and export_state["meter"]:
            async with conn.execute(
                "SELECT energy_kwh,rate_pence FROM export_intervals WHERE source=? AND meter=? "
                "AND start_us>=? AND start_us+?<=?",
                (tracker["source"], export_state["meter"], tracker["start_us"], HALF_HOUR_US, at),
            ) as cur:
                async for export_row in cur:
                    energy = Decimal(export_row["energy_kwh"])
                    export_slots += 1
                    export_kwh += energy
                    if export_row["rate_pence"] is not None:
                        export_priced_slots += 1
                        export_value += energy * Decimal(export_row["rate_pence"]) / 100
                    elif energy == 0:
                        export_priced_slots += 1
    elapsed = max(0, at - tracker["start_us"])
    expected_export_slots = max(
        0, (at // HALF_HOUR_US * HALF_HOUR_US - tracker["start_us"]) // HALF_HOUR_US
    )
    export_incomplete = (
        export_state is None
        or bool(export_state["error_code"])
        or export_slots < expected_export_slots
        or export_priced_slots < export_slots
        or total.export_cost_incomplete
        or total.observed_us < elapsed
        or inventory.uncertain
        or inventory.unknown > 0
    )
    net = total.avoided_gbp - total.charge_gbp
    if tracker["include_export"]:
        net += export_value - total.export_charge_gbp
    opening = Decimal(tracker["opening_pence"]) / 100
    investment = Decimal(tracker["investment_pence"]) / 100
    savings = opening + net
    available = total.priced_us > 0 or bool(tracker["include_export"] and export_priced_slots)
    remaining = max(Decimal(0), investment - savings)
    days: float | None = None
    date: str | None = None
    forecast_note: str | None = None
    if available:
        if elapsed < MIN_FORECAST_DAYS * DAY_US:
            forecast_note = f"Payback needs at least {MIN_FORECAST_DAYS} days of tracking."
        elif total.priced_us * 100 < elapsed * MIN_FORECAST_EVIDENCE_PCT:
            forecast_note = (
                f"Payback needs usable tariff, EV and export evidence for at least "
                f"{MIN_FORECAST_EVIDENCE_PCT}% of tracking time."
            )
        elif (
            tracker["include_export"]
            and expected_export_slots
            and export_priced_slots * 100 < expected_export_slots * MIN_FORECAST_EVIDENCE_PCT
        ):
            forecast_note = (
                f"Payback needs priced supplier export readings for at least "
                f"{MIN_FORECAST_EVIDENCE_PCT}% of completed intervals."
            )
        elif remaining == 0:
            days = 0
        elif net <= 0:
            forecast_note = "Payback is unavailable because tracked savings are not positive."
        else:
            estimate_us = remaining * Decimal(elapsed) / net
            if estimate_us <= 36525 * DAY_US:
                days = float(estimate_us / DAY_US)
                date = iso(at + int(estimate_us))
                forecast_note = (
                    "Payback projects tracked savings per elapsed day without filling data gaps."
                )
            else:
                forecast_note = "Projected payback exceeds 100 years."
    return {
        "configured": True,
        "available": available,
        **settings,
        "to": iso(at),
        "investment_gbp": float(investment),
        "opening_gbp": float(opening),
        "charge_kwh": float(total.charge_kwh),
        "discharge_kwh": float(total.discharge_kwh),
        "charge_cost_gbp": float(total.charge_gbp) if total.priced_us else None,
        "avoided_cost_gbp": float(total.avoided_gbp) if total.priced_us else None,
        "export_kwh": float(export_kwh) if export_slots else None,
        "export_value_gbp": float(export_value) if export_priced_slots else None,
        "export_charge_cost_gbp": float(total.export_charge_gbp),
        "export_available_slots": export_slots,
        "export_priced_slots": export_priced_slots,
        "export_expected_slots": expected_export_slots,
        "export_incomplete": export_incomplete,
        "export_error": export_state["error_code"] if export_state is not None else None,
        "export_last_success": (
            iso(export_state["last_success_us"])
            if export_state is not None and export_state["last_success_us"]
            else None
        ),
        "tracked_savings_gbp": float(net) if available else None,
        "total_savings_gbp": float(savings) if available else None,
        "roi_pct": float((savings - investment) / investment * 100) if available else None,
        "remaining_gbp": float(remaining) if available else None,
        "payback_days": days,
        "breakeven_at": date,
        "forecast_note": forecast_note,
        "coverage_pct": 100 * total.observed_us / elapsed if elapsed else 0,
        "price_coverage_pct": 100 * total.priced_us / total.observed_us if total.observed_us else 0,
        "attribution_incomplete": inventory.uncertain or inventory.unknown > 0,
    }
