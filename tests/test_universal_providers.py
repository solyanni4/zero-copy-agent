import json
import os
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
import yaml
from fastapi.testclient import TestClient

from main import app
from core.healer import ConfigHealer
from core.orchestrator import HybridOrchestrator
from core.providers import (
    build_httpx_client_kwargs,
    build_provider_chat_request,
    discover_remote_models,
    normalize_base_url,
    normalize_protocol,
    resolve_http_proxy,
)


def test_resolve_http_proxy_never_passes_mode_strings(monkeypatch):
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:7890")

    assert resolve_http_proxy("direct", "https://api.openai.com/v1") is None
    assert resolve_http_proxy("none", "https://api.openai.com/v1") is None
    assert resolve_http_proxy("off", "https://api.openai.com/v1") is None

    assert resolve_http_proxy("auto", "https://api.openai.com/v1") == "http://127.0.0.1:7890"
    assert resolve_http_proxy("", "https://api.openai.com/v1") == "http://127.0.0.1:7890"
    assert resolve_http_proxy("socks5://127.0.0.1:1080", "https://api.openai.com/v1") == "socks5://127.0.0.1:1080"
    assert resolve_http_proxy("auto", "http://127.0.0.1:1234/v1") is None

    direct_kwargs = build_httpx_client_kwargs("direct", "https://api.openai.com/v1", 5.0)
    assert "proxy" not in direct_kwargs
    assert direct_kwargs["trust_env"] is False

    auto_kwargs = build_httpx_client_kwargs("auto", "https://api.openai.com/v1", 5.0)
    assert auto_kwargs["proxy"] == "http://127.0.0.1:7890"
    assert auto_kwargs["trust_env"] is False


def test_normalize_base_url_preserves_custom_paths():
    assert normalize_base_url("https://api.openai.com", "openai_compatible") == "https://api.openai.com/v1"
    assert normalize_base_url("https://api.openai.com/v1", "openai_compatible") == "https://api.openai.com/v1"
    assert normalize_base_url("https://openrouter.ai/api/v1", "openai_compatible") == "https://openrouter.ai/api/v1"
    assert normalize_base_url("https://gateway.local/custom-llm/proxy", "openai_compatible") == "https://gateway.local/custom-llm/proxy"
    assert normalize_base_url("https://api.openai.com/v1/chat/completions", "openai_compatible") == "https://api.openai.com/v1"

    assert normalize_base_url("https://api.aiprimetech.io", "anthropic") == "https://api.aiprimetech.io/v1"
    assert normalize_base_url("https://api.aiprimetech.io/v1", "anthropic") == "https://api.aiprimetech.io/v1"
    assert normalize_base_url("https://api.anthropic.com/v1/messages", "anthropic") == "https://api.anthropic.com/v1"
    assert normalize_base_url("https://proxy.example.org/claude-gw", "anthropic") == "https://proxy.example.org/claude-gw"

    assert normalize_base_url("https://generativelanguage.googleapis.com", "gemini") == "https://generativelanguage.googleapis.com/v1beta"
    assert normalize_base_url("https://generativelanguage.googleapis.com/v1beta/openai", "gemini") == "https://generativelanguage.googleapis.com/v1beta"
    assert normalize_protocol("anthropic") == "anthropic"
    assert normalize_protocol("gemini") == "gemini"


def test_healer_atomic_save_pid_uuid_cleanup_and_custom_fields(tmp_path: Path):
    target_yaml = tmp_path / "subscriptions.yaml"
    healer = ConfigHealer(target_path=target_yaml)

    acc1, _ = healer.add_account_key(
        provider="custom",
        name="custom-local",
        protocol="openai_compatible",
        api_key="sk-local-custom-key-12345",
        base_url="http://127.0.0.1:1234",
        proxy="direct",
        models=["local-qwen-32b"],
        alias="Custom Local"
    )
    assert acc1.provider == "custom-local"
    assert acc1.protocol == "openai_compatible"
    assert acc1.base_url == "http://127.0.0.1:1234/v1"
    assert acc1.proxy == "direct"
    assert [m.id for m in acc1.models] == ["local-qwen-32b"]

    acc2, _ = healer.add_account_key(
        provider="custom",
        name="aiprimetech",
        protocol="anthropic",
        api_key="sk-ant-prime-key-12345678",
        base_url="https://api.aiprimetech.io",
        proxy="auto",
        models=["claude-sonnet-5-5"],
        alias="AiPrimeTech"
    )
    assert acc2.provider == "aiprimetech"
    assert acc2.protocol == "anthropic"
    assert acc2.base_url == "https://api.aiprimetech.io/v1"
    assert acc2.proxy == "auto"
    assert [m.id for m in acc2.models] == ["claude-sonnet-5-5"]

    # No leftover temp files remain after atomic_save
    tmp_leftovers = list(tmp_path.glob("*.tmp"))
    assert tmp_leftovers == []
    assert (tmp_path / "subscriptions.yaml.bak").exists()

    reloaded = yaml.safe_load(target_yaml.read_text(encoding="utf-8"))
    assert len(reloaded["accounts"]) == 2


def test_api_add_custom_providers_models_and_ping_proxies(monkeypatch):
    from core.config import ExecutionProfile, config as app_cfg
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.PAID_ESCALATION)
    client = TestClient(app)
    created_ids = []
    try:
        # 1. Add custom openai_compatible provider with proxy="direct" and manual models
        r1 = client.post("/v1/providers/keys", json={
            "provider": "custom",
            "name": "openrouter-gw",
            "protocol": "openai_compatible",
            "base_url": "https://openrouter.ai/api/v1",
            "api_key": "sk-or-test-key-1234567890",
            "proxy": "direct",
            "models": ["custom/my-router-model"],
            "alias": "OpenRouter GW"
        })
        assert r1.status_code == 200
        d1 = r1.json()
        assert d1["status"] == "ok"
        assert d1["protocol"] == "openai_compatible"
        assert d1["proxy"] == "direct"
        created_ids.append(d1["account_id"])

        # 2. Add custom anthropic provider with proxy="auto"
        r2 = client.post("/v1/providers/keys", json={
            "name": "aiprimetech",
            "protocol": "anthropic",
            "base_url": "https://api.aiprimetech.io",
            "api_key": "sk-ant-test-key-1234567890",
            "proxy": "auto",
            "models": ["claude-sonnet-5-5"]
        })
        assert r2.status_code == 200
        d2 = r2.json()
        assert d2["protocol"] == "anthropic"
        assert d2["base_url"] == "https://api.aiprimetech.io/v1"
        assert d2["proxy"] == "auto"
        created_ids.append(d2["account_id"])

        # 3. Verify all added models immediately appear in /v1/models
        models_res = client.get("/v1/models")
        assert models_res.status_code == 200
        model_ids = [m["id"] for m in models_res.json()["data"]]
        assert "custom/my-router-model" in model_ids
        assert "claude-sonnet-5-5" in model_ids

        # 4. Ping with proxy="direct" even when HTTPS_PROXY is set -> no proxy passed to httpx
        captured_kwargs = []
        original_async_client = pytest.importorskip("httpx").AsyncClient

        class FakeAsyncClient:
            def __init__(self, **kwargs):
                captured_kwargs.append(kwargs)

            async def __aenter__(self):
                return self

            async def __aexit__(self, *args):
                return False

            async def get(self, url, headers=None):
                resp = MagicMock()
                resp.status_code = 200
                resp.json.return_value = {"data": [{"id": "claude-sonnet-5-5"}]}
                return resp

        with patch.dict(os.environ, {"HTTPS_PROXY": "http://127.0.0.1:7890"}):
            with patch("core.providers.httpx.AsyncClient", side_effect=lambda **kw: FakeAsyncClient(**kw)):
                ping_direct = client.post(f"/v1/providers/accounts/{d1['account_id']}/ping")
                assert ping_direct.status_code == 200
                assert ping_direct.json()["status"] == "ok"
                assert "proxy" not in captured_kwargs[-1]
                assert captured_kwargs[-1]["trust_env"] is False

                ping_auto = client.post(f"/v1/providers/accounts/{d2['account_id']}/ping")
                assert ping_auto.status_code == 200
                assert ping_auto.json()["status"] == "ok"
                assert captured_kwargs[-1]["proxy"] == "http://127.0.0.1:7890"
    finally:
        for aid in created_ids:
            client.delete(f"/v1/providers/accounts/{aid}")


@pytest.mark.asyncio
async def test_discover_and_stream_all_three_protocols(tmp_path: Path, monkeypatch):
    # Test model discovery for gemini and anthropic
    mock_client = AsyncMock()
    gemini_resp = MagicMock()
    gemini_resp.status_code = 200
    gemini_resp.json.return_value = {
        "models": [
            {"name": "models/gemini-2.5-pro", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/text-embedding-004", "supportedGenerationMethods": ["embedContent"]},
        ]
    }
    mock_client.get.return_value = gemini_resp

    with patch("core.providers.httpx.AsyncClient") as mock_ac:
        mock_ac.return_value.__aenter__.return_value = mock_client
        g_models = await discover_remote_models(
            "https://generativelanguage.googleapis.com/v1beta",
            "AIzaTestKey12345678",
            protocol="gemini",
            proxy="direct"
        )
        assert g_models == ["gemini-2.5-pro"]

    # Build request payloads with multi-turn messages for all 3 protocols
    msgs = [
        {"role": "system", "content": "Be concise."},
        {"role": "user", "content": "Hi"},
        {"role": "assistant", "content": "Hello!"},
        {"role": "user", "content": "Next"},
    ]
    p_oai, u_oai, h_oai, body_oai = build_provider_chat_request("openai_compatible", "https://api.example.com", "k1", "m1", msgs, stream=True)
    assert p_oai == "openai_compatible"
    assert u_oai == "https://api.example.com/v1/chat/completions"
    assert len(body_oai["messages"]) == 4
    assert body_oai["stream"] is True

    p_ant, u_ant, h_ant, body_ant = build_provider_chat_request("anthropic", "https://api.aiprimetech.io", "k2", "claude-sonnet-5-5", msgs, stream=True)
    assert p_ant == "anthropic"
    assert u_ant == "https://api.aiprimetech.io/v1/messages"
    assert h_ant["x-api-key"] == "k2"
    assert h_ant["Authorization"] == "Bearer k2"
    assert body_ant["system"] == "Be concise."
    assert len(body_ant["messages"]) == 3
    assert body_ant["stream"] is True

    p_gem, u_gem, h_gem, body_gem = build_provider_chat_request("gemini", "https://generativelanguage.googleapis.com", "k3", "gemini-2.5-flash", msgs, stream=True)
    assert p_gem == "gemini"
    assert u_gem == "https://generativelanguage.googleapis.com/v1beta/models/gemini-2.5-flash:streamGenerateContent?alt=sse"
    assert h_gem["x-goog-api-key"] == "k3"
    assert body_gem["systemInstruction"]["parts"][0]["text"] == "Be concise."
    assert body_gem["contents"][1]["role"] == "model"


@pytest.mark.asyncio
async def test_orchestrator_streams_anthropic_and_gemini_and_preserves_messages():
    from core.mesh import mesh
    from core.healer import AccountSubscription, SubscriptionModel, SubscriptionsConfig

    orch = HybridOrchestrator(browser_engine=MagicMock(is_ready=False))
    orch.dlp_enabled = False
    orch.compression_enabled = False

    ant_acc = AccountSubscription(
        id="aiprimetech",
        provider="aiprimetech",
        protocol="anthropic",
        auth_type="api_key",
        status="active",
        api_key="sk-prime-secret-12345",
        base_url="https://api.aiprimetech.io/v1",
        proxy="direct",
        models=[SubscriptionModel(id="claude-sonnet-5-5", status="active")]
    )
    gem_acc = AccountSubscription(
        id="gemini-direct",
        provider="gemini-direct",
        protocol="gemini",
        auth_type="api_key",
        status="active",
        api_key="AIzaSySecretKey12345",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        proxy="direct",
        models=[SubscriptionModel(id="gemini-2.5-pro", status="active")]
    )
    sub_cfg = SubscriptionsConfig(accounts=[ant_acc, gem_acc])

    class FakeStreamResponse:
        def __init__(self, lines):
            self.status_code = 200
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for l in self._lines:
                yield l

    class FakeClient:
        def __init__(self, lines):
            self._lines = lines

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, headers=None, json=None):
            return FakeStreamResponse(self._lines)

    # 1. Verify _detect_provider routes claude-sonnet-5-5 to aiprimetech (not default anthropic!)
    with patch("core.healer.config_healer.load_or_create", return_value=(sub_cfg, [])):
        mesh.sync_active_accounts(sub_cfg.accounts)
        assert orch._detect_provider("claude-sonnet-5-5") == "aiprimetech"

        ant_sse = [
            'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Hello "}}',
            'data: {"type":"content_block_delta","delta":{"type":"text_delta","text":"Anthropic!"}}'
        ]
        with patch("core.orchestrator.httpx.AsyncClient", return_value=FakeClient(ant_sse)):
            out = []
            async for tok in orch.query_stream(
                "Hi", "claude-sonnet-5-5", inject_signature=False,
                messages=[{"role": "system", "content": "Sys"}, {"role": "user", "content": "Hi"}]
            ):
                out.append(tok)
            assert "".join(out) == "Hello Anthropic!"

        gem_sse = [
            'data: {"candidates":[{"content":{"parts":[{"text":"Hello "}]}}]}',
            'data: {"candidates":[{"content":{"parts":[{"text":"Gemini!"}]}}]}'
        ]
        with patch("core.orchestrator.httpx.AsyncClient", return_value=FakeClient(gem_sse)):
            out_g = []
            async for tok in orch.query_stream(
                "Hi", "gemini-2.5-pro", inject_signature=False,
                messages=[{"role": "user", "content": "Hi"}]
            ):
                out_g.append(tok)
            assert "".join(out_g) == "Hello Gemini!"
    mesh.clear()


def test_chat_completions_passes_full_history_and_ui_has_modal_controls():
    client = TestClient(app)

    # UI modal elements present
    ui_html = client.get("/").text
    assert "add-key-protocol" in ui_html
    assert "add-key-proxy-mode" in ui_html
    assert "add-key-models" in ui_html
    assert "btn-probe-provider" in ui_html

    # Full multi-turn messages history passes through /v1/chat/completions
    captured = {}

    async def fake_query(prompt, model_id, req_id="", inject_signature=True, messages=None):
        captured["prompt"] = prompt
        captured["messages"] = messages
        return "OK"

    with patch("main.orchestrator.query", side_effect=fake_query):
        res = client.post("/v1/chat/completions", json={
            "model": "mock-test",
            "stream": False,
            "messages": [
                {"role": "system", "content": "You are terse."},
                {"role": "user", "content": "First Q"},
                {"role": "assistant", "content": "First A"},
                {"role": "user", "content": "Second Q"},
            ]
        })
        assert res.status_code == 200
        assert len(captured["messages"]) == 4
        assert captured["messages"][0]["role"] == "system"
        assert "First Q" in captured["prompt"]
        assert "Second Q" in captured["prompt"]
