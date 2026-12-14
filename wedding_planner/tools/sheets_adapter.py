"""Guest list spreadsheet adapters for Google Sheets and local atomic JSON/CSV storage."""

from __future__ import annotations

import csv
import json
import os
import re
import tempfile
import uuid
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

import gspread
from google.oauth2 import service_account

from wedding_planner.config import Settings
from wedding_planner.schemas.models import GuestRecord, GuestSheetSummary, RsvpStatus
from wedding_planner.tools.secret_manager import fetch_secret_payload

GUEST_SHEET_COLUMNS: list[str] = [
    "Full Name",
    "Street Address",
    "Phone Number",
    "Email",
    "Side / Group",
    "RSVP Status",
    "Dietary Notes",
]

DEFAULT_WORKSHEET_NAME = "Guests"
DEFAULT_SHEETS_SCOPES: tuple[str, ...] = (
    "https://www.googleapis.com/auth/spreadsheets",
    "https://www.googleapis.com/auth/drive",
)


class SheetsAdapterError(RuntimeError):
    """Base error raised by guest spreadsheet adapters."""


class SpreadsheetNotFoundError(SheetsAdapterError):
    """Raised when a target guest spreadsheet ID cannot be located."""


class GuestNotFoundError(SheetsAdapterError):
    """Raised when a named guest cannot be found in a spreadsheet."""


class DuplicateGuestError(SheetsAdapterError):
    """Raised when attempting to add a guest whose full name already exists."""


@runtime_checkable
class SheetsAdapter(Protocol):
    """Protocol abstracting guest list persistence across local mock and Google Sheets."""

    def create_spreadsheet(
        self,
        title: str,
        initial_guests: Sequence[GuestRecord] = (),
    ) -> GuestSheetSummary:
        """Create a new guest list workbook with standard headers and optional guests."""

    def append_guests(
        self,
        spreadsheet_id: str,
        guests: Sequence[GuestRecord],
    ) -> GuestSheetSummary:
        """Append one or more validated guest records to an existing workbook."""

    def list_guests(
        self,
        spreadsheet_id: str,
        *,
        rsvp_filter: RsvpStatus | None = None,
        group_filter: str | None = None,
    ) -> GuestSheetSummary:
        """List guests and RSVP summary counts, optionally filtered by RSVP or group."""

    def update_guest(
        self,
        spreadsheet_id: str,
        guest_name: str,
        updated_fields: dict[str, Any],
    ) -> GuestRecord:
        """Update an existing guest matched by full name and return the updated record."""

    def remove_guest(
        self,
        spreadsheet_id: str,
        guest_name: str,
    ) -> GuestRecord:
        """Remove an existing guest matched by full name and return the removed record."""


def _require_non_empty(value: str, field_name: str) -> str:
    cleaned = value.strip() if value else ""
    if not cleaned:
        raise ValueError(f"{field_name} must not be empty or whitespace")
    return cleaned


def _validate_spreadsheet_id(spreadsheet_id: str) -> str:
    clean_id = _require_non_empty(spreadsheet_id, "spreadsheet_id")
    if "/" in clean_id or "\\" in clean_id or ".." in clean_id:
        raise ValueError(f"Invalid spreadsheet_id: {spreadsheet_id!r}")
    return clean_id


def _normalize_name_key(full_name: str) -> str:
    return " ".join(full_name.strip().lower().split())


def _guest_to_row(guest: GuestRecord) -> list[str]:
    return [
        guest.full_name,
        guest.street_address,
        guest.phone_number,
        guest.email or "",
        guest.side_or_group,
        guest.rsvp_status.value,
        ", ".join(guest.dietary_restrictions),
    ]


def _row_to_guest(row: Sequence[Any]) -> GuestRecord:
    padded = [str(row[idx]).strip() if idx < len(row) and row[idx] is not None else "" for idx in range(7)]
    dietary = [item.strip() for item in padded[6].split(",") if item.strip()] if padded[6] else []
    rsvp_raw = padded[5].lower() if padded[5] else RsvpStatus.PENDING.value
    side_or_group = padded[4] or "General"
    email = padded[3] or None
    return GuestRecord(
        full_name=padded[0],
        street_address=padded[1],
        phone_number=padded[2],
        email=email,
        side_or_group=side_or_group,
        rsvp_status=RsvpStatus(rsvp_raw),
        dietary_restrictions=dietary,
    )


def _summarize_guests(
    *,
    spreadsheet_id: str,
    worksheet_name: str,
    spreadsheet_url: str,
    guests: Sequence[GuestRecord],
) -> GuestSheetSummary:
    counts = {status: 0 for status in RsvpStatus}
    headcount = 0
    dietary_summary: dict[str, int] = {}

    for guest in guests:
        counts[guest.rsvp_status] += 1
        headcount += guest.party_size
        for note in guest.dietary_restrictions:
            key = note.strip().lower()
            if key:
                dietary_summary[key] = dietary_summary.get(key, 0) + 1

    return GuestSheetSummary(
        spreadsheet_id=spreadsheet_id,
        worksheet_name=worksheet_name,
        spreadsheet_url=spreadsheet_url,
        total_guests=len(guests),
        attending_count=counts[RsvpStatus.ATTENDING],
        declined_count=counts[RsvpStatus.DECLINED],
        pending_count=counts[RsvpStatus.PENDING],
        maybe_count=counts[RsvpStatus.MAYBE],
        invited_count=counts[RsvpStatus.INVITED],
        total_party_headcount=headcount,
        dietary_summary=dietary_summary,
        guests=list(guests),
    )


def _filter_guests(
    guests: Sequence[GuestRecord],
    *,
    rsvp_filter: RsvpStatus | None = None,
    group_filter: str | None = None,
) -> list[GuestRecord]:
    clean_group = group_filter.strip().lower() if group_filter and group_filter.strip() else None
    result: list[GuestRecord] = []
    for guest in guests:
        if rsvp_filter is not None and guest.rsvp_status != rsvp_filter:
            continue
        if clean_group is not None and guest.side_or_group.strip().lower() != clean_group:
            continue
        result.append(guest)
    return result


def _merge_guest_update(existing: GuestRecord, updated_fields: dict[str, Any]) -> GuestRecord:
    if not updated_fields:
        raise ValueError("updated_fields must contain at least one field to update")
    merged = existing.model_dump()
    merged.update(updated_fields)
    return GuestRecord.model_validate(merged)


def _check_no_duplicate_guests(
    existing: Sequence[GuestRecord],
    additions: Sequence[GuestRecord],
) -> None:
    seen = {_normalize_name_key(guest.full_name) for guest in existing}
    for candidate in additions:
        key = _normalize_name_key(candidate.full_name)
        if key in seen:
            raise DuplicateGuestError(
                f"Guest '{candidate.full_name}' already exists in this spreadsheet."
            )
        seen.add(key)


def _atomic_write_text(path: Path, content: str, *, newline: str | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=path.parent,
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline=newline) as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)
        raise


def _render_csv(guests: Sequence[GuestRecord]) -> str:
    from io import StringIO

    buf = StringIO()
    writer = csv.writer(buf, lineterminator="\n")
    writer.writerow(GUEST_SHEET_COLUMNS)
    for guest in guests:
        writer.writerow(_guest_to_row(guest))
    return buf.getvalue()


class LocalMockSheetsAdapter:
    """File-backed mock spreadsheet adapter using atomic JSON + synced CSV exports."""

    def __init__(self, storage_dir: Path | str) -> None:
        raw_dir = str(storage_dir).strip() if isinstance(storage_dir, str) else str(storage_dir)
        if not raw_dir:
            raise ValueError("storage_dir must not be empty")
        self.storage_dir = Path(raw_dir)

    def _json_path(self, spreadsheet_id: str) -> Path:
        clean_id = _validate_spreadsheet_id(spreadsheet_id)
        return self.storage_dir / f"{clean_id}.json"

    def _csv_path(self, spreadsheet_id: str) -> Path:
        clean_id = _validate_spreadsheet_id(spreadsheet_id)
        return self.storage_dir / f"{clean_id}.csv"

    def _load_workbook(self, spreadsheet_id: str) -> dict[str, Any]:
        json_path = self._json_path(spreadsheet_id)
        if not json_path.exists():
            raise SpreadsheetNotFoundError(
                f"Mock guest spreadsheet '{spreadsheet_id}' does not exist."
            )
        raw = json.loads(json_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            raise SheetsAdapterError(f"Corrupt mock workbook at {json_path}")
        return raw

    def _persist_workbook(
        self,
        *,
        spreadsheet_id: str,
        title: str,
        worksheet_name: str,
        guests: Sequence[GuestRecord],
    ) -> GuestSheetSummary:
        json_path = self._json_path(spreadsheet_id)
        csv_path = self._csv_path(spreadsheet_id)
        spreadsheet_url = csv_path.resolve().as_uri()
        payload = {
            "spreadsheet_id": spreadsheet_id,
            "title": title,
            "worksheet_name": worksheet_name,
            "spreadsheet_url": spreadsheet_url,
            "columns": GUEST_SHEET_COLUMNS,
            "guests": [guest.model_dump(mode="json") for guest in guests],
        }
        _atomic_write_text(json_path, json.dumps(payload, indent=2) + "\n")
        _atomic_write_text(csv_path, _render_csv(guests), newline="")
        return _summarize_guests(
            spreadsheet_id=spreadsheet_id,
            worksheet_name=worksheet_name,
            spreadsheet_url=spreadsheet_url,
            guests=guests,
        )

    def create_spreadsheet(
        self,
        title: str,
        initial_guests: Sequence[GuestRecord] = (),
    ) -> GuestSheetSummary:
        clean_title = _require_non_empty(title, "title")
        validated = [GuestRecord.model_validate(item) for item in initial_guests]
        _check_no_duplicate_guests((), validated)

        slug = re.sub(r"[^a-z0-9]+", "-", clean_title.lower()).strip("-") or "guests"
        spreadsheet_id = f"mock-{slug[:24]}-{uuid.uuid4().hex[:8]}"
        return self._persist_workbook(
            spreadsheet_id=spreadsheet_id,
            title=clean_title,
            worksheet_name=DEFAULT_WORKSHEET_NAME,
            guests=validated,
        )

    def append_guests(
        self,
        spreadsheet_id: str,
        guests: Sequence[GuestRecord],
    ) -> GuestSheetSummary:
        workbook = self._load_workbook(spreadsheet_id)
        existing = [GuestRecord.model_validate(item) for item in workbook.get("guests", [])]
        additions = [GuestRecord.model_validate(item) for item in guests]
        if not additions:
            raise ValueError("guests must contain at least one guest record")
        _check_no_duplicate_guests(existing, additions)
        combined = [*existing, *additions]
        return self._persist_workbook(
            spreadsheet_id=workbook["spreadsheet_id"],
            title=workbook["title"],
            worksheet_name=workbook.get("worksheet_name", DEFAULT_WORKSHEET_NAME),
            guests=combined,
        )

    def list_guests(
        self,
        spreadsheet_id: str,
        *,
        rsvp_filter: RsvpStatus | None = None,
        group_filter: str | None = None,
    ) -> GuestSheetSummary:
        workbook = self._load_workbook(spreadsheet_id)
        all_guests = [GuestRecord.model_validate(item) for item in workbook.get("guests", [])]
        filtered = _filter_guests(all_guests, rsvp_filter=rsvp_filter, group_filter=group_filter)
        return _summarize_guests(
            spreadsheet_id=workbook["spreadsheet_id"],
            worksheet_name=workbook.get("worksheet_name", DEFAULT_WORKSHEET_NAME),
            spreadsheet_url=workbook.get("spreadsheet_url", self._csv_path(spreadsheet_id).resolve().as_uri()),
            guests=filtered,
        )

    def update_guest(
        self,
        spreadsheet_id: str,
        guest_name: str,
        updated_fields: dict[str, Any],
    ) -> GuestRecord:
        target_key = _normalize_name_key(_require_non_empty(guest_name, "guest_name"))
        workbook = self._load_workbook(spreadsheet_id)
        guests = [GuestRecord.model_validate(item) for item in workbook.get("guests", [])]

        match_idx = next(
            (idx for idx, guest in enumerate(guests) if _normalize_name_key(guest.full_name) == target_key),
            None,
        )
        if match_idx is None:
            raise GuestNotFoundError(
                f"Guest '{guest_name.strip()}' was not found in spreadsheet '{spreadsheet_id}'."
            )

        updated = _merge_guest_update(guests[match_idx], updated_fields)
        other_guests = [guest for idx, guest in enumerate(guests) if idx != match_idx]
        _check_no_duplicate_guests(other_guests, [updated])
        guests[match_idx] = updated

        self._persist_workbook(
            spreadsheet_id=workbook["spreadsheet_id"],
            title=workbook["title"],
            worksheet_name=workbook.get("worksheet_name", DEFAULT_WORKSHEET_NAME),
            guests=guests,
        )
        return updated

    def remove_guest(
        self,
        spreadsheet_id: str,
        guest_name: str,
    ) -> GuestRecord:
        target_key = _normalize_name_key(_require_non_empty(guest_name, "guest_name"))
        workbook = self._load_workbook(spreadsheet_id)
        guests = [GuestRecord.model_validate(item) for item in workbook.get("guests", [])]

        match_idx = next(
            (idx for idx, guest in enumerate(guests) if _normalize_name_key(guest.full_name) == target_key),
            None,
        )
        if match_idx is None:
            raise GuestNotFoundError(
                f"Guest '{guest_name.strip()}' was not found in spreadsheet '{spreadsheet_id}'."
            )

        removed = guests.pop(match_idx)
        self._persist_workbook(
            spreadsheet_id=workbook["spreadsheet_id"],
            title=workbook["title"],
            worksheet_name=workbook.get("worksheet_name", DEFAULT_WORKSHEET_NAME),
            guests=guests,
        )
        return removed


class GoogleSheetsAdapter:
    """Google Sheets adapter backed by runtime Secret Manager credentials and gspread."""

    def __init__(
        self,
        secret_name: str,
        *,
        client_factory: Callable[[Any], Any] | None = None,
        secret_client: Any = None,
        scopes: Sequence[str] | None = None,
    ) -> None:
        self._secret_name = _require_non_empty(secret_name, "secret_name")
        self._client_factory = client_factory
        self._secret_client = secret_client
        self._scopes = tuple(scopes) if scopes is not None else DEFAULT_SHEETS_SCOPES
        self._client: Any = None

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client

        payload = fetch_secret_payload(self._secret_name, client=self._secret_client)
        try:
            service_account_info = json.loads(payload)
        except json.JSONDecodeError as exc:
            raise SheetsAdapterError(
                f"Secret '{self._secret_name}' does not contain valid service account JSON: {exc}"
            ) from exc

        if not isinstance(service_account_info, dict):
            raise SheetsAdapterError(
                f"Secret '{self._secret_name}' must contain a JSON object for service account credentials."
            )

        credentials = service_account.Credentials.from_service_account_info(
            service_account_info,
            scopes=list(self._scopes),
        )
        factory = self._client_factory or gspread.authorize
        self._client = factory(credentials)
        return self._client

    def _open_spreadsheet(self, spreadsheet_id: str) -> Any:
        clean_id = _require_non_empty(spreadsheet_id, "spreadsheet_id")
        client = self._get_client()
        try:
            return client.open_by_key(clean_id)
        except gspread.exceptions.SpreadsheetNotFound as exc:
            raise SpreadsheetNotFoundError(
                f"Google Spreadsheet '{clean_id}' was not found."
            ) from exc

    @staticmethod
    def _spreadsheet_url(spreadsheet: Any) -> str:
        url = getattr(spreadsheet, "url", "")
        if isinstance(url, str) and url.strip():
            return url.strip()
        return f"https://docs.google.com/spreadsheets/d/{spreadsheet.id}"

    @staticmethod
    def _read_guest_rows(worksheet: Any) -> list[tuple[int, GuestRecord]]:
        values = worksheet.get_all_values()
        if not values:
            return []
        rows: list[tuple[int, GuestRecord]] = []
        for sheet_row_index, row in enumerate(values[1:], start=2):
            if not any(str(cell).strip() for cell in row):
                continue
            rows.append((sheet_row_index, _row_to_guest(row)))
        return rows

    def create_spreadsheet(
        self,
        title: str,
        initial_guests: Sequence[GuestRecord] = (),
    ) -> GuestSheetSummary:
        clean_title = _require_non_empty(title, "title")
        validated = [GuestRecord.model_validate(item) for item in initial_guests]
        _check_no_duplicate_guests((), validated)

        client = self._get_client()
        spreadsheet = client.create(clean_title)
        worksheet = spreadsheet.sheet1
        worksheet.update(values=[GUEST_SHEET_COLUMNS], range_name="A1:G1")
        worksheet.freeze(rows=1)
        worksheet.format("A1:G1", {"textFormat": {"bold": True}})

        if validated:
            worksheet.append_rows(
                [_guest_to_row(guest) for guest in validated],
                value_input_option="USER_ENTERED",
            )

        return _summarize_guests(
            spreadsheet_id=spreadsheet.id,
            worksheet_name=getattr(worksheet, "title", DEFAULT_WORKSHEET_NAME),
            spreadsheet_url=self._spreadsheet_url(spreadsheet),
            guests=validated,
        )

    def append_guests(
        self,
        spreadsheet_id: str,
        guests: Sequence[GuestRecord],
    ) -> GuestSheetSummary:
        additions = [GuestRecord.model_validate(item) for item in guests]
        if not additions:
            raise ValueError("guests must contain at least one guest record")

        spreadsheet = self._open_spreadsheet(spreadsheet_id)
        worksheet = spreadsheet.sheet1
        existing_rows = self._read_guest_rows(worksheet)
        existing_guests = [record for _, record in existing_rows]
        _check_no_duplicate_guests(existing_guests, additions)

        worksheet.append_rows(
            [_guest_to_row(guest) for guest in additions],
            value_input_option="USER_ENTERED",
        )
        combined = [*existing_guests, *additions]
        return _summarize_guests(
            spreadsheet_id=spreadsheet.id,
            worksheet_name=getattr(worksheet, "title", DEFAULT_WORKSHEET_NAME),
            spreadsheet_url=self._spreadsheet_url(spreadsheet),
            guests=combined,
        )

    def list_guests(
        self,
        spreadsheet_id: str,
        *,
        rsvp_filter: RsvpStatus | None = None,
        group_filter: str | None = None,
    ) -> GuestSheetSummary:
        spreadsheet = self._open_spreadsheet(spreadsheet_id)
        worksheet = spreadsheet.sheet1
        all_guests = [record for _, record in self._read_guest_rows(worksheet)]
        filtered = _filter_guests(all_guests, rsvp_filter=rsvp_filter, group_filter=group_filter)
        return _summarize_guests(
            spreadsheet_id=spreadsheet.id,
            worksheet_name=getattr(worksheet, "title", DEFAULT_WORKSHEET_NAME),
            spreadsheet_url=self._spreadsheet_url(spreadsheet),
            guests=filtered,
        )

    def update_guest(
        self,
        spreadsheet_id: str,
        guest_name: str,
        updated_fields: dict[str, Any],
    ) -> GuestRecord:
        target_key = _normalize_name_key(_require_non_empty(guest_name, "guest_name"))
        spreadsheet = self._open_spreadsheet(spreadsheet_id)
        worksheet = spreadsheet.sheet1
        indexed_rows = self._read_guest_rows(worksheet)

        match = next(
            (
                (row_idx, record)
                for row_idx, record in indexed_rows
                if _normalize_name_key(record.full_name) == target_key
            ),
            None,
        )
        if match is None:
            raise GuestNotFoundError(
                f"Guest '{guest_name.strip()}' was not found in spreadsheet '{spreadsheet_id}'."
            )

        row_idx, existing = match
        updated = _merge_guest_update(existing, updated_fields)
        other_guests = [record for idx, record in indexed_rows if idx != row_idx]
        _check_no_duplicate_guests(other_guests, [updated])

        worksheet.update(values=[_guest_to_row(updated)], range_name=f"A{row_idx}:G{row_idx}")
        return updated

    def remove_guest(
        self,
        spreadsheet_id: str,
        guest_name: str,
    ) -> GuestRecord:
        target_key = _normalize_name_key(_require_non_empty(guest_name, "guest_name"))
        spreadsheet = self._open_spreadsheet(spreadsheet_id)
        worksheet = spreadsheet.sheet1
        indexed_rows = self._read_guest_rows(worksheet)

        match = next(
            (
                (row_idx, record)
                for row_idx, record in indexed_rows
                if _normalize_name_key(record.full_name) == target_key
            ),
            None,
        )
        if match is None:
            raise GuestNotFoundError(
                f"Guest '{guest_name.strip()}' was not found in spreadsheet '{spreadsheet_id}'."
            )

        row_idx, removed = match
        worksheet.delete_rows(row_idx)
        return removed


def get_sheets_adapter(settings: Settings) -> SheetsAdapter:
    """Instantiate the configured guest spreadsheet adapter backend."""
    if settings.sheets_backend == "mock":
        return LocalMockSheetsAdapter(Path(settings.sheets_mock_dir))
    if settings.sheets_backend == "gsheets":
        secret_name = settings.sheets_credentials_secret_name.strip()
        if not secret_name:
            raise ValueError(
                "SHEETS_CREDENTIALS_SECRET_NAME must be configured when SHEETS_BACKEND='gsheets'."
            )
        return GoogleSheetsAdapter(secret_name)
    raise ValueError(f"Unsupported sheets_backend: {settings.sheets_backend!r}")
