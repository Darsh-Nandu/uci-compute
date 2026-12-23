"""Connect services from the terminal: sign in, check that it worked, tell the rest of UCI."""
from __future__ import annotations

import shutil
import subprocess
from collections.abc import Callable

from . import accounts, config, servers
from .engine import Engine
from .models import ProviderStatus, UCIError
from .providers.base import find_tool, tool_env

SERVICES = ("kaggle", "colab", "modal", "lightning")
COMMANDS = {"kaggle": ["auth", "login"], "colab": ["sessions"], "modal": ["token", "new"], "lightning": ["login"]}


def _tool(service: str, confirm: Callable[[str], bool]) -> str:
    tool = find_tool(service)
    if tool:
        return tool
    if service == "colab" and shutil.which("uv"):
        if confirm("Google's colab tool is not installed. Install it now with `uv tool install google-colab-cli`?"):
            subprocess.run(["uv", "tool", "install", "google-colab-cli"], check=False)
            tool = find_tool(service)
            if tool:
                return tool
    how = {"colab": "uv tool install google-colab-cli",
           "lightning": 'uv tool install "uci-compute[lightning] @ git+https://github.com/Darsh-Nandu/uci-compute"'}
    raise UCIError(f"The {service} command is not installed." + (f" Run: {how[service]}" if service in how else ""))


def sign_in(ref: str, *, again: bool = False, confirm: Callable[[str], bool] = lambda _: False) -> ProviderStatus:
    """Run the service's own sign-in in this terminal, then ask the service whether it worked."""
    service, _, name = ref.partition(":")
    if service not in SERVICES:
        raise UCIError(f"Unknown service {service!r}. Choose one of: {', '.join(SERVICES)}. "
                       "For your own machine: uci servers add NAME me@host")
    tool = _tool(service, confirm)
    if name and name not in accounts.names(accounts.split(ref)[0]):
        accounts.add(ref)
    if not again:
        status = check(ref)
        if status.ready:
            return status
    extra = accounts.environment(service, name)
    if service == "colab" and name:
        # Only print the link, so it can be opened in the browser profile of the right account.
        extra["BROWSER"] = "true"
    link_only = ["--no-launch-browser"] if service == "kaggle" and name else []
    command = [tool, *COMMANDS[service], *link_only, *(["--force"] if service == "kaggle" and again else [])]
    subprocess.run(command, env=tool_env(extra))
    # Exit codes differ between tools; whether the service now answers is what counts.
    return check(ref)


def check(ref: str) -> ProviderStatus:
    """Fresh status. It lands in the shared cache, which is how a running dashboard hears about it."""
    return Engine().statuses(0, ref)[ref]


def disconnect(name: str) -> None:
    """Remove a server or a named account from UCI."""
    if name.startswith("ssh:"):
        servers.remove(name)
    elif ":" in name:
        accounts.remove(name)
    elif name in SERVICES:
        raise UCIError(f"{name} uses the ordinary sign-in on this computer, which other programs may use too, so UCI does "
                       f"not delete it. To stop UCI from choosing it: uci disable {name}")
    else:
        raise UCIError(f"There is no connection named {name!r}. See: uci list")


def set_enabled(name: str, on: bool) -> None:
    """Whether UCI may choose this connection by itself. Jobs that name it run either way."""
    if name not in Engine().providers:
        raise UCIError(f"There is no connection named {name!r}. See: uci list")
    if name == "local":
        raise UCIError("This computer only ever runs jobs that name it, so there is nothing to switch.")
    off = list(config.load()["routing"]["disabled"])
    service = name.partition(":")[0]
    if on and service in off and service != name:
        raise UCIError(f"All of {service} is turned off. Turn it on with: uci enable {service}")
    if on == (name in off):
        config.set_value("routing", "disabled", [n for n in off if n != name] if on else [*off, name])
