"""Modal: each job is a Sandbox. Uses the monthly free credit and refuses to plan past it."""
from __future__ import annotations

import json
import threading
import time
import tomllib
from datetime import UTC, datetime
from pathlib import Path

from .. import config, store
from ..models import GPU_VRAM, JobRequest, Offer, ProviderError, ProviderStatus, ProviderUnavailable, Quota, fits
from ..remote import build
from .base import JobContext, Provider, find_tool, run_tool

# USD per hour, from `modal billing rates` (December 2026); refreshed live when possible.
GPU_RATES = {"T4": 0.54, "L4": 0.74, "A10": 0.99, "L40S": 1.99, "A100-40": 2.19, "A100-80": 2.69,
             "RTX6000": 3.39, "H100": 4.29, "H200": 4.99, "B200": 7.49}
RATE_KEYS = {"T4": "t4", "L4": "l4", "A10": "a10g", "L40S": "l40s", "A100-40": "a100_40gb",
             "A100-80": "a100_80gb", "RTX6000": "rtx6000", "H100": "h100", "H200": "h200", "B200": "b200"}
MODAL_NAMES = {"A10": "A10G", "A100-40": "A100-40GB", "A100-80": "A100-80GB", "RTX6000": "RTX-PRO-6000"}
CPU_RATE, MEM_RATE = 0.1419, 0.024      # sandbox rates per core-hour and GiB-hour
MOUNT = "/uci"


class Modal(Provider):
    name = "modal"
    label = "Modal"
    max_hours = 23.5
    metered = True
    weight = 3.0
    _rates: dict | None = None

    def __init__(self, cfg: dict, account: str = "") -> None:
        super().__init__(cfg, account)
        self.opts = cfg["modal"]

    def _billing(self, *args: str) -> dict:
        tool = find_tool("modal")
        if not tool:
            raise ProviderUnavailable("The modal package is not installed.")
        out = run_tool([tool, "billing", *args, "--json"], 60, env=self.tool_env)
        return json.loads(out[out.index("{"):])

    def _config_file(self) -> Path:
        return Path(self.tool_env["MODAL_CONFIG_PATH"]) if self.account else Path.home() / ".modal.toml"

    def credential_files(self) -> list[Path]:
        return [self._config_file()]

    def _client(self):
        """An explicit client for a named account; None lets the SDK use its own sign-in.

        The SDK reads its settings once per process, so environment variables are not enough here.
        """
        import modal
        if not self.account:
            return None
        if self._cached_client is None:
            try:
                profiles = list(tomllib.loads(self._config_file().read_text()).values())
                profile = next((p for p in profiles if p.get("active")), profiles[0])
                self._cached_client = modal.Client.from_credentials(profile["token_id"], profile["token_secret"])
            except (OSError, IndexError, KeyError, tomllib.TOMLDecodeError) as exc:
                raise ProviderUnavailable(f"{self.name} is not signed in. Run: uci connect {self.name}") from exc
        return self._cached_client

    _cached_client = None

    def _signed_in(self) -> bool:
        import os
        if self.account:
            return self._config_file().exists()
        return bool(os.environ.get("MODAL_TOKEN_ID")) or self._config_file().exists()

    def status(self) -> ProviderStatus:
        setup = (f"Run `uci connect {self.name}`." if self.account
                 else "Create an account at modal.com, then run `uci connect modal`.")
        if not self._signed_in():
            return ProviderStatus(False, "Not signed in", setup)
        try:
            spent = float(self._billing("summary")["metered_cost"])
        except (ProviderError, ValueError, KeyError) as exc:
            # Without the real spend we cannot promise a job is free, so do not offer Modal.
            return ProviderStatus(False, f"Could not read this month's spend: {exc}", setup)
        now = datetime.now(UTC)
        month = now.replace(day=1, hour=0, minute=0, second=0, microsecond=0)
        reset = month.replace(year=now.year + now.month // 12, month=now.month % 12 + 1)
        # Billing lags behind, so never report less than what UCI itself has used.
        own = sum((min(job["ended_at"], time.time()) - job["started_at"]) / 3600 * job["offer"]["usd_per_hour"]
                  for job in store.finished_since(self.name, month.timestamp()))
        return ProviderStatus(True, "Signed in", quotas=[
            Quota("credit", "usd", self.opts["free_usd"], max(spent, own), reset.isoformat(),
                  note="Spend from Modal; the credit size comes from UCI's config.")])

    def _gpu_rates(self) -> dict:
        if Modal._rates is None:
            Modal._rates = dict(GPU_RATES)
            try:
                live = self._billing("rates")
                for gpu, key in RATE_KEYS.items():
                    if f"gpu_hour_cost_{key}" in live:
                        Modal._rates[gpu] = float(live[f"gpu_hour_cost_{key}"])
            except (ProviderError, ValueError):
                pass
        return Modal._rates

    def offer(self, request: JobRequest) -> Offer | None:
        base = self.opts["cpu"] * CPU_RATE + self.opts["memory_mb"] / 1024 * MEM_RATE
        if request.gpu == "tpu":
            return None
        if request.gpu == "none":
            return Offer("CPU", usd_per_hour=round(base, 4), pool="credit")
        options = [(rate, gpu) for gpu, rate in self._gpu_rates().items() if fits(request, gpu, GPU_VRAM[gpu])]
        if not options:
            return None
        rate, gpu = min(options)
        return Offer(gpu, 1, GPU_VRAM[gpu], round(rate + base, 4), "credit")

    def _card_flag(self) -> Path:
        return config.data_dir() / f"{self.name.replace(':', '-')}-needs-card"

    def blocked(self, request: JobRequest) -> str:
        # Modal only says this when a GPU is requested. Ask again after a day,
        # or at once with --on, in case a card has been added.
        flag = self._card_flag()
        if request.wants_gpu and flag.exists() and time.time() - flag.stat().st_mtime < 86400:
            return ("this Modal account needs a payment method before it can use GPUs. "
                    f"After adding one, run a job with --on {self.name} once")
        return ""

    def submit(self, ctx: JobContext) -> None:
        import modal

        client = self._client()
        spec = ctx.spec(requirements=[])            # installed in the image, off the GPU clock
        packages = list(self.opts["base_packages"]) if ctx.offer.accelerator != "CPU" else []
        packages += ctx.request.requirements
        image = modal.Image.debian_slim(python_version="3.12")
        if packages:
            image = image.uv_pip_install(*packages)
        script = ctx.dir / "remote.py"
        script.write_text(build.script(spec, f"'{MOUNT}/{ctx.id}'", "'/tmp/uci'"))
        try:
            app = modal.App.lookup("uci", create_if_missing=True, client=client)
            volume = modal.Volume.from_name("uci-jobs", create_if_missing=True, client=client)
            with volume.batch_upload(force=True) as batch:
                batch.put_file(str(ctx.bundle), f"/{ctx.id}/bundle.tar.gz")
                batch.put_file(str(script), f"/{ctx.id}/remote.py")
            ctx.remember(uploaded=True)
            gpu = None if ctx.offer.accelerator == "CPU" else MODAL_NAMES.get(ctx.offer.accelerator, ctx.offer.accelerator)
            sandbox = modal.Sandbox.create(
                "python", "-u", f"{MOUNT}/{ctx.id}/remote.py", app=app, image=image, gpu=gpu, client=client,
                cpu=self.opts["cpu"], memory=self.opts["memory_mb"], volumes={MOUNT: volume},
                timeout=min(ctx.request.timeout_s + 120, 24 * 3600))
        except modal.exception.AuthError as exc:
            raise ProviderUnavailable(f"Modal sign-in failed: {exc}") from exc
        except modal.exception.Error as exc:
            text = str(exc)
            if "payment method" in text.lower() and ctx.offer.accelerator != "CPU":
                self._card_flag().touch()
            kind = ProviderUnavailable if any(
                w in text.lower() for w in ("limit", "quota", "credit", "payment", "billing", "exhausted")) else ProviderError
            raise kind(f"Modal did not accept the job: {text[-400:]}") from exc
        finally:
            script.unlink(missing_ok=True)
        ctx.remember(sandbox=sandbox.object_id)
        if ctx.offer.accelerator != "CPU":
            self._card_flag().unlink(missing_ok=True)

    def _sandbox(self, ctx: JobContext):
        import modal
        return modal.Sandbox.from_id(ctx.remote["sandbox"], client=self._client())

    def poll(self, ctx: JobContext) -> str:
        self._follow(ctx)
        code = self._sandbox(ctx).poll()
        if code is None:
            return "running" if ctx.log.exists() and ctx.log.stat().st_size else "starting"
        ctx.remember(sandbox_exit=code)
        thread = self._threads.pop(ctx.id, None)
        if thread:
            thread.join(15)
        return "done"

    _threads: dict[str, threading.Thread] = {}

    def _follow(self, ctx: JobContext) -> None:
        """Copy the sandbox's output into the job log. Replays from the start after a restart."""
        thread = self._threads.get(ctx.id)
        if thread and thread.is_alive():
            return
        if thread and ctx.log.exists() and ctx.log.stat().st_size:
            return                                   # stream ended normally
        sandbox = self._sandbox(ctx)

        def pump() -> None:
            try:
                with ctx.log.open("w") as fh:
                    for chunk in sandbox.stdout:
                        fh.write(chunk)
                        fh.flush()
            except Exception as exc:                 # logs are best effort; the result is not
                with ctx.log.open("a") as fh:
                    fh.write(f"\n[uci] live log interrupted: {exc}\n")

        thread = threading.Thread(target=pump, daemon=True)
        self._threads[ctx.id] = thread
        thread.start()

    def fetch(self, ctx: JobContext) -> None:
        import modal
        volume = modal.Volume.from_name("uci-jobs", client=self._client())
        for name in ("result.json", "outputs.tar.gz"):
            part = ctx.dir / f"{name}.part"
            try:
                with part.open("wb") as fh:
                    volume.read_file_into_fileobj(f"/{ctx.id}/{name}", fh)
                part.replace(ctx.dir / name)
            except (FileNotFoundError, modal.exception.NotFoundError):
                part.unlink(missing_ok=True)

    def cancel(self, ctx: JobContext) -> None:
        if ctx.remote.get("sandbox"):
            self._sandbox(ctx).terminate()
        self.cleanup(ctx)

    def cleanup(self, ctx: JobContext) -> None:
        import modal
        if ctx.remote.get("uploaded"):
            try:
                modal.Volume.from_name("uci-jobs", client=self._client()).remove_file(f"/{ctx.id}", recursive=True)
            except (FileNotFoundError, modal.exception.Error):
                pass
