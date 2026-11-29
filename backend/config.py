"""Application settings loaded from the environment (prefix ``DOCTER_``)."""

import os
import re
import shlex
from functools import lru_cache
from pathlib import Path
from typing import Any, ClassVar, Literal

import anyio
from pydantic import AnyHttpUrl, Field, SecretStr, TypeAdapter, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

LogLevel = Literal["CRITICAL", "ERROR", "WARNING", "INFO", "DEBUG"]

_AWS_CREDENTIAL_ENV = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_SESSION_TOKEN",
    "AWS_SECURITY_TOKEN",
    "AWS_PROFILE",
    "AWS_DEFAULT_PROFILE",
    "AWS_CONFIG_FILE",
    "AWS_SHARED_CREDENTIALS_FILE",
    "AWS_ROLE_ARN",
    "AWS_ROLE_SESSION_NAME",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN",
    "AWS_CONTAINER_AUTHORIZATION_TOKEN_FILE",
    "AWS_EC2_METADATA_DISABLED",
    "AWS_REGION",
    "AWS_DEFAULT_REGION",
)


def _default_data_dir() -> Path:
    return Path.home() / ".docter"


def _default_database_url(data: dict[str, Any]) -> str:
    return f"sqlite+aiosqlite:///{Path(data['data_dir']) / 'docter.db'}"


class Settings(BaseSettings):
    """Runtime configuration for the Docter backend."""

    model_config = SettingsConfigDict(
        env_prefix="DOCTER_", extra="ignore", hide_input_in_errors=True
    )

    SETTINGS_ROW_ID: ClassVar[int] = 1
    DEFAULT_PROVIDER: ClassVar[str] = "openai"
    DEFAULT_MODEL: ClassVar[str] = "gpt-4o-mini"
    DEFAULT_EMBEDDING_MODEL: ClassVar[str] = "BAAI/bge-small-en-v1.5"
    DEFAULT_TEMPERATURE: ClassVar[float] = 0.2
    DEFAULT_MAX_AGENT_STEPS: ClassVar[int] = 25
    NON_NULLABLE_SETTINGS_FIELDS: ClassVar[tuple[str, ...]] = (
        "provider",
        "model",
        "embedding_model",
        "temperature",
        "max_agent_steps",
    )
    HTTP_URL: ClassVar[TypeAdapter[AnyHttpUrl]] = TypeAdapter(AnyHttpUrl)
    KEYRING_SERVICE: ClassVar[str] = "docter"
    CONNECTION_TEST_TIMEOUT_S: ClassVar[float] = 15.0
    MAX_ERROR_LENGTH: ClassVar[int] = 500
    DEFAULT_STARTUP_TIMEOUT_S: ClassVar[float] = 30.0
    DEFAULT_REQUEST_TIMEOUT_S: ClassVar[float] = 60.0
    LLM_RETRIES: ClassVar[int] = 2
    LLM_RETRY_BACKOFF_S: ClassVar[float] = 1.0
    INDEX_TIMEOUT_S: ClassVar[float] = 3600.0
    CHAT_EVENT_BUFFER_SIZE: ClassVar[int] = 100
    REQUEST_ID_PATTERN: ClassVar[str] = r"[A-Za-z0-9._-]{1,128}"
    SHUTDOWN_TIMEOUT_S: ClassVar[float] = 10.0
    GIT_RATIONALE_LENGTH: ClassVar[int] = 72
    CONNECTION_LOST_ERRORS: ClassVar[tuple[type[Exception], ...]] = (
        anyio.ClosedResourceError,
        anyio.BrokenResourceError,
        anyio.EndOfStream,
    )
    LOG_FORMAT: ClassVar[str] = "%(asctime)s %(levelname)-8s %(name)s: %(message)s"
    LOG_FILE_NAME: ClassVar[str] = "docter.log"
    HANDLER_MARKER: ClassVar[str] = "_docter_handler"
    MCP_SERVER_LOG_NAME: ClassVar[str] = "mcp-server.log"
    LOG_MAX_BYTES: ClassVar[int] = 5 * 1024 * 1024
    LOG_BACKUP_COUNT: ClassVar[int] = 3
    DIRTY_WARNING: ClassVar[str] = (
        "The working tree has uncommitted changes. Docter only commits to its own branch, "
        "but you may want to commit or stash these changes first."
    )

    data_dir: Path = Field(default_factory=_default_data_dir)
    database_url: str = Field(default_factory=_default_database_url, repr=False, exclude=True)
    host: str = "127.0.0.1"
    port: int = 8000
    log_level: LogLevel = "INFO"
    cors_origins: list[str] = ["http://localhost:5173"]
    frontend_dist_dir: Path = Path(__file__).resolve().parent.parent / "frontend" / "dist"
    mcp_command: str = "uv run docter-mcp"
    index_metadata_provider: Literal["sqlite", "postgres", "mongodb"] = "sqlite"
    index_vector_provider: Literal[
        "lancedb", "pgvector", "azure_search", "opensearch", "mongodb_atlas"
    ] = "lancedb"
    index_metadata_url: SecretStr | None = Field(default=None, repr=False, exclude=True)
    index_vector_url: SecretStr | None = Field(default=None, repr=False, exclude=True)
    azure_search_endpoint: SecretStr | None = Field(default=None, repr=False, exclude=True)
    azure_search_index: str | None = None
    azure_search_api_key: SecretStr | None = Field(default=None, repr=False, exclude=True)
    opensearch_endpoint: SecretStr | None = Field(default=None, repr=False, exclude=True)
    opensearch_region: str | None = None
    opensearch_index: str | None = None
    mongodb_vector_collection: str | None = None
    mongodb_vector_index: str | None = None

    @model_validator(mode="after")
    def _check_index_urls(self) -> "Settings":
        if self.index_metadata_provider == "postgres" and (
            self.index_metadata_url is None
            or not self.index_metadata_url.get_secret_value().startswith(
                ("postgresql://", "postgres://")
            )
        ):
            raise ValueError(
                "The postgres metadata provider requires DOCTER_INDEX_METADATA_URL "
                "with a postgresql:// or postgres:// scheme."
            )
        if self.index_metadata_provider == "mongodb" and (
            self.index_metadata_url is None
            or not self.index_metadata_url.get_secret_value().startswith(
                ("mongodb://", "mongodb+srv://")
            )
        ):
            raise ValueError(
                "The mongodb metadata provider requires DOCTER_INDEX_METADATA_URL "
                "with a mongodb:// or mongodb+srv:// scheme and a database name."
            )
        if self.index_vector_provider == "pgvector" and (
            self.index_vector_url is None
            or not self.index_vector_url.get_secret_value().startswith(
                ("postgresql://", "postgres://")
            )
        ):
            raise ValueError(
                "The pgvector provider requires DOCTER_INDEX_VECTOR_URL "
                "with a postgresql:// or postgres:// scheme."
            )
        if self.index_vector_provider == "azure_search" and not all(
            self._azure_search_env.values()
        ):
            raise ValueError(
                "The azure_search vector provider requires DOCTER_AZURE_SEARCH_ENDPOINT, "
                "DOCTER_AZURE_SEARCH_INDEX, and DOCTER_AZURE_SEARCH_API_KEY."
            )
        if self.index_vector_provider == "opensearch" and not all(self._opensearch_env.values()):
            raise ValueError(
                "The opensearch vector provider requires DOCTER_OPENSEARCH_ENDPOINT, "
                "DOCTER_OPENSEARCH_REGION, and DOCTER_OPENSEARCH_INDEX."
            )
        if self.index_vector_provider == "mongodb_atlas":
            if self.index_vector_url is None or not re.fullmatch(
                r"mongodb(?:\+srv)?://[^/?#\s]+/[^/?#\s]+(?:\?[^#]*)?",
                self.index_vector_url.get_secret_value(),
            ):
                raise ValueError(
                    "The mongodb_atlas provider requires DOCTER_INDEX_VECTOR_URL "
                    "with a mongodb:// or mongodb+srv:// scheme and a database name."
                )
            if not self.mongodb_vector_collection or not self.mongodb_vector_index:
                raise ValueError(
                    "The mongodb_atlas provider requires DOCTER_MONGODB_VECTOR_COLLECTION "
                    "and DOCTER_MONGODB_VECTOR_INDEX."
                )
        return self

    @field_validator("data_dir", "frontend_dist_dir", mode="after")
    @classmethod
    def _expand_path(cls, value: Path) -> Path:
        return value.expanduser().resolve()

    @field_validator("database_url")
    @classmethod
    def _check_database_url(cls, value: str) -> str:
        try:
            driver = make_url(value).drivername
        except (ArgumentError, ValueError):
            raise ValueError("must be a valid async SQLAlchemy database URL") from None
        if driver not in {"sqlite+aiosqlite", "postgresql+psycopg"}:
            raise ValueError("must use sqlite+aiosqlite or postgresql+psycopg")
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def _upper_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("mcp_command", mode="after")
    @classmethod
    def _check_mcp_command(cls, value: str) -> str:
        if not shlex.split(value):
            raise ValueError("must not be empty")
        return value

    @property
    def mcp_command_args(self) -> list[str]:
        """The MCP server command split into program and arguments (shell-style quoting)."""
        return shlex.split(self.mcp_command)

    @property
    def _azure_search_env(self) -> dict[str, str]:
        return {
            "DOCTER_AZURE_SEARCH_ENDPOINT": (
                self.azure_search_endpoint.get_secret_value() if self.azure_search_endpoint else ""
            ),
            "DOCTER_AZURE_SEARCH_INDEX": self.azure_search_index or "",
            "DOCTER_AZURE_SEARCH_API_KEY": (
                self.azure_search_api_key.get_secret_value() if self.azure_search_api_key else ""
            ),
        }

    @property
    def _opensearch_env(self) -> dict[str, str]:
        return {
            "DOCTER_OPENSEARCH_ENDPOINT": (
                self.opensearch_endpoint.get_secret_value() if self.opensearch_endpoint else ""
            ),
            "DOCTER_OPENSEARCH_REGION": self.opensearch_region or "",
            "DOCTER_OPENSEARCH_INDEX": self.opensearch_index or "",
        }

    @property
    def mcp_env(self) -> dict[str, str]:
        """Additional environment variables explicitly forwarded to the MCP process."""
        env: dict[str, str] = {
            "DOCTER_INDEX_METADATA_PROVIDER": self.index_metadata_provider,
            "DOCTER_INDEX_VECTOR_PROVIDER": self.index_vector_provider,
        }
        if self.index_metadata_provider != "sqlite" and self.index_metadata_url is not None:
            env["DOCTER_INDEX_METADATA_URL"] = self.index_metadata_url.get_secret_value()
        if (
            self.index_vector_provider in {"pgvector", "mongodb_atlas"}
            and self.index_vector_url is not None
        ):
            env["DOCTER_INDEX_VECTOR_URL"] = self.index_vector_url.get_secret_value()
        if self.index_vector_provider == "mongodb_atlas":
            env["DOCTER_MONGODB_VECTOR_COLLECTION"] = self.mongodb_vector_collection or ""
            env["DOCTER_MONGODB_VECTOR_INDEX"] = self.mongodb_vector_index or ""
        if self.index_vector_provider == "azure_search":
            env.update(self._azure_search_env)
        if self.index_vector_provider == "opensearch":
            env.update(self._opensearch_env)
            env.update(
                {name: os.environ[name] for name in _AWS_CREDENTIAL_ENV if name in os.environ}
            )
        return env

    @property
    def db_path(self) -> Path:
        """Path of the default SQLite database file."""
        return self.data_dir / "docter.db"

    @property
    def index_dir(self) -> Path:
        """Directory holding vector indexes."""
        return self.data_dir / "index"

    @property
    def worktrees_dir(self) -> Path:
        """Directory holding git worktrees for sessions."""
        return self.data_dir / "worktrees"

    @property
    def logs_dir(self) -> Path:
        """Directory holding log files."""
        return self.data_dir / "logs"

    def ensure_dirs(self) -> None:
        """Create the data directory and all derived directories if missing."""
        for directory in (self.data_dir, self.index_dir, self.worktrees_dir, self.logs_dir):
            directory.mkdir(parents=True, exist_ok=True)


@lru_cache
def get_settings() -> Settings:
    """Return the process-wide settings instance."""
    return Settings()
