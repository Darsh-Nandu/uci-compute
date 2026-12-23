import shutil
import sys

import pytest


def linux_tools(folder):
    """Pretend servers must look like Linux, also when the tests run on a Mac, which has no setsid."""
    folder.mkdir(parents=True, exist_ok=True)
    if not shutil.which("setsid"):
        tool = folder / "setsid"
        tool.write_text(f"""#!/bin/sh
exec "{sys.executable}" -c 'import os, sys; os.setsid(); os.execvp(sys.argv[1], sys.argv[1:])' "$@"
""")
        tool.chmod(0o755)
    return folder


@pytest.fixture(autouse=True)
def home(tmp_path, monkeypatch):
    """Keep every test away from the real config, jobs and accounts."""
    path = tmp_path / "uci-home"
    path.mkdir()
    monkeypatch.setenv("UCI_HOME", str(path))
    return path
