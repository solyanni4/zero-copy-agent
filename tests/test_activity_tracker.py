from unittest.mock import AsyncMock, patch
import pytest
from fastapi.testclient import TestClient

import main
from core.activity_tracker import ActivityTracker, activity_tracker, format_actual_target
from core.healer import AccountSubscription, SubscriptionModel, SubscriptionsConfig
from core.mcp_server import execute_tool
from core.mesh import mesh
from main import app


def test_activity_tracker_lifecycle_redaction_and_unified_api():
    """Verify ActivityTracker exposes only log_event(), tracks IDLE->STARTED->STREAMING->DONE, and redacts secrets."""
    assert not hasattr(activity_tracker, "record")
    assert callable(getattr(activity_tracker, "log_event", None))

    tracker = ActivityTracker(max_events=20)
    assert tracker.get_state()["status"] == "IDLE"
    assert tracker.get_state()["active_count"] == 0
    assert format_actual_target("anthropic-1", "claude-sonnet-5-5") == "anthropic-1:claude-sonnet-5-5"
    assert format_actual_target("ollama", "qwen2.5-coder:14b") == "ollama:qwen2.5-coder:14b"

    sub = tracker.subscribe()
    try:
        tracker.log_event(
            req_id="req-life-1",
            status="started",
            source="IDE",
            action="chat.completions",
            requested_model="claude-sonnet-5-5",
            actual_model="claude-sonnet-5-5",
            provider="anthropic-1",
            channel="API",
        )
        state_started = tracker.get_state()
        assert state_started["status"] == "STARTED"
        assert state_started["active_count"] == 1
        assert state_started["actual_target"] == "anthropic-1:claude-sonnet-5-5"
        assert state_started["source"] == "IDE"
        assert tracker.is_request_active("req-life-1") is True

        tracker.log_event(req_id="req-life-1", status="streaming", ttft_ms=42)
        state_streaming = tracker.get_state()
        assert state_streaming["status"] == "STREAMING"
        assert state_streaming["ttft_ms"] == 42
        assert state_streaming["source"] == "IDE"
        assert state_streaming["provider"] == "anthropic-1"
        assert state_streaming["actual_model"] == "claude-sonnet-5-5"

        tracker.log_event(req_id="req-life-1", status="done", duration_ms=135)
        state_done = tracker.get_state()
        assert state_done["status"] == "IDLE"
        assert state_done["active_count"] == 0
        assert state_done["last_completed"]["source"] == "IDE"
        assert state_done["last_completed"]["actual_target"] == "anthropic-1:claude-sonnet-5-5"
        assert tracker.is_request_active("req-life-1") is False

        # Error + secret redaction
        tracker.log_event(
            req_id="req-err-1",
            status="started",
            source="API",
            requested_model="gemini-4-hydrogen",
            actual_model="gemini-4-hydrogen",
            provider="google",
            channel="API",
        )
        tracker.log_event(
            req_id="req-err-1",
            status="error",
            duration_ms=80,
            error="Upstream 401 with sk-proj-supersecret1234567890 and AIzaSyDummySecretKey1234567890",
        )
        assert tracker.get_state()["status"] == "IDLE"
        events = tracker.get_recent_events(limit=10)
        err_ev = next(e for e in events if e["req_id"] == "req-err-1" and e["status"] == "error")
        assert "sk-proj-supersecret" not in err_ev["error"]
        assert "AIzaSyDummySecret" not in err_ev["error"]
        assert "***REDACTED***" in err_ev["error"]
    finally:
        tracker.unsubscribe(sub)


def test_chat_completions_non_stream_and_stream_record_events():
    """Verify /v1/chat/completions logs Web UI / IDE sources, streaming TTFT, and returns tracker to IDLE."""
    client = TestClient(app)
    activity_tracker.clear()

    # 1. Non-stream Web UI request
    res = client.post(
        "/v1/chat/completions",
        headers={"X-ZCA-Source": "Web UI"},
        json={
            "model": "mock-test",
            "messages": [{"role": "user", "content": "Hello ZCA"}],
            "stream": False,
        },
    )
    assert res.status_code == 200
    assert activity_tracker.get_state()["status"] == "IDLE"

    events = activity_tracker.get_recent_events(limit=20)
    statuses = [e["status"] for e in events]
    assert "started" in statuses
    assert "done" in statuses
    done_ev = next(e for e in events if e["status"] == "done" and e["source"] == "Web UI")
    assert done_ev["requested_model"] == "mock-test"
    assert done_ev["actual_model"] == "mock-test"
    assert done_ev["provider"] == "mock"
    assert done_ev["actual_target"] == "mock:mock-test"
    assert done_ev["channel"] == "Chrome Bridge"
    assert done_ev["duration_ms"] is not None

    # 2. IDE detection via User-Agent
    activity_tracker.clear()
    res_ide = client.post(
        "/v1/chat/completions",
        headers={"User-Agent": "Cursor/0.45"},
        json={
            "model": "mock-test",
            "messages": [{"role": "user", "content": "IDE check"}],
            "stream": False,
        },
    )
    assert res_ide.status_code == 200
    ide_events = activity_tracker.get_recent_events(limit=10)
    assert any(e["source"] == "IDE" and e["status"] == "done" for e in ide_events)

    # 3. Streaming request logs started -> streaming (with TTFT) -> done
    activity_tracker.clear()
    res_stream = client.post(
        "/v1/chat/completions",
        headers={"X-ZCA-Source": "API"},
        json={
            "model": "mock-test",
            "messages": [{"role": "user", "content": "Stream check"}],
            "stream": True,
        },
    )
    assert res_stream.status_code == 200
    assert "[DONE]" in res_stream.text
    assert activity_tracker.get_state()["status"] == "IDLE"

    stream_events = activity_tracker.get_recent_events(limit=20)
    stream_statuses = {e["status"] for e in stream_events}
    assert {"started", "streaming", "done"}.issubset(stream_statuses)
    stream_ev = next(e for e in stream_events if e["status"] == "streaming")
    assert stream_ev["ttft_ms"] is not None
    assert stream_ev["source"] == "API"


def test_chat_completions_anthropic_and_ollama_log_actual_provider_and_model(monkeypatch):
    """Verify external API provider and local Ollama routing via /v1/chat/completions log provider:model."""
    from core.config import config as app_cfg, ExecutionProfile
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.API_MIXED)
    client = TestClient(app)
    activity_tracker.clear()
    mesh.clear()

    class FakeStreamResponse:
        def __init__(self, lines):
            self.status_code = 200
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for line in self._lines:
                yield line

    class FakeClient:
        def __init__(self, lines):
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None, json=None):
            return FakeStreamResponse(self._lines)

    ant_acc = AccountSubscription(
        id="anthropic-1",
        provider="anthropic-1",
        protocol="anthropic",
        auth_type="api_key",
        status="active",
        api_key="sk-ant-test-secret-key-987654",
        base_url="https://api.anthropic.com/v1",
        proxy="direct",
        models=[SubscriptionModel(id="claude-sonnet-5-5", status="active")],
    )
    sub_cfg = SubscriptionsConfig(accounts=[ant_acc])
    ant_sse = [
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hello "}}',
        'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Claude!"}}',
    ]

    try:
        with patch.object(main.orchestrator, "mode", "auto"), \
             patch("core.healer.config_healer.load_or_create", return_value=(sub_cfg, [])), \
             patch("core.orchestrator.httpx.AsyncClient", return_value=FakeClient(ant_sse)):
            mesh.sync_active_accounts(sub_cfg.accounts)
            res = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Cursor/1.0"},
                json={
                    "model": "claude-sonnet-5-5",
                    "stream": True,
                    "messages": [{"role": "user", "content": "Say hi"}],
                },
            )
            assert res.status_code == 200
            assert "Hello " in res.text
            assert "Claude!" in res.text
    finally:
        mesh.clear()

    assert activity_tracker.get_state()["status"] == "IDLE"
    events = activity_tracker.get_recent_events(limit=20)
    done_ev = next(e for e in events if e["status"] == "done")
    assert done_ev["source"] == "IDE"
    assert done_ev["requested_model"] == "claude-sonnet-5-5"
    assert done_ev["actual_model"] == "claude-sonnet-5-5"
    assert done_ev["provider"] == "anthropic-1"
    assert done_ev["actual_target"] == "anthropic-1:claude-sonnet-5-5"
    assert done_ev["channel"] == "API"
    assert any(e["status"] == "streaming" and e["ttft_ms"] is not None for e in events)

    # Local Ollama path
    activity_tracker.clear()
    with patch.object(main.orchestrator, "mode", "auto"), \
         patch.object(main.orchestrator.ollama, "list_models", new=AsyncMock(return_value=["qwen2.5-coder:14b"])), \
         patch.object(main.orchestrator.ollama, "send_prompt", new=AsyncMock(return_value="local ok")):
        res_ol = client.post(
            "/v1/chat/completions",
            headers={"X-ZCA-Source": "Web UI"},
            json={
                "model": "qwen2.5-coder:14b",
                "stream": False,
                "messages": [{"role": "user", "content": "Ping local"}],
            },
        )
        assert res_ol.status_code == 200
        assert "local ok" in res_ol.json()["choices"][0]["message"]["content"]

    assert activity_tracker.get_state()["status"] == "IDLE"
    ol_done = next(e for e in activity_tracker.get_recent_events(limit=10) if e["status"] == "done")
    assert ol_done["source"] == "Web UI"
    assert ol_done["provider"] == "ollama"
    assert ol_done["actual_model"] == "qwen2.5-coder:14b"
    assert ol_done["actual_target"] == "ollama:qwen2.5-coder:14b"
    assert ol_done["channel"] == "Local GPU"


def test_chat_completions_error_logs_reason_and_resets_idle():
    """Verify failed /v1/chat/completions calls record an error event with redacted details and return state to IDLE."""
    client = TestClient(app, raise_server_exceptions=False)
    activity_tracker.clear()

    async def failing_query(prompt, model_id, req_id="", inject_signature=True, messages=None):
        raise RuntimeError("Upstream rejected sk-failsecret1234567890abcdef")

    with patch("main.orchestrator.query", side_effect=failing_query):
        res = client.post(
            "/v1/chat/completions",
            headers={"X-ZCA-Source": "IDE"},
            json={
                "model": "mock-test",
                "messages": [{"role": "user", "content": "Trigger error"}],
                "stream": False,
            },
        )
        assert res.status_code >= 500

    assert activity_tracker.get_state()["status"] == "IDLE"
    events = activity_tracker.get_recent_events(limit=10)
    err_ev = next((e for e in events if e["status"] == "error"), None)
    assert err_ev is not None
    assert err_ev["source"] == "IDE"
    assert "sk-failsecret" not in (err_ev["error"] or "")
    assert "***REDACTED***" in (err_ev["error"] or "")


@pytest.mark.asyncio
async def test_mcp_execute_tool_and_ui_activity_endpoints():
    """Verify MCP tool calls log source=MCP and UI activity endpoints & dashboard HTML reflect them."""
    activity_tracker.clear()
    tool_res = await execute_tool("get_token_savings", {})
    assert isinstance(tool_res, str)
    assert "Zero-Copy Agent" in tool_res

    events = activity_tracker.get_recent_events(limit=10)
    done_ev = next((e for e in events if e["source"] == "MCP" and e["status"] == "done"), None)
    assert done_ev is not None
    assert done_ev["channel"] == "MCP"
    assert done_ev["action"] == "mcp.get_token_savings"
    assert activity_tracker.get_state()["status"] == "IDLE"

    client = TestClient(app)

    status_res = client.get("/v1/ui/status")
    assert status_res.status_code == 200
    status_data = status_res.json()
    assert status_data["activity"]["status"] == "IDLE"
    assert isinstance(status_data["recent_activity"], list)
    assert len(status_data["recent_activity"]) >= 1

    act_res = client.get("/v1/ui/activity?limit=10")
    assert act_res.status_code == 200
    act_data = act_res.json()
    assert act_data["status"] == "ok"
    assert act_data["live"]["status"] == "IDLE"
    assert len(act_data["events"]) >= 1

    clear_res = client.post("/v1/ui/activity/clear")
    assert clear_res.status_code == 200
    assert clear_res.json()["status"] == "ok"
    assert client.get("/v1/ui/activity").json()["events"] == []

    html = client.get("/").text
    assert "live-activity-pill" in html
    assert "IDLE" in html
    assert "activity-feed-list" in html
