"""SQLModel adapters bound to a caller's database session."""

from sqlalchemy.exc import IntegrityError
from sqlmodel import col, select
from sqlmodel.ext.asyncio.session import AsyncSession

from backend.config import Settings
from backend.models.project import Project, ProjectRead
from backend.models.session import Session
from backend.models.settings import AppSettings, LLMSettings, SettingsPatch
from backend.persistence.projects import ProjectAlreadyExistsError
from backend.persistence.sessions import SessionNotFoundError, SessionWorktree


class SqlProjectStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(self, *, name: str, path: str, current_branch: str | None) -> ProjectRead:
        duplicate = f"A project is already registered at {path}"
        existing = await self._session.exec(select(Project).where(Project.path == path))
        if existing.first() is not None:
            raise ProjectAlreadyExistsError(duplicate)

        project = Project(name=name, path=path, current_branch=current_branch)
        self._session.add(project)
        try:
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise ProjectAlreadyExistsError(duplicate) from exc
        await self._session.refresh(project)
        return ProjectRead.model_validate(project)

    async def list_all(self) -> list[ProjectRead]:
        result = await self._session.exec(
            select(Project).order_by(col(Project.created_at), col(Project.id))
        )
        return [ProjectRead.model_validate(project) for project in result.all()]

    async def get(self, project_id: int) -> ProjectRead | None:
        project = await self._session.get(Project, project_id)
        return ProjectRead.model_validate(project) if project is not None else None

    async def delete(self, project_id: int) -> str | None:
        project = await self._session.get(Project, project_id)
        if project is None:
            return None
        path = project.path
        await self._session.delete(project)
        await self._session.commit()
        return path


class SqlSettingsStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def load(self) -> LLMSettings:
        row = await self._session.get(AppSettings, Settings.SETTINGS_ROW_ID)
        return LLMSettings.model_validate(row) if row is not None else LLMSettings()

    async def save(self, patch: SettingsPatch) -> LLMSettings:
        row = await self._session.get(AppSettings, Settings.SETTINGS_ROW_ID)
        if row is None:
            row = AppSettings()
            self._session.add(row)

        changes = patch.model_dump(include=set(SettingsPatch.model_fields), exclude_unset=True)
        for name, value in changes.items():
            setattr(row, name, value)
        await self._session.commit()
        await self._session.refresh(row)
        return LLMSettings.model_validate(row)


class SqlSessionRecords:
    """Use the existing SQL transaction for session records needed by adjacent domains."""

    def __init__(self, db: AsyncSession) -> None:
        self._db = db

    async def require_row(self, session_id: int) -> Session:
        row = await self._db.get(Session, session_id)
        if row is None:
            raise SessionNotFoundError(f"Session {session_id} not found")
        return row

    async def require(self, session_id: int) -> None:
        await self.require_row(session_id)

    async def project_id(self, session_id: int) -> int | None:
        row = await self._db.get(Session, session_id)
        return row.project_id if row is not None else None

    async def worktree(self, session_id: int) -> SessionWorktree:
        row = await self.require_row(session_id)
        return SessionWorktree(row.project_id, row.mode, row.branch_name)

    async def save_branch(self, session_id: int, branch: str) -> None:
        row = await self.require_row(session_id)
        row.branch_name = branch
        await self._db.commit()
