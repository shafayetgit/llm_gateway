from collections.abc import AsyncGenerator
from typing import Any

import httpx
from fastapi import HTTPException, status

from .base import BaseLLMProvider


class TokenHarborProvider(BaseLLMProvider):
    """TokenHarbor provider using its OpenAI-compatible gateway API."""

    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        from app.core.config import settings

        self.api_key = api_key
        self.base_url = (base_url or settings.tokenharbor_base_url).rstrip("/")
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=120.0)
        return self._client

    def _require_api_key(self) -> str:
        from app.core.config import settings

        raw_key = self.api_key if self.api_key is not None else settings.tokenharbor_api_key
        key = (raw_key or "").strip()
        if not key:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="TokenHarbor API key is not configured.",
            )
        return key

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._require_api_key()}"}

    async def chat_completion(
        self,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any] | AsyncGenerator[str]:
        headers = self._auth_headers()
        url = f"{self.base_url}/chat/completions"
        payload: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "temperature": temperature,
            "stream": stream,
        }
        if max_tokens is not None:
            payload["max_tokens"] = max_tokens
        if kwargs.get("tools"):
            payload["tools"] = kwargs["tools"]
        if kwargs.get("tool_choice") is not None:
            payload["tool_choice"] = kwargs["tool_choice"]

        if stream:
            request = self.client.build_request("POST", url, json=payload, headers=headers)
            try:
                response = await self.client.send(request, stream=True)
            except httpx.RequestError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"TokenHarbor API unreachable: {exc}",
                )

            if response.is_error:
                error_body = (await response.aread()).decode("utf-8", errors="replace")
                await response.aclose()
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"TokenHarbor error: {error_body}",
                )

            async def stream_generator() -> AsyncGenerator[str]:
                try:
                    async for chunk in response.aiter_text():
                        yield chunk
                finally:
                    await response.aclose()

            return stream_generator()

        try:
            response = await self.client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=exc.response.status_code,
                detail=f"TokenHarbor error: {exc.response.text}",
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"TokenHarbor API unreachable: {exc}",
            )

    async def create_embeddings(
        self,
        model: str,
        input_texts: Any,
        **kwargs: Any,
    ) -> dict[str, Any]:
        headers = self._auth_headers()
        items = input_texts if isinstance(input_texts, list) else [input_texts]
        if any(hasattr(item, "model_dump") or isinstance(item, dict) for item in items):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Model '{model}' via TokenHarbor OpenAI-compatible endpoint "
                    "does not support structured multimodal embedding inputs."
                ),
            )

        url = f"{self.base_url}/embeddings"
        payload: dict[str, Any] = {
            "model": model,
            "input": input_texts,
        }
        if kwargs.get("dimensions"):
            payload["dimensions"] = kwargs["dimensions"]
        if kwargs.get("encoding_format"):
            payload["encoding_format"] = kwargs["encoding_format"]

        try:
            response = await self.client.post(url, json=payload, headers=headers)
            response.raise_for_status()
            return response.json()
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=exc.response.status_code,
                detail=f"TokenHarbor embedding error: {exc.response.text}",
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"TokenHarbor API unreachable: {exc}",
            )
