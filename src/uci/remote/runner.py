"""Runs on the remote machine. Standard library only, Python 3.8+.

UCI prepends `SPEC` (and `BUNDLE_B64` where the provider takes a single file).
It unpacks the bundle, installs requirements, runs the command under one overall
time limit, and leaves result.json and outputs.tar.gz in the exchange folder.
"""
import base64  # noqa: F401  (used by the lines build.py appends)
import glob
import io
import json
import os
import signal
import subprocess
import sys
import tarfile
import threading
import time


def _say(text):
    print("[uci] " + text, flush=True)


def _stream(cmd, cwd, env, deadline):
    """Run cmd, relay its output, kill its process group at the deadline."""
    left = deadline - time.time()
    if left <= 0:
        return 124, True
    try:
        proc = subprocess.Popen(cmd, cwd=cwd, env=env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, start_new_session=True)
    except OSError as exc:
        _say("could not start %r: %s" % (cmd[0], exc))
        return 127, False
    state = {"timed_out": False}

    def kill():
        state["timed_out"] = True
        for sig, pause in ((signal.SIGTERM, 10), (signal.SIGKILL, 0)):
            try:
                os.killpg(proc.pid, sig)
            except (ProcessLookupError, PermissionError):
                return
            time.sleep(pause)

    timer = threading.Timer(left, kill)
    timer.daemon = True
    timer.start()
    fd = proc.stdout.fileno()
    while True:
        chunk = os.read(fd, 65536)
        if not chunk:
            break
        sys.stdout.write(chunk.decode("utf-8", "replace"))
        sys.stdout.flush()
    code = proc.wait()
    timer.cancel()
    return code, state["timed_out"]


def _gpus():
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=name,memory.total", "--format=csv,noheader"],
                             stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30)
        return [line.strip() for line in out.stdout.decode().splitlines() if line.strip()] if out.returncode == 0 else []
    except Exception:
        return []


def _collect(work, outdir, patterns, dest):
    count = 0
    seen = set()
    with tarfile.open(dest + ".tmp", "w:gz") as tar:
        for base, _, names in os.walk(outdir):
            for name in names:
                path = os.path.join(base, name)
                rel = os.path.relpath(path, outdir)
                seen.add(rel)
                tar.add(path, arcname=rel)
                count += 1
        for pattern in patterns:
            for path in glob.glob(os.path.join(work, pattern), recursive=True):
                found = [path] if os.path.isfile(path) else [
                    os.path.join(b, n) for b, _, ns in os.walk(path) for n in ns]
                for item in found:
                    rel = os.path.relpath(item, work)
                    if rel.startswith("..") or rel in seen:
                        continue
                    seen.add(rel)
                    tar.add(item, arcname=rel)
                    count += 1
    os.replace(dest + ".tmp", dest)
    return count


def uci_main(spec, exchange, scratch, bundle=None):
    """Return the result dict, which is also written to <exchange>/result.json."""
    started = time.time()
    deadline = started + spec["timeout_s"]
    work, outdir = os.path.join(scratch, "work"), os.path.join(scratch, "out")
    for path in (exchange, work, outdir):
        os.makedirs(path, exist_ok=True)
    result = {"exit_code": 1, "timed_out": False, "started_at": started, "gpus": _gpus()}
    _say("machine ready; accelerator: %s" % (", ".join(result["gpus"]) or spec.get("accelerator", "CPU")))
    try:
        if bundle is None:
            with open(os.path.join(exchange, "bundle.tar.gz"), "rb") as fh:
                bundle = fh.read()
        with tarfile.open(fileobj=io.BytesIO(bundle), mode="r:gz") as tar:
            if hasattr(tarfile, "data_filter"):
                tar.extractall(work, filter="data")
            else:
                tar.extractall(work)

        env = dict(os.environ)
        env.update(spec.get("env") or {})
        env.update({"UCI_OUTPUT_DIR": outdir, "UCI_JOB_ID": spec["id"], "PYTHONUNBUFFERED": "1"})
        code, timed_out = 0, False
        reqs = spec.get("requirements") or []
        if reqs:
            _say("installing: " + " ".join(reqs))
            code, timed_out = _stream([sys.executable, "-m", "pip", "install", "-q", "--disable-pip-version-check"]
                                      + reqs, work, env, deadline)
            if code:
                result["stage"] = "install"
        if not code:
            command = spec["command"]
            if isinstance(command, str):
                command = ["bash", "-c", command]
            elif command[0] in ("python", "python3"):
                command = [sys.executable, "-u"] + command[1:]
            _say("running: " + (spec["command"] if isinstance(spec["command"], str) else " ".join(spec["command"])))
            code, timed_out = _stream(command, work, env, deadline)
        result.update(exit_code=124 if timed_out else code, timed_out=timed_out)
    except Exception as exc:
        result.update(stage="setup", error="%s: %s" % (type(exc).__name__, exc))
        _say("setup failed: " + result["error"])
    try:
        archive = os.path.join(exchange, "outputs.tar.gz")
        result["output_files"] = _collect(work, outdir, spec.get("outputs") or [], archive)
        result["output_bytes"] = os.path.getsize(archive)      # lets UCI check that it arrived whole
    except Exception as exc:
        result["output_error"] = "%s: %s" % (type(exc).__name__, exc)
        _say("could not collect outputs: " + result["output_error"])
    result["ended_at"] = time.time()
    tmp = os.path.join(exchange, "result.json.tmp")
    with open(tmp, "w") as fh:
        json.dump(result, fh)
    os.replace(tmp, os.path.join(exchange, "result.json"))
    _say("finished with exit code %s in %.0fs" % (result["exit_code"], result["ended_at"] - started))
    return result
