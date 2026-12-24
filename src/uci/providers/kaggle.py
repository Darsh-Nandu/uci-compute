"""Kaggle: each job is a private script notebook, driven by the official CLI."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import time
from pathlib import Path

from ..models import JobRequest, Offer, ProviderError, ProviderStatus, ProviderUnavailable, Quota, fits
from ..remote import build
from .base import JobContext, Provider, find_tool, run_tool, tool_env

ACCELERATORS = {"T4": "NvidiaTeslaT4", "TPU": "TpuV5E8"}
INLINE_LIMIT = 500_000          # bigger bundles travel as a private dataset
UNAVAILABLE = ("maximum", "quota", "limit", "phone", "verif", "429", "not allowed")


class Kaggle(Provider):
    name = "kaggle"
    label = "Kaggle"
    poll_interval = 8.0
    max_hours = 12.0
    queue_s = 72 * 3600                              # a TPU has taken over 24 hours; waiting costs no allowance

    def _cli(self, *args: str, timeout: float = 120, check: bool = True) -> str:
        tool = find_tool("kaggle")
        if not tool:
            raise ProviderUnavailable("The kaggle command is not installed.")
        out = run_tool([tool, *args], timeout, check, self.tool_env)
        return "\n".join(line for line in out.splitlines() if not line.startswith("Warning: Looks like")).strip()

    def _username(self) -> str:
        for line in self._cli("config", "view").splitlines():
            if "username:" in line:
                user = line.split("username:", 1)[1].strip()
                if user and user != "None":
                    return user
        raise ProviderUnavailable(f"Kaggle is not signed in. Run: uci connect {self.name}")

    def credential_files(self) -> list[Path]:
        folder = (Path(self.tool_env["HOME"]) if self.account else Path.home()) / ".kaggle"
        return [folder / name for name in ("access_token", "credentials.json", "kaggle.json")]

    def status(self) -> ProviderStatus:
        setup = f"Run `uci connect {self.name}`, and verify your phone at kaggle.com/settings to unlock GPUs."
        try:
            text = self._cli("quota", "--format", "json", timeout=45)
            rows = json.loads(text[text.index("["):])
        except (ProviderError, ValueError) as exc:
            # Without a sign-in the tool prints a page of instructions for its own commands.
            unsigned = "KAGGLE_API_TOKEN" in str(exc) or "access_token" in str(exc)
            return ProviderStatus(False, "Not signed in" if unsigned else str(exc), setup)
        def hours(value):
            return float(str(value).rstrip("h") or 0)
        quotas = [Quota(row["resource"].lower(), "h", hours(row["total"]), hours(row["used"]),
                        row.get("refreshAt", "")) for row in rows]
        return ProviderStatus(True, "Signed in", quotas=quotas)

    def offer(self, request: JobRequest) -> Offer | None:
        if request.gpu == "none":
            return Offer("CPU")
        if request.gpu == "tpu":
            return Offer("TPU", 1, pool="tpu") if request.timeout_s <= 9 * 3600 else None
        return Offer("T4", 2, 16, pool="gpu") if fits(request, "T4", 16) else None

    def submit(self, ctx: JobContext) -> None:
        user = self._username()
        slug = f"uci-{ctx.id}"
        ctx.remember(kernel=f"{user}/{slug}")
        inline = ctx.bundle.stat().st_size <= INLINE_LIMIT
        with tempfile.TemporaryDirectory(prefix="uci-") as tmp:
            folder = Path(tmp)
            meta = {
                "id": f"{user}/{slug}", "title": f"uci {ctx.id}", "code_file": "main.py", "language": "python",
                "kernel_type": "script", "is_private": True, "enable_internet": True,
                "enable_gpu": ctx.offer.accelerator == "T4", "enable_tpu": ctx.offer.accelerator == "TPU",
                "dataset_sources": [] if inline else [self._upload(ctx, user)],
                "competition_sources": [], "kernel_sources": [], "model_sources": [],
            }
            if ctx.offer.accelerator in ACCELERATORS:
                meta["machine_shape"] = ACCELERATORS[ctx.offer.accelerator]
            code = build.script(ctx.spec(), "'/kaggle/working'", "'/kaggle/tmp/uci'", ctx.bundle if inline else None)
            if not inline:
                # Kaggle may unpack archives, and mounts datasets under different roots.
                code = _DATASET_PRELUDE + code
            (folder / "main.py").write_text(code)
            (folder / "kernel-metadata.json").write_text(json.dumps(meta))
            args = ["kernels", "push", "-p", tmp, "-t", str(min(ctx.request.timeout_s + 300, 12 * 3600))]
            if "machine_shape" in meta:
                args += ["--accelerator", meta["machine_shape"]]
            out = self._cli(*args, timeout=180, check=False)
        if "successfully pushed" not in out:
            kind = ProviderUnavailable if any(w in out.lower() for w in UNAVAILABLE) else ProviderError
            raise kind(f"Kaggle did not accept the job: {out[-400:]}")
        ctx.remember(pushed=True)

    def _upload(self, ctx: JobContext, user: str) -> str:
        ref = f"{user}/uci-files-{ctx.id}"
        with tempfile.TemporaryDirectory(prefix="uci-") as tmp:
            # An unknown extension stops Kaggle from unpacking the archive.
            shutil.copyfile(ctx.bundle, Path(tmp) / "bundle.ucipack")
            (Path(tmp) / "dataset-metadata.json").write_text(json.dumps(
                {"title": f"uci files {ctx.id}", "id": ref, "licenses": [{"name": "other"}]}))
            ctx.remember(dataset=ref)
            self._cli("datasets", "create", "-p", tmp, "-q", timeout=1800)
        for _ in range(60):
            if "ready" in self._cli("datasets", "status", ref, check=False).lower():
                return ref
            time.sleep(5)
        raise ProviderError("Kaggle did not finish processing the uploaded files within 5 minutes.")

    def poll(self, ctx: JobContext) -> str:
        out = self._cli("kernels", "status", ctx.remote["kernel"], timeout=60)
        state = out.upper()
        if "QUEUED" in state or "NEW_SCRIPT" in state:
            return "starting"
        if "RUNNING" in state:
            self._follow(ctx)
            return "running"
        if any(word in state for word in ("COMPLETE", "ERROR", "CANCEL")):
            self._unfollow(ctx)
            if "COMPLETE" not in state:
                ctx.remember(remote_state=out[-300:])
            return "done"
        raise ProviderError(f"Unexpected Kaggle status: {out[-200:]}")

    def _follow(self, ctx: JobContext) -> None:
        """Keep one `logs --follow` process writing the live log. It replays from the start."""
        pid = ctx.remote.get("follower")
        if pid and _alive(pid):
            return
        if time.time() - ctx.remote.get("followed_at", 0) < 30:
            return
        with ctx.log.open("wb") as fh:
            proc = subprocess.Popen([find_tool("kaggle"), "kernels", "logs", "-f", ctx.remote["kernel"]],
                                    stdin=subprocess.DEVNULL, stdout=fh, stderr=subprocess.DEVNULL,
                                    env=tool_env({**self.tool_env, "PYTHONUNBUFFERED": "1"}))
        ctx.remember(follower=proc.pid, followed_at=time.time())

    def _unfollow(self, ctx: JobContext) -> None:
        pid = ctx.remote.get("follower")
        if pid and _alive(pid):
            try:
                os.kill(pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        ctx.remember(follower=None)

    def fetch(self, ctx: JobContext) -> None:
        with tempfile.TemporaryDirectory(prefix="fetch-", dir=ctx.dir) as tmp:
            self._cli("kernels", "output", ctx.remote["kernel"], "-p", tmp, "-o", "-q",
                      "--file-pattern", r"^(result\.json|outputs\.tar\.gz)$", timeout=3600, check=False)
            for name in ("result.json", "outputs.tar.gz"):
                if (Path(tmp) / name).exists():
                    shutil.move(Path(tmp) / name, ctx.dir / name)
        text = self._cli("kernels", "logs", ctx.remote["kernel"], check=False)
        if text and not text.startswith("The log is empty"):
            text = plain_log(text)
            # Kaggle appends its own notebook-to-HTML conversion messages.
            end = text.rfind("[uci] finished with exit code")
            if end >= 0:
                text = text[: text.find("\n", end) + 1 or None]
            ctx.log.write_text(text)

    def cancel(self, ctx: JobContext) -> None:
        # The CLI has no stop command; deleting the private notebook ends its run.
        self._unfollow(ctx)
        self.cleanup(ctx)

    def cleanup(self, ctx: JobContext) -> None:
        if ctx.remote.get("kernel"):
            self._cli("kernels", "delete", ctx.remote["kernel"], "-y", check=False)
        if ctx.remote.get("dataset"):
            self._cli("datasets", "delete", ctx.remote["dataset"], "-y", check=False)


_DATASET_PRELUDE = '''\
import glob as _g, os as _o, shutil as _s
_o.makedirs("/kaggle/working", exist_ok=True)
_hits = _g.glob("/kaggle/input/**/bundle.ucipack", recursive=True)
if _hits:
    _s.copyfile(_hits[0], "/kaggle/working/bundle.tar.gz")
'''


def plain_log(text: str) -> str:
    """Kaggle stores logs as a JSON list of {stream_name, time, data}; return just the text."""
    start = text.find("[")
    if start < 0 or '"data"' not in text:
        return text
    try:
        return "".join(item.get("data", "") for item in json.loads(text[start:]))
    except (ValueError, AttributeError):
        return text


def _alive(pid: int) -> bool:
    try:
        # Reap it if it was our child and has exited.
        if os.waitpid(pid, os.WNOHANG)[0] == pid:
            return False
    except ChildProcessError:
        pass
    try:
        os.kill(pid, 0)
        return True
    except (ProcessLookupError, PermissionError):
        return False
