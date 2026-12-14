"""Search-only wedding venue finder sub-agent wrapped as an AgentTool."""

from __future__ import annotations

from google.adk.agents import LlmAgent
from google.adk.tools import AgentTool, google_search

from wedding_planner.prompts.constitutions import VENUE_FINDER_CONSTITUTION
from wedding_planner.schemas.models import VenueSearchQuery


def _require_model_name(worker_model: str) -> str:
    clean = worker_model.strip()
    if not clean:
        raise ValueError("worker_model must not be empty or whitespace")
    return clean


def build_venue_finder_agent(worker_model: str) -> LlmAgent:
    """Build a search-only Flash agent for discovering grounded wedding venues."""
    model_name = _require_model_name(worker_model)
    return LlmAgent(
        name="search_wedding_venues",
        model=model_name,
        description=(
            "Search the web for wedding venues matching location, guest count, "
            "budget, and style requirements, returning grounded candidates with source URLs."
        ),
        instruction=VENUE_FINDER_CONSTITUTION,
        input_schema=VenueSearchQuery,
        tools=[google_search],
        output_key="temp:venue_results",
    )


def build_venue_search_tool(worker_model: str) -> AgentTool:
    """Wrap the venue finder agent as an AgentTool that propagates grounding metadata."""
    return AgentTool(
        agent=build_venue_finder_agent(worker_model),
        propagate_grounding_metadata=True,
    )
