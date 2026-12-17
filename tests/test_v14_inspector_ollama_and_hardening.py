"""Tests for v1.4.0: code sanitation, tier_0 Ollama rotation, hard-stop fast exit, Local GPU inspector & log_full_sessions toggle."""
from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient


def test_deterministic_pre_fix_strips_think_banner_prose_and_unclosed_fences(tmp_path: Path):
    from core.audit import deterministic_pre_fix, validator_registry
    from core.pipeline import _parse_generated_files

    raw_leaked = (
        "<think>Thinking about boids math...</think>\n"
        "**[zero-copy-agent | Gemini 4 Hydrogen]**\n"
        "Вот готовый код для файла:\n"
        "```python:main_impl.py\n"
        "def run_sim():\n"
        "    return 42\n"
    )
    parsed = _parse_generated_files(raw_leaked, ["main_impl.py"])
    assert "main_impl.py" in parsed
    code = parsed["main_impl.py"]
    assert code.startswith("def run_sim():")
    assert "```" not in code
    assert "<think>" not in code
    assert "[zero-copy-agent" not in code

    fixed = deterministic_pre_fix(raw_leaked, "main_impl.py")
    assert fixed.startswith("def run_sim():")
    vr = validator_registry.validate("main_impl.py", code, workspace=tmp_path)
    assert vr.is_blocking() is False


@pytest.mark.asyncio
async def test_tier0_ollama_rotates_qwen_to_deepseek_and_escalates_on_empty_without_duplicate(tmp_path: Path, monkeypatch):
    from core.config import ExecutionPolicyConfig, ExecutionProfile, config as app_cfg
    from core.pipeline import AutonomousPipeline, resolve_tier_model

    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.HYBRID)

    # 1. With both qwen and deepseek installed, qwen -> exclude qwen -> deepseek
    avail_both = {"ollama/qwen2.5-coder:14b", "ollama/deepseek-r1:14b", "gemini-4-hydrogen"}
    assert resolve_tier_model(0, available_models=avail_both) == "ollama/qwen2.5-coder:14b"
    assert (
        resolve_tier_model(0, available_models=avail_both, exclude_models={"ollama/qwen2.5-coder:14b"})
        == "ollama/deepseek-r1:14b"
    )

    # 2. When only qwen exists on tier_0 and returns 54-token non-code reply, do NOT repeat qwen twice
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))
    calls = []
    prompts = []

    class _RotateFromLocalOrch:
        execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.HYBRID)

        async def get_available_models(self):
            return {"ollama/qwen2.5-coder:14b", "gemini-4-hydrogen"}

        async def query(self, prompt: str, model_id: str, req_id: str = "", **kwargs) -> str:
            calls.append(model_id)
            prompts.append((model_id, prompt))
            if model_id.startswith("ollama/"):
                return "Sure! I can help you write main_impl.py cleanly."
            return "```python:main_impl.py\ndef solve():\n    return 1\n```"

    pipe = AutonomousPipeline(_RotateFromLocalOrch())
    await pipe._refresh_available_models()
    tier_used, written, errs = await pipe._run_module_file(
        role="core_impl",
        target_file="main_impl.py",
        instructions="write solve()",
        compressed_spec="simple helper",
        workspace=tmp_path,
        req_id="ol-rot",
        start_tier=0,
    )
    assert errs == []
    assert written == ["main_impl.py"]
    assert tier_used == 1
    assert calls.count("ollama/qwen2.5-coder:14b") == 1
    # Simplified local prompt must omit NEED_CLARIFICATION and JSON wrapper instructions
    ol_prompt = next(p for m, p in prompts if m.startswith("ollama/"))
    assert "NEED_CLARIFICATION" not in ol_prompt


@pytest.mark.asyncio
async def test_pipeline_hard_stop_skips_second_rework_cycle_and_marks_fallback_to_ide(tmp_path: Path, monkeypatch):
    from core.activity_tracker import activity_tracker
    from core.pipeline import AutonomousPipeline

    activity_tracker.clear_ide_fallback_notice()
    monkeypatch.setattr("core.pipeline.gemini_decision.route_task", lambda t: _async_val({
        "source": "fallback", "needs_clarification": False, "clarification_questions": [],
        "needs_architect": True, "suggested_roles": [],
    }))
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))

    rework_calls = []

    class _HardStopOrch:
        async def get_available_models(self):
            return {"gemini-4-hydrogen", "gemma-4-31b-it", "gemini-4-neon"}

        async def query(self, prompt: str, model_id: str, req_id: str = "", **kwargs) -> str:
            if "-rework" in req_id or "-final" in req_id:
                rework_calls.append(req_id)
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "Build script",
                    "modules": [{"role": "core", "files": ["app.py"], "instructions": "write app"}],
                })
            if "-review" in req_id:
                return json.dumps({"verdict": "REJECT", "summary": "SyntaxError line 1", "module_feedback": {"app.py": "fix syntax"}})
            return "```python:app.py\ndef broken(:\n    pass\n```"

    pipe = AutonomousPipeline(_HardStopOrch())
    res = await pipe.run("Build script", workspace_dir=str(tmp_path), req_id="hs-fast")
    assert res["status"] == "fallback_to_ide"
    assert res["compute_owner"] == "ide_fallback"
    assert rework_calls == []
    activity_tracker.clear_ide_fallback_notice()


@pytest.mark.asyncio
async def test_ollama_logged_in_web_sessions_and_full_log_toggle_default_false(tmp_path: Path, monkeypatch):
    import core.browser_session as bs_mod
    import core.drivers.ollama as ol_mod
    from core.browser_session import WebSessionInspector
    from core.config import config as app_cfg, save_config
    from core.drivers.ollama import OllamaDriver
    import main as main_mod

    orig_full = getattr(app_cfg.execution, "log_full_sessions", False)
    orig_jsonl = getattr(app_cfg.execution, "web_sessions_jsonl_enabled", False)
    insp = WebSessionInspector(max_entries=50)
    monkeypatch.setattr(bs_mod, "web_session_inspector", insp)
    monkeypatch.setattr("core.config.get_data_dir", lambda: tmp_path)
    monkeypatch.setattr("core.config.get_config_path", lambda: tmp_path / "config.yaml")

    class _FakeOllamaResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {
                "message": {"content": "def hello():\n    return 'world'"},
                "eval_count": 54,
            }

    class _FakeAsyncClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            return _FakeOllamaResp()

    monkeypatch.setattr(httpx, "AsyncClient", _FakeAsyncClient)
    monkeypatch.setattr(app_cfg.execution, "log_full_sessions", False)
    monkeypatch.setattr(app_cfg.execution, "web_sessions_jsonl_enabled", True)

    try:
        drv = OllamaDriver(base_url="http://127.0.0.1:11434")
        out1 = await drv.send_prompt("Write secret sk-projSecret12345678", model="qwen2.5-coder:14b")
        assert "def hello()" in out1

        client = TestClient(main_mod.app)

        # 1. Default log_full_sessions=False: Local GPU visible with metadata, empty bodies
        r_def = client.get("/api/web-sessions?account=Local%20GPU")
        assert r_def.status_code == 200
        j_def = r_def.json()
        assert j_def["log_full_sessions"] is False
        assert len(j_def["sessions"]) == 1
        row1 = j_def["sessions"][0]
        assert row1["channel"] == "Local GPU"
        assert row1["model"] == "qwen2.5-coder:14b"
        assert row1["tier"] == 0
        assert row1["tokens"] == 54
        assert row1["prompt_chars"] > 0
        assert row1["response_chars"] > 0
        assert row1["payload_captured"] is False

        det1 = client.get(f"/api/web-sessions/{row1['request_id']}").json()["session"]
        assert det1["prompt_text"] == ""
        assert det1["response_text"] == ""

        # 2. Manual UI toggle enables full prompt/response capture & secret masking in JSONL
        r_set = client.post("/api/web-sessions/settings", json={"log_full_sessions": True})
        assert r_set.status_code == 200
        assert r_set.json()["log_full_sessions"] is True

        out2 = await drv.send_prompt("Write secret sk-projSecret12345678", model="deepseek-r1:14b")
        assert "def hello()" in out2

        r_full = client.get("/api/web-sessions?account=deepseek")
        assert r_full.status_code == 200
        rows_full = r_full.json()["sessions"]
        assert len(rows_full) == 1
        rid2 = rows_full[0]["request_id"]
        assert rows_full[0]["payload_captured"] is True

        det2 = client.get(f"/api/web-sessions/{rid2}").json()["session"]
        assert "Write secret" in det2["prompt_text"]
        assert "def hello()" in det2["response_text"]

        jsonl_lines = (tmp_path / "web_sessions.jsonl").read_text(encoding="utf-8").splitlines()
        assert len(jsonl_lines) == 2
        first_rec = json.loads(jsonl_lines[0])
        second_rec = json.loads(jsonl_lines[1])
        assert first_rec["channel"] == "Local GPU"
        assert first_rec["prompt_text"] == ""
        assert second_rec["channel"] == "Local GPU"
        assert "Secret12345678" not in second_rec["prompt_text"]
        assert "def hello()" in second_rec["response_text"]
    finally:
        app_cfg.execution.log_full_sessions = orig_full
        app_cfg.execution.web_sessions_jsonl_enabled = orig_jsonl
        save_config(app_cfg)


@pytest.mark.asyncio
async def test_web_task_decompose_avoids_main_impl_py_and_parser_rejects_cross_language_and_phantom_modules(tmp_path: Path):
    from core.pipeline import AutonomousPipeline, _parse_generated_files

    class _BadDecomposeOrch:
        async def get_available_models(self):
            return {"gemini-3.8-flash", "gemini-4-neon"}

        async def query(self, prompt: str, model_id: str, req_id: str = "", **kwargs) -> str:
            return "Не удалось построить JSON."

    pipe = AutonomousPipeline(_BadDecomposeOrch())
    await pipe._refresh_available_models()
    _, mods, _ = await pipe._decompose(
        "Сделай 3D-аквариум на Three.js (ES Modules через importmap): index.html, style.css, src/main.js, src/boids.js",
        req_id="web-dec",
    )
    all_files = [f for m in mods for f in m["files"]]
    assert "main_impl.py" not in all_files
    assert "index.html" in all_files
    assert "src/boids.js" in all_files

    # Cross-language JS/HTML response for .py target must be rejected (empty dict), not written as SyntaxError into .py
    js_for_py = (
        "```javascript:src/boids.js\nexport function step() { return 1; }\n```\n"
        "```html:index.html\n<!doctype html><html><body></body></html>\n```"
    )
    assert _parse_generated_files(js_for_py, ["main_impl.py"]) == {}

    # Single-target multi-block response must NEVER create phantom module_2..6.* files
    multi_for_one = (
        "```python\nfrom http.server import SimpleHTTPRequestHandler\n```\n"
        "```html\n<!doctype html><html><body>Hi</body></html>\n```\n"
        "```javascript:src/main.js\nconsole.log('hi');\n```"
    )
    parsed_one = _parse_generated_files(multi_for_one, ["src/main.js"])
    assert list(parsed_one.keys()) == ["src/main.js"]
    assert "console.log('hi');" in parsed_one["src/main.js"]


@pytest.mark.asyncio
async def test_aistudio_unauthenticated_sets_cooldown_and_log_full_sessions_writes_jsonl(tmp_path: Path, monkeypatch):
    import types
    from unittest.mock import AsyncMock
    import core.browser_launcher as bl_mod
    import core.browser_session as bs_mod
    import core.mesh as mesh_mod
    from core.browser_session import BrowserSessionEngine, WebSessionInspector
    from core.config import config as app_cfg
    from core.drivers.aistudio import AIStudioRateLimitError
    from core.mesh import QuotaMesh

    qm = QuotaMesh(state_path=tmp_path / "quota_state.json")
    insp = WebSessionInspector(max_entries=20)
    monkeypatch.setattr(mesh_mod, "mesh", qm)
    monkeypatch.setattr(bs_mod, "web_session_inspector", insp)
    monkeypatch.setattr("core.config.get_data_dir", lambda: tmp_path)

    class _UnauthPage:
        url = "https://accounts.google.com/v3/signin"

        async def goto(self, url: str, **kwargs):
            self.url = url

        async def query_selector(self, sel: str):
            if "ServiceLogin" in sel or 'has-text("Sign in")' in sel:
                return object()
            return None

    async def _fast_sleep(_s: float):
        return None

    monkeypatch.setattr("core.drivers.aistudio.asyncio.sleep", _fast_sleep)
    monkeypatch.setattr("core.browser_session.asyncio.sleep", _fast_sleep)
    monkeypatch.setattr(bl_mod.browser_launcher, "ensure_cdp_running", AsyncMock(return_value="http://127.0.0.1:9222"))

    fake_ctx = types.SimpleNamespace(
        pages=[_UnauthPage()],
        new_page=AsyncMock(return_value=_UnauthPage()),
    )
    fake_browser = types.SimpleNamespace(contexts=[fake_ctx], close=AsyncMock())
    fake_pw = types.SimpleNamespace(chromium=types.SimpleNamespace(connect_over_cdp=AsyncMock(return_value=fake_browser)))

    eng = BrowserSessionEngine()
    eng.playwright = fake_pw

    # Enable log_full_sessions=True even with web_sessions_jsonl_enabled=False -> still writes Data Dir web_sessions.jsonl
    monkeypatch.setattr(app_cfg.execution, "log_full_sessions", True)
    monkeypatch.setattr(app_cfg.execution, "web_sessions_jsonl_enabled", False)

    with pytest.raises(AIStudioRateLimitError, match="не авторизована"):
        await eng.query_aistudio("hi sk-projSecret998877", model_id="gemini-4-neon")

    assert qm.is_channel_in_cooldown("aistudio-web")[0] is True
    assert qm.is_channel_model_in_cooldown("aistudio-web", "gemini-4-neon")[0] is True

    jsonl_path = tmp_path / "web_sessions.jsonl"
    assert jsonl_path.is_file()
    records = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(records) == 1
    assert records[0]["status"] == "error"
    assert "Secret998877" not in records[0]["prompt_text"]


async def _async_val(val):
    return val
