import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from core.browser_session import WebSessionInspector, _mask_web_secrets
from core.config import ExecutionPolicyConfig, ExecutionProfile, is_provider_enabled_by_policy
from core.models import ModelCard
from core.orchestrator import HybridOrchestrator, classify_task_class
from core.pipeline import (
    AutonomousPipeline,
    _group_modules_into_batches,
    _parse_generated_files,
    _should_trigger_web_search,
)


@pytest.mark.asyncio
async def test_web_only_profile_disables_ollama_and_skips_ollama_launcher(monkeypatch):
    policy = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_ONLY)
    ok_ol, reason_ol = is_provider_enabled_by_policy("ollama", auth_type="local", policy=policy)
    assert ok_ol is False
    assert reason_ol == "disabled_by_profile:web_only"

    ok_web, _ = is_provider_enabled_by_policy("gemini", auth_type="browser_session", policy=policy)
    assert ok_web is True

    # Ensure OllamaLauncher is NOT started in web_only
    import main as main_mod
    from core.config import config as app_cfg
    launched = []

    async def _forbid_launch(**kwargs):
        launched.append(True)
        return True

    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_ONLY)
    monkeypatch.setattr("core.ollama_launcher.ollama_launcher.ensure_running", _forbid_launch)
    monkeypatch.setattr("core.ide_setup.sync_ide_if_needed", lambda *a, **kw: {"status": "skipped"})
    monkeypatch.setattr(main_mod, "sync_mesh_from_subscriptions", lambda *a, **kw: None)

    async with main_mod.lifespan(main_mod.app):
        pass
    assert launched == []

    # In web_only, orchestrator.route() routes everything to Chrome Bridge and never calls Ollama
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.execution_policy = policy
    orch._last_route_meta = {"actual_model": "gemini-4-neon", "provider": "gemini"}
    orch._detect_provider = lambda m: "gemini"
    called_models = []

    async def _fake_query(prompt, model_id, req_id=""):
        called_models.append(model_id)
        return "web_only_ok"

    orch.query = _fake_query
    snap = (
        ModelCard(id="gemini-4-neon", owned_by="zero-copy-agent:gemini"),
        ModelCard(id="qwen2.5-coder:14b", owned_by="zero-copy-agent:ollama"),
    )
    res = await orch.route("write unit test", profile="local", snapshot=snap, task_class="routine")
    assert res["status"] == "ok"
    assert called_models == ["gemini-4-neon"]


@pytest.mark.asyncio
async def test_task_class_routing_web_local_creative_vs_routine():
    assert classify_task_class("Сделай 3D сцену на Three.js с GLSL шейдером") == "creative_complex"
    assert classify_task_class("Спроектируй архитектуру микросервисов") == "architecture"
    assert classify_task_class("Добавь pydantic DTO схему для конфига") == "routine"

    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.WEB_LOCAL, cross_provider_fallback=False)
    orch._last_route_meta = {}
    orch._detect_provider = lambda m: "ollama" if "qwen" in m else "gemini"

    routed = []

    async def _fake_query(prompt, model_id, req_id=""):
        routed.append(model_id)
        return "ok"

    orch.query = _fake_query
    snap = (
        ModelCard(id="gemini-4-neon", owned_by="zero-copy-agent:gemini"),
        ModelCard(id="qwen2.5-coder:14b", owned_by="zero-copy-agent:ollama"),
    )

    await orch.route("3D Three.js aquarium with WebGL shaders", profile="fast", snapshot=snap)
    await orch.route("Write simple DTO dataclass", profile="fast", snapshot=snap)
    assert routed[0] == "gemini-4-neon"
    assert routed[1] in ("ollama/qwen2.5-coder:14b", "qwen2.5-coder:14b")


@pytest.mark.asyncio
async def test_project_contract_module_batching_extractor_and_websearch_filter(tmp_path: Path, monkeypatch):
    # 1. WebSearch filter suppresses local syntax/parsing/truncation errors, allows external lib errors
    assert _should_trigger_web_search("SyntaxError line 4: unexpected EOF") is False
    assert _should_trigger_web_search("[TRUNCATED] app.js: unclosed brackets") is False
    assert _should_trigger_web_search("Модуль 'ui' не вернул код для 'index.html'") is False
    assert _should_trigger_web_search("ModuleNotFoundError: No module named 'three'") is True

    # 2. Extractor strips surrounding prose and parses === FILE: ... === batches
    batch_raw = (
        "Вот готовые файлы проекта:\n"
        "=== FILE: src/math.js ===\n"
        "export const PI = 3.14;\n"
        "=== FILE: index.html ===\n"
        "<!doctype html><html><body><script type=\"module\" src=\"./src/math.js\"></script></body></html>\n"
    )
    parsed = _parse_generated_files(batch_raw, ["src/math.js", "index.html"])
    assert set(parsed.keys()) == {"src/math.js", "index.html"}
    assert parsed["src/math.js"].startswith("export const PI")

    # Prose-only reply must NOT become raw source -> triggers missing code contract error instead of false SyntaxError line 1
    assert _parse_generated_files("Извините, я могу помочь вам с этим вопросом.", ["app.py"]) == {}

    # 3. Grouping modules into batches of 2-3 files + project_contract propagation
    batches = _group_modules_into_batches(
        [
            {"role": "m1", "files": ["a.js"], "instructions": "a"},
            {"role": "m2", "files": ["b.js"], "instructions": "b"},
            {"role": "m3", "files": ["c.js"], "instructions": "c"},
            {"role": "m4", "files": ["d.js"], "instructions": "d"},
        ],
        max_files_per_batch=3,
    )
    assert len(batches) == 2
    assert len(batches[0]) == 3 and len(batches[1]) == 1

    monkeypatch.setattr("core.pipeline.gemini_decision.route_task", lambda t: _async_val({
        "source": "fallback", "needs_clarification": False, "clarification_questions": [],
        "needs_architect": True, "suggested_roles": [],
    }))
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))
    monkeypatch.setenv("ZCA_DISABLE_MODULE_BATCHING", "0")

    prompts_seen = []

    class _BatchOrch:
        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            prompts_seen.append((req_id, prompt))
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "3D canvas",
                    "project_contract": "Axes: Y-up; Exports: initScene() in scene.js",
                    "modules": [
                        {"role": "scene", "files": ["scene.js"], "instructions": "initScene"},
                        {"role": "html", "files": ["index.html"], "instructions": "entry"},
                    ],
                })
            if "-batch" in req_id:
                return (
                    "=== FILE: scene.js ===\nexport function initScene() { return 1; }\n"
                    "=== FILE: index.html ===\n<!doctype html><html><body><script type=\"module\" src=\"./scene.js\"></script></body></html>\n"
                )
            return json.dumps({"verdict": "APPROVE", "summary": "OK", "module_feedback": {}})

    pipe = AutonomousPipeline(_BatchOrch())
    res = await pipe.run("Build 3D Three.js canvas scene", workspace_dir=str(tmp_path))
    assert res["status"] == "approved"
    assert any("Axes: Y-up" in p for rid, p in prompts_seen if "-batch" in rid)


def test_web_session_inspector_ring_buffer_api_and_secret_masking(tmp_path: Path, monkeypatch):
    from core.config import config as app_cfg
    monkeypatch.setattr(app_cfg.execution, "log_full_sessions", True)

    # Secret masking
    masked = _mask_web_secrets("key1=AQ.Ab8RN6SecretMiddle1234 key2=AIzaSySecretKey9999 key3=sk-projSecretKey5555")
    assert "SecretMiddle" not in masked
    assert "SecretKey9999" not in masked
    assert "SecretKey5555" not in masked

    # Ring buffer cap (30)
    insp = WebSessionInspector(max_entries=30)
    for i in range(35):
        rid = f"cb-{i}"
        insp.record_start(rid, account="gemini-web-primary", model="gemini-4-argon", prompt_text=f"prompt {i}")
        insp.record_finish(rid, status="done", duration_ms=100 + i, response_text=f"resp {i}")

    previews = insp.list_previews(limit=50)
    assert len(previews) == 30
    assert previews[0]["request_id"] == "cb-34"
    assert "prompt_text" not in previews[0]
    detail = insp.get_detail("cb-34")
    assert detail["prompt_text"] == "prompt 34"
    assert detail["response_text"] == "resp 34"

    import main as main_mod
    monkeypatch.setattr("core.browser_session.web_session_inspector", insp)
    client = TestClient(main_mod.app)
    r_list = client.get("/api/web-sessions")
    assert r_list.status_code == 200
    assert len(r_list.json()["sessions"]) == 30
    r_det = client.get("/api/web-sessions/cb-34")
    assert r_det.status_code == 200
    assert r_det.json()["session"]["response_text"] == "resp 34"


@pytest.mark.asyncio
async def test_verify_web_runtime_catches_errors_and_triggers_single_repair(tmp_path: Path, monkeypatch):
    monkeypatch.setattr("core.pipeline.gemini_decision.route_task", lambda t: _async_val({
        "source": "fallback", "needs_clarification": False, "clarification_questions": [],
        "needs_architect": True, "suggested_roles": [],
    }))

    cdp_calls = 0

    async def _fake_cdp(ws):
        nonlocal cdp_calls
        cdp_calls += 1
        if cdp_calls == 1:
            return ["pageerror: ReferenceError: foo is not defined"], None
        return [], None

    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", _fake_cdp)
    webfix_prompts = []

    class _RuntimeFixOrch:
        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "Simple page",
                    "modules": [{"role": "ui", "files": ["index.html"], "instructions": "html"}],
                })
            if "-webfix" in req_id:
                webfix_prompts.append(prompt)
                return "```html:index.html\n<!doctype html><html><body>Fixed</body></html>\n```"
            if "-review" in req_id or "-final" in req_id:
                return json.dumps({"verdict": "APPROVE", "summary": "OK", "module_feedback": {}})
            return "```html:index.html\n<!doctype html><html><body><script>foo();</script></body></html>\n```"

    pipe = AutonomousPipeline(_RuntimeFixOrch())
    res = await pipe.run("Simple page", workspace_dir=str(tmp_path))
    assert res["status"] == "approved"
    assert len(webfix_prompts) == 1
    assert "ReferenceError: foo is not defined" in webfix_prompts[0]
    assert cdp_calls == 2


def test_v121_release_defaults_and_inspector_50():
    from core.config import ExecutionPolicyConfig, ExecutionProfile
    from core.browser_session import WebSessionInspector
    from core.pipeline import _should_trigger_web_search
    from core.version import __version__

    assert __version__ == "1.5.1"
    assert ExecutionPolicyConfig().profile == ExecutionProfile.WEB_ONLY

    assert _should_trigger_web_search("batch_parse_error: === FILE: app.js === missing") is False
    assert _should_trigger_web_search("missing export 'renderScene' in scene.js") is False

    insp = WebSessionInspector(max_entries=50)
    assert insp.max_entries == 50
    for i in range(55):
        rid = f"req-{i}"
        insp.record_start(rid, "acc1", "gemini-4-neon", f"prompt {i}", stage="model_batch", task_id=f"task-{i}")
        insp.record_finish(rid, "done", 100 + i, f"resp {i}", extracted_files=[f"f{i}.js"])
    previews = insp.list_previews(limit=50)
    assert len(previews) == 50
    assert previews[0]["task_id"] == "task-54"
    assert previews[0]["latency_ms"] == 154
    assert previews[0]["extracted_files"] == ["f54.js"]


@pytest.mark.asyncio
async def test_web_only_zero_requests_to_11434(monkeypatch):
    import types
    import urllib.request
    import httpx
    from core.config import config as app_cfg, ExecutionProfile
    from core.drivers.ollama import OllamaDriver
    from core.hardware import check_ollama_status
    from core.log_collector import fetch_ollama_runtime_status
    from core.ollama_launcher import OllamaLauncher
    from core.registry import ModelRegistry

    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_ONLY)
    monkeypatch.setattr(app_cfg.execution, "enabled_providers", {})

    network_calls = []

    class _FailAsyncClient:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def get(self, url, *args, **kwargs):
            network_calls.append(("httpx.get", url))
            raise AssertionError(f"Unexpected httpx GET to {url} in web_only mode")

        async def post(self, url, *args, **kwargs):
            network_calls.append(("httpx.post", url))
            raise AssertionError(f"Unexpected httpx POST to {url} in web_only mode")

    monkeypatch.setattr(httpx, "AsyncClient", _FailAsyncClient)
    monkeypatch.setattr(
        urllib.request,
        "build_opener",
        lambda *a, **kw: types.SimpleNamespace(
            open=lambda *oa, **okw: (_ for _ in ()).throw(AssertionError("Unexpected urllib request in web_only"))
        ),
    )

    drv = OllamaDriver()
    assert await drv.is_authenticated() is False
    assert await drv.list_models() == []
    assert await drv.unload_model("qwen2.5-coder:14b") is False

    launcher = OllamaLauncher()
    assert await launcher.is_running() is False
    assert launcher.last_status == "disabled_by_policy"
    assert await launcher.ensure_running(timeout=1.0) is False
    assert launcher.last_status == "disabled_by_policy"

    reg = ModelRegistry()
    health = await reg.check_providers(ollama_driver=drv)
    assert health["ollama"].connected is False
    assert health["ollama"].status_text == "Disabled by policy"

    assert check_ollama_status(force_refresh=True) == (False, [])
    rt = await fetch_ollama_runtime_status()
    assert rt["online"] is False
    assert rt.get("disabled_by_policy") is True
    assert network_calls == []


@pytest.mark.asyncio
async def test_verify_web_via_cdp_headless_fallback_detects_blank_canvas(tmp_path: Path, monkeypatch):
    import types
    from core.browser_launcher import browser_launcher
    from core.browser_session import engine
    from core.pipeline import verify_web_via_cdp

    (tmp_path / "index.html").write_text("<!doctype html><html><body><canvas></canvas></body></html>", encoding="utf-8")

    monkeypatch.setattr(browser_launcher, "ensure_cdp_running", lambda timeout=8.0: _async_val(None))

    launched_calls = []

    class _FakeMsg:
        def __init__(self, msg_type: str, text: str):
            self.type = msg_type
            self.text = text

    class _FakePage:
        def __init__(self):
            self._handlers = {}

        def on(self, event, cb):
            self._handlers.setdefault(event, []).append(cb)

        async def goto(self, url, wait_until="domcontentloaded", timeout=10000):
            for cb in self._handlers.get("console", []):
                cb(_FakeMsg("error", "WebGL shader failed"))

        async def evaluate(self, script):
            return {
                "rootWidth": 800,
                "rootHeight": 600,
                "textLen": 0,
                "canvasCount": 1,
                "svgCount": 0,
                "zeroCanvas": False,
                "blankCanvas": True,
            }

        async def screenshot(self, type="png"):
            return b"PNGDATA"

        async def close(self):
            return None

    class _FakeContext:
        async def new_page(self):
            return _FakePage()

    class _FakeBrowser:
        contexts = []

        async def new_context(self):
            return _FakeContext()

        async def close(self):
            return None

    class _FakeChromium:
        async def connect_over_cdp(self, url):
            raise AssertionError("connect_over_cdp must not be called when cdp_url is None")

        async def launch(self, headless=True):
            launched_calls.append(headless)
            return _FakeBrowser()

    monkeypatch.setattr(engine, "_ensure_playwright", lambda: _async_val(None))
    monkeypatch.setattr(engine, "playwright", types.SimpleNamespace(chromium=_FakeChromium()), raising=False)

    errors, shot = await verify_web_via_cdp(tmp_path)
    assert launched_calls == [True]
    assert shot == b"PNGDATA"
    assert any("console.error: WebGL shader failed" in e for e in errors)
    assert any("blank_canvas" in e for e in errors)


async def _async_val(v):
    return v
