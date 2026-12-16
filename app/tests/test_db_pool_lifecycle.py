import asyncio
from contextlib import asynccontextmanager
from types import SimpleNamespace

from fastapi import Depends, FastAPI
from httpx import ASGITransport, AsyncClient

import app.core.router as router_module
from app.core.auth import verify_api_key
from app.core.db import engine, get_session_factory
from app.core.router import ModelRouter
from app.models.api_key import ApiKey


async def test_verify_api_key_releases_db_session_before_endpoint_runs():
    """Ensures DB sessions are closed before slow upstream provider calls begin."""
    active_sessions = 0
    in_flight_handlers = 0
    total_requests = 25
    all_handlers_entered = asyncio.Event()
    active_sessions_when_all_in_flight: int | None = None

    class FakeResult:
        def scalar_one_or_none(self):
            return ApiKey(
                name="Test",
                app_name="test",
                key_hash="fake",
                key_prefix="gw_live_",
                is_active=True,
            )

    class FakeSession:
        async def execute(self, _stmt):
            await asyncio.sleep(0)
            return FakeResult()

    @asynccontextmanager
    async def fake_session_factory():
        nonlocal active_sessions
        active_sessions += 1
        try:
            yield FakeSession()
        finally:
            active_sessions -= 1

    test_app = FastAPI()
    test_app.dependency_overrides[get_session_factory] = lambda: fake_session_factory

    @test_app.post("/slow-llm")
    async def slow_llm(_api_key: ApiKey = Depends(verify_api_key)):
        nonlocal in_flight_handlers, active_sessions_when_all_in_flight
        in_flight_handlers += 1
        if in_flight_handlers == total_requests:
            active_sessions_when_all_in_flight = active_sessions
            all_handlers_entered.set()
        await asyncio.wait_for(all_handlers_entered.wait(), timeout=2.0)
        return {"ok": True}

    async with AsyncClient(
        transport=ASGITransport(app=test_app), base_url="http://testserver"
    ) as ac:
        responses = await asyncio.gather(
            *[
                ac.post("/slow-llm", headers={"Authorization": "Bearer gw_live_test"})
                for _ in range(total_requests)
            ]
        )

    assert all(r.status_code == 200 for r in responses)
    assert active_sessions == 0
    # With 25 slow LLM requests simultaneously in flight, 0 DB sessions are held
    assert active_sessions_when_all_in_flight == 0


async def test_model_router_coalesces_concurrent_cache_misses(monkeypatch):
    """Ensures concurrent requests for the same uncached model only query DB once."""
    db_queries = 0

    class FakeResult:
        def scalar_one_or_none(self):
            return SimpleNamespace(provider="ollama")

    class FakeSession:
        async def execute(self, _stmt):
            nonlocal db_queries
            db_queries += 1
            await asyncio.sleep(0.05)
            return FakeResult()

    @asynccontextmanager
    async def fake_session_local():
        yield FakeSession()

    router = ModelRouter(ttl_seconds=60.0)
    monkeypatch.setattr(router_module, "AsyncSessionLocal", fake_session_local)

    providers = await asyncio.gather(
        *[router.get_provider("llama3.2") for _ in range(30)]
    )

    assert db_queries == 1
    assert all(p is router.providers["ollama"] for p in providers)


def test_engine_pool_configuration():
    """Verifies the SQLAlchemy async engine uses the configured pool settings."""
    pool = engine.sync_engine.pool
    assert pool.size() >= 10
    assert pool._max_overflow >= 20
    assert engine.sync_engine.pool._pre_ping is True
