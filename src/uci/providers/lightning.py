"""Lightning AI: jobs run in a snapshot of a small CPU Studio that holds the files.

Written against lightning-sdk 2026.12 but not yet run against a live account.
"""
from __future__ import annotations

import os
import time
from datetime import UTC, datetime
from pathlib import Path

from .. import store
from ..models import GPU_VRAM, JobRequest, Offer, ProviderError, ProviderStatus, ProviderUnavailable, Quota, fits
from ..remote import build
from .base import JobContext, Provider

# USD per hour listed at lightning.ai/pricing, December 2026.
RATES = {"T4": 0.55, "L4": 0.79, "L40S": 3.54, "H200": 4.50}
CPU_RATE = 0.20


class Lightning(Provider):
    name = "lightning"
    label = "Lightning AI"
    poll_interval = 10.0
    max_hours = 4.0
    metered = True
    weight = 3.0

    def __init__(self, cfg: dict) -> None:
        super().__init__(cfg)
        self.opts = cfg["lightning"]

    def credential_files(self) -> list[Path]:
        return [Path.home() / ".lightning/credentials.json"]

    def status(self) -> ProviderStatus:
        try:
            import lightning_sdk  # noqa: F401
        except ImportError:
            return ProviderStatus(False, "lightning-sdk is not installed",
                                  "Experimental. Run `uv tool install \"uci-compute[lightning] @ git+https://github.com/Darsh-Nandu/uci-compute\"`.")
        if not (os.environ.get("LIGHTNING_API_KEY") or (Path.home() / ".lightning/credentials.json").exists()):
            return ProviderStatus(False, "Not signed in", "Experimental: UCI cannot use a `lightning login` yet. Start it with LIGHTNING_API_KEY set to a "
                                  "service-account key.")
        month = datetime.now(UTC).replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        used = sum((min(j["ended_at"], time.time()) - j["started_at"]) / 3600 * j["offer"]["usd_per_hour"]
                   for j in store.finished_since(self.name, month.timestamp()))
        detail = "Signed in" if self.opts["free_usd"] else "Signed in. To use it, run `uci connect lightning --credit 15` with the balance your account shows."
        return ProviderStatus(True, detail, quotas=[
            Quota("credit", "usd", self.opts["free_usd"], used, source="estimate",
                  note="Counts only UCI jobs this month. The credit size comes from your config.")])

    def offer(self, request: JobRequest) -> Offer | None:
        if request.gpu == "tpu":
            return None
        if request.gpu == "none":
            return Offer("CPU", usd_per_hour=CPU_RATE, pool="credit")
        options = [(rate, gpu) for gpu, rate in RATES.items() if fits(request, gpu, GPU_VRAM[gpu])]
        if not options:
            return None
        rate, gpu = min(options)
        return Offer(gpu, 1, GPU_VRAM[gpu], rate, "credit")

    def submit(self, ctx: JobContext) -> None:
        from lightning_sdk import Job, Machine, Studio

        script = ctx.dir / "remote.py"
        root = f"uci/{ctx.id}"
        script.write_text(build.script(ctx.spec(), f"os.path.abspath('{root}')", "'/tmp/uci'"))
        teamspace = self.opts["teamspace"] or None
        try:
            studio = Studio(self.opts["studio"], teamspace=teamspace)
            if str(getattr(studio.status, "value", studio.status)) != "Running":
                studio.start(Machine.CPU)
            studio.upload_file(str(ctx.bundle), f"{root}/bundle.tar.gz", progress_bar=False)
            studio.upload_file(str(script), f"{root}/remote.py", progress_bar=False)
            machine = Machine.CPU if ctx.offer.accelerator == "CPU" else getattr(Machine, ctx.offer.accelerator)
            job = Job.run(name=f"uci-{ctx.id}", command=f"python -u {root}/remote.py", machine=machine,
                          studio=studio, teamspace=teamspace, max_run_attempts=1, reuse_snapshot=False)
        except Exception as exc:                     # the SDK has no single base error
            text = f"{type(exc).__name__}: {exc}"
            unavailable = any(w in text.lower() for w in ("credit", "quota", "limit", "login", "unauthor", "balance"))
            raise (ProviderUnavailable if unavailable else ProviderError)(
                f"Lightning did not accept the job: {text[-400:]}") from exc
        finally:
            script.unlink(missing_ok=True)
        ctx.remember(job_id=job.id, submitted=time.time())

    def _job(self, ctx: JobContext):
        from lightning_sdk import Job
        return Job.from_id(ctx.remote["job_id"], teamspace=self.opts["teamspace"] or None)

    def poll(self, ctx: JobContext) -> str:
        job = self._job(ctx)
        state = str(getattr(job.status, "value", job.status))
        if state in ("Completed", "Failed", "Stopped", "Deleted"):
            return "done"
        started = ctx.remote["submitted"]
        if state == "Running" and time.time() - started > ctx.request.timeout_s + 900:
            job.stop()                               # the runner's own limit should have fired
        return "running" if state in ("Running", "Stopping") else "starting"

    def fetch(self, ctx: JobContext) -> None:
        import tempfile
        job = self._job(ctx)
        with tempfile.TemporaryDirectory(prefix="fetch-", dir=ctx.dir) as tmp:
            job.download_artifacts(tmp)
            for name in ("result.json", "outputs.tar.gz"):
                hit = next((p for p in Path(tmp).rglob(name) if ctx.id in p.as_posix()), None)
                if hit:
                    hit.replace(ctx.dir / name)
        try:
            ctx.log.write_text(str(job.logs))
        except Exception as exc:
            ctx.log.write_text(f"[uci] could not download the log: {exc}\n")

    def cancel(self, ctx: JobContext) -> None:
        if ctx.remote.get("job_id"):
            self._job(ctx).stop()

    def cleanup(self, ctx: JobContext) -> None:
        try:
            from lightning_sdk import Studio
            self._job(ctx).delete()
            Studio(self.opts["studio"], teamspace=self.opts["teamspace"] or None).delete_folder(f"uci/{ctx.id}")
        except Exception:
            pass                                     # leftovers are small and visible in the Studio
