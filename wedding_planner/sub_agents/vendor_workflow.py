"""Parallel vendor discovery ADK Workflow using JoinNode and deterministic self-eval."""

from __future__ import annotations

import json
import re
from typing import Any

from google.adk.agents import LlmAgent
from google.adk.agents.callback_context import CallbackContext
from google.adk.tools import google_search
from google.adk.workflow import START, JoinNode, Workflow, node
from google.genai import types
from pydantic import ValidationError

from wedding_planner.plugins.guardrails import evaluate_vendor_shortlist
from wedding_planner.prompts.constitutions import (
    DJ_FINDER_CONSTITUTION,
    FLORIST_FINDER_CONSTITUTION,
    PHOTOGRAPHER_FINDER_CONSTITUTION,
)
from wedding_planner.schemas.models import (
    VendorCandidate,
    VendorDiscoveryBundle,
    VendorDiscoveryRequest,
    WeddingProfile,
)

_CODE_FENCE_RE = re.compile(r"```(?:json)?\s*([\s\S]*?)```", re.IGNORECASE)
_CATEGORY_SPECS: tuple[tuple[str, str, str, str], ...] = (
    (
        "photographer_finder",
        "photographer",
        "temp:photographer_results",
        PHOTOGRAPHER_FINDER_CONSTITUTION,
    ),
    (
        "florist_finder",
        "florist",
        "temp:florist_results",
        FLORIST_FINDER_CONSTITUTION,
    ),
    (
        "dj_finder",
        "dj",
        "temp:dj_results",
        DJ_FINDER_CONSTITUTION,
    ),
)


def _require_model_name(worker_model: str) -> str:
    clean = worker_model.strip()
    if not clean:
        raise ValueError("worker_model must not be empty or whitespace")
    return clean


def _build_vendor_worker(
    *,
    name: str,
    category: str,
    output_key: str,
    instruction: str,
    worker_model: str,
) -> LlmAgent:
    return LlmAgent(
        name=name,
        model=worker_model,
        description=f"Search the web for wedding {category} options with grounded source links.",
        instruction=instruction,
        tools=[google_search],
        output_key=output_key,
    )


def build_vendor_search_agents(worker_model: str) -> tuple[LlmAgent, LlmAgent, LlmAgent]:
    """Build the three search-only Flash worker agents for parallel vendor discovery."""
    model_name = _require_model_name(worker_model)
    photographer_finder, florist_finder, dj_finder = (
        _build_vendor_worker(
            name=name,
            category=category,
            output_key=output_key,
            instruction=instruction,
            worker_model=model_name,
        )
        for name, category, output_key, instruction in _CATEGORY_SPECS
    )
    return photographer_finder, florist_finder, dj_finder


def _parse_json_payload(raw_text: str) -> Any | None:
    stripped = raw_text.strip()
    if not stripped:
        return None

    candidates_to_try = [stripped]
    fence_match = _CODE_FENCE_RE.search(stripped)
    if fence_match:
        candidates_to_try.insert(0, fence_match.group(1).strip())

    for candidate in candidates_to_try:
        try:
            return json.loads(candidate)
        except json.JSONDecodeError:
            pass

    for open_ch, close_ch in (("[", "]"), ("{", "}")):
        start = stripped.find(open_ch)
        end = stripped.rfind(close_ch)
        if start != -1 and end > start:
            try:
                return json.loads(stripped[start : end + 1])
            except json.JSONDecodeError:
                pass
    return None


def _coerce_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        cleaned = value.strip()
        return [cleaned] if cleaned else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if item is not None and str(item).strip()]
    cleaned = str(value).strip()
    return [cleaned] if cleaned else []


def _coerce_vendor_candidate(
    item: dict[str, Any],
    *,
    category: str,
    default_location: str,
) -> VendorCandidate | None:
    name = str(item.get("name", "")).strip()
    if not name:
        return None

    location = str(item.get("location") or default_location).strip() or default_location
    payload: dict[str, Any] = {
        "name": name,
        "category": str(item.get("category") or category).strip() or category,
        "location": location,
        "estimated_cost_usd": item.get("estimated_cost_usd"),
        "services_included": _coerce_str_list(item.get("services_included")),
        "pros": _coerce_str_list(item.get("pros")),
        "cons": _coerce_str_list(item.get("cons")),
        "contact_email": item.get("contact_email"),
        "contact_phone": item.get("contact_phone"),
        "website_url": item.get("website_url") or item.get("source_url"),
        "fit_score": item.get("fit_score", 0.0),
    }

    raw_score = payload["fit_score"]
    if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
        score = float(raw_score)
        if 10.0 < score <= 100.0:
            score /= 10.0
        payload["fit_score"] = max(0.0, min(10.0, score))
    else:
        payload["fit_score"] = 0.0

    try:
        return VendorCandidate.model_validate(payload)
    except ValidationError:
        # Web results sometimes contain non-E.164 phone labels or display emails;
        # drop invalid optional contact fields instead of discarding a valid vendor.
        payload["contact_email"] = None
        payload["contact_phone"] = None
        try:
            return VendorCandidate.model_validate(payload)
        except ValidationError:
            return None


def _parse_vendor_candidates(
    raw_output: Any,
    *,
    category: str,
    default_location: str,
) -> tuple[list[VendorCandidate], str | None]:
    if raw_output is None:
        return [], None

    parsed: Any = raw_output
    raw_text: str | None = None
    if isinstance(raw_output, str):
        raw_text = raw_output.strip()
        if not raw_text:
            return [], None
        parsed = _parse_json_payload(raw_text)
        if parsed is None:
            return [], raw_text[:400]

    items: list[Any]
    if isinstance(parsed, list):
        items = parsed
    elif isinstance(parsed, dict):
        container = (
            parsed.get("candidates")
            or parsed.get(f"{category}s")
            or parsed.get(category)
            or parsed.get("results")
            or parsed.get("items")
        )
        if isinstance(container, list):
            items = container
        elif "name" in parsed:
            items = [parsed]
        else:
            items = []
    else:
        return [], raw_text[:400] if raw_text else None

    candidates: list[VendorCandidate] = []
    for entry in items:
        if isinstance(entry, VendorCandidate):
            candidates.append(entry)
        elif isinstance(entry, dict):
            candidate = _coerce_vendor_candidate(
                entry,
                category=category,
                default_location=default_location,
            )
            if candidate is not None:
                candidates.append(candidate)

    if not candidates and raw_text:
        return [], raw_text[:400]
    return candidates, None


def _coerce_request(raw: Any) -> VendorDiscoveryRequest | None:
    if isinstance(raw, VendorDiscoveryRequest):
        return raw
    if isinstance(raw, dict):
        try:
            return VendorDiscoveryRequest.model_validate(raw)
        except ValidationError:
            return None
    if isinstance(raw, types.Content) and raw.parts:
        text = "".join(part.text for part in raw.parts if part.text)
        return _coerce_request(text)
    if isinstance(raw, str) and raw.strip():
        try:
            return VendorDiscoveryRequest.model_validate_json(raw.strip())
        except ValidationError:
            return None
    return None


def _extract_discovery_request(ctx: CallbackContext) -> VendorDiscoveryRequest:
    parent_ctx = getattr(ctx, "parent_ctx", None)
    scheduler = getattr(parent_ctx, "_workflow_scheduler", None)
    sched_state = getattr(scheduler, "_state", None)
    start_input = getattr(sched_state, "start_input", None)
    if (req := _coerce_request(start_input)) is not None:
        return req

    if (req := _coerce_request(ctx.state.get("temp:vendor_discovery_request"))) is not None:
        return req

    session = getattr(ctx, "session", None)
    for event in reversed(getattr(session, "events", ()) or ()):
        for fc in event.get_function_calls():
            if (
                fc.name == "discover_wedding_vendors"
                and fc.args
                and (req := _coerce_request(dict(fc.args))) is not None
            ):
                return req

    raw_profile = ctx.state.get("user:wedding_profile")
    if isinstance(raw_profile, dict) and raw_profile.get("city") and raw_profile.get("estimated_guest_count"):
        return VendorDiscoveryRequest(
            location=str(raw_profile["city"]),
            guest_count=int(raw_profile["estimated_guest_count"]),
            total_budget_usd=raw_profile.get("budget_usd"),
        )

    raise ValueError("Missing VendorDiscoveryRequest input in vendor workflow context.")


def _extract_profile(ctx: CallbackContext) -> WeddingProfile | None:
    raw_profile = ctx.state.get("user:wedding_profile")
    if isinstance(raw_profile, WeddingProfile):
        return raw_profile
    if isinstance(raw_profile, dict):
        try:
            return WeddingProfile.model_validate(raw_profile)
        except ValidationError:
            return None
    return None


@node
def merge_vendor_shortlist(
    node_input: dict[str, Any],
    ctx: CallbackContext,
) -> VendorDiscoveryBundle:
    """Merge parallel vendor search outputs into a self-evaluated VendorDiscoveryBundle."""
    request = _extract_discovery_request(ctx)
    profile = _extract_profile(ctx)
    joined = node_input if isinstance(node_input, dict) else {}

    notes_parts: list[str] = []
    by_category: dict[str, list[VendorCandidate]] = {}

    for agent_name, category, state_key, _ in _CATEGORY_SPECS:
        raw_value = joined.get(agent_name)
        if raw_value is None:
            raw_value = ctx.state.get(state_key)
        parsed_candidates, raw_note = _parse_vendor_candidates(
            raw_value,
            category=category,
            default_location=request.location,
        )
        by_category[category] = parsed_candidates
        if raw_note:
            notes_parts.append(f"{category}: {raw_note}")

    photographers = by_category["photographer"]
    florists = by_category["florist"]
    djs = by_category["dj"]

    summary = (
        f"Discovered {len(photographers)} photographers, {len(florists)} florists, "
        f"and {len(djs)} DJs for {request.location}."
    )
    if notes_parts:
        summary = f"{summary} Unstructured notes: {' | '.join(notes_parts)}"

    bundle = VendorDiscoveryBundle(
        query=request,
        photographers=photographers,
        florists=florists,
        djs=djs,
        summary=summary,
    )
    eval_findings = evaluate_vendor_shortlist(bundle, profile)
    self_eval_notes = (
        "\n".join(eval_findings)
        if eval_findings
        else "All requested vendor categories passed deterministic checks."
    )
    return bundle.model_copy(update={"self_eval_notes": self_eval_notes})


def build_vendor_discovery_workflow(worker_model: str) -> Workflow:
    """Build the parallel ADK Workflow for photographer, florist, and DJ discovery."""
    photographer_finder, florist_finder, dj_finder = build_vendor_search_agents(worker_model)
    join_node = JoinNode(name="join_vendor_searches")
    return Workflow(
        name="discover_wedding_vendors",
        description=(
            "Search wedding photographers, florists, and DJs in parallel using grounded web "
            "search, then merge and self-evaluate the combined vendor shortlist."
        ),
        input_schema=VendorDiscoveryRequest,
        output_schema=VendorDiscoveryBundle,
        edges=[
            (
                START,
                (photographer_finder, florist_finder, dj_finder),
                join_node,
                merge_vendor_shortlist,
            )
        ],
    )
