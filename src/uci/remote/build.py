"""Turn runner.py plus a job spec into one self-contained script."""
from __future__ import annotations

import base64
from importlib import resources
from pathlib import Path


def script(spec: dict, exchange: str, scratch: str, bundle: Path | None = None) -> str:
    """`exchange` and `scratch` are Python expressions evaluated on the remote machine."""
    source = resources.files("uci.remote").joinpath("runner.py").read_text()
    tail = [f"SPEC = {spec!r}"]
    if bundle:
        tail.append(f"BUNDLE_B64 = {base64.b64encode(bundle.read_bytes()).decode()!r}")
    data = "base64.b64decode(BUNDLE_B64)" if bundle else "None"
    # Assigned, because Colab prints the value of a last line that is a bare expression.
    tail.append(f"_ = uci_main(SPEC, {exchange}, {scratch}, {data})")
    return source + "\n\n" + "\n".join(tail) + "\n"
