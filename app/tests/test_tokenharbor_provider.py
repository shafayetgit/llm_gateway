import json

import httpx
import pytest
from fastapi import HTTPException
from httpx import AsyncClient

from app.core import router as router_module
from app.core.router import model_router
from app.models.model_config import ModelConfig
from app.providers.tokenharbor import TokenHarborProvider


def _make_mock_tokenharbor_provider(handler) -> TokenHarborProvider:
    provider = TokenHarborProvider(
        api_key="thk_live_test_key",
        base_url="https://tokenharbor.test/v1/",
    )
    provider._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return provider


async def _create_auth_headers(
    client: AsyncClient, admin_headers: dict[str, str]
) -> dict[str, str]:
    key_res = await client.post(
        "/api/v1/api-keys",
        json={"name": "TokenHarbor Client", "app_name": "tokenharbor-test"},
        headers=admin_headers,
    )
    assert key_res.status_code == 201
    return {"Authorization": f"Bearer {key_res.json()['raw_key']}"}


async def test_tokenharbor_provider_chat_completion_success():
    """Tests TokenHarborProvider non-streaming chat completion with tools."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["auth"] = request.headers.get("authorization")
        captured["payload"] = json.loads(request.read().decode("utf-8"))
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-th-1",
                "object": "chat.completion",
                "model": "deepseek-v4.1-flash:free",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Hello from TokenHarbor!"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    provider = _make_mock_tokenharbor_provider(handler)
    tools = [
        {
            "type": "function",
            "function": {"name": "get_weather", "parameters": {"type": "object"}},
        }
    ]

    result = await provider.chat_completion(
        model="deepseek-v4.1-flash:free",
        messages=[{"role": "user", "content": "Hi"}],
        temperature=0.3,
        max_tokens=128,
        stream=False,
        tools=tools,
        tool_choice="auto",
    )

    assert captured["url"] == "https://tokenharbor.test/v1/chat/completions"
    assert captured["auth"] == "Bearer thk_live_test_key"
    assert captured["payload"] == {
        "model": "deepseek-v4.1-flash:free",
        "messages": [{"role": "user", "content": "Hi"}],
        "temperature": 0.3,
        "stream": False,
        "max_tokens": 128,
        "tools": tools,
        "tool_choice": "auto",
    }
    assert result["choices"][0]["message"]["content"] == "Hello from TokenHarbor!"


async def test_tokenharbor_provider_chat_completion_errors():
    """Tests missing API key, upstream HTTP status error, and connection error."""
    unconfigured = TokenHarborProvider(api_key="   ", base_url="https://tokenharbor.test/v1")
    with pytest.raises(HTTPException) as key_exc:
        await unconfigured.chat_completion(
            model="deepseek-v4.1-flash:free",
            messages=[{"role": "user", "content": "Hi"}],
        )
    assert key_exc.value.status_code == 500
    assert "TokenHarbor API key" in key_exc.value.detail

    def rate_limit_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(429, text='{"error": "rate_limit_exceeded"}')

    provider = _make_mock_tokenharbor_provider(rate_limit_handler)
    with pytest.raises(HTTPException) as http_exc:
        await provider.chat_completion(
            model="deepseek-v4.1-flash:free",
            messages=[{"role": "user", "content": "Hi"}],
        )
    assert http_exc.value.status_code == 429
    assert "TokenHarbor error:" in http_exc.value.detail

    def unreachable_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused", request=request)

    unreachable_provider = _make_mock_tokenharbor_provider(unreachable_handler)
    with pytest.raises(HTTPException) as conn_exc:
        await unreachable_provider.chat_completion(
            model="deepseek-v4.1-flash:free",
            messages=[{"role": "user", "content": "Hi"}],
        )
    assert conn_exc.value.status_code == 503
    assert "TokenHarbor API unreachable" in conn_exc.value.detail


async def test_tokenharbor_provider_stream_success_and_errors():
    """Tests TokenHarborProvider SSE streaming success and pre-stream error handling."""

    def stream_handler(request: httpx.Request) -> httpx.Response:
        assert request.headers.get("authorization") == "Bearer thk_live_test_key"
        return httpx.Response(
            200,
            content=b'data: {"choices":[{"delta":{"content":"Hi"}}]}\n\ndata: [DONE]\n\n',
            headers={"content-type": "text/event-stream"},
        )

    provider = _make_mock_tokenharbor_provider(stream_handler)
    gen = await provider.chat_completion(
        model="deepseek-v4.1-flash:free",
        messages=[{"role": "user", "content": "Hi"}],
        stream=True,
    )
    chunks = [chunk async for chunk in gen]
    joined = "".join(chunks)
    assert '"content":"Hi"' in joined
    assert "[DONE]" in joined

    def error_stream_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, text="invalid api key")

    err_provider = _make_mock_tokenharbor_provider(error_stream_handler)
    with pytest.raises(HTTPException) as err_exc:
        await err_provider.chat_completion(
            model="deepseek-v4.1-flash:free",
            messages=[{"role": "user", "content": "Hi"}],
            stream=True,
        )
    assert err_exc.value.status_code == 401
    assert "invalid api key" in err_exc.value.detail


async def test_tokenharbor_provider_embeddings_and_multimodal_guard():
    """Tests TokenHarborProvider embeddings forwarding and multimodal input rejection."""
    captured: dict = {}

    def handler(request: httpx.Request) -> httpx.Response:
        captured["url"] = str(request.url)
        captured["payload"] = json.loads(request.read().decode("utf-8"))
        return httpx.Response(
            200,
            json={"object": "list", "data": [{"index": 0, "embedding": [0.1, 0.2]}]},
        )

    provider = _make_mock_tokenharbor_provider(handler)
    res = await provider.create_embeddings(
        model="text-embedding-3-small",
        input_texts="hello world",
        dimensions=256,
        encoding_format="float",
    )
    assert captured["url"] == "https://tokenharbor.test/v1/embeddings"
    assert captured["payload"] == {
        "model": "text-embedding-3-small",
        "input": "hello world",
        "dimensions": 256,
        "encoding_format": "float",
    }
    assert res["data"][0]["embedding"] == [0.1, 0.2]

    with pytest.raises(HTTPException) as mm_exc:
        await provider.create_embeddings(
            model="text-embedding-3-small",
            input_texts={"text": "hello", "image": "data:image/png;base64,AAA"},
        )
    assert mm_exc.value.status_code == 400
    assert "multimodal" in mm_exc.value.detail


async def test_tokenharbor_db_backed_model_router_resolution(
    client: AsyncClient,
    admin_headers: dict[str, str],
    TestingSessionLocal,
    monkeypatch: pytest.MonkeyPatch,
):
    """Tests ModelRouter resolves deepseek-v4.1-flash:free -> TokenHarborProvider end-to-end."""
    auth_headers = await _create_auth_headers(client, admin_headers)

    async with TestingSessionLocal() as session:
        session.add(
            ModelConfig(
                name="deepseek-v4.1-flash:free",
                provider="tokenharbor",
                is_active=True,
            )
        )
        await session.commit()

    def handler(request: httpx.Request) -> httpx.Response:
        payload = json.loads(request.read().decode("utf-8"))
        assert payload["model"] == "deepseek-v4.1-flash:free"
        assert request.headers.get("authorization") == "Bearer thk_live_routed"
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-th-routed",
                "object": "chat.completion",
                "model": "deepseek-v4.1-flash:free",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "Routed via TokenHarbor"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    th_provider = model_router.providers["tokenharbor"]
    assert isinstance(th_provider, TokenHarborProvider)

    model_router._cache.clear()
    monkeypatch.setattr(router_module, "AsyncSessionLocal", TestingSessionLocal)
    monkeypatch.setattr(th_provider, "api_key", "thk_live_routed")
    monkeypatch.setattr(
        th_provider,
        "_client",
        httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )

    try:
        res = await client.post(
            "/api/v1/chat/completions",
            headers=auth_headers,
            json={
                "model": "deepseek-v4.1-flash:free",
                "messages": [{"role": "user", "content": "Hello!"}],
            },
        )
        assert res.status_code == 200
        assert res.json()["choices"][0]["message"]["content"] == "Routed via TokenHarbor"
    finally:
        model_router._cache.clear()
