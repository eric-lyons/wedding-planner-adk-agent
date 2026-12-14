"""Root ADK coordinator agent and resumable App wiring for the wedding planner."""

from __future__ import annotations

from typing import Any

import structlog
from google.adk.agents import LlmAgent
from google.adk.apps.app import App, EventsCompactionConfig, ResumabilityConfig
from google.adk.apps.llm_event_summarizer import LlmEventSummarizer
from google.adk.models.google_llm import Gemini
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools import FunctionTool, preload_memory

from wedding_planner.config import Settings, load_settings
from wedding_planner.memory.services import schedule_scrubbed_memory_ingestion
from wedding_planner.plugins.guardrails import (
    build_model_armor_plugin,
    build_reflect_retry_plugin,
)
from wedding_planner.plugins.observability import (
    WeddingObservabilityPlugin,
    configure_logging,
    configure_telemetry,
)
from wedding_planner.plugins.pii_scrubber import CloudDlpScrubber
from wedding_planner.prompts.constitutions import COORDINATOR_CONSTITUTION
from wedding_planner.sub_agents.guest_agent import build_guest_list_agent
from wedding_planner.sub_agents.vendor_workflow import build_vendor_discovery_workflow
from wedding_planner.sub_agents.venue_finder import build_venue_search_tool
from wedding_planner.tools.profile_tools import (
    get_wedding_profile,
    save_wedding_profile,
)


def build_root_agent(settings: Settings) -> LlmAgent:
    """Build the Pro-tier wedding planner coordinator agent."""
    # ADK's LlmAgent converts Workflow BaseNode entries to NodeTool at runtime.
    tools: list[Any] = [
        FunctionTool(save_wedding_profile),
        FunctionTool(get_wedding_profile),
        build_venue_search_tool(settings.worker_model),
        build_vendor_discovery_workflow(settings.worker_model),
        preload_memory,
    ]
    return LlmAgent(
        name="wedding_planner_coordinator",
        model=settings.planner_model,
        description=(
            "Primary wedding planning coordinator managing couple profiles, grounded "
            "venue search, parallel vendor discovery, and guest list coordination."
        ),
        instruction=COORDINATOR_CONSTITUTION,
        tools=tools,
        sub_agents=[build_guest_list_agent(settings.worker_model)],
        after_agent_callback=schedule_scrubbed_memory_ingestion,
    )


def build_app(settings: Settings | None = None) -> App:
    """Build the resumable ADK App with compaction, telemetry, and guardrail plugins."""
    resolved_settings = settings if settings is not None else load_settings()
    if not structlog.is_configured():
        configure_logging(resolved_settings.log_level)
    configure_telemetry(resolved_settings)

    scrubber = (
        CloudDlpScrubber(
            deidentify_template=resolved_settings.cloud_dlp_deidentify_template,
            project=resolved_settings.google_cloud_project,
            location=resolved_settings.google_cloud_location,
        )
        if resolved_settings.cloud_dlp_deidentify_template
        else None
    )

    plugins: list[BasePlugin] = [
        WeddingObservabilityPlugin(scrubber=scrubber),
        build_reflect_retry_plugin(),
    ]
    if (model_armor := build_model_armor_plugin(resolved_settings)) is not None:
        plugins.append(model_armor)

    return App(
        name="wedding_planner",
        root_agent=build_root_agent(resolved_settings),
        plugins=plugins,
        events_compaction_config=EventsCompactionConfig(
            compaction_interval=6,
            overlap_size=2,
            token_threshold=12000,
            event_retention_size=4,
            summarizer=LlmEventSummarizer(
                llm=Gemini(model=resolved_settings.worker_model),
            ),
        ),
        resumability_config=ResumabilityConfig(is_resumable=True),
    )


app: App = build_app()
if not isinstance(app.root_agent, LlmAgent):
    raise TypeError("Expected wedding_planner App.root_agent to be an LlmAgent.")
root_agent: LlmAgent = app.root_agent

__all__ = ["app", "build_app", "build_root_agent", "root_agent"]
