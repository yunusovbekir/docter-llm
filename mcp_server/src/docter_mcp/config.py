"""Environment configuration for the Docter MCP server."""

import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import ClassVar

from docter_contract import ToolName


def validate_mongodb_vector_settings(
    url: str | None, collection: str | None, index: str | None
) -> None:
    if not url or not re.fullmatch(r"mongodb(?:\+srv)?://[^/?#\s]+/[^/?#\s]+(?:\?[^#]*)?", url):
        raise ValueError(
            "The mongodb_atlas provider requires DOCTER_INDEX_VECTOR_URL "
            "with a mongodb:// or mongodb+srv:// scheme and a database name."
        )
    if (
        not collection
        or collection.startswith("system.")
        or not re.fullmatch(r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*", collection)
        or collection in {"docter_index_manifest", "docter_index_files", "docter_index_symbols"}
    ):
        raise ValueError("DOCTER_MONGODB_VECTOR_COLLECTION must name a dedicated collection.")
    if not index or not re.fullmatch(r"[a-zA-Z0-9_-]+", index):
        raise ValueError("DOCTER_MONGODB_VECTOR_INDEX must name a Vector Search index.")


def validate_opensearch_settings(
    endpoint: str | None, region: str | None, index: str | None
) -> None:
    if not endpoint or not re.fullmatch(r"https://[a-zA-Z0-9.-]+/?", endpoint):
        raise ValueError("DOCTER_OPENSEARCH_ENDPOINT must be an HTTPS domain root URL.")
    if re.search(r"\.aoss\.amazonaws\.com(?:\.cn)?\.?/?$", endpoint, re.IGNORECASE):
        raise ValueError("OpenSearch Serverless is not supported; configure a managed domain.")
    if not region or not re.fullmatch(r"[a-z0-9]+(?:-[a-z0-9]+)+-\d+", region):
        raise ValueError("DOCTER_OPENSEARCH_REGION must be an AWS region.")
    if not index or not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,254}", index):
        raise ValueError("DOCTER_OPENSEARCH_INDEX must be a concrete lowercase index name.")


def validate_azure_search_settings(
    endpoint: str | None, index: str | None, api_key: str | None
) -> None:
    if not endpoint or not re.fullmatch(r"https://[a-zA-Z0-9.-]+/?", endpoint):
        raise ValueError("DOCTER_AZURE_SEARCH_ENDPOINT must be an HTTPS service root URL.")
    if not index or not re.fullmatch(r"[a-z0-9](?:[a-z0-9_-]{0,126}[a-z0-9])?", index):
        raise ValueError("DOCTER_AZURE_SEARCH_INDEX must be a valid Azure AI Search index name.")
    if not api_key or not re.fullmatch(r"[!-~]+", api_key):
        raise ValueError("DOCTER_AZURE_SEARCH_API_KEY must contain an Azure AI Search admin key.")


@dataclass(frozen=True, slots=True)
class Config:
    """Server settings; construction does not create directories or write files."""

    TOOL_NAMES: ClassVar[tuple[ToolName, ...]] = (
        ToolName.GET_SERVER_INFO,
        ToolName.INDEX_REPO,
        ToolName.SEARCH_CODE,
        ToolName.GET_SYMBOL,
        ToolName.READ_FILE,
        ToolName.LIST_DOC_FILES,
        ToolName.FIND_DOC_GAPS,
        ToolName.CHECK_DOC_DRIFT,
        ToolName.RUN_DOC_EXAMPLES,
        ToolName.PROPOSE_PATCH,
        ToolName.TRANSLATE_FILE,
    )
    EXAMPLE_TIMEOUT: ClassVar[int] = 20
    TRANSLATION_MAX_TOKENS: ClassVar[int] = 4096
    DEFAULT_STYLE_GUIDE: ClassVar[str] = """# Documentation style

Use the project's existing docstring convention and terminology.
Describe public parameters, return values, and directly raised exceptions.
Keep examples concise and accurate. Do not invent behavior or reference missing symbols.
"""

    index_dir: Path = Path.home() / ".docter" / "index"
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    allowed_roots: tuple[Path, ...] = ()
    allow_exec: bool = False
    index_metadata_provider: str = "sqlite"
    index_vector_provider: str = "lancedb"
    index_metadata_url: str | None = field(default=None, repr=False)
    index_vector_url: str | None = field(default=None, repr=False)
    azure_search_endpoint: str | None = field(default=None, repr=False)
    azure_search_index: str | None = None
    azure_search_api_key: str | None = field(default=None, repr=False)
    opensearch_endpoint: str | None = field(default=None, repr=False)
    opensearch_region: str | None = None
    opensearch_index: str | None = None
    mongodb_vector_collection: str | None = None
    mongodb_vector_index: str | None = None

    def __post_init__(self) -> None:
        if self.index_metadata_provider not in {"sqlite", "postgres", "mongodb"}:
            raise ValueError(
                f"Unsupported DOCTER_INDEX_METADATA_PROVIDER {self.index_metadata_provider!r}; "
                "expected 'sqlite', 'postgres', or 'mongodb'."
            )
        if self.index_metadata_provider == "postgres" and (
            not self.index_metadata_url
            or not self.index_metadata_url.startswith(("postgresql://", "postgres://"))
        ):
            raise ValueError(
                "The postgres metadata provider requires DOCTER_INDEX_METADATA_URL "
                "with a postgresql:// or postgres:// scheme."
            )
        if self.index_metadata_provider == "mongodb" and (
            not self.index_metadata_url
            or not self.index_metadata_url.startswith(("mongodb://", "mongodb+srv://"))
        ):
            raise ValueError(
                "The mongodb metadata provider requires DOCTER_INDEX_METADATA_URL "
                "with a mongodb:// or mongodb+srv:// scheme and a database name."
            )
        if self.index_vector_provider not in {
            "lancedb",
            "pgvector",
            "azure_search",
            "opensearch",
            "mongodb_atlas",
        }:
            raise ValueError(
                f"Unsupported DOCTER_INDEX_VECTOR_PROVIDER {self.index_vector_provider!r}; "
                "expected 'lancedb', 'pgvector', 'azure_search', 'opensearch', or 'mongodb_atlas'."
            )
        if self.index_vector_provider == "pgvector" and (
            not self.index_vector_url
            or not self.index_vector_url.startswith(("postgresql://", "postgres://"))
        ):
            raise ValueError(
                "The pgvector provider requires DOCTER_INDEX_VECTOR_URL "
                "with a postgresql:// or postgres:// scheme."
            )
        if self.index_vector_provider == "azure_search":
            validate_azure_search_settings(
                self.azure_search_endpoint, self.azure_search_index, self.azure_search_api_key
            )
        if self.index_vector_provider == "opensearch":
            validate_opensearch_settings(
                self.opensearch_endpoint, self.opensearch_region, self.opensearch_index
            )
        if self.index_vector_provider == "mongodb_atlas":
            validate_mongodb_vector_settings(
                self.index_vector_url, self.mongodb_vector_collection, self.mongodb_vector_index
            )

    @classmethod
    def from_env(cls, env: Mapping[str, str] | None = None) -> "Config":
        """Load environment settings and reject invalid values."""
        values = os.environ if env is None else env
        defaults = cls()
        flag = (
            values.get("DOCSMITH_ALLOW_EXEC", values.get("DOCTER_ALLOW_EXEC", "false"))
            .strip()
            .lower()
        )
        if flag not in {"true", "false", "1", "0"}:
            raise ValueError("DOCSMITH_ALLOW_EXEC/DOCTER_ALLOW_EXEC must be true, false, 1, or 0")
        roots_text = values.get("DOCTER_ALLOWED_ROOTS", "").strip()
        roots: list[Path] = []
        if roots_text:
            for item in roots_text.split(","):
                root = Path(item.strip()).expanduser()
                if not item.strip() or not root.is_absolute():
                    raise ValueError("DOCTER_ALLOWED_ROOTS must contain absolute paths")
                roots.append(root.resolve())
        index = values.get("DOCTER_INDEX_DIR", values.get("DOCSMITH_INDEX_DIR", "")).strip()
        model = values.get("DOCTER_EMBEDDING_MODEL", defaults.embedding_model).strip()
        if not model:
            raise ValueError("DOCTER_EMBEDDING_MODEL must not be empty")
        return cls(
            index_dir=Path(index).expanduser().resolve() if index else defaults.index_dir,
            embedding_model=model,
            allowed_roots=tuple(roots),
            allow_exec=flag in {"true", "1"},
            index_metadata_provider=values.get(
                "DOCTER_INDEX_METADATA_PROVIDER", defaults.index_metadata_provider
            ),
            index_vector_provider=values.get(
                "DOCTER_INDEX_VECTOR_PROVIDER", defaults.index_vector_provider
            ),
            index_metadata_url=values.get("DOCTER_INDEX_METADATA_URL"),
            index_vector_url=values.get("DOCTER_INDEX_VECTOR_URL"),
            azure_search_endpoint=values.get("DOCTER_AZURE_SEARCH_ENDPOINT"),
            azure_search_index=values.get("DOCTER_AZURE_SEARCH_INDEX"),
            azure_search_api_key=values.get("DOCTER_AZURE_SEARCH_API_KEY"),
            opensearch_endpoint=values.get("DOCTER_OPENSEARCH_ENDPOINT"),
            opensearch_region=values.get("DOCTER_OPENSEARCH_REGION"),
            opensearch_index=values.get("DOCTER_OPENSEARCH_INDEX"),
            mongodb_vector_collection=values.get("DOCTER_MONGODB_VECTOR_COLLECTION"),
            mongodb_vector_index=values.get("DOCTER_MONGODB_VECTOR_INDEX"),
        )
