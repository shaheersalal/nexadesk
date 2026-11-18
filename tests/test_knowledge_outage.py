"""
The knowledge base going away must cost answers, not the service.

Qdrant Cloud suspended the free cluster on 2026-10-27 after a quiet week. From
then on every chat message was an HTTP 500 (the search raised straight through
the orchestrator) and a restart would not have booted at all (startup ran
ensure_collection unguarded), taking the phone line down with it. These tests
pin the three behaviours that fix it:

1. retrieval answers NO_MATCH / "" instead of raising,
2. the app boots with Qdrant unreachable,
3. /health/knowledge reports the outage as a 503 the keepalive can see.
"""
import pytest
from fastapi.testclient import TestClient

from app.rag import store


class _DownQdrant:
    """Behaves like a suspended cluster: every call fails at the transport."""

    def __init__(self):
        self.calls = 0

    async def search(self, **kwargs):
        self.calls += 1
        raise ConnectionError("connection reset by peer")

    async def get_collections(self):
        raise ConnectionError("connection reset by peer")


class _UpQdrant:
    def __init__(self):
        self.calls = []

    async def search(self, **kwargs):
        self.calls.append(kwargs)
        return []


@pytest.fixture
def fake_embed(monkeypatch):
    async def embed(_text):
        return [0.0] * 1536

    monkeypatch.setattr(store, "embed_single", embed)


# ── 1. Retrieval degrades instead of raising ─────────────────────────────────

async def test_open_search_returns_no_match_when_qdrant_is_down(fake_embed):
    client = _DownQdrant()
    result = await store.query_with_confidence("what do you build?", "c-1", client=client)
    assert client.calls == 1
    assert result == {"confidence": "NO_MATCH", "chunks": [], "max_score": 0.0, "context_text": ""}


async def test_open_search_returns_no_match_when_embedding_fails(monkeypatch):
    async def broken_embed(_text):
        raise TimeoutError("embedding provider timed out")

    monkeypatch.setattr(store, "embed_single", broken_embed)
    result = await store.query_with_confidence("what do you build?", "c-1", client=_UpQdrant())
    assert result["confidence"] == "NO_MATCH"
    assert result["context_text"] == ""


async def test_no_match_results_are_independent_copies(fake_embed):
    """A caller mutating one result must not poison the next outage reply."""
    first = await store.query_with_confidence("q", "c-1", client=_DownQdrant())
    first["chunks"].append("mutated")
    second = await store.query_with_confidence("q", "c-1", client=_DownQdrant())
    assert second["chunks"] == []


async def test_technical_search_returns_empty_when_qdrant_is_down(fake_embed):
    client = _DownQdrant()
    context = await store.technical_context(
        "how is the receptionist built?", "c-1", ["technical_qa.md"], client=client
    )
    assert client.calls == 1  # it did try: the question is technical
    assert context == ""


# ── 2. Boot without Qdrant; 3. report it on /health/knowledge ────────────────

@pytest.fixture
def app_with_qdrant(monkeypatch):
    """Build the app with get_qdrant returning whichever fake the test picks."""
    import app.main as main

    holder = {}

    async def fake_get_qdrant(_settings):
        return holder["client"]

    monkeypatch.setattr(main, "get_qdrant", fake_get_qdrant)

    def build(client):
        holder["client"] = client
        return TestClient(main.app)

    return build


def test_app_boots_and_serves_health_with_qdrant_down(app_with_qdrant):
    with app_with_qdrant(_DownQdrant()) as client:
        r = client.get("/health", headers={"User-Agent": "Mozilla/5.0"})
    assert r.status_code == 200
    assert r.json()["status"] == "ok"


def test_knowledge_health_is_503_when_qdrant_is_down(app_with_qdrant):
    with app_with_qdrant(_DownQdrant()) as client:
        r = client.get("/health/knowledge", headers={"User-Agent": "Mozilla/5.0"})
    assert r.status_code == 503
    assert r.json() == {"knowledge": "unreachable"}


def test_knowledge_health_runs_one_real_search_when_up(app_with_qdrant, monkeypatch):
    import app.main as main

    async def no_ensure(_client, _settings):
        return None

    monkeypatch.setattr(main, "ensure_collection", no_ensure)
    up = _UpQdrant()
    with app_with_qdrant(up) as client:
        r = client.get("/health/knowledge", headers={"User-Agent": "Mozilla/5.0"})
    assert r.status_code == 200
    assert r.json() == {"knowledge": "ok"}
    assert len(up.calls) == 1
    assert up.calls[0]["limit"] == 1
