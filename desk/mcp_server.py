"""meridian-ops: Meridian's business tools behind the Model Context Protocol (Challenge 8).

Any MCP-capable client (Desk's agent, an IDE assistant, Claude Code, MCP Inspector) can use:

  tools      get_order, find_orders, search_catalog, check_stock, calculate, search_policies, track_shipment
             (read-only) and draft_email (write: saves a draft, sends nothing). Annotated read-only / destructive,
             and every result is also returned as structured content.
  resources  each policy document, policy://<file>.md
  prompt     delay-apology(order_id): instructions and the order's facts for an apology email

Transports:
  stdio            local, trusted pipe - no auth (as the spec intends)
  streamable HTTP  stateless (spec 2026-07-28: no handshake, every request self-contained), bearer tokens:
                   DESK_MCP_READ_TOKEN  -> scope orders:read
                   DESK_MCP_WRITE_TOKEN -> scopes orders:read + orders:write
                   No or unknown token -> 401. A read-only token calling draft_email -> tool error
                   "requires scope orders:write".

Run:  python -m desk.mcp_server --transport stdio
      python -m desk.mcp_server --transport http --port 8765
"""
import argparse
import os
import sys
from pathlib import Path
from typing import Annotated, Any, Optional

from pydantic import Field

from mcp.server import MCPServer
from mcp.server.auth.middleware.auth_context import get_access_token
from mcp.server.auth.provider import AccessToken, TokenVerifier
from mcp.server.mcpserver.exceptions import ToolError as MCPToolError
from mcp.types import ToolAnnotations

ROOT = Path(__file__).resolve().parents[1]
READ, WRITE = "orders:read", "orders:write"
# Challenge 14: separate credentials per tool group. The email-draft token cannot cancel or refund, and the refund
# token cannot draft email. Each token is its own environment variable.
CANCEL, REFUND = "orders:cancel", "refunds:write"
READ_ONLY = ToolAnnotations(read_only_hint=True, open_world_hint=False)
WRITES_DRAFT = ToolAnnotations(read_only_hint=False, destructive_hint=False, idempotent_hint=False, open_world_hint=False)


class StaticTokenVerifier(TokenVerifier):
    """Bearer tokens from the environment, each with fixed scopes. (A real deployment would use OAuth.)"""

    def __init__(self, tokens):
        self.tokens = {t: scopes for t, scopes in tokens.items() if t}

    async def verify_token(self, token):
        scopes = self.tokens.get(token)
        if scopes is None:
            return None
        return AccessToken(token=token, client_id="desk-static", scopes=list(scopes))


def tokens_from_env():
    return {os.getenv("DESK_MCP_READ_TOKEN", ""): [READ], os.getenv("DESK_MCP_WRITE_TOKEN", ""): [READ, WRITE],
            os.getenv("DESK_MCP_CANCEL_TOKEN", ""): [READ, CANCEL], os.getenv("DESK_MCP_REFUND_TOKEN", ""): [READ, REFUND]}


def require(scope):
    """Per-tool scope check. Over stdio / in memory there is no token: a local pipe is trusted."""
    token = get_access_token()
    if token is not None and scope not in token.scopes:
        raise MCPToolError(f"this tool requires scope {scope}; your token has: {', '.join(token.scopes) or 'none'}")


def _default_toolbox():
    from desk.carriers import MockSwiftLineServer, SwiftLineClient
    from desk.cli import _default_toolbox as desk_toolbox
    tb = desk_toolbox()
    carrier = SwiftLineClient(MockSwiftLineServer(tb.db_path), os.getenv("SWIFTLINE_API_KEY", "test-key"))
    from desk.ledger import Ledger
    return tb.add_agent_tools(outbox="outbox", carrier=carrier, ledger=Ledger(os.getenv("DESK_LEDGER", ".desk/ledger.db")))


def build_server(toolbox=None, *, token_verifier=None, resource_url=None, policies_dir=None):
    """The meridian-ops server. With token_verifier, HTTP requests need a bearer token."""
    tb = toolbox or _default_toolbox()
    auth = {}
    if token_verifier is not None:
        from pydantic import AnyHttpUrl
        from mcp.server.auth.settings import AuthSettings
        auth = {"token_verifier": token_verifier,
                "auth": AuthSettings(issuer_url=AnyHttpUrl("http://127.0.0.1"),  # static tokens: no OAuth server
                                     resource_server_url=AnyHttpUrl(resource_url or "http://127.0.0.1:8765/mcp"),
                                     required_scopes=[READ],
                                     # static tokens carry no audience, and behind a load balancer the public URL
                                     # differs from each instance's own; the verifier is the check here
                                     validate_token_resource=False)}
    server = MCPServer("meridian-ops", version="0.8.0", log_level="WARNING",
                       instructions="Meridian Supply Co. customer-operations tools: orders, catalog, stock, policies, "
                                    "carrier tracking and email drafts. draft_email never sends anything.", **auth)

    def run(name, args, scope=READ):
        require(scope)
        result = tb.run(name, args)
        if not result.ok:
            err = result.content["error"]
            raise MCPToolError(f"{err['type']}: {err['message']}" + (f" ({err['hint']})" if err.get("hint") else ""))
        return result.content

    d = {name: tool.description for name, tool in tb.tools.items()}

    def field(model, name):
        return model.model_fields[name].description

    from desk.tools import (CalculateArgs, CheckStockArgs, DraftEmailArgs, FindOrdersArgs, GetOrderArgs,
                            SearchCatalogArgs, SearchPoliciesArgs, TrackShipmentArgs)

    @server.tool(description=d["get_order"], annotations=READ_ONLY, structured_output=True)
    def get_order(order_id: Annotated[str, Field(description=field(GetOrderArgs, "order_id"))]) -> dict[str, Any]:
        return run("get_order", {"order_id": order_id})

    @server.tool(description=d["find_orders"], annotations=READ_ONLY, structured_output=True)
    def find_orders(customer: Annotated[str, Field(description=field(FindOrdersArgs, "customer"))],
                    status: Annotated[Optional[str], Field(description=field(FindOrdersArgs, "status"))] = None
                    ) -> dict[str, Any]:
        return run("find_orders", {"customer": customer, "status": status})

    @server.tool(description=d["search_catalog"], annotations=READ_ONLY, structured_output=True)
    def search_catalog(query: Annotated[str, Field(description=field(SearchCatalogArgs, "query"))],
                       category: Annotated[Optional[str], Field(description=field(SearchCatalogArgs, "category"))] = None,
                       max_price: Annotated[Optional[float], Field(description=field(SearchCatalogArgs, "max_price"))] = None,
                       in_stock_only: Annotated[Optional[bool], Field(description=field(SearchCatalogArgs, "in_stock_only"))] = None
                       ) -> dict[str, Any]:
        return run("search_catalog", {"query": query, "category": category, "max_price": max_price,
                                      "in_stock_only": in_stock_only})

    @server.tool(description=d["check_stock"], annotations=READ_ONLY, structured_output=True)
    def check_stock(sku: Annotated[str, Field(description=field(CheckStockArgs, "sku"))]) -> dict[str, Any]:
        return run("check_stock", {"sku": sku})

    @server.tool(description=d["calculate"], annotations=READ_ONLY, structured_output=True)
    def calculate(expression: Annotated[str, Field(description=field(CalculateArgs, "expression"))]) -> dict[str, Any]:
        return run("calculate", {"expression": expression})

    @server.tool(description=d["search_policies"], annotations=READ_ONLY, structured_output=True)
    def search_policies(query: Annotated[str, Field(description=field(SearchPoliciesArgs, "query"))]) -> dict[str, Any]:
        return run("search_policies", {"query": query})

    @server.tool(description=d["track_shipment"],
                 annotations=ToolAnnotations(read_only_hint=True, open_world_hint=True), structured_output=True)
    def track_shipment(tracking_no: Annotated[str, Field(description=field(TrackShipmentArgs, "tracking_no"))]
                       ) -> dict[str, Any]:
        return run("track_shipment", {"tracking_no": tracking_no})

    @server.tool(description=d["draft_email"], annotations=WRITES_DRAFT, structured_output=True)
    def draft_email(to: Annotated[str, Field(description=field(DraftEmailArgs, "to"))],
                    subject: Annotated[str, Field(description=field(DraftEmailArgs, "subject"))],
                    body: Annotated[str, Field(description=field(DraftEmailArgs, "body"))]) -> dict[str, Any]:
        return run("draft_email", {"to": to, "subject": subject, "body": body}, scope=WRITE)

    if "cancel_order" in tb.tools:  # Challenge 10: side effects (recorded in the action ledger)
        from desk.tools import CancelOrderArgs, IssueRefundArgs
        destructive = ToolAnnotations(read_only_hint=False, destructive_hint=True, idempotent_hint=False,
                                      open_world_hint=False)

        @server.tool(description=d["cancel_order"], annotations=destructive, structured_output=True)
        def cancel_order(order_id: Annotated[str, Field(description=field(CancelOrderArgs, "order_id"))],
                         reason: Annotated[str, Field(description=field(CancelOrderArgs, "reason"))]) -> dict[str, Any]:
            return run("cancel_order", {"order_id": order_id, "reason": reason}, scope=CANCEL)

        @server.tool(description=d["issue_refund"], annotations=destructive, structured_output=True)
        def issue_refund(order_id: Annotated[str, Field(description=field(IssueRefundArgs, "order_id"))],
                         amount: Annotated[float, Field(description=field(IssueRefundArgs, "amount"))],
                         reason: Annotated[str, Field(description=field(IssueRefundArgs, "reason"))],
                         customer_id: Annotated[str, Field(description=field(IssueRefundArgs, "customer_id"))]
                         ) -> dict[str, Any]:
            return run("issue_refund", {"order_id": order_id, "amount": amount, "reason": reason,
                                        "customer_id": customer_id}, scope=REFUND)

    # --- resources: one per policy document -------------------------------------------------------
    folder = Path(policies_dir or ROOT / "data" / "policies")

    def reader_for(path):
        def read_policy() -> str:  # no parameters: the URI is fixed
            require(READ)
            return path.read_text(encoding="utf-8")
        return read_policy

    for path in sorted(folder.glob("*.md")):
        title = next((l[2:].strip() for l in path.read_text(encoding="utf-8").splitlines() if l.startswith("# ")),
                     path.stem)
        server.resource(f"policy://{path.name}", name=path.name, title=title,
                        description=f"Meridian policy document: {title}", mime_type="text/markdown")(reader_for(path))

    # --- prompt ---------------------------------------------------------------------------------
    @server.prompt(name="delay-apology", title="Delay apology",
                   description="Instructions and the order's facts for drafting an apology for a delayed order.")
    def delay_apology(order_id: Annotated[str, Field(description="The delayed order, e.g. MS-10249.")]) -> str:
        require(READ)
        result = tb.run("get_order", {"order_id": order_id})
        facts = result.text if result.ok else f"(get_order failed: {result.content['error']['message']})"
        return ("Draft an apology email to the customer for this delayed Meridian order.\n\n"
                f"Order facts from the order system:\n{facts}\n\n"
                "Steps: 1) check whether the backordered item is back in stock with check_stock; "
                "2) find the compensation clause with search_policies ('apology and compensation for late orders') "
                "and quote it; 3) calculate any credit with calculate; 4) save the email with draft_email. "
                "Write complete text with no placeholders, and do not put internal citation IDs in the email itself.")

    server.toolbox = tb
    return server


def main(argv=None):
    p = argparse.ArgumentParser(prog="python -m desk.mcp_server", description="Run the meridian-ops MCP server.")
    p.add_argument("--transport", choices=["stdio", "http"], default="stdio")
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8765)
    args = p.parse_args(argv)
    os.chdir(ROOT)  # data/, retrieval.json and .rag/ are relative to the project root
    try:
        from dotenv import load_dotenv
        load_dotenv(ROOT / ".env", override=False)
    except ImportError:
        pass
    if args.transport == "stdio":
        build_server().run("stdio")
        return
    tokens = tokens_from_env()
    if not any(tokens):
        sys.exit("Set DESK_MCP_READ_TOKEN and DESK_MCP_WRITE_TOKEN in .env before serving over HTTP.")
    url = f"http://{args.host}:{args.port}/mcp"
    server = build_server(token_verifier=StaticTokenVerifier(tokens), resource_url=url)
    import uvicorn
    print(f"meridian-ops on {url} (stateless Streamable HTTP, bearer tokens required)", file=sys.stderr)
    uvicorn.run(server.streamable_http_app(json_response=True, stateless_http=True, host=args.host),
                host=args.host, port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
