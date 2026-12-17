"""Unit tests for v1.2.1-beta release fixes: fast decompose timeout, CDP reset, cooldown, thinking budget, and Model Probe."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from core.browser_launcher import BrowserLauncher, DetectedBrowser
from core.drivers.ollama import OllamaDriver
from core.mesh import QuotaMesh
from core.orchestrator import HybridOrchestrator
from core.pipeline import AutonomousPipeline
from core.version import __version__


def test_version_is_at_least_1_2_1():
    assert __version__ == "1.5.0"


def test_ollama_thinking_model_expands_token_budget():
    assert OllamaDriver.is_thinking_model("deepseek-r1:14b") is True
    assert OllamaDriver.is_thinking_model("qwen2.5-coder:14b") is False

    # Even if caller asks for max_tokens=128, deepseek-r1 gets >= 2048 so thinking doesn't leave content empty
    opts_r1 = OllamaDriver._build_ollama_options(model="deepseek-r1:14b", max_tokens=128)
    assert opts_r1["num_predict"] >= 2048
    assert opts_r1["num_ctx"] == 8192

    opts_qwen = OllamaDriver._build_ollama_options(model="qwen2.5-coder:14b", max_tokens=128)
    assert opts_qwen["num_predict"] == 128


def test_browser_launcher_lightweight_args_and_custom_extension(tmp_path: Path, monkeypatch):
    ext_dir = tmp_path / "my_ext"
    ext_dir.mkdir()
    monkeypatch.setenv("ZCA_CHROME_EXTENSION_DIR", str(ext_dir))

    bl = BrowserLauncher()
    fake_browser = DetectedBrowser(name="chrome", family="chromium", executable=Path("C:/chrome.exe"))
    args = bl.build_launch_args(fake_browser, headless=True, cdp_port=9222)

    assert "--disable-background-networking" in args
    assert "--disable-sync" in args
    assert "--remote-debugging-port=9222" in args
    assert f"--load-extension={ext_dir.resolve()}" in args


@pytest.mark.asyncio
async def test_decompose_timeout_resets_cdp_and_falls_back_fast(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("ZCA_DECOMPOSE_TIMEOUT_S", "0.08")
    reset_calls = []

    async def _fake_force_reset(engine_family: str = "chromium"):
        reset_calls.append(engine_family)
        return True

    monkeypatch.setattr("core.browser_launcher.browser_launcher.force_reset", _fake_force_reset)
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("core.drivers.gemini_decision._resolve_google_api_key", lambda: None)

    class _SlowArchOrch:
        async def get_available_models(self):
            return {"gemini-advanced", "gemini-3.8-flash", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            if req_id.endswith("-arch"):
                await asyncio.sleep(1.0)  # Exceeds ZCA_DECOMPOSE_TIMEOUT_S=0.08
                return "too late"
            if req_id.endswith("-arch-fb"):
                return json.dumps({
                    "compressed_spec": "Fallback spec",
                    "modules": [{"role": "core", "files": ["app.py"], "instructions": "write app"}],
                })
            if "-review" in req_id or "-final" in req_id:
                return json.dumps({"verdict": "APPROVE", "summary": "OK", "module_feedback": {}})
            return "```python:app.py\nOK = 1\n```"

    pipe = AutonomousPipeline(_SlowArchOrch())
    res = await pipe.run("Build app with fast fallback", workspace_dir=str(tmp_path))

    assert reset_calls == ["chromium"]
    assert res["status"] == "approved"
    assert (tmp_path / "app.py").is_file()


@pytest.mark.asyncio
async def test_three_tier_cascade_skips_cooled_down_web_bridge_and_resets_on_timeout(monkeypatch):
    from core import orchestrator as orch_mod

    from core.config import ExecutionPolicyConfig, ExecutionProfile
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.air_gapped = False
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.API_MIXED, cross_provider_fallback=True)

    fake_mesh = QuotaMesh()
    fake_mesh.sync_active_accounts([
        SimpleNamespace(
            id="gemini-web-primary",
            provider="gemini",
            auth_type="browser_session",
            api_key="",
            status="active",
            models=[SimpleNamespace(id="gemini-advanced", status="active")],
        ),
        SimpleNamespace(
            id="zca1",
            provider="gemini",
            auth_type="api_key",
            api_key="AIzaValidKey1",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[SimpleNamespace(id="gemini-3.8-flash", status="active")],
        ),
    ])
    monkeypatch.setattr(orch_mod, "mesh", fake_mesh)

    reset_calls = []
    monkeypatch.setattr("core.browser_launcher.browser_launcher.force_reset", lambda: _async_val_fn(reset_calls))
    monkeypatch.setenv("ZCA_CDP_STEP_TIMEOUT_S", "0.05")

    web_calls = 0
    orch.browser_engine = MagicMock()
    orch.browser_engine.is_ready = True

    async def _hung_web(prompt: str, model_id: str) -> str:
        nonlocal web_calls
        web_calls += 1
        await asyncio.sleep(1.0)
        return "never"

    orch.browser_engine.query = _hung_web

    async def _ok_api(provider: str, model_id: str, prompt: str, req_id: str = "") -> str:
        return "API OK"

    orch._query_api_provider = _ok_api

    # Call 1: web hangs -> resets CDP, puts gemini-web-primary in cooldown, falls back to API
    res1, used1 = await orch.query_three_tier_cascade("Step 1")
    assert res1 == "API OK"
    assert used1 == "gemini-3-flash-preview"
    assert web_calls == 1
    assert len(reset_calls) == 1

    # Call 2: gemini-web-primary is in cooldown -> MUST NOT call hung web bridge again!
    res2, used2 = await orch.query_three_tier_cascade("Step 2")
    assert res2 == "API OK"
    assert used2 == "gemini-3-flash-preview"
    assert web_calls == 1


def test_mesh_pool_health_accepts_aq_and_reports_invalid_tokens(tmp_path):
    qm = QuotaMesh(state_path=tmp_path / "quota_state.json")
    qm.sync_active_accounts([
        SimpleNamespace(
            id="zca6",
            provider="gemini",
            auth_type="api_key",
            api_key="your-api-key",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[SimpleNamespace(id="gemini-3.8-flash", status="active")],
        ),
        SimpleNamespace(
            id="zca1",
            provider="gemini",
            auth_type="api_key",
            api_key="AQ.Ab8RN6MockValidToken1",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[SimpleNamespace(id="gemini-3.8-flash", status="active")],
        ),
    ])
    health = qm.get_pool_health()
    assert health["api_pools"]["gemini"]["healthy"] == 1
    assert len(health["rejected_tokens"]) == 1
    assert health["rejected_tokens"][0]["account_id"] == "zca6"
    assert health["rejected_tokens"][0]["reason"] == "placeholder_key"
    statuses = {s["account_id"]: s for s in health["key_statuses"]}
    assert statuses["zca1"]["status"] == "healthy"
    assert statuses["zca6"]["status"] == "rejected"


def test_six_slot_api_pool_rotation_and_failover(tmp_path):
    qm = QuotaMesh(state_path=tmp_path / "quota_state.json")
    accounts = [
        SimpleNamespace(
            id=f"api{i}",
            provider=f"api{i}",
            auth_type="api_key",
            api_key=f"AQ.Ab8RN6MockSlotKey000{i}",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[SimpleNamespace(id="gemini-3-flash-preview", status="active")],
        )
        for i in range(1, 7)
    ]
    qm.sync_active_accounts(accounts)
    health = qm.get_pool_health()
    assert health["rejected_tokens"] == []
    assert health["api_pools"]["gemini"]["total"] == 6
    assert health["api_pools"]["gemini"]["healthy"] == 6

    picked_ids = [
        qm.get_active_key_state("api1" if i % 2 == 0 else "gemini", model_id="gemini-3-flash-preview").account_id
        for i in range(6)
    ]
    assert picked_ids == ["api1", "api2", "api3", "api4", "api5", "api6"]

    # Simulate 401 on api1 -> pool drops to 5 healthy and skips api1
    qm.record_failure("api1", "AQ.Ab8RN6MockSlotKey0001", status_code=401, model="gemini-3-flash-preview", response_text="Unauthorized")
    health_after = qm.get_pool_health()
    assert health_after["api_pools"]["gemini"]["healthy"] == 5
    assert health_after["api_pools"]["gemini"]["cooldown"] == 1
    statuses = {s["account_id"]: s for s in health_after["key_statuses"]}
    assert statuses["api1"]["status"] == "invalid_key"
    assert statuses["api1"]["state_class"] == "INVALID_KEY"
    assert statuses["api1"]["http_status"] == 401

    next_six = [
        qm.get_active_key_state("gemini", model_id="gemini-3-flash-preview").account_id
        for _ in range(5)
    ]
    assert "api1" not in next_six
    assert set(next_six) == {"api2", "api3", "api4", "api5", "api6"}


@pytest.mark.asyncio
async def test_model_probe_handles_ok_empty_timeout_skip_and_offline(monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from core import ui_api
    from core.model_probe import run_model_probe

    class _FakeProbeOrch:
        def __init__(self):
            self.ollama = MagicMock()
            self.ollama.is_authenticated = lambda: _async_val(True)
            self.ollama.list_models = lambda: _async_val(["qwen2.5-coder:14b", "deepseek-r1:14b", "nomic-embed-text:latest"])
            self.ollama.unload_model = lambda m: _async_val(True)
            self.ollama.send_prompt = self._ol_send

        async def _ol_send(self, prompt: str, model: str = ""):
            if "deepseek-r1" in model:
                return ""  # EMPTY
            return "sum(x * x for x in range(5))"

        async def get_available_models(self):
            return {"gemini-3.8-flash", "gemini-advanced"}

        async def query(self, prompt: str, model_id: str, **kwargs):
            if model_id == "gemini-advanced":
                await asyncio.sleep(1.0)
                return "late"
            return "sum(x * x for x in range(5))"

    report = await run_model_probe(orchestrator=_FakeProbeOrch(), timeout_s=0.08, include_ollama_direct=True)
    assert report["ok"] is True
    by_model = {(p["source"], p["model"]): p["status"] for p in report["probes"]}
    assert by_model[("ZCA", "gemini-3.8-flash")] == "OK"
    assert by_model[("ZCA", "gemini-advanced")] == "TIMEOUT"
    assert by_model[("Ollama Direct", "qwen2.5-coder:14b")] == "OK"
    assert by_model[("Ollama Direct", "deepseek-r1:14b")] == "EMPTY"
    assert by_model[("Ollama Direct", "nomic-embed-text:latest")] == "SKIP"

    # Offline safety: no orchestrator and offline Ollama -> OFFLINE, no crash
    monkeypatch.setattr("core.drivers.ollama.OllamaDriver.is_authenticated", lambda self: _async_val(False))
    offline_rep = await run_model_probe(orchestrator=None, timeout_s=0.05, include_ollama_direct=True)
    assert offline_rep["ok"] is True
    assert all(p["status"] == "OFFLINE" for p in offline_rep["probes"])

    app = FastAPI()
    app.include_router(ui_api.ui_router)
    app.state.orchestrator = _FakeProbeOrch()
    client = TestClient(app)
    r = client.get("/v1/ui/probe?timeout_s=0.08")
    assert r.status_code == 200
    assert r.json()["ok"] is True


def test_workspace_data_dir_isolation_and_clean_empty_start(tmp_path: Path, monkeypatch):
    from core.browser_session import BrowserSessionEngine
    from core.config import apply_workspace_dir_from_argv, get_config_path, get_data_dir, get_log_file_path
    from core.healer import ConfigHealer
    from core.storage import get_db_path

    empty_ws = tmp_path / "fresh_workspace"
    # Test both --data-dir and --workspace=
    res_dir = apply_workspace_dir_from_argv(["--workspace=" + str(empty_ws)])
    assert res_dir == empty_ws.resolve()
    assert empty_ws.is_dir()

    monkeypatch.setenv("ZCA_DATA_DIR", str(empty_ws))
    assert get_data_dir() == empty_ws.resolve()
    assert get_config_path() == empty_ws.resolve() / "config.yaml"
    assert get_log_file_path() == empty_ws.resolve() / "zero-copy-agent.log"
    assert get_db_path().parent == empty_ws.resolve()

    bl = BrowserLauncher()
    assert bl.get_profile_dir("chromium") == (empty_ws.resolve() / "browser_profile" / "chromium")

    bs = BrowserSessionEngine()
    assert bs.profile_dir == (empty_ws.resolve() / "browser_profile").resolve()

    qm = QuotaMesh()
    assert qm._state_path == empty_ws.resolve() / "quota_state.json"

    # Clean initialization in empty dir without copying global user sessions
    healer = ConfigHealer()
    assert healer.target_path == empty_ws.resolve() / "subscriptions.yaml"
    cfg, mods = healer.load_or_create()
    assert len(mods) >= 1
    assert cfg.accounts == []

    # CWD marker (.zca/ and zca.config.json) detection without ZCA_DATA_DIR
    monkeypatch.delenv("ZCA_DATA_DIR", raising=False)
    cwd_proj = tmp_path / "proj_with_marker"
    (cwd_proj / ".zca").mkdir(parents=True)
    monkeypatch.chdir(cwd_proj)
    assert get_data_dir() == (cwd_proj / ".zca").resolve()
    assert get_log_file_path() == (cwd_proj / ".zca").resolve() / "zero-copy-agent.log"

    cwd_proj2 = tmp_path / "proj_with_json"
    cwd_proj2.mkdir(parents=True)
    (cwd_proj2 / "zca.config.json").write_text("{}", encoding="utf-8")
    monkeypatch.chdir(cwd_proj2)
    assert get_data_dir() == cwd_proj2.resolve()

    # /api/health exposes active data_dir
    from fastapi.testclient import TestClient
    import main as main_mod

    monkeypatch.setattr(main_mod.orchestrator.ollama, "is_authenticated", lambda: _async_val(False))
    client = TestClient(main_mod.app)
    r_health = client.get("/api/health")
    assert r_health.status_code == 200
    assert r_health.json()["data_dir"] == str(cwd_proj2.resolve())

    # Local Ollama access remains intact
    ol = OllamaDriver()
    assert "127.0.0.1:11434" in ol.base_url


async def _async_val(v):
    return v


async def _async_val_fn(lst):
    lst.append(True)
    return True


def test_pipeline_router_excludes_dead_gemini_advanced_and_25_flash(monkeypatch):
    from core.pipeline import TIER_MODELS, resolve_tier_model

    for tier_list in TIER_MODELS.values():
        assert "gemini-advanced" not in tier_list
        assert "gemini-2.5-flash" not in tier_list
        assert "gemini-4-argon" not in tier_list

    monkeypatch.setattr("core.mesh.mesh.is_model_zero_quota_everywhere", lambda m: False)
    assert resolve_tier_model(2, available_models={"gemini-advanced", "gemini-2.5-flash", "gemini-4-neon"}) == "gemini-4-neon"
    assert resolve_tier_model(1, available_models={"gemini-advanced", "gemini-2.5-flash", "gemini-3-flash-preview"}) == "gemini-3-flash-preview"


@pytest.mark.asyncio
async def test_zero_quota_skips_6_key_retry_and_routes_to_bridge_or_3_flash(tmp_path, monkeypatch):
    from core.mesh import QuotaMesh
    from core.orchestrator import HybridOrchestrator
    from core.pipeline import resolve_tier_model
    import httpx

    qm = QuotaMesh(state_path=tmp_path / "quota_state.json")
    accounts = [
        SimpleNamespace(
            id=f"api{i}",
            provider=f"api{i}",
            auth_type="api_key",
            api_key=f"AQ.Ab8RN6MockFreeKey000{i}",
            protocol="gemini",
            base_url="https://generativelanguage.googleapis.com/v1beta",
            proxy="auto",
            status="active",
            models=[
                SimpleNamespace(id="gemini-4-neon", status="active"),
                SimpleNamespace(id="gemini-3-flash-preview", status="active"),
            ],
        )
        for i in range(1, 7)
    ]
    qm.sync_active_accounts(accounts)
    monkeypatch.setattr("core.orchestrator.mesh", qm)
    monkeypatch.setattr("core.mesh.mesh", qm)

    calls = []

    class _FakeResp:
        def __init__(self, status_code, text, json_data=None):
            self.status_code = status_code
            self.text = text
            self.headers = {}
            self._json = json_data or {}

        def json(self):
            return self._json

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            calls.append(url)
            return _FakeResp(
                429,
                '{"error":{"code":429,"message":"limit: 0, FreeTier"}}',
                {"error": {"code": 429, "message": "limit: 0, FreeTier"}},
            )

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.config = SimpleNamespace(max_api_key_attempts=6)

    with pytest.raises(RuntimeError):
        await orch._query_api_provider("gemini", "gemini-4-neon", "hi")

    # Should stop immediately after 1st key returns 0/0 Free Tier instead of hitting all 6 keys
    assert len(calls) == 1
    assert qm.is_model_zero_quota_everywhere("gemini-4-neon") is True

    # Without web session, resolve_tier_model skips zero_quota gemini-4-neon -> picks gemini-3-flash-preview
    assert resolve_tier_model(2, available_models={"gemini-4-neon", "gemini-3-flash-preview"}) == "gemini-3-flash-preview"

    # With healthy web session, gemini-4-neon remains usable via Chrome Bridge
    accounts.append(
        SimpleNamespace(
            id="gemini-web-primary",
            provider="gemini",
            auth_type="browser_session",
            api_key=None,
            status="active",
            models=[SimpleNamespace(id="gemini-4-neon", status="active")],
        )
    )
    qm.sync_active_accounts(accounts)
    assert resolve_tier_model(2, available_models={"gemini-4-neon", "gemini-3-flash-preview"}) == "gemini-4-neon"


@pytest.mark.asyncio
async def test_local_fallback_prefers_qwen_over_deepseek_and_keeps_alive(tmp_path, monkeypatch):
    from core.config import config as app_cfg, ExecutionProfile
    from core.drivers.ollama import OllamaDriver
    from core.orchestrator import HybridOrchestrator
    import httpx

    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_LOCAL)

    captured_payloads = []

    class _FakeOlResp:
        status_code = 200
        text = '{"message":{"content":"ok"}}'

        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": "ok"}}

    class _FakeOlClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            captured_payloads.append(json)
            return _FakeOlResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeOlClient)
    drv = OllamaDriver(base_url="http://127.0.0.1:11434")
    res = await drv.send_prompt("hello", model="ollama/qwen2.5-coder:14b")
    assert res == "ok"
    assert captured_payloads[0]["keep_alive"] == "10m"

    # Tier 3 local fallback in orchestrator skips deepseek-r1:14b when qwen2.5-coder:14b is present
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.air_gapped = True
    orch.browser_engine = None
    called_local = []

    class _StubOllama:
        async def list_models(self):
            return ["deepseek-r1:14b", "qwen2.5-coder:14b"]

        async def send_prompt(self, prompt, model=None):
            called_local.append(model)
            return "code_ok"

    orch.ollama = _StubOllama()
    out, used = await orch.query_three_tier_cascade("write code")
    assert out == "code_ok"
    assert used == "ollama/qwen2.5-coder:14b"
    assert called_local == ["qwen2.5-coder:14b"]


@pytest.mark.asyncio
async def test_model_probe_channel_timeouts_and_session_cache(monkeypatch):
    from core.model_probe import invalidate_probe_cache, run_model_probe

    invalidate_probe_cache()
    calls = []

    class _StubOrch:
        ollama = None

        async def get_available_models(self):
            return {"gemini-3-flash-preview", "gemini-4-argon"}

        async def query(self, prompt, model_id, **kwargs):
            calls.append(model_id)
            return "sum(x * x for x in range(5))"

    rep1 = await run_model_probe(_StubOrch(), api_timeout_s=7.0, bridge_timeout_s=22.0, include_ollama_direct=False)
    assert rep1["summary"]["ok"] >= 2
    first_count = len(calls)

    # Second call uses session cache without re-querying
    rep2 = await run_model_probe(_StubOrch(), api_timeout_s=7.0, bridge_timeout_s=22.0, include_ollama_direct=False)
    assert len(calls) == first_count
    by_m = {p["model"]: p for p in rep2["probes"]}
    assert by_m["gemini-3-flash-preview"]["channel"] == "api"
    assert by_m["gemini-4-argon"]["channel"] == "bridge"
