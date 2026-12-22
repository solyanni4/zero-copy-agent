"""Unit tests for v1.5.2 dynamic web-session model discovery and hot-patch models_catalog.json."""
from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.drivers.aistudio import AIStudioWebDriver
from core.drivers.gemini import GeminiDriver
from core.model_catalog import (
    get_discovered_web_models,
    get_model_metadata,
    load_effective_catalog,
    normalize_web_model_label,
    refresh_remote_models_catalog,
    save_discovered_web_models,
)
from core.registry import ModelRegistry
from core.tier_policy import TierPolicyManager
from core.ui_api import ui_router


def test_normalize_web_model_label_and_blocked_filter():
    assert normalize_web_model_label("Gemini 4 Helium (Preview)") == "gemini-4-helium"
    assert normalize_web_model_label("Gemini 4 Neon\nDeeper analysis") == "gemini-4-neon"
    assert normalize_web_model_label("models/gemini-3.8-flash") == "gemini-3.8-flash"
    assert normalize_web_model_label("Gemma 4 31B IT") == "gemma-4-31b-it"
    assert normalize_web_model_label("Sign in") is None
    assert normalize_web_model_label("Settings") is None
    assert normalize_web_model_label("Gemini 4 Carbon") is None
    assert normalize_web_model_label("antigravity-preview-09-2026") is None


def test_discovered_web_models_cache_preserves_previous_on_empty(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.model_catalog.get_data_dir", lambda: tmp_path)

    saved, path = save_discovered_web_models(
        "gemini-web",
        ["Gemini 4 Helium (Preview)", "Gemini 4 Neon", "Gemini 4 Carbon", "Settings"],
        account_id="gemini-web-primary",
    )
    assert path.is_file()
    assert saved == ["gemini-4-helium", "gemini-4-neon"]
    assert get_discovered_web_models("gemini-web") == ["gemini-4-helium", "gemini-4-neon"]

    # Empty parse (e.g. Google changed DOM) must NOT wipe previously cached models
    saved_empty, _ = save_discovered_web_models("gemini-web", [], account_id="gemini-web-primary")
    assert saved_empty == []
    assert get_discovered_web_models("gemini-web") == ["gemini-4-helium", "gemini-4-neon"]


@pytest.mark.asyncio
async def test_remote_catalog_hot_patch_and_soft_fallback(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.model_catalog.get_data_dir", lambda: tmp_path)

    # Bundled catalog ships gemini-4-helium out of the box
    bundled = load_effective_catalog()
    assert bundled["source"] == "bundled"
    assert "gemini-4-helium" in (bundled.get("models") or {})

    # Successful remote hot-patch writes Data Dir overlay
    class _OkResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "schema_version": 1,
                "updated_at": "2026-12-22",
                "blocked_paid_models": ["gemini-9-ultra-paid"],
                "deprecated_models": {"gemini-4-legacy": {"sunset_date": "2026-12-01"}},
                "models": {
                    "gemini-4-helium": {
                        "display_name": "Gemini 4 Helium HotPatch",
                        "provider": "gemini",
                        "tier": 1,
                    },
                    "gemini-4-krypton": {
                        "display_name": "Gemini 4 Krypton",
                        "provider": "gemini",
                        "tier": 2,
                    },
                },
            }

    class _OkClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            return _OkResp()

    monkeypatch.setattr("core.model_catalog.httpx.AsyncClient", _OkClient)
    res_ok = await refresh_remote_models_catalog(url="https://example.com/models_catalog.json")
    assert res_ok["ok"] is True
    assert res_ok["source"] == "remote"

    eff = load_effective_catalog()
    assert eff["source"] == "remote_cache"
    assert get_model_metadata("gemini-4-helium")["display_name"] == "Gemini 4 Helium HotPatch"
    assert "gemini-4-krypton" in eff["models"]

    pm = TierPolicyManager()
    assert pm.find_tier_for_model("gemini-4-krypton") == 2
    assert pm.is_deprecated_model("gemini-4-legacy") is True

    # Failed remote refresh keeps cache intact and returns ok=False
    class _FailClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url):
            raise RuntimeError("offline")

    monkeypatch.setattr("core.model_catalog.httpx.AsyncClient", _FailClient)
    res_err = await refresh_remote_models_catalog(url="https://example.com/models_catalog.json")
    assert res_err["ok"] is False
    assert res_err["source"] == "remote_cache"
    assert "gemini-4-krypton" in load_effective_catalog()["models"]


@pytest.mark.asyncio
async def test_drivers_list_available_models_parse_and_escape():
    pressed = []

    class _FakeBtn:
        async def click(self, timeout=3000):
            return None

    class _FakeKeyboard:
        async def press(self, key):
            pressed.append(key)

    class _FakePage:
        def __init__(self, items):
            self._items = items
            self.keyboard = _FakeKeyboard()

        async def query_selector(self, sel):
            return _FakeBtn()

        async def evaluate(self, script):
            return list(self._items)

    ai_drv = AIStudioWebDriver(_FakePage(["gemini-4-helium", "gemini-4-carbon", "Gemma 4 31B IT"]))
    assert await ai_drv.list_available_models() == ["gemini-4-helium", "gemma-4-31b-it"]

    gm_drv = GeminiDriver(_FakePage(["Gemini 4 Helium (Preview)", "Gemini 4 Neon", "Upgrade"]))
    assert await gm_drv.list_available_models() == ["gemini-4-helium", "gemini-4-neon"]
    assert pressed == ["Escape", "Escape"]


@pytest.mark.asyncio
async def test_registry_surfaces_discovered_helium_and_ui_endpoints(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.model_catalog.get_data_dir", lambda: tmp_path)
    save_discovered_web_models("gemini-web", ["Gemini 4 Helium"], account_id="gemini-web-primary")

    class MockBrowserEngine:
        is_ready = True
        active_provider = "gemini"

    reg = ModelRegistry(ttl_seconds=0.1)
    models = await reg.get_models(include_inactive=False, browser_engine=MockBrowserEngine(), force_refresh=True)
    ids = [m.id for m in models]
    assert "gemini-4-helium" in ids

    # UI endpoints + DOM button
    import core.browser_session as bs_mod

    async def _fake_discover(providers=None, account_id=None, cdp_url=None):
        return {
            "ok": True,
            "discovered": ["gemini-4-helium", "gemini-4-neon"],
            "channels": {"gemini-web": ["gemini-4-helium", "gemini-4-neon"]},
            "errors": [],
        }

    monkeypatch.setattr(bs_mod.engine, "discover_web_models", _fake_discover)

    app = FastAPI()
    app.include_router(ui_router)
    client = TestClient(app)

    r_cat = client.get("/v1/ui/models/catalog")
    assert r_cat.status_code == 200
    assert "gemini-4-helium" in r_cat.json()["catalog_models"]

    r_disc = client.post("/v1/ui/models/discover-web", json={"refresh_catalog": False})
    assert r_disc.status_code == 200
    assert r_disc.json()["ok"] is True
    assert "gemini-4-helium" in r_disc.json()["discovered"]

    html_src = Path("static/index.html").read_text(encoding="utf-8")
    js_src = Path("static/app.js").read_text(encoding="utf-8")
    assert "btn-discover-web-models" in html_src
    assert "/v1/ui/models/discover-web" in js_src
