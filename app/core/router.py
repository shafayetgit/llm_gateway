import asyncio
import time
from weakref import WeakValueDictionary

from fastapi import HTTPException, status
from sqlalchemy import select

from app.providers.sentence_transformer import SentenceTransformerProvider
from app.core.db import AsyncSessionLocal
from app.models.model_config import ModelConfig
from app.providers.base import BaseLLMProvider
from app.providers.google import GoogleProvider
from app.providers.numes import NumesProvider
from app.providers.ollama import OllamaProvider
from app.providers.openai_provider import OpenAIProvider
from app.providers.tokenharbor import TokenHarborProvider


class ModelRouter:
    def __init__(self, ttl_seconds: float = 60.0) -> None:
        self.providers: dict[str, BaseLLMProvider] = {
            "ollama": OllamaProvider(),
            "google": GoogleProvider(),
            "numes": NumesProvider(),
            "openai": OpenAIProvider(),
            "tokenharbor": TokenHarborProvider(),
            "sentence_transformer": SentenceTransformerProvider(),
        }
        self.ttl = ttl_seconds
        # In-memory cache: model_name -> (provider_key, expiration_timestamp)
        self._cache: dict[str, tuple[str, float]] = {}
        # Per-model lock to coalesce concurrent cache misses (prevents DB pool stampedes)
        self._locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    async def get_provider(self, model_name: str) -> BaseLLMProvider:
        now = time.monotonic()

        # 1. Fast path: check in-memory cache for an unexpired entry
        cached = self._cache.get(model_name)
        if cached is not None:
            provider_key, expires_at = cached
            if now < expires_at:
                return self.providers[provider_key]

        # 2. Coalesce concurrent cache misses per model
        lock = self._locks.get(model_name)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[model_name] = lock

        async with lock:
            now = time.monotonic()
            cached = self._cache.get(model_name)
            if cached is not None:
                provider_key, expires_at = cached
                if now < expires_at:
                    return self.providers[provider_key]
                del self._cache[model_name]

            # 3. Query PostgreSQL for active model configuration
            async with AsyncSessionLocal() as session:
                result = await session.execute(
                    select(ModelConfig).where(
                        ModelConfig.name == model_name,
                        ModelConfig.is_active == True,
                    )
                )
                config = result.scalar_one_or_none()

            if not config:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail=f"Model '{model_name}' is not found or inactive.",
                )

            provider = self.providers.get(config.provider)
            if not provider:
                raise HTTPException(
                    status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                    detail=f"Provider '{config.provider}' configured for model '{model_name}' is not supported.",
                )

            # 4. Cache the resolved provider
            self._cache[model_name] = (config.provider, time.monotonic() + self.ttl)
            return provider


model_router = ModelRouter()