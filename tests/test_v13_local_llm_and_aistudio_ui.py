"""Tests for v1.3.0 UI & Local LLM enhancements: multi-VRAM presets, pull progress/cancel, manual connect, and AI Studio auth."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

import main as main_mod
from core.config import ExecutionProfile, PoliciesConfig, config as app_cfg
from core.drivers.ollama import OllamaDriver
from core.hardware_advisor import build_presets_for_hardware, recommend_model_pair


def test_hardware_advisor_presets_across_all_vram_tiers():
    p_low = recommend_model_pair(4.0, 8.0)
    assert p_low["preset_id"] == "low_4_6gb"
    assert p_low["coder"] == "qwen2.5-coder:3b"

    p_mid = recommend_model_pair(8.0, 16.0)
    assert p_mid["preset_id"] == "mid_8gb"
    assert p_mid["coder"] == "qwen2.5-coder:7b"
    assert p_mid["analyst"] == "deepseek-r1:8b"

    p_high = recommend_model_pair(12.0, 32.0)
    assert p_high["preset_id"] == "high_12gb"
    assert p_high["coder"] == "qwen2.5-coder:14b"
    assert p_high["analyst"] == "deepseek-r1:14b"

    presets = build_presets_for_hardware(8.0, 16.0, ["qwen2.5-coder:7b", "deepseek-r1:8b"])
    by_id = {p["id"]: p for p in presets}
    assert by_id["mid_8gb"]["recommended"] is True
    assert by_id["mid_8gb"]["installed"] is True
    assert by_id["high_12gb"]["fits_hardware"] is False

    # Default auto_launch_ollama is False for web_only profile
    assert PoliciesConfig().auto_launch_ollama is False


@pytest.mark.asyncio
async def test_ollama_pull_model_progress_error_and_cancellation(monkeypatch):
    chunks = [
        json.dumps({"status": "pulling manifest"}),
        json.dumps({"status": "pulling sha256:abc", "digest": "sha256:abc123", "completed": 500, "total": 1000}),
        json.dumps({"status": "pulling sha256:abc", "digest": "sha256:abc123", "completed": 1000, "total": 1000}),
        json.dumps({"status": "success"}),
    ]

    class _FakeStreamResp:
        status_code = 200

        def raise_for_status(self):
            return None

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def aiter_lines(self):
            for c in chunks:
                yield c

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        def stream(self, method, url, json=None):
            return _FakeStreamResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeClient)
    drv = OllamaDriver()
    events = []
    ok = await drv.pull_model("qwen2.5-coder:7b", progress_cb=events.append)
    assert ok is True
    assert any(e["percent"] == 50 and e["completed"] == 500 and e["total"] == 1000 for e in events)
    assert any(e["percent"] == 100 for e in events)

    # Cooperative cancellation aborts stream cleanly via CancelledError
    cancel_ev = asyncio.Event()

    def _cancel_at_10(ev):
        if ev.get("percent", 0) >= 50:
            cancel_ev.set()

    with pytest.raises(asyncio.CancelledError):
        await drv.pull_model("qwen2.5-coder:7b", progress_cb=_cancel_at_10, cancel_event=cancel_ev)

    # NDJSON error field fails loudly without silent False success
    chunks_err = [json.dumps({"error": "pull model manifest: file does not exist"})]
    chunks[:] = chunks_err
    ok_err = await drv.pull_model("nonexistent:latest")
    assert ok_err is False
    assert "does not exist" in (drv.last_pull_error or "")


def test_ui_pull_cancel_scan_manual_connect_and_aistudio_auth(monkeypatch):
    monkeypatch.setattr("core.ui_api.save_config", lambda cfg: True)
    monkeypatch.setattr("core.ollama_launcher.ollama_launcher.ensure_running", AsyncMock(return_value=True))
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_ONLY)
    monkeypatch.setattr(app_cfg.policies, "auto_launch_ollama", False)

    # 1. Status defaults auto_launch_ollama to False in web_only
    client = TestClient(main_mod.app)
    r_status = client.get("/v1/ui/status")
    assert r_status.status_code == 200
    assert r_status.json()["auto_launch_ollama"] is False

    # 2. Async pull job + cancellation endpoint
    async def _slow_pull(model, progress_cb=None, cancel_event=None):
        for pct in (10, 20, 30, 40):
            if cancel_event and cancel_event.is_set():
                raise asyncio.CancelledError("cancelled")
            if progress_cb:
                progress_cb({"model": model, "status": "downloading", "completed": pct * 10, "total": 1000, "percent": pct, "percent_float": float(pct), "speed_mb_s": 5.2})
            await asyncio.sleep(0.05)
        return True

    monkeypatch.setattr(main_mod.orchestrator.ollama, "pull_model", _slow_pull)
    r_pull = client.post("/v1/ui/hardware-advisor/pull", json={"preset_id": "single_qwen_3b"})
    assert r_pull.status_code == 200
    d_pull = r_pull.json()
    assert d_pull["ok"] is True
    assert d_pull["models"] == ["qwen2.5-coder:3b"]
    job_id = d_pull["job_id"]

    r_cancel = client.post(f"/v1/ui/hardware-advisor/pull/{job_id}/cancel")
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"

    # 3. Manual local model connect without downloading
    r_conn = client.post("/v1/ui/local-models/connect", json={"model": "qwen2.5-coder:7b-instruct-q4_K_M", "role": "executor"})
    assert r_conn.status_code == 200
    assert r_conn.json()["model"] == "ollama/qwen2.5-coder:7b-instruct-q4_K_M"

    # 4. Separate AI Studio auth endpoint & UI elements
    from core.browser_launcher import browser_launcher
    monkeypatch.setattr(browser_launcher, "detect_browser", lambda: type("B", (), {"family": "chromium"})())
    monkeypatch.setattr(browser_launcher, "get_profile_dir", lambda fam: Path("."))
    monkeypatch.setattr(browser_launcher, "launch_for_login", lambda url: {"ok": True, "browser": "chrome", "url": url})
    r_auth = client.post("/v1/providers/web-auth/aistudio-web?launcher=true")
    assert r_auth.status_code == 200
    assert r_auth.json()["provider"] == "aistudio-web"

    html = Path("static/index.html").read_text(encoding="utf-8")
    assert "Войти в AI Studio" in html
    assert "startWebAuth('aistudio-web')" in html
    assert "Отменить скачивание" in html
    assert "Подключить локальную модель вручную" in html
    assert "Для корректной работы Google AI Studio требуется стабильный прямой сетевой доступ" in html
