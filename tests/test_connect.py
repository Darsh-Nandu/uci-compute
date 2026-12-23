"""The CLI and a dashboard that is already running must agree at once."""
import json
import subprocess
import sys

import pytest
from conftest import linux_tools
from fastapi.testclient import TestClient

from uci import accounts, config
from uci.models import UCIError

KAGGLE = '''import json, os, pathlib, sys
home = pathlib.Path(os.environ["HOME"]) / ".kaggle"
args = sys.argv[1:]
if args[:2] == ["auth", "login"]:
    home.mkdir(exist_ok=True); (home / "access_token").write_text("t")
elif args[0] == "quota":
    if not (home / "access_token").exists(): sys.exit("You must log in to Kaggle")
    print(json.dumps([{"resource": "GPU", "used": "1.00h", "total": "30.00h", "refreshAt": "2027-01-01T00:00:00"}]))
'''


@pytest.fixture
def machine(tmp_path, monkeypatch):
    """A computer with a stand-in kaggle tool and nobody signed in to anything."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "kaggle.py").write_text(KAGGLE)
    (bin_dir / "kaggle").write_text(f'#!/bin/sh\nexec "{sys.executable}" "{bin_dir}/kaggle.py" "$@"\n')
    (bin_dir / "kaggle").chmod(0o755)
    (bin_dir / "ssh").write_text('#!/bin/sh\nwhile [ "$1" = "-o" ]; do shift 2; done; shift; exec sh -c "$1"\n')
    (bin_dir / "ssh").chmod(0o755)
    linux_tools(bin_dir)
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("PATH", f"{bin_dir}:/usr/bin:/bin")
    for name in ("MODAL_TOKEN_ID", "KAGGLE_API_TOKEN", "LIGHTNING_API_KEY"):
        monkeypatch.delenv(name, raising=False)
    # UCI normally prefers the tools in its own environment; these tests need the stand-ins.
    (tmp_path / "cli.py").write_text(
        "import shutil, uci.providers.base as b, uci.providers.kaggle as k, uci.connect as c\n"
        "b.find_tool = k.find_tool = c.find_tool = shutil.which\nfrom uci.cli import main; main()\n")
    return tmp_path


def uci(machine, *args):
    return subprocess.run([sys.executable, str(machine / "cli.py"), *args], capture_output=True, text=True,
                          stdin=subprocess.DEVNULL, timeout=40)


@pytest.fixture
def dashboard(machine, monkeypatch):
    import shutil
    monkeypatch.setattr("uci.providers.kaggle.find_tool", shutil.which)
    from uci.server import create_app
    client = TestClient(create_app(8799), base_url="http://127.0.0.1:8799")
    client.headers["Authorization"] = f"Bearer {config.api_token()}"

    def services():
        return {p["name"]: p for p in client.get("/api/providers").json()}
    client.services, client.revision = services, lambda: client.get("/api/revision").json()["revision"]
    return client


def test_running_dashboard_sees_kaggle_connected_in_the_cli(machine, dashboard):
    before = dashboard.services()["kaggle"]
    assert not before["ready"] and "uci connect kaggle" in before["setup"]
    first = dashboard.revision()
    assert dashboard.revision() == first                       # stable while nothing happens
    done = uci(machine, "connect", "kaggle")
    assert done.returncode == 0 and "kaggle is connected" in done.stdout, done
    assert dashboard.revision() != first
    after = dashboard.services()["kaggle"]
    assert after["ready"] and after["quotas"][0]["remaining"] == 29


def test_running_dashboard_sees_sign_ins_made_without_uci(machine, dashboard):
    assert not dashboard.services()["kaggle"]["ready"]
    first = dashboard.revision()
    (machine / ".kaggle").mkdir()
    (machine / ".kaggle/access_token").write_text("t")         # as `kaggle auth login` would
    assert dashboard.revision() != first and dashboard.services()["kaggle"]["ready"]
    (machine / ".kaggle/access_token").unlink()
    assert not dashboard.services()["kaggle"]["ready"]


def test_running_dashboard_sees_machines_accounts_and_settings(machine, dashboard):
    dashboard.services()
    first = dashboard.revision()
    done = uci(machine, "connect", "ssh", "--name", "lab", "--host", "me@lab", "--gpu", "A100", "--vram", "80")
    assert done.returncode == 0, done
    lab = dashboard.services()["ssh:lab"]
    assert lab["ready"] and dashboard.revision() != first
    accounts.add("colab:work")
    assert dashboard.services()["colab:work"]["standby"]
    dashboard.post("/api/accounts/colab:work/use")             # and the other way round
    listed = json.loads(uci(machine, "accounts", "list", "--json").stdout)
    assert {p["name"]: p["standby"] for p in listed}["colab"] is True
    assert "already a server named" in uci(machine, "connect", "ssh", "--name", "lab", "--host", "x").stderr


def test_jobs_cross_over(machine, dashboard):
    done = uci(machine, "run", "--on", "local", "-c", "echo from cli")
    assert done.returncode == 0, done
    job = dashboard.get("/api/jobs").json()[0]
    assert job["state"] == "succeeded" and "from cli" in dashboard.get(f"/api/jobs/{job['id']}/log").json()["log"]
    sent = dashboard.post("/api/jobs", json={"command": "echo from page", "provider": "local"}).json()
    dashboard.get(f"/api/jobs/{sent['id']}", params={"wait": 20})
    assert "from page" in uci(machine, "logs", "last").stdout


def test_connect_explains_problems(machine):
    assert "Unknown service" in uci(machine, "connect", "nope").stderr
    assert "not installed" in uci(machine, "connect", "colab").stderr
    assert '[lightning]' in uci(machine, "connect", "lightning").stderr      # not eaten as terminal markup
    assert "name and address" in uci(machine, "connect", "ssh").stderr


def test_config_edits_keep_comments_and_reject_mistakes():
    config.set_value("lightning", "free_usd", 15.0)
    text = config.text()
    assert config.load()["lightning"]["free_usd"] == 15 and "# set to the free credit balance" in text
    assert config.load()["modal"]["free_usd"] == 30
    config.write("[modal]\nreserve_usd = 2\n")
    config.set_value("modal", "free_usd", 5)
    config.set_value("lightning", "free_usd", 7)
    assert (config.load()["modal"]["free_usd"], config.load()["modal"]["reserve_usd"], config.load()["lightning"]["free_usd"]) == (5, 2, 7)
    config.config_path().write_text("[modal\n")
    with pytest.raises(UCIError, match="has a mistake"):
        config.load()
