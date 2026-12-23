import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import uci
from uci import accounts, config, store
from uci.engine import Engine
from uci.models import JobRequest, ProviderStatus, Quota, UCIError
from uci.providers.base import tool_env


def ready(self, max_age=30, only="", skip=()):
    kinds = {"modal": Quota("credit", "usd", 30, 0), "colab": Quota("gpu", "h", source="unpublished")}
    return {n: ProviderStatus(p.service in kinds, "off", quotas=[kinds[p.service]] if p.service in kinds else [])
            for n, p in self.providers.items() if n not in skip and (not only or n == only)}


@pytest.fixture
def engine(monkeypatch):
    monkeypatch.setattr(Engine, "statuses", ready)
    monkeypatch.setattr("uci.providers.modal_.Modal._rates", {"T4": 0.54})
    return Engine()


def where(engine, **kwargs):
    return [c.provider for c in engine.plan(JobRequest(command="x", gpu="T4", timeout_s=600, **kwargs)).candidates]


def test_only_the_active_account_is_chosen(engine):
    accounts.add("colab:work")
    assert where(engine) == ["colab", "modal"]               # also shows the running engine notices the new account
    assert "not the active" in engine.plan(JobRequest(command="x", gpu="T4")).rejected["colab:work"]
    accounts.use("colab:work")
    assert where(engine) == ["colab:work", "modal"]
    accounts.use("colab")
    assert where(engine) == ["colab", "modal"]


def test_never_moves_to_another_account_when_one_declines(engine):
    accounts.add("colab:work")
    assert where(engine, exclude=["colab"]) == ["modal"]
    assert where(engine, provider="colab:work") == ["colab:work"]


def test_disabling_a_service_covers_its_accounts(engine):
    accounts.add("colab:work")
    accounts.use("colab:work")
    engine.cfg["routing"]["disabled"] = ["colab"]
    assert where(engine) == ["modal"]


def test_rules_and_names():
    for bad in ("colab", "colab:", "colab:../x", "colab:A B", "nope:x"):
        with pytest.raises(UCIError):
            accounts.add(bad)
    accounts.add("modal:lab")
    with pytest.raises(UCIError, match="already exists"):
        accounts.add("modal:lab")
    with pytest.raises(UCIError, match="no modal account"):
        accounts.use("modal:other")


def test_remove(monkeypatch, tmp_path):
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    accounts.add("colab:work")
    accounts.use("colab:work")
    folder = accounts.home("colab", "work")
    store.create("aaaaaaaa", "j", "colab:work", JobRequest(command="x").to_dict(), {"accelerator": "CPU"})
    with pytest.raises(UCIError, match="unfinished"):
        accounts.remove("colab:work")
    store.update("aaaaaaaa", state="succeeded")
    accounts.remove("colab:work")
    assert not folder.exists() and accounts.names("colab") == [] and accounts.active("colab") == ""
    with pytest.raises(UCIError, match="own sign-in"):
        accounts.remove("colab")


def test_modal_accounts_use_their_own_credentials(monkeypatch, engine):
    accounts.add("modal:lab")
    engine.sync()
    lab, main = engine.providers["modal:lab"], engine.providers["modal"]
    assert not lab._signed_in()
    (accounts.home("modal", "lab") / "modal.toml").write_text(
        '[old]\ntoken_id="ak-0"\ntoken_secret="as-0"\n[lab]\ntoken_id="ak-1"\ntoken_secret="as-1"\nactive=true\n')
    seen = []
    monkeypatch.setattr("modal.Client.from_credentials", lambda *a: seen.append(a) or "client")
    assert lab._signed_in() and lab._client() == "client" and seen == [("ak-1", "as-1")]
    assert main._client() is None and main.tool_env == {}
    monkeypatch.setenv("MODAL_TOKEN_ID", "ak-main")
    env = tool_env(lab.tool_env)
    assert "MODAL_TOKEN_ID" not in env and env["MODAL_CONFIG_PATH"].endswith("modal/lab/modal.toml")
    assert lab._card_flag() != main._card_flag()


def test_colab_sign_ins_do_not_mix(tmp_path):
    """Two accounts and the ordinary sign-in, through the real keyring library with a file-backed store."""
    pytest.importorskip("keyring")
    (tmp_path / "filering.py").write_text(f'''
import json, pathlib
from keyring import backend
P = pathlib.Path({str(tmp_path / "ring.json")!r})
class Keyring(backend.KeyringBackend):
    priority = 99
    def _all(self): return json.loads(P.read_text()) if P.exists() else {{}}
    def get_password(self, s, u): return self._all().get(s + "|" + u)
    def set_password(self, s, u, p): P.write_text(json.dumps({{**self._all(), s + "|" + u: p}}))
    def delete_password(self, s, u): d = self._all(); d.pop(s + "|" + u); P.write_text(json.dumps(d))
''')

    def ring(account, code):
        extra = accounts.environment("colab", account)
        extra["PYTHONPATH"] = os.pathsep.join(filter(None, [extra.get("PYTHONPATH"), str(tmp_path)]))
        code = "import filering, keyring; S, U = 'google-colab-cli', 'oauth_token'; " + code
        done = subprocess.run([sys.executable, "-c", code], env=tool_env(extra), capture_output=True, text=True)
        assert done.returncode == 0, done.stderr
        return done.stdout.strip()

    for account in ("", "work", "uni"):
        ring(account, f"keyring.set_password(S, U, 'token-{account}')")
    assert [ring(a, "print(keyring.get_password(S, U))") for a in ("", "work", "uni")] == ["token-", "token-work", "token-uni"]
    ring("work", "keyring.delete_password(S, U)")
    assert [ring(a, "print(keyring.get_password(S, U))") for a in ("", "work", "uni")] == ["token-", "None", "token-uni"]
    assert len(json.loads((tmp_path / "ring.json").read_text())) == 2
    assert (Path(uci.__file__).parent / "keyring_shim/uci_keyring.py").exists() and config.config_dir()
