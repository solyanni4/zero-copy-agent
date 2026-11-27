"""
UI & Operations API router for zero-copy-agent Web Dashboard.
Provides endpoints for Config Healer, Model Discovery, DLP Sandbox,
Policy Toggles, Backup Logs, and Real-time System Status.
"""

import time
import os
import json
import asyncio
import logging
from typing import Dict, Any, List, Optional
from pydantic import BaseModel, Field
from fastapi import APIRouter, Request, HTTPException
from fastapi.responses import StreamingResponse

from core import __version__
from core.config import config, PoliciesConfig, RoleConfig, save_config
from core.storage import analytics
from core.healer import config_healer
from core.ide_setup import scan_all, configure_targets, history_manager, test_connection_async, print_config_snippet
from core.shield import shield, SessionVault
from core.registry import model_registry
from core.activity_tracker import activity_tracker
from core.mesh import mesh

logger = logging.getLogger("zcao.ui_api")

ui_router = APIRouter(prefix="/v1/ui", tags=["UI Operations"])

_START_TIME = time.time()

class PolicyUpdateRequest(BaseModel):
    dlp_enabled: Optional[bool] = None
    air_gapped: Optional[bool] = None
    compression_enabled: Optional[bool] = None
    mode: Optional[str] = None  # "auto" | "cascade" | "manual"
    breakpoint_enabled: Optional[bool] = None
    offloading_enabled: Optional[bool] = None
    max_rework_iterations: Optional[int] = None
    active_model: Optional[str] = None
    architect_model: Optional[str] = None
    executor_model: Optional[str] = None
    reviewer_model: Optional[str] = None


class OffloadingToggleRequest(BaseModel):
    enabled: bool


class BrowserAutolaunchRequest(BaseModel):
    enabled: bool


class OllamaAutolaunchRequest(BaseModel):
    enabled: bool

class DLPSandboxRequest(BaseModel):
    text: str = Field(..., description="Text or configuration code to sanitize")
    mask_keys: bool = Field(True, description="Mask API keys, tokens, and passwords")
    mask_ips: bool = Field(True, description="Mask local RFC1918 IP addresses")
    mask_hosts: bool = Field(True, description="Mask proprietary internal domains")

@ui_router.get("/status")
async def get_ui_system_status(request: Request):
    """Returns aggregated live server status, policies, hardware profile, and metrics for the Web UI."""
    from core.hardware import get_hardware_profile
    from dataclasses import asdict

    orchestrator = getattr(request.app.state, "orchestrator", None)

    # Fast cached hardware specs + live Ollama detection without blocking event loop
    hw_profile = await asyncio.to_thread(get_hardware_profile)
    hw = asdict(hw_profile)
    ollama_ok = hw.get("ollama_online", False)
    ollama_models = hw.get("ollama_models", [])

    savings = await asyncio.to_thread(analytics.get_summary)

    offloading_on = bool(
        getattr(orchestrator, "offloading_enabled", getattr(getattr(config, "policies", None), "offloading_enabled", False))
        if orchestrator
        else getattr(getattr(config, "policies", None), "offloading_enabled", False)
    )

    policies = {
        "dlp_enabled": getattr(orchestrator, "dlp_enabled", True) if orchestrator else True,
        "air_gapped": getattr(orchestrator, "air_gapped", False) if orchestrator else False,
        "compression_enabled": getattr(orchestrator, "compression_enabled", True) if orchestrator else True,
        "mode": getattr(orchestrator, "mode", getattr(config.cascade, "mode", "auto")) if orchestrator else getattr(config.cascade, "mode", "auto"),
        "breakpoint_enabled": getattr(orchestrator, "breakpoint_enabled", False) if orchestrator else False,
        "offloading_enabled": offloading_on,
        "max_rework_iterations": getattr(orchestrator, "max_rework_iterations", getattr(config.cascade, "max_rework_iterations", 2)) if orchestrator else getattr(config.cascade, "max_rework_iterations", 2),
        "active_model": getattr(orchestrator, "active_model", "cascade:architect") if orchestrator else "cascade:architect",
        "architect_model": getattr(orchestrator, "architect_model", getattr(config.cascade, "architect_model", "gemini-4-neon")) if orchestrator else getattr(config.cascade, "architect_model", "gemini-4-neon"),
        "executor_model": getattr(orchestrator, "executor_model", getattr(config.cascade, "coder_model", "qwen2.5-coder:14b")) if orchestrator else getattr(config.cascade, "coder_model", "qwen2.5-coder:14b"),
        "reviewer_model": getattr(orchestrator, "reviewer_model", getattr(config.cascade, "auditor_model", "gemini-4-neon")) if orchestrator else getattr(config.cascade, "auditor_model", "gemini-4-neon")
    }

    from core.config import get_data_dir
    from core.browser_launcher import browser_launcher
    from core.ollama_launcher import ollama_launcher
    auto_launch_browser = bool(getattr(getattr(config, "browser", None), "auto_launch_browser", True))
    detected_browser = browser_launcher.get_status_dict()
    bridge_cb = getattr(browser_launcher, "_bridge_check_cb", None)
    bridge_connected = bool(bridge_cb()) if callable(bridge_cb) else False
    cdp_ready = bool(browser_launcher.is_running() or browser_launcher.has_existing_profile() is not None)
    auto_launch_ollama = bool(getattr(getattr(config, "policies", None), "auto_launch_ollama", True))
    ollama_launcher_info = ollama_launcher.get_status_dict()

    return {
        "status": "ok",
        "gateway_status": "online",
        "version": __version__,
        "uptime_seconds": int(time.time() - _START_TIME),
        "port": config.server.port,
        "host": config.server.host,
        "data_dir": str(get_data_dir()),
        "default_model": config.models.default,
        "offloading_enabled": offloading_on,
        "auto_launch_browser": auto_launch_browser,
        "bridge_connected": bridge_connected,
        "cdp_ready": cdp_ready,
        "detected_browser": detected_browser,
        "auto_launch_ollama": auto_launch_ollama,
        "ollama_launcher": ollama_launcher_info,
        "hardware": hw,
        "ollama": {
            "online": ollama_ok,
            "models": ollama_models
        },
        "savings": savings,
        "policies": policies,
        "quotas": mesh.get_quota_snapshot(),
        "bridge_usage": mesh.get_bridge_usage(),
        "activity": activity_tracker.get_state(),
        "recent_activity": activity_tracker.get_recent_events(limit=30),
    }

@ui_router.post("/quotas/reset-zero")
async def reset_zero_quotas_endpoint(request: Request):
    """Resets all 0/0 Free Tier (zero_quota) model flags and refreshes model catalog."""
    reset_count = mesh.reset_zero_quotas()
    orchestrator = getattr(request.app.state, "orchestrator", None)
    try:
        await model_registry.get_models(
            force_refresh=True,
            mesh=mesh,
            ollama_driver=getattr(orchestrator, "ollama", None) if orchestrator else None,
            browser_engine=getattr(orchestrator, "browser_engine", None) if orchestrator else None,
            aliases=getattr(orchestrator, "aliases", None) if orchestrator else None,
        )
    except Exception:
        pass
    return {
        "status": "ok",
        "reset_count": reset_count,
        "quotas": mesh.get_quota_snapshot(),
    }

@ui_router.get("/activity")
async def get_activity_feed(limit: int = 50):
    """Returns real-time active model state and recent activity log events."""
    return {
        "status": "ok",
        "live": activity_tracker.get_state(),
        "events": activity_tracker.get_recent_events(limit=limit),
    }

@ui_router.post("/activity/clear")
async def clear_activity_feed():
    """Clears in-memory activity feed events."""
    activity_tracker.clear()
    return {"status": "ok", "live": activity_tracker.get_state()}

@ui_router.get("/activity/stream")
async def stream_activity_feed(request: Request):
    """Server-Sent Events stream pushing real-time active indicator & activity feed events."""
    sub = activity_tracker.subscribe()
    queue, _ = sub

    async def event_generator():
        try:
            snapshot = {
                "type": "snapshot",
                "live": activity_tracker.get_state(),
                "events": activity_tracker.get_recent_events(limit=50),
            }
            yield f"event: snapshot\ndata: {json.dumps(snapshot, ensure_ascii=False)}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15.0)
                    yield f"event: activity\ndata: {json.dumps(payload, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    yield ": keep-alive\n\n"
        except asyncio.CancelledError:
            return
        finally:
            activity_tracker.unsubscribe(sub)

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )

@ui_router.post("/policies")
async def update_ui_policies(request: Request, body: PolicyUpdateRequest):
    """Updates operational policies (DLP, Air-Gap, Compression, Cascade iterations) and persists them to config.yaml."""
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if not orchestrator:
        raise HTTPException(status_code=500, detail="Orchestrator instance is not attached to application state")

    if getattr(config, "policies", None) is None:
        config.policies = PoliciesConfig()

    if body.dlp_enabled is not None:
        orchestrator.dlp_enabled = body.dlp_enabled
        config.policies.dlp_enabled = body.dlp_enabled
    if body.air_gapped is not None:
        orchestrator.air_gapped = body.air_gapped
        config.policies.air_gapped = body.air_gapped
    if body.compression_enabled is not None:
        orchestrator.compression_enabled = body.compression_enabled
        config.policies.compression_enabled = body.compression_enabled
    if body.mode is not None:
        orchestrator.mode = body.mode
        config.policies.mode = body.mode
        if getattr(config, "cascade", None) is not None:
            config.cascade.mode = body.mode
    if body.breakpoint_enabled is not None:
        orchestrator.breakpoint_enabled = body.breakpoint_enabled
        config.policies.breakpoint_enabled = body.breakpoint_enabled
    if body.offloading_enabled is not None:
        orchestrator.offloading_enabled = body.offloading_enabled
        config.policies.offloading_enabled = body.offloading_enabled
    if body.max_rework_iterations is not None:
        clamped = max(0, min(5, body.max_rework_iterations))
        orchestrator.max_rework_iterations = clamped
        config.policies.max_rework_iterations = clamped
        if getattr(config, "cascade", None) is not None:
            config.cascade.max_rework_iterations = clamped
    if body.active_model is not None:
        orchestrator.active_model = body.active_model
        config.policies.active_model = body.active_model
    if body.architect_model is not None:
        orchestrator.architect_model = body.architect_model
        config.policies.architect_model = body.architect_model
        if getattr(config, "cascade", None) is not None:
            config.cascade.architect_model = body.architect_model
            if config.cascade.planner is not None:
                config.cascade.planner.primary = body.architect_model
            else:
                config.cascade.planner = RoleConfig(primary=body.architect_model)
    if body.executor_model is not None:
        orchestrator.executor_model = body.executor_model
        config.policies.executor_model = body.executor_model
        if getattr(config, "cascade", None) is not None:
            config.cascade.executor_model = body.executor_model
            config.cascade.coder_model = body.executor_model
            if config.cascade.coder is not None:
                config.cascade.coder.primary = body.executor_model
            else:
                config.cascade.coder = RoleConfig(primary=body.executor_model)
    if body.reviewer_model is not None:
        orchestrator.reviewer_model = body.reviewer_model
        config.policies.reviewer_model = body.reviewer_model
        if getattr(config, "cascade", None) is not None:
            config.cascade.reviewer_model = body.reviewer_model
            config.cascade.auditor_model = body.reviewer_model
            if config.cascade.reviewer is not None:
                config.cascade.reviewer.primary = body.reviewer_model
            else:
                config.cascade.reviewer = RoleConfig(primary=body.reviewer_model)

    persisted = await asyncio.to_thread(save_config, config)

    return {
        "status": "ok",
        "persisted": persisted,
        "policies": {
            "dlp_enabled": orchestrator.dlp_enabled,
            "air_gapped": orchestrator.air_gapped,
            "compression_enabled": orchestrator.compression_enabled,
            "mode": orchestrator.mode,
            "breakpoint_enabled": orchestrator.breakpoint_enabled,
            "offloading_enabled": getattr(orchestrator, "offloading_enabled", False),
            "max_rework_iterations": orchestrator.max_rework_iterations,
            "active_model": orchestrator.active_model,
            "architect_model": orchestrator.architect_model,
            "executor_model": orchestrator.executor_model,
            "reviewer_model": orchestrator.reviewer_model
        }
    }


@ui_router.post("/offloading")
async def toggle_ui_offloading(request: Request, body: OffloadingToggleRequest):
    """Toggles MCP Offloading (IDE limit saver) and persists the flag to config.yaml."""
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if getattr(config, "policies", None) is None:
        config.policies = PoliciesConfig()

    enabled = bool(body.enabled)
    config.policies.offloading_enabled = enabled
    if orchestrator is not None:
        orchestrator.offloading_enabled = enabled

    persisted = await asyncio.to_thread(save_config, config)
    return {
        "status": "ok",
        "offloading_enabled": enabled,
        "persisted": persisted,
    }


@ui_router.post("/browser-autolaunch")
async def toggle_browser_autolaunch(body: BrowserAutolaunchRequest):
    """Toggles automatic background browser launch for Browser Bridge and persists to config.yaml."""
    enabled = bool(body.enabled)
    if getattr(config, "browser", None) is not None:
        config.browser.auto_launch_browser = enabled
    persisted = await asyncio.to_thread(save_config, config)
    return {
        "status": "ok",
        "auto_launch_browser": enabled,
        "persisted": persisted,
    }


@ui_router.post("/ollama-autolaunch")
async def toggle_ollama_autolaunch(body: OllamaAutolaunchRequest):
    """Toggles automatic background Ollama server launch and persists to config.yaml."""
    enabled = bool(body.enabled)
    if getattr(config, "policies", None) is None:
        config.policies = PoliciesConfig()
    config.policies.auto_launch_ollama = enabled
    persisted = await asyncio.to_thread(save_config, config)
    return {
        "status": "ok",
        "auto_launch_ollama": enabled,
        "persisted": persisted,
    }

@ui_router.post("/healer/run")
async def run_config_healer():
    """Runs self-healing on subscriptions.yaml, fixes deprecated models and repairs schema."""
    cfg, mods = await asyncio.to_thread(config_healer.load_or_create)
    return {
        "status": "ok",
        "healed": len(mods) > 0,
        "modifications": mods,
        "schema_version": cfg.schema_version,
        "accounts_count": len(cfg.accounts)
    }

@ui_router.post("/discovery")
async def trigger_model_discovery(request: Request):
    """Forces catalog rediscovery from Ollama and web sessions."""
    orchestrator = getattr(request.app.state, "orchestrator", None)
    if not orchestrator:
        raise HTTPException(status_code=500, detail="Orchestrator instance is not attached")

    models = await orchestrator.discover_models(force=True, include_inactive=True)
    raw_list = [
        m.model_dump() if hasattr(m, "model_dump") else (m.dict() if hasattr(m, "dict") else m)
        for m in models
    ]
    return {
        "status": "ok",
        "count": len(models),
        "models": raw_list
    }

@ui_router.post("/dlp/test")
async def test_dlp_sandbox(body: DLPSandboxRequest):
    """Sanitizes text via DLPShield and returns tokens mapping for UI split-view sandbox."""
    req_id = f"sandbox_{int(time.time() * 1000)}"
    clean_text, vault = shield.sanitize(
        body.text,
        req_id=req_id,
        mask_keys=body.mask_keys,
        mask_ips=body.mask_ips,
        mask_hosts=body.mask_hosts
    )

    mappings = []
    for token, original in vault.mappings.items():
        mappings.append({
            "token": token,
            "original": original,
            "type": vault.secret_types.get(token, "SECRET")
        })

    return {
        "status": "ok",
        "original": body.text,
        "sanitized": clean_text,
        "detected_count": vault.detected_count,
        "total_masked": vault.detected_count,
        "mappings": mappings
    }

@ui_router.get("/dlp/logs")
async def get_dlp_audit_logs(limit: int = 40):
    """Returns recent DLP masking events from the SQLite WAL store."""
    events = await asyncio.to_thread(analytics.get_recent_events, limit * 2)
    dlp_events = [
        e for e in events
        if e.get("stage") in ("dlp_sanitized", "dlp_restored", "air_gap_blocked", "airgap_blocked")
    ][:limit]
    return {
        "status": "ok",
        "logs": dlp_events
    }

@ui_router.get("/backups")
async def get_ide_backups():
    """Returns backup records created during IDE integrations."""
    history = await asyncio.to_thread(history_manager.load_history)
    # Sort descending by timestamp
    sorted_history = sorted(history, key=lambda x: x.get("timestamp", ""), reverse=True)
    return {
        "status": "ok",
        "backups": sorted_history
    }

@ui_router.get("/history")
async def get_system_history(limit: int = 50):
    """Returns recent request completions from SQLite WAL analytics."""
    records = await asyncio.to_thread(analytics.get_recent, limit)
    return {
        "status": "ok",
        "history": records
    }

@ui_router.get("/updates/check")
async def check_for_updates():
    """Checks GitHub releases for latest version."""
    import asyncio
    from core.updater import check_github_updates
    return await asyncio.to_thread(check_github_updates)
