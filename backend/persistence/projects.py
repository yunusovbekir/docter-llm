"""Persistence contract for project registration."""

from collections.abc import Sequence
from typing import Protocol

from backend.errors import DocterError
from backend.models.project import ProjectRead


class ProjectAlreadyExistsError(DocterError):
    """A project with the same resolved path is already registered."""

    status_code = 409
    code = "project_exists"


class ProjectStore(Protocol):
    async def create(self, *, name: str, path: str, current_branch: str | None) -> ProjectRead:
        """Register a project or raise ProjectAlreadyExistsError for a duplicate path."""
        ...

    async def list_all(self) -> Sequence[ProjectRead]:
        """Return projects ordered by creation time, then ID."""
        ...

    async def get(self, project_id: int) -> ProjectRead | None: ...

    async def delete(self, project_id: int) -> str | None:
        """Delete the record and return its path, or None if it did not exist."""
        ...
