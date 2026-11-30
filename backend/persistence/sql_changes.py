"""SQLModel adapter for proposals, review comments, and hunk decisions."""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, delete, select
from sqlmodel.ext.asyncio.session import AsyncSession

from backend.git.patches import ValidatedPatch
from backend.models import Change, ChangeHunk, ChangeSet, Comment, Project
from backend.models.change import ChangeStatus
from backend.models.changes import ChangeHunkRead, ChangeRead, ChangeSetRead, CommentRead
from backend.persistence.changes import ChangeNotFoundError, ChangeSetNotFoundError, ChangeSnapshot
from backend.persistence.sessions import RevisionFeedback, SessionWorktree
from backend.persistence.sql import SqlSessionRecords
from docter_contract import ProposePatchOutput


class SqlChangeStore:
    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    @asynccontextmanager
    async def open(self) -> AsyncIterator["SqlChangeRecords"]:
        async with self._sessions() as db:
            yield SqlChangeRecords(db)


class SqlChangeRecords:
    """Use one SQL session, including when a session write owns the commit."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db
        self._sessions = SqlSessionRecords(db)

    async def proposal_path(self, change_set_id: int) -> str | None:
        change_set = await self._db.get(ChangeSet, change_set_id)
        if change_set is None:
            raise ChangeSetNotFoundError
        project_id = await self._sessions.project_id(change_set.session_id)
        return await self.project_path(project_id) if project_id is not None else None

    async def add_proposal(
        self,
        change_set_id: int,
        proposal: ProposePatchOutput,
        validated: ValidatedPatch,
        parent_change_id: int | None,
    ) -> int:
        row = Change(
            change_set_id=change_set_id,
            file_path=validated.file_path,
            patch=proposal.patch,
            rationale=proposal.rationale,
            original_content=validated.original_content,
            proposed_content=validated.proposed_content,
            parent_change_id=parent_change_id,
        )
        self._db.add(row)
        await self._db.flush()
        change_id = row.id
        assert change_id is not None
        self._db.add_all(
            ChangeHunk(change_id=change_id, index=index, header=header)
            for index, header in enumerate(validated.headers)
        )
        await self._db.commit()
        return change_id

    async def session_id(self, change_id: int) -> int | None:
        change = await _get_change(self._db, change_id)
        change_set = await self._db.get(ChangeSet, change.change_set_id)
        return change_set.session_id if change_set is not None else None

    async def get_change(self, change_id: int) -> ChangeSnapshot:
        return _snapshot(await _get_change(self._db, change_id))

    async def get_hunks(self, change_id: int) -> list[ChangeHunkRead]:
        return [ChangeHunkRead.model_validate(row) for row in await _get_hunks(self._db, change_id)]

    async def get_change_read(self, change_id: int) -> ChangeRead:
        change = await _get_change(self._db, change_id)
        hunks = await _get_hunks(self._db, change_id)
        comments = (
            await self._db.exec(
                select(Comment)
                .where(Comment.change_id == change_id)
                .order_by(col(Comment.created_at), col(Comment.id))
            )
        ).all()
        return ChangeRead.model_validate(
            {**change.model_dump(), "hunks": hunks, "comments": comments}
        )

    async def list_changes(self, session_id: int) -> list[ChangeSnapshot]:
        await self._sessions.require(session_id)
        return [_snapshot(row) for row in await _ordered_changes(self._db, session_id)]

    async def save_decisions(
        self, change_id: int, status: ChangeStatus, hunks: Mapping[int, ChangeStatus]
    ) -> None:
        change = await _get_change(self._db, change_id)
        for row in await _get_hunks(self._db, change_id):
            if row.index in hunks:
                row.status = hunks[row.index]
        change.status = status
        await self._db.commit()

    async def worktree(self, session_id: int) -> SessionWorktree:
        return await self._sessions.worktree(session_id)

    async def project_path(self, project_id: int) -> str | None:
        project = await self._db.get(Project, project_id)
        return project.path if project is not None else None

    async def save_branch(self, session_id: int, branch: str) -> None:
        await self._sessions.save_branch(session_id, branch)

    async def list_change_sets(self, session_id: int) -> list[ChangeSetRead]:
        await self._sessions.require(session_id)
        return await _list_change_sets(self._db, session_id)

    async def stage_run(
        self, session_id: int, run_id: str, feedback: RevisionFeedback | None
    ) -> ChangeSet:
        """Stage a revision and change set for the session's run reservation commit."""
        if feedback is not None:
            parent = await _get_change(self._db, feedback.change_id)
            parent.status = ChangeStatus.REVISED
            self._db.add(
                Comment(
                    change_id=feedback.change_id,
                    hunk_index=feedback.hunk_index,
                    text=feedback.text,
                )
            )
        change_set = ChangeSet(session_id=session_id, run_id=run_id)
        self._db.add(change_set)
        return change_set

    async def delete_for_session(self, session_id: int) -> None:
        """Delete review records as part of the caller's session deletion."""
        change_sets = select(ChangeSet.id).where(ChangeSet.session_id == session_id)
        changes = select(Change.id).where(col(Change.change_set_id).in_(change_sets))
        await self._db.exec(delete(Comment).where(col(Comment.change_id).in_(changes)))
        await self._db.exec(delete(ChangeHunk).where(col(ChangeHunk.change_id).in_(changes)))
        await self._db.exec(delete(Change).where(col(Change.id).in_(changes)))
        await self._db.exec(delete(ChangeSet).where(col(ChangeSet.session_id) == session_id))


def _snapshot(row: Change) -> ChangeSnapshot:
    assert row.id is not None
    return ChangeSnapshot(row.id, row.file_path, row.patch, row.rationale, row.status)


async def _get_change(db: AsyncSession, change_id: int) -> Change:
    """Load a persisted proposal or raise a standard not-found error."""
    change = await db.get(Change, change_id)
    if change is None:
        raise ChangeNotFoundError(f"Change {change_id} not found")
    return change


async def _get_hunks(db: AsyncSession, change_id: int) -> list[ChangeHunk]:
    """Load a proposal's hunks in zero-based index order."""
    return list(
        (
            await db.exec(
                select(ChangeHunk)
                .where(ChangeHunk.change_id == change_id)
                .order_by(col(ChangeHunk.index))
            )
        ).all()
    )


async def _ordered_changes(db: AsyncSession, session_id: int) -> list[Change]:
    result = await db.exec(
        select(Change)
        .join(ChangeSet, col(Change.change_set_id) == col(ChangeSet.id))
        .where(ChangeSet.session_id == session_id)
        .order_by(col(Change.created_at), col(Change.id))
    )
    return list(result.all())


async def _list_change_sets(db: AsyncSession, session_id: int) -> list[ChangeSetRead]:
    sets = (
        await db.exec(
            select(ChangeSet)
            .where(ChangeSet.session_id == session_id)
            .order_by(col(ChangeSet.created_at), col(ChangeSet.id))
        )
    ).all()
    comments = (
        await db.exec(
            select(Comment)
            .join(Change, col(Comment.change_id) == col(Change.id))
            .join(ChangeSet, col(Change.change_set_id) == col(ChangeSet.id))
            .where(ChangeSet.session_id == session_id)
            .order_by(col(Comment.created_at), col(Comment.id))
        )
    ).all()
    comments_by_change: dict[int, list[CommentRead]] = {}
    for comment in comments:
        comments_by_change.setdefault(comment.change_id, []).append(
            CommentRead.model_validate(comment)
        )
    changes = await _ordered_changes(db, session_id)
    hunks = (
        await db.exec(
            select(ChangeHunk)
            .join(Change, col(ChangeHunk.change_id) == col(Change.id))
            .join(ChangeSet, col(Change.change_set_id) == col(ChangeSet.id))
            .where(ChangeSet.session_id == session_id)
            .order_by(col(ChangeHunk.index))
        )
    ).all()
    by_change: dict[int, list[ChangeHunkRead]] = {}
    for hunk in hunks:
        by_change.setdefault(hunk.change_id, []).append(ChangeHunkRead.model_validate(hunk))
    by_set: dict[int, list[ChangeRead]] = {}
    for change in changes:
        assert change.id is not None
        by_set.setdefault(change.change_set_id, []).append(
            ChangeRead.model_validate(
                {
                    **change.model_dump(),
                    "hunks": by_change.get(change.id, []),
                    "comments": comments_by_change.get(change.id, []),
                }
            )
        )
    result: list[ChangeSetRead] = []
    for change_set in sets:
        assert change_set.id is not None
        result.append(
            ChangeSetRead.model_validate(
                {**change_set.model_dump(), "changes": by_set.get(change_set.id, [])}
            )
        )
    return result
