"""Runtime configuration and Vertex AI regional model verification."""

from __future__ import annotations

import os
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from dotenv import load_dotenv
from google import genai
from google.genai import errors as genai_errors
from pydantic import BaseModel, ConfigDict, field_validator

DEFAULT_PLANNER_MODEL = "gemini-3.1-pro-preview"
DEFAULT_WORKER_MODEL = "gemini-3.5-flash"
DEFAULT_SESSION_DB_URL = "sqlite+aiosqlite:///./.adk/wedding_sessions.db"
DEFAULT_MEMORY_DB_PATH = "./.adk/wedding_memory.db"
_VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})


def _parse_bool_env(raw: str | None, *, default: bool, name: str) -> bool:
    if raw is None or not raw.strip():
        return default
    normalized = raw.strip().lower()
    if normalized in {"true", "1", "yes"}:
        return True
    if normalized in {"false", "0", "no"}:
        return False
    raise ValueError(f"Invalid boolean value for {name}: {raw!r}")


class Settings(BaseModel):
    """Typed application settings loaded from environment variables."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    google_genai_use_vertexai: bool = False
    google_api_key: str = ""
    google_cloud_project: str = ""
    google_cloud_location: str = "us-central1"
    agent_engine_id: str = ""

    planner_model: str = DEFAULT_PLANNER_MODEL
    worker_model: str = DEFAULT_WORKER_MODEL

    sheets_backend: Literal["mock", "gsheets"] = "mock"
    sheets_mock_dir: str = ".mock_sheets"
    sheets_credentials_secret_name: str = ""

    session_backend: Literal["sqlite", "vertex", "memory"] = "sqlite"
    session_db_url: str = DEFAULT_SESSION_DB_URL
    memory_backend: Literal["sqlite", "vertex", "memory"] = "sqlite"
    memory_db_path: str = DEFAULT_MEMORY_DB_PATH

    model_armor_prompt_template: str = ""
    model_armor_response_template: str = ""
    model_armor_tool_output_template: str = ""
    cloud_dlp_deidentify_template: str = ""

    adk_capture_message_content_in_spans: str = "false"
    otel_exporter_mode: Literal["none", "console", "otlp", "gcp"] = "none"
    log_level: str = "INFO"

    @field_validator("planner_model", "worker_model", "google_cloud_location")
    @classmethod
    def _require_non_empty(cls, value: str, info: object) -> str:
        stripped = value.strip()
        if not stripped:
            field_name = getattr(info, "field_name", "field")
            raise ValueError(f"{field_name} must not be empty")
        return stripped

    @field_validator("log_level")
    @classmethod
    def _validate_log_level(cls, value: str) -> str:
        normalized = value.strip().upper()
        if normalized not in _VALID_LOG_LEVELS:
            raise ValueError(f"Unsupported LOG_LEVEL {value!r}; expected one of {sorted(_VALID_LOG_LEVELS)}")
        return normalized

    @field_validator("adk_capture_message_content_in_spans")
    @classmethod
    def _validate_span_capture(cls, value: str) -> str:
        normalized = value.strip().lower()
        if normalized not in {"true", "false"}:
            raise ValueError(
                "ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS must be 'true' or 'false', "
                f"got {value!r}"
            )
        return normalized


def load_settings(
    dotenv_path: str | Path | None = None,
    *,
    apply_env_defaults: bool = True,
) -> Settings:
    """Load Settings from environment variables (and optional .env file)."""
    if dotenv_path is not None:
        load_dotenv(dotenv_path=dotenv_path, override=False)
    else:
        load_dotenv(override=False)

    if apply_env_defaults:
        os.environ.setdefault("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", "false")

    use_vertexai = _parse_bool_env(
        os.environ.get("GOOGLE_GENAI_USE_VERTEXAI"),
        default=_parse_bool_env(
            os.environ.get("GOOGLE_GENAI_USE_ENTERPRISE"),
            default=False,
            name="GOOGLE_GENAI_USE_ENTERPRISE",
        ),
        name="GOOGLE_GENAI_USE_VERTEXAI",
    )
    if apply_env_defaults and "GOOGLE_GENAI_USE_VERTEXAI" in os.environ:
        # ADK 2.16+ reads GOOGLE_GENAI_USE_ENTERPRISE first and warns if only
        # GOOGLE_GENAI_USE_VERTEXAI is set.
        os.environ.setdefault(
            "GOOGLE_GENAI_USE_ENTERPRISE",
            "true" if use_vertexai else "false",
        )

    span_capture = os.environ.get("ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS", "false").strip() or "false"

    return Settings(
        google_genai_use_vertexai=use_vertexai,
        google_api_key=os.environ.get("GOOGLE_API_KEY", "").strip(),
        google_cloud_project=os.environ.get("GOOGLE_CLOUD_PROJECT", "").strip(),
        google_cloud_location=os.environ.get("GOOGLE_CLOUD_LOCATION", "us-central1").strip()
        or "us-central1",
        agent_engine_id=os.environ.get("AGENT_ENGINE_ID", "").strip(),
        planner_model=os.environ.get("PLANNER_MODEL", DEFAULT_PLANNER_MODEL).strip()
        or DEFAULT_PLANNER_MODEL,
        worker_model=os.environ.get("WORKER_MODEL", DEFAULT_WORKER_MODEL).strip()
        or DEFAULT_WORKER_MODEL,
        sheets_backend=os.environ.get("SHEETS_BACKEND", "mock").strip().lower() or "mock",  # type: ignore[arg-type]
        sheets_mock_dir=os.environ.get("SHEETS_MOCK_DIR", ".mock_sheets").strip()
        or ".mock_sheets",
        sheets_credentials_secret_name=os.environ.get("SHEETS_CREDENTIALS_SECRET_NAME", "").strip(),
        session_backend=os.environ.get("SESSION_BACKEND", "sqlite").strip().lower() or "sqlite",  # type: ignore[arg-type]
        session_db_url=os.environ.get("SESSION_DB_URL", DEFAULT_SESSION_DB_URL).strip()
        or DEFAULT_SESSION_DB_URL,
        memory_backend=os.environ.get("MEMORY_BACKEND", "sqlite").strip().lower() or "sqlite",  # type: ignore[arg-type]
        memory_db_path=os.environ.get("MEMORY_DB_PATH", DEFAULT_MEMORY_DB_PATH).strip()
        or DEFAULT_MEMORY_DB_PATH,
        model_armor_prompt_template=os.environ.get("MODEL_ARMOR_PROMPT_TEMPLATE", "").strip(),
        model_armor_response_template=os.environ.get("MODEL_ARMOR_RESPONSE_TEMPLATE", "").strip(),
        model_armor_tool_output_template=os.environ.get(
            "MODEL_ARMOR_TOOL_OUTPUT_TEMPLATE", ""
        ).strip(),
        cloud_dlp_deidentify_template=os.environ.get("CLOUD_DLP_DEIDENTIFY_TEMPLATE", "").strip(),
        adk_capture_message_content_in_spans=span_capture,
        otel_exporter_mode=os.environ.get("OTEL_EXPORTER_MODE", "none").strip().lower() or "none",  # type: ignore[arg-type]
        log_level=os.environ.get("LOG_LEVEL", "INFO").strip() or "INFO",
    )


def verify_regional_models(
    project: str,
    location: str,
    models: Sequence[str] | None = None,
    *,
    client: genai.Client | None = None,
) -> dict[str, bool]:
    """Check whether required Gemini models are reachable in the given Vertex AI region."""
    clean_project = project.strip()
    clean_location = location.strip()
    if not clean_project:
        raise ValueError("project must not be empty")
    if not clean_location:
        raise ValueError("location must not be empty")

    targets = tuple(models) if models is not None else (DEFAULT_PLANNER_MODEL, DEFAULT_WORKER_MODEL)
    if not targets:
        raise ValueError("models must contain at least one model name")

    genai_client = client or genai.Client(
        vertexai=True,
        project=clean_project,
        location=clean_location,
    )

    availability: dict[str, bool] = {}
    for model_name in targets:
        clean_model = model_name.strip()
        if not clean_model:
            raise ValueError("model name in models must not be empty")
        try:
            genai_client.models.get(model=clean_model)
            availability[clean_model] = True
        except genai_errors.APIError as exc:
            if exc.code == 404:
                availability[clean_model] = False
            else:
                raise
    return availability
