"""Your own servers, health checks and the other management commands."""
import json
import subprocess
import sys

import pytest
from conftest import linux_tools

from uci import accounts, config, health, servers
from uci import connect as connecting
from uci.engine import Engine
from uci.models import JobRequest, UCIError, detect_gpu

SMI = '#!/bin/sh\ncase "$1" in -L) echo "GPU 0: Fake";; *) printf "NVIDIA GeForce RTX 4090, 24564\\nNVIDIA GeForce RTX 4090, 24564\\n";; esac\n'
SSH = '''#!/bin/sh
# Stands in for ssh: record the options, then run the script in a private HOME.
echo "$@" | head -n 1 >> "{log}"
[ -f "{down}" ] && {{ cat "{down}" >&2; exit 255; }}
while [ "${{1#-}}" != "$1" ]; do shift 2; done
shift
HOME="{home}" PATH="{home}/bin:$PATH" exec sh -c "$1"
'''


@pytest.fixture
def box(home, monkeypatch, tmp_path):
    """`ssh` reaches a pretend machine with two RTX 4090s."""
    remote, tools = tmp_path / "remote", tmp_path / "tools"
    linux_tools(remote / "bin")
    tools.mkdir()
    for path, text in ((remote / "bin/nvidia-smi", SMI),
                       (tools / "ssh", SSH.format(log=tmp_path / "calls", down=tmp_path / "down", home=remote))):
        path.write_text(text)
        path.chmod(0o755)
    monkeypatch.setenv("PATH", f"{tools}:/usr/bin:/bin")
    monkeypatch.setenv("HOME", str(tmp_path))
    return tmp_path


def cli(*args):
    return subprocess.run([sys.executable, "-m", "uci", *args], capture_output=True, text=True, stdin=subprocess.DEVNULL,
                          timeout=50)


def test_addresses():
    read = servers.parse_address
    assert read("me@host:2222") == {"host": "me@host", "port": 2222}
    assert read("ssh://me@host:2222") == {"host": "me@host", "port": 2222}
    assert read("ssh -i 'my key.pem' -p2222 ubuntu@1.2.3.4") == {"key": "my key.pem", "port": 2222, "host": "ubuntu@1.2.3.4"}
    assert read("ssh -J gate@way -l me host") == {"jump": "gate@way", "host": "me@host"}
    for bad in ("ssh -o ProxyCommand=evil host", "ssh host rm -rf /", "ssh -p", "ssh -p x host"):
        with pytest.raises(UCIError):
            read(bad)


def test_bad_settings_are_refused(tmp_path):
    for name, address, settings in (("a b", "h", {}), ("x", "-oProxyCommand=evil", {}), ("x", "a b", {}), ("x", "", {}),
                                    ("x", "h", {"port": 70000}), ("x", "h", {"key": str(tmp_path / "none")}),
                                    ("x", "h", {"workdir": '/a"; rm -rf /; "'}), ("x", "h", {"workdir": "/a/../b"}),
                                    ("x", "h", {"workdir": "$(id)"}), ("x", "h", {"jump": "-oX=1"})):
        with pytest.raises(UCIError):
            servers.add(name, address, **settings)
    assert servers.entries() == [] and not config.config_path().exists()


def test_editing_keeps_the_rest_of_the_file():
    config.write('# mine\n[[ssh]]\nname = "one"  # first\nhost = "a"\nweight = 2.5\n\n# about modal\n[modal]\nfree_usd = 9\n\n'
                 '[[ssh]]\nhost = "b"\n# tail\n')
    servers.add("three", "me@c:2200", gpu="rtx 4090")
    servers.edit("one", port=99)
    servers.edit("b", python="/opt/py")                       # found by address, as it has no name
    assert servers.entries() == [{"name": "one", "host": "a", "port": 99, "weight": 2.5},
                                 {"name": "b", "host": "b", "python": "/opt/py"},
                                 {"name": "three", "host": "me@c", "port": 2200, "gpu": "RTX4090"}]
    servers.edit("one", port=0)
    servers.remove("b")
    text = config.text()
    assert "port" not in servers.find("one") and all(note in text for note in ("# mine", "# about modal", "# tail"))
    assert config.load()["modal"]["free_usd"] == 9
    servers.remove("one"), servers.remove("ssh:three")
    assert servers.entries() == []
    with pytest.raises(UCIError, match="no server named"):
        servers.find("one")
    config.config_path().write_text('ssh = [{name = "inline", host = "x"}]\n')
    with pytest.raises(UCIError, match="by hand"):
        servers.edit("inline", port=5)


def test_add_finds_the_gpu_and_runs_a_job(box):
    key = box / "id"
    key.write_text("k")
    added = cli("servers", "add", "lab", "me@lab:2222", "-i", str(key), "--jump", "me@gate", "--workdir", "~/work dir")
    assert added.returncode == 0 and "2x RTX4090 24 GB" in added.stdout, added
    assert servers.find("lab").items() >= {"gpu": "RTX4090", "vram_gb": 24, "gpu_count": 2}.items()
    call = (box / "calls").read_text().splitlines()[0]
    assert f"-p 2222 -J me@gate -i {key} -o IdentitiesOnly=yes me@lab" in call
    engine = Engine()
    offer = engine.plan(JobRequest(command="x", gpu="rtx4090", provider="ssh:lab")).candidates[0].offer
    assert (offer.accelerator, offer.count, offer.vram_gb) == ("RTX4090", 2, 24)
    result = health.trial(engine, "ssh:lab", "any", 40)
    assert result.state == health.OK, result
    assert (box / "remote/work dir/.uci-jobs").is_dir() and not list((box / "remote/work dir/.uci-jobs").iterdir())


def test_unreachable_servers_say_what_to_do(box):
    for message, advice in (("Host key verification failed.", "confirm this is the right server"),
                            ("me@lab: Permission denied (publickey).", "set up your key"),
                            ("@ WARNING: REMOTE HOST IDENTIFICATION HAS CHANGED! @\nHost key verification failed.", "ssh-keygen -R lab"),
                            ("connect to host lab port 22: Connection refused", "Check that it is on")):
        (box / "down").write_text(message)
        servers.add("lab", "me@lab")
        assert advice in servers.check("lab").setup
        servers.remove("lab")
    failed = cli("servers", "add", "lab", "me@lab")
    assert failed.returncode == 2 and "Connection refused" in failed.stderr and servers.find("lab")
    (box / "down").unlink()
    assert cli("servers", "test", "lab").returncode == 0 and servers.find("lab")["gpu"] == "RTX4090"


def test_health(box):
    servers.add("lab", "me@lab", gpu="A100", gpu_count=1)
    engine = Engine()
    good = health.connections(engine, ["ssh:lab"])[0]
    assert good.state == health.WARN and "2x RTX4090" in good.detail and "--detect" in good.detail
    assert cli("servers", "edit", "lab", "--detect").returncode == 0
    report = cli("health", "ssh:lab", "local", "--run", "--json")
    assert [(c["name"], c["state"]) for c in json.loads(report.stdout)] == [
        ("ssh:lab", "ok"), ("local", "ok"), ("ssh:lab test job", "ok"), ("local test job", "ok")], report
    assert report.returncode == 0
    (box / "down").write_text("Connection refused")
    assert cli("health", "ssh:lab").returncode == 1
    assert "no connection named" in cli("health", "nope").stderr
    config.config_path().write_text("[modal\n")
    broken = cli("health", "--json")
    assert broken.returncode == 1 and json.loads(broken.stdout)[0]["state"] == "failed"


def test_switching_off_and_disconnecting(box):
    servers.add("lab", "me@lab", gpu="A100")
    accounts.add("kaggle:work")
    connecting.set_enabled("ssh:lab", False)
    connecting.set_enabled("kaggle", False)
    assert config.load()["routing"]["disabled"] == ["ssh:lab", "kaggle"]
    with pytest.raises(UCIError, match="All of kaggle"):
        connecting.set_enabled("kaggle:work", True)
    connecting.set_enabled("kaggle", True)
    connecting.set_enabled("kaggle", True)
    assert config.load()["routing"]["disabled"] == ["ssh:lab"] and "# e.g." in config.text()
    connecting.disconnect("ssh:lab")
    connecting.disconnect("kaggle:work")
    assert not {"ssh:lab", "kaggle:work"} & set(Engine().providers)
    with pytest.raises(UCIError, match="uci disable modal"):
        connecting.disconnect("modal")


def test_kaggle_accounts_are_kept_apart(monkeypatch):
    monkeypatch.setenv("KAGGLE_API_TOKEN", "mine")
    accounts.add("kaggle:work")
    engine = Engine()
    env = engine.providers["kaggle:work"].tool_env
    assert env["KAGGLE_API_TOKEN"] is None and env["HOME"].endswith("accounts/kaggle/work")
    assert engine.providers["kaggle"].tool_env == {}
    assert engine.providers["kaggle:work"].credential_files()[0].is_relative_to(config.config_dir())
    assert engine.standby() == ["kaggle:work"]


def test_settings():
    config.change_setting("modal.free_usd", "12.5")
    config.change_setting("modal.base_packages", "torch, jax")
    config.change_setting("lightning.teamspace", "me/team #1")
    config.change_setting("lightning.teamspace", "me/other")
    assert config.load()["modal"]["base_packages"] == ["torch", "jax"] and config.get_setting("modal.free_usd") == 12.5
    assert config.get_setting("lightning.teamspace") == "me/other"
    for name, value in (("modal.nope", "1"), ("ssh", "1"), ("modal.free_usd", "lots"), ("modal.free_usd", "-1"), ("modal.free_usd", "nan")):
        with pytest.raises(UCIError):
            config.change_setting(name, value)


def test_job_commands():
    assert cli("run", "--on", "local", "-c", "true").returncode == 0
    assert cli("run", "--on", "local", "--detach", "-c", "exit 3").returncode == 0
    waited = cli("wait", "last")
    assert waited.returncode == 1 and "Exit code 3" in waited.stderr
    assert len(json.loads(cli("ps", "--on", "local", "--json").stdout)) == 2
    assert json.loads(cli("ps", "--active", "--json").stdout) == []
    assert "Nothing to delete" in cli("clean", "--older-than", "1h", "--yes").stdout
    assert "Deleted 2" in cli("clean", "--yes").stdout


def test_gpu_names():
    for name, memory, expected in (("Tesla T4", 15360, ("T4", 16)), ("NVIDIA A100-SXM4-80GB", 81920, ("A100-80", 80)),
                                   ("NVIDIA GeForce RTX 3090", 24576, ("RTX3090", 24)), ("NVIDIA RTX A6000", 49140, ("A6000", 48)),
                                   ("Tesla V100-SXM2-32GB", 32768, ("V100", 32)), ("NVIDIA TITAN Xp", 12288, ("TITAN-XP", 12)),
                                   ("NVIDIA RTX 6000 Ada Generation", 49140, ("RTX-6000-ADA-GENERATION", 48))):
        assert detect_gpu(name, memory) == expected


def test_dashboard_servers(box):
    from fastapi.testclient import TestClient

    from uci.server import create_app
    client = TestClient(create_app(8799), base_url="http://127.0.0.1:8799")
    assert client.post("/api/servers", json={"name": "x", "address": "y"}).status_code == 401
    client.headers["Authorization"] = f"Bearer {config.api_token()}"
    added = client.post("/api/servers", json={"name": "lab", "address": "ssh -p 2222 me@lab"})
    assert added.status_code == 201 and added.json()["ready"]
    lab = {p["name"]: p for p in client.get("/api/providers").json()}["ssh:lab"]
    assert lab["ready"] and lab["address"] == "me@lab" and "RTX4090" in lab["detail"]
    assert client.post("/api/connections/ssh:lab/check").json()["state"] == "ok"
    assert client.post("/api/connections/ssh:lab/disable").json()["enabled"] is False
    assert client.post("/api/connections/ssh:lab/explode").status_code == 422
    assert client.post("/api/servers", json={"name": "lab", "address": "x"}).status_code == 400
    assert client.delete("/api/connections/ssh:lab").status_code == 204
    assert client.delete("/api/connections/kaggle").status_code == 400
