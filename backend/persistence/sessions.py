"""Persistence contract for sessions, messages, and atomic run transitions."""

from collections.abc import Sequence
from dataclasses import dataclass
from typing import NotRequired, Protocol, TypedDict

from pydantic import BaseModel, JsonValue

from backend.agent.modes import Mode
from backend.errors import DocterError
from backend.models.changes import ChangeSetRead
from backend.models.chat import (
    MessageRead,
    SessionCreate,
    SessionDetail,
    SessionRead,
    SessionSummary,
)
from backend.models.project import Project


class SessionNotFoundError(DocterError):
    """No session has the requested id."""

    status_code = 404
    code = "session_not_found"


class ProjectNotIndexedError(DocterError):
    """A session cannot be created until the project's index is ready."""

    status_code = 409
    code = "project_not_indexed"


class SessionRunningError(DocterError):
    """The session already has an active agent run."""

    status_code = 409
    code = "session_running"


class MessageWrite(BaseModel):
    """A completed agent message, before persistence assigns its identity."""

    role: str
    content: str | None = None
    tool_calls: list[dict[str, JsonValue]] | None = None
    tool_call_id: str | None = None


@dataclass(frozen=True)
class RevisionFeedback:
    change_id: int
    hunk_index: int | None
    text: str


@dataclass(frozen=True)
class SessionWorktree:
    project_id: int
    mode: str
    branch_name: str | None


class ReplayMessage(TypedDict):
    role: str
    content: str | None
    tool_calls: NotRequired[list[dict[str, JsonValue]]]
    tool_call_id: NotRequired[str | None]


@dataclass(frozen=True)
class RunReservation:
    project: Project
    mode: Mode
    mode_params: dict[str, JsonValue]
    history: list[ReplayMessage]
    change_set_id: int


class SessionStore(Protocol):
    """Session and message operations; each write owns its transaction."""

    async def recover(self) -> None:
        """Return sessions left running by a previous process to idle."""
        ...

    async def create(self, data: SessionCreate) -> SessionRead: ...

    async def get(self, session_id: int) -> SessionDetail: ...

    async def list_all(self, project_id: int | None = None) -> list[SessionSummary]: ...

    async def require(self, session_id: int) -> None:
        """Raise SessionNotFoundError if the session does not exist."""
        ...

    async def delete(self, session_id: int) -> None:
        """Delete the session and its messages and proposals atomically."""
        ...

    async def reserve_run(
        self, session_id: int, run_id: str, message: str, feedback: RevisionFeedback | None
    ) -> RunReservation:
        """Save the user message, change set, and optional revision with the running flag."""
        ...

    async def get_changes(self, session_id: int) -> list[ChangeSetRead]: ...

    async def save_message(self, session_id: int, message: MessageWrite) -> None:
        """Append a completed message and touch the session in the same transaction."""
        ...

    async def finish(self, session_id: int) -> None: ...


def replay_history(messages: Sequence[MessageRead]) -> list[ReplayMessage]:
    """Replay only correlated tool calls if a previous run stopped mid-batch."""
    history: list[ReplayMessage] = []
    for index, message in enumerate(messages):
        if message.role == "tool":
            continue
        item: ReplayMessage = {"role": message.role, "content": message.content}
        if not message.tool_calls:
            history.append(item)
            continue
        replies: list[MessageRead] = []
        for following in messages[index + 1 :]:
            if following.role != "tool":
                break
            replies.append(following)
        ids = {reply.tool_call_id for reply in replies}
        calls = [call for call in message.tool_calls if call["id"] in ids]
        if calls:
            item["tool_calls"] = calls
            history.append(item)
            history.extend(
                {"role": "tool", "content": reply.content, "tool_call_id": reply.tool_call_id}
                for reply in replies
            )
        elif message.content:
            history.append(item)
    return history
