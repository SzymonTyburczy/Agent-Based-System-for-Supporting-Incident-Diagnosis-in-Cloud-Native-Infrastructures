"""Resilience: the MCP server is unreachable, dies, hangs or is restarted.

A real MCP server (SSE transport) runs in a child process on a local port, so
the failures are produced by the network and not by a mocked session.
"""

from __future__ import annotations

import socket
import subprocess
import sys
import time

import pytest

import webhook_server as wh
from agent_core.agent.loop import AgentLoop
from agent_core.config import Settings
from agent_core.llm.base import LLMProvider, LLMResponse, Role, ToolCall
from agent_core.tools.mcp_client import MCPServerConnection
from agent_core.tools.registry import ToolRegistry

SERVER_CODE = """
import asyncio, sys
from mcp.server.fastmcp import FastMCP

mcp = FastMCP("fake", port=int(sys.argv[1]), log_level="CRITICAL")

@mcp.tool()
def ping() -> str:
    return "pong"

@mcp.tool()
async def hang() -> str:
    await asyncio.sleep(3600)
    return "too late"

mcp.run(transport="sse")
"""


class FakeMCPServer:
    def __init__(self) -> None:
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            self.port = sock.getsockname()[1]
        self.url = f"http://127.0.0.1:{self.port}/sse"
        self._process: subprocess.Popen | None = None

    def start(self) -> None:
        self._process = subprocess.Popen(
            [sys.executable, "-c", SERVER_CODE, str(self.port)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            try:
                socket.create_connection(("127.0.0.1", self.port), 0.2).close()
                return
            except OSError:
                time.sleep(0.1)
        self.stop()
        raise RuntimeError("fake MCP server did not start")

    def stop(self) -> None:
        if self._process is not None:
            self._process.kill()
            self._process.wait()
            self._process = None


@pytest.fixture
def server():
    fake = FakeMCPServer()
    fake.start()
    yield fake
    fake.stop()


async def _tools(connection: MCPServerConnection) -> dict:
    return {tool.name: tool for tool in await connection.discover_tools()}


async def test_agent_does_not_start_without_the_mcp_server(tmp_path, monkeypatch):
    unreachable = FakeMCPServer()  # a free port with nothing listening
    settings = Settings(
        _env_file=None,
        openai_api_key="test",
        mcp_grafana_url=unreachable.url,
        reports_db_path=str(tmp_path / "reports.db"),
    )
    monkeypatch.setattr(wh, "_settings", settings)
    monkeypatch.setattr(wh, "state", wh.AppState())

    with pytest.raises(Exception):
        async with wh.lifespan(wh.app):
            pass

    assert wh.state.worker_task is None


async def test_investigation_finishes_when_the_server_dies_midway(server):
    class Provider(LLMProvider):
        """Calls the tool, loses the server, calls it again, then answers."""

        def __init__(self) -> None:
            self.turn = 0

        async def complete(self, messages, tools=None, **kwargs):
            self.turn += 1
            if self.turn == 2:
                server.stop()
            if self.turn <= 2:
                call = ToolCall(id=f"call_{self.turn}", name="ping", arguments={})
                return LLMResponse(content=None, tool_calls=[call])
            return LLMResponse(content="Diagnosis from partial data.", tool_calls=[])

    async with MCPServerConnection(server.url, timeout=10) as connection:
        registry = ToolRegistry()
        registry.register_many(await connection.discover_tools())

        state = await AgentLoop(provider=Provider(), tools=registry).run("alert")

    first, second = [m.content for m in state.messages if m.role == Role.TOOL]
    assert first == "pong"
    assert "MCP call failed" in second
    assert state.messages[-1].content == "Diagnosis from partial data."


async def test_hung_tool_call_is_cut_off_by_the_timeout(server):
    async with MCPServerConnection(server.url, timeout=1) as connection:
        tools = await _tools(connection)

        session = connection.session
        started = time.monotonic()
        result = await tools["hang"].execute()
        elapsed = time.monotonic() - started

        assert not result.success
        assert "Timed out" in result.error
        assert elapsed < 5
        # One slow tool does not take the connection down or reconnect it.
        assert (await tools["ping"].execute()).success
        assert connection.session is session


async def test_tools_work_again_after_a_server_restart(server):
    async with MCPServerConnection(server.url, timeout=10) as connection:
        tools = await _tools(connection)
        assert (await tools["ping"].execute()).success

        server.stop()
        server.start()
        result = await tools["ping"].execute()

        assert result.success
        assert result.data == "pong"


async def test_tools_recover_after_the_server_was_down(server):
    async with MCPServerConnection(server.url, timeout=10) as connection:
        tools = await _tools(connection)
        server.stop()

        # Twice: the second call starts with no session at all.
        for _ in range(2):
            result = await tools["ping"].execute()
            assert not result.success
            assert "unreachable" in result.error

        server.start()
        assert (await tools["ping"].execute()).success


def test_mcp_timeout_is_configurable():
    assert Settings(_env_file=None).mcp_timeout_seconds == 60
    assert Settings(_env_file=None, mcp_timeout_seconds=5).mcp_timeout_seconds == 5
