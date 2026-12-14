"""Runtime guardrails: Model Armor, Reflect-and-Retry, and deterministic self-eval."""

from __future__ import annotations

from typing import Any

from google.adk.integrations.model_armor import ModelArmorConfig, ModelArmorPlugin
from google.adk.plugins.reflect_retry_tool_plugin import ReflectAndRetryToolPlugin

from wedding_planner.config import Settings
from wedding_planner.plugins.observability import get_logger
from wedding_planner.schemas.models import (
    VendorCandidate,
    VendorDiscoveryBundle,
    WeddingProfile,
)

_CATEGORY_ALIASES: dict[str, str] = {
    "photographer": "photographer",
    "photographers": "photographer",
    "photography": "photographer",
    "florist": "florist",
    "florists": "florist",
    "floral": "florist",
    "dj": "dj",
    "djs": "dj",
    "music": "dj",
}


def build_model_armor_plugin(
    settings: Settings,
    *,
    client: Any = None,
) -> ModelArmorPlugin | None:
    """Build ModelArmorPlugin when at least one template is configured, else return None."""
    prompt_template = settings.model_armor_prompt_template.strip() or None
    response_template = settings.model_armor_response_template.strip() or None
    tool_output_template = settings.model_armor_tool_output_template.strip() or None

    if not any((prompt_template, response_template, tool_output_template)):
        get_logger("guardrails").info(
            "model_armor_disabled",
            reason="no_model_armor_templates_configured",
        )
        return None

    config = ModelArmorConfig(
        prompt_template_name=prompt_template,
        response_template_name=response_template,
        tool_output_template_name=tool_output_template,
        deidentify_sensitive_data=True,
    )
    return ModelArmorPlugin(config=config, client=client)


def build_reflect_retry_plugin() -> ReflectAndRetryToolPlugin:
    """Build ReflectAndRetryToolPlugin with bounded retries and non-fatal exhaustion."""
    return ReflectAndRetryToolPlugin(
        max_retries=2,
        throw_exception_if_retry_exceeded=False,
    )


def _candidates_for_category(
    bundle: VendorDiscoveryBundle,
    requested_category: str,
    all_candidates: list[VendorCandidate],
) -> list[VendorCandidate]:
    normalized = requested_category.strip().lower()
    canonical = _CATEGORY_ALIASES.get(normalized, normalized)
    if canonical == "photographer" and bundle.photographers:
        return list(bundle.photographers)
    if canonical == "florist" and bundle.florists:
        return list(bundle.florists)
    if canonical == "dj" and bundle.djs:
        return list(bundle.djs)
    return [
        candidate
        for candidate in all_candidates
        if _CATEGORY_ALIASES.get(
            candidate.category.strip().lower(),
            candidate.category.strip().lower(),
        )
        == canonical
    ]


def evaluate_vendor_shortlist(
    bundle: VendorDiscoveryBundle,
    profile: WeddingProfile | None,
) -> list[str]:
    """Run deterministic self-eval checks on a discovered vendor bundle."""
    findings: list[str] = []
    all_candidates = [
        *bundle.photographers,
        *bundle.florists,
        *bundle.djs,
    ]

    for requested_category in bundle.query.categories:
        matches = _candidates_for_category(bundle, requested_category, all_candidates)
        if not matches:
            findings.append(
                f"Missing vendor candidates for requested category '{requested_category}'."
            )

    target_city = (
        profile.city.strip()
        if profile is not None
        else bundle.query.location.split(",")[0].strip()
    )
    target_city_lower = target_city.lower()

    if profile is not None and target_city_lower not in bundle.query.location.lower():
        findings.append(
            f"Query location '{bundle.query.location}' does not match profile city '{target_city}'."
        )

    for candidate in all_candidates:
        if target_city_lower and target_city_lower not in candidate.location.lower():
            findings.append(
                f"City mismatch for {candidate.category} '{candidate.name}': "
                f"expected '{target_city}', got '{candidate.location}'."
            )
        if not candidate.website_url or not candidate.website_url.strip():
            findings.append(
                f"Missing source/website URL for {candidate.category} '{candidate.name}'."
            )
        if (
            profile is not None
            and candidate.estimated_cost_usd is not None
            and candidate.estimated_cost_usd > profile.budget_usd
        ):
            findings.append(
                f"Budget exceeded for {candidate.category} '{candidate.name}': "
                f"estimated ${candidate.estimated_cost_usd:,.0f} exceeds "
                f"profile budget ${profile.budget_usd:,.0f}."
            )

    return findings
