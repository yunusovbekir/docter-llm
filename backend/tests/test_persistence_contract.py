"""Run the same project and settings contracts against SQLite and real MongoDB."""

import asyncio
import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import uuid4

import pytest
from pydantic import SecretStr

from backend.db import create_all, create_engine, create_sessionmaker
from backend.models import types as model_types
from backend.models.project import IndexStatus
from backend.models.settings import LLMSettings, SettingsPatch, SettingsUpdate
from backend.persistence.projects import ProjectAlreadyExistsError, ProjectStore
from backend.persistence.settings import SettingsStore
from backend.persistence.sql import SqlProjectStore, SqlSettingsStore

if TYPE_CHECKING:
    from pymongo.asynchronous.database import AsyncDatabase


@asynccontextmanager
async def _mongo_database() -> AsyncIterator["AsyncDatabase[dict[str, Any]]"]:
    uri = os.getenv("DOCTER_TEST_MONGODB_URL")
    if not uri:
        pytest.skip("set DOCTER_TEST_MONGODB_URL to a disposable MongoDB replica set")
    try:
        from pymongo import AsyncMongoClient
    except ImportError:
        pytest.fail("DOCTER_TEST_MONGODB_URL is set; install PyMongo with --group mongodb")

    from backend.persistence.mongodb import redact_mongodb_errors

    with redact_mongodb_errors():
        client: AsyncMongoClient[dict[str, Any]] = AsyncMongoClient(
            uri, serverSelectionTimeoutMS=5000
        )
        name = f"docter_contract_{uuid4().hex}"
        async with client:
            await client.admin.command("ping")
            try:
                yield client[name]
            finally:
                await client.drop_database(name)


@pytest.fixture
async def mongo_database() -> AsyncIterator["AsyncDatabase[dict[str, Any]]"]:
    async with _mongo_database() as database:
        yield database


@pytest.fixture(params=["sqlite", "mongodb"])
async def stores(
    request: pytest.FixtureRequest, tmp_path: Path
) -> AsyncIterator[tuple[ProjectStore, ProjectStore, SettingsStore, SettingsStore]]:
    if request.param == "mongodb":
        async with _mongo_database() as database:
            from backend.persistence.mongodb import MongoProjectStore, MongoSettingsStore

            yield (
                await MongoProjectStore.open(database),
                await MongoProjectStore.open(database),
                MongoSettingsStore(database),
                MongoSettingsStore(database),
            )
        return

    engine = create_engine(f"sqlite+aiosqlite:///{tmp_path / 'contract.db'}")
    try:
        await create_all(engine)
        sessions = create_sessionmaker(engine)
        async with sessions() as writer, sessions() as reader:
            yield (
                SqlProjectStore(writer),
                SqlProjectStore(reader),
                SqlSettingsStore(writer),
                SqlSettingsStore(reader),
            )
    finally:
        await engine.dispose()


async def test_project_identity_constraints_and_commit_visibility(
    stores: tuple[ProjectStore, ProjectStore, SettingsStore, SettingsStore],
) -> None:
    writer, reader, _, _ = stores
    assert await reader.list_all() == []
    assert await reader.get(1) is None
    assert await writer.delete(1) is None

    project = await writer.create(name="Example", path="/example", current_branch=None)
    assert type(project.id) is int and project.id > 0
    assert project.index_status == IndexStatus.IDLE and project.indexed_at is None
    assert project.created_at.utcoffset() == timedelta(0)
    assert await reader.get(project.id) == project

    with pytest.raises(ProjectAlreadyExistsError) as error:
        await writer.create(name="Duplicate", path=project.path, current_branch="main")
    assert error.value.code == "project_exists"
    assert await writer.list_all() == await reader.list_all() == [project]

    other = await writer.create(name="Other", path="/Example", current_branch="main")
    assert other.id != project.id and other.current_branch == "main"
    assert await writer.delete(project.id) == project.path
    assert await reader.get(project.id) is None
    assert await writer.delete(project.id) is None
    replacement = await writer.create(name="Replacement", path=project.path, current_branch=None)
    assert await reader.get(replacement.id) == replacement


async def test_project_order_uses_timestamp_then_id(
    stores: tuple[ProjectStore, ProjectStore, SettingsStore, SettingsStore],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    writer, reader, _, _ = stores
    earlier = datetime(2026, 1, 1, microsecond=123456, tzinfo=UTC)
    later = earlier + timedelta(microseconds=1)
    timestamps = iter([later, earlier, earlier])

    class FixedClock:
        @staticmethod
        def now(tz: tzinfo | None = None) -> datetime:
            return next(timestamps)

    monkeypatch.setattr(model_types, "datetime", FixedClock)
    first = await writer.create(name="First", path="/first", current_branch=None)
    second = await writer.create(name="Second", path="/second", current_branch=None)
    third = await writer.create(name="Third", path="/third", current_branch=None)
    assert first.created_at == later
    assert second.created_at == third.created_at == earlier
    assert second.id < third.id
    assert await reader.list_all() == [second, third, first]


async def test_settings_defaults_partial_updates_and_commit_visibility(
    stores: tuple[ProjectStore, ProjectStore, SettingsStore, SettingsStore],
) -> None:
    _, _, writer, reader = stores
    assert await reader.load() == LLMSettings()
    assert await writer.save(SettingsPatch()) == LLMSettings()
    base_url = "https://provider.example"
    first = await writer.save(SettingsPatch(model="example", base_url=base_url))
    assert first == LLMSettings(model="example", base_url=base_url)
    assert await reader.load() == first

    partial = await writer.save(SettingsPatch(temperature=0.0, max_agent_steps=1))
    assert partial == LLMSettings(
        model="example", base_url=base_url, temperature=0.0, max_agent_steps=1
    )
    cleared = await writer.save(SettingsPatch(base_url=None))
    assert cleared == partial.model_copy(update={"base_url": None})
    assert await reader.load() == cleared
    assert await writer.save(SettingsPatch()) == cleared


async def test_mongo_concurrent_writes_and_project_counter_rollback(
    mongo_database: "AsyncDatabase[dict[str, Any]]",
) -> None:
    from backend.persistence.mongodb import MongoProjectStore, MongoSettingsStore

    projects = await MongoProjectStore.open(mongo_database)
    results = await asyncio.gather(
        projects.create(name="First", path="/same", current_branch=None),
        projects.create(name="Second", path="/same", current_branch=None),
        return_exceptions=True,
    )
    assert sum(isinstance(result, ProjectAlreadyExistsError) for result in results) == 1
    [first] = await projects.list_all()
    following = await projects.create(name="Different", path="/different", current_branch=None)
    assert following.id == first.id + 1

    settings = MongoSettingsStore(mongo_database)
    await asyncio.gather(
        settings.save(SettingsUpdate(model="example", api_key=SecretStr("not stored"))),
        settings.save(SettingsPatch(temperature=0.0)),
    )
    assert await settings.load() == LLMSettings(model="example", temperature=0.0)
    [document] = await mongo_database.app_settings.find().to_list()
    assert set(document) == {"_id", *LLMSettings.model_fields}
