"""Background process that sees one job through: submit, fail over, follow, fetch, clean up."""
from __future__ import annotations

import json
import sys
import time
import traceback

from . import disk, store
from .engine import Engine, unpack_outputs
from .models import ACTIVE, CANCELLED, FAILED, LOST, QUEUED, RUNNING, STARTING, SUCCEEDED, ProviderError, UCIError


def note(text: str) -> None:
    try:
        print(time.strftime("%Y-%m-%d %H:%M:%S"), text, flush=True)
    except OSError:                                   # a full disk; the job matters more than this line
        pass


def _cancelled(job_id: str) -> bool:
    return store.get(job_id)["cancel_requested"]


def _best_effort(what: str, func, *args) -> None:
    try:
        func(*args)
    except Exception as exc:
        note(f"{what} failed: {exc}")


def _start(engine: Engine, job: dict) -> bool:
    """Submit, moving on to the next provider while they decline. False if the job is over."""
    job_id, attempts = job["id"], job["attempts"]
    while True:
        ctx = engine.context(job)
        provider = engine.providers[job["provider"]]
        store.update(job_id, state=STARTING, message=f"Starting on {provider.label}")
        ctx.remember(phase="submitting")
        note(f"submitting to {provider.name}")
        try:
            provider.submit(ctx)
            ctx.remember(phase="submitted")
            return True
        except Exception as exc:
            note(traceback.format_exc())
            _best_effort("cleanup", provider.cleanup, ctx)
            attempts.append({"provider": provider.name, "error": str(exc)[:600], "at": time.time()})
            store.update(job_id, attempts=attempts, remote={})
            reason = str(exc)
            if not isinstance(exc, ProviderError):  # a bug here, not a refusal there
                store.update(job_id, state=FAILED, ended_at=time.time(), message=reason[:600])
                return False
        if _cancelled(job_id):
            store.update(job_id, state=CANCELLED, ended_at=time.time(), message="Cancelled")
            return False
        request = engine.context(job).request
        request.exclude = [*request.exclude, *(a["provider"] for a in attempts)]
        with store.lock("submit"):
            # Stay in an active state while choosing: watchers treat "failed" as the end.
            plan = None if request.provider else engine.plan(request)
            if not plan or not plan.candidates:
                detail = reason if not plan else f"{reason}\nNo other provider can take it:\n{plan.explain()}"
                store.update(job_id, state=FAILED, ended_at=time.time(), message=detail[:1500])
                return False
            best = plan.candidates[0]
            store.update(job_id, state=QUEUED, provider=best.provider, offer=vars(best.offer),
                         message=f"{provider.label} declined; trying {best.provider}")
        job = store.get(job_id)


def _clock() -> float:
    """Time that stands still while waiting for a full disk, so the wait does not count towards limits."""
    return time.time() - disk.waited


def _follow(engine: Engine, job: dict) -> str:
    """Poll until the remote side is done. Returns 'done', 'cancelled' or 'lost'."""
    job_id = job["id"]
    provider, ctx = engine.providers[job["provider"]], engine.context(job)
    allowed = ctx.request.timeout_s + provider.grace_s
    give_up = _clock() + provider.queue_s + allowed
    errors, waiting, running = 0, False, False
    while True:
        if _cancelled(job_id):
            _best_effort("cancel", provider.cancel, ctx)
            return "cancelled"
        try:
            state = provider.poll(ctx)
            errors = 0
        except Exception as exc:                      # offline laptop, API hiccup: keep trying
            errors += 1
            note(f"poll failed ({errors}): {exc}")
            disk.wait_for_room(ctx.dir)
            state = ""
        if state == "running" and not running:
            running, give_up = True, _clock() + allowed          # time spent in a queue does not count
        if state == "running" and store.get(job_id)["state"] != RUNNING:
            store.update(job_id, state=RUNNING, started_at=time.time(), message="")
        if state == "starting" and not waiting:
            waiting = True
            store.update(job_id, message=f"Waiting for a machine on {provider.label}")
        if state == "done":
            return "done"
        if _clock() > give_up:
            _best_effort("cancel", provider.cancel, ctx)
            return "lost"
        time.sleep(min(provider.poll_interval * (1 + errors), 60))


def _complete(ctx) -> bool:
    """Whether everything the runner says it packed has arrived."""
    path, archive = ctx.dir / "result.json", ctx.dir / "outputs.tar.gz"
    if not path.exists():
        return disk.has_room(ctx.dir)                 # no result at all is an answer, unless it had no room
    result = json.loads(path.read_text())
    size = archive.stat().st_size if archive.exists() else 0
    return size == result.get("output_bytes", size) and bool(size or not result.get("output_files"))


def _fetch(provider, ctx) -> bool:
    """Download the results. False if they are still only on the remote side."""
    attempt = 0
    while attempt < 5:
        disk.wait_for_room(ctx.dir)
        try:
            provider.fetch(ctx)
            if _complete(ctx):
                return True
            note("fetch was incomplete")
        except Exception as exc:
            note(f"fetch failed: {exc}")
        if disk.has_room(ctx.dir):                    # otherwise it was the disk: wait, then try again
            attempt += 1
            time.sleep(5 * attempt)
    return False


def _finish(engine: Engine, job_id: str) -> None:
    job = store.get(job_id)
    provider, ctx = engine.providers[job["provider"]], engine.context(job)
    fetched = _fetch(provider, ctx)
    path = ctx.dir / "result.json"
    result = json.loads(path.read_text()) if path.exists() else {}
    message = ""
    if result:
        if result.get("timed_out"):
            message = f"Stopped at its time limit ({ctx.request.timeout_s}s)"
        elif result.get("stage") == "install":
            message = "Installing the requirements failed; see the log"
        elif result.get("error"):
            message = result["error"]
        elif result["exit_code"]:
            message = f"Exit code {result['exit_code']}"
        try:
            if fetched:
                disk.wait_for_room(ctx.dir)
                result["output_files"] = unpack_outputs(ctx.dir)
            else:
                message = f"{message} Could not download the outputs from {provider.label}; they were left there".strip()
        except Exception as exc:
            message = f"{message} Could not unpack the outputs: {exc}. They are in {ctx.dir}/outputs.tar.gz".strip()
            note(traceback.format_exc())
        state = SUCCEEDED if result["exit_code"] == 0 else FAILED
    else:
        state = LOST
        message = ctx.remote.get("remote_state") or f"{provider.label} ended the run without returning a result"
        if not fetched:
            message = f"Could not download the results from {provider.label}; they were left there"
    now = time.time()
    # The remote clock may differ from ours, so use the remote duration, not its timestamps.
    ran = result["ended_at"] - result["started_at"] if result else 0
    started = job["started_at"] or now - ran
    store.update(job_id, state=state, result=result, message=message, started_at=started,
                 ended_at=max(now if not result else started + ran, started))
    if fetched:
        _best_effort("cleanup", provider.cleanup, ctx)
    (ctx.dir / "bundle.tar.gz").unlink(missing_ok=True)
    _best_effort("quota refresh", engine.statuses, 0, provider.name)


def run(job_id: str) -> None:
    with store.lock(f"jobs/{job_id}/worker", blocking=False) as mine:
        if not mine:
            return
        job = store.get(job_id)
        if not job or job["state"] not in ACTIVE:
            return
        engine = Engine()
        try:
            if job["remote"].get("phase") == "submitting":
                # The last worker died half way, so whether the job started is unknown.
                _best_effort("cancel", engine.providers[job["provider"]].cancel, engine.context(job))
                store.update(job_id, state=LOST, ended_at=time.time(),
                             message="UCI was interrupted while submitting. Run the job again.")
                return
            if not job["remote"] and not _start(engine, job):
                return
            outcome = _follow(engine, store.get(job_id))
            if outcome == "done":
                _finish(engine, job_id)
            else:
                last = store.get(job_id)
                late = "No result within the allowed time" if last["state"] == RUNNING else \
                    f"{engine.providers[last['provider']].label} never started the job. Try again later or elsewhere."
                store.update(job_id, state=CANCELLED if outcome == "cancelled" else LOST, ended_at=time.time(),
                             message="Cancelled" if outcome == "cancelled" else late)
        except UCIError as exc:
            store.update(job_id, state=FAILED, ended_at=time.time(), message=str(exc))
        except Exception as exc:
            note(traceback.format_exc())
            store.update(job_id, state=FAILED, ended_at=time.time(), message=f"UCI error: {type(exc).__name__}: {exc}")


if __name__ == "__main__":
    disk.patient = True
    run(sys.argv[1])
