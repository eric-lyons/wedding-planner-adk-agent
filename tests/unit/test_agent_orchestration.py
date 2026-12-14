"""Unit and offline integration tests for ADK agent orchestration, Workflow, and HITL."""

from __future__ import annotations

import io
import json
import os
from collections.abc import AsyncGenerator
from pathlib import Path
from typing import Any

import pytest
import structlog
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.integrations.model_armor import ModelArmorPlugin
from google.adk.models.base_llm import BaseLlm
from google.adk.models.llm_request import LlmRequest
from google.adk.models.llm_response import LlmResponse
from google.adk.plugins.reflect_retry_tool_plugin import ReflectAndRetryToolPlugin
from google.adk.runners import Runner
from google.adk.tools import AgentTool, google_search
from google.adk.utils._function_call_names import REQUEST_CONFIRMATION_FUNCTION_CALL_NAME
from google.adk.workflow import Workflow
from google.genai import types
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from pydantic import PrivateAttr

from wedding_planner import app as exported_app
from wedding_planner import root_agent as exported_root_agent
from wedding_planner.agent import build_app, build_root_agent
from wedding_planner.config import Settings
from wedding_planner.memory.services import (
    create_memory_service,
    create_session_service,
    flush_background_memory_tasks,
)
from wedding_planner.plugins.observability import (
    WeddingObservabilityPlugin,
    configure_logging,
    configure_telemetry,
    get_logger,
)
from wedding_planner.plugins.pii_scrubber import CloudDlpScrubber
from wedding_planner.prompts import (
    COORDINATOR_CONSTITUTION,
    DJ_FINDER_CONSTITUTION,
    FLORIST_FINDER_CONSTITUTION,
    GUEST_LIST_CONSTITUTION,
    PHOTOGRAPHER_FINDER_CONSTITUTION,
    PROMPT_VERSION,
    VENUE_FINDER_CONSTITUTION,
)
from wedding_planner.schemas.models import (
    VendorDiscoveryBundle,
    VendorDiscoveryRequest,
)
from wedding_planner.sub_agents.guest_agent import build_guest_list_agent
from wedding_planner.sub_agents.vendor_workflow import (
    build_vendor_discovery_workflow,
    build_vendor_search_agents,
)
from wedding_planner.sub_agents.venue_finder import (
    build_venue_finder_agent,
    build_venue_search_tool,
)
from wedding_planner.tools.guest_tools import set_sheets_adapter_override
from wedding_planner.tools.sheets_adapter import LocalMockSheetsAdapter


class _ScriptedLlm(BaseLlm):
    """Deterministic scripted BaseLlm for offline ADK Runner tests."""

    model: str = "gemini-3.5-flash"
    _responses: list[LlmResponse] = PrivateAttr(default_factory=list)
    _requests: list[LlmRequest] = PrivateAttr(default_factory=list)

    def __init__(self, *, model: str, responses: list[LlmResponse]) -> None:
        super().__init__(model=model)
        self._responses = list(responses)
        self._requests = []

    async def generate_content_async(
        self,
        llm_request: LlmRequest,
        stream: bool = False,
    ) -> AsyncGenerator[LlmResponse, None]:
        del stream
        self._requests.append(llm_request)
        if not self._responses:
            yield LlmResponse(
                content=types.Content(
                    role="model",
                    parts=[types.Part(text="No remaining scripted responses.")],
                )
            )
            return
        yield self._responses.pop(0)


def _text_response(text: str) -> LlmResponse:
    return LlmResponse(
        content=types.Content(role="model", parts=[types.Part(text=text)])
    )


def _fc_response(call_id: str, name: str, args: dict[str, Any]) -> LlmResponse:
    return LlmResponse(
        content=types.Content(
            role="model",
            parts=[types.Part(function_call=types.FunctionCall(id=call_id, name=name, args=args))],
        )
    )


def _test_settings(tmp_path: Path, **overrides: Any) -> Settings:
    db_path = tmp_path / "sessions.db"
    mem_path = tmp_path / "memory.db"
    sheets_dir = tmp_path / "mock_sheets"
    defaults: dict[str, Any] = {
        "planner_model": "gemini-3.1-pro-preview",
        "worker_model": "gemini-3.5-flash",
        "sheets_backend": "mock",
        "sheets_mock_dir": str(sheets_dir),
        "session_backend": "sqlite",
        "session_db_url": f"sqlite+aiosqlite:///{db_path}",
        "memory_backend": "sqlite",
        "memory_db_path": str(mem_path),
        "otel_exporter_mode": "none",
        "adk_capture_message_content_in_spans": "false",
    }
    defaults.update(overrides)
    return Settings(**defaults)


def test_app_and_root_agent_exports_and_wiring(tmp_path: Path) -> None:
    """Verify module exports, Pro/Flash routing, compaction, resumability, and plugins."""
    assert exported_app.name == "wedding_planner"
    assert exported_app.root_agent is exported_root_agent
    assert exported_root_agent.name == "wedding_planner_coordinator"

    settings = _test_settings(tmp_path)
    app = build_app(settings)
    root = app.root_agent

    assert root is not None
    assert root.model == "gemini-3.1-pro-preview"
    assert len(root.sub_agents) == 1
    guest_agent = root.sub_agents[0]
    assert guest_agent.name == "guest_list_agent"
    assert guest_agent.model == "gemini-3.5-flash"

    compaction = app.events_compaction_config
    assert compaction is not None
    assert compaction.compaction_interval == 6
    assert compaction.overlap_size == 2
    assert compaction.token_threshold == 12000
    assert compaction.event_retention_size == 4
    assert isinstance(compaction.summarizer, LlmEventSummarizer)
    assert compaction.summarizer._llm.model == "gemini-3.5-flash"

    assert app.resumability_config is not None
    assert app.resumability_config.is_resumable is True

    plugin_types = [type(plugin) for plugin in app.plugins]
    assert WeddingObservabilityPlugin in plugin_types
    assert ReflectAndRetryToolPlugin in plugin_types
    assert ModelArmorPlugin not in plugin_types

    retry_plugin = next(
        plugin for plugin in app.plugins if isinstance(plugin, ReflectAndRetryToolPlugin)
    )
    assert retry_plugin.max_retries == 2
    assert retry_plugin.throw_exception_if_retry_exceeded is False


def test_build_app_configures_json_logging_and_cloud_dlp_scrubber(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """Verify build_app configures JSON logging by default and wires CloudDlpScrubber."""
    template = "projects/demo-project/locations/us-central1/deidentifyTemplates/wedding-pii"
    settings = _test_settings(
        tmp_path,
        google_cloud_project="demo-project",
        google_cloud_location="us-central1",
        cloud_dlp_deidentify_template=template,
    )

    structlog.reset_defaults()
    try:
        app = build_app(settings)
        assert structlog.is_configured() is True

        get_logger("test_build_app").info("json_logging_check", status="ok")
        captured = capsys.readouterr().out.strip().splitlines()
        parsed_events = [json.loads(line) for line in captured if line.strip()]
        assert any(
            entry.get("event") == "json_logging_check" and entry.get("status") == "ok"
            for entry in parsed_events
        )

        obs_plugin = next(
            plugin for plugin in app.plugins if isinstance(plugin, WeddingObservabilityPlugin)
        )
        assert isinstance(obs_plugin._scrubber, CloudDlpScrubber)
        assert obs_plugin._scrubber.is_cloud_dlp_enabled is True
        assert obs_plugin._scrubber._template == template
        assert obs_plugin._scrubber._project == "demo-project"
        assert obs_plugin._scrubber._location == "us-central1"
    finally:
        configure_logging("INFO")


def test_prompts_and_search_only_tool_isolation() -> None:
    """Verify constitutions, search-only tool isolation, and Workflow schema wiring."""
    assert PROMPT_VERSION == "1.0.0"
    assert "save_wedding_profile" in COORDINATOR_CONSTITUTION
    assert "confirmation" in COORDINATOR_CONSTITUTION.lower()
    assert "confirmation" in GUEST_LIST_CONSTITUTION.lower()
    for text in (
        COORDINATOR_CONSTITUTION,
        VENUE_FINDER_CONSTITUTION,
        PHOTOGRAPHER_FINDER_CONSTITUTION,
        FLORIST_FINDER_CONSTITUTION,
        DJ_FINDER_CONSTITUTION,
        GUEST_LIST_CONSTITUTION,
    ):
        assert "\u2014" not in text

    venue_agent = build_venue_finder_agent("gemini-3.5-flash")
    assert venue_agent.name == "search_wedding_venues"
    assert venue_agent.model == "gemini-3.5-flash"
    assert venue_agent.output_key == "temp:venue_results"
    assert venue_agent.tools == [google_search]

    venue_tool = build_venue_search_tool("gemini-3.5-flash")
    assert isinstance(venue_tool, AgentTool)
    assert venue_tool.name == "search_wedding_venues"
    assert venue_tool.propagate_grounding_metadata is True

    photographer, florist, dj = build_vendor_search_agents("gemini-3.5-flash")
    assert (photographer.name, florist.name, dj.name) == (
        "photographer_finder",
        "florist_finder",
        "dj_finder",
    )
    assert (photographer.output_key, florist.output_key, dj.output_key) == (
        "temp:photographer_results",
        "temp:florist_results",
        "temp:dj_results",
    )
    for worker in (photographer, florist, dj):
        assert worker.model == "gemini-3.5-flash"
        assert worker.tools == [google_search]

    workflow = build_vendor_discovery_workflow("gemini-3.5-flash")
    assert isinstance(workflow, Workflow)
    assert workflow.name == "discover_wedding_vendors"
    assert workflow.input_schema is VendorDiscoveryRequest
    assert workflow.output_schema is VendorDiscoveryBundle

    guest_agent = build_guest_list_agent("gemini-3.5-flash")
    assert guest_agent.name == "guest_list_agent"
    assert len(guest_agent.tools) == 5

    with pytest.raises(ValueError):
        build_venue_finder_agent("   ")
    with pytest.raises(ValueError):
        build_vendor_discovery_workflow("")
    with pytest.raises(ValueError):
        build_guest_list_agent(" ")


@pytest.mark.asyncio
async def test_vendor_workflow_parallel_join_and_mixed_output_resilience(tmp_path: Path) -> None:
    """Run the parallel Workflow with JSON and prose outputs and verify self-eval notes."""
    workflow = build_vendor_discovery_workflow("gemini-3.5-flash")
    assert workflow.graph is not None

    stub_by_agent = {
        "photographer_finder": _ScriptedLlm(
            model="gemini-3.5-flash",
            responses=[
                _text_response(
                    '```json\n[{"name": "Hill Country Lens", "category": "photographer", '
                    '"location": "Austin, TX", "estimated_cost_usd": 4500, '
                    '"website_url": "https://hillcountrylens.example.com", "fit_score": 9.2}]\n```'
                )
            ],
        ),
        "florist_finder": _ScriptedLlm(
            model="gemini-3.5-flash",
            responses=[
                _text_response(
                    '[{"name": "Bluebonnet Blooms", "category": "florist", '
                    '"location": "Austin, TX", "estimated_cost_usd": 3800}]'
                )
            ],
        ),
        "dj_finder": _ScriptedLlm(
            model="gemini-3.5-flash",
            responses=[
                _text_response(
                    "Found Austin Spin Collective via web search, pricing varies by package."
                )
            ],
        ),
    }

    for graph_node in workflow.graph.nodes:
        if graph_node.name in stub_by_agent:
            graph_node.model = stub_by_agent[graph_node.name]  # type: ignore[attr-defined]

    settings = _test_settings(tmp_path, session_backend="memory")
    session_service = create_session_service(settings)
    session = await session_service.create_session(
        app_name="wf_test",
        user_id="couple_1",
        state={
            "user:wedding_profile": {
                "couple_names": ["Alex Rivera", "Sam Patel"],
                "city": "Austin",
                "estimated_guest_count": 120,
                "budget_usd": 35000.0,
            }
        },
    )

    runner = Runner(app_name="wf_test", agent=workflow, session_service=session_service)
    req_json = VendorDiscoveryRequest(location="Austin, TX", guest_count=120).model_dump_json()

    final_output: dict[str, Any] | None = None
    async for event in runner.run_async(
        user_id="couple_1",
        session_id=session.id,
        new_message=types.Content(role="user", parts=[types.Part(text=req_json)]),
    ):
        if event.author == "discover_wedding_vendors" and isinstance(event.output, dict):
            final_output = event.output

    assert final_output is not None
    bundle = VendorDiscoveryBundle.model_validate(final_output)
    assert len(bundle.photographers) == 1
    assert bundle.photographers[0].name == "Hill Country Lens"
    assert len(bundle.florists) == 1
    assert bundle.florists[0].name == "Bluebonnet Blooms"
    assert bundle.djs == []
    assert "Missing vendor candidates for requested category 'dj'" in bundle.self_eval_notes
    assert "Missing source/website URL for florist 'Bluebonnet Blooms'" in bundle.self_eval_notes
    assert "Unstructured notes:" in bundle.summary


@pytest.mark.asyncio
async def test_vendor_workflow_event_date_serialization_and_candidate_coercion(
    tmp_path: Path,
) -> None:
    """Verify Workflow NodeTool handles event_date and coerces string pros/cons and 0-100 scores."""
    from google.adk.agents import LlmAgent
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        VendorDiscoveryRequest(location="Austin, TX", guest_count=80, event_date="not-a-date")

    workflow = build_vendor_discovery_workflow("gemini-3.5-flash")
    assert workflow.graph is not None
    stub_by_agent = {
        "photographer_finder": _ScriptedLlm(
            model="gemini-3.5-flash",
            responses=[
                _text_response(
                    '[{"name": "Hill Country Lens", "category": "photographer", '
                    '"location": "Austin, TX", "website_url": "https://hillcountrylens.example.com", '
                    '"fit_score": 9.2}]'
                )
            ],
        ),
        "florist_finder": _ScriptedLlm(
            model="gemini-3.5-flash",
            responses=[
                _text_response(
                    '[{"name": "Bluebonnet Blooms", "category": "florist", '
                    '"location": "Austin, TX", "website_url": "https://bluebonnet.example.com", '
                    '"fit_score": 9.0}]'
                )
            ],
        ),
        "dj_finder": _ScriptedLlm(
            model="gemini-3.5-flash",
            responses=[
                _text_response(
                    '[{"name": "Austin Spin Co", "category": "dj", "location": "Austin, TX", '
                    '"services_included": "6 hours DJ and MC", '
                    '"pros": "Outdoor sound specialist", "cons": "Peak minimum applies", '
                    '"website_url": "https://austinspin.example.com", "fit_score": 98}]'
                )
            ],
        ),
    }
    for graph_node in workflow.graph.nodes:
        if graph_node.name in stub_by_agent:
            graph_node.model = stub_by_agent[graph_node.name]  # type: ignore[attr-defined]

    coordinator = LlmAgent(
        name="wf_caller",
        model=_ScriptedLlm(
            model="gemini-3.1-pro-preview",
            responses=[
                _fc_response(
                    "fc_wf",
                    "discover_wedding_vendors",
                    {
                        "location": "Austin, TX",
                        "event_date": "2027-05-15",
                        "guest_count": 80,
                        "total_budget_usd": 30000,
                        "style_keywords": ["garden"],
                        "categories": ["photographer", "florist", "dj"],
                    },
                ),
                _text_response("Found vendors across all three categories."),
            ],
        ),
        tools=[workflow],
    )

    settings = _test_settings(tmp_path, session_backend="memory")
    session_service = create_session_service(settings)
    session = await session_service.create_session(app_name="wf_tool_test", user_id="couple_1")
    runner = Runner(app_name="wf_tool_test", agent=coordinator, session_service=session_service)

    tool_response_payload: dict[str, Any] | None = None
    async for event in runner.run_async(
        user_id="couple_1",
        session_id=session.id,
        new_message=types.Content(role="user", parts=[types.Part(text="Find vendors.")]),
    ):
        for fr in event.get_function_responses():
            if fr.name == "discover_wedding_vendors" and isinstance(fr.response, dict):
                tool_response_payload = fr.response

    assert tool_response_payload is not None
    bundle = VendorDiscoveryBundle.model_validate(tool_response_payload)
    assert bundle.query.event_date == "2027-05-15"
    assert len(bundle.djs) == 1
    assert bundle.djs[0].services_included == ["6 hours DJ and MC"]
    assert bundle.djs[0].pros == ["Outdoor sound specialist"]
    assert bundle.djs[0].cons == ["Peak minimum applies"]
    assert bundle.djs[0].fit_score == pytest.approx(9.8)
    assert bundle.self_eval_notes == "All requested vendor categories passed deterministic checks."


@pytest.mark.asyncio
async def test_offline_runner_hitl_persistence_and_pii_scrubbing(tmp_path: Path) -> None:
    """Verify HITL pause/deny/approve, SQLite session reload, JSON logs, and scrubbed memory."""
    log_stream = io.StringIO()
    configure_logging("INFO", stream=log_stream)
    span_exporter = InMemorySpanExporter()
    settings = _test_settings(tmp_path)
    configure_telemetry(settings, exporter=span_exporter)

    mock_adapter = LocalMockSheetsAdapter(tmp_path / "mock_sheets")
    set_sheets_adapter_override(mock_adapter)

    try:
        session_service = create_session_service(settings)
        memory_service = create_memory_service(settings)
        app = build_app(settings)

        # Replace models with scripted offline LLMs while preserving real agent/tool wiring.
        guest_payload = [
            {
                "full_name": "Jordan Lee",
                "street_address": "742 Oak Street, Austin, TX 78701",
                "phone_number": "512-555-0199",
                "email": "jordan@example.com",
                "side_or_group": "Bride Family",
                "rsvp_status": "invited",
            }
        ]
        coordinator_llm = _ScriptedLlm(
            model=settings.planner_model,
            responses=[
                # Turn 1: Save wedding profile, then answer user.
                _fc_response(
                    "fc_save_profile",
                    "save_wedding_profile",
                    {
                        "couple_names": ["Alex Rivera", "Sam Patel"],
                        "city": "Austin",
                        "estimated_guest_count": 120,
                        "budget_usd": 40000.0,
                        "target_season": "Autumn 2027",
                    },
                ),
                _text_response("Saved your Austin wedding profile for 120 guests."),
                # Turn 2: Transfer to guest_list_agent.
                _fc_response(
                    "fc_transfer_guest",
                    "transfer_to_agent",
                    {"agent_name": "guest_list_agent"},
                ),
            ],
        )
        guest_llm = _ScriptedLlm(
            model=settings.worker_model,
            responses=[
                # Attempt 1 (denied): requests confirmation.
                _fc_response(
                    "fc_create_denied",
                    "create_guest_list_spreadsheet",
                    {"title": "Austin Wedding Guests", "initial_guests": guest_payload},
                ),
                _text_response("Understood. No guest spreadsheet was created."),
                # Attempt 2 (approved): requests confirmation.
                _fc_response(
                    "fc_create_approved",
                    "create_guest_list_spreadsheet",
                    {"title": "Austin Wedding Guests", "initial_guests": guest_payload},
                ),
                _text_response("Created your wedding guest list spreadsheet."),
                # Turn 3 (after SQLite session reload): list guests.
                _fc_response("fc_list_guests", "list_wedding_guests", {}),
                _text_response("Your guest list currently has 1 invited guest."),
            ],
        )

        assert isinstance(app.root_agent, type(build_root_agent(settings)))
        app.root_agent.model = coordinator_llm
        app.root_agent.sub_agents[0].model = guest_llm  # type: ignore[attr-defined]

        runner = Runner(
            app=app,
            session_service=session_service,
            memory_service=memory_service,
        )
        session = await session_service.create_session(
            app_name=app.name,
            user_id="couple_1",
        )

        # Turn 1: Save profile.
        turn1_texts: list[str] = []
        async for event in runner.run_async(
            user_id="couple_1",
            session_id=session.id,
            new_message=types.Content(
                role="user",
                parts=[types.Part(text="We are Alex Rivera and Sam Patel planning in Austin.")],
            ),
        ):
            if event.is_final_response() and event.content and event.content.parts:
                turn1_texts.extend(p.text for p in event.content.parts if p.text)
        assert any("Saved your Austin wedding profile" in t for t in turn1_texts)

        # Turn 2a: Request guest list creation -> pauses for HITL confirmation.
        confirm_fc: types.FunctionCall | None = None
        async for event in runner.run_async(
            user_id="couple_1",
            session_id=session.id,
            new_message=types.Content(
                role="user",
                parts=[types.Part(text="Create our guest list with Jordan Lee.")],
            ),
        ):
            for fc in event.get_function_calls():
                if fc.name == REQUEST_CONFIRMATION_FUNCTION_CALL_NAME:
                    confirm_fc = fc
        assert confirm_fc is not None
        assert confirm_fc.id is not None
        assert list((tmp_path / "mock_sheets").glob("*.json")) == []

        # Turn 2b: Deny confirmation -> zero spreadsheets written.
        deny_texts: list[str] = []
        async for event in runner.run_async(
            user_id="couple_1",
            session_id=session.id,
            new_message=types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=confirm_fc.id,
                            name=REQUEST_CONFIRMATION_FUNCTION_CALL_NAME,
                            response={"confirmed": False},
                        )
                    )
                ],
            ),
        ):
            if event.is_final_response() and event.content and event.content.parts:
                deny_texts.extend(p.text for p in event.content.parts if p.text)
        assert any("No guest spreadsheet" in t for t in deny_texts)
        assert list((tmp_path / "mock_sheets").glob("*.json")) == []

        # Turn 2c: Request again and approve -> spreadsheet written atomically.
        confirm_fc_2: types.FunctionCall | None = None
        async for event in runner.run_async(
            user_id="couple_1",
            session_id=session.id,
            new_message=types.Content(
                role="user",
                parts=[types.Part(text="Okay, go ahead and create the guest list now.")],
            ),
        ):
            for fc in event.get_function_calls():
                if fc.name == REQUEST_CONFIRMATION_FUNCTION_CALL_NAME:
                    confirm_fc_2 = fc
        assert confirm_fc_2 is not None
        assert confirm_fc_2.id is not None

        approve_texts: list[str] = []
        async for event in runner.run_async(
            user_id="couple_1",
            session_id=session.id,
            new_message=types.Content(
                role="user",
                parts=[
                    types.Part(
                        function_response=types.FunctionResponse(
                            id=confirm_fc_2.id,
                            name=REQUEST_CONFIRMATION_FUNCTION_CALL_NAME,
                            response={"confirmed": True},
                        )
                    )
                ],
            ),
        ):
            if event.is_final_response() and event.content and event.content.parts:
                approve_texts.extend(p.text for p in event.content.parts if p.text)
        assert any("Created your wedding guest list spreadsheet" in t for t in approve_texts)

        created_json_files = list((tmp_path / "mock_sheets").glob("*.json"))
        created_csv_files = list((tmp_path / "mock_sheets").glob("*.csv"))
        assert len(created_json_files) == 1
        assert len(created_csv_files) == 1

        # Turn 3: Fresh Runner + fresh DatabaseSessionService reading the same SQLite DB file.
        reloaded_session_service = create_session_service(settings)
        reloaded_app = build_app(settings)
        reloaded_app.root_agent.model = coordinator_llm  # type: ignore[union-attr]
        reloaded_app.root_agent.sub_agents[0].model = guest_llm  # type: ignore[attr-defined,union-attr]
        reloaded_runner = Runner(
            app=reloaded_app,
            session_service=reloaded_session_service,
            memory_service=memory_service,
        )
        reloaded_session = await reloaded_session_service.get_session(
            app_name=reloaded_app.name,
            user_id="couple_1",
            session_id=session.id,
        )
        assert reloaded_session is not None
        assert reloaded_session.state["user:wedding_profile"]["city"] == "Austin"
        assert reloaded_session.state["user:guest_spreadsheet_id"]

        turn3_texts: list[str] = []
        async for event in reloaded_runner.run_async(
            user_id="couple_1",
            session_id=reloaded_session.id,
            new_message=types.Content(
                role="user",
                parts=[types.Part(text="Who is on our guest list right now?")],
            ),
        ):
            if event.is_final_response() and event.content and event.content.parts:
                turn3_texts.extend(p.text for p in event.content.parts if p.text)
        assert any("1 invited guest" in t for t in turn3_texts)

        await flush_background_memory_tasks()

        # Verify structured JSON logs contain paired tool_intent/tool_outcome and zero raw PII.
        assert os.environ.get("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS") == "false"
        raw_logs = log_stream.getvalue()
        parsed_logs = [json.loads(line) for line in raw_logs.splitlines() if line.strip()]
        events_logged = {entry.get("event") for entry in parsed_logs}
        assert "tool_intent" in events_logged
        assert "tool_outcome" in events_logged
        for entry in parsed_logs:
            if entry.get("event") in {"tool_intent", "tool_outcome"}:
                assert entry.get("session_id") == session.id
                assert entry.get("invocation_id")

        spans_dump = json.dumps(
            [
                {
                    "name": span.name,
                    "attributes": dict(span.attributes or {}),
                }
                for span in span_exporter.get_finished_spans()
            ],
            default=str,
        )

        memory_search = await memory_service.search_memory(
            app_name=app.name,
            user_id="couple_1",
            query="Austin wedding",
        )
        memory_dump = json.dumps(
            [item.model_dump(mode="json") for item in memory_search.memories]
        )

        forbidden_pii = (
            "512-555-0199",
            "555-0199",
            "+15125550199",
            "742 Oak Street",
            "jordan@example.com",
        )
        for pii_value in forbidden_pii:
            assert pii_value not in raw_logs
            assert pii_value not in spans_dump
            assert pii_value not in memory_dump
    finally:
        set_sheets_adapter_override(None)
