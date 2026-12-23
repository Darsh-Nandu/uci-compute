"""Health check: is UCI itself fine, does every connection work, and can it really run a job?"""
from __future__ import annotations

import secrets
import shutil
import sqlite3
import urllib.error
import urllib.request
from dataclasses import asdict, dataclass

from . import config, store
from .engine import Engine
from .models import ACTIVE, SUCCEEDED, JobRequest, UCIError

OK, WARN, FAIL, OFF = "ok", "warning", "failed", "not in use"


@dataclass
class Check:
    name: str
    state: str
    detail: str
    fix: str = ""
    seconds: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def system(port: int = 8799) -> list[Check]:
    """UCI's own parts. Never raises: a broken part is a result."""
    checks = []
    try:
        config.load()
        checks.append(Check("settings", OK, str(config.config_path()) if config.config_path().exists() else "Defaults"))
    except UCIError as exc:
        checks.append(Check("settings", FAIL, str(exc), "Correct it with: uci config --edit"))
    free = shutil.disk_usage(config.data_dir()).free / 1e9
    checks.append(Check("disk", OK if free > 2 else WARN, f"{free:.0f} GB free for logs and results",
                        "" if free > 2 else "Delete old jobs with: uci clean"))
    try:
        path = config.data_dir() / "uci.db"
        count = len(store.recent(1_000_000))
        con = sqlite3.connect(path)
        try:
            state = con.execute("PRAGMA quick_check").fetchone()[0]
        finally:
            con.close()
        checks.append(Check("jobs", OK if state == "ok" else FAIL, f"{count} saved" if state == "ok" else state,
                            "" if state == "ok" else f"The job list is damaged. Move {path} away to start a new one."))
    except (sqlite3.Error, ValueError) as exc:
        checks.append(Check("jobs", FAIL, f"The job list cannot be read: {exc}",
                            f"Move {config.data_dir() / 'uci.db'} away to start a new one."))
    checks.append(_dashboard(port))
    return checks


def _dashboard(port: int) -> Check:
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/", timeout=2) as page:
            ours = b"<title>UCI</title>" in page.read(4000)
    except (urllib.error.URLError, OSError):
        return Check("dashboard", OFF, "Not running", "Start it with: uci serve")
    if ours:
        return Check("dashboard", OK, f"Running on http://127.0.0.1:{port}")
    return Check("dashboard", WARN, f"Another program uses port {port}", "Use another one: uci serve --port 8800")


def select(engine: Engine, names: list[str]) -> list[str]:
    for name in names:
        if name not in engine.providers:
            raise UCIError(f"There is no connection named {name!r}. Known: {', '.join(engine.providers)}.")
    return names or list(engine.providers)


def connections(engine: Engine, names: list[str] | None = None) -> list[Check]:
    """Ask every service now, ignoring remembered answers."""
    asked = bool(names)
    names = select(engine, names or [])
    statuses = engine.statuses(0, names[0] if len(names) == 1 else "", [n for n in engine.providers if n not in names])
    checks = []
    for name in names:
        status, provider = statuses[name], engine.providers[name]
        if not status.ready:
            # A service nobody signed in to is no fault, unless it was added by hand, signed in before, or asked about.
            wanted = asked or provider.account or provider.service == "ssh" or any(provider.credential_stamp())
            checks.append(Check(name, FAIL if wanted else OFF, status.detail, status.setup, status.seconds))
            continue
        concerns = [*provider.concerns()]
        for quota in status.quotas:
            if quota.total == 0:
                concerns.append(status.detail)
            elif quota.remaining is not None and quota.remaining < quota.total * 0.1:
                left = f"${quota.remaining:.2f}" if quota.unit == "usd" else f"{quota.remaining:.1f} h"
                concerns.append(f"Only {left} of {quota.pool.upper() if quota.pool != 'credit' else 'credit'} left"
                                + (f" until {quota.resets_at[:10]}" if quota.resets_at else ""))
        blocked = provider.blocked(JobRequest(command="true", gpu="any"))
        if blocked:
            concerns.append(f"GPU jobs: {blocked}")
        checks.append(Check(name, WARN if concerns else OK, ". ".join(concerns) or status.detail, "", status.seconds))
    return checks


def trial(engine: Engine, name: str, gpu: str = "none", patience: float = 900) -> Check:
    """Run a tiny job there, from upload to results, and compare what comes back."""
    word, label = secrets.token_hex(8), f"{name} test job"
    look = "nvidia-smi -L && " if gpu not in ("none", "tpu") else ""
    try:
        job = engine.submit(JobRequest(command=f'{look}cat word.txt > "$UCI_OUTPUT_DIR/word.txt"', name="health check", gpu=gpu,
                                       timeout_s=300, provider=name), files={"word.txt": word})
        job = engine.wait(job["id"], patience)
    except UCIError as exc:
        return Check(label, FAIL, str(exc))
    if job["state"] in ACTIVE:
        engine.cancel(job["id"])
        return Check(label, WARN, f"No result after {patience / 60:.0f} minutes, so UCI cancelled it. The last state was "
                                  f"{job['state']}{': ' + job['message'] if job['message'] else ''}",
                     "The service may be busy. Try later, or wait longer with --patience.")
    took = (job["ended_at"] or 0) - job["created_at"]
    files = {item["name"]: item["path"] for item in engine.outputs(job["id"])}
    if job["state"] != SUCCEEDED or "word.txt" not in files:
        return Check(label, FAIL, job["message"] or f"It ended as {job['state']}", f"See: uci logs {job['id']}", took)
    with open(files["word.txt"]) as fh:
        intact = fh.read() == word
    if not intact:
        return Check(label, FAIL, "The results did not match what was sent", f"See: uci logs {job['id']}", took)
    gpus = job["result"].get("gpus") or []
    engine.delete(job["id"])
    return Check(label, OK, "Uploaded, ran and returned its results" + (f" on {gpus[0]}" if gpus and look else ""), "", took)
