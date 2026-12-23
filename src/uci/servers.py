"""Your own machines: anything you can reach over SSH, such as a lab server or a cloud VM.

They live as [[ssh]] blocks in the config file. Editing here rewrites only the block concerned,
and refuses to save unless the file then says exactly what was asked for.
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
from collections.abc import Callable
from pathlib import Path
from urllib.parse import urlsplit

from . import config, store
from .engine import Engine
from .models import ProviderStatus, UCIError, server_gpu
from .providers.ssh import SSH

# Setting -> type. Also the order they are written in.
FIELDS = {"name": str, "host": str, "port": int, "key": str, "jump": str, "gpu": str, "vram_gb": int, "gpu_count": int,
          "python": str, "workdir": str}
_NAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]{0,30}")
_ADDRESS = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.@%:\[\]+-]*")
_WORKDIR = re.compile(r"(~|/)[\w./ +@-]*")


def parse_address(text: str) -> dict:
    """Read me@host, me@host:2222, ssh://me@host:2222, or a pasted `ssh -p 2222 -i key me@host`."""
    text = text.strip()
    if text.startswith("ssh://"):
        url = urlsplit(text)
        found = {"host": url.netloc.rsplit(":", 1)[0] if url.port else url.netloc, "port": url.port or 0}
        return {k: v for k, v in found.items() if v}
    if not re.match(r"ssh\s", text):
        host, colon, port = text.rpartition(":")
        return {"host": host, "port": int(port)} if colon and port.isdigit() and ":" not in host else {"host": text}
    names = {"-p": "port", "-i": "key", "-J": "jump", "-l": "user"}
    found, words = {}, shlex.split(text)[1:]
    while words:
        word = words.pop(0)
        if not word.startswith("-"):
            if "host" in found:
                raise UCIError("Leave out the part after the address; UCI only needs to know how to connect.")
            found["host"] = word
            continue
        option, value = word[:2], word[2:]
        if option not in names:
            raise UCIError(f"UCI does not take ssh's {word} option. Put it in ~/.ssh/config and use the alias as address.")
        if not value and not words:
            raise UCIError(f"ssh's {option} option needs a value.")
        found[names[option]] = value or words.pop(0)
    user = found.pop("user", "")
    if user and "@" not in found.get("host", ""):
        found["host"] = f"{user}@{found.get('host', '')}"
    if "port" in found:
        found["port"] = _number("port", found["port"])
    return found


def _number(field: str, value) -> int:
    try:
        return int(value)
    except ValueError:
        raise UCIError(f"{field} must be a whole number, not {value!r}.") from None


def _clean(entry: dict) -> dict:
    """Check a server's settings and drop the empty ones. Keys UCI does not know are kept."""
    entry = {k: v for k, v in entry.items() if v not in ("", None, 0)}
    if not _NAME.fullmatch(entry.get("name", "")):
        raise UCIError("Give the server a short name of letters, digits, - and _.")
    if not _ADDRESS.fullmatch(entry.get("host", "")):
        raise UCIError(f"{entry.get('host', '')!r} is not a valid SSH address. Use me@host or an alias from ~/.ssh/config.")
    if entry.get("jump") and not all(_ADDRESS.fullmatch(part) for part in entry["jump"].split(",")):
        raise UCIError(f"{entry['jump']!r} is not a valid jump host.")
    if not 0 < _number("port", entry.get("port", 22)) < 65536:
        raise UCIError("The port must be between 1 and 65535.")
    for field in ("vram_gb", "gpu_count"):
        if _number(field, entry.get(field, 1)) < 1:
            raise UCIError(f"{field} must be at least 1.")
    if entry.get("key"):
        key = Path(entry["key"]).expanduser().absolute()
        if not key.is_file():
            raise UCIError(f"There is no key file at {key}.")
        if key.suffix == ".pub":
            raise UCIError(f"{key.name} is the public half. Give the private key: {key.with_suffix('')}")
        entry["key"] = str(key)
    if entry.get("workdir") and (not _WORKDIR.fullmatch(entry["workdir"]) or ".." in entry["workdir"]):
        raise UCIError("The job folder must be a plain absolute path on the server, such as /scratch/me or ~/jobs.")
    if entry.get("gpu"):
        entry["gpu"] = server_gpu(entry["gpu"])
    order = [*FIELDS, *(k for k in entry if k not in FIELDS)]
    return {k: entry[k] for k in order if k in entry}


def _name(entry: dict) -> str:
    return entry.get("name") or entry["host"]


def _spans(source: str) -> list[tuple[int, int]]:
    """Where each [[ssh]] block starts and ends. Comments after its last setting are not part of it."""
    spans, start, end, offset = [], None, 0, 0
    for line in source.splitlines(keepends=True):
        here, offset = offset, offset + len(line)
        if line.startswith("["):
            if start is not None:
                spans.append((start, end))
            start, end = (here, offset) if line.startswith("[[ssh]]") else (None, 0)
        elif start is not None and line.strip() and not line.lstrip().startswith("#"):
            end = offset
    return spans if start is None else [*spans, (start, end)]


def _render(entry: dict) -> str:
    # JSON strings, numbers and lists of strings are also valid TOML.
    return "[[ssh]]\n" + "".join(f"{k} = {json.dumps(v)}\n" for k, v in entry.items())


def entries() -> list[dict]:
    return config.load()["ssh"]


def find(name: str) -> dict:
    name = name.removeprefix("ssh:")
    for entry in entries():
        if _name(entry) == name:
            return entry
    known = ", ".join(map(_name, entries()))
    raise UCIError(f"There is no server named {name!r}." + (f" Known: {known}." if known else " Add one: uci servers add NAME me@host"))


def add(name: str, address: str, **settings) -> str:
    """Save a server. Returns its connection name, ssh:NAME."""
    entry = _clean({**parse_address(address), **{k: v for k, v in settings.items() if v}, "name": name})
    with store.lock("config"):
        current = entries()
        if any(_name(e) == name for e in current):
            raise UCIError(f"There is already a server named {name!r}. Change it with: uci servers edit {name}")
        config.write(config.text().rstrip("\n") + "\n\n" + _render(entry), expect={"ssh": [*current, entry]})
    return f"ssh:{name}"


def _replace(name: str, change: Callable[[dict], dict | None]) -> None:
    with store.lock("config"):
        current, source = entries(), config.text()
        index, spans = current.index(find(name)), _spans(source)
        if len(spans) != len(current):
            raise UCIError(f"UCI cannot edit how servers are written in {config.config_path()}. Change it by hand.")
        entry = change(dict(current[index]))
        start, end = spans[index]
        expected = [*current[:index], *([entry] if entry else []), *current[index + 1:]]
        config.write(source[:start] + (_render(entry) if entry else "") + (source[end:] if entry else source[end:].lstrip("\n")),
                     expect={"ssh": expected})


def edit(name: str, address: str = "", **settings) -> None:
    """Change some settings. None leaves one alone; '' or 0 clears it."""
    changes = {**(parse_address(address) if address else {}), **{k: v for k, v in settings.items() if v is not None}}
    if not changes:
        raise UCIError("Say what to change, such as --address, --port, --key, --gpu or --detect.")
    _replace(name, lambda entry: _clean({**entry, **changes, "name": _name(entry)}))


def remove(name: str) -> None:
    ref = f"ssh:{_name(find(name))}"
    if store.active(ref):
        raise UCIError(f"{ref} still has unfinished jobs. Cancel them or wait first.")
    _replace(name, lambda entry: None)


def check(name: str, detect: bool = False) -> ProviderStatus:
    """Connect, and fill in the GPU the machine reports if the settings do not name one."""
    entry = find(name)
    ref = f"ssh:{_name(entry)}"
    engine = Engine()
    status = engine.statuses(0, ref)[ref]
    machine = engine.providers[ref]
    if status.ready and (detect or not entry.get("gpu")):
        gpu, vram, count = machine.detected
        if gpu != entry.get("gpu", "") or (gpu and (vram, count) != (entry.get("vram_gb"), entry.get("gpu_count", 1))):
            edit(name, gpu=gpu, vram_gb=vram, gpu_count=count if count > 1 else 0)
            status = Engine().statuses(0, ref)[ref]
    return status


def repair(name: str, confirm: Callable[[str], bool], say: Callable[[str], None]) -> ProviderStatus:
    """Check a server and, with a person at the terminal, settle what only they can: is this the right
    machine, and may UCI's key be installed on it. ssh asks for any password itself; UCI never sees it."""
    status = check(name)
    for _ in range(2):
        if status.ready:
            break
        machine: SSH = Engine().providers[f"ssh:{_name(find(name))}"]
        machine.status()
        if machine.failure == "unknown host":
            say("This computer has not met that server yet. Compare the fingerprint with the one its owner or "
                "provider shows, then type yes. You may also be asked for the server's password.")
            subprocess.run([*machine.command, *machine.options, machine.host, "true"], stdout=subprocess.DEVNULL)
        elif machine.failure == "refused key" and not _install_key(machine, confirm, say):
            break
        elif machine.failure not in ("unknown host", "refused key"):
            break
        status = check(name)
    return status


def _install_key(machine: SSH, confirm: Callable[[str], bool], say: Callable[[str], None]) -> bool:
    given = Path(machine.key) if machine.key else None
    if given and not given.with_name(given.name + ".pub").exists():
        say(f"The server does not accept {given}. Check that it is the right key and user name.")
        return False
    if not given and not list((Path.home() / ".ssh").glob("id_*.pub")):
        if not confirm("You have no SSH key yet. Create one now with ssh-keygen?"):
            return False
        subprocess.run(["ssh-keygen", "-t", "ed25519", "-f", str(Path.home() / ".ssh/id_ed25519")])
    if not confirm(f"{machine.host} does not accept your key. Install your public key there with ssh-copy-id? "
                   "It asks for the server's password."):
        return False
    options = [*(["-p", str(machine.port)] if machine.port else []), *(["-i", machine.key] if machine.key else []),
               *(["-o", f"ProxyJump={machine.jump}"] if machine.jump else [])]
    return subprocess.run(["ssh-copy-id", *options, machine.host]).returncode == 0
