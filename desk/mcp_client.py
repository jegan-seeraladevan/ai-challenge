"""Desk as an MCP client (Challenge 8): tools are discovered from the servers in a config file.

mcp_servers.json:
    {"servers": {
        "meridian-ops": {"transport": "stdio", "command": "{python}", "args": ["-m", "desk.mcp_server"]},
        "fetch":        {"transport": "stdio", "command": "{python}", "args": ["-m", "mcp_server_fetch"]},
        "remote":       {"transport": "http", "url": "http://127.0.0.1:8765/mcp", "token_env": "DESK_MCP_WRITE_TOKEN"}
    }}
"{python}" is replaced with the interpreter running Desk. Secrets are never written in the file: an HTTP
server's bearer token is read from the environment variable named in "token_env".

MCPToolBox has the same interface as the Challenge 6-7 ToolBox (tools, definitions(), run()), so the agent loop
is unchanged - it simply has no business tools of its own any more. The MCP SDK is async; the toolbox runs the
connections on a background event loop so the synchronous agent loop can call it.
"""
import asyncio
import json
import os
import re
import sys
import threading
import time
from contextlib import AsyncExitStack
from datetime import datetime
from pathlib import Path

from desk.tools import ToolResult


class MCPConfigError(Exception):
    pass


def load_config(path):
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        servers = data["servers"]
    except (OSError, ValueError, KeyError) as exc:
        raise MCPConfigError(f"could not read MCP server config {path}: {exc}") from None
    if not isinstance(servers, dict) or not servers:
        raise MCPConfigError(f"{path} lists no servers")
    for name, spec in servers.items():
        if spec.get("transport") not in ("stdio", "http"):
            raise MCPConfigError(f"server {name!r}: transport must be 'stdio' or 'http'")
        if spec["transport"] == "stdio" and not spec.get("command"):
            raise MCPConfigError(f"server {name!r}: stdio needs a command")
        if spec["transport"] == "http" and not spec.get("url"):
            raise MCPConfigError(f"server {name!r}: http needs a url")
    return servers


def _transport(spec):
    """What mcp.Client accepts: StdioServerParameters, an in-memory server, or a Streamable HTTP transport."""
    if "server" in spec:  # in-memory (tests)
        return spec["server"], None
    if spec["transport"] == "stdio":
        from mcp import StdioServerParameters
        command = spec["command"].replace("{python}", sys.executable)
        env = {k: v for k, v in os.environ.items() if k.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP", "USERPROFILE",
                                                                    "APPDATA", "LOCALAPPDATA", "HOME", "PYTHONIOENCODING")}
        env.update(spec.get("env", {}))
        return StdioServerParameters(command=command, args=[a.replace("{python}", sys.executable) for a in spec.get("args", [])],
                                     env=env, cwd=spec.get("cwd")), None
    import httpx2
    from mcp.client.streamable_http import streamable_http_client
    headers = {}
    if spec.get("token_env"):
        token = os.getenv(spec["token_env"])
        if not token:
            raise MCPConfigError(f"environment variable {spec['token_env']} (token for {spec['url']}) is not set")
        headers["Authorization"] = f"Bearer {token}"
    http = httpx2.AsyncClient(headers=headers, timeout=httpx2.Timeout(30.0, read=300.0))
    return streamable_http_client(spec["url"], http_client=http), http


_NAME = re.compile(r"[^a-zA-Z0-9_-]")


class MCPToolBox:
    def __init__(self, servers, *, log_path="logs/tool_calls.jsonl", timeout=120):
        self.servers, self.timeout = servers, timeout
        self.log_path = Path(log_path) if log_path else None
        self.tools = {}       # tool name shown to the model -> (server name, MCP tool name)
        self._defs = []
        self.server_info = {}
        self._loop = asyncio.new_event_loop()
        self._thread = threading.Thread(target=self._loop.run_forever, daemon=True)
        self._stack = None
        self._clients = {}

    # --- lifecycle ----------------------------------------------------------------------------------
    def __enter__(self):
        self.open()
        return self

    def __exit__(self, *exc):
        self.close()

    def _run(self, coro):
        return asyncio.run_coroutine_threadsafe(coro, self._loop).result(self.timeout)

    def open(self):
        self._thread.start()
        try:
            self._run(self._connect())
        except BaseException:
            self.close()
            raise
        return self

    def close(self):
        if self._stack is not None:
            try:
                self._run(self._stack.aclose())
            except Exception:
                pass
            self._stack = None
        if self._loop.is_running():
            self._loop.call_soon_threadsafe(self._loop.stop)
            self._thread.join(timeout=5)

    async def _connect(self):
        from mcp import Client
        self._stack = AsyncExitStack()
        listed = []
        for server_name, spec in self.servers.items():
            transport, http = _transport(spec)
            if http is not None:
                await self._stack.enter_async_context(http)
            try:
                client = await self._stack.enter_async_context(Client(transport))
                tools = (await client.list_tools()).tools
            except Exception as exc:
                raise MCPConfigError(f"could not connect to MCP server {server_name!r}: {type(exc).__name__}: {exc}") from exc
            self._clients[server_name] = client
            info = client.server_info
            self.server_info[server_name] = {"name": getattr(info, "name", server_name), "tools": len(tools),
                                             "protocol": client.protocol_version}
            listed += [(server_name, t) for t in tools]
        counts = {}
        for _, t in listed:
            counts[t.name] = counts.get(t.name, 0) + 1
        for server_name, t in listed:  # prefix only names that clash across servers
            shown = t.name if counts[t.name] == 1 else f"{server_name}__{t.name}"
            shown = _NAME.sub("_", shown)[:64]
            self.tools[shown] = (server_name, t.name)
            schema = dict(t.input_schema or {"type": "object", "properties": {}})
            schema.setdefault("type", "object")
            self._defs.append({"name": shown, "description": (t.description or t.title or t.name)[:4000],
                               "input_schema": schema})

    # --- the interface the agent uses -----------------------------------------------------------------
    def definitions(self, descriptions=None):
        descriptions = descriptions or {}
        return [{**d, "description": descriptions.get(d["name"], d["description"])} for d in self._defs]

    def run(self, name, raw_input):
        start = time.perf_counter()
        if name not in self.tools:
            result = ToolResult(name, raw_input or {}, False,
                                {"error": {"type": "unknown_tool", "message": f"there is no tool named {name!r}"}}, 0.0)
            self._log(result, None)
            return result
        server_name, tool_name = self.tools[name]
        try:
            r = self._run(self._clients[server_name].call_tool(tool_name, raw_input or {}))
            text = "\n".join(getattr(b, "text", "") for b in r.content if getattr(b, "type", "") == "text").strip()
            if r.is_error:
                content, ok = {"error": {"type": "tool_error", "message": text or "the tool reported an error"}}, False
            elif isinstance(r.structured_content, dict):
                content, ok = r.structured_content, True
            elif r.structured_content is not None:
                content, ok = {"result": r.structured_content}, True
            else:
                content, ok = {"text": text}, True
        except Exception as exc:
            content, ok = {"error": {"type": "transport_error", "message": f"{type(exc).__name__}: {exc}"}}, False
        result = ToolResult(name, raw_input or {}, ok, content, time.perf_counter() - start)
        self._log(result, server_name)
        return result

    def _log(self, r, server):
        if not self.log_path:
            return
        self.log_path.parent.mkdir(parents=True, exist_ok=True)
        entry = {"time": datetime.now().isoformat(timespec="seconds"), "server": server, "tool": r.name,
                 "input": r.input, "ok": r.ok, "error": None if r.ok else r.content["error"]["type"],
                 "seconds": round(r.seconds, 4), "result_chars": len(r.text)}
        with self.log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")

    # --- resources and prompts (for clients that want them) ------------------------------------------
    def list_resources(self, server_name):
        return self._run(self._clients[server_name].list_resources()).resources

    def read_resource(self, server_name, uri):
        return self._run(self._clients[server_name].read_resource(uri)).contents

    def get_prompt(self, server_name, name, arguments):
        return self._run(self._clients[server_name].get_prompt(name, arguments))
