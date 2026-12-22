"""Unit tests for zero-copy-agent v1.5.2: Ollama /api/ps placement diagnostics & local_llm profiles."""
from __future__ import annotations

import asyncio
import json
import os
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.browser_session import WebSessionInspector
from core.config import (
    DEFAULT_ECO_NUM_CTX,
    config,
    load_config,
    normalize_local_llm_eco_num_ctx,
    normalize_local_llm_profile,
    save_config,
)
from core.drivers.ollama import (
    OllamaDriver,
    analyze_ollama_ps_placement,
    detect_memory_architecture,
)
from core.log_collector import LogRingBuffer, fetch_ollama_runtime_status
from core.ui_api import ui_router
from core.version import __version__


@pytest.fixture()
def isolated_local_llm_env(tmp_path, monkeypatch):
    """Isolates ZCA_DATA_DIR and restores global config state after each test."""
    data_dir = tmp_path / "zca_data"
    data_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("ZCA_DATA_DIR", str(data_dir))
    monkeypatch.delenv("ZCA_OLLAMA_NUM_CTX", raising=False)

    saved_exec_enabled = config.execution.local_llm_enabled
    saved_pol_enabled = config.policies.local_llm_enabled
    saved_exec_prof = config.execution.local_llm_profile
    saved_pol_prof = config.policies.local_llm_profile
    saved_exec_ctx = config.execution.local_llm_eco_num_ctx
    saved_pol_ctx = config.policies.local_llm_eco_num_ctx
    saved_exec_mode = config.execution.profile
    saved_port = config.server.port
    try:
        yield data_dir
    finally:
        config.execution.local_llm_enabled = saved_exec_enabled
        config.policies.local_llm_enabled = saved_pol_enabled
        config.execution.local_llm_profile = saved_exec_prof
        config.policies.local_llm_profile = saved_pol_prof
        config.execution.local_llm_eco_num_ctx = saved_exec_ctx
        config.policies.local_llm_eco_num_ctx = saved_pol_ctx
        config.execution.profile = saved_exec_mode
        config.server.port = saved_port


def test_version_is_1_5_2():
    assert __version__ == "1.6.1"


def test_analyze_ollama_ps_placement_modes():
    # 1. 100% VRAM
    ps_gpu = {"models": [{"name": "qwen2.5-coder:14b", "size": 9_000_000_000, "size_vram": 9_000_000_000}]}
    res_gpu = analyze_ollama_ps_placement(
        ps_gpu,
        "qwen2.5-coder:14b",
        profile="performance",
        tok_per_sec=45.0,
        system="Windows",
        machine="AMD64",
    )
    assert res_gpu["available"] is True
    assert res_gpu["placement"] == "gpu"
    assert res_gpu["status_label"] == "GPU (100% VRAM)"
    assert res_gpu["vram_ratio"] == 100.0
    assert res_gpu["ram_ratio"] == 0.0
    assert res_gpu["hint"] is None

    # 2. Partial offload < 50% VRAM in performance -> hint triggered
    ps_hybrid_low = {"models": [{"name": "qwen2.5-coder:14b", "size": 10_000, "size_vram": 4_000}]}
    res_hyb_perf = analyze_ollama_ps_placement(
        ps_hybrid_low,
        "ollama/qwen2.5-coder:14b",
        profile="performance",
        tok_per_sec=6.4,
        system="Linux",
        machine="x86_64",
    )
    assert res_hyb_perf["placement"] == "hybrid"
    assert res_hyb_perf["status_label"] == "HYBRID (40% VRAM / 60% RAM)"
    assert res_hyb_perf["vram_ratio"] == 40.0
    assert res_hyb_perf["ram_ratio"] == 60.0
    assert res_hyb_perf["hint"] is not None
    assert "VRAM: 40%" in res_hyb_perf["hint"]
    assert "num_ctx" in res_hyb_perf["hint"]

    # 3. Same partial offload in eco / auto -> no nagging warning
    res_hyb_eco = analyze_ollama_ps_placement(
        ps_hybrid_low,
        "qwen2.5-coder:14b",
        profile="eco",
        tok_per_sec=4.2,
        system="Windows",
        machine="AMD64",
    )
    assert res_hyb_eco["status_label"] == "HYBRID (40% VRAM / 60% RAM)"
    assert res_hyb_eco["hint"] is None

    res_hyb_auto = analyze_ollama_ps_placement(
        ps_hybrid_low,
        "qwen2.5-coder:14b",
        profile="auto",
        tok_per_sec=4.2,
        system="Windows",
        machine="AMD64",
    )
    assert res_hyb_auto["hint"] is None

    # 4. Partial offload >= 50% VRAM and fast -> no hint even in performance
    ps_hybrid_high = {"models": [{"name": "qwen2.5-coder:14b", "size": 10_000, "size_vram": 7_000}]}
    res_hyb_ok = analyze_ollama_ps_placement(
        ps_hybrid_high,
        "qwen2.5-coder:14b",
        profile="performance",
        tok_per_sec=28.0,
        system="Windows",
        machine="AMD64",
    )
    assert res_hyb_ok["status_label"] == "HYBRID (70% VRAM / 30% RAM)"
    assert res_hyb_ok["hint"] is None

    # 5. 0% VRAM -> CPU / iGPU
    ps_cpu = {"models": [{"name": "qwen2.5-coder:14b", "size": 9_000, "size_vram": 0}]}
    res_cpu = analyze_ollama_ps_placement(
        ps_cpu,
        "qwen2.5-coder:14b",
        profile="performance",
        system="Windows",
        machine="AMD64",
    )
    assert res_cpu["placement"] == "cpu_igpu"
    assert res_cpu["status_label"] == "CPU / iGPU (0% VRAM)"
    assert res_cpu["vram_ratio"] == 0.0
    assert res_cpu["hint"] is not None
    assert "CPU/RAM" in res_cpu["hint"]

    # 6. Slow tok/s (<10) in performance triggers hint even when VRAM is 70%
    res_slow = analyze_ollama_ps_placement(
        ps_hybrid_high,
        "qwen2.5-coder:14b",
        profile="performance",
        tok_per_sec=4.1,
        system="Windows",
        machine="AMD64",
    )
    assert res_slow["hint"] is not None
    assert "4.1 tok/s" in res_slow["hint"]


def test_darwin_arm64_unified_memory_no_false_vram_warning():
    arch_mac = detect_memory_architecture(system="Darwin", machine="arm64")
    assert arch_mac["unified_memory"] is True
    assert arch_mac["memory_mode"] == "unified_memory"

    arch_win = detect_memory_architecture(system="Windows", machine="AMD64")
    assert arch_win["unified_memory"] is False

    ps_zero_vram = {"models": [{"name": "qwen2.5-coder:14b", "size": 9_000_000_000, "size_vram": 0}]}
    res = analyze_ollama_ps_placement(
        ps_zero_vram,
        "qwen2.5-coder:14b",
        profile="performance",
        tok_per_sec=8.0,
        system="Darwin",
        machine="arm64",
    )
    assert res["unified_memory"] is True
    assert res["placement"] == "unified_memory"
    assert res["status_label"] == "Unified Memory"
    assert res["hint"] is None


def test_inspect_model_placement_unavailable_fallback():
    async def _run():
        drv = OllamaDriver(base_url="http://127.0.0.1:11434")

        async def _mock_get(self, url, **kw):
            raise httpx.ConnectError("connection refused")

        with patch.object(httpx.AsyncClient, "get", _mock_get):
            info = await drv.inspect_model_placement("qwen2.5-coder:14b", timeout=0.5, profile="performance")
        assert info["available"] is False
        assert info["placement"] == "unavailable"
        assert info["status_label"] == "Недоступно"
        assert drv.last_placement_info == info

    asyncio.run(_run())


def test_ollama_profiles_options_semaphore_and_no_env_mutation(isolated_local_llm_env, monkeypatch):
    before_cuda = os.environ.get("CUDA_VISIBLE_DEVICES")
    drv = OllamaDriver()

    # eco -> default 4096 and custom eco_num_ctx, single-concurrency semaphore
    config.execution.local_llm_profile = "eco"
    config.policies.local_llm_profile = "eco"
    config.execution.local_llm_eco_num_ctx = DEFAULT_ECO_NUM_CTX
    opts_eco = OllamaDriver._build_ollama_options(model="qwen2.5-coder:14b")
    assert opts_eco["num_ctx"] == 4096
    assert drv._get_effective_semaphore() is drv._eco_semaphore

    config.execution.local_llm_eco_num_ctx = 2048
    config.policies.local_llm_eco_num_ctx = 2048
    opts_eco_custom = OllamaDriver._build_ollama_options(model="qwen2.5-coder:14b")
    assert opts_eco_custom["num_ctx"] == 2048

    # performance -> 8192
    config.execution.local_llm_profile = "performance"
    config.policies.local_llm_profile = "performance"
    opts_perf = OllamaDriver._build_ollama_options(model="qwen2.5-coder:14b")
    assert opts_perf["num_ctx"] == 8192
    assert drv._get_effective_semaphore() is drv._semaphore

    # auto -> preserves standard behavior (8192 or ZCA_OLLAMA_NUM_CTX)
    config.execution.local_llm_profile = "auto"
    config.policies.local_llm_profile = "auto"
    opts_auto = OllamaDriver._build_ollama_options(model="qwen2.5-coder:14b")
    assert opts_auto["num_ctx"] == 8192
    monkeypatch.setenv("ZCA_OLLAMA_NUM_CTX", "12288")
    opts_auto_env = OllamaDriver._build_ollama_options(model="qwen2.5-coder:14b")
    assert opts_auto_env["num_ctx"] == 12288

    assert os.environ.get("CUDA_VISIBLE_DEVICES") == before_cuda


def test_local_llm_profile_persistence_in_data_dir(isolated_local_llm_env):
    data_dir = isolated_local_llm_env
    assert normalize_local_llm_profile("ECO") == "eco"
    assert normalize_local_llm_profile("invalid") == "auto"
    assert normalize_local_llm_eco_num_ctx(100) == 512
    assert normalize_local_llm_eco_num_ctx("2048") == 2048

    for prof, ctx_val in (("eco", 2048), ("performance", 4096), ("auto", 4096)):
        config.execution.local_llm_profile = prof
        config.policies.local_llm_profile = prof
        config.execution.local_llm_eco_num_ctx = ctx_val
        config.policies.local_llm_eco_num_ctx = ctx_val
        assert save_config(config) is True

        us_path = data_dir / "user_settings.json"
        assert us_path.is_file()
        saved = json.loads(us_path.read_text(encoding="utf-8"))
        assert saved["local_llm"]["profile"] == prof
        assert saved["local_llm"]["eco_num_ctx"] == ctx_val

        # Reset in-memory and reload from Data Dir
        config.execution.local_llm_profile = "auto"
        config.policies.local_llm_profile = "auto"
        reloaded = load_config()
        assert reloaded.execution.local_llm_profile == prof
        assert reloaded.policies.local_llm_profile == prof
        assert reloaded.execution.local_llm_eco_num_ctx == ctx_val


def test_ui_api_local_llm_profile_and_placement_endpoints(isolated_local_llm_env):
    app = FastAPI()
    app.include_router(ui_router)
    app.state.orchestrator = SimpleNamespace(
        ollama=SimpleNamespace(
            base_url="http://127.0.0.1:11434",
            last_placement_info={
                "available": True,
                "model": "qwen2.5-coder:14b",
                "placement": "hybrid",
                "status_label": "HYBRID (40% VRAM / 60% RAM)",
                "vram_ratio": 40.0,
                "hint": "Проверьте размер контекста (num_ctx)",
            },
        )
    )
    client = TestClient(app)

    # Invalid profile returns valid JSON error without 500
    r_bad = client.post("/v1/ui/local-llm/profile", json={"profile": "turbo"})
    assert r_bad.status_code == 200
    assert r_bad.json()["ok"] is False

    # Valid eco profile persists to Data Dir and reflects in /v1/ui/settings
    r_eco = client.post("/v1/ui/local-llm/profile", json={"profile": "eco", "eco_num_ctx": 3072})
    assert r_eco.status_code == 200
    d_eco = r_eco.json()
    assert d_eco["ok"] is True
    assert d_eco["local_llm_profile"] == "eco"
    assert d_eco["local_llm_eco_num_ctx"] == 3072
    assert d_eco["persisted"] is True

    r_get = client.get("/v1/ui/settings")
    assert r_get.status_code == 200
    assert r_get.json()["local_llm_profile"] == "eco"
    assert r_get.json()["local_llm_eco_num_ctx"] == 3072

    # Switch to performance via /v1/ui/settings
    r_post_set = client.post("/v1/ui/settings", json={"local_llm_profile": "performance"})
    assert r_post_set.status_code == 200
    assert r_post_set.json()["local_llm_profile"] == "performance"

    # Placement & status endpoints expose enriched /api/ps telemetry
    mock_runtime = {
        "online": True,
        "base_url": "http://127.0.0.1:11434",
        "loaded_models": [
            {
                "name": "qwen2.5-coder:14b",
                "size": 10000,
                "size_vram": 4000,
                "vram_ratio": 40.0,
                "ram_ratio": 60.0,
                "placement": "hybrid",
                "status_label": "HYBRID (40% VRAM / 60% RAM)",
                "unified_memory": False,
                "hint": "Проверьте num_ctx",
            }
        ],
        "installed_models": ["qwen2.5-coder:14b"],
        "vram_active": True,
        "local_llm_profile": "performance",
        "memory_architecture": {"system": "Windows", "machine": "AMD64", "unified_memory": False, "memory_mode": "discrete_or_shared"},
        "placement": {
            "name": "qwen2.5-coder:14b",
            "placement": "hybrid",
            "status_label": "HYBRID (40% VRAM / 60% RAM)",
            "vram_ratio": 40.0,
            "hint": "Проверьте num_ctx",
        },
        "placement_hint": "Проверьте num_ctx",
    }
    from core.hardware import HardwareProfile

    mock_hw = HardwareProfile(
        gpu_name="NVIDIA GeForce RTX 4070",
        gpu_vendor="nvidia",
        vram_gb=12.0,
        total_ram_gb=32.0,
        ollama_online=True,
        ollama_models=["qwen2.5-coder:14b"],
    )
    with patch("core.log_collector.fetch_ollama_runtime_status", new=AsyncMock(return_value=mock_runtime)), patch(
        "core.hardware.get_hardware_profile", return_value=mock_hw
    ):
        r_pl = client.get("/v1/ui/local-llm/placement")
        assert r_pl.status_code == 200
        assert r_pl.json()["placement"]["status_label"] == "HYBRID (40% VRAM / 60% RAM)"

        r_st = client.get("/v1/ui/status")
        assert r_st.status_code == 200
        st = r_st.json()
        assert st["local_llm_profile"] == "performance"
        assert st["ollama"]["placement"]["status_label"] == "HYBRID (40% VRAM / 60% RAM)"
        assert st["ollama"]["placement_hint"] == "Проверьте num_ctx"


def test_structured_logs_and_session_inspector_placement_telemetry(isolated_local_llm_env):
    data_dir = isolated_local_llm_env
    buf = LogRingBuffer(storage_path=data_dir / "zca_logs.jsonl", auto_load=True)
    meta = {
        "model": "qwen2.5-coder:14b",
        "vram_placement": "hybrid",
        "vram_placement_label": "HYBRID (40% VRAM / 60% RAM)",
        "vram_ratio": 40.0,
        "local_llm_profile": "performance",
    }
    buf.append(source="local_llm", level="INFO", message="placement check", meta=meta)
    buf_reloaded = LogRingBuffer(storage_path=data_dir / "zca_logs.jsonl", auto_load=True)
    rows = buf_reloaded.query(source="local_llm")
    assert rows and rows[-1]["meta"]["vram_placement_label"] == "HYBRID (40% VRAM / 60% RAM)"

    insp = WebSessionInspector(max_entries=10)
    insp.record_start(
        "ol-test-1",
        account="ollama",
        model="qwen2.5-coder:14b",
        prompt_text="hello",
        stage="local_gpu",
        channel="Local GPU",
        contour="local:ollama",
    )
    insp.record_finish(
        "ol-test-1",
        status="done",
        duration_ms=250,
        response_text="ok",
        tokens=25,
        metadata={
            "vram_placement": "gpu",
            "vram_placement_label": "GPU (100% VRAM)",
            "vram_ratio": 100.0,
            "tok_per_sec": 55.2,
            "local_llm_profile": "performance",
        },
    )
    previews = insp.list_previews(limit=5)
    assert previews[0]["vram_placement"] == "gpu"
    assert previews[0]["vram_placement_label"] == "GPU (100% VRAM)"
    assert previews[0]["tok_per_sec"] == 55.2


def test_ollama_send_prompt_records_placement_and_hint(isolated_local_llm_env):
    async def _run():
        config.execution.local_llm_profile = "performance"
        config.policies.local_llm_profile = "performance"
        drv = OllamaDriver(base_url="http://127.0.0.1:11434")

        async def _mock_post(self, url, **kw):
            req = httpx.Request("POST", url)
            return httpx.Response(
                200,
                request=req,
                json={
                    "message": {"content": "def ok():\n    return 1"},
                    "eval_count": 20,
                    "eval_duration": 4_000_000_000,  # 5.0 tok/s
                },
            )

        async def _mock_get(self, url, **kw):
            req = httpx.Request("GET", url)
            if url.endswith("/api/ps"):
                return httpx.Response(
                    200,
                    request=req,
                    json={"models": [{"name": "qwen2.5-coder:14b", "size": 1000, "size_vram": 250}]},
                )
            return httpx.Response(404, request=req)

        with patch.object(httpx.AsyncClient, "post", _mock_post), patch.object(
            httpx.AsyncClient, "get", _mock_get
        ), patch("core.drivers.ollama.detect_memory_architecture", return_value={
            "system": "Windows", "machine": "AMD64", "unified_memory": False, "memory_mode": "discrete_or_shared"
        }):
            out = await drv.send_prompt("write func", model="qwen2.5-coder:14b")
        assert "def ok()" in out
        assert drv.last_placement_info is not None
        assert drv.last_placement_info["status_label"] == "HYBRID (25% VRAM / 75% RAM)"
        assert drv.last_placement_info["tok_per_sec"] == 5.0
        assert drv.last_placement_info["hint"] is not None

    asyncio.run(_run())


def test_fetch_ollama_runtime_status_enriches_loaded_models(isolated_local_llm_env):
    async def _run():
        config.execution.local_llm_enabled = True
        config.policies.local_llm_enabled = True
        config.execution.local_llm_profile = "performance"
        config.policies.local_llm_profile = "performance"

        async def _mock_get(self, url, **kw):
            req = httpx.Request("GET", url)
            if url.endswith("/api/ps"):
                return httpx.Response(
                    200,
                    request=req,
                    json={"models": [{"name": "qwen2.5-coder:14b", "size": 1000, "size_vram": 0}]},
                )
            if url.endswith("/api/tags"):
                return httpx.Response(200, request=req, json={"models": [{"name": "qwen2.5-coder:14b"}]})
            return httpx.Response(404, request=req)

        with patch.object(httpx.AsyncClient, "get", _mock_get), patch(
            "core.drivers.ollama.detect_memory_architecture",
            return_value={"system": "Windows", "machine": "AMD64", "unified_memory": False, "memory_mode": "discrete_or_shared"},
        ):
            st = await fetch_ollama_runtime_status("http://127.0.0.1:11434")
        assert st["online"] is True
        assert st["loaded_models"][0]["status_label"] == "CPU / iGPU (0% VRAM)"
        assert st["placement_hint"] is not None

    asyncio.run(_run())
