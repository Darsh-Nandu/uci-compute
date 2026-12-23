import time

import pytest

from uci import config, router, store
from uci.models import JobRequest, Offer, ProviderStatus, Quota, UCIError, normalize_gpu, parse_duration
from uci.providers import all_providers

CFG = {**config.DEFAULTS, "ssh": [{"name": "lab", "host": "lab", "gpu": "A100", "vram_gb": 40}]}


def ready(*quotas):
    return ProviderStatus(True, "ok", quotas=list(quotas))


def statuses(gpu_used=0.0, spent=0.0, free=30.0, ssh=False):
    off = ProviderStatus(False, "off")
    return {"kaggle": ready(Quota("gpu", "h", 30, gpu_used), Quota("tpu", "h", 20, 0)),
            "colab": ready(Quota("gpu", "h", source="unpublished")),
            "modal": ready(Quota("credit", "usd", free, spent)),
            "lightning": ready(Quota("credit", "usd", 0, 0)),
            "ssh:lab": ready(Quota("host", "h")) if ssh else off, "local": ready(Quota("host", "h"))}


@pytest.fixture
def plan(monkeypatch):
    monkeypatch.setattr("uci.providers.modal_.Modal._rates", {"T4": 0.54, "A100-40": 2.19})
    providers = all_providers(CFG)

    def run(stats=None, disabled=(), **request):
        return router.plan(JobRequest(command="x", **request), providers, stats or statuses(), list(disabled))
    return run


def names(result):
    return [c.provider for c in result.candidates]


def test_prefers_the_largest_free_allowance(plan):
    assert names(plan(gpu="any", timeout_s=3600)) == ["kaggle", "colab", "modal"]


def test_moves_on_when_kaggle_is_nearly_used_up(plan):
    result = plan(statuses(gpu_used=29.5), gpu="any", timeout_s=3600)
    assert "kaggle" not in names(result) and names(result)[0] == "colab"
    assert "only 0.5 h is left" in result.rejected["kaggle"]


def test_never_plans_past_free_credit(plan):
    result = plan(statuses(spent=28.5), gpu="A100", timeout_s=3600)
    assert names(result) == []
    assert "free credit" in result.rejected["modal"]
    # Pinning the provider does not lift the limit.
    assert names(plan(statuses(spent=28.5), gpu="A100", timeout_s=3600, provider="modal")) == []


def test_running_jobs_reserve_their_allowance(plan):
    offer = Offer("T4", 2, 16, pool="gpu")
    store.create("aaaaaaaa", "big", "kaggle", JobRequest(command="x", gpu="any", timeout_s=11 * 3600).to_dict(), vars(offer))
    result = plan(statuses(gpu_used=18), gpu="any", timeout_s=2 * 3600)
    assert "only 1.0 h is left" in result.rejected["kaggle"]
    store.update("aaaaaaaa", state="succeeded", ended_at=time.time())
    assert "kaggle" in names(plan(statuses(gpu_used=18), gpu="any", timeout_s=2 * 3600))


def test_unconfigured_credit_is_not_used(plan):
    assert "no free credit configured" in plan(gpu="any").rejected["lightning"]


def test_matches_gpu_model_memory_and_length(plan):
    assert names(plan(statuses(ssh=True), gpu="A100", timeout_s=600))[0] == "ssh:lab"
    assert names(plan(gpu="any", min_vram_gb=30, timeout_s=600)) == ["modal"]
    assert names(plan(gpu="tpu", timeout_s=600)) == ["kaggle", "colab"]
    assert "limited to 12 h" in plan(gpu="T4", timeout_s=13 * 3600).rejected["kaggle"]


def test_disabled_local_and_pinned(plan):
    result = plan(disabled=["kaggle"], gpu="none")
    assert "kaggle" in result.rejected and "local" in result.rejected
    assert names(plan(disabled=["kaggle"], gpu="none", provider="kaggle")) == ["kaggle"]
    with pytest.raises(UCIError):
        plan(provider="nope")


def test_modal_account_without_card_is_skipped_until_pinned(plan, home):
    (home / "modal-needs-card").touch()
    assert "payment method" in plan(gpu="T4", timeout_s=600).rejected["modal"]
    assert "modal" in names(plan(gpu="none", timeout_s=600))
    assert names(plan(gpu="T4", timeout_s=600, provider="modal")) == ["modal"]


@pytest.mark.parametrize("text,seconds", [("90", 90), ("45m", 2700), ("1h30m", 5400), ("1.5h", 5400), (60, 60)])
def test_durations(text, seconds):
    assert parse_duration(text) == seconds


@pytest.mark.parametrize("bad", ["", "abc", "0", "-5", "5x"])
def test_bad_durations(bad):
    with pytest.raises(UCIError):
        parse_duration(bad)


def test_gpu_names():
    assert [normalize_gpu(x) for x in ("a100", "A10G", "cpu", None, "gpu", "TPU")] == \
        ["A100-40", "A10", "none", "none", "any", "tpu"]
    with pytest.raises(UCIError):
        normalize_gpu("GTX9999")
