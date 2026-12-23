"""Named accounts: several sign-ins for one service, kept apart.

One account per service is active and used when UCI chooses. The others run a job only
when it names them (`--on colab:work`). UCI deliberately never moves a job to another
account of the same service because an allowance ran out: Colab's FAQ bans using several
accounts to get around usage limits, Kaggle allows one account per person, and breaking
these rules can get the accounts restricted.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
from pathlib import Path

from . import config, store
from .models import UCIError

SERVICES = ("kaggle", "colab", "modal")
NOTES = {
    "kaggle": "Kaggle's terms allow one account per person, and it can ban people who hold more. UCI keeps this sign-in "
              "separate and never switches accounts by itself.",
    "colab": "Google bans using several accounts to get around Colab's limits. UCI never switches accounts by itself.",
}
REFUSED = {
    "lightning": "UCI does not support several Lightning accounts. Set lightning.teamspace in the config to "
                 "switch between teamspaces.",
    "ssh": "Servers are added with: uci servers add NAME me@host",
}


def _path() -> Path:
    return config.config_dir() / "accounts.json"


def stamp() -> float:
    return _path().stat().st_mtime_ns if _path().exists() else 0


def _load() -> dict:
    data = json.loads(_path().read_text()) if _path().exists() else {}
    return {"accounts": data.get("accounts", {}), "active": data.get("active", {})}


def _save(data: dict) -> None:
    tmp = _path().with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2))
    tmp.replace(_path())


def names(service: str) -> list[str]:
    return _load()["accounts"].get(service, [])


def active(service: str) -> str:
    """The active account's name; '' is the service's ordinary sign-in."""
    return _load()["active"].get(service, "")


def home(service: str, name: str) -> Path:
    path = config.config_dir() / "accounts" / service / name
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def split(ref: str) -> tuple[str, str]:
    """'colab:work' -> ('colab', 'work'); 'colab' -> ('colab', '')."""
    service, _, name = ref.partition(":")
    if service in REFUSED:
        raise UCIError(REFUSED[service])
    if service not in SERVICES:
        raise UCIError(f"Several accounts are supported for: {', '.join(SERVICES)}.")
    return service, name


def _known(ref: str) -> tuple[str, str]:
    service, name = split(ref)
    if name and name not in names(service):
        raise UCIError(f"There is no {service} account named {name!r}. See `uci accounts list`.")
    return service, name


def add(ref: str) -> None:
    service, name = split(ref)
    if not re.fullmatch(r"[a-z0-9][a-z0-9_-]{0,30}", name):
        raise UCIError("Name the account like colab:work, using lowercase letters, digits, - and _.")
    with store.lock("accounts"):
        data = _load()
        if name in data["accounts"].get(service, []):
            raise UCIError(f"{ref} already exists. To sign in again: uci connect {ref} --again")
        data["accounts"].setdefault(service, []).append(name)
        _save(data)
    home(service, name)


def use(ref: str) -> None:
    service, name = _known(ref)
    with store.lock("accounts"):
        data = _load()
        data["active"][service] = name
        _save(data)


def remove(ref: str) -> None:
    service, name = _known(ref)
    if not name:
        raise UCIError(f"{service} is the service's own sign-in, not an account UCI added.")
    if store.active(ref):
        raise UCIError(f"{ref} still has unfinished jobs. Cancel them or wait first.")
    # Colab keeps its token in the system keyring, and Kaggle's stays valid until it is revoked.
    signing_out = {"colab": ["logout"], "kaggle": ["auth", "revoke"]}.get(service)
    if signing_out:
        from .providers.base import find_tool, tool_env
        tool = find_tool(service)
        if tool:
            subprocess.run([tool, *signing_out], env=tool_env(environment(service, name)), stdin=subprocess.DEVNULL,
                           capture_output=True, timeout=60)
    with store.lock("accounts"):
        data = _load()
        data["accounts"][service].remove(name)
        if data["active"].get(service) == name:
            data["active"].pop(service)
        _save(data)
    shutil.rmtree(home(service, name))


def environment(service: str, name: str) -> dict[str, str | None]:
    """Variables that point a service's own tool at this account. None means unset."""
    if not name:
        return {}
    folder = home(service, name)
    if service == "modal":
        return {"MODAL_CONFIG_PATH": str(folder / "modal.toml"), "MODAL_PROFILE": None,
                "MODAL_TOKEN_ID": None, "MODAL_TOKEN_SECRET": None}
    if service == "kaggle":
        (folder / ".kaggle").mkdir(exist_ok=True, mode=0o700)
        return {"HOME": str(folder), "XDG_CONFIG_HOME": None, "KAGGLE_CONFIG_DIR": None, "KAGGLE_USERNAME": None,
                "KAGGLE_KEY": None, "KAGGLE_API_TOKEN": None, "KAGGLE_API_V1_TOKEN": None}
    return {"HOME": str(folder), "XDG_CONFIG_HOME": None, "UCI_COLAB_ACCOUNT": name,
            "PYTHON_KEYRING_BACKEND": "uci_keyring.Keyring", "PYTHONPATH": str(Path(__file__).parent / "keyring_shim")}
