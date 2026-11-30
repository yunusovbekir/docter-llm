"""Persistence boundary for proposals, hunk decisions, and review reads."""

from collections.abc import Mapping, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol

from backend.errors import DocterError
from backend.git.patches import ValidatedPatch
from backend.models.change import ChangeStatus
from backend.models.changes import ChangeHunkRead, ChangeRead, ChangeSetRead
from backend.persistence.sessions import SessionWorktree
from docter_contract import ProposePatchOutput


class ChangeNotFoundError(DocterError):
    """The requested persisted proposal no longer exists."""

    status_code = 404
    code = "change_not_found"


class ChangeSetNotFoundError(Exception):
    """The agent run's proposal container no longer exists."""


@dataclass(frozen=True)
class ChangeSnapshot:
    id: int
    file_path: str
    patch: str
    rationale: str
    status: ChangeStatus


class ChangeRecords(Protocol):
    """Domain operations on one persistence scope; writes commit explicitly."""

    async def proposal_path(self, change_set_id: int) -> str | None:
        """Resolve the project's path, raising if the change set itself is missing."""
        ...

    async def add_proposal(
        self,
        change_set_id: int,
        proposal: ProposePatchOutput,
        validated: ValidatedPatch,
        parent_change_id: int | None,
    ) -> int:
        """Commit a proposal and all its hunks together."""
        ...

    async def session_id(self, change_id: int) -> int | None:
        """Return None if the change set is missing, but raise if the change is missing."""
        ...

    async def get_change(self, change_id: int) -> ChangeSnapshot: ...

    async def get_hunks(self, change_id: int) -> Sequence[ChangeHunkRead]: ...

    async def get_change_read(self, change_id: int) -> ChangeRead: ...

    async def list_changes(self, session_id: int) -> Sequence[ChangeSnapshot]:
        """Require the session and return proposals in creation order."""
        ...

    async def save_decisions(
        self, change_id: int, status: ChangeStatus, hunks: Mapping[int, ChangeStatus]
    ) -> None:
        """Commit the proposal status and the selected hunk decisions together."""
        ...

    async def worktree(self, session_id: int) -> SessionWorktree: ...

    async def project_path(self, project_id: int) -> str | None: ...

    async def save_branch(self, session_id: int, branch: str) -> None:
        """Commit the worktree branch independently of the application result."""
        ...

    async def list_change_sets(self, session_id: int) -> list[ChangeSetRead]:
        """Require the session and return the ordered diff-viewer data."""
        ...


class ChangeStore(Protocol):
    def open(self) -> AbstractAsyncContextManager[ChangeRecords]: ...
