"""The contract every provider implements."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .. import accounts, store
from ..models import JobRequest, Offer, ProviderError, ProviderStatus

ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")


@dataclass
class JobContext:
    """What a provider gets while driving one job."""
    id: str
    request: JobRequest
    offer: Offer
    dir: Path
    remote: dict                     # provider's own bookkeeping, saved in the job store
    save: Callable[[dict], None]

    @property
    def bundle(self) -> Path:
        return self.dir / "bundle.tar.gz"

    @property
    def log(self) -> Path:
        return self.dir / "log.txt"

    def remember(self, **fields) -> None:
        self.remote.update(fields)
        self.save(self.remote)

    def spec(self, **overrides) -> dict:
        r = self.request
        return {"id": self.id, "command": r.command, "requirements": r.requirements, "env": r.env,
                "outputs": r.outputs, "timeout_s": r.timeout_s,
                "accelerator": self.offer.accelerator, **overrides}


class Provider:
    name = ""
    label = ""
    poll_interval = 3.0
    max_hours = 12.0
    # Counts against real money once the free credit is gone, so the router is stricter.
    metered = False
    # Multiplier on the router's score. Higher = keep in reserve.
    weight = 1.0
    # Extra time after the job's own limit before UCI gives up on it (image builds, downloads).
    grace_s = 3600
    # Extra time a job may wait for a machine before it starts. Only for services that report a queue.
    queue_s = 0

    def __init__(self, cfg: dict, account: str = "") -> None:
        self.cfg = cfg
        self.service, self.account = self.name, account
        if account:
            self.name, self.label = f"{self.service}:{account}", f"{self.label} ({account})"

    @property
    def tool_env(self) -> dict[str, str | None]:
        """Points the service's command line tool at this account."""
        return accounts.environment(self.service, self.account)

    def credential_files(self) -> list[Path]:
        """Files that change when the user signs in or out, so UCI knows to ask again."""
        return []

    def credential_stamp(self) -> list[int]:
        return [path.stat().st_mtime_ns if path.exists() else 0 for path in self.credential_files()]

    def concerns(self) -> list[str]:
        """Problems that do not stop the service from working. Asked after status()."""
        return []

    def status(self) -> ProviderStatus:
        raise NotImplementedError

    def offer(self, request: JobRequest) -> Offer | None:
        """Best match for the request, ignoring quota. None if it can never fit."""
        raise NotImplementedError

    def blocked(self, request: JobRequest) -> str:
        """Why this account cannot run the request for now, learned from earlier refusals."""
        return ""

    def submit(self, ctx: JobContext) -> None:
        """Start the job. On ProviderError, UCI cleans up and tries the next provider."""
        raise NotImplementedError

    def poll(self, ctx: JobContext) -> str:
        """Return 'starting', 'running' or 'done'. Also brings ctx.log up to date."""
        raise NotImplementedError

    def fetch(self, ctx: JobContext) -> None:
        """Put result.json and outputs.tar.gz into ctx.dir."""
        raise NotImplementedError

    def cancel(self, ctx: JobContext) -> None:
        raise NotImplementedError

    def cleanup(self, ctx: JobContext) -> None:
        """Delete what UCI created remotely. Called after results are safely local."""

    # Helpers -----------------------------------------------------------------

    def in_flight(self, pool: str, value: Callable[[Offer, float], float]) -> float:
        """Allowance already promised to jobs that have not finished, at their full time limit."""
        total = 0.0
        for job in store.active(self.name):
            offer = Offer(**job["offer"])
            if offer.pool == pool:
                total += value(offer, job["request"]["timeout_s"] / 3600)
        return total


def find_tool(name: str) -> str | None:
    """A CLI from UCI's own environment first, then PATH."""
    local = Path(sys.executable).parent / name
    return str(local) if local.exists() else shutil.which(name)


def tool_env(extra: dict[str, str | None] | None = None) -> dict[str, str]:
    """This process's environment plus `extra`, where None removes a variable."""
    merged = {**os.environ, **(extra or {})}
    return {key: value for key, value in merged.items() if value is not None}


def run_tool(args: list[str], timeout: float = 120, check: bool = True, env: dict | None = None) -> str:
    """Run a CLI without a terminal and return its combined output."""
    try:
        proc = subprocess.run(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                              timeout=timeout, env=tool_env({"NO_COLOR": "1", "TERM": "dumb", **(env or {})}))
    except subprocess.TimeoutExpired as exc:
        raise ProviderError(f"{Path(args[0]).name} {args[1]} did not answer within {timeout:.0f}s") from exc
    except OSError as exc:
        raise ProviderError(f"Could not run {args[0]}: {exc}") from exc
    out = ANSI.sub("", proc.stdout.decode("utf-8", "replace")).strip()
    if check and proc.returncode != 0:
        raise ProviderError(last_lines(out) or f"{Path(args[0]).name} exited with {proc.returncode}")
    return out


def last_lines(text: str, count: int = 4) -> str:
    return "\n".join([line for line in text.splitlines() if line.strip()][-count:])
