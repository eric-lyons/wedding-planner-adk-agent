"""ADK tools for saving and retrieving the user's wedding planning profile."""

from __future__ import annotations

from typing import Any

from google.adk.tools import ToolContext
from pydantic import ValidationError

from wedding_planner.schemas.errors import ToolErrorPayload, ToolSuccessPayload
from wedding_planner.schemas.models import WeddingProfile

WEDDING_PROFILE_STATE_KEY = "user:wedding_profile"


def _clean_optional_str(value: str | None) -> str | None:
    if value is None:
        return None
    stripped = value.strip()
    return stripped or None


def save_wedding_profile(
    couple_names: list[str],
    city: str,
    estimated_guest_count: int,
    budget_usd: float,
    target_season: str | None = None,
    event_date: str | None = None,
    region: str | None = None,
    style_preferences: list[str] | None = None,
    must_haves: list[str] | None = None,
    dietary_notes: list[str] | None = None,
    notes: str = "",
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Validate and save the couple's wedding profile to user session state.

    Call this tool once the user provides their core wedding planning details
    and before running venue or vendor searches so downstream recommendations
    stay grounded in their guest count, budget, and location.

    Args:
        couple_names: List of partner names for the couple (at least one
            non-empty name).
        city: Primary wedding city (for example, ``"Austin"``).
        estimated_guest_count: Positive estimated number of guests (1 to 5000).
        budget_usd: Total wedding budget in US dollars (must be greater than 0).
        target_season: Optional season or timeframe (for example,
            ``"Autumn 2027"``) when an exact date is not yet chosen.
        event_date: Optional exact wedding date in ISO-8601 ``YYYY-MM-DD``
            format.
        region: Optional state, province, or broader region (for example,
            ``"Texas"`` or ``"Hill Country"``).
        style_preferences: Optional list of aesthetic or vibe keywords (for
            example, ``["garden", "candlelit"]``).
        must_haves: Optional list of non-negotiable venue or event
            requirements (for example, ``["wheelchair accessible"]``).
        dietary_notes: Optional list of key dietary accommodations to plan for.
        notes: Free-form planning notes or constraints.
        tool_context: ADK tool context injected by the runtime for persisting
            state under ``user:wedding_profile``.

    Returns:
        On success, ``ToolSuccessPayload`` serialized as a dict with
        ``ok=True`` and ``data["profile"]`` containing the validated profile.
        On validation failure, ``ToolErrorPayload`` with
        ``error_code="INVALID_WEDDING_PROFILE"`` and a ``recovery_hint``
        explaining which fields need clarification from the user.
    """
    try:
        profile = WeddingProfile(
            couple_names=couple_names,
            city=city,
            estimated_guest_count=estimated_guest_count,
            budget_usd=budget_usd,
            target_season=_clean_optional_str(target_season),
            event_date=_clean_optional_str(event_date),  # type: ignore[arg-type]
            region=_clean_optional_str(region),
            style_preferences=style_preferences or [],
            must_haves=must_haves or [],
            dietary_notes=dietary_notes or [],
            notes=notes.strip() if notes else "",
        )
    except ValidationError as exc:
        clean_errors = [
            {
                "field": ".".join(str(part) for part in err.get("loc", ())) or "profile",
                "message": str(err.get("msg", "invalid value")),
                "type": str(err.get("type", "value_error")),
            }
            for err in exc.errors(include_url=False, include_context=False)
        ]
        field_issues = "; ".join(f"{item['field']}: {item['message']}" for item in clean_errors)
        return ToolErrorPayload(
            error_code="INVALID_WEDDING_PROFILE",
            message=f"Wedding profile validation failed: {field_issues}",
            recovery_hint=(
                "Ask the user to clarify the invalid wedding profile fields "
                f"({field_issues}) and call save_wedding_profile again. Use "
                "YYYY-MM-DD format if specifying event_date."
            ),
            details={"validation_errors": clean_errors},
        ).model_dump(mode="json")

    profile_data = profile.model_dump(mode="json")
    if tool_context is not None:
        tool_context.state[WEDDING_PROFILE_STATE_KEY] = profile_data

    return ToolSuccessPayload(
        message=(
            f"Saved wedding profile for {' & '.join(profile.couple_names)} "
            f"in {profile.city}."
        ),
        data={
            "profile": profile_data,
            "persisted_to_state": tool_context is not None,
        },
    ).model_dump(mode="json")


def get_wedding_profile(tool_context: ToolContext | None = None) -> dict[str, Any]:
    """Retrieve the saved wedding profile from user session state.

    Call this tool before planning venues, vendors, or budgets when the profile
    may already have been saved earlier in the conversation or in a previous
    session.

    Args:
        tool_context: ADK tool context injected by the runtime containing
            ``user:wedding_profile`` state.

    Returns:
        On success, ``ToolSuccessPayload`` serialized as a dict with
        ``ok=True`` and ``data["profile"]``. If no context or profile exists,
        returns ``ToolErrorPayload`` with ``error_code="MISSING_TOOL_CONTEXT"``
        or ``"PROFILE_NOT_FOUND"`` and a ``recovery_hint`` guiding the model
        to collect details and call ``save_wedding_profile``.
    """
    if tool_context is None:
        return ToolErrorPayload(
            error_code="MISSING_TOOL_CONTEXT",
            message="Cannot retrieve wedding profile without an active ADK tool context.",
            recovery_hint=(
                "Ask the user to share their couple names, city, estimated guest "
                "count, and budget in USD, then call save_wedding_profile."
            ),
        ).model_dump(mode="json")

    raw_profile = tool_context.state.get(WEDDING_PROFILE_STATE_KEY)
    if raw_profile is None:
        return ToolErrorPayload(
            error_code="PROFILE_NOT_FOUND",
            message="No wedding profile has been saved in user state yet.",
            recovery_hint=(
                "Ask the user for their couple names, wedding city, estimated "
                "guest count, and budget in USD, then call save_wedding_profile."
            ),
        ).model_dump(mode="json")

    try:
        profile = WeddingProfile.model_validate(raw_profile)
    except ValidationError as exc:
        return ToolErrorPayload(
            error_code="INVALID_WEDDING_PROFILE",
            message=f"Stored wedding profile is invalid: {exc}",
            recovery_hint=(
                "Confirm the couple's wedding details with the user and call "
                "save_wedding_profile to overwrite the stored profile."
            ),
        ).model_dump(mode="json")

    return ToolSuccessPayload(
        message=(
            f"Loaded wedding profile for {' & '.join(profile.couple_names)} "
            f"in {profile.city}."
        ),
        data={"profile": profile.model_dump(mode="json")},
    ).model_dump(mode="json")
