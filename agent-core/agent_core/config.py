"""Central configuration. Swapping the LLM provider means changing LLM_PROVIDER
in .env, without touching the agent or tool code.
"""

from __future__ import annotations

from typing import Literal

from pydantic import AliasChoices, Field

from pydantic_settings import BaseSettings, SettingsConfigDict

from agent_core.llm.base import LLMProvider


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        populate_by_name=True,
    )

    llm_provider: Literal["openai", "anthropic", "ollama"] = "openai"

    openai_api_key: str | None = None
    openai_model: str = "gpt-4.1"

    anthropic_api_key: str | None = None
    anthropic_model: str = "claude-sonnet-4-6"

    ollama_base_url: str = "http://localhost:11434"
    ollama_model: str = "llama3.1"

    # Limit for one attempt of a model request; the SDKs retry twice. A silent
    # model costs an investigation about six times this (diagnosis and report
    # request, three attempts each) before the next alert is taken.
    llm_timeout_seconds: float = Field(default=120, gt=0, le=600)

    # Address of the Grafana MCP server exposed by the reference
    # observability infrastructure module
    # (Grafana MCP Server (SSE): http://localhost:8000/sse, --disable-write: true)
    mcp_grafana_url: str = "http://localhost:8000/sse"
    mcp_grafana_tool_prefix: str = "grafana_"
    # Limit for one request to the MCP server, including a single tool call.
    mcp_timeout_seconds: float = Field(default=60, gt=0, le=600)

    # The mcp-grafana server can return 60+ tools (on-call scheduling,
    # incidents, plugins, provisioning, snapshots, ...), of which only a
    # fraction is actually relevant for incident diagnosis. Every additional
    # tool adds tokens to EVERY LLM call, so an empty value here means
    # "register everything", but in practice this should always be narrowed
    # down (see .env.example).
    mcp_grafana_tool_allowlist: str = ""

    agent_max_iterations: int = 12

    # "" = generic prompt; a built-in name under agent_core/environments/; or a
    # directory path (e.g. a mounted ConfigMap)
    agent_environment: str = ""

    # Empty URL disables retrieval; a failed search never blocks agent startup.
    rag_api_url: str = ""
    rag_api_token: str | None = None
    rag_top_k: int = Field(default=5, ge=1, le=20)
    rag_timeout_seconds: float = Field(default=30, gt=0, le=300)

    # How often (seconds) main.py polls the alerting tool for firing alerts
    # when running continuously. See agent_run_once below for the
    # alternative single-shot mode.
    agent_poll_interval_seconds: int = 60

    # False (default): run forever, polling for firing alerts and starting
    # an investigation whenever the firing set changes (see
    # incident.alerts_signature) — this is the intended mode, matching the
    # thesis's "react to monitoring alerts" premise.
    # True: run exactly one investigation and exit — either from whatever
    # is firing right now, or from the static example question if nothing
    # is. Useful for a quick smoke test without waiting for a real alert.
    agent_run_once: bool = False

    # Address the webhook server (webhook_server.py) listens on.
    webhook_host: str = "0.0.0.0"
    webhook_port: int = 8080

    # If set, /alerts/webhook requires "Authorization: Bearer <this value>".
    # Alertmanager's webhook_configs support this natively via
    # http_config.authorization.credentials — see .env.example and README.
    # None/empty = no auth check (fine for local dev, never for anything
    # reachable outside localhost).
    webhook_shared_secret: str | None = None

    # If set, the client-facing /reports* endpoints require
    # "Authorization: Bearer <this value>". Separate from
    # webhook_shared_secret on purpose — Alertmanager and the web panel
    # are different callers with different lifecycles; rotating one
    # shouldn't require touching the other. None/empty = no auth check
    # (fine for local dev, never for anything reachable outside
    # localhost).
    client_api_token: str | None = None

    # Comma-separated list of origins allowed to call the client-facing
    # /reports* endpoints (CORS). Empty = allow any origin — acceptable
    # for a local dev tool talking to a local agent, but should be
    # narrowed down (e.g. "http://localhost:5173") once this leaves a
    # single developer's machine.
    client_allowed_origins: str = ""

    # Where finished investigations are saved as JSON files (see
    # agent_core/report.py). Relative paths are resolved against the
    # current working directory the process was started from.
    report_output_dir: str = "./reports"

    # Mutable-status counterpart to report_output_dir's immutable JSON
    # files (see agent_core/reports_store.py) — this is what the client
    # web panel will read from/update once its API layer exists.
    reports_db_path: str = "./reports/reports.db"

    # Allowlist of namespaces for the kubectl tools (empty = no restriction)
    kubectl_allowed_namespaces: str = ""

    # Telemetry: Prometheus (/metrics), Langfuse (LLM traces/sessions/costs),
    # and optional OpenTelemetry OTLP export (e.g. Grafana Tempo).
    metrics_enabled: bool = True
    langfuse_public_key: str | None = None
    langfuse_secret_key: str | None = None
    langfuse_base_url: str = Field(
        default="",
        validation_alias=AliasChoices("LANGFUSE_BASE_URL", "LANGFUSE_HOST"),
    )
    langfuse_environment: str = ""
    otel_exporter_otlp_endpoint: str = ""
    otel_service_name: str = "agent-core"

    def configured_model(self) -> str:
        if self.llm_provider == "openai":
            return self.openai_model
        if self.llm_provider == "anthropic":
            return self.anthropic_model
        if self.llm_provider == "ollama":
            return self.ollama_model
        return "unknown"

    def kubectl_namespaces(self) -> set[str] | None:
        if not self.kubectl_allowed_namespaces.strip():
            return None
        return {ns.strip() for ns in self.kubectl_allowed_namespaces.split(",") if ns.strip()}

    def mcp_tool_allowlist(self) -> set[str] | None:
        if not self.mcp_grafana_tool_allowlist.strip():
            return None
        return {
            name.strip() for name in self.mcp_grafana_tool_allowlist.split(",") if name.strip()
        }

    def client_origins(self) -> list[str]:
        if not self.client_allowed_origins.strip():
            return ["*"]
        return [origin.strip() for origin in self.client_allowed_origins.split(",") if origin.strip()]


def build_provider(settings: Settings) -> LLMProvider:
    """Factory that builds the LLM provider based on configuration.

    This is the only place in the codebase that needs to be aware of all
    available providers — the rest of the agent operates on the
    `LLMProvider` abstraction and is completely independent of this choice.
    """
    if settings.llm_provider == "openai":
        from agent_core.llm.openai_provider import OpenAIProvider

        return OpenAIProvider(
            api_key=settings.openai_api_key,
            model=settings.openai_model,
            timeout=settings.llm_timeout_seconds,
        )

    if settings.llm_provider == "anthropic":
        from agent_core.llm.anthropic_provider import AnthropicProvider

        return AnthropicProvider(
            api_key=settings.anthropic_api_key,
            model=settings.anthropic_model,
            timeout=settings.llm_timeout_seconds,
        )

    if settings.llm_provider == "ollama":
        from agent_core.llm.ollama_provider import OllamaProvider

        return OllamaProvider(
            base_url=settings.ollama_base_url,
            model=settings.ollama_model,
            timeout=settings.llm_timeout_seconds,
        )

    raise ValueError(f"Unknown LLM_PROVIDER: '{settings.llm_provider}'")
