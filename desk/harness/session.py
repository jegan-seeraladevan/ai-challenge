"""Sessions (Challenge 10): every event of a run is appended to runs/<run_id>/events.jsonl as it happens.

Events (one JSON object per line, flushed and fsync'd so a kill -9 loses at most the line being written):
    start         task, settings, context config, permission mode
    model         one model reply: content blocks, usage, latency
    compact       a compaction: the new head message, how many messages were kept, its token usage
    tool          one tool result (as the model saw it) with the permission decision
    step_end      the step's results are complete; the context engine's state (tools loaded, stored results)
    feedback      a hook sent the agent back to work (verify-before-finish)
    end           stop reason and answer

`desk agent --resume <run_id>` replays the log to rebuild the conversation and continues: tool calls whose result
is already in the log are NOT run again; a step interrupted half-way runs only its missing tool calls.
"""
import json
import os
from pathlib import Path


class SessionLog:
    def __init__(self, path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)

    def append(self, event):
        with self.path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(event, ensure_ascii=False) + "\n")
            f.flush()
            os.fsync(f.fileno())

    def events(self):
        if not self.path.exists():
            return []
        out = []
        for line in self.path.read_text(encoding="utf-8").splitlines():
            try:
                out.append(json.loads(line))
            except ValueError:  # a line cut short by the kill
                break
        return out


def find_session(run_id, runs_dir="runs"):
    path = Path(runs_dir) / run_id / "events.jsonl"
    if not path.exists():
        raise FileNotFoundError(f"no session log for {run_id!r} ({path})")
    return SessionLog(path)
