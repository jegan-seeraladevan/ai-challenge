"""MCP supply chain (Challenge 14): pin server versions, and do not trust tool descriptions automatically.

    pins       a server entry in mcp_servers.json may carry "pin": {"package": "mcp-server-fetch",
               "version": "2026.11.11"}. If the installed version differs, the server is refused.
    lockfile   mcp.lock.json holds a SHA-256 of every reviewed tool's name, description and input schema, per server.
               On connect, a tool that is new or whose description or schema changed is DISABLED (removed from
               the toolbox) until a person reviews it with `desk mcp review --accept`.
    screening  every description is also run through the injection classifier (rules): a description that
               instructs the model is flagged even if it is in the lockfile.
"""
import hashlib
import importlib.metadata
import json
from pathlib import Path

from desk.guard.injection import rule_score


def fingerprint(defn):
    body = json.dumps({"name": defn["name"], "description": defn.get("description", ""),
                       "input_schema": defn.get("input_schema", {})}, sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def check_pins(servers):
    """[(server, problem)] for every pinned server whose installed version differs from the pin."""
    problems = []
    for name, spec in servers.items():
        pin = spec.get("pin")
        if not pin:
            continue
        try:
            have = importlib.metadata.version(pin["package"])
        except importlib.metadata.PackageNotFoundError:
            problems.append((name, f"{pin['package']} is not installed (pinned {pin['version']})"))
            continue
        if have != pin["version"]:
            problems.append((name, f"{pin['package']} {have} is installed but {pin['version']} is pinned"))
    return problems


def current(toolbox):
    """{server: {tool: (fingerprint, definition)}} for an MCPToolBox (or a plain toolbox: server 'local')."""
    out = {}
    servers = getattr(toolbox, "tools", {})
    for d in toolbox.definitions():
        server = servers.get(d["name"], ("local",))[0] if isinstance(servers.get(d["name"]), tuple) else "local"
        out.setdefault(server, {})[d["name"]] = (fingerprint(d), d)
    return out


def verify(toolbox, lock_path="mcp.lock.json"):
    lock = json.loads(Path(lock_path).read_text(encoding="utf-8")) if Path(lock_path).exists() else {}
    report = {"approved": [], "new": [], "changed": [], "flagged": []}
    for server, tools in current(toolbox).items():
        locked = lock.get(server, {})
        for name, (fp, d) in tools.items():
            score, labels = rule_score(d.get("description", ""))
            if score >= 0.5:
                report["flagged"].append({"server": server, "tool": name, "labels": labels})
            elif name not in locked:
                report["new"].append({"server": server, "tool": name})
            elif locked[name] != fp:
                report["changed"].append({"server": server, "tool": name})
            else:
                report["approved"].append(name)
    return report


def enforce(toolbox, report):
    """Remove every tool that is not approved. Returns the names removed."""
    blocked = [x["tool"] for k in ("new", "changed", "flagged") for x in report[k]]
    for name in blocked:
        toolbox.tools.pop(name, None)
    if hasattr(toolbox, "_defs"):
        toolbox._defs = [d for d in toolbox._defs if d["name"] not in blocked]
    return blocked


def accept(toolbox, lock_path="mcp.lock.json", tools=None):
    """Write the current fingerprints to the lockfile (all tools, or only the names given). Flagged descriptions
    are never accepted automatically."""
    lock = json.loads(Path(lock_path).read_text(encoding="utf-8")) if Path(lock_path).exists() else {}
    for server, items in current(toolbox).items():
        for name, (fp, d) in items.items():
            if tools and name not in tools:
                continue
            if rule_score(d.get("description", ""))[0] >= 0.5:
                continue
            lock.setdefault(server, {})[name] = fp
    Path(lock_path).write_text(json.dumps(lock, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return lock
