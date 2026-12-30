"""Resilience: the language model answers slowly or not at all.

The real provider SDKs talk to a local HTTP server, so the timeouts and
retries being tested are the ones used in production.
"""

from __future__ import annotations

import asyncio
import json
import time
from contextlib import asynccontextmanager

import pytest

import webhook_server as wh
from agent_core.agent.loop import AgentLoop
from agent_core.config import Settings, build_provider
from agent_core.incident import IncidentMeta
from agent_core.llm.base import Message, Role
from agent_core.reports_store import ReportsStore
from agent_core.tools.registry import ToolRegistry

# One attempt plus the two retries both SDKs make by default.
ATTEMPTS = 3

CHAT_COMPLETION = {
    "id": "chatcmpl-1",
    "object": "chat.completion",
    "created": 0,
    "model": "fake",
    "choices": [
        {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}
    ],
}


@asynccontextmanager
async def llm_server(delay: float | None):
    """Answers each request after `delay` seconds; None means never."""
    requests: list[float] = []
    release = asyncio.Event()

    async def handle(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        headers = head.decode("latin-1").lower()
        if "content-length:" in headers:
            length = int(headers.split("content-length:")[1].split("\r\n")[0])
            await reader.readexactly(length)
        requests.append(time.monotonic())
        if delay is None:
            await release.wait()
        else:
            await asyncio.sleep(delay)
            body = json.dumps(CHAT_COMPLETION).encode()
            writer.write(
                b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                b"Connection: close\r\nContent-Length: %d\r\n\r\n%s" % (len(body), body)
            )
            await writer.drain()
        writer.close()

    server = await asyncio.start_server(handle, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]
    try:
        yield f"http://127.0.0.1:{port}", requests
    finally:
        release.set()
        server.close()


def _provider(name: str, url: str, monkeypatch, timeout: float):
    monkeypatch.setenv("OPENAI_BASE_URL", f"{url}/v1")
    monkeypatch.setenv("ANTHROPIC_BASE_URL", url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    return build_provider(
        Settings(
            _env_file=None,
            llm_provider=name,
            openai_api_key="test",
            anthropic_api_key="test",
            ollama_base_url=url,
            llm_timeout_seconds=timeout,
        )
    )


@pytest.mark.parametrize("name", ["openai", "anthropic", "ollama"])
async def test_silent_model_raises_after_timeout_and_retries(name, monkeypatch):
    async with llm_server(delay=None) as (url, requests):
        provider = _provider(name, url, monkeypatch, timeout=0.5)

        started = time.monotonic()
        with pytest.raises(Exception) as error:
            await asyncio.wait_for(
                provider.complete([Message(role=Role.USER, content="alert")]), timeout=20
            )

    assert error.type.__name__ == "APITimeoutError"
    assert len(requests) == ATTEMPTS
    assert time.monotonic() - started < 10


async def test_slow_model_within_the_limit_still_answers(monkeypatch):
    async with llm_server(delay=1) as (url, requests):
        provider = _provider("openai", url, monkeypatch, timeout=5)

        state = await AgentLoop(provider=provider, tools=ToolRegistry()).run("alert")

    assert state.messages[-1].content == "ok"
    assert len(requests) == 1


async def test_silent_model_does_not_block_the_queue(tmp_path, monkeypatch):
    async with llm_server(delay=None) as (url, _):
        monkeypatch.setattr(wh, "state", wh.AppState())
        wh.state.settings = Settings(_env_file=None, report_output_dir=str(tmp_path))
        wh.state.provider = _provider("openai", url, monkeypatch, timeout=0.3)
        wh.state.registry = ToolRegistry()
        wh.state.reports_store = store = ReportsStore(":memory:")
        for service in ("checkout", "payment"):
            wh.state.queue.put_nowait(
                wh.QueuedIncident(description="alert", meta=IncidentMeta(service, "critical"))
            )

        worker = asyncio.create_task(wh._worker())
        try:
            await asyncio.wait_for(wh.state.queue.join(), timeout=40)
        finally:
            worker.cancel()

    # Both alerts end as readable reports that say the diagnosis failed.
    reports = store.list_reports()
    assert sorted(r.service for r in reports) == ["checkout", "payment"]
    assert all("APITimeoutError" in r.raw_diagnosis for r in reports)
    store.close()


def test_llm_timeout_is_configurable():
    assert Settings(_env_file=None).llm_timeout_seconds == 120
    with pytest.raises(ValueError):
        Settings(_env_file=None, llm_timeout_seconds=0)
