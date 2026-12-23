from datetime import datetime, time
from typing import Any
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
        from unittest.mock import patch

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
