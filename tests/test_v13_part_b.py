"""Tests for Release v1.3 (Part B): Tier 5 AssetGenerator, Web Sessions telemetry/cooldown reset, Thinking DOM strip, smoke CLI & v1.3.0."""
from __future__ import annotations

import json
import logging
from pathlib import Path
from unittest.mock import AsyncMock

import pytest
from fastapi.testclient import TestClient

from core.asset_generator import AssetSpec, Tier5AssetGenerator, should_activate_tier5
from core.browser_session import WebSessionInspector, web_session_inspector
from core.drivers.aistudio import AIStudioWebDriver
from core.mesh import QuotaMesh
from core.pipeline import AutonomousPipeline
from core.tier_policy import TierPolicyManager
from core.version import __version__


@pytest.mark.asyncio
async def test_tier5_asset_generator_saves_assets_injects_contract_and_blocks_crud_icons(tmp_path: Path, monkeypatch):
    """Tier 5 activates strictly with needs_assets=True, saves to assets/, injects contract, and refuses UI icons/CRUD."""
    # Blocked when needs_assets is False or for ordinary CRUD / UI icons
    assert should_activate_tier5("3D game scene", needs_assets=False)[0] is False
    assert should_activate_tier5("Build CRUD admin table with small UI icons", needs_assets=True)[0] is False
    assert should_activate_tier5("3D aquarium scene with procedural sprites and audio", needs_assets=True)[0] is True

    gen = Tier5AssetGenerator()
    # Small UI icons / CRUD never call executor
    crud_calls = []

    async def _crud_exec(spec, model):
        crud_calls.append((spec.rel_path, model))
        return b"PNG"

    res_crud = await gen.generate_assets(
        tmp_path,
        [AssetSpec(name="edit_icon", kind="image", prompt="small ui icon", rel_path="assets/icon.png")],
        needs_assets=True,
        task="Simple CRUD user form with UI icon",
        executor=_crud_exec,
    )
    assert res_crud == []
    assert crud_calls == []

    # Pipeline integration for 3D scene with needs_assets=True saves assets/ before codegen & updates project_contract
    seen_prompts = []

    class _AssetPipeOrch:
        async def get_available_models(self):
            return {"gemini-4-neon", "gemini-4-hydrogen"}

        async def query(self, prompt: str, model_id: str, req_id: str = "") -> str:
            seen_prompts.append((req_id, prompt))
            if "-arch" in req_id:
                return json.dumps({
                    "compressed_spec": "3D aquarium game",
                    "project_contract": "MODULES: index.html, main.js",
                    "quality_rubric": ["Load assets/coral.png and assets/ambient.mp3"],
                    "modules": [{"role": "ui", "files": ["main.js"], "instructions": "Load scene assets"}],
                })
            if "-review" in req_id or "-final" in req_id:
                return json.dumps({"verdict": "APPROVE", "summary": "OK", "module_feedback": {}})
            assert "assets/coral.png" in prompt
            assert "assets/ambient.mp3" in prompt
            return "```js:main.js\nexport const ASSETS = ['assets/coral.png', 'assets/ambient.mp3'];\n```"

    monkeypatch.setattr("core.pipeline.verify_web_via_cdp", lambda ws: _async_val(([], None)))
    monkeypatch.setattr("core.drivers.gemini_decision.gemini_decision.route_task", lambda t: _async_val({
        "domain_type": "3d_graphics",
        "domain_invariants": ["Check texture paths"],
        "needs_clarification": False,
        "suggested_roles": ["ui"],
    }))

    async def _fake_exec(spec: AssetSpec, model: str):
        if spec.kind == "audio":
            assert model in ("lyria-3.5", "lyria-3-clip-preview")
            return b"ID3-MP3-DATA"
        assert model == "gemini-nano-banana-2.1"
        return b"\x89PNG\r\n\x1a\nFAKE"

    pipe = AutonomousPipeline(_AssetPipeOrch())
    res = await pipe.run(
        "Build 3D aquarium game with coral texture and underwater ambient audio",
        workspace_dir=str(tmp_path),
        needs_assets=True,
        asset_specs=[
            {"name": "coral", "kind": "image", "prompt": "coral texture", "rel_path": "../../assets/coral.png"},
            {"name": "ambient", "kind": "audio", "prompt": "underwater loop", "rel_path": "ambient.mp3"},
        ],
        asset_executor=_fake_exec,
    )
    assert res["status"] == "approved"
    assert (tmp_path / "assets" / "coral.png").is_file()
    assert (tmp_path / "assets" / "ambient.mp3").is_file()
    assert any(a["status"] == "generated" and a["rel_path"] == "assets/coral.png" for a in res["generated_assets"])


@pytest.mark.asyncio
async def test_tier5_asset_generator_graceful_placeholder_fallback_on_quota_error(tmp_path: Path, caplog):
    """Quota/access error on Tier 5 logs warning and emits placeholder_fallback without aborting build."""
    gen = Tier5AssetGenerator()
    qm = QuotaMesh(state_path=tmp_path / "quota_state.json")
    qm.mark_channel_cooldown("aistudio-web", cooldown_seconds=600.0, reason="Quota exceeded")

    async def _never_called(spec, model):
        raise AssertionError("Executor must not be called when channel is in cooldown")

    with caplog.at_level(logging.WARNING):
        out_cd = await gen.generate_assets(
            tmp_path,
            [AssetSpec(name="hero", kind="image", prompt="hero sprite", rel_path="assets/hero.png")],
            needs_assets=True,
            task="2D game showcase with hero sprite",
            executor=_never_called,
            mesh_obj=qm,
        )
    assert len(out_cd) == 1
    assert out_cd[0].status == "placeholder_fallback"
    assert "cooldown" in (out_cd[0].warning or "").lower()

    # Also test runtime exception inside executor
    async def _failing_exec(spec, model):
        raise RuntimeError("Asset access denied")

    out_err = await gen.generate_assets(
        tmp_path,
        [AssetSpec(name="sfx", kind="audio", prompt="jump sound", rel_path="assets/jump.mp3")],
        needs_assets=True,
        task="2D game audio",
        executor=_failing_exec,
    )
    assert len(out_err) == 1
    assert out_err[0].status == "placeholder_fallback"
    assert "Asset access denied" in (out_err[0].warning or "")
    contract_txt = gen.format_assets_contract_section(out_err)
    assert "assets/jump.mp3" in contract_txt
    assert "placeholder/fallback" in contract_txt


@pytest.mark.asyncio
async def test_aistudio_dom_extractor_strips_thinking_block():
    """Fallback DOM extractor removes Thinking nodes and preserves clean final Markdown."""
    class _DomFallbackPage:
        url = "https://aistudio.google.com/prompts/new_chat"

        async def evaluate(self, script: str, arg=None):
            if "btns[btns.length - 1].click()" in script:
                return False
            if "cloneNode(true)" in script:
                return "```python\nprint('only final answer')\n```"
            return None

    drv = AIStudioWebDriver(_DomFallbackPage())
    extracted = await drv._extract_final_markdown()
    assert "print('only final answer')" in extracted
    assert "Thinking" not in extracted


def test_web_sessions_telemetry_deprecated_tier_cooldowns_and_reset_endpoint(tmp_path: Path, monkeypatch):
    """GET /api/web-sessions exposes channel, tier, deprecated badge & cooldowns; POST reset clears them."""
    import main as main_mod

    insp = WebSessionInspector(max_entries=50)
    insp.record_start("ws-dep", account="gemini", model="gemini-4-argon", prompt_text="hello", stage="decompose")
    insp.record_finish("ws-dep", status="done", duration_ms=120, response_text="ok", extracted_files=["a.py"])
    insp.record_start("ws-ai", account="aistudio-web", model="gemini-4-neon", prompt_text="build 3d", stage="aistudio_web")
    insp.record_finish("ws-ai", status="done", duration_ms=250, response_text="ok2")

    qm = QuotaMesh(state_path=tmp_path / "quota_state.json")
    qm.mark_channel_cooldown("aistudio-web", cooldown_seconds=900.0, reason="429 Rate limit")

    monkeypatch.setattr("core.browser_session.web_session_inspector", insp)
    monkeypatch.setattr(main_mod, "mesh", qm)

    client = TestClient(main_mod.app)
    r = client.get("/api/web-sessions")
    assert r.status_code == 200
    data = r.json()
    assert "aistudio-web" in data["channel_cooldowns"]

    by_id = {s["request_id"]: s for s in data["sessions"]}
    assert by_id["ws-dep"]["channel"] == "gemini-web"
    assert by_id["ws-dep"]["deprecated"] is True
    assert by_id["ws-dep"]["tier"] == 1
    assert by_id["ws-ai"]["channel"] == "aistudio-web"
    assert by_id["ws-ai"]["deprecated"] is False
    assert by_id["ws-ai"]["tier"] == 1

    r_reset = client.post("/api/web-sessions/cooldowns/reset", json={"channel": "aistudio-web"})
    assert r_reset.status_code == 200
    assert r_reset.json()["channel_cooldowns"] == {}
    assert qm.is_channel_in_cooldown("aistudio-web")[0] is False


def test_smoke_aistudio_cli_parser_and_version_1_3_0():
    """Verifies scripts/smoke_aistudio.py --headed CLI parsing, Tier 5 policy, and version 1.3.0."""
    from scripts.smoke_aistudio import parse_args

    args = parse_args(["--headed", "--model", "gemini-4-neon", "--thinking", "High", "--structured"])
    assert args.headed is True
    assert args.model == "gemini-4-neon"
    assert args.thinking == "High"
    assert args.structured is True

    pm = TierPolicyManager()
    with pytest.raises(ValueError):
        pm.resolve_tier(5, execution_profile="web_only", allow_explicit_assets=False)
    d5 = pm.resolve_tier(5, execution_profile="web_only", allow_explicit_assets=True)
    assert d5.tier == 5
    assert d5.model == "gemini-nano-banana-2.1"

    assert __version__ == "1.5.0"


async def _async_val(v):
    return v
