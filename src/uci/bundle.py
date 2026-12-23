"""Pack local files for a job, leaving out junk and anything that looks like a secret."""
from __future__ import annotations

import fnmatch
import io
import os
import tarfile
from dataclasses import dataclass, field
from pathlib import Path

from .models import UCIError

SKIP_DIRS = {".git", ".hg", ".venv", "venv", "node_modules", "__pycache__", ".mypy_cache", ".pytest_cache",
             ".ruff_cache", ".ipynb_checkpoints", ".tox", ".ssh", ".aws", ".kaggle", ".gnupg"}
SECRET_FILES = [".env", ".env.*", "*.pem", "*.key", "id_rsa*", "id_ed25519*", "id_ecdsa*", "credentials.json",
                "kaggle.json", ".netrc", ".modal.toml", ".pypirc", ".npmrc", "*.p12", "*.pfx",
                "service-account*.json", "client_secret*.json"]
SKIP_FILES = ["*.pyc", ".DS_Store"]


@dataclass
class Bundle:
    path: Path
    files: int = 0
    size: int = 0                                    # compressed bytes
    withheld: list[str] = field(default_factory=list)  # looked like secrets


def _matches(name: str, rel: str, patterns: list[str]) -> bool:
    return any(fnmatch.fnmatch(name, p) or fnmatch.fnmatch(rel, p.rstrip("/")) for p in patterns)


def _ignore_patterns(root: Path) -> list[str]:
    path = root / ".uciignore"
    if not path.exists():
        return []
    lines = (line.strip() for line in path.read_text().splitlines())
    return [line for line in lines if line and not line.startswith("#")]


def build(dest: Path, *, directory: Path | None = None, script: Path | None = None,
          files: dict[str, str] | None = None, max_mb: int = 500) -> Bundle:
    """Create `dest` (tar.gz) from a directory and/or one script and/or inline files."""
    bundle = Bundle(dest)
    limit = max_mb * 1024 * 1024
    raw = 0
    fd = os.open(dest, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as out, tarfile.open(fileobj=out, mode="w:gz") as tar:

        def add(path: Path, arcname: str) -> None:
            nonlocal raw
            raw += path.stat().st_size
            if raw > limit:
                raise UCIError(f"The files to upload exceed {max_mb} MB. Point --dir at a smaller folder, list "
                               "exclusions in .uciignore, or download the data inside the job.")
            tar.add(path, arcname=arcname, recursive=False)
            bundle.files += 1

        if directory:
            root = directory.resolve()
            if not root.is_dir():
                raise UCIError(f"{directory} is not a folder.")
            if root in (Path.home().resolve(), Path("/")):
                raise UCIError(f"Refusing to upload all of {root}. Pick a project folder.")
            ignore = _ignore_patterns(root)
            for current, dirs, names in os.walk(root):
                here = Path(current)
                dirs[:] = sorted(
                    d for d in dirs
                    if d not in SKIP_DIRS and not (here / d).is_symlink()
                    and not _matches(d, (here / d).relative_to(root).as_posix(), ignore)
                )
                for name in sorted(names):
                    path = here / name
                    rel = path.relative_to(root).as_posix()
                    if _matches(name, rel, SKIP_FILES + ignore):
                        continue
                    if _matches(name, rel, SECRET_FILES):
                        bundle.withheld.append(rel)
                        continue
                    # A link could pull in a file from outside the folder.
                    if path.is_symlink() or not path.is_file():
                        continue
                    add(path, rel)
        if script:
            if not script.is_file():
                raise UCIError(f"Script not found: {script}")
            if not directory:
                add(script, script.name)
        for rel, text in (files or {}).items():
            parts = Path(rel).parts
            if not parts or Path(rel).is_absolute() or ".." in parts:
                raise UCIError(f"Invalid file name in bundle: {rel!r}")
            data = text.encode()
            info = tarfile.TarInfo(Path(rel).as_posix())
            info.size, info.mode = len(data), 0o644
            tar.addfile(info, io.BytesIO(data))
            bundle.files += 1
    bundle.size = dest.stat().st_size
    return bundle
