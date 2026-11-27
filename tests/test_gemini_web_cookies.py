import asyncio
import logging
import sys
import types
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from core.drivers.gemini_web_cookies import (
    GeminiWebCookiesDriver,
    GeminiWebCookiesError,
    format_messages_stateless,
    gemini_web_cookies_pool,
)
from core.healer import ConfigHealer
from core.orchestrator import HybridOrchestrator
import main


def _install_fake_gemini_webapi(monkeypatch, client_factory):
    fake_mod = types.ModuleType("gemini_webapi")
    fake_mod.GeminiClient = client_factory
    monkeypatch.setitem(sys.modules, "gemini_webapi", fake_mod)


@pytest.mark.asyncio
async def test_gemini_web_cookies_stream_and_stateless_history(monkeypatch):
    """Streaming deltas work via generate_content_stream, messages are flattened statelessly, and proxy='direct' -> None."""
    captured = {}

    class FakeGeminiClient:
        def __init__(self, secure_1psid=None, secure_1psidts=None, proxy=None, **kwargs):
            captured["psid"] = secure_1psid
            captured["psidts"] = secure_1psidts
            captured["proxy"] = proxy

        async def init(self, **kwargs):
            captured["auto_refresh"] = kwargs.get("auto_refresh")

        async def generate_content_stream(self, prompt, **kwargs):
            captured["prompt"] = prompt
            for delta in ["Привет, ", "мир!"]:
                yield SimpleNamespace(text_delta=delta)

    _install_fake_gemini_webapi(monkeypatch, FakeGeminiClient)

    driver = GeminiWebCookiesDriver(
        account_id="gw-1",
        secure_1psid="psid-secret-1234567890",
        secure_1psidts="",  # optional -> None
        proxy="direct",
    )
    msgs = [
        {"role": "system", "content": "Be concise."},
        {"role": "user", "content": "First question"},
        {"role": "assistant", "content": "First answer"},
        {"role": "user", "content": "Second question"},
    ]

    chunks = []
    async for tok in driver.stream(msgs):
        chunks.append(tok)

    assert "".join(chunks) == "Привет, мир!"
    assert captured["psid"] == "psid-secret-1234567890"
    assert captured["psidts"] is None
    assert captured["proxy"] is None
    assert captured["auto_refresh"] is True
    assert "System Instructions:\nBe concise." in captured["prompt"]
    assert "User:\nFirst question" in captured["prompt"]
    assert "Assistant:\nFirst answer" in captured["prompt"]
    assert "User:\nSecond question" in captured["prompt"]


@pytest.mark.asyncio
async def test_gemini_web_cookies_concurrent_requests_serialized_by_lock(monkeypatch):
    """Two concurrent requests on the same account run strictly sequentially via asyncio.Lock."""
    timeline = []

    class FakeLockClient:
        def __init__(self, **kwargs):
            pass

        async def init(self, **kwargs):
            pass

        async def generate_content_stream(self, prompt, **kwargs):
            tag = "req1" if "one" in prompt else "req2"
            timeline.append(f"start:{tag}")
            await asyncio.sleep(0.05)
            yield SimpleNamespace(text_delta=f"ok:{tag}")
            timeline.append(f"end:{tag}")

    _install_fake_gemini_webapi(monkeypatch, FakeLockClient)

    driver = GeminiWebCookiesDriver(
        account_id="gw-lock",
        secure_1psid="psid-lock-1234567890",
        proxy="auto",
    )

    async def collect(text):
        out = []
        async for chunk in driver.stream([{"role": "user", "content": text}]):
            out.append(chunk)
        return "".join(out)

    r1, r2 = await asyncio.gather(collect("one"), collect("two"))
    assert r1 == "ok:req1"
    assert r2 == "ok:req2"
    # Second request must start only after the first one finishes
    assert timeline in (
        ["start:req1", "end:req1", "start:req2", "end:req2"],
        ["start:req2", "end:req2", "start:req1", "end:req1"],
    )


@pytest.mark.asyncio
async def test_gemini_web_cookies_airgap_and_auth_required_no_fallback(monkeypatch, tmp_path):
    """Air-Gap blocks gemini-web, and invalid cookies raise explicit auth_required without fallback to Ollama/Mock."""
    class AuthFailError(Exception):
        pass

    class FailingAuthClient:
        def __init__(self, **kwargs):
            pass

        async def init(self, **kwargs):
            raise AuthFailError("AuthError: invalid cookie __Secure-1PSID")

    _install_fake_gemini_webapi(monkeypatch, FailingAuthClient)

    healer = ConfigHealer(target_path=tmp_path / "subscriptions.yaml")
    healer.add_account_key(
        provider="gemini-web",
        name="gemini-web-1",
        protocol="gemini_web_cookies",
        secure_1psid="psid-expired-99999999",
        secure_1psidts="psidts-expired-888888",
        proxy="direct",
        models=["gemini-web"],
    )

    monkeypatch.setattr("core.orchestrator.config_healer", healer)
    gemini_web_cookies_pool._drivers.clear()

    mock_engine = MagicMock()
    mock_engine.is_ready = True
    orch = HybridOrchestrator(browser_engine=mock_engine)
    orch.mode = "manual"
    orch.ollama.list_models = AsyncMock(return_value=[])

    # 1. Air-Gap block
    orch.air_gapped = True
    with pytest.raises(RuntimeError, match="Air-Gap"):
        await orch.query("hello", model_id="gemini-web", inject_signature=False)

    # 2. Invalid cookies -> explicit auth_required (no fallback to browser/mock/ollama)
    orch.air_gapped = False
    with pytest.raises(RuntimeError, match="auth_required"):
        await orch.query("hello", model_id="gemini-web", inject_signature=False)


def test_gemini_web_cookies_never_leak_secrets_in_logs_or_api_responses(monkeypatch, tmp_path, caplog):
    """Cookie values never appear in logs, /v1/providers/keys, /v1/subscriptions, or /v1/ui/status."""
    secret_psid = "SUPER_SECRET_PSID_VALUE_XYZ123"
    secret_psidts = "SUPER_SECRET_PSIDTS_VALUE_ABC789"

    healer = ConfigHealer(target_path=tmp_path / "subscriptions.yaml")
    monkeypatch.setattr("main.config_healer", healer)
    monkeypatch.setattr("core.ui_api.config_healer", healer, raising=False)
    monkeypatch.setattr("core.registry.config_healer", healer, raising=False)

    client = TestClient(main.app)

    with caplog.at_level(logging.DEBUG):
        res_add = client.post(
            "/v1/providers/keys",
            json={
                "provider": "gemini-web",
                "name": "gemini-web-1",
                "protocol": "gemini_web_cookies",
                "secure_1psid": secret_psid,
                "secure_1psidts": secret_psidts,
                "proxy": "direct",
                "models": ["gemini-web"],
            },
        )
        assert res_add.status_code == 200
        assert secret_psid not in res_add.text
        assert secret_psidts not in res_add.text

        res_keys = client.get("/v1/providers/keys")
        assert res_keys.status_code == 200
        assert secret_psid not in res_keys.text
        assert secret_psidts not in res_keys.text
        assert "Cookies: 1PSID + 1PSIDTS" in res_keys.text

        res_subs = client.get("/v1/subscriptions")
        assert res_subs.status_code == 200
        assert secret_psid not in res_subs.text
        assert secret_psidts not in res_subs.text

        res_status = client.get("/v1/ui/status")
        assert res_status.status_code == 200
        assert secret_psid not in res_status.text
        assert secret_psidts not in res_status.text

    assert secret_psid not in caplog.text
    assert secret_psidts not in caplog.text


def test_gemini_web_cookies_sse_chat_completions_ends_with_done(monkeypatch, tmp_path):
    """Full SSE /v1/chat/completions route streams chunks from gemini-web and ends with data: [DONE]."""
    class FakeStreamClient:
        def __init__(self, **kwargs):
            pass

        async def init(self, **kwargs):
            pass

        async def generate_content_stream(self, prompt, **kwargs):
            yield SimpleNamespace(text_delta="Hello ")
            yield SimpleNamespace(text_delta="Gemini!")

    _install_fake_gemini_webapi(monkeypatch, FakeStreamClient)

    healer = ConfigHealer(target_path=tmp_path / "subscriptions.yaml")
    healer.add_account_key(
        provider="gemini-web",
        name="gemini-web-1",
        protocol="gemini_web_cookies",
        secure_1psid="psid-sse-1234567890",
        proxy="direct",
        models=["gemini-web"],
    )
    monkeypatch.setattr("core.orchestrator.config_healer", healer)
    monkeypatch.setattr("main.config_healer", healer)
    gemini_web_cookies_pool._drivers.clear()

    prev_mode = main.orchestrator.mode
    prev_airgap = main.orchestrator.air_gapped
    main.orchestrator.mode = "manual"
    main.orchestrator.air_gapped = False
    try:
        client = TestClient(main.app)
        res = client.post(
            "/v1/chat/completions",
            json={
                "model": "gemini-web",
                "messages": [{"role": "user", "content": "Say hi"}],
                "stream": True,
            },
        )
        assert res.status_code == 200
        assert "Hello " in res.text
        assert "Gemini!" in res.text
        assert "data: [DONE]" in res.text
    finally:
        main.orchestrator.mode = prev_mode
        main.orchestrator.air_gapped = prev_airgap
