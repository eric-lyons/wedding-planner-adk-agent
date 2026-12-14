"""Guest list management sub-agent with HITL confirmation on sheet writes."""

from __future__ import annotations

from google.adk.agents import LlmAgent

from wedding_planner.prompts.constitutions import GUEST_LIST_CONSTITUTION
from wedding_planner.tools.guest_tools import build_guest_function_tools


def build_guest_list_agent(worker_model: str) -> LlmAgent:
    """Build the Flash sub-agent responsible for wedding guest list operations."""
    clean_model = worker_model.strip()
    if not clean_model:
        raise ValueError("worker_model must not be empty or whitespace")

    return LlmAgent(
        name="guest_list_agent",
        model=clean_model,
        description=(
            "Create, view, add, update, and remove wedding guest list records "
            "and RSVP statuses with explicit user confirmation on sheet writes."
        ),
        instruction=GUEST_LIST_CONSTITUTION,
        tools=list(build_guest_function_tools()),
    )
