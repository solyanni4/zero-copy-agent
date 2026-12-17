"""Regression tests for 4 v14_stand Round-2 edge-case fixes in zero-copy-agent v1.4.0."""
from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from core.audit import (
    compact_prompt_preserving_file_graph,
    deterministic_pre_fix,
    extract_file_graph_block,
    extract_project_files_from_spec,
)
from core.mesh import QuotaMesh, mesh as global_mesh
from core.pipeline import (
    AutonomousPipeline,
    _format_file_for_review,
    _parse_batch_markers,
    _parse_generated_files,
    _reconcile_decomposed_modules_with_spec,
)
from main import app


# ---------------------------------------------------------------------------
# 1. Fix false architect_review rejection caused by ~2500-char snippet truncation
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_architect_review_passes_full_medium_files_and_marks_oversized_head_tail(tmp_path: Path):
    ws = tmp_path / "ws_review"
    (ws / "src").mkdir(parents=True)

    # 4500-char file (used to be silently cut at 2500 chars around `const lerpFactor`)
    tail_marker = "const lerpFactor = 0.08;\nexport function animate() { return lerpFactor; }\n"
    medium_js = "// header\n" + ("const x = 1;\n" * 340) + tail_marker
    assert 3000 < len(medium_js) < 6000
    (ws / "src" / "main.js").write_text(medium_js, encoding="utf-8")

    # 18000-char file exceeding per-file cap -> must show explicit head+tail + disk-completeness note
    oversized_js = "// OVERSIZED_HEAD\n" + ("function step() { return 1; }\n" * 620) + "// OVERSIZED_EOF_MARKER\n"
    assert len(oversized_js) > 15000
    (ws / "src" / "big.js").write_text(oversized_js, encoding="utf-8")

    captured_prompts = []

    class DummyOrch:
        active_model = "gemini-4-neon"
        ollama = None

        async def get_available_models(self):
            return ["gemini-4-neon"]

        async def query(self, prompt, model_id, **kwargs):
            captured_prompts.append(prompt)
            return json.dumps({"verdict": "APPROVE", "summary": "OK", "module_feedback": {}})

    pipe = AutonomousPipeline(DummyOrch())
    ok, _, _ = await pipe._review(
        compressed_spec="WebGL scene spec",
        workspace=ws,
        all_files=["src/main.js", "src/big.js"],
        local_report=[],
        req_id="pipe-rev",
    )
    assert ok is True
    assert captured_prompts
    rev_prompt = captured_prompts[0]
    assert "const lerpFactor = 0.08;" in rev_prompt
    assert "export function animate()" in rev_prompt
    assert "ПОЛНЫЙ ФАЙЛ" in rev_prompt
    assert "ПРЕВЬЮ ПО ЛИМИТУ ПРОМПТА" in rev_prompt
    assert "файл на диске ПОЛНЫЙ и НЕ обрезан" in rev_prompt
    assert "// OVERSIZED_HEAD" in rev_prompt
    assert "// OVERSIZED_EOF_MARKER" in rev_prompt

    # Compact Ollama review prompt must also use explicit head+tail rather than silent cut-off
    compact_prompt = pipe._build_compact_review_prompt(
        compressed_spec="WebGL scene",
        workspace=ws,
        all_files=["src/main.js"],
        local_report=[],
    )
    assert len(compact_prompt) <= 7500
    assert "const lerpFactor = 0.08;" in compact_prompt or "ПОЛНЫЙ ФАЙЛ" in compact_prompt or "ПРЕВЬЮ ПО ЛИМИТУ ПРОМПТА" in compact_prompt


# ---------------------------------------------------------------------------
# 2. Harden index.html parsing in model_batch
# ---------------------------------------------------------------------------


def test_model_batch_parses_wrapped_inline_and_fenced_index_html():
    expected = ["style.css", "src/interaction.js", "src/main.js", "index.html"]

    # Case A: Markdown-decorated delimiter + inline fence + normalized path ./index.html
    batch_a = (
        "=== FILE: style.css ===\n"
        "body { margin: 0; overflow: hidden; }\n"
        "=== FILE: src/interaction.js ===\n"
        "export function setupControls() { return true; }\n"
        "=== FILE: src/main.js ===\n"
        "import { setupControls } from './interaction.js'; setupControls();\n"
        "**=== FILE: ./index.html ===** ```html\n"
        "<!DOCTYPE html>\n<html lang=\"ru\">\n<head><link rel=\"stylesheet\" href=\"./style.css\"></head>\n"
        "<body><script type=\"module\" src=\"./src/main.js\"></script></body>\n</html>\n```\n"
    )
    parsed_a = _parse_generated_files(batch_a, expected)
    assert set(expected).issubset(parsed_a.keys())
    assert parsed_a["index.html"].lstrip().lower().startswith("<!doctype html>")
    assert "```" not in parsed_a["index.html"]

    # Case B: Model emitted 3 === FILE: ... === sections and wrote index.html as a standalone fenced html block
    batch_b = (
        "=== FILE: style.css ===\n"
        "html, body { height: 100%; }\n"
        "=== FILE: src/interaction.js ===\n"
        "export const ok = 1;\n"
        "=== FILE: src/main.js ===\n"
        "import { ok } from './interaction.js'; console.log(ok);\n\n"
        "Ниже точка входа:\n"
        "```html\n"
        "<!DOCTYPE html>\n<html><head><link rel=\"stylesheet\" href=\"./style.css\"></head>"
        "<body><canvas id=\"c\"></canvas><script type=\"module\" src=\"./src/main.js\"></script></body></html>```\n"
    )
    parsed_b = _parse_generated_files(batch_b, expected)
    assert set(expected).issubset(parsed_b.keys())
    assert parsed_b["index.html"].strip().lower().endswith("</html>")

    # Case C: Standalone <!DOCTYPE html>...</html> without fenced block after === FILE: markers
    batch_c = (
        "=== FILE: style.css ===\n"
        "body { background: #000; }\n"
        "=== FILE: src/interaction.js ===\n"
        "export const zoom = 1;\n"
        "=== FILE: src/main.js ===\n"
        "console.log('run');\n"
        "=== END OF FILES ===\n"
        "<!DOCTYPE html><html lang=\"en\"><body><script type=\"module\" src=\"./src/main.js\"></script></body></html>\n"
    )
    parsed_c = _parse_generated_files(batch_c, expected)
    assert set(expected).issubset(parsed_c.keys())
    assert "<script type=\"module\" src=\"./src/main.js\"></script>" in parsed_c["index.html"]
    assert "deterministic_pre_fix" not in parsed_c["index.html"]
    assert deterministic_pre_fix("Intro text\n<!DOCTYPE html><html><body>OK</body></html>\nAfter", "index.html").strip().endswith("</html>")


# ---------------------------------------------------------------------------
# 3. Preserve index.html, src/main.js, src/renderer.js, style.css in compaction & decompose
# ---------------------------------------------------------------------------


def test_long_spec_compaction_and_decompose_reconcile_preserve_web_entry_files():
    tree_spec = (
        "Создай 3D веб-приложение на Three.js со структурой:\n"
        "project/\n"
        "  ├── index.html\n"
        "  ├── style.css\n"
        "  └── src/\n"
        "      ├── main.js\n"
        "      ├── renderer.js\n"
        "      ├── boids.js\n"
        "      └── decor.js\n\n"
        + ("Подробное описание шейдеров, волн, каустики и поведения рыб Three.js. " * 190)
    )
    assert len(tree_spec) > 11800
    extracted = extract_project_files_from_spec(tree_spec)
    for req_file in ("index.html", "style.css", "src/main.js", "src/renderer.js", "src/boids.js", "src/decor.js"):
        assert req_file in extracted

    graph = extract_file_graph_block(tree_spec, max_block_chars=1800)
    for req_file in ("index.html", "style.css", "src/main.js", "src/renderer.js"):
        assert req_file in graph

    compacted = compact_prompt_preserving_file_graph(tree_spec, max_chars=7400)
    assert len(compacted) <= 7400
    for req_file in ("index.html", "style.css", "src/main.js", "src/renderer.js"):
        assert req_file in compacted

    # Simulate local:ollama decompose omitting index.html, style.css, src/renderer.js
    partial_modules = [
        {"role": "boids", "files": ["src/boids.js"], "instructions": "Рыбы"},
        {"role": "decor", "files": ["src/decor.js"], "instructions": "Декор"},
        {"role": "app", "files": ["src/main.js"], "instructions": "Точка входа"},
    ]
    reconciled = _reconcile_decomposed_modules_with_spec(tree_spec, partial_modules, is_web_task=True)
    reconciled_files = {f for m in reconciled for f in (m.get("files") or [])}
    assert {"index.html", "style.css", "src/main.js", "src/renderer.js", "src/boids.js", "src/decor.js"}.issubset(reconciled_files)


# ---------------------------------------------------------------------------
# 4. Eliminate phantom channel_health keys & synchronize /api/health CB state
# ---------------------------------------------------------------------------


def test_mesh_rejects_phantom_channel_model_pairs_and_syncs_health_cb_with_cooldowns(tmp_path: Path):
    state_file = tmp_path / "quota_state.json"
    # Pre-seed legacy phantom key in quota_state.json
    state_file.write_text(
        json.dumps(
            {
                "channel_health": {
                    "local:ollama:gemini-3.8-flash": {
                        "key": "local:ollama:gemini-3.8-flash",
                        "channel": "local:ollama",
                        "model": "gemini-3.8-flash",
                        "cb_state": "CLOSED",
                        "outcomes": [True],
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    m = QuotaMesh(state_path=state_file)
    # Legacy phantom key must be pruned on startup
    assert "local:ollama:gemini-3.8-flash" not in m.get_channel_health_snapshot()

    # Subsequent calls with mismatched channel/model pairs must be ignored
    m.record_parse_outcome("local:ollama", "gemini-3.8-flash", clean_parse=True)
    res_bad = m.record_channel_call("local:ollama", model="gemini-3.8-flash", success=True)
    assert res_bad == {}
    assert "local:ollama:gemini-3.8-flash" not in m.get_channel_health_snapshot()

    # Valid local:ollama pair is accepted cleanly under canonical key
    m.record_channel_call("local:ollama", model="ollama/qwen2.5-coder:14b", success=True, latency_ms=1100.0)
    snap_ok = m.get_channel_health_snapshot()
    assert "local:ollama:ollama/qwen2.5-coder:14b" in snap_ok
    assert snap_ok["local:ollama:ollama/qwen2.5-coder:14b"]["cb_state"] == "CLOSED"

    # Active cooldown must sync cb_state -> OPEN both on existing entries and new contours
    m.record_channel_call("google:gemini-web", model="gemini-4-neon", success=True, latency_ms=2500.0)
    m.mark_contour_cooldown("google:gemini-web", cooldown_seconds=300.0, reason="CDP timeout")
    m.mark_channel_cooldown("aistudio-web", cooldown_seconds=600.0, reason="Permission denied")

    snap_cd = m.get_channel_health_snapshot()
    assert snap_cd["google:gemini-web:gemini-4-neon"]["cb_state"] == "OPEN"
    assert snap_cd["google:gemini-web:gemini-4-neon"]["cooldown_active"] is True
    assert snap_cd["google:gemini-web:gemini-4-neon"]["open_remaining_s"] > 0
    assert snap_cd["google:aistudio"]["cb_state"] == "OPEN"
    assert snap_cd["google:aistudio"]["cooldown_active"] is True

    # Manual reset clears both CB and synced cooldowns back to CLOSED
    reset_cnt = m.reset_circuit_breaker()
    assert reset_cnt >= 2
    snap_reset = m.get_channel_health_snapshot()
    assert snap_reset["google:gemini-web:gemini-4-neon"]["cb_state"] == "CLOSED"
    assert snap_reset["google:gemini-web:gemini-4-neon"]["cooldown_active"] is False
    assert m.get_channel_cooldowns() == {}


@pytest.mark.asyncio
async def test_pipeline_records_parse_outcome_against_actual_fallback_model(tmp_path: Path):
    m = QuotaMesh(state_path=tmp_path / "quota_pipe.json")

    class FallbackOrch:
        active_model = "gemini-3.8-flash"
        ollama = None
        _last_route_meta = {
            "requested_model": "gemini-3.8-flash",
            "actual_model": "ollama/qwen2.5-coder:14b",
            "contour": "local:ollama",
        }

        async def get_available_models(self):
            return ["gemini-3.8-flash", "ollama/qwen2.5-coder:14b"]

        async def query(self, prompt, model_id, **kwargs):
            return "```js\nexport const a = 1;\n```"

    ws = tmp_path / "ws_fallback"
    ws.mkdir()
    pipe = AutonomousPipeline(FallbackOrch())

    import core.mesh as mesh_mod
    saved_mesh = mesh_mod.mesh
    mesh_mod.mesh = m
    try:
        await pipe._run_module_file(
            role="coder",
            target_file="src/mod.js",
            instructions="Write mod.js",
            compressed_spec="JS app",
            workspace=ws,
            req_id="pipe-fb-1",
            start_tier=2,
        )
    finally:
        mesh_mod.mesh = saved_mesh

    snap = m.get_channel_health_snapshot()
    assert "local:ollama:gemini-3.8-flash" not in snap
    assert "local:ollama:ollama/qwen2.5-coder:14b" in snap


def test_api_health_exposes_synced_channel_health_and_cooldowns(tmp_path: Path):
    saved_health = dict(global_mesh._channel_health)
    saved_cds = dict(global_mesh._channel_cooldowns)
    try:
        global_mesh._channel_health.clear()
        global_mesh._channel_cooldowns.clear()
        global_mesh.mark_contour_cooldown("google:aistudio", cooldown_seconds=240.0, reason="quota exceeded")

        client = TestClient(app)
        resp = client.get("/api/health")
        assert resp.status_code == 200
        body = resp.json()
        assert "channel_health" in body
        assert "channel_cooldowns" in body
        assert "google:aistudio" in body["channel_health"]
        assert body["channel_health"]["google:aistudio"]["cb_state"] == "OPEN"
        assert "google:aistudio" in body["channel_cooldowns"]
    finally:
        global_mesh._channel_health = saved_health
        global_mesh._channel_cooldowns = saved_cds
