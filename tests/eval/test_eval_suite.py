"""Offline schema validation, deterministic regression tests, and live ADK evals."""

from __future__ import annotations

import os
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from google.adk.evaluation import AgentEvaluator
from google.adk.evaluation.eval_case import EvalCase, IntermediateData
from google.adk.evaluation.eval_config import EvalConfig, get_eval_metrics_from_config
from google.adk.evaluation.eval_set import EvalSet

from wedding_planner.config import load_settings
from wedding_planner.plugins.pii_scrubber import (
    REDACTED_ADDRESS,
    REDACTED_EMAIL,
    REDACTED_NAME,
    REDACTED_PHONE,
    scrub_pii_payload,
    scrub_pii_text,
)
from wedding_planner.schemas.errors import ToolErrorPayload, ToolSuccessPayload
from wedding_planner.schemas.models import (
    VendorCandidate,
    VendorDiscoveryBundle,
    VendorDiscoveryRequest,
    VenueSearchQuery,
)
from wedding_planner.tools.guest_tools import (
    add_wedding_guests,
    build_guest_function_tools,
    create_guest_list_spreadsheet,
    list_wedding_guests,
    set_sheets_adapter_override,
)
from wedding_planner.tools.profile_tools import get_wedding_profile, save_wedding_profile
from wedding_planner.tools.sheets_adapter import LocalMockSheetsAdapter

EVAL_DIR = Path(__file__).resolve().parent
EVALSET_PATH = EVAL_DIR / "wedding_planner.evalset.json"
CONFIG_PATH = EVAL_DIR / "test_config.json"

EXPECTED_CASE_IDS = (
    "case_1_venue_search",
    "case_2_parallel_vendor_discovery",
    "case_3_hitl_guest_sheet_approve_and_deny",
    "case_4_guided_error_recovery",
    "case_5_pii_scrubbing_check",
    "case_6_multi_turn_preference_recall",
)


def _load_eval_set() -> EvalSet:
    return EvalSet.model_validate_json(EVALSET_PATH.read_text(encoding="utf-8"))


def _get_case(eval_set: EvalSet, eval_id: str) -> EvalCase:
    for case in eval_set.eval_cases:
        if case.eval_id == eval_id:
            return case
    raise KeyError(f"Missing expected eval case {eval_id!r}")


def _fake_tool_context(initial_state: dict[str, Any] | None = None) -> Any:
    return SimpleNamespace(state=dict(initial_state or {}))


def test_evalset_and_config_validate_against_adk_models() -> None:
    """Validate golden EvalSet and EvalConfig files offline with ADK Pydantic models."""
    eval_set = _load_eval_set()
    eval_cfg = EvalConfig.model_validate_json(CONFIG_PATH.read_text(encoding="utf-8"))
    metrics = {metric.metric_name: metric for metric in get_eval_metrics_from_config(eval_cfg)}

    assert eval_set.eval_set_id == "wedding_planner_evalset"
    assert [case.eval_id for case in eval_set.eval_cases] == list(EXPECTED_CASE_IDS)
    for case in eval_set.eval_cases:
        assert case.conversation, f"EvalCase {case.eval_id} must contain at least one invocation"
        for invocation in case.conversation:
            assert isinstance(invocation.intermediate_data, IntermediateData)
            assert invocation.intermediate_data.tool_uses

    assert "tool_trajectory_avg_score" in metrics
    assert metrics["tool_trajectory_avg_score"].threshold == 1.0
    assert metrics["response_match_score"].threshold == 0.5


def test_eval_artifacts_contain_only_synthetic_public_safe_text() -> None:
    """Ensure golden eval files contain zero secrets, em-dashes, or non-example emails."""
    forbidden_markers = (
        "AI" + "za",
        "BEGIN " + "PRIVATE" + " KEY",
        "ya29.",
        "ghp_",
        "gho_",
        "\u2014",
    )
    for path in (EVALSET_PATH, CONFIG_PATH):
        text = path.read_text(encoding="utf-8")
        for marker in forbidden_markers:
            assert marker not in text

    evalset_text = EVALSET_PATH.read_text(encoding="utf-8")
    emails = re.findall(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", evalset_text)
    assert emails, "Expected synthetic email addresses in evalset"
    for email in emails:
        assert email.lower().endswith(("@example.com", "@example.org"))


def test_regression_case_1_and_2_profile_and_vendor_schemas() -> None:
    """Drive profile saving and parallel vendor request validation from golden cases 1 and 2."""
    eval_set = _load_eval_set()
    case_1 = _get_case(eval_set, "case_1_venue_search")
    assert case_1.conversation is not None
    intermediate_1 = case_1.conversation[0].intermediate_data
    assert isinstance(intermediate_1, IntermediateData)
    profile_call = intermediate_1.tool_uses[0]
    assert profile_call.name == "save_wedding_profile"
    venue_call = intermediate_1.tool_uses[1]
    assert venue_call.name == "search_wedding_venues"
    venue_query = VenueSearchQuery.model_validate(venue_call.args or {})
    assert venue_query.location == "Austin, Texas"
    assert venue_query.guest_count == 120

    ctx = _fake_tool_context()
    profile_args = dict(profile_call.args or {})
    result = save_wedding_profile(**profile_args, tool_context=ctx)
    parsed_success = ToolSuccessPayload.model_validate(result)
    assert parsed_success.ok is True
    assert ctx.state["user:wedding_profile"]["city"] == "Austin"
    assert ctx.state["user:wedding_profile"]["estimated_guest_count"] == 120

    case_2 = _get_case(eval_set, "case_2_parallel_vendor_discovery")
    assert case_2.conversation is not None
    intermediate_2 = case_2.conversation[0].intermediate_data
    assert isinstance(intermediate_2, IntermediateData)
    vendor_call = intermediate_2.tool_uses[0]
    assert vendor_call.name == "discover_wedding_vendors"

    req = VendorDiscoveryRequest.model_validate(vendor_call.args or {})
    assert req.categories == ["photographer", "florist", "dj"]
    bundle = VendorDiscoveryBundle(
        query=req,
        photographers=[
            VendorCandidate(name="Sunlit Frames Studio", category="photographer", location="Austin")
        ],
        florists=[
            VendorCandidate(name="Hill Country Blooms", category="florist", location="Austin")
        ],
        djs=[VendorCandidate(name="River City Sound", category="dj", location="Austin")],
    )
    assert len(bundle.photographers) == 1
    assert len(bundle.florists) == 1
    assert len(bundle.djs) == 1


def test_regression_case_3_hitl_flags_and_mock_sheets_approve_deny(tmp_path: Path) -> None:
    """Verify HITL confirmation flags and approve vs. deny mock Sheets persistence."""
    tools = {tool.name: tool for tool in build_guest_function_tools()}
    for write_name in (
        "create_guest_list_spreadsheet",
        "add_wedding_guests",
        "update_wedding_guest_contact",
        "remove_wedding_guest",
    ):
        assert tools[write_name]._require_confirmation is True
    assert tools["list_wedding_guests"]._require_confirmation is False

    eval_set = _load_eval_set()
    case_3 = _get_case(eval_set, "case_3_hitl_guest_sheet_approve_and_deny")
    assert case_3.conversation is not None
    intermediate_3 = case_3.conversation[0].intermediate_data
    assert isinstance(intermediate_3, IntermediateData)
    create_call = intermediate_3.tool_uses[0]
    assert create_call.name == "create_guest_list_spreadsheet"

    adapter = LocalMockSheetsAdapter(tmp_path)
    ctx = _fake_tool_context()
    set_sheets_adapter_override(adapter)
    try:
        # Simulate approved create_guest_list_spreadsheet call.
        created = create_guest_list_spreadsheet(**dict(create_call.args or {}), tool_context=ctx)
        created_payload = ToolSuccessPayload.model_validate(created)
        assert created_payload.data["total_guests"] == 1
        sheet_id = created_payload.data["spreadsheet_id"]

        # Simulate denied second write: tool is not invoked, sheet stays untouched.
        listed = list_wedding_guests(spreadsheet_id=sheet_id, tool_context=ctx)
        listed_payload = ToolSuccessPayload.model_validate(listed)
        assert listed_payload.data["total_guests"] == 1
        assert [guest["full_name"] for guest in listed_payload.data["guests"]] == ["Jordan Lee"]
        assert (tmp_path / f"{sheet_id}.csv").exists()
    finally:
        set_sheets_adapter_override(None)


def test_regression_case_4_guided_error_recovery(tmp_path: Path) -> None:
    """Verify structured recovery hints for missing spreadsheet and malformed phone."""
    eval_set = _load_eval_set()
    case_4 = _get_case(eval_set, "case_4_guided_error_recovery")
    assert case_4.conversation is not None
    intermediate_4 = case_4.conversation[0].intermediate_data
    assert isinstance(intermediate_4, IntermediateData)
    bad_call = intermediate_4.tool_uses[0]
    bad_guests = dict(bad_call.args or {})["guests"]

    adapter = LocalMockSheetsAdapter(tmp_path)
    ctx = _fake_tool_context()
    set_sheets_adapter_override(adapter)
    try:
        missing_res = add_wedding_guests(guests=bad_guests, tool_context=ctx)
        missing_err = ToolErrorPayload.model_validate(missing_res)
        assert missing_err.error_code == "MISSING_SPREADSHEET"
        assert "create_guest_list_spreadsheet" in missing_err.recovery_hint

        create_guest_list_spreadsheet(title="Recovery Test Sheet", tool_context=ctx)
        phone_res = add_wedding_guests(guests=bad_guests, tool_context=ctx)
        phone_err = ToolErrorPayload.model_validate(phone_res)
        assert phone_err.error_code == "INVALID_PHONE_FORMAT"
        assert "phone" in phone_err.recovery_hint.lower()
    finally:
        set_sheets_adapter_override(None)


def test_regression_case_5_pii_scrubbing_and_span_setting() -> None:
    """Verify synthetic guest contact details are masked by PII scrubbing and span config."""
    eval_set = _load_eval_set()
    case_5 = _get_case(eval_set, "case_5_pii_scrubbing_check")
    assert case_5.conversation is not None
    intermediate_5 = case_5.conversation[0].intermediate_data
    assert isinstance(intermediate_5, IntermediateData)
    add_call = intermediate_5.tool_uses[0]
    guest_payload = dict(add_call.args or {})["guests"][0]

    scrubbed_dict = scrub_pii_payload(guest_payload, known_names=["Jordan Lee"])
    assert scrubbed_dict["full_name"] == REDACTED_NAME
    assert scrubbed_dict["street_address"] == REDACTED_ADDRESS
    assert scrubbed_dict["phone_number"] == REDACTED_PHONE
    assert scrubbed_dict["email"] == REDACTED_EMAIL

    raw_line = (
        f"Added {guest_payload['full_name']} at {guest_payload['street_address']} "
        f"phone {guest_payload['phone_number']} email {guest_payload['email']}"
    )
    scrubbed_line = scrub_pii_text(raw_line, known_names=["Jordan Lee"])
    for sensitive in (
        "Jordan Lee",
        "742 Oak Street",
        "512-555-0199",
        "jordan.lee@example.com",
    ):
        assert sensitive not in scrubbed_line

    settings = load_settings(apply_env_defaults=True)
    assert settings.adk_capture_message_content_in_spans == "false"


def test_regression_case_6_multi_turn_preference_recall() -> None:
    """Verify saved wedding constraints remain retrievable across turns via state."""
    eval_set = _load_eval_set()
    case_6 = _get_case(eval_set, "case_6_multi_turn_preference_recall")
    assert case_6.session_input is not None
    assert case_6.conversation is not None
    intermediate_6 = case_6.conversation[0].intermediate_data
    assert isinstance(intermediate_6, IntermediateData)
    venue_call = intermediate_6.tool_uses[1]
    assert venue_call.name == "search_wedding_venues"
    venue_query = VenueSearchQuery.model_validate(venue_call.args or {})
    assert venue_query.guest_count == 120
    assert "garden" in venue_query.style_keywords

    initial_state = dict(case_6.session_input.state)

    ctx = _fake_tool_context(initial_state)
    recalled = ToolSuccessPayload.model_validate(get_wedding_profile(tool_context=ctx))
    profile = recalled.data["profile"]
    assert profile["city"] == "Austin"
    assert profile["estimated_guest_count"] == 120
    assert profile["budget_usd"] == 45000.0
    assert "garden" in profile["style_preferences"]


@pytest.mark.live_eval
@pytest.mark.skipif(
    os.environ.get("RUN_LIVE_ADK_EVALS") != "1",
    reason="Set RUN_LIVE_ADK_EVALS=1 with live Gemini or Vertex AI credentials to run AgentEvaluator.",
)
async def test_live_adk_agent_evaluator() -> None:
    """Run ADK AgentEvaluator against the golden EvalSet when live API execution is enabled."""
    await AgentEvaluator.evaluate(
        agent_module="wedding_planner",
        eval_dataset_file_path_or_dir=str(EVALSET_PATH),
        num_runs=1,
        print_detailed_results=True,
    )
