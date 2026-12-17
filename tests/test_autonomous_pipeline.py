"""Unit tests for Ollama /api/chat fix, WebSearch, AutonomousPipeline escalation, and async MCP pipeline tools."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from core import mcp_server
from core.drivers.ollama import OllamaDriver
from core.pipeline import AutonomousPipeline, TIER_MODELS, should_escalate_tier
from core.web_search import _enrich_query_year, search_solution


@pytest.mark.asyncio
async def test_ollama_send_prompt_uses_api_chat_and_options(monkeypatch):
    captured = {}

    class _FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"message": {"content": "def hello():\n    return 'world'"}, "eval_count": 12}

    class _FakeClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            captured["url"] = url
            captured["payload"] = json
            return _FakeResp()

    monkeypatch.setenv("ZCA_OLLAMA_NUM_CTX", "16384")
    monkeypatch.setattr("core.drivers.ollama.httpx.AsyncClient", _FakeClient)

    drv = OllamaDriver(base_url="http://127.0.0.1:11434")
    out = await drv.send_prompt("Write hello()", model="qwen2.5-coder:14b")
    assert "def hello" in out
    assert captured["url"].endswith("/api/chat")
    assert captured["payload"]["messages"][0]["role"] == "system"
    assert captured["payload"]["messages"][1]["role"] == "user"
    assert captured["payload"]["options"] == {
        "num_ctx": 16384,
        "num_predict": 8192,
        "temperature": 0.2,
    }


@pytest.mark.asyncio
async def test_web_search_solution_and_safe_fallback(monkeypatch):
    assert _enrich_query_year("Three.js shader compile error").endswith("2026")
    assert _enrich_query_year("Python asyncio 2025 error") == "Python asyncio 2025 error"

    fake_html = (
        '<a class="result__a" href="//duckduckgo.com/l/?uddg=https%3A%2F%2Fexample.com%2Ffix">Fix Shader Error</a>'
        '<a class="result__snippet">Use precision highp float in WebGL2.</a>'
    )

    class _OkResp:
        text = fake_html

        def raise_for_status(self):
            return None

    class _OkClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, data=None):
            return _OkResp()

    monkeypatch.setattr("core.web_search.httpx.AsyncClient", _OkClient)
    res = await search_solution("Three.js shader error", max_results=3)
    assert "Fix Shader Error" in res
    assert "https://example.com/fix" in res

    class _ErrClient(_OkClient):
        async def post(self, url, data=None):
            raise RuntimeError("Network down")

    monkeypatch.setattr("core.web_search.httpx.AsyncClient", _ErrClient)
    assert await search_solution("Three.js shader error") == ""


@pytest.mark.asyncio
async def test_pipeline_tiered_escalation_and_web_search_on_reject(tmp_path: Path, monkeypatch):
    from core.config import config as app_cfg, ExecutionProfile
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_LOCAL)
    assert should_escalate_tier([["SyntaxError"], ["SyntaxError"]]) is True
    assert should_escalate_tier([["err1", "err2"], ["err1"]]) is False

    search_calls = []

    async def fake_search(q: str, max_results: int = 5) -> str:
        search_calls.append(q)
        return "WebSearch Tip: fix syntax in app_mod.py"

    monkeypatch.setattr("core.pipeline.search_solution", fake_search)
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))

    calls = []
    review_count = 0

    class _FakeOrch:
        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            nonlocal review_count
            calls.append((model_id, prompt))

            # Step 1: Decomposition
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "Build math module",
                    "modules": [
                        {"role": "math_core", "files": ["app_mod.py"], "instructions": "Implement add(a,b)"},
                    ],
                })

            # Step 3: Architect review
            if "-review" in req_id or "-final" in req_id:
                review_count += 1
                if review_count == 1:
                    return json.dumps({
                        "verdict": "REJECT",
                        "summary": "Missing docstring and edge check",
                        "module_feedback": {"math_core": "Add docstring"},
                    })
                return json.dumps({"verdict": "APPROVE", "summary": "All good", "module_feedback": {}})

            # Step 2: Module execution (tier_0 fails twice with SyntaxError -> escalates to tier_1 -> succeeds!)
            if model_id.startswith("ollama/"):
                return "```python:app_mod.py\ndef broken(:\n    pass\n```"
            if model_id in TIER_MODELS[1]:
                return "```python:app_mod.py\ndef add(a, b):\n    return a + b\n```"
            # Rework on tier_2 after REJECT (must include WebSearch hint)
            assert "WebSearch Tip: fix syntax in app_mod.py" in prompt
            return "```python:app_mod.py\ndef add(a, b):\n    \"\"\"Adds numbers.\"\"\"\n    return a + b\n```"

    pipe = AutonomousPipeline(_FakeOrch())
    res = await pipe.run("Create add function", workspace_dir=str(tmp_path))

    assert res["status"] == "approved"
    assert "app_mod.py" in res["files"]
    assert res["module_tiers"]["math_core"] == 2
    assert len(search_calls) >= 1
    assert (tmp_path / "app_mod.py").is_file()


@pytest.mark.asyncio
async def test_mcp_start_autonomous_pipeline_and_get_status(tmp_path: Path, monkeypatch):
    async def fake_run(self, task: str, workspace_dir: str, req_id: str = "pipe"):
        self._emit("decompose", tier=2, message="Decomposing")
        await asyncio.sleep(0.05)
        self._emit("completed", tier=0, message="Done")
        return {"status": "approved", "files": ["ok.py"], "module_tiers": {"core": 0}, "summary": "OK"}

    monkeypatch.setattr("core.pipeline.AutonomousPipeline.run", fake_run)
    orig_orch = mcp_server._orchestrator
    mcp_server.init_mcp(MagicMock())

    try:
        start_raw = await mcp_server.execute_tool(
            "start_autonomous_pipeline",
            {"task": "Build widget", "workspace_dir": str(tmp_path)},
        )
        start_data = json.loads(start_raw)
        assert start_data["status"] == "running"
        job_id = start_data["job_id"]

        await asyncio.sleep(0.15)
        st_raw = await mcp_server.execute_tool("get_pipeline_status", {"job_id": job_id})
        st_data = json.loads(st_raw)
        assert st_data["status"] == "approved"
        assert st_data["result"]["files"] == ["ok.py"]
        assert len(st_data["recent_logs"]) >= 2
    finally:
        mcp_server._orchestrator = orig_orch


@pytest.mark.asyncio
async def test_get_available_models_and_live_pool_filtering(monkeypatch):
    from types import SimpleNamespace
    from core.orchestrator import HybridOrchestrator

    fake_cfg = SimpleNamespace(
        accounts=[
            SimpleNamespace(
                id="claude-empty",
                provider="anthropic",
                auth_type="api_key",
                api_key="",
                status="active",
                models=[SimpleNamespace(id="claude-3-5-sonnet", name="Claude", status="active")],
            ),
            SimpleNamespace(
                id="gemini-ok",
                provider="gemini",
                auth_type="api_key",
                api_key="test-key-123",
                status="active",
                models=[SimpleNamespace(id="gemini-3.5-flash", name="Flash", status="active")],
            ),
        ]
    )
    monkeypatch.setattr("core.orchestrator.config_healer.load_or_create", lambda: (fake_cfg, None))

    orch = HybridOrchestrator.__new__(HybridOrchestrator)
    orch.ollama = MagicMock()

    async def _fake_list():
        return ["qwen2.5-coder:14b"]

    orch.ollama.list_models = _fake_list

    avail = await orch.get_available_models()
    assert "gemini-3.5-flash" in avail
    assert "ollama/qwen2.5-coder:14b" in avail
    assert "claude-3-5-sonnet" not in avail

    # Verify query_role_with_fallback skips unavailable models (claude-3-5-sonnet)
    orch.config = MagicMock()
    orch.config.cascade.coder.primary = "claude-3-5-sonnet"
    orch.config.cascade.coder.fallback_order = ["claude-3-5-sonnet", "gemini-3.5-flash"]
    orch.config.cascade.fallback_order = ["gemini", "ollama"]
    orch.executor_model = None
    orch._init_executor_model = None

    queried = []

    async def _fake_query(model_id, prompt):
        queried.append(model_id)
        return "ok"

    orch._query_model = _fake_query
    ans, used = await orch.query_role_with_fallback("coder", "hello", req_id="t-pool")
    assert ans == "ok"
    assert used == "gemini-3.5-flash"
    assert queried == ["gemini-3.5-flash"]


@pytest.mark.asyncio
async def test_ollama_unload_model_and_vram_swap(tmp_path: Path, monkeypatch):
    from core.config import config as app_cfg, ExecutionProfile
    monkeypatch.setattr(app_cfg.execution, "profile", ExecutionProfile.WEB_LOCAL)
    posted = []

    class _Resp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"status": "ok"}

    class _Client:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            posted.append((url, json))
            return _Resp()

    monkeypatch.setattr("core.drivers.ollama.httpx.AsyncClient", _Client)
    drv = OllamaDriver(base_url="http://127.0.0.1:11434")
    ok = await drv.unload_model("ollama/deepseek-r1:14b")
    assert ok is True
    assert len(posted) == 1
    assert posted[0][0].endswith("/api/generate")
    assert posted[0][1]["model"] == "deepseek-r1:14b"
    assert posted[0][1]["keep_alive"] == 0

    # Verify AutonomousPipeline swaps DeepSeek <-> Qwen only when analyst is enabled, and retains Qwen in VRAM until session end
    monkeypatch.setenv("ZCA_ENABLE_LOCAL_ANALYST", "1")
    events = []

    class _OrchWithOllama:
        def __init__(self):
            self.ollama = MagicMock()

            async def _unload(m):
                events.append(("unload", m))
                return True

            self.ollama.unload_model = _unload

        async def get_available_models(self):
            return {"ollama/deepseek-r1:14b", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            events.append(("query", model_id))
            if "deepseek-r1" in model_id:
                return "Plan: implement add(a, b)"
            return "```python:mod.py\ndef add(a, b):\n    return a + b\n```"

    pipe = AutonomousPipeline(_OrchWithOllama())
    await pipe._refresh_available_models()
    used_tier, written, errs = await pipe._run_module_file(
        role="core",
        target_file="mod.py",
        instructions="add",
        compressed_spec="add",
        workspace=tmp_path,
        req_id="swap",
    )
    assert used_tier == 0
    assert written == ["mod.py"]
    assert errs == []
    assert events == [
        ("query", "ollama/deepseek-r1:14b"),
        ("unload", "ollama/deepseek-r1:14b"),
        ("query", "ollama/qwen2.5-coder:14b"),
    ]
    assert pipe._active_local_model == "ollama/qwen2.5-coder:14b"


@pytest.mark.asyncio
async def test_gemini_decision_routing_visual_qc_and_fallback(monkeypatch):
    from core.drivers.gemini_decision import GeminiDecisionClient

    # 1. Soft fallback when no API key is configured
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.delenv("GOOGLE_API_KEY", raising=False)
    monkeypatch.setattr("core.drivers.gemini_decision._resolve_google_api_key", lambda: None)

    no_key_client = GeminiDecisionClient()
    fb = await no_key_client.route_task("сделай сайт")
    assert fb["source"] == "fallback"
    assert fb["needs_clarification"] is True

    # 2. Active gemini-decision-1 routing + visual QC REJECT
    class _FakeDecResp:
        def __init__(self, data):
            self._data = data

        def raise_for_status(self):
            return None

        def json(self):
            return self._data

    class _FakeDecClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            mode = (json or {}).get("input", {}).get("mode")
            if mode == "intake_router":
                return _FakeDecResp({
                    "decision": "clear_local",
                    "probabilities": {"needs_clarification": 0.1},
                    "roles": ["ui_core"],
                })
            return _FakeDecResp({
                "decision": "REJECT",
                "probabilities": {"defect": 0.92},
                "reasons": ["black_screen"],
            })

    monkeypatch.setattr("core.drivers.gemini_decision.httpx.AsyncClient", _FakeDecClient)
    client = GeminiDecisionClient(api_key="fake-key")
    route = await client.route_task("Создать калькулятор на HTML и JS")
    assert route["source"] == "gemini-decision-1"
    assert route["needs_clarification"] is False
    assert route["needs_architect"] is False
    assert route["suggested_roles"] == ["ui_core"]

    qc = await client.inspect_screenshot(b"\x89PNG\r\n\x1a\nfake", task_summary="calc")
    assert qc["source"] == "gemini-decision-1"
    assert qc["verdict"] == "REJECT"
    assert "black_screen" in qc["reasons"]


@pytest.mark.asyncio
async def test_mcp_waiting_for_user_and_reply_to_pipeline(tmp_path: Path, monkeypatch):
    async def _fake_route(task: str):
        return {
            "source": "gemini-decision-1",
            "needs_clarification": True,
            "clarification_questions": ["Какая цветовая схема нужна?"],
            "needs_architect": True,
            "suggested_roles": [],
        }

    monkeypatch.setattr("core.pipeline.gemini_decision.route_task", _fake_route)
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))

    class _FakeOrch:
        async def get_available_models(self):
            return {"ollama/qwen2.5-coder:14b", "gemini-4-neon"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "Widget",
                    "modules": [{"role": "core", "files": ["widget.py"], "instructions": "make widget"}],
                })
            if "-review" in req_id or "-final" in req_id:
                return json.dumps({"verdict": "APPROVE", "summary": "OK", "module_feedback": {}})
            return "```python:widget.py\nVALUE = 1\n```"

    orig_orch = mcp_server._orchestrator
    mcp_server.init_mcp(_FakeOrch())
    try:
        start_raw = await mcp_server.execute_tool(
            "start_autonomous_pipeline",
            {"task": "сделай виджет", "workspace_dir": str(tmp_path)},
        )
        job_id = json.loads(start_raw)["job_id"]

        # Wait until pipeline enters waiting_for_user
        st_data = {}
        for _ in range(30):
            await asyncio.sleep(0.05)
            st_data = json.loads(await mcp_server.execute_tool("get_pipeline_status", {"job_id": job_id}))
            if st_data["status"] == "waiting_for_user":
                break
        assert st_data["status"] == "waiting_for_user"
        assert "Какая цветовая схема нужна?" in st_data["questions"]

        rep = json.loads(
            await mcp_server.execute_tool(
                "reply_to_pipeline",
                {"job_id": job_id, "answer": "делай на свой вкус"},
            )
        )
        assert rep["status"] == "resumed"

        for _ in range(40):
            await asyncio.sleep(0.05)
            st_data = json.loads(await mcp_server.execute_tool("get_pipeline_status", {"job_id": job_id}))
            if st_data["status"] == "approved":
                break
        assert st_data["status"] == "approved"
        assert (tmp_path / "widget.py").is_file()
    finally:
        mcp_server._orchestrator = orig_orch


@pytest.mark.asyncio
async def test_hardware_advisor_and_ui_api_error_handling(monkeypatch):
    from types import SimpleNamespace
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from core import ui_api
    from core.hardware_advisor import get_hardware_advice

    assert hasattr(ui_api, "uuid")

    fake_prof = SimpleNamespace(
        gpu_name="NVIDIA GeForce RTX 4070",
        gpu_vendor="nvidia",
        vram_gb=12.0,
        total_ram_gb=32.0,
        cpu_name="Ryzen 7",
        cpu_cores=16,
        ollama_online=True,
        ollama_models=["qwen2.5-coder:14b"],
    )
    monkeypatch.setattr("core.hardware_advisor.get_hardware_profile", lambda force_refresh=False: fake_prof)

    adv = get_hardware_advice(ollama_online=True, installed_models=["qwen2.5-coder:14b"])
    assert adv["gpu_name"] == "NVIDIA GeForce RTX 4070"
    assert adv["recommended"]["coder"] == "qwen2.5-coder:14b"
    assert adv["coder_installed"] is True
    assert adv["analyst_installed"] is False

    app = FastAPI()
    app.include_router(ui_api.ui_router)
    client = TestClient(app)

    # Error in get_hardware_advice must return clean JSON error instead of 500
    def _boom(*args, **kwargs):
        raise RuntimeError("hw probe crash")

    monkeypatch.setattr("core.hardware_advisor.get_hardware_advice", _boom)
    r_get = client.get("/v1/ui/hardware-advisor")
    assert r_get.status_code == 200
    assert r_get.json()["ok"] is False
    assert r_get.json()["status"] == "error"
    assert "hw probe crash" in r_get.json()["error"]

    monkeypatch.setattr("core.ollama_launcher.ollama_launcher.ensure_running", lambda **kw: _async_val(True))
    r_post = client.post("/v1/ui/hardware-advisor/pull")
    assert r_post.status_code == 200
    assert r_post.json()["ok"] is False
    assert r_post.json()["status"] == "error"


def test_mcp_manifest_prioritizes_autonomous_pipeline():
    assert mcp_server.TOOLS_MANIFEST[0]["name"] == "start_autonomous_pipeline"
    cascade_tool = next(t for t in mcp_server.TOOLS_MANIFEST if t["name"] == "cascade_architect")
    assert "LEGACY" in cascade_tool["description"]
    assert "start_autonomous_pipeline" in cascade_tool["description"]


@pytest.mark.asyncio
async def test_gemini_decision_custom_provider_key_warning_and_multimodal_fallback(monkeypatch, caplog):
    from types import SimpleNamespace
    from core.drivers.gemini_decision import GeminiDecisionClient, _resolve_google_api_key

    fake_cfg = SimpleNamespace(
        accounts=[
            SimpleNamespace(
                id="zca6-acc",
                provider="zca6",
                auth_type="api_key",
                api_key="AIzaCustomZca6Key",
                base_url="https://generativelanguage.googleapis.com/v1beta",
                protocol="gemini",
                status="active",
            )
        ]
    )
    monkeypatch.setattr("core.healer.config_healer.load_or_create", lambda: (fake_cfg, None))
    assert _resolve_google_api_key() == "AIzaCustomZca6Key"

    class _ErrClient:
        def __init__(self, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None, headers=None):
            raise RuntimeError("404 decisions not enabled")

    monkeypatch.setattr("core.drivers.gemini_decision.httpx.AsyncClient", _ErrClient)

    class _FakeMMOrch:
        async def get_available_models(self):
            return {"gemini-3.8-flash", "gemini-advanced"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            return '{"verdict": "REJECT", "reasons": ["black screen detected"]}'

    caplog.set_level("WARNING")
    client = GeminiDecisionClient(api_key="AIzaCustomZca6Key")
    qc = await client.inspect_screenshot(b"\x89PNG\r\n\x1a\nimg", task_summary="3d tank", orchestrator=_FakeMMOrch())
    assert qc["verdict"] == "REJECT"
    assert qc["source"].startswith("multimodal_fallback:")
    assert any("API call failed" in rec.message for rec in caplog.records)


@pytest.mark.asyncio
async def test_pipeline_passes_existing_module_context_and_skips_zero_quota(tmp_path: Path, monkeypatch):
    from core.pipeline import resolve_tier_model

    # 1. Existing files summary passed into _run_module_file
    (tmp_path / "textures.js").write_text("export function createSandTexture() {}\nwindow.AppTextures = {};\n", encoding="utf-8")
    captured_prompts = []

    class _FakeOrch:
        async def get_available_models(self):
            return {"gemini-3.8-flash", "gemini-advanced"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            captured_prompts.append(prompt)
            return "```javascript:app.js\nfunction initApp() { return true; }\n```"

    pipe = AutonomousPipeline(_FakeOrch())
    await pipe._refresh_available_models()
    _, written, errs = await pipe._run_module_file(
        role="app",
        target_file="app.js",
        instructions="wire app",
        compressed_spec="3d app",
        workspace=tmp_path,
        req_id="ctx",
        start_tier=1,
    )
    assert written == ["app.js"]
    assert errs == []
    assert any("textures.js" in p and "createSandTexture" in p for p in captured_prompts)

    # 2. resolve_tier_model skips zero_quota models and never selects dead gemini-advanced on tier_2
    monkeypatch.setattr(
        "core.mesh.mesh.is_model_zero_quota_everywhere",
        lambda m: m in ("gemini-4-neon", "gemini-4-hydrogen"),
    )
    chosen_t2 = resolve_tier_model(
        2,
        available_models={"gemini-4-neon", "gemini-4-hydrogen", "gemini-3-flash-preview", "gemini-advanced"},
    )
    assert chosen_t2 == "gemini-3-flash-preview"


async def _async_val(v):
    return v
