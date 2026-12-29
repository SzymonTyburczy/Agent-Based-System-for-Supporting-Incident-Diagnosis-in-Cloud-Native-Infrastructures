"""Integration with MCP servers (e.g. `grafana/mcp-grafana` from the reference
observability infrastructure).

Approach: `MCPServerConnection` manages the connection (SSE transport) and the
MCP session lifecycle, while `discover_tools()` converts every tool returned
by `list_tools()` into an `MCPTool` object that conforms to our internal
`Tool` interface. As a result, the agent sees tools coming from MCP exactly
the same way it sees CLI-backed tools from `cli_tools.py` — there is no
MCP-specific logic in the agent loop or in the ToolRegistry.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from typing import Any, Callable, Iterable

from mcp import ClientSession
from mcp.client.sse import sse_client

from agent_core.tools.base import Tool, ToolResult

logger = logging.getLogger(__name__)


class MCPTool(Tool):
    """Adapter that exposes a single MCP-server tool through the internal Tool interface."""

    def __init__(
        self,
        session: ClientSession | MCPServerConnection,
        *,
        name: str,
        remote_name: str,
        description: str | None,
        input_schema: dict[str, Any] | None,
    ) -> None:
        self.name = name
        self.remote_name = remote_name  # the name the MCP server knows this tool by
        self.description = description or f"MCP tool '{remote_name}'"
        self.parameters_schema = input_schema or {"type": "object", "properties": {}}
        self._session = session

    async def execute(self, **kwargs: Any) -> ToolResult:
        try:
            result = await self._session.call_tool(self.remote_name, arguments=kwargs)
        except Exception as exc:
            # Some transport errors have no message of their own.
            reason = str(exc) or type(exc).__name__
            return ToolResult(success=False, error=f"MCP call failed: {reason}")

        text = _extract_text(result)
        if getattr(result, "isError", False):
            return ToolResult(success=False, error=text or "The MCP server reported an error.")
        return ToolResult(success=True, data=text)


def _extract_text(result: Any) -> str:
    parts = []
    for block in getattr(result, "content", None) or []:
        text = getattr(block, "text", None)
        if text:
            parts.append(text)
    return "\n".join(parts) if parts else str(result)


class MCPServerConnection:
    """Manages the SSE connection to a single MCP server and discovers its tools.

    Usage:
        async with MCPServerConnection(url, name="grafana") as mcp:
            tools = await mcp.discover_tools(prefix="grafana_")
            registry.register_many(tools)
    """

    def __init__(
        self,
        url: str,
        *,
        name: str = "mcp",
        headers: dict[str, str] | None = None,
        timeout: float = 60,
    ) -> None:
        self.url = url
        self.name = name
        self.headers = headers or {}
        self.timeout = timeout
        self.session: ClientSession | None = None
        self._serving: asyncio.Task | None = None
        self._closing = asyncio.Event()

    async def __aenter__(self) -> "MCPServerConnection":
        await self._open()
        return self

    async def __aexit__(self, *exc_info: Any) -> None:
        await self._close()

    async def call_tool(self, name: str, arguments: dict[str, Any]) -> Any:
        """Calls a remote tool, reconnecting once if the connection is lost.

        A failed call does not prove that: a slow tool times out on a healthy
        connection, so the server is pinged first. Repeating the call is safe
        because the agent only reads (the reference server runs with
        --disable-write). Calls are expected one at a time, as the agent
        runs a single investigation at once.
        """
        try:
            if self.session is not None:
                return await self.session.call_tool(name, arguments=arguments)
        except Exception:
            if await self._is_alive():
                raise

        logger.warning("Connection to MCP server '%s' lost, reconnecting.", self.name)
        await self._close()
        try:
            await self._open()
        except Exception as exc:
            raise ConnectionError(f"MCP server '{self.name}' is unreachable") from exc
        return await self.session.call_tool(name, arguments=arguments)

    async def _is_alive(self) -> bool:
        try:
            async with asyncio.timeout(min(self.timeout, 5)):
                await self.session.send_ping()
        except Exception:
            return False
        return True

    async def _open(self) -> None:
        self._closing = asyncio.Event()
        ready = asyncio.get_running_loop().create_future()
        self._serving = asyncio.create_task(self._serve(ready))
        try:
            async with asyncio.timeout(self.timeout):
                await ready
        except BaseException:
            await self._close()
            raise

    async def _serve(self, ready: asyncio.Future) -> None:
        """Owns one connection for its whole life. The SDK's context managers
        must be left by the task that entered them, and a reconnect is
        triggered by a different task than the first connect.
        """
        try:
            async with sse_client(self.url, headers=self.headers) as (read, write):
                # Without a read timeout a hung tool would stall the
                # investigation queue: the SDK waits indefinitely.
                async with ClientSession(
                    read, write, read_timeout_seconds=timedelta(seconds=self.timeout)
                ) as session:
                    await session.initialize()
                    self.session = session
                    ready.set_result(None)
                    await self._closing.wait()
        except Exception as exc:
            if ready.done():
                logger.debug("Connection to MCP server '%s' ended: %s", self.name, exc)
            else:
                ready.set_exception(exc)
        finally:
            if not ready.done():
                ready.set_exception(ConnectionError("MCP connection closed during setup"))

    async def _close(self) -> None:
        task, self._serving = self._serving, None
        if task is None:
            return
        self._closing.set()
        if self.session is None:
            task.cancel()  # still connecting, so not waiting for _closing yet
        self.session = None
        await asyncio.wait({task})

    async def discover_tools(
        self,
        *,
        prefix: str | None = None,
        only: Iterable[str] | None = None,
        predicate: Callable[[str], bool] | None = None,
    ) -> list[MCPTool]:
        """Fetches the tool list from the server and converts it into MCPTool objects.

        `prefix` avoids name collisions when the ToolRegistry holds tools from
        several MCP servers at once (e.g. "grafana_" vs "github_").

        `only` / `predicate` restrict which tools get registered (matched
        against the REMOTE tool name, i.e. the one reported by the MCP
        server, before `prefix` is applied). This matters in practice:
        MCP servers (e.g. mcp-grafana) can return dozens of tools from
        categories that are irrelevant for a given agent (on-call scheduling,
        incident management, plugins...) — every extra registered tool adds
        tokens to EVERY LLM call (the schema is resent on every turn of the
        ReAct loop), so registering everything "just in case" measurably
        increases the risk of hitting tokens-per-minute (TPM) rate limits,
        not just cluttering the context.
        """
        if self.session is None:
            raise RuntimeError("MCPServerConnection must be used inside an 'async with' block.")

        only_set = set(only) if only is not None else None

        listed = await self.session.list_tools()
        tools: list[MCPTool] = []
        skipped = 0
        for remote_tool in listed.tools:
            if only_set is not None and remote_tool.name not in only_set:
                skipped += 1
                continue
            if predicate is not None and not predicate(remote_tool.name):
                skipped += 1
                continue

            local_name = f"{prefix}{remote_tool.name}" if prefix else remote_tool.name
            tools.append(
                MCPTool(
                    self,  # not the session, which a reconnect replaces
                    name=local_name,
                    remote_name=remote_tool.name,
                    description=remote_tool.description,
                    input_schema=remote_tool.inputSchema,
                )
            )

        if skipped:
            logger.info(
                "Skipped %d/%d tools from MCP server '%s' (outside the allowlist/predicate).",
                skipped,
                len(listed.tools),
                self.name,
            )
        return tools
