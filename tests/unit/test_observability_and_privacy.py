"""Unit tests for PII scrubbing, observability, guardrails, and memory persistence."""

from __future__ import annotations

import asyncio
import io
import json
import os
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock

from google.adk.agents import InvocationContext, LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.events import Event
from google.adk.integrations.model_armor import ModelArmorPlugin
from google.adk.memory import InMemoryMemoryService, SqliteMemoryService
from google.adk.plugins.reflect_retry_tool_plugin import ReflectAndRetryToolPlugin
from google.adk.sessions import (
    DatabaseSessionService,
    InMemorySessionService,
    Session,
    VertexAiSessionService,
)
from google.adk.tools import FunctionTool
from google.genai import types
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from wedding_planner.config import Settings
from wedding_planner.memory import (
    _BACKGROUND_MEMORY_TASKS,
    create_memory_service,
    create_session_service,
    flush_background_memory_tasks,
    schedule_scrubbed_memory_ingestion,
    scrub_events_for_memory,
)
from wedding_planner.plugins import (
    REDACTED_ADDRESS,
    REDACTED_EMAIL,
    REDACTED_NAME,
    REDACTED_PHONE,
    CloudDlpScrubber,
    WeddingObservabilityPlugin,
    build_model_armor_plugin,
    build_reflect_retry_plugin,
    configure_logging,
    configure_telemetry,
    evaluate_vendor_shortlist,
    scrub_pii_payload,
    scrub_pii_text,
)
from wedding_planner.schemas.models import (
    VendorCandidate,
    VendorDiscoveryBundle,
    VendorDiscoveryRequest,
    WeddingProfile,
)

SYNTHETIC_PHONE = "555-0199"
SYNTHETIC_ADDRESS = "742 Oak Street"
SYNTHETIC_EMAIL = "alex@example.com"


def _sample_tool_fn(guest_name: str, phone: str) -> dict[str, str]:
    """Sample tool for observability tests."""
    return {"guest_name": guest_name, "phone": phone}


def _build_adk_contexts(
    *,
    memory_service: Any = None,
    events: list[Event] | None = None,
) -> tuple[InvocationContext, CallbackContext, FunctionTool]:
    agent = LlmAgent(name="guest_coordinator", model="gemini-2.5-flash")
    session = Session(
        id="sess-obs-001",
        app_name="wedding_planner",
        user_id="user-001",
        state={
            "user:wedding_profile": {
                "couple_names": ["Alex Rivera", "Sam Patel"],
                "city": "Austin",
                "estimated_guest_count": 120,
                "budget_usd": 40000.0,
            }
        },
        events=events or [],
    )
    inv_ctx = InvocationContext(
        invocation_id="inv-obs-001",
        agent=agent,
        session=session,
        session_service=InMemorySessionService(),
        memory_service=memory_service,
    )
    tool_ctx = CallbackContext(inv_ctx, function_call_id="fc-001")
    return inv_ctx, tool_ctx, FunctionTool(_sample_tool_fn)


def test_scrub_pii_text_and_payload_masks_all_sensitive_fields() -> None:
    raw_text = (
        f"Reach Alex Rivera at {SYNTHETIC_PHONE}, +44 20 7946 0958, "
        f"{SYNTHETIC_EMAIL}, {SYNTHETIC_ADDRESS}, or 123 Maple Ave, Austin, TX 78701 "
        "for 2026-10-15 with 120 guests."
    )
    scrubbed_text = scrub_pii_text(raw_text, known_names=("Alex Rivera", "Sam Patel"))
    assert SYNTHETIC_PHONE not in scrubbed_text
    assert "+44 20 7946 0958" not in scrubbed_text
    assert SYNTHETIC_EMAIL not in scrubbed_text
    assert SYNTHETIC_ADDRESS not in scrubbed_text
    assert "123 Maple Ave" not in scrubbed_text
    assert "Alex Rivera" not in scrubbed_text
    assert REDACTED_PHONE in scrubbed_text
    assert REDACTED_EMAIL in scrubbed_text
    assert REDACTED_ADDRESS in scrubbed_text
    assert REDACTED_NAME in scrubbed_text
    assert "2026-10-15" in scrubbed_text
    assert "120 guests" in scrubbed_text

    payload = {
        "phone": SYNTHETIC_PHONE,
        "phone_number": "(512) 555-0199",
        "contact_phone": "+1-512-555-0199",
        "address": SYNTHETIC_ADDRESS,
        "street_address": "123 Maple Ave, Austin, TX 78701",
        "email": SYNTHETIC_EMAIL,
        "contact_email": "sam@example.org",
        "full_name": "Jordan Lee",
        "guest_name": "Taylor Kim",
        "couple_names": ["Alex Rivera", "Sam Patel"],
        "notes": f"Confirmed with alex rivera at {SYNTHETIC_EMAIL} / {SYNTHETIC_PHONE}",
    }
    scrubbed = scrub_pii_payload(payload, known_names=("Alex Rivera", "Sam Patel"))
    assert scrubbed["phone"] == REDACTED_PHONE
    assert scrubbed["phone_number"] == REDACTED_PHONE
    assert scrubbed["contact_phone"] == REDACTED_PHONE
    assert scrubbed["address"] == REDACTED_ADDRESS
    assert scrubbed["street_address"] == REDACTED_ADDRESS
    assert scrubbed["email"] == REDACTED_EMAIL
    assert scrubbed["contact_email"] == REDACTED_EMAIL
    assert scrubbed["full_name"] == REDACTED_NAME
    assert scrubbed["guest_name"] == REDACTED_NAME
    assert scrubbed["couple_names"] == [REDACTED_NAME, REDACTED_NAME]
    assert SYNTHETIC_EMAIL not in scrubbed["notes"]
    assert SYNTHETIC_PHONE not in scrubbed["notes"]
    assert "alex rivera" not in scrubbed["notes"].lower()
    # Original input dict must remain unmutated.
    assert payload["phone"] == SYNTHETIC_PHONE


def test_cloud_dlp_scrubber_offline_and_mocked_client() -> None:
    offline = CloudDlpScrubber()
    assert not offline.is_cloud_dlp_enabled
    assert SYNTHETIC_EMAIL not in offline.scrub_text(f"email {SYNTHETIC_EMAIL}")

    mock_client = MagicMock()
    mock_client.deidentify_content.return_value = SimpleNamespace(
        item=SimpleNamespace(value="Contact [DLP_PHONE] at [DLP_EMAIL]")
    )
    scrubber = CloudDlpScrubber(
        deidentify_template="projects/test-proj/locations/us-central1/deidentifyTemplates/tpl-1",
        client=mock_client,
    )
    assert scrubber.is_cloud_dlp_enabled
    result = scrubber.scrub_text(
        f"Contact {SYNTHETIC_PHONE} at {SYNTHETIC_EMAIL} for Sam Patel",
        known_names=("Sam Patel",),
    )
    assert result == "Contact [DLP_PHONE] at [DLP_EMAIL]"
    mock_client.deidentify_content.assert_called_once_with(
        request={
            "parent": "projects/test-proj/locations/us-central1",
            "deidentify_template_name": (
                "projects/test-proj/locations/us-central1/deidentifyTemplates/tpl-1"
            ),
            "item": {
                "value": f"Contact {SYNTHETIC_PHONE} at {SYNTHETIC_EMAIL} for Sam Patel",
            },
        }
    )


async def test_observability_plugin_logs_json_correlations_and_otel_spans() -> None:
    os.environ["ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"] = "true"
    log_stream = io.StringIO()
    configure_logging("INFO", stream=log_stream)

    exporter = InMemorySpanExporter()
    settings = Settings(otel_exporter_mode="none")
    provider = configure_telemetry(settings, exporter=exporter)

    assert os.environ["ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"] == "false"

    inv_ctx, tool_ctx, tool = _build_adk_contexts()
    plugin = WeddingObservabilityPlugin(tracer_provider=provider)

    await plugin.before_run_callback(invocation_context=inv_ctx)
    await plugin.before_tool_callback(
        tool=tool,
        tool_args={
            "guest_name": "Alex Rivera",
            "phone": SYNTHETIC_PHONE,
            "street_address": SYNTHETIC_ADDRESS,
            "email": SYNTHETIC_EMAIL,
            "note": f"Call {SYNTHETIC_PHONE} or {SYNTHETIC_EMAIL} at {SYNTHETIC_ADDRESS}",
        },
        tool_context=tool_ctx,
    )
    await plugin.after_tool_callback(
        tool=tool,
        tool_args={},
        tool_context=tool_ctx,
        result={"ok": True, "contact_email": SYNTHETIC_EMAIL, "summary": "Saved Alex Rivera"},
    )
    await plugin.before_tool_callback(
        tool=tool,
        tool_args={"phone": SYNTHETIC_PHONE},
        tool_context=tool_ctx,
    )
    await plugin.on_tool_error_callback(
        tool=tool,
        tool_args={"phone": SYNTHETIC_PHONE},
        tool_context=tool_ctx,
        error=RuntimeError(f"Failed delivery to {SYNTHETIC_ADDRESS} for {SYNTHETIC_EMAIL}"),
    )
    await plugin.after_run_callback(invocation_context=inv_ctx)

    raw_output = log_stream.getvalue()
    assert SYNTHETIC_PHONE not in raw_output
    assert SYNTHETIC_ADDRESS not in raw_output
    assert SYNTHETIC_EMAIL not in raw_output
    assert "Alex Rivera" not in raw_output

    records = [json.loads(line) for line in raw_output.strip().splitlines()]
    events_by_name = [record["event"] for record in records]
    assert events_by_name == [
        "agent_run_start",
        "tool_intent",
        "tool_outcome",
        "tool_intent",
        "tool_outcome",
        "agent_run_end",
    ]

    run_start, intent_ok, outcome_ok, _, outcome_err, run_end = records
    assert run_start["trace_id"] is not None
    assert len(run_start["trace_id"]) == 32
    assert intent_ok["trace_id"] == run_start["trace_id"]
    assert outcome_ok["trace_id"] == run_start["trace_id"]
    assert outcome_err["trace_id"] == run_start["trace_id"]
    assert run_end["trace_id"] == run_start["trace_id"]

    assert intent_ok["session_id"] == "sess-obs-001"
    assert intent_ok["invocation_id"] == "inv-obs-001"
    assert intent_ok["agent_name"] == "guest_coordinator"
    assert intent_ok["tool_name"] == "_sample_tool_fn"
    assert intent_ok["intended_action"] == "invoke:_sample_tool_fn"
    assert intent_ok["tool_args"]["phone"] == REDACTED_PHONE
    assert intent_ok["tool_args"]["street_address"] == REDACTED_ADDRESS
    assert intent_ok["tool_args"]["email"] == REDACTED_EMAIL

    assert outcome_ok["status"] == "ok"
    assert isinstance(outcome_ok["latency_ms"], float)
    assert outcome_ok["latency_ms"] >= 0.0
    assert outcome_ok["result_summary"]["contact_email"] == REDACTED_EMAIL

    assert outcome_err["status"] == "error"
    assert outcome_err["error_type"] == "RuntimeError"
    assert REDACTED_ADDRESS in outcome_err["error_message"]
    assert REDACTED_EMAIL in outcome_err["error_message"]

    spans = exporter.get_finished_spans()
    assert len(spans) == 3
    for span in spans:
        attrs = dict(span.attributes or {})
        serialized_attrs = json.dumps(attrs)
        assert SYNTHETIC_PHONE not in serialized_attrs
        assert SYNTHETIC_ADDRESS not in serialized_attrs
        assert SYNTHETIC_EMAIL not in serialized_attrs
        assert "Alex Rivera" not in serialized_attrs


def test_guardrails_factories_and_vendor_shortlist_eval() -> None:
    log_stream = io.StringIO()
    configure_logging("INFO", stream=log_stream)

    offline_settings = Settings()
    assert build_model_armor_plugin(offline_settings) is None
    disabled_logs = [json.loads(line) for line in log_stream.getvalue().strip().splitlines()]
    assert any(entry["event"] == "model_armor_disabled" for entry in disabled_logs)

    mock_armor_client = MagicMock()
    armor_settings = Settings(
        model_armor_prompt_template="projects/p/locations/us-central1/templates/prompt-tpl",
        model_armor_response_template="projects/p/locations/us-central1/templates/resp-tpl",
    )
    armor_plugin = build_model_armor_plugin(armor_settings, client=mock_armor_client)
    assert isinstance(armor_plugin, ModelArmorPlugin)
    assert armor_plugin._config.deidentify_sensitive_data is True

    retry_plugin = build_reflect_retry_plugin()
    assert isinstance(retry_plugin, ReflectAndRetryToolPlugin)
    assert retry_plugin.max_retries == 2
    assert retry_plugin.throw_exception_if_retry_exceeded is False

    profile = WeddingProfile(
        couple_names=["Alex Rivera", "Sam Patel"],
        city="Austin",
        estimated_guest_count=120,
        budget_usd=10000.0,
    )
    clean_bundle = VendorDiscoveryBundle(
        query=VendorDiscoveryRequest(
            location="Austin, TX",
            guest_count=120,
            categories=["photographer", "florist", "dj"],
        ),
        photographers=[
            VendorCandidate(
                name="Hill Country Lens",
                category="photographer",
                location="Austin, TX",
                estimated_cost_usd=4500.0,
                website_url="https://hillcountrylens.example.com",
            )
        ],
        florists=[
            VendorCandidate(
                name="Bluebonnet Blooms",
                category="florist",
                location="Austin, TX",
                estimated_cost_usd=3000.0,
                website_url="https://bluebonnet.example.com",
            )
        ],
        djs=[
            VendorCandidate(
                name="Sixth Street Sounds",
                category="dj",
                location="Austin, TX",
                estimated_cost_usd=2000.0,
                website_url="https://sixthstreetsounds.example.com",
            )
        ],
    )
    assert evaluate_vendor_shortlist(clean_bundle, profile) == []

    flawed_bundle = VendorDiscoveryBundle(
        query=VendorDiscoveryRequest(
            location="Austin, TX",
            guest_count=120,
            categories=["photographer", "florist", "dj"],
        ),
        photographers=[
            VendorCandidate(
                name="Dallas Snapshots",
                category="photographer",
                location="Dallas, TX",
                estimated_cost_usd=15000.0,
                website_url=None,
            )
        ],
        florists=[],
        djs=[],
    )
    findings = evaluate_vendor_shortlist(flawed_bundle, profile)
    joined = "\n".join(findings)
    assert "florist" in joined
    assert "dj" in joined
    assert "City mismatch" in joined
    assert "Missing source/website URL" in joined
    assert "Budget exceeded" in joined


async def test_session_and_memory_service_factories(tmp_path: Path) -> None:
    session_db = tmp_path / "nested" / "sessions.db"
    memory_db = tmp_path / "nested_mem" / "memory.db"

    sqlite_settings = Settings(
        session_backend="sqlite",
        session_db_url=f"sqlite+aiosqlite:///{session_db}",
        memory_backend="sqlite",
        memory_db_path=str(memory_db),
    )
    session_svc = create_session_service(sqlite_settings)
    memory_svc = create_memory_service(sqlite_settings)
    assert isinstance(session_svc, DatabaseSessionService)
    assert isinstance(memory_svc, SqliteMemoryService)
    assert session_db.parent.exists()
    assert memory_db.parent.exists()
    await memory_svc.close()

    in_mem_settings = Settings(session_backend="memory", memory_backend="memory")
    assert isinstance(create_session_service(in_mem_settings), InMemorySessionService)
    assert isinstance(create_memory_service(in_mem_settings), InMemoryMemoryService)

    vertex_session = create_session_service(
        Settings(
            session_backend="vertex",
            google_cloud_project="test-proj",
            google_cloud_location="us-central1",
            agent_engine_id="12345",
        )
    )
    assert isinstance(vertex_session, VertexAiSessionService)


async def test_scrub_events_and_non_blocking_memory_ingestion(tmp_path: Path) -> None:
    pii_event = Event(
        invocation_id="inv-obs-001",
        author="user",
        content=types.Content(
            role="user",
            parts=[
                types.Part(
                    text=(
                        f"Alex Rivera lives at {SYNTHETIC_ADDRESS}, "
                        f"phone {SYNTHETIC_PHONE}, email {SYNTHETIC_EMAIL}."
                    )
                ),
                types.Part(
                    function_call=types.FunctionCall(
                        name="add_wedding_guests",
                        args={
                            "full_name": "Alex Rivera",
                            "street_address": SYNTHETIC_ADDRESS,
                            "phone_number": SYNTHETIC_PHONE,
                            "email": SYNTHETIC_EMAIL,
                        },
                    )
                ),
                types.Part(
                    function_response=types.FunctionResponse(
                        name="add_wedding_guests",
                        response={
                            "ok": True,
                            "message": f"Added guest with {SYNTHETIC_EMAIL} and {SYNTHETIC_PHONE}",
                            "address": SYNTHETIC_ADDRESS,
                        },
                    )
                ),
            ],
        ),
    )

    scrubbed_list = scrub_events_for_memory([pii_event], known_names=("Alex Rivera",))
    assert len(scrubbed_list) == 1
    scrubbed_parts = scrubbed_list[0].content.parts
    assert scrubbed_parts is not None
    assert SYNTHETIC_ADDRESS not in (scrubbed_parts[0].text or "")
    assert SYNTHETIC_PHONE not in (scrubbed_parts[0].text or "")
    assert SYNTHETIC_EMAIL not in (scrubbed_parts[0].text or "")
    assert "Alex Rivera" not in (scrubbed_parts[0].text or "")

    assert scrubbed_parts[1].function_call is not None
    fc_args = scrubbed_parts[1].function_call.args or {}
    assert fc_args["full_name"] == REDACTED_NAME
    assert fc_args["street_address"] == REDACTED_ADDRESS
    assert fc_args["phone_number"] == REDACTED_PHONE
    assert fc_args["email"] == REDACTED_EMAIL

    assert scrubbed_parts[2].function_response is not None
    fr_resp = scrubbed_parts[2].function_response.response or {}
    assert fr_resp["address"] == REDACTED_ADDRESS
    assert SYNTHETIC_EMAIL not in fr_resp["message"]
    assert SYNTHETIC_PHONE not in fr_resp["message"]

    # Original event must remain untouched.
    assert SYNTHETIC_PHONE in (pii_event.content.parts[0].text or "")  # type: ignore[index]

    # Verify non-blocking background ingestion with SqliteMemoryService.
    memory_db = tmp_path / "adk" / "wedding_memory.db"
    memory_svc = create_memory_service(
        Settings(memory_backend="sqlite", memory_db_path=str(memory_db))
    )
    try:
        _, cb_ctx, _ = _build_adk_contexts(memory_service=memory_svc, events=[pii_event])
        result = await schedule_scrubbed_memory_ingestion(callback_context=cb_ctx)
        assert result is None
        assert len(_BACKGROUND_MEMORY_TASKS) == 1

        # Yield once to confirm task runs asynchronously and flush cleanly.
        await asyncio.sleep(0)
        await flush_background_memory_tasks()
        assert len(_BACKGROUND_MEMORY_TASKS) == 0

        search_resp = await memory_svc.search_memory(
            app_name="wedding_planner",
            user_id="user-001",
            query="lives",
        )
        serialized = json.dumps([m.model_dump(mode="json") for m in search_resp.memories])
        assert search_resp.memories
        assert SYNTHETIC_PHONE not in serialized
        assert SYNTHETIC_ADDRESS not in serialized
        assert SYNTHETIC_EMAIL not in serialized
        assert "Alex Rivera" not in serialized
        assert REDACTED_PHONE in serialized
    finally:
        await memory_svc.close()
