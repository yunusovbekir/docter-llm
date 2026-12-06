"""Apply approved documentation hunks only in session-owned Git worktrees."""

import asyncio
import logging
import os
import subprocess
from collections.abc import Coroutine, Sequence
from dataclasses import replace
from pathlib import Path
from typing import Protocol
from uuid import uuid4

from backend.config import Settings
from backend.git.patches import InvalidPatchError, filter_patch
from backend.git.repository import GitOperationError
from backend.models.change import ChangeStatus
from backend.persistence.changes import ChangeNotFoundError as ChangeNotFoundError
from backend.persistence.changes import ChangeRecords, ChangeSnapshot, ChangeStore
from backend.persistence.sessions import SessionWorktree

logger = logging.getLogger(__name__)


class _ChangeRef(Protocol):
    """Minimal change shape needed here: an optional persisted id."""

    @property
    def id(self) -> int | None: ...


class GitService:
    """Own process-local session locks and isolated approval operations."""

    def __init__(self, store: ChangeStore, worktrees_dir: Path) -> None:
        """Bind database persistence and the configured session worktree directory."""
        self._store = store
        self._worktrees_dir = worktrees_dir
        self._locks: dict[int, asyncio.Lock] = {}

    async def apply_hunks(self, change: _ChangeRef, hunk_indices: Sequence[int]) -> ChangeSnapshot:
        """Apply and commit selected hunks, returning the persisted review state.

        A failed three-way application records conflict without leaving a dirty
        worktree. Cancellation waits for Git and persistence before releasing the lock.
        """
        change_id = change.id
        if change_id is None:
            raise ChangeNotFoundError("Only persisted changes can be approved.")
        return await _finish_on_cancel(self._apply(change_id, tuple(hunk_indices)))

    async def remove_worktree(self, session_id: int) -> None:
        """Remove a clean session worktree while retaining its branch and branch name."""
        await _finish_on_cancel(self._remove(session_id))

    async def _apply(self, change_id: int, indices: Sequence[int]) -> ChangeSnapshot:
        """Under the session lock, apply the hunks at `indices` and save the resulting statuses."""
        async with self._store.open() as records:
            session_id = await records.session_id(change_id)
            if session_id is None:
                raise GitOperationError("The change's session no longer exists.")

        async with (
            self._locks.setdefault(session_id, asyncio.Lock()),
            self._store.open() as records,
        ):
            change = await records.get_change(change_id)
            session, root = await self._context(records, session_id)
            hunks = await records.get_hunks(change_id)
            if change.status == ChangeStatus.APPLIED or any(
                hunk.index in indices and hunk.status == ChangeStatus.APPLIED for hunk in hunks
            ):
                raise InvalidPatchError("The selected change or hunks have already been applied.")
            patch = await asyncio.to_thread(
                filter_patch, root, change.file_path, change.patch, indices
            )
            worktree = self._worktrees_dir / str(session_id)
            # Integer session ids are already short and uniquely identify the branch.
            branch = session.branch_name or f"docsmith/{session_id}"
            branch = await asyncio.to_thread(
                _ensure_worktree, root, worktree, branch, session.branch_name is None
            )
            if session.branch_name is None:
                await records.save_branch(session_id, branch)
            applied = await asyncio.to_thread(
                _apply_and_commit, worktree, patch, change.file_path, session.mode, change.rationale
            )
            decision = ChangeStatus.APPLIED if applied else ChangeStatus.CONFLICT
            decisions = {hunk.index: decision for hunk in hunks if hunk.index in indices}
            status = (
                ChangeStatus.APPLIED
                if applied
                and all(
                    decisions.get(hunk.index, hunk.status) == ChangeStatus.APPLIED for hunk in hunks
                )
                else ChangeStatus.PARTIAL
                if applied
                else ChangeStatus.CONFLICT
            )
            await records.save_decisions(change_id, status, decisions)
            return replace(change, status=status)

    async def _remove(self, session_id: int) -> None:
        """Under the session lock, remove the session's worktree if a branch was created."""
        async with (
            self._locks.setdefault(session_id, asyncio.Lock()),
            self._store.open() as records,
        ):
            session, root = await self._context(records, session_id)
            if session.branch_name is not None:
                await asyncio.to_thread(
                    _remove_worktree,
                    root,
                    self._worktrees_dir / str(session_id),
                    session.branch_name,
                )

    @staticmethod
    async def _context(records: ChangeRecords, session_id: int) -> tuple[SessionWorktree, Path]:
        """Load the session's worktree info and its project's root path."""
        session = await records.worktree(session_id)
        path = await records.project_path(session.project_id)
        if path is None:
            raise GitOperationError("The session's project no longer exists.")
        return session, Path(path)


async def _finish_on_cancel[T](operation: Coroutine[None, None, T]) -> T:
    """Run `operation` to completion even if cancelled, then re-raise the cancellation."""
    task = asyncio.create_task(operation)
    cancelled = False
    while True:
        try:
            result = await asyncio.shield(task)
            break
        except asyncio.CancelledError:
            if task.cancelled():
                raise
            cancelled = True
    if cancelled:
        raise asyncio.CancelledError
    return result


def _git(
    root: Path, *args: str, patch: str | None = None, check: bool = True
) -> subprocess.CompletedProcess[bytes]:
    """Run a sandboxed git command in `root` (hooks, signing and GIT_* env disabled).

    `patch` is piped to stdin; with `check=False` a non-zero exit is returned, not raised.
    """
    try:
        result = subprocess.run(
            [
                "git",
                "-c",
                f"core.hooksPath={os.devnull}",
                "-c",
                "core.fsmonitor=false",
                "-c",
                "commit.gpgsign=false",
                "-c",
                "user.name=DocSmith",
                "-c",
                "user.email=docsmith@local",
                *args,
            ],
            cwd=root,
            input=patch.encode("utf-8") if patch is not None else None,
            capture_output=True,
            timeout=Settings.DEFAULT_REQUEST_TIMEOUT_S,
            check=False,
            env={key: value for key, value in os.environ.items() if not key.startswith("GIT_")},
        )
    except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
        raise GitOperationError(f"Git {args[0]} could not complete: {exc}") from exc
    if check and result.returncode:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise GitOperationError(f"Git {args[0]} failed: {detail}")
    return result


def _ensure_worktree(root: Path, worktree: Path, branch: str, create_branch: bool) -> str:
    """Create the session worktree if missing and validate it, returning the actual branch name.

    With `create_branch`, a new branch is made (suffixed if the name is already taken).
    """
    if worktree.is_symlink():
        raise GitOperationError("A session worktree must not be a symlink.")
    root, worktree = root.resolve(), worktree.resolve()
    if worktree.is_relative_to(root):
        raise GitOperationError("Session worktrees must be outside the project's working tree.")
    if create_branch or not worktree.exists():
        try:
            worktree.parent.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise GitOperationError(f"Cannot create the session worktree directory: {exc}") from exc
        if create_branch:
            # Deleted sessions retain branches, and SQLite can reuse their ids.
            if _git(root, "branch", "--list", branch).stdout:
                branch = f"{branch}-{uuid4().hex}"
            _git(root, "worktree", "add", "-b", branch, str(worktree), "HEAD")
        else:
            _git(root, "worktree", "add", str(worktree), branch)
    _check_worktree(root, worktree, branch)
    return branch


def _check_worktree(root: Path, worktree: Path, branch: str) -> None:
    """Raise unless `worktree` is a separate checkout of the same repo on `branch`."""
    if worktree.is_symlink() or worktree.resolve().is_relative_to(root.resolve()):
        raise GitOperationError("A session worktree must be separate from the user's working tree.")
    actual_root = Path(_git(worktree, "rev-parse", "--show-toplevel").stdout.decode().strip())
    common = _git(worktree, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout
    expected = _git(root, "rev-parse", "--path-format=absolute", "--git-common-dir").stdout
    actual_branch = _git(worktree, "symbolic-ref", "--short", "HEAD").stdout.decode().strip()
    if actual_root.resolve() != worktree.resolve() or common != expected or actual_branch != branch:
        raise GitOperationError("The session worktree does not match its project and branch.")


def _apply_and_commit(
    worktree: Path, patch: str, file_path: str, mode: str, rationale: str
) -> bool:
    """Apply `patch` (falling back to 3-way) and commit it; return False on conflict.

    On conflict or commit failure the file is restored so the worktree stays clean.
    `mode` and `rationale` form the commit message.
    """
    if _git(worktree, "status", "--porcelain", "--untracked-files=all").stdout:
        raise GitOperationError("The session worktree has uncommitted changes; resolve them first.")
    # Recheck paths in the isolated checkout, which may have changed since proposal time.
    filter_patch(worktree, file_path, patch)
    result = _git(
        worktree, "apply", "--index", "--whitespace=nowarn", "-", patch=patch, check=False
    )
    if result.returncode:
        result = _git(
            worktree,
            "apply",
            "--3way",
            "--index",
            "--whitespace=nowarn",
            "-",
            patch=patch,
            check=False,
        )
    if result.returncode:
        if _git(worktree, "status", "--porcelain", "--untracked-files=all").stdout:
            _git(worktree, "restore", "--source=HEAD", "--staged", "--worktree", "--", file_path)
        logger.warning("Approved patch conflicts in session worktree %s", worktree.name)
        return False
    short_rationale = " ".join(rationale.split())
    if len(short_rationale) > Settings.GIT_RATIONALE_LENGTH:
        short_rationale = short_rationale[: Settings.GIT_RATIONALE_LENGTH - 3].rstrip() + "..."
    try:
        _git(
            worktree,
            "commit",
            "--author=DocSmith <docsmith@local>",
            "-m",
            f"docs({mode}): {file_path} - {short_rationale}",
        )
    except GitOperationError:
        _git(worktree, "restore", "--source=HEAD", "--staged", "--worktree", "--", file_path)
        raise
    return True


def _remove_worktree(root: Path, worktree: Path, branch: str) -> None:
    """Validate and remove the worktree directory if it exists; the branch is kept."""
    if not worktree.exists():
        return
    _check_worktree(root, worktree, branch)
    _git(root, "worktree", "remove", str(worktree))
