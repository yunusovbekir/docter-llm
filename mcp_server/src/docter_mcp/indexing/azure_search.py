"""Azure AI Search document operations for immutable vector generations."""

import hashlib
import time
from collections.abc import Iterator, Sequence, Set
from itertools import batched, chain
from math import isfinite
from pathlib import Path
from typing import Any

import httpx

from docter_contract import SymbolKind
from docter_mcp.indexing.vectors import VectorChunk, VectorMatch, _hit

_API_VERSION = "2024-07-01"
_BATCH_SIZE = 128
_VISIBILITY_TIMEOUT = 30.0
_POLL_INTERVAL = 0.5
_HIT_FIELDS = "chunk_id,file,qualname,kind,start_line,end_line,snippet"


class _AzureRequestError(RuntimeError):
    def __init__(self, operation: str, status: int) -> None:
        self.status = status
        super().__init__(
            f"Azure AI Search {operation} failed (HTTP {status}); "
            "check the index schema, embedding dimensions, and permissions."
        )


def _hash(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _literal(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def _validate_vector(vector: list[float], dimensions: int) -> None:
    if len(vector) != dimensions:
        raise ValueError(f"Azure AI Search embedding dimension mismatch: expected {dimensions}.")
    if not any(vector) or not all(isfinite(value) for value in vector):
        raise ValueError("Azure AI Search cosine queries require finite, nonzero embeddings.")


class AzureSearchVectorStore:
    """Use a preprovisioned cosine index; scope every query to one repository generation."""

    def __init__(self, repo_index_path: Path, endpoint: str, index: str, api_key: str) -> None:
        self._repo = _hash(str(repo_index_path))
        self._url = f"{endpoint.rstrip('/')}/indexes/{index}/docs"
        self._api_key = api_key
        self._staged_keys: dict[str, list[str]] = {}

    def _client(self) -> httpx.Client:
        return httpx.Client(headers={"api-key": self._api_key}, timeout=15.0)

    def _post(
        self, client: httpx.Client, operation: str, body: dict[str, Any]
    ) -> list[dict[str, Any]]:
        try:
            response = client.post(
                f"{self._url}/{operation}", params={"api-version": _API_VERSION}, json=body
            )
        except httpx.RequestError:
            raise RuntimeError(f"Azure AI Search {operation} request failed.") from None
        if not response.is_success:
            raise _AzureRequestError(operation, response.status_code)
        try:
            payload = response.json()
        except ValueError:
            raise RuntimeError(f"Azure AI Search returned invalid {operation} JSON.") from None
        values = payload.get("value") if isinstance(payload, dict) else None
        if not isinstance(values, list) or not all(isinstance(row, dict) for row in values):
            raise RuntimeError(f"Azure AI Search returned an invalid {operation} response.")
        return values

    def _write(self, client: httpx.Client, docs: list[dict[str, Any]]) -> None:
        try:
            result = self._post(client, "index", {"value": docs})
        except _AzureRequestError as exc:
            if exc.status != 413 or len(docs) == 1:
                raise
            middle = len(docs) // 2
            self._write(client, docs[:middle])
            self._write(client, docs[middle:])
            return
        accepted = {row.get("key") for row in result if row.get("status") is True}
        if len(result) != len(docs) or accepted != {doc["key"] for doc in docs}:
            raise RuntimeError("Azure AI Search did not accept every document in the batch.")

    def _scope(self, generation: str) -> str:
        return f"repo_key eq '{self._repo}' and generation eq {_literal(generation)}"

    def _vector_query(
        self, client: httpx.Client, where: str, vector: list[float], limit: int, select: str
    ) -> list[dict[str, Any]]:
        return self._post(
            client,
            "search",
            {
                "filter": where,
                "select": select,
                "top": limit,
                "vectorFilterMode": "preFilter",
                "vectorQueries": [
                    {
                        "kind": "vector",
                        "fields": "embedding",
                        "vector": vector,
                        "k": limit,
                        "exhaustive": True,
                    }
                ],
            },
        )

    def stage(self, generation: str, chunks: Sequence[VectorChunk]) -> None:
        if not generation and not chunks:
            return
        if not generation or not chunks:
            raise ValueError("Azure AI Search staging requires a generation and embeddings.")
        dimensions = len(chunks[0].vector)
        for chunk in chunks:
            _validate_vector(chunk.vector, dimensions)
        attempted: list[str] = []
        self._staged_keys[generation] = attempted
        prefix = _hash(f"{self._repo}:{generation}")
        with self._client() as client:
            for batch in batched(enumerate(chunks), _BATCH_SIZE):
                docs = [
                    {
                        "@search.action": "upload",
                        "key": f"{prefix}_{ordinal}",
                        "repo_key": self._repo,
                        "generation": generation,
                        "ordinal": ordinal,
                        "chunk_id": chunk.id,
                        "chunk_ref": _hash(chunk.id),
                        "embedding": chunk.vector,
                        **chunk.hit.model_dump(mode="json", exclude={"score"}),
                    }
                    for ordinal, chunk in batch
                ]
                attempted.extend(doc["key"] for doc in docs)
                self._write(client, docs)
            self._wait_until_queryable(client, generation, chunks[0].vector, attempted)

    def _wait_until_queryable(
        self, client: httpx.Client, generation: str, vector: list[float], keys: list[str]
    ) -> None:
        deadline = time.monotonic() + _VISIBILITY_TIMEOUT
        scope = self._scope(generation)
        for start in range(0, len(keys), _BATCH_SIZE):
            expected = set(keys[start : start + _BATCH_SIZE])
            where = f"{scope} and ordinal ge {start} and ordinal lt {start + len(expected)}"
            while True:
                rows = self._vector_query(client, where, vector, len(expected), "key")
                if {row["key"] for row in rows} == expected:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeError(
                        "Azure AI Search staged generation did not become queryable."
                    )
                time.sleep(_POLL_INTERVAL)

    def _rows(self, client: httpx.Client, generation: str, select: str) -> Iterator[dict[str, Any]]:
        after = -1
        while True:
            rows = self._post(
                client,
                "search",
                {
                    "filter": f"{self._scope(generation)} and ordinal gt {after}",
                    "orderby": "ordinal asc",
                    "select": f"ordinal,{select}",
                    "top": _BATCH_SIZE,
                },
            )
            if not rows:
                return
            yield from rows
            after = rows[-1]["ordinal"]

    def reuse(self, generation: str, paths: Set[str]) -> list[VectorChunk]:
        if not paths or not generation:
            return []
        with self._client() as client:
            rows = self._rows(client, generation, f"{_HIT_FIELDS},embedding")
            first = next(rows, None)
            if first is None:
                raise RuntimeError(
                    "Azure AI Search generation is missing; run index_repo with force=true."
                )
            return [
                VectorChunk(row["chunk_id"], _hit(row, 0), row["embedding"])
                for row in chain((first,), rows)
                if row["file"] in paths
            ]

    def search(
        self, generation: str, vector: list[float], kind: SymbolKind | None, limit: int
    ) -> list[VectorMatch]:
        where = self._scope(generation)
        if kind is not None:
            where += f" and kind eq {_literal(kind.value)}"
        return self._matches(generation, where, vector, limit)

    def score_ids(
        self, generation: str, vector: list[float], ids: Sequence[str]
    ) -> list[VectorMatch]:
        if not ids:
            return []
        refs = ",".join(_hash(item) for item in ids)
        where = f"{self._scope(generation)} and search.in(chunk_ref, '{refs}', ',')"
        return self._matches(generation, where, vector, len(ids))

    def _matches(
        self, generation: str, where: str, vector: list[float], limit: int
    ) -> list[VectorMatch]:
        if not generation or limit <= 0:
            return []
        _validate_vector(vector, len(vector))
        with self._client() as client:
            rows = self._vector_query(client, where, vector, limit, _HIT_FIELDS)
            if not rows and next(self._rows(client, generation, "key"), None) is None:
                raise RuntimeError(
                    "Azure AI Search generation is missing; run index_repo with force=true."
                )
        # Azure score = 1 / (1 + cosine distance); expose cosine similarity.
        return [
            VectorMatch(row["chunk_id"], _hit(row, 2.0 - 1.0 / float(row["@search.score"])))
            for row in rows
        ]

    def discard(self, generation: str) -> None:
        if not generation:
            return
        with self._client() as client:
            known = self._staged_keys.pop(generation, None)
            keys = (
                iter(known)
                if known is not None
                else (row["key"] for row in self._rows(client, generation, "key"))
            )
            for batch in batched(keys, _BATCH_SIZE):
                self._write(client, [{"@search.action": "delete", "key": key} for key in batch])
