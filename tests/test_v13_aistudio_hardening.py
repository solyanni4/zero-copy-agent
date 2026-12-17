"""Regression tests for AI Studio error detection, Run button safety, argon cleanup, and Hard Gate model rotation."""
from __future__ import annotations

import json
import types
from pathlib import Path
from unittest.mock import AsyncMock

import pytest


def test_detect_aistudio_text_error_catches_short_errors_and_ignores_code():
    from core.drivers.aistudio import detect_aistudio_text_error

    err85 = "error  Permission denied. Please check your account permissions and project settings."
    assert len(err85) == 85
    assert detect_aistudio_text_error(err85) == err85
    assert detect_aistudio_text_error("Something went wrong") == "Something went wrong"
    assert detect_aistudio_text_error("Quota exceeded for quota metric") is not None
    assert detect_aistudio_text_error("error: unknown upstream failure") is not None

    # Legitimate code containing 'Permission denied' in a large block must NOT be flagged
    long_code = "```python\n" + ("def check():\n    raise PermissionError('Permission denied')\n" * 12) + "\n```"
    assert len(long_code) > 450
    assert detect_aistudio_text_error(long_code) is None


@pytest.mark.asyncio
async def test_aistudio_85char_permission_denied_sets_cooldown_error_status_and_fails_over(tmp_path, monkeypatch):
    import core.browser_launcher as bl_mod
    import core.browser_session as bs_mod
    import core.mesh as mesh_mod
    from core.browser_session import BrowserSessionEngine, WebSessionInspector
    from core.drivers.aistudio import AIStudioRateLimitError, AIStudioWebDriver
    from core.mesh import QuotaMesh
    from core.orchestrator import HybridOrchestrator

    state_file = tmp_path / "quota_state.json"
    qm = QuotaMesh(state_path=state_file)
    inspector = WebSessionInspector(max_entries=10)
    monkeypatch.setattr(mesh_mod, "mesh", qm)
    monkeypatch.setattr("core.orchestrator.mesh", qm)
    monkeypatch.setattr(bs_mod, "web_session_inspector", inspector)

    err85 = "error  Permission denied. Please check your account permissions and project settings."

    class _FakeElem:
        async def click(self, **kwargs):
            return None

        async def fill(self, val, **kwargs):
            return None

        async def is_enabled(self):
            return True

    class _FakeKeyboard:
        async def press(self, key: str):
            return None

    class _ErrPage:
        url = "https://aistudio.google.com/prompts/new_chat"

        def __init__(self):
            self.keyboard = _FakeKeyboard()
            self._stop_checks = 0

        async def goto(self, url: str, **kwargs):
            self.url = url

        async def query_selector(self, sel: str):
            if "ServiceLogin" in sel or 'has-text("Sign in")' in sel:
                return None
            if "Stop" in sel:
                self._stop_checks += 1
                return _FakeElem() if self._stop_checks == 1 else None
            return _FakeElem()

        async def wait_for_selector(self, sel: str, timeout: int = 2000):
            return _FakeElem()

        async def evaluate(self, script: str, arg=None):
            if "window.__zcaCopiedText" in script and "writeText" not in script:
                return err85
            if "navigator.clipboard.writeText" in script or "querySelectorAll('ms-chat-turn" in script:
                return True if "btn" in script else None
            return ""

    # 1. Direct driver test: 85-char DOM output raises AIStudioRateLimitError
    drv = AIStudioWebDriver(_ErrPage())
    with pytest.raises(AIStudioRateLimitError) as exc_info:
        await drv.send_prompt("Write app", model="gemini-4-neon")
    assert "Permission denied" in str(exc_info.value)

    # 2. End-to-end query_aistudio + orchestrator failover
    async def _fake_sleep(_s: float):
        return None

    monkeypatch.setattr("core.drivers.aistudio.asyncio.sleep", _fake_sleep)
    monkeypatch.setattr("core.browser_session.asyncio.sleep", _fake_sleep)

    fake_ctx = types.SimpleNamespace(pages=[_ErrPage()])
    fake_browser = types.SimpleNamespace(contexts=[fake_ctx], close=AsyncMock())
    fake_pw = types.SimpleNamespace(chromium=types.SimpleNamespace(connect_over_cdp=AsyncMock(return_value=fake_browser)))

    eng = BrowserSessionEngine()
    eng.playwright = fake_pw
    eng.is_ready = True
    eng.query = AsyncMock(return_value="fallback ok from gemini tab")
    monkeypatch.setattr(bl_mod.browser_launcher, "ensure_cdp_running", AsyncMock(return_value="http://127.0.0.1:9222"))
    monkeypatch.setattr(bl_mod.browser_launcher, "touch_activity", lambda: None)

    orch = HybridOrchestrator(browser_engine=eng)
    res = await orch.route("Design 3D WebGL scene", task_class="creative_complex")

    assert res["status"] == "ok"
    assert "fallback ok from gemini tab" in res["text"]
    assert qm.is_channel_model_in_cooldown("aistudio-web", "gemini-4-neon")[0] is True
    assert qm.is_channel_in_cooldown("aistudio-web")[0] is True

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert "aistudio-web" in persisted["channel_cooldowns"]
    assert "aistudio-web:gemini-4-neon" in persisted["channel_cooldowns"]

    entries = inspector.list_previews()
    assert entries
    assert entries[0]["status"] == "error"
    assert "Permission denied" in (entries[0]["error"] or "")
    assert entries[0]["payload_captured"] is False


@pytest.mark.asyncio
async def test_aistudio_driver_skips_disabled_run_click_after_ctrl_enter(monkeypatch):
    from core.drivers.aistudio import AIStudioWebDriver

    async def _fake_sleep(_s: float):
        return None

    monkeypatch.setattr("core.drivers.aistudio.asyncio.sleep", _fake_sleep)

    class _RunBtn:
        async def is_enabled(self):
            return False

        async def click(self, **kwargs):
            raise AssertionError("Disabled Run button must not be clicked after Ctrl+Enter")

    class _OkPage:
        url = "https://aistudio.google.com/prompts/new_chat"

        def __init__(self):
            self._stop_checks = 0
            self.keyboard = types.SimpleNamespace(press=AsyncMock())

        async def goto(self, url: str, **kwargs):
            self.url = url

        async def wait_for_selector(self, sel: str, timeout: int = 2000):
            return types.SimpleNamespace(fill=AsyncMock())

        async def query_selector(self, sel: str):
            if "Stop" in sel:
                self._stop_checks += 1
                return object() if self._stop_checks == 2 else None
            if 'aria-label*="Run"' in sel:
                return _RunBtn()
            return types.SimpleNamespace(click=AsyncMock())

        async def evaluate(self, script: str, arg=None):
            if "window.__zcaCopiedText" in script and "writeText" not in script:
                return "```python\nprint(42)\n```"
            if "btns.length" in script:
                return True
            return ""

    drv = AIStudioWebDriver(_OkPage())
    out = await drv.send_prompt("print 42", model="gemini-4-neon")
    assert "print(42)" in out


@pytest.mark.asyncio
async def test_pipeline_rotates_models_on_hard_gate_failure_and_bad_decompose(tmp_path: Path, monkeypatch):
    from core.pipeline import AutonomousPipeline, TIER_MODELS, resolve_tier_model

    for models in TIER_MODELS.values():
        assert "gemini-4-argon" not in models

    assert resolve_tier_model(2, available_models={"gemini-4-hydrogen", "gemma-4-31b-it", "gemini-4-argon"}) == "gemini-4-hydrogen"
    assert (
        resolve_tier_model(
            2,
            available_models={"gemini-4-hydrogen", "gemma-4-31b-it", "gemini-4-neon"},
            exclude_models={"gemini-4-hydrogen"},
        )
        == "gemma-4-31b-it"
    )

    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))
    monkeypatch.setattr("core.tier_policy.tier_policy.is_deprecated_model", lambda m: m == "gemini-4-argon")

    called_file_models = []
    called_dec_models = []

    class _RotateOrch:
        async def get_available_models(self):
            return {
                "gemini-3.8-flash",
                "gemma-4-26b-a4b-it",
                "gemini-4-hydrogen",
                "gemma-4-31b-it",
                "gemini-4-neon",
                "gemini-4-argon",
            }

        async def query(self, prompt: str, model_id: str, req_id: str = "", **kwargs) -> str:
            if "arch" in req_id:
                called_dec_models.append(model_id)
                if len(called_dec_models) == 1:
                    return "error  Permission denied. Please check your account permissions."
                return json.dumps(
                    {
                        "compressed_spec": "build helper",
                        "project_contract": "app.py -> run()",
                        "quality_rubric": ["valid python", "working run"],
                        "modules": [{"role": "app", "files": ["app.py"], "instructions": "write run()"}],
                    }
                )
            called_file_models.append(model_id)
            if len(called_file_models) < 2:
                return "Here is an explanation without code blocks."
            return "```python:app.py\ndef run():\n    return 1\n```"

    pipe = AutonomousPipeline(_RotateOrch())
    await pipe._refresh_available_models()

    # 1. Decompose rotates off failed first model instead of falling back to main_impl.py
    spec, modules, _ = await pipe._decompose("build helper", req_id="rot")
    assert len(called_dec_models) == 2
    assert called_dec_models[0] != called_dec_models[1]
    assert "gemini-4-argon" not in called_dec_models
    assert modules[0]["files"] == ["app.py"]

    # 2. Module file rotates model on Hard Gate failure instead of repeating the same model
    _, written, errs = await pipe._run_module_file(
        role="app",
        target_file="app.py",
        instructions="write run()",
        compressed_spec=spec,
        workspace=tmp_path,
        req_id="rot-mod",
        start_tier=2,
    )
    assert errs == []
    assert written == ["app.py"]
    assert len(called_file_models) == 2
    assert called_file_models[0] != called_file_models[1]
    assert "gemini-4-argon" not in called_file_models


async def _async_val(val):
    return val
