"""Any machine reachable over SSH: a campus server, a cloud trial VM, a friend's workstation."""
from __future__ import annotations

import json
import shlex
import subprocess
import zlib
from pathlib import Path

from ..models import (
    GPU_VRAM,
    JobRequest,
    Offer,
    ProviderError,
    ProviderStatus,
    ProviderUnavailable,
    Quota,
    UCIError,
    detect_gpu,
    fits,
    server_gpu,
)
from ..remote import build
from .base import JobContext, Provider, last_lines

# What UCI needs to know about a machine, one fact a line. `true` hides a failing nvidia-smi.
PROBE = """\
echo "python $({python} -c 'import sys, tarfile; print("%d.%d.%d" % sys.version_info[:3])' 2>/dev/null)"
for tool in setsid pgrep; do command -v $tool >/dev/null || echo "missing $tool"; done
echo "cpus $(nproc 2>/dev/null)"
echo "memory $(awk '/MemTotal/ {{print int($2 / 1048576 + 0.5)}}' /proc/meminfo 2>/dev/null)"
(umask 077; mkdir -p "{root}") 2>/dev/null; [ -w "{root}" ] || echo "missing folder"
echo "disk $(df -Pk "{root}" 2>/dev/null | awk 'NR == 2 {{print int($4 / 1048576)}}')"
nvidia-smi --query-gpu=name,memory.total --format=csv,noheader,nounits 2>/dev/null | sed 's/^/gpu /'
true
"""
FAILURES = (("IDENTIFICATION HAS CHANGED", "changed host"), ("Host key verification failed", "unknown host"),
            ("Permission denied", "refused key"), ("Too many authentication failures", "refused key"))


class SSH(Provider):
    max_hours = 24 * 7
    grace_s = 900

    def __init__(self, cfg: dict, host: dict) -> None:
        super().__init__(cfg)
        self.settings, self.host = host, host["host"]
        short = host.get("name") or self.host
        self.service, self.name, self.label = "ssh", f"ssh:{short}", f"SSH {short}"
        self.port, self.key, self.jump = int(host.get("port") or 0), host.get("key", ""), host.get("jump", "")
        if self.host.startswith("-") or self.jump.startswith("-"):
            raise UCIError(f"{self.name}: an address cannot start with '-'.")
        self.gpu = server_gpu(host.get("gpu") or "none")
        self.vram = int(host.get("vram_gb") or GPU_VRAM.get(self.gpu, 0))
        self.count = int(host.get("gpu_count", 1))
        self.python = host.get("python", "python3")
        folder = str(host.get("workdir", "~")).rstrip("/")
        self.root = ("$HOME" + folder[1:] if folder.startswith("~") else folder) + "/.uci-jobs"
        self.weight = float(host.get("weight", 1.0))
        self.poll_interval = float(host.get("poll_seconds", 3))
        self.command = host.get("ssh_command", ["ssh"])      # replaceable in tests
        self.failure = ""                                    # why the last connection failed, if known
        self.facts: dict[str, list[str]] = {}                # what the last status() learned

    @property
    def options(self) -> list[str]:
        return [*(["-p", str(self.port)] if self.port else []), *(["-J", self.jump] if self.jump else []),
                *(["-i", self.key, "-o", "IdentitiesOnly=yes"] if self.key else [])]

    def credential_stamp(self) -> list[int]:
        return [zlib.crc32(json.dumps(self.settings, sort_keys=True).encode())]

    def _ssh(self, script: str, stdin: Path | None = None, stdout: Path | None = None, timeout: float = 60) -> str:
        args = [*self.command, "-o", "BatchMode=yes", "-o", "ConnectTimeout=10", *self.options, self.host, script]
        source = stdin.open("rb") if stdin else subprocess.DEVNULL
        sink = stdout.open("wb") if stdout else subprocess.PIPE
        try:
            proc = subprocess.run(args, stdin=source, stdout=sink, stderr=subprocess.PIPE, timeout=timeout)
        except (subprocess.TimeoutExpired, OSError) as exc:
            raise ProviderUnavailable(f"{self.host} did not answer: {exc}") from exc
        finally:
            for handle in (source, sink):
                if hasattr(handle, "close"):
                    handle.close()
        problem = proc.stderr.decode(errors="replace")
        self.failure = next((kind for text, kind in FAILURES if text in problem), "") if proc.returncode == 255 else ""
        if proc.returncode == 255:
            raise ProviderUnavailable(f"Cannot connect to {self.host}: {last_lines(problem, 1)}")
        if proc.returncode:
            raise ProviderError(last_lines(problem) or f"remote exit {proc.returncode}")
        return "" if stdout else proc.stdout.decode("utf-8", "replace")

    def status(self) -> ProviderStatus:
        try:
            out = self._ssh(PROBE.format(python=shlex.quote(self.python), root=self.root), timeout=25)
        except ProviderError as exc:
            return ProviderStatus(False, str(exc), self._how_to_fix())
        self.facts = {}
        for line in out.splitlines():
            key, _, value = line.partition(" ")
            self.facts.setdefault(key, []).append(value.strip())
        missing = self.facts.get("missing", [])
        if not self._fact("python"):
            return ProviderStatus(False, f"{self.python} does not work there",
                                  f"Install Python 3.8 or newer on it, or run `uci servers edit {self.name[4:]} --python PATH`.")
        if "folder" in missing:
            return ProviderStatus(False, f"UCI cannot write to {self.root}",
                                  f"Choose another folder: `uci servers edit {self.name[4:]} --workdir PATH`.")
        if missing:
            return ProviderStatus(False, f"It lacks {' and '.join(missing)}",
                                  "UCI needs a Linux server with the util-linux and procps packages.")
        parts = [f"Python {self._fact('python')}", f"{self._fact('cpus')} CPUs", f"{self._fact('memory')} GB memory",
                 f"{self._fact('disk')} GB free"]
        gpu, vram, count = self.detected
        if gpu:
            parts.insert(0, f"{count}x {gpu} {vram} GB" if count > 1 else f"{gpu} {vram} GB")
        return ProviderStatus(True, ", ".join(p for p in parts if not p.startswith(" ")),
                              quotas=[Quota("host", "h", source="unpublished", note="Your own machine")])

    def _fact(self, key: str) -> str:
        return self.facts.get(key, [""])[0]

    @property
    def detected(self) -> tuple[str, int, int]:
        """(model, GB, count) of the GPUs nvidia-smi listed, or ('', 0, 0)."""
        rows = [line.rsplit(",", 1) for line in self.facts.get("gpu", []) if line.rsplit(",", 1)[-1].strip().isdigit()]
        found = [detect_gpu(name, float(memory)) for name, memory in rows]
        return (*found[0], found.count(found[0])) if found else ("", 0, 0)

    def concerns(self) -> list[str]:
        found, short = [], self.name[4:]
        gpu, _, count = self.detected
        if self.gpu != "none" and not gpu:
            found.append(f"The settings say {self.gpu}, but nvidia-smi finds no GPU there")
        elif gpu and not self.settings.get("gpu"):
            found.append(f"It has {count}x {gpu}, which UCI does not use yet. Run: uci servers edit {short} --detect")
        elif gpu and self.gpu != "none" and (gpu, count) != (self.gpu, self.count):
            found.append(f"The settings say {self.count}x {self.gpu}, but it has {count}x {gpu}. "
                         f"Run: uci servers edit {short} --detect")
        if self._fact("disk").isdigit() and int(self._fact("disk")) < 5:
            found.append(f"Only {self._fact('disk')} GB of disk left")
        if tuple(int(n) for n in self._fact("python").split(".")[:2] if n.isdigit()) < (3, 8):
            found.append(f"Python {self._fact('python')} is too old; jobs need 3.8 or newer")
        return found

    def _how_to_fix(self) -> str:
        short = self.name[4:]
        return {
            "unknown host": f"Run `uci servers test {short}` in a terminal to confirm this is the right server.",
            "refused key": f"Run `uci servers test {short}` in a terminal to set up your key.",
            "changed host": "Its identity changed since you last connected. If you reinstalled the server, run "
                            f"`ssh-keygen -R {self.host.rpartition('@')[2]}`, then `uci servers test {short}`. If not, "
                            "find out why before connecting.",
        }.get(self.failure, f"Check that it is on and the address is right, then run `uci servers test {short}`.")

    def offer(self, request: JobRequest) -> Offer | None:
        if request.gpu == "none":
            return Offer("CPU", pool="host")
        if request.gpu == "tpu" or self.gpu in ("none", "tpu"):
            return None
        return Offer(self.gpu.upper(), self.count, self.vram, pool="host") if fits(request, self.gpu, self.vram) else None

    def _dir(self, ctx: JobContext) -> str:
        # Remembered, so that a job still finds its files after the server's folder setting changes.
        return ctx.remote.get("dir") or f"{self.root}/{ctx.id}"

    def submit(self, ctx: JobContext) -> None:
        path = self._dir(ctx)
        script = ctx.dir / "remote.py"
        script.write_text(build.script(ctx.spec(), "os.path.dirname(os.path.abspath(__file__))",
                                       "os.path.dirname(os.path.abspath(__file__))"))
        try:
            self._ssh(f'umask 077; mkdir -p "{path}" && cat > "{path}/bundle.tar.gz"', stdin=ctx.bundle, timeout=3600)
            ctx.remember(created=True, dir=path)
            self._ssh(f'umask 077; cat > "{path}/remote.py"', stdin=script)
        finally:
            script.unlink(missing_ok=True)
        # setsid makes the runner a group leader, so cancel can signal it by group.
        out = self._ssh(f'cd "{path}" && (setsid {shlex.quote(self.python)} -u remote.py > log.txt 2>&1 < /dev/null '
                        f'& echo $! > pid) && cat pid')
        ctx.remember(pid=int(out.strip()))

    def poll(self, ctx: JobContext) -> str:
        path, pid = self._dir(ctx), ctx.remote["pid"]
        have = ctx.log.stat().st_size if ctx.log.exists() else 0
        # State first, then the log, so nothing printed before exit is missed.
        out = self._ssh(f'cd "{path}" && if [ -f result.json ] || ! kill -0 {pid} 2>/dev/null; then echo done; '
                        f'else echo running; fi; tail -c +{have + 1} log.txt')
        state, _, new = out.partition("\n")
        if new:
            with ctx.log.open("ab") as fh:
                fh.write(new.encode())
        return state.strip()

    def fetch(self, ctx: JobContext) -> None:
        for name in ("result.json", "outputs.tar.gz"):
            part = ctx.dir / f"{name}.part"
            try:
                self._ssh(f'cat "{self._dir(ctx)}/{name}"', stdout=part, timeout=3600)
                part.replace(ctx.dir / name)
            except ProviderUnavailable:
                part.unlink(missing_ok=True)
                raise
            except ProviderError:
                part.unlink(missing_ok=True)

    def cancel(self, ctx: JobContext) -> None:
        if ctx.remote.get("pid"):
            # The command runs in its own group below the runner, so stop children first.
            # No `--` before the group: dash, the default sh on Debian and Ubuntu, rejects it.
            pid = ctx.remote["pid"]
            self._ssh(f"for c in $(pgrep -P {pid}); do kill -TERM -$c 2>/dev/null; done; "
                      f"kill -TERM -{pid} 2>/dev/null; true")
        self.cleanup(ctx)

    def cleanup(self, ctx: JobContext) -> None:
        if ctx.remote.get("created"):
            self._ssh(f'rm -rf "{self._dir(ctx)}"')
