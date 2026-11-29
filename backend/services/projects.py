"""Project service: register, list, and remove local git repositories."""

import asyncio
import logging
from collections.abc import Sequence
from pathlib import Path

from backend.config import Settings
from backend.errors import DocterError
from backend.git.repository import RepositoryInfo, inspect_repository
from backend.models.project import ProjectCreated, ProjectRead
from backend.persistence.projects import ProjectStore

logger = logging.getLogger(__name__)


class InvalidProjectPathError(DocterError):
    """The submitted path is not usable (e.g. not absolute)."""

    code = "invalid_path"


class ProjectPathNotFoundError(DocterError):
    """The submitted path does not exist."""

    code = "path_not_found"


class ProjectPathNotDirectoryError(DocterError):
    """The submitted path is not a directory."""

    code = "not_a_directory"


class ProjectNotFoundError(DocterError):
    """No project has the requested id."""

    status_code = 404
    code = "project_not_found"


class ProjectService:
    """Manages registered projects. Never modifies files in the repositories."""

    def __init__(self, store: ProjectStore) -> None:
        self._store = store

    async def create(self, raw_path: str) -> ProjectCreated:
        """Validate ``raw_path`` as a git repository root and register it."""
        info = await asyncio.to_thread(_inspect_path, raw_path)
        path = str(info.root)

        project = await self._store.create(
            name=info.root.name or path, path=path, current_branch=info.current_branch
        )
        logger.info("Registered project %s at %s", project.id, path)

        return ProjectCreated(
            **project.model_dump(),
            is_dirty=info.is_dirty,
            warnings=[Settings.DIRTY_WARNING] if info.is_dirty else [],
        )

    async def list_all(self) -> Sequence[ProjectRead]:
        """Return all projects, oldest first."""
        return await self._store.list_all()

    async def get(self, project_id: int) -> ProjectRead:
        """Return the project with ``project_id``."""
        project = await self._store.get(project_id)
        if project is None:
            raise ProjectNotFoundError(f"Project {project_id} not found")
        return project

    async def delete(self, project_id: int) -> None:
        """Remove the project record. Files on disk are never touched."""
        path = await self._store.delete(project_id)
        if path is None:
            raise ProjectNotFoundError(f"Project {project_id} not found")
        logger.info("Removed project %s (%s)", project_id, path)


def _inspect_path(raw_path: str) -> RepositoryInfo:
    return inspect_repository(_resolve_directory(raw_path))


def _resolve_directory(raw_path: str) -> Path:
    candidate = Path(raw_path).expanduser()
    if not candidate.is_absolute():
        raise InvalidProjectPathError(f"Path must be absolute: {raw_path}")
    try:
        resolved = candidate.resolve(strict=True)
    except (OSError, ValueError) as exc:
        raise ProjectPathNotFoundError(f"Path does not exist: {raw_path}") from exc
    if not resolved.is_dir():
        raise ProjectPathNotDirectoryError(f"Path is not a directory: {raw_path}")
    return resolved
