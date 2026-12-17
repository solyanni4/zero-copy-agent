"""Tests for Release v1.3 (Part A): AIStudioWebDriver, anti-fraud/BLOCKED_PAID_MODELS, and Tier 0-6 matrix."""
from __future__ import annotations

import asyncio
import json
import types
from datetime import date
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from core.browser_session import BrowserSessionEngine
from core.config import (
    BLOCKED_PAID_MODELS,
    ExecutionPolicyConfig,
    ExecutionProfile,
    SecurityPolicyError,
    assert_model_not_blocked,
    config as app_cfg,
)
from core.drivers.aistudio import AIStudioRateLimitError, AIStudioWebDriver
from core.mesh import QuotaMesh
from core.orchestrator import HybridOrchestrator
from core.pipeline import _should_trigger_web_search
from core.tier_policy import TierPolicyManager


@pytest.mark.asyncio
async def test_blocked_paid_models_raise_security_policy_error_before_browser():
    """BLOCKED_PAID_MODELS must fail fast with SecurityPolicyError before any browser/API touch."""
    assert BLOCKED_PAID_MODELS == frozenset({"gemini-4-carbon", "antigravity-preview-09-2026", "genie-4"})

    fake_page = MagicMock()
    fake_page.goto = AsyncMock(side_effect=AssertionError("page.goto must never be called for blocked model"))
    drv = AIStudioWebDriver(fake_page)

    eng = BrowserSessionEngine()
    orch = HybridOrchestrator(browser_engine=eng)

    for blocked in ("gemini-4-carbon", "aistudio-web/gemini-4-carbon", "antigravity-preview-09-2026", "genie-4"):
        with pytest.raises(SecurityPolicyError):
            assert_model_not_blocked(blocked)
        with pytest.raises(SecurityPolicyError):
            await drv.send_prompt("hello", model=blocked)
        with pytest.raises(SecurityPolicyError):
            await eng.query("hello", blocked)
        with pytest.raises(SecurityPolicyError):
            await orch.query("hello", blocked)

    assert fake_page.goto.await_count == 0


@pytest.mark.asyncio
async def test_aistudio_driver_new_chat_settings_system_instructions_and_copy_extractor():
    """AIStudioWebDriver opens /prompts/new_chat, configures Run settings, uses System instructions & Copy button."""
    actions = {
        "urls": [],
        "evals": [],
        "keys": [],
        "stop_checks": 0,
        "continued": False,
        "copied": False,
    }

    class _FakeElement:
        def __init__(self, kind: str):
            self.kind = kind

        async def click(self, **kwargs):
            actions.setdefault("clicks", []).append(self.kind)
            if self.kind == "continue":
                actions["continued"] = True

    class _FakeKeyboard:
        async def press(self, combo: str):
            actions["keys"].append(combo)

    class _FakePage:
        url = "https://aistudio.google.com/prompts/old_chat"
        keyboard = _FakeKeyboard()

        async def goto(self, url: str, wait_until="domcontentloaded", timeout=20000):
            actions["urls"].append(url)
            self.url = url

        async def query_selector(self, sel: str):
            if "Stop" in sel and "button" in sel:
                actions["stop_checks"] += 1
                # Present on 1st poll, absent afterward
                return _FakeElement("stop") if actions["stop_checks"] == 1 else None
            if "Continue" in sel:
                return _FakeElement("continue") if (actions["stop_checks"] == 1 and not actions["continued"]) else None
            if "Run" in sel:
                return _FakeElement("run")
            if "System instructions" in sel:
                return _FakeElement("sys_instructions")
            if "Model" in sel:
                return _FakeElement("model_selector")
            if "textarea" in sel or "textbox" in sel:
                return _FakeElement("prompt_input")
            return None

        async def wait_for_selector(self, sel: str, timeout=2500):
            if "Type something" in sel or "prompt" in sel or "textbox" in sel:
                return _FakeElement("prompt_input")
            return None

        async def evaluate(self, script: str, arg=None):
            actions["evals"].append((script[:120], arg))
            if "mat-mdc-snack-bar-container" in script:
                return ""
            if "opts.find" in script:
                # Simulate requested model unavailable, driver soft-falls back to arg[1]
                return arg[1] if isinstance(arg, list) and len(arg) > 1 else None
            if "window.__zcaCopiedText = null" in script:
                return None
            if "btns[btns.length - 1].click()" in script:
                actions["copied"] = True
                return True
            if "() => window.__zcaCopiedText" in script:
                return "=== FILE: app.py ===\nprint('clean markdown without thinking')"
            return None

    page = _FakePage()
    drv = AIStudioWebDriver(page)
    out = await drv.send_prompt(
        "Build app.py",
        model="gemini-4-neon",
        fallback_models=["gemini-4-hydrogen"],
        thinking_level="High",
        structured_output=True,
        min_output_length=65536,
        system_instructions="PROJECT CONTRACT:\nUse === FILE: ... ===",
    )

    assert actions["urls"] == ["https://aistudio.google.com/prompts/new_chat"]
    assert drv.last_selected_model == "gemini-4-hydrogen"
    assert "Control+Enter" in actions["keys"]
    assert actions["copied"] is True
    assert "=== FILE: app.py ===" in out
    assert any(isinstance(a, list) and a[0] == ["grounding with google search", "google search", "grounding"] and a[1] is False for _, a in actions["evals"])
    assert any(isinstance(a, list) and a[0] == ["code execution"] and a[1] is False for _, a in actions["evals"])
    assert any(isinstance(a, list) and a[0] == ["structured output", "structured outputs"] and a[1] is True for _, a in actions["evals"])
    assert any(a == 65536 for _, a in actions["evals"])


@pytest.mark.asyncio
async def test_aistudio_rate_limit_triggers_quota_state_cooldown_and_failover_to_gemini_chat(tmp_path: Path, monkeypatch):
    """429/Quota banner must trip aistudio-web in quota_state.json (0 retries) and fail over to gemini.google.com."""
    from core import mesh as mesh_mod
    from core import browser_launcher as bl_mod

    state_file = tmp_path / "quota_state.json"
    qm = QuotaMesh(state_path=state_file)
    monkeypatch.setattr(mesh_mod, "mesh", qm)
    monkeypatch.setattr("core.orchestrator.mesh", qm)
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_ONLY)
    monkeypatch.setattr(app_cfg.browser, "aistudio_cooldown_min_sec", 900.0)
    monkeypatch.setattr(app_cfg.browser, "aistudio_cooldown_max_sec", 1200.0)

    goto_count = 0

    class _RateLimitedPage:
        url = "https://aistudio.google.com/prompts/new_chat"

        async def goto(self, url, wait_until="domcontentloaded", timeout=20000):
            nonlocal goto_count
            goto_count += 1
            self.url = url

        async def query_selector(self, sel: str):
            if "ServiceLogin" in sel or "InteractiveLogin" in sel or "Sign in" in sel or "Войти" in sel:
                return None
            if "textarea" in sel or "textbox" in sel:
                return object()
            return None

        async def evaluate(self, script, arg=None):
            if "mat-mdc-snack-bar-container" in script:
                return "Quota exceeded for project: please try again later"
            return None

    class _FakeCtx:
        pages = [_RateLimitedPage()]

    class _FakeBrowser:
        contexts = [_FakeCtx()]

        async def close(self):
            return None

    class _FakeChromium:
        async def connect_over_cdp(self, url):
            return _FakeBrowser()

    eng = BrowserSessionEngine()
    eng.playwright = types.SimpleNamespace(chromium=_FakeChromium())
    eng._ensure_playwright = AsyncMock(return_value=None)
    eng.query = AsyncMock(return_value="ok from gemini.google.com tab")
    monkeypatch.setattr(bl_mod.browser_launcher, "ensure_cdp_running", AsyncMock(return_value="http://127.0.0.1:9222"))
    monkeypatch.setattr(bl_mod.browser_launcher, "touch_activity", lambda: None)

    orch = HybridOrchestrator(browser_engine=eng)
    res = await orch.route("Design 3D WebGL scene", task_class="creative_complex")

    assert res["status"] == "ok"
    assert "ok from gemini.google.com tab" in res["text"]
    assert goto_count == 1  # Zero retries in AI Studio on Quota exceeded!

    in_cd, reason = qm.is_channel_in_cooldown("aistudio-web")
    assert in_cd is True
    assert "Quota exceeded" in (reason or "")

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert "aistudio-web" in persisted["channel_cooldowns"]

    # Reloaded QuotaMesh preserves cooldown across restart
    qm_reloaded = QuotaMesh(state_path=state_file)
    assert qm_reloaded.is_channel_in_cooldown("aistudio-web")[0] is True


@pytest.mark.asyncio
async def test_parallel_tabs_per_tab_concurrency_and_human_cooldown(monkeypatch):
    """AI Studio & Gemini tabs run on separate locks (per_tab_concurrency=1 each), same tab waits cooldown_sec."""
    eng = BrowserSessionEngine()
    monkeypatch.setenv("ZCA_TAB_COOLDOWN_MIN_SEC", "0.06")
    monkeypatch.setenv("ZCA_TAB_COOLDOWN_MAX_SEC", "0.09")

    # Separate tab selectors keep aistudio.google.com and gemini.google.com isolated
    p_ai = types.SimpleNamespace(url="https://aistudio.google.com/prompts/new_chat")
    p_gem = types.SimpleNamespace(url="https://gemini.google.com/app")

    class _MockCtx:
        pages = [p_gem, p_ai]

        async def new_page(self):
            raise AssertionError("Existing matching tab should be returned")

    assert await eng._get_or_open_cdp_tab(_MockCtx(), "aistudio-web", "") is p_ai
    assert await eng._get_or_open_cdp_tab(_MockCtx(), "gemini", "") is p_gem

    # Different locks per tab allow cross-tab parallelism, same-tab lock enforces per_tab_concurrency=1
    assert eng._get_lock("tab:aistudio-web") is not eng._get_lock("tab:gemini:acc1")

    sleeps = []

    async def _fake_sleep(secs: float):
        sleeps.append(secs)

    monkeypatch.setattr("core.browser_session.asyncio.sleep", _fake_sleep)
    eng._tab_last_finish["aistudio-web"] = 100.0
    monkeypatch.setattr("core.browser_session.time.monotonic", lambda: 100.01)
    delay = await eng._enforce_tab_human_cooldown("aistudio-web")
    assert 0.04 <= delay <= 0.09
    assert len(sleeps) == 1


def test_tier_policy_matrix_tier0_to_tier6_and_argon_sunset(monkeypatch):
    """Validates Tier 0-6 definitions, 2026-12-15 gemini-4-argon sunset, web_only exclusion, and Tier 6 gating."""
    pm = TierPolicyManager()

    # Tier 0
    d0 = pm.resolve_tier(0, execution_profile="web_only")
    assert d0.model == "gemini-decision-1"
    assert "gemini-3.8-flash" in d0.fallback_models

    # Tier 1 before sunset (2026-12-09) vs after sunset (2026-12-15)
    d1_before = pm.resolve_tier(1, execution_profile="web_only", today=date(2026, 12, 9))
    assert d1_before.model == "gemini-4-neon"
    assert d1_before.thinking_level == "High"
    assert "gemini-4-argon" in d1_before.fallback_models
    assert not any(m.startswith("ollama/") for m in d1_before.fallback_models)
    assert not any("flash-lite" in m for m in d1_before.fallback_models)  # never degrades below Tier 2

    d1_after = pm.resolve_tier(1, execution_profile="web_only", today=date(2026, 12, 15))
    assert d1_after.model == "gemini-4-neon"
    assert "gemini-4-argon" not in d1_after.fallback_models

    # Tier 2
    d2 = pm.resolve_tier(2, execution_profile="web_only")
    assert d2.model == "gemini-4-hydrogen"
    assert d2.thinking_level == "Medium"
    assert "gemma-4-31b-it" in d2.fallback_models
    assert "gemini-3.1-pro-preview" in d2.fallback_models

    # Tier 3 (planner / JSON)
    d3 = pm.resolve_tier(3, execution_profile="web_only")
    assert d3.model == "gemini-3.8-flash"
    assert d3.structured_output is True
    assert "gemma-4-26b-a4b-it" in d3.fallback_models

    # Tier 4 (web_only disables ollama, web_local/local_only keeps it)
    d4_web = pm.resolve_tier(4, execution_profile="web_only")
    assert d4_web.model == "gemini-3.5-flash-lite"
    assert not any(m.startswith("ollama/") for m in [d4_web.model] + d4_web.fallback_models)

    d4_local = pm.resolve_tier(4, execution_profile="local_only")
    assert d4_local.model == "ollama/qwen2.5-coder:14b"

    # Tier 6 (explicit research only)
    with pytest.raises(ValueError):
        pm.resolve_tier(6, execution_profile="web_only", allow_explicit_research=False)
    d6 = pm.resolve_tier(6, execution_profile="web_only", allow_explicit_research=True)
    assert d6.model == "deep-research-preview-04-2026"
    assert d6.timeout_s == 600.0

    # Local syntax/import errors never trigger search/research
    assert _should_trigger_web_search("SyntaxError: unexpected EOF") is False
    assert _should_trigger_web_search("local_import missing export") is False
