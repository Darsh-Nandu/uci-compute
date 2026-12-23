"""This computer. Handy for trying a job before spending quota; never picked for you."""
from __future__ import annotations

import functools
import os
import shutil
import signal
import subprocess
import sys

from ..models import JobRequest, Offer, ProviderStatus, Quota, detect_gpu
from ..remote import build
from .base import JobContext, Provider


@functools.lru_cache(maxsize=1)
def _gpu() -> tuple[str, int, int] | None:
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        return None
    rows = [line.split(",") for line in out.stdout.splitlines() if "," in line]
    if out.returncode or not rows:
        return None
    model, vram = detect_gpu(rows[0][0], float(rows[0][1]))
    return model, len(rows), vram


class Local(Provider):
    name = "local"
    label = "This computer"
    poll_interval = 0.5
    max_hours = 24 * 7
    grace_s = 60

    def status(self) -> ProviderStatus:
        gpu = _gpu()
        return ProviderStatus(True, f"{gpu[1]}x {gpu[0]}" if gpu else "CPU only",
                              quotas=[Quota("host", "h", source="unpublished", note="No limit")])

    def offer(self, request: JobRequest) -> Offer | None:
        if request.gpu == "none":
            return Offer("CPU", pool="host")
        gpu = _gpu()
        if request.gpu == "tpu" or not gpu or gpu[2] < request.min_vram_gb:
            return None
        return Offer(gpu[0], gpu[1], gpu[2], pool="host") if request.gpu in ("any", gpu[0]) else None

    def submit(self, ctx: JobContext) -> None:
        root = ctx.dir / "run"
        root.mkdir(mode=0o700, exist_ok=True)
        shutil.copyfile(ctx.bundle, root / "bundle.tar.gz")
        spec = ctx.spec()
        if spec["requirements"]:
            # Never install into UCI's own environment.
            uv = shutil.which("uv")
            maker = [uv, "venv", "-q", "--seed", str(root / "venv")] if uv else [sys.executable, "-m", "venv", str(root / "venv")]
            subprocess.run(maker, check=True, capture_output=True)
        python = root / "venv/bin/python" if spec["requirements"] else sys.executable
        script = root / "remote.py"
        script.write_text(build.script(spec, repr(str(root)), repr(str(root))))
        with ctx.log.open("wb") as fh:
            proc = subprocess.Popen([str(python), "-u", str(script)], stdin=subprocess.DEVNULL, stdout=fh,
                                    stderr=subprocess.STDOUT, start_new_session=True)
        ctx.remember(pid=proc.pid)

    def poll(self, ctx: JobContext) -> str:
        pid = ctx.remote["pid"]
        try:
            if os.waitpid(pid, os.WNOHANG)[0] == pid:
                return "done"
        except ChildProcessError:
            pass
        if (ctx.dir / "run/result.json").exists():
            return "done"
        try:
            os.kill(pid, 0)
        except (ProcessLookupError, PermissionError):
            return "done"
        return "running"

    def fetch(self, ctx: JobContext) -> None:
        for name in ("result.json", "outputs.tar.gz"):
            path = ctx.dir / "run" / name
            if path.exists():
                shutil.move(path, ctx.dir / name)

    def cancel(self, ctx: JobContext) -> None:
        pid = ctx.remote.get("pid")
        if pid:
            kids = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True).stdout.split()
            for group in (*map(int, kids), pid):
                try:
                    os.killpg(group, signal.SIGTERM)
                except (ProcessLookupError, PermissionError):
                    pass
        self.cleanup(ctx)

    def cleanup(self, ctx: JobContext) -> None:
        shutil.rmtree(ctx.dir / "run", ignore_errors=True)
