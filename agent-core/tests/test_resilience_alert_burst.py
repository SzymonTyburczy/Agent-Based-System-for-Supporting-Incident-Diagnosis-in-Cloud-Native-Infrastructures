"""Resilience: many alerts arrive at the same moment."""

from __future__ import annotations

import asyncio

import httpx

import webhook_server as wh
from agent_core.config import Settings
from agent_core.llm.base import LLMProvider, LLMResponse, Role
from agent_core.reports_store import ReportsStore
from agent_core.tools.registry import ToolRegistry

BURST = 500


class Provider(LLMProvider):
    """Echoes the incident and records how many investigations overlap."""

    def __init__(self) -> None:
        self.running = 0
        self.max_running = 0

    async def complete(self, messages, tools=None, **kwargs):
        self.running += 1
        self.max_running = max(self.max_running, self.running)
        await asyncio.sleep(0.005)
        self.running -= 1
        incident = [m.content for m in messages if m.role == Role.USER][-1]
        return LLMResponse(content=incident, tool_calls=[])


def _payload(index: int) -> dict:
    return {
        "status": "firing",
        "alerts": [{"status": "firing", "labels": {"alertname": f"Alert{index:03d}"}}],
    }


async def test_burst_is_bounded_and_investigated_one_at_a_time(tmp_path, monkeypatch):
    monkeypatch.setattr(wh, "state", wh.AppState())
    wh.state.settings = Settings(
        _env_file=None, webhook_shared_secret=None, report_output_dir=str(tmp_path)
    )
    wh.state.provider = provider = Provider()
    wh.state.registry = ToolRegistry()
    wh.state.reports_store = store = ReportsStore(":memory:")

    transport = httpx.ASGITransport(app=wh.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://agent") as client:
        responses = await asyncio.gather(
            *(client.post("/alerts/webhook", json=_payload(i)) for i in range(BURST))
        )
        codes = [r.status_code for r in responses]
        limit = wh.ALERT_QUEUE_MAX_SIZE
        assert codes.count(200) == limit
        assert codes.count(503) == BURST - limit

        worker = asyncio.create_task(wh._worker())
        try:
            # The API keeps answering while the backlog is being processed.
            health = await asyncio.wait_for(client.get("/healthz"), timeout=1)
            assert health.status_code == 200
            assert not wh.state.queue.empty()
            await asyncio.wait_for(wh.state.queue.join(), timeout=60)
        finally:
            worker.cancel()

    assert provider.max_running == 1
    accepted = {f"Alert{i:03d}" for i, code in enumerate(codes) if code == 200}
    reports = store.list_reports()
    assert len(reports) == limit
    # Every accepted alert got exactly one report of its own.
    investigated = {name for r in reports for name in accepted if name in r.raw_diagnosis}
    assert investigated == accepted
    store.close()
