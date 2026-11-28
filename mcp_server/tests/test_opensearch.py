"""Exercise the managed-domain protocol without accessing AWS."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest

from docter_contract import SearchHit, SymbolKind
from docter_mcp.config import Config
from docter_mcp.indexing import opensearch
from docter_mcp.indexing.opensearch import OpenSearchVectorStore
from docter_mcp.indexing.store import IndexStore
from docter_mcp.indexing.vectors import VectorChunk
from docter_mcp.sandbox import Sandbox

_ENDPOINT = "https://search-example.us-east-1.es.amazonaws.com"
_REGION = "us-east-1"
_INDEX = "vectors"
_SHARDS = {"_shards": {"failed": 0}}


class MockDomain:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}
        self.visible: dict[str, dict[str, Any]] = {}
        self.failure = ""

    def handle(self, request: httpx.Request) -> httpx.Response:
        assert request.method == "POST"
        assert request.headers["Authorization"] == "mock-signature"
        assert not request.url.query
        prefix, operation = request.url.path.rsplit("/", 1)
        assert prefix == f"/{_INDEX}"
        if operation == "_bulk":
            return self.bulk(request)
        if operation == "_refresh":
            self.visible = self.docs.copy()
            return httpx.Response(200, json=_SHARDS)
        body = json.loads(request.content)
        query = body["query"]
        if "script_score" in query:
            script = query["script_score"]["script"]
            assert script["lang"] == "painless"
            assert "1.0 + cosineSimilarity" in script["source"]
            assert script["params"]["vector"] == [1, 0]
            query = query["script_score"]["query"]
        filters = query["bool"]["filter"]
        assert set(filters[0]["term"]) == {"repo_key"}
        assert set(filters[1]["term"]) == {"generation"}
        docs = list(self.visible.items())
        for clause in filters:
            mode, fields = next(iter(clause.items()))
            field, value = next(iter(fields.items()))
            if mode == "terms":
                docs = [(key, doc) for key, doc in docs if doc[field] in value]
            else:
                docs = [(key, doc) for key, doc in docs if doc[field] == value]
        if operation == "_count":
            count = len(docs) if self.failure != "visibility" else 0
            return httpx.Response(200, json={**_SHARDS, "count": count})
        assert operation == "_search"
        if "sort" in body:
            docs.sort(key=lambda pair: pair[1]["ordinal"])
            after = body.get("search_after", [-1])[0]
            docs = [(key, doc) for key, doc in docs if doc["ordinal"] > after]
        return httpx.Response(
            200,
            json={
                **_SHARDS,
                "hits": {
                    "hits": [
                        {
                            "_id": key,
                            "_source": {field: doc[field] for field in body["_source"] or []},
                            "_score": 0.5,
                            "sort": [doc["ordinal"]],
                        }
                        for key, doc in docs[: body["size"]]
                    ]
                },
            },
        )

    def bulk(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Content-Type"] == "application/x-ndjson"
        assert request.content.endswith(b"\n")
        lines = iter(json.loads(line) for line in request.content.splitlines())
        items = []
        errors = False
        for entry in lines:
            action, detail = next(iter(entry.items()))
            key = detail["_id"]
            if action == "delete":
                existed = self.docs.pop(key, None) is not None
                result = {"status": 200} if existed else {"status": 404, "result": "not_found"}
            else:
                assert action == "create"
                doc = next(lines)
                if self.failure == "http":
                    return httpx.Response(503, text="sensitive upstream message")
                if self.failure == "partial" and doc["ordinal"] == 1:
                    errors = True
                    result = {"status": 400, "error": "sensitive upstream message"}
                else:
                    self.docs[key] = doc
                    result = {"status": 201}
            items.append({action: {"_id": key, **result}})
        if self.failure == "missing_ack" and action == "create":
            items.pop()
        return httpx.Response(200, json={"errors": errors, "items": items})


@pytest.fixture
def domain(monkeypatch: pytest.MonkeyPatch) -> MockDomain:
    mock = MockDomain()

    def signer(region: str) -> opensearch._Signer:
        assert region == _REGION

        def sign(url: str, data: bytes, content_type: str) -> dict[str, str]:
            assert url.startswith(f"{_ENDPOINT}/{_INDEX}/_")
            return {"Authorization": "mock-signature", "Content-Type": content_type}

        return sign

    monkeypatch.setattr(opensearch, "_aws_signer", signer)
    monkeypatch.setattr(
        OpenSearchVectorStore,
        "_client",
        lambda self: httpx.Client(transport=httpx.MockTransport(mock.handle)),
    )
    return mock


def _chunk(file: str, kind: SymbolKind = SymbolKind.FUNCTION) -> VectorChunk:
    return VectorChunk(
        f"{file}:a'b,c",
        SearchHit(file=file, kind=kind, start_line=1, end_line=2, snippet="source", score=0),
        [1.0, 0.0],
    )


def test_managed_domain_filters_scores_reuse_and_discard(
    tmp_path: Path, domain: MockDomain, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(opensearch, "_BATCH", 1)
    a = OpenSearchVectorStore(tmp_path / "a", _ENDPOINT, _REGION, _INDEX)
    b = OpenSearchVectorStore(tmp_path / "b", _ENDPOINT, _REGION, _INDEX)
    first, second = _chunk("a.py"), _chunk("b.py", SymbolKind.CLASS)
    a.stage("active", [first, second])
    a.stage("older", [_chunk("old.py")])
    b.stage("active", [_chunk("other.py")])
    assert len(domain.docs) == 4
    assert a.reuse("active", {"b.py", "other.py", "old.py"}) == [second]
    matches = a.search("active", first.vector, SymbolKind.FUNCTION, 3)
    assert [(match.id, match.hit.score) for match in matches] == [(first.id, -0.5)]
    assert [match.id for match in a.score_ids("active", first.vector, [second.id])] == [second.id]
    OpenSearchVectorStore(tmp_path / "a", _ENDPOINT, _REGION, _INDEX).discard("active")
    assert {doc["file"] for doc in domain.visible.values()} == {"old.py", "other.py"}


@pytest.mark.parametrize("failure", ["http", "partial", "missing_ack", "visibility"])
def test_failed_bulk_does_not_publish(
    tmp_path: Path, repo: Path, domain: MockDomain, failure: str
) -> None:
    config = Config(
        index_dir=tmp_path / "index",
        index_vector_provider="opensearch",
        opensearch_endpoint=_ENDPOINT,
        opensearch_region=_REGION,
        opensearch_index=_INDEX,
    )
    with IndexStore(Sandbox(repo), config, create=True) as store:
        old = _chunk("old.py")
        store.publish({}, [], [old], config.embedding_model)
        active = store.metadata.active_generation
        assert active is not None
        domain.failure = failure
        with pytest.raises(RuntimeError, match=r"OpenSearch (bulk|_bulk|staged)") as caught:
            store.publish({}, [], [_chunk("new.py"), _chunk("another.py")], config.embedding_model)
        assert "sensitive upstream message" not in str(caught.value)
        assert store.metadata.active_generation == active
        assert [row.id for row in store.vectors.search(active.name, old.vector, None, 2)] == [
            old.id
        ]
        assert {doc["generation"] for doc in domain.docs.values()} == {active.name}


def test_sigv4_uses_default_chain_and_managed_service(monkeypatch: pytest.MonkeyPatch) -> None:
    pytest.importorskip("botocore")
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "fake-access-key")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "fake-secret-key")
    monkeypatch.setenv("AWS_SESSION_TOKEN", "fake-session-token")
    sign = opensearch._aws_signer(_REGION)
    headers = sign(f"{_ENDPOINT}/{_INDEX}/_bulk", b"{}\n", "application/x-ndjson")
    assert headers["X-Amz-Security-Token"] == "fake-session-token"
    assert "/us-east-1/es/aws4_request" in headers["Authorization"]
    assert "fake-secret-key" not in headers["Authorization"]


def test_opensearch_config_rejects_serverless_and_does_not_use_pgvector_url() -> None:
    env = {
        "DOCTER_INDEX_VECTOR_PROVIDER": "opensearch",
        "DOCTER_OPENSEARCH_REGION": _REGION,
        "DOCTER_OPENSEARCH_INDEX": _INDEX,
        "DOCTER_INDEX_VECTOR_URL": "postgresql://unused",
    }
    with pytest.raises(ValueError, match="DOCTER_OPENSEARCH_ENDPOINT"):
        Config.from_env(env)
    with pytest.raises(ValueError, match="Serverless"):
        Config.from_env(
            {**env, "DOCTER_OPENSEARCH_ENDPOINT": "https://id.us-east-1.aoss.amazonaws.com"}
        )
