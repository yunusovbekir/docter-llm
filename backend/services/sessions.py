"""Session persistence and app-scoped, cancellable streaming chat runs."""

import asyncio
import logging
from collections.abc import Mapping
from contextlib import aclosing
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import anyio
from anyio.streams.memory import MemoryObjectReceiveStream, MemoryObjectSendStream
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel.ext.asyncio.session import AsyncSession

from backend.agent import Orchestrator, events
from backend.config import Settings
from backend.errors import DocterError
from backend.mcp_client import MCPManager
from backend.models.changes import ChangeSetRead
from backend.models.chat import (
    SessionCreate,
    SessionDetail,
    SessionRead,
    SessionSummary,
)
from backend.persistence.changes import ChangeStore
from backend.persistence.sessions import (
    MessageWrite,
    RevisionFeedback,
    RunReservation,
    SessionStore,
)
from backend.persistence.sql import SqlSettingsStore
from backend.services.changes import DbChangeSink
from backend.services.secrets import ApiKeyStore
from backend.services.settings import SettingsService

if TYPE_CHECKING:
    from backend.git.service import GitService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ChatRun:
    """A single run's identity, bounded event receiver, and owned worker."""

    session_id: int
    id: str
    events: MemoryObjectReceiveStream[events.AgentEvent]
    task: asyncio.Task[None]
    cancel_scope: anyio.CancelScope


class SessionService:
    """Own session operations and one active worker per session for a single app."""

    def __init__(
        self,
        store: SessionStore,
        sessions: async_sessionmaker[AsyncSession],
        mcp: MCPManager,
        *,
        changes: ChangeStore,
    ) -> None:
        """Inject session and proposal stores, SQL for settings, and the MCP client."""
        self._store = store
        self._sessions = sessions
        self._mcp = mcp
        self._changes = changes
        self._runs: dict[int, ChatRun] = {}
        self._lock = asyncio.Lock()

    async def recover(self) -> None:
        """Clear run flags left by a previous process before accepting requests."""
        await self._store.recover()

    async def create(self, data: SessionCreate) -> SessionRead:
        """Create an idle session only for a successfully indexed project."""
        data.mode.validate_params(data.mode_params)
        return await self._store.create(data)

    async def get(self, session_id: int) -> SessionDetail:
        """Return persisted session state and completed messages in order."""
        return await self._store.get(session_id)

    async def list_all(self, project_id: int | None = None) -> list[SessionSummary]:
        """List sessions oldest first, counting proposals, not hunks."""
        return await self._store.list_all(project_id)

    async def delete(self, session_id: int, git: "GitService") -> None:
        """Stop the worker, remove its clean worktree, and delete persisted history.

        The caller holds the session's review lock to exclude concurrent decisions.
        Git failures leave history intact and never force removal of user edits.
        """
        async with self._lock:
            await self._store.require(session_id)
            run = self._runs.get(session_id)
            if run is not None:
                await self.stop(run)
            await git.remove_worktree(session_id)
            await self._store.delete(session_id)
            logger.info("Removed session %s; Git branch retained", session_id)

    async def start_chat(self, session_id: int, message: str) -> ChatRun:
        """Reserve the session and persist the user before sending SSE headers."""
        return await self._start_run(session_id, message)

    async def start_revision(
        self, session_id: int, message: str, feedback: RevisionFeedback
    ) -> ChatRun:
        """Atomically save feedback, supersede its proposal, and start a chat worker."""
        return await self._start_run(session_id, message, feedback)

    async def _start_run(
        self, session_id: int, message: str, feedback: RevisionFeedback | None = None
    ) -> ChatRun:
        async with self._lock:
            run_id = uuid4().hex
            reservation = await self._store.reserve_run(session_id, run_id, message, feedback)
            send, receive = anyio.create_memory_object_stream[events.AgentEvent](
                Settings.CHAT_EVENT_BUFFER_SIZE
            )
            cancel_scope = anyio.CancelScope()
            task = asyncio.create_task(
                self._run(
                    session_id,
                    reservation,
                    message,
                    send,
                    cancel_scope,
                    feedback.change_id if feedback is not None else None,
                ),
                name=f"docter-chat-{session_id}",
            )
            run = ChatRun(session_id, run_id, receive, task, cancel_scope)
            self._runs[session_id] = run
            task.add_done_callback(lambda finished: self._task_done(run, finished))
            return run

    async def get_changes(self, session_id: int) -> list[ChangeSetRead]:
        """Return persisted run-scoped proposals and their diff-viewer contents."""
        async with self._changes.open() as records:
            return await records.list_change_sets(session_id)

    async def cancel(self, session_id: int) -> None:
        """Cancel and await the session's current run; idle sessions are unchanged."""
        async with self._lock:
            await self._store.require(session_id)
            run = self._runs.get(session_id)
        if run is not None:
            await self.stop(run)

    async def stop(self, run: ChatRun) -> None:
        """Stop this exact worker, never a later run on the same session."""
        if not run.task.done():
            run.cancel_scope.cancel()
        await asyncio.gather(run.task, return_exceptions=True)

    async def close(self) -> None:
        """Cancel and await workers before closing MCP and the database."""
        async with self._lock:
            runs = list(self._runs.values())
        await asyncio.gather(*(self.stop(run) for run in runs))

    async def _run(
        self,
        session_id: int,
        reservation: RunReservation,
        message: str,
        send: MemoryObjectSendStream[events.AgentEvent],
        cancel_scope: anyio.CancelScope,
        parent_change_id: int | None,
    ) -> None:
        async def on_message(completed: Mapping[str, Any]) -> None:
            with anyio.CancelScope(shield=True):
                await self._save_message(session_id, completed)

        with cancel_scope:
            async with send:
                try:
                    async with self._sessions() as db:
                        store = SqlSettingsStore(db)
                        settings = await store.load()
                        gateway = await SettingsService(store, ApiKeyStore()).gateway(
                            settings=settings
                        )
                    orchestrator = Orchestrator(
                        gateway,
                        self._mcp,
                        DbChangeSink(
                            self._changes,
                            reservation.change_set_id,
                            parent_change_id=parent_change_id,
                        ),
                        max_agent_steps=settings.max_agent_steps,
                        on_message=on_message,
                    )
                    async with aclosing(
                        orchestrator.run(
                            reservation.history,
                            message,
                            reservation.mode,
                            reservation.mode_params,
                            reservation.project,
                        )
                    ) as stream:
                        async for event in stream:
                            await send.send(event)
                except DocterError as exc:
                    await send.send(events.Error(code=exc.code, message=exc.message))
                    await send.send(events.Done(reason="error", steps=0))
                except Exception as exc:
                    logger.error("Chat failed for session %s (%s)", session_id, type(exc).__name__)
                    await send.send(
                        events.Error(code="internal_error", message="Internal server error")
                    )
                    await send.send(events.Done(reason="error", steps=0))
                finally:
                    with anyio.CancelScope(shield=True):
                        await self._finish(session_id)

    async def _save_message(self, session_id: int, completed: Mapping[str, Any]) -> None:
        await self._store.save_message(session_id, MessageWrite.model_validate(completed))

    async def _finish(self, session_id: int) -> None:
        await self._store.finish(session_id)

    def _task_done(self, run: ChatRun, task: asyncio.Task[None]) -> None:
        if self._runs.get(run.session_id) is run:
            del self._runs[run.session_id]
        if not task.cancelled() and (exc := task.exception()) is not None:
            logger.error(
                "Could not finish chat for session %s (%s)", run.session_id, type(exc).__name__
            )
