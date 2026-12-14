"""Structured error and success payloads returned across ADK tool boundaries."""

from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator


def _require_non_empty(value: str, field_name: str) -> str:
    stripped = value.strip()
    if not stripped:
        raise ValueError(f"{field_name} must not be empty or whitespace")
    return stripped


class ToolErrorPayload(BaseModel):
    """Structured hard-failure payload returned by tools on invalid inputs or IO failures."""

    model_config = ConfigDict(extra="forbid")

    ok: Literal[False] = False
    error_code: str
    message: str
    recovery_hint: str = "Check inputs and retry."
    retryable: bool = False
    details: dict[str, Any] = Field(default_factory=dict)

    @field_validator("error_code", "message", "recovery_hint")
    @classmethod
    def _validate_non_empty(cls, value: str, info: Any) -> str:
        return _require_non_empty(value, info.field_name or "field")


class ToolSuccessPayload(BaseModel):
    """Structured success payload returned by tools."""

    model_config = ConfigDict(extra="forbid")

    ok: Literal[True] = True
    message: str = ""
    data: dict[str, Any] = Field(default_factory=dict)
