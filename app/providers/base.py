from abc import ABC, abstractmethod
from collections.abc import AsyncGenerator
from typing import Any

from fastapi import HTTPException, status


class BaseLLMProvider(ABC):
    @abstractmethod
    async def chat_completion(
        self,
        model: str,
        messages: list[dict[str, Any]],
        temperature: float = 0.7,
        max_tokens: int | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any] | AsyncGenerator[str]:
        pass

    @abstractmethod
    async def create_embeddings(
        self,
        model: str,
        input_texts: list[str] | str,
        **kwargs: Any,
    ) -> dict[str, Any]:
        pass

    async def transcribe_audio(
        self,
        model: str,
        file_content: bytes,
        filename: str,
        content_type: str | None = None,
        language: str | None = None,
        prompt: str | None = None,
        response_format: str | None = None,
        temperature: float | None = None,
        timestamp_granularities: list[str] | None = None,
        stream: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any] | str | AsyncGenerator[str]:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Model '{model}' does not support audio transcriptions.",
        )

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
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Model '{model}' does not support audio translations.",
        )
