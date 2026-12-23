"""The operations every front end (CLI, HTTP, MCP) shares."""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from . import accounts, config, router, store
from . import bundle as bundling
from .models import ACTIVE, CANCELLED, JobRequest, Offer, ProviderStatus, Quota, UCIError
from .providers import JobContext, Provider, all_providers


class Engine:
    def __init__(self) -> None:
        self.cfg = config.load()
        self.providers: dict[str, Provider] = all_providers(self.cfg)
        self._seen = self._stamp()

    @staticmethod
    def _stamp() -> tuple:
        return accounts.stamp(), config.stamp()

    def sync(self) -> None:
        """Pick up settings, accounts and machines changed by another process, such as the CLI
        while the dashboard or an AI's MCP server keeps running."""
        now = self._stamp()
        if now != self._seen:
            if now[1] != self._seen[1]:
                self.cfg = config.load()
            self.providers, self._seen = all_providers(self.cfg), now

    def revision(self) -> str:
        """Changes whenever provider_info() may give a different answer. Cheap: only looks at files."""
        self.sync()
        path = config.data_dir() / "status.json"
        parts = [*self._seen, path.stat().st_mtime_ns if path.exists() else 0,
                 *(p.credential_stamp() for p in self.providers.values())]
        return hashlib.sha256(repr(parts).encode()).hexdigest()[:16]

    def standby(self) -> list[str]:
        """Accounts that only run jobs naming them, because another account of the service is active."""
        return [n for n, p in self.providers.items()
                if p.service in accounts.SERVICES and p.account != accounts.active(p.service)]

    def _disabled(self) -> list[str]:
        """Disabling a service covers all its accounts."""
        off = self.cfg["routing"]["disabled"]
        return [n for n, p in self.providers.items() if n in off or p.service in off]

    # Providers ---------------------------------------------------------------

    def statuses(self, max_age: float = 30, only: str = "", skip: list[str] = ()) -> dict[str, ProviderStatus]:
        """Ask providers in parallel, reusing answers younger than max_age seconds."""
        self.sync()
        path = config.data_dir() / "status.json"
        try:
            cache = json.loads(path.read_text())
        except (OSError, ValueError):
            cache = {}
        now = time.time()
        names = [n for n in self.providers if n not in skip and (not only or n == only)]
        # Signing in or out makes the old answer worthless, however fresh it is.
        stale = [n for n in names if n not in cache or now - cache[n]["at"] > max_age
                 or cache[n].get("credentials") != self.providers[n].credential_stamp()]

        def ask(name: str) -> ProviderStatus:
            started = time.monotonic()
            try:
                status = self.providers[name].status()
            except Exception as exc:       # one broken provider must not hide the others
                status = ProviderStatus(False, f"{type(exc).__name__}: {exc}")
            status.seconds = round(time.monotonic() - started, 2)
            return status

        if stale:
            with ThreadPoolExecutor(len(stale)) as pool:
                for name, status in zip(stale, pool.map(ask, stale), strict=False):
                    cache[name] = {"at": now, "credentials": self.providers[name].credential_stamp(),
                                   "ready": status.ready, "detail": status.detail, "setup": status.setup,
                                   "seconds": status.seconds, "quotas": [vars(q) for q in status.quotas]}
            tmp = path.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(cache))
            tmp.replace(path)
        return {n: ProviderStatus(cache[n]["ready"], cache[n]["detail"], cache[n]["setup"],
                                  [Quota(**q) for q in cache[n]["quotas"]], cache[n].get("seconds", 0)) for n in names}

    def provider_info(self, max_age: float = 30) -> list[dict]:
        self.sync()
        statuses, disabled, standby = self.statuses(max_age), self._disabled(), self.standby()
        return [{"name": n, "label": p.label, "ready": statuses[n].ready, "detail": statuses[n].detail,
                 "setup": "" if statuses[n].ready else statuses[n].setup, "max_hours": p.max_hours,
                 "metered": p.metered, "auto": n != "local" and n not in disabled and n not in standby,
                 "service": p.service, "account": p.account, "standby": n in standby,
                 "disabled": n in disabled, "address": getattr(p, "host", ""), "seconds": statuses[n].seconds,
                 "quotas": [q.to_dict() for q in statuses[n].quotas]} for n, p in self.providers.items()]

    def plan(self, request: JobRequest) -> router.Plan:
        self.sync()
        if request.provider and request.provider not in self.providers:
            raise UCIError(f"Unknown provider {request.provider!r}. Known: {', '.join(self.providers)}.")
        disabled, standby = self._disabled(), self.standby()
        skip = [] if request.provider else [*disabled, *standby, *request.exclude, "local"]
        return router.plan(request, self.providers, self.statuses(30, request.provider, skip),
                           disabled, standby)

    # Jobs --------------------------------------------------------------------

    def submit(self, request: JobRequest, *, directory: Path | None = None, script: Path | None = None,
               files: dict[str, str] | None = None) -> dict:
        """Pack the files, pick a provider and start a background worker. Returns the job."""
        job_id = secrets.token_hex(4)
        folder = config.job_dir(job_id)
        try:
            packed = bundling.build(folder / "bundle.tar.gz", directory=directory, script=script, files=files,
                                    max_mb=self.cfg["bundle"]["max_mb"])
            # The lock keeps two submissions from both claiming the last of an allowance.
            with store.lock("submit"):
                plan = self.plan(request)
                if not plan.candidates:
                    raise UCIError("No provider can run this job right now:\n" + plan.explain())
                best = plan.candidates[0]
                job = store.create(job_id, request.name or _default_name(request), best.provider,
                                   request.to_dict(), vars(best.offer))
        except BaseException:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        self._spawn(job_id)
        job["routing"] = plan.to_dict()
        job["bundle"] = {"files": packed.files, "bytes": packed.size, "withheld": packed.withheld}
        return job

    @staticmethod
    def _spawn(job_id: str) -> None:
        with (config.job_dir(job_id) / "worker.log").open("ab") as fh:
            subprocess.Popen([sys.executable, "-m", "uci.worker", job_id], stdin=subprocess.DEVNULL,
                             stdout=fh, stderr=subprocess.STDOUT, start_new_session=True)

    def recover(self) -> int:
        """Restart workers that died, for example after a reboot."""
        count = 0
        for job in store.active():
            if time.time() - job["created_at"] < 10:
                continue                             # its worker may still be starting
            with store.lock(f"jobs/{job['id']}/worker", blocking=False) as free:
                dead = free
            if dead:
                self._spawn(job["id"])
                count += 1
        return count

    def job(self, ref: str) -> dict:
        """Look a job up by id, unique id prefix, or 'last'."""
        if ref == "last":
            jobs = store.recent(1)
            if not jobs:
                raise UCIError("There are no jobs yet.")
            return jobs[0]
        found = store.find(ref) if re.fullmatch(r"[0-9a-f]{1,8}", ref) else []
        if not found:
            raise UCIError(f"No job {ref!r}.")
        if len(found) > 1:
            raise UCIError(f"{ref!r} matches several jobs; use more characters.")
        return found[0]

    def wait(self, ref: str, timeout: float) -> dict:
        end = time.time() + timeout
        job = self.job(ref)
        while job["state"] in ACTIVE and time.time() < end:
            time.sleep(0.5)
            job = store.get(job["id"])
        return job

    def log(self, ref: str, offset: int = 0) -> str:
        path = config.job_dir(self.job(ref)["id"]) / "log.txt"
        if not path.exists():
            return ""
        with path.open("rb") as fh:
            fh.seek(offset)
            return fh.read().decode("utf-8", "replace")

    def outputs(self, ref: str) -> list[dict]:
        root = config.job_dir(self.job(ref)["id"]) / "outputs"
        if not root.exists():
            return []
        return [{"name": p.relative_to(root).as_posix(), "bytes": p.stat().st_size, "path": str(p)}
                for p in sorted(root.rglob("*")) if p.is_file()]

    def cancel(self, ref: str) -> dict:
        self.sync()
        job = self.job(ref)
        if job["state"] not in ACTIVE:
            return job
        store.update(job["id"], cancel_requested=1)
        # A live worker notices the flag. Without one, stop the remote side from here.
        with store.lock(f"jobs/{job['id']}/worker", blocking=False) as free:
            if free:
                if job["remote"]:
                    self.providers[job["provider"]].cancel(self.context(job))
                store.update(job["id"], state=CANCELLED, ended_at=time.time(), message="Cancelled")
        return store.get(job["id"])

    def delete(self, ref: str) -> None:
        job = self.job(ref)
        if job["state"] in ACTIVE:
            raise UCIError("Cancel the job before deleting it.")
        shutil.rmtree(config.job_dir(job["id"]), ignore_errors=True)
        store.delete(job["id"])

    def context(self, job: dict) -> JobContext:
        return JobContext(job["id"], JobRequest(**job["request"]), Offer(**job["offer"]), config.job_dir(job["id"]),
                          job["remote"], lambda remote: store.update(job["id"], remote=remote))


def unpack_outputs(folder: Path) -> int:
    """Extract outputs.tar.gz. It came from a remote machine, so use the strict filter."""
    archive = folder / "outputs.tar.gz"
    if not archive.exists():
        return 0
    dest = folder / "outputs"
    dest.mkdir(exist_ok=True, mode=0o700)
    with tarfile.open(archive, "r:gz") as tar:
        tar.extractall(dest, filter="data")
    archive.unlink()
    return sum(1 for p in dest.rglob("*") if p.is_file())


def _default_name(request: JobRequest) -> str:
    if isinstance(request.command, str):
        return request.command[:40]
    parts = [p for p in request.command if p not in ("python", "python3", "-u")]
    return Path(parts[0]).name if parts else "job"
