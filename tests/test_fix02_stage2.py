"""
Tests for Stage 2 fixes (FIX_02_MAJOR_AND_CLEANUP):
- QuotaMesh cooldown returns None, thread-safe index, web pool models, telemetry
- ArchitectAudit rejects malformed/broken JSON instead of returning PASS
- MCP Server handles arguments=None cleanly and resolves active/explicit Gemini model
- render_styled_api_page escapes XSS payloads in title, endpoint, and JSON
- /v1/ui/policies persists cleanly across load_config/HybridOrchestrator restart & respects user priorities
- _call_executor avoids embedding models and does not overwrite explicit cloud coder_target
- Web drivers raise TimeoutError on empty/timeout DOM & Gemini strips <model-thoughts>
- UI contracts (SSE error handling, IDE error paths, original_path, XSS escaping)
"""
import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import main
from core.audit import ArchitectAudit
from core.config import AppConfig, CascadeConfig, load_config, save_config
from core.drivers.chatgpt import ChatGPTDriver
from core.drivers.deepseek import DeepSeekDriver
from core.drivers.gemini import GeminiDriver
from core.drivers.grok import GrokDriver
from core.drivers.qwen import QwenDriver
from core.healer import AccountSubscription, SubscriptionModel
from core.mcp_server import execute_tool, handle_jsonrpc, init_mcp
from core.mesh import QuotaMesh
from core.orchestrator import HybridOrchestrator
from core.providers import _probe_local_gateway_proxy
from core.storage import AnalyticsStorage
from core.task_planner import StepExecutor, TaskPlanner


def test_quota_mesh_returns_none_on_full_cooldown_and_exposes_web_models():
    q = QuotaMesh()
    q.register_keys("openai", ["sk-test-key-1111111111", "sk-test-key-2222222222"])

    k1 = q.get_active_key_state("openai")
    k2 = q.get_active_key_state("openai")
    assert k1 is not None and k2 is not None and k1.key != k2.key

    # Trip every key into cooldown
    for st in q._pools["openai"]:
        st.trip(cooldown_seconds=300.0)

    assert q.get_active_key_state("openai") is None
    assert q.get_active_key("openai") is None

    # Web pool accounts expose models and return None when tripped
    web_acc = AccountSubscription(
        id="gemini-web-1",
        provider="gemini",
        auth_type="browser_session",
        status="active",
        models=[SubscriptionModel(id="gemini-4-hydrogen", status="active")],
    )
    q.sync_active_accounts([web_acc])
    active = q.get_active_accounts()
    web_entry = next(a for a in active if a["id"] == "gemini-web-1")
    assert web_entry["models"] == ["gemini-4-hydrogen"]

    q._web_pools["gemini"][0].trip(cooldown_seconds=120.0)
    assert q.get_active_web_account("gemini") is None


def test_parse_audit_response_rejects_broken_json():
    auditor = ArchitectAudit()

    res_broken = auditor.parse_audit_response('{"verdict": "PASS", BROKEN_JSON')
    assert res_broken["verdict"] == "REWORK"
    assert any(i["severity"] == "critical" for i in res_broken["issues"])

    res_garbage = auditor.parse_audit_response("Looks PASS maybe, actually truncated syntax errors")
    assert res_garbage["verdict"] != "PASS"
    assert res_garbage["issues"][0]["severity"] == "critical"


@pytest.mark.asyncio
async def test_mcp_server_null_arguments_and_dynamic_gemini_model():
    mock_orch = MagicMock()
    mock_orch.active_model = "gemini-4-hydrogen"
    mock_orch.architect_model = "gemini-2.5-pro"
    mock_orch.query = AsyncMock(return_value="ok")
    init_mcp(mock_orch)

    # arguments=None must not raise AttributeError in execute_tool or handle_jsonrpc
    res_null = await execute_tool("cascade_architect", None)
    assert "task" in res_null

    rpc_res = await handle_jsonrpc({
        "jsonrpc": "2.0",
        "id": 99,
        "method": "tools/call",
        "params": {"name": "cascade_architect", "arguments": None},
    })
    assert "result" in rpc_res
    assert "task" in rpc_res["result"]["content"][0]["text"]

    # gemini_deep_analysis uses active/configured/requested model instead of hardcoded gemini-4-neon
    await execute_tool("gemini_deep_analysis", {"prompt": "Inspect architecture"})
    assert mock_orch.query.call_args.args[1] == "gemini-4-hydrogen"

    await execute_tool("gemini_deep_analysis", {"prompt": "Inspect", "model": "gemini-3.8-flash"})
    assert mock_orch.query.call_args.args[1] == "gemini-3.8-flash"


def test_render_styled_api_page_escapes_xss():
    resp = main.render_styled_api_page(
        title='<script>alert("t")</script>',
        endpoint='/v1/test?x="><script>alert(2)</script>',
        data={"payload": "</script><img src=x onerror=alert(3)>"},
    )
    body = resp.body.decode("utf-8")
    assert '<script>alert("t")</script>' not in body
    assert "<script>alert(2)</script>" not in body
    assert "<img src=x onerror=alert(3)>" not in body
    assert "&lt;script&gt;alert(&quot;t&quot;)&lt;/script&gt;" in body
    assert "&lt;img src=x onerror=alert(3)&gt;" in body


def test_ui_policies_persist_and_reload(tmp_path, monkeypatch):
    cfg_file = tmp_path / "config.yaml"
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))

    import core.config as cfg_mod
    import core.ui_api as ui_api_mod

    backup_dump = cfg_mod.config.model_dump()
    client = TestClient(main.app)

    try:
        res = client.post("/v1/ui/policies", json={
            "dlp_enabled": False,
            "air_gapped": True,
            "compression_enabled": False,
            "mode": "manual",
            "breakpoint_enabled": True,
            "max_rework_iterations": 4,
            "active_model": "gemini-4-hydrogen",
            "architect_model": "gemini-4-argon",
            "executor_model": "qwen2.5-coder:32b",
            "reviewer_model": "gemini-2.5-pro",
        })
        assert res.status_code == 200
        assert res.json()["persisted"] is True
        assert cfg_file.exists()

        reloaded = load_config()
        assert reloaded.policies.dlp_enabled is False
        assert reloaded.policies.air_gapped is True
        assert reloaded.policies.compression_enabled is False
        assert reloaded.policies.mode == "manual"
        assert reloaded.policies.breakpoint_enabled is True
        assert reloaded.policies.max_rework_iterations == 4
        assert reloaded.policies.active_model == "gemini-4-hydrogen"
        assert reloaded.cascade.architect_model == "gemini-4-argon"
        assert reloaded.cascade.executor_model == "qwen2.5-coder:32b"
        assert reloaded.cascade.reviewer_model == "gemini-2.5-pro"

        with patch.object(cfg_mod, "config", reloaded), \
             patch("core.orchestrator.config", reloaded):
            new_orch = HybridOrchestrator(browser_engine=MagicMock())
            assert new_orch.dlp_enabled is False
            assert new_orch.air_gapped is True
            assert new_orch.compression_enabled is False
            assert new_orch.mode == "manual"
            assert new_orch.breakpoint_enabled is True
            assert new_orch.max_rework_iterations == 4
            assert new_orch.active_model == "gemini-4-hydrogen"
            assert new_orch.architect_model == "gemini-4-argon"
            assert new_orch.executor_model == "qwen2.5-coder:32b"
            assert new_orch.reviewer_model == "gemini-2.5-pro"
    finally:
        restored = AppConfig(**backup_dump)
        for field in ("dlp_enabled", "air_gapped", "compression_enabled", "mode", "breakpoint_enabled", "max_rework_iterations", "active_model"):
            setattr(main.orchestrator, field, getattr(restored.policies, field))
        main.orchestrator.architect_model = restored.cascade.architect_model
        main.orchestrator.executor_model = restored.cascade.executor_model or restored.cascade.coder_model
        main.orchestrator.reviewer_model = restored.cascade.reviewer_model or restored.cascade.auditor_model
        cfg_mod.config.policies = restored.policies
        cfg_mod.config.cascade = restored.cascade


@pytest.mark.asyncio
async def test_cascade_policy_priority_and_executor_respects_selection():
    cascade_defaults = CascadeConfig()
    for role_cfg in (cascade_defaults.planner, cascade_defaults.coder, cascade_defaults.reviewer):
        fb = role_cfg.fallback_order
        assert "claude-3-7-sonnet" not in fb
        assert "deepseek-reasoner" not in fb
        assert "grok-3" not in fb

    # query_role_with_fallback must honor user's architect_model over default planner.primary
    mock_browser = MagicMock()
    orch = HybridOrchestrator(browser_engine=mock_browser)
    orch.architect_model = "custom-user-architect"
    calls = []

    async def fake_query(model_id, prompt):
        calls.append(model_id)
        return "Plan ready"

    orch._query_model = fake_query
    _, used = await orch.query_role_with_fallback("planner", "Design API")
    assert calls[0] == "custom-user-architect"
    assert used == "custom-user-architect"

    # _call_executor must NOT pick nomic-embed-text and must NOT replace explicit cloud executor
    orch2 = HybridOrchestrator(browser_engine=mock_browser)
    orch2.architect_model = "gemini-4-hydrogen"
    orch2.executor_model = "gemini-4-hydrogen"
    orch2.enable_local_gate = False
    orch2.enable_architect_audit = False
    orch2.ollama.is_authenticated = AsyncMock(return_value=True)
    orch2.ollama.list_models = AsyncMock(return_value=["nomic-embed-text:latest"])
    orch2.ollama.send_prompt = AsyncMock(side_effect=AssertionError("Ollama must not be called for cloud executor or embed model"))
    queried_models = []

    async def fake_cloud_query(model_id, prompt):
        queried_models.append(model_id)
        return "def ok(): return 1"

    orch2._query_model = fake_cloud_query
    res = await orch2._run_cascade_architect("Write helper", existing_plan="1. Write helper", inject_signature=False)
    assert "def ok(): return 1" in res
    assert queried_models == ["gemini-4-hydrogen"]


@pytest.mark.asyncio
async def test_web_drivers_raise_on_timeout_and_gemini_strips_thoughts():
    class FakeElem:
        def __init__(self, text):
            self._text = text

        async def inner_text(self):
            return self._text

    # 1. Gemini clears <model-thoughts> cleanly
    assert GeminiDriver._clean_thoughts_text("<model-thoughts>internal</model-thoughts>Final Answer") == "Final Answer"

    # 2. Drivers raise TimeoutError when response stops never stabilize / DOM stays empty
    for drv_cls in (GeminiDriver, ChatGPTDriver, DeepSeekDriver, QwenDriver, GrokDriver):
        fake_page = MagicMock()
        fake_page.url = drv_cls.URL
        fake_input = MagicMock()
        fake_input.click = AsyncMock()
        fake_page.wait_for_selector = AsyncMock(return_value=fake_input)
        fake_page.evaluate = AsyncMock(return_value=None)
        fake_page.query_selector = AsyncMock(return_value=MagicMock(is_enabled=AsyncMock(return_value=True), click=AsyncMock()))
        fake_page.query_selector_all = AsyncMock(return_value=[])
        fake_page.keyboard = MagicMock(press=AsyncMock())

        drv = drv_cls(fake_page)
        with patch("asyncio.sleep", new=AsyncMock()):
            with pytest.raises(TimeoutError):
                await drv.send_prompt("hi")


@pytest.mark.asyncio
async def test_task_planner_records_errors_explicitly(tmp_path):
    mock_orch = MagicMock()
    mock_orch.query = AsyncMock(side_effect=RuntimeError("Upstream 503"))
    plan = await TaskPlanner.create_plan("Build module", tmp_path, orchestrator=mock_orch)
    assert "Upstream 503" in plan.planning_error

    step = plan.steps[0]
    ok = await StepExecutor.run_step(step, plan, tmp_path, orchestrator=mock_orch, max_attempts=1)
    assert ok is False
    assert step.status == "failed"
    assert "Upstream 503" in step.error_log


def test_storage_metrics_and_ui_contracts(tmp_path):
    store = AnalyticsStorage(db_path=tmp_path / "metrics.db")
    store.record_completion(
        req_id="req-stream-1",
        model_requested="gemini-4-hydrogen",
        model_routed="gemini-4-hydrogen",
        prompt_tokens=80,
        completion_tokens=40,
        duration_seconds=0.8,
        raw_prompt_tokens=160,
        ttft_ms=112.0,
    )
    recent = store.get_recent(limit=5)
    assert len(recent) == 1
    assert recent[0]["ttft_ms"] == 112.0
    assert recent[0]["tokens_saved_pct"] == 40.0

    # Verify JS contracts and XSS fixes in static/app.js
    js_text = Path("static/app.js").read_text(encoding="utf-8")
    assert "if (parsed.error)" in js_text
    assert "b.original_path" in js_text
    assert "b.config_file" not in js_text
    assert "escapeHtml(data.latest_version" in js_text
    assert "escapeHtml(m.token" in js_text
    assert "escapeHtml(ide.id" in js_text
    assert "rpm_limit !== undefined ? acc.rpm_limit : null" in js_text
    assert "d.connected === true" in js_text
    assert "firstResult.success !== false" in js_text
