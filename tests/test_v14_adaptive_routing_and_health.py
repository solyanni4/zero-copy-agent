"""Unit and integration tests for Release v1.4.0: Pre-Tier 0, Semantic Router, Channel Health, Circuit Breaker, and UI/API."""
from __future__ import annotations

import json
import time
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from core.adaptive_router import (
    AdaptivePreTier0Router,
    HeuristicPreTier0,
    LocalMicroLLMRouter,
    SemanticEmbeddingRouter,
    cosine_similarity,
)
from core.config import ExecutionPolicyConfig, ExecutionProfile
from core.drivers.ollama import OllamaDriver
from core.mesh import QuotaMesh
from core.orchestrator import HybridOrchestrator
from core.registry import ModelCard
from core.tier_policy import TierPolicyManager
from core.version import __version__


def test_heuristic_pre_tier0_rules_and_uncertainty_laundering_guard():
    h = HeuristicPreTier0()

    # 3D / WebGL with assets -> Tier 1 + needs_assets=True
    d_3d = h.classify("Создай интерактивную 3D сцену аквариума на Three.js с GLSL шейдерами", execution_profile="web_only")
    assert d_3d.target_tier == 1
    assert d_3d.task_class == "creative_complex"
    assert d_3d.needs_assets is True
    assert d_3d.confidence >= 0.85

    # Small routine DTO/pytest task -> Tier 4 (web_local) / Tier 2 (web_only), NEVER Tier 1
    d_routine_wl = h.classify("Добавь pydantic DTO схему и юнит-тест в config.py", execution_profile="web_local")
    assert d_routine_wl.target_tier == 4
    assert d_routine_wl.task_class == "routine"
    assert d_routine_wl.needs_assets is False

    d_routine_wo = h.classify("Поправь опечатку в README и docstring", execution_profile="web_only")
    assert d_routine_wo.target_tier == 2
    assert d_routine_wo.task_class == "routine"

    # Traceback / JSON schema -> Tier 3 cheap-first with escalation to Tier 1
    d_trace = h.classify("Разбери Traceback (most recent call last) SyntaxError в pipeline.py и верни строго JSON", execution_profile="web_local")
    assert d_trace.target_tier == 3
    assert d_trace.cheap_first is True
    assert d_trace.escalation_tier == 1

    # Deep research -> Tier 6
    d_res = h.classify("Выполни deep research и сравнительный отчёт по движкам WebGPU", execution_profile="web_only")
    assert d_res.target_tier == 6
    assert d_res.task_class == "research"

    # Uncertainty laundering protection: ambiguous multi-word prompt without Tier 1 cues -> cheap-first Tier 2, NOT Tier 1
    d_ambig = h.classify(
        "Помоги аккуратно обновить модуль расчёта скидок и проверить поведение в существующем проекте",
        execution_profile="web_local",
    )
    assert d_ambig.target_tier != 1
    assert d_ambig.target_tier in (2, 3)
    assert d_ambig.cheap_first is True
    assert d_ambig.escalation_tier == 1


@pytest.mark.asyncio
async def test_semantic_router_embeddings_disk_cache_and_margin(tmp_path):
    cache_file = tmp_path / "semantic_clusters_cache.json"
    sr = SemanticEmbeddingRouter(embed_model="nomic-embed-text", cache_path=cache_file)

    cluster_vecs = {
        "tier_1_architecture_3d": [1.0, 0.0, 0.0, 0.0, 0.0, 0.0],
        "tier_2_medium_ui": [0.0, 1.0, 0.0, 0.0, 0.0, 0.0],
        "tier_3_decompose_logs": [0.0, 0.0, 1.0, 0.0, 0.0, 0.0],
        "tier_4_routine": [0.0, 0.0, 0.0, 1.0, 0.0, 0.0],
        "tier_5_assets": [0.0, 0.0, 0.0, 0.0, 1.0, 0.0],
        "tier_6_research": [0.0, 0.0, 0.0, 0.0, 0.0, 1.0],
    }

    embed_calls = []

    class _FakeOllama:
        async def embed(self, text, model="nomic-embed-text", timeout=0.8, policy=None):
            embed_calls.append(text)
            low = text.lower()
            if "текстур" in low or "ассет" in low or "спрайт" in low:
                return cluster_vecs["tier_5_assets"]
            if "трёхмер" in low or "3d" in low or "шейдер" in low or "three.js" in low:
                return cluster_vecs["tier_1_architecture_3d"]
            if "дашборд" in low or "интерфейс" in low or "кнопк" in low or "эндпоинт" in low:
                return cluster_vecs["tier_2_medium_ui"]
            if "декомпозиц" in low or "стектрейс" in low or "json" in low:
                return cluster_vecs["tier_3_decompose_logs"]
            if "рутин" in low or "опечат" in low or "pytest" in low or "dto" in low:
                return cluster_vecs["tier_4_routine"]
            if "исследован" in low or "deep research" in low:
                return cluster_vecs["tier_6_research"]
            # Ambiguous balanced vector -> narrow margin
            return [0.7, 0.69, 0.0, 0.0, 0.0, 0.0]

    assert cosine_similarity([1.0, 0.0], [1.0, 0.0]) == pytest.approx(1.0)
    drv = _FakeOllama()
    dec = await sr.classify(
        "Нужна генерация бесшовной текстуры и спрайтов для сцены",
        ollama_driver=drv,
        execution_profile="web_local",
        installed_models=["nomic-embed-text:latest", "qwen2.5-coder:14b"],
    )
    assert dec is not None
    assert dec.decided_by == "semantic-embed"
    assert dec.target_tier == 5
    assert dec.needs_assets is True
    assert cache_file.is_file()

    # Second router reading cache from disk must NOT re-embed all 6 clusters
    calls_before = len(embed_calls)
    sr2 = SemanticEmbeddingRouter(embed_model="nomic-embed-text", cache_path=cache_file)
    dec2 = await sr2.classify(
        "Нужен дашборд с формой и новой кнопкой",
        ollama_driver=drv,
        execution_profile="web_local",
        installed_models=["nomic-embed-text:latest"],
    )
    assert dec2 is not None
    assert dec2.target_tier == 2
    assert len(embed_calls) - calls_before == 1

    # Narrow margin must return None (falls back cleanly)
    dec_ambig = await sr2.classify(
        "Что-то непонятное без явных маркеров",
        ollama_driver=drv,
        execution_profile="web_local",
        installed_models=["nomic-embed-text:latest"],
    )
    assert dec_ambig is None


@pytest.mark.asyncio
async def test_local_micro_llm_router_and_cheap_first_escalation():
    router = AdaptivePreTier0Router()
    fake_ol = MagicMock()
    fake_ol.list_models = AsyncMock(return_value=["gemma3:1b", "qwen2.5-coder:14b"])
    fake_ol.embed = AsyncMock(return_value=None)
    fake_ol.classify_json = AsyncMock(
        return_value={"task_class": "routine", "target_tier": 1, "confidence": 0.91, "needs_assets": False}
    )

    cloud_calls = []

    async def _cloud_fn(p):
        cloud_calls.append(p)
        return {"source": "gemini-decision-1", "target_tier": 1}

    # Ambiguous text (<0.78 heuristic) triggers LocalMicroLLMRouter and clamps routine->Tier 4 instead of Tier 1
    dec = await router.classify(
        "Переложи логику маппинга полей в чистую вспомогательную функцию для стабильности",
        execution_profile="web_local",
        ollama_driver=fake_ol,
        cloud_tier0_fn=_cloud_fn,
    )
    assert dec.decided_by == "local-router"
    assert dec.target_tier == 4
    assert cloud_calls == []


@pytest.mark.asyncio
async def test_web_only_zero_requests_to_11434_with_pre_tier0_and_circuit_breaker(tmp_path):
    """In web_only, Pre-Tier 0 + Semantic Router + Circuit Breaker must make ZERO HTTP calls to :11434."""
    http_urls = []

    class _TrapClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return None

        async def get(self, url, *args, **kwargs):
            http_urls.append(str(url))
            raise AssertionError(f"Unexpected HTTP GET to {url} in web_only!")

        async def post(self, url, *args, **kwargs):
            http_urls.append(str(url))
            raise AssertionError(f"Unexpected HTTP POST to {url} in web_only!")

    local_mesh = QuotaMesh(state_path=tmp_path / "quota_state.json")
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_ONLY, cross_provider_fallback=False)
    orch.ollama = OllamaDriver(base_url="http://127.0.0.1:11434")
    orch._last_route_meta = {}
    orch._detect_provider = lambda m: "gemini"
    orch._is_auto_routing_mode = lambda: True

    called_models = []

    async def _fake_query(prompt, model_id, req_id="", **kwargs):
        called_models.append(model_id)
        return "ok"

    orch.query = _fake_query
    snap = (
        ModelCard(id="gemini-4-neon", owned_by="zero-copy-agent:gemini"),
        ModelCard(id="gemini-4-hydrogen", owned_by="zero-copy-agent:gemini"),
        ModelCard(id="qwen2.5-coder:14b", owned_by="zero-copy-agent:ollama"),
    )

    with patch("core.drivers.ollama.httpx.AsyncClient", _TrapClient), \
         patch("core.mesh.mesh", local_mesh):
        assert await orch.ollama.embed("test", policy=orch.execution_policy) is None
        assert await orch.ollama.classify_json("test", model="gemma3:1b", policy=orch.execution_policy) is None

        res = await orch.route("Помоги переструктурировать модуль отчётов", profile="fast", snapshot=snap)
        assert res["status"] == "ok"
        assert res["model"].startswith("gemini-")
        assert res["route_stage"] in ("heuristic", "policy")
        assert http_urls == []


def test_channel_health_scoring_circuit_breaker_lifecycle_and_persistence(tmp_path):
    state_file = tmp_path / "quota_state.json"
    m = QuotaMesh(state_path=state_file)
    base_t = 1_800_000_000.0

    # 1. CLOSED -> 3 consecutive failures -> OPEN
    key = "aistudio-web:gemini-4-neon"
    assert m.evaluate_circuit_breaker(key, now_ts=base_t) == (True, "CLOSED")
    m.record_channel_call("aistudio-web", model="gemini-4-neon", success=False, latency_ms=2500, error="timeout", now_ts=base_t)
    m.record_channel_call("aistudio-web", model="gemini-4-neon", success=False, latency_ms=3000, error="timeout", now_ts=base_t + 1)
    assert m.evaluate_circuit_breaker(key, now_ts=base_t + 1) == (True, "CLOSED")
    m.record_channel_call(
        "aistudio-web", model="gemini-4-neon", success=False, latency_ms=3500, error="429", base_cooldown_sec=60.0, now_ts=base_t + 2
    )
    assert m.evaluate_circuit_breaker(key, now_ts=base_t + 10) == (False, "OPEN")

    # Ranking skips OPEN gemini-4-neon and prefers healthy fallback gemini-4-hydrogen (without touching BLOCKED_PAID_MODELS)
    m.record_channel_call("aistudio-web", model="gemini-4-hydrogen", success=True, latency_ms=900, now_ts=base_t + 5)
    m.record_parse_outcome("aistudio-web", "gemini-4-hydrogen", clean_parse=True)
    ranked = m.rank_candidates_by_health(
        ["gemini-4-neon", "gemini-4-carbon", "gemini-4-hydrogen"],
        channel="aistudio-web",
        now_ts=base_t + 10,
    )
    assert "gemini-4-carbon" not in ranked
    assert ranked[0] == "gemini-4-hydrogen"

    # 2. Persistence across QuotaMesh restarts keeps OPEN state and rolling metrics
    m_restarted = QuotaMesh(state_path=state_file)
    assert m_restarted.evaluate_circuit_breaker(key, now_ts=base_t + 20) == (False, "OPEN")
    snap = m_restarted.get_channel_health_snapshot(now_ts=base_t + 20)
    assert snap[key]["cb_state"] == "OPEN"
    assert snap[key]["health_score"] == 0.0
    assert snap["aistudio-web:gemini-4-hydrogen"]["parse_rate"] == 100.0

    # 3. After cooldown expires: OPEN -> HALF_OPEN allowing ONLY single probe
    allowed1, st1 = m_restarted.evaluate_circuit_breaker(key, acquire_probe=True, now_ts=base_t + 70)
    assert (allowed1, st1) == (True, "HALF_OPEN")
    allowed2, st2 = m_restarted.evaluate_circuit_breaker(key, acquire_probe=True, now_ts=base_t + 71)
    assert (allowed2, st2) == (False, "HALF_OPEN")

    # 4. Probe failure re-opens with backoff; probe success restores CLOSED
    m_restarted.record_channel_call(
        "aistudio-web", model="gemini-4-neon", success=False, latency_ms=4000, error="probe fail", base_cooldown_sec=60.0, now_ts=base_t + 72
    )
    assert m_restarted.evaluate_circuit_breaker(key, now_ts=base_t + 100) == (False, "OPEN")
    m_restarted.evaluate_circuit_breaker(key, acquire_probe=True, now_ts=base_t + 250)
    m_restarted.record_channel_call("aistudio-web", model="gemini-4-neon", success=True, latency_ms=800, now_ts=base_t + 251)
    assert m_restarted.evaluate_circuit_breaker(key, now_ts=base_t + 252) == (True, "CLOSED")

    # 5. Tier 1 resolve_tier in auto_health_rank never drops below Tier 2 and blocks paid models
    pm = TierPolicyManager()
    with patch("core.mesh.mesh", m_restarted):
        m_restarted.record_channel_call(
            "aistudio-web", model="gemini-4-neon", success=False, trip_immediately=True, base_cooldown_sec=300.0, now_ts=base_t + 300
        )
        dec = pm.resolve_tier(1, execution_profile="web_only", aistudio_available=True, auto_health_rank=True)
        assert dec.model in ("gemini-4-hydrogen", "gemini-4-argon", "gemini-4-neon")
        assert dec.model != "gemini-4-carbon"

    # 6. Manual CB reset restores CLOSED immediately
    reset_cnt = m_restarted.reset_circuit_breaker("aistudio-web:gemini-4-neon")
    assert reset_cnt >= 1
    assert m_restarted.evaluate_circuit_breaker(key, now_ts=base_t + 301) == (True, "CLOSED")


def test_v14_observability_endpoints_and_version(tmp_path):
    from core.adaptive_router import adaptive_pre_tier0
    from core.mesh import mesh as global_mesh

    assert __version__ == "1.6.1"
    saved_pools = dict(global_mesh._pools)
    saved_web_pools = dict(global_mesh._web_pools)
    saved_health = dict(global_mesh._channel_health)
    try:
        import main as main_mod
        local_mesh = QuotaMesh(state_path=tmp_path / "quota_state.json")
        local_mesh.record_channel_call(
            "google:aistudio", model="gemini-4-neon", success=False, trip_immediately=True, error="429", base_cooldown_sec=120.0
        )
        local_mesh.record_parse_outcome("google:aistudio", "gemini-4-neon", clean_parse=True)
        adaptive_pre_tier0.clear_history()

        with patch("core.mesh.mesh", local_mesh), patch.object(main_mod, "mesh", local_mesh):
            client = TestClient(main_mod.app)
            ws = client.get("/api/web-sessions")
            assert ws.status_code == 200
            ws_json = ws.json()
            assert "channel_health" in ws_json
            assert "routing_decisions" in ws_json
            assert ws_json["channel_health"]["google:aistudio:gemini-4-neon"]["cb_state"] == "OPEN"

            keys_res = client.get("/v1/providers/keys")
            assert keys_res.status_code == 200
            assert "channel_health" in keys_res.json()

            reset_res = client.post("/api/web-sessions/circuit-breaker/reset", json={"channel": "google:aistudio"})
            assert reset_res.status_code == 200
            r_json = reset_res.json()
            assert r_json["reset_count"] >= 1
            assert r_json["channel_health"]["google:aistudio:gemini-4-neon"]["cb_state"] == "CLOSED"
    finally:
        global_mesh._pools = saved_pools
        global_mesh._web_pools = saved_web_pools
        global_mesh._channel_health = saved_health
