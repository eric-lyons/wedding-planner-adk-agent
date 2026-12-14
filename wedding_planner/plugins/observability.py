"""Structured JSON logging, OpenTelemetry configuration, and ADK observability plugin."""

from __future__ import annotations

import logging
import os
import sys
import time
from collections import defaultdict, deque
from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, TextIO

import structlog
from google.adk.agents import InvocationContext
from google.adk.plugins.base_plugin import BasePlugin
from google.adk.tools import ToolContext
from google.adk.tools.base_tool import BaseTool
from google.genai import types
from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    ConsoleSpanExporter,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.trace import Status, StatusCode

from wedding_planner.config import Settings
from wedding_planner.plugins.pii_scrubber import (
    CloudDlpScrubber,
    extract_known_names_from_state,
    scrub_pii_payload,
    scrub_pii_text,
)

LOGGER_NAME = "wedding_planner"
_VALID_LOG_LEVELS: dict[str, int] = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
    "CRITICAL": logging.CRITICAL,
}


@dataclass
class _ActiveToolTrace:
    started_at: float
    span: trace.Span | None


def configure_logging(level: str = "INFO", *, stream: TextIO | None = None) -> None:
    """Configure structlog JSON logging routed cleanly through standard logging."""
    normalized = level.strip().upper()
    if normalized not in _VALID_LOG_LEVELS:
        raise ValueError(
            f"Unsupported log level {level!r}; expected one of {sorted(_VALID_LOG_LEVELS)}"
        )
    numeric_level = _VALID_LOG_LEVELS[normalized]

    target_stream = stream if stream is not None else sys.stdout
    app_logger = logging.getLogger(LOGGER_NAME)
    app_logger.setLevel(numeric_level)
    for existing in list(app_logger.handlers):
        app_logger.removeHandler(existing)

    handler = logging.StreamHandler(target_stream)
    handler.setLevel(numeric_level)
    handler.setFormatter(logging.Formatter("%(message)s"))
    app_logger.addHandler(handler)
    app_logger.propagate = True

    structlog.configure(
        processors=[
            structlog.contextvars.merge_contextvars,
            structlog.stdlib.add_log_level,
            structlog.stdlib.add_logger_name,
            structlog.processors.TimeStamper(fmt="iso", utc=True),
            structlog.processors.StackInfoRenderer(),
            structlog.processors.format_exc_info,
            structlog.processors.JSONRenderer(),
        ],
        wrapper_class=structlog.make_filtering_bound_logger(numeric_level),
        logger_factory=structlog.stdlib.LoggerFactory(),
        cache_logger_on_first_use=False,
    )


def get_logger(name: str = LOGGER_NAME) -> Any:
    """Return a structured logger bound under the wedding_planner namespace."""
    logger_name = name if name == LOGGER_NAME or name.startswith(f"{LOGGER_NAME}.") else (
        f"{LOGGER_NAME}.{name}"
    )
    return structlog.get_logger(logger_name)


def configure_telemetry(
    settings: Settings,
    *,
    exporter: SpanExporter | None = None,
) -> TracerProvider:
    """Configure OpenTelemetry tracing and enforce zero message content capture in spans."""
    os.environ["ADK_CAPTURE_MESSAGE_CONTENT_IN_SPANS"] = "false"

    resource = Resource.create({"service.name": "wedding-planner-adk-agent"})
    provider = TracerProvider(resource=resource)

    if exporter is not None:
        provider.add_span_processor(SimpleSpanProcessor(exporter))
    elif settings.otel_exporter_mode == "console":
        provider.add_span_processor(SimpleSpanProcessor(ConsoleSpanExporter()))
    elif settings.otel_exporter_mode == "otlp":
        try:
            from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
        except ImportError as exc:
            raise RuntimeError(
                "OTLP HTTP exporter is required when OTEL_EXPORTER_MODE='otlp'."
            ) from exc
        provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    elif settings.otel_exporter_mode == "gcp":
        try:
            from opentelemetry.exporter.cloud_trace import CloudTraceSpanExporter
        except ImportError as exc:
            raise RuntimeError(
                "opentelemetry-exporter-gcp-trace is required when OTEL_EXPORTER_MODE='gcp'."
            ) from exc
        project_id = settings.google_cloud_project or None
        provider.add_span_processor(
            BatchSpanProcessor(CloudTraceSpanExporter(project_id=project_id))
        )

    current_provider = trace.get_tracer_provider()
    if isinstance(current_provider, trace.ProxyTracerProvider):
        trace.set_tracer_provider(provider)

    return provider


def _span_trace_id(span: trace.Span | None) -> str | None:
    target = span if span is not None else trace.get_current_span()
    if target is None:
        return None
    span_ctx = target.get_span_context()
    if not span_ctx or not span_ctx.is_valid:
        return None
    return format(span_ctx.trace_id, "032x")


def _safe_session_id(ctx: Any) -> str:
    session = getattr(ctx, "session", None)
    session_id = getattr(session, "id", None)
    return str(session_id) if session_id else ""


def _safe_agent_name(ctx: Any) -> str:
    agent_name = getattr(ctx, "agent_name", None)
    if agent_name:
        return str(agent_name)
    agent = getattr(ctx, "agent", None)
    name = getattr(agent, "name", None)
    return str(name) if name else ""


class WeddingObservabilityPlugin(BasePlugin):
    """ADK plugin emitting PII-scrubbed structured JSON logs and OTel correlation spans."""

    def __init__(
        self,
        *,
        name: str = "wedding_observability_plugin",
        known_names: Iterable[str] = (),
        scrubber: CloudDlpScrubber | None = None,
        logger: Any = None,
        tracer_provider: TracerProvider | None = None,
        tracer: trace.Tracer | None = None,
    ) -> None:
        super().__init__(name=name)
        self._known_names: tuple[str, ...] = tuple(
            item.strip() for item in known_names if item and item.strip()
        )
        self._scrubber = scrubber
        self._logger = logger if logger is not None else get_logger("observability")
        if tracer is not None:
            self._tracer = tracer
        elif tracer_provider is not None:
            self._tracer = tracer_provider.get_tracer("wedding_planner.observability")
        else:
            self._tracer = trace.get_tracer("wedding_planner.observability")

        self._run_starts: dict[str, float] = {}
        self._run_spans: dict[str, trace.Span] = {}
        self._tool_traces_by_call_id: dict[tuple[str, str], _ActiveToolTrace] = {}
        self._tool_traces_fallback: dict[tuple[str, str], deque[_ActiveToolTrace]] = defaultdict(
            deque
        )

    def _effective_known_names(self, ctx: Any) -> tuple[str, ...]:
        session = getattr(ctx, "session", None)
        state = getattr(ctx, "state", None) or getattr(session, "state", None)
        dynamic_names = extract_known_names_from_state(state)
        if not dynamic_names:
            return self._known_names
        if not self._known_names:
            return dynamic_names
        return tuple(dict.fromkeys([*self._known_names, *dynamic_names]))

    def _scrub_payload(self, value: Any, known_names: tuple[str, ...]) -> Any:
        if self._scrubber is not None:
            return self._scrubber.scrub_payload(value, known_names=known_names)
        return scrub_pii_payload(value, known_names=known_names)

    def _scrub_text(self, value: str, known_names: tuple[str, ...]) -> str:
        if self._scrubber is not None:
            return self._scrubber.scrub_text(value, known_names=known_names)
        return scrub_pii_text(value, known_names=known_names)

    def _start_child_span(
        self,
        span_name: str,
        *,
        invocation_id: str,
        attributes: dict[str, str],
    ) -> trace.Span:
        current_span = trace.get_current_span()
        parent_context: Any = None
        if current_span is not None and current_span.get_span_context().is_valid:
            parent_context = trace.set_span_in_context(current_span)
        elif invocation_id in self._run_spans:
            parent_context = trace.set_span_in_context(self._run_spans[invocation_id])
        return self._tracer.start_span(
            span_name,
            context=parent_context,
            attributes=attributes,
        )

    def _pop_tool_trace(
        self,
        invocation_id: str,
        function_call_id: str | None,
        tool_name: str,
    ) -> _ActiveToolTrace | None:
        if function_call_id:
            found = self._tool_traces_by_call_id.pop((invocation_id, function_call_id), None)
            if found is not None:
                return found
        queue = self._tool_traces_fallback.get((invocation_id, tool_name))
        if queue:
            entry = queue.popleft()
            if not queue:
                self._tool_traces_fallback.pop((invocation_id, tool_name), None)
            return entry
        return None

    async def before_run_callback(
        self,
        *,
        invocation_context: InvocationContext,
    ) -> types.Content | None:
        """Record run start time, open run span, and emit agent_run_start log."""
        invocation_id = invocation_context.invocation_id
        session_id = _safe_session_id(invocation_context)
        agent_name = _safe_agent_name(invocation_context)

        self._run_starts[invocation_id] = time.perf_counter()
        span = self._start_child_span(
            f"agent.run.{agent_name or 'root'}",
            invocation_id=invocation_id,
            attributes={
                "invocation.id": invocation_id,
                "session.id": session_id,
                "agent.name": agent_name,
            },
        )
        self._run_spans[invocation_id] = span

        self._logger.info(
            "agent_run_start",
            trace_id=_span_trace_id(span),
            session_id=session_id,
            invocation_id=invocation_id,
            agent_name=agent_name,
        )
        return None

    async def after_run_callback(
        self,
        *,
        invocation_context: InvocationContext,
    ) -> None:
        """Close run span and emit agent_run_end log with latency."""
        invocation_id = invocation_context.invocation_id
        session_id = _safe_session_id(invocation_context)
        agent_name = _safe_agent_name(invocation_context)

        started_at = self._run_starts.pop(invocation_id, None)
        latency_ms = (
            round((time.perf_counter() - started_at) * 1000.0, 3)
            if started_at is not None
            else 0.0
        )
        span = self._run_spans.pop(invocation_id, None)
        trace_id = _span_trace_id(span)
        if span is not None:
            span.set_attribute("agent.latency_ms", latency_ms)
            span.end()

        self._logger.info(
            "agent_run_end",
            trace_id=trace_id,
            session_id=session_id,
            invocation_id=invocation_id,
            agent_name=agent_name,
            latency_ms=latency_ms,
        )

    async def on_run_error_callback(
        self,
        *,
        invocation_context: InvocationContext,
        error: Exception,
    ) -> None:
        """Close run span with error status and emit scrubbed agent_run_error log."""
        invocation_id = invocation_context.invocation_id
        session_id = _safe_session_id(invocation_context)
        agent_name = _safe_agent_name(invocation_context)
        known_names = self._effective_known_names(invocation_context)

        started_at = self._run_starts.pop(invocation_id, None)
        latency_ms = (
            round((time.perf_counter() - started_at) * 1000.0, 3)
            if started_at is not None
            else 0.0
        )
        span = self._run_spans.pop(invocation_id, None)
        trace_id = _span_trace_id(span)
        if span is not None:
            span.set_attribute("error.type", type(error).__name__)
            span.set_status(Status(StatusCode.ERROR))
            span.end()

        self._logger.error(
            "agent_run_error",
            trace_id=trace_id,
            session_id=session_id,
            invocation_id=invocation_id,
            agent_name=agent_name,
            latency_ms=latency_ms,
            error_type=type(error).__name__,
            error_message=self._scrub_text(str(error), known_names),
        )

    async def before_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
    ) -> dict[str, Any] | None:
        """Record start timestamp, open tool span, and emit scrubbed tool_intent log."""
        invocation_id = getattr(tool_context, "invocation_id", "") or ""
        session_id = _safe_session_id(tool_context)
        agent_name = _safe_agent_name(tool_context)
        tool_name = getattr(tool, "name", None) or type(tool).__name__
        function_call_id = getattr(tool_context, "function_call_id", None)
        known_names = self._effective_known_names(tool_context)

        span = self._start_child_span(
            f"tool.{tool_name}",
            invocation_id=invocation_id,
            attributes={
                "tool.name": tool_name,
                "agent.name": agent_name,
                "session.id": session_id,
                "invocation.id": invocation_id,
            },
        )
        entry = _ActiveToolTrace(started_at=time.perf_counter(), span=span)
        if function_call_id:
            self._tool_traces_by_call_id[(invocation_id, str(function_call_id))] = entry
        else:
            self._tool_traces_fallback[(invocation_id, tool_name)].append(entry)

        scrubbed_args = self._scrub_payload(tool_args, known_names)
        self._logger.info(
            "tool_intent",
            trace_id=_span_trace_id(span),
            session_id=session_id,
            invocation_id=invocation_id,
            agent_name=agent_name,
            tool_name=tool_name,
            function_call_id=function_call_id,
            intended_action=f"invoke:{tool_name}",
            tool_args=scrubbed_args,
        )
        return None

    async def after_tool_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        result: dict[str, Any],
    ) -> dict[str, Any] | None:
        """Compute tool latency, close span, and emit paired tool_outcome log."""
        del tool_args
        invocation_id = getattr(tool_context, "invocation_id", "") or ""
        session_id = _safe_session_id(tool_context)
        agent_name = _safe_agent_name(tool_context)
        tool_name = getattr(tool, "name", None) or type(tool).__name__
        function_call_id = getattr(tool_context, "function_call_id", None)
        known_names = self._effective_known_names(tool_context)

        entry = self._pop_tool_trace(
            invocation_id,
            str(function_call_id) if function_call_id else None,
            tool_name,
        )
        latency_ms = (
            round((time.perf_counter() - entry.started_at) * 1000.0, 3)
            if entry is not None
            else 0.0
        )
        span = entry.span if entry is not None else None
        trace_id = _span_trace_id(span)
        if span is not None:
            span.set_attribute("tool.status", "ok")
            span.set_attribute("tool.latency_ms", latency_ms)
            span.end()

        scrubbed_result = self._scrub_payload(result, known_names)
        self._logger.info(
            "tool_outcome",
            status="ok",
            trace_id=trace_id,
            session_id=session_id,
            invocation_id=invocation_id,
            agent_name=agent_name,
            tool_name=tool_name,
            function_call_id=function_call_id,
            latency_ms=latency_ms,
            result_summary=scrubbed_result,
        )
        return None

    async def on_tool_error_callback(
        self,
        *,
        tool: BaseTool,
        tool_args: dict[str, Any],
        tool_context: ToolContext,
        error: Exception,
    ) -> dict[str, Any] | None:
        """Compute tool latency, mark span error, and emit paired tool_outcome error log."""
        del tool_args
        invocation_id = getattr(tool_context, "invocation_id", "") or ""
        session_id = _safe_session_id(tool_context)
        agent_name = _safe_agent_name(tool_context)
        tool_name = getattr(tool, "name", None) or type(tool).__name__
        function_call_id = getattr(tool_context, "function_call_id", None)
        known_names = self._effective_known_names(tool_context)

        entry = self._pop_tool_trace(
            invocation_id,
            str(function_call_id) if function_call_id else None,
            tool_name,
        )
        latency_ms = (
            round((time.perf_counter() - entry.started_at) * 1000.0, 3)
            if entry is not None
            else 0.0
        )
        span = entry.span if entry is not None else None
        trace_id = _span_trace_id(span)
        if span is not None:
            span.set_attribute("tool.status", "error")
            span.set_attribute("tool.latency_ms", latency_ms)
            span.set_attribute("error.type", type(error).__name__)
            span.set_status(Status(StatusCode.ERROR))
            span.end()

        self._logger.error(
            "tool_outcome",
            status="error",
            trace_id=trace_id,
            session_id=session_id,
            invocation_id=invocation_id,
            agent_name=agent_name,
            tool_name=tool_name,
            function_call_id=function_call_id,
            latency_ms=latency_ms,
            error_type=type(error).__name__,
            error_message=self._scrub_text(str(error), known_names),
        )
        return None

    async def close(self) -> None:
        """Clean up any unclosed spans on plugin shutdown."""
        for span in self._run_spans.values():
            span.end()
        self._run_spans.clear()
        self._run_starts.clear()
        for entry in self._tool_traces_by_call_id.values():
            if entry.span is not None:
                entry.span.end()
        self._tool_traces_by_call_id.clear()
        for queue in self._tool_traces_fallback.values():
            for entry in queue:
                if entry.span is not None:
                    entry.span.end()
        self._tool_traces_fallback.clear()
