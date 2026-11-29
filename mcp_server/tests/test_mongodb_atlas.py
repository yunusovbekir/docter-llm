"""Atlas vector adapter checks without a cloud connection."""

import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from docter_contract import SearchHit, SymbolKind
from docter_mcp.config import Config
from docter_mcp.indexing.store import IndexStore
from docter_mcp.indexing.vectors import VectorChunk, create_vector_store
from docter_mcp.sandbox import Sandbox

_ENV = {
    "DOCTER_INDEX_VECTOR_PROVIDER": "mongodb_atlas",
    "DOCTER_INDEX_VECTOR_URL": "mongodb://user:test-password@atlas.example/test_db",
    "DOCTER_MONGODB_VECTOR_COLLECTION": "vectors",
    "DOCTER_MONGODB_VECTOR_INDEX": "vector_search",
}


def test_atlas_vector_config_does_not_infer_metadata_or_vector_url() -> None:
    config = Config.from_env(_ENV)
    assert config.index_metadata_provider == "sqlite"
    assert config.index_metadata_url is None
    assert "test-password" not in repr(config)
    with pytest.raises(ValueError, match="DOCTER_INDEX_VECTOR_URL") as caught:
        Config.from_env({**_ENV, "DOCTER_INDEX_VECTOR_URL": "mongodb://u:test-password@host/"})
    assert "test-password" not in str(caught.value)
    with pytest.raises(ValueError, match="DOCTER_INDEX_VECTOR_URL"):
        Config.from_env(
            {
                **{key: val for key, val in _ENV.items() if key != "DOCTER_INDEX_VECTOR_URL"},
                "DOCTER_INDEX_METADATA_PROVIDER": "mongodb",
                "DOCTER_INDEX_METADATA_URL": _ENV["DOCTER_INDEX_VECTOR_URL"],
            }
        )


def _cursor(rows: list[dict[str, object]]) -> MagicMock:
    cursor = MagicMock()
    cursor.__enter__.return_value = iter(rows)
    return cursor


@pytest.fixture
def atlas(monkeypatch: pytest.MonkeyPatch) -> tuple[MagicMock, MagicMock, dict[str, object]]:
    pytest.importorskip("pymongo")
    from docter_mcp.indexing import mongodb_atlas

    definition = json.loads(
        (Path(__file__).resolve().parents[1] / "mongodb-vector-index.json").read_text()
    )
    definition["fields"][0]["numDimensions"] = 2
    index: dict[str, object] = {
        "type": "vectorSearch",
        "status": "READY",
        "queryable": True,
        "latestDefinition": definition,
    }
    client, collection = MagicMock(), MagicMock()
    client.get_default_database.return_value.__getitem__.return_value = collection
    collection.list_search_indexes.side_effect = lambda name: _cursor([index])
    collection.find_one.return_value = {"_id": "row"}
    collection.count_documents.return_value = 0
    monkeypatch.setattr(mongodb_atlas, "MongoClient", lambda *args, **kwargs: client)
    monkeypatch.setattr(mongodb_atlas, "_POLL_INTERVAL", 0)
    return client, collection, index


@pytest.fixture
def chunk() -> VectorChunk:
    return VectorChunk(
        "a.py:a.target",
        SearchHit(
            file="a.py",
            qualname="a.target",
            kind=SymbolKind.FUNCTION,
            start_line=1,
            end_line=2,
            snippet="def target(): pass",
            score=0,
        ),
        [1.0, 0.0],
    )


def test_atlas_stage_reuse_and_prefiltered_cosine(
    atlas: tuple[MagicMock, MagicMock, dict[str, object]], chunk: VectorChunk, tmp_path: Path
) -> None:
    _, collection, _ = atlas
    config = Config.from_env(_ENV)
    store = create_vector_store(
        config.index_vector_provider,
        tmp_path / "vectors",
        url=config.index_vector_url,
        mongodb_collection=config.mongodb_vector_collection,
        mongodb_index=config.mongodb_vector_index,
    )
    collection.aggregate.side_effect = [_cursor([]), _cursor([{"ordinal": 0}])]
    store.stage("gen", [chunk])
    row = collection.insert_many.call_args.args[0][0]
    scope = {"repo_key": row["repo_key"], "generation": "gen"}
    probe = collection.aggregate.call_args.args[0][0]["$vectorSearch"]
    assert probe["filter"] == {**scope, "ordinal": {"$gte": 0, "$lt": 1}}
    assert collection.aggregate.call_count == 2

    collection.find.return_value = [row]
    assert store.reuse("gen", {"a.py"}) == [chunk]
    assert collection.find.call_args.args[0] == {**scope, "file": {"$in": ["a.py"]}}

    # The lexical candidate need not have appeared in the semantic top hits.
    collection.aggregate.side_effect = [_cursor([]), _cursor([{**row, "score": 0.25}])]
    assert store.search("gen", [0.0, 1.0], SymbolKind.CLASS, 1) == []
    assert collection.aggregate.call_args.args[0][0]["$vectorSearch"]["filter"] == {
        **scope,
        "kind": SymbolKind.CLASS.value,
    }
    matches = store.score_ids("gen", [0.0, 1.0], [chunk.id])
    assert [(match.id, match.hit.score) for match in matches] == [(chunk.id, -0.5)]
    assert collection.aggregate.call_args.args[0][0] == {
        "$vectorSearch": {
            "index": "vector_search",
            "path": "embedding",
            "queryVector": [0.0, 1.0],
            "exact": True,
            "limit": 1,
            "filter": {**scope, "id": {"$in": [chunk.id]}},
        }
    }
    store.discard("gen")
    assert collection.delete_many.call_args.args[0] == scope


def test_atlas_failed_refresh_preserves_published_generation(
    atlas: tuple[MagicMock, MagicMock, dict[str, object]],
    chunk: VectorChunk,
    repo: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, collection, index = atlas
    from docter_mcp.indexing import mongodb_atlas

    config = Config.from_env({**_ENV, "DOCTER_INDEX_DIR": str(tmp_path / "atlas")})
    sandbox = Sandbox(repo, ())
    collection.aggregate.return_value = _cursor([{"ordinal": 0}])
    with IndexStore(sandbox, config, create=True) as store:
        store.publish({"a.py": "old"}, [], [chunk], config.embedding_model)
        published = store.metadata.active_generation
        assert published is not None
        index["status"] = "BUILDING"
        with pytest.raises(RuntimeError, match="not ready"):
            store.publish({"a.py": "new"}, [], [chunk], config.embedding_model)
        collection.insert_many.assert_called_once()

        index["status"] = "READY"
        with pytest.raises(ValueError, match="embedding dimension mismatch"):
            store.publish(
                {"a.py": "new"},
                [],
                [VectorChunk(chunk.id, chunk.hit, [1.0])],
                config.embedding_model,
            )
        collection.insert_many.assert_called_once()

        # A document is visible, but not the complete generation.
        clock = iter([0.0, 0.0, 31.0, 31.0])
        monkeypatch.setattr(mongodb_atlas, "time", MagicMock(monotonic=lambda: next(clock)))
        with pytest.raises(RuntimeError, match="did not become queryable"):
            store.publish({"a.py": "new"}, [], [chunk, chunk], config.embedding_model)
        assert collection.aggregate.call_args.args[0][0]["$vectorSearch"]["limit"] == 2
        staged = collection.insert_many.call_args.args[0][0]
        assert staged["generation"] != published.name
        assert collection.delete_many.call_args.args[0] == {
            "generation": staged["generation"],
            "repo_key": staged["repo_key"],
        }

    with IndexStore(sandbox, config) as reader:
        assert reader.metadata.active_generation == published
        assert reader.metadata.file_hashes() == {"a.py": "old"}


def test_atlas_propagates_provider_failures_without_credentials(
    atlas: tuple[MagicMock, MagicMock, dict[str, object]], repo: Path, tmp_path: Path
) -> None:
    _, collection, _ = atlas
    from pymongo.errors import OperationFailure

    config = Config.from_env({**_ENV, "DOCTER_INDEX_DIR": str(tmp_path / "atlas")})
    collection.aggregate.side_effect = OperationFailure(_ENV["DOCTER_INDEX_VECTOR_URL"])
    with (
        IndexStore(Sandbox(repo, ()), config, create=True) as store,
        pytest.raises(RuntimeError, match="MongoDB Atlas Vector Search failed") as caught,
    ):
        store.vectors.search("gen", [1.0, 0.0], None, 1)
    assert "test-password" not in str(caught.value)
    assert caught.value.__suppress_context__


def test_atlas_distinguishes_empty_matches_from_missing_or_invisible_vectors(
    atlas: tuple[MagicMock, MagicMock, dict[str, object]], repo: Path, tmp_path: Path
) -> None:
    _, collection, _ = atlas
    collection.aggregate.side_effect = lambda pipeline: _cursor([])
    config = Config.from_env({**_ENV, "DOCTER_INDEX_DIR": str(tmp_path / "atlas")})
    with IndexStore(Sandbox(repo, ()), config, create=True) as store:
        assert store.vectors.search("gen", [1.0, 0.0], SymbolKind.FUNCTION, 1) == []
        collection.count_documents.return_value = 1
        with pytest.raises(RuntimeError, match="not fully queryable"):
            store.vectors.search("gen", [1.0, 0.0], SymbolKind.FUNCTION, 1)
        collection.find_one.return_value = None
        with pytest.raises(RuntimeError, match="generation is missing"):
            store.vectors.reuse("gen", {"a.py"})
        with pytest.raises(RuntimeError, match="generation is missing"):
            store.vectors.search("gen", [1.0, 0.0], None, 1)
