"""Exercise Azure AI Search REST requests without sending data to a service."""

import json
import re
from pathlib import Path
from typing import Any

import httpx
import pytest

from docter_contract import IndexRepoInput, SearchCodeInput, SearchHit, SymbolKind
from docter_mcp.config import Config
from docter_mcp.indexing import azure_search
from docter_mcp.indexing.azure_search import AzureSearchVectorStore
from docter_mcp.indexing.service import Embedder, index_repo, search_code
from docter_mcp.indexing.store import IndexStore
from docter_mcp.indexing.vectors import VectorChunk
from docter_mcp.sandbox import Sandbox

_ENDPOINT = "https://example.search.windows.net"
_KEY = "test-admin-key"


class MockSearch:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.probes: list[list[str]] = []
        self.hidden: set[str] = set()
        self.delay = self.never_visible = self.reject_upload = False

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["api-key"] == _KEY
        assert request.url.params["api-version"] == "2024-07-01"
        body = json.loads(request.content)
        if request.url.path == "/indexes/vectors/docs/index":
            result = []
            for doc in body["value"]:
                key = doc["key"]
                uploading = doc["@search.action"] == "upload"
                if uploading:
                    self.docs[key] = doc
                    if self.delay or self.never_visible:
                        self.hidden.add(key)
                else:
                    assert doc["@search.action"] == "delete"
                    self.docs.pop(key, None)
                result.append({"key": key, "status": not (uploading and self.reject_upload)})
            status = 207 if any(not entry["status"] for entry in result) else 200
            return httpx.Response(status, json={"value": result, "errorMessage": _KEY})
        assert request.url.path == "/indexes/vectors/docs/search"
        scope, *filters = body["filter"].split(" and ", 2)
        # Both dimensions of the scope must be present, on reads and readiness probes.
        assert re.fullmatch(r"repo_key eq '[a-f0-9]{64}'", scope)
        repo_key = scope.split("'")[1]
        assert filters[0].startswith("generation eq ")
        generation = filters[0].split("'")[1]
        rows = [
            row
            for row in self.docs.values()
            if row["repo_key"] == repo_key and row["generation"] == generation
        ]
        condition = filters[1] if len(filters) > 1 else ""
        if condition.startswith("ordinal ge"):
            start, end = map(int, re.findall(r"\d+", condition))
            rows = [row for row in rows if start <= row["ordinal"] < end]
        elif condition.startswith("ordinal gt"):
            rows = [row for row in rows if row["ordinal"] > int(condition.split()[-1])]
            assert body["orderby"] == "ordinal asc"
            rows.sort(key=lambda row: row["ordinal"])
        elif condition.startswith("kind eq"):
            rows = [row for row in rows if row["kind"] == condition.split("'")[1]]
        elif condition.startswith("search.in"):
            assert condition.startswith("search.in(chunk_ref, ")
            refs = condition.split("'")[1].split(",")
            rows = [row for row in rows if row["chunk_ref"] in refs]
        if "vectorQueries" in body:
            assert "search" not in body
            assert body["vectorFilterMode"] == "preFilter"
            assert body["vectorQueries"] == [
                {
                    "kind": "vector",
                    "fields": "embedding",
                    "vector": [1.0, 0.0],
                    "k": body["top"],
                    "exhaustive": True,
                }
            ]
            rows = [row for row in rows if row["key"] not in self.hidden]
            if body["select"] == "key":
                self.probes.append([row["key"] for row in rows])
                if self.delay:
                    self.hidden.clear()
        selected = body["select"].split(",")
        return httpx.Response(
            200,
            json={
                "value": [
                    {**{field: row[field] for field in selected}, "@search.score": 0.4}
                    for row in rows[: body["top"]]
                ]
            },
        )


@pytest.fixture
def azure(monkeypatch: pytest.MonkeyPatch) -> MockSearch:
    service = MockSearch()

    def client(store: AzureSearchVectorStore) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(service.handle), headers={"api-key": store._api_key}
        )

    monkeypatch.setattr(AzureSearchVectorStore, "_client", client)
    monkeypatch.setattr(azure_search, "_BATCH_SIZE", 1)
    monkeypatch.setattr(azure_search, "_POLL_INTERVAL", 0.0)
    return service


def _chunk(file: str, kind: SymbolKind = SymbolKind.FUNCTION) -> VectorChunk:
    return VectorChunk(
        f"{file}:a'b,c",
        SearchHit(file=file, kind=kind, start_line=1, end_line=2, snippet="source", score=0),
        [1.0, 0.0],
    )


@pytest.fixture
def config(tmp_path: Path) -> Config:
    return Config(
        index_dir=tmp_path / "index",
        index_vector_provider="azure_search",
        azure_search_endpoint=_ENDPOINT,
        azure_search_index="vectors",
        azure_search_api_key=_KEY,
    )


def test_azure_search_scopes_all_operations_and_polls_vectors(
    tmp_path: Path, azure: MockSearch
) -> None:
    a = AzureSearchVectorStore(tmp_path / "a", _ENDPOINT, "vectors", _KEY)
    b = AzureSearchVectorStore(tmp_path / "b", _ENDPOINT, "vectors", _KEY)
    first, second = _chunk("a.py"), _chunk("b.py", SymbolKind.CLASS)
    azure.delay = True
    a.stage("active", [first, second])
    assert [len(keys) for keys in azure.probes] == [0, 1, 1]
    a.stage("older", [_chunk("old.py")])
    b.stage("active", [_chunk("other.py")])
    assert len(azure.docs) == 4
    assert a.reuse("active", {"b.py", "other.py", "old.py"}) == [second]
    results = a.search("active", first.vector, SymbolKind.FUNCTION, 2)
    assert [(row.id, row.hit.score) for row in results] == [(first.id, -0.5)]
    assert [row.id for row in a.score_ids("active", first.vector, [second.id])] == [second.id]
    # Discard through a fresh instance, forcing a scoped and paginated lookup.
    AzureSearchVectorStore(tmp_path / "a", _ENDPOINT, "vectors", _KEY).discard("active")
    assert {row["file"] for row in azure.docs.values()} == {"old.py", "other.py"}


@pytest.mark.parametrize("failure", ["visibility", "partial_upload"])
def test_failed_azure_stage_preserves_published_generation(
    config: Config, repo: Path, azure: MockSearch, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    sandbox = Sandbox(repo, ())
    with IndexStore(sandbox, config, create=True) as store:
        old = _chunk("old.py")
        store.publish({}, [], [old], config.embedding_model)
        active = store.metadata.active_generation
        assert active is not None
        monkeypatch.setattr(azure_search, "_VISIBILITY_TIMEOUT", 0.0)
        azure.never_visible = failure == "visibility"
        azure.reject_upload = failure == "partial_upload"
        message = "did not become queryable" if failure == "visibility" else "did not accept"
        with pytest.raises(RuntimeError, match=message) as caught:
            store.publish({}, [], [_chunk("new.py")], config.embedding_model)
        assert _KEY not in str(caught.value)
        assert store.metadata.active_generation == active
        assert [row.hit.file for row in store.vectors.search(active.name, old.vector, None, 2)] == [
            "old.py"
        ]
        assert {row["generation"] for row in azure.docs.values()} == {active.name}


async def test_mcp_index_and_search_send_docter_embeddings(
    config: Config, repo: Path, azure: MockSearch, monkeypatch: pytest.MonkeyPatch
) -> None:
    (repo / "azure_example.py").write_text("def azure_example(): pass\n", encoding="utf-8")

    def documents(self: Embedder, texts: list[str]) -> list[list[float]]:
        return [[1.0, 0.0] for _ in texts]

    def query(self: Embedder, text: str) -> list[float]:
        assert text == "azure_example"
        return [1.0, 0.0]

    monkeypatch.setattr(Embedder, "documents", documents)
    monkeypatch.setattr(Embedder, "query", query)
    result = await index_repo(IndexRepoInput(repo=str(repo)), config)
    assert result.chunks == len(azure.docs) == len(azure.probes)
    assert all(row["embedding"] == [1.0, 0.0] for row in azure.docs.values())
    matches = search_code(SearchCodeInput(repo=str(repo), query="azure_example", k=1), config)
    assert matches.results[0].qualname == "azure_example"


def test_azure_config_rejects_missing_settings_and_redacts_key() -> None:
    env = {
        "DOCTER_INDEX_VECTOR_PROVIDER": "azure_search",
        "DOCTER_INDEX_VECTOR_URL": "postgresql://unused",
        "DOCTER_AZURE_SEARCH_ENDPOINT": _ENDPOINT,
        "DOCTER_AZURE_SEARCH_INDEX": "vectors",
    }
    with pytest.raises(ValueError, match="DOCTER_AZURE_SEARCH_API_KEY"):
        Config.from_env(env)
    config = Config.from_env({**env, "DOCTER_AZURE_SEARCH_API_KEY": _KEY})
    assert config.index_metadata_provider == "sqlite"
    assert _KEY not in repr(config)
