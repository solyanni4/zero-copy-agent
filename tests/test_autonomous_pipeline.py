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
    assert should_escalate_tier([["SyntaxError"], ["SyntaxError"]]) is True
    assert should_escalate_tier([["err1", "err2"], ["err1"]]) is False

    search_calls = []

    async def fake_search(q: str, max_results: int = 5) -> str:
        search_calls.append(q)
        return "WebSearch Tip: fix syntax in app_mod.py"

    monkeypatch.setattr("core.pipeline.search_solution", fake_search)
    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val([]))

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


async def _async_val(v):
    return v
