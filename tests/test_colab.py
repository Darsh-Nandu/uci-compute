"""The Colab adapter against a stand-in for Google's `colab` command."""
import os
import subprocess
import sys
import time

import pytest

from uci import config
from uci.engine import Engine
from uci.models import JobRequest

FAKE = '''import os, pathlib, shutil, subprocess, sys
root = pathlib.Path({root!r}); args = sys.argv[1:]
with open(root / "calls", "a") as fh: fh.write(" ".join(args) + "\\n")
vm = lambda p: root / "vm" / p.lstrip("/")
if args[0] == "sessions": print("No active sessions")
elif args[0] == "new":
    if (root / "full").exists(): sys.exit("Too many sessions / no backend available")
    vm("content").mkdir(parents=True)
elif args[0] == "upload": shutil.copy(args[3], vm(args[4]))
elif args[0] == "download":
    if not vm(args[3]).exists(): sys.exit("not found")
    shutil.copy(vm(args[3]), args[4])
elif args[0] == "exec":
    code = open(args[args.index("-f") + 1]).read().replace("/content/", str(vm("content")) + "/").replace("/tmp/uci", str(vm("tmp")))
    sys.exit(subprocess.run([sys.executable, "-c", code]).returncode)
elif args[0] == "stop": shutil.rmtree(root / "vm", ignore_errors=True)
'''


@pytest.fixture
def engine(home, monkeypatch, tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "fake.py").write_text(FAKE.format(root=str(tmp_path)))
    # Through sh: a #! line cannot hold a Python path that contains spaces.
    (bin_dir / "colab").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir}/fake.py" "$@"\n')
    (bin_dir / "colab").chmod(0o755)
    monkeypatch.setenv("PATH", str(bin_dir), prepend=":")
    config.config_path().write_text('[routing]\ndisabled = ["kaggle", "modal", "lightning"]\n')
    eng = Engine()
    for name in ("kaggle", "modal", "lightning"):
        del eng.providers[name]
    return eng


def test_job_on_colab(engine, tmp_path):
    job = engine.submit(JobRequest(command="cat a.txt; echo r > $UCI_OUTPUT_DIR/r", gpu="T4", provider="colab",
                                   timeout_s=30), files={"a.txt": "hello colab"})
    done = engine.wait(job["id"], 30)
    assert done["state"] == "succeeded", (done, engine.log(job["id"]))
    assert "hello colab" in engine.log(job["id"]) and [f["name"] for f in engine.outputs(job["id"])] == ["r"]
    end = time.time() + 10                                    # the machine is released just after the job is marked done
    while (tmp_path / "vm").exists() and time.time() < end:
        time.sleep(0.1)
    calls = (tmp_path / "calls").read_text()
    assert f"new -s uci-{job['id']} --gpu T4" in calls and f"stop -s uci-{job['id']}" in calls
    assert "ssh" not in calls and not (tmp_path / "vm").exists()


def test_no_machine_on_colab(engine, tmp_path):
    (tmp_path / "full").touch()
    job = engine.submit(JobRequest(command="true", gpu="T4", provider="colab", timeout_s=30), files={"a": "b"})
    done = engine.wait(job["id"], 20)
    assert done["state"] == "failed" and "Colab has no machine" in done["message"]


def test_a_starting_process_counts_as_running():
    from uci.providers import colab
    child = subprocess.Popen(["sleep", "5"])
    try:
        # Its command line does not show the session, as in the instant before exec finishes.
        assert colab._running(child.pid, "uci-session")
    finally:
        child.kill()
        child.wait()
    assert not colab._running(child.pid, "uci-session")


def test_cancel_leaves_nothing_running(engine, tmp_path):
    nap = f"sleep 63.{os.getpid()}"
    job = engine.submit(JobRequest(command=f"echo up; {nap}", provider="colab", timeout_s=90), files={"a": "b"})
    seen = lambda: subprocess.run(["pgrep", "-f", f"exec -s uci-{job['id']}"], capture_output=True).returncode == 0  # noqa: E731
    end = time.time() + 20
    while "up" not in engine.log(job["id"]).split() and time.time() < end:
        time.sleep(0.1)
    assert seen()
    engine.cancel(job["id"])
    while (seen() or engine.job(job["id"])["state"] != "cancelled") and time.time() < end:
        time.sleep(0.1)
    assert not seen() and engine.job(job["id"])["state"] == "cancelled"
    subprocess.run(["pkill", "-f", nap])                      # the stand-in's own machine has no real power switch
