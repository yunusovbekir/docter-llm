"""Serialized review decisions and comment-driven agent revisions."""

import asyncio
import json
from collections.abc import Sequence

from backend.errors import DocterError
from backend.git.patches import InvalidPatchError
from backend.git.service import GitService
from backend.models.change import ChangeStatus
from backend.models.changes import ChangeHunkRead, ChangeRead, CommentCreate
from backend.persistence.changes import ChangeSnapshot, ChangeStore
from backend.persistence.sessions import RevisionFeedback, SessionNotFoundError
from backend.services.sessions import ChatRun, SessionService


class ChangeNotReviewableError(DocterError):
    """A decision would overwrite an applied, denied, or superseded proposal."""

    status_code = 409
    code = "change_not_reviewable"


class ReviewService:
    """Serialize review operations per session while Git owns application and commits."""

    def __init__(
        self,
        store: ChangeStore,
        git: GitService,
        chat: SessionService,
    ) -> None:
        """Bind app-wide persistence, Git operations, and the chat worker registry."""
        self._store = store
        self._git = git
        self._chat = chat
        self._locks: dict[int, asyncio.Lock] = {}

    async def delete_session(self, session_id: int) -> None:
        """Delete a session without racing an approval, denial, or revision."""
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            await self._chat.delete(session_id, self._git)

    async def approve(self, change_id: int, hunks: Sequence[int] | None = None) -> ChangeRead:
        """Apply selected reviewable hunks and return their persisted Git result."""
        session_id = await self._session_id(change_id)
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            async with self._store.open() as records:
                change = await records.get_change(change_id)
                selected = _select_hunks(change, await records.get_hunks(change_id), hunks)
            await self._git.apply_hunks(change, selected)
            async with self._store.open() as records:
                return await records.get_change_read(change_id)

    async def deny(self, change_id: int, hunks: Sequence[int] | None = None) -> ChangeRead:
        """Deny remaining or selected hunks without altering already-applied hunks."""
        session_id = await self._session_id(change_id)
        async with (
            self._locks.setdefault(session_id, asyncio.Lock()),
            self._store.open() as records,
        ):
            change = await records.get_change(change_id)
            rows = await records.get_hunks(change_id)
            selected = _select_hunks(change, rows, hunks)
            decisions = dict.fromkeys(selected, ChangeStatus.DENIED)
            status = (
                ChangeStatus.DENIED
                if all(
                    decisions.get(hunk.index, hunk.status) == ChangeStatus.DENIED for hunk in rows
                )
                else ChangeStatus.PARTIAL
            )
            await records.save_decisions(change_id, status, decisions)
            return await records.get_change_read(change_id)

    async def approve_all(self, session_id: int) -> list[ChangeRead]:
        """Apply remaining reviewable proposals in order, preserving prior decisions."""
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            async with self._store.open() as records:
                pending: list[tuple[ChangeSnapshot, list[int]]] = []
                for change in await records.list_changes(session_id):
                    if not _reviewable(change.status):
                        continue
                    hunks = await records.get_hunks(change.id)
                    remaining = [hunk.index for hunk in hunks if _reviewable(hunk.status)]
                    if remaining or not hunks:
                        pending.append((change, remaining))
            result = []
            for change, selected in pending:
                await self._git.apply_hunks(change, selected)
                async with self._store.open() as records:
                    result.append(await records.get_change_read(change.id))
            return result

    async def comment(self, change_id: int, data: CommentCreate) -> ChatRun:
        """Save feedback and supersede the proposal atomically with run reservation."""
        session_id = await self._session_id(change_id)
        async with self._locks.setdefault(session_id, asyncio.Lock()):
            async with self._store.open() as records:
                change = await records.get_change(change_id)
                if change.status != ChangeStatus.REVISED:
                    _ensure_reviewable(change)
                hunks = await records.get_hunks(change_id)
                if data.hunk_index is not None and not any(
                    hunk.index == data.hunk_index for hunk in hunks
                ):
                    raise InvalidPatchError("Select a valid zero-based hunk index.")
                message = (
                    "Revise this documentation proposal using the review comment below. "
                    "Use the original patch as revision context. "
                    "Call propose_patch again with the revised patch; do not write or apply "
                    "changes directly to the repository.\n\nReview context:\n"
                    + json.dumps(
                        {
                            "change_id": change_id,
                            "file_path": change.file_path,
                            "original_patch": change.patch,
                            "comment": data.text,
                            "hunk_index": data.hunk_index,
                        }
                    )
                )
            return await self._chat.start_revision(
                session_id,
                message,
                RevisionFeedback(change_id=change_id, hunk_index=data.hunk_index, text=data.text),
            )

    async def _session_id(self, change_id: int) -> int:
        async with self._store.open() as records:
            session_id = await records.session_id(change_id)
            if session_id is None:
                raise SessionNotFoundError("The change's session no longer exists.")
            return session_id


def _reviewable(status: ChangeStatus) -> bool:
    return status in {
        ChangeStatus.PENDING,
        ChangeStatus.APPROVED,
        ChangeStatus.PARTIAL,
        ChangeStatus.CONFLICT,
    }


def _ensure_reviewable(change: ChangeSnapshot) -> None:
    if not _reviewable(change.status):
        raise ChangeNotReviewableError(
            f"Change {change.id} is {change.status} and cannot be reviewed again."
        )


def _select_hunks(
    change: ChangeSnapshot, hunks: Sequence[ChangeHunkRead], indices: Sequence[int] | None
) -> list[int]:
    _ensure_reviewable(change)
    if indices is None:
        selected = [hunk.index for hunk in hunks if _reviewable(hunk.status)]
        if hunks and not selected:
            raise ChangeNotReviewableError("The change has no hunks left to review.")
        return selected
    if (
        len(set(indices)) != len(indices)
        or not set(indices).issubset(hunk.index for hunk in hunks)
        or (hunks and not indices)
    ):
        raise InvalidPatchError("Select distinct, valid zero-based hunk indices.")
    if any(hunk.index in indices and not _reviewable(hunk.status) for hunk in hunks):
        raise ChangeNotReviewableError("Selected hunks have already been applied or denied.")
    return list(indices)
