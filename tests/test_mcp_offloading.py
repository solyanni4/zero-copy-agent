"""Unit tests for MCP Offloading (IDE limit saver) toggle, API endpoints, and MCP tools."""
import json
import types
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from core import mcp_server
from core.activity_tracker import activity_tracker
from main import app


@pytest.mark.asyncio
async def test_mcp_offload_disabled_returns_disabled_without_calling_llm(monkeypatch):
    """When offloading_enabled=False, zca_delegate/zca_summarize_logs/zca_generate_tests return disabled immediately."""
    query_mock = AsyncMock(return_value="should-not-run")
    fake_orch = types.SimpleNamespace(
        offloading_enabled=False,
        executor_model="qwen2.5-coder:14b",
        query=query_mock,
    )
    monkeypatch.setattr(mcp_server, "_orchestrator", fake_orch)

    for tool_name, args in [
        ("zca_delegate", {"prompt": "Напиши тест", "profile": "fast"}),
        ("zca_summarize_logs", {"raw_output": "Traceback...\nError"}),
        ("zca_generate_tests", {"target_code": "def add(a, b): return a + b"}),
    ]:
        raw = await mcp_server.execute_tool(tool_name, args)
        payload = json.loads(raw)
        assert payload["status"] == "disabled"
        assert "выключен в UI" in payload["message"]

    assert query_mock.await_count == 0


def test_ui_offloading_toggle_endpoint_updates_status_and_persists(monkeypatch, tmp_path):
    """POST /v1/ui/offloading toggles flag, saves config, and reflects in GET /v1/ui/status."""
    cfg_file = tmp_path / "config.yaml"
    monkeypatch.setattr("core.config.get_config_path", lambda: cfg_file)
    monkeypatch.setattr("core.ui_api.save_config", lambda cfg: True)

    with TestClient(app) as client:
        orig_flag = getattr(app.state.orchestrator, "offloading_enabled", False)
        try:
            r_on = client.post("/v1/ui/offloading", json={"enabled": True})
            assert r_on.status_code == 200
            assert r_on.json()["offloading_enabled"] is True

            st_on = client.get("/v1/ui/status").json()
            assert st_on["offloading_enabled"] is True
            assert st_on["policies"]["offloading_enabled"] is True

            r_off = client.post("/v1/ui/offloading", json={"enabled": False})
            assert r_off.status_code == 200
            assert r_off.json()["offloading_enabled"] is False

            st_off = client.get("/v1/ui/status").json()
            assert st_off["offloading_enabled"] is False
            assert st_off["policies"]["offloading_enabled"] is False
        finally:
            app.state.orchestrator.offloading_enabled = orig_flag


@pytest.mark.asyncio
async def test_mcp_offload_enabled_routes_profiles_and_logs_mcp_source(monkeypatch):
    """When offloading_enabled=True, zca_delegate routes fast/local/smart to expected target models."""
    calls = []

    async def _fake_query(prompt, model_id, req_id=""):
        calls.append((prompt, model_id, req_id))
        return f"ok:{model_id}"

    fake_orch = types.SimpleNamespace(
        offloading_enabled=True,
        executor_model="qwen2.5-coder:14b",
        query=_fake_query,
    )
    monkeypatch.setattr(mcp_server, "_orchestrator", fake_orch)

    res_fast = await mcp_server.execute_tool("zca_delegate", {"prompt": "Hello", "profile": "fast"})
    res_local = await mcp_server.execute_tool("zca_delegate", {"prompt": "Code", "profile": "local"})
    res_smart = await mcp_server.execute_tool("zca_delegate", {"prompt": "Design", "profile": "smart"})
    res_logs = await mcp_server.execute_tool("zca_summarize_logs", {"raw_output": "ERR line 1\nERR line 2"})
    res_tests = await mcp_server.execute_tool("zca_generate_tests", {"target_code": "def f(): return 1", "profile": "local"})

    assert res_fast == "ok:gemini-4-neon"
    assert res_local == "ok:ollama/qwen2.5-coder:14b"
    assert res_smart == "ok:gemini-4-neon"
    assert res_logs == "ok:gemini-4-neon"
    assert res_tests == "ok:ollama/qwen2.5-coder:14b"
    assert [c[1] for c in calls] == [
        "gemini-4-neon",
        "ollama/qwen2.5-coder:14b",
        "gemini-4-neon",
        "gemini-4-neon",
        "ollama/qwen2.5-coder:14b",
    ]
    recent = activity_tracker.get_recent_events(limit=10)
    assert any(ev.get("source") == "MCP" and ev.get("action") == "mcp.zca_delegate" for ev in recent)

    # Active model on orchestrator is honored for fast profile while smart stays gemini-4-neon
    fake_orch.active_model = "gemini-4-argon"
    res_active_fast = await mcp_server.execute_tool("zca_delegate", {"prompt": "Hi", "profile": "fast"})
    res_active_smart = await mcp_server.execute_tool("zca_delegate", {"prompt": "Arch", "profile": "smart"})
    assert res_active_fast == "ok:gemini-4-argon"
    assert res_active_smart == "ok:gemini-4-neon"
