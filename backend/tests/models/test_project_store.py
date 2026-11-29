from unittest.mock import AsyncMock, Mock

import pytest
from sqlmodel.ext.asyncio.session import AsyncSession

from backend.persistence.projects import ProjectAlreadyExistsError
from backend.persistence.sql import SqlProjectStore


async def test_project_store_rolls_back_duplicate_insert(
    db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SqlProjectStore(db_session)
    project = await store.create(name="example", path="/example", current_branch=None)

    # Simulate another writer inserting the path after the pre-check.
    with monkeypatch.context() as patch:
        no_match = Mock()
        no_match.first.return_value = None
        patch.setattr(db_session, "exec", AsyncMock(return_value=no_match))
        with pytest.raises(ProjectAlreadyExistsError):
            await store.create(name="duplicate", path=project.path, current_branch=None)

    assert await store.list_all() == [project]
