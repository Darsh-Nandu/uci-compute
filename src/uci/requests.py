"""Build a job from what a person or an AI hands over: a script, a notebook, code or a command."""
from __future__ import annotations

import shlex
from pathlib import Path

from .models import JobRequest, UCIError, parse_duration


def read_requirements(path: Path) -> list[str]:
    if not path.is_file():
        raise UCIError(f"Requirements file not found: {path}")
    lines = (line.split(" #")[0].strip() for line in path.read_text().splitlines())
    lines = [line for line in lines if line and not line.startswith("#")]
    if any(line.startswith("-") for line in lines):
        raise UCIError("Requirements files with pip options (lines starting with '-') are not supported.")
    return lines


def make(*, script: str = "", args: list[str] | None = None, code: str = "", command: str = "",
         directory: str = "", files: dict[str, str] | None = None, requirements: list[str] | None = None,
         timeout: str | int = "30m", **options) -> tuple[JobRequest, dict]:
    """Return (request, bundle options for Engine.submit)."""
    if sum(map(bool, (script, code, command))) != 1:
        raise UCIError("Give exactly one of: a script, inline code, or a command.")
    requirements, files = list(requirements or []), dict(files or {})
    root = Path(directory).expanduser() if directory else None
    bundle: dict = {"directory": root}
    name = options.pop("name", "")

    if code:
        files["main.py"] = code
        run: list[str] | str = ["python", "main.py", *(args or [])]
        name = name or "inline code"
    elif script:
        path = Path(script).expanduser()
        if root:
            path = path if path.is_absolute() or path.exists() else root / path
            try:
                target = path.resolve().relative_to(root.resolve()).as_posix()
            except ValueError:
                raise UCIError(f"{script} is not inside {directory}.") from None
        else:
            target = path.name
        if not path.is_file():
            raise UCIError(f"Script not found: {script}")
        bundle["script"] = path
        if path.suffix == ".ipynb":
            requirements += ["nbconvert", "ipykernel"]
            run = ('python -m jupyter nbconvert --to notebook --execute --ExecutePreprocessor.timeout=-1 '
                   f'--output-dir "$UCI_OUTPUT_DIR" {shlex.quote(target)}')
        elif path.suffix == ".sh":
            run = ["bash", target, *(args or [])]
        else:
            run = ["python", target, *(args or [])]
        name = name or path.name
    else:
        run = command
    if files:
        bundle["files"] = files
    return JobRequest(command=run, name=name, requirements=requirements,
                      timeout_s=parse_duration(timeout), **options), bundle
