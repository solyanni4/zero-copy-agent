"""
Tests for end-to-end tool calling & function calling proxy (Cline / IDE -> ZCA -> Gemini / Ollama / OpenAI):
1. Gemini schema sanitization (_sanitize_gemini_schema) and tool_choice -> toolConfig.functionCallingConfig mapping
2. Gemini functionCall conversion to OpenAI tool_calls (non-stream and streaming SSE with sequential indices)
3. Full IDE tool passthrough via /v1/chat/completions without cascade wrapping or Standby/Demo fallback
4. Ollama /api/chat tool_calls passthrough (non-stream and stream)
"""
import json
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

import main
from core.activity_tracker import activity_tracker
from core.healer import AccountSubscription, SubscriptionModel, SubscriptionsConfig
from core.mesh import mesh
from core.providers import (
    GEMINI_THOUGHT_SIG_FALLBACK,
    build_provider_chat_request,
    get_gemini_thought_signature,
    remember_gemini_thought_signature,
)


SAMPLE_COMPLEX_TOOL = [
    {
        "type": "function",
        "function": {
            "name": "execute_command",
            "description": "Runs a shell command in workspace.",
            "parameters": {
                "$schema": "http://json-schema.org/draft-07/schema#",
                "$id": "https://example.com/execute_command.json",
                "$defs": {
                    "EnvMap": {
                        "type": "object",
                        "title": "EnvMap",
                        "additionalProperties": {"type": "string"},
                        "properties": {
                            "NODE_ENV": {
                                "type": ["string", "null"],
                                "default": "production",
                                "minLength": 1,
                                "maxLength": 32,
                                "pattern": "^[a-z]+$",
                                "examples": ["production"],
                            }
                        },
                    }
                },
                "definitions": {
                    "LegacyOpt": {"type": "string", "const": "v1"}
                },
                "type": "object",
                "title": "ExecuteCommandArgs",
                "additionalProperties": False,
                "properties": {
                    "command": {
                        "type": ["string", "null"],
                        "description": "CLI command",
                        "minLength": 1,
                        "maxLength": 4096,
                        "pattern": ".+",
                        "default": "ls",
                        "examples": ["pytest -v"],
                    },
                    "timeout": {
                        "type": "integer",
                        "exclusiveMinimum": 0,
                        "exclusiveMaximum": 600,
                        "default": 30,
                    },
                    "env": {"$ref": "#/$defs/EnvMap"},
                    "tags": {
                        "type": "array",
                        "items": {
                            "type": ["string", "null"],
                            "title": "Tag",
                            "additionalProperties": False,
                        },
                    },
                },
                "required": ["command"],
            },
        },
    }
]


def _collect_keys(obj):
    keys = set()
    if isinstance(obj, dict):
        for k, v in obj.items():
            keys.add(k)
            keys.update(_collect_keys(v))
    elif isinstance(obj, list):
        for item in obj:
            keys.update(_collect_keys(item))
    return keys


def test_gemini_schema_sanitization_and_tool_config_mapping():
    """Verify unsupported JSON Schema fields are recursively stripped and tool_choice maps to toolConfig."""
    forbidden = {
        "additionalProperties",
        "examples",
        "$schema",
        "$id",
        "$defs",
        "definitions",
        "default",
        "title",
        "const",
        "exclusiveMinimum",
        "exclusiveMaximum",
        "minLength",
        "maxLength",
        "pattern",
    }

    _, url, _, payload = build_provider_chat_request(
        protocol="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="AIzaSyDummyGeminiTestKey1234567890",
        model_id="gemini-4-hydrogen",
        messages=[{"role": "user", "content": "Run tests"}],
        stream=False,
        tools=SAMPLE_COMPLEX_TOOL,
        tool_choice="auto",
    )
    assert url.endswith("/models/gemini-4-hydrogen:generateContent")
    decl = payload["tools"][0]["functionDeclarations"][0]
    params = decl["parameters"]
    present_keys = _collect_keys(params)
    assert forbidden.isdisjoint(present_keys), f"Unexpected forbidden keys left: {forbidden & present_keys}"
    assert params["properties"]["command"]["type"] == "string"
    assert params["properties"]["tags"]["items"]["type"] == "string"
    assert params["properties"]["env"]["properties"]["NODE_ENV"]["type"] == "string"
    assert payload["toolConfig"] == {"functionCallingConfig": {"mode": "AUTO"}}

    # tool_choice="required" -> ANY
    _, _, _, p_req = build_provider_chat_request(
        protocol="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="AIzaSyDummyGeminiTestKey1234567890",
        model_id="gemini-4-hydrogen",
        messages=[{"role": "user", "content": "Run tests"}],
        tools=SAMPLE_COMPLEX_TOOL,
        tool_choice="required",
    )
    assert p_req["toolConfig"] == {"functionCallingConfig": {"mode": "ANY"}}

    # tool_choice="none" -> NONE
    _, _, _, p_none = build_provider_chat_request(
        protocol="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="AIzaSyDummyGeminiTestKey1234567890",
        model_id="gemini-4-hydrogen",
        messages=[{"role": "user", "content": "Reply in text"}],
        tools=SAMPLE_COMPLEX_TOOL,
        tool_choice="none",
    )
    assert p_none["toolConfig"] == {"functionCallingConfig": {"mode": "NONE"}}

    # Specific function -> ANY + allowedFunctionNames
    _, _, _, p_fn = build_provider_chat_request(
        protocol="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="AIzaSyDummyGeminiTestKey1234567890",
        model_id="gemini-4-hydrogen",
        messages=[{"role": "user", "content": "Execute command"}],
        tools=SAMPLE_COMPLEX_TOOL,
        tool_choice={"type": "function", "function": {"name": "execute_command"}},
    )
    assert p_fn["toolConfig"] == {
        "functionCallingConfig": {
            "mode": "ANY",
            "allowedFunctionNames": ["execute_command"],
        }
    }


def test_gemini_function_call_to_openai_tool_calls_non_stream_and_stream():
    """Verify Gemini functionCall responses convert cleanly to OpenAI tool_calls in both non-stream and SSE stream."""
    client = TestClient(main.app)
    mesh.clear()
    activity_tracker.clear()

    gemini_acc = AccountSubscription(
        id="gemini-api-1",
        provider="gemini",
        protocol="gemini",
        auth_type="api_key",
        status="active",
        api_key="AIzaSyDummyGeminiToolCallKey987654",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        proxy="direct",
        models=[SubscriptionModel(id="gemini-4-hydrogen", status="active")],
    )
    sub_cfg = SubscriptionsConfig(accounts=[gemini_acc])
    captured_requests = []

    class FakeNonStreamResp:
        status_code = 200
        text = "ok"

        def json(self):
            return {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {"text": "Checking file now."},
                                {"functionCall": {"name": "read_file", "args": {"path": "core/providers.py"}}},
                            ],
                        }
                    }
                ]
            }

    class FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            lines = [
                'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"Calling tools..."},{"functionCall":{"name":"read_file","args":{"path":"a.py"}}}]}}]}',
                'data: {"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"execute_command","args":{"command":"pytest -v"}}}]}}]}',
            ]
            for line in lines:
                yield line

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured_requests.append({"url": url, "json": json})
            return FakeNonStreamResp()

        def stream(self, method, url, headers=None, json=None):
            captured_requests.append({"url": url, "json": json})
            return FakeStreamResp()

    tools_def = [
        {
            "type": "function",
            "function": {
                "name": "read_file",
                "description": "Reads a file",
                "parameters": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {"path": {"type": ["string", "null"]}},
                    "required": ["path"],
                },
            },
        },
        SAMPLE_COMPLEX_TOOL[0],
    ]

    try:
        with patch.object(main.orchestrator, "mode", "cascade"), \
             patch.object(main.orchestrator, "architect_model", "gemini-4-hydrogen"), \
             patch("core.healer.config_healer.load_or_create", return_value=(sub_cfg, [])), \
             patch("core.orchestrator.httpx.AsyncClient", side_effect=lambda *a, **kw: FakeAsyncClient()):
            mesh.sync_active_accounts(sub_cfg.accounts)

            # 1. Non-stream IDE call EVEN when orchestrator.mode == "cascade"
            res = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Cline/3.0"},
                json={
                    "model": "gemini-4-hydrogen",
                    "messages": [{"role": "user", "content": "Inspect core/providers.py"}],
                    "tools": tools_def,
                    "tool_choice": "required",
                    "stream": False,
                },
            )
            assert res.status_code == 200
            body = res.json()
            assert body["choices"][0]["finish_reason"] == "tool_calls"
            tcs = body["choices"][0]["message"]["tool_calls"]
            assert len(tcs) == 1
            assert tcs[0]["function"]["name"] == "read_file"
            assert json.loads(tcs[0]["function"]["arguments"]) == {"path": "core/providers.py"}

            sent_payload = captured_requests[0]["json"]
            assert "tools" in sent_payload
            assert sent_payload["toolConfig"] == {"functionCallingConfig": {"mode": "ANY"}}
            assert "additionalProperties" not in json.dumps(sent_payload["tools"])

            # 2. Stream SSE with multiple functionCalls -> indices must increment monotonically (0, 1)
            res_stream = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Cline/3.0"},
                json={
                    "model": "gemini-4-hydrogen",
                    "messages": [{"role": "user", "content": "Read and test"}],
                    "tools": tools_def,
                    "stream": True,
                },
            )
            assert res_stream.status_code == 200
            streamed_tool_calls = []
            finish_reasons = []
            for line in res_stream.text.splitlines():
                if line.startswith("data: ") and line != "data: [DONE]":
                    chunk = json.loads(line[6:])
                    choice = chunk["choices"][0]
                    if choice.get("finish_reason"):
                        finish_reasons.append(choice["finish_reason"])
                    delta_tcs = (choice.get("delta") or {}).get("tool_calls") or []
                    streamed_tool_calls.extend(delta_tcs)

            assert [tc["index"] for tc in streamed_tool_calls] == [0, 1]
            assert [tc["function"]["name"] for tc in streamed_tool_calls] == ["read_file", "execute_command"]
            assert finish_reasons[-1] == "tool_calls"
            assert "data: [DONE]" in res_stream.text
    finally:
        mesh.clear()


def test_ide_tools_never_fall_back_to_cascade_text_or_standby_and_ollama_uses_api_chat(monkeypatch):
    """
    Verify:
    - mode='cascade' / model='cascade:architect' with tools never wraps request into cascade text prompt or Standby.
    - Full messages history (role='tool', assistant.tool_calls) reaches Gemini intact.
    - Ollama target with tools uses /api/chat and returns OpenAI tool_calls.
    - Unbacked model with tools raises explicit HTTP error instead of returning Standby/Demo text.
    """
    from core.config import config as app_cfg, ExecutionProfile
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_LOCAL)
    client = TestClient(main.app)
    mesh.clear()
    activity_tracker.clear()

    # 1. Unbacked web/unknown model with tools must NOT return Standby/Demo text
    with patch.object(main.orchestrator.ollama, "list_models", new=AsyncMock(return_value=[])), \
         patch.object(main.orchestrator.browser_engine, "query", new=AsyncMock(side_effect=AssertionError("Standby must not be called"))):
        res_err = client.post(
            "/v1/chat/completions",
            headers={"User-Agent": "Cline/3.0"},
            json={
                "model": "deepseek-chat",
                "messages": [{"role": "user", "content": "Read file"}],
                "tools": SAMPLE_COMPLEX_TOOL,
                "stream": False,
            },
        )
        assert res_err.status_code == 502
        assert "tools" in res_err.text.lower()

    # 2. Ollama local model with tools routes to send_chat (/api/chat) and preserves tool_calls
    with patch.object(main.orchestrator.ollama, "list_models", new=AsyncMock(return_value=["qwen2.5-coder:14b"])), \
         patch.object(
             main.orchestrator.ollama,
             "send_chat",
             new=AsyncMock(
                 return_value=(
                     "",
                     [
                         {
                             "index": 0,
                             "id": "call_ol_1",
                             "type": "function",
                             "function": {"name": "execute_command", "arguments": '{"command": "ls"}'},
                         }
                     ],
                 )
             ),
         ) as mock_ol_chat:
        res_ol = client.post(
            "/v1/chat/completions",
            headers={"User-Agent": "Cline/3.0"},
            json={
                "model": "qwen2.5-coder:14b",
                "messages": [
                    {"role": "system", "content": "You are Cline"},
                    {"role": "user", "content": "List files"},
                ],
                "tools": SAMPLE_COMPLEX_TOOL,
                "stream": False,
            },
        )
        assert res_ol.status_code == 200
        assert mock_ol_chat.called
        ol_data = res_ol.json()
        assert ol_data["choices"][0]["finish_reason"] == "tool_calls"
        assert ol_data["choices"][0]["message"]["tool_calls"][0]["function"]["name"] == "execute_command"

    # 3. Full conversation with role='tool' & assistant.tool_calls passes cleanly through Gemini even in mode='cascade'
    gemini_acc = AccountSubscription(
        id="gemini-api-2",
        provider="gemini",
        protocol="gemini",
        auth_type="api_key",
        status="active",
        api_key="AIzaSyDummyGeminiToolCallKey111222",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        proxy="direct",
        models=[SubscriptionModel(id="gemini-4-neon", status="active")],
    )
    sub_cfg = SubscriptionsConfig(accounts=[gemini_acc])
    captured = []

    class FakeOkResp:
        status_code = 200
        text = "ok"

        def json(self):
            return {"candidates": [{"content": {"role": "model", "parts": [{"text": "Done checking."}]}}]}

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured.append(json)
            return FakeOkResp()

    try:
        with patch.object(main.orchestrator, "mode", "cascade"), \
             patch.object(main.orchestrator, "architect_model", "gemini-4-neon"), \
             patch("core.healer.config_healer.load_or_create", return_value=(sub_cfg, [])), \
             patch("core.orchestrator.httpx.AsyncClient", return_value=FakeClient()):
            mesh.sync_active_accounts(sub_cfg.accounts)
            res_turn = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Cline/3.0"},
                json={
                    "model": "cascade:architect",
                    "messages": [
                        {"role": "system", "content": "Be concise."},
                        {"role": "user", "content": "Run command"},
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": "call_prev_1",
                                    "type": "function",
                                    "function": {"name": "execute_command", "arguments": '{"command":"pwd"}'},
                                }
                            ],
                        },
                        {"role": "tool", "tool_call_id": "call_prev_1", "content": "/workspace"},
                    ],
                    "tools": SAMPLE_COMPLEX_TOOL,
                    "stream": False,
                },
            )
            assert res_turn.status_code == 200
            sent = captured[0]
            assert sent["systemInstruction"]["parts"][0]["text"] == "Be concise."
            roles = [c["role"] for c in sent["contents"]]
            assert roles == ["user", "model", "user"]
            assert sent["contents"][1]["parts"][0]["functionCall"]["name"] == "execute_command"
            assert sent["contents"][2]["parts"][0]["functionResponse"]["name"] == "execute_command"
            assert "cascade" not in json.dumps(sent).lower()
    finally:
        mesh.clear()


@pytest.mark.asyncio
async def test_ollama_driver_api_chat_parses_tool_calls_non_stream_and_stream():
    """Verify OllamaDriver.send_chat and send_chat_stream use /api/chat and return OpenAI-formatted tool_calls."""
    from core.drivers.ollama import OllamaDriver

    driver = OllamaDriver(base_url="http://127.0.0.1:11434")
    captured_payloads = []

    class FakeOlResp:
        status_code = 200

        def raise_for_status(self):
            return None

        def json(self):
            return {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "read_file", "arguments": {"path": "main.py"}}}
                    ],
                },
                "done": True,
            }

    class FakeOlStreamResp:
        status_code = 200

        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            yield json.dumps({
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {"function": {"name": "execute_command", "arguments": {"command": "pytest -v"}}}
                    ],
                },
                "done": False,
            })
            yield json.dumps({"message": {"role": "assistant", "content": ""}, "done": True})

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            captured_payloads.append((url, json))
            return FakeOlResp()

        def stream(self, method, url, json=None):
            captured_payloads.append((url, json))
            return FakeOlStreamResp()

    with patch("core.drivers.ollama.httpx.AsyncClient", return_value=FakeClient()):
        content, tcs = await driver.send_chat(
            messages=[
                {
                    "role": "assistant",
                    "content": None,
                    "tool_calls": [{"id": "c1", "type": "function", "function": {"name": "read_file", "arguments": '{"path":"a.py"}'}}],
                },
                {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            ],
            model="ollama/qwen2.5-coder:14b",
            tools=SAMPLE_COMPLEX_TOOL,
        )
        assert content == ""
        assert len(tcs) == 1
        assert tcs[0]["function"]["name"] == "read_file"
        assert json.loads(tcs[0]["function"]["arguments"]) == {"path": "main.py"}
        assert captured_payloads[0][0].endswith("/api/chat")
        assert isinstance(captured_payloads[0][1]["messages"][0]["tool_calls"][0]["function"]["arguments"], dict)

        chunks = []
        async for ch in driver.send_chat_stream(
            messages=[{"role": "user", "content": "Run tests"}],
            model="qwen2.5-coder:14b",
            tools=SAMPLE_COMPLEX_TOOL,
        ):
            chunks.append(ch)
        assert any(isinstance(c, dict) and "__zca_tool_calls__" in c for c in chunks)
        tc_chunk = next(c["__zca_tool_calls__"] for c in chunks if isinstance(c, dict))
        assert tc_chunk[0]["index"] == 0
        assert tc_chunk[0]["function"]["name"] == "execute_command"


def test_gemini_thought_signature_cache_and_fallback_multiturn():
    """Verify thoughtSignature is captured from Gemini responses, injected into follow-up turns, and falls back safely."""
    # 1. Bounded cache eviction (>500 entries)
    for idx in range(510):
        remember_gemini_thought_signature(f"call_evict_{idx}", f"sig_{idx}")
    assert get_gemini_thought_signature("call_evict_0") is None
    assert get_gemini_thought_signature("call_evict_509") == "sig_509"

    # 2. Fallback when call_id is absent from cache (e.g. after server restart)
    _, _, _, uncached_payload = build_provider_chat_request(
        protocol="gemini",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        api_key="AIzaSyDummyGeminiTestKey1234567890",
        model_id="gemini-4-hydrogen",
        messages=[
            {"role": "user", "content": "Read main.py"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_missing_after_restart",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"main.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_missing_after_restart", "content": "ok"},
        ],
        tools=SAMPLE_COMPLEX_TOOL,
    )
    fc_part_fallback = uncached_payload["contents"][1]["parts"][0]
    assert fc_part_fallback["thoughtSignature"] == GEMINI_THOUGHT_SIG_FALLBACK

    # 3. End-to-end capture in both non-stream and SSE stream, followed by injection on next turn
    client = TestClient(main.app)
    mesh.clear()
    activity_tracker.clear()

    gemini_acc = AccountSubscription(
        id="gemini-sig-acc",
        provider="gemini",
        protocol="gemini",
        auth_type="api_key",
        status="active",
        api_key="AIzaSyDummyGeminiSigKey123456789",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        proxy="direct",
        models=[SubscriptionModel(id="gemini-4-hydrogen", status="active")],
    )
    sub_cfg = SubscriptionsConfig(accounts=[gemini_acc])
    captured_payloads = []
    call_counter = {"n": 0}

    class FakeNonStreamResp:
        status_code = 200
        text = "ok"

        def json(self):
            return {
                "candidates": [
                    {
                        "content": {
                            "role": "model",
                            "parts": [
                                {
                                    "functionCall": {"name": "execute_command", "args": {"command": "pwd"}},
                                    "thoughtSignature": "sig_nonstream_abc123",
                                }
                            ],
                        }
                    }
                ]
            }

    class FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            if call_counter["n"] == 1:
                yield 'data: {"candidates":[{"content":{"role":"model","parts":[{"functionCall":{"name":"execute_command","args":{"command":"ls"}},"thought_signature":"sig_stream_xyz789"}]}}]}'
            else:
                yield 'data: {"candidates":[{"content":{"role":"model","parts":[{"text":"All done."}]}}]}'

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, headers=None, json=None):
            captured_payloads.append(json)
            return FakeNonStreamResp()

        def stream(self, method, url, headers=None, json=None):
            call_counter["n"] += 1
            captured_payloads.append(json)
            return FakeStreamResp()

    try:
        with patch("core.healer.config_healer.load_or_create", return_value=(sub_cfg, [])), \
             patch("core.orchestrator.httpx.AsyncClient", side_effect=lambda *a, **kw: FakeClient()):
            mesh.sync_active_accounts(sub_cfg.accounts)

            # Turn 1 (non-stream) -> captures thoughtSignature under call_id
            r1 = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Cline/3.0"},
                json={
                    "model": "gemini-4-hydrogen",
                    "messages": [{"role": "user", "content": "Where am I?"}],
                    "tools": SAMPLE_COMPLEX_TOOL,
                    "stream": False,
                },
            )
            assert r1.status_code == 200
            tc_ns = r1.json()["choices"][0]["message"]["tool_calls"][0]
            assert get_gemini_thought_signature(tc_ns["id"]) == "sig_nonstream_abc123"

            # Turn 1b (SSE stream) -> captures thought_signature under streamed call_id
            r_stream = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Cline/3.0"},
                json={
                    "model": "gemini-4-hydrogen",
                    "messages": [{"role": "user", "content": "List files"}],
                    "tools": SAMPLE_COMPLEX_TOOL,
                    "stream": True,
                },
            )
            assert r_stream.status_code == 200
            streamed_id = None
            for line in r_stream.text.splitlines():
                if line.startswith("data: ") and line != "data: [DONE]":
                    chunk = json.loads(line[6:])
                    delta_tcs = (chunk["choices"][0].get("delta") or {}).get("tool_calls") or []
                    if delta_tcs:
                        streamed_id = delta_tcs[0]["id"]
            assert streamed_id is not None
            assert get_gemini_thought_signature(streamed_id) == "sig_stream_xyz789"

            # Turn 2 (Cline returns assistant.tool_calls without thoughtSignature + tool result)
            r2 = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Cline/3.0"},
                json={
                    "model": "gemini-4-hydrogen",
                    "messages": [
                        {"role": "user", "content": "List files"},
                        {
                            "role": "assistant",
                            "content": None,
                            "tool_calls": [
                                {
                                    "id": streamed_id,
                                    "type": "function",
                                    "function": {"name": "execute_command", "arguments": '{"command":"ls"}'},
                                }
                            ],
                        },
                        {"role": "tool", "tool_call_id": streamed_id, "content": "main.py"},
                    ],
                    "tools": SAMPLE_COMPLEX_TOOL,
                    "stream": True,
                },
            )
            assert r2.status_code == 200
            turn2_sent = captured_payloads[-1]
            assert turn2_sent["contents"][1]["parts"][0]["thoughtSignature"] == "sig_stream_xyz789"
    finally:
        mesh.clear()


def test_anthropic_sse_tool_use_concatenation_produces_valid_json():
    """Verify Anthropic SSE content_block_start + input_json_delta produces valid JSON without leading '{}'."""
    client = TestClient(main.app)
    mesh.clear()
    activity_tracker.clear()

    ant_acc = AccountSubscription(
        id="custom-1",
        provider="anthropic",
        protocol="anthropic",
        auth_type="api_key",
        status="active",
        api_key="sk-ant-test-sse-json-999999",
        base_url="https://api.anthropic.com/v1",
        proxy="direct",
        models=[SubscriptionModel(id="claude-sonnet-4-5", status="active")],
    )
    sub_cfg = SubscriptionsConfig(accounts=[ant_acc])

    sse_lines = [
        'data: {"type":"content_block_start","index":0,"content_block":{"type":"tool_use","id":"toolu_01","name":"read_file","input":{}}}',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"{\\"path\\":"}}',
        'data: {"type":"content_block_delta","index":0,"delta":{"type":"input_json_delta","partial_json":"\\"main.py\\"}"}}',
        'data: {"type":"content_block_stop","index":0}',
        'data: {"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":"toolu_02","name":"execute_command","input":{"command":"pwd"}}}',
        'data: {"type":"content_block_stop","index":1}',
    ]

    class FakeStreamResp:
        status_code = 200

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for l in sse_lines:
                yield l

    class FakeClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None, json=None):
            return FakeStreamResp()

    try:
        with patch("core.healer.config_healer.load_or_create", return_value=(sub_cfg, [])), \
             patch("core.orchestrator.httpx.AsyncClient", return_value=FakeClient()):
            mesh.sync_active_accounts(sub_cfg.accounts)
            res = client.post(
                "/v1/chat/completions",
                headers={"User-Agent": "Cline/3.0"},
                json={
                    "model": "claude-sonnet-4-5",
                    "messages": [{"role": "user", "content": "Read main.py"}],
                    "tools": SAMPLE_COMPLEX_TOOL,
                    "stream": True,
                },
            )
            assert res.status_code == 200

            assembled_args = {}
            for line in res.text.splitlines():
                if line.startswith("data: ") and line != "data: [DONE]":
                    chunk = json.loads(line[6:])
                    delta_tcs = (chunk["choices"][0].get("delta") or {}).get("tool_calls") or []
                    for tc in delta_tcs:
                        idx = tc["index"]
                        part = (tc.get("function") or {}).get("arguments") or ""
                        assembled_args[idx] = assembled_args.get(idx, "") + part

            assert json.loads(assembled_args[0]) == {"path": "main.py"}
            assert json.loads(assembled_args[1]) == {"command": "pwd"}
    finally:
        mesh.clear()


def test_quota_mesh_per_model_429_cooldown_isolation():
    """Verify HTTP 429 cooldown is isolated to (key, model) and does not block other models on the same key."""
    from core.mesh import QuotaMesh

    q = QuotaMesh()
    acc = AccountSubscription(
        id="gemini-shared",
        provider="gemini",
        protocol="gemini",
        auth_type="api_key",
        status="active",
        api_key="AIzaSySharedKey1234567890",
        models=[
            SubscriptionModel(id="gemini-4-neon", status="active"),
            SubscriptionModel(id="gemini-4-hydrogen", status="active"),
        ],
    )
    q.sync_active_accounts([acc])

    # Trip only gemini-4-neon via HTTP 429
    q.report_failure("gemini", "AIzaSySharedKey1234567890", status_code=429, model="gemini-4-neon")

    assert q.get_active_key_state("gemini", model="gemini-4-neon") is None
    st_hydro = q.get_active_key_state("gemini", model="gemini-4-hydrogen")
    assert st_hydro is not None
    assert st_hydro.key == "AIzaSySharedKey1234567890"

    # 401/403 must still trip the entire key across all models
    q.report_failure("gemini", "AIzaSySharedKey1234567890", status_code=401, model="gemini-4-hydrogen")
    assert q.get_active_key_state("gemini", model="gemini-4-hydrogen") is None



def test_ollama_extract_tool_calls_from_text_formats_and_validation():
    """Verify _extract_tool_calls_from_text handles raw JSON, arrays, <tool_call>, ```json```, and rejects invalid cases."""
    from core.drivers.ollama import OllamaDriver

    allowed = {"read_files", "execute_command"}

    # 1. Raw JSON object (qwen2.5-coder:14b typical output)
    raw_obj = '{"name": "read_files", "arguments": {"files": [{"path": "core/drivers/ollama.py", "start_line": 1, "end_line": 100}]}}'
    res_obj = OllamaDriver._extract_tool_calls_from_text(raw_obj, allowed)
    assert res_obj is not None and len(res_obj) == 1
    assert res_obj[0]["type"] == "function"
    assert res_obj[0]["id"].startswith("call_")
    assert res_obj[0]["function"]["name"] == "read_files"
    assert json.loads(res_obj[0]["function"]["arguments"]) == {
        "files": [{"path": "core/drivers/ollama.py", "start_line": 1, "end_line": 100}]
    }

    # 2. JSON array with arguments as JSON string
    raw_arr = json.dumps([
        {"name": "read_files", "arguments": {"files": [{"path": "a.py"}]}},
        {"name": "execute_command", "arguments": '{"command": "pytest -v"}'},
    ])
    res_arr = OllamaDriver._extract_tool_calls_from_text(raw_arr, allowed)
    assert res_arr is not None and len(res_arr) == 2
    assert [tc["index"] for tc in res_arr] == [0, 1]
    assert res_arr[1]["function"]["name"] == "execute_command"
    assert json.loads(res_arr[1]["function"]["arguments"]) == {"command": "pytest -v"}

    # 3. <tool_call>...</tool_call> blocks
    tc_tagged = '<tool_call>\n{"name": "execute_command", "arguments": {"command": "ls"}}\n</tool_call>'
    res_tag = OllamaDriver._extract_tool_calls_from_text(tc_tagged, allowed)
    assert res_tag is not None and len(res_tag) == 1
    assert res_tag[0]["function"]["name"] == "execute_command"

    # 4. Markdown ```json ... ``` block
    md_block = '```json\n{"name": "read_files", "arguments": {"files": [{"path": "main.py"}]}}\n```'
    res_md = OllamaDriver._extract_tool_calls_from_text(md_block, allowed)
    assert res_md is not None and len(res_md) == 1
    assert res_md[0]["function"]["name"] == "read_files"

    # 5. Negative cases: disallowed tool name, missing arguments, invalid JSON, non-tool JSON
    assert OllamaDriver._extract_tool_calls_from_text('{"name": "unknown_tool", "arguments": {}}', allowed) is None
    assert OllamaDriver._extract_tool_calls_from_text('{"name": "read_files"}', allowed) is None
    assert OllamaDriver._extract_tool_calls_from_text('{"name": "read_files", "arguments": "not-json"}', allowed) is None
    assert OllamaDriver._extract_tool_calls_from_text('{"hello": "world"}', allowed) is None
    assert OllamaDriver._extract_tool_calls_from_text(raw_obj, set()) is None

