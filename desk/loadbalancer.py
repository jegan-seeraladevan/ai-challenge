"""Round-robin load balancer for MCP Streamable HTTP servers (Challenge 8 stretch).

Every incoming request goes to the next upstream in turn - no stickiness. That only works because the
2026-07-28 protocol is stateless: there is no session handshake and no Mcp-Session-Id, so consecutive requests
from one client may land on different server instances and nothing breaks.

    desk mcp-lb --port 8770 --upstream http://127.0.0.1:8765 --upstream http://127.0.0.1:8766

GET /lb/stats shows how many requests each upstream received. Each response carries an X-Upstream header.
"""
import itertools

HOP_BY_HOP = {"host", "content-length", "connection", "keep-alive", "transfer-encoding", "te", "upgrade",
              "proxy-authorization", "proxy-authenticate", "trailer"}


def build_app(upstreams, http_client=None):
    import httpx2
    from starlette.applications import Starlette
    from starlette.responses import JSONResponse, Response
    from starlette.routing import Route

    if not upstreams:
        raise ValueError("at least one upstream is needed")
    turn = itertools.cycle([u.rstrip("/") for u in upstreams])
    counts = {u.rstrip("/"): 0 for u in upstreams}
    http = http_client or httpx2.AsyncClient(timeout=httpx2.Timeout(30.0, read=300.0))

    async def proxy(request):
        upstream = next(turn)
        counts[upstream] += 1
        url = upstream + request.url.path + (f"?{request.url.query}" if request.url.query else "")
        headers = {k: v for k, v in request.headers.items() if k.lower() not in HOP_BY_HOP}
        try:
            r = await http.request(request.method, url, headers=headers, content=await request.body())
        except Exception as exc:
            return JSONResponse({"error": f"upstream {upstream} failed: {type(exc).__name__}"}, status_code=502,
                                headers={"X-Upstream": upstream})
        out = {k: v for k, v in r.headers.items() if k.lower() not in HOP_BY_HOP | {"content-encoding"}}
        out["X-Upstream"] = upstream
        return Response(r.content, status_code=r.status_code, headers=out)

    async def stats(request):
        return JSONResponse(counts)

    app = Starlette(routes=[Route("/lb/stats", stats, methods=["GET"]),
                            Route("/{path:path}", proxy, methods=["GET", "POST", "DELETE", "OPTIONS"])])
    app.state.counts = counts
    return app


def serve(upstreams, port):
    import uvicorn
    print(f"round-robin load balancer on http://127.0.0.1:{port} -> {', '.join(upstreams)}")
    uvicorn.run(build_app(upstreams), host="127.0.0.1", port=port, log_level="warning")
