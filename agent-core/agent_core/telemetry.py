"""Observability for agent-core: Langfuse tracing, OTLP (Tempo), and Prometheus metrics.

Design goals:
- Safe by default: missing Langfuse keys or an unreachable OTLP endpoint never
  block startup or fail an incident investigation.
- One instrumentation point: `telemetry_scope` wraps each investigation and
  exposes `current_investigation()` via a ContextVar (matching citations.py),
  feeding Langfuse observations/scores, OpenTelemetry spans, and Prometheus
  histograms/counters from the same timings and token counts.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
import uuid
from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, AsyncIterator, Iterator

from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter
from opentelemetry.trace import Status, StatusCode, Tracer
from prometheus_client import REGISTRY, CollectorRegistry, Counter, Gauge, Histogram

if TYPE_CHECKING:
    from agent_core.config import Settings
    from agent_core.llm.base import LLMProvider, LLMResponse, Message, ToolSchema
    from agent_core.tools.base import ToolResult
    from agent_core.tools.registry import ToolRegistry

logger = logging.getLogger(__name__)

# Cap large tool outputs / message payloads stored on trace spans so a single
# noisy Loki query cannot bloat span exports while keeping full diagnostic context.
_MAX_SPAN_TEXT_CHARS = 50_000


def _truncate_text(text: str | None, limit: int = _MAX_SPAN_TEXT_CHARS) -> str | None:
    if text is None or len(text) <= limit:
        return text
    return f"{text[:limit]}... [truncated {len(text) - limit} chars]"


def serialize_messages(messages: list[Message]) -> list[dict[str, Any]]:
    """Converts internal Message objects into OpenAI-style chat dicts so
    Langfuse renders multi-turn conversations cleanly in the UI.
    """
    serialized: list[dict[str, Any]] = []
    for m in messages:
        item: dict[str, Any] = {"role": m.role.value, "content": _truncate_text(m.content)}
        if m.tool_calls:
            item["tool_calls"] = [
                {
                    "id": tc.id,
                    "type": "function",
                    "function": {
                        "name": tc.name,
                        "arguments": json.dumps(tc.arguments, ensure_ascii=False, default=str),
                    },
                }
                for tc in m.tool_calls
            ]
        if m.tool_call_id:
            item["tool_call_id"] = m.tool_call_id
        if m.name:
            item["name"] = m.name
        serialized.append(item)
    return serialized


def count_context_chars(messages: list[Message]) -> int:
    total = 0
    for m in messages:
        if m.content:
            total += len(m.content)
        for tc in m.tool_calls:
            total += len(tc.name) + len(json.dumps(tc.arguments, ensure_ascii=False, default=str))
    return total


def _serialize_llm_output(response: LLMResponse) -> dict[str, Any]:
    out: dict[str, Any] = {"role": "assistant", "content": _truncate_text(response.content)}
    if response.tool_calls:
        out["tool_calls"] = [
            {"id": tc.id, "name": tc.name, "arguments": tc.arguments}
            for tc in response.tool_calls
        ]
    return out


def _usage_details_dict(response: LLMResponse) -> dict[str, int] | None:
    usage = response.usage
    if usage is None:
        return None
    details: dict[str, int] = {
        "input": usage.input_tokens,
        "output": usage.output_tokens,
    }
    if usage.cache_read_input_tokens:
        details["cache_read_input_tokens"] = usage.cache_read_input_tokens
    if usage.cache_creation_input_tokens:
        details["cache_creation_input_tokens"] = usage.cache_creation_input_tokens
    return details


def _extract_rag_hits(result: ToolResult) -> int:
    if not result.success:
        return 0
    if "results_count" in result.metadata:
        return int(result.metadata["results_count"])
    if isinstance(result.data, dict) and isinstance(result.data.get("results"), list):
        return len(result.data["results"])
    if isinstance(result.data, list):
        return len(result.data)
    return 0


@dataclass
class RunStats:
    """Aggregated telemetry for a single incident investigation."""

    investigation_id: str
    trigger: str
    provider: str
    model: str
    environment: str
    rag_enabled: bool
    max_iterations: int
    service: str = "unknown"
    severity: str = "unknown"
    alertname: str = "unknown"

    iterations_used: int = 0
    tool_calls_count: int = 0
    tool_errors_count: int = 0
    wrapup_needed: bool = False
    rag_searches_count: int = 0
    rag_results_count: int = 0

    llm_calls_count: int = 0
    llm_duration_seconds: float = 0.0
    loop_duration_seconds: float = 0.0
    report_duration_seconds: float = 0.0
    report_save_duration_seconds: float = 0.0
    queue_wait_seconds: float = 0.0
    time_to_report_seconds: float = 0.0

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_input_tokens: int = 0
    cache_creation_input_tokens: int = 0
    max_context_messages: int = 0
    max_context_chars: int = 0

    report_id: str | None = None
    citation_count: int = 0
    status: str = "ok"
    error_message: str | None = None

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            "investigation_id": self.investigation_id,
            "trigger": self.trigger,
            "provider": self.provider,
            "model": self.model,
            "environment": self.environment,
            "service": self.service,
            "severity": self.severity,
            "alertname": self.alertname,
            "rag_enabled": self.rag_enabled,
            "max_iterations": self.max_iterations,
            "iterations_used": self.iterations_used,
            "tool_calls_count": self.tool_calls_count,
            "tool_errors_count": self.tool_errors_count,
            "wrapup_needed": self.wrapup_needed,
            "rag_searches_count": self.rag_searches_count,
            "rag_results_count": self.rag_results_count,
            "llm_calls_count": self.llm_calls_count,
            "llm_duration_seconds": round(self.llm_duration_seconds, 4),
            "loop_duration_seconds": round(self.loop_duration_seconds, 4),
            "report_duration_seconds": round(self.report_duration_seconds, 4),
            "report_save_duration_seconds": round(self.report_save_duration_seconds, 4),
            "queue_wait_seconds": round(self.queue_wait_seconds, 4),
            "time_to_report_seconds": round(self.time_to_report_seconds, 4),
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cache_read_input_tokens": self.cache_read_input_tokens,
            "cache_creation_input_tokens": self.cache_creation_input_tokens,
            "max_context_messages": self.max_context_messages,
            "max_context_chars": self.max_context_chars,
            "report_id": self.report_id,
            "citation_count": self.citation_count,
            "status": self.status,
            "error_message": self.error_message,
        }


class PrometheusMetrics:
    """Prometheus metric definitions for FR-24 / Grafana dashboards."""

    def __init__(self, registry: CollectorRegistry = REGISTRY) -> None:
        self.registry = registry
        self.investigations_total = Counter(
            "idar_investigations_total",
            "Total incident investigations completed.",
            labelnames=("provider", "model", "trigger", "wrapup_needed", "rag_used", "status"),
            registry=registry,
        )
        self.investigation_duration_seconds = Histogram(
            "idar_investigation_duration_seconds",
            "Total time from alert delivery / investigation start to stored report.",
            labelnames=("provider", "model", "trigger", "rag_used"),
            buckets=(5, 10, 20, 30, 45, 60, 90, 120, 180, 300, 600),
            registry=registry,
        )
        self.stage_duration_seconds = Histogram(
            "idar_investigation_stage_duration_seconds",
            "Duration of individual investigation stages.",
            labelnames=("stage", "provider", "model"),
            buckets=(0.1, 0.5, 1, 2, 5, 10, 20, 30, 60, 120, 300),
            registry=registry,
        )
        self.agent_iterations = Histogram(
            "idar_agent_iterations",
            "Number of ReAct loop iterations executed per investigation.",
            labelnames=("provider", "model", "wrapup_needed"),
            buckets=(1, 2, 3, 4, 5, 6, 8, 10, 12, 16, 20),
            registry=registry,
        )
        self.agent_wrapups_total = Counter(
            "idar_agent_wrapups_total",
            "Total investigations that exhausted max_iterations and required a wrap-up call.",
            labelnames=("provider", "model"),
            registry=registry,
        )
        self.tool_calls_total = Counter(
            "idar_tool_calls_total",
            "Total tool invocations executed by the agent.",
            labelnames=("tool_name", "provider", "model"),
            registry=registry,
        )
        self.tool_errors_total = Counter(
            "idar_tool_errors_total",
            "Total failed tool invocations.",
            labelnames=("tool_name", "provider", "model"),
            registry=registry,
        )
        self.tool_duration_seconds = Histogram(
            "idar_tool_duration_seconds",
            "Duration of individual tool executions.",
            labelnames=("tool_name",),
            buckets=(0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20, 30),
            registry=registry,
        )
        self.llm_requests_total = Counter(
            "idar_llm_requests_total",
            "Total LLM completion requests.",
            labelnames=("provider", "model", "stage", "status"),
            registry=registry,
        )
        self.llm_request_duration_seconds = Histogram(
            "idar_llm_request_duration_seconds",
            "Latency of individual LLM completion calls.",
            labelnames=("provider", "model", "stage"),
            buckets=(0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120),
            registry=registry,
        )
        self.llm_context_messages = Histogram(
            "idar_llm_context_messages",
            "Number of messages in the prompt context sent to the LLM.",
            labelnames=("provider", "model"),
            buckets=(2, 4, 6, 10, 15, 20, 30, 40, 60),
            registry=registry,
        )
        self.llm_context_chars = Histogram(
            "idar_llm_context_chars",
            "Approximate character size of the prompt context sent to the LLM.",
            labelnames=("provider", "model"),
            buckets=(1000, 2500, 5000, 10000, 20000, 40000, 80000, 160000),
            registry=registry,
        )
        self.llm_tokens_total = Counter(
            "idar_llm_tokens_total",
            "Total LLM tokens consumed.",
            labelnames=("provider", "model", "token_type"),
            registry=registry,
        )
        self.rag_search_results = Histogram(
            "idar_rag_search_results",
            "Number of knowledge-base hits returned per search_knowledge_base call.",
            buckets=(0, 1, 2, 3, 5, 10, 20),
            registry=registry,
        )
        self.queue_depth = Gauge(
            "idar_investigation_queue_depth",
            "Number of pending incidents waiting in the webhook investigation queue.",
            registry=registry,
        )


_DEFAULT_PROM_METRICS: PrometheusMetrics | None = None


def default_prometheus_metrics() -> PrometheusMetrics:
    global _DEFAULT_PROM_METRICS
    if _DEFAULT_PROM_METRICS is None:
        _DEFAULT_PROM_METRICS = PrometheusMetrics(registry=REGISTRY)
    return _DEFAULT_PROM_METRICS


def _normalize_otlp_traces_url(endpoint: str) -> str:
    cleaned = endpoint.strip().rstrip("/")
    if cleaned.endswith("/v1/traces"):
        return cleaned
    return f"{cleaned}/v1/traces"


class TelemetryClient:
    """Manages Langfuse, OpenTelemetry (OTLP/Tempo), and Prometheus exporters."""

    def __init__(
        self,
        *,
        langfuse_public_key: str | None = None,
        langfuse_secret_key: str | None = None,
        langfuse_base_url: str = "",
        langfuse_environment: str = "",
        otel_exporter_otlp_endpoint: str = "",
        otel_service_name: str = "agent-core",
        metrics_enabled: bool = True,
        registry: CollectorRegistry | None = None,
        span_exporter: SpanExporter | None = None,
        langfuse_client: Any = None,
    ) -> None:
        self.prom: PrometheusMetrics | None = None
        if metrics_enabled:
            self.prom = (
                PrometheusMetrics(registry=registry)
                if registry is not None
                else default_prometheus_metrics()
            )

        self._langfuse: Any = langfuse_client
        self._tracer_provider: TracerProvider | None = None
        self._otel_tracer: Tracer | None = None

        has_langfuse_keys = bool((langfuse_public_key or "").strip() and (langfuse_secret_key or "").strip())
        has_otlp = bool(otel_exporter_otlp_endpoint.strip())

        if self._langfuse is None and (has_langfuse_keys or has_otlp or span_exporter is not None):
            resource = Resource.create({"service.name": otel_service_name or "agent-core"})
            self._tracer_provider = TracerProvider(resource=resource)

            if has_otlp:
                try:
                    otlp_url = _normalize_otlp_traces_url(otel_exporter_otlp_endpoint)
                    self._tracer_provider.add_span_processor(
                        BatchSpanProcessor(OTLPSpanExporter(endpoint=otlp_url))
                    )
                    logger.info("OTLP trace export enabled -> %s", otlp_url)
                except Exception as exc:
                    logger.warning("Failed to configure OTLP trace exporter: %s", exc)

            if span_exporter is not None:
                self._tracer_provider.add_span_processor(SimpleSpanProcessor(span_exporter))

            if has_langfuse_keys:
                try:
                    from langfuse import Langfuse

                    lf_kwargs: dict[str, Any] = {
                        "public_key": langfuse_public_key,
                        "secret_key": langfuse_secret_key,
                        "environment": langfuse_environment or "default",
                        "tracer_provider": self._tracer_provider,
                        # Export our full investigation/tool/retriever span tree, not only LLM spans.
                        "should_export_span": lambda _span: True,
                    }
                    if langfuse_base_url.strip():
                        lf_kwargs["base_url"] = langfuse_base_url.strip()
                    self._langfuse = Langfuse(**lf_kwargs)
                    logger.info(
                        "Langfuse tracing enabled -> %s (env=%s)",
                        langfuse_base_url.strip() or "https://cloud.langfuse.com",
                        langfuse_environment or "default",
                    )
                except Exception as exc:
                    logger.warning("Failed to initialize Langfuse client: %s", exc)
                    self._langfuse = None

            if self._langfuse is None:
                self._otel_tracer = self._tracer_provider.get_tracer("agent-core")

    @classmethod
    def from_settings(cls, settings: Settings) -> TelemetryClient:
        env = settings.langfuse_environment.strip() or settings.agent_environment.strip() or "default"
        return cls(
            langfuse_public_key=settings.langfuse_public_key,
            langfuse_secret_key=settings.langfuse_secret_key,
            langfuse_base_url=settings.langfuse_base_url,
            langfuse_environment=env,
            otel_exporter_otlp_endpoint=settings.otel_exporter_otlp_endpoint,
            otel_service_name=settings.otel_service_name,
            metrics_enabled=settings.metrics_enabled,
        )

    @property
    def langfuse_enabled(self) -> bool:
        return self._langfuse is not None

    def set_queue_depth(self, depth: int) -> None:
        if self.prom is not None:
            self.prom.queue_depth.set(depth)

    def flush(self) -> None:
        if self._langfuse is not None:
            try:
                self._langfuse.flush()
            except Exception as exc:
                logger.warning("Langfuse flush failed: %s", exc)
        if self._tracer_provider is not None:
            try:
                self._tracer_provider.force_flush(timeout_millis=5000)
            except Exception as exc:
                logger.warning("TracerProvider flush failed: %s", exc)

    def shutdown(self) -> None:
        if self._langfuse is not None:
            try:
                self._langfuse.shutdown()
            except Exception as exc:
                logger.warning("Langfuse shutdown failed: %s", exc)
        if self._tracer_provider is not None:
            try:
                self._tracer_provider.shutdown()
            except Exception as exc:
                logger.warning("TracerProvider shutdown failed: %s", exc)


class _LLMCallHandle:
    def __init__(self) -> None:
        self.response: LLMResponse | None = None
        self.error: BaseException | None = None

    def set_response(self, response: LLMResponse) -> None:
        self.response = response

    def set_error(self, exc: BaseException) -> None:
        self.error = exc


class _ToolCallHandle:
    def __init__(self) -> None:
        self.result: ToolResult | None = None

    def set_result(self, result: ToolResult) -> None:
        self.result = result


class InvestigationSession:
    """Scoped telemetry handle for one incident investigation."""

    def __init__(
        self,
        *,
        stats: RunStats,
        prom: PrometheusMetrics | None,
        langfuse: Any = None,
        otel_tracer: Tracer | None = None,
        root_obs: Any = None,
        root_otel_span: Any = None,
    ) -> None:
        self.stats = stats
        self._prom = prom
        self._langfuse = langfuse
        self._otel_tracer = otel_tracer
        self._root_obs = root_obs
        self._root_otel_span = root_otel_span
        self.output: Any = None

    @contextmanager
    def stage(
        self,
        name: str,
        *,
        as_type: str = "span",
        input_data: Any = None,
        metadata: dict[str, Any] | None = None,
    ) -> Iterator[Any]:
        started = time.monotonic()
        if self._langfuse is not None:
            with self._langfuse.start_as_current_observation(
                as_type=as_type,
                name=name,
                input=input_data,
                metadata=metadata,
            ) as obs:
                try:
                    yield obs
                finally:
                    self._record_stage_duration(name, time.monotonic() - started)
        elif self._otel_tracer is not None:
            with self._otel_tracer.start_as_current_span(name) as span:
                if metadata:
                    _set_otel_attributes(span, metadata)
                try:
                    yield span
                finally:
                    self._record_stage_duration(name, time.monotonic() - started)
        else:
            try:
                yield None
            finally:
                self._record_stage_duration(name, time.monotonic() - started)

    def _record_stage_duration(self, name: str, elapsed: float) -> None:
        if name == "agent_loop":
            self.stats.loop_duration_seconds += elapsed
        elif name == "report_generation":
            self.stats.report_duration_seconds += elapsed
        elif name == "report_save":
            self.stats.report_save_duration_seconds += elapsed
        if self._prom is not None and name in {
            "agent_loop",
            "wrapup",
            "report_generation",
            "report_save",
            "queue_wait",
        }:
            self._prom.stage_duration_seconds.labels(
                stage=name,
                provider=self.stats.provider,
                model=self.stats.model,
            ).observe(elapsed)

    @asynccontextmanager
    async def llm_call(
        self,
        *,
        stage: str,
        messages: list[Message],
        provider: LLMProvider,
    ) -> AsyncIterator[_LLMCallHandle]:
        model_hint = provider.model_name or self.stats.model
        provider_name = provider.provider_name if provider.provider_name != "unknown" else self.stats.provider
        context_messages = len(messages)
        context_chars = count_context_chars(messages)
        self.stats.max_context_messages = max(self.stats.max_context_messages, context_messages)
        self.stats.max_context_chars = max(self.stats.max_context_chars, context_chars)
        if self._prom is not None:
            self._prom.llm_context_messages.labels(provider=provider_name, model=model_hint).observe(
                context_messages
            )
            self._prom.llm_context_chars.labels(provider=provider_name, model=model_hint).observe(
                context_chars
            )

        handle = _LLMCallHandle()
        started = time.monotonic()
        meta = {
            "stage": stage,
            "context_messages": context_messages,
            "context_chars": context_chars,
        }

        if self._langfuse is not None:
            with self._langfuse.start_as_current_observation(
                as_type="generation",
                name=f"llm.{stage}",
                model=model_hint,
                input=serialize_messages(messages),
                metadata=meta,
            ) as gen:
                try:
                    yield handle
                except BaseException as exc:
                    handle.set_error(exc)
                    raise
                finally:
                    elapsed = time.monotonic() - started
                    self._finalize_llm_call(
                        handle=handle,
                        stage=stage,
                        provider_name=provider_name,
                        model_hint=model_hint,
                        elapsed=elapsed,
                        meta=meta,
                        langfuse_gen=gen,
                    )
        elif self._otel_tracer is not None:
            with self._otel_tracer.start_as_current_span(f"llm.{stage}") as span:
                _set_otel_attributes(
                    span,
                    {
                        "gen_ai.system": provider_name,
                        "gen_ai.request.model": model_hint,
                        "llm.stage": stage,
                        "llm.context_messages": context_messages,
                        "llm.context_chars": context_chars,
                    },
                )
                try:
                    yield handle
                except BaseException as exc:
                    handle.set_error(exc)
                    raise
                finally:
                    elapsed = time.monotonic() - started
                    self._finalize_llm_call(
                        handle=handle,
                        stage=stage,
                        provider_name=provider_name,
                        model_hint=model_hint,
                        elapsed=elapsed,
                        meta=meta,
                        otel_span=span,
                    )
        else:
            try:
                yield handle
            except BaseException as exc:
                handle.set_error(exc)
                raise
            finally:
                elapsed = time.monotonic() - started
                self._finalize_llm_call(
                    handle=handle,
                    stage=stage,
                    provider_name=provider_name,
                    model_hint=model_hint,
                    elapsed=elapsed,
                    meta=meta,
                )

    def _finalize_llm_call(
        self,
        *,
        handle: _LLMCallHandle,
        stage: str,
        provider_name: str,
        model_hint: str,
        elapsed: float,
        meta: dict[str, Any],
        langfuse_gen: Any = None,
        otel_span: Any = None,
    ) -> None:
        self.stats.llm_calls_count += 1
        self.stats.llm_duration_seconds += elapsed
        response = handle.response
        actual_model = (response.model if response and response.model else None) or model_hint
        if actual_model and actual_model != "unknown":
            self.stats.model = actual_model

        status = "error" if handle.error is not None else "ok"
        if self._prom is not None:
            self._prom.llm_requests_total.labels(
                provider=provider_name, model=actual_model, stage=stage, status=status
            ).inc()
            self._prom.llm_request_duration_seconds.labels(
                provider=provider_name, model=actual_model, stage=stage
            ).observe(elapsed)

        if response is not None and response.usage is not None:
            u = response.usage
            self.stats.input_tokens += u.input_tokens
            self.stats.output_tokens += u.output_tokens
            self.stats.cache_read_input_tokens += u.cache_read_input_tokens
            self.stats.cache_creation_input_tokens += u.cache_creation_input_tokens
            if self._prom is not None:
                if u.input_tokens:
                    self._prom.llm_tokens_total.labels(
                        provider=provider_name, model=actual_model, token_type="input"
                    ).inc(u.input_tokens)
                if u.output_tokens:
                    self._prom.llm_tokens_total.labels(
                        provider=provider_name, model=actual_model, token_type="output"
                    ).inc(u.output_tokens)
                if u.cache_read_input_tokens:
                    self._prom.llm_tokens_total.labels(
                        provider=provider_name, model=actual_model, token_type="cache_read"
                    ).inc(u.cache_read_input_tokens)
                if u.cache_creation_input_tokens:
                    self._prom.llm_tokens_total.labels(
                        provider=provider_name, model=actual_model, token_type="cache_creation"
                    ).inc(u.cache_creation_input_tokens)

        if langfuse_gen is not None:
            try:
                if handle.error is not None:
                    langfuse_gen.update(
                        level="ERROR",
                        status_message=str(handle.error),
                        metadata={**meta, "latency_seconds": round(elapsed, 4)},
                    )
                elif response is not None:
                    langfuse_gen.update(
                        model=actual_model,
                        output=_serialize_llm_output(response),
                        usage_details=_usage_details_dict(response),
                        metadata={
                            **meta,
                            "finish_reason": response.finish_reason,
                            "latency_seconds": round(elapsed, 4),
                        },
                    )
            except Exception as exc:
                logger.debug("Langfuse generation update failed: %s", exc)

        if otel_span is not None:
            if handle.error is not None:
                otel_span.record_exception(handle.error)
                otel_span.set_status(Status(StatusCode.ERROR, str(handle.error)))
            elif response is not None:
                attrs: dict[str, Any] = {
                    "gen_ai.response.model": actual_model,
                    "llm.latency_seconds": round(elapsed, 4),
                }
                if response.finish_reason:
                    attrs["gen_ai.response.finish_reasons"] = [response.finish_reason]
                if response.usage is not None:
                    attrs["gen_ai.usage.input_tokens"] = response.usage.input_tokens
                    attrs["gen_ai.usage.output_tokens"] = response.usage.output_tokens
                _set_otel_attributes(otel_span, attrs)

    @asynccontextmanager
    async def tool_call(
        self,
        *,
        name: str,
        arguments: dict[str, Any],
        iteration: int,
    ) -> AsyncIterator[_ToolCallHandle]:
        as_type = "retriever" if name == "search_knowledge_base" else "tool"
        handle = _ToolCallHandle()
        started = time.monotonic()

        if self._langfuse is not None:
            with self._langfuse.start_as_current_observation(
                as_type=as_type,
                name=name,
                input=arguments,
                metadata={"iteration": iteration},
            ) as obs:
                try:
                    yield handle
                finally:
                    self._finalize_tool_call(
                        name=name,
                        iteration=iteration,
                        handle=handle,
                        elapsed=time.monotonic() - started,
                        langfuse_obs=obs,
                    )
        elif self._otel_tracer is not None:
            with self._otel_tracer.start_as_current_span(f"tool.{name}") as span:
                _set_otel_attributes(span, {"tool.name": name, "agent.iteration": iteration})
                try:
                    yield handle
                finally:
                    self._finalize_tool_call(
                        name=name,
                        iteration=iteration,
                        handle=handle,
                        elapsed=time.monotonic() - started,
                        otel_span=span,
                    )
        else:
            try:
                yield handle
            finally:
                self._finalize_tool_call(
                    name=name,
                    iteration=iteration,
                    handle=handle,
                    elapsed=time.monotonic() - started,
                )

    def _finalize_tool_call(
        self,
        *,
        name: str,
        iteration: int,
        handle: _ToolCallHandle,
        elapsed: float,
        langfuse_obs: Any = None,
        otel_span: Any = None,
    ) -> None:
        self.stats.tool_calls_count += 1
        result = handle.result
        success = bool(result and result.success)
        if not success:
            self.stats.tool_errors_count += 1

        rag_hits = _extract_rag_hits(result) if (name == "search_knowledge_base" and result) else 0
        if name == "search_knowledge_base":
            self.stats.rag_searches_count += 1
            self.stats.rag_results_count += rag_hits

        if self._prom is not None:
            self._prom.tool_calls_total.labels(
                tool_name=name, provider=self.stats.provider, model=self.stats.model
            ).inc()
            self._prom.tool_duration_seconds.labels(tool_name=name).observe(elapsed)
            if not success:
                self._prom.tool_errors_total.labels(
                    tool_name=name, provider=self.stats.provider, model=self.stats.model
                ).inc()
            if name == "search_knowledge_base" and success:
                self._prom.rag_search_results.observe(rag_hits)

        if langfuse_obs is not None and result is not None:
            try:
                tool_meta: dict[str, Any] = {
                    "iteration": iteration,
                    "success": result.success,
                    "latency_seconds": round(elapsed, 4),
                    **result.metadata,
                }
                langfuse_obs.update(
                    output=_truncate_text(result.as_text()),
                    level="DEFAULT" if result.success else "ERROR",
                    status_message=result.error,
                    metadata=tool_meta,
                )
            except Exception as exc:
                logger.debug("Langfuse tool update failed: %s", exc)

        if otel_span is not None and result is not None:
            attrs: dict[str, Any] = {
                "tool.success": result.success,
                "tool.latency_seconds": round(elapsed, 4),
            }
            if name == "search_knowledge_base":
                attrs["rag.results_count"] = rag_hits
            if result.error:
                attrs["tool.error"] = result.error
                otel_span.set_status(Status(StatusCode.ERROR, result.error))
            _set_otel_attributes(otel_span, attrs)

    def record_iteration(self, iteration_index: int) -> None:
        self.stats.iterations_used = max(self.stats.iterations_used, iteration_index + 1)

    def mark_wrapup(self) -> None:
        self.stats.wrapup_needed = True

    def record_report(
        self,
        *,
        report_id: str | None,
        report_dict: dict[str, Any],
        citation_count: int,
        time_to_report_seconds: float | None = None,
    ) -> None:
        self.stats.report_id = report_id
        self.stats.citation_count = citation_count
        self.output = report_dict
        if time_to_report_seconds is not None:
            self.stats.time_to_report_seconds = time_to_report_seconds


_CURRENT_INVESTIGATION: ContextVar[InvestigationSession | None] = ContextVar(
    "current_investigation", default=None
)


def current_investigation() -> InvestigationSession | None:
    return _CURRENT_INVESTIGATION.get()


@contextmanager
def observed_stage(
    name: str,
    *,
    as_type: str = "span",
    input_data: Any = None,
    metadata: dict[str, Any] | None = None,
) -> Iterator[Any]:
    session = current_investigation()
    if session is None:
        yield None
        return
    with session.stage(name, as_type=as_type, input_data=input_data, metadata=metadata) as obs:
        yield obs


async def observed_complete(
    provider: LLMProvider,
    messages: list[Message],
    tools: list[ToolSchema] | None = None,
    *,
    stage: str,
    **kwargs: Any,
) -> LLMResponse:
    session = current_investigation()
    if session is None:
        return await provider.complete(messages, tools=tools, **kwargs)
    async with session.llm_call(stage=stage, messages=messages, provider=provider) as call_ctx:
        response = await provider.complete(messages, tools=tools, **kwargs)
        call_ctx.set_response(response)
        return response


async def observed_tool_call(
    tools: ToolRegistry,
    name: str,
    arguments: dict[str, Any],
    *,
    iteration: int,
) -> ToolResult:
    session = current_investigation()
    if session is None:
        return await tools.call(name, arguments)
    async with session.tool_call(name=name, arguments=arguments, iteration=iteration) as tool_ctx:
        result = await tools.call(name, arguments)
        tool_ctx.set_result(result)
        return result


def _set_otel_attributes(span: Any, attributes: dict[str, Any]) -> None:
    for key, value in attributes.items():
        if value is None:
            continue
        if isinstance(value, (bool, str, int, float)):
            span.set_attribute(key, value)
        elif isinstance(value, list) and all(isinstance(v, (bool, str, int, float)) for v in value):
            span.set_attribute(key, value)
        else:
            span.set_attribute(key, json.dumps(value, ensure_ascii=False, default=str))


def _emit_langfuse_scores(root_obs: Any, stats: RunStats) -> None:
    scores = [
        ("iterations_used", float(stats.iterations_used), "NUMERIC"),
        ("tool_calls_count", float(stats.tool_calls_count), "NUMERIC"),
        ("tool_errors_count", float(stats.tool_errors_count), "NUMERIC"),
        ("wrapup_needed", 1.0 if stats.wrapup_needed else 0.0, "BOOLEAN"),
        ("time_to_report_seconds", round(stats.time_to_report_seconds, 3), "NUMERIC"),
        ("rag_results_count", float(stats.rag_results_count), "NUMERIC"),
        ("rag_used", 1.0 if stats.rag_searches_count > 0 else 0.0, "BOOLEAN"),
    ]
    for name, value, data_type in scores:
        try:
            root_obs.score_trace(name=name, value=value, data_type=data_type)
        except Exception as exc:
            logger.debug("Failed to record Langfuse score %s: %s", name, exc)


def _record_final_prometheus_metrics(prom: PrometheusMetrics | None, stats: RunStats) -> None:
    if prom is None:
        return
    wrapup_str = "true" if stats.wrapup_needed else "false"
    rag_used_str = "true" if stats.rag_searches_count > 0 else "false"
    prom.investigations_total.labels(
        provider=stats.provider,
        model=stats.model,
        trigger=stats.trigger,
        wrapup_needed=wrapup_str,
        rag_used=rag_used_str,
        status=stats.status,
    ).inc()
    prom.investigation_duration_seconds.labels(
        provider=stats.provider,
        model=stats.model,
        trigger=stats.trigger,
        rag_used=rag_used_str,
    ).observe(stats.time_to_report_seconds)
    prom.agent_iterations.labels(
        provider=stats.provider,
        model=stats.model,
        wrapup_needed=wrapup_str,
    ).observe(stats.iterations_used)
    if stats.wrapup_needed:
        prom.agent_wrapups_total.labels(provider=stats.provider, model=stats.model).inc()


@asynccontextmanager
async def telemetry_scope(
    client: TelemetryClient | None,
    *,
    trigger: str,
    provider: str,
    model: str,
    environment: str,
    rag_enabled: bool,
    max_iterations: int,
    incident_input: str,
    service: str = "unknown",
    severity: str = "unknown",
    alertname: str = "unknown",
    started_monotonic: float | None = None,
    queue_wait_seconds: float = 0.0,
    investigation_id: str | None = None,
) -> AsyncIterator[InvestigationSession]:
    """Opens a root investigation trace across Langfuse, OTel, and Prometheus."""
    inv_id = investigation_id or str(uuid.uuid4())
    start_ts = started_monotonic if started_monotonic is not None else time.monotonic()
    stats = RunStats(
        investigation_id=inv_id,
        trigger=trigger,
        provider=provider,
        model=model,
        environment=environment or "default",
        rag_enabled=rag_enabled,
        max_iterations=max_iterations,
        service=service,
        severity=severity,
        alertname=alertname,
        queue_wait_seconds=queue_wait_seconds,
    )
    prom = client.prom if client is not None else None
    if prom is not None and queue_wait_seconds > 0:
        prom.stage_duration_seconds.labels(
            stage="queue_wait", provider=provider, model=model
        ).observe(queue_wait_seconds)

    if client is not None and client._langfuse is not None:
        from langfuse import propagate_attributes

        tags = [
            f"provider:{provider}",
            f"model:{model}",
            f"trigger:{trigger}",
            f"env:{stats.environment}",
            f"rag:{'enabled' if rag_enabled else 'disabled'}",
        ]
        if service != "unknown":
            tags.append(f"service:{service}")
        if severity != "unknown":
            tags.append(f"severity:{severity}")
        if alertname != "unknown":
            tags.append(f"alert:{alertname}")

        with client._langfuse.start_as_current_observation(
            as_type="span",
            name="incident_investigation",
            input={"description": _truncate_text(incident_input)},
            metadata={
                "investigation_id": inv_id,
                "service": service,
                "severity": severity,
                "alertname": alertname,
                "rag_enabled": rag_enabled,
            },
        ) as root_obs:
            with propagate_attributes(
                session_id=inv_id,
                trace_name="incident_investigation",
                tags=tags,
                metadata={
                    "provider": provider,
                    "model": model,
                    "trigger": trigger,
                    "service": service,
                    "severity": severity,
                    "alertname": alertname,
                },
            ):
                session = InvestigationSession(
                    stats=stats,
                    prom=prom,
                    langfuse=client._langfuse,
                    root_obs=root_obs,
                )
                token = _CURRENT_INVESTIGATION.set(session)
                try:
                    yield session
                except BaseException as exc:
                    stats.status = "error"
                    stats.error_message = f"{exc.__class__.__name__}: {exc}"
                    raise
                finally:
                    _CURRENT_INVESTIGATION.reset(token)
                    if stats.time_to_report_seconds <= 0:
                        stats.time_to_report_seconds = time.monotonic() - start_ts
                    try:
                        root_obs.update(
                            output=session.output,
                            metadata=stats.to_dict(),
                            level="ERROR" if stats.status == "error" else "DEFAULT",
                            status_message=stats.error_message,
                        )
                        _emit_langfuse_scores(root_obs, stats)
                    except Exception as exc:
                        logger.debug("Langfuse root update failed: %s", exc)
                    _record_final_prometheus_metrics(prom, stats)
        await asyncio.to_thread(client.flush)
        return

    if client is not None and client._otel_tracer is not None:
        with client._otel_tracer.start_as_current_span("incident_investigation") as root_span:
            session = InvestigationSession(
                stats=stats,
                prom=prom,
                otel_tracer=client._otel_tracer,
                root_otel_span=root_span,
            )
            token = _CURRENT_INVESTIGATION.set(session)
            try:
                yield session
            except BaseException as exc:
                stats.status = "error"
                stats.error_message = f"{exc.__class__.__name__}: {exc}"
                root_span.record_exception(exc)
                root_span.set_status(Status(StatusCode.ERROR, stats.error_message))
                raise
            finally:
                _CURRENT_INVESTIGATION.reset(token)
                if stats.time_to_report_seconds <= 0:
                    stats.time_to_report_seconds = time.monotonic() - start_ts
                _set_otel_attributes(
                    root_span,
                    {
                        "investigation.id": stats.investigation_id,
                        "investigation.trigger": stats.trigger,
                        "gen_ai.system": stats.provider,
                        "gen_ai.request.model": stats.model,
                        "gen_ai.usage.input_tokens": stats.input_tokens,
                        "gen_ai.usage.output_tokens": stats.output_tokens,
                        "agent.environment": stats.environment,
                        "agent.iterations_used": stats.iterations_used,
                        "agent.max_iterations": stats.max_iterations,
                        "agent.tool_calls_count": stats.tool_calls_count,
                        "agent.tool_errors_count": stats.tool_errors_count,
                        "agent.wrapup_needed": stats.wrapup_needed,
                        "agent.time_to_report_seconds": round(stats.time_to_report_seconds, 4),
                        "rag.enabled": stats.rag_enabled,
                        "rag.searches_count": stats.rag_searches_count,
                        "rag.results_count": stats.rag_results_count,
                        "alert.service": stats.service,
                        "alert.severity": stats.severity,
                        "alert.name": stats.alertname,
                    },
                )
                _record_final_prometheus_metrics(prom, stats)
        await asyncio.to_thread(client.flush)
        return

    session = InvestigationSession(stats=stats, prom=prom)
    token = _CURRENT_INVESTIGATION.set(session)
    try:
        yield session
    except BaseException as exc:
        stats.status = "error"
        stats.error_message = f"{exc.__class__.__name__}: {exc}"
        raise
    finally:
        _CURRENT_INVESTIGATION.reset(token)
        if stats.time_to_report_seconds <= 0:
            stats.time_to_report_seconds = time.monotonic() - start_ts
        _record_final_prometheus_metrics(prom, stats)
