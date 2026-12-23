"""Whole jobs through real worker processes, on this machine only."""
import errno
import os
import sqlite3
import stat
import time

import pytest
from conftest import linux_tools

from uci import config, disk, store, worker
from uci.engine import Engine
from uci.models import JobRequest, UCIError

FAKE_SSH = '''#!/bin/sh
# Stands in for ssh: drop the options and host, run the script in a private HOME.
while [ "$1" = "-o" ]; do shift 2; done
shift
HOME="{home}" PATH="{tools}:$PATH" exec sh -c "$1"
'''


@pytest.fixture
def engine(home):
    remote = home / "remote-home"
    remote.mkdir()
    ssh = home / "fake-ssh"
    ssh.write_text(FAKE_SSH.format(home=remote, tools=linux_tools(home / "tools")))
    ssh.chmod(ssh.stat().st_mode | stat.S_IEXEC)
    config.config_path().write_text(f'''
[routing]
disabled = ["kaggle", "colab", "modal", "lightning"]
[[ssh]]
name = "broken"
host = "nowhere"
ssh_command = ["false"]
[[ssh]]
name = "box"
host = "box"
gpu = "A100"
poll_seconds = 0.3
ssh_command = ["{ssh}"]
''')
    # Keep real services out of it: cached "not ready" answers for all of them.
    eng = Engine()
    for name in ("kaggle", "colab", "modal", "lightning"):
        del eng.providers[name]
    return eng


def submit(engine, command, provider="local", **kwargs):
    return engine.submit(JobRequest(command=command, provider=provider, **{"timeout_s": 30, **kwargs}), files={"a.txt": "hi"})


@pytest.mark.parametrize("provider", ["local", "ssh:box"])
def test_success(engine, provider, home):
    job = submit(engine, "cat a.txt; echo out > $UCI_OUTPUT_DIR/o.txt; echo g > keep.csv", provider, outputs=["*.csv"])
    done = engine.wait(job["id"], 20)
    assert done["state"] == "succeeded", (done, engine.log(job["id"]))
    assert "hi" in engine.log(job["id"]) and "finished with exit code 0" in engine.log(job["id"])
    assert [f["name"] for f in engine.outputs(job["id"])] == ["keep.csv", "o.txt"]
    assert not list((home / "remote-home/.uci-jobs").glob("*")) if provider != "local" else True
    assert not (config.job_dir(job["id"]) / "run").exists()


@pytest.mark.parametrize("provider", ["local", "ssh:box"])
def test_failure_and_time_limit(engine, provider):
    bad = submit(engine, "exit 3", provider)
    slow = submit(engine, "sleep 30", provider, timeout_s=2)
    assert engine.wait(bad["id"], 20)["message"] == "Exit code 3"
    slow = engine.wait(slow["id"], 20)
    assert slow["state"] == "failed" and "time limit" in slow["message"]


@pytest.mark.parametrize("provider", ["local", "ssh:box"])
def test_cancel_stops_the_process(engine, provider, tmp_path):
    beat = tmp_path / "beat"
    job = submit(engine, f"while true; do date +%N > {beat}; sleep 0.1; done", provider)
    while not beat.exists():
        time.sleep(0.1)
    engine.cancel(job["id"])
    assert engine.wait(job["id"], 20)["state"] == "cancelled"
    time.sleep(0.4)
    last = beat.read_text()
    time.sleep(0.5)
    assert beat.read_text() == last


def test_fails_over_when_a_provider_declines(engine):
    # The broken host passes the readiness check from the cache, then refuses the job.
    statuses = engine.statuses(0)
    import json
    path = config.data_dir() / "status.json"
    cache = json.loads(path.read_text())
    cache["ssh:broken"] = {**cache["ssh:box"], "at": time.time() + 60,
                           "credentials": engine.providers["ssh:broken"].credential_stamp()}
    path.write_text(json.dumps(cache))
    assert not statuses["ssh:broken"].ready
    job = submit(engine, "echo made it", provider="")
    assert job["provider"] == "ssh:broken"
    done = engine.wait(job["id"], 20)
    assert (done["state"], done["provider"]) == ("succeeded", "ssh:box"), done
    assert done["attempts"][0]["provider"] == "ssh:broken"


def test_resumes_after_the_worker_dies(engine):
    job = submit(engine, "sleep 3; echo survived", "ssh:box")
    while store.get(job["id"])["state"] != "running":
        time.sleep(0.1)
    os.system(f"pkill -9 -f 'uci.worker {job['id']}'")
    time.sleep(0.3)
    store_created = store.get(job["id"])["created_at"]
    assert engine.recover() == 0                      # too young to be judged
    with store._db() as con:
        con.execute("UPDATE jobs SET created_at=? WHERE id=?", (store_created - 60, job["id"]))
    assert engine.recover() == 1
    done = engine.wait(job["id"], 20)
    assert done["state"] == "succeeded" and "survived" in engine.log(job["id"])


@pytest.mark.parametrize("queued, ran, state, message", [
    (1.0, 0.3, "done", ""),                                   # a long queue does not eat into the run
    (0.1, 9.0, "lost", "No result within the allowed time"),  # once started, only the run counts
    (9.0, 0.0, "lost", "never started the job")])
def test_queue_time_does_not_count(engine, monkeypatch, queued, ran, state, message):
    class Queue(type(engine.providers["local"])):
        poll_interval, grace_s, queue_s = 0.05, -29.4, 1.2    # 0.6 s allowed to run with the 30 s limit below
        begun = None

        def poll(self, ctx):
            self.begun = self.begun or time.time()
            passed = time.time() - self.begun
            return "starting" if passed < queued else "running" if passed < queued + ran else "done"

        def cancel(self, ctx):
            pass

    engine.providers["local"] = Queue(engine.cfg)
    store.create("q1", "q", "local", vars(JobRequest(command="x", timeout_s=30)), vars(engine.providers["local"].offer(
        JobRequest(command="x", timeout_s=30))))
    store.update("q1", state="starting", remote={"pid": 1})
    config.job_dir("q1").mkdir(parents=True, exist_ok=True)
    seen = []
    follow = worker._follow
    monkeypatch.setattr(worker, "Engine", lambda: engine)
    monkeypatch.setattr(worker, "_follow", lambda *a: seen.append(follow(*a)) or seen[-1])
    monkeypatch.setattr(worker, "_finish", lambda *a: None)
    worker.run("q1")
    assert seen == [state] and message in (store.get("q1")["message"] or "")


def full_disk(monkeypatch, refusals):
    """A disk that is full for the first `refusals` times UCI checks. Returns the pauses taken."""
    pauses, left = [], [refusals]

    def has_room(folder, size=0):
        left[0] -= 1
        return left[0] < 0
    monkeypatch.setattr(disk, "has_room", has_room)
    monkeypatch.setattr(disk, "waited", 0.0)
    monkeypatch.setattr(disk.time, "sleep", pauses.append)
    return pauses


def sqlite_error(code):
    exc = sqlite3.OperationalError("disk I/O error")
    exc.sqlite_errorcode = code
    return exc


@pytest.mark.parametrize("error", [sqlite_error(sqlite3.SQLITE_IOERR | 18 << 8), sqlite_error(sqlite3.SQLITE_FULL),
                                   OSError(errno.EDQUOT, "Disk quota exceeded")])
def test_worker_waits_for_a_full_disk(monkeypatch, error):
    calls = []

    @disk.patiently(config.data_dir)
    def save():
        calls.append(1)
        if len(calls) < 4:
            raise error
        return "saved"

    pauses = full_disk(monkeypatch, 3)
    with pytest.raises(type(error)):                  # a command reports it at once
        save()
    calls.clear()
    monkeypatch.setattr(disk, "patient", True)
    assert save() == "saved" and pauses == [disk.PAUSE] * 3 and disk.waited == 3 * disk.PAUSE


def test_worker_does_not_wait_for_other_errors(monkeypatch):
    monkeypatch.setattr(disk, "patient", True)
    pauses = full_disk(monkeypatch, 0)
    calls = []

    @disk.patiently(config.data_dir)
    def fail(exc):
        calls.append(1)
        raise exc

    with pytest.raises(sqlite3.OperationalError):
        fail(sqlite_error(sqlite3.SQLITE_ERROR))      # such as a mistake in the SQL
    assert len(calls) == 1 and not pauses
    with pytest.raises(sqlite3.OperationalError):
        fail(sqlite_error(sqlite3.SQLITE_IOERR))      # there is room, so the disk itself is broken
    assert len(calls) == 7


@pytest.mark.parametrize("sizes, left_there", [([None, 3, 7], False), ([3], True)])
def test_remote_copy_stays_until_the_outputs_arrived(engine, monkeypatch, sizes, left_there):
    """The service's own tool may fail without saying so, for example when the disk fills up."""
    cleaned, fetched = [], []

    class Flaky(type(engine.providers["local"])):
        def fetch(self, ctx):
            size = sizes[min(len(fetched), len(sizes) - 1)]
            fetched.append(size)
            (ctx.dir / "result.json").write_text(
                '{"exit_code": 0, "started_at": 1, "ended_at": 2, "output_files": 1, "output_bytes": 7}')
            if size:
                (ctx.dir / "outputs.tar.gz").write_bytes(b"x" * size)

        def cleanup(self, ctx):
            cleaned.append(ctx.id)

    engine.providers["local"] = Flaky(engine.cfg)
    request = JobRequest(command="x", timeout_s=30)
    store.create("f1", "f", "local", vars(request), vars(engine.providers["local"].offer(request)))
    config.job_dir("f1").mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(worker, "unpack_outputs", lambda folder: 1)
    monkeypatch.setattr(worker.time, "sleep", lambda s: None)
    worker._finish(engine, "f1")
    job = store.get("f1")
    assert job["state"] == "succeeded" and bool(cleaned) != left_there
    assert ("left there" in job["message"]) == left_there and len(fetched) == (5 if left_there else 3)


def test_nothing_is_left_behind_when_no_provider_fits(engine, home):
    with pytest.raises(UCIError, match="No provider can run"):
        submit(engine, "x", provider="", gpu="H100")
    assert store.recent() == [] and not list((home / "jobs").glob("*"))


def test_lookup(engine):
    with pytest.raises(UCIError):
        engine.job("last")
    job = submit(engine, "true")
    assert engine.job(job["id"][:5])["id"] == engine.job("last")["id"] == job["id"]
    engine.wait(job["id"], 20)
    engine.delete(job["id"])
    assert store.recent() == []
