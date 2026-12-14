"""Session and memory service factories plus PII-scrubbed async memory ingestion."""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Any

from google.adk.agents.callback_context import CallbackContext
from google.adk.events import Event
from google.adk.memory import (
    BaseMemoryService,
    InMemoryMemoryService,
    SqliteMemoryService,
    VertexAiMemoryBankService,
)
from google.adk.sessions import (
    BaseSessionService,
    DatabaseSessionService,
    InMemorySessionService,
    VertexAiSessionService,
)
from google.genai import types
from sqlalchemy.engine import make_url

from wedding_planner.config import Settings
from wedding_planner.plugins.observability import get_logger
from wedding_planner.plugins.pii_scrubber import (
    extract_known_names_from_state,
    scrub_pii_payload,
    scrub_pii_text,
)

_BACKGROUND_MEMORY_TASKS: set[asyncio.Task[None]] = set()


def _ensure_sqlite_parent_dir(db_url: str) -> None:
    parsed = make_url(db_url)
    if parsed.database and parsed.database != ":memory:":
        Path(parsed.database).parent.mkdir(parents=True, exist_ok=True)


def create_session_service(settings: Settings) -> BaseSessionService:
    """Create the configured ADK session service backend."""
    backend = settings.session_backend
    if backend == "vertex":
        if not settings.google_cloud_project:
            raise ValueError(
                "google_cloud_project is required when session_backend='vertex'."
            )
        return VertexAiSessionService(
            project=settings.google_cloud_project,
            location=settings.google_cloud_location,
            agent_engine_id=settings.agent_engine_id or None,
        )
    if backend == "sqlite":
        _ensure_sqlite_parent_dir(settings.session_db_url)
        return DatabaseSessionService(db_url=settings.session_db_url)
    if backend == "memory":
        return InMemorySessionService()
    raise ValueError(f"Unsupported session_backend: {backend!r}")


def create_memory_service(settings: Settings) -> BaseMemoryService:
    """Create the configured ADK long-term memory service backend."""
    backend = settings.memory_backend
    if backend == "vertex":
        if not settings.google_cloud_project:
            raise ValueError(
                "google_cloud_project is required when memory_backend='vertex'."
            )
        if not settings.agent_engine_id:
            raise ValueError(
                "agent_engine_id is required when memory_backend='vertex'."
            )
        return VertexAiMemoryBankService(
            project=settings.google_cloud_project,
            location=settings.google_cloud_location,
            agent_engine_id=settings.agent_engine_id,
        )
    if backend == "sqlite":
        raw_path = settings.memory_db_path.strip()
        if not raw_path:
            raise ValueError("memory_db_path must not be empty when memory_backend='sqlite'.")
        if raw_path != ":memory:" and not raw_path.startswith("file::memory:"):
            Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
        return SqliteMemoryService(db_path=raw_path)
    if backend == "memory":
        return InMemoryMemoryService()
    raise ValueError(f"Unsupported memory_backend: {backend!r}")


def scrub_events_for_memory(
    events: Sequence[Event],
    known_names: Iterable[str] = (),
) -> list[Event]:
    """Deep-copy ADK events and scrub PII from text, function calls, and responses."""
    names = tuple(name.strip() for name in known_names if name and name.strip())
    scrubbed_events: list[Event] = []

    for event in events:
        copied = event.model_copy(deep=True)
        if copied.content and copied.content.parts:
            for part in copied.content.parts:
                if part.text is not None:
                    part.text = scrub_pii_text(part.text, known_names=names)
                if part.function_call is not None and part.function_call.args is not None:
                    scrubbed_args = scrub_pii_payload(
                        part.function_call.args,
                        known_names=names,
                    )
                    if isinstance(scrubbed_args, dict):
                        part.function_call.args = scrubbed_args
                if part.function_response is not None and part.function_response.response is not None:
                    scrubbed_resp = scrub_pii_payload(
                        part.function_response.response,
                        known_names=names,
                    )
                    if isinstance(scrubbed_resp, dict):
                        part.function_response.response = scrubbed_resp
        if copied.error_message is not None:
            copied.error_message = scrub_pii_text(copied.error_message, known_names=names)
        scrubbed_events.append(copied)

    return scrubbed_events


async def _ingest_scrubbed_events(
    *,
    memory_service: Any,
    session: Any,
    events: list[Event],
    known_names: tuple[str, ...],
) -> None:
    logger = get_logger("memory")
    try:
        scrubbed = scrub_events_for_memory(events, known_names=known_names)
        if hasattr(memory_service, "add_events_to_memory"):
            await memory_service.add_events_to_memory(
                app_name=session.app_name,
                user_id=session.user_id,
                events=scrubbed,
                session_id=session.id,
            )
        elif hasattr(memory_service, "add_session_to_memory"):
            scrubbed_session = session.model_copy(update={"events": scrubbed})
            await memory_service.add_session_to_memory(scrubbed_session)
        else:
            raise TypeError(
                "memory_service must provide add_events_to_memory or add_session_to_memory"
            )
        logger.info(
            "memory_ingestion_complete",
            session_id=session.id,
            event_count=len(scrubbed),
        )
    except Exception as exc:
        logger.error(
            "memory_ingestion_failed",
            session_id=getattr(session, "id", ""),
            error_type=type(exc).__name__,
            error_message=scrub_pii_text(str(exc), known_names=known_names),
        )
        raise


async def schedule_scrubbed_memory_ingestion(
    callback_context: CallbackContext,
) -> types.Content | None:
    """ADK after_agent_callback scheduling non-blocking PII-scrubbed memory ingestion."""
    inv_ctx = (
        callback_context.get_invocation_context()
        if hasattr(callback_context, "get_invocation_context")
        else None
    )
    memory_service = (
        getattr(inv_ctx, "memory_service", None)
        if inv_ctx is not None
        else getattr(callback_context, "memory_service", None)
    )
    if memory_service is None:
        return None

    session = callback_context.session
    session_events = list(getattr(session, "events", ()) or ())
    invocation_id = getattr(callback_context, "invocation_id", "") or ""
    matching_events = [
        event
        for event in session_events
        if event.content and event.content.parts and event.invocation_id == invocation_id
    ]
    events_to_ingest = matching_events or [
        event for event in session_events if event.content and event.content.parts
    ]
    if not events_to_ingest:
        return None

    state = getattr(callback_context, "state", None) or getattr(session, "state", None)
    known_names = extract_known_names_from_state(state)

    task = asyncio.create_task(
        _ingest_scrubbed_events(
            memory_service=memory_service,
            session=session,
            events=[event.model_copy(deep=True) for event in events_to_ingest],
            known_names=known_names,
        )
    )
    _BACKGROUND_MEMORY_TASKS.add(task)
    task.add_done_callback(_BACKGROUND_MEMORY_TASKS.discard)
    return None


async def flush_background_memory_tasks() -> None:
    """Await all pending background memory ingestion tasks."""
    while _BACKGROUND_MEMORY_TASKS:
        pending = list(_BACKGROUND_MEMORY_TASKS)
        await asyncio.gather(*pending)
