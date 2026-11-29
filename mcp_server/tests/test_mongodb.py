"""Metadata adapter tests against an optional disposable MongoDB deployment."""

import os
from collections.abc import Iterator
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import pytest

from docter_contract import GetSymbolInput, IndexRepoInput, SearchCodeInput, SymbolKind
from docter_mcp.config import Config
from docter_mcp.indexing.metadata import (
    IndexGeneration,
    MetadataPublishUncertainError,
    create_index_metadata,
)
from docter_mcp.indexing.service import Embedder, get_symbol, index_repo, search_code
from docter_mcp.indexing.store import IndexStore
from docter_mcp.parsing.python import PythonParser
from docter_mcp.sandbox import Sandbox


@pytest.fixture
def mongo_url() -> Iterator[str]:
    url = os.getenv("DOCTER_TEST_MONGODB_URL")
    if not url:
        pytest.skip("set DOCTER_TEST_MONGODB_URL to a disposable MongoDB deployment")
    pymongo = pytest.importorskip("pymongo")
    name = f"docter_test_{uuid4().hex}"
    parsed = urlsplit(url)
    test_url = urlunsplit(parsed._replace(path=f"/{name}"))
    with pymongo.MongoClient(test_url, timeoutMS=5000) as client:
        try:
            yield test_url
        finally:
            client.drop_database(name)


def test_mongodb_snapshot_lookup_ranking_and_failed_stage(mongo_url: str, tmp_path: Path) -> None:
    writer = create_index_metadata("mongodb", tmp_path, url=mongo_url, index_key="repo")
    reader = create_index_metadata("mongodb", tmp_path, url=mongo_url, index_key="repo")
    other = create_index_metadata("mongodb", tmp_path, url=mongo_url, index_key="other")
    first = IndexGeneration("initial", "model", "1")
    z = PythonParser().parse("z.py", "def target(): pass\n").symbols
    a = PythonParser().parse("a.py", "def target(): pass\nclass Target: pass\n").symbols
    try:
        writer.publish(first, {"a.py": "aaa", "z.py": "zzz"}, [*z, *a])
        assert reader.active_generation == first
        assert reader.symbol_file("a.target") == "a.py"
        expected_names = {"a", "z", "z.target", "a.target", "a.Target"}
        assert reader.symbol_names() == expected_names
        assert reader.symbols_for_files({"z.py"}) == list(z)
        assert reader.lexical_candidates("target", SymbolKind.FUNCTION, 1) == ["a.py:a.target"]
        assert reader.lexical_candidates("z.target", None, 2) == ["z.py:z.target"]
        for literal in ("$folded", ".*", "%"):
            assert reader.lexical_candidates(literal, None, 10) == []
        assert other.active_generation is None
        other.publish(IndexGeneration("", "model", "1"), {"other.md": "other"}, [])
        assert other.file_hashes() == {"other.md": "other"}
        with pytest.raises(RuntimeError, match="MongoDB index metadata failed"):
            writer.publish(IndexGeneration("unpublished", "model", "1"), {"z.py": "new"}, [*z, *z])
        current = create_index_metadata("mongodb", tmp_path, url=mongo_url, index_key="repo")
        try:
            assert current.active_generation == first
            assert current.file_hashes() == {"a.py": "aaa", "z.py": "zzz"}
        finally:
            current.close()
        empty_vectors = IndexGeneration("", "model", "1")
        writer.publish(empty_vectors, {"empty.py": "before"}, [])
        writer.publish(empty_vectors, {"empty.py": "after"}, [])
        assert writer.file_hashes() == {"empty.py": "after"}
        assert reader.file_hashes() == {"a.py": "aaa", "z.py": "zzz"}
        assert reader.symbol_names() == expected_names
    finally:
        writer.close()
        reader.close()
        other.close()


async def test_mongodb_with_lancedb_and_uncertain_manifest(
    mongo_url: str, repo: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from pymongo.collation import Collation
    from pymongo.collection import Collection
    from pymongo.errors import AutoReconnect

    config = Config(
        index_dir=tmp_path / "index",
        index_metadata_provider="mongodb",
        index_metadata_url=mongo_url,
    )
    pending: list[str] = []

    def documents(self: Embedder, texts: list[str]) -> list[list[float]]:
        pending.extend(texts)
        return [[1.0, 0.0] for _ in texts]

    def query(self: Embedder, text: str) -> list[float]:
        return [1.0, 0.0]

    monkeypatch.setattr(Embedder, "documents", documents)
    monkeypatch.setattr(Embedder, "query", query)
    source = repo / "unique.py"
    source.write_text("def mongo_example(): return 'old'\n", encoding="utf-8")
    request = IndexRepoInput(repo=str(repo))
    search = SearchCodeInput(repo=str(repo), query="mongo_example", kind=SymbolKind.FUNCTION, k=1)
    assert (await index_repo(request, config)).chunks > 0
    assert search_code(search, config).results[0].qualname == "unique.mongo_example"
    symbol = GetSymbolInput(repo=str(repo), qualname="unique.mongo_example")
    assert "'old'" in get_symbol(symbol, config).source

    pending.clear()
    source.write_text("def mongo_example(): return 'new'\n", encoding="utf-8")
    real_replace = Collection.replace_one

    def lose_reply(
        self: Collection[dict[str, object]],
        filter: dict[str, str],
        replacement: dict[str, object],
        *,
        upsert: bool,
        collation: Collation,
    ) -> None:
        real_replace(self, filter, replacement, upsert=upsert, collation=collation)
        raise AutoReconnect("credentials must not appear")

    with monkeypatch.context() as patch:
        patch.setattr(Collection, "replace_one", lose_reply)
        with pytest.raises(
            MetadataPublishUncertainError, match="staged vectors retained"
        ) as caught:
            await index_repo(request, config)
        assert "credentials must not appear" not in str(caught.value)
    assert len(pending) == 2  # Module and function from the changed file only.
    assert "'new'" in search_code(search, config).results[0].snippet
    with IndexStore(Sandbox(repo), config) as store:
        assert not (store.path / "symbols.sqlite3").exists()
        assert (store.path / "vectors").is_dir()
    assert (await index_repo(request, config)).files_indexed == 0


def test_mongodb_settings_require_own_url_and_redact_it() -> None:
    env = {"DOCTER_INDEX_METADATA_PROVIDER": "mongodb", "DOCTER_INDEX_VECTOR_URL": "mongodb://x/db"}
    with pytest.raises(ValueError, match="requires DOCTER_INDEX_METADATA_URL"):
        Config.from_env(env)
    config = Config.from_env(
        {**env, "DOCTER_INDEX_METADATA_URL": "mongodb+srv://user:test-secret@example.com/docter"}
    )
    assert config.index_vector_provider == "lancedb"
    assert "test-secret" not in repr(config)
