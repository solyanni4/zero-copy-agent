"""
Standalone Reproducible Benchmark & Regression Harness for zero-copy-agent.
Runs independently from the ZCA GUI/PyInstaller binary (not bundled into exe).

Usage:
  python scripts/zca_bench.py --profile smoke|e2e-web|e2e-hybrid|e2e-local|all [--save-report] [--obsidian-log <path>] [--db-dsn <dsn>]
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Dict, List, Optional, Tuple

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

# Ensure UTF-8 output on Windows consoles without crashing on cp1251
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        try:
            _stream.reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


VALID_PROFILES = ("smoke", "e2e-web", "e2e-hybrid", "e2e-local", "all")
E2E_PROFILES = ("e2e-web", "e2e-local", "e2e-hybrid")

SPEED_BENCHMARKS_SEC: Dict[str, Tuple[float, float]] = {
    "smoke": (10.0, 30.0),
    "e2e-web": (60.0, 240.0),
    "e2e-local": (90.0, 300.0),
    "e2e-hybrid": (75.0, 240.0),
    "all": (180.0, 600.0),
}

TARGET_CALL_BUDGETS: Dict[str, int] = {
    "smoke": 0,
    "e2e-web": 8,
    "e2e-local": 12,
    "e2e-hybrid": 10,
    "all": 30,
}


def compute_linear_speed_score(elapsed_sec: float, profile: str, max_points: float = 15.0) -> float:
    """Computes speed score on [0, max_points] using linear interpolation between fast and slow thresholds."""
    fast_sec, slow_sec = SPEED_BENCHMARKS_SEC.get(profile, (60.0, 240.0))
    sec = max(0.0, float(elapsed_sec))
    if sec <= fast_sec:
        return round(max_points, 2)
    if sec >= slow_sec:
        return 0.0
    ratio = (slow_sec - sec) / max(1e-6, slow_sec - fast_sec)
    return round(max(0.0, min(max_points, max_points * ratio)), 2)


def compute_delta(current_score: float, previous_score: Optional[float]) -> str:
    """Formats score delta relative to previous run of the same profile ('+4.5', '-2.0', or '—')."""
    if previous_score is None:
        return "—"
    diff = round(float(current_score) - float(previous_score), 1)
    if abs(diff) < 0.05:
        return "+0.0"
    return f"+{diff:.1f}" if diff > 0 else f"{diff:.1f}"


def compute_bench_score(metrics: Dict[str, Any], profile: str) -> Dict[str, Any]:
    """
    Deterministic score breakdown (0..100) normalized across active checks:
      - Reliability & build (40): smoke (10), clean syntax & imports (15), ide-rework (15)
      - Pipeline hygiene (25): modular decompose (10), indentation preserved (5),
        extracted_files populated (5), zero idle visual-qc / WebSearch on 404 (5)
      - Efficiency & quota (20): calls <= budget (10), zero refusals & watchdog timeouts (10)
      - Speed (15): linear scale vs profile reference time
    SKIPPED / inapplicable stages are excluded from active_max before normalizing to 0..100.
    """
    active_max = 0.0
    earned = 0.0
    breakdown: Dict[str, Dict[str, float]] = {}

    # 1. Reliability & Build (40 max)
    if metrics.get("smoke_total", 0) > 0:
        smoke_ratio = max(0.0, min(1.0, float(metrics.get("smoke_passed", 0)) / float(metrics["smoke_total"])))
        pts = round(10.0 * smoke_ratio, 2)
        active_max += 10.0
        earned += pts
        breakdown["smoke"] = {"earned": pts, "max": 10.0}

    has_e2e = bool(metrics.get("has_e2e", False))
    if has_e2e:
        syntax_pts = 15.0 if (metrics.get("syntax_clean") and metrics.get("broken_imports", 0) == 0) else 0.0
        active_max += 15.0
        earned += syntax_pts
        breakdown["syntax_imports"] = {"earned": syntax_pts, "max": 15.0}

        rework_pts = 15.0 if metrics.get("ide_rework_ok") else 0.0
        active_max += 15.0
        earned += rework_pts
        breakdown["ide_rework"] = {"earned": rework_pts, "max": 15.0}

        # 2. Pipeline Hygiene (25 max)
        decomp_pts = 10.0 if metrics.get("decompose_modular") else 0.0
        indent_pts = 5.0 if metrics.get("indentation_preserved") else 0.0
        ext_pts = 5.0 if metrics.get("extracted_files_populated") else 0.0
        idle_hits = int(metrics.get("idle_visual_qc_count", 0)) + int(metrics.get("idle_websearch_404_count", 0))
        hygiene_clean_pts = 5.0 if idle_hits == 0 else 0.0
        active_max += 25.0
        earned += decomp_pts + indent_pts + ext_pts + hygiene_clean_pts
        breakdown["decompose"] = {"earned": decomp_pts, "max": 10.0}
        breakdown["indentation"] = {"earned": indent_pts, "max": 5.0}
        breakdown["extracted_files"] = {"earned": ext_pts, "max": 5.0}
        breakdown["no_idle_calls"] = {"earned": hygiene_clean_pts, "max": 5.0}

        # 3. Efficiency & Quota (20 max)
        budget = int(metrics.get("target_calls") or TARGET_CALL_BUDGETS.get(profile, 10))
        total_calls = int(metrics.get("total_calls", 0))
        calls_pts = 10.0 if (total_calls > 0 and total_calls <= budget) else 0.0
        faults = int(metrics.get("refusals", 0)) + int(metrics.get("watchdog_timeouts", 0))
        fault_pts = 10.0 if faults == 0 else 0.0
        active_max += 20.0
        earned += calls_pts + fault_pts
        breakdown["call_budget"] = {"earned": calls_pts, "max": 10.0}
        breakdown["no_refusal_watchdog"] = {"earned": fault_pts, "max": 10.0}

    # 4. Speed (15 max) — always active when any test ran
    if active_max > 0:
        speed_pts = compute_linear_speed_score(float(metrics.get("elapsed_sec", 0.0)), profile, max_points=15.0)
        active_max += 15.0
        earned += speed_pts
        breakdown["speed"] = {"earned": speed_pts, "max": 15.0}

    score = round((earned / active_max) * 100.0, 1) if active_max > 0 else 0.0
    score = max(0.0, min(100.0, score))
    return {
        "score": score,
        "earned": round(earned, 2),
        "active_max": round(active_max, 2),
        "breakdown": breakdown,
    }


def load_user_settings_snapshot(data_dir: Optional[Path] = None) -> Dict[str, Any]:
    """Reads user_settings.json from active Data Dir (never failing if missing)."""
    from core.config import get_data_dir

    dd = Path(data_dir) if data_dir is not None else get_data_dir()
    settings_path = dd / "user_settings.json"
    if not settings_path.is_file():
        return {}
    try:
        raw = json.loads(settings_path.read_text(encoding="utf-8", errors="replace"))
        return raw if isinstance(raw, dict) else {}
    except Exception:
        return {}


def _probe_http_json(url: str, timeout: float = 2.0) -> Tuple[bool, Dict[str, Any], str]:
    import httpx

    try:
        with httpx.Client(timeout=timeout, trust_env=False) as client:
            resp = client.get(url)
            if resp.status_code == 200:
                try:
                    return True, resp.json(), ""
                except Exception:
                    return True, {}, ""
            return False, {}, f"HTTP {resp.status_code}"
    except Exception as exc:
        return False, {}, str(exc)


def _post_mcp_jsonrpc(
    base_url: str,
    method: str,
    params: Optional[Dict[str, Any]] = None,
    timeout: float = 30.0,
) -> Dict[str, Any]:
    import httpx

    payload = {
        "jsonrpc": "2.0",
        "id": f"bench-{int(time.time() * 1000)}",
        "method": method,
        "params": params or {},
    }
    headers = {
        "Content-Type": "application/json",
        "Authorization": "Bearer sk-zero-copy",
    }
    url = base_url.rstrip("/") + "/mcp"
    with httpx.Client(timeout=timeout, trust_env=False) as client:
        resp = client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        return resp.json()


def _extract_mcp_text(rpc_resp: Dict[str, Any]) -> str:
    res = rpc_resp.get("result")
    if isinstance(res, dict):
        content = res.get("content")
        if isinstance(content, list):
            parts = [str(item.get("text", "")) for item in content if isinstance(item, dict)]
            return "\n".join(parts)
        return json.dumps(res, ensure_ascii=False)
    if "error" in rpc_resp:
        return json.dumps(rpc_resp["error"], ensure_ascii=False)
    return ""


def resolve_default_base_url(data_dir: Optional[Path] = None) -> str:
    from core.config import config

    settings = load_user_settings_snapshot(data_dir)
    srv = settings.get("server") if isinstance(settings.get("server"), dict) else {}
    port = srv.get("port") or settings.get("server_port") or getattr(getattr(config, "server", None), "port", 8000) or 8000
    try:
        p = int(port)
    except Exception:
        p = 8000
    return f"http://127.0.0.1:{p}"


def evaluate_contour_availability(
    requested_profile: str,
    base_url: str,
    data_dir: Optional[Path] = None,
    ollama_available_override: Optional[bool] = None,
    server_up_override: Optional[bool] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Determines PASS/FAIL/READY/SKIPPED prerequisites per E2E contour based on user_settings.json,
    Ollama executable/API availability, and live ZCA server reachability.
    """
    from core.config import config
    from core.ollama_launcher import ollama_launcher

    settings = load_user_settings_snapshot(data_dir)
    loc_sec = settings.get("local_llm") if isinstance(settings.get("local_llm"), dict) else {}
    exec_sec = settings.get("execution") if isinstance(settings.get("execution"), dict) else {}
    if "enabled" in loc_sec:
        local_llm_enabled = bool(loc_sec["enabled"])
    elif "local_llm_enabled" in exec_sec:
        local_llm_enabled = bool(exec_sec["local_llm_enabled"])
    elif "local_llm_enabled" in settings:
        local_llm_enabled = bool(settings["local_llm_enabled"])
    else:
        local_llm_enabled = bool(getattr(getattr(config, "policies", None), "local_llm_enabled", False))

    exec_profile = str(
        exec_sec.get("profile")
        or settings.get("execution_profile")
        or getattr(getattr(getattr(config, "execution", None), "profile", None), "value", "web_only")
    ).lower()

    if ollama_available_override is not None:
        ollama_ok = bool(ollama_available_override)
    else:
        ol_tags_ok, _, _ = _probe_http_json("http://127.0.0.1:11434/api/tags", timeout=1.5)
        ollama_ok = ol_tags_ok or (ollama_launcher.find_executable() is not None)

    if server_up_override is not None:
        server_ok, health_json, server_err = bool(server_up_override), {}, ""
    else:
        server_ok, health_json, server_err = _probe_http_json(base_url.rstrip("/") + "/api/health", timeout=2.0)

    avail: Dict[str, Dict[str, Any]] = {}

    # Web contour
    if not server_ok:
        avail["e2e-web"] = {
            "ready": False,
            "status": "SKIPPED",
            "reason": f"ZCA server unreachable at {base_url} ({server_err or 'offline'})",
        }
    else:
        avail["e2e-web"] = {"ready": True, "status": "READY", "reason": "server online", "health": health_json}

    # Local contour
    local_off_reason = ""
    if not local_llm_enabled:
        local_off_reason = "local_llm_enabled=false in user_settings.json / config"
    elif exec_profile == "web_only":
        local_off_reason = "execution_profile=web_only (Ollama disabled)"
    elif not ollama_ok:
        local_off_reason = "Ollama not installed or unreachable on 127.0.0.1:11434"
    elif not server_ok:
        local_off_reason = f"ZCA server unreachable at {base_url}"

    if local_off_reason:
        # Strict rule: explicit `--profile e2e-local` MUST FAIL with clear reason; `--profile all` marks SKIPPED.
        st = "FAIL" if requested_profile == "e2e-local" else "SKIPPED"
        avail["e2e-local"] = {"ready": False, "status": st, "reason": local_off_reason}
    else:
        avail["e2e-local"] = {"ready": True, "status": "READY", "reason": "local_llm enabled & Ollama reachable"}

    # Hybrid contour (needs server + local LLM enabled/ready; in `all` skipped if local disabled)
    hybrid_reason = ""
    if not server_ok:
        hybrid_reason = f"ZCA server unreachable at {base_url}"
    elif not local_llm_enabled or not ollama_ok or exec_profile == "web_only":
        hybrid_reason = "hybrid contour unavailable (local LLM disabled or Ollama missing)"

    if hybrid_reason:
        avail["e2e-hybrid"] = {"ready": False, "status": "SKIPPED", "reason": hybrid_reason}
    else:
        avail["e2e-hybrid"] = {"ready": True, "status": "READY", "reason": "web + local contours ready"}

    return avail


def _snapshot_config_state() -> Dict[str, Any]:
    from core.config import config

    return {
        "exec_profile": config.execution.profile,
        "explicit_web_only": getattr(config.execution, "explicit_web_only", False),
        "exec_local_llm": getattr(config.execution, "local_llm_enabled", True),
        "pol_local_llm": getattr(config.policies, "local_llm_enabled", True),
        "server_port": getattr(config.server, "port", 8000),
        "ide_integrations": copy.deepcopy(getattr(config, "ide_integrations", None)),
        "env_data_dir": os.environ.get("ZCA_DATA_DIR"),
    }


def _restore_config_state(snap: Dict[str, Any]) -> None:
    from core.config import config

    config.execution.profile = snap["exec_profile"]
    config.execution.explicit_web_only = snap["explicit_web_only"]
    config.execution.local_llm_enabled = snap["exec_local_llm"]
    config.policies.local_llm_enabled = snap["pol_local_llm"]
    config.server.port = snap["server_port"]
    if snap["ide_integrations"] is not None:
        config.ide_integrations = snap["ide_integrations"]
    if snap["env_data_dir"] is None:
        os.environ.pop("ZCA_DATA_DIR", None)
    else:
        os.environ["ZCA_DATA_DIR"] = snap["env_data_dir"]


def run_smoke_suite(base_url: Optional[str] = None) -> Dict[str, Any]:
    """
    Runs zero-quota smoke verification (< 30s) in an isolated temp Data Dir:
      1) Data Dir + no _MEIPASS writes + user_settings.json + zca_logs.jsonl + activity_events.jsonl
      2) MCP /mcp handshake + get_token_savings + toggles + restart_server_on_port contract
      3) 5 v1.5.1 core regression checks
    """
    t0 = time.monotonic()
    checks: List[Dict[str, Any]] = []
    live_tokens_saved: Optional[int] = None
    live_version: Optional[str] = None

    def _record(name: str, ok: bool, detail: str = "") -> None:
        checks.append({"name": name, "passed": bool(ok), "detail": str(detail)})

    from core.version import __version__
    from core.config import config, get_data_dir, get_runtime_cwd, get_user_settings_path, save_user_settings
    from core.log_collector import LogRingBuffer
    from core.activity_tracker import ActivityTracker
    from core.audit import ValidationOutcome, ValidatorRegistry
    from core.browser_session import WebSessionInspector
    from core.drivers.gemini_decision import GeminiDecisionClient
    from core.orchestrator import HybridOrchestrator
    from core.pipeline import _build_importmap_guard_note, _extract_json_dict, _should_trigger_web_search

    snap = _snapshot_config_state()
    try:
        with tempfile.TemporaryDirectory(prefix="zca_bench_smoke_", ignore_cleanup_errors=True) as tmp_str:
            tmp_dir = Path(tmp_str)
            os.environ["ZCA_DATA_DIR"] = str(tmp_dir)

            # 1a. Runtime CWD must not resolve to _MEIPASS
            try:
                rt_cwd = str(get_runtime_cwd())
                dd = get_data_dir()
                ok_env = ("_MEIPASS" not in rt_cwd) and dd.resolve() == tmp_dir.resolve()
                _record("env.data_dir_and_no_meipass", ok_env, f"data_dir={dd.name}")
            except Exception as exc:
                _record("env.data_dir_and_no_meipass", False, str(exc))

            # 1b. Persistent user_settings.json, zca_logs.jsonl, activity_events.jsonl
            try:
                config.server.port = 8019
                ok_save = bool(save_user_settings(config))
                us_path = get_user_settings_path()
                us_json = json.loads(us_path.read_text(encoding="utf-8")) if us_path.is_file() else {}
                saved_port = (us_json.get("server") or {}).get("port") if isinstance(us_json.get("server"), dict) else us_json.get("server_port")
                us_ok = ok_save and us_path.is_file() and saved_port == 8019

                log_buf = LogRingBuffer(storage_path=tmp_dir / "zca_logs.jsonl", auto_load=True)
                log_buf.append(source="bench", level="INFO", message="smoke persistence check")
                log_ok = (tmp_dir / "zca_logs.jsonl").is_file() and "smoke persistence check" in (tmp_dir / "zca_logs.jsonl").read_text(encoding="utf-8")

                act = ActivityTracker(storage_path=tmp_dir / "activity_events.jsonl", auto_load=True)
                act.log_event(req_id="bench-smoke-1", status="done", source="BENCH", action="smoke")
                act_ok = (tmp_dir / "activity_events.jsonl").is_file() and "bench-smoke-1" in (tmp_dir / "activity_events.jsonl").read_text(encoding="utf-8")
                _record(
                    "env.persistence_settings_logs_activity",
                    bool(us_ok and log_ok and act_ok),
                    f"settings={us_ok}, logs={log_ok}, activity={act_ok}",
                )
            except Exception as exc:
                _record("env.persistence_settings_logs_activity", False, str(exc))

            # 2. API & MCP checks via TestClient (no side effects on live instance)
            try:
                import socket as _sock
                from fastapi import FastAPI
                from fastapi.testclient import TestClient
                from core.mcp_server import mcp_router
                from core.ui_api import ui_router
                from desktop.app import ZeroCopyUnifiedApp

                app = FastAPI()
                app.include_router(mcp_router)
                app.include_router(ui_router)
                client = TestClient(app)

                r_init = client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
                )
                init_ok = r_init.status_code == 200 and "protocolVersion" in json.dumps(r_init.json())

                r_sav = client.post(
                    "/mcp",
                    json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "get_token_savings", "arguments": {}}},
                )
                sav_ok = r_sav.status_code == 200 and "result" in r_sav.json()

                r_loc = client.post("/v1/ui/local-llm/toggle", json={"enabled": False})
                r_ag = client.post("/v1/ui/antigravity/toggle", json={"enabled": False})
                toggles_ok = (
                    r_loc.status_code == 200
                    and r_loc.json().get("local_llm_enabled") is False
                    and r_ag.status_code == 200
                    and r_ag.json().get("antigravity_enabled") is False
                )

                # Verify ZeroCopyUnifiedApp.restart_server_on_port safely on an ephemeral port
                with _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM) as probe_s:
                    probe_s.bind(("127.0.0.1", 0))
                    ephemeral_port = probe_s.getsockname()[1]

                dummy_sockets: List[_sock.socket] = []

                def _start_stub_server():
                    srv_s = _sock.socket(_sock.AF_INET, _sock.SOCK_STREAM)
                    srv_s.bind(("127.0.0.1", dummy_desktop.port))
                    srv_s.listen(1)
                    dummy_sockets.append(srv_s)

                dummy_desktop = SimpleNamespace(
                    port=ephemeral_port - 1 if ephemeral_port > 1025 else ephemeral_port + 1,
                    preferred_port=ephemeral_port,
                    configured_port=ephemeral_port,
                    client_host="127.0.0.1",
                    api_url="",
                    mcp_url="",
                    _restart_lock=threading.Lock(),
                    _restarting=False,
                    uvicorn_server=None,
                    server_thread=None,
                    tray_icon=None,
                    window=None,
                    _instance_guard=None,
                    _refresh_tray_menu=lambda: None,
                    notify_tray=lambda *a, **kw: None,
                    start_api_server=_start_stub_server,
                )
                try:
                    ZeroCopyUnifiedApp.restart_server_on_port(dummy_desktop, new_port=ephemeral_port)
                    deadline = time.monotonic() + 5.0
                    while (dummy_desktop.port != ephemeral_port or dummy_desktop._restarting) and time.monotonic() < deadline:
                        time.sleep(0.05)
                    port_ok = dummy_desktop.port == ephemeral_port and not dummy_desktop._restarting
                finally:
                    for ds in dummy_sockets:
                        try:
                            ds.close()
                        except Exception:
                            pass
                    if dummy_desktop._instance_guard is not None:
                        try:
                            dummy_desktop._instance_guard.release()
                        except Exception:
                            pass

                _record(
                    "api.mcp_handshake_savings_toggles_port",
                    bool(init_ok and sav_ok and toggles_ok and port_ok),
                    "MCP + toggles + restart_server_on_port OK",
                )
            except Exception as exc:
                _record("api.mcp_handshake_savings_toggles_port", False, str(exc))

            # Optional read-only probe against live server to fetch tokens_saved for table telemetry
            if base_url:
                ok_h, health_data, _ = _probe_http_json(base_url.rstrip("/") + "/api/health", timeout=1.5)
                if ok_h:
                    live_version = str(health_data.get("version") or __version__)
                    try:
                        rpc_sav = _post_mcp_jsonrpc(
                            base_url,
                            "tools/call",
                            {"name": "get_token_savings", "arguments": {}},
                            timeout=3.0,
                        )
                        txt = _extract_mcp_text(rpc_sav)
                        m_tok = re.search(
                            r"(?:Всего токенов|tokens_saved)[:*\s]+([\d][\d\s,]*)|([\d][\d\s,]*)\s*(?:токен|tokens)",
                            txt,
                            flags=re.IGNORECASE,
                        )
                        if m_tok:
                            raw_num = m_tok.group(1) or m_tok.group(2)
                            live_tokens_saved = int(re.sub(r"[\s,]", "", raw_num))
                    except Exception:
                        pass

            # 3.1 Core v1.5.1 regression: unquoted / relaxed JSON in _extract_json_dict
            try:
                relaxed = (
                    "JSON\n{\n"
                    '  compressed_spec: "Сцена https://unpkg.com/three@0.170.0: тест",\n'
                    "  modules: [{role: 'ui', files: ['index.html', 'app.js',],},],\n"
                    "}\n"
                )
                parsed_js = _extract_json_dict(relaxed)
                ok_json = (
                    isinstance(parsed_js, dict)
                    and "https://unpkg.com/three@0.170.0:" in str(parsed_js.get("compressed_spec", ""))
                    and len(parsed_js.get("modules") or []) == 1
                )
                _record("v151.relaxed_json_decompose", bool(ok_json), "unquoted & single-quoted keys parsed")
            except Exception as exc:
                _record("v151.relaxed_json_decompose", False, str(exc))

            # 3.2 Core v1.5.1 regression: importmap guard in Hard Gate + Fixer
            try:
                ws_imp = tmp_dir / "ws_imp"
                (ws_imp / "src").mkdir(parents=True)
                (ws_imp / "src" / "main.js").write_text("import * as THREE from 'three';\n", encoding="utf-8")
                reg = ValidatorRegistry()
                stripped_res = reg.validate(
                    "index.html",
                    '<!doctype html><html><body><script type="module" src="./src/main.js"></script></body></html>',
                    workspace=ws_imp,
                )
                cdn_res = reg.validate(
                    "index.html",
                    '<!doctype html><html><head><script type="importmap">{"imports":{"three":"https://unpkg.com/three@0.170.0/build/three.module.js"}}</script></head><body><script type="module" src="./src/main.js"></script></body></html>',
                    workspace=ws_imp,
                )
                guard_note = _build_importmap_guard_note(ws_imp, "index.html", error_context="node_modules missing")
                ok_imp = (
                    stripped_res.outcome == ValidationOutcome.FAIL
                    and stripped_res.rule == "html_importmap"
                    and cdn_res.outcome == ValidationOutcome.PASS
                    and "ЗАПРЕЩЕНО удалять" in guard_note
                )
                _record("v151.importmap_hardgate_and_fixer", bool(ok_imp), "importmap removal blocked & CDN valid")
            except Exception as exc:
                _record("v151.importmap_hardgate_and_fixer", False, str(exc))

            # 3.3 Core v1.5.1 regression: visual-qc-fallback skipped on text-only channel
            try:
                async def _run_qc_check():
                    orig_call = GeminiDecisionClient._call_decisions

                    async def _none_dec(*a, **kw):
                        return None

                    GeminiDecisionClient._call_decisions = _none_dec  # type: ignore[method-assign]
                    try:
                        called = {"n": 0}
                        orch = HybridOrchestrator.__new__(HybridOrchestrator)
                        orch._last_route_meta = {"contour": "google:gemini-web", "actual_model": "gemini-3.8-flash"}

                        async def _av():
                            return {"gemini-3.8-flash"}

                        async def _q(*a, **kw):
                            called["n"] += 1
                            return '{"verdict":"REJECT"}'

                        orch.get_available_models = _av  # type: ignore[method-assign]
                        orch.query = _q  # type: ignore[method-assign]
                        cli = GeminiDecisionClient(api_key="AIzaBenchDummyKey123456")
                        res = await cli.inspect_screenshot(b"\x89PNG\r\n\x1a\nbench", task_summary="bench", orchestrator=orch)
                        return (
                            called["n"] == 0
                            and res.get("skipped") is True
                            and res.get("source") == "skipped:text_only"
                        )
                    finally:
                        GeminiDecisionClient._call_decisions = orig_call  # type: ignore[method-assign]

                ok_qc = asyncio.run(_run_qc_check())
                _record("v151.visual_qc_text_only_skip", bool(ok_qc), "skipped: text-only channel, 0 queries")
            except Exception as exc:
                _record("v151.visual_qc_text_only_skip", False, str(exc))

            # 3.4 Core v1.5.1 regression: WebSearch filter on module specifier & 404
            try:
                ok_ws = (
                    _should_trigger_web_search('pageerror: Failed to resolve module specifier "three"') is False
                    and _should_trigger_web_search("console.error: responded with a status of 404 (File not found)") is False
                    and _should_trigger_web_search("ModuleNotFoundError: No module named 'three'") is True
                )
                _record("v151.websearch_404_specifier_filter", bool(ok_ws), "404 & bare specifier filtered")
            except Exception as exc:
                _record("v151.websearch_404_specifier_filter", False, str(exc))

            # 3.5 Core v1.5.1 regression: extracted_files persisted in web_sessions.jsonl
            try:
                prev_jsonl_flag = config.execution.web_sessions_jsonl_enabled
                config.execution.web_sessions_jsonl_enabled = True
                try:
                    insp = WebSessionInspector(max_entries=10)
                    insp.record_start("ws-bench-1", account="gemini-web-primary", model="gemini-4-neon", prompt_text="bench", stage="model_batch")
                    insp.record_finish("ws-bench-1", status="done", duration_ms=10, response_text="=== FILE: app.js ===\nconst a = 1;")
                    insp.attach_latest_extracted_files(["app.js", "index.html"])
                    ws_jsonl = tmp_dir / "web_sessions.jsonl"
                    rows = [json.loads(ln) for ln in ws_jsonl.read_text(encoding="utf-8").splitlines() if ln.strip()]
                    ok_ext = bool(rows and rows[-1].get("extracted_files") == ["app.js", "index.html"])
                finally:
                    config.execution.web_sessions_jsonl_enabled = prev_jsonl_flag
                _record("v151.extracted_files_jsonl", bool(ok_ext), "web_sessions.jsonl persisted files")
            except Exception as exc:
                _record("v151.extracted_files_jsonl", False, str(exc))
    finally:
        _restore_config_state(snap)

    elapsed = round(time.monotonic() - t0, 2)
    passed_cnt = sum(1 for c in checks if c["passed"])
    total_cnt = len(checks)
    status = "PASS" if passed_cnt == total_cnt and total_cnt > 0 else "FAIL"

    return {
        "profile": "smoke",
        "version": live_version or __version__,
        "status": status,
        "elapsed_sec": elapsed,
        "checks": checks,
        "smoke_passed": passed_cnt,
        "smoke_total": total_cnt,
        "has_e2e": False,
        "calls_by_contour": {},
        "total_calls": 0,
        "tokens_saved": live_tokens_saved if live_tokens_saved is not None else 0,
        "errors": total_cnt - passed_cnt,
        "cooldowns": 0,
        "refusals": 0,
        "watchdog_timeouts": 0,
    }


def check_indentation_health(workspace: Path) -> Tuple[bool, List[str]]:
    """Checks generated JS/CSS/HTML/PY files to verify indentation was not collapsed across multi-line blocks."""
    issues: List[str] = []
    for path in sorted(workspace.rglob("*")):
        if not path.is_file() or path.suffix.lower() not in (".js", ".py", ".css", ".html"):
            continue
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        if len(lines) < 8:
            continue
        non_empty = [ln for ln in lines if ln.strip()]
        indented = [ln for ln in non_empty if ln.startswith(("  ", "\t"))]
        if len(non_empty) >= 10 and not indented:
            issues.append(f"{path.relative_to(workspace).as_posix()}: collapsed indentation")
    return len(issues) == 0, issues


def validate_workspace_artifacts(workspace: Path) -> Tuple[bool, List[str]]:
    """Validates generated files via node --check / py_compile / ValidatorRegistry / indentation check."""
    from core.audit import ValidationOutcome, ValidatorRegistry

    errors: List[str] = []
    reg = ValidatorRegistry()
    node_bin = shutil.which("node")

    code_files = [
        p for p in sorted(workspace.rglob("*"))
        if p.is_file() and p.suffix.lower() in (".html", ".css", ".js", ".mjs", ".py")
    ]
    if not code_files:
        return False, ["no generated code files found in workspace"]

    for path in code_files:
        rel = path.relative_to(workspace).as_posix()
        txt = path.read_text(encoding="utf-8", errors="replace")
        vres = reg.validate(rel, txt, workspace=workspace)
        if vres.outcome in (ValidationOutcome.FAIL, ValidationOutcome.TRUNCATED):
            errors.append(f"{rel}: {vres.message}")
        if path.suffix.lower() in (".js", ".mjs") and node_bin:
            proc = subprocess.run([node_bin, "--check", str(path)], capture_output=True, text=True, timeout=15)
            if proc.returncode != 0:
                errors.append(f"{rel} node --check: {(proc.stderr or proc.stdout).strip()[:200]}")
        if path.suffix.lower() == ".py":
            proc = subprocess.run([sys.executable, "-m", "py_compile", str(path)], capture_output=True, text=True, timeout=15)
            if proc.returncode != 0:
                errors.append(f"{rel} py_compile: {(proc.stderr or proc.stdout).strip()[:200]}")

    indent_ok, indent_issues = check_indentation_health(workspace)
    if not indent_ok:
        errors.extend(indent_issues)
    return len(errors) == 0, errors


def collect_logs_metrics(data_dir: Path, since_ts: float) -> Dict[str, Any]:
    """Extracts deterministic telemetry after `since_ts` from activity_events.jsonl, web_sessions.jsonl, zca_logs.jsonl."""
    calls_by_contour: Dict[str, int] = {}
    refusals = 0
    cooldowns = 0
    watchdog_timeouts = 0
    extracted_total = 0
    extracted_populated = 0
    idle_visual_qc = 0
    idle_websearch_404 = 0
    errors_count = 0

    ws_path = data_dir / "web_sessions.jsonl"
    if ws_path.is_file():
        for raw in ws_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw.strip():
                continue
            try:
                row = json.loads(raw)
            except Exception:
                continue
            if float(row.get("timestamp") or 0.0) < since_ts:
                continue
            contour = str(row.get("contour") or row.get("channel") or "unknown")
            calls_by_contour[contour] = calls_by_contour.get(contour, 0) + 1
            st = str(row.get("status") or "").lower()
            if st == "refusal":
                refusals += 1
            elif st == "cooldown":
                cooldowns += 1
            elif st == "error":
                errors_count += 1
            err_txt = str(row.get("error") or "").lower()
            if "watchdog" in err_txt:
                watchdog_timeouts += 1
            if str(row.get("stage") or "").lower() in ("model_batch", "model_call", "model_call_coder", "model_call_fixer", "fixer"):
                extracted_total += 1
                if row.get("extracted_files"):
                    extracted_populated += 1
            if "visual-qc" in str(row.get("request_id") or "") and "data:image/png;base64" in str(row.get("prompt_text") or ""):
                idle_visual_qc += 1

    act_path = data_dir / "activity_events.jsonl"
    if act_path.is_file():
        for raw in act_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw.strip():
                continue
            try:
                ev = json.loads(raw)
            except Exception:
                continue
            if float(ev.get("ts") or ev.get("timestamp") or 0.0) < since_ts:
                continue
            if str(ev.get("status") or "").lower() == "error":
                errors_count += 1

    log_path = data_dir / "zca_logs.jsonl"
    if log_path.is_file():
        for raw in log_path.read_text(encoding="utf-8", errors="replace").splitlines():
            if not raw.strip():
                continue
            try:
                entry = json.loads(raw)
            except Exception:
                continue
            if float(entry.get("ts") or entry.get("timestamp") or 0.0) < since_ts:
                continue
            msg = str(entry.get("message") or "")
            if "[WebSearch]" in msg and ("status of 404" in msg or "Failed to resolve module specifier" in msg):
                idle_websearch_404 += 1
            if "Watchdog" in msg and "зависла" in msg:
                watchdog_timeouts += 1

    return {
        "calls_by_contour": calls_by_contour,
        "total_calls": sum(calls_by_contour.values()),
        "refusals": refusals,
        "cooldowns": cooldowns,
        "watchdog_timeouts": watchdog_timeouts,
        "errors": errors_count,
        "extracted_files_populated": (extracted_total == 0 or extracted_populated > 0),
        "idle_visual_qc_count": idle_visual_qc,
        "idle_websearch_404_count": idle_websearch_404,
    }


def _e2e_micro_task_prompt(profile_name: str) -> str:
    return (
        f"Создай в изолированной папке мини-трекер задач на чистом HTML/CSS/JS (контур {profile_name}). "
        "Файлы строго: index.html, style.css, app.js. "
        "Функционал: форма добавления задачи (input + кнопка), список задач, переключение статуса выполнения (checkbox), счётчик оставшихся задач. "
        "Без внешних сборщиков и npm."
    )


def run_e2e_profile(profile_name: str, base_url: str, availability: Dict[str, Any]) -> Dict[str, Any]:
    """Runs an isolated E2E micro-task + forced 1-step zca_rework_from_ide via live ZCA MCP."""
    from core.config import get_data_dir
    from core.version import __version__

    if not availability.get("ready"):
        return {
            "profile": profile_name,
            "version": __version__,
            "status": availability.get("status", "SKIPPED"),
            "reason": availability.get("reason", "unavailable"),
            "elapsed_sec": 0.0,
            "has_e2e": False,
            "checks": [{"name": f"{profile_name}.precheck", "passed": availability.get("status") == "SKIPPED", "detail": availability.get("reason", "")}],
            "calls_by_contour": {},
            "total_calls": 0,
            "tokens_saved": 0,
            "errors": 0 if availability.get("status") == "SKIPPED" else 1,
            "cooldowns": 0,
            "refusals": 0,
            "watchdog_timeouts": 0,
        }

    t0 = time.monotonic()
    run_start_ts = time.time()
    ws_dir = REPO_ROOT / "bench_workspace" / profile_name
    if ws_dir.exists():
        shutil.rmtree(ws_dir, ignore_errors=True)
    ws_dir.mkdir(parents=True, exist_ok=True)

    checks: List[Dict[str, Any]] = []
    target_exec_profile = {"e2e-web": "web_only", "e2e-local": "local_only", "e2e-hybrid": "web_local"}.get(profile_name, "web_only")
    ok_prev, health_before, _ = _probe_http_json(base_url.rstrip("/") + "/api/health", timeout=2.0)
    prev_exec_profile = str(health_before.get("execution_profile") or "web_only") if ok_prev else None

    import httpx
    try:
        with httpx.Client(timeout=5.0, trust_env=False) as hc:
            hc.post(base_url.rstrip("/") + "/v1/ui/execution-profile", json={"profile": target_exec_profile})

        start_rpc = _post_mcp_jsonrpc(
            base_url,
            "tools/call",
            {"name": "start_autonomous_pipeline", "arguments": {"task": _e2e_micro_task_prompt(profile_name), "workspace_dir": str(ws_dir)}},
            timeout=15.0,
        )
        start_txt = _extract_mcp_text(start_rpc)
        m_job = re.search(r"(pipe-[a-f0-9]+)", start_txt)
        job_id = m_job.group(1) if m_job else ""
        if not job_id:
            raise RuntimeError(f"start_autonomous_pipeline did not return job_id: {start_txt[:200]}")

        final_status = "running"
        final_txt = ""
        deadline = time.monotonic() + 300.0
        while time.monotonic() < deadline:
            st_rpc = _post_mcp_jsonrpc(base_url, "tools/call", {"name": "get_pipeline_status", "arguments": {"job_id": job_id}}, timeout=15.0)
            final_txt = _extract_mcp_text(st_rpc)
            if "waiting_for_user" in final_txt:
                _post_mcp_jsonrpc(base_url, "tools/call", {"name": "reply_to_pipeline", "arguments": {"job_id": job_id, "answer": "делай на свой вкус"}}, timeout=10.0)
            elif any(tok in final_txt for tok in ("approved", "failed", "fallback_to_ide", "stopped")):
                for tok in ("approved", "failed", "fallback_to_ide", "stopped"):
                    if tok in final_txt:
                        final_status = tok
                        break
                break
            time.sleep(2.5)

        checks.append({"name": f"{profile_name}.pipeline", "passed": final_status == "approved", "detail": f"job={job_id}, status={final_status}"})

        syntax_clean, val_errs = validate_workspace_artifacts(ws_dir)
        checks.append({"name": f"{profile_name}.artifacts_syntax_imports", "passed": syntax_clean, "detail": "; ".join(val_errs[:3]) or "OK"})

        indent_ok, _ = check_indentation_health(ws_dir)
        decompose_modular = (ws_dir / "index.html").is_file() and (ws_dir / "style.css").is_file() and (ws_dir / "app.js").is_file()

        # Forced 1-step zca_rework_from_ide
        rw_rpc = _post_mcp_jsonrpc(
            base_url,
            "tools/call",
            {
                "name": "zca_rework_from_ide",
                "arguments": {
                    "workspace_dir": str(ws_dir),
                    "target_file": "app.js",
                    "issues": ["Добавь функцию clearCompletedTasks() для очистки выполненных задач по кнопке."],
                    "task_id": f"bench-rw-{profile_name}",
                },
            },
            timeout=90.0,
        )
        rw_txt = _extract_mcp_text(rw_rpc)
        app_js_ok = (ws_dir / "app.js").is_file() and "clearCompletedTasks" in (ws_dir / "app.js").read_text(encoding="utf-8", errors="replace")
        rw_syntax_ok, rw_errs = validate_workspace_artifacts(ws_dir)
        ide_rework_ok = app_js_ok and rw_syntax_ok and ("reworked" in rw_txt.lower() or app_js_ok)
        checks.append({"name": f"{profile_name}.ide_rework", "passed": ide_rework_ok, "detail": "; ".join(rw_errs[:2]) or "clearCompletedTasks added"})
    except Exception as exc:
        checks.append({"name": f"{profile_name}.exception", "passed": False, "detail": str(exc)})
        syntax_clean = False
        indent_ok = False
        decompose_modular = False
        ide_rework_ok = False
    finally:
        if prev_exec_profile:
            try:
                with httpx.Client(timeout=5.0, trust_env=False) as hc:
                    hc.post(base_url.rstrip("/") + "/v1/ui/execution-profile", json={"profile": prev_exec_profile})
            except Exception:
                pass

    elapsed = round(time.monotonic() - t0, 2)
    log_metrics = collect_logs_metrics(get_data_dir(), since_ts=run_start_ts)
    all_passed = all(c["passed"] for c in checks) and bool(checks)

    return {
        "profile": profile_name,
        "version": __version__,
        "status": "PASS" if all_passed else "FAIL",
        "elapsed_sec": elapsed,
        "has_e2e": True,
        "checks": checks,
        "syntax_clean": syntax_clean,
        "broken_imports": 0 if syntax_clean else 1,
        "ide_rework_ok": ide_rework_ok,
        "decompose_modular": decompose_modular,
        "indentation_preserved": indent_ok,
        **log_metrics,
        "tokens_saved": 0,
    }


def load_previous_profile_score(profile: str, reports_dir: Path) -> Optional[float]:
    """Finds the most recent saved JSON report for `profile` and returns its score."""
    if not reports_dir.is_dir():
        return None
    matches = sorted(reports_dir.glob(f"bench_*_{profile}_*.json"))
    if not matches:
        return None
    try:
        data = json.loads(matches[-1].read_text(encoding="utf-8", errors="replace"))
        val = data.get("score")
        return float(val) if val is not None else None
    except Exception:
        return None


def resolve_obsidian_history_path(cli_path: Optional[str] = None) -> Path:
    """Resolves bench_history.md path via --obsidian-log -> ZCA_OBSIDIAN_BENCH_LOG -> Obsidian Vault -> bench_reports/history.md."""
    if cli_path and str(cli_path).strip():
        return Path(str(cli_path).strip()).expanduser()
    env_p = os.getenv("ZCA_OBSIDIAN_BENCH_LOG", "").strip()
    if env_p:
        return Path(env_p).expanduser()

    from core.config import config

    cand_vaults: List[Path] = []
    cfg_vault = str(getattr(getattr(config, "obsidian", None), "vault_path", "") or "").strip()
    if cfg_vault:
        cand_vaults.append(Path(cfg_vault))
    cand_vaults.append(Path.home() / "Documents" / "Obsidian Vault" / "Homelab-Brain")

    for v in cand_vaults:
        proj_dir = v / "25_Projects" / "zero-copy-agent"
        if proj_dir.is_dir():
            return proj_dir / "bench_history.md"

    return REPO_ROOT / "bench_reports" / "history.md"


def append_markdown_history(report: Dict[str, Any], history_path: Path) -> Path:
    """Appends one summary row into the Markdown benchmark history table."""
    history_path.parent.mkdir(parents=True, exist_ok=True)
    header = (
        "# История бенчмарков zero-copy-agent\n\n"
        "| Дата | Версия | Профиль | Рейтинг | Δ | Время | Вызовы | Ошибки/Отписки | Статус |\n"
        "| :--- | :--- | :--- | ---: | ---: | ---: | :--- | ---: | :--- |\n"
    )
    if not history_path.is_file() or not history_path.read_text(encoding="utf-8", errors="replace").strip():
        history_path.write_text(header, encoding="utf-8")

    calls_map = report.get("calls_by_contour") or {}
    calls_str = ", ".join(f"{k}:{v}" for k, v in sorted(calls_map.items())) if calls_map else "0"
    err_ref = f"{int(report.get('errors', 0))}/{int(report.get('refusals', 0))}"
    row = (
        f"| {report['timestamp_human']} | {report['version']} | {report['profile']} | "
        f"{report['score']:.1f} | {report['delta']} | {report['elapsed_sec']:.2f}s | "
        f"{calls_str} | {err_ref} | {report['status']} |\n"
    )
    with history_path.open("a", encoding="utf-8") as fh:
        fh.write(row)
    return history_path


def save_json_report(report: Dict[str, Any], reports_dir: Path) -> Path:
    reports_dir.mkdir(parents=True, exist_ok=True)
    ts_slug = datetime.now().strftime("%Y%m%d_%H%M%S")
    ver_clean = re.sub(r"[^A-Za-z0-9._-]", "_", str(report.get("version") or "unknown"))
    out_path = reports_dir / f"bench_{ver_clean}_{report['profile']}_{ts_slug}.json"
    out_path.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return out_path


def export_to_postgres_optional(report: Dict[str, Any], db_dsn: Optional[str]) -> Dict[str, Any]:
    """Soft optional export to PostgreSQL (`zca_bench_runs`); warns cleanly if driver unavailable."""
    if not db_dsn or not str(db_dsn).strip():
        return {"attempted": False, "ok": True, "warning": None}

    driver_mod = None
    driver_name = ""
    for mod_name in ("psycopg", "psycopg2"):
        try:
            driver_mod = __import__(mod_name)
            driver_name = mod_name
            break
        except ImportError:
            continue

    if driver_mod is None:
        warn = "PostgreSQL driver (psycopg/psycopg2) not installed; DB export skipped cleanly."
        return {"attempted": True, "ok": False, "warning": warn}

    ddl = """
    CREATE TABLE IF NOT EXISTS zca_bench_runs (
        id SERIAL PRIMARY KEY,
        created_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
        version TEXT NOT NULL,
        profile TEXT NOT NULL,
        status TEXT NOT NULL,
        score DOUBLE PRECISION NOT NULL,
        delta TEXT NOT NULL,
        elapsed_sec DOUBLE PRECISION NOT NULL,
        total_calls INTEGER NOT NULL DEFAULT 0,
        tokens_saved BIGINT NOT NULL DEFAULT 0,
        errors INTEGER NOT NULL DEFAULT 0,
        refusals INTEGER NOT NULL DEFAULT 0,
        payload JSONB
    );
    """
    ins = """
    INSERT INTO zca_bench_runs (
        version, profile, status, score, delta, elapsed_sec,
        total_calls, tokens_saved, errors, refusals, payload
    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s);
    """
    try:
        conn = driver_mod.connect(db_dsn)
        try:
            with conn.cursor() as cur:
                cur.execute(ddl)
                cur.execute(
                    ins,
                    (
                        str(report["version"]),
                        str(report["profile"]),
                        str(report["status"]),
                        float(report["score"]),
                        str(report["delta"]),
                        float(report["elapsed_sec"]),
                        int(report.get("total_calls", 0)),
                        int(report.get("tokens_saved", 0)),
                        int(report.get("errors", 0)),
                        int(report.get("refusals", 0)),
                        json.dumps(report, ensure_ascii=False),
                    ),
                )
            conn.commit()
        finally:
            conn.close()
        return {"attempted": True, "ok": True, "driver": driver_name, "warning": None}
    except Exception as exc:
        return {"attempted": True, "ok": False, "warning": f"DB export failed ({driver_name}): {exc}"}


def run_benchmark(
    profile: str,
    save_report: bool = False,
    obsidian_log: Optional[str] = None,
    db_dsn: Optional[str] = None,
    base_url: Optional[str] = None,
    reports_dir: Optional[Path] = None,
    smoke_runner=None,
    e2e_runner=None,
    availability_fn=None,
) -> Dict[str, Any]:
    """Orchestrates benchmark profile execution, scoring, delta computation, and optional exports."""
    if profile not in VALID_PROFILES:
        raise ValueError(f"Unsupported profile: {profile}")

    from core.version import __version__

    t_all = time.monotonic()
    eff_base_url = base_url or resolve_default_base_url()
    eff_reports_dir = Path(reports_dir) if reports_dir is not None else (REPO_ROOT / "bench_reports")
    _smoke_fn = smoke_runner or (lambda: run_smoke_suite(base_url=eff_base_url))
    _avail_fn = availability_fn or (lambda p, u: evaluate_contour_availability(p, u))
    _e2e_fn = e2e_runner or run_e2e_profile

    stages: List[Dict[str, Any]] = []
    contour_statuses: Dict[str, str] = {}

    if profile == "smoke":
        sm = _smoke_fn()
        stages.append(sm)
        contour_statuses["smoke"] = sm["status"]
        agg_metrics = dict(sm)
    elif profile in E2E_PROFILES:
        avail_map = _avail_fn(profile, eff_base_url)
        st_res = _e2e_fn(profile, eff_base_url, avail_map[profile])
        stages.append(st_res)
        contour_statuses[profile] = st_res["status"]
        agg_metrics = dict(st_res)
    else:  # profile == "all"
        sm = _smoke_fn()
        stages.append(sm)
        contour_statuses["smoke"] = sm["status"]
        if sm["status"] != "PASS":
            # Fail-fast: never burn web/local quota if smoke failed
            for p_sub in E2E_PROFILES:
                contour_statuses[p_sub] = "SKIPPED"
                stages.append(
                    {
                        "profile": p_sub,
                        "status": "SKIPPED",
                        "reason": "fail-fast: smoke failed",
                        "elapsed_sec": 0.0,
                        "has_e2e": False,
                        "checks": [],
                        "calls_by_contour": {},
                        "total_calls": 0,
                        "tokens_saved": 0,
                        "errors": 0,
                        "cooldowns": 0,
                        "refusals": 0,
                        "watchdog_timeouts": 0,
                    }
                )
        else:
            avail_map = _avail_fn("all", eff_base_url)
            for p_sub in E2E_PROFILES:
                res_sub = _e2e_fn(p_sub, eff_base_url, avail_map[p_sub])
                stages.append(res_sub)
                contour_statuses[p_sub] = res_sub["status"]

        active_e2e = [s for s in stages if s.get("profile") in E2E_PROFILES and s.get("status") != "SKIPPED"]
        merged_calls: Dict[str, int] = {}
        for s in stages:
            for k, v in (s.get("calls_by_contour") or {}).items():
                merged_calls[k] = merged_calls.get(k, 0) + int(v)
        agg_metrics = {
            "version": sm.get("version") or __version__,
            "smoke_passed": sm.get("smoke_passed", 0),
            "smoke_total": sm.get("smoke_total", 0),
            "has_e2e": bool(active_e2e),
            "syntax_clean": all(s.get("syntax_clean", False) for s in active_e2e) if active_e2e else False,
            "broken_imports": sum(int(s.get("broken_imports", 0)) for s in active_e2e),
            "ide_rework_ok": all(s.get("ide_rework_ok", False) for s in active_e2e) if active_e2e else False,
            "decompose_modular": all(s.get("decompose_modular", False) for s in active_e2e) if active_e2e else False,
            "indentation_preserved": all(s.get("indentation_preserved", False) for s in active_e2e) if active_e2e else False,
            "extracted_files_populated": all(s.get("extracted_files_populated", False) for s in active_e2e) if active_e2e else False,
            "idle_visual_qc_count": sum(int(s.get("idle_visual_qc_count", 0)) for s in active_e2e),
            "idle_websearch_404_count": sum(int(s.get("idle_websearch_404_count", 0)) for s in active_e2e),
            "calls_by_contour": merged_calls,
            "total_calls": sum(merged_calls.values()),
            "target_calls": sum(TARGET_CALL_BUDGETS.get(s["profile"], 10) for s in active_e2e) if active_e2e else 0,
            "tokens_saved": max([int(s.get("tokens_saved", 0)) for s in stages] or [0]),
            "errors": sum(int(s.get("errors", 0)) for s in stages),
            "cooldowns": sum(int(s.get("cooldowns", 0)) for s in stages),
            "refusals": sum(int(s.get("refusals", 0)) for s in stages),
            "watchdog_timeouts": sum(int(s.get("watchdog_timeouts", 0)) for s in stages),
        }

    elapsed_total = round(time.monotonic() - t_all, 2)
    agg_metrics["elapsed_sec"] = elapsed_total
    score_info = compute_bench_score(agg_metrics, profile)
    prev_score = load_previous_profile_score(profile, eff_reports_dir)
    delta_str = compute_delta(score_info["score"], prev_score)

    any_fail = any(s.get("status") == "FAIL" for s in stages)
    all_skipped = all(s.get("status") == "SKIPPED" for s in stages)
    overall_status = "FAIL" if any_fail else ("SKIPPED" if all_skipped else "PASS")

    report: Dict[str, Any] = {
        "timestamp_human": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "version": str(agg_metrics.get("version") or __version__),
        "profile": profile,
        "status": overall_status,
        "score": score_info["score"],
        "delta": delta_str,
        "previous_score": prev_score,
        "elapsed_sec": elapsed_total,
        "contour_statuses": contour_statuses,
        "calls_by_contour": agg_metrics.get("calls_by_contour") or {},
        "total_calls": int(agg_metrics.get("total_calls", 0)),
        "tokens_saved": int(agg_metrics.get("tokens_saved", 0)),
        "errors": int(agg_metrics.get("errors", 0)),
        "cooldowns": int(agg_metrics.get("cooldowns", 0)),
        "refusals": int(agg_metrics.get("refusals", 0)),
        "watchdog_timeouts": int(agg_metrics.get("watchdog_timeouts", 0)),
        "score_breakdown": score_info["breakdown"],
        "stages": stages,
        "saved_json_path": None,
        "obsidian_log_path": None,
        "db_export": {"attempted": False, "ok": True, "warning": None},
    }

    if save_report:
        json_path = save_json_report(report, eff_reports_dir)
        hist_path = append_markdown_history(report, resolve_obsidian_history_path(obsidian_log))
        report["saved_json_path"] = str(json_path)
        report["obsidian_log_path"] = str(hist_path)

    if db_dsn:
        report["db_export"] = export_to_postgres_optional(report, db_dsn)

    return report


def format_console_summary(report: Dict[str, Any]) -> str:
    """Renders a clean ASCII/Unicode summary table for terminal display."""
    contours = report.get("contour_statuses") or {}
    contours_str = ", ".join(f"{k}={v}" for k, v in contours.items()) or report["status"]
    calls = report.get("calls_by_contour") or {}
    calls_str = ", ".join(f"{k}:{v}" for k, v in sorted(calls.items())) if calls else "0 (smoke)"

    lines = [
        "",
        "==================== ZCA BENCHMARK REPORT ====================",
        f"| Параметр         | Значение",
        "|------------------|----------------------------------------------",
        f"| Версия ZCA       | v{report['version']}",
        f"| Профиль          | {report['profile']}",
        f"| Статус           | {report['status']}",
        f"| Рейтинг (Score)  | {report['score']:.1f} / 100  (Delta: {report['delta']})",
        f"| Контуры          | {contours_str}",
        f"| Время            | {report['elapsed_sec']:.2f}s",
        f"| Вызовы (контуры) | {calls_str}",
        f"| tokens_saved     | {report['tokens_saved']}",
        f"| Ошибки/Кулдауны  | err={report['errors']} | cd={report['cooldowns']} | ref={report['refusals']} | wd={report['watchdog_timeouts']}",
        "==============================================================",
    ]
    for st in report.get("stages") or []:
        st_name = st.get("profile", "stage")
        st_status = st.get("status", "UNKNOWN")
        reason = f" ({st['reason']})" if st.get("reason") else ""
        lines.append(f"[{st_status}] {st_name}{reason} — {st.get('elapsed_sec', 0.0):.2f}s")
        for chk in st.get("checks") or []:
            mark = "OK" if chk["passed"] else "FAIL"
            det = f" :: {chk['detail']}" if chk.get("detail") else ""
            lines.append(f"  - [{mark}] {chk['name']}{det}")
    if report.get("saved_json_path"):
        lines.append(f"JSON отчёт: {report['saved_json_path']}")
    if report.get("obsidian_log_path"):
        lines.append(f"Markdown-история: {report['obsidian_log_path']}")
    db_info = report.get("db_export") or {}
    if db_info.get("warning"):
        lines.append(f"[WARN] {db_info['warning']}")
    elif db_info.get("attempted") and db_info.get("ok"):
        lines.append(f"БД ({db_info.get('driver', 'postgres')}): запись сохранена в zca_bench_runs.")
    return "\n".join(lines)


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="zero-copy-agent standalone benchmark harness")
    parser.add_argument("--profile", required=True, choices=VALID_PROFILES, help="Benchmark profile")
    parser.add_argument("--save-report", action="store_true", help="Save JSON report & append bench_history.md row")
    parser.add_argument("--obsidian-log", default=None, help="Path to Obsidian bench_history.md")
    parser.add_argument("--db-dsn", default=None, help="Optional PostgreSQL DSN for zca_bench_runs export")
    parser.add_argument("--base-url", default=None, help="Override ZCA HTTP base URL (default from user_settings.json)")
    args = parser.parse_args(argv)

    report = run_benchmark(
        profile=args.profile,
        save_report=bool(args.save_report),
        obsidian_log=args.obsidian_log,
        db_dsn=args.db_dsn,
        base_url=args.base_url,
    )
    print(format_console_summary(report))
    return 0 if report["status"] != "FAIL" else 1


if __name__ == "__main__":
    raise SystemExit(main())
