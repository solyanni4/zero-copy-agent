import json
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from core.config import ExecutionPolicyConfig, ExecutionProfile
from core.healer import ConfigHealer
from core.mesh import QuotaMesh, classify_rate_limit_429
from core.registry import ModelRegistry, is_chat_routable_model


@pytest.mark.asyncio
async def test_execution_profile_hard_disables_google_api_in_web_local(tmp_path, monkeypatch):
    from core import orchestrator as orch_mod
    from core.orchestrator import HybridOrchestrator

    policy = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_LOCAL, cross_provider_fallback=False)
    qm = QuotaMesh(state_path=tmp_path / "quota_state.json")
    accounts = [
        SimpleNamespace(
            id="api1",
            provider="api1",
            auth_type="api_key",
            api_key="AQ.Ab8RN6TestKey1111",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            status="active",
            enabled=True,
            models=[SimpleNamespace(id="gemini-3-flash-preview", status="active")],
        ),
        SimpleNamespace(
            id="gemini-web-primary",
            provider="gemini",
            auth_type="browser_session",
            api_key=None,
            status="active",
            enabled=True,
            models=[SimpleNamespace(id="gemini-4-argon", status="active")],
        ),
    ]
    qm.sync_active_accounts(accounts, execution_policy=policy)

    # Google API key must NOT be instantiated into QuotaMesh pools in web_local
    assert qm._pools == {}
    assert len(qm._web_pools.get("gemini", [])) == 1
    health = qm.get_pool_health()
    assert len(health["disabled_accounts"]) == 1
    assert health["disabled_accounts"][0]["reason"] == "disabled_by_profile:web_local"

    # In web_local with cross_provider_fallback=False, Chrome Bridge failure must NEVER call google_api
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.air_gapped = False
    orch.execution_policy = policy
    orch.ollama = None
    orch.browser_engine = MagicMock()
    orch.browser_engine.is_ready = True

    async def _fail_web(prompt, model_id):
        raise RuntimeError("CDP down")

    api_called = []

    async def _fail_if_called(*args, **kwargs):
        api_called.append(True)
        return "SHOULD_NOT_HAPPEN"

    orch.browser_engine.query = _fail_web
    orch._query_api_provider = _fail_if_called
    monkeypatch.setattr(orch_mod, "mesh", qm)

    with pytest.raises(RuntimeError):
        await orch.query_three_tier_cascade("hello")
    assert api_called == []


def test_quota_mesh_error_classification_and_persistence(tmp_path):
    state_file = tmp_path / "quota_state.json"
    qm = QuotaMesh(state_path=state_file)
    accs = [
        SimpleNamespace(
            id="g1",
            provider="gemini",
            project_id="proj-alpha",
            auth_type="api_key",
            api_key="AIzaMockProjectKey1234",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            status="active",
            models=[
                SimpleNamespace(id="gemini-4-argon", status="active"),
                SimpleNamespace(id="gemini-3-flash-preview", status="active"),
                SimpleNamespace(id="gemini-4-neon", status="active"),
            ],
        ),
        SimpleNamespace(
            id="g2",
            provider="gemini",
            project_id="proj-beta",
            auth_type="api_key",
            api_key="AIzaMockProjectKey5678",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            status="active",
            models=[SimpleNamespace(id="gemini-3-flash-preview", status="active")],
        ),
    ]
    qm.sync_active_accounts(accs)

    # 1. 429 + limit: 0 -> DENIED, ignores retryDelay, backoff 1h -> 6h -> 24h
    info_zero = classify_rate_limit_429(
        body_text='{"error":{"code":429,"message":"limit: 0","details":[{"retryDelay":"5s"}]}}',
    )
    assert info_zero["state_class"] == "DENIED"
    assert info_zero["cooldown_seconds"] == 3600.0

    qm.record_failure(
        "gemini",
        "AIzaMockProjectKey1234",
        429,
        model="gemini-4-argon",
        response_text='{"error":{"code":429,"message":"limit: 0, FreeTier","details":[{"retryDelay":"3s"}]}}',
    )
    pool = qm._pools["gemini"]
    st1 = next(s for s in pool if s.account_id == "g1")
    assert st1.denied_models["gemini-4-argon"]["attempts"] == 1
    assert st1.is_healthy("gemini-4-argon") is False
    st1.mark_denied("gemini-4-argon")
    assert st1.denied_models["gemini-4-argon"]["attempts"] == 2  # 6h step

    # 2. 503/529 -> DEGRADED without RPD deduction
    st1.mark_request("gemini-3-flash-preview")
    rpd_before = st1.get_model_usage("gemini-3-flash-preview")["rpd"]
    qm.record_failure("gemini", "AIzaMockProjectKey1234", 503, model="gemini-3-flash-preview", response_text="Overloaded")
    rpd_after = st1.get_model_usage("gemini-3-flash-preview")["rpd"]
    assert st1.status_class == "DEGRADED"
    assert rpd_after == max(0, rpd_before - 1)

    # 3. 401/403 -> INVALID_KEY and persisted across restart
    qm.record_failure("gemini", "AIzaMockProjectKey5678", 401, model="gemini-3-flash-preview", response_text="Bad key")
    assert state_file.is_file()
    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert "proj-alpha::gemini-4-argon" in persisted["denied_quotas"]
    assert len(persisted["invalid_keys"]) == 1

    qm_restarted = QuotaMesh(state_path=state_file)
    qm_restarted.sync_active_accounts(accs)
    restarted_pool = {s.account_id: s for s in qm_restarted._pools["gemini"]}
    assert restarted_pool["g1"].is_healthy("gemini-4-argon") is False
    assert restarted_pool["g2"].status_class == "INVALID_KEY"
    assert restarted_pool["g2"].is_healthy("gemini-3-flash-preview") is False


@pytest.mark.asyncio
async def test_registry_immutable_snapshot_zero_network_on_v1_models_and_admin_status(tmp_path, monkeypatch):
    import main as main_mod
    from core.config import config as app_cfg

    # Filter out non-chat entities
    assert is_chat_routable_model("antigravity-preview-latest") is False
    assert is_chat_routable_model("gemini-decision-1") is False
    assert is_chat_routable_model("gemini-2.5-flash-tts") is False
    assert is_chat_routable_model("nano-banana-pro") is False
    assert is_chat_routable_model("genie-video-1") is False
    assert is_chat_routable_model("gemini-4-argon") is True

    reg = ModelRegistry(ttl_seconds=60.0)
    monkeypatch.setattr(main_mod, "model_registry", reg)
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_LOCAL)

    # Pre-populate immutable snapshot
    from core.models import ModelCard
    reg._snapshot_active = (
        ModelCard(id="gemini-4-argon", owned_by="zero-copy-agent:gemini"),
        ModelCard(id="qwen2.5-coder:14b", owned_by="zero-copy-agent:ollama"),
        ModelCard(id="zca/fast", owned_by="zero-copy-agent:alias"),
        ModelCard(id="zca/deep", owned_by="zero-copy-agent:alias"),
    )
    reg._last_refresh = 9999999999.0
    reg._provider_status_rows = [
        {"account_id": "api1", "provider": "api1", "enabled": False, "policy_reason": "disabled_by_profile:web_local"},
        {"account_id": "gemini-web-primary", "provider": "gemini", "enabled": True, "policy_reason": None},
    ]

    discover_calls = []

    async def _fail_if_network(*args, **kwargs):
        discover_calls.append(True)
        return []

    monkeypatch.setattr(main_mod.orchestrator, "discover_models", _fail_if_network)

    client = TestClient(main_mod.app)
    r_models = client.get("/v1/models")
    assert r_models.status_code == 200
    assert discover_calls == []  # 0 network/discovery calls when snapshot exists
    ids = {m["id"] for m in r_models.json()["data"]}
    assert {"gemini-4-argon", "qwen2.5-coder:14b", "zca/fast", "zca/deep"}.issubset(ids)

    r_admin = client.get("/admin/providers/status")
    assert r_admin.status_code == 200
    adm = r_admin.json()
    assert adm["profile"] == "web_local"
    assert any(p["account_id"] == "api1" and p["enabled"] is False for p in adm["providers"])


@pytest.mark.asyncio
async def test_cdp_liveness_uses_json_version_only_and_healer_preserves_cost_class(tmp_path, monkeypatch):
    from core import registry as reg_mod
    import httpx

    requested_urls = []

    class _FakeResp:
        status_code = 200

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url):
            requested_urls.append(url)
            return _FakeResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    alive = await reg_mod.check_cdp_liveness()
    assert alive is True
    assert requested_urls == ["http://127.0.0.1:9222/json/version"]

    # ConfigHealer repairs deprecated alias only on load, never switching provider
    subs_file = tmp_path / "subscriptions.yaml"
    subs_file.write_text(
        """
schema_version: 2
accounts:
  - id: web-1
    provider: gemini
    auth_type: browser_session
    status: active
    models:
      - id: gemini-1.5-flash
        status: active
""".strip(),
        encoding="utf-8",
    )
    healer = ConfigHealer(target_path=subs_file)
    cfg, mods = healer.load_or_create()
    assert cfg.accounts[0].provider == "gemini"
    assert cfg.accounts[0].models[0].id == "gemini-3-flash-preview"
    assert mods
