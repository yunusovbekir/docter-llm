"""Settings service: persisted LLM configuration plus the keyring-backed API key."""

import asyncio
import logging
import time

from backend.config import Settings
from backend.llm import LLMGateway
from backend.models.settings import (
    ConnectionTestResult,
    LLMSettings,
    SettingsPatch,
    SettingsRead,
    SettingsUpdate,
)
from backend.persistence.settings import SettingsStore
from backend.services.secrets import ApiKeyStore

logger = logging.getLogger(__name__)


class SettingsService:
    """Reads, updates, and tests the application's LLM settings."""

    def __init__(self, store: SettingsStore, keys: ApiKeyStore) -> None:
        self._store = store
        self._keys = keys

    async def get(self) -> SettingsRead:
        """Return the current settings (defaults if never saved)."""
        return await self._to_read(await self._store.load())

    async def gateway(self, *, settings: LLMSettings | None = None) -> LLMGateway:
        """Build a gateway from a settings snapshot and the provider's keyring key."""
        snapshot = settings if settings is not None else await self._store.load()
        return LLMGateway(snapshot, await self._keys.get(snapshot.provider))

    async def update(self, data: SettingsUpdate) -> SettingsRead:
        """Apply the fields set in ``data`` and store or delete the API key."""
        row = await self._store.load()

        provider = data.provider if data.provider is not None else row.provider
        if data.api_key is not None:
            secret = data.api_key.get_secret_value()
            if secret:
                await self._keys.set(provider, secret)
            else:
                await self._keys.delete(provider)

        patch = SettingsPatch.model_validate(
            data.model_dump(exclude_unset=True, exclude={"api_key"})
        )
        row = await self._store.save(patch)
        logger.info("Settings updated (provider=%s, model=%s)", row.provider, row.model)
        return await self._to_read(row)

    async def test_connection(self) -> ConnectionTestResult:
        """Send a minimal completion with the saved settings and report the outcome."""
        row = await self._store.load()
        api_key = await self._keys.get(row.provider)

        import litellm  # imported lazily: the import is slow and only needed here

        started = time.perf_counter()
        try:
            async with asyncio.timeout(Settings.CONNECTION_TEST_TIMEOUT_S):
                await litellm.acompletion(
                    model=row.model,
                    custom_llm_provider=row.provider,
                    messages=[{"role": "user", "content": "ping"}],
                    max_tokens=1,
                    timeout=Settings.CONNECTION_TEST_TIMEOUT_S,
                    api_key=api_key,
                    base_url=row.base_url,
                )
        except TimeoutError:
            return ConnectionTestResult(
                ok=False,
                latency_ms=None,
                error=f"Timed out after {Settings.CONNECTION_TEST_TIMEOUT_S:g}s",
            )
        except Exception as exc:
            logger.info(
                "LLM connection test failed (provider=%s): %s", row.provider, type(exc).__name__
            )
            return ConnectionTestResult(
                ok=False, latency_ms=None, error=_safe_error_message(exc, api_key)
            )
        latency_ms = round((time.perf_counter() - started) * 1000)
        return ConnectionTestResult(ok=True, latency_ms=latency_ms, error=None)

    async def _to_read(self, row: LLMSettings) -> SettingsRead:
        return SettingsRead(
            provider=row.provider,
            model=row.model,
            base_url=row.base_url,
            embedding_model=row.embedding_model,
            temperature=row.temperature,
            max_agent_steps=row.max_agent_steps,
            has_api_key=await self._keys.has(row.provider),
        )


def _safe_error_message(exc: Exception, api_key: str | None) -> str:
    message = str(exc) or type(exc).__name__
    if api_key:
        message = message.replace(api_key, "***")
    return message[: Settings.MAX_ERROR_LENGTH]
