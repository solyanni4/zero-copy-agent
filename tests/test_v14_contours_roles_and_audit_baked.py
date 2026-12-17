"""
Regression tests for ZCA v1.3/v1.4 contour separation, model role_tag metadata,
QuotaMesh/CDP cooldown synchronization, Ollama refusal & per-file guard,
Watchdog timer preservation + tab cleanup, web file ordering, and scripts/audit_baked.py.
"""
import asyncio
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from core.activity_tracker import activity_tracker
from core.audit import ValidationOutcome, ValidatorRegistry
from core.browser_session import BrowserSessionEngine, web_session_inspector
from core.config import normalize_role_tag, resolve_contour
from core.drivers.aistudio import AIStudioRateLimitError
from core.drivers.gemini import GeminiDriver
from core.drivers.ollama import LocalLLMRefusalError, OllamaDriver, detect_llm_refusal
from core.healer import AccountSubscription, SubscriptionModel, SubscriptionsConfig
from core.mesh import QuotaMesh
from core.orchestrator import HybridOrchestrator
from core.pipeline import AutonomousPipeline
from main import app
from scripts.audit_baked import compute_incremental_active_lines, compute_line_hashes, run_audit


def test_contour_resolution_and_role_tag_normalization():
    assert resolve_contour(provider="gemini", channel="Chrome Bridge") == "google:gemini-web"
    assert resolve_contour(provider="aistudio-web", channel="AI Studio Web") == "google:aistudio"
    assert resolve_contour(provider="gemini", channel="API", auth_type="api_key") == "google:api"
    assert resolve_contour(provider="antigravity", channel="Antigravity IDE", source="MCP") == "google:antigravity"
    assert resolve_contour(provider="ollama", channel="Local GPU", auth_type="local") == "local:ollama"

    assert normalize_role_tag("ARCHITECT") == "architect"
    assert normalize_role_tag(None, stage="decompose") == "architect"
    assert normalize_role_tag(None, stage="model_batch") == "coder"
    assert normalize_role_tag(None, stage="pipe-123-rework") == "fixer"
    assert normalize_role_tag(None, stage="final-review") == "auditor"


@pytest.mark.asyncio
async def test_aistudio_failover_updates_activity_contour_to_gemini_web():
    engine = MagicMock()
    engine.is_ready = True
    engine.query_aistudio = AsyncMock(side_effect=AIStudioRateLimitError("Permission denied"))
    engine.query = AsyncMock(side_effect=RuntimeError("Gemini chat timeout"))
    orch = HybridOrchestrator(engine)
    orch.dlp_enabled = False
    orch.compression_enabled = False

    with pytest.raises(RuntimeError, match="Gemini chat timeout"):
        await orch.query(
            "Build module",
            "gemini-4-neon",
            req_id="req-contour-1",
            channel="aistudio-web",
            role_tag="coder",
        )

    recent = activity_tracker.get_recent_events(limit=5)
    err_ev = next(e for e in recent if e["req_id"] == "req-contour-1" and e["status"] == "error")
    assert err_ev["contour"] == "google:gemini-web"
    assert err_ev["provider"] == "gemini-web"
    assert err_ev["role_tag"] == "coder"


def test_cooldown_synchronization_blocks_bypass_and_isolates_contours(tmp_path):
    state_file = tmp_path / "quota_state.json"
    local_mesh = QuotaMesh(state_path=state_file)
    acc = AccountSubscription(
        id="gemini-web-primary",
        provider="gemini",
        auth_type="browser_session",
        status="active",
        models=[SubscriptionModel(id="gemini-4-neon", status="active")],
    )
    local_mesh.sync_active_accounts([acc])
    assert local_mesh.has_web_pool("gemini") is True

    # 1. Permission denied on google:aistudio must NOT block google:gemini-web or local:ollama
    local_mesh.mark_channel_cooldown("aistudio-web", cooldown_seconds=600.0, reason="permission denied")
    assert local_mesh.is_contour_in_cooldown("google:aistudio")[0] is True
    assert local_mesh.is_contour_in_cooldown("google:gemini-web")[0] is False
    assert local_mesh.is_contour_in_cooldown("local:ollama")[0] is False
    assert local_mesh.get_active_web_account("gemini") == "gemini-web-primary"

    # 2. Recording web failure on gemini-web-primary prevents config_healer bypass in resolve_target_account
    local_mesh.record_web_failure(
        "gemini",
        "gemini-web-primary",
        cooldown_seconds=180.0,
        reason="cdp_timeout",
        model_id="gemini-4-neon",
    )
    assert local_mesh.get_active_web_account("gemini") is None
    assert local_mesh.is_web_account_in_cooldown("gemini", "gemini-web-primary", model_id="gemini-4-neon")[0] is True

    engine = BrowserSessionEngine()
    with patch("core.mesh.mesh", local_mesh), patch(
        "core.healer.config_healer.load_or_create",
        return_value=(SubscriptionsConfig(accounts=[acc]), []),
    ):
        assert engine.resolve_target_account("gemini-4-neon") is None
        assert engine.resolve_target_account("gemini-4-neon", account_id="gemini-web-primary") is None

    # 3. Reloading QuotaMesh from persisted quota_state.json keeps cooldown active
    reloaded = QuotaMesh(state_path=state_file)
    reloaded.sync_active_accounts([acc])
    assert reloaded.is_web_account_in_cooldown("gemini", "gemini-web-primary", model_id="gemini-4-neon")[0] is True


def test_web_sessions_api_filters_by_contour_and_role_tag():
    with web_session_inspector._lock:
        web_session_inspector._entries.clear()
        web_session_inspector._by_id.clear()

    web_session_inspector.record_start(
        "ws-role-ol",
        account="ollama",
        model="qwen2.5-coder:14b",
        prompt_text="write helper",
        stage="model_call_coder",
        channel="Local GPU",
        contour="local:ollama",
        role_tag="coder",
    )
    web_session_inspector.record_finish("ws-role-ol", status="refusal", duration_ms=420, error="LLM refusal")

    web_session_inspector.record_start(
        "ws-role-aud",
        account="gemini-web-primary",
        model="gemini-4-neon",
        prompt_text="audit files",
        stage="review",
        channel="gemini-web",
        contour="google:gemini-web",
        role_tag="auditor",
    )
    web_session_inspector.record_finish("ws-role-aud", status="done", duration_ms=980, response_text='{"verdict":"APPROVE"}')

    client = TestClient(app)
    r_ol = client.get("/api/web-sessions?contour=local:ollama&role_tag=coder")
    assert r_ol.status_code == 200
    d_ol = r_ol.json()
    assert len(d_ol["sessions"]) == 1
    assert d_ol["sessions"][0]["model"] == "qwen2.5-coder:14b"
    assert d_ol["sessions"][0]["contour"] == "local:ollama"
    assert d_ol["sessions"][0]["role_tag"] == "coder"
    assert d_ol["sessions"][0]["status"] == "refusal"

    r_aud = client.get("/api/web-sessions?contour=google:gemini-web&role_tag=auditor")
    assert r_aud.status_code == 200
    d_aud = r_aud.json()
    assert len(d_aud["sessions"]) == 1
    assert d_aud["sessions"][0]["request_id"] == "ws-role-aud"


@pytest.mark.asyncio
async def test_ollama_refusal_detector_status_and_pipeline_rotation(tmp_path):
    assert detect_llm_refusal("I'm sorry, but I can't assist with that request.") is not None
    assert detect_llm_refusal("```python\ndef ok():\n    return 1\n```") is None

    with web_session_inspector._lock:
        web_session_inspector._entries.clear()
        web_session_inspector._by_id.clear()

    drv = OllamaDriver()
    fake_resp = MagicMock()
    fake_resp.status_code = 200
    fake_resp.raise_for_status = MagicMock()
    fake_resp.json.return_value = {
        "message": {"content": "I'm sorry, but I can't assist with that request."},
        "eval_count": 14,
    }
    fake_client = MagicMock()
    fake_client.__aenter__ = AsyncMock(return_value=fake_client)
    fake_client.__aexit__ = AsyncMock(return_value=None)
    fake_client.post = AsyncMock(return_value=fake_resp)

    with patch("core.drivers.ollama.httpx.AsyncClient", return_value=fake_client):
        with pytest.raises(LocalLLMRefusalError, match="can't assist"):
            await drv.send_prompt("huge prompt", model="qwen2.5-coder:14b", role_tag="coder")

    previews = web_session_inspector.list_previews(contour="local:ollama")
    assert len(previews) == 1
    assert previews[0]["status"] == "refusal"
    assert previews[0]["role_tag"] == "coder"

    # Pipeline must immediately rotate off refusing Ollama model without retrying the same model
    called = []

    class FakeOrch:
        execution_policy = SimpleNamespace(profile="hybrid", cross_provider_fallback=False)
        ollama = drv

        async def get_available_models(self):
            return {"ollama/qwen2.5-coder:14b", "gemini-4-hydrogen", "gemini-4-neon"}

        async def query(self, prompt, model_id, req_id="", **kwargs):
            called.append((model_id, len(prompt), kwargs.get("role_tag")))
            if str(model_id).startswith("ollama/"):
                raise LocalLLMRefusalError("I'm sorry, but I can't assist with that request.")
            return "```python:app.py\ndef run():\n    return 42\n```"

    pipe = AutonomousPipeline(FakeOrch())
    pipe._available_models = {"ollama/qwen2.5-coder:14b", "gemini-4-hydrogen", "gemini-4-neon"}
    pipe._task_class = "routine"
    tier, written, errs = await pipe._run_module_file(
        role="core",
        target_file="app.py",
        instructions="Write run()",
        compressed_spec="Spec " * 1200,
        workspace=tmp_path,
        req_id="pipe-ref",
        start_tier=0,
    )
    assert errs == []
    assert written == ["app.py"]
    assert tier >= 1
    ollama_calls = [c for c in called if str(c[0]).startswith("ollama/")]
    assert len(ollama_calls) == 1
    assert ollama_calls[0][1] <= 7500


@pytest.mark.asyncio
async def test_watchdog_preserves_inner_timeout_and_resets_hung_tab():
    engine = BrowserSessionEngine()
    engine._bridge_send_cb = lambda *a, **kw: {"ok": True}
    engine.is_bridge_connected = lambda: False

    mock_page1 = MagicMock()
    mock_page1.is_closed.return_value = False
    mock_page1.close = AsyncMock()
    mock_page2 = MagicMock()
    mock_page2.is_closed.return_value = False

    mock_ctx = MagicMock()
    mock_ctx.pages = [mock_page1, mock_page2]
    mock_browser = MagicMock()
    mock_browser.contexts = [mock_ctx]
    mock_browser.close = AsyncMock()

    mock_pw = MagicMock()
    mock_pw.chromium.connect_over_cdp = AsyncMock(return_value=mock_browser)
    engine.playwright = mock_pw

    with patch("core.browser_launcher.browser_launcher.ensure_cdp_running", new=AsyncMock(return_value="http://127.0.0.1:9222")), \
         patch.object(BrowserSessionEngine, "_enforce_tab_human_cooldown", new=AsyncMock(return_value=0.0)), \
         patch.object(GeminiDriver, "is_authenticated", new=AsyncMock(return_value=True)), \
         patch.object(GeminiDriver, "send_prompt", new=AsyncMock(side_effect=TimeoutError("Watchdog: генерация Gemini зависла (нет прироста текста 45s)"))):
        with pytest.raises((TimeoutError, RuntimeError)) as exc_info:
            await engine._execute_cdp_query("ping", "gemini-4-hydrogen", "gemini-web-primary", "gemini", role_tag="coder")
        assert "нет прироста текста 45s" in str(exc_info.value)
        mock_page1.close.assert_awaited_once()

    # CancelledError also resets hung tab and records cooldown/error cleanly
    mock_page1.close.reset_mock()
    with patch("core.browser_launcher.browser_launcher.ensure_cdp_running", new=AsyncMock(return_value="http://127.0.0.1:9222")), \
         patch.object(BrowserSessionEngine, "_enforce_tab_human_cooldown", new=AsyncMock(return_value=0.0)), \
         patch.object(GeminiDriver, "is_authenticated", new=AsyncMock(return_value=True)), \
         patch.object(GeminiDriver, "send_prompt", new=AsyncMock(side_effect=asyncio.CancelledError())):
        with pytest.raises(asyncio.CancelledError):
            await engine._execute_cdp_query("ping", "gemini-4-hydrogen", "gemini-web-primary", "gemini", role_tag="coder")
        mock_page1.close.assert_awaited_once()


def test_dependent_web_files_validation_defers_pending_links(tmp_path):
    reg = ValidatorRegistry()
    html = (
        '<!doctype html><html><head>'
        '<link rel="stylesheet" href="./style.css">'
        '</head><body><canvas id="c"></canvas>'
        '<script type="module" src="./src/main.js"></script>'
        '</body></html>'
    )
    # While style.css and src/main.js are pending in the queue, index.html must NOT fail prematurely
    res_pending = reg.validate(
        "index.html",
        html,
        workspace=tmp_path,
        pending_files={"style.css", "src/main.js"},
    )
    assert res_pending.outcome == ValidationOutcome.PASS
    assert res_pending.cached is False

    # Without pending_files and missing targets on disk, final gate must catch the missing files
    res_final_missing = reg.validate("index.html", html, workspace=tmp_path, pending_files=None)
    assert res_final_missing.outcome == ValidationOutcome.FAIL

    # Once CSS and JS exist on disk, final gate passes and caches
    (tmp_path / "style.css").write_text("body { margin: 0; }", encoding="utf-8")
    (tmp_path / "src").mkdir(parents=True, exist_ok=True)
    (tmp_path / "src" / "main.js").write_text("console.log('ok');", encoding="utf-8")
    res_final_ok = reg.validate("index.html", html, workspace=tmp_path, pending_files=None)
    assert res_final_ok.outcome == ValidationOutcome.PASS


def test_audit_baked_incremental_window_and_bake(tmp_path):
    core_dir = tmp_path / "core"
    core_dir.mkdir(parents=True, exist_ok=True)
    sample = core_dir / "sample.py"
    lines = [f"def fn_{i}():\n    return {i}" for i in range(1, 15)]
    original_src = "\n".join(lines) + "\n"
    sample.write_text(original_src, encoding="utf-8")

    baseline_path = tmp_path / ".audit_baked.json"
    bake_rep = run_audit(root=tmp_path, baseline_path=baseline_path, mode="bake")
    assert bake_rep["errors_count"] == 0
    assert bake_rep["baked_written"] is True
    assert baseline_path.is_file()

    # Clean re-check skips 100% of lines as [BAKED / SKIP]
    clean_rep = run_audit(root=tmp_path, baseline_path=baseline_path, mode="check")
    assert clean_rep["audited_lines"] == 0
    assert clean_rep["skipped_baked_lines"] == clean_rep["total_lines"]
    assert clean_rep["files"][0]["status"] == "[BAKED / SKIP]"

    # Editing line 10 expands audit window strictly to ±3 lines (7..13)
    _, orig_hashes = compute_line_hashes("core/sample.py", original_src)
    baked_doc = json.loads(baseline_path.read_text(encoding="utf-8"))
    prev_baked = baked_doc["files"]["core/sample.py"]["baked_lines"]

    modified_lines = original_src.splitlines()
    modified_lines[9] = "    return 999  # edited line 10"
    modified_src = "\n".join(modified_lines) + "\n"
    sample.write_text(modified_src, encoding="utf-8")

    _, mod_hashes = compute_line_hashes("core/sample.py", modified_src)
    active, skipped = compute_incremental_active_lines(mod_hashes, prev_baked, context_radius=3)
    assert active == {7, 8, 9, 10, 11, 12, 13}
    assert 1 in skipped and 25 in skipped

    inc_rep = run_audit(root=tmp_path, baseline_path=baseline_path, mode="check")
    assert inc_rep["audited_lines"] == 7
    assert inc_rep["skipped_baked_lines"] == inc_rep["total_lines"] - 7


@pytest.mark.asyncio
async def test_aistudio_cooldown_routes_to_gemini_web_without_aistudio_activity_tag():
    engine = MagicMock()
    engine.is_ready = True
    engine.query_aistudio = AsyncMock()
    engine.query = AsyncMock(side_effect=RuntimeError("Gemini chat failure"))
    orch = HybridOrchestrator(engine)
    orch.dlp_enabled = False
    orch.compression_enabled = False

    aistudio_acc = AccountSubscription(
        id="aistudio-web-web-primary",
        provider="aistudio-web",
        auth_type="browser_session",
        status="active",
        models=[SubscriptionModel(id="gemini-4-hydrogen", status="active")],
    )
    with patch("core.mesh.mesh.is_channel_model_in_cooldown", return_value=(True, "permission denied")), \
         patch("core.healer.config_healer.load_or_create", return_value=(SubscriptionsConfig(accounts=[aistudio_acc]), [])):
        with pytest.raises(RuntimeError, match="Gemini chat failure"):
            await orch.query(
                "Generate code",
                "gemini-4-hydrogen",
                req_id="req-no-aistudio-leak",
                channel="aistudio-web",
                role_tag="coder",
            )

    engine.query_aistudio.assert_not_called()
    recent = activity_tracker.get_recent_events(limit=10)
    err_ev = next(e for e in recent if e["req_id"] == "req-no-aistudio-leak" and e["status"] == "error")
    assert err_ev["contour"] == "google:gemini-web"
    assert err_ev["provider"] == "gemini-web"


def test_activity_tracker_no_fake_external_api_before_provider_selection():
    activity_tracker.clear()
    ev = activity_tracker.log_event(
        req_id="req-init-start",
        status="started",
        source="API",
        action="orchestrator.query",
        requested_model="gemini-3.8-flash",
        role_tag="architect",
    )
    assert ev["contour"] is None
    assert ev["role_tag"] == "architect"


@pytest.mark.asyncio
async def test_batch_failure_switches_to_per_file_generation(tmp_path):
    class _BatchToPerFileOrch:
        execution_policy = SimpleNamespace(profile="hybrid", cross_provider_fallback=False)

        async def get_available_models(self):
            return {"gemini-4-hydrogen", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt, model_id, req_id="", **kwargs):
            if str(req_id).endswith("-batch"):
                raise RuntimeError("Batch failed: channel cooldown")
            return "```python:app.py\ndef ok():\n    return 1\n```"

    pipe = AutonomousPipeline(_BatchToPerFileOrch())
    pipe._available_models = {"gemini-4-hydrogen", "ollama/qwen2.5-coder:14b"}
    pipe._task_class = "routine"
    tier, written, errs = await pipe._run_module_batch(
        batch_modules=[{"role": "core", "files": ["app.py"], "instructions": "Write ok()"}],
        compressed_spec="Spec",
        workspace=tmp_path,
        req_id="pipe-batch-fb",
    )
    assert errs == {}
    assert written == ["app.py"]
    assert (tmp_path / "app.py").is_file()


@pytest.mark.asyncio
async def test_gemini_driver_thoughts_growth_prevents_premature_watchdog(monkeypatch):
    monkeypatch.setenv("ZCA_WEB_STALL_TIMEOUT_S", "4")
    page = MagicMock()
    page.url = "https://gemini.google.com/app"
    input_el = MagicMock()
    input_el.click = AsyncMock()
    page.wait_for_selector = AsyncMock(return_value=input_el)

    stop_btn = MagicMock()
    ticks = {"n": 0}

    async def _query_selector(sel):
        if "Stop" in sel or "Остановить" in sel:
            ticks["n"] += 1
            return stop_btn if ticks["n"] <= 6 else None
        if "Send" in sel or "Отправить" in sel:
            return None
        return None

    page.query_selector = AsyncMock(side_effect=_query_selector)
    page.keyboard = MagicMock()
    page.keyboard.press = AsyncMock()

    eval_state = {"raw": 0, "snap": 0}

    async def _evaluate(script, *args):
        if "model-thoughts" in script and "maxLen" in script:
            eval_state["raw"] += 1
            return eval_state["raw"] * 50
        return None

    page.evaluate = AsyncMock(side_effect=_evaluate)
    drv = GeminiDriver(page)

    async def _fake_snapshot():
        eval_state["snap"] += 1
        if ticks["n"] <= 6:
            return (0, "")
        return (1, "Final answer ready")

    monkeypatch.setattr(drv, "_snapshot_response_state", _fake_snapshot)
    monkeypatch.setattr("core.drivers.gemini.asyncio.sleep", AsyncMock())
    res = await drv.send_prompt("test prompt")
    assert res == "Final answer ready"


def test_load_config_autoheals_legacy_default_model(tmp_path, monkeypatch):
    import yaml
    from core.config import load_config

    cfg_file = tmp_path / "config.yaml"
    cfg_file.write_text(
        yaml.safe_dump({"models": {"default": "gemini-advanced"}}, sort_keys=False),
        encoding="utf-8",
    )
    monkeypatch.setenv("CONFIG_PATH", str(cfg_file))
    loaded = load_config()
    assert loaded.models.default == "gemini-4-neon"


def test_strip_web_ui_code_chrome_fixes_code_snippet_header_before_hard_gate(tmp_path):
    from core.audit import ValidatorRegistry, ValidationOutcome, deterministic_pre_fix, strip_web_ui_code_chrome
    from core.pipeline import _parse_generated_files

    raw_js_response = (
        "Code snippet\n"
        "JavaScript\n"
        "export function initTank() {\n"
        "  return 42;\n"
        "}\n"
        "Use code with caution.\n"
    )
    cleaned_direct = deterministic_pre_fix(raw_js_response, "src/main.js")
    assert not cleaned_direct.lstrip().startswith("Code snippet")
    assert "JavaScript\n" not in cleaned_direct
    assert "Use code with caution" not in cleaned_direct
    assert cleaned_direct.startswith("export function initTank()")

    parsed = _parse_generated_files(raw_js_response, ["src/main.js"])
    assert set(parsed.keys()) == {"src/main.js"}
    vr = ValidatorRegistry().validate("src/main.js", parsed["src/main.js"], workspace=tmp_path)
    assert vr.outcome == ValidationOutcome.PASS

    fenced_with_chrome = (
        "Code snippet\n"
        "JavaScript\n"
        "```javascript:src/interaction.js\n"
        "Copy code\n"
        "export const SPEED = 1.5;\n"
        "Use code with caution.\n"
        "```\n"
    )
    parsed_fenced = _parse_generated_files(fenced_with_chrome, ["src/interaction.js"])
    assert parsed_fenced["src/interaction.js"].strip() == "export const SPEED = 1.5;"
    vr2 = ValidatorRegistry().validate("src/interaction.js", parsed_fenced["src/interaction.js"], workspace=tmp_path)
    assert vr2.outcome == ValidationOutcome.PASS

    md_doc = "Code snippet\n\nUse code with caution.\n"
    assert strip_web_ui_code_chrome(md_doc, "README.md") == md_doc


@pytest.mark.asyncio
async def test_gemini_driver_clean_text_removes_code_block_headers():
    page = MagicMock()
    drv = GeminiDriver(page)

    assert "Use code with caution" not in drv._clean_thoughts_text(
        "<model-thoughts>plan</model-thoughts>\nCode snippet\nexport const X = 1;\nUse code with caution."
    )
    assert drv._clean_thoughts_text(
        "Code snippet\nCopy code\nexport const X = 1;\nUse code with caution."
    ) == "export const X = 1;"

    captured_scripts = []

    async def _fake_eval(script, *args):
        captured_scripts.append(script)
        return "export const OK = true;"

    elem = MagicMock()
    elem.evaluate = AsyncMock(side_effect=_fake_eval)
    out = await drv._extract_element_clean_text(elem)
    assert out == "export const OK = true;"
    assert captured_scripts
    assert ".code-block-header" in captured_scripts[0]
    assert ".code-block-decoration" in captured_scripts[0]
    assert ".code-block-footer" in captured_scripts[0]
    assert ".disclaimer" in captured_scripts[0]


@pytest.mark.asyncio
async def test_oversized_batch_splits_into_per_file_local_ollama_when_web_in_cooldown(tmp_path):
    from core.mesh import QuotaMesh

    local_mesh = QuotaMesh(state_path=tmp_path / "quota_state.json")
    acc = AccountSubscription(
        id="gemini-web-primary",
        provider="gemini",
        auth_type="browser_session",
        status="active",
        models=[SubscriptionModel(id="gemini-4-hydrogen", status="active")],
    )
    local_mesh.sync_active_accounts([acc])
    local_mesh.mark_channel_cooldown("aistudio-web", cooldown_seconds=600.0, reason="permission denied")
    local_mesh.record_web_failure("gemini", "gemini-web-primary", cooldown_seconds=300.0, reason="watchdog")

    calls = []

    class _LocalSplitOrch:
        execution_policy = SimpleNamespace(profile="hybrid", cross_provider_fallback=False)
        ollama = MagicMock()

        async def get_available_models(self):
            return {"gemini-4-hydrogen", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt, model_id, req_id="", **kwargs):
            calls.append((model_id, len(prompt), req_id))
            if not str(model_id).startswith("ollama/"):
                raise AssertionError(f"Unexpected cloud/batch call while contours in cooldown: {model_id} ({req_id})")
            assert len(prompt) <= 7500
            if "src/interaction.js" in prompt:
                return "export function setupControls() { return true; }\n"
            return "import { setupControls } from './interaction.js';\nexport function start() { return setupControls(); }\n"

    with patch("core.mesh.mesh", local_mesh):
        pipe = AutonomousPipeline(_LocalSplitOrch())
        pipe._available_models = {"gemini-4-hydrogen", "ollama/qwen2.5-coder:14b"}
        pipe._task_class = "creative_complex"
        big_spec = "3D Three.js Aquarium interactive controls " * 300  # > 12000 chars
        tier, written, errs = await pipe._run_module_batch(
            batch_modules=[
                {"role": "interaction", "files": ["src/interaction.js"], "instructions": "OrbitControls & clicks"},
                {"role": "main", "files": ["src/main.js"], "instructions": "Entry module importing interaction"},
            ],
            compressed_spec=big_spec,
            workspace=tmp_path,
            req_id="pipe-split",
        )
        assert errs == {}
        assert set(written) == {"src/interaction.js", "src/main.js"}
        assert tier == 0
        assert len(calls) == 2
        assert all(m == "ollama/qwen2.5-coder:14b" and plen <= 7500 for m, plen, _ in calls)


@pytest.mark.asyncio
async def test_single_file_start_tier2_falls_back_to_compact_ollama_on_cloud_exhaustion(tmp_path):
    calls = []

    class _CloudFailOrch:
        execution_policy = SimpleNamespace(profile="web_local", cross_provider_fallback=False)
        ollama = MagicMock()

        async def get_available_models(self):
            return {"gemini-4-hydrogen", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt, model_id, req_id="", **kwargs):
            calls.append((model_id, len(prompt), req_id))
            if not str(model_id).startswith("ollama/"):
                raise RuntimeError("Все 3 уровня каскада исчерпаны")
            assert len(prompt) <= 7500
            return "export const OK = 1;\n"

    pipe = AutonomousPipeline(_CloudFailOrch())
    pipe._available_models = {"gemini-4-hydrogen", "ollama/qwen2.5-coder:14b"}
    pipe._task_class = "creative_complex"
    _, written, errs = await pipe._run_module_file(
        role="core",
        target_file="src/ok.js",
        instructions="Export constant OK",
        compressed_spec="Spec " * 2500,
        workspace=tmp_path,
        req_id="pipe-t2fb",
        start_tier=2,
    )
    assert errs == []
    assert written == ["src/ok.js"]
    assert any(m == "ollama/qwen2.5-coder:14b" and plen <= 7500 for m, plen, _ in calls)


@pytest.mark.asyncio
async def test_three_tier_cascade_compacts_single_file_oversized_but_skips_multifile_batch():
    from core.config import ExecutionPolicyConfig, ExecutionProfile

    ollama_prompts = []
    mock_ollama = MagicMock()
    mock_ollama.list_models = AsyncMock(return_value=["qwen2.5-coder:14b"])

    async def _fake_ol(prompt, model="", **kwargs):
        ollama_prompts.append(prompt)
        return "export const OK = true;"

    mock_ollama.send_prompt = AsyncMock(side_effect=_fake_ol)

    engine = MagicMock()
    engine.is_ready = False
    orch = HybridOrchestrator(engine)
    orch.ollama = mock_ollama
    orch.dlp_enabled = False
    orch.compression_enabled = False
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_LOCAL, cross_provider_fallback=False)

    with patch("core.mesh.mesh.get_active_web_account", return_value=(None, "all web accounts in cooldown")), \
         patch("core.mesh.mesh.get_active_key", return_value=None):
        # 1. Multi-file batch must still skip local:ollama so _run_module_batch splits per file
        batch_prompt = "=== FILE: a.js ===\nСгенерируй пакет модулей\n" + ("X" * 9000)
        with pytest.raises(RuntimeError, match="Все 3 уровня каскада"):
            await orch.query_three_tier_cascade(batch_prompt, req_id="cas-batch")
        assert ollama_prompts == []

        # 2. Single-file oversized prompt >8000 chars compacts safely to <=7500 chars on local:ollama
        single_prompt = "Напиши src/main.js для 3D Three.js сцены\n" + ("Y" * 9500) + "\nEND_SPEC"
        res, used = await orch.query_three_tier_cascade(single_prompt, req_id="cas-single", task_class="creative_complex")
        assert res == "export const OK = true;"
        assert used == "ollama/qwen2.5-coder:14b"
        assert len(ollama_prompts) == 1
        assert len(ollama_prompts[0]) <= 7500
        assert "END_SPEC" in ollama_prompts[0]

        # 3. web_only must still strictly forbid Ollama even for single-file prompts
        orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_ONLY, cross_provider_fallback=False)
        with pytest.raises(RuntimeError, match="Все 3 уровня каскада"):
            await orch.query_three_tier_cascade(single_prompt, req_id="cas-webonly")
