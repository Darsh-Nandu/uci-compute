"""Paths and user configuration."""
from __future__ import annotations

import copy
import json
import os
import re
import secrets
import tomllib
from pathlib import Path

from .models import UCIError

DEFAULTS: dict = {
    # Providers never used automatically. `--on NAME` still works.
    "routing": {"disabled": []},
    "bundle": {"max_mb": 500},
    "modal": {
        "free_usd": 30.0,       # monthly credit included in the Starter plan
        "reserve_usd": 1.0,     # never plan into the last dollar
        "cpu": 1.0,
        "memory_mb": 4096,
        "base_packages": ["torch", "numpy"],
    },
    # Lightning's free allowance differs per account, so it stays at 0 (never
    # chosen automatically) until the user copies in the balance they see.
    "lightning": {"free_usd": 0.0, "reserve_usd": 0.5, "teamspace": "", "studio": "uci"},
    "ssh": [],
}

TEMPLATE = """\
# UCI configuration. Everything here is optional.

[routing]
disabled = []            # e.g. ["modal"]: never pick these automatically

[modal]
free_usd = 30.0          # monthly credit on the Starter plan; UCI will not plan past it
reserve_usd = 1.0
base_packages = ["torch", "numpy"]

[lightning]
free_usd = 0.0           # set to the free credit balance lightning.ai shows you
teamspace = ""           # "owner/teamspace"; empty = your default

# Your own machines are easiest to add with `uci servers add lab me@gpu.example.edu`, which writes:
# [[ssh]]
# name = "lab"
# host = "me@gpu.example.edu"   # or an alias from ~/.ssh/config
# port = 22
# key = "/home/me/.ssh/lab"     # private key; empty = what ssh uses anyway
# jump = "me@gateway"           # connect through this machine
# gpu = "A100-40"               # found by itself; "none" = never use its GPU
# vram_gb = 40
# gpu_count = 1
# python = "python3"            # e.g. a conda environment's python
# workdir = "/scratch/me"       # where jobs run; default: your home folder
"""


def config_dir() -> Path:
    home = os.environ.get("UCI_HOME")
    base = Path(home) if home else Path(os.environ.get("XDG_CONFIG_HOME", Path.home() / ".config")) / "uci"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return base


def data_dir() -> Path:
    home = os.environ.get("UCI_HOME")
    base = Path(home) if home else Path(os.environ.get("XDG_DATA_HOME", Path.home() / ".local/share")) / "uci"
    base.mkdir(parents=True, exist_ok=True, mode=0o700)
    return base


def job_dir(job_id: str) -> Path:
    path = data_dir() / "jobs" / job_id
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    return path


def config_path() -> Path:
    return config_dir() / "config.toml"


def _parse(source: str) -> dict:
    try:
        return tomllib.loads(source)
    except tomllib.TOMLDecodeError as exc:
        raise UCIError(f"The config file {config_path()} has a mistake: {exc}") from exc


def stamp() -> int:
    return config_path().stat().st_mtime_ns if config_path().exists() else 0


def text() -> str:
    return config_path().read_text() if config_path().exists() else TEMPLATE


def write(source: str, expect: dict | None = None) -> None:
    """Replace the config file. Refuses text that would not load or, given `expect`, that would not
    say exactly that for those sections, so an edit can never quietly damage a hand-written file."""
    parsed = _parse(source)
    if any(parsed.get(key, type(value)()) != value for key, value in (expect or {}).items()):
        raise UCIError(f"UCI could not safely make that change in {config_path()}. Edit the file by hand.")
    tmp = config_path().with_suffix(".tmp")
    tmp.write_text(source)
    tmp.replace(config_path())


def set_value(section: str, key: str, value) -> None:
    """Change one setting and leave the rest of the file, comments included, alone."""
    source, shown = text(), json.dumps(value)            # JSON scalars and lists are valid TOML
    before = _parse(source)
    expect = {**before, section: {**before.get(section, {}), key: value}}
    header = re.search(rf"^\[{re.escape(section)}\][^\n]*\n", source, re.M)
    if not header:
        write(source.rstrip("\n") + f"\n\n[{section}]\n{key} = {shown}\n", expect)
        return
    following = re.search(r"^\[", source[header.end():], re.M)
    end = header.end() + following.start() if following else len(source)
    old = r"""(?:"[^"\n]*"|\[[^\]]*\]|[^#\n]*?)"""
    body, found = re.subn(rf"^({re.escape(key)}\s*=\s*){old}([ \t]*(?:#.*)?)$", lambda m: m[1] + shown + m[2],
                          source[header.end():end], count=1, flags=re.M)
    write(source[:header.end()] + (body if found else f"{key} = {shown}\n" + body) + source[end:], expect)


def _default(name: str) -> tuple[str, str, object]:
    section, _, key = name.partition(".")
    known = DEFAULTS.get(section)
    if not isinstance(known, dict) or key not in known:
        names = [f"{s}.{k}" for s, keys in DEFAULTS.items() if isinstance(keys, dict) for k in keys]
        raise UCIError(f"There is no setting {name!r}. Settings: {', '.join(names)}.")
    return section, key, known[key]


def get_setting(name: str):
    section, key, _ = _default(name)
    return load()[section][key]


def change_setting(name: str, given: str) -> None:
    """Set 'section.key' from text, keeping the type it should have. Lists are comma-separated."""
    section, key, default = _default(name)
    try:
        value = ([part.strip() for part in given.split(",") if part.strip()] if isinstance(default, list)
                 else type(default)(given))
    except ValueError:
        raise UCIError(f"{name} must be a number, not {given!r}.") from None
    if isinstance(value, (int, float)) and not 0 <= value < float("inf"):
        raise UCIError(f"{name} cannot be {given}.")
    set_value(section, key, value)


def load() -> dict:
    cfg = copy.deepcopy(DEFAULTS)
    path = config_path()
    if not path.exists():
        return cfg
    user = _parse(path.read_text())
    for key, value in user.items():
        if isinstance(value, dict) and isinstance(cfg.get(key), dict):
            cfg[key].update(value)
        else:
            cfg[key] = value
    return cfg


def api_token() -> str:
    """Token the local HTTP API requires; created on first use."""
    path = config_dir() / "token"
    if path.exists():
        return path.read_text().strip()
    token = secrets.token_urlsafe(32)
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(token)
    return token
