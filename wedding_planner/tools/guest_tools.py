"""ADK FunctionTools for creating and managing wedding guest list spreadsheets."""

from __future__ import annotations

from typing import Any

from google.adk.tools import FunctionTool, ToolContext
from pydantic import ValidationError

from wedding_planner.config import load_settings
from wedding_planner.schemas.errors import ToolErrorPayload, ToolSuccessPayload
from wedding_planner.schemas.models import GuestRecord, RsvpStatus
from wedding_planner.tools.sheets_adapter import (
    DuplicateGuestError,
    GuestNotFoundError,
    SheetsAdapter,
    SheetsAdapterError,
    SpreadsheetNotFoundError,
    get_sheets_adapter,
)

GUEST_SPREADSHEET_ID_STATE_KEY = "user:guest_spreadsheet_id"
GUEST_SPREADSHEET_URL_STATE_KEY = "user:guest_spreadsheet_url"

_ADAPTER_OVERRIDE: SheetsAdapter | None = None


def set_sheets_adapter_override(adapter: SheetsAdapter | None) -> None:
    """Override the active ``SheetsAdapter`` instance (intended for tests).

    Pass ``None`` to clear the override and fall back to ``load_settings()``.
    """
    global _ADAPTER_OVERRIDE
    _ADAPTER_OVERRIDE = adapter


def _resolve_adapter() -> SheetsAdapter:
    if _ADAPTER_OVERRIDE is not None:
        return _ADAPTER_OVERRIDE
    return get_sheets_adapter(load_settings())


def _resolve_spreadsheet_id(
    spreadsheet_id: str | None,
    tool_context: ToolContext | None,
) -> str | None:
    if spreadsheet_id is not None and spreadsheet_id.strip():
        return spreadsheet_id.strip()
    if tool_context is not None:
        state_id = tool_context.state.get(GUEST_SPREADSHEET_ID_STATE_KEY)
        if isinstance(state_id, str) and state_id.strip():
            return state_id.strip()
    return None


def _missing_spreadsheet_error() -> dict[str, Any]:
    return ToolErrorPayload(
        error_code="MISSING_SPREADSHEET",
        message="No guest list spreadsheet ID was provided or stored in session state.",
        recovery_hint=(
            "Call create_guest_list_spreadsheet first to create a guest list "
            "spreadsheet, or pass an explicit spreadsheet_id."
        ),
    ).model_dump(mode="json")


def _validation_error_payload(
    exc: ValidationError,
    *,
    guest_index: int | None = None,
) -> dict[str, Any]:
    clean_errors = [
        {
            "field": ".".join(str(part) for part in err.get("loc", ())) or "record",
            "message": str(err.get("msg", "invalid value")),
            "type": str(err.get("type", "value_error")),
        }
        for err in exc.errors(include_url=False, include_context=False)
    ]
    field_names = [item["field"] for item in clean_errors]
    details_text = "; ".join(f"{item['field']}: {item['message']}" for item in clean_errors)
    prefix = (
        f"Guest at index {guest_index} is invalid"
        if guest_index is not None
        else "Invalid guest record"
    )

    if "phone_number" in field_names:
        return ToolErrorPayload(
            error_code="INVALID_PHONE_FORMAT",
            message=f"{prefix}: {details_text}",
            recovery_hint=(
                "Ask the user for a valid 10-digit US phone number or 8-15 digit "
                "international phone number (for example, +14155550199) for the "
                "guest before retrying."
            ),
            details={"fields": field_names, "validation_errors": clean_errors},
        ).model_dump(mode="json")

    return ToolErrorPayload(
        error_code="INVALID_GUEST_RECORD",
        message=f"{prefix}: {details_text}",
        recovery_hint=(
            "Collect or fix the required guest fields with the user "
            f"({details_text}) before retrying. Every guest requires full_name, "
            "street_address, and phone_number."
        ),
        details={"fields": field_names, "validation_errors": clean_errors},
    ).model_dump(mode="json")


def _adapter_error_payload(exc: Exception, spreadsheet_id: str) -> dict[str, Any]:
    if isinstance(exc, SpreadsheetNotFoundError):
        return ToolErrorPayload(
            error_code="SPREADSHEET_NOT_FOUND",
            message=str(exc),
            recovery_hint=(
                "Verify the spreadsheet_id with the user or call "
                "create_guest_list_spreadsheet to create a new guest list."
            ),
            details={"spreadsheet_id": spreadsheet_id},
        ).model_dump(mode="json")
    if isinstance(exc, GuestNotFoundError):
        return ToolErrorPayload(
            error_code="GUEST_NOT_FOUND",
            message=str(exc),
            recovery_hint=(
                "Call list_wedding_guests to check the exact spelling of the "
                "guest's full_name, then retry."
            ),
            details={"spreadsheet_id": spreadsheet_id},
        ).model_dump(mode="json")
    if isinstance(exc, DuplicateGuestError):
        return ToolErrorPayload(
            error_code="DUPLICATE_GUEST",
            message=str(exc),
            recovery_hint=(
                "Use update_wedding_guest_contact to modify this existing guest, "
                "or provide a distinguishing full_name if adding a different person."
            ),
            details={"spreadsheet_id": spreadsheet_id},
        ).model_dump(mode="json")
    return ToolErrorPayload(
        error_code="SHEETS_ADAPTER_ERROR",
        message=str(exc),
        recovery_hint="Verify spreadsheet credentials and parameters, then retry.",
        retryable=True,
        details={"spreadsheet_id": spreadsheet_id},
    ).model_dump(mode="json")


def create_guest_list_spreadsheet(
    title: str,
    initial_guests: list[dict[str, Any]] | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Create a new wedding guest list spreadsheet and store its ID in session state.

    Creates the workbook with standardized headers (Full Name, Street Address,
    Phone Number, Email, Side / Group, RSVP Status, Dietary Notes), optionally
    populates initial guest rows, and stores ``user:guest_spreadsheet_id`` in
    session state for subsequent guest tools.

    Args:
        title: Non-empty spreadsheet title (for example,
            ``"Jordan & Taylor Wedding Guest List"``).
        initial_guests: Optional list of guest dictionaries to insert upon
            creation. Each entry requires ``full_name``, ``street_address``,
            and ``phone_number``, and may include ``email``, ``side_or_group``,
            ``rsvp_status``, ``party_size``, ``plus_one_allowed``,
            ``dietary_restrictions``, ``table_assignment``, and ``notes``.
        tool_context: ADK tool context injected by the runtime to store the new
            ``user:guest_spreadsheet_id`` and ``user:guest_spreadsheet_url``.

    Returns:
        ``ToolSuccessPayload`` serialized as a dict containing
        ``GuestSheetSummary`` fields and ``spreadsheet_url``, or
        ``ToolErrorPayload`` with ``INVALID_SPREADSHEET_TITLE``,
        ``INVALID_PHONE_FORMAT``, ``INVALID_GUEST_RECORD``, or
        ``SHEETS_ADAPTER_ERROR`` and an actionable ``recovery_hint``.
    """
    clean_title = title.strip() if title else ""
    if not clean_title:
        return ToolErrorPayload(
            error_code="INVALID_SPREADSHEET_TITLE",
            message="Spreadsheet title must not be empty.",
            recovery_hint="Provide a descriptive non-empty title such as 'Wedding Guest List'.",
        ).model_dump(mode="json")

    validated_guests: list[GuestRecord] = []
    for idx, raw_guest in enumerate(initial_guests or []):
        try:
            validated_guests.append(GuestRecord.model_validate(raw_guest))
        except ValidationError as exc:
            return _validation_error_payload(exc, guest_index=idx)

    try:
        adapter = _resolve_adapter()
        summary = adapter.create_spreadsheet(clean_title, validated_guests)
    except (SheetsAdapterError, ValueError, RuntimeError) as exc:
        return _adapter_error_payload(exc, clean_title)

    if tool_context is not None:
        tool_context.state[GUEST_SPREADSHEET_ID_STATE_KEY] = summary.spreadsheet_id
        tool_context.state[GUEST_SPREADSHEET_URL_STATE_KEY] = summary.spreadsheet_url

    data = summary.model_dump(mode="json")
    data["spreadsheet_url"] = summary.spreadsheet_url
    return ToolSuccessPayload(
        message=(
            f"Created guest list spreadsheet '{clean_title}' "
            f"({summary.total_guests} initial guest(s))."
        ),
        data=data,
    ).model_dump(mode="json")


def add_wedding_guests(
    guests: list[dict[str, Any]],
    spreadsheet_id: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Validate and append one or more guests to the wedding guest spreadsheet.

    Every guest must include a full name, street mailing address, and valid
    phone number before writing to the sheet. Falls back to
    ``user:guest_spreadsheet_id`` in session state when ``spreadsheet_id`` is
    omitted.

    Args:
        guests: Non-empty list of guest dictionaries. Required keys per guest:
            ``full_name``, ``street_address``, and ``phone_number``. Optional
            keys: ``email``, ``side_or_group``, ``rsvp_status``,
            ``party_size``, ``plus_one_allowed``, ``dietary_restrictions``,
            ``table_assignment``, and ``notes``.
        spreadsheet_id: Optional target spreadsheet ID. If omitted, uses
            ``user:guest_spreadsheet_id`` from ``tool_context.state``.
        tool_context: ADK tool context injected by the runtime.

    Returns:
        ``ToolSuccessPayload`` serialized as a dict with updated
        ``GuestSheetSummary`` data, or ``ToolErrorPayload`` with
        ``MISSING_SPREADSHEET``, ``INVALID_PHONE_FORMAT``,
        ``INVALID_GUEST_RECORD``, ``DUPLICATE_GUEST``, or
        ``SPREADSHEET_NOT_FOUND`` and a specific ``recovery_hint``.
    """
    target_id = _resolve_spreadsheet_id(spreadsheet_id, tool_context)
    if target_id is None:
        return _missing_spreadsheet_error()

    if not guests:
        return ToolErrorPayload(
            error_code="INVALID_GUEST_RECORD",
            message="guests must contain at least one guest record.",
            recovery_hint=(
                "Provide at least one guest dictionary containing full_name, "
                "street_address, and phone_number."
            ),
        ).model_dump(mode="json")

    validated_guests: list[GuestRecord] = []
    for idx, raw_guest in enumerate(guests):
        try:
            validated_guests.append(GuestRecord.model_validate(raw_guest))
        except ValidationError as exc:
            return _validation_error_payload(exc, guest_index=idx)

    try:
        adapter = _resolve_adapter()
        summary = adapter.append_guests(target_id, validated_guests)
    except (SheetsAdapterError, ValueError, RuntimeError) as exc:
        return _adapter_error_payload(exc, target_id)

    return ToolSuccessPayload(
        message=f"Added {len(validated_guests)} guest(s) to spreadsheet '{target_id}'.",
        data=summary.model_dump(mode="json"),
    ).model_dump(mode="json")


def update_wedding_guest_contact(
    guest_name: str,
    updated_fields: dict[str, Any],
    spreadsheet_id: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Update contact, address, RSVP, or dietary fields for an existing guest.

    Matches the guest case-insensitively by ``full_name`` and validates the
    resulting record with ``GuestRecord`` before persisting changes.

    Args:
        guest_name: Full name of the existing guest to update.
        updated_fields: Dictionary of ``GuestRecord`` fields to update (for
            example, ``{"rsvp_status": "attending", "phone_number": "415-555-0199"}``).
        spreadsheet_id: Optional target spreadsheet ID. If omitted, uses
            ``user:guest_spreadsheet_id`` from ``tool_context.state``.
        tool_context: ADK tool context injected by the runtime.

    Returns:
        ``ToolSuccessPayload`` serialized as a dict containing the updated
        ``guest`` record, or ``ToolErrorPayload`` with ``MISSING_SPREADSHEET``,
        ``GUEST_NOT_FOUND``, ``INVALID_PHONE_FORMAT``, or
        ``INVALID_GUEST_RECORD`` and an actionable ``recovery_hint``.
    """
    clean_name = guest_name.strip() if guest_name else ""
    if not clean_name:
        return ToolErrorPayload(
            error_code="INVALID_GUEST_RECORD",
            message="guest_name must not be empty.",
            recovery_hint="Provide the guest's full_name or call list_wedding_guests first.",
        ).model_dump(mode="json")

    if not updated_fields:
        return ToolErrorPayload(
            error_code="INVALID_GUEST_RECORD",
            message="updated_fields must contain at least one field to update.",
            recovery_hint=(
                "Specify one or more fields to update such as rsvp_status, "
                "phone_number, street_address, email, side_or_group, or "
                "dietary_restrictions."
            ),
        ).model_dump(mode="json")

    target_id = _resolve_spreadsheet_id(spreadsheet_id, tool_context)
    if target_id is None:
        return _missing_spreadsheet_error()

    try:
        adapter = _resolve_adapter()
        updated_guest = adapter.update_guest(target_id, clean_name, updated_fields)
    except ValidationError as exc:
        return _validation_error_payload(exc)
    except (SheetsAdapterError, ValueError, RuntimeError) as exc:
        return _adapter_error_payload(exc, target_id)

    return ToolSuccessPayload(
        message=f"Updated guest '{updated_guest.full_name}'.",
        data={
            "spreadsheet_id": target_id,
            "guest": updated_guest.model_dump(mode="json"),
        },
    ).model_dump(mode="json")


def remove_wedding_guest(
    guest_name: str,
    reason: str,
    spreadsheet_id: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """Remove an existing guest from the wedding guest spreadsheet.

    Requires an explicit reason for auditability and confirmation before
    deleting the row.

    Args:
        guest_name: Full name of the guest to remove.
        reason: Non-empty human-readable reason for removing the guest (for
            example, ``"Duplicate entry"`` or ``"Couple requested removal"``).
        spreadsheet_id: Optional target spreadsheet ID. If omitted, uses
            ``user:guest_spreadsheet_id`` from ``tool_context.state``.
        tool_context: ADK tool context injected by the runtime.

    Returns:
        ``ToolSuccessPayload`` serialized as a dict containing ``removed_guest``
        and ``reason``, or ``ToolErrorPayload`` with ``MISSING_SPREADSHEET``,
        ``GUEST_NOT_FOUND``, or ``INVALID_GUEST_RECORD`` and a clear
        ``recovery_hint``.
    """
    clean_name = guest_name.strip() if guest_name else ""
    if not clean_name:
        return ToolErrorPayload(
            error_code="INVALID_GUEST_RECORD",
            message="guest_name must not be empty.",
            recovery_hint="Provide the guest's full_name or call list_wedding_guests first.",
        ).model_dump(mode="json")

    clean_reason = reason.strip() if reason else ""
    if not clean_reason:
        return ToolErrorPayload(
            error_code="INVALID_REMOVAL_REASON",
            message="reason must not be empty when removing a guest.",
            recovery_hint="Ask the user or state a brief reason before calling remove_wedding_guest.",
        ).model_dump(mode="json")

    target_id = _resolve_spreadsheet_id(spreadsheet_id, tool_context)
    if target_id is None:
        return _missing_spreadsheet_error()

    try:
        adapter = _resolve_adapter()
        removed_guest = adapter.remove_guest(target_id, clean_name)
    except (SheetsAdapterError, ValueError, RuntimeError) as exc:
        return _adapter_error_payload(exc, target_id)

    return ToolSuccessPayload(
        message=f"Removed guest '{removed_guest.full_name}'.",
        data={
            "spreadsheet_id": target_id,
            "reason": clean_reason,
            "removed_guest": removed_guest.model_dump(mode="json"),
        },
    ).model_dump(mode="json")


def list_wedding_guests(
    rsvp_filter: str | None = None,
    group_filter: str | None = None,
    spreadsheet_id: str | None = None,
    tool_context: ToolContext | None = None,
) -> dict[str, Any]:
    """List wedding guests and RSVP counts from the guest list spreadsheet.

    Read-only query that supports filtering by RSVP status or side/group and
    falls back to ``user:guest_spreadsheet_id`` when ``spreadsheet_id`` is
    omitted.

    Args:
        rsvp_filter: Optional RSVP status filter (one of ``"pending"``,
            ``"invited"``, ``"attending"``, ``"declined"``, ``"maybe"``).
        group_filter: Optional case-insensitive side or group filter (for
            example, ``"Bride Family"``).
        spreadsheet_id: Optional target spreadsheet ID. If omitted, uses
            ``user:guest_spreadsheet_id`` from ``tool_context.state``.
        tool_context: ADK tool context injected by the runtime.

    Returns:
        ``ToolSuccessPayload`` serialized as a dict containing
        ``GuestSheetSummary`` data, or ``ToolErrorPayload`` with
        ``MISSING_SPREADSHEET``, ``INVALID_RSVP_FILTER``, or
        ``SPREADSHEET_NOT_FOUND`` and a helpful ``recovery_hint``.
    """
    parsed_rsvp: RsvpStatus | None = None
    if rsvp_filter is not None and rsvp_filter.strip():
        normalized = rsvp_filter.strip().lower()
        try:
            parsed_rsvp = RsvpStatus(normalized)
        except ValueError:
            allowed = ", ".join(status.value for status in RsvpStatus)
            return ToolErrorPayload(
                error_code="INVALID_RSVP_FILTER",
                message=f"Unsupported rsvp_filter {rsvp_filter!r}.",
                recovery_hint=f"Pass one of the supported RSVP statuses ({allowed}) or omit rsvp_filter.",
            ).model_dump(mode="json")

    clean_group = group_filter.strip() if group_filter and group_filter.strip() else None

    target_id = _resolve_spreadsheet_id(spreadsheet_id, tool_context)
    if target_id is None:
        return _missing_spreadsheet_error()

    try:
        adapter = _resolve_adapter()
        summary = adapter.list_guests(
            target_id,
            rsvp_filter=parsed_rsvp,
            group_filter=clean_group,
        )
    except (SheetsAdapterError, ValueError, RuntimeError) as exc:
        return _adapter_error_payload(exc, target_id)

    return ToolSuccessPayload(
        message=f"Retrieved {summary.total_guests} guest(s) from '{target_id}'.",
        data=summary.model_dump(mode="json"),
    ).model_dump(mode="json")


def build_guest_function_tools() -> list[FunctionTool]:
    """Build ADK FunctionTools for guest management with HITL confirmation on writes.

    The four state-mutating tools require explicit user confirmation
    (``require_confirmation=True``), while ``list_wedding_guests`` executes
    read-only without confirmation.
    """
    return [
        FunctionTool(create_guest_list_spreadsheet, require_confirmation=True),
        FunctionTool(add_wedding_guests, require_confirmation=True),
        FunctionTool(update_wedding_guest_contact, require_confirmation=True),
        FunctionTool(remove_wedding_guest, require_confirmation=True),
        FunctionTool(list_wedding_guests, require_confirmation=False),
    ]
