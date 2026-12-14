"""Core domain models for wedding planning, venue/vendor search, and guest RSVPs."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
_ALLOWED_PHONE_CHARS_RE = re.compile(r"^[\d\s\-().+]+$")


def _require_non_empty_str(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be empty or whitespace")
    return stripped


def _clean_str_list(values: list[str]) -> list[str]:
    return [item.strip() for item in values if item and item.strip()]


def normalize_email(value: str | None) -> str | None:
    """Validate and normalize an email address, returning None for blank strings."""
    if value is None:
        return None
    stripped = value.strip().lower()
    if not stripped:
        return None
    if not _EMAIL_RE.match(stripped):
        raise ValueError(f"Invalid email address: {value!r}")
    return stripped


def normalize_phone(value: str | None) -> str | None:
    """Validate and normalize a phone number into E.164-like format."""
    if value is None:
        return None
    stripped = value.strip()
    if not stripped:
        return None
    if not _ALLOWED_PHONE_CHARS_RE.match(stripped):
        raise ValueError(f"Invalid characters in phone number: {value!r}")

    has_plus = stripped.startswith("+")
    if "+" in stripped[1:]:
        raise ValueError(f"Unexpected '+' inside phone number: {value!r}")

    digits = re.sub(r"\D", "", stripped)
    if has_plus:
        if not 8 <= len(digits) <= 15:
            raise ValueError(f"International phone number must have 8-15 digits: {value!r}")
        return f"+{digits}"

    if len(digits) == 10:
        return f"+1{digits}"
    if len(digits) == 11 and digits.startswith("1"):
        return f"+{digits}"
    if 8 <= len(digits) <= 15:
        return f"+{digits}"
    raise ValueError(f"Phone number must contain 10 US digits or 8-15 international digits: {value!r}")


class RsvpStatus(StrEnum):
    """Allowed RSVP states for a wedding guest."""

    PENDING = "pending"
    INVITED = "invited"
    ATTENDING = "attending"
    DECLINED = "declined"
    MAYBE = "maybe"


class WeddingProfile(BaseModel):
    """Core wedding preferences, budget, and logistics profile."""

    model_config = ConfigDict(extra="forbid")

    couple_names: list[str] = Field(min_length=1)
    event_date: date | None = None
    target_season: str | None = None
    city: str
    region: str | None = None
    estimated_guest_count: int = Field(gt=0, le=5000)
    budget_usd: float = Field(gt=0)
    style_preferences: list[str] = Field(default_factory=list)
    must_haves: list[str] = Field(default_factory=list)
    dietary_notes: list[str] = Field(default_factory=list)
    notes: str = ""

    @field_validator("couple_names")
    @classmethod
    def _validate_couple_names(cls, values: list[str]) -> list[str]:
        cleaned = _clean_str_list(values)
        if not cleaned:
            raise ValueError("couple_names must contain at least one non-empty name")
        return cleaned

    @field_validator("city")
    @classmethod
    def _validate_city(cls, value: str) -> str:
        return _require_non_empty_str(value, "city")

    @field_validator("style_preferences", "must_haves", "dietary_notes")
    @classmethod
    def _validate_str_lists(cls, values: list[str]) -> list[str]:
        return _clean_str_list(values)


class VenueSearchQuery(BaseModel):
    """Structured query parameters for discovering wedding venues."""

    model_config = ConfigDict(extra="forbid")

    location: str
    guest_count: int = Field(gt=0, le=5000)
    max_budget_usd: float | None = Field(default=None, gt=0)
    style_keywords: list[str] = Field(default_factory=list)
    indoor_outdoor_preference: Literal["indoor", "outdoor", "either", "both"] = "either"
    accessibility_required: bool = True
    max_results: int = Field(default=5, ge=1, le=20)

    @field_validator("location")
    @classmethod
    def _validate_location(cls, value: str) -> str:
        return _require_non_empty_str(value, "location")

    @field_validator("style_keywords")
    @classmethod
    def _validate_keywords(cls, values: list[str]) -> list[str]:
        return _clean_str_list(values)


class VenueCandidate(BaseModel):
    """Evaluated candidate venue matching wedding search criteria."""

    model_config = ConfigDict(extra="forbid")

    name: str
    location: str
    capacity_min: int | None = Field(default=None, ge=1)
    capacity_max: int | None = Field(default=None, ge=1)
    estimated_cost_usd: float | None = Field(default=None, ge=0)
    setting: Literal["indoor", "outdoor", "both", "unknown"] = "unknown"
    amenities: list[str] = Field(default_factory=list)
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)
    source_url: str | None = None
    fit_score: float = Field(default=0.0, ge=0.0, le=10.0)

    @field_validator("name", "location")
    @classmethod
    def _validate_required(cls, value: str, info: Any) -> str:
        return _require_non_empty_str(value, info.field_name or "field")

    @model_validator(mode="after")
    def _validate_capacity_range(self) -> VenueCandidate:
        if (
            self.capacity_min is not None
            and self.capacity_max is not None
            and self.capacity_min > self.capacity_max
        ):
            raise ValueError("capacity_min cannot exceed capacity_max")
        return self


class VenueShortlist(BaseModel):
    """Ranked list of venue candidates produced for a search query."""

    model_config = ConfigDict(extra="forbid")

    query: VenueSearchQuery
    candidates: list[VenueCandidate] = Field(default_factory=list)
    summary: str = ""
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class VendorSearchQuery(BaseModel):
    """Structured query parameters for discovering wedding vendors."""

    model_config = ConfigDict(extra="forbid")

    category: str
    location: str
    max_budget_usd: float | None = Field(default=None, gt=0)
    style_keywords: list[str] = Field(default_factory=list)
    event_date: date | None = None
    max_results: int = Field(default=5, ge=1, le=20)

    @field_validator("category", "location")
    @classmethod
    def _validate_required(cls, value: str, info: Any) -> str:
        return _require_non_empty_str(value, info.field_name or "field")

    @field_validator("style_keywords")
    @classmethod
    def _validate_keywords(cls, values: list[str]) -> list[str]:
        return _clean_str_list(values)


class VendorCandidate(BaseModel):
    """Evaluated candidate vendor for a specific wedding service category."""

    model_config = ConfigDict(extra="forbid")

    name: str
    category: str
    location: str
    estimated_cost_usd: float | None = Field(default=None, ge=0)
    services_included: list[str] = Field(default_factory=list)
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)
    contact_email: str | None = None
    contact_phone: str | None = None
    website_url: str | None = None
    fit_score: float = Field(default=0.0, ge=0.0, le=10.0)

    @field_validator("name", "category", "location")
    @classmethod
    def _validate_required(cls, value: str, info: Any) -> str:
        return _require_non_empty_str(value, info.field_name or "field")

    @field_validator("contact_email")
    @classmethod
    def _validate_email(cls, value: str | None) -> str | None:
        return normalize_email(value)

    @field_validator("contact_phone")
    @classmethod
    def _validate_phone(cls, value: str | None) -> str | None:
        return normalize_phone(value)


class VendorShortlist(BaseModel):
    """Ranked list of vendor candidates produced for a search query."""

    model_config = ConfigDict(extra="forbid")

    query: VendorSearchQuery
    candidates: list[VendorCandidate] = Field(default_factory=list)
    summary: str = ""
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class VendorDiscoveryRequest(BaseModel):
    """Input parameters for parallel vendor discovery across wedding categories."""

    model_config = ConfigDict(extra="forbid")

    location: str
    event_date: str | None = Field(
        default=None,
        description="Optional wedding date in ISO-8601 YYYY-MM-DD format.",
    )
    guest_count: int = Field(gt=0, le=5000)
    total_budget_usd: float | None = Field(default=None, gt=0)
    style_keywords: list[str] = Field(default_factory=list)
    categories: list[str] = Field(default_factory=lambda: ["photographer", "florist", "dj"])
    max_results_per_category: int = Field(default=5, ge=1, le=20)

    @field_validator("event_date", mode="before")
    @classmethod
    def _validate_event_date(cls, value: Any) -> str | None:
        if value is None:
            return None
        if isinstance(value, datetime):
            return value.date().isoformat()
        if isinstance(value, date):
            return value.isoformat()
        if isinstance(value, str):
            stripped = value.strip()
            if not stripped:
                return None
            return date.fromisoformat(stripped).isoformat()
        raise ValueError(f"event_date must be an ISO-8601 YYYY-MM-DD string, got {value!r}")

    @field_validator("location")
    @classmethod
    def _validate_location(cls, value: str) -> str:
        return _require_non_empty_str(value, "location")

    @field_validator("style_keywords")
    @classmethod
    def _validate_style_keywords(cls, values: list[str]) -> list[str]:
        return _clean_str_list(values)

    @field_validator("categories")
    @classmethod
    def _validate_categories(cls, values: list[str]) -> list[str]:
        cleaned = _clean_str_list(values)
        if not cleaned:
            raise ValueError("categories must contain at least one non-empty category")
        return cleaned


class VendorDiscoveryBundle(BaseModel):
    """Aggregated multi-category vendor discovery result from parallel workflow execution."""

    model_config = ConfigDict(extra="forbid")

    query: VendorDiscoveryRequest
    photographers: list[VendorCandidate] = Field(default_factory=list)
    florists: list[VendorCandidate] = Field(default_factory=list)
    djs: list[VendorCandidate] = Field(default_factory=list)
    self_eval_notes: str = ""
    summary: str = ""
    generated_at: datetime = Field(default_factory=lambda: datetime.now(UTC))


class GuestRecord(BaseModel):
    """Validated guest entry with mailing address, normalized contact details, and RSVP state."""

    model_config = ConfigDict(extra="forbid")

    full_name: str
    street_address: str
    phone_number: str
    email: str | None = None
    side_or_group: str = "General"
    rsvp_status: RsvpStatus = RsvpStatus.PENDING
    party_size: int = Field(default=1, ge=1, le=20)
    plus_one_allowed: bool = False
    dietary_restrictions: list[str] = Field(default_factory=list)
    table_assignment: str | None = None
    notes: str = ""

    @field_validator("full_name")
    @classmethod
    def _validate_full_name(cls, value: str) -> str:
        cleaned = _require_non_empty_str(value, "full_name")
        if len(cleaned) > 120:
            raise ValueError("full_name must be at most 120 characters")
        return cleaned

    @field_validator("street_address", "side_or_group")
    @classmethod
    def _validate_required_text(cls, value: str, info: Any) -> str:
        return _require_non_empty_str(value, info.field_name or "field")

    @field_validator("phone_number")
    @classmethod
    def _validate_phone_number(cls, value: str) -> str:
        normalized = normalize_phone(value)
        if normalized is None:
            raise ValueError("phone_number must not be empty or whitespace")
        return normalized

    @field_validator("table_assignment")
    @classmethod
    def _normalize_optional_str(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("email")
    @classmethod
    def _validate_email(cls, value: str | None) -> str | None:
        return normalize_email(value)

    @field_validator("dietary_restrictions")
    @classmethod
    def _validate_dietary(cls, values: list[str]) -> list[str]:
        return _clean_str_list(values)


class GuestSheetSummary(BaseModel):
    """Aggregated summary of guests and RSVP counts from a guest spreadsheet."""

    model_config = ConfigDict(extra="forbid")

    spreadsheet_id: str
    worksheet_name: str
    spreadsheet_url: str = ""
    total_guests: int = Field(ge=0)
    attending_count: int = Field(ge=0)
    declined_count: int = Field(ge=0)
    pending_count: int = Field(ge=0)
    maybe_count: int = Field(ge=0)
    invited_count: int = Field(ge=0)
    total_party_headcount: int = Field(ge=0)
    dietary_summary: dict[str, int] = Field(default_factory=dict)
    guests: list[GuestRecord] = Field(default_factory=list)

    @field_validator("spreadsheet_id", "worksheet_name")
    @classmethod
    def _validate_required(cls, value: str, info: Any) -> str:
        return _require_non_empty_str(value, info.field_name or "field")
