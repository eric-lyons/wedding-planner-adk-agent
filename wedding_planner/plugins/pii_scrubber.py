"""Deterministic PII scrubbing for logs, telemetry, and long-term memory persistence."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from pydantic import BaseModel

REDACTED_EMAIL = "[REDACTED_EMAIL]"
REDACTED_PHONE = "[REDACTED_PHONE]"
REDACTED_ADDRESS = "[REDACTED_ADDRESS]"
REDACTED_NAME = "[REDACTED_NAME]"

_EMAIL_FIELD_KEYS = frozenset({"email", "contact_email"})
_PHONE_FIELD_KEYS = frozenset({"phone", "phone_number", "contact_phone"})
_ADDRESS_FIELD_KEYS = frozenset({"address", "street_address"})
_NAME_FIELD_KEYS = frozenset({"full_name", "guest_name", "couple_names"})

_EMAIL_RE = re.compile(
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b",
)

_STREET_SUFFIXES = (
    r"Street|St|Avenue|Ave|Road|Rd|Boulevard|Blvd|Drive|Dr|Lane|Ln|Court|Ct|"
    r"Circle|Cir|Way|Place|Pl|Parkway|Pkwy|Terrace|Ter|Trail|Trl"
)

_ADDRESS_RE = re.compile(
    rf"\b\d{{1,6}}\s+"
    rf"(?:[NSEW]\.?\s+)?"
    rf"[A-Za-z0-9][A-Za-z0-9'.-]*(?:\s+[A-Za-z0-9'.-]+){{0,4}}\s+"
    rf"(?:{_STREET_SUFFIXES})\b\.?"
    rf"(?:\s*,?\s*(?:Apt|Apartment|Suite|Ste|Unit|#)\s*[A-Za-z0-9-]+)?"
    rf"(?:\s*,\s*[A-Za-z][A-Za-z .'-]{{1,40}},\s*[A-Za-z]{{2}}(?:\s+\d{{5}}(?:-\d{{4}})?)?)?",
    re.IGNORECASE,
)

# Matches international numbers (+CC ...), 10-digit US numbers, and 7-digit local numbers
# with separators (e.g. 555-0199), while avoiding YYYY-MM-DD dates and plain 5-digit numbers.
_PHONE_RE = re.compile(
    r"(?<!\w)("
    r"\+\d{1,3}(?:[\s.-]?\(?\d{1,4}\)?){2,5}"
    r"|\(?\d{3}\)?[\s.-]\d{3}[\s.-]\d{4}"
    r"|\b1[\s.-]\d{3}[\s.-]\d{3}[\s.-]\d{4}\b"
    r"|\b\d{3}[-.\s]\d{4}\b"
    r")(?!\w)"
)

_DLP_TEMPLATE_PARENT_RE = re.compile(
    r"^(projects/[^/]+(?:/locations/[^/]+)?)/deidentifyTemplates/[^/]+$"
)


def _normalize_key(key: object) -> str:
    return str(key).strip().lower().replace("-", "_").replace(" ", "_")


def _mask_field_value(value: Any, placeholder: str) -> Any:
    if value is None:
        return None
    if isinstance(value, str):
        return placeholder if value.strip() else ""
    if isinstance(value, list):
        return [_mask_field_value(item, placeholder) for item in value]
    if isinstance(value, tuple):
        return tuple(_mask_field_value(item, placeholder) for item in value)
    return placeholder


def _compile_name_pattern(names: Iterable[str]) -> re.Pattern[str] | None:
    cleaned = sorted(
        {name.strip() for name in names if name and name.strip()},
        key=len,
        reverse=True,
    )
    if not cleaned:
        return None
    escaped = [re.escape(name) for name in cleaned]
    return re.compile(rf"(?<!\w)(?:{'|'.join(escaped)})(?!\w)", re.IGNORECASE)


def scrub_pii_text(text: str, known_names: Iterable[str] = ()) -> str:
    """Mask emails, street addresses, phone numbers, and known names in free text."""
    if not text:
        return text

    scrubbed = _EMAIL_RE.sub(REDACTED_EMAIL, text)
    scrubbed = _ADDRESS_RE.sub(REDACTED_ADDRESS, scrubbed)
    scrubbed = _PHONE_RE.sub(REDACTED_PHONE, scrubbed)

    name_pattern = _compile_name_pattern(known_names)
    if name_pattern is not None:
        scrubbed = name_pattern.sub(REDACTED_NAME, scrubbed)

    return scrubbed


def scrub_pii_payload(obj: Any, known_names: Iterable[str] = ()) -> Any:
    """Recursively mask PII in dicts, lists, tuples, Pydantic models, and strings."""
    if obj is None or isinstance(obj, (bool, int, float)):
        return obj
    if isinstance(obj, str):
        return scrub_pii_text(obj, known_names=known_names)
    if isinstance(obj, BaseModel):
        return scrub_pii_payload(obj.model_dump(mode="python"), known_names=known_names)
    if isinstance(obj, Mapping):
        result: dict[Any, Any] = {}
        for key, value in obj.items():
            normalized = _normalize_key(key)
            if normalized in _PHONE_FIELD_KEYS:
                result[key] = _mask_field_value(value, REDACTED_PHONE)
            elif normalized in _ADDRESS_FIELD_KEYS:
                result[key] = _mask_field_value(value, REDACTED_ADDRESS)
            elif normalized in _EMAIL_FIELD_KEYS:
                result[key] = _mask_field_value(value, REDACTED_EMAIL)
            elif normalized in _NAME_FIELD_KEYS:
                result[key] = _mask_field_value(value, REDACTED_NAME)
            else:
                result[key] = scrub_pii_payload(value, known_names=known_names)
        return result
    if isinstance(obj, list):
        return [scrub_pii_payload(item, known_names=known_names) for item in obj]
    if isinstance(obj, tuple):
        return tuple(scrub_pii_payload(item, known_names=known_names) for item in obj)
    if isinstance(obj, (set, frozenset)):
        return [scrub_pii_payload(item, known_names=known_names) for item in obj]
    return scrub_pii_text(str(obj), known_names=known_names)


def _extract_dlp_parent(template_name: str, project: str = "", location: str = "") -> str:
    match = _DLP_TEMPLATE_PARENT_RE.match(template_name.strip())
    if match:
        return match.group(1)
    clean_project = project.strip()
    if clean_project:
        clean_location = location.strip()
        if clean_location:
            return f"projects/{clean_project}/locations/{clean_location}"
        return f"projects/{clean_project}"
    raise ValueError(
        "cloud_dlp_deidentify_template must be a full resource name "
        "(projects/{project}/locations/{location}/deidentifyTemplates/{id}) "
        f"when project is unset; got {template_name!r}"
    )


class CloudDlpScrubber:
    """Optional Cloud DLP de-identification wrapper with deterministic local scrubbing."""

    def __init__(
        self,
        *,
        deidentify_template: str = "",
        project: str = "",
        location: str = "",
        client: Any = None,
    ) -> None:
        self._template = deidentify_template.strip()
        self._project = project.strip()
        self._location = location.strip()
        self._client = client

    @property
    def is_cloud_dlp_enabled(self) -> bool:
        """Return True when a Cloud DLP de-identification template is configured."""
        return bool(self._template)

    def _get_client(self) -> Any:
        if self._client is not None:
            return self._client
        try:
            from google.cloud import dlp_v2
        except ImportError as exc:
            raise RuntimeError(
                "google-cloud-dlp is required when CLOUD_DLP_DEIDENTIFY_TEMPLATE is configured."
            ) from exc
        self._client = dlp_v2.DlpServiceClient()
        return self._client

    def scrub_text(self, text: str, known_names: Iterable[str] = ()) -> str:
        """De-identify text via Cloud DLP when configured, then apply local scrubbing."""
        if not text:
            return text
        candidate = text
        if self._template:
            client = self._get_client()
            parent = _extract_dlp_parent(
                self._template,
                project=self._project,
                location=self._location,
            )
            response = client.deidentify_content(
                request={
                    "parent": parent,
                    "deidentify_template_name": self._template,
                    "item": {"value": text},
                }
            )
            item = getattr(response, "item", None)
            deidentified = getattr(item, "value", None)
            if isinstance(deidentified, str):
                candidate = deidentified
        return scrub_pii_text(candidate, known_names=known_names)

    def scrub_payload(self, obj: Any, known_names: Iterable[str] = ()) -> Any:
        """Recursively scrub a structured payload using field masking and DLP/local scrubbing."""
        if obj is None or isinstance(obj, (bool, int, float)):
            return obj
        if isinstance(obj, str):
            return self.scrub_text(obj, known_names=known_names)
        if isinstance(obj, BaseModel):
            return self.scrub_payload(obj.model_dump(mode="python"), known_names=known_names)
        if isinstance(obj, Mapping):
            result: dict[Any, Any] = {}
            for key, value in obj.items():
                normalized = _normalize_key(key)
                if normalized in _PHONE_FIELD_KEYS:
                    result[key] = _mask_field_value(value, REDACTED_PHONE)
                elif normalized in _ADDRESS_FIELD_KEYS:
                    result[key] = _mask_field_value(value, REDACTED_ADDRESS)
                elif normalized in _EMAIL_FIELD_KEYS:
                    result[key] = _mask_field_value(value, REDACTED_EMAIL)
                elif normalized in _NAME_FIELD_KEYS:
                    result[key] = _mask_field_value(value, REDACTED_NAME)
                else:
                    result[key] = self.scrub_payload(value, known_names=known_names)
            return result
        if isinstance(obj, list):
            return [self.scrub_payload(item, known_names=known_names) for item in obj]
        if isinstance(obj, tuple):
            return tuple(self.scrub_payload(item, known_names=known_names) for item in obj)
        if isinstance(obj, (set, frozenset)):
            return [self.scrub_payload(item, known_names=known_names) for item in obj]
        return self.scrub_text(str(obj), known_names=known_names)


def extract_known_names_from_state(state: Mapping[str, Any] | None) -> tuple[str, ...]:
    """Extract couple names from session state if a wedding profile has been saved."""
    if not state:
        return ()
    profile = state.get("user:wedding_profile")
    names: list[str] = []
    if isinstance(profile, Mapping):
        raw_names = profile.get("couple_names")
        if isinstance(raw_names, Sequence) and not isinstance(raw_names, (str, bytes)):
            names.extend(str(item).strip() for item in raw_names if str(item).strip())
    elif profile is not None and hasattr(profile, "couple_names"):
        raw_names = getattr(profile, "couple_names", ())
        if isinstance(raw_names, Sequence) and not isinstance(raw_names, (str, bytes)):
            names.extend(str(item).strip() for item in raw_names if str(item).strip())
    return tuple(dict.fromkeys(names))
