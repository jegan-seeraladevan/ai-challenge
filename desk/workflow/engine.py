"""A small durable workflow engine on SQLite (Challenge 11). Code owns the control flow; this file makes it durable.

A workflow is a plain Python function `fn(ctx, services)`. Everything it does that must survive a crash goes
through the context:

    ctx.step(name, fn)          run fn once and checkpoint its (JSON) output. On a re-run the stored output is
                                returned and fn is not called again. Failures are retried with exponential backoff.
    ctx.parallel({name: fn})    several steps at the same time (threads), each checkpointed on its own
    ctx.effect(name, key, fn)   a side effect, run at most once per idempotency key (the key is also passed to the
                                downstream system, which de-duplicates too)
    ctx.wait_for_approval(...)  pause: the run is parked as `waiting` and the worker moves on. A decision recorded
                                later (CLI, web endpoint) re-queues it, and the next run of the function gets past
                                this point with the decision.

Resuming is re-running: the worker calls the function from the top, completed steps return their checkpoints
instantly, and execution continues at the first step that has none. That is why the step order must be decided by
code (deterministic), with the model's judgement only inside steps.

Tables (in .desk/workflows.db):
    runs       id, workflow, status (queued | running | waiting | completed | rejected | failed), input, result,
               request_key (one run per customer request), worker + lease_until (crash detection)
    steps      the checkpoints: (run, step) -> output, attempts, timing
    effects    idempotency key -> result of the side effect
    approvals  what is waiting for whom, and the decision (approve / reject / edited amount)
    events     every state transition, in order: the run's timeline
"""
import json
import os
import socket
import sqlite3
import threading
import time
import traceback
import uuid
from datetime import datetime, timedelta
from pathlib import Path

STATUSES = ("queued", "running", "waiting", "completed", "rejected", "failed")
FINAL = ("completed", "rejected", "failed")


class Suspend(Exception):
    """Raised inside a workflow to park it (waiting for a person)."""


class Finish(Exception):
    """Raised inside a workflow to end it early with a final status (e.g. rejected)."""

    def __init__(self, status, result):
        super().__init__(status)
        self.status, self.result = status, result


class StepFailed(Exception):
    pass


class DecisionError(Exception):
    pass


def _now(clock):
    return clock().isoformat(timespec="milliseconds")


class Engine:
    def __init__(self, path=".desk/workflows.db", *, clock=datetime.now, sleep=time.sleep, lease_seconds=120,
                 worker=None):
        self.path, self.clock, self.sleep, self.lease_seconds = Path(path), clock, sleep, lease_seconds
        self.worker = worker or f"{socket.gethostname()}:{os.getpid()}"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, workflow TEXT NOT NULL, status TEXT NOT NULL,
                input TEXT NOT NULL, result TEXT, request_key TEXT UNIQUE, worker TEXT, lease_until TEXT,
                created TEXT NOT NULL, updated TEXT NOT NULL, parent TEXT);
            CREATE TABLE IF NOT EXISTS steps (run_id TEXT NOT NULL, name TEXT NOT NULL, seq INTEGER NOT NULL,
                status TEXT NOT NULL, output TEXT, error TEXT, attempts INTEGER NOT NULL, started TEXT, finished TEXT,
                PRIMARY KEY (run_id, name));
            CREATE TABLE IF NOT EXISTS effects (key TEXT PRIMARY KEY, run_id TEXT NOT NULL, name TEXT NOT NULL,
                result TEXT NOT NULL, created TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS approvals (run_id TEXT NOT NULL, name TEXT NOT NULL, request TEXT NOT NULL,
                requested TEXT NOT NULL, decision TEXT, amount REAL, approver TEXT, note TEXT, decided TEXT,
                escalated TEXT, PRIMARY KEY (run_id, name));
            CREATE TABLE IF NOT EXISTS events (id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
                time TEXT NOT NULL, kind TEXT NOT NULL, step TEXT, detail TEXT, worker TEXT);
            """)

    def _db(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)  # autocommit; explicit BEGIN where needed
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA journal_mode=WAL")
        return db

    # --- events ----------------------------------------------------------------------------------------
    def record(self, run_id, kind, step=None, **detail):
        with self._db() as db:
            db.execute("INSERT INTO events (run_id, time, kind, step, detail, worker) VALUES (?,?,?,?,?,?)",
                       (run_id, _now(self.clock), kind, step, json.dumps(detail, ensure_ascii=False, default=str),
                        self.worker))

    def timeline(self, run_id):
        with self._db() as db:
            return [{**dict(r), "detail": json.loads(r["detail"] or "{}")}
                    for r in db.execute("SELECT * FROM events WHERE run_id=? ORDER BY id", (run_id,))]

    # --- runs -----------------------------------------------------------------------------------------
    def submit(self, workflow, input, request_key=None, parent=None):
        """Create a queued run. One run per request key: submitting the same request again returns the
        existing run instead of starting a second one. Returns (run_id, created)."""
        with self._db() as db:
            if request_key:
                row = db.execute("SELECT id FROM runs WHERE request_key=?", (request_key,)).fetchone()
                if row:
                    return row["id"], False
            run_id = f"wf-{self.clock().strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:6]}"
            now = _now(self.clock)
            db.execute("INSERT INTO runs (id, workflow, status, input, request_key, created, updated, parent) "
                       "VALUES (?,?,?,?,?,?,?,?)", (run_id, workflow, "queued", json.dumps(input, ensure_ascii=False),
                                                    request_key, now, now, parent))
        self.record(run_id, "run_created", workflow=workflow, request_key=request_key, parent=parent)
        return run_id, True

    def run_row(self, run_id):
        with self._db() as db:
            row = db.execute("SELECT * FROM runs WHERE id=?", (run_id,)).fetchone()
        if row is None:
            raise KeyError(f"no workflow run {run_id!r}")
        out = dict(row)
        out["input"] = json.loads(out["input"])
        out["result"] = json.loads(out["result"]) if out["result"] else None
        return out

    def runs(self, status=None):
        with self._db() as db:
            sql = "SELECT id, workflow, status, created, updated FROM runs" + (" WHERE status=?" if status else "")
            return [dict(r) for r in db.execute(sql + " ORDER BY created", (status,) if status else ())]

    def other_runs_for_order(self, order_id, run_id):
        """Other runs (not replays of each other) whose classify step named this order: a duplicate-request signal."""
        with self._db() as db:
            me = db.execute("SELECT parent FROM runs WHERE id=?", (run_id,)).fetchone()
            family = {run_id, me["parent"]} - {None} if me else {run_id}
            rows = db.execute("SELECT s.run_id, r.parent FROM steps s JOIN runs r ON r.id=s.run_id "
                              "WHERE s.name='classify' AND s.status='done' "
                              "AND json_extract(s.output, '$.order_id')=?", (order_id,)).fetchall()
        return sorted(r["run_id"] for r in rows if r["run_id"] not in family and r["parent"] not in family)

    def steps(self, run_id):
        with self._db() as db:
            return [{**dict(r), "output": json.loads(r["output"]) if r["output"] else None}
                    for r in db.execute("SELECT * FROM steps WHERE run_id=? ORDER BY seq", (run_id,))]

    def replay(self, run_id, from_step, prompts=None):
        """Stretch: a new run that keeps the checkpoints of every step before `from_step` and re-runs from there,
        optionally with changed prompts. Its side effects reuse the original run's idempotency keys where the
        workflow says so (a refund is never paid twice by a replay)."""
        run = self.run_row(run_id)
        steps = self.steps(run_id)
        names = [s["name"] for s in steps]
        if from_step not in names:
            raise KeyError(f"{run_id} has no step {from_step!r}; steps: {', '.join(names)}")
        cut = next(s["seq"] for s in steps if s["name"] == from_step)
        new_input = {**run["input"], "replay_of": run["input"].get("replay_of") or run_id,
                     "prompts": {**run["input"].get("prompts", {}), **(prompts or {})}}
        new_id, _ = self.submit(run["workflow"], new_input, parent=run_id)
        kept = [s for s in steps if s["seq"] < cut and s["status"] == "done"]
        with self._db() as db:
            for s in kept:
                db.execute("INSERT INTO steps (run_id, name, seq, status, output, attempts, started, finished) "
                           "VALUES (?,?,?,?,?,?,?,?)", (new_id, s["name"], s["seq"], "done",
                                                        json.dumps(s["output"], ensure_ascii=False), 0,
                                                        s["started"], s["finished"]))
            # a person's decision is a checkpoint too: keep it when it was made before the replayed step began
            first = next(s for s in steps if s["name"] == from_step)
            for a in db.execute("SELECT * FROM approvals WHERE run_id=? AND decision IS NOT NULL AND decided <= ?",
                                (run_id, first["started"] or "9999")).fetchall():
                db.execute("INSERT INTO approvals (run_id, name, request, requested, decision, amount, approver, note, "
                           "decided, escalated) VALUES (?,?,?,?,?,?,?,?,?,?)",
                           (new_id, a["name"], a["request"], a["requested"], a["decision"], a["amount"],
                            a["approver"], a["note"], a["decided"], a["escalated"]))
                kept.append({"name": f"{a['name']} (decision: {a['decision']} by {a['approver']})"})
        self.record(new_id, "replay_from", from_step, original=run_id, kept=[s["name"] for s in kept],
                    changed_prompts=sorted(prompts or {}))
        return new_id

    def _set_status(self, run_id, status, result=None, **detail):
        with self._db() as db:
            old = db.execute("SELECT status FROM runs WHERE id=?", (run_id,)).fetchone()["status"]
            db.execute("UPDATE runs SET status=?, updated=?, result=COALESCE(?, result), "
                       "worker=CASE WHEN ?='running' THEN worker ELSE NULL END, "
                       "lease_until=CASE WHEN ?='running' THEN lease_until ELSE NULL END WHERE id=?",
                       (status, _now(self.clock), json.dumps(result, ensure_ascii=False) if result is not None else None,
                        status, status, run_id))
        self.record(run_id, "status", frm=old, to=status, **detail)

    def claim(self, run_id=None):
        """Take one runnable run: queued, or running with an expired lease (its worker died). Returns the id."""
        now = self.clock()
        lease = (now + timedelta(seconds=self.lease_seconds)).isoformat(timespec="milliseconds")
        with self._lock, self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            sql = ("SELECT id, status, worker FROM runs WHERE (status='queued' OR (status='running' AND lease_until < ?))"
                   + (" AND id=?" if run_id else "") + " ORDER BY created LIMIT 1")
            row = db.execute(sql, (now.isoformat(timespec="milliseconds"),) + ((run_id,) if run_id else ())).fetchone()
            if row is None:
                db.execute("COMMIT")
                return None
            db.execute("UPDATE runs SET status='running', worker=?, lease_until=?, updated=? WHERE id=?",
                       (self.worker, lease, _now(self.clock), row["id"]))
            db.execute("COMMIT")
        if row["status"] == "running":
            self.record(row["id"], "lease_expired", previous_worker=row["worker"])
        self.record(row["id"], "status", frm=row["status"], to="running", claimed_by=self.worker)
        return row["id"]

    def heartbeat(self, run_id):
        lease = (self.clock() + timedelta(seconds=self.lease_seconds)).isoformat(timespec="milliseconds")
        with self._db() as db:
            db.execute("UPDATE runs SET lease_until=? WHERE id=? AND worker=?", (lease, run_id, self.worker))

    def execute(self, run_id, registry, services):
        """Run (or resume) one claimed run until it finishes or waits. Returns the final status."""
        from desk import telemetry
        run = self.run_row(run_id)
        ctx = Context(self, run)
        with telemetry.span(f"workflow {run['workflow']}", "CHAIN", **{
                "desk.workflow": run["workflow"], "desk.run_id": run_id, "desk.replay_of": run["parent"],
                "desk.worker": self.worker, "input.value": run["input"]}) as s:
            status = self._execute(run_id, run, ctx, registry, services)
            telemetry.set_attrs(s, {"desk.status": status})
            if status == "failed":
                s.set_status(telemetry.Status(telemetry.StatusCode.ERROR, "workflow failed"))
            return status

    def _execute(self, run_id, run, ctx, registry, services):
        try:
            result = registry[run["workflow"]](ctx, services)
            self._set_status(run_id, "completed", result)
            return "completed"
        except Suspend:
            self._set_status(run_id, "waiting")
            return "waiting"
        except Finish as f:
            self._set_status(run_id, f.status, f.result)
            return f.status
        except Exception as exc:
            self._set_status(run_id, "failed", {"error": f"{type(exc).__name__}: {exc}"},
                             trace=traceback.format_exc(limit=3))
            return "failed"

    def work(self, registry, services, *, once=False, poll=1.0, stop=None, on_run=None, escalate_after=None):
        """The worker loop: claim runnable runs and execute them. With once=True, drain what is runnable and
        return. escalate_after (seconds) escalates approvals nobody has answered."""
        done = 0
        while stop is None or not stop.is_set():
            if escalate_after is not None:
                self.escalate_overdue(escalate_after)
            run_id = self.claim()
            if run_id is None:
                if once:
                    return done
                self.sleep(poll)
                continue
            status = self.execute(run_id, registry, services)
            done += 1
            if on_run:
                on_run(run_id, status)
        return done

    # --- approvals ------------------------------------------------------------------------------------
    def approval(self, run_id, name="approval"):
        with self._db() as db:
            row = db.execute("SELECT * FROM approvals WHERE run_id=? AND name=?", (run_id, name)).fetchone()
        if row is None:
            return None
        out = dict(row)
        out["request"] = json.loads(out["request"])
        return out

    def pending_approvals(self):
        with self._db() as db:
            rows = db.execute("SELECT a.* FROM approvals a JOIN runs r ON r.id=a.run_id "
                              "WHERE a.decision IS NULL AND r.status='waiting' ORDER BY a.requested").fetchall()
        return [{**dict(r), "request": json.loads(r["request"])} for r in rows]

    def decide(self, run_id, decision, approver, amount=None, note=None, name="approval"):
        """Record a person's decision (approve / reject / approve with an edited amount) and re-queue the run.
        A decision is final: a second one is refused."""
        if decision not in ("approve", "reject"):
            raise DecisionError("decision must be approve or reject")
        if not approver:
            raise DecisionError("say who decides (approver)")
        pending = self.approval(run_id, name)
        if pending is None:
            raise DecisionError(f"{run_id} is not waiting for an approval")
        if pending["decision"]:
            raise DecisionError(f"{run_id} was already decided: {pending['decision']} by {pending['approver']}")
        if amount is not None:
            if decision != "approve":
                raise DecisionError("an amount can only be given with approve")
            limit = pending["request"].get("max_amount")
            if amount <= 0 or (limit is not None and amount > limit + 0.005):
                raise DecisionError(f"the amount must be above 0 and at most ₹{limit:,.2f}")
        with self._db() as db:
            db.execute("BEGIN IMMEDIATE")
            cur = db.execute("UPDATE approvals SET decision=?, amount=?, approver=?, note=?, decided=? "
                             "WHERE run_id=? AND name=? AND decision IS NULL",
                             (decision, amount, approver, note, _now(self.clock), run_id, name))
            if cur.rowcount != 1:
                db.execute("ROLLBACK")
                raise DecisionError(f"{run_id} was decided by someone else just now")
            db.execute("UPDATE runs SET status='queued', updated=? WHERE id=? AND status='waiting'",
                       (_now(self.clock), run_id))
            db.execute("COMMIT")
        self.record(run_id, "decision_received", name, decision=decision, approver=approver, amount=amount, note=note)
        self.record(run_id, "status", frm="waiting", to="queued")

    def escalate_overdue(self, after_seconds):
        """Stretch: an approval nobody answered within `after_seconds` is escalated (once)."""
        cutoff = (self.clock() - timedelta(seconds=after_seconds)).isoformat(timespec="milliseconds")
        with self._db() as db:
            rows = db.execute("SELECT run_id, name, request FROM approvals WHERE decision IS NULL AND escalated IS NULL "
                              "AND requested < ?", (cutoff,)).fetchall()
            for r in rows:
                db.execute("UPDATE approvals SET escalated=? WHERE run_id=? AND name=?",
                           (_now(self.clock), r["run_id"], r["name"]))
        for r in rows:
            req = json.loads(r["request"])
            self.record(r["run_id"], "escalated", r["name"], to=req.get("escalate_to", "Finance Director"),
                        reason=f"no decision within {after_seconds / 3600:g} hours")
        return [r["run_id"] for r in rows]


class Context:
    """What a workflow function sees. See the module docstring."""

    def __init__(self, engine, run):
        self.engine, self.run = engine, run
        self.run_id, self.input = run["id"], run["input"]
        self._seq = 0
        self._lock = threading.Lock()

    def prompt(self, name, default):
        """A prompt, overridable per run (stretch: replay a run from a checkpoint with a changed prompt)."""
        return self.input.get("prompts", {}).get(name, default)

    def _checkpoint(self, name):
        with self.engine._db() as db:
            row = db.execute("SELECT * FROM steps WHERE run_id=? AND name=?", (self.run_id, name)).fetchone()
        return dict(row) if row else None

    def step(self, name, fn, *, retries=3, backoff=1.0):
        with self._lock:
            self._seq += 1
            seq = self._seq
        done = self._checkpoint(name)
        if done and done["status"] == "done":
            return json.loads(done["output"])
        from desk import telemetry
        with telemetry.span(f"step {name}", "CHAIN", **{"desk.step": name, "desk.seq": seq}) as s:
            output = self._run_step(name, fn, seq, done, retries, backoff)
            telemetry.set_attrs(s, {"output.value": output})
            return output

    def _run_step(self, name, fn, seq, done, retries, backoff):
        e = self.engine
        e.heartbeat(self.run_id)
        started = _now(e.clock)
        e.record(self.run_id, "step_started", name, attempt_from=(done or {}).get("attempts", 0) + 1)
        attempt, t0 = 0, time.perf_counter()
        while True:
            attempt += 1
            try:
                output = fn()
                json.dumps(output)  # checkpoints must be JSON
                break
            except (Suspend, Finish):
                raise
            except Exception as exc:
                if attempt >= retries:
                    e.record(self.run_id, "step_failed", name, attempt=attempt, error=f"{type(exc).__name__}: {exc}")
                    with e._db() as db:
                        db.execute("INSERT OR REPLACE INTO steps (run_id, name, seq, status, error, attempts, started) "
                                   "VALUES (?,?,?,?,?,?,?)", (self.run_id, name, seq, "failed",
                                                              f"{type(exc).__name__}: {exc}", attempt, started))
                    raise StepFailed(f"step {name} failed after {attempt} attempt(s): {exc}") from exc
                wait = backoff * 2 ** (attempt - 1)
                e.record(self.run_id, "step_retry", name, attempt=attempt, error=f"{type(exc).__name__}: {exc}",
                         wait_seconds=wait)
                e.sleep(wait)
        with e._db() as db:
            db.execute("INSERT OR REPLACE INTO steps (run_id, name, seq, status, output, attempts, started, finished) "
                       "VALUES (?,?,?,?,?,?,?,?)", (self.run_id, name, seq, "done",
                                                    json.dumps(output, ensure_ascii=False), attempt, started,
                                                    _now(e.clock)))
        e.record(self.run_id, "step_completed", name, attempt=attempt, ms=round((time.perf_counter() - t0) * 1000),
                 summary=_summary(output))
        return output

    def parallel(self, steps, **kw):
        """Run several steps at the same time; returns {name: output}. If one fails, the error is raised after
        all have finished (the others keep their checkpoints)."""
        self.engine.record(self.run_id, "parallel_started", ",".join(steps))
        results, errors = {}, {}

        def go(name, fn):
            try:
                results[name] = self.step(name, fn, **kw)
            except BaseException as exc:  # noqa: B902 - re-raised below
                errors[name] = exc
        from desk.telemetry import in_context
        threads = [threading.Thread(target=in_context(go), args=(n, f)) for n, f in steps.items()]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        if errors:
            raise next(iter(errors.values()))
        self.engine.record(self.run_id, "parallel_completed", ",".join(steps))
        return {n: results[n] for n in steps}

    def effect(self, name, key, fn):
        """A side effect, at most once per idempotency key. fn(key) gets the key to pass downstream."""
        e = self.engine
        with e._db() as db:
            row = db.execute("SELECT result FROM effects WHERE key=?", (key,)).fetchone()
        if row:
            e.record(self.run_id, "effect_skipped", name, key=key, reason="already executed with this key")
            return json.loads(row["result"])

        def once():
            result = fn(key)
            with e._db() as db:
                db.execute("INSERT OR IGNORE INTO effects (key, run_id, name, result, created) VALUES (?,?,?,?,?)",
                           (key, self.run_id, name, json.dumps(result, ensure_ascii=False), _now(e.clock)))
            e.record(self.run_id, "effect_executed", name, key=key)
            return result
        return self.step(name, once)

    def wait_for_approval(self, request, name="approval"):
        """Returns the decision once a person has made one; until then parks the run."""
        e = self.engine
        decided = e.approval(self.run_id, name)
        if decided and decided["decision"]:
            return {"decision": decided["decision"], "amount": decided["amount"], "approver": decided["approver"],
                    "note": decided["note"], "decided": decided["decided"]}
        if decided is None:
            with e._db() as db:
                db.execute("INSERT INTO approvals (run_id, name, request, requested) VALUES (?,?,?,?)",
                           (self.run_id, name, json.dumps(request, ensure_ascii=False), _now(e.clock)))
            e.record(self.run_id, "waiting_for_approval", name, approver=request.get("approver"),
                     amount=request.get("amount"))
        raise Suspend()

    def finish(self, status, result):
        raise Finish(status, result)


def _summary(output, limit=160):
    text = json.dumps(output, ensure_ascii=False)
    return text if len(text) <= limit else text[:limit - 3] + "..."
