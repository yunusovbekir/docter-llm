import pytest
from pydantic import SecretStr

from backend.models.settings import LLMSettings, SettingsPatch, SettingsUpdate
from backend.services.secrets import ApiKeyStore
from backend.services.settings import SettingsService


class RecordingSettingsStore:
    def __init__(self) -> None:
        self.saved: list[SettingsPatch] = []

    async def load(self) -> LLMSettings:
        return LLMSettings(provider="openai", base_url="https://provider.example")

    async def save(self, patch: SettingsPatch) -> LLMSettings:
        self.saved.append(patch)
        return LLMSettings(provider="openai", base_url=None)


async def test_settings_service_only_passes_non_secret_fields_to_store() -> None:
    store = RecordingSettingsStore()
    keys = ApiKeyStore()
    service = SettingsService(store, keys)

    result = await service.update(SettingsUpdate(base_url=None, api_key=SecretStr("test-key")))

    assert [patch.model_dump(exclude_unset=True) for patch in store.saved] == [{"base_url": None}]
    assert result.has_api_key
    assert await keys.get("openai") == "test-key"


async def test_settings_service_propagates_store_failure(monkeypatch: pytest.MonkeyPatch) -> None:
    store = RecordingSettingsStore()

    async def fail() -> LLMSettings:
        raise RuntimeError("store unavailable")

    monkeypatch.setattr(store, "load", fail)
    service = SettingsService(store, ApiKeyStore())
    with pytest.raises(RuntimeError, match="store unavailable"):
        await service.get()
