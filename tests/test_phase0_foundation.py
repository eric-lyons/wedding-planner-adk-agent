"""Unit tests for Phase 0 configuration and schema foundation."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import pytest
from google.genai import errors as genai_errors
from pydantic import ValidationError

from wedding_planner.config import load_settings, verify_regional_models
from wedding_planner.schemas import (
    GuestRecord,
    GuestSheetSummary,
    RsvpStatus,
    ToolErrorPayload,
    ToolSuccessPayload,
    VendorCandidate,
    VendorDiscoveryBundle,
    VendorDiscoveryRequest,
    VenueCandidate,
    WeddingProfile,
)


class _FakeModelsApi:
    def __init__(self, responses: dict[str, Any]) -> None:
        self._responses = responses

    def get(self, *, model: str) -> object:
        outcome = self._responses[model]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome


class _FakeGenaiClient:
    def __init__(self, responses: dict[str, Any]) -> None:
        self.models = _FakeModelsApi(responses)


_SETTINGS_ENV_VARS = (
    "GOOGLE_GENAI_USE_VERTEXAI",
    "GOOGLE_GENAI_USE_ENTERPRISE",
    "GOOGLE_API_KEY",
    "GOOGLE_CLOUD_PROJECT",
    "GOOGLE_CLOUD_LOCATION",
    "AGENT_ENGINE_ID",
    "PLANNER_MODEL",
    "WORKER_MODEL",
    "SHEETS_BACKEND",
    "SHEETS_MOCK_DIR",
    "SHEETS_CREDENTIALS_SECRET_NAME",
    "SESSION_BACKEND",
    "SESSION_DB_URL",
    "MEMORY_BACKEND",
    "MEMORY_DB_PATH",
    "MODEL_ARMOR_PROMPT_TEMPLATE",
    "MODEL_ARMOR_RESPONSE_TEMPLATE",
    "MODEL_ARMOR_TOOL_OUTPUT_TEMPLATE",
    "CLOUD_DLP_DEIDENTIFY_TEMPLATE",
    "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS",
    "OTEL_EXPORTER_MODE",
    "LOG_LEVEL",
)


def _clear_settings_env(monkeypatch: pytest.MonkeyPatch) -> None:
    for var in _SETTINGS_ENV_VARS:
        monkeypatch.delenv(var, raising=False)


def test_load_settings_defaults_and_span_capture(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_settings_env(monkeypatch)

    settings = load_settings(dotenv_path=tmp_path / "missing.env", apply_env_defaults=True)

    assert settings.adk_capture_message_content_in_spans == "false"
    assert os.environ["ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"] == "false"
    assert settings.planner_model == "gemini-3.1-pro-preview"
    assert settings.worker_model == "gemini-3.5-flash"
    assert settings.sheets_backend == "mock"
    assert settings.session_backend == "sqlite"
    assert settings.memory_backend == "sqlite"


def test_load_settings_rejects_invalid_bool(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _clear_settings_env(monkeypatch)
    monkeypatch.setenv("GOOGLE_GENAI_USE_VERTEXAI", "maybe")
    with pytest.raises(ValueError, match="GOOGLE_GENAI_USE_VERTEXAI"):
        load_settings(dotenv_path=tmp_path / "missing.env", apply_env_defaults=False)


def test_verify_regional_models_returns_availability_and_propagates_non_404() -> None:
    client = _FakeGenaiClient(
        {
            "gemini-3.1-pro-preview": object(),
            "gemini-3.5-flash": genai_errors.APIError(404, {"error": {"message": "not found"}}),
        }
    )
    availability = verify_regional_models(
        project="demo-project",
        location="us-central1",
        models=("gemini-3.1-pro-preview", "gemini-3.5-flash"),
        client=client,  # type: ignore[arg-type]
    )
    assert availability == {"gemini-3.1-pro-preview": True, "gemini-3.5-flash": False}

    perm_client = _FakeGenaiClient(
        {
            "gemini-3.1-pro-preview": genai_errors.APIError(
                403, {"error": {"message": "permission denied"}}
            )
        }
    )
    with pytest.raises(genai_errors.APIError):
        verify_regional_models(
            project="demo-project",
            location="us-central1",
            models=("gemini-3.1-pro-preview",),
            client=perm_client,  # type: ignore[arg-type]
        )


def test_guest_record_normalizes_phone_and_email() -> None:
    guest = GuestRecord(
        full_name="  Alex Rivera ",
        street_address="  742 Evergreen Terrace, Austin, TX 78701 ",
        phone_number="(415) 555-0199",
        email="  Alex.Rivera@Example.COM ",
        side_or_group="  Bride Family ",
        rsvp_status=RsvpStatus.ATTENDING,
        party_size=2,
        dietary_restrictions=[" vegetarian ", ""],
    )
    assert guest.full_name == "Alex Rivera"
    assert guest.street_address == "742 Evergreen Terrace, Austin, TX 78701"
    assert guest.phone_number == "+14155550199"
    assert guest.email == "alex.rivera@example.com"
    assert guest.side_or_group == "Bride Family"
    assert guest.dietary_restrictions == ["vegetarian"]


def test_guest_record_rejects_invalid_phone_email_and_length() -> None:
    with pytest.raises(ValidationError):
        GuestRecord(
            full_name="Alex",
            street_address="123 Main St",
            phone_number="415-555-0199",
            email="not-an-email",
        )

    with pytest.raises(ValidationError):
        GuestRecord(
            full_name="Alex",
            street_address="123 Main St",
            phone_number="12345",
        )

    with pytest.raises(ValidationError):
        GuestRecord(
            full_name="Alex",
            street_address="123 Main St",
            phone_number="   ",
        )

    with pytest.raises(ValidationError):
        GuestRecord(
            full_name="   ",
            street_address="123 Main St",
            phone_number="415-555-0199",
        )

    with pytest.raises(ValidationError):
        GuestRecord(
            full_name="A" * 121,
            street_address="123 Main St",
            phone_number="415-555-0199",
        )

    with pytest.raises(ValidationError):
        GuestRecord(
            full_name="Alex",
            street_address="   ",
            phone_number="415-555-0199",
        )


def test_venue_vendor_summary_and_error_payload_boundaries() -> None:
    with pytest.raises(ValidationError):
        VenueCandidate(name="Garden Hall", location="Austin", capacity_min=200, capacity_max=100)

    vendor = VendorCandidate(
        name="Flora Studio",
        category="florist",
        location="Austin, TX",
        contact_phone="+44 20 7946 0958",
        contact_email="HELLO@FLORA.CO.UK",
    )
    assert vendor.contact_phone == "+442079460958"
    assert vendor.contact_email == "hello@flora.co.uk"

    discovery_req = VendorDiscoveryRequest(
        location="Austin, TX",
        guest_count=120,
        total_budget_usd=18000.0,
        style_keywords=["garden", "modern"],
    )
    assert discovery_req.categories == ["photographer", "florist", "dj"]

    bundle = VendorDiscoveryBundle(
        query=discovery_req,
        florists=[vendor],
        self_eval_notes="All three categories within regional budget norms.",
        summary="Top florist match identified.",
    )
    assert len(bundle.florists) == 1

    profile = WeddingProfile(
        couple_names=["Jordan", "Taylor"],
        city="Austin",
        estimated_guest_count=120,
        budget_usd=45000.0,
    )
    assert profile.couple_names == ["Jordan", "Taylor"]

    summary = GuestSheetSummary(
        spreadsheet_id="sheet-123",
        worksheet_name="Guests",
        spreadsheet_url="https://docs.google.com/spreadsheets/d/sheet-123",
        total_guests=0,
        attending_count=0,
        declined_count=0,
        pending_count=0,
        maybe_count=0,
        invited_count=0,
        total_party_headcount=0,
    )
    assert summary.spreadsheet_url.startswith("https://")

    err = ToolErrorPayload(
        error_code="NOT_FOUND",
        message="Guest not found",
        recovery_hint="Ask the user to verify the guest's full name before retrying.",
    )
    assert err.ok is False
    assert err.recovery_hint.startswith("Ask the user")

    default_err = ToolErrorPayload(error_code="TIMEOUT", message="Timed out")
    assert default_err.recovery_hint == "Check inputs and retry."

    with pytest.raises(ValidationError):
        ToolErrorPayload(error_code="BAD", message="Bad", recovery_hint="   ")

    ok = ToolSuccessPayload(message="Updated", data={"row": 3})
    assert ok.ok is True
