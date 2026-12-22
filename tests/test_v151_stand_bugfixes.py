"""Regression unit tests for zero-copy-agent v1.5.1 stand bugfix patch (5 fixes)."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from types import SimpleNamespace

import pytest

from core.audit import (
    ValidationOutcome,
    ValidatorRegistry,
    collect_workspace_bare_imports,
)
from core.browser_session import WebSessionInspector
from core.drivers.gemini_decision import GeminiDecisionClient
from core.orchestrator import HybridOrchestrator
from core.pipeline import (
    _build_importmap_guard_note,
    _extract_json_dict,
    _quote_unquoted_json_keys,
    _should_trigger_web_search,
    execute_ide_rework,
)
from core.version import __version__


def test_extract_json_dict_parses_unquoted_and_relaxed_js_objects():
    # Stand regression #45 / #46: JSON\n{\ncompressed_spec: "..." with URLs, colons, trailing commas, unquoted keys
    raw_reply = (
        "JSON\n"
        "{\n"
        '  compressed_spec: "3D аквариум с URL https://unpkg.com/three@0.170.0: сцена и рыбы",\n'
        "  'project_contract': {\n"
        '    coord_system: "Y-up: (-10..10)",\n'
        '    modules: [{role: "scene", files: ["index.html", "src/main.js",],},],\n'
        "  },\n"
        '  notes: "используй режим "fast" аккуратно",\n'
        "}\n"
    )
    quoted = _quote_unquoted_json_keys(raw_reply)
    assert "https:" in quoted
    assert '"https' not in quoted

    parsed = _extract_json_dict(raw_reply)
    assert isinstance(parsed, dict)
    assert parsed["compressed_spec"].startswith("3D аквариум с URL https://unpkg.com/three@0.170.0:")
    assert parsed["project_contract"]["coord_system"] == "Y-up: (-10..10)"
    assert parsed["project_contract"]["modules"][0]["role"] == "scene"
    assert parsed["project_contract"]["modules"][0]["files"] == ["index.html", "src/main.js"]
    assert '"fast"' in parsed["notes"]


def test_importmap_guard_blocks_removal_and_prefers_vendor_or_cdn(tmp_path: Path):
    src_dir = tmp_path / "src"
    src_dir.mkdir(parents=True, exist_ok=True)
    (src_dir / "main.js").write_text(
        "import * as THREE from 'three';\n"
        "import { OrbitControls } from 'three/addons/controls/OrbitControls.js';\n"
        "// import { ignored } from 'not-a-dep';\n"
        "export const ok = true;\n",
        encoding="utf-8",
    )

    bare = collect_workspace_bare_imports(tmp_path)
    assert bare == {"three", "three/addons/controls/OrbitControls.js"}

    reg = ValidatorRegistry()

    # 1. Missing ./node_modules/... in importmap must fail AND explicitly warn not to remove <script type="importmap">
    html_node_modules = (
        '<!doctype html><html><head>'
        '<script type="importmap">{"imports":{"three":"./node_modules/three/build/three.module.js"}}</script>'
        '</head><body><script type="module" src="./src/main.js"></script></body></html>'
    )
    r1 = reg.validate("index.html", html_node_modules, workspace=tmp_path)
    assert r1.outcome == ValidationOutcome.FAIL
    assert r1.rule == "html_importmap"
    assert "не удаляй" in r1.message.lower()

    # 2. Removing <script type="importmap"> altogether while JS modules use bare imports must be rejected by Hard Gate!
    html_stripped = (
        "<!doctype html><html><head><title>Aqua</title></head>"
        '<body><script type="module" src="./src/main.js"></script></body></html>'
    )
    r2 = reg.validate("index.html", html_stripped, workspace=tmp_path)
    assert r2.outcome == ValidationOutcome.FAIL
    assert r2.rule == "html_importmap"
    assert "three" in r2.message

    # 3. Fixer prompt guard instructs to keep importmap and prefer ./vendor/... if present, else CDN
    note_cdn = _build_importmap_guard_note(tmp_path, "index.html", error_context=r1.message)
    assert "ЗАПРЕЩЕНО удалять" in note_cdn
    assert "unpkg.com" in note_cdn

    vendor_three = tmp_path / "vendor" / "three" / "three.module.js"
    vendor_three.parent.mkdir(parents=True, exist_ok=True)
    vendor_three.write_text("export class Scene {}\n", encoding="utf-8")
    note_vendor = _build_importmap_guard_note(tmp_path, "index.html", error_context=r1.message)
    assert "./vendor/three/three.module.js" in note_vendor

    # 4. Valid importmap pointing to existing vendor / CDN passes Hard Gate
    html_valid = (
        '<!doctype html><html><head>'
        '<script type="importmap">{"imports":{"three":"./vendor/three/three.module.js",'
        '"three/addons/":"https://unpkg.com/three@0.170.0/examples/jsm/"}}</script>'
        '</head><body><script type="module" src="./src/main.js"></script></body></html>'
    )
    r3 = reg.validate("index.html", html_valid, workspace=tmp_path)
    assert r3.outcome == ValidationOutcome.PASS


@pytest.mark.asyncio
async def test_visual_qc_skips_text_only_channel_without_base64_prompt(monkeypatch, caplog):
    async def _no_decisions(*args, **kwargs):
        return None

    monkeypatch.setattr(GeminiDecisionClient, "_call_decisions", _no_decisions)

    called = {"count": 0}
    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch._last_route_meta = {"contour": "google:gemini-web", "actual_model": "gemini-3.8-flash"}

    async def _avail():
        return {"gemini-3.8-flash"}

    async def _forbidden_query(prompt: str, model_id: str, req_id: str = "") -> str:
        called["count"] += 1
        return '{"verdict": "REJECT"}'

    orch.get_available_models = _avail
    orch.query = _forbidden_query
    assert orch.supports_native_image_attachments("gemini-3.8-flash") is False

    caplog.set_level(logging.INFO)
    client = GeminiDecisionClient(api_key="AIzaCustomZca6Key")
    qc = await client.inspect_screenshot(b"\x89PNG\r\n\x1a\nfake", task_summary="3d aquarium", orchestrator=orch)

    assert called["count"] == 0
    assert qc["verdict"] == "PASS"
    assert qc.get("skipped") is True
    assert qc["source"] == "skipped:text_only"
    assert "skipped: text-only channel" in " ".join(qc.get("reasons") or [])
    assert any("skipped: text-only channel" in rec.message for rec in caplog.records)


def test_web_search_skips_browser_404_and_module_specifier_errors():
    assert _should_trigger_web_search('pageerror: Failed to resolve module specifier "three"') is False
    assert _should_trigger_web_search("TypeError: Relative references must start with either '/', './', or '../'") is False
    assert _should_trigger_web_search("console.error: Failed to load resource: the server responded with a status of 404 (File not found)") is False
    assert _should_trigger_web_search("Визуальный ОТК: REJECT") is False
    # External Python library failure still allows WebSearch
    assert _should_trigger_web_search("ModuleNotFoundError: No module named 'three'") is True


@pytest.mark.asyncio
async def test_web_sessions_jsonl_persists_extracted_files_and_version(tmp_path: Path, monkeypatch):
    from core.config import config as app_cfg

    monkeypatch.setattr("core.config.get_data_dir", lambda: tmp_path)
    monkeypatch.setattr(app_cfg.execution, "web_sessions_jsonl_enabled", True)
    monkeypatch.setattr(app_cfg.execution, "log_full_sessions", False)

    insp = WebSessionInspector(max_entries=10)
    insp.record_start(
        "ws-101",
        account="gemini-web-primary",
        model="gemini-4-neon",
        prompt_text="generate src/main.js",
        stage="model_batch",
    )
    insp.record_finish("ws-101", status="done", duration_ms=1200, response_text="=== FILE: src/main.js ===\nexport const x = 1;")
    insp.attach_latest_extracted_files(["src/main.js", "style.css"])

    jsonl_path = tmp_path / "web_sessions.jsonl"
    assert jsonl_path.is_file()
    rows = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    assert rows[0]["request_id"] == "ws-101"
    assert rows[0]["extracted_files"] == ["src/main.js", "style.css"]

    # Also verify rework_from_ide attaches extracted file into Data Dir web_sessions.jsonl
    import core.browser_session as bs_mod
    monkeypatch.setattr(bs_mod, "web_session_inspector", insp)

    ws = tmp_path / "ws_project"
    ws.mkdir()
    (ws / "app.js").write_text("export const v = 1;\n", encoding="utf-8")

    class _FakeOrch:
        execution_policy = SimpleNamespace(local_llm_enabled=False)

        async def query(self, prompt: str, model_id: str, req_id: str = "", **kw) -> str:
            insp.record_start("ws-rework", account="gemini-web-primary", model=model_id, prompt_text=prompt, stage="fixer")
            insp.record_finish("ws-rework", status="done", duration_ms=500, response_text="```js\nexport const v = 2;\n```")
            return "```js\nexport const v = 2;\n```"

    res = await execute_ide_rework(
        workspace_dir=str(ws),
        target_file="app.js",
        issues=["Обнови константу до 2"],
        orchestrator=_FakeOrch(),
        mode="auto",
        task_id="test-rw-jsonl",
    )
    assert res["ok"] is True
    rows_after = [json.loads(line) for line in jsonl_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert rows_after[-1]["request_id"] == "ws-rework"
    assert rows_after[-1]["extracted_files"] == ["app.js"]

    assert __version__ == "1.6.1"


@pytest.mark.asyncio
async def test_ollama_install_streaming_progress_cancel_and_ui_endpoints(tmp_path: Path, monkeypatch):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from core.ollama_launcher import OllamaLauncher
    from core.ui_api import ui_router

    monkeypatch.setattr("sys.platform", "win32")

    # 1. Verify streaming download tracks downloaded_bytes/total_bytes/percent/detail and finishes cleanly
    installed_flag = {"done": False}
    exe_fake = tmp_path / "ollama.exe"
    exe_fake.write_text("stub", encoding="utf-8")

    launcher = OllamaLauncher()
    monkeypatch.setattr(
        launcher,
        "find_executable",
        lambda binary_override=None: exe_fake if installed_flag["done"] else None,
    )

    class _FakeResp:
        headers = {"content-length": "262144"}

        def raise_for_status(self):
            return None

        async def aiter_bytes(self, chunk_size=65536):
            for _ in range(4):
                yield b"x" * 65536

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

    class _FakeClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url):
            return _FakeResp()

    class _FakePopen:
        def __init__(self, *a, **kw):
            self._polls = 0
            installed_flag["done"] = True

        def poll(self):
            self._polls += 1
            return 0

        def communicate(self):
            return ("", "")

        @property
        def returncode(self):
            return 0

        def terminate(self):
            pass

        def kill(self):
            pass

    monkeypatch.setattr("httpx.AsyncClient", _FakeClient)
    monkeypatch.setattr("subprocess.Popen", _FakePopen)

    res = await launcher.install_ollama(timeout=30.0)
    assert res["ok"] is True
    assert res["status"] == "installed"
    st = launcher.get_install_status()
    assert st["done"] is True
    assert st["ok"] is True
    assert st["percent"] == 100.0
    assert st["downloaded_bytes"] == 262144
    assert st["total_bytes"] == 262144

    # 2. Verify cancel_install flips state to cancelled cleanly
    cancel_res = launcher.cancel_install()
    assert cancel_res["status"] == "cancelled"
    assert cancel_res["active"] is False
    assert cancel_res["done"] is True

    # 3. Verify non-blocking /v1/ui/local-llm/install/{start,status,cancel} routes & UI DOM hooks
    import core.ollama_launcher as ol_mod
    import core.ui_api as ui_mod

    ui_mod._ollama_install_task = None
    monkeypatch.setattr(ol_mod, "ollama_launcher", launcher)

    app = FastAPI()
    app.include_router(ui_router)
    client = TestClient(app)

    r_status = client.get("/v1/ui/local-llm/install/status")
    assert r_status.status_code == 200
    assert r_status.json()["ok"] is True

    r_start = client.post("/v1/ui/local-llm/install/start")
    assert r_start.status_code == 200
    assert r_start.json()["ok"] is True

    r_cancel = client.post("/v1/ui/local-llm/install/cancel")
    assert r_cancel.status_code == 200
    assert r_cancel.json()["status"] == "cancelled"

    html_src = Path("static/index.html").read_text(encoding="utf-8")
    js_src = Path("static/app.js").read_text(encoding="utf-8")
    assert "ollama-install-progress-wrap" in html_src
    assert "ollama-install-progress-bar" in html_src
    assert "btn-cancel-ollama-install" in html_src
    assert "/v1/ui/local-llm/install/start" in js_src
    assert "/v1/ui/local-llm/install/status" in js_src
    assert "/v1/ui/local-llm/install/cancel" in js_src
