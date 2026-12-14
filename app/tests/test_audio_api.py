from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import HTTPException
from httpx import AsyncClient

from app.core import router as router_module
from app.core import settings
from app.core.router import model_router
from app.models.model_config import ModelConfig
from app.providers.ollama import OllamaProvider
from app.providers.openai_provider import OpenAIProvider


def _make_mock_openai_provider(handler) -> OpenAIProvider:
    provider = OpenAIProvider(api_key="sk-test-key", base_url="https://api.openai.test/v1")
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return provider


async def _create_auth_headers(
    client: AsyncClient, admin_headers: dict[str, str]
) -> dict[str, str]:
    key_res = await client.post(
        "/api/v1/api-keys",
        json={"name": "Audio Client", "app_name": "audio-test"},
        headers=admin_headers,
    )
    assert key_res.status_code == 201
    return {"Authorization": f"Bearer {key_res.json()['raw_key']}"}


async def test_openai_provider_transcribe_whisper_and_gpt_transcribe():
    """Tests OpenAIProvider handles both whisper-1 verbose_json and gpt-transcribe json clamping."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["body"] = request.read().decode("utf-8", errors="ignore")
        return httpx.Response(
            200,
            json={
                "text": "ভাইয়া Sony headphone-এর দাম কত?",
                "languages": [{"code": "bn"}],
                "usage": {"type": "duration", "seconds": 6},
            },
            headers={"content-type": "application/json"},
        )

    provider = _make_mock_openai_provider(handler)

    # 1. gpt-transcribe clamps verbose_json -> json, drops granularities, adds languages[]=["bn", "en"]
    res = await provider.transcribe_audio(
        model="gpt-transcribe",
        file_content=b"fake-webm-bytes",
        filename="voice.webm",
        content_type="audio/webm",
        response_format="verbose_json",
        timestamp_granularities=["word"],
    )
    assert captured["url"] == "https://api.openai.test/v1/audio/transcriptions"
    assert captured["auth"] == "Bearer sk-test-key"
    assert 'name="response_format"\r\n\r\njson' in captured["body"]
    assert "verbose_json" not in captured["body"]
    assert "timestamp_granularities" not in captured["body"]
    assert 'name="languages[]"\r\n\r\nbn' in captured["body"]
    assert 'name="languages[]"\r\n\r\nen' in captured["body"]
    assert res["text"] == "ভাইয়া Sony headphone-এর দাম কত?"
    assert res["usage"]["seconds"] == 6

    # 2. whisper-1 preserves verbose_json and timestamp_granularities[]
    captured.clear()
    await provider.transcribe_audio(
        model="whisper-1",
        file_content=b"RIFF....WAVEfmt ",
        filename="sample.wav",
        content_type="audio/wav",
        language="en",
        prompt="technical terms",
        response_format="verbose_json",
        temperature=0.0,
        timestamp_granularities=["word", "segment"],
    )
    assert 'name="language"' in captured["body"]
    assert 'name="response_format"\r\n\r\nverbose_json' in captured["body"]
    assert 'name="timestamp_granularities[]"' in captured["body"]
    assert "word" in captured["body"]
    assert "segment" in captured["body"]

    # 3. Unsupported srt format for gpt-transcribe fails fast with 400
    with pytest.raises(HTTPException) as fmt_exc:
        await provider.transcribe_audio(
            model="gpt-transcribe",
            file_content=b"fake-webm",
            filename="voice.webm",
            response_format="srt",
        )
    assert fmt_exc.value.status_code == 400

    # 4. Missing API key returns 500
    unconfigured = OpenAIProvider(api_key="", base_url="https://api.openai.test/v1")
    with pytest.raises(HTTPException) as key_exc:
        await unconfigured.transcribe_audio(
            model="gpt-transcribe",
            file_content=b"fake-webm",
            filename="voice.webm",
        )
    assert key_exc.value.status_code == 500
    assert "OpenAI API key" in key_exc.value.detail


async def test_openai_provider_transcribe_plain_text():
    """Tests plain-text/SRT transcription responses."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            text="1\n00:00:00,000 --> 00:00:02,000\nHello world\n",
            headers={"content-type": "text/plain; charset=utf-8"},
        )

    provider = _make_mock_openai_provider(handler)
    result = await provider.transcribe_audio(
        model="whisper-1",
        file_content=b"fake-audio-bytes",
        filename="sample.mp3",
        response_format="srt",
    )

    assert isinstance(result, str)
    assert "Hello world" in result


async def test_openai_provider_stream_success_and_errors():
    """Tests SSE streaming happy path and upfront error propagation before streaming."""

    def sse_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b'data: {"text": "hello "}\n\ndata: {"text": "world"}\n\n',
            headers={"content-type": "text/event-stream"},
        )

    provider = _make_mock_openai_provider(sse_handler)
    stream = await provider.transcribe_audio(
        model="gpt-transcribe",
        file_content=b"fake-audio",
        filename="sample.wav",
        stream=True,
    )
    chunks = [chunk async for chunk in stream]
    assert "hello " in "".join(chunks)
    assert "world" in "".join(chunks)

    # Upstream 404 must fail immediately with HTTPException, not mid-stream
    def error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(404, text="Model not found")

    err_provider = _make_mock_openai_provider(error_handler)
    with pytest.raises(HTTPException) as status_exc:
        await err_provider.transcribe_audio(
            model="gpt-transcribe",
            file_content=b"fake-audio",
            filename="sample.wav",
            stream=True,
        )
    assert status_exc.value.status_code == 404
    assert "Model not found" in status_exc.value.detail

    # Upstream connection error must fail immediately with 503
    def connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    unreachable = _make_mock_openai_provider(connect_error_handler)
    with pytest.raises(HTTPException) as conn_exc:
        await unreachable.transcribe_audio(
            model="gpt-transcribe",
            file_content=b"fake-audio",
            filename="sample.wav",
            stream=True,
        )
    assert conn_exc.value.status_code == 503


async def test_openai_provider_translate_and_upstream_errors():
    """Tests audio translation forwarding and upstream HTTP/connection error handling."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        return httpx.Response(
            200,
            json={"text": "Translated to English"},
            headers={"content-type": "application/json"},
        )

    provider = _make_mock_openai_provider(handler)
    result = await provider.translate_audio(
        model="whisper-1",
        file_content=b"fake-audio-bytes",
        filename="foreign.mp3",
    )
    assert result == {"text": "Translated to English"}
    assert captured["url"] == "https://api.openai.test/v1/audio/translations"

    # gpt-transcribe rejects /audio/translations upfront with 400
    with pytest.raises(HTTPException) as tr_exc:
        await provider.translate_audio(
            model="gpt-transcribe",
            file_content=b"fake-audio-bytes",
            filename="foreign.mp3",
        )
    assert tr_exc.value.status_code == 400

    # Upstream 404 and 503
    err_provider = _make_mock_openai_provider(
        lambda req: httpx.Response(404, text="Model not found")
    )
    with pytest.raises(HTTPException) as status_exc:
        await err_provider.transcribe_audio(
            model="gpt-transcribe",
            file_content=b"fake-audio",
            filename="a.wav",
        )
    assert status_exc.value.status_code == 404

    def connect_error_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("Connection refused", request=request)

    unreachable = _make_mock_openai_provider(connect_error_handler)
    with pytest.raises(HTTPException) as conn_exc:
        await unreachable.transcribe_audio(
            model="gpt-transcribe",
            file_content=b"fake-audio",
            filename="a.wav",
        )
    assert conn_exc.value.status_code == 503


async def test_unauthenticated_audio_endpoints(client: AsyncClient):
    """Tests audio endpoints require Bearer API key auth."""
    res_tx = await client.post(
        "/api/v1/audio/transcriptions",
        data={"model": "gpt-transcribe"},
        files={"file": ("test.wav", b"audio", "audio/wav")},
    )
    assert res_tx.status_code == 401

    res_tr = await client.post(
        "/api/v1/audio/translations",
        data={"model": "whisper-1"},
        files={"file": ("test.wav", b"audio", "audio/wav")},
    )
    assert res_tr.status_code == 401


async def test_audio_endpoints_end_to_end(
    client: AsyncClient, admin_headers: dict[str, str], monkeypatch: pytest.MonkeyPatch
):
    """Tests /audio/transcriptions and /audio/translations with valid API key."""
    auth_headers = await _create_auth_headers(client, admin_headers)

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read()
        if request.url.path.endswith("/translations"):
            return httpx.Response(200, json={"text": "Hello in English"})
        if b'name="stream"\r\n\r\ntrue' in body:
            return httpx.Response(
                200,
                content=b'data: {"text": "streamed"}\n\n',
                headers={"content-type": "text/event-stream"},
            )
        if b'name="response_format"\r\n\r\ntext' in body:
            return httpx.Response(
                200, text="Plain transcript", headers={"content-type": "text/plain"}
            )
        return httpx.Response(200, json={"text": "JSON transcript"})

    mock_provider = _make_mock_openai_provider(handler)

    with patch.object(
        model_router, "get_provider", new=AsyncMock(return_value=mock_provider)
    ):
        # 1. JSON transcription (auto-detect bn/en)
        res_json = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "gpt-transcribe"},
            files={"file": ("test.wav", b"fake-audio-data", "audio/wav")},
        )
        assert res_json.status_code == 200
        assert res_json.json() == {"text": "JSON transcript"}

        # 2. Plain-text transcription (requires explicit 'bn' or 'en')
        res_text_missing_lang = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "gpt-transcribe", "response_format": "text"},
            files={"file": ("test.wav", b"fake-audio-data", "audio/wav")},
        )
        assert res_text_missing_lang.status_code == 400

        res_text = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={
                "model": "gpt-transcribe",
                "language": "en",
                "response_format": "text",
            },
            files={"file": ("test.wav", b"fake-audio-data", "audio/wav")},
        )
        assert res_text.status_code == 200
        assert res_text.text == "Plain transcript"

        # 3. Streaming transcription (requires explicit 'bn' or 'en')
        res_stream_missing_lang = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "gpt-transcribe", "stream": "true"},
            files={"file": ("test.wav", b"fake-audio-data", "audio/wav")},
        )
        assert res_stream_missing_lang.status_code == 400

        res_stream = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={
                "model": "gpt-transcribe",
                "language": "bn",
                "stream": "true",
            },
            files={"file": ("test.wav", b"fake-audio-data", "audio/wav")},
        )
        assert res_stream.status_code == 200
        assert "text/event-stream" in res_stream.headers["content-type"]
        assert "streamed" in res_stream.text

        # 4. Audio translation (whisper-1)
        res_tr = await client.post(
            "/api/v1/audio/translations",
            headers=auth_headers,
            data={"model": "whisper-1"},
            files={"file": ("foreign.mp3", b"fake-audio-data", "audio/mpeg")},
        )
        assert res_tr.status_code == 200
        assert res_tr.json() == {"text": "Hello in English"}

        # 5. Empty audio file rejected with 400
        res_empty = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "gpt-transcribe"},
            files={"file": ("empty.wav", b"", "audio/wav")},
        )
        assert res_empty.status_code == 400

        # 6. Oversized audio upload rejected with 413
        monkeypatch.setattr(settings, "max_audio_upload_mb", 1)
        res_too_large = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "gpt-transcribe"},
            files={"file": ("huge.wav", b"x" * (1024 * 1024 + 1), "audio/wav")},
        )
        assert res_too_large.status_code == 413

        # 7. Unsupported explicit language, response_format, and timestamp_granularities rejected with 422
        res_bad_lang = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "gpt-transcribe", "language": "hi"},
            files={"file": ("test.wav", b"fake-audio-data", "audio/wav")},
        )
        assert res_bad_lang.status_code == 422

        res_bad_fmt = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "gpt-transcribe", "response_format": "xml"},
            files={"file": ("test.wav", b"fake-audio-data", "audio/wav")},
        )
        assert res_bad_fmt.status_code == 422

        res_bad_gran = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={
                "model": "whisper-1",
                "timestamp_granularities[]": ["phoneme"],
            },
            files={"file": ("test.wav", b"fake-audio-data", "audio/wav")},
        )
        assert res_bad_gran.status_code == 422

    # 8. Non-audio provider returns 400
    with patch.object(
        model_router, "get_provider", new=AsyncMock(return_value=OllamaProvider())
    ):
        res_unsupported = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "llama3"},
            files={"file": ("test.wav", b"fake-audio-data", "audio/wav")},
        )
        assert res_unsupported.status_code == 400


async def test_audio_rejects_auto_detected_unsupported_language(
    client: AsyncClient, admin_headers: dict[str, str]
):
    """Tests auto-detected languages other than Bengali/English are rejected with 400."""
    auth_headers = await _create_auth_headers(client, admin_headers)

    def hindi_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"text": "नमस्ते", "language": "hi", "duration": 1.2},
            headers={"content-type": "application/json"},
        )

    def bengali_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            json={"text": "হ্যালো", "languages": [{"code": "bn"}], "usage": {"type": "duration", "seconds": 2}},
            headers={"content-type": "application/json"},
        )

    with patch.object(
        model_router,
        "get_provider",
        new=AsyncMock(return_value=_make_mock_openai_provider(hindi_handler)),
    ):
        res_tx = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "whisper-1"},
            files={"file": ("hindi.wav", b"fake-audio", "audio/wav")},
        )
        assert res_tx.status_code == 400
        assert "Only Bengali ('bn') and English ('en')" in res_tx.json()["message"]

        res_tr = await client.post(
            "/api/v1/audio/translations",
            headers=auth_headers,
            data={"model": "whisper-1"},
            files={"file": ("hindi.wav", b"fake-audio", "audio/wav")},
        )
        assert res_tr.status_code == 400

    with patch.object(
        model_router,
        "get_provider",
        new=AsyncMock(return_value=_make_mock_openai_provider(bengali_handler)),
    ):
        res_bn = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "gpt-transcribe"},
            files={"file": ("bengali.wav", b"fake-audio", "audio/wav")},
        )
        assert res_bn.status_code == 200
        assert res_bn.json() == {
            "text": "হ্যালো",
            "languages": [{"code": "bn"}],
            "usage": {"type": "duration", "seconds": 2},
        }


async def test_audio_db_backed_openai_model_router_resolution(
    client: AsyncClient,
    admin_headers: dict[str, str],
    TestingSessionLocal,
    monkeypatch: pytest.MonkeyPatch,
):
    """Tests ModelRouter resolves gpt-transcribe -> OpenAIProvider end-to-end."""
    auth_headers = await _create_auth_headers(client, admin_headers)

    async with TestingSessionLocal() as session:
        session.add(
            ModelConfig(
                name="gpt-transcribe",
                provider="openai",
                is_active=True,
            )
        )
        await session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        body = request.read().decode("utf-8", errors="ignore")
        assert 'name="response_format"\r\n\r\njson' in body
        assert "verbose_json" not in body
        assert 'name="languages[]"\r\n\r\nbn' in body
        assert 'name="languages[]"\r\n\r\nen' in body
        return httpx.Response(
            200,
            json={
                "text": "Hello, এই headphone-এর price কত?",
                "languages": [{"code": "bn"}],
                "usage": {"type": "duration", "seconds": 6},
            },
            headers={"content-type": "application/json"},
        )

    openai_provider = model_router.providers["openai"]
    assert isinstance(openai_provider, OpenAIProvider)

    model_router._cache.clear()
    monkeypatch.setattr(router_module, "AsyncSessionLocal", TestingSessionLocal)
    monkeypatch.setattr(openai_provider, "api_key", "sk-test-routed")
    monkeypatch.setattr(
        openai_provider,
        "_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    try:
        res = await client.post(
            "/api/v1/audio/transcriptions",
            headers=auth_headers,
            data={"model": "gpt-transcribe"},
            files={"file": ("voice.webm", b"fake-webm-audio", "audio/webm")},
        )
        assert res.status_code == 200
        assert res.json() == {
            "text": "Hello, এই headphone-এর price কত?",
            "languages": [{"code": "bn"}],
            "usage": {"type": "duration", "seconds": 6},
        }
    finally:
        model_router._cache.clear()
