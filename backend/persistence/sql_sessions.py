"""SQLModel adapter for session and message persistence."""

from sqlalchemy import func
from sqlalchemy.ext.asyncio import async_sessionmaker
from sqlmodel import col, delete, select, update
from sqlmodel.ext.asyncio.session import AsyncSession

from backend.agent.modes import Mode
from backend.models import Change, ChangeHunk, ChangeSet, Comment, Message, Project, Session
from backend.models.change import ChangeStatus
from backend.models.changes import ChangeSetRead
from backend.models.chat import (
    ChangeCounts,
    MessageRead,
    SessionCreate,
    SessionDetail,
    SessionRead,
    SessionSummary,
)
from backend.models.project import IndexStatus
from backend.models.session import RunStatus
from backend.models.types import utcnow
from backend.persistence.sessions import (
    MessageWrite,
    ProjectNotIndexedError,
    RevisionFeedback,
    RunReservation,
    SessionRunningError,
    replay_history,
)
from backend.persistence.sql import SqlSessionRecords
from backend.services.changes import get_change, list_change_sets
from backend.services.projects import ProjectNotFoundError


class SqlSessionStore:
    """Use the app SQL database for sessions and their related records."""

    def __init__(self, sessions: async_sessionmaker[AsyncSession]) -> None:
        self._sessions = sessions

    async def recover(self) -> None:
        async with self._sessions() as db:
            await db.exec(
                update(Session)
                .where(col(Session.run_status) == RunStatus.RUNNING)
                .values(run_status=RunStatus.IDLE)
            )
            await db.commit()

    async def create(self, data: SessionCreate) -> SessionRead:
        async with self._sessions() as db:
            project = await _get_project(db, data.project_id)
            if project.index_status != IndexStatus.DONE:
                raise ProjectNotIndexedError(
                    f"Project {data.project_id} must finish indexing before creating a session"
                )
            row = Session(
                project_id=data.project_id, mode=data.mode.value, mode_params=data.mode_params
            )
            db.add(row)
            await db.commit()
            await db.refresh(row)
            return SessionRead.model_validate(row)

    async def get(self, session_id: int) -> SessionDetail:
        async with self._sessions() as db:
            row = await SqlSessionRecords(db).require_row(session_id)
            messages = await _messages(db, session_id)
            return SessionDetail(**SessionRead.model_validate(row).model_dump(), messages=messages)

    async def list_all(self, project_id: int | None = None) -> list[SessionSummary]:
        async with self._sessions() as db:
            sessions = select(Session).order_by(col(Session.created_at), col(Session.id))
            totals_query = (
                select(ChangeSet.session_id, Change.status, func.count(col(Change.id)))
                .join(Change, col(Change.change_set_id) == col(ChangeSet.id))
                .join(Session, col(Session.id) == col(ChangeSet.session_id))
                .group_by(col(ChangeSet.session_id), col(Change.status))
            )
            if project_id is not None:
                await _get_project(db, project_id)
                sessions = sessions.where(Session.project_id == project_id)
                totals_query = totals_query.where(Session.project_id == project_id)
            rows = (await db.exec(sessions)).all()
            counts: dict[int, ChangeCounts] = {}
            for session_id, status, count in await db.exec(totals_query):
                summary = counts.setdefault(session_id, ChangeCounts())
                if status == ChangeStatus.PENDING:
                    summary.pending = count
                elif status == ChangeStatus.APPLIED:
                    summary.applied = count
                elif status == ChangeStatus.DENIED:
                    summary.denied = count
            result = []
            for row in rows:
                session = SessionRead.model_validate(row)
                result.append(
                    SessionSummary(
                        **session.model_dump(), change_counts=counts.get(session.id, ChangeCounts())
                    )
                )
            return result

    async def require(self, session_id: int) -> None:
        async with self._sessions() as db:
            await SqlSessionRecords(db).require(session_id)

    async def delete(self, session_id: int) -> None:
        async with self._sessions() as db:
            change_sets = select(ChangeSet.id).where(ChangeSet.session_id == session_id)
            changes = select(Change.id).where(col(Change.change_set_id).in_(change_sets))
            await db.exec(delete(Comment).where(col(Comment.change_id).in_(changes)))
            await db.exec(delete(ChangeHunk).where(col(ChangeHunk.change_id).in_(changes)))
            await db.exec(delete(Change).where(col(Change.id).in_(changes)))
            await db.exec(delete(ChangeSet).where(col(ChangeSet.session_id) == session_id))
            await db.exec(delete(Message).where(col(Message.session_id) == session_id))
            await db.exec(delete(Session).where(col(Session.id) == session_id))
            await db.commit()

    async def reserve_run(
        self, session_id: int, run_id: str, message: str, feedback: RevisionFeedback | None
    ) -> RunReservation:
        async with self._sessions() as db:
            row = await SqlSessionRecords(db).require_row(session_id)
            if row.run_status == RunStatus.RUNNING:
                raise SessionRunningError(f"Session {session_id} already has an active run")
            project = await _get_project(db, row.project_id)
            mode = Mode(row.mode)
            mode.validate_params(row.mode_params)
            history = replay_history(await _messages(db, session_id))
            if feedback is not None:
                parent = await get_change(db, feedback.change_id)
                parent.status = ChangeStatus.REVISED
                db.add(
                    Comment(
                        change_id=feedback.change_id,
                        hunk_index=feedback.hunk_index,
                        text=feedback.text,
                    )
                )
            change_set = ChangeSet(session_id=session_id, run_id=run_id)
            db.add(change_set)
            row.run_status = RunStatus.RUNNING
            db.add(Message(session_id=session_id, role="user", content=message))
            await db.commit()
            assert change_set.id is not None
            return RunReservation(project, mode, row.mode_params, history, change_set.id)

    async def get_changes(self, session_id: int) -> list[ChangeSetRead]:
        async with self._sessions() as db:
            await SqlSessionRecords(db).require(session_id)
            return await list_change_sets(db, session_id)

    async def save_message(self, session_id: int, message: MessageWrite) -> None:
        async with self._sessions() as db:
            db.add(Message.model_validate({"session_id": session_id, **message.model_dump()}))
            session = await SqlSessionRecords(db).require_row(session_id)
            session.updated_at = utcnow()
            await db.commit()

    async def finish(self, session_id: int) -> None:
        async with self._sessions() as db:
            session = await SqlSessionRecords(db).require_row(session_id)
            session.run_status = RunStatus.IDLE
            await db.commit()


async def _get_project(db: AsyncSession, project_id: int) -> Project:
    project = await db.get(Project, project_id)
    if project is None:
        raise ProjectNotFoundError(f"Project {project_id} not found")
    return project


async def _messages(db: AsyncSession, session_id: int) -> list[MessageRead]:
    result = await db.exec(
        select(Message)
        .where(Message.session_id == session_id)
        .order_by(col(Message.created_at), col(Message.id))
    )
    return [MessageRead.model_validate(row) for row in result.all()]
