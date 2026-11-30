"""Optional MongoDB adapters; the application does not wire these stores."""

from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

from pymongo import ReadPreference, ReturnDocument
from pymongo.asynchronous.client_session import AsyncClientSession
from pymongo.asynchronous.database import AsyncDatabase
from pymongo.collation import Collation
from pymongo.errors import DuplicateKeyError, PyMongoError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from backend.config import Settings
from backend.models.project import IndexStatus, ProjectRead
from backend.models.settings import LLMSettings, SettingsPatch
from backend.models.types import utcnow
from backend.persistence.projects import ProjectAlreadyExistsError

_PROJECT_SEQUENCE = "projects"
_BINARY = Collation("simple")
_MAJORITY = WriteConcern("majority")


@contextmanager
def redact_mongodb_errors() -> Iterator[None]:
    try:
        yield
    except PyMongoError as exc:
        raise RuntimeError(f"MongoDB persistence failed ({type(exc).__name__}).") from None


def _project_read(document: dict[str, Any]) -> ProjectRead:
    return ProjectRead.model_validate({**document, "id": document["_id"]})


class MongoProjectStore:
    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._client = database.client
        self._projects = database.get_collection(
            "projects",
            read_preference=ReadPreference.PRIMARY,
            read_concern=ReadConcern("majority"),
            write_concern=_MAJORITY,
        )
        self._counters = database.get_collection("project_counters", write_concern=_MAJORITY)

    @classmethod
    async def open(cls, database: AsyncDatabase[dict[str, Any]]) -> "MongoProjectStore":
        """Prepare the collections before use; the caller owns the client."""
        store = cls(database)
        with redact_mongodb_errors():
            await store._projects.create_index("path", unique=True, collation=_BINARY)
            await store._projects.create_index([("created_at", 1), ("_id", 1)], collation=_BINARY)
            await store._counters.update_one(
                {"_id": _PROJECT_SEQUENCE}, {"$setOnInsert": {"value": 0}}, upsert=True
            )
        return store

    async def create(self, *, name: str, path: str, current_branch: str | None) -> ProjectRead:
        async def insert(session: AsyncClientSession) -> ProjectRead:
            sequence = await self._counters.find_one_and_update(
                {"_id": _PROJECT_SEQUENCE},
                {"$inc": {"value": 1}},
                return_document=ReturnDocument.AFTER,
                session=session,
            )
            if sequence is None:
                raise RuntimeError("MongoDB project counter is missing; open the store first.")
            # Fixed-width UTC text preserves SQL's microseconds (BSON dates round to ms).
            document = {
                "_id": sequence["value"],
                "name": name,
                "path": path,
                "current_branch": current_branch,
                "index_status": IndexStatus.IDLE.value,
                "indexed_at": None,
                "created_at": utcnow().isoformat(timespec="microseconds"),
            }
            await self._projects.insert_one(document, session=session)
            return _project_read(document)

        with redact_mongodb_errors():
            try:
                async with self._client.start_session() as session:
                    project: ProjectRead = await session.with_transaction(
                        insert, read_preference=ReadPreference.PRIMARY, write_concern=_MAJORITY
                    )
                    return project
            except DuplicateKeyError as exc:
                if (exc.details or {}).get("keyPattern") == {"path": 1}:
                    raise ProjectAlreadyExistsError(
                        f"A project is already registered at {path}"
                    ) from None
                raise

    async def list_all(self) -> list[ProjectRead]:
        with redact_mongodb_errors():
            cursor = self._projects.find({}, collation=_BINARY).sort(
                [("created_at", 1), ("_id", 1)]
            )
            return [_project_read(document) async for document in cursor]

    async def get(self, project_id: int) -> ProjectRead | None:
        with redact_mongodb_errors():
            document = await self._projects.find_one({"_id": project_id})
        return _project_read(document) if document is not None else None

    async def delete(self, project_id: int) -> str | None:
        with redact_mongodb_errors():
            document = await self._projects.find_one_and_delete({"_id": project_id}, {"path": 1})
        path: str | None = document["path"] if document is not None else None
        return path


class MongoSettingsStore:
    def __init__(self, database: AsyncDatabase[dict[str, Any]]) -> None:
        self._settings = database.get_collection(
            "app_settings",
            read_preference=ReadPreference.PRIMARY,
            read_concern=ReadConcern("majority"),
            write_concern=_MAJORITY,
        )

    async def load(self) -> LLMSettings:
        with redact_mongodb_errors():
            document = await self._settings.find_one({"_id": Settings.SETTINGS_ROW_ID})
        return LLMSettings.model_validate(document) if document is not None else LLMSettings()

    async def save(self, patch: SettingsPatch) -> LLMSettings:
        changes = patch.model_dump(include=set(SettingsPatch.model_fields), exclude_unset=True)
        defaults = LLMSettings().model_dump(exclude=set(changes))
        with redact_mongodb_errors():
            document = await self._settings.find_one_and_update(
                {"_id": Settings.SETTINGS_ROW_ID},
                {"$set": changes, "$setOnInsert": defaults},
                upsert=True,
                return_document=ReturnDocument.AFTER,
            )
        return LLMSettings.model_validate(document)
