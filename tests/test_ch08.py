"""Challenge 8 tests: the meridian-ops MCP server (tools, annotations, structured output, resources, prompt),
HTTP auth (401 without a token, scope check per tool), Desk as an MCP client from a config file (in memory,
stdio, HTTP), the agent running only on discovered tools, and the round-robin load balancer. Offline: servers run
in memory, as a child process, or on local ports; a fake Bedrock plays the model."""
import asyncio
import json
import socket
import threading
import time
from pathlib import Path

import pytest

from desk.carriers import MockSwiftLineServer, SwiftLineClient
from desk.cli import main
from desk.loadbalancer import build_app as build_lb
from desk.mcp_client import MCPConfigError, MCPToolBox, load_config
from desk.mcp_server import READ, WRITE, StaticTokenVerifier, build_server
from test_ch06 import FakeBedrock, text, toolbox, use

ROOT = Path(__file__).resolve().parents[1]
TOKENS = {"read-token": [READ], "write-token": [READ, WRITE]}


def server_toolbox(tmp_path):
    carrier = SwiftLineClient(MockSwiftLineServer(ROOT / "data/orders.db"), "test-key")
    return toolbox(tmp_path).add_agent_tools(outbox=tmp_path / "outbox", carrier=carrier)


def run(coro):
    return asyncio.run(coro)


# --- the server, in memory ----------------------------------------------------------------------------

def test_server_offers_tools_with_annotations_resources_and_a_prompt(tmp_path):
    from mcp import Client
    server = build_server(server_toolbox(tmp_path))

    async def go():
        async with Client(server) as c:
            tools = (await c.list_tools()).tools
            resources = (await c.list_resources()).resources
            prompts = (await c.list_prompts()).prompts
            return c.protocol_version, tools, resources, prompts
    protocol, tools, resources, prompts = run(go())
    assert protocol == "2026-07-28"
    names = {t.name: t for t in tools}
    assert set(names) == {"get_order", "find_orders", "search_catalog", "check_stock", "calculate",
                          "search_policies", "track_shipment", "draft_email"}
    assert all(names[n].annotations.read_only_hint for n in names if n != "draft_email")
    assert names["draft_email"].annotations.read_only_hint is False and names["draft_email"].annotations.destructive_hint is False
    assert names["get_order"].output_schema is not None  # structured output
    assert len(resources) == 12 and {r.uri for r in resources} >= {"policy://returns.md", "policy://warranty.md"}
    assert [p.name for p in prompts] == ["delay-apology"]


def test_tools_resources_and_prompt_return_real_data(tmp_path):
    from mcp import Client
    server = build_server(server_toolbox(tmp_path))

    async def go():
        async with Client(server) as c:
            order = await c.call_tool("get_order", {"order_id": "MS10422"})
            missing = await c.call_tool("get_order", {"order_id": "MS-99999"})
            policy = await c.read_resource("policy://returns-update-2026.md")
            prompt = await c.get_prompt("delay-apology", {"order_id": "MS-10249"})
            return order, missing, policy, prompt
    order, missing, policy, prompt = run(go())
    assert not order.is_error and order.structured_content["status"] == "delivered"
    assert missing.is_error and "not_found: no order MS-99999" in missing.content[0].text
    assert "14 days" in policy.contents[0].text
    assert '"id": "MS-10249"' in prompt.messages[0].content.text and "draft_email" in prompt.messages[0].content.text


# --- HTTP with bearer tokens ----------------------------------------------------------------------

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start(app, port):
    import uvicorn
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 15
    while not server.started:
        if time.time() > deadline:
            raise RuntimeError("server did not start")
        time.sleep(0.05)
    return server, thread


@pytest.fixture
def http_server(tmp_path):
    port = _free_port()
    url = f"http://127.0.0.1:{port}/mcp"
    mcp = build_server(server_toolbox(tmp_path), token_verifier=StaticTokenVerifier(TOKENS), resource_url=url)
    server, thread = _start(mcp.streamable_http_app(json_response=True, stateless_http=True), port)
    yield url
    server.should_exit = True
    thread.join(timeout=10)


def _http_toolbox(url, token_env):
    return MCPToolBox({"meridian-ops": {"transport": "http", "url": url, "token_env": token_env}}, log_path=None)


def test_unauthenticated_http_request_is_rejected(http_server):
    import httpx2
    r = httpx2.post(http_server, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                    headers={"Accept": "application/json, text/event-stream"})
    assert r.status_code == 401 and "Bearer" in r.headers["www-authenticate"]
    wrong = httpx2.post(http_server, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                        headers={"Authorization": "Bearer guess", "Accept": "application/json, text/event-stream"})
    assert wrong.status_code == 401


def test_read_token_can_read_but_cannot_call_the_write_tool(http_server, monkeypatch, tmp_path):
    monkeypatch.setenv("T_READ", "read-token")
    monkeypatch.setenv("T_WRITE", "write-token")
    email = {"to": "a@b.example", "subject": "Hi", "body": "Hello"}
    with _http_toolbox(http_server, "T_READ") as tb:
        assert tb.run("get_order", {"order_id": "MS-10422"}).content["status"] == "delivered"
        refused = tb.run("draft_email", email)
        assert not refused.ok and "requires scope orders:write" in refused.content["error"]["message"]
    with _http_toolbox(http_server, "T_WRITE") as tb:
        assert tb.run("draft_email", email).ok and list((tmp_path / "outbox").glob("*.md"))


# --- Desk as an MCP client ------------------------------------------------------------------------

def test_config_is_validated(tmp_path):
    (tmp_path / "bad.json").write_text('{"servers": {"x": {"transport": "smoke"}}}', encoding="utf-8")
    with pytest.raises(MCPConfigError, match="transport must be"):
        load_config(tmp_path / "bad.json")
    assert set(load_config(ROOT / "mcp_servers.json")) == {"meridian-ops", "fetch"}
    with pytest.raises(MCPConfigError, match="NO_SUCH_TOKEN"):
        MCPToolBox({"s": {"transport": "http", "url": "http://127.0.0.1:1/mcp", "token_env": "NO_SUCH_TOKEN"}},
                   log_path=None).open()


def test_stdio_server_from_the_config_file():
    servers = {"meridian-ops": load_config(ROOT / "mcp_servers.json")["meridian-ops"]}
    with MCPToolBox(servers, log_path=None) as tb:
        assert len(tb.tools) == 10 and tb.server_info["meridian-ops"]["protocol"] == "2026-07-28"
        r = tb.run("check_stock", {"sku": "MS-VLV-0200"})
        assert r.ok and r.content["stock"] == 40
        assert "14 days" in tb.read_resource("meridian-ops", "policy://returns-update-2026.md")[0].text


def test_clashing_tool_names_get_a_server_prefix(tmp_path):
    servers = {"a": {"server": build_server(server_toolbox(tmp_path))},
               "b": {"server": build_server(server_toolbox(tmp_path))}}
    with MCPToolBox(servers, log_path=None) as tb:
        assert "a__get_order" in tb.tools and "b__get_order" in tb.tools and "get_order" not in tb.tools
        assert tb.run("b__check_stock", {"sku": "MS-VLV-0200"}).ok


def test_agent_runs_only_on_discovered_mcp_tools(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    monkeypatch.setenv("DESK_MODEL", "test-model")
    (tmp_path / "servers.json").write_text('{"servers": {"meridian-ops": {"transport": "stdio", "command": "x"}}}',
                                           encoding="utf-8")
    fake = FakeBedrock([use("1", "get_order", {"order_id": "MS-10422"})], [text("Delivered on 24 Nov.")])
    from desk.llm import BedrockLLM

    def no_local_tools():
        raise AssertionError("the agent must not use the built-in toolbox")
    code = main(["agent", "Where is MS-10422?", "--mcp-config", "servers.json", "--no-context", "--no-harness"], sleep=lambda s: None,
                llm_factory=lambda s, fault: BedrockLLM(s, client=fake, fault=fault), toolbox_factory=no_local_tools,
                mcp_factory=lambda servers: MCPToolBox({"meridian-ops": {"server": build_server(server_toolbox(tmp_path))}},
                                                       log_path=None))
    out = capsys.readouterr().out
    assert code == 0 and "Delivered on 24 Nov." in out and "MCP servers: meridian-ops (8 tools, 2026-07-28)" in out
    sent = [t["name"] for t in fake.bodies[0]["tools"]]
    assert "get_order" in sent and len(sent) == 8
    result = json.loads(fake.bodies[1]["messages"][2]["content"][0]["content"])
    assert result["status"] == "delivered"


def test_mcp_tools_command_lists_servers_tools_and_resources(tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr("desk.cli._load_env", lambda: None)
    (tmp_path / "servers.json").write_text('{"servers": {"meridian-ops": {"transport": "stdio", "command": "x"}}}',
                                           encoding="utf-8")
    code = main(["mcp-tools", "--mcp-config", "servers.json"],
                mcp_factory=lambda s: MCPToolBox({"meridian-ops": {"server": build_server(server_toolbox(tmp_path))}},
                                                 log_path=None))
    out = capsys.readouterr().out
    assert code == 0 and "meridian-ops: meridian-ops | protocol 2026-07-28 | 8 tool(s)" in out
    assert "resource  policy://returns.md" in out and "tokens) sent with every model call" in out


# --- stretch: two instances behind a round-robin load balancer ----------------------------------

def test_stateless_server_works_behind_a_round_robin_load_balancer(tmp_path, monkeypatch):
    upstreams, running = [], []
    for _ in range(2):
        port = _free_port()
        url = f"http://127.0.0.1:{port}/mcp"
        mcp = build_server(server_toolbox(tmp_path), token_verifier=StaticTokenVerifier(TOKENS), resource_url=url)
        running.append(_start(mcp.streamable_http_app(json_response=True, stateless_http=True), port))
        upstreams.append(f"http://127.0.0.1:{port}")
    lb_port = _free_port()
    lb_app = build_lb(upstreams)
    running.append(_start(lb_app, lb_port))
    monkeypatch.setenv("T_WRITE", "write-token")
    try:
        with _http_toolbox(f"http://127.0.0.1:{lb_port}/mcp", "T_WRITE") as tb:
            results = [tb.run("check_stock", {"sku": "MS-VLV-0200"}) for _ in range(6)]
        assert all(r.ok and r.content["stock"] == 40 for r in results)
        counts = lb_app.state.counts
        assert all(n >= 3 for n in counts.values()) and abs(list(counts.values())[0] - list(counts.values())[1]) <= 1
    finally:
        for server, thread in running:
            server.should_exit = True
            thread.join(timeout=10)
