from collections.abc import AsyncGenerator
from typing import Any

import httpx
from fastapi import HTTPException, status

from app.core import settings

from .base import BaseLLMProvider

_JSON_ONLY_TRANSCRIBE_PREFIXES = (
    "gpt-4o-mini-transcribe",
    "gpt-4o-transcribe",
    "gpt-transcribe",
)


def _is_json_only_transcribe_model(model: str) -> bool:
    clean = (model or "").strip().lower()
    return clean.startswith(_JSON_ONLY_TRANSCRIBE_PREFIXES)


def _is_gpt_transcribe_model(model: str) -> bool:
    return (model or "").strip().lower().startswith("gpt-transcribe")


class OpenAIProvider(BaseLLMProvider):
    """OpenAI provider supporting chat completions, embeddings, and audio STT."""

    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        self.api_key = api_key
        self.base_url = (base_url or settings.openai_base_url).rstrip("/")
        self._client: httpx.AsyncClient | None = None

    @property
    def client(self) -> httpx.AsyncClient:
        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=120.0)
        return self._client

    def _require_api_key(self) -> str:
        raw_key = self.api_key if self.api_key is not None else settings.openai_api_key
        key = (raw_key or "").strip()
        if not key:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail="OpenAI API key is not configured.",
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
        if kwargs.get("tool_choice"):
            payload["tool_choice"] = kwargs["tool_choice"]

        if stream:
            request = self.client.build_request("POST", url, json=payload, headers=headers)
            try:
                response = await self.client.send(request, stream=True)
            except httpx.RequestError as exc:
                raise HTTPException(
                    status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                    detail=f"OpenAI API unreachable: {exc}",
                )

            if response.is_error:
                error_body = (await response.aread()).decode("utf-8", errors="replace")
                await response.aclose()
                raise HTTPException(
                    status_code=response.status_code,
                    detail=f"OpenAI error: {error_body}",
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
                detail=f"OpenAI error: {exc.response.text}",
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"OpenAI API unreachable: {exc}",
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
                detail=f"Model '{model}' via OpenAI endpoint does not support structured multimodal embedding inputs.",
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
                detail=f"OpenAI embedding error: {exc.response.text}",
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"OpenAI API unreachable: {exc}",
            )

    def _build_audio_payload(
        self,
        model: str,
        file_content: bytes,
        filename: str,
        content_type: str | None = None,
        language: str | None = None,
        languages: list[str] | None = None,
        prompt: str | None = None,
        response_format: str | None = None,
        temperature: float | None = None,
        timestamp_granularities: list[str] | None = None,
        stream: bool = False,
    ) -> tuple[dict[str, Any], dict[str, tuple[str, bytes, str]]]:
        effective_format = response_format
        effective_granularities = timestamp_granularities

        # gpt-4o-mini-transcribe / gpt-4o-transcribe / gpt-transcribe only accept 'json' or 'text'
        # and reject 'verbose_json' or 'timestamp_granularities[]' with HTTP 400.
        if _is_json_only_transcribe_model(model):
            if effective_format == "verbose_json":
                effective_format = "json"
            elif effective_format in ("srt", "vtt"):
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail=f"Model '{model}' only supports 'json' and 'text' response formats.",
                )
            effective_granularities = None

        clean_mime = (
            (content_type or "application/octet-stream").split(";")[0].strip()
            or "application/octet-stream"
        )
        files = {
            "file": (
                filename or "audio.wav",
                file_content,
                clean_mime,
            )
        }
        data: dict[str, Any] = {"model": model}
        if language is not None:
            data["language"] = language
        elif _is_gpt_transcribe_model(model):
            # Constrain gpt-transcribe auto-detection strictly to supported gateway languages
            # (Bengali + English) so spoken Bengali is never transliterated into Hindi/Devanagari.
            data["languages[]"] = list(languages) if languages else ["bn", "en"]
        if prompt is not None:
            data["prompt"] = prompt
        if effective_format is not None:
            data["response_format"] = effective_format
        if temperature is not None:
            data["temperature"] = str(temperature)
        if effective_granularities:
            data["timestamp_granularities[]"] = effective_granularities
        if stream:
            data["stream"] = "true"
        return data, files

    async def _post_audio(
        self,
        endpoint: str,
        data: dict[str, Any],
        files: dict[str, tuple[str, bytes, str]],
        headers: dict[str, str],
    ) -> dict[str, Any] | str:
        url = f"{self.base_url}{endpoint}"
        try:
            response = await self.client.post(url, data=data, files=files, headers=headers)
            response.raise_for_status()
            resp_content_type = response.headers.get("content-type", "")
            if "application/json" in resp_content_type:
                return response.json()
            return response.text
        except httpx.HTTPStatusError as exc:
            raise HTTPException(
                status_code=exc.response.status_code,
                detail=f"OpenAI audio provider error: {exc.response.text}",
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Unable to reach OpenAI API at {self.base_url}: {exc}",
            )

    async def _stream_audio(
        self,
        endpoint: str,
        data: dict[str, Any],
        files: dict[str, tuple[str, bytes, str]],
        headers: dict[str, str],
    ) -> AsyncGenerator[str]:
        url = f"{self.base_url}{endpoint}"
        request = self.client.build_request(
            "POST", url, data=data, files=files, headers=headers
        )
        try:
            response = await self.client.send(request, stream=True)
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail=f"Unable to reach OpenAI API at {self.base_url}: {exc}",
            )

        if response.is_error:
            error_body = (await response.aread()).decode("utf-8", errors="replace")
            await response.aclose()
            raise HTTPException(
                status_code=response.status_code,
                detail=f"OpenAI audio provider error: {error_body}",
            )

        async def stream_generator() -> AsyncGenerator[str]:
            try:
                async for chunk in response.aiter_text():
                    yield chunk
            finally:
                await response.aclose()

        return stream_generator()

    async def transcribe_audio(
        self,
        model: str,
        file_content: bytes,
        filename: str,
        content_type: str | None = None,
        language: str | None = None,
        languages: list[str] | None = None,
        prompt: str | None = None,
        response_format: str | None = None,
        temperature: float | None = None,
        timestamp_granularities: list[str] | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any] | str | AsyncGenerator[str]:
        headers = self._auth_headers()
        data, files = self._build_audio_payload(
            model=model,
            file_content=file_content,
            filename=filename,
            content_type=content_type,
            language=language,
            languages=languages,
            prompt=prompt,
            response_format=response_format,
            temperature=temperature,
            timestamp_granularities=timestamp_granularities,
            stream=stream,
        )
        if stream:
            return await self._stream_audio("/audio/transcriptions", data, files, headers)
        return await self._post_audio("/audio/transcriptions", data, files, headers)

    async def translate_audio(
        self,
        model: str,
        file_content: bytes,
        filename: str,
        content_type: str | None = None,
        prompt: str | None = None,
        response_format: str | None = None,
        temperature: float | None = None,
        **kwargs: Any,
    ) -> dict[str, Any] | str:
        headers = self._auth_headers()
        if _is_json_only_transcribe_model(model):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=f"Model '{model}' does not support audio translations. Use 'whisper-1' instead.",
            )
        data, files = self._build_audio_payload(
            model=model,
            file_content=file_content,
            filename=filename,
            content_type=content_type,
            prompt=prompt,
            response_format=response_format,
            temperature=temperature,
            stream=False,
        )
        return await self._post_audio("/audio/translations", data, files, headers)
