"""Resilience: the agent process is killed in the middle of an investigation.

The first agent is a real child process: it finishes one investigation, hangs
in the second one with a third still queued, and is then killed. The test
process plays the restarted agent over the same SQLite database.
"""

from __future__ import annotations

import asyncio
import subprocess
import sys
from pathlib import Path

import webhook_server as wh
from agent_core.config import Settings
from agent_core.incident import IncidentMeta
from agent_core.llm.base import LLMProvider, LLMResponse
from agent_core.reports_store import ReportsStore
from agent_core.tools.registry import ToolRegistry

AGENT_CORE_DIR = Path(__file__).resolve().parents[1]

CHILD_CODE = """
import asyncio, sys
from tests.test_resilience_restart import run_agent_until_stuck
asyncio.run(run_agent_until_stuck(sys.argv[1]))
"""


class Provider(LLMProvider):
    """Echoes the incident back; hangs forever on an incident called "stuck"."""

    async def complete(self, messages, tools=None, **kwargs):
        incident = messages[-1].content
        if tools is not None and incident == "stuck":
            print("STUCK", flush=True)
            await asyncio.sleep(3600)
        return LLMResponse(content=incident, tool_calls=[])


def _wire_agent(directory: str) -> None:
    wh.state = wh.AppState()
    wh.state.settings = Settings(_env_file=None, report_output_dir=directory)
    wh.state.provider = Provider()
    wh.state.registry = ToolRegistry()
    wh.state.reports_store = ReportsStore(Path(directory) / "reports.db")


def _incident(description: str) -> wh.QueuedIncident:
    return wh.QueuedIncident(description=description, meta=IncidentMeta("checkout", "critical"))


async def run_agent_until_stuck(directory: str) -> None:
    _wire_agent(directory)
    for description in ("first", "stuck", "waiting"):
        wh.state.queue.put_nowait(_incident(description))
    await wh._worker()


def _kill_agent_mid_investigation(directory: Path) -> None:
    process = subprocess.Popen(
        [sys.executable, "-c", CHILD_CODE, str(directory)],
        cwd=AGENT_CORE_DIR,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    try:
        assert process.stdout.readline().strip() == "STUCK"
    finally:
        process.kill()
        process.wait()


async def test_restart_keeps_finished_reports_and_loses_the_queue(tmp_path, monkeypatch):
    await asyncio.to_thread(_kill_agent_mid_investigation, tmp_path)

    monkeypatch.setattr(wh, "state", wh.state)  # restore the module state afterwards
    _wire_agent(str(tmp_path))
    store = wh.state.reports_store

    # The finished report survived; the interrupted one left nothing half-written.
    assert [r.raw_diagnosis for r in store.list_reports()] == ["first"]
    # The queue lives in memory, so "stuck" and "waiting" are gone.
    assert wh.state.queue.empty()

    # A redelivered alert is investigated normally by the restarted agent.
    wh.state.queue.put_nowait(_incident("waiting"))
    worker = asyncio.create_task(wh._worker())
    try:
        await asyncio.wait_for(wh.state.queue.join(), timeout=10)
    finally:
        worker.cancel()
    assert sorted(r.raw_diagnosis for r in store.list_reports()) == ["first", "waiting"]
    store.close()
