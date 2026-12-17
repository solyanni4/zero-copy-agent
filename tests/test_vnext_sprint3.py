import asyncio
import json
from types import SimpleNamespace

import httpx
import pytest

from core.browser_session import BrowserSessionEngine
from core.config import ExecutionPolicyConfig, ExecutionProfile
from core.drivers.ollama import OllamaDriver
from core.mcp_server import _DELEGATE_IDEMPOTENCY_CACHE, execute_zca_delegate
from core.models import ModelCard
from core.orchestrator import HybridOrchestrator
from core.providers import AnthropicAdapter, BudgetGuard, build_httpx_client_kwargs


@pytest.mark.asyncio
async def test_unified_route_reads_snapshot_without_loopback_and_enforces_profile():
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_LOCAL, cross_provider_fallback=False)
    orch._last_route_meta = {"actual_model": "ollama/qwen2.5-coder:14b", "provider": "ollama"}
    orch._detect_provider = lambda m: "ollama"

    called = []

    async def _fake_query(prompt, model_id, req_id=""):
        called.append((prompt, model_id, req_id))
        return "routed_ok"

    orch.query = _fake_query
    snap = (ModelCard(id="qwen2.5-coder:14b", owned_by="zero-copy-agent:ollama"),)

    res = await orch.route("fix bug", profile="local", snapshot=snap, req_id="r1")
    assert res["status"] == "ok"
    assert res["text"] == "routed_ok"
    assert called[0][1] == "ollama/qwen2.5-coder:14b"

    # Requesting disallowed provider in web_local returns PROVIDER_NOT_ALLOWED
    denied = await orch.route("fix bug", profile="fast", snapshot=snap, allowed_providers={"google_api"})
    assert denied["status"] == "PROVIDER_NOT_ALLOWED"


@pytest.mark.asyncio
async def test_zca_delegate_narrowing_depth_idempotency_and_timeout_from_execution():
    _DELEGATE_IDEMPOTENCY_CACHE.clear()
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_LOCAL, cross_provider_fallback=False)
    orch._last_route_meta = {"actual_model": "ollama/qwen2.5-coder:14b", "provider": "ollama"}
    orch._detect_provider = lambda m: "ollama"

    calls = []

    async def _fake_query(prompt, model_id, req_id=""):
        calls.append((prompt, model_id))
        return f"done:{model_id}"

    orch.query = _fake_query

    # 1. Parent allows {ollama, chrome_bridge}; child requests {google_api} -> PROVIDER_NOT_ALLOWED
    out_denied = json.loads(
        await execute_zca_delegate(
            orch,
            {
                "prompt": "do task",
                "allowed_providers": ["google_api"],
                "parent_allowed_providers": ["ollama", "chrome_bridge"],
            },
            mcp_req_id="m1",
        )
    )
    assert out_denied["status"] == "PROVIDER_NOT_ALLOWED"

    # 2. Max depth guard
    out_depth = json.loads(
        await execute_zca_delegate(
            orch,
            {"prompt": "do task", "depth": 4, "max_depth": 3},
            mcp_req_id="m2",
        )
    )
    assert out_depth["status"] == "MAX_DEPTH_EXCEEDED"

    # 3. Idempotency key + pre_decomposed
    r1 = await execute_zca_delegate(
        orch,
        {
            "prompt": "subtask",
            "profile": "local",
            "pre_decomposed": True,
            "idempotency_key": "idem-123",
        },
        mcp_req_id="m3",
    )
    r2 = await execute_zca_delegate(
        orch,
        {
            "prompt": "subtask",
            "profile": "local",
            "pre_decomposed": True,
            "idempotency_key": "idem-123",
        },
        mcp_req_id="m4",
    )
    assert r1 == r2
    assert "qwen2.5-coder:14b" in r1
    assert len(calls) == 1
    assert calls[0][0].startswith("[PRE_DECOMPOSED]")


@pytest.mark.asyncio
async def test_chrome_bridge_per_tab_concurrency_and_unique_request_id():
    active = 0
    max_active = 0
    seen_req_ids = []

    async def _fake_bridge_cb(prompt, model_id, request_id=None):
        nonlocal active, max_active
        active += 1
        max_active = max(max_active, active)
        seen_req_ids.append(request_id)
        await asyncio.sleep(0.03)
        active -= 1
        return {"ok": True, "text": f"ok:{request_id}"}

    eng = BrowserSessionEngine()
    eng._bridge_send_cb = _fake_bridge_cb
    res1, res2 = await asyncio.gather(
        eng._execute_bridge_query("p1", "gemini-4-argon", "gemini-web-primary", "gemini"),
        eng._execute_bridge_query("p2", "gemini-4-argon", "gemini-web-primary", "gemini"),
    )
    assert max_active == 1
    assert len(seen_req_ids) == 2
    assert seen_req_ids[0] and seen_req_ids[1] and seen_req_ids[0] != seen_req_ids[1]
    assert res1.startswith("ok:cb-") and res2.startswith("ok:cb-")


@pytest.mark.asyncio
async def test_ollama_max_parallel_1_and_httpx_retries_zero(monkeypatch):
    kwargs = build_httpx_client_kwargs("direct", "http://127.0.0.1:11434/api/chat", 10.0)
    assert isinstance(kwargs["transport"], httpx.AsyncHTTPTransport)
    assert kwargs["transport"]._pool._retries == 0

    active = 0
    max_active = 0
    payloads = []

    class _Resp:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            return {"message": {"content": "ok"}}

    class _Client:
        def __init__(self, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            nonlocal active, max_active
            active += 1
            max_active = max(max_active, active)
            payloads.append(json)
            await asyncio.sleep(0.03)
            active -= 1
            return _Resp()

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    drv = OllamaDriver()
    assert drv.max_parallel == 1
    await asyncio.gather(
        drv.send_prompt("a", model="qwen2.5-coder:14b"),
        drv.send_prompt("b", model="qwen2.5-coder:14b"),
    )
    assert max_active == 1
    assert all(
        p["keep_alive"] == "10m"
        and p["options"]["num_ctx"] == 8192
        and p["options"]["num_predict"] == 8192
        for p in payloads
    )


def test_sprint4_anthropic_adapter_and_budget_guard_scaffold():
    guard = BudgetGuard(max_budget_usd=1.0)
    assert guard.reserve("r1", 0.6) is True
    assert guard.reserve("r2", 0.5) is False
    guard.commit("r1", 0.4)
    assert guard.reserve("r2", 0.5) is True
    guard.release("r2")
    assert round(guard.spent_usd, 2) == 0.40
    assert round(guard.reserved_usd, 2) == 0.0

    adapter = AnthropicAdapter(budget_guard=guard)
    assert adapter.MODE == "escalation_only"
    rl = adapter.parse_ratelimit_headers({"Anthropic-RateLimit-Requests-Remaining": "42", "X-Other": "ignored"})
    assert rl == {"anthropic-ratelimit-requests-remaining": "42"}

    payload = adapter.build_request_payload(
        messages=[{"role": "user", "content": "hi"}],
        system_prompt="sys",
        tools=[{"name": "t1", "input_schema": {"type": "object"}}],
    )
    assert payload["model"] == "claude-sonnet-5-5"
    assert payload["system"][0]["cache_control"] == {"type": "ephemeral", "ttl": "1h"}
    for forbidden in ("temperature", "top_p", "top_k", "tool_choice"):
        assert forbidden not in payload
