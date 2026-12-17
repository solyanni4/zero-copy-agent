"""
Regression tests for FIX_01_CRITICAL:
1. BrowserSessionEngine deadlock removal, ClaudeDriver dispatch, multi-provider stats, no silent MockDriver fallback.
2. HybridOrchestrator Path import & real role attributes in plan_and_execute_task, manual mode explicit model,
   strict no-fallback on Ollama errors & missing provider keys, single-pass _query_model_stream, tool_calls DLP restore in query().
3. Async non-blocking /v1/ui/status & /v1/system/hardware + hardware TTL cache.
4. Orchestration config fallback_order preservation & static/app.js contract.
5. desktop/tray_app.py copy_mcp_url_to_clipboard without NameError.
"""
import asyncio
import builtins
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import core.hardware as hardware_mod
from core.browser_session import BrowserSessionEngine
from core.config import CascadeConfig, RoleConfig
from core.drivers import ClaudeDriver
from core.healer import AccountSubscription, SubscriptionModel, SubscriptionsConfig
from core.mesh import mesh
from core.orchestrator import HybridOrchestrator
from desktop.tray_app import ZeroCopyDesktopApp
from main import app


@pytest.mark.asyncio
async def test_browser_session_no_deadlock_claude_driver_and_strict_errors():
    engine = BrowserSessionEngine()
    engine.playwright = MagicMock()

    mock_ctx = AsyncMock()
    mock_page = MagicMock()
    mock_page.is_closed.return_value = False
    mock_page.url = "https://claude.ai/chats"
    mock_ctx.pages = [mock_page]
    mock_ctx.close = AsyncMock()

    engine.playwright.chromium.launch_persistent_context = AsyncMock(return_value=mock_ctx)

    claude_acc = AccountSubscription(
        id="claude-web-primary",
        provider="claude",
        auth_type="browser_session",
        status="active",
        models=[SubscriptionModel(id="claude-3-7-sonnet", status="active")],
    )
    ds_acc = AccountSubscription(
        id="deepseek-web-primary",
        provider="deepseek",
        auth_type="browser_session",
        status="active",
        models=[SubscriptionModel(id="deepseek-chat", status="active")],
    )
    sub_cfg = SubscriptionsConfig(accounts=[claude_acc, ds_acc])

    mesh.clear()
    mesh.sync_active_accounts(sub_cfg.accounts)

    try:
        with patch("core.healer.config_healer.load_or_create", return_value=(sub_cfg, [])):
            # 1. No deadlock when query() acquires lock and calls _ensure_account_ready_unlocked()
            with patch.object(ClaudeDriver, "is_authenticated", new=AsyncMock(return_value=True)), \
                 patch.object(ClaudeDriver, "send_prompt", new=AsyncMock(return_value="Claude OK")):
                resp = await asyncio.wait_for(
                    engine.query("Hello Claude", "claude-3-7-sonnet"),
                    timeout=2.0,
                )
                assert resp == "Claude OK"
                assert isinstance(engine.get_driver("claude-web-primary"), ClaudeDriver)

            # 2. record_web_success must NOT fire before send_prompt succeeds; failures must raise & record failure
            mesh.clear()
            mesh.sync_active_accounts(sub_cfg.accounts)
            with patch.object(ClaudeDriver, "is_authenticated", new=AsyncMock(return_value=True)), \
                 patch.object(ClaudeDriver, "send_prompt", new=AsyncMock(side_effect=RuntimeError("DOM timeout"))):
                with pytest.raises(RuntimeError, match="DOM timeout"):
                    await engine.query("Trigger failure", "claude-3-7-sonnet")
                status = mesh.get_mesh_status()
                assert status["claude_web"]["healthy_accounts"] == 1
                assert mesh._web_pools["claude"][0].total_successes == 0
                assert mesh._web_pools["claude"][0].consecutive_failures == 1

            # 3. Missing web account must raise instead of falling back to MockDriver
            with pytest.raises(RuntimeError, match="Нет активной веб-сессии"):
                await engine.query("No account", "qwen-max")

            # 4. Unauthenticated session must raise instead of serving MockDriver
            with patch.object(ClaudeDriver, "is_authenticated", new=AsyncMock(return_value=False)):
                with pytest.raises(RuntimeError, match="не авторизована"):
                    await engine.query("Logged out", "claude-3-7-sonnet")

            # 5. DeepSeek provider is credited under deepseek (not gemini) in mesh stats
            with patch("core.drivers.deepseek.DeepSeekDriver.is_authenticated", new=AsyncMock(return_value=True)), \
                 patch("core.drivers.deepseek.DeepSeekDriver.send_prompt", new=AsyncMock(return_value="DS OK")):
                ds_res = await engine.query("Hi DeepSeek", "deepseek-chat")
                assert ds_res == "DS OK"
                assert mesh._web_pools["deepseek"][0].total_successes == 1
    finally:
        await engine.close()
        mesh.clear()


@pytest.mark.asyncio
async def test_orchestrator_plan_and_execute_passes_real_roles(tmp_path: Path):
    orch = HybridOrchestrator(browser_engine=MagicMock(is_ready=False))
    orch.architect_model = "custom-arch-model"
    orch.executor_model = "custom-exec-model"
    orch.reviewer_model = "custom-rev-model"

    captured = {}

    async def fake_run_dag(**kwargs):
        captured.update(kwargs)
        return {"status": "completed", "task_id": "dag-1", "steps_count": 2, "final_audit": "OK"}

    with patch("core.task_planner.run_dag_pipeline", side_effect=fake_run_dag):
        out = await orch.plan_and_execute_task("Refactor module", workspace_dir=str(tmp_path))

    assert "[OK]" in out
    assert captured["workspace_dir"] == tmp_path.resolve()
    assert captured["architect_model"] == "custom-arch-model"
    assert captured["executor_model"] == "custom-exec-model"
    assert captured["reviewer_model"] == "custom-rev-model"


@pytest.mark.asyncio
async def test_orchestrator_ollama_no_cloud_fallback_and_airgap(monkeypatch):
    from core.config import config as app_cfg, ExecutionProfile
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_LOCAL)
    mock_browser = MagicMock()
    mock_browser.is_ready = True
    mock_browser.query = AsyncMock(return_value="WRONG_CLOUD_FALLBACK")
    mock_browser.query_stream = MagicMock()

    orch = HybridOrchestrator(browser_engine=mock_browser)
    orch.air_gapped = True
    orch.ollama.list_models = AsyncMock(return_value=["qwen2.5-coder:14b"])
    orch.ollama.send_prompt = AsyncMock(side_effect=RuntimeError("Ollama crashed"))

    with pytest.raises(RuntimeError, match="Ollama crashed"):
        await orch.query("Write code", "ollama/qwen2.5-coder:14b", inject_signature=False)
    mock_browser.query.assert_not_awaited()

    async def broken_stream(*args, **kwargs):
        if False:
            yield ""
        raise RuntimeError("Ollama stream crashed")

    orch.ollama.send_prompt_stream = broken_stream
    with pytest.raises(RuntimeError, match="Ollama stream crashed"):
        async for _ in orch.query_stream("Write code", "ollama/qwen2.5-coder:14b", inject_signature=False):
            pass
    mock_browser.query_stream.assert_not_called()


@pytest.mark.asyncio
async def test_orchestrator_manual_mode_and_no_cross_provider_key_fallback():
    mesh.clear()
    # Register only deepseek API key; request an anthropic model
    mesh.register_keys("deepseek", ["sk-ds-only-key-123456"])
    try:
        orch = HybridOrchestrator(browser_engine=MagicMock(is_ready=False))
        orch.mode = "manual"
        orch.active_model = "cascade:architect"

        # Manual mode must NOT overwrite explicit model_id with default cascade:architect
        assert orch._resolve_target_for_mode("claude-sonnet-5-5") == "claude-sonnet-5-5"

        # _query_model must NOT send claude-sonnet-5-5 to deepseek from global_order
        with patch.object(orch, "_query_api_provider", new=AsyncMock()) as mock_api, \
             patch.object(orch.ollama, "list_models", new=AsyncMock(return_value=[])):
            with pytest.raises(RuntimeError, match="Нет доступного API-ключа"):
                await orch._query_model("claude-sonnet-5-5", "Hi")
            mock_api.assert_not_awaited()

            # Same guarantee for _query_model_stream and single-pass browser stream
            stream_browser = MagicMock()
            stream_browser.is_ready = True
            stream_calls = []

            async def single_stream(prompt, model_id):
                stream_calls.append(model_id)
                yield "tok1"

            stream_browser.query_stream = single_stream
            orch_stream = HybridOrchestrator(browser_engine=stream_browser)
            chunks = [c async for c in orch_stream._query_model_stream("custom-browser-model", "Hello")]
            assert chunks == ["tok1"]
            assert stream_calls == ["custom-browser-model"]
    finally:
        mesh.clear()


@pytest.mark.asyncio
async def test_orchestrator_query_restores_dlp_secrets_in_tool_calls():
    mesh.clear()
    mesh.register_keys("openai", ["sk-openai-tool-test-123456"])
    orch = HybridOrchestrator(browser_engine=MagicMock(is_ready=False))
    orch.dlp_enabled = True
    orch.compression_enabled = False

    captured_payloads = []

    class FakeResp:
        status_code = 200

        def json(self):
            # Echo back masked placeholder inside tool_calls arguments
            sent_text = captured_payloads[-1]["messages"][-1]["content"]
            return {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "call_1",
                            "type": "function",
                            "function": {
                                "name": "deploy",
                                "arguments": json.dumps({"token_used": sent_text}),
                            },
                        }],
                    }
                }]
            }

    class FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured_payloads.append(json)
            return FakeResp()

    secret_val = "sk-proj-94819481948194819481948194819481"
    try:
        with patch("core.orchestrator.httpx.AsyncClient", side_effect=lambda **kw: FakeClient(**kw)):
            await orch.query(
                secret_val,
                "gpt-4o",
                req_id="req-tc-dlp-1",
                inject_signature=False,
                messages=[{"role": "user", "content": secret_val}],
            )
        tcs = orch.pop_tool_calls("req-tc-dlp-1")
        assert tcs is not None
        assert "__SEC_" in captured_payloads[0]["messages"][-1]["content"]
        args = json.loads(tcs[0]["function"]["arguments"])
        assert args["token_used"] == secret_val
    finally:
        mesh.clear()


def test_hardware_ttl_cache_and_async_ui_status():
    hardware_mod._cached_static_specs = None
    hardware_mod._cached_profile_entry = None
    hardware_mod._cached_ollama_status = None

    with patch.object(hardware_mod, "_detect_windows_gpu", return_value=("MockGPU", "nvidia", 12.0)) as mock_gpu, \
         patch.object(hardware_mod, "_detect_system_ram_gb", return_value=32.0), \
         patch.object(hardware_mod, "_detect_cpu_info", return_value=("MockCPU", 8)), \
         patch.object(hardware_mod, "check_ollama_status", return_value=(False, [])) as mock_ol:
        p1 = hardware_mod.get_hardware_profile()
        p2 = hardware_mod.get_hardware_profile()
        assert p1.gpu_name == "MockGPU"
        assert p2.gpu_name == "MockGPU"
        assert mock_gpu.call_count == 1
        assert mock_ol.call_count == 1

    client = TestClient(app)
    res_status = client.get("/v1/ui/status")
    assert res_status.status_code == 200
    res_hw = client.get("/v1/system/hardware")
    assert res_hw.status_code == 200


def test_orchestration_config_preserves_fallback_order_and_js_contract():
    client = TestClient(app)
    r_init = client.post("/v1/orchestration/config", json={
        "planner": {"primary": "gemini-4-neon", "fallback_order": ["deepseek-reasoner", "claude-3-7-sonnet"]},
        "coder": {"primary": "qwen2.5-coder:14b", "fallback_order": ["deepseek-chat"]},
        "reviewer": {"primary": "gemini-4-neon", "fallback_order": ["gpt-4o"]},
    })
    assert r_init.status_code == 200

    # Partial role update with only primary must preserve existing fallback_order
    r_upd = client.post("/v1/orchestration/config", json={
        "planner": {"primary": "gemini-4-hydrogen"},
        "coder": {"primary": "qwen2.5-coder:32b"},
        "reviewer": {"primary": "claude-sonnet-5-5"},
    })
    assert r_upd.status_code == 200

    cfg = client.get("/v1/orchestration/config").json()["config"]
    assert cfg["planner"]["primary"] == "gemini-4-hydrogen"
    assert cfg["planner"]["fallback_order"] == ["deepseek-reasoner", "claude-3-7-sonnet"]
    assert cfg["coder"]["fallback_order"] == ["deepseek-chat"]
    assert cfg["reviewer"]["fallback_order"] == ["gpt-4o"]

    js_text = Path("static/app.js").read_text(encoding="utf-8")
    assert "fallback_order: _orchestrationRoleFallbacks.planner" in js_text
    assert "state.dagStages[3]" in js_text


def test_tray_copy_mcp_url_no_name_error():
    tray = ZeroCopyDesktopApp.__new__(ZeroCopyDesktopApp)
    tray.port = 8000
    tray.client_host = "127.0.0.1"
    tray.api_url = "http://127.0.0.1:8000/v1"
    tray.icon = None

    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "pyperclip":
            raise ImportError("No module named pyperclip")
        return real_import(name, *args, **kwargs)

    with patch("desktop.tray_app.subprocess.run") as mock_run, \
         patch("builtins.__import__", side_effect=fake_import):
        tray.copy_mcp_url_to_clipboard()
        assert mock_run.called
