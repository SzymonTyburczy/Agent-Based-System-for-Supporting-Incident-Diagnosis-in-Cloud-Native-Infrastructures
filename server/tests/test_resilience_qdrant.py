"""Resilience: the connection to Qdrant is lost and comes back.

The outage swaps in a real Qdrant client pointed at a closed port, so the
errors are the ones the client raises in production. Recovery swaps the
in-memory client, with its data, back.
"""

import socket
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient
from qdrant_client import QdrantClient

from app.config import Settings
from app.main import create_app
from tests.conftest import FakeEmbedder

RUNBOOK = {
    "tresc": "# Runbook A\n\nRestart the checkout pod and check its logs.",
    "autor": "Jane Doe",
    "data": "2026-08-21",
}
QUERY = {"query": "checkout pod logs"}


def _unreachable_qdrant() -> QdrantClient:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    return QdrantClient(url=f"http://127.0.0.1:{port}", timeout=2, check_compatibility=False)


@contextmanager
def qdrant_outage(app):
    healthy, store = app.state.qdrant, app.state.store
    app.state.qdrant = store._client = _unreachable_qdrant()
    try:
        yield
    finally:
        app.state.qdrant = store._client = healthy


@pytest.fixture
def client():
    app = create_app(
        settings=Settings(_env_file=None),
        embedder=FakeEmbedder(),
        qdrant=QdrantClient(":memory:"),
    )
    # Unhandled errors must show up as the 500 a real caller would get.
    with TestClient(app, raise_server_exceptions=False) as test_client:
        assert test_client.post("/api/documents", json=RUNBOOK).status_code == 201
        yield test_client


def test_outage_degrades_health_but_not_liveness(client: TestClient):
    with qdrant_outage(client.app):
        health = client.get("/api/health")
        liveness = client.get("/healthz")

    assert health.status_code == 503
    assert health.json()["qdrant"].startswith("error:")
    # A failing liveness probe would restart the container for no benefit.
    assert liveness.status_code == 200


def test_requests_fail_during_an_outage_and_recover_without_restart(client: TestClient):
    with qdrant_outage(client.app):
        assert client.post("/api/search", json=QUERY).status_code == 500
        other = {**RUNBOOK, "tresc": "# Runbook B\n\nScale the payment service."}
        assert client.post("/api/documents", json=other).status_code == 500

    assert client.get("/api/health").status_code == 200
    search = client.post("/api/search", json=QUERY)
    assert search.status_code == 200
    assert search.json()["results"][0]["title"] == "Runbook A"
    # The upload refused during the outage left nothing behind.
    assert [d["title"] for d in client.get("/api/documents").json()["documents"]] == ["Runbook A"]


def test_startup_fails_loudly_when_qdrant_never_comes_up():
    app = create_app(
        settings=Settings(_env_file=None, startup_retries=2, startup_retry_seconds=0),
        embedder=FakeEmbedder(),
        qdrant=_unreachable_qdrant(),
    )

    with pytest.raises(Exception, match="(?i)timed out|connect|refused"):
        with TestClient(app):
            pass
