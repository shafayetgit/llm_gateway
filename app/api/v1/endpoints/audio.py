from collections.abc import AsyncGenerator
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile, status
from fastapi.responses import PlainTextResponse, StreamingResponse

from app.core import model_router, settings, verify_api_key
from app.models.api_key import ApiKey

router = APIRouter()

AudioLanguage = Literal["bn", "en"]
AudioResponseFormat = Literal["json", "text", "srt", "verbose_json", "vtt"]
TimestampGranularity = Literal["word", "segment"]

_ALLOWED_DETECTED_LANGUAGES = {"bn", "en", "bengali", "english"}
_UPLOAD_CHUNK_SIZE = 1024 * 1024  # 1 MiB


async def _read_audio_upload(file: UploadFile) -> bytes:
    """Reads an uploaded audio file in chunks while enforcing MAX_AUDIO_UPLOAD_MB."""
    max_bytes = settings.max_audio_upload_mb * 1024 * 1024
    chunks: list[bytes] = []
    total_bytes = 0

    while chunk := await file.read(_UPLOAD_CHUNK_SIZE):
        total_bytes += len(chunk)
        if total_bytes > max_bytes:
            raise HTTPException(
                status_code=status.HTTP_413_CONTENT_TOO_LARGE,
                detail=f"Audio file exceeds the maximum allowed size of {settings.max_audio_upload_mb} MB.",
            )
        chunks.append(chunk)

    if total_bytes == 0:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Uploaded audio file is empty.",
        )

    return b"".join(chunks)


def _validate_detected_language(payload: Any) -> None:
    """Rejects responses whose auto-detected language is outside Bengali/English."""
    if not isinstance(payload, dict):
        return
    detected = payload.get("language")
    if isinstance(detected, str) and detected.strip().lower() not in _ALLOWED_DETECTED_LANGUAGES:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                f"Detected audio language '{detected}' is not supported. "
                "Only Bengali ('bn') and English ('en') are supported."
            ),
        )
    languages_meta = payload.get("languages")
    if isinstance(languages_meta, list) and languages_meta:
        codes = [
            str(entry.get("code") or "").strip().lower()
            for entry in languages_meta
            if isinstance(entry, dict) and entry.get("code")
        ]
        if codes and not any(code in _ALLOWED_DETECTED_LANGUAGES for code in codes):
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail=(
                    f"Detected audio language '{codes[0]}' is not supported. "
                    "Only Bengali ('bn') and English ('en') are supported."
                ),
            )


@router.post("/audio/transcriptions")
async def create_audio_transcription(
    file: Annotated[UploadFile, File()],
    model: Annotated[str, Form()],
    api_key: Annotated[ApiKey, Depends(verify_api_key)],
    language: Annotated[AudioLanguage | None, Form()] = None,
    prompt: Annotated[str | None, Form()] = None,
    response_format: Annotated[AudioResponseFormat | None, Form()] = None,
    temperature: Annotated[float | None, Form(ge=0.0, le=1.0)] = None,
    timestamp_granularities: Annotated[
        list[TimestampGranularity] | None, Form()
    ] = None,
    timestamp_granularities_bracket: Annotated[
        list[TimestampGranularity] | None,
        Form(alias="timestamp_granularities[]", include_in_schema=False),
    ] = None,
    stream: Annotated[bool, Form()] = False,
):
    # 1. Require explicit language ('bn' or 'en') for formats that cannot report detected language
    if language is None and (stream or response_format in ("text", "srt", "vtt")):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Parameter 'language' ('bn' or 'en') is required when using "
                "stream=true or response_format in ('text', 'srt', 'vtt')."
            ),
        )

    # 2. Resolve provider for requested model before reading upload into memory
    provider = await model_router.get_provider(model)

    # 3. Read uploaded audio bytes with size cap
    file_content = await _read_audio_upload(file)
    granularities = timestamp_granularities_bracket or timestamp_granularities

    # When language is omitted for JSON responses, request verbose_json so we can verify
    # the detected language is Bengali or English in a single inference pass.
    upgraded_to_verbose = language is None and response_format in (None, "json")
    upstream_format = "verbose_json" if upgraded_to_verbose else response_format

    # 4. Forward request to provider
    response = await provider.transcribe_audio(
        model=model,
        file_content=file_content,
        filename=file.filename or "audio.wav",
        content_type=file.content_type,
        language=language,
        prompt=prompt,
        response_format=upstream_format,
        temperature=temperature,
        timestamp_granularities=list(granularities) if granularities else None,
        stream=stream,
    )

    if isinstance(response, AsyncGenerator):
        return StreamingResponse(response, media_type="text/event-stream")
    if isinstance(response, str):
        return PlainTextResponse(content=response)

    if language is None:
        _validate_detected_language(response)
        if upgraded_to_verbose and isinstance(response, dict):
            result: dict[str, Any] = {"text": response.get("text", "")}
            if "languages" in response:
                result["languages"] = response["languages"]
            if "usage" in response:
                result["usage"] = response["usage"]
            return result

    return response


@router.post("/audio/translations")
async def create_audio_translation(
    file: Annotated[UploadFile, File()],
    model: Annotated[str, Form()],
    api_key: Annotated[ApiKey, Depends(verify_api_key)],
    prompt: Annotated[str | None, Form()] = None,
    response_format: Annotated[AudioResponseFormat | None, Form()] = None,
    temperature: Annotated[float | None, Form(ge=0.0, le=1.0)] = None,
):
    if response_format in ("text", "srt", "vtt"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=(
                "Only 'json' and 'verbose_json' response_format values are supported "
                "for audio translations so language can be verified ('bn' or 'en')."
            ),
        )

    # 1. Resolve provider for requested model before reading upload into memory
    provider = await model_router.get_provider(model)

    # 2. Read uploaded audio bytes with size cap
    file_content = await _read_audio_upload(file)

    upgraded_to_verbose = response_format in (None, "json")
    upstream_format = "verbose_json" if upgraded_to_verbose else response_format

    # 3. Forward request to provider
    response = await provider.translate_audio(
        model=model,
        file_content=file_content,
        filename=file.filename or "audio.wav",
        content_type=file.content_type,
        prompt=prompt,
        response_format=upstream_format,
        temperature=temperature,
    )

    if isinstance(response, str):
        return PlainTextResponse(content=response)

    _validate_detected_language(response)
    if upgraded_to_verbose and isinstance(response, dict):
        return {"text": response.get("text", "")}

    return response
