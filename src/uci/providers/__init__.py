from __future__ import annotations

from .. import accounts
from .base import JobContext, Provider
from .colab import Colab
from .kaggle import Kaggle
from .lightning import Lightning
from .local import Local
from .modal_ import Modal
from .ssh import SSH


def all_providers(cfg: dict) -> dict[str, Provider]:
    found: list[Provider] = []
    for service in (Kaggle, Colab, Modal):
        found += [service(cfg, account) for account in ("", *accounts.names(service.name))]
    found.append(Lightning(cfg))
    found += [SSH(cfg, host) for host in cfg["ssh"]]
    found.append(Local(cfg))
    return {p.name: p for p in found}


__all__ = ["JobContext", "Provider", "all_providers"]
