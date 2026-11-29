"""Persistence contract for non-secret LLM settings."""

from typing import Protocol

from backend.models.settings import LLMSettings, SettingsPatch


class SettingsStore(Protocol):
    async def load(self) -> LLMSettings:
        """Return the saved settings or defaults if no row has been saved."""
        ...

    async def save(self, patch: SettingsPatch) -> LLMSettings:
        """Persist only the supplied fields and return the resulting settings."""
        ...
