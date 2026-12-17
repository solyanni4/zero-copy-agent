"""Regression tests for 5 bugs uncovered on v14_stand live run."""
from __future__ import annotations

import logging
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from core.audit import (
    compact_prompt_preserving_file_graph,
    extract_file_graph_block,
    sanitize_extracted_project_files,
)
from core.config import ExecutionPolicyConfig, ExecutionProfile
from core.drivers.ollama import OllamaDriver, is_embedding_model
from core.mesh import QuotaMesh
from core.orchestrator import HybridOrchestrator
from core.pipeline import (
    AutonomousPipeline,
    _extract_json_dict,
    _infer_fallback_modules_from_task,
    _should_trigger_web_search,
    resolve_tier_model,
)
from core.tier_policy import TierPolicyManager


# ---------------------------------------------------------------------------
# 1. Exclude embedding models from all chat/code/fixer/architect pools
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_embedding_models_excluded_from_ollama_chat_tier_policy_mesh_and_cascade(tmp_path: Path):
    for m in (
        "nomic-embed-text:latest",
        "ollama/nomic-embed-text",
        "bge-m3:latest",
        "mxbai-embed-large",
        "snowflake-arctic-embed:latest",
    ):
        assert is_embedding_model(m) is True
    assert is_embedding_model("qwen2.5-coder:14b") is False

    drv = OllamaDriver()
    # Guard must fire BEFORE any HTTP client call
    with patch("core.drivers.ollama.httpx.AsyncClient", side_effect=AssertionError("Must not call HTTP /api/chat for embedding model")):
        with pytest.raises(ValueError, match="не поддерживает /api/chat"):
            await drv.send_prompt("hello", model="nomic-embed-text:latest")
        with pytest.raises(ValueError, match="не поддерживает /api/chat"):
            await drv.send_chat([{"role": "user", "content": "hi"}], model="mxbai-embed-large")
        with pytest.raises(ValueError, match="не поддерживает /api/chat"):
            async for _ in drv.send_chat_stream([{"role": "user", "content": "hi"}], model="bge-m3"):
                pass
        with pytest.raises(ValueError, match="не поддерживает /api/chat"):
            async for _ in drv.send_prompt_stream("hi", model="snowflake-arctic-embed"):
                pass

    # TierPolicyManager, QuotaMesh, and resolve_tier_model also forbid embedding models
    pm = TierPolicyManager()
    assert pm._is_model_permitted("nomic-embed-text:latest", execution_profile="hybrid") is False

    qm = QuotaMesh(state_path=tmp_path / "quota_state.json")
    assert qm.is_model_available("nomic-embed-text:latest") is False
    ranked = qm.rank_candidates_by_health(["nomic-embed-text:latest", "qwen2.5-coder:14b"])
    assert ranked == ["qwen2.5-coder:14b"]

    picked_t0 = resolve_tier_model(0, available_models={"ollama/nomic-embed-text:latest", "ollama/qwen2.5-coder:14b"})
    assert picked_t0 == "ollama/qwen2.5-coder:14b"

    # 3TierCascade must filter nomic-embed-text out of installed Ollama models
    called_ol_models = []
    mock_ol = MagicMock()
    mock_ol.list_models = AsyncMock(return_value=["nomic-embed-text:latest", "qwen2.5-coder:14b"])

    async def _fake_send_prompt(prompt, model="", **kwargs):
        called_ol_models.append(model)
        assert not is_embedding_model(model)
        return "export const OK = true;"

    mock_ol.send_prompt = AsyncMock(side_effect=_fake_send_prompt)
    engine = MagicMock()
    engine.is_ready = False
    orch = HybridOrchestrator(engine)
    orch.ollama = mock_ol
    orch.dlp_enabled = False
    orch.compression_enabled = False
    orch.execution_policy = ExecutionPolicyConfig(profile=ExecutionProfile.HYBRID, cross_provider_fallback=False)

    with patch("core.mesh.mesh.get_active_web_account", return_value=(None, "cooldown")), \
         patch("core.mesh.mesh.get_active_key", return_value=None):
        res, used = await orch.query_three_tier_cascade("Напиши dto", req_id="emb-filter")
        assert used == "ollama/qwen2.5-coder:14b"
        assert called_ol_models == ["qwen2.5-coder:14b"]


# ---------------------------------------------------------------------------
# 2. Decompose JSON unescaped-quote repair & false library/root-duplicate filter
# ---------------------------------------------------------------------------


def test_decompose_repairs_unescaped_quotes_and_filters_library_and_duplicate_root_files():
    broken_json = (
        '```json\n'
        '{\n'
        '  "compressed_spec": "Создай 3D "Аквариум" на базе "Three.js" с эффектом "God Rays" и слоем src/controls.js",\n'
        '  "project_contract": "index.html -> src/main.js -> src/controls.js",\n'
        '  "quality_rubric": ["Без заглушек", "Чёткие тени"],\n'
        '  "modules": [\n'
        '    {"role": "controls", "files": ["Three.js", "src/controls.js", "controls.js", "interaction.js", "src/interaction.js"], "instructions": "UI & Orbit"},\n'
        '    {"role": "shell", "files": ["index.html", "style.css"], "instructions": "HTML"}\n'
        '  ]\n'
        '}\n'
        '```'
    )
    parsed = _extract_json_dict(broken_json)
    assert isinstance(parsed, dict)
    assert "Аквариум" in parsed["compressed_spec"]
    assert len(parsed["modules"]) == 2

    sanitized = sanitize_extracted_project_files(
        ["Three.js", "Babylon.js", "React.js", "Node.js", "src/interaction.js", "interaction.js", "src/controls.js", "controls.js", "index.html"]
    )
    assert "Three.js" not in sanitized
    assert "Babylon.js" not in sanitized
    assert "React.js" not in sanitized
    assert "Node.js" not in sanitized
    assert "interaction.js" not in sanitized
    assert "controls.js" not in sanitized
    assert "src/interaction.js" in sanitized
    assert "src/controls.js" in sanitized
    assert "index.html" in sanitized

    fb_contract, fb_mods = _infer_fallback_modules_from_task(
        "Сделай сцену на Three.js и Node.js в index.html, src/main.js, src/interaction.js (без дубля interaction.js)."
    )
    all_fb_files = [f for m in fb_mods for f in m["files"]]
    assert "Three.js" not in all_fb_files
    assert "Node.js" not in all_fb_files
    assert "interaction.js" not in all_fb_files
    assert "src/interaction.js" in all_fb_files
    assert "index.html" in all_fb_files


# ---------------------------------------------------------------------------
# 3. Suppress web_search on local workspace imports, local 404, and SyntaxError
# ---------------------------------------------------------------------------


def test_web_search_suppressed_for_local_imports_local_404_and_syntax_errors():
    assert _should_trigger_web_search("Локальный импорт './controls.js' не найден в workspace") is False
    assert _should_trigger_web_search("Cannot find module './interaction.js'") is False
    assert _should_trigger_web_search("ERR_MODULE_NOT_FOUND: Cannot find module './src/controls.js'") is False
    assert _should_trigger_web_search("ERR_MODULE_NOT_FOUND: file:///C:/ws/src/main.js") is False
    assert _should_trigger_web_search("Failed to load resource: the server responded with a status of 404 (http://127.0.0.1:51234/src/controls.js)") is False
    assert _should_trigger_web_search("http://localhost:8000/style.css responded with a status of 404") is False
    assert _should_trigger_web_search("SyntaxError: Unexpected token '}'") is False

    # External package/library error still triggers WebSearch
    assert _should_trigger_web_search("ModuleNotFoundError: No module named 'three'") is True


# ---------------------------------------------------------------------------
# 4. Long prompt compression keeps full file list, entrypoints, and import edges
# ---------------------------------------------------------------------------


def test_long_prompt_compression_preserves_file_graph_and_imports():
    middle_spec = (
        "Подробное описание визуальной сцены:\n"
        "Точка входа: index.html подключает style.css и <script type=\"module\" src=\"./src/main.js\"></script>.\n"
        "import { setupControls } from './controls.js';\n"
        "import { createFishSchool } from './boids.js';\n"
        "export function setupControls(camera, renderer) {}\n"
        + ("Длинное описание освещения, песка, кораллов, каустики, пузырьков воздуха и кастомных шейдеров Three.js. " * 180)
    )
    assert len(middle_spec) > 13400
    compacted = compact_prompt_preserving_file_graph(middle_spec, max_chars=7400)
    assert len(compacted) <= 7400
    assert "ОБЯЗАТЕЛЬНЫЙ ГРАФ ФАЙЛОВ И ИМПОРТОВ" in compacted
    assert "index.html" in compacted
    assert "style.css" in compacted
    assert "src/main.js" in compacted or "main.js" in compacted
    assert "controls.js" in compacted
    assert "boids.js" in compacted
    assert "Three.js" not in extract_file_graph_block(middle_spec)


# ---------------------------------------------------------------------------
# 5. Primary per-file split uses [coder] role, retry uses [fixer]
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_primary_per_file_split_uses_coder_role_and_retry_uses_fixer_role(tmp_path: Path, caplog):
    local_mesh = QuotaMesh(state_path=tmp_path / "quota_state.json")
    local_mesh.record_channel_call(
        "google:gemini-web", model="gemini-4-hydrogen", success=False, trip_immediately=True, base_cooldown_sec=300.0
    )
    local_mesh.record_channel_call(
        "google:aistudio", model="gemini-4-neon", success=False, trip_immediately=True, base_cooldown_sec=300.0
    )

    recorded_roles = []

    class _RoleTraceOrch:
        execution_policy = SimpleNamespace(profile="hybrid", cross_provider_fallback=False)
        ollama = MagicMock()

        async def get_available_models(self):
            return {"gemini-4-hydrogen", "ollama/qwen2.5-coder:14b"}

        async def query(self, prompt, model_id, req_id="", role_tag=None, **kwargs):
            recorded_roles.append((req_id, role_tag))
            if len(recorded_roles) == 1:
                # 1st attempt intentionally fails Hard Gate -> 2nd attempt must escalate to fixer
                return "export function broken( { return 1; }\n"
            return "export function ok() { return 1; }\n"

    with patch("core.mesh.mesh", local_mesh), caplog.at_level(logging.INFO):
        pipe = AutonomousPipeline(_RoleTraceOrch())
        pipe._available_models = {"gemini-4-hydrogen", "ollama/qwen2.5-coder:14b"}
        pipe._task_class = "routine"
        _, written, errs = await pipe._run_module_batch(
            batch_modules=[{"role": "core", "files": ["src/main.js"], "instructions": "Init app"}],
            compressed_spec="Spec " * 2000,
            workspace=tmp_path,
            req_id="pipe-role",
        )

    assert errs == {}
    assert written == ["src/main.js"]
    assert recorded_roles[0][1] == "coder"
    assert recorded_roles[1][1] == "fixer"
