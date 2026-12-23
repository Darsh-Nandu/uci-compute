"""Google Colab through Google's own `colab` command line tool.

Uses `colab new` / `exec` / `stop` only. `colab ssh` is avoided on purpose: Colab's
FAQ lists SSH-style remote control among the things free runtimes may be ended for.
"""
from __future__ import annotations

import contextlib
import os
import re
import signal
import subprocess
import time

from ..models import JobRequest, Offer, ProviderError, ProviderStatus, ProviderUnavailable, Quota, fits
from ..remote import build
from .base import ANSI, JobContext, Provider, find_tool, run_tool, tool_env

INSTALL = "uv tool install google-colab-cli"
UNAVAILABLE = ("too many", "quota", "limit", "unavailable", "capacity", "no backend", "denied", "authorize",
               "412", "429", "503")


class Colab(Provider):
    name = "colab"
    label = "Google Colab"
    max_hours = 11.5
    weight = 1.0

    def _cli(self, *args: str, timeout: float = 120, check: bool = True) -> str:
        tool = find_tool("colab")
        if not tool:
            raise ProviderUnavailable(f"The colab command is not installed. Run: {INSTALL}")
        out = run_tool([tool, *args], timeout, check, self.tool_env)
        if "To authorize colab-cli" in out:
            raise ProviderUnavailable("Colab is not signed in. " + self._how_to_sign_in())
        return out

    def _how_to_sign_in(self) -> str:
        return f"Run `uci connect {self.name}` in a terminal and finish the Google sign-in."

    def status(self) -> ProviderStatus:
        if not find_tool("colab"):
            return ProviderStatus(False, "The colab command is not installed",
                                  f"Run `uci connect {self.name}`. It installs Google's tool and signs you in.")
        try:
            self._cli("sessions", timeout=45)
        except ProviderError as exc:
            return ProviderStatus(False, str(exc), self._how_to_sign_in())
        return ProviderStatus(True, "Signed in", quotas=[
            Quota("gpu", "h", source="unpublished",
                  note="Google does not publish free limits; they change with your usage.")])

    def offer(self, request: JobRequest) -> Offer | None:
        if request.gpu == "none":
            return Offer("CPU")
        if request.gpu == "tpu":
            return Offer("TPU", pool="gpu")
        return Offer("T4", 1, 16, pool="gpu") if fits(request, "T4", 16) else None

    def submit(self, ctx: JobContext) -> None:
        session = f"uci-{ctx.id}"
        args = ["new", "-s", session]
        if ctx.offer.accelerator == "T4":
            args += ["--gpu", "T4"]
        elif ctx.offer.accelerator == "TPU":
            args += ["--tpu", "V5E1"]
        ctx.remember(session=session)
        try:
            self._cli(*args, timeout=300)
            self._cli("upload", "-s", session, str(ctx.bundle), "content/uci-bundle.tar.gz", timeout=1800)
        except ProviderError as exc:
            self._cli("stop", "-s", session, check=False)
            if isinstance(exc, ProviderUnavailable) or any(w in str(exc).lower() for w in UNAVAILABLE):
                raise ProviderUnavailable(f"Colab has no machine for this now: {exc}") from exc
            raise
        script = ctx.dir / "remote.py"
        prelude = ("import os, shutil\nos.makedirs('/content/uci', exist_ok=True)\n"
                   "shutil.move('/content/uci-bundle.tar.gz', '/content/uci/bundle.tar.gz')\n")
        fd = os.open(script, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as fh:
            fh.write(prelude + build.script(ctx.spec(), "'/content/uci'", "'/tmp/uci'"))
        # Its own session, so the run and its log outlive the UCI worker.
        with ctx.log.open("wb") as fh:
            proc = subprocess.Popen(
                [find_tool("colab"), "exec", "-s", session, "-f", str(script), "--timeout", "0"],
                stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.STDOUT, start_new_session=True,
                env=tool_env({"NO_COLOR": "1", "TERM": "dumb", **self.tool_env}))
        ctx.remember(pid=proc.pid, started=time.time())

    def poll(self, ctx: JobContext) -> str:
        if not _running(ctx.remote["pid"], ctx.remote["session"]):
            return "done"
        overdue = time.time() - ctx.remote["started"] > ctx.request.timeout_s + 600
        if overdue:
            return "done"
        return "running" if ctx.log.stat().st_size else "starting"

    def fetch(self, ctx: JobContext) -> None:
        for name in ("result.json", "outputs.tar.gz"):
            part = ctx.dir / f"{name}.part"
            try:
                self._cli("download", "-s", ctx.remote["session"], f"content/uci/{name}", str(part), timeout=3600)
            except ProviderError:
                part.unlink(missing_ok=True)
                continue
            if part.exists():
                part.replace(ctx.dir / name)
        if ctx.log.exists():
            ctx.log.write_text(ANSI.sub("", ctx.log.read_text(errors="replace")))

    def cancel(self, ctx: JobContext) -> None:
        self.cleanup(ctx)

    def cleanup(self, ctx: JobContext) -> None:
        # Always release the VM: an idle one still counts against the free allowance.
        if ctx.remote.get("session"):
            self._cli("stop", "-s", ctx.remote["session"], check=False)
        # Google's tool keeps waiting for minutes after its machine is gone.
        if ctx.remote.get("pid") and _running(ctx.remote["pid"], ctx.remote["session"]):
            with contextlib.suppress(ProcessLookupError):
                os.killpg(ctx.remote["pid"], signal.SIGTERM)
        (ctx.dir / "remote.py").unlink(missing_ok=True)


def _running(pid: int, marker: str) -> bool:
    try:
        # For our own child this is certain. Its command line is not: it reads as empty for a moment at startup.
        return os.waitpid(pid, os.WNOHANG)[0] != pid
    except ChildProcessError:
        pass
    try:
        # Started by an earlier worker. Check the command line, in case the pid was reused after a reboot.
        out = subprocess.run(["ps", "-ww", "-o", "command=", "-p", str(pid)], capture_output=True, text=True).stdout
    except OSError:
        return False
    return bool(re.search(re.escape(marker), out))
