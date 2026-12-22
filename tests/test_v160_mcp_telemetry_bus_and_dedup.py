"""Unit tests for zero-copy-agent v1.6.0: MCP telemetry/tools/resources, mesh dedup, local->web->ide fallback, Agent Bus & diff."""
from __future__ import annotations

import asyncio
import json
import subprocess
from pathlib import Path

import pytest

from core.agent_bus import (
    AgentTaskEnvelope,
    build_compact_workspace_diff,
    build_ide_handoff_payload,
    cleanup_isolated_workspace,
    prepare_isolated_workspace,
)
from core.mcp_server import (
    active_sessions,
    build_zca_status_summary,
    handle_jsonrpc,
    send_mcp_notification,
)
from core.mesh import QuotaMesh
from core.version import __version__


def test_version_is_1_6_0():
    assert __version__ == "1.6.1"


def test_mesh_deduplicates_local_ollama_prefix_and_legacy_state(tmp_path: Path):
    state_file = tmp_path / "quota_state.json"
    state_file.write_text(
        json.dumps(
            {
                "channel_health": {
                    "local:ollama:ollama/qwen2.5-coder:14b": {
                        "key": "local:ollama:ollama/qwen2.5-coder:14b",
                        "channel": "local:ollama",
                        "model": "ollama/qwen2.5-coder:14b",
                        "outcomes": [False],
                        "latencies_ms": [5000.0],
                        "cb_state": "CLOSED",
                        "consecutive_failures": 1,
                        "updated_at": 100.0,
                    },
                    "local:ollama:qwen2.5-coder:14b": {
                        "key": "local:ollama:qwen2.5-coder:14b",
                        "channel": "local:ollama",
                        "model": "qwen2.5-coder:14b",
                        "outcomes": [True],
                        "latencies_ms": [1200.0],
                        "cb_state": "CLOSED",
                        "consecutive_failures": 0,
                        "updated_at": 200.0,
                    },
                }
            }
        ),
        encoding="utf-8",
    )

    m = QuotaMesh(state_path=state_file)
    assert QuotaMesh._health_key("local:ollama", "ollama/qwen2.5-coder:14b") == "local:ollama:qwen2.5-coder:14b"
    assert list(m._channel_health.keys()) == ["local:ollama:qwen2.5-coder:14b"]

    m.record_channel_call("local:ollama", model="ollama/qwen2.5-coder:14b", success=True, latency_ms=900.0)
    assert list(m._channel_health.keys()) == ["local:ollama:qwen2.5-coder:14b"]
    ok, st = m.evaluate_circuit_breaker("local:ollama:ollama/qwen2.5-coder:14b")
    assert ok is True
    assert st == "CLOSED"


def test_agent_bus_envelope_compact_diff_and_worktree_isolation(tmp_path: Path):
    env = AgentTaskEnvelope(
        sender="antigravity",
        target_files=["src\\app.js"],
        intent="fix",
        context_summary="Fix syntax error",
        diff="- old\n+ new",
    )
    roundtrip = AgentTaskEnvelope.from_dict(json.loads(env.to_json()))
    assert roundtrip.sender == "antigravity"
    assert roundtrip.target_files == ["src/app.js"]
    assert roundtrip.intent == "fix"

    # Build a small temp git repository to verify unified diff & git worktree isolation
    repo = tmp_path / "repo"
    repo.mkdir()
    subprocess.run(["git", "init"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "bench@local"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Bench"], cwd=repo, check=True, capture_output=True)
    f = repo / "app.js"
    f.write_text("export const a = 1;\n", encoding="utf-8")
    subprocess.run(["git", "add", "app.js"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=repo, check=True, capture_output=True)

    f.write_text("export const a = 2;\n", encoding="utf-8")
    diff_res = build_compact_workspace_diff(str(repo), max_chars=2000)
    assert diff_res["ok"] is True
    assert diff_res["is_git"] is True
    assert "app.js" in diff_res["changed_files"]
    assert "-export const a = 1;" in diff_res["diff"]
    assert "+export const a = 2;" in diff_res["diff"]

    handoff = build_ide_handoff_payload(
        workspace_dir=str(repo),
        target_files=["app.js"],
        reason="all web channels in cooldown",
        last_error="Watchdog 75s",
        task_id="pipe-test-1",
    )
    assert handoff["envelope"]["intent"] == "fix"
    assert handoff["sampling_request"]["method"] == "sampling/createMessage"

    iso = prepare_isolated_workspace(str(repo), "task-wt-1", use_worktree=True)
    assert iso["isolated"] is True
    assert iso["mode"] == "git_worktree"
    assert Path(iso["path"]).is_dir()
    cleanup_isolated_workspace(iso)
    assert not Path(iso["path"]).exists()

    # Non-git fallback creates .zca_staging/<task_id>
    plain = tmp_path / "plain"
    plain.mkdir()
    iso_plain = prepare_isolated_workspace(str(plain), "task-st-1", use_worktree=True)
    assert iso_plain["isolated"] is True
    assert iso_plain["mode"] == "staging"
    assert Path(iso_plain["path"]).is_dir()


@pytest.mark.asyncio
async def test_mcp_capabilities_resources_tools_and_progress_notifications(tmp_path: Path):
    import core.mcp_server as mcp_mod

    mcp_mod._orchestrator = object()
    q: asyncio.Queue = asyncio.Queue()
    sid = "sess-v160-test"
    active_sessions[sid] = q
    try:
        r_init = await handle_jsonrpc({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, session_id=sid)
        caps = r_init["result"]["capabilities"]
        assert "tools" in caps and "logging" in caps and "resources" in caps

        r_res_list = await handle_jsonrpc({"jsonrpc": "2.0", "id": 2, "method": "resources/list", "params": {}})
        uris = {r["uri"] for r in r_res_list["result"]["resources"]}
        assert {"zca://pipeline/current", "zca://quota/savings"}.issubset(uris)

        r_pipe = await handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 3, "method": "resources/read", "params": {"uri": "zca://pipeline/current"}}
        )
        pipe_json = json.loads(r_pipe["result"]["contents"][0]["text"])
        assert pipe_json["version"] == "1.6.1"

        r_sav = await handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 4, "method": "resources/read", "params": {"uri": "zca://quota/savings"}}
        )
        sav_json = json.loads(r_sav["result"]["contents"][0]["text"])
        assert "tokens_saved" in sav_json

        r_st = await handle_jsonrpc(
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "zca_status", "arguments": {}}}
        )
        st_json = json.loads(r_st["result"]["content"][0]["text"])
        assert st_json["version"] == "1.6.1"
        assert "channel_health" in st_json and "local_vram" in st_json

        (tmp_path / "demo.js").write_text("export const x = 1;\n", encoding="utf-8")
        r_diff = await handle_jsonrpc(
            {
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {"name": "zca_get_diff", "arguments": {"workspace_dir": str(tmp_path)}},
            }
        )
        diff_json = json.loads(r_diff["result"]["content"][0]["text"])
        assert diff_json["ok"] is True
        assert "demo.js" in diff_json["changed_files"]

        sent = await send_mcp_notification(
            "notifications/progress",
            {"progressToken": "tok-1", "progress": 50, "total": 100, "message": "hard_gate"},
            session_id=sid,
        )
        assert sent == 1
        evt = q.get_nowait()
        assert evt["method"] == "notifications/progress"
        assert evt["params"]["progress"] == 50

        summary = build_zca_status_summary()
        assert "status" in summary
    finally:
        active_sessions.pop(sid, None)
        mcp_mod._orchestrator = None


@pytest.mark.asyncio
async def test_pipeline_hybrid_fallback_local_tier0_escalates_to_web_tier1(tmp_path: Path, monkeypatch):
    from core.pipeline import AutonomousPipeline

    calls = []

    class _FakeOrch:
        async def get_available_models(self):
            return {"ollama/qwen2.5-coder:14b", "gemini-4-neon", "gemini-4-hydrogen"}

    pipe = AutonomousPipeline(_FakeOrch())
    pipe._available_models = {"ollama/qwen2.5-coder:14b", "gemini-4-neon", "gemini-4-hydrogen"}
    pipe._are_cloud_contours_unavailable = lambda: False

    async def _fake_call(prompt, model_id, **kw):
        calls.append(model_id)
        if str(model_id).startswith("ollama/"):
            raise TimeoutError("ollama timeout")
        return "=== FILE: app.js ===\nexport const ok = true;\n"

    monkeypatch.setattr(pipe, "_call_model", _fake_call)
    used_tier, written, errs = await pipe._run_module_file(
        role="core",
        target_file="app.js",
        instructions="create app.js",
        compressed_spec="simple module",
        workspace=tmp_path,
        req_id="pipe-fb-1",
        start_tier=0,
    )
    assert errs == []
    assert written == ["app.js"]
    assert used_tier >= 1
    assert any(str(m).startswith("ollama/") for m in calls)
    assert any(not str(m).startswith("ollama/") for m in calls)
