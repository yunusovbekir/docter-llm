"""Verify session-store transactions against the production SQL adapter."""

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncEngine
from sqlmodel import select
from sqlmodel.ext.asyncio.session import AsyncSession

from backend.db import create_sessionmaker
from backend.models import Change, ChangeSet, Comment, Session
from backend.models.change import ChangeStatus
from backend.models.session import RunStatus
from backend.persistence.sessions import RevisionFeedback, SessionStore
from backend.persistence.sql_sessions import SqlSessionStore


async def test_failed_revision_reservation_rolls_back_every_write(
    db_session: AsyncSession, chat_session: Session
) -> None:
    assert chat_session.id is not None
    session_id = chat_session.id
    change_set = ChangeSet(session_id=session_id, run_id="existing-run")
    db_session.add(change_set)
    await db_session.flush()
    assert change_set.id is not None
    change = Change(
        change_set_id=change_set.id,
        file_path="README.md",
        patch="patch",
        rationale="rationale",
        original_content="before",
        proposed_content="after",
    )
    db_session.add(change)
    await db_session.commit()
    assert change.id is not None
    change_id = change.id
    engine = db_session.bind
    assert isinstance(engine, AsyncEngine)
    sessions = create_sessionmaker(engine)
    store: SessionStore = SqlSessionStore(sessions)

    feedback = RevisionFeedback(change_id=change_id, hunk_index=None, text="Try again")
    with pytest.raises(IntegrityError):
        await store.reserve_run(session_id, "existing-run", "Revise", feedback)

    saved = await store.get(session_id)
    assert saved.run_status == RunStatus.IDLE
    assert saved.messages == []
    async with sessions() as verify:
        original = await verify.get(Change, change_id)
        assert original is not None
        assert original.status == ChangeStatus.PENDING
        assert (await verify.exec(select(Comment))).all() == []
        assert [row.run_id for row in (await verify.exec(select(ChangeSet))).all()] == [
            "existing-run"
        ]
