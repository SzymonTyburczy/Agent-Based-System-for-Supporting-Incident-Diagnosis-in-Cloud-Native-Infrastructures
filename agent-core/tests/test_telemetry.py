from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import httpx
import pytest
from fastapi.testclient import TestClient
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter
from prometheus_client import CollectorRegistry, generate_latest

import webhook_server as wh
from agent_core.agent.loop import AgentConfig, AgentLoop
from agent_core.citations import citation_scope
from agent_core.config import Settings
from agent_core.incident import IncidentMeta, extract_incident_meta_from_webhook
from agent_core.llm.anthropic_provider import AnthropicProvider
from agent_core.llm.base import LLMProvider, LLMResponse, Message, Role, TokenUsage, ToolCall
from agent_core.llm.ollama_provider import OllamaProvider
from agent_core.llm.openai_provider import OpenAIProvider
from agent_core.report import generate_report
from agent_core.report_events import ReportEventBroadcaster
from agent_core.reports_store import ReportsStore
from agent_core.telemetry import TelemetryClient, telemetry_scope
from agent_core.tools.base import Tool, ToolResult
from agent_core.tools.rag import SearchKnowledgeBaseTool
from agent_core.tools.registry import ToolRegistry


class ScriptedTelemetryProvider(LLMProvider):
    provider_name = "anthropic"

    def __init__(self, responses: list[LLMResponse], model: str = "claude-haiku-5-5") -> None:
        self._responses = list(responses)
        self._model = model

    async def complete(self, messages, tools=None, **kwargs):
        return self._responses.pop(0)


class FailingTool(Tool):
    name = "broken_tool"
    description = "Always fails"
    parameters_schema = {"type": "object", "properties": {}}

    async def execute(self) -> ToolResult:
        return ToolResult(success=False, error="connection refused")


class EchoTool(Tool):
    name = "echo"
    description = "Echoes input"
    parameters_schema = {
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    }

    async def execute(self, text: str) -> ToolResult:
        return ToolResult(success=True, data=text)


def test_settings_accepts_langfuse_host_and_base_url():
    s1 = Settings(_env_file=None, LANGFUSE_HOST="http://lf-host:3000")
    s2 = Settings(_env_file=None, langfuse_base_url="http://lf-base:3000")
    assert s1.langfuse_base_url == "http://lf-host:3000"
    assert s2.langfuse_base_url == "http://lf-base:3000"


def test_extract_incident_meta_includes_alertname():
    meta = extract_incident_meta_from_webhook(
        {
            "status": "firing",
            "groupLabels": {"alertname": "AdServiceHighCpu", "service": "ad", "severity": "warning"},
            "alerts": [{"status": "firing", "labels": {"alertname": "AdServiceHighCpu"}}],
        }
    )
    assert meta.alertname == "AdServiceHighCpu"
    assert meta.service == "ad"
    assert meta.severity == "warning"


@pytest.mark.asyncio
async def test_openai_and_ollama_providers_extract_usage_and_model():
    provider = OpenAIProvider(api_key="test", model="gpt-4.1")
    fake_raw = SimpleNamespace(
        model="gpt-4.1-2026-01-01",
        usage=SimpleNamespace(
            prompt_tokens=120,
            completion_tokens=45,
            prompt_tokens_details=SimpleNamespace(cached_tokens=30),
        ),
        choices=[
            SimpleNamespace(
                finish_reason="stop",
                message=SimpleNamespace(content="Root cause found.", tool_calls=[]),
            )
        ],
    )

    async def fake_create(**kwargs):
        return fake_raw

    provider._client = SimpleNamespace(chat=SimpleNamespace(completions=SimpleNamespace(create=fake_create)))
    resp = await provider.complete([Message(role=Role.USER, content="hi")])

    assert resp.model == "gpt-4.1-2026-01-01"
    assert resp.usage == TokenUsage(
        input_tokens=120,
        output_tokens=45,
        cache_read_input_tokens=30,
        cache_creation_input_tokens=0,
    )
    assert OllamaProvider(model="llama3.2:3b").provider_name == "ollama"


@pytest.mark.asyncio
async def test_anthropic_provider_extracts_usage_and_model():
    provider = AnthropicProvider(api_key="test", model="claude-haiku-5-5")
    fake_raw = SimpleNamespace(
        model="claude-haiku-5-5-20260401",
        stop_reason="end_turn",
        content=[SimpleNamespace(type="text", text="Diagnosis text")],
        usage=SimpleNamespace(
            input_tokens=200,
            output_tokens=80,
            cache_read_input_tokens=50,
            cache_creation_input_tokens=10,
        ),
    )

    async def fake_create(**kwargs):
        return fake_raw

    provider._client = SimpleNamespace(messages=SimpleNamespace(create=fake_create))
    resp = await provider.complete([Message(role=Role.USER, content="hi")])

    assert resp.model == "claude-haiku-5-5-20260401"
    assert resp.usage == TokenUsage(
        input_tokens=200,
        output_tokens=80,
        cache_read_input_tokens=50,
        cache_creation_input_tokens=10,
    )


@pytest.mark.asyncio
async def test_rag_tool_populates_results_count_metadata_without_leaking_to_text(monkeypatch):
    hit = {
        "text": "Runbook excerpt",
        "score": 0.91,
        "doc_id": "doc-1",
        "title": "Runbook",
        "section_path": ["CPU"],
        "author": "SRE",
        "doc_date": "2026-10-01",
        "chunk_index": 0,
        "file_name": "cpu.md",
    }
    orig_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={"results": [hit, {**hit, "chunk_index": 1, "score": 0.72}], "embedding_model": "qwen3", "collection": "kb"},
        )
    )
    monkeypatch.setattr(
        "agent_core.tools.rag.httpx.AsyncClient",
        lambda **kwargs: orig_client(transport=transport, **kwargs),
    )

    result = await SearchKnowledgeBaseTool("http://rag").execute("high cpu")
    assert result.success is True
    assert result.metadata["results_count"] == 2
    assert result.metadata["top_score"] == 0.91
    assert "results_count" not in result.as_text()


@pytest.mark.asyncio
async def test_telemetry_scope_accumulates_stats_prometheus_and_otel_spans(monkeypatch):
    hit = {
        "text": "Check CPU throttling.",
        "score": 0.88,
        "doc_id": "doc-1",
        "title": "CPU runbook",
        "section_path": ["CPU"],
        "author": "SRE",
        "doc_date": "2026-10-01",
        "chunk_index": 0,
        "file_name": "cpu.md",
    }
    orig_client = httpx.AsyncClient
    transport = httpx.MockTransport(
        lambda _req: httpx.Response(
            200,
            json={"results": [hit], "embedding_model": "qwen3", "collection": "kb"},
        )
    )
    monkeypatch.setattr(
        "agent_core.tools.rag.httpx.AsyncClient",
        lambda **kwargs: orig_client(transport=transport, **kwargs),
    )

    registry = ToolRegistry()
    registry.register(SearchKnowledgeBaseTool("http://rag"))
    registry.register(FailingTool())
    registry.register(EchoTool())

    provider = ScriptedTelemetryProvider(
        [
            LLMResponse(
                content=None,
                tool_calls=[
                    ToolCall(id="c1", name="search_knowledge_base", arguments={"query": "cpu"}),
                    ToolCall(id="c2", name="broken_tool", arguments={}),
                ],
                model="claude-haiku-5-5",
                usage=TokenUsage(input_tokens=100, output_tokens=30),
            ),
            LLMResponse(
                content=None,
                tool_calls=[ToolCall(id="c3", name="echo", arguments={"text": "ok"})],
                model="claude-haiku-5-5",
                usage=TokenUsage(input_tokens=140, output_tokens=20),
            ),
            # Budget exhausted (max_iterations=2) -> wrap-up call
            LLMResponse(
                content="AdService CPU spike [KB1].",
                tool_calls=[],
                model="claude-haiku-5-5",
                usage=TokenUsage(input_tokens=180, output_tokens=40),
            ),
            # generate_report call
            LLMResponse(
                content=json.dumps(
                    {
                        "title": "AdService High CPU",
                        "summary": "AdService CPU spike.",
                        "problem": "AdService CPU spike [KB1].",
                        "error_sources": ["adservice"],
                        "remediations": ["Scale adservice"],
                    }
                ),
                tool_calls=[],
                model="claude-haiku-5-5",
                usage=TokenUsage(input_tokens=90, output_tokens=50),
            ),
        ]
    )

    prom_registry = CollectorRegistry()
    span_exporter = InMemorySpanExporter()
    telemetry = TelemetryClient(
        registry=prom_registry,
        span_exporter=span_exporter,
        otel_service_name="agent-core-test",
    )

    async with telemetry_scope(
        telemetry,
        trigger="webhook",
        provider="anthropic",
        model="claude-haiku-5-5",
        environment="otel-demo",
        rag_enabled=True,
        max_iterations=2,
        incident_input="AdServiceHighCpu firing",
        service="ad",
        severity="warning",
        alertname="AdServiceHighCpu",
    ) as session:
        loop = AgentLoop(provider=provider, tools=registry, config=AgentConfig(max_iterations=2))
        with citation_scope() as ledger:
            state = await loop.run("AdServiceHighCpu firing")
            report = await generate_report(provider, state.messages[-1].content or "", ledger)
        session.record_report(
            report_id="rep-123",
            report_dict=report.to_dict(),
            citation_count=len(report.citations),
        )

    stats = session.stats
    assert stats.iterations_used == 2
    assert stats.wrapup_needed is True
    assert stats.tool_calls_count == 3
    assert stats.tool_errors_count == 1
    assert stats.rag_searches_count == 1
    assert stats.rag_results_count == 1
    assert stats.llm_calls_count == 4
    assert stats.input_tokens == 510
    assert stats.output_tokens == 140
    assert stats.max_context_messages >= 4
    assert stats.max_context_chars > 0
    assert stats.report_id == "rep-123"
    assert stats.citation_count == 1

    prom_text = generate_latest(prom_registry).decode("utf-8")
    for metric_name in (
        "idar_investigations_total",
        "idar_investigation_duration_seconds_count",
        "idar_investigation_stage_duration_seconds_count",
        "idar_agent_iterations_count",
        "idar_agent_wrapups_total",
        "idar_tool_calls_total",
        "idar_tool_errors_total",
        "idar_llm_requests_total",
        "idar_llm_request_duration_seconds_count",
        "idar_llm_context_messages_count",
        "idar_llm_context_chars_count",
        "idar_llm_tokens_total",
        "idar_rag_search_results_count",
    ):
        assert metric_name in prom_text

    spans = span_exporter.get_finished_spans()
    span_names = {s.name for s in spans}
    assert {
        "incident_investigation",
        "agent_loop",
        "iteration-0",
        "iteration-1",
        "wrapup",
        "llm.agent_loop",
        "llm.wrapup",
        "tool.search_knowledge_base",
        "tool.broken_tool",
        "tool.echo",
        "report_generation",
        "llm.report_generation",
    }.issubset(span_names)

    root_span = next(s for s in spans if s.name == "incident_investigation")
    assert root_span.attributes["agent.iterations_used"] == 2
    assert root_span.attributes["agent.tool_calls_count"] == 3
    assert root_span.attributes["agent.tool_errors_count"] == 1
    assert root_span.attributes["agent.wrapup_needed"] is True
    assert root_span.attributes["rag.results_count"] == 1
    assert root_span.attributes["gen_ai.usage.input_tokens"] == 510
    assert root_span.attributes["gen_ai.usage.output_tokens"] == 140


@pytest.mark.asyncio
async def test_real_langfuse_sdk_v4_trace_and_scores_with_in_memory_exporter(monkeypatch):
    from langfuse import Langfuse
    from langfuse._client.resource_manager import LangfuseResourceManager
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import SimpleSpanProcessor

    exporter = InMemorySpanExporter()
    provider = TracerProvider()
    provider.add_span_processor(SimpleSpanProcessor(exporter))

    pk = "pk-lf-test-unit"
    LangfuseResourceManager._instances.pop(pk, None)
    lf = Langfuse(
        public_key=pk,
        secret_key="sk-lf-test-unit",
        base_url="http://localhost:3001",
        environment="test",
        tracer_provider=provider,
        should_export_span=lambda _s: True,
    )
    recorded_scores: list[dict] = []
    monkeypatch.setattr(lf, "create_score", lambda **kw: recorded_scores.append(kw))
    monkeypatch.setattr(lf, "flush", lambda: None)

    try:
        telemetry = TelemetryClient(
            metrics_enabled=False,
            langfuse_client=lf,
        )
        llm = ScriptedTelemetryProvider(
            [
                LLMResponse(
                    content=None,
                    tool_calls=[ToolCall(id="e1", name="echo", arguments={"text": "ping"})],
                    model="claude-haiku-5-5",
                    usage=TokenUsage(input_tokens=50, output_tokens=10),
                ),
                LLMResponse(
                    content="Done.",
                    tool_calls=[],
                    model="claude-haiku-5-5",
                    usage=TokenUsage(input_tokens=70, output_tokens=15),
                ),
            ]
        )
        registry = ToolRegistry()
        registry.register(EchoTool())

        async with telemetry_scope(
            telemetry,
            trigger="manual",
            provider="anthropic",
            model="claude-haiku-5-5",
            environment="otel-demo",
            rag_enabled=False,
            max_iterations=4,
            incident_input="Test incident",
        ) as session:
            await AgentLoop(provider=llm, tools=registry, config=AgentConfig(max_iterations=4)).run(
                "Test incident"
            )
            session.record_report(report_id="r1", report_dict={"title": "Test"}, citation_count=0)

        span_names = {s.name for s in exporter.get_finished_spans()}
        assert {"incident_investigation", "agent_loop", "iteration-0", "llm.agent_loop", "echo"}.issubset(
            span_names
        )

        score_map = {s["name"]: s["value"] for s in recorded_scores}
        assert score_map["iterations_used"] == 2.0
        assert score_map["tool_calls_count"] == 1.0
        assert score_map["tool_errors_count"] == 0.0
        assert score_map["wrapup_needed"] == 0.0
        assert score_map["rag_used"] == 0.0
        assert score_map["rag_results_count"] == 0.0
        assert score_map["time_to_report_seconds"] >= 0.0
    finally:
        try:
            lf.shutdown()
        except Exception:
            pass
        LangfuseResourceManager._instances.pop(pk, None)


def test_metrics_endpoint_returns_prometheus_payload_and_respects_flag():
    reg = CollectorRegistry()
    telemetry = TelemetryClient(registry=reg)
    wh.state.settings = Settings(_env_file=None, metrics_enabled=True)
    wh.state.telemetry = telemetry

    client = TestClient(wh.app)
    resp = client.get("/metrics")
    assert resp.status_code == 200
    assert "idar_investigations_total" in resp.text

    wh.state.settings.metrics_enabled = False
    disabled = client.get("/metrics")
    assert disabled.status_code == 404


@pytest.mark.asyncio
async def test_webhook_worker_updates_telemetry_and_queue_depth(tmp_path, monkeypatch):
    reg = CollectorRegistry()
    exporter = InMemorySpanExporter()
    telemetry = TelemetryClient(registry=reg, span_exporter=exporter)

    settings = Settings(_env_file=None, report_output_dir=str(tmp_path), agent_max_iterations=3)
    store = ReportsStore(":memory:")
    broadcaster = ReportEventBroadcaster()
    provider = ScriptedTelemetryProvider(
        [
            LLMResponse(
                content="Service healthy.",
                tool_calls=[],
                model="claude-haiku-5-5",
                usage=TokenUsage(input_tokens=60, output_tokens=15),
            ),
            LLMResponse(
                content=json.dumps(
                    {
                        "title": "Healthy",
                        "summary": "No issues.",
                        "problem": "Service healthy.",
                        "error_sources": [],
                        "remediations": [],
                    }
                ),
                tool_calls=[],
                model="claude-haiku-5-5",
                usage=TokenUsage(input_tokens=40, output_tokens=20),
            ),
        ]
    )

    monkeypatch.setattr(wh.state, "settings", settings)
    monkeypatch.setattr(wh.state, "provider", provider)
    monkeypatch.setattr(wh.state, "registry", ToolRegistry())
    monkeypatch.setattr(wh.state, "reports_store", store)
    monkeypatch.setattr(wh.state, "broadcaster", broadcaster)
    monkeypatch.setattr(wh.state, "telemetry", telemetry)
    monkeypatch.setattr(wh.state, "queue", asyncio.Queue())

    worker = asyncio.create_task(wh._worker())
    try:
        await wh.state.queue.put(
            wh.QueuedIncident(
                description="HighCPU",
                meta=IncidentMeta(service="ad", severity="warning", alertname="AdServiceHighCpu"),
            )
        )
        await asyncio.wait_for(wh.state.queue.join(), timeout=5)
    finally:
        worker.cancel()

    [root_span] = [s for s in exporter.get_finished_spans() if s.name == "incident_investigation"]
    assert root_span.attributes["alert.service"] == "ad"
    assert root_span.attributes["alert.name"] == "AdServiceHighCpu"
    assert root_span.attributes["gen_ai.usage.input_tokens"] == 100
    assert root_span.attributes["gen_ai.usage.output_tokens"] == 35
    assert root_span.attributes["agent.time_to_report_seconds"] >= 0.0
    assert telemetry.prom.queue_depth._value.get() == 0
    store.close()
