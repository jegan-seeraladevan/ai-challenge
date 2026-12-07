"""The code sandbox (Challenge 10): code the model writes never runs on this machine directly.

run_code(code, files) writes the code to a fresh working directory, copies in the data files it asked for (from
an allow-list), and runs it in a throw-away Docker container:

    --network none              no network at all
    --mount <workdir> -> /work  the ONLY host folder the container can see (no home directory, no repo)
    --read-only --tmpfs /tmp    the image itself cannot be changed
    --user 65534:65534          nobody, not root
    --cap-drop ALL, --security-opt no-new-privileges, --pids-limit, --memory, --cpus
    a wall-clock timeout, after which the container is killed

There is deliberately no fallback: without Docker the tool reports "unavailable" rather than running the code on
the host.
"""
import shutil
import subprocess
import uuid
from pathlib import Path

from desk.tools import ToolError

DEFAULT_IMAGE = "python:3.12-slim"
DATA_FILES = {"catalog.csv": "data/catalog.csv", "orders.db": "data/orders.db"}


class DockerSandbox:
    def __init__(self, root="runs/sandbox", image=DEFAULT_IMAGE, timeout=60, memory="512m", cpus="1",
                 runner=subprocess.run, docker=None, data_files=None):
        self.root, self.image, self.timeout, self.memory, self.cpus = Path(root), image, timeout, memory, cpus
        self.runner = runner
        self.docker = docker if docker is not None else shutil.which("docker")
        self.data_files = data_files or DATA_FILES

    def command(self, workdir, name):
        return [self.docker or "docker", "run", "--rm", "--name", name,
                "--network", "none",
                "--mount", f"type=bind,source={Path(workdir).resolve()},target=/work",
                "--workdir", "/work",
                "--read-only", "--tmpfs", "/tmp:rw,size=64m",
                "--user", "65534:65534",
                "--cap-drop", "ALL", "--security-opt", "no-new-privileges",
                "--pids-limit", "128", "--memory", self.memory, "--cpus", self.cpus,
                "--env", "HOME=/tmp",
                self.image, "python", "main.py"]

    def run(self, code, files=()):
        if not self.docker:
            raise ToolError("unavailable", "the code sandbox needs Docker, which is not installed on this machine; "
                                           "code is never run outside the sandbox",
                            "answer without running code, or ask the user to install Docker Desktop")
        unknown = [f for f in files if f not in self.data_files]
        if unknown:
            raise ToolError("invalid_arguments", f"files not available to the sandbox: {', '.join(unknown)}",
                            f"available: {', '.join(self.data_files)}")
        name = f"desk-sandbox-{uuid.uuid4().hex[:12]}"
        workdir = self.root / name
        workdir.mkdir(parents=True)
        (workdir / "main.py").write_text(code, encoding="utf-8")
        for f in files:
            shutil.copyfile(self.data_files[f], workdir / f)
        before = {p.name for p in workdir.iterdir()}
        try:
            done = self.runner(self.command(workdir, name), capture_output=True, text=True, encoding="utf-8",
                               errors="replace", timeout=self.timeout)
        except subprocess.TimeoutExpired:
            self.runner([self.docker, "rm", "-f", name], capture_output=True, text=True)
            raise ToolError("timeout", f"the code ran longer than {self.timeout}s and was stopped") from None
        created = sorted({p.name for p in workdir.iterdir()} - before)
        return {"exit_code": done.returncode, "stdout": (done.stdout or "")[-8000:],
                "stderr": (done.stderr or "")[-3000:], "files_created": created, "workdir": str(workdir),
                "sandbox": "docker, no network, only the working directory mounted"}
