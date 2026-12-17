"""Unit tests for standalone benchmark harness scripts/zca_bench.py and bench_e2e_prompt.md."""
from __future__ import annotations

import builtins
import json
from pathlib import Path

from scripts import zca_bench


def test_compute_bench_score_normalization_and_delta():
    # 1. Full E2E perfect run within fast threshold -> 100.0
    perfect_e2e = {
        "smoke_passed": 8,
        "smoke_total": 8,
        "has_e2e": True,
        "syntax_clean": True,
        "broken_imports": 0,
        "ide_rework_ok": True,
        "decompose_modular": True,
        "indentation_preserved": True,
        "extracted_files_populated": True,
        "idle_visual_qc_count": 0,
        "idle_websearch_404_count": 0,
        "total_calls": 5,
        "target_calls": 8,
        "refusals": 0,
        "watchdog_timeouts": 0,
        "elapsed_sec": 45.0,
    }
    res_perf = zca_bench.compute_bench_score(perfect_e2e, "e2e-web")
    assert res_perf["score"] == 100.0
    assert res_perf["active_max"] == 100.0

    # 2. Smoke-only normalization (smoke=10 + speed=15 -> 25/25 normalized to 100.0)
    smoke_fast = {
        "smoke_passed": 8,
        "smoke_total": 8,
        "has_e2e": False,
        "elapsed_sec": 5.0,
    }
    res_sm = zca_bench.compute_bench_score(smoke_fast, "smoke")
    assert res_sm["active_max"] == 25.0
    assert res_sm["score"] == 100.0

    # Partial smoke (half checks failed + medium speed)
    smoke_half = {
        "smoke_passed": 4,
        "smoke_total": 8,
        "has_e2e": False,
        "elapsed_sec": 20.0,  # midpoint of (10, 30) -> 7.5/15
    }
    res_half = zca_bench.compute_bench_score(smoke_half, "smoke")
    assert res_half["score"] == 50.0

    # 3. Delta formatting
    assert zca_bench.compute_delta(92.5, None) == "—"
    assert zca_bench.compute_delta(92.5, 88.0) == "+4.5"
    assert zca_bench.compute_delta(86.0, 88.0) == "-2.0"


def test_contour_availability_skipped_vs_explicit_local_fail(tmp_path: Path):
    (tmp_path / "user_settings.json").write_text(
        json.dumps({"local_llm_enabled": False, "execution_profile": "web_only"}),
        encoding="utf-8",
    )

    # Inside `all`, disabled local LLM / offline Ollama becomes SKIPPED (never fails `all`)
    avail_all = zca_bench.evaluate_contour_availability(
        "all",
        "http://127.0.0.1:8000",
        data_dir=tmp_path,
        ollama_available_override=False,
        server_up_override=True,
    )
    assert avail_all["e2e-web"]["ready"] is True
    assert avail_all["e2e-local"]["status"] == "SKIPPED"
    assert avail_all["e2e-hybrid"]["status"] == "SKIPPED"

    # Explicit `--profile e2e-local` MUST FAIL with clear reason when local LLM is disabled
    avail_local = zca_bench.evaluate_contour_availability(
        "e2e-local",
        "http://127.0.0.1:8000",
        data_dir=tmp_path,
        ollama_available_override=False,
        server_up_override=True,
    )
    assert avail_local["e2e-local"]["ready"] is False
    assert avail_local["e2e-local"]["status"] == "FAIL"
    assert "local_llm_enabled=false" in avail_local["e2e-local"]["reason"]


def test_all_profile_fail_fast_stops_before_e2e_on_smoke_failure(tmp_path: Path):
    e2e_calls = []

    def _failing_smoke():
        return {
            "profile": "smoke",
            "version": "1.5.1",
            "status": "FAIL",
            "elapsed_sec": 1.2,
            "checks": [{"name": "smoke.broken", "passed": False, "detail": "boom"}],
            "smoke_passed": 7,
            "smoke_total": 8,
            "has_e2e": False,
            "calls_by_contour": {},
            "total_calls": 0,
            "tokens_saved": 0,
            "errors": 1,
            "cooldowns": 0,
            "refusals": 0,
            "watchdog_timeouts": 0,
        }

    def _unexpected_e2e(prof, url, avail):
        e2e_calls.append(prof)
        return {}

    rep = zca_bench.run_benchmark(
        profile="all",
        reports_dir=tmp_path / "reports",
        smoke_runner=_failing_smoke,
        e2e_runner=_unexpected_e2e,
    )
    assert e2e_calls == []
    assert rep["status"] == "FAIL"
    assert rep["contour_statuses"]["smoke"] == "FAIL"
    assert rep["contour_statuses"]["e2e-web"] == "SKIPPED"
    assert rep["contour_statuses"]["e2e-local"] == "SKIPPED"
    assert rep["contour_statuses"]["e2e-hybrid"] == "SKIPPED"


def test_all_profile_normalizes_with_skipped_contours_and_exports_soft_db(tmp_path: Path, monkeypatch):
    def _ok_smoke():
        return {
            "profile": "smoke",
            "version": "1.5.1",
            "status": "PASS",
            "elapsed_sec": 2.0,
            "checks": [{"name": "smoke.ok", "passed": True, "detail": "ok"}],
            "smoke_passed": 8,
            "smoke_total": 8,
            "has_e2e": False,
            "calls_by_contour": {},
            "total_calls": 0,
            "tokens_saved": 500,
            "errors": 0,
            "cooldowns": 0,
            "refusals": 0,
            "watchdog_timeouts": 0,
        }

    def _avail(req_prof, url):
        return {
            "e2e-web": {"ready": True, "status": "READY", "reason": "ok"},
            "e2e-local": {"ready": False, "status": "SKIPPED", "reason": "local_llm disabled"},
            "e2e-hybrid": {"ready": False, "status": "SKIPPED", "reason": "local_llm disabled"},
        }

    def _e2e(prof, url, avail):
        if not avail.get("ready"):
            return {
                "profile": prof,
                "status": "SKIPPED",
                "reason": avail["reason"],
                "elapsed_sec": 0.0,
                "has_e2e": False,
                "checks": [],
                "calls_by_contour": {},
                "total_calls": 0,
                "errors": 0,
                "cooldowns": 0,
                "refusals": 0,
                "watchdog_timeouts": 0,
            }
        return {
            "profile": prof,
            "status": "PASS",
            "elapsed_sec": 30.0,
            "has_e2e": True,
            "checks": [{"name": "e2e-web.ok", "passed": True, "detail": "ok"}],
            "syntax_clean": True,
            "broken_imports": 0,
            "ide_rework_ok": True,
            "decompose_modular": True,
            "indentation_preserved": True,
            "extracted_files_populated": True,
            "idle_visual_qc_count": 0,
            "idle_websearch_404_count": 0,
            "calls_by_contour": {"google:gemini-web": 4},
            "total_calls": 4,
            "errors": 0,
            "cooldowns": 0,
            "refusals": 0,
            "watchdog_timeouts": 0,
        }

    # Force psycopg/psycopg2 ImportError to verify soft DB warning
    real_import = builtins.__import__

    def _no_pg_import(name, *args, **kwargs):
        if name in ("psycopg", "psycopg2"):
            raise ImportError("mocked missing pg driver")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _no_pg_import)

    obs_hist = tmp_path / "obsidian" / "bench_history.md"
    rep_dir = tmp_path / "bench_reports"
    rep = zca_bench.run_benchmark(
        profile="all",
        save_report=True,
        obsidian_log=str(obs_hist),
        db_dsn="postgresql://user:pass@localhost:5432/zca",
        reports_dir=rep_dir,
        smoke_runner=_ok_smoke,
        availability_fn=_avail,
        e2e_runner=_e2e,
    )
    assert rep["status"] == "PASS"
    assert rep["score"] == 100.0
    assert rep["delta"] == "—"
    assert rep["contour_statuses"]["e2e-local"] == "SKIPPED"
    assert Path(rep["saved_json_path"]).is_file()
    assert obs_hist.is_file()
    md_txt = obs_hist.read_text(encoding="utf-8")
    assert "| Дата | Версия | Профиль | Рейтинг | Δ |" in md_txt
    assert "| 1.5.1 | all | 100.0 | — |" in md_txt
    assert rep["db_export"]["attempted"] is True
    assert rep["db_export"]["ok"] is False
    assert "not installed" in rep["db_export"]["warning"]

    # Check prompt template has required MCP directives
    prompt_doc = Path("scripts/bench_e2e_prompt.md").read_text(encoding="utf-8")
    assert "start_autonomous_pipeline" in prompt_doc
    assert "zca_rework_from_ide" in prompt_doc
    assert "scripts\\zca_bench.py" in prompt_doc or "scripts/zca_bench.py" in prompt_doc
