"""Choose where a job runs.

Every provider that can take the job gets a score: the share of its remaining free
allowance the job would use at its full time limit, times the provider's weight.
Lowest score wins. A job that could outlast the allowance is never placed there.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from .models import JobRequest, Offer, ProviderStatus, UCIError
from .providers import Provider

ASSUMED_HOURS = 15.0     # stand-in weekly allowance for providers that publish none


@dataclass
class Candidate:
    provider: str
    offer: Offer
    score: float
    reason: str


@dataclass
class Plan:
    candidates: list[Candidate] = field(default_factory=list)
    rejected: dict[str, str] = field(default_factory=dict)

    def explain(self) -> str:
        return "\n".join(f"  {name}: {why}" for name, why in self.rejected.items())

    def to_dict(self) -> dict:
        return {"candidates": [{"provider": c.provider, "accelerator": c.offer.accelerator, "count": c.offer.count,
                                "vram_gb": c.offer.vram_gb, "usd_per_hour": c.offer.usd_per_hour,
                                "score": round(c.score, 4), "reason": c.reason} for c in self.candidates],
                "rejected": self.rejected}


def _judge(provider: Provider, status: ProviderStatus, request: JobRequest) -> Candidate | str:
    if not status.ready:
        return status.detail + (f". {status.setup}" if status.setup else "")
    offer = provider.offer(request)
    hours = request.timeout_s / 3600
    if offer is None:
        need = request.gpu if request.gpu != "any" else "a GPU"
        return f"does not offer {need}" + (f" with {request.min_vram_gb} GB" if request.min_vram_gb else "")
    if hours > provider.max_hours:
        return f"runs are limited to {provider.max_hours:g} h"

    if not request.provider and (why := provider.blocked(request)):
        return why

    quota = status.quota(offer.pool) if offer.pool else None
    if offer.pool == "host":
        return Candidate(provider.name, offer, 0.01 * provider.weight, "your own machine")
    if not offer.pool:
        return Candidate(provider.name, offer, 0.0, "free, does not use the GPU allowance")
    if quota is None or quota.remaining is None:
        if provider.metered:
            return "its remaining credit is unknown, so it might cost money"
        return Candidate(provider.name, offer, hours / ASSUMED_HOURS * provider.weight, "limits are not published")

    if quota.unit == "usd":
        cost = offer.usd_per_hour * hours
        promised = provider.in_flight(offer.pool, lambda o, h: o.usd_per_hour * h)
        reserve = float(provider.cfg[provider.service]["reserve_usd"])
        left = quota.remaining - promised - reserve
        if not quota.total:
            return "no free credit configured (set free_usd in the config)"
        if cost > left:
            return f"could cost ${cost:.2f} but only ${max(left, 0):.2f} of free credit is available"
        text = f"at most ${cost:.2f} of ${left:.2f} free credit"
    else:
        cost = hours
        left = quota.remaining - provider.in_flight(offer.pool, lambda o, h: h)
        if cost > left:
            return f"needs up to {cost:.1f} h but only {max(left, 0):.1f} h is left"
        text = f"at most {cost:.1f} h of {left:.1f} h left"
    return Candidate(provider.name, offer, cost / left * provider.weight, text)


def plan(request: JobRequest, providers: dict[str, Provider], statuses: dict[str, ProviderStatus],
         disabled: list[str] = (), standby: list[str] = ()) -> Plan:
    if request.provider and request.provider not in providers:
        raise UCIError(f"Unknown provider {request.provider!r}. Known: {', '.join(providers)}.")
    result = Plan()
    for name, provider in providers.items():
        if request.provider and name != request.provider:
            continue
        if name in request.exclude:
            result.rejected[name] = "excluded"
        elif not request.provider and name == "local":
            result.rejected[name] = "only used when asked for (--on local)"
        elif not request.provider and name in disabled:
            result.rejected[name] = "disabled in the config"
        elif not request.provider and name in standby:
            result.rejected[name] = f"not the active {provider.service} account (--on {name} uses it)"
        else:
            verdict = _judge(provider, statuses[name], request)
            if isinstance(verdict, str):
                result.rejected[name] = verdict
            else:
                result.candidates.append(verdict)
    result.candidates.sort(key=lambda c: c.score)      # stable: ties keep provider order
    return result
