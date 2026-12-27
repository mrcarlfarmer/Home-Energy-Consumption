import hashlib
import re
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Literal
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_validator

EPOCH = datetime(1970, 1, 1, tzinfo=UTC)
BUCKET_US = 300_000_000
GAP_US = 30_000_000
THRESHOLDS = (6000,)
ALGORITHM_VERSION = 1


def timestamp_us(value: str) -> int:
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|[+-]\d{2}:\d{2})",
        value,
    ):
        raise ValueError(
            "Expected a timezone-aware RFC3339 timestamp (up to six fractional digits)"
        )
    dt = datetime.fromisoformat(value).astimezone(UTC)
    delta = dt - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def iso(value: int) -> str:
    return (
        (EPOCH + timedelta(microseconds=value))
        .isoformat(timespec="microseconds")
        .replace("+00:00", "Z")
    )


def now_us() -> int:
    delta = datetime.now(UTC) - EPOCH
    return (delta.days * 86400 + delta.seconds) * 1_000_000 + delta.microseconds


def milli(value: object, *, counter: bool = False) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        raise ValueError("Boolean is not a measurement")
    try:
        decimal = Decimal(str(value))
        if not decimal.is_finite() or abs(decimal) > Decimal("1000000000000"):
            raise ValueError("Nonfinite or out-of-range measurement")
        if counter and decimal < 0:
            raise ValueError("Cumulative counters cannot be negative")
        return int((decimal * 1000).quantize(Decimal("1"), rounding=ROUND_HALF_UP))
    except InvalidOperation as exc:
        raise ValueError("Invalid decimal measurement") from exc


class Reading(BaseModel):
    read_at: str
    source_read_at: str
    read_at_us: int
    demand_mw: int | None
    consumption_mwh: int | None = None
    export_mwh: int | None = None
    quality: Literal["valid", "missing_demand", "invalid_demand"] = "valid"

    @classmethod
    def from_kraken(cls, row: dict[str, object], at: int) -> "Reading":
        source = str(row.get("readAt", ""))
        time = timestamp_us(source)
        if time > at + 60_000_000 or time < 0:
            raise ValueError("Telemetry timestamp is outside the supported time range")
        quality: Literal["valid", "missing_demand", "invalid_demand"] = "valid"
        try:
            demand = milli(row.get("demand"))
        except ValueError:
            demand, quality = None, "invalid_demand"
        if demand is None and quality == "valid":
            quality = "missing_demand"
        return cls(
            read_at=iso(time),
            source_read_at=source,
            read_at_us=time,
            demand_mw=demand,
            consumption_mwh=milli(row.get("consumption"), counter=True),
            export_mwh=milli(row.get("export"), counter=True),
            quality=quality,
        )


class ConfigUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    account_number: str | None = Field(default=None, max_length=64)
    active_device_id: str | None = None
    api_key: SecretStr | None = None
    polling_enabled: bool | None = None
    poll_interval_seconds: int | None = Field(default=None, ge=30, le=3600)
    display_timezone: str | None = None
    home_assistant_url: str | None = Field(default=None, max_length=512)
    home_assistant_token: SecretStr | None = None
    home_assistant_entity: str | None = Field(default=None, max_length=255)
    home_assistant_enabled: bool | None = None
    tariff_pricing_enabled: bool | None = None
    ev_savings_from: str | None = Field(default=None, max_length=10)
    foxess_api_key: SecretStr | None = None
    foxess_serial: str | None = Field(default=None, max_length=128)
    foxess_enabled: bool | None = None

    @field_validator("foxess_api_key")
    @classmethod
    def foxess_key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not re.fullmatch(r"[!-~]{1,512}", value.get_secret_value()):
            raise ValueError("Enter a valid FoxESS API key (at most 512 characters)")
        return value

    @field_validator("foxess_serial")
    @classmethod
    def foxess_device(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
            raise ValueError("Enter a valid FoxESS inverter serial number")
        return value

    @field_validator("ev_savings_from")
    @classmethod
    def savings_date(cls, value: str | None) -> str | None:
        if value is not None:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) or date.fromisoformat(value) < date(
                1970, 1, 1
            ):
                raise ValueError("Enter the Prioritise Savings start date as YYYY-MM-DD")
        return value

    @field_validator("home_assistant_url")
    @classmethod
    def home_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        parsed = urlsplit(value)
        try:
            port = parsed.port
        except ValueError as exc:
            raise ValueError("Invalid Home Assistant URL port") from exc
        if (
            parsed.scheme not in ("http", "https")
            or not parsed.hostname
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or any(c.isspace() or ord(c) < 32 for c in value)
            or "\\" in value
            or (port is not None and not 1 <= port <= 65535)
        ):
            raise ValueError("Enter a Home Assistant HTTP(S) URL without credentials or query")
        return value.rstrip("/")

    @field_validator("home_assistant_token")
    @classmethod
    def home_token(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not re.fullmatch(
            r"[A-Za-z0-9._~-]{1,4096}", value.get_secret_value()
        ):
            raise ValueError("Enter a valid Home Assistant access token (at most 4096 characters)")
        return value

    @field_validator("home_assistant_entity")
    @classmethod
    def home_entity(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"sensor\.[a-z0-9_]+", value):
            raise ValueError("Enter the Home Assistant power sensor entity ID")
        return value

    @field_validator("active_device_id")
    @classmethod
    def device(cls, value: str | None) -> str | None:
        if value is not None and not re.fullmatch(r"(?:[0-9A-Fa-f]{2}-){7}[0-9A-Fa-f]{2}", value):
            raise ValueError("Enter the electricity meter EUI-64 device ID")
        return value.upper() if value else value

    @field_validator("api_key")
    @classmethod
    def key(cls, value: SecretStr | None) -> SecretStr | None:
        if value is not None and not 1 <= len(value.get_secret_value()) <= 512:
            raise ValueError("API key must be nonempty and at most 512 characters")
        return value

    @field_validator("display_timezone")
    @classmethod
    def timezone(cls, value: str | None) -> str | None:
        if value is not None:
            try:
                ZoneInfo(value)
            except (ZoneInfoNotFoundError, ValueError) as exc:
                raise ValueError("Unknown IANA timezone") from exc
        return value


class TestConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    account_number: str | None = Field(default=None, min_length=1, max_length=64)
    active_device_id: str | None = None
    api_key: SecretStr | None = None

    @field_validator("active_device_id")
    @classmethod
    def device(cls, value: str | None) -> str | None:
        return ConfigUpdate.device(value)

    @field_validator("api_key")
    @classmethod
    def key(cls, value: SecretStr | None) -> SecretStr | None:
        return ConfigUpdate.key(value)


class HomeAssistantTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    home_assistant_url: str | None = Field(default=None, max_length=512)
    home_assistant_token: SecretStr | None = None
    home_assistant_entity: str | None = Field(default=None, max_length=255)

    @field_validator("home_assistant_url")
    @classmethod
    def home_url(cls, value: str | None) -> str | None:
        return ConfigUpdate.home_url(value)

    @field_validator("home_assistant_token")
    @classmethod
    def home_token(cls, value: SecretStr | None) -> SecretStr | None:
        return ConfigUpdate.home_token(value)

    @field_validator("home_assistant_entity")
    @classmethod
    def home_entity(cls, value: str | None) -> str | None:
        return ConfigUpdate.home_entity(value)


class TariffRefresh(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)


class RecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    device_id: str = Field(min_length=1, max_length=64)
    from_: str = Field(alias="from", max_length=64)
    to: str = Field(max_length=64)


class BatterySavingsUpdate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    investment_gbp: Decimal = Field(gt=0, le=100_000_000, max_digits=11, decimal_places=2)
    opening_gbp: Decimal = Field(ge=-100_000_000, le=100_000_000, max_digits=11, decimal_places=2)
    start_date: date
    capacity_kwh: Decimal = Field(gt=0, le=10_000, max_digits=9, decimal_places=3)
    efficiency_pct: Decimal = Field(gt=0, le=100, max_digits=5, decimal_places=2)
    include_export: bool | None = None
    reset: bool = False


class BatteryRecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    from_: str = Field(alias="from", max_length=64)
    to: str = Field(max_length=64)


class EVRecoveryRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_revision: int = Field(ge=1)
    from_: str = Field(alias="from", max_length=64)
    to: str = Field(max_length=64)


@dataclass(frozen=True)
class EVInterval:
    start: int
    end: int
    power_mw: int | None


@dataclass(frozen=True)
class TariffRate:
    start: int
    end: int
    pence_per_kwh: Decimal
    tariff_code: str
    band: str


def tariff_source(account: str, device: str) -> str:
    return hashlib.sha256(f"{account}\0{device}".encode()).hexdigest()


class Login(BaseModel):
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: SecretStr = Field(min_length=1, max_length=1024)
