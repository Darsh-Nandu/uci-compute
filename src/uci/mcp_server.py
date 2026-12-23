"""MCP server: lets an AI assistant run experiments through UCI."""
from __future__ import annotations

import functools

from mcp.server.mcpserver import MCPServer

from . import health, store
from .engine import Engine
from .models import ACTIVE, UCIError
from .requests import make
from .server import public

server = MCPServer(
    "uci",
    instructions=(
        "Runs code on the user's free GPU allowances (Kaggle, Colab, Modal, Lightning, SSH machines). "
        "Typical flow: list_providers, run_job, then job_status with wait_seconds until the state is final, "
        "then job_log and the output paths. Allowances are scarce: test on gpu='none' or with a small run first, set "
        "timeout close to what the job needs, and save results by writing files to the folder in $UCI_OUTPUT_DIR. "
        "Each job starts on a fresh machine. A service can have several accounts, such as kaggle:work. Use the active "
        "one unless the user names another, and never switch accounts because an allowance ran out: that breaks the "
        "services' rules and can get the user's accounts restricted."),
    log_level="ERROR",
)


@functools.lru_cache(maxsize=1)
def engine() -> Engine:
    instance = Engine()
    instance.recover()
    return instance


def _brief(job: dict) -> dict:
    job = public(job)
    keep = ("id", "name", "state", "provider", "message", "created_at", "started_at", "ended_at", "attempts")
    return {**{k: job[k] for k in keep}, "accelerator": f"{job['offer']['count']}x {job['offer']['accelerator']}",
            "exit_code": job["result"].get("exit_code"), "gpus": job["result"].get("gpus", [])}


def _tail(text: str, chars: int) -> str:
    return text if len(text) <= chars else f"[... {len(text) - chars} earlier characters omitted ...]\n" + text[-chars:]


def _tool(func):
    """Return expected problems as data the model can read and act on."""
    @functools.wraps(func)
    def wrapper(*args, **kwargs):
        try:
            return func(*args, **kwargs)
        except UCIError as exc:
            return {"error": str(exc)}
    return server.tool()(wrapper)


@_tool
def list_providers() -> dict:
    """List compute services, whether each is ready, and the free allowance left on it."""
    return {"providers": engine().provider_info(60)}


@_tool
def check_health() -> dict:
    """Check UCI and every connection now, with what is wrong and how to fix it. Runs no job and uses no allowance."""
    engine().sync()
    return {"checks": [c.to_dict() for c in [*health.system(), *health.connections(engine())]]}


@_tool
def run_job(code: str = "", command: str = "", script: str = "", args: list[str] | None = None,
            directory: str = "", files: dict[str, str] | None = None, requirements: list[str] | None = None,
            gpu: str = "none", min_vram_gb: int = 0, timeout: str = "30m", outputs: list[str] | None = None,
            env: dict[str, str] | None = None, provider: str = "", name: str = "", dry_run: bool = False) -> dict:
    """Start a job on the best free machine and return at once with its id.

    Give exactly one of: code (Python source), command (bash), or script (path on this computer to
    a .py, .sh or .ipynb file). `directory` uploads a local folder as the working directory; `files`
    adds small text files. gpu: none, any, tpu, or a model such as T4, L4, A100. timeout covers setup and
    the run (such as 20m or 2h). PyTorch is preinstalled on GPU machines. Files written to
    $UCI_OUTPUT_DIR come back automatically; `outputs` adds paths or globs from the working directory.
    Leave provider empty to let UCI choose. dry_run only reports where the job could go.
    """
    request, bundle = make(code=code, command=command, script=script, args=args, directory=directory, files=files,
                           requirements=requirements, gpu=gpu, min_vram_gb=min_vram_gb, timeout=timeout,
                           outputs=outputs or [], env=env or {}, provider=provider, name=name)
    if dry_run:
        return engine().plan(request).to_dict()
    job = engine().submit(request, **bundle)
    return {**_brief(job), "why": job["routing"]["candidates"][0]["reason"], "bundle": job["bundle"]}


@_tool
def job_status(job_id: str, wait_seconds: int = 0) -> dict:
    """Get a job's state. Set wait_seconds (up to 50) to wait for it to finish; call again if still active.

    Final states: succeeded, failed, cancelled, lost. Includes the end of the log and local output paths.
    """
    engine().recover()
    job = engine().wait(job_id, min(max(wait_seconds, 0), 50))
    return {**_brief(job), "finished": job["state"] not in ACTIVE, "outputs": engine().outputs(job_id),
            "log_tail": _tail(engine().log(job_id), 3000)}


@_tool
def job_log(job_id: str, max_chars: int = 20000) -> dict:
    """Get a job's log, live while it runs. Long logs are cut to the last max_chars characters."""
    return {"log": _tail(engine().log(job_id), max_chars)}


@_tool
def list_jobs(limit: int = 20) -> dict:
    """List recent jobs, newest first."""
    return {"jobs": [_brief(job) for job in store.recent(limit)]}


@_tool
def cancel_job(job_id: str) -> dict:
    """Stop a job and release its machine, so it stops using the allowance."""
    engine().cancel(job_id)
    return _brief(engine().wait(job_id, 30))
