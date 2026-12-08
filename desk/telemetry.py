"""OpenTelemetry tracing (Challenge 13), with the GenAI semantic conventions.

Spans:
    invoke_agent <name>        one agent run (Ch7-10 loop), a subagent (Ch12) or the orchestrator
    chat <model>               one model request (every attempt, so retries are visible), with token usage and cost
    execute_tool <tool>        one tool call inside an agent run, with arguments, result size and error type
    workflow <name> / step     the Ch11 workflow and each of its steps
    eval <task>#<trial>        one eval trial (Ch13) - the root of everything that trial did

Attributes follow the OpenTelemetry GenAI conventions (gen_ai.operation.name, gen_ai.provider.name,
gen_ai.request.model, gen_ai.usage.input_tokens / output_tokens, gen_ai.tool.name, gen_ai.agent.name ...), plus
the OpenInference names Arize Phoenix uses for its UI (openinference.span.kind, llm.token_count.*, input.value,
output.value), plus desk.* for what neither covers (cost in USD, cache tokens, run ids).

Export: OTLP/HTTP to DESK_OTLP_ENDPOINT (default http://localhost:6006/v1/traces, a local Phoenix), and always to
a JSONL file (DESK_TRACE_FILE, default runs/traces/spans.jsonl) so `desk trace <id>` works without a backend.
DESK_TRACING=0 switches tracing off. Nothing here may break a run: export errors are swallowed by the SDK.

Challenge 14: traces are redacted. Every string attribute, status message and exception passes through
desk.guard.pii.redact (emails, phones, PAN, GSTIN, account numbers and the customer contacts' names) before it is
recorded, so neither the JSONL file nor Phoenix holds personal data. DESK_TRACE_REDACT=0 turns it off (debugging
only). TracedClient also refuses to send a prompt that contains a secret from the environment.
"""
import contextvars
import json
import os
import threading
from contextlib import contextmanager
from pathlib import Path

from opentelemetry import trace
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.sdk.trace.export import BatchSpanProcessor, SimpleSpanProcessor, SpanExporter, SpanExportResult
from opentelemetry.trace import Status, StatusCode

PREVIEW = 2000  # characters of input/output kept on a span
_lock = threading.Lock()
_state = {"provider": None, "file": None}


class JsonlExporter(SpanExporter):
    """Every finished span as one JSON line: enough to rebuild a trace tree offline."""

    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()

    def export(self, spans):
        lines = []
        for s in spans:
            lines.append(json.dumps({
                "trace_id": f"{s.context.trace_id:032x}", "span_id": f"{s.context.span_id:016x}",
                "parent_id": f"{s.parent.span_id:016x}" if s.parent else None, "name": s.name,
                "start": s.start_time, "end": s.end_time,
                "status": s.status.status_code.name, "status_message": s.status.description,
                "attributes": dict(s.attributes or {}),
                "events": [{"name": e.name, "attributes": dict(e.attributes or {})} for e in s.events]},
                ensure_ascii=False, default=str))
        with self._lock, self.path.open("a", encoding="utf-8") as f:
            f.write("\n".join(lines) + "\n")
        return SpanExportResult.SUCCESS

    def shutdown(self):
        pass


def enabled():
    return os.getenv("DESK_TRACING", "1") != "0"


def init(service="desk", *, endpoint=None, file=None, otlp=None, simple=False, exporters=()):
    """Set up the tracer provider once per process. Returns the JSONL path (or None when tracing is off).
    `exporters` adds extra span exporters (tests use an in-memory one)."""
    with _lock:
        if _state["provider"] is not None or not enabled():
            return _state["file"]
        provider = TracerProvider(resource=Resource.create({"service.name": service, "openinference.project.name": service}))
        path = Path(file or os.getenv("DESK_TRACE_FILE", "runs/traces/spans.jsonl"))
        proc = SimpleSpanProcessor if simple else BatchSpanProcessor
        provider.add_span_processor(proc(JsonlExporter(path)))
        for exp in exporters:
            provider.add_span_processor(SimpleSpanProcessor(exp))
        use_otlp = otlp if otlp is not None else os.getenv("DESK_OTLP", "1") != "0"
        if use_otlp:
            try:
                from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
                url = endpoint or os.getenv("DESK_OTLP_ENDPOINT", "http://localhost:6006/v1/traces")
                provider.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=url, timeout=3)))
            except Exception:  # an exporter that cannot start must not stop Desk
                pass
        _state.update(provider=provider, file=str(path))
        return str(path)


def reset():
    """Shut tracing down (tests, and the end of a CLI run). The next init() starts afresh."""
    with _lock:
        p = _state["provider"]
        _state.update(provider=None, file=None)
    if p is not None:
        p.shutdown()


def flush():
    p = _state["provider"]
    if p is not None:
        p.force_flush(timeout_millis=5000)


def tracer():
    """Desk's own provider (not the global one, so tests can reset it); a no-op tracer when tracing is off."""
    p = _state["provider"]
    return p.get_tracer("desk") if p is not None else trace.NoOpTracer()


def _preview(value):
    if value is None:
        return None
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, default=str)
    return text if len(text) <= PREVIEW else text[:PREVIEW] + f"... [{len(text)} chars]"


def current_trace_id():
    ctx = trace.get_current_span().get_span_context()
    return f"{ctx.trace_id:032x}" if ctx.is_valid else None


@contextmanager
def span(name, kind="CHAIN", **attributes):
    """A span with OpenInference kind and plain attributes (None values are dropped)."""
    with tracer().start_as_current_span(name) as s:
        s.set_attribute("openinference.span.kind", kind)
        set_attrs(s, attributes)
        try:
            yield s
        except BaseException as exc:
            s.set_status(Status(StatusCode.ERROR, _redact(f"{type(exc).__name__}: {exc}"[:500])))
            s.add_event("exception", {"exception.type": type(exc).__name__,
                                      "exception.message": _redact(str(exc)[:1000])})
            raise


def _redact(v):
    if os.getenv("DESK_TRACE_REDACT", "1") == "0":
        return v
    from desk.guard import pii
    pii.load_known(os.getenv("DESK_DB", "data/orders.db"))
    if isinstance(v, str):
        return pii.redact(v)
    if isinstance(v, (list, tuple)):
        return [pii.redact(x) if isinstance(x, str) else x for x in v]
    return v


def set_attrs(s, attributes):
    for k, v in attributes.items():
        if v is None:
            continue
        if isinstance(v, (dict, list, tuple)) and not (isinstance(v, (list, tuple)) and all(isinstance(x, str) for x in v)):
            v = _preview(v)
        s.set_attribute(k, _redact(v))


def in_context(fn):
    """Carry the caller's context into a worker thread (threads and pools do not copy contextvars): the trace
    context, so child spans join the caller's trace, and the cost meter, so an eval trial counts its subagents."""
    ctx = contextvars.copy_context()

    def run(*a, **kw):
        return ctx.copy().run(fn, *a, **kw)  # a copy per call: one Context cannot be entered by two threads
    return run


# --- the cost meter (Challenge 13 evals): every model call made inside `with meter() as m:` adds to m ------------

_meter = contextvars.ContextVar("desk_meter", default=None)


class Meter:
    def __init__(self):
        self.calls = self.input_tokens = self.output_tokens = 0
        self.cost = 0.0
        self._lock = threading.Lock()

    def add(self, tin, tout, cost):
        with self._lock:
            self.calls += 1
            self.input_tokens += tin
            self.output_tokens += tout
            self.cost += cost


@contextmanager
def meter():
    m = Meter()
    token = _meter.set(m)
    try:
        yield m
    finally:
        _meter.reset(token)


# --- model calls ---------------------------------------------------------------------------------------

def llm_cost(settings, usage):
    p, o = settings.price_input_per_mtok, settings.price_output_per_mtok
    read = int(usage.get("cache_read_input_tokens") or 0)
    write = int(usage.get("cache_creation_input_tokens") or 0)
    plain = int(usage.get("input_tokens") or 0)
    out = int(usage.get("output_tokens") or 0)
    return (plain * p + write * p * 1.25 + read * p * 0.1 + out * o) / 1_000_000


class TracedClient:
    """Wraps a Bedrock runtime client: every invoke_model becomes a `chat <model>` span."""

    def __init__(self, client, settings, secrets=None):
        self._client, self._settings = client, settings
        if secrets is None and os.getenv("DESK_SECRET_SCAN", "1") != "0":
            from desk.guard.secrets import SecretScanner
            secrets = SecretScanner()
        self._secrets = secrets  # Challenge 14: secrets never in prompts

    def __getattr__(self, name):
        return getattr(self._client, name)

    def invoke_model(self, **kw):
        if self._secrets is not None:
            self._secrets.check_prompt(kw.get("body") or "")  # raises SecretInPrompt: nothing is sent
        model = kw.get("modelId", self._settings.model)
        try:
            body = json.loads(kw.get("body") or "{}")
        except (TypeError, ValueError):
            body = {}
        op = "chat"
        with span(f"{op} {model}", "LLM", **{
                "gen_ai.operation.name": op, "gen_ai.provider.name": "aws.bedrock", "gen_ai.request.model": model,
                "gen_ai.request.max_tokens": body.get("max_tokens"),
                "llm.model_name": model, "llm.provider": "aws",
                "desk.tools_offered": len(body.get("tools") or []) or None,
                "desk.structured_output": "output_config" in body or None,
                "input.value": _preview((body.get("messages") or [])[-1:] or None)}) as s:
            response = self._client.invoke_model(**kw)
            raw = response["body"].read()
            data = json.loads(raw)
            usage = data.get("usage", {})
            read = int(usage.get("cache_read_input_tokens") or 0)
            write = int(usage.get("cache_creation_input_tokens") or 0)
            tin = int(usage.get("input_tokens") or 0) + read + write
            tout = int(usage.get("output_tokens") or 0)
            cost = llm_cost(self._settings, usage)
            if _meter.get() is not None:
                _meter.get().add(tin, tout, cost)
            tools = [b.get("name") for b in data.get("content", []) if b.get("type") == "tool_use"]
            text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
            set_attrs(s, {"gen_ai.response.model": data.get("model") or model,
                          "gen_ai.response.finish_reasons": [data.get("stop_reason") or "unknown"],
                          "gen_ai.usage.input_tokens": tin, "gen_ai.usage.output_tokens": tout,
                          "llm.token_count.prompt": tin, "llm.token_count.completion": tout,
                          "llm.token_count.total": tin + tout,
                          "desk.cache_read_tokens": read, "desk.cache_write_tokens": write,
                          "desk.cost_usd": round(cost, 6),
                          "desk.tool_calls_requested": tools or None,
                          "output.value": _preview(text or (tools and {"tool_use": tools}))})
            import io
            response = dict(response)
            response["body"] = io.BytesIO(raw)
            return response


# --- reading traces back (desk trace) ---------------------------------------------------------------

def load_spans(path=None, trace_id=None):
    path = Path(path or _state["file"] or os.getenv("DESK_TRACE_FILE", "runs/traces/spans.jsonl"))
    if not path.exists():
        return []
    out = []
    with path.open(encoding="utf-8") as f:
        for line in f:
            if not line.strip():
                continue
            s = json.loads(line)
            if trace_id is None or s["trace_id"].startswith(trace_id):
                out.append(s)
    return out


def format_tree(spans, max_attr=140):
    """The trace as an indented tree, children in start order, with the attributes that matter."""
    by_parent = {}
    ids = {s["span_id"] for s in spans}
    for s in spans:
        parent = s["parent_id"] if s["parent_id"] in ids else None
        by_parent.setdefault(parent, []).append(s)
    for kids in by_parent.values():
        kids.sort(key=lambda s: s["start"])
    t0 = min((s["start"] for s in spans), default=0)
    keys = ("gen_ai.usage.input_tokens", "gen_ai.usage.output_tokens", "desk.cost_usd", "desk.tool_calls_requested",
            "gen_ai.tool.call.arguments", "desk.tool_error", "desk.stop_reason", "desk.verdict", "desk.failure",
            "output.value")
    lines = []

    def walk(parent, depth):
        for s in by_parent.get(parent, []):
            a = s["attributes"]
            ms = (s["end"] - s["start"]) / 1e6
            flag = " !! " + (s["status_message"] or "error") if s["status"] == "ERROR" else ""
            extra = " ".join(f"{k.split('.')[-1]}={str(a[k])[:max_attr]}" for k in keys if k in a)
            lines.append(f"{'  ' * depth}+{(s['start'] - t0) / 1e9:7.2f}s {ms:8.0f}ms  {s['name']}{flag}  "
                         f"[{s['span_id'][:8]}] {extra}".rstrip())
            walk(s["span_id"], depth + 1)
    walk(None, 0)
    return "\n".join(lines)
