from __future__ import annotations

import json
from importlib import resources


def load() -> dict:
    return json.loads(resources.files("uci").joinpath("catalog.json").read_text())
