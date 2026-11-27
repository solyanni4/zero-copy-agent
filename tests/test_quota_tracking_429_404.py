import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from core.mesh import QuotaMesh, classify_rate_limit_429, seconds_until_pacific_midnight
from core.orchestrator import HybridOrchestrator
from core.registry import model_registry
import main


def test_http_404_never_trips_provider_key(tmp_path):
    m = QuotaMesh(state_path=tmp_path / "quota_state.json")
    m.register_keys("google", ["AIza-key-404-test"])
    m.record_failure(
        "google",
        "AIza-key-404-test",
        status_code=404,
        model="deprecated-gemini-1.0",
        response_text='{"error": {"code": 404, "status": "NOT_FOUND"}}',
    )

    state = m.get_active_key_state("google", model="gemini-2.5-pro")
    assert state is not None
    assert state.key == "AIza-key-404-test"
    assert state.is_healthy() is True
    assert state.is_healthy("deprecated-gemini-1.0") is True


def test_classify_google_429_variants():
    # 1. Zero quota (0/0 Free Tier)
    zero_body = json.dumps({
        "error": {
            "code": 429,
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {
                    "@type": "type.googleapis.com/google.rpc.QuotaFailure",
                    "violations": [{"quotaMetric": "generativelanguage.googleapis.com/generate_content_free_tier_requests", "quotaValue": "0"}],
                }
            ],
        }
    })
    res_zero = classify_rate_limit_429(body_text=zero_body)
    assert res_zero["reason"] == "zero_quota"

    # 2. PerDay / RPD -> cooldown until 00:00 America/Los_Angeles
    rpd_body = json.dumps({
        "error": {
            "code": 429,
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {
                    "violations": [{"quotaId": "GenerateRequestsPerDayPerProjectPerModel-FreeTier"}],
                }
            ],
        }
    })
    now_ts = 1764100000.0
    expected_secs, expected_reset = seconds_until_pacific_midnight(now_ts)
    res_rpd = classify_rate_limit_429(body_text=rpd_body, now_ts=now_ts)
    assert res_rpd["reason"] == "rpd_exhausted"
    assert abs(res_rpd["cooldown_seconds"] - expected_secs) < 1.0
    assert abs(res_rpd["reset_at"] - expected_reset) < 1.0

    # 3. PerMinute + retryDelay: "37s" -> rpm_cooldown for 37s
    rpm_body = json.dumps({
        "error": {
            "code": 429,
            "status": "RESOURCE_EXHAUSTED",
            "details": [
                {"violations": [{"quotaId": "GenerateRequestsPerMinutePerProjectPerModel-FreeTier"}]},
                {"retryDelay": "37s"},
            ],
        }
    })
    res_rpm = classify_rate_limit_429(body_text=rpm_body, now_ts=now_ts)
    assert res_rpm["reason"] == "rpm_cooldown"
    assert res_rpm["cooldown_seconds"] == 37.0


def test_rpm_tpm_rpd_counters_and_quota_snapshot(tmp_path):
    m = QuotaMesh(state_path=tmp_path / "quota_state.json")
    acc = SimpleNamespace(
        id="google-1",
        provider="google",
        auth_type="api_key",
        protocol="gemini",
        status="active",
        api_key="AIza-key-snap-1",
        base_url=None,
        proxy="direct",
        models=[SimpleNamespace(id="gemini-2.5-flash", status="active")],
    )
    m.sync_active_accounts([acc])

    ks = m.get_active_key_state("google", model="gemini-2.5-flash")
    assert ks is not None
    m.record_success("google", "AIza-key-snap-1", latency_ms=120.0, model="gemini-2.5-flash", tokens=350)

    ks2 = m.get_active_key_state("google", model="gemini-2.5-flash")
    assert ks2 is not None
    m.record_usage("google", "AIza-key-snap-1", "gemini-2.5-flash", 150)

    snap = m.get_quota_snapshot()
    item = next(i for i in snap["items"] if i["account_id"] == "google-1" and i["model"] == "gemini-2.5-flash")
    assert item["status"] == "ok"
    assert item["rpm"] == 2
    assert item["rpd"] == 2
    assert item["tpm"] == 500
    assert item["rpd_reset_at"] > 0


@pytest.mark.asyncio
async def test_zero_quota_hiding_multi_key_and_reset_endpoint(monkeypatch, tmp_path):
    m = QuotaMesh(state_path=tmp_path / "quota_state.json")
    acc1 = SimpleNamespace(
        id="google-free-1",
        provider="google",
        auth_type="api_key",
        protocol="gemini",
        status="active",
        api_key="AIza-free-key-1",
        base_url=None,
        proxy="direct",
        models=[
            SimpleNamespace(id="gemini-4-neon", status="active"),
            SimpleNamespace(id="gemini-2.5-flash", status="active"),
        ],
    )
    acc2 = SimpleNamespace(
        id="google-paid-2",
        provider="google",
        auth_type="api_key",
        protocol="gemini",
        status="active",
        api_key="AIza-paid-key-2",
        base_url=None,
        proxy="direct",
        models=[
            SimpleNamespace(id="gemini-4-neon", status="active"),
            SimpleNamespace(id="gemini-2.5-flash", status="active"),
        ],
    )

    # Start with both keys -> mark gemini-4-neon zero_quota only on acc1
    m.sync_active_accounts([acc1, acc2])
    m.record_failure(
        "google",
        "AIza-free-key-1",
        status_code=429,
        model="gemini-4-neon",
        response_text='{"error": {"message": "Quota exceeded, limit: 0"}}',
    )
    assert m.is_model_zero_quota_everywhere("gemini-4-neon") is False

    # Now only acc1 is active -> gemini-4-neon is zero_quota everywhere
    m.sync_active_accounts([acc1])
    assert m.is_model_zero_quota_everywhere("gemini-4-neon") is True
    assert "gemini-4-neon" in m.get_zero_quota_hidden_models()

    # Verify /v1/models excludes gemini-4-neon when hidden everywhere
    monkeypatch.setattr("core.registry.mesh", m, raising=False)
    monkeypatch.setattr("main.mesh", m)
    monkeypatch.setattr("core.ui_api.mesh", m)
    monkeypatch.setattr("core.orchestrator.mesh", m)

    cards = await model_registry.get_models(force_refresh=True, mesh=m)
    card_ids = [c.id for c in cards]
    assert "gemini-4-neon" not in card_ids

    # Manual query to hidden 0/0 model must fail explicitly (No Hidden Fallbacks)
    orch = HybridOrchestrator(browser_engine=SimpleNamespace(is_ready=False))
    orch.mode = "manual"
    with pytest.raises(RuntimeError, match="0/0 Free Tier"):
        await orch.query("test", model_id="gemini-4-neon", inject_signature=False)

    # Reset via POST /v1/ui/quotas/reset-zero
    client = TestClient(main.app)
    res_reset = client.post("/v1/ui/quotas/reset-zero")
    assert res_reset.status_code == 200
    assert res_reset.json()["reset_count"] >= 1
    assert m.is_model_zero_quota_everywhere("gemini-4-neon") is False
