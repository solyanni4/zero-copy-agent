from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from core.drivers.gemini import GeminiDriver
from core.mesh import QuotaMesh
import main


def test_bridge_usage_ingest_and_ui_status(monkeypatch, tmp_path):
    """POST /v1/bridge/usage parses/stores snapshot and exposes it in /v1/ui/status."""
    m = QuotaMesh(state_path=tmp_path / "quota_state.json")
    monkeypatch.setattr("main.mesh", m)
    monkeypatch.setattr("core.ui_api.mesh", m)

    client = TestClient(main.app)
    res = client.post(
        "/v1/bridge/usage",
        json={
            "status": "ok",
            "windows": [
                {"name": "5h", "percent": 16, "reset_text": "Resets in 3h 10m"},
                {"name": "Weekly", "percent": 42, "reset_text": "Resets Mon"},
            ],
            "raw_text": "User user@example.com\n5h usage: 16%\nWeekly usage: 42%",
        },
    )
    assert res.status_code == 200
    bu = res.json()["bridge_usage"]
    assert bu["status"] == "ok"
    assert bu["rate_limited"] is False
    assert len(bu["windows"]) == 2
    assert bu["windows"][0]["percent"] == 16
    assert "user@example.com" not in bu["raw_preview"]
    assert "[email]" in bu["raw_preview"]

    st = client.get("/v1/ui/status").json()
    assert st["bridge_usage"]["status"] == "ok"
    assert st["bridge_usage"]["windows"][1]["percent"] == 42


def test_bridge_usage_percent_99_trips_gemini_web_session(monkeypatch, tmp_path):
    """If any usage window >= 99%, Google web session in QuotaMesh is marked rate_limited."""
    m = QuotaMesh(state_path=tmp_path / "quota_state.json")
    web_acc = SimpleNamespace(
        id="gemini-web-primary",
        provider="gemini",
        auth_type="browser_session",
        status="active",
        api_key=None,
        models=[SimpleNamespace(id="gemini-advanced", status="active")],
    )
    m.sync_active_accounts([web_acc])
    assert m.get_active_web_account("gemini") == "gemini-web-primary"

    monkeypatch.setattr("main.mesh", m)
    client = TestClient(main.app)

    res = client.post(
        "/v1/bridge/usage",
        json={
            "status": "ok",
            "windows": [{"name": "5h", "percent": 99, "reset_text": "Resets in 2h"}],
        },
    )
    assert res.status_code == 200
    assert res.json()["bridge_usage"]["rate_limited"] is True
    assert m.get_active_web_account("gemini") is None

    # Recovery when usage drops below 99%
    res_ok = client.post(
        "/v1/bridge/usage",
        json={
            "status": "ok",
            "windows": [{"name": "5h", "percent": 10}],
        },
    )
    assert res_ok.status_code == 200
    assert res_ok.json()["bridge_usage"]["rate_limited"] is False
    assert m.get_active_web_account("gemini") == "gemini-web-primary"


def test_bridge_usage_refresh_returns_bridge_disconnected_when_no_ws():
    """POST /v1/bridge/usage/refresh returns explicit bridge_disconnected when no extension is connected."""
    main._bridge_ws_clients.clear()
    client = TestClient(main.app)
    res = client.post("/v1/bridge/usage/refresh")
    assert res.status_code == 503
    data = res.json()
    assert data["code"] == "bridge_disconnected"


@pytest.mark.asyncio
async def test_gemini_dom_parser_preserves_newlines_and_strips_buttons():
    """DOM extractor preserves paragraph breaks and excludes <button> text like 'Yes'."""
    driver = GeminiDriver(page=None)
    fake_elem = SimpleNamespace()

    async def fake_evaluate(script):
        assert "button" in script
        assert "cloneNode(true)" in script
        return "Первый абзац.\n\nВторой абзац."

    fake_elem.evaluate = fake_evaluate
    fake_elem.inner_text = AsyncMock(return_value="fallback")

    extracted = await driver._extract_element_clean_text(fake_elem)
    assert extracted == "Первый абзац.\n\nВторой абзац."
    assert "Yes" not in extracted
