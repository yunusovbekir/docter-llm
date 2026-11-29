"""MongoDB Atlas Vector Search over immutable, repository-scoped generations."""

import hashlib
import time
from collections.abc import Iterator, Sequence, Set
from contextlib import contextmanager
from itertools import batched
from math import isfinite
from pathlib import Path
from typing import Any

from pymongo import MongoClient, ReadPreference, timeout
from pymongo.collation import Collation
from pymongo.collection import Collection
from pymongo.errors import ConfigurationError, PyMongoError
from pymongo.read_concern import ReadConcern
from pymongo.write_concern import WriteConcern

from docter_contract import SymbolKind
from docter_mcp.indexing.vectors import VectorChunk, VectorMatch, _hit

_Doc = dict[str, Any]
_BATCH = 128
_VISIBILITY_TIMEOUT = 30.0
_POLL_INTERVAL = 0.5
_SIMPLE = Collation("simple")
_HIT_FIELDS = ("id", "file", "qualname", "kind", "start_line", "end_line", "snippet")
_FILTER_FIELDS = {"repo_key", "generation", "kind", "id", "ordinal"}
_MISSING = "MongoDB Atlas vector generation is missing; run index_repo with force=true."


def _validate_vector(vector: list[float], dimensions: int) -> None:
    if len(vector) != dimensions:
        raise ValueError(f"MongoDB Atlas embedding dimension mismatch: expected {dimensions}.")
    if not any(vector) or not all(isfinite(value) for value in vector):
        raise ValueError("MongoDB Atlas cosine queries require finite, nonzero embeddings.")


class MongoAtlasVectorStore:
    """Use a preprovisioned Atlas index with exact cosine search and prefilters."""

    def __init__(self, repo_index_path: Path, url: str, collection: str, index: str) -> None:
        self._repo = hashlib.sha256(str(repo_index_path).encode()).hexdigest()
        self._url = url
        self._collection = collection
        self._index = index

    @contextmanager
    def _connect(self) -> Iterator[Collection[_Doc]]:
        try:
            try:
                client: MongoClient[_Doc] = MongoClient(self._url, timeoutMS=15_000, connect=False)
            except ValueError:
                raise ValueError("DOCTER_INDEX_VECTOR_URL is not a valid MongoDB URI.") from None
            with client:
                try:
                    db = client.get_default_database(
                        read_preference=ReadPreference.PRIMARY,
                        read_concern=ReadConcern("majority"),
                        write_concern=WriteConcern("majority"),
                    )
                except ConfigurationError:
                    raise ValueError(
                        "DOCTER_INDEX_VECTOR_URL must include a MongoDB database name."
                    ) from None
                yield db[self._collection]
        except (PyMongoError, UnicodeError):
            raise RuntimeError(
                "MongoDB Atlas Vector Search failed; check DOCTER_INDEX_VECTOR_URL, "
                "connectivity, permissions, and Atlas exact vector search support."
            ) from None

    def _scope(self, generation: str) -> _Doc:
        return {"repo_key": self._repo, "generation": generation}

    def _dimensions(self, collection: Collection[_Doc]) -> int:
        with collection.list_search_indexes(self._index) as indexes:
            index = next(indexes, None)
        if (
            index is None
            or index.get("type") != "vectorSearch"
            or index.get("status") != "READY"
            or index.get("queryable") is not True
        ):
            raise RuntimeError("The configured MongoDB Atlas Vector Search index is not ready.")
        definition = index.get("latestDefinition", {})
        fields: list[_Doc] = definition.get("fields", [])
        vector = next(
            (
                field
                for field in fields
                if field["type"] == "vector" and field["path"] == "embedding"
            ),
            {},
        )
        filters = {field["path"] for field in fields if field["type"] == "filter"}
        dimensions = vector.get("numDimensions")
        if (
            not isinstance(dimensions, int)
            or isinstance(dimensions, bool)
            or dimensions <= 0
            or vector.get("similarity") != "cosine"
            or vector.get("quantization", "none") != "none"
            or not _FILTER_FIELDS.issubset(filters)
        ):
            raise RuntimeError(
                "The MongoDB Atlas Vector Search index needs an unquantized cosine embedding "
                "and the required filter fields; see the example index definition."
            )
        return dimensions

    def _query(
        self,
        collection: Collection[_Doc],
        scope: _Doc,
        vector: list[float],
        limit: int,
        projection: _Doc,
    ) -> list[_Doc]:
        with collection.aggregate(
            [
                {
                    "$vectorSearch": {
                        "index": self._index,
                        "path": "embedding",
                        "queryVector": vector,
                        "exact": True,
                        "limit": limit,
                        "filter": scope,
                    }
                },
                {"$project": projection},
            ]
        ) as rows:
            return list(rows)

    def stage(self, generation: str, chunks: Sequence[VectorChunk]) -> None:
        if not generation and not chunks:
            return
        if not generation or not chunks:
            raise ValueError("MongoDB Atlas staging requires a generation and embeddings.")
        scope = self._scope(generation)
        with self._connect() as collection:
            dimensions = self._dimensions(collection)
            for chunk in chunks:
                _validate_vector(chunk.vector, dimensions)
            for batch in batched(enumerate(chunks), _BATCH):
                collection.insert_many(
                    [
                        {
                            **scope,
                            "ordinal": ordinal,
                            "id": chunk.id,
                            "embedding": chunk.vector,
                            **chunk.hit.model_dump(mode="json", exclude={"score"}),
                        }
                        for ordinal, chunk in batch
                    ]
                )
            self._wait_until_queryable(collection, scope, chunks[0].vector, len(chunks))
            if self._dimensions(collection) != dimensions:
                raise RuntimeError("MongoDB Atlas Vector Search dimensions changed during staging.")

    def _wait_until_queryable(
        self, collection: Collection[_Doc], scope: _Doc, vector: list[float], size: int
    ) -> None:
        # A READY index does not imply newly inserted documents are indexed yet.
        deadline = time.monotonic() + _VISIBILITY_TIMEOUT
        for start in range(0, size, _BATCH):
            stop = min(start + _BATCH, size)
            expected = set(range(start, stop))
            where = {**scope, "ordinal": {"$gte": start, "$lt": stop}}
            while (remaining := deadline - time.monotonic()) > 0:
                with timeout(remaining):
                    rows = self._query(collection, where, vector, len(expected), {"ordinal": 1})
                if {row["ordinal"] for row in rows} == expected:
                    break
                time.sleep(min(_POLL_INTERVAL, max(0.0, deadline - time.monotonic())))
            else:
                raise RuntimeError("MongoDB Atlas staged generation did not become queryable.")

    def reuse(self, generation: str, paths: Set[str]) -> list[VectorChunk]:
        if not generation or not paths:
            return []
        scope = self._scope(generation)
        with self._connect() as collection:
            self._dimensions(collection)
            if collection.find_one(scope, ["_id"], collation=_SIMPLE) is None:
                raise RuntimeError(_MISSING)
            return [
                VectorChunk(row["id"], _hit(row, 0), row["embedding"])
                for batch in batched(paths, _BATCH)
                for row in collection.find(
                    {**scope, "file": {"$in": list(batch)}},
                    [*_HIT_FIELDS, "embedding"],
                    collation=_SIMPLE,
                )
            ]

    def search(
        self, generation: str, vector: list[float], kind: SymbolKind | None, limit: int
    ) -> list[VectorMatch]:
        filters = {"kind": kind.value} if kind is not None else {}
        return self._matches(generation, vector, filters, limit)

    def score_ids(
        self, generation: str, vector: list[float], ids: Sequence[str]
    ) -> list[VectorMatch]:
        return self._matches(generation, vector, {"id": {"$in": list(ids)}}, len(ids))

    def _matches(
        self, generation: str, vector: list[float], filters: _Doc, limit: int
    ) -> list[VectorMatch]:
        if not generation or limit <= 0:
            return []
        scope = self._scope(generation)
        where = {**scope, **filters}
        with self._connect() as collection:
            _validate_vector(vector, self._dimensions(collection))
            rows = self._query(
                collection,
                where,
                vector,
                limit,
                {**dict.fromkeys(_HIT_FIELDS, 1), "score": {"$meta": "vectorSearchScore"}},
            )
            if not rows and collection.find_one(scope, ["_id"], collation=_SIMPLE) is None:
                raise RuntimeError(_MISSING)
            if len(rows) < limit and collection.count_documents(
                where, limit=limit, collation=_SIMPLE
            ) > len(rows):
                raise RuntimeError("MongoDB Atlas vector generation is not fully queryable.")
        # Atlas normalizes cosine to [0, 1]; lexical boosting expects raw cosine.
        return [VectorMatch(row["id"], _hit(row, 2.0 * row["score"] - 1.0)) for row in rows]

    def discard(self, generation: str) -> None:
        if generation:
            with self._connect() as collection:
                collection.delete_many(self._scope(generation), collation=_SIMPLE)
