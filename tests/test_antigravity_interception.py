import json
from unittest.mock import AsyncMock, MagicMock, patch
import pytest
from fastapi.testclient import TestClient

import main
from core.activity_tracker import activity_tracker
from core.healer import AccountSubscription, SubscriptionModel, SubscriptionsConfig
from core.ide_setup import print_config_snippet
from core.mesh import mesh
from core.providers import PRIORITY_GEMINI_MODELS
from core.registry import ModelRegistry
from main import app


def test_v1_models_returns_clean_openai_catalog_with_all_active_providers(monkeypatch):
    """Verify /v1/models returns OpenAI-compatible JSON with Gemini, Anthropic, Ollama, and custom provider models."""
    from core.config import ExecutionProfile, config as app_cfg
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.PAID_ESCALATION)
    client = TestClient(app)
    reg = ModelRegistry(ttl_seconds=0.1)

    gem_acc = AccountSubscription(
        id="gemini-1",
        provider="gemini",
        protocol="gemini",
        auth_type="api_key",
        status="active",
        api_key="AIzaSyGemActiveKey123456",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        proxy="direct",
        models=[SubscriptionModel(id=mid, status="active") for mid in PRIORITY_GEMINI_MODELS]
        + [SubscriptionModel(id="models/lyria-3.5", status="active")],
    )
    ant_acc = AccountSubscription(
        id="anthropic-1",
        provider="anthropic-1",
        protocol="anthropic",
        auth_type="api_key",
        status="active",
        api_key="sk-ant-active-key-123456",
        base_url="https://api.anthropic.com/v1",
        proxy="direct",
        models=[SubscriptionModel(id="claude-sonnet-5-5", status="active")],
    )
    custom_acc = AccountSubscription(
        id="openrouter-custom",
        provider="openrouter-custom",
        protocol="openai_compatible",
        auth_type="api_key",
        status="active",
        api_key="sk-or-custom-key-123456",
        base_url="https://openrouter.ai/api/v1",
        proxy="direct",
        models=[SubscriptionModel(id="custom/reasoning-70b", status="active")],
    )
    sub_cfg = SubscriptionsConfig(accounts=[gem_acc, ant_acc, custom_acc])

    try:
        with patch("core.healer.config_healer.load_or_create", return_value=(sub_cfg, [])), \
             patch("core.healer.config_healer.atomic_save"), \
             patch("core.orchestrator.model_registry", reg), \
             patch.object(main.orchestrator.ollama, "is_authenticated", new=AsyncMock(return_value=True)), \
             patch.object(main.orchestrator.ollama, "list_models", new=AsyncMock(return_value=["qwen2.5-coder:14b"])), \
             patch("core.orchestrator.discover_remote_models", new=AsyncMock(return_value=[])):
            mesh.sync_active_accounts(sub_cfg.accounts)
            res = client.get("/v1/models", headers={"Accept": "application/json"})
            assert res.status_code == 200
            body = res.json()
            assert body["object"] == "list"
            ids = [m["id"] for m in body["data"]]
            assert "gemini-4-hydrogen" in ids
            assert "claude-sonnet-5-5" in ids
            assert "qwen2.5-coder:14b" in ids
            assert "custom/reasoning-70b" in ids
            assert "lyria-3.5" not in ids
            assert all(not mid.startswith("models/") for mid in ids)
    finally:
        mesh.clear()


def test_antigravity_chat_completions_tools_history_and_stream():
    """Verify Antigravity IDE requests with stream=True, tools, tool_calls, and multi-turn history."""
    client = TestClient(app)
    activity_tracker.clear()
    mesh.clear()

    captured_requests = []

    class FakeHttpResponse:
        def __init__(self, payload):
            self.status_code = 200
            self._payload = payload
            self.text = json.dumps(payload)

        def json(self):
            return self._payload

    class FakeStreamResponse:
        def __init__(self, lines):
            self.status_code = 200
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for ln in self._lines:
                yield ln

    class FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured_requests.append({"url": url, "json": json})
            return FakeHttpResponse({
                "id": "msg_ant_1",
                "type": "message",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "call_read_1",
                        "name": "read_file",
                        "input": {"path": "main.py"},
                    }
                ],
            })

        def stream(self, method, url, headers=None, json=None):
            captured_requests.append({"url": url, "json": json})
            sse_lines = [
                'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"call_read_2","name":"read_file"}}',
                'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":\\"core/models.py\\"}"}}',
                'data: {"type":"content_block_delta","index":1,"delta":{"type":"text_delta","text":"Done"}}',
            ]
            return FakeStreamResponse(sse_lines)

    ant_acc = AccountSubscription(
        id="anthropic-1",
        provider="anthropic-1",
        protocol="anthropic",
        auth_type="api_key",
        status="active",
        api_key="sk-ant-ide-secret-12345678",
        base_url="https://api.anthropic.com/v1",
        proxy="direct",
        models=[SubscriptionModel(id="claude-sonnet-5-5", status="active")],
    )
    sub_cfg = SubscriptionsConfig(accounts=[ant_acc])
    tools_def = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Reads a workspace file.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
            },
        }
    ]
    full_messages = [
        {"role": "system", "content": "Follow repo rules strictly."},
        {"role": "user", "content": [{"type": "text", "text": "Inspect main.py"}]},
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {
                    "id": "call_prev_1",
                    "type": "function",
                    "function": {"name": "read_file", "arguments": '{"path":"README.md"}'},
                }
            ],
        },
        {"role": "tool", "tool_call_id": "call_prev_1", "content": "# ZCA README"},
        {"role": "user", "content": "Now read main.py."},
    ]

    try:
        with patch.object(main.orchestrator, "mode", "auto"), \
             patch("core.healer.config_healer.load_or_create", return_value=(sub_cfg, [])), \
             patch("core.orchestrator.httpx.AsyncClient", side_effect=lambda **kw: FakeAsyncClient(**kw)):
            mesh.sync_active_accounts(sub_cfg.accounts)

            # 1. Non-streaming tool call + full history
            res_non_stream = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Antigravity/2.0"},
                json={
                    "model": "claude-sonnet-5-5",
                    "messages": full_messages,
                    "tools": tools_def,
                    "tool_choice": "auto",
                    "stream": False,
                    "stream_options": {"include_usage": True},
                },
            )
            assert res_non_stream.status_code == 200
            data_ns = res_non_stream.json()
            assert data_ns["choices"][0]["finish_reason"] == "tool_calls"
            tcs = data_ns["choices"][0]["message"]["tool_calls"]
            assert tcs[0]["function"]["name"] == "read_file"
            assert json.loads(tcs[0]["function"]["arguments"]) == {"path": "main.py"}

            sent_payload = captured_requests[0]["json"]
            assert sent_payload["system"] == "Follow repo rules strictly."
            assert sent_payload["tools"][0]["name"] == "read_file"
            assert sent_payload["tool_choice"] == {"type": "auto"}
            # Confirm tool_use and tool_result were forwarded
            assert any(
                isinstance(m.get("content"), list) and any(b.get("type") == "tool_use" for b in m["content"])
                for m in sent_payload["messages"]
            )
            assert any(
                isinstance(m.get("content"), list) and any(b.get("type") == "tool_result" for b in m["content"])
                for m in sent_payload["messages"]
            )

            # 2. Streaming with tools=true and ActivityTracker check
            activity_tracker.clear()
            res_stream = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Antigravity/2.0"},
                json={
                    "model": "claude-sonnet-5-5",
                    "messages": full_messages,
                    "tools": tools_def,
                    "stream": True,
                },
            )
            assert res_stream.status_code == 200
            assert '"tool_calls"' in res_stream.text
            assert '"finish_reason": "tool_calls"' in res_stream.text
            assert "data: [DONE]" in res_stream.text

            events = activity_tracker.get_recent_events(limit=10)
            done_ev = next(e for e in events if e["status"] == "done")
            assert done_ev["source"] == "IDE"
            assert done_ev["actual_target"] == "anthropic-1:claude-sonnet-5-5"
            assert done_ev["detail"] == "tools=1"
            assert activity_tracker.get_state()["status"] == "IDLE"
    finally:
        mesh.clear()


def test_antigravity_mcp_snippet_points_to_port_8000():
    snippet = json.loads(print_config_snippet("antigravity", port=8000))
    assert snippet["mcpServers"]["zero-copy-agent"]["url"] == "http://127.0.0.1:8000/mcp"
