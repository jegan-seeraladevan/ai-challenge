"""Skills (Challenge 10): capabilities as folders.

    skills/<name>/SKILL.md     front matter (name, description) + the instructions
    skills/<name>/scripts/*.py optional scripts the skill tells the agent to run

Only the one-line description of each skill sits in the system prompt. The body is loaded with load_skill when the
agent decides the skill is relevant, and a skill's scripts run with run_skill_script. Skills are discovered by
scanning the folder at start-up, so deleting a folder removes the capability with no code change.

Skill scripts are reviewed code that ships with the repo, so they run as a normal subprocess (with a timeout and a
minimal environment). Code the model writes goes to the sandbox instead (desk/harness/sandbox.py).
"""
import os
import re
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from desk.tools import ToolError


@dataclass(frozen=True)
class Skill:
    name: str
    description: str
    folder: Path

    @property
    def body(self):
        text = (self.folder / "SKILL.md").read_text(encoding="utf-8")
        return text.split("---", 2)[2].strip() if text.startswith("---") else text

    @property
    def scripts(self):
        folder = self.folder / "scripts"
        return sorted(p.name for p in folder.glob("*.py")) if folder.is_dir() else []


def _front_matter(text):
    if not text.startswith("---"):
        return {}
    head = text.split("---", 2)[1]
    return {k.strip(): v.strip() for k, v in (line.split(":", 1) for line in head.splitlines() if ":" in line)}


def discover(folder="skills"):
    """Every skills/<name>/SKILL.md with a name and a description."""
    skills = {}
    root = Path(folder)
    if not root.is_dir():
        return skills
    for path in sorted(root.glob("*/SKILL.md")):
        meta = _front_matter(path.read_text(encoding="utf-8"))
        if meta.get("name") and meta.get("description"):
            skills[meta["name"]] = Skill(meta["name"], meta["description"], path.parent)
    return skills


class Skills:
    def __init__(self, folder="skills", python=sys.executable, timeout=60):
        self.folder, self.python, self.timeout = Path(folder), python, timeout
        self.skills = discover(folder)

    def prompt(self):
        if not self.skills:
            return ""
        lines = "\n".join(f"- {s.name}: {s.description}" for s in self.skills.values())
        return ("\n\nSkills (call load_skill with the name to read a skill's instructions before you use it; only "
                f"load the ones the task needs):\n{lines}")

    def load(self, name):
        skill = self.skills.get(name)
        if skill is None:
            raise ToolError("not_found", f"there is no skill named {name!r}",
                            f"available: {', '.join(self.skills) or 'none'}")
        return {"skill": name, "instructions": skill.body, "scripts": skill.scripts}

    def run_script(self, name, script, args):
        skill = self.skills.get(name)
        if skill is None:
            raise ToolError("not_found", f"there is no skill named {name!r}")
        if not re.fullmatch(r"[A-Za-z0-9_\-]+\.py", script) or script not in skill.scripts:
            raise ToolError("not_found", f"skill {name!r} has no script {script!r}",
                            f"its scripts: {', '.join(skill.scripts) or 'none'}")
        env = {k: v for k, v in os.environ.items() if k.upper() in ("PATH", "SYSTEMROOT", "TEMP", "TMP")}
        env["PYTHONIOENCODING"] = "utf-8"
        try:
            done = subprocess.run([self.python, str(skill.folder / "scripts" / script), *map(str, args)],
                                  capture_output=True, text=True, encoding="utf-8", timeout=self.timeout, env=env,
                                  cwd=os.getcwd())
        except subprocess.TimeoutExpired:
            raise ToolError("timeout", f"{script} did not finish within {self.timeout}s") from None
        return {"skill": name, "script": script, "exit_code": done.returncode,
                "stdout": done.stdout[-8000:], "stderr": done.stderr[-2000:]}
