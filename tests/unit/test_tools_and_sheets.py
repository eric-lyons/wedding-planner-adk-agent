"""Unit tests for Secret Manager helper, Sheets adapters, profile tools, and guest tools."""

from __future__ import annotations

import csv
import json
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import gspread
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from wedding_planner.config import Settings
from wedding_planner.schemas import GuestRecord, RsvpStatus
from wedding_planner.tools import (
    GUEST_SHEET_COLUMNS,
    DuplicateGuestError,
    GoogleSheetsAdapter,
    GuestNotFoundError,
    LocalMockSheetsAdapter,
    SheetsAdapter,
    SpreadsheetNotFoundError,
    add_wedding_guests,
    build_guest_function_tools,
    create_guest_list_spreadsheet,
    fetch_secret_payload,
    get_sheets_adapter,
    get_wedding_profile,
    list_wedding_guests,
    remove_wedding_guest,
    save_wedding_profile,
    set_sheets_adapter_override,
    update_wedding_guest_contact,
)


def _generate_ephemeral_service_account_json() -> str:
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    return json.dumps(
        {
            "type": "service_account",
            "project_id": "demo-wedding-project",
            "private_key_id": "test-key-id",
            "private_key": pem,
            "client_email": "wedding-sheets@demo-wedding-project.iam.gserviceaccount.com",
            "client_id": "1234567890",
            "auth_uri": "https://accounts.google.com/o/oauth2/auth",
            "token_uri": "https://oauth2.googleapis.com/token",
        }
    )


class _FakeSecretClient:
    def __init__(self, secrets: dict[str, bytes | str | Exception]) -> None:
        self._secrets = secrets
        self.requested_names: list[str] = []

    def access_secret_version(self, *, request: dict[str, str]) -> Any:
        name = request["name"]
        self.requested_names.append(name)
        outcome = self._secrets.get(name)
        if outcome is None:
            raise RuntimeError(f"Secret not found: {name}")
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(payload=SimpleNamespace(data=outcome))


class _FakeWorksheet:
    def __init__(self, title: str = "Sheet1") -> None:
        self.title = title
        self.rows: list[list[str]] = []
        self.frozen_rows: int | None = None
        self.formatted_ranges: list[tuple[str, dict[str, Any]]] = []

    def update(self, *, values: list[list[str]], range_name: str) -> dict[str, Any]:
        if range_name == "A1:G1":
            if self.rows:
                self.rows[0] = list(values[0])
            else:
                self.rows.append(list(values[0]))
            return {"updatedRows": 1}

        if range_name.startswith("A") and ":G" in range_name:
            row_idx = int(range_name.split(":")[0][1:])
            self.rows[row_idx - 1] = list(values[0])
            return {"updatedRows": 1}

        raise AssertionError(f"Unexpected range_name: {range_name}")

    def freeze(self, *, rows: int | None = None, cols: int | None = None) -> dict[str, Any]:
        self.frozen_rows = rows
        return {"frozenRows": rows, "frozenCols": cols}

    def format(self, ranges: str, format: dict[str, Any]) -> dict[str, Any]:
        self.formatted_ranges.append((ranges, format))
        return {"formatted": ranges}

    def append_rows(
        self,
        values: list[list[str]],
        value_input_option: str = "RAW",
    ) -> dict[str, Any]:
        assert value_input_option == "USER_ENTERED"
        for row in values:
            self.rows.append(list(row))
        return {"updates": {"updatedRows": len(values)}}

    def get_all_values(self) -> list[list[str]]:
        return [list(row) for row in self.rows]

    def delete_rows(self, start_index: int) -> dict[str, Any]:
        del self.rows[start_index - 1]
        return {"deletedRow": start_index}


class _FakeSpreadsheet:
    def __init__(self, spreadsheet_id: str, title: str) -> None:
        self.id = spreadsheet_id
        self.title = title
        self.url = f"https://docs.google.com/spreadsheets/d/{spreadsheet_id}"
        self.sheet1 = _FakeWorksheet(title="Sheet1")


class _FakeGspreadClient:
    def __init__(self) -> None:
        self.spreadsheets: dict[str, _FakeSpreadsheet] = {}
        self.created_titles: list[str] = []

    def create(self, title: str) -> _FakeSpreadsheet:
        self.created_titles.append(title)
        sheet_id = f"gsheet-{len(self.spreadsheets) + 1}"
        sheet = _FakeSpreadsheet(sheet_id, title)
        self.spreadsheets[sheet_id] = sheet
        return sheet

    def open_by_key(self, key: str) -> _FakeSpreadsheet:
        if key not in self.spreadsheets:
            raise gspread.exceptions.SpreadsheetNotFound(key)
        return self.spreadsheets[key]


@pytest.fixture(autouse=True)
def _reset_adapter_override() -> Iterator[None]:
    set_sheets_adapter_override(None)
    yield
    set_sheets_adapter_override(None)


def test_fetch_secret_payload_secret_manager_fallback_and_errors() -> None:
    secret_name = "projects/demo/secrets/sheets-sa/versions/latest"
    client = _FakeSecretClient(
        {
            secret_name: b'{"token": "secret-value"}\n',
            "projects/demo/secrets/empty/versions/latest": b"   \n",
        }
    )

    assert fetch_secret_payload(secret_name, env_fallback="ignored", client=client) == (
        '{"token": "secret-value"}'
    )
    assert client.requested_names == [secret_name]

    # Non-empty secret_name must never fall back silently to env_fallback on failure.
    with pytest.raises(RuntimeError, match="Failed to access Secret Manager secret"):
        fetch_secret_payload(
            "projects/demo/secrets/missing/versions/latest",
            env_fallback="should-not-use",
            client=client,
        )

    with pytest.raises(RuntimeError, match="empty payload"):
        fetch_secret_payload(
            "projects/demo/secrets/empty/versions/latest",
            env_fallback="should-not-use",
            client=client,
        )

    # Blank secret_name uses env_fallback when non-empty.
    assert fetch_secret_payload("   ", env_fallback="local-dev-key", client=client) == "local-dev-key"

    with pytest.raises(RuntimeError, match="No Secret Manager secret name"):
        fetch_secret_payload("", env_fallback="   ", client=client)


def test_local_mock_sheets_adapter_crud_and_csv_mirror(tmp_path: Path) -> None:
    adapter = LocalMockSheetsAdapter(tmp_path)
    assert isinstance(adapter, SheetsAdapter)

    initial_guest = GuestRecord(
        full_name="Alex Rivera",
        street_address="742 Evergreen Terrace, Austin, TX 78701",
        phone_number="(415) 555-0199",
        email="Alex@Example.com",
        side_or_group="Bride Family",
        rsvp_status=RsvpStatus.ATTENDING,
        party_size=2,
        dietary_restrictions=["vegetarian"],
    )
    created = adapter.create_spreadsheet("Jordan & Taylor Guests", [initial_guest])
    assert created.total_guests == 1
    assert created.attending_count == 1
    assert created.total_party_headcount == 2
    assert created.spreadsheet_url.startswith("file://")

    csv_path = tmp_path / f"{created.spreadsheet_id}.csv"
    json_path = tmp_path / f"{created.spreadsheet_id}.json"
    assert csv_path.exists()
    assert json_path.exists()

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows = list(csv.reader(handle))
    assert rows[0] == GUEST_SHEET_COLUMNS
    assert rows[1] == [
        "Alex Rivera",
        "742 Evergreen Terrace, Austin, TX 78701",
        "+14155550199",
        "alex@example.com",
        "Bride Family",
        "attending",
        "vegetarian",
    ]

    second_guest = GuestRecord(
        full_name="Samira Patel",
        street_address="100 Congress Ave, Austin, TX 78701",
        phone_number="+44 20 7946 0958",
        side_or_group="Groom Friends",
        rsvp_status=RsvpStatus.INVITED,
    )
    appended = adapter.append_guests(created.spreadsheet_id, [second_guest])
    assert appended.total_guests == 2
    assert appended.invited_count == 1

    with pytest.raises(DuplicateGuestError):
        adapter.append_guests(created.spreadsheet_id, [second_guest])

    filtered = adapter.list_guests(
        created.spreadsheet_id,
        rsvp_filter=RsvpStatus.ATTENDING,
        group_filter="bride family",
    )
    assert [guest.full_name for guest in filtered.guests] == ["Alex Rivera"]

    updated = adapter.update_guest(
        created.spreadsheet_id,
        "samira patel",
        {"rsvp_status": "declined", "dietary_restrictions": ["vegan"]},
    )
    assert updated.rsvp_status == RsvpStatus.DECLINED
    assert updated.dietary_restrictions == ["vegan"]

    removed = adapter.remove_guest(created.spreadsheet_id, "Alex Rivera")
    assert removed.full_name == "Alex Rivera"

    with csv_path.open("r", encoding="utf-8", newline="") as handle:
        rows_after = list(csv.reader(handle))
    assert len(rows_after) == 2
    assert rows_after[1][0] == "Samira Patel"
    assert rows_after[1][5] == "declined"

    with pytest.raises(GuestNotFoundError):
        adapter.remove_guest(created.spreadsheet_id, "Nobody Here")

    with pytest.raises(SpreadsheetNotFoundError):
        adapter.list_guests("mock-does-not-exist")

    with pytest.raises(ValueError, match="Invalid spreadsheet_id"):
        adapter.list_guests("../escape")


def test_get_sheets_adapter_factory_selection(tmp_path: Path) -> None:
    mock_settings = Settings(sheets_backend="mock", sheets_mock_dir=str(tmp_path))
    assert isinstance(get_sheets_adapter(mock_settings), LocalMockSheetsAdapter)

    gsheets_settings = Settings(
        sheets_backend="gsheets",
        sheets_credentials_secret_name="projects/demo/secrets/sa/versions/latest",
    )
    assert isinstance(get_sheets_adapter(gsheets_settings), GoogleSheetsAdapter)

    missing_secret = Settings(sheets_backend="gsheets", sheets_credentials_secret_name="")
    with pytest.raises(ValueError, match="SHEETS_CREDENTIALS_SECRET_NAME"):
        get_sheets_adapter(missing_secret)


def test_google_sheets_adapter_auth_headers_and_crud() -> None:
    secret_name = "projects/demo/secrets/sheets-sa/versions/latest"
    sa_json = _generate_ephemeral_service_account_json()
    secret_client = _FakeSecretClient({secret_name: sa_json.encode("utf-8")})
    fake_gspread = _FakeGspreadClient()
    captured_credentials: list[Any] = []

    def _fake_authorize(creds: Any) -> _FakeGspreadClient:
        captured_credentials.append(creds)
        return fake_gspread

    adapter = GoogleSheetsAdapter(
        secret_name,
        client_factory=_fake_authorize,
        secret_client=secret_client,
    )
    assert isinstance(adapter, SheetsAdapter)

    initial_guest = GuestRecord(
        full_name="Morgan Lee",
        street_address="500 Pine St, Seattle, WA 98101",
        phone_number="206-555-0142",
        email="Morgan@Example.org",
        side_or_group="College Friends",
        rsvp_status=RsvpStatus.ATTENDING,
        dietary_restrictions=["gluten-free"],
    )
    created = adapter.create_spreadsheet("Morgan Wedding Guests", [initial_guest])
    assert secret_client.requested_names == [secret_name]
    assert len(captured_credentials) == 1
    assert captured_credentials[0].service_account_email == (
        "wedding-sheets@demo-wedding-project.iam.gserviceaccount.com"
    )
    assert created.spreadsheet_url == f"https://docs.google.com/spreadsheets/d/{created.spreadsheet_id}"

    ws = fake_gspread.spreadsheets[created.spreadsheet_id].sheet1
    assert ws.frozen_rows == 1
    assert ws.formatted_ranges == [("A1:G1", {"textFormat": {"bold": True}})]
    assert ws.rows[0] == GUEST_SHEET_COLUMNS
    assert ws.rows[1][0] == "Morgan Lee"
    assert ws.rows[1][2] == "+12065550142"

    second_guest = GuestRecord(
        full_name="Casey Kim",
        street_address="88 Market St, San Francisco, CA 94105",
        phone_number="415-555-0188",
        side_or_group="Family",
        rsvp_status=RsvpStatus.PENDING,
    )
    after_append = adapter.append_guests(created.spreadsheet_id, [second_guest])
    assert after_append.total_guests == 2

    updated = adapter.update_guest(
        created.spreadsheet_id,
        "Casey Kim",
        {"rsvp_status": "maybe", "phone_number": "415-555-0190"},
    )
    assert updated.rsvp_status == RsvpStatus.MAYBE
    assert updated.phone_number == "+14155550190"

    listed = adapter.list_guests(created.spreadsheet_id, rsvp_filter=RsvpStatus.MAYBE)
    assert [guest.full_name for guest in listed.guests] == ["Casey Kim"]

    removed = adapter.remove_guest(created.spreadsheet_id, "Morgan Lee")
    assert removed.full_name == "Morgan Lee"
    assert len(ws.rows) == 2

    with pytest.raises(SpreadsheetNotFoundError):
        adapter.list_guests("unknown-sheet-id")


def test_profile_tools_save_retrieve_and_validation() -> None:
    ctx = SimpleNamespace(state={})

    missing = get_wedding_profile(tool_context=ctx)  # type: ignore[arg-type]
    assert missing["ok"] is False
    assert missing["error_code"] == "PROFILE_NOT_FOUND"
    assert "save_wedding_profile" in missing["recovery_hint"]

    no_ctx = get_wedding_profile(tool_context=None)
    assert no_ctx["ok"] is False
    assert no_ctx["error_code"] == "MISSING_TOOL_CONTEXT"

    bad = save_wedding_profile(
        couple_names=["Jordan", "Taylor"],
        city="Austin",
        estimated_guest_count=120,
        budget_usd=-500.0,
        event_date="not-a-date",
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert bad["ok"] is False
    assert bad["error_code"] == "INVALID_WEDDING_PROFILE"
    assert "YYYY-MM-DD" in bad["recovery_hint"]
    assert "user:wedding_profile" not in ctx.state

    saved = save_wedding_profile(
        couple_names=["Jordan", "Taylor"],
        city="Austin",
        estimated_guest_count=120,
        budget_usd=45000.0,
        event_date="2027-10-16",
        region="Texas",
        style_preferences=["garden", "candlelit"],
        must_haves=["wheelchair accessible"],
        dietary_notes=["nut-free"],
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert saved["ok"] is True
    assert saved["data"]["persisted_to_state"] is True
    assert ctx.state["user:wedding_profile"]["city"] == "Austin"
    assert ctx.state["user:wedding_profile"]["event_date"] == "2027-10-16"

    loaded = get_wedding_profile(tool_context=ctx)  # type: ignore[arg-type]
    assert loaded["ok"] is True
    assert loaded["data"]["profile"]["couple_names"] == ["Jordan", "Taylor"]
    assert loaded["data"]["profile"]["budget_usd"] == 45000.0


def test_guest_tools_validation_recovery_hints_and_crud(tmp_path: Path) -> None:
    adapter = LocalMockSheetsAdapter(tmp_path)
    set_sheets_adapter_override(adapter)
    ctx = SimpleNamespace(state={})

    # Calling guest operations before creating a spreadsheet returns MISSING_SPREADSHEET.
    missing_sheet = add_wedding_guests(
        guests=[
            {
                "full_name": "Alex Rivera",
                "street_address": "742 Evergreen Terrace, Austin, TX 78701",
                "phone_number": "415-555-0199",
            }
        ],
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert missing_sheet["ok"] is False
    assert missing_sheet["error_code"] == "MISSING_SPREADSHEET"
    assert "create_guest_list_spreadsheet" in missing_sheet["recovery_hint"]

    # Create spreadsheet and verify session state persistence + URL.
    created = create_guest_list_spreadsheet(
        title="Jordan & Taylor Guests",
        initial_guests=[
            {
                "full_name": "Alex Rivera",
                "street_address": "742 Evergreen Terrace, Austin, TX 78701",
                "phone_number": "(415) 555-0199",
                "side_or_group": "Bride Family",
                "rsvp_status": "attending",
            }
        ],
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert created["ok"] is True
    spreadsheet_id = created["data"]["spreadsheet_id"]
    assert ctx.state["user:guest_spreadsheet_id"] == spreadsheet_id
    assert created["data"]["spreadsheet_url"].startswith("file://")

    # Invalid phone number returns INVALID_PHONE_FORMAT with actionable recovery hint.
    bad_phone = add_wedding_guests(
        guests=[
            {
                "full_name": "Samira Patel",
                "street_address": "100 Congress Ave, Austin, TX 78701",
                "phone_number": "123",
            }
        ],
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert bad_phone["ok"] is False
    assert bad_phone["error_code"] == "INVALID_PHONE_FORMAT"
    assert "phone number" in bad_phone["recovery_hint"].lower()

    # Missing street_address returns INVALID_GUEST_RECORD naming street_address.
    missing_address = add_wedding_guests(
        guests=[
            {
                "full_name": "Samira Patel",
                "phone_number": "415-555-0177",
            }
        ],
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert missing_address["ok"] is False
    assert missing_address["error_code"] == "INVALID_GUEST_RECORD"
    assert "street_address" in missing_address["recovery_hint"]

    # Valid guest addition succeeds using session state spreadsheet_id.
    added = add_wedding_guests(
        guests=[
            {
                "full_name": "Samira Patel",
                "street_address": "100 Congress Ave, Austin, TX 78701",
                "phone_number": "415-555-0177",
                "side_or_group": "Groom Friends",
                "rsvp_status": "invited",
                "dietary_restrictions": ["vegetarian"],
            }
        ],
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert added["ok"] is True
    assert added["data"]["total_guests"] == 2

    # Update missing guest returns GUEST_NOT_FOUND with list_wedding_guests hint.
    not_found = update_wedding_guest_contact(
        guest_name="Unknown Guest",
        updated_fields={"rsvp_status": "attending"},
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert not_found["ok"] is False
    assert not_found["error_code"] == "GUEST_NOT_FOUND"
    assert "list_wedding_guests" in not_found["recovery_hint"]

    # Valid update succeeds.
    updated = update_wedding_guest_contact(
        guest_name="Samira Patel",
        updated_fields={"rsvp_status": "attending", "email": "SAMIRA@EXAMPLE.COM"},
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert updated["ok"] is True
    assert updated["data"]["guest"]["rsvp_status"] == "attending"
    assert updated["data"]["guest"]["email"] == "samira@example.com"

    # List with filter works and invalid filter returns INVALID_RSVP_FILTER.
    bad_filter = list_wedding_guests(rsvp_filter="unknown", tool_context=ctx)  # type: ignore[arg-type]
    assert bad_filter["ok"] is False
    assert bad_filter["error_code"] == "INVALID_RSVP_FILTER"

    listed = list_wedding_guests(
        rsvp_filter="attending",
        group_filter="Groom Friends",
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert listed["ok"] is True
    assert listed["data"]["total_guests"] == 1
    assert listed["data"]["guests"][0]["full_name"] == "Samira Patel"

    # Remove guest succeeds and leaves 1 guest.
    removed = remove_wedding_guest(
        guest_name="Alex Rivera",
        reason="Couple consolidated duplicate household invite",
        tool_context=ctx,  # type: ignore[arg-type]
    )
    assert removed["ok"] is True
    assert removed["data"]["removed_guest"]["full_name"] == "Alex Rivera"

    remaining = list_wedding_guests(tool_context=ctx)  # type: ignore[arg-type]
    assert remaining["ok"] is True
    assert remaining["data"]["total_guests"] == 1


def test_build_guest_function_tools_names_docstrings_and_confirmation() -> None:
    tools = build_guest_function_tools()
    by_name = {tool.name: tool for tool in tools}

    expected_write_tools = [
        "create_guest_list_spreadsheet",
        "add_wedding_guests",
        "update_wedding_guest_contact",
        "remove_wedding_guest",
    ]
    assert set(by_name.keys()) == {*expected_write_tools, "list_wedding_guests"}

    for name in expected_write_tools:
        tool = by_name[name]
        assert tool._require_confirmation is True
        assert tool.description and "Args:" in tool.description
        assert "Returns:" in tool.description
        decl = tool._get_declaration()
        assert decl is not None
        assert decl.parameters_json_schema is not None
        props = decl.parameters_json_schema["properties"]
        assert "tool_context" not in props

    read_tool = by_name["list_wedding_guests"]
    assert read_tool._require_confirmation is False
    assert read_tool.description and "Args:" in read_tool.description
    read_decl = read_tool._get_declaration()
    assert read_decl is not None
    assert read_decl.parameters_json_schema is not None
    assert "tool_context" not in read_decl.parameters_json_schema["properties"]
