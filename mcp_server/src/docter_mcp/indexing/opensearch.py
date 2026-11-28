"""Exact cosine vectors on managed Amazon OpenSearch Service domains."""

import hashlib
import json
from collections.abc import Callable, Iterator, Sequence, Set
from itertools import batched, chain
from math import isfinite
from pathlib import Path
from typing import Any

import httpx

from docter_contract import SymbolKind
from docter_mcp.indexing.vectors import VectorChunk, VectorMatch, _hit

_Signer = Callable[[str, bytes, str], dict[str, str]]
_BATCH = 128
_HIT_FIELDS = ["chunk_id", "file", "qualname", "kind", "start_line", "end_line", "snippet"]


def _aws_signer(region: str) -> _Signer:
    try:
        from botocore.auth import SigV4Auth
        from botocore.awsrequest import AWSRequest
        from botocore.exceptions import BotoCoreError, ClientError
        from botocore.session import get_session
    except ModuleNotFoundError as exc:
        if exc.name != "botocore":
            raise
        raise RuntimeError(
            "OpenSearch requires the optional AWS SDK. Run `uv sync --group opensearch`."
        ) from None

    session = get_session()

    def sign(url: str, data: bytes, content_type: str) -> dict[str, str]:
        try:
            credentials = session.get_credentials()
            if credentials is None:
                raise RuntimeError("No AWS credentials found for OpenSearch.")
            request = AWSRequest(
                method="POST", url=url, data=data, headers={"Content-Type": content_type}
            )
            # Freeze a fresh snapshot for each request so role/session credentials can rotate.
            SigV4Auth(credentials.get_frozen_credentials(), "es", region).add_auth(request)
            return dict(request.headers.items())
        except (BotoCoreError, ClientError):
            raise RuntimeError("OpenSearch AWS credential resolution or signing failed.") from None

    return sign


def _json(data: dict[str, Any]) -> bytes:
    return json.dumps(data, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode()


def _validate_vector(vector: list[float], dimensions: int) -> None:
    if len(vector) != dimensions:
        raise ValueError(f"OpenSearch embedding dimension mismatch: expected {dimensions}.")
    if not any(vector) or not all(isfinite(value) for value in vector):
        raise ValueError("OpenSearch cosine queries require finite, nonzero embeddings.")


class _RequestError(RuntimeError):
    def __init__(self, operation: str, status: int) -> None:
        self.status = status
        super().__init__(f"OpenSearch {operation} failed (HTTP {status}).")


class OpenSearchVectorStore:
    """Keep immutable, repository-scoped generations in a provisioned index."""

    def __init__(self, repo_index_path: Path, endpoint: str, region: str, index: str) -> None:
        self._repo = hashlib.sha256(str(repo_index_path).encode()).hexdigest()
        self._url = f"{endpoint.rstrip('/')}/{index}"
        self._region = region
        self._signer: _Signer | None = None
        self._staged_keys: dict[str, list[str]] = {}

    def _client(self) -> httpx.Client:
        return httpx.Client(timeout=30.0)

    def _post(
        self, client: httpx.Client, operation: str, data: bytes, *, ndjson: bool = False
    ) -> dict[str, Any]:
        url = f"{self._url}/{operation}"
        if self._signer is None:
            self._signer = _aws_signer(self._region)
        headers = self._signer(url, data, "application/x-ndjson" if ndjson else "application/json")
        try:
            response = client.post(url, content=data, headers=headers)
        except httpx.RequestError:
            raise RuntimeError(f"OpenSearch {operation} request failed.") from None
        if not response.is_success:
            raise _RequestError(operation, response.status_code)
        try:
            result = response.json()
        except ValueError:
            raise RuntimeError(f"OpenSearch returned invalid JSON for {operation}.") from None
        if not isinstance(result, dict):
            raise RuntimeError(f"OpenSearch returned an invalid response for {operation}.")
        return result

    @staticmethod
    def _check_shards(result: dict[str, Any], operation: str) -> None:
        shards = result.get("_shards")
        if (
            not isinstance(shards, dict)
            or shards.get("failed") != 0
            or result.get("timed_out", False) is not False
        ):
            raise RuntimeError(f"OpenSearch {operation} did not complete on all queried shards.")

    def _scope(self, generation: str) -> list[dict[str, Any]]:
        return [{"term": {"repo_key": self._repo}}, {"term": {"generation": generation}}]

    def _bulk(
        self,
        client: httpx.Client,
        action: str,
        entries: Sequence[tuple[str, dict[str, Any] | None]],
    ) -> None:
        lines: list[bytes] = []
        for key, source in entries:
            lines.append(_json({action: {"_id": key}}))
            if source is not None:
                lines.append(_json(source))
        try:
            result = self._post(client, "_bulk", b"\n".join(lines) + b"\n", ndjson=True)
        except _RequestError as exc:
            if exc.status != 413 or len(entries) == 1:
                raise
            middle = len(entries) // 2
            self._bulk(client, action, entries[:middle])
            self._bulk(client, action, entries[middle:])
            return
        items = result.get("items")
        if (
            (action == "create" and result.get("errors") is not False)
            or not isinstance(items, list)
            or len(items) != len(entries)
            or any(
                not self._acknowledged(action, key, item)
                for (key, _), item in zip(entries, items, strict=True)
            )
        ):
            raise RuntimeError(f"OpenSearch bulk {action} did not acknowledge every document.")

    @staticmethod
    def _acknowledged(action: str, key: str, item: Any) -> bool:
        entry = item.get(action) if isinstance(item, dict) else None
        if not isinstance(entry, dict) or entry.get("_id") != key or "error" in entry:
            return False
        if action == "create":
            return entry.get("status") == 201
        return entry.get("status") == 200 or (
            entry.get("status") == 404 and entry.get("result") == "not_found"
        )

    def _refresh(self, client: httpx.Client) -> None:
        # Managed domains ignore query parameters on SigV4-signed POSTs.
        self._check_shards(self._post(client, "_refresh", b""), "refresh")

    def stage(self, generation: str, chunks: Sequence[VectorChunk]) -> None:
        if not generation and not chunks:
            return
        if not generation or not chunks:
            raise ValueError("OpenSearch staging requires a generation and embeddings.")
        dimensions = len(chunks[0].vector)
        for chunk in chunks:
            _validate_vector(chunk.vector, dimensions)
        prefix = hashlib.sha256(f"{self._repo}:{generation}".encode()).hexdigest()
        attempted: list[str] = []
        self._staged_keys[generation] = attempted
        with self._client() as client:
            for batch in batched(enumerate(chunks), _BATCH):
                docs: list[tuple[str, dict[str, Any] | None]] = [
                    (
                        f"{prefix}_{ordinal}",
                        {
                            "repo_key": self._repo,
                            "generation": generation,
                            "ordinal": ordinal,
                            "chunk_id": chunk.id,
                            "embedding": chunk.vector,
                            **chunk.hit.model_dump(mode="json", exclude={"score"}),
                        },
                    )
                    for ordinal, chunk in batch
                ]
                attempted.extend(key for key, _ in docs)
                self._bulk(client, "create", docs)
            self._refresh(client)
            result = self._post(
                client, "_count", _json({"query": {"bool": {"filter": self._scope(generation)}}})
            )
            self._check_shards(result, "staged count")
            if result.get("count") != len(chunks):
                raise RuntimeError("OpenSearch staged generation is not fully visible.")

    def _search(self, client: httpx.Client, query: dict[str, Any]) -> list[dict[str, Any]]:
        result = self._post(client, "_search", _json(query))
        self._check_shards(result, "search")
        hits = result.get("hits")
        rows = hits.get("hits") if isinstance(hits, dict) else None
        if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
            raise RuntimeError("OpenSearch returned invalid search results.")
        return rows

    def _rows(
        self, client: httpx.Client, generation: str, fields: list[str]
    ) -> Iterator[dict[str, Any]]:
        query: dict[str, Any] = {
            "size": _BATCH,
            "sort": [{"ordinal": "asc"}],
            "_source": fields or False,
            "query": {"bool": {"filter": self._scope(generation)}},
        }
        while rows := self._search(client, query):
            yield from rows
            query["search_after"] = rows[-1]["sort"]

    def reuse(self, generation: str, paths: Set[str]) -> list[VectorChunk]:
        if not paths or not generation:
            return []
        with self._client() as client:
            rows = self._rows(client, generation, [*_HIT_FIELDS, "embedding"])
            first = next(rows, None)
            if first is None:
                raise RuntimeError("OpenSearch generation is missing; run index_repo with force.")
            return [
                VectorChunk(doc["chunk_id"], _hit(doc, 0), doc["embedding"])
                for row in chain((first,), rows)
                if (doc := row["_source"])["file"] in paths
            ]

    def search(
        self, generation: str, vector: list[float], kind: SymbolKind | None, limit: int
    ) -> list[VectorMatch]:
        filters = [{"term": {"kind": kind.value}}] if kind is not None else []
        return self._matches(generation, vector, filters, limit)

    def score_ids(
        self, generation: str, vector: list[float], ids: Sequence[str]
    ) -> list[VectorMatch]:
        return self._matches(generation, vector, [{"terms": {"chunk_id": list(ids)}}], len(ids))

    def _matches(
        self, generation: str, vector: list[float], filters: list[dict[str, Any]], limit: int
    ) -> list[VectorMatch]:
        if not generation or limit <= 0:
            return []
        _validate_vector(vector, len(vector))
        query = {
            "size": limit,
            "_source": _HIT_FIELDS,
            "query": {
                "script_score": {
                    "query": {"bool": {"filter": [*self._scope(generation), *filters]}},
                    "script": {
                        "lang": "painless",
                        "source": (
                            "Math.max(0.0, 1.0 + cosineSimilarity(params.vector, doc['embedding']))"
                        ),
                        "params": {"vector": vector},
                    },
                }
            },
        }
        with self._client() as client:
            rows = self._search(client, query)
            if not rows and next(self._rows(client, generation, []), None) is None:
                raise RuntimeError("OpenSearch generation is missing; run index_repo with force.")
        return [
            VectorMatch(row["_source"]["chunk_id"], _hit(row["_source"], row["_score"] - 1.0))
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
                else (row["_id"] for row in self._rows(client, generation, []))
            )
            deleted = False
            for batch in batched(keys, _BATCH):
                self._bulk(client, "delete", [(key, None) for key in batch])
                deleted = True
            if deleted:
                self._refresh(client)
