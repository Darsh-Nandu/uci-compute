import json
import os
import subprocess
import sys
import tarfile
import time

import pytest

from uci import bundle
from uci.engine import unpack_outputs
from uci.models import UCIError
from uci.remote import build
from uci.requests import make


def members(path):
    with tarfile.open(path) as tar:
        return sorted(tar.getnames())


def test_folder_leaves_out_secrets_junk_and_ignored(tmp_path):
    root = tmp_path / "proj"
    for rel in ("train.py", "pkg/a.py", ".env", ".env.local", "keys/id_rsa", "credentials.json", ".git/config",
                "node_modules/x.js", "data/big.bin", "notes.tmp"):
        (root / rel).parent.mkdir(parents=True, exist_ok=True)
        (root / rel).write_text("x")
    (root / ".uciignore").write_text("# comment\ndata/\n*.tmp\n")
    (tmp_path / "outside.txt").write_text("private")
    (root / "link.txt").symlink_to(tmp_path / "outside.txt")
    result = bundle.build(tmp_path / "b.tgz", directory=root)
    assert members(tmp_path / "b.tgz") == [".uciignore", "pkg/a.py", "train.py"]
    assert sorted(result.withheld) == [".env", ".env.local", "credentials.json", "keys/id_rsa"]


def test_bundle_limits(tmp_path):
    with pytest.raises(UCIError, match="Invalid file name"):
        bundle.build(tmp_path / "b.tgz", files={"../evil.py": "x"})
    root = tmp_path / "p"
    root.mkdir()
    (root / "big").write_bytes(b"0" * 2_000_000)
    with pytest.raises(UCIError, match="exceed 1 MB"):
        bundle.build(tmp_path / "b.tgz", directory=root, max_mb=1)
    with pytest.raises(UCIError, match="Refusing"):
        from pathlib import Path
        bundle.build(tmp_path / "b.tgz", directory=Path.home())


def execute(tmp_path, command, files=None, inline=False, **spec):
    archive = tmp_path / "bundle.tar.gz"
    bundle.build(archive, files=files or {})
    exchange = tmp_path / "x"
    exchange.mkdir()
    if not inline:
        archive.rename(exchange / "bundle.tar.gz")
    spec = {"id": "abc", "command": command, "timeout_s": 20, "outputs": [], "env": {}, "requirements": [], **spec}
    script = tmp_path / "remote.py"
    script.write_text(build.script(spec, repr(str(exchange)), repr(str(tmp_path / "s")), archive if inline else None))
    out = subprocess.run([sys.executable, str(script)], capture_output=True, text=True)
    return out.stdout, json.loads((exchange / "result.json").read_text()), exchange


@pytest.mark.parametrize("inline", [True, False])
def test_runner_runs_and_collects(tmp_path, inline):
    code = ("import os,sys\nprint('arg', sys.argv[1], os.environ['K'])\nos.makedirs('ck/deep')\n"
            "open('ck/deep/m.bin','w').write('1')\nopen(os.environ['UCI_OUTPUT_DIR']+'/r.txt','w').write('2')")
    log, result, exchange = execute(tmp_path, ["python", "main.py", "it's"], {"main.py": code}, inline,
                                    outputs=["ck"], env={"K": "v"})
    assert "arg it's v" in log and result["exit_code"] == 0
    assert members(exchange / "outputs.tar.gz") == ["ck/deep/m.bin", "r.txt"]
    assert result["output_bytes"] == (exchange / "outputs.tar.gz").stat().st_size
    assert unpack_outputs(exchange) == 2


def test_runner_reports_failure_and_keeps_partial_outputs(tmp_path):
    log, result, exchange = execute(tmp_path, "echo saved > $UCI_OUTPUT_DIR/a; echo oops >&2; exit 7")
    assert result["exit_code"] == 7 and "oops" in log and result["output_files"] == 1


def test_runner_stops_everything_at_the_time_limit(tmp_path):
    start = time.time()
    nap = f"sleep 61.{os.getpid()}"
    _, result, _ = execute(tmp_path, f"{nap} & {nap}", timeout_s=1)
    assert result["timed_out"] and result["exit_code"] == 124 and time.time() - start < 10
    assert subprocess.run(["pgrep", "-f", nap], capture_output=True).returncode == 1


def test_hostile_output_archive_cannot_escape(tmp_path):
    (tmp_path / "evil").write_text("x")
    with tarfile.open(tmp_path / "outputs.tar.gz", "w:gz") as tar:
        tar.add(tmp_path / "evil", arcname="../../escaped")
    with pytest.raises(tarfile.FilterError):
        unpack_outputs(tmp_path)
    assert not (tmp_path.parent / "escaped").exists()


def test_make(tmp_path):
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub/t.py").write_text("")
    (tmp_path / "n.ipynb").write_text("{}")
    request, options = make(script="sub/t.py", args=["-x"], directory=str(tmp_path), timeout="5m")
    assert request.command == ["python", "sub/t.py", "-x"] and request.timeout_s == 300
    assert "nbconvert" in make(script=str(tmp_path / "n.ipynb"))[0].requirements
    assert make(code="print(1)")[1]["files"] == {"main.py": "print(1)"}
    for bad in ({}, {"code": "x", "command": "y"}, {"script": "missing.py"}):
        with pytest.raises(UCIError):
            make(**bad)
