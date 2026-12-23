"""Shared data types."""
from __future__ import annotations

import re
from dataclasses import asdict, dataclass, field

# Memory per GPU in GB. Used to match "at least N GB" requests.
GPU_VRAM = {
    "T4": 16, "P100": 16, "L4": 24, "A10": 24, "A100-40": 40, "A100-80": 80,
    "L40S": 48, "RTX6000": 96, "H100": 80, "H200": 141, "B200": 192,
    # Only found on people's own servers.
    "K80": 12, "V100": 16, "A40": 48, "A4000": 16, "A5000": 24, "A6000": 48,
    "RTX3060": 12, "RTX3070": 8, "RTX3080": 10, "RTX3090": 24, "RTX4060": 8, "RTX4070": 12, "RTX4080": 16,
    "RTX4090": 24, "RTX5070": 12, "RTX5080": 16, "RTX5090": 32,
}
GPU_ALIASES = {"A10G": "A10", "A100": "A100-40", "A100-40GB": "A100-40", "A100-80GB": "A100-80",
               "RTX-PRO-6000": "RTX6000", "RTXPRO6000": "RTX6000"}

QUEUED, STARTING, RUNNING = "queued", "starting", "running"
SUCCEEDED, FAILED, CANCELLED, LOST = "succeeded", "failed", "cancelled", "lost"
ACTIVE = (QUEUED, STARTING, RUNNING)
FINAL = (SUCCEEDED, FAILED, CANCELLED, LOST)


class UCIError(Exception):
    """An error whose message is meant for the user."""


class ProviderError(UCIError):
    """A provider call failed."""


class ProviderUnavailable(ProviderError):
    """The provider cannot take this job now (quota, capacity, sign-in). Try another."""


def parse_duration(value: str | int | float) -> int:
    """'90s', '30m', '1.5h', '1h30m' or plain seconds -> seconds."""
    if isinstance(value, (int, float)):
        seconds = int(value)
    else:
        text = value.strip().lower()
        if re.fullmatch(r"\d+", text):
            seconds = int(text)
        elif re.fullmatch(r"(\d+(\.\d+)?[hms])+", text):
            unit = {"h": 3600, "m": 60, "s": 1}
            seconds = int(sum(float(n) * unit[u] for n, _, u in re.findall(r"(\d+(\.\d+)?)([hms])", text)))
        else:
            raise UCIError(f"Cannot read duration {value!r}. Use forms like 45m, 2h or 1h30m.")
    if seconds <= 0:
        raise UCIError("Time limit must be greater than zero.")
    return seconds


def normalize_gpu(value: str | None) -> str:
    """Return 'none', 'any', 'tpu' or a canonical GPU model name."""
    text = (value or "none").strip().upper().replace("_", "-").replace(" ", "-")
    if text in ("NONE", "CPU", ""):
        return "none"
    if text in ("ANY", "GPU"):
        return "any"
    if text == "TPU":
        return "tpu"
    text = GPU_ALIASES.get(text, text)
    if text not in GPU_VRAM:
        raise UCIError(f"Unknown GPU {value!r}. Use any, none, tpu or one of: {', '.join(GPU_VRAM)}.")
    return text


def server_gpu(value: str) -> str:
    """Like normalize_gpu, but the user's own server may have a model UCI has never heard of."""
    try:
        return normalize_gpu(value)
    except UCIError:
        text = re.sub(r"[^A-Z0-9]+", "-", value.upper()).strip("-")
        if not text:
            raise
        return normalize_gpu(text.replace("-", "")) if text.replace("-", "") in GPU_VRAM else text


def detect_gpu(name: str, memory_mb: float) -> tuple[str, int]:
    """nvidia-smi's product name and memory -> (model, GB)."""
    words = [w for w in re.split(r"[\s-]+", name.upper()) if w not in ("NVIDIA", "TESLA", "GEFORCE", "QUADRO", "")]
    text, gb = " ".join(words), round(memory_mb / 1024)
    if words[:1] == ["A100"]:
        model = "A100-80" if gb > 60 else "A100-40"
    elif text.startswith("RTX PRO 6000"):
        model = "RTX6000"
    elif words[:1] == ["RTX"] and len(words) > 1:
        # "RTX 3090" -> RTX3090, "RTX A6000" -> A6000. An "RTX 6000 Ada" is not the RTX PRO 6000.
        model = words[1] if words[1] in GPU_VRAM else "RTX" + words[1]
        model = "-".join(words) if model == "RTX6000" else model
    else:
        model = GPU_ALIASES.get(words[0], words[0]) if words else "GPU"
        model = model if model in GPU_VRAM else "-".join(words) or "GPU"
    usual = GPU_VRAM.get(model, 0)
    # Cards report a little under their nominal size.
    return model, usual if abs(usual - gb) <= usual * 0.12 else gb


@dataclass
class JobRequest:
    command: list[str] | str
    name: str = ""
    gpu: str = "none"
    min_vram_gb: int = 0
    timeout_s: int = 1800
    requirements: list[str] = field(default_factory=list)
    env: dict[str, str] = field(default_factory=dict)
    outputs: list[str] = field(default_factory=list)
    provider: str = ""                       # pin to one provider
    exclude: list[str] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.gpu = normalize_gpu(self.gpu)
        self.timeout_s = parse_duration(self.timeout_s)
        if not self.command:
            raise UCIError("Nothing to run: give a script or a command.")
        if self.min_vram_gb and self.gpu == "none":
            self.gpu = "any"

    def to_dict(self) -> dict:
        return asdict(self)

    @property
    def wants_gpu(self) -> bool:
        return self.gpu not in ("none", "tpu")


@dataclass
class Offer:
    """What a provider would give a request."""
    accelerator: str                         # "T4", "TPU" or "CPU"
    count: int = 1
    vram_gb: int = 0                         # per GPU
    usd_per_hour: float = 0.0                # drawn from free credit
    pool: str = ""                           # which quota the job draws from


@dataclass
class Quota:
    pool: str                                # "gpu", "tpu", "credit"
    unit: str                                # "h" or "usd"
    total: float | None = None
    used: float | None = None
    resets_at: str = ""
    source: str = "live"                     # live | estimate | unpublished
    note: str = ""

    @property
    def remaining(self) -> float | None:
        if self.total is None or self.used is None:
            return None
        return max(0.0, self.total - self.used)

    def to_dict(self) -> dict:
        return {**asdict(self), "remaining": self.remaining}


@dataclass
class ProviderStatus:
    ready: bool
    detail: str = ""
    setup: str = ""                          # what to do when not ready
    quotas: list[Quota] = field(default_factory=list)
    seconds: float = 0.0                     # how long the service took to answer

    def quota(self, pool: str) -> Quota | None:
        return next((q for q in self.quotas if q.pool == pool), None)


def fits(request: JobRequest, model: str, vram_gb: int) -> bool:
    if request.gpu not in ("any", model):
        return False
    return vram_gb >= request.min_vram_gb
