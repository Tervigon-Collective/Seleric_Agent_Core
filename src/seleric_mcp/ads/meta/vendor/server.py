"""Seleric shim for pipeboard's ``server.mcp_server``: collects the vendored
tool functions instead of registering them on pipeboard's own FastMCP. The
Seleric gateway (ads/meta/tools.py) wraps and registers each one."""

from __future__ import annotations


class _Collector:
    def __init__(self) -> None:
        self.tools: dict[str, object] = {}

    def tool(self, *args, **kwargs):
        def deco(fn):
            self.tools[kwargs.get("name") or fn.__name__] = fn
            return fn
        return deco


mcp_server = _Collector()
