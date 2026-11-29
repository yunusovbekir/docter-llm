"""MongoDB metadata snapshots with a single-document publication pointer."""

import logging
from collections.abc import Iterator, Mapping, Sequence, Set
from contextlib import contextmanager, suppress
from itertools import batched
from typing import Any
from uuid import uuid4

from pymongo import MongoClient, ReadPreference
from pymongo.collation import Collation
from pymongo.errors import PyMongoError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from docter_contract import GetSymbolOutput, SymbolKind
from docter_mcp.indexing.metadata import IndexGeneration, MetadataPublishUncertainError

_Doc = dict[str, Any]
_KEY = [("index_key", 1), ("snapshot", 1)]
_SIMPLE = Collation("simple")
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")
_BATCH = 512
_CONNECTION_ERROR = (
    "MongoDB index metadata failed; check DOCTER_INDEX_METADATA_URL, connectivity, "
    "and database permissions."
)


@contextmanager
def _redact_errors() -> Iterator[None]:
    try:
        yield
    except PyMongoError:
        raise RuntimeError(_CONNECTION_ERROR) from None


class MongoIndexMetadata:
    """Keep immutable snapshots so readers can pin a generation without a transaction."""

    def __init__(self, url: str, index_key: str) -> None:
        self._key = index_key
        self._loaded = False
        self._active: IndexGeneration | None = None
        self._snapshot: str | None = None
        try:
            self._client: MongoClient[_Doc] = MongoClient(url, timeoutMS=30_000)
        except (PyMongoError, ValueError):
            raise RuntimeError(_CONNECTION_ERROR) from None
        try:
            db = self._client.get_default_database(
                read_preference=ReadPreference.PRIMARY,
                read_concern=ReadConcern("majority"),
                write_concern=WriteConcern("majority"),
            )
        except PyMongoError:
            self._client.close()
            raise ValueError("DOCTER_INDEX_METADATA_URL must include a MongoDB database.") from None
        self._manifest = db["docter_index_manifest"]
        self._files = db["docter_index_files"]
        self._symbols = db["docter_index_symbols"]

    def _ensure_indexes(self) -> None:
        self._files.create_index([*_KEY, ("path", 1)], unique=True, collation=_SIMPLE)
        self._symbols.create_index([*_KEY, ("id", 1)], unique=True, collation=_SIMPLE)
        self._symbols.create_index([*_KEY, ("qualname", 1), ("file", 1)], collation=_SIMPLE)
        self._symbols.create_index([*_KEY, ("file", 1)], collation=_SIMPLE)

    @property
    def active_generation(self) -> IndexGeneration | None:
        if not self._loaded:
            with _redact_errors():
                doc = self._manifest.find_one({"_id": self._key}, collation=_SIMPLE)
            if doc is not None:
                self._active = IndexGeneration(doc["generation"], doc["model"], doc["version"])
                self._snapshot = doc["snapshot"]
            self._loaded = True
        return self._active

    def _scope(self) -> dict[str, str] | None:
        if self.active_generation is None or self._snapshot is None:
            return None
        return {"index_key": self._key, "snapshot": self._snapshot}

    def file_hashes(self) -> dict[str, str]:
        scope = self._scope()
        if scope is None:
            return {}
        with _redact_errors():
            return {
                row["path"]: row["hash"]
                for row in self._files.find(scope, ["path", "hash"], collation=_SIMPLE)
            }

    def symbols_for_files(self, paths: Set[str]) -> list[GetSymbolOutput]:
        scope = self._scope()
        if not paths or scope is None:
            return []
        with _redact_errors():
            return [
                GetSymbolOutput.model_validate_json(row["payload"])
                for batch in batched(paths, _BATCH)
                for row in self._symbols.find(
                    {**scope, "file": {"$in": list(batch)}}, ["payload"], collation=_SIMPLE
                )
            ]

    def symbol_names(self) -> set[str]:
        scope = self._scope()
        if scope is None:
            return set()
        with _redact_errors():
            return {
                row["qualname"]
                for row in self._symbols.find(scope, ["qualname"], collation=_SIMPLE)
            }

    def symbol_file(self, qualname: str) -> str | None:
        scope = self._scope()
        if scope is None:
            return None
        with _redact_errors():
            row = self._symbols.find_one(
                {**scope, "qualname": qualname}, ["file"], sort=[("file", 1)], collation=_SIMPLE
            )
        return str(row["file"]) if row else None

    def lexical_candidates(self, query: str, kind: SymbolKind | None, limit: int) -> list[str]:
        scope = self._scope()
        if scope is None or limit == 0:
            return []
        if kind is not None:
            scope["kind"] = kind.value
        literal = {"$literal": query}
        pipeline: list[_Doc] = [
            {"$match": scope},
            {"$match": {"$expr": {"$gte": [{"$indexOfCP": ["$folded", literal]}, 0]}}},
            {
                "$project": {
                    "id": 1,
                    "qualname": 1,
                    "length": 1,
                    "exact": {"$eq": ["$folded", literal]},
                }
            },
            {"$sort": {"exact": -1, "length": 1, "qualname": 1, "id": 1}},
        ]
        if limit > 0:
            pipeline.append({"$limit": limit})
        with _redact_errors():
            return [row["id"] for row in self._symbols.aggregate(pipeline, collation=_SIMPLE)]

    def publish(
        self,
        generation: IndexGeneration,
        hashes: Mapping[str, str],
        symbols: Sequence[GetSymbolOutput],
    ) -> None:
        # Empty vector generations share the name ""; metadata still needs a unique snapshot.
        snapshot = uuid4().hex
        scope = {"index_key": self._key, "snapshot": snapshot}
        with _redact_errors():
            self._ensure_indexes()
            try:
                for batch in batched(hashes.items(), _BATCH):
                    self._files.insert_many(
                        [{**scope, "path": path, "hash": digest} for path, digest in batch]
                    )
                for symbol_batch in batched(symbols, _BATCH):
                    self._symbols.insert_many(
                        [
                            {
                                **scope,
                                "id": f"{symbol.file}:{symbol.qualname}",
                                "file": symbol.file,
                                "qualname": symbol.qualname,
                                "kind": symbol.kind.value,
                                "folded": symbol.qualname.translate(_ASCII_LOWER),
                                "length": len(symbol.qualname),
                                "payload": symbol.model_dump_json(),
                            }
                            for symbol in symbol_batch
                        ]
                    )
            except PyMongoError:
                self._discard_snapshot(scope)
                raise

        try:
            self._manifest.replace_one(
                {"_id": self._key},
                {
                    "_id": self._key,
                    "snapshot": snapshot,
                    "generation": generation.name,
                    "model": generation.model,
                    "version": generation.version,
                },
                upsert=True,
                collation=_SIMPLE,
            )
        except PyMongoError:
            raise MetadataPublishUncertainError(
                "MongoDB manifest publication could not be confirmed; staged vectors retained."
            ) from None
        self._snapshot, self._active, self._loaded = snapshot, generation, True

    def _discard_snapshot(self, scope: dict[str, str]) -> None:
        for collection in (self._files, self._symbols):
            try:
                collection.delete_many(scope, collation=_SIMPLE)
            except PyMongoError:
                logging.getLogger(__name__).warning("Could not discard staged MongoDB metadata.")

    def close(self) -> None:
        with suppress(PyMongoError):
            self._client.close()
