from datetime import datetime, time
from typing import Any
from unittest.mock import patch
from zoneinfo import ZoneInfo

import httpx
import pytest
from app.export import ExportReport
from app.kraken import Kraken, KrakenError
from app.models import iso, timestamp_us
from app.tariffs import HALF_HOUR_US


async def test_export_report_prices_reported_slots_and_preserves_gaps() -> None:
    zone = ZoneInfo("Europe/London")
    start = timestamp_us(datetime.combine(datetime.now(zone).date(), time.min, zone).isoformat())
    rate_end = start + HALF_HOUR_US
    account: dict[str, Any] = {
        "properties": [
            {
                "electricity_meter_points": [
                    {
                        "is_export": True,
                        "mpan": "1234567890123",
                        "meters": [{"serial_number": "TEST123"}],
                        "agreements": [
                            {
                                "tariff_code": "E-1R-OUTGOING-AGILE-A",
                                "valid_from": iso(start - HALF_HOUR_US),
                                "valid_to": None,
                            }
                        ],
                    }
                ]
            }
        ]
    }

    def upstream(request: httpx.Request) -> httpx.Response:
        if "/accounts/" in request.url.path:
            assert request.headers["authorization"].startswith("Basic ")
            return httpx.Response(200, json=account)
        if "/consumption/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "next": None,
                    "results": [
                        {
                            "interval_start": iso(start),
                            "interval_end": iso(start + HALF_HOUR_US),
                            "consumption": 1.234,
                        },
                        {
                            "interval_start": iso(start + HALF_HOUR_US),
                            "interval_end": iso(start + 2 * HALF_HOUR_US),
                            "consumption": 0.1,
                        },
                    ],
                },
            )
        assert "authorization" not in request.headers
        return httpx.Response(
            200,
            json={
                "next": None,
                "results": [
                    {
                        "valid_from": iso(start),
                        "valid_to": iso(rate_end),
                        "value_inc_vat": 20,
                        "payment_method": None,
                    }
                ],
            },
        )

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    report = ExportReport(client)
    config = {
        "account_number": "A-TEST",
        "octopus_api_key": "test-key",
        "display_timezone": zone.key,
    }
    try:
        # Set the report's clock after both completed slots, independent of test execution time.
        with patch("app.export.now_us", return_value=start + 3 * HALF_HOUR_US):
            data = await report.today(config)
        assert data["available_slots"] == 2
        assert data["expected_slots"] == 3
        assert data["energy_kwh"] == 1.334
        assert data["slots"][0]["value_gbp"] == 0.2468
        assert data["slots"][1]["value_gbp"] is None
        assert data["value_gbp"] is None

        rate_end = start + 2 * HALF_HOUR_US
        with patch("app.export.now_us", return_value=start + 3 * HALF_HOUR_US):
            data = await report.today(config)
        assert data["value_gbp"] == 0.2668

        account["properties"][0]["electricity_meter_points"].append(
            account["properties"][0]["electricity_meter_points"][0]
        )
        with pytest.raises(KrakenError, match="export_meter_not_found_or_ambiguous"):
            await report.today(config)
    finally:
        await client.close()


async def test_export_history_paginates_and_keeps_gaps_and_zero() -> None:
    start = timestamp_us("2026-01-01T00:00:00Z")
    pages = []

    def upstream(request: httpx.Request) -> httpx.Response:
        if "/accounts/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "properties": [
                        {
                            "electricity_meter_points": [
                                {
                                    "is_export": True,
                                    "mpan": "1234567890123",
                                    "meters": [{"serial_number": "TEST123"}],
                                }
                            ]
                        }
                    ]
                },
            )
        page = int(request.url.params["page"])
        pages.append(page)
        at = start if page == 1 else start + 2 * HALF_HOUR_US
        return httpx.Response(
            200,
            json={
                "next": "https://untrusted.invalid/" if page == 1 else None,
                "results": [
                    {
                        "interval_start": iso(at),
                        "interval_end": iso(at + HALF_HOUR_US),
                        "consumption": 0.123 if page == 1 else 0,
                    }
                ],
            },
        )

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    try:
        config = {"account_number": "A-TEST", "octopus_api_key": "test-key"}
        with patch("app.export.now_us", return_value=start + 4 * HALF_HOUR_US):
            rows = await ExportReport(client).history(config, start + 1, start + 3 * HALF_HOUR_US)
        assert pages == [1, 2]
        assert rows == [
            {"from": iso(start), "to": iso(start + HALF_HOUR_US), "energy_kwh": 0.123},
            {
                "from": iso(start + 2 * HALF_HOUR_US),
                "to": iso(start + 3 * HALF_HOUR_US),
                "energy_kwh": 0.0,
            },
        ]
    finally:
        await client.close()


async def test_export_missing_readings_are_not_a_zero_total() -> None:
    def upstream(request: httpx.Request) -> httpx.Response:
        if "/accounts/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "properties": [
                        {
                            "electricity_meter_points": [
                                {
                                    "is_export": True,
                                    "mpan": "1234567890123",
                                    "meters": [{"serial_number": "TEST123"}],
                                    "agreements": [],
                                }
                            ]
                        }
                    ]
                },
            )
        return httpx.Response(200, json={"next": None, "results": []})

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    try:
        service = ExportReport(client)
        report = await service.today(
            {
                "account_number": "A-TEST",
                "octopus_api_key": "test-key",
                "display_timezone": "Europe/London",
            }
        )
        assert report["available_slots"] == 0
        assert report["energy_kwh"] is None
        assert report["value_gbp"] is None
        assert report["slots"] == []
        with pytest.raises(KrakenError, match="export_invalid_date"):
            await service.today(
                {
                    "account_number": "A-TEST",
                    "octopus_api_key": "test-key",
                    "display_timezone": "Europe/London",
                },
                "2099-01-01",
            )
    finally:
        await client.close()


async def test_tracking_preserves_reported_zero_intervals() -> None:
    start = timestamp_us(
        datetime.combine(
            datetime.now(ZoneInfo("UTC")).date(), time.min, ZoneInfo("UTC")
        ).isoformat()
    )

    def upstream(request: httpx.Request) -> httpx.Response:
        if "/accounts/" in request.url.path:
            return httpx.Response(
                200,
                json={
                    "properties": [
                        {
                            "electricity_meter_points": [
                                {
                                    "is_export": True,
                                    "mpan": "1234567890123",
                                    "meters": [{"serial_number": "TEST123"}],
                                    "agreements": [],
                                }
                            ]
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json={
                "next": None,
                "results": [
                    {
                        "interval_start": iso(start),
                        "interval_end": iso(start + HALF_HOUR_US),
                        "consumption": 0,
                    }
                ],
            },
        )

    client = Kraken(httpx.AsyncClient(transport=httpx.MockTransport(upstream)))
    try:
        with patch("app.export.now_us", return_value=start + 2 * HALF_HOUR_US):
            report = await ExportReport(client).today(
                {
                    "account_number": "A-TEST",
                    "octopus_api_key": "test-key",
                    "display_timezone": "UTC",
                },
                tracking=True,
            )
        assert report["meter"] == "1234567890123:TEST123"
        assert report["slots"][0]["energy_kwh"] == 0
        assert report["slots"][0]["rate_pence_per_kwh"] is None
    finally:
        await client.close()
