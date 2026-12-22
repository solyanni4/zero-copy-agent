"""
UI & Operations API router for zero-copy-agent Web Dashboard.
Provides endpoints for Config Healer, Model Discovery, DLP Sandbox,
Policy Toggles, Backup Logs, and Real-time System Status.
"""

import time
import os
import json
import uuid
import asyncio
import logging
from pathlib import Path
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


class LocalLLMToggleRequest(BaseModel):
    enabled: bool


class LocalLLMProfileRequest(BaseModel):
    profile: str
    eco_num_ctx: Optional[int] = None


class ServerSettingsUpdateRequest(BaseModel):
    server_port: Optional[int] = None
    local_llm_enabled: Optional[bool] = None
    local_llm_profile: Optional[str] = None
    local_llm_eco_num_ctx: Optional[int] = None
    auto_launch_ollama: Optional[bool] = None
    auto_launch_browser: Optional[bool] = None
    logging_enabled: Optional[bool] = None
    logging_level: Optional[str] = None
    web_sessions_jsonl_enabled: Optional[bool] = None
    log_full_sessions: Optional[bool] = None
    antigravity_enabled: Optional[bool] = None
    ide_auto_connect_policy: Optional[str] = None


class AntigravityToggleRequest(BaseModel):
    enabled: bool


class IdeSettingsUpdateRequest(BaseModel):
    antigravity_enabled: Optional[bool] = None
    auto_connect_policy: Optional[str] = None
    enabled_ides: Optional[Dict[str, bool]] = None


class OrchestrationStepPayload(BaseModel):
    contour: str = "google:gemini-web"
    model: str
    enabled: bool = True


class OrchestrationModeUpdateRequest(BaseModel):
    mode: Optional[str] = None
    manual_chain: Optional[List[OrchestrationStepPayload]] = None
    role_overrides: Optional[Dict[str, str]] = None
    on_step_failure: Optional[str] = None
    max_ide_reworks: Optional[int] = None


class OrchestrationPresetRequest(BaseModel):
    name: str
    steps: List[OrchestrationStepPayload] = Field(default_factory=list)
    role_overrides: Dict[str, str] = Field(default_factory=dict)
    on_step_failure: str = "next"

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

    from core.config import (
        DEFAULT_ECO_NUM_CTX,
        get_data_dir,
        is_ide_enabled,
        normalize_ide_auto_connect_policy,
        normalize_local_llm_eco_num_ctx,
        normalize_local_llm_profile,
        normalize_logging_level,
        normalize_orchestration_mode,
    )
    from core.browser_launcher import browser_launcher
    from core.ollama_launcher import ollama_launcher
    from core.mcp_server import get_active_jobs_count
    from core.log_collector import fetch_ollama_runtime_status, get_logging_settings

    local_llm_enabled = bool(
        getattr(getattr(config, "execution", None), "local_llm_enabled", True)
        and getattr(getattr(config, "policies", None), "local_llm_enabled", True)
    )
    local_llm_profile = normalize_local_llm_profile(
        getattr(getattr(config, "execution", None), "local_llm_profile", None)
        or getattr(getattr(config, "policies", None), "local_llm_profile", "auto")
    )
    local_llm_eco_num_ctx = normalize_local_llm_eco_num_ctx(
        getattr(getattr(config, "execution", None), "local_llm_eco_num_ctx", None)
        if getattr(getattr(config, "execution", None), "local_llm_eco_num_ctx", None) is not None
        else getattr(getattr(config, "policies", None), "local_llm_eco_num_ctx", DEFAULT_ECO_NUM_CTX)
    )
    if not local_llm_enabled:
        ollama_ok = False
        ollama_models = []

    auto_launch_browser = bool(getattr(getattr(config, "browser", None), "auto_launch_browser", True))
    detected_browser = browser_launcher.get_status_dict()
    bridge_cb = getattr(browser_launcher, "_bridge_check_cb", None)
    bridge_connected = bool(bridge_cb()) if callable(bridge_cb) else False
    cdp_ready = bool(browser_launcher.is_running() or browser_launcher.has_existing_profile() is not None)
    auto_launch_ollama = bool(getattr(getattr(config, "policies", None), "auto_launch_ollama", False))
    exec_prof = str(getattr(getattr(getattr(config, "execution", None), "profile", None), "value", getattr(getattr(config, "execution", None), "profile", "web_only"))).lower()
    if (exec_prof == "web_only" and not getattr(getattr(config, "policies", None), "auto_launch_ollama", False)) or not local_llm_enabled:
        auto_launch_ollama = False
    ollama_launcher_info = ollama_launcher.get_status_dict()
    if not local_llm_enabled:
        ollama_launcher_info["status"] = "disabled_by_user"
        local_llm_status = "disabled_by_user"
    elif ollama_ok:
        local_llm_status = "online"
    elif not ollama_launcher_info.get("installed"):
        local_llm_status = "not_installed"
    else:
        local_llm_status = "offline"

    ollama_runtime: Dict[str, Any] = {}
    if local_llm_enabled and ollama_ok:
        try:
            ollama_base = getattr(getattr(orchestrator, "ollama", None), "base_url", None) or "http://127.0.0.1:11434"
            ollama_runtime = await asyncio.wait_for(
                fetch_ollama_runtime_status(base_url=ollama_base),
                timeout=2.0,
            )
        except Exception:
            ollama_runtime = {}
    last_placement = getattr(getattr(orchestrator, "ollama", None), "last_placement_info", None)
    runtime_loaded = ollama_runtime.get("loaded_models") or []
    eff_placement = ollama_runtime.get("placement") or last_placement
    eff_hint = ollama_runtime.get("placement_hint") or (eff_placement.get("hint") if isinstance(eff_placement, dict) else None)
    mem_arch = ollama_runtime.get("memory_architecture")
    if mem_arch is None:
        from core.drivers.ollama import detect_memory_architecture
        mem_arch = detect_memory_architecture()

    desktop_app = getattr(request.app.state, "desktop_app", None)
    active_port = int(getattr(desktop_app, "port", config.server.port) or config.server.port or 8000)
    configured_port = int(getattr(config.server, "port", active_port) or active_port)
    restart_required = bool(configured_port != active_port)
    log_state = get_logging_settings()
    log_cfg = getattr(config, "logging", None)
    logging_enabled = bool(getattr(log_cfg, "enabled", log_state.get("enabled", True)))
    logging_level = normalize_logging_level(getattr(log_cfg, "level", log_state.get("level", "INFO")))

    orch_cfg = getattr(config, "orchestration", None)
    orch_mode = normalize_orchestration_mode(getattr(orch_cfg, "mode", "auto"))

    ide_cfg = getattr(config, "ide_integrations", None)
    antigravity_enabled = is_ide_enabled("antigravity", config)
    ide_policy = normalize_ide_auto_connect_policy(getattr(ide_cfg, "auto_connect_policy", "allowed_only"))

    return {
        "status": "ok",
        "gateway_status": "online",
        "version": __version__,
        "uptime_seconds": int(time.time() - _START_TIME),
        "port": active_port,
        "active_port": active_port,
        "configured_port": configured_port,
        "restart_required": restart_required,
        "host": config.server.host,
        "data_dir": str(get_data_dir()),
        "default_model": config.models.default,
        "offloading_enabled": offloading_on,
        "auto_launch_browser": auto_launch_browser,
        "bridge_connected": bridge_connected,
        "cdp_ready": cdp_ready,
        "detected_browser": detected_browser,
        "auto_launch_ollama": auto_launch_ollama,
        "local_llm_enabled": local_llm_enabled,
        "local_llm_status": local_llm_status,
        "local_llm_profile": local_llm_profile,
        "local_llm_eco_num_ctx": local_llm_eco_num_ctx,
        "ollama_launcher": ollama_launcher_info,
        "antigravity_enabled": antigravity_enabled,
        "antigravity_status": "enabled" if antigravity_enabled else "disabled_by_user",
        "ide_auto_connect_policy": ide_policy,
        "ide_integrations": {
            "antigravity_enabled": antigravity_enabled,
            "auto_connect_policy": ide_policy,
            "enabled_ides": dict(getattr(ide_cfg, "enabled_ides", None) or {"antigravity": antigravity_enabled}),
        },
        "orchestration": {
            "mode": orch_mode,
            "on_step_failure": getattr(orch_cfg, "on_step_failure", "next") if orch_cfg else "next",
            "active_preset": getattr(orch_cfg, "active_preset", None) if orch_cfg else None,
            "max_ide_reworks": int(getattr(orch_cfg, "max_ide_reworks", 2) or 2) if orch_cfg else 2,
            "manual_chain": [
                s.model_dump() if hasattr(s, "model_dump") else s.dict()
                for s in (getattr(orch_cfg, "manual_chain", None) or [])
            ],
            "role_overrides": dict(getattr(orch_cfg, "role_overrides", None) or {}),
        },
        "logging": {
            "enabled": logging_enabled,
            "level": logging_level,
            "web_sessions_jsonl_enabled": bool(getattr(getattr(config, "execution", None), "web_sessions_jsonl_enabled", False)),
            "log_full_sessions": bool(getattr(getattr(config, "execution", None), "log_full_sessions", False)),
        },
        "hardware": hw,
        "ollama": {
            "online": ollama_ok,
            "models": ollama_models,
            "loaded_models": runtime_loaded,
            "disabled_by_user": not local_llm_enabled,
            "status": local_llm_status,
            "profile": local_llm_profile,
            "eco_num_ctx": local_llm_eco_num_ctx,
            "placement": eff_placement,
            "last_placement": last_placement,
            "placement_hint": eff_hint,
            "memory_architecture": mem_arch,
        },
        "savings": savings,
        "policies": policies,
        "quotas": mesh.get_quota_snapshot(),
        "channel_health": mesh.get_channel_health_snapshot() if hasattr(mesh, "get_channel_health_snapshot") else {},
        "channel_cooldowns": mesh.get_channel_cooldowns() if hasattr(mesh, "get_channel_cooldowns") else {},
        "bridge_usage": mesh.get_bridge_usage(),
        "activity": activity_tracker.get_state(),
        "active_jobs": get_active_jobs_count(),
        "ide_fallback_notice": activity_tracker.get_ide_fallback_notice(),
        "recent_activity": activity_tracker.get_recent_events(limit=30),
    }

@ui_router.post("/stop")
async def stop_active_execution_endpoint():
    """Cancels active background MCP/pipeline jobs and resets live activity state."""
    from core.mcp_server import cancel_all_active_jobs

    res = cancel_all_active_jobs("Остановлено пользователем через UI")
    stopped_reqs = activity_tracker.stop_all_active("Остановлено пользователем")
    return {
        "ok": True,
        "status": "stopped",
        "cancelled_pipelines": res.get("cancelled_pipelines", 0),
        "cancelled_cascades": res.get("cancelled_cascades", 0),
        "stopped_requests": stopped_reqs,
    }


@ui_router.post("/fallback-notice/clear")
async def clear_ide_fallback_notice_endpoint():
    """Dismisses the active IDE fallback banner in the dashboard."""
    activity_tracker.clear_ide_fallback_notice()
    return {"ok": True}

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
    """Clears stored activity feed events from memory and disk."""
    activity_tracker.clear()
    return {
        "status": "ok",
        "live": activity_tracker.get_state(),
        "cleared_disk": bool(activity_tracker.storage_path),
    }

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
        from core.config import OrchestrationConfig, normalize_orchestration_mode
        norm_mode = normalize_orchestration_mode(body.mode)
        orchestrator.mode = body.mode
        config.policies.mode = body.mode
        if getattr(config, "cascade", None) is not None:
            config.cascade.mode = body.mode
        if getattr(config, "orchestration", None) is None:
            config.orchestration = OrchestrationConfig()
        config.orchestration.mode = norm_mode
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


@ui_router.post("/local-llm/toggle")
async def toggle_local_llm(request: Request, body: LocalLLMToggleRequest):
    """Explicitly enables or disables local LLM (local:ollama) usage and persists to Data Dir."""
    from core.config import ExecutionProfile
    from core.ollama_launcher import ollama_launcher

    enabled = bool(body.enabled)
    if getattr(config, "policies", None) is None:
        config.policies = PoliciesConfig()
    config.policies.local_llm_enabled = enabled
    config.execution.local_llm_enabled = enabled
    if not enabled:
        ollama_launcher.last_status = "disabled_by_user"
    else:
        prof_val = str(getattr(getattr(config.execution, "profile", ""), "value", getattr(config.execution, "profile", ""))).lower()
        if prof_val == "web_only":
            config.execution.profile = ExecutionProfile.HYBRID
            config.execution.explicit_web_only = False

    persisted = await asyncio.to_thread(save_config, config)
    return {
        "ok": True,
        "status": "ok",
        "local_llm_enabled": enabled,
        "local_llm_status": "enabled" if enabled else "disabled_by_user",
        "persisted": persisted,
    }


@ui_router.post("/local-llm/profile")
async def update_local_llm_profile(request: Request, body: LocalLLMProfileRequest):
    """Updates local LLM resource profile (auto / eco / performance) and persists to Data Dir."""
    from core.config import (
        DEFAULT_ECO_NUM_CTX,
        VALID_LOCAL_LLM_PROFILES,
        normalize_local_llm_eco_num_ctx,
        normalize_local_llm_profile,
    )

    raw_prof = str(body.profile or "").strip().lower()
    if raw_prof not in VALID_LOCAL_LLM_PROFILES:
        return {
            "ok": False,
            "status": "error",
            "error": f"Недопустимый профиль '{body.profile}'. Выберите auto, eco или performance.",
        }

    if getattr(config, "policies", None) is None:
        config.policies = PoliciesConfig()
    norm_prof = normalize_local_llm_profile(raw_prof)
    config.execution.local_llm_profile = norm_prof
    config.policies.local_llm_profile = norm_prof

    if body.eco_num_ctx is not None:
        eco_ctx = normalize_local_llm_eco_num_ctx(body.eco_num_ctx)
        config.execution.local_llm_eco_num_ctx = eco_ctx
        config.policies.local_llm_eco_num_ctx = eco_ctx
    else:
        eco_ctx = normalize_local_llm_eco_num_ctx(
            getattr(config.execution, "local_llm_eco_num_ctx", DEFAULT_ECO_NUM_CTX)
        )

    persisted = await asyncio.to_thread(save_config, config)
    return {
        "ok": True,
        "status": "ok",
        "local_llm_profile": norm_prof,
        "local_llm_eco_num_ctx": eco_ctx,
        "persisted": persisted,
    }


@ui_router.get("/pipeline/live")
async def get_live_pipeline_summary(workspace_dir: Optional[str] = None, max_diff_chars: int = 4000):
    """Read-only HTTP bridge returning compact pipeline status, recent model Q&A & optional diff for Dashboard."""
    from core.mcp_server import build_zca_status_summary
    from core.browser_session import web_session_inspector

    summary = build_zca_status_summary()
    diff_info: Optional[Dict[str, Any]] = None
    if workspace_dir and str(workspace_dir).strip():
        from core.agent_bus import build_compact_workspace_diff
        diff_info = await asyncio.to_thread(
            build_compact_workspace_diff,
            str(workspace_dir).strip(),
            max_chars=max(500, min(12000, int(max_diff_chars or 4000))),
        )
    recent_exchanges: List[Dict[str, Any]] = []
    try:
        for item in web_session_inspector.list_previews(limit=8):
            rid = item.get("request_id") or ""
            detail = web_session_inspector.get_detail(rid) if rid else None
            p_txt = (detail.get("prompt_text") if detail else None) or item.get("prompt_preview") or ""
            r_txt = (detail.get("response_text") if detail else None) or item.get("response_preview") or ""
            recent_exchanges.append({
                "request_id": rid,
                "timestamp": item.get("timestamp"),
                "channel": item.get("channel") or item.get("contour") or "",
                "model": item.get("model") or "",
                "stage": item.get("stage") or "",
                "status": item.get("status") or "",
                "duration_ms": item.get("duration_ms") or 0,
                "prompt_chars": item.get("prompt_chars") or len(p_txt),
                "response_chars": item.get("response_chars") or len(r_txt),
                "prompt_snippet": str(p_txt)[:4000],
                "response_snippet": str(r_txt)[:4000],
                "extracted_files": list(item.get("extracted_files") or []),
                "error": item.get("error"),
            })
    except Exception:
        recent_exchanges = []
    return {
        "ok": True,
        **summary,
        "recent_exchanges": recent_exchanges,
        "diff": diff_info,
    }


@ui_router.get("/models/catalog")
async def get_models_catalog_info():
    """Returns current merged metadata catalog and CDP-discovered web models snapshot."""
    from core.model_catalog import get_discovered_web_models_snapshot, load_effective_catalog

    snap = get_discovered_web_models_snapshot()
    cat = load_effective_catalog()
    return {
        "ok": True,
        "catalog_source": cat.get("source", "bundled"),
        "catalog_updated_at": cat.get("updated_at"),
        "catalog_models": cat.get("models") or {},
        "blocked_paid_models": cat.get("blocked_paid_models") or [],
        "deprecated_models": cat.get("deprecated_models") or {},
        "discovered_web": snap,
    }


@ui_router.post("/models/catalog/refresh")
async def refresh_models_catalog_endpoint(request: Request):
    """Fetches remote hot-patch models_catalog.json into Data Dir cache without rebuilding .exe."""
    from core.model_catalog import refresh_remote_models_catalog

    url_override: Optional[str] = None
    try:
        body = await request.json()
        if isinstance(body, dict) and body.get("url"):
            url_override = str(body["url"]).strip()
    except Exception:
        pass
    res = await refresh_remote_models_catalog(url=url_override)
    return res


@ui_router.post("/models/discover-web")
async def discover_web_models_endpoint(request: Request):
    """
    Triggers on-demand CDP web-session model discovery (gemini-web / aistudio-web),
    optionally refreshes remote models_catalog.json metadata, persists to Data Dir,
    and refreshes ModelRegistry snapshot without overwriting QuotaMesh cooldowns.
    """
    from core.browser_session import engine as browser_engine
    from core.model_catalog import get_discovered_web_models_snapshot, refresh_remote_models_catalog

    refresh_catalog = True
    account_id: Optional[str] = None
    providers: Optional[List[str]] = None
    try:
        body = await request.json()
        if isinstance(body, dict):
            if "refresh_catalog" in body:
                refresh_catalog = bool(body["refresh_catalog"])
            if body.get("account_id"):
                account_id = str(body["account_id"]).strip()
            if isinstance(body.get("providers"), list) and body["providers"]:
                providers = [str(p).strip() for p in body["providers"] if str(p).strip()]
    except Exception:
        pass

    catalog_res: Optional[Dict[str, Any]] = None
    if refresh_catalog:
        catalog_res = await refresh_remote_models_catalog()

    disc_res = await browser_engine.discover_web_models(
        providers=providers,
        account_id=account_id,
    )
    try:
        await model_registry.get_models(
            include_inactive=False,
            browser_engine=browser_engine,
            force_refresh=True,
        )
    except Exception as reg_exc:
        logger.debug(f"[UI API] ModelRegistry refresh note after web discovery: {reg_exc}")

    snap = get_discovered_web_models_snapshot()
    return {
        "ok": bool(disc_res.get("ok") or (catalog_res and catalog_res.get("ok")) or snap.get("models")),
        "discovered": disc_res.get("discovered") or [],
        "channels": disc_res.get("channels") or {},
        "errors": disc_res.get("errors") or [],
        "catalog": catalog_res,
        "snapshot": snap,
    }


@ui_router.get("/local-llm/placement")
async def get_local_llm_placement(request: Request):
    """Returns live Ollama /api/ps VRAM vs CPU/RAM placement diagnostics without blocking event loop."""
    from core.log_collector import fetch_ollama_runtime_status

    orchestrator = getattr(request.app.state, "orchestrator", None)
    ollama_drv = getattr(orchestrator, "ollama", None)
    ollama_base = getattr(ollama_drv, "base_url", None) or "http://127.0.0.1:11434"
    try:
        runtime = await asyncio.wait_for(fetch_ollama_runtime_status(base_url=ollama_base), timeout=2.5)
    except Exception as exc:
        return {
            "ok": False,
            "status": "error",
            "error": str(exc),
            "online": False,
            "loaded_models": [],
            "placement": getattr(ollama_drv, "last_placement_info", None),
        }
    return {
        "ok": True,
        "status": "ok",
        **runtime,
        "last_placement": getattr(ollama_drv, "last_placement_info", None),
    }


_ollama_install_task: Optional[asyncio.Task] = None


@ui_router.post("/local-llm/install")
async def install_local_llm_service():
    """Safely installs local Ollama service (streaming setup with winget fallback) and returns final result."""
    from core.ollama_launcher import ollama_launcher
    result = await ollama_launcher.install_ollama(timeout=300.0)
    return result


@ui_router.post("/local-llm/install/start")
async def start_local_llm_install():
    """Starts Ollama download/installation in the background so UI can poll live progress immediately."""
    global _ollama_install_task
    from core.ollama_launcher import ollama_launcher

    if _ollama_install_task is not None and not _ollama_install_task.done():
        st = ollama_launcher.get_install_status()
        return {**st, "install_ok": st.get("ok"), "ok": True, "started": False}

    ollama_launcher._install_cancel_requested = False
    ollama_launcher._update_install_state(
        active=True,
        done=False,
        ok=None,
        status="checking",
        stage="checking",
        percent=2.0,
        downloaded_bytes=0,
        total_bytes=0,
        speed_mb_s=0.0,
        detail="Запуск загрузки и установки Ollama...",
        error=None,
    )
    _ollama_install_task = asyncio.create_task(ollama_launcher.install_ollama(timeout=300.0))
    st = ollama_launcher.get_install_status()
    return {**st, "install_ok": st.get("ok"), "ok": True, "started": True}


@ui_router.get("/local-llm/install/status")
async def get_local_llm_install_status():
    """Returns live Ollama download/install progress for the UI."""
    from core.ollama_launcher import ollama_launcher
    st = ollama_launcher.get_install_status()
    return {**st, "install_ok": st.get("ok"), "ok": True}


@ui_router.post("/local-llm/install/cancel")
async def cancel_local_llm_install():
    """Cancels an active background Ollama installation."""
    global _ollama_install_task
    from core.ollama_launcher import ollama_launcher

    status = ollama_launcher.cancel_install()
    if _ollama_install_task is not None and not _ollama_install_task.done():
        _ollama_install_task.cancel()
    return {**status, "install_ok": status.get("ok"), "ok": True}


@ui_router.post("/antigravity/toggle")
async def toggle_antigravity_connection(body: AntigravityToggleRequest):
    """Explicitly enables or disables Antigravity IDE/CLI integration and persists to Data Dir."""
    from core.config import IdeIntegrationsConfig, _sync_ide_integrations, normalize_ide_auto_connect_policy

    enabled = bool(body.enabled)
    if getattr(config, "ide_integrations", None) is None:
        config.ide_integrations = IdeIntegrationsConfig()
    config.ide_integrations.antigravity_enabled = enabled
    config.ide_integrations.enabled_ides["antigravity"] = enabled
    _sync_ide_integrations(config)
    persisted = await asyncio.to_thread(save_config, config)
    return {
        "ok": True,
        "status": "ok",
        "antigravity_enabled": enabled,
        "antigravity_status": "enabled" if enabled else "disabled_by_user",
        "auto_connect_policy": normalize_ide_auto_connect_policy(config.ide_integrations.auto_connect_policy),
        "persisted": persisted,
    }


@ui_router.get("/ide-discovery")
async def get_ide_discovery_snapshot(request: Request, check_processes: bool = True):
    """Runs extensible read-only IDE/environment discovery (Antigravity + registered detectors)."""
    from core.ide_discovery import ide_discovery_registry

    desktop_app = getattr(request.app.state, "desktop_app", None)
    active_port = int(getattr(desktop_app, "port", config.server.port) or config.server.port or 8000)
    return await asyncio.to_thread(
        ide_discovery_registry.discover_all,
        config,
        check_processes=bool(check_processes),
        port=active_port,
    )


@ui_router.post("/ide-settings")
async def update_ide_integration_settings(body: IdeSettingsUpdateRequest):
    """Updates Antigravity toggle, IDE auto-connect policy, and per-IDE permissions in Data Dir."""
    from core.config import IdeIntegrationsConfig, _sync_ide_integrations, is_ide_enabled, normalize_ide_auto_connect_policy

    if getattr(config, "ide_integrations", None) is None:
        config.ide_integrations = IdeIntegrationsConfig()
    ide_cfg = config.ide_integrations

    if body.auto_connect_policy is not None:
        ide_cfg.auto_connect_policy = normalize_ide_auto_connect_policy(body.auto_connect_policy)
    if body.enabled_ides is not None:
        for k, v in body.enabled_ides.items():
            clean_k = str(k or "").strip().lower()
            if clean_k:
                ide_cfg.enabled_ides[clean_k] = bool(v)
                if clean_k == "antigravity":
                    ide_cfg.antigravity_enabled = bool(v)
    if body.antigravity_enabled is not None:
        ag_val = bool(body.antigravity_enabled)
        ide_cfg.antigravity_enabled = ag_val
        ide_cfg.enabled_ides["antigravity"] = ag_val

    _sync_ide_integrations(config)
    persisted = await asyncio.to_thread(save_config, config)
    ag_enabled = is_ide_enabled("antigravity", config)
    return {
        "ok": True,
        "status": "ok",
        "persisted": persisted,
        "antigravity_enabled": ag_enabled,
        "antigravity_status": "enabled" if ag_enabled else "disabled_by_user",
        "auto_connect_policy": ide_cfg.auto_connect_policy,
        "enabled_ides": dict(ide_cfg.enabled_ides),
    }


@ui_router.get("/settings")
async def get_ui_settings(request: Request):
    """Returns persisted server port, local LLM toggle, and logging settings from Data Dir."""
    from core.config import (
        DEFAULT_ECO_NUM_CTX,
        get_data_dir,
        is_ide_enabled,
        normalize_ide_auto_connect_policy,
        normalize_local_llm_eco_num_ctx,
        normalize_local_llm_profile,
        normalize_logging_level,
        normalize_orchestration_mode,
        validate_server_port,
    )
    desktop_app = getattr(request.app.state, "desktop_app", None)
    active_port = int(getattr(desktop_app, "port", config.server.port) or config.server.port or 8000)
    configured_port = int(getattr(config.server, "port", active_port) or active_port)
    port_info = await asyncio.to_thread(
        validate_server_port, configured_port, current_port=active_port, check_busy=(configured_port != active_port)
    )
    local_enabled = bool(
        getattr(config.execution, "local_llm_enabled", True)
        and getattr(config.policies, "local_llm_enabled", True)
    )
    local_profile = normalize_local_llm_profile(
        getattr(config.execution, "local_llm_profile", getattr(config.policies, "local_llm_profile", "auto"))
    )
    eco_num_ctx = normalize_local_llm_eco_num_ctx(
        getattr(config.execution, "local_llm_eco_num_ctx", getattr(config.policies, "local_llm_eco_num_ctx", DEFAULT_ECO_NUM_CTX))
    )
    orch_cfg = getattr(config, "orchestration", None)
    ide_cfg = getattr(config, "ide_integrations", None)
    ag_enabled = is_ide_enabled("antigravity", config)
    ide_policy = normalize_ide_auto_connect_policy(getattr(ide_cfg, "auto_connect_policy", "allowed_only"))
    return {
        "ok": True,
        "status": "ok",
        "data_dir": str(get_data_dir()),
        "server_port": configured_port,
        "active_port": active_port,
        "restart_required": configured_port != active_port,
        "port_warnings": port_info.get("warnings", []),
        "local_llm_enabled": local_enabled,
        "local_llm_profile": local_profile,
        "local_llm_eco_num_ctx": eco_num_ctx,
        "antigravity_enabled": ag_enabled,
        "antigravity_status": "enabled" if ag_enabled else "disabled_by_user",
        "ide_auto_connect_policy": ide_policy,
        "ide_integrations": {
            "antigravity_enabled": ag_enabled,
            "auto_connect_policy": ide_policy,
            "enabled_ides": dict(getattr(ide_cfg, "enabled_ides", None) or {"antigravity": ag_enabled}),
        },
        "auto_launch_ollama": bool(getattr(config.policies, "auto_launch_ollama", False)),
        "auto_launch_browser": bool(getattr(config.browser, "auto_launch_browser", True)),
        "logging_enabled": bool(getattr(config.logging, "enabled", True)),
        "logging_level": normalize_logging_level(getattr(config.logging, "level", "INFO")),
        "web_sessions_jsonl_enabled": bool(getattr(config.execution, "web_sessions_jsonl_enabled", False)),
        "log_full_sessions": bool(getattr(config.execution, "log_full_sessions", False)),
        "orchestration": {
            "mode": normalize_orchestration_mode(getattr(orch_cfg, "mode", "auto")),
            "on_step_failure": getattr(orch_cfg, "on_step_failure", "next") if orch_cfg else "next",
            "active_preset": getattr(orch_cfg, "active_preset", None) if orch_cfg else None,
            "max_ide_reworks": int(getattr(orch_cfg, "max_ide_reworks", 2) or 2) if orch_cfg else 2,
        },
        "endpoints": {
            "openai_base": f"http://127.0.0.1:{active_port}/v1",
            "mcp_url": f"http://127.0.0.1:{active_port}/mcp",
            "sse_url": f"http://127.0.0.1:{active_port}/sse",
            "docs_url": f"http://127.0.0.1:{active_port}/docs",
        },
    }


def _serialize_orchestration_state() -> Dict[str, Any]:
    from core.config import normalize_orchestration_mode
    orch = getattr(config, "orchestration", None)
    local_enabled = bool(
        getattr(config.execution, "local_llm_enabled", True)
        and getattr(config.policies, "local_llm_enabled", True)
    )
    presets_raw = {}
    for k, v in (getattr(orch, "presets", None) or {}).items():
        presets_raw[k] = v.model_dump() if hasattr(v, "model_dump") else v.dict()
    return {
        "ok": True,
        "status": "ok",
        "mode": normalize_orchestration_mode(getattr(orch, "mode", "auto")),
        "manual_chain": [
            s.model_dump() if hasattr(s, "model_dump") else s.dict()
            for s in (getattr(orch, "manual_chain", None) or [])
        ],
        "role_overrides": dict(getattr(orch, "role_overrides", None) or {}),
        "on_step_failure": (
            "stop" if str(getattr(orch, "on_step_failure", "next") or "next").lower() == "stop" else "next"
        ),
        "active_preset": getattr(orch, "active_preset", None),
        "presets": presets_raw,
        "max_ide_reworks": max(1, min(10, int(getattr(orch, "max_ide_reworks", 2) or 2))),
        "local_llm_enabled": local_enabled,
    }


@ui_router.get("/orchestration-mode")
async def get_orchestration_mode_settings():
    """Returns active orchestration mode (auto/full_zca/manual), manual chain, role overrides, and saved presets."""
    return _serialize_orchestration_state()


@ui_router.post("/orchestration-mode")
async def update_orchestration_mode_settings(request: Request, body: OrchestrationModeUpdateRequest):
    """Updates orchestration mode, manual chain, role overrides, failure policy, and persists to Data Dir."""
    from core.config import ManualChainStep, OrchestrationConfig, normalize_orchestration_mode

    if getattr(config, "orchestration", None) is None:
        config.orchestration = OrchestrationConfig()
    orch = config.orchestration

    if body.mode is not None:
        norm = normalize_orchestration_mode(body.mode)
        orch.mode = norm
        if getattr(config, "policies", None) is not None:
            config.policies.mode = norm
        if getattr(config, "cascade", None) is not None:
            config.cascade.mode = norm
        orchestrator = getattr(request.app.state, "orchestrator", None)
        if orchestrator is not None:
            orchestrator.mode = norm

    if body.manual_chain is not None:
        orch.manual_chain = [
            ManualChainStep(contour=s.contour, model=s.model.strip(), enabled=bool(s.enabled))
            for s in body.manual_chain
            if str(s.model or "").strip()
        ]

    if body.role_overrides is not None:
        cleaned_ov: Dict[str, str] = {}
        for k, v in body.role_overrides.items():
            rk = str(k or "").strip().lower()
            rv = str(v or "").strip()
            if rk in ("architect", "coder", "fixer", "auditor") and rv:
                cleaned_ov[rk] = rv
        orch.role_overrides = cleaned_ov

    if body.on_step_failure is not None:
        orch.on_step_failure = "stop" if str(body.on_step_failure).strip().lower() == "stop" else "next"

    if body.max_ide_reworks is not None:
        orch.max_ide_reworks = max(1, min(10, int(body.max_ide_reworks)))

    persisted = await asyncio.to_thread(save_config, config)
    out = _serialize_orchestration_state()
    out["persisted"] = persisted
    return out


@ui_router.post("/orchestration-presets")
async def save_orchestration_preset(body: OrchestrationPresetRequest):
    """Saves or updates a named manual chain preset in Data Dir."""
    from core.config import ManualChainPreset, ManualChainStep, OrchestrationConfig

    name = str(body.name or "").strip()
    if not name:
        return {"ok": False, "status": "error", "error": "Укажите название пресета."}
    if getattr(config, "orchestration", None) is None:
        config.orchestration = OrchestrationConfig()
    orch = config.orchestration

    steps = [
        ManualChainStep(contour=s.contour, model=s.model.strip(), enabled=bool(s.enabled))
        for s in body.steps
        if str(s.model or "").strip()
    ]
    cleaned_ov = {
        str(k).strip().lower(): str(v).strip()
        for k, v in (body.role_overrides or {}).items()
        if str(k).strip().lower() in ("architect", "coder", "fixer", "auditor") and str(v or "").strip()
    }
    fail_pol = "stop" if str(body.on_step_failure or "next").strip().lower() == "stop" else "next"
    preset = ManualChainPreset(name=name, steps=steps, role_overrides=cleaned_ov, on_step_failure=fail_pol)
    orch.presets[name] = preset
    orch.active_preset = name
    persisted = await asyncio.to_thread(save_config, config)
    out = _serialize_orchestration_state()
    out["persisted"] = persisted
    return out


@ui_router.post("/orchestration-presets/{preset_name}/apply")
async def apply_orchestration_preset(preset_name: str):
    """Applies a saved manual chain preset and switches orchestration mode to manual."""
    from core.config import ManualChainStep, OrchestrationConfig

    if getattr(config, "orchestration", None) is None:
        config.orchestration = OrchestrationConfig()
    orch = config.orchestration
    preset = (orch.presets or {}).get(preset_name)
    if preset is None:
        return {"ok": False, "status": "error", "error": f"Пресет '{preset_name}' не найден."}
    orch.manual_chain = [
        ManualChainStep(contour=s.contour, model=s.model, enabled=s.enabled)
        for s in (preset.steps or [])
    ]
    orch.role_overrides = dict(preset.role_overrides or {})
    orch.on_step_failure = "stop" if str(preset.on_step_failure).lower() == "stop" else "next"
    orch.active_preset = preset_name
    orch.mode = "manual"
    if getattr(config, "policies", None) is not None:
        config.policies.mode = "manual"
    persisted = await asyncio.to_thread(save_config, config)
    out = _serialize_orchestration_state()
    out["persisted"] = persisted
    return out


@ui_router.delete("/orchestration-presets/{preset_name}")
async def delete_orchestration_preset(preset_name: str):
    """Deletes a named manual chain preset from Data Dir."""
    from core.config import OrchestrationConfig

    if getattr(config, "orchestration", None) is None:
        config.orchestration = OrchestrationConfig()
    orch = config.orchestration
    removed = orch.presets.pop(preset_name, None) is not None
    if orch.active_preset == preset_name:
        orch.active_preset = None
    persisted = await asyncio.to_thread(save_config, config)
    out = _serialize_orchestration_state()
    out["deleted"] = removed
    out["persisted"] = persisted
    return out


@ui_router.post("/settings")
async def update_ui_settings(request: Request, body: ServerSettingsUpdateRequest):
    """Validates and persists server port, local LLM toggle, and logging preferences to Data Dir."""
    from core.config import ExecutionProfile, normalize_logging_level, validate_server_port
    from core.log_collector import apply_logging_settings
    from core.ollama_launcher import ollama_launcher

    desktop_app = getattr(request.app.state, "desktop_app", None)
    active_port = int(getattr(desktop_app, "port", config.server.port) or config.server.port or 8000)
    warnings: List[str] = []
    port_busy = False
    privileged = False

    if body.server_port is not None:
        check = await asyncio.to_thread(
            validate_server_port, body.server_port, current_port=active_port, check_busy=True
        )
        if not check.get("valid"):
            return {
                "ok": False,
                "status": "error",
                "error": check.get("error") or "Некорректный порт сервера",
                "active_port": active_port,
                "server_port": config.server.port,
            }
        warnings.extend(check.get("warnings") or [])
        port_busy = bool(check.get("port_busy"))
        privileged = bool(check.get("privileged"))
        config.server.port = int(check["port"])

    if body.local_llm_enabled is not None:
        enabled = bool(body.local_llm_enabled)
        config.policies.local_llm_enabled = enabled
        config.execution.local_llm_enabled = enabled
        if not enabled:
            ollama_launcher.last_status = "disabled_by_user"
        else:
            prof_val = str(getattr(getattr(config.execution, "profile", ""), "value", getattr(config.execution, "profile", ""))).lower()
            if prof_val == "web_only":
                config.execution.profile = ExecutionProfile.HYBRID
                config.execution.explicit_web_only = False

    if body.auto_launch_ollama is not None:
        config.policies.auto_launch_ollama = bool(body.auto_launch_ollama)
    if body.auto_launch_browser is not None:
        config.browser.auto_launch_browser = bool(body.auto_launch_browser)

    if body.logging_enabled is not None:
        config.logging.enabled = bool(body.logging_enabled)
    if body.logging_level is not None:
        config.logging.level = normalize_logging_level(body.logging_level)
    if body.logging_enabled is not None or body.logging_level is not None:
        apply_logging_settings(enabled=config.logging.enabled, level=config.logging.level)

    if body.web_sessions_jsonl_enabled is not None:
        config.execution.web_sessions_jsonl_enabled = bool(body.web_sessions_jsonl_enabled)
    if body.log_full_sessions is not None:
        config.execution.log_full_sessions = bool(body.log_full_sessions)

    from core.config import (
        DEFAULT_ECO_NUM_CTX,
        IdeIntegrationsConfig,
        VALID_LOCAL_LLM_PROFILES,
        _sync_ide_integrations,
        is_ide_enabled,
        normalize_ide_auto_connect_policy,
        normalize_local_llm_eco_num_ctx,
        normalize_local_llm_profile,
    )
    if body.local_llm_profile is not None:
        raw_lp = str(body.local_llm_profile or "").strip().lower()
        if raw_lp not in VALID_LOCAL_LLM_PROFILES:
            return {
                "ok": False,
                "status": "error",
                "error": f"Недопустимый профиль локальной LLM '{body.local_llm_profile}'",
            }
        config.execution.local_llm_profile = raw_lp
        config.policies.local_llm_profile = raw_lp
    if body.local_llm_eco_num_ctx is not None:
        eco_ctx = normalize_local_llm_eco_num_ctx(body.local_llm_eco_num_ctx)
        config.execution.local_llm_eco_num_ctx = eco_ctx
        config.policies.local_llm_eco_num_ctx = eco_ctx

    if getattr(config, "ide_integrations", None) is None:
        config.ide_integrations = IdeIntegrationsConfig()
    if body.antigravity_enabled is not None:
        ag_flag = bool(body.antigravity_enabled)
        config.ide_integrations.antigravity_enabled = ag_flag
        config.ide_integrations.enabled_ides["antigravity"] = ag_flag
    if body.ide_auto_connect_policy is not None:
        config.ide_integrations.auto_connect_policy = normalize_ide_auto_connect_policy(body.ide_auto_connect_policy)
    _sync_ide_integrations(config)

    persisted = await asyncio.to_thread(save_config, config)
    configured_port = int(config.server.port)
    restart_required = configured_port != active_port
    ag_enabled = is_ide_enabled("antigravity", config)

    return {
        "ok": True,
        "status": "ok",
        "persisted": persisted,
        "server_port": configured_port,
        "active_port": active_port,
        "restart_required": restart_required,
        "warnings": warnings,
        "port_busy": port_busy,
        "privileged": privileged,
        "local_llm_enabled": bool(config.execution.local_llm_enabled),
        "local_llm_profile": normalize_local_llm_profile(getattr(config.execution, "local_llm_profile", "auto")),
        "local_llm_eco_num_ctx": normalize_local_llm_eco_num_ctx(
            getattr(config.execution, "local_llm_eco_num_ctx", DEFAULT_ECO_NUM_CTX)
        ),
        "antigravity_enabled": ag_enabled,
        "antigravity_status": "enabled" if ag_enabled else "disabled_by_user",
        "ide_auto_connect_policy": config.ide_integrations.auto_connect_policy,
        "auto_launch_ollama": bool(config.policies.auto_launch_ollama),
        "auto_launch_browser": bool(config.browser.auto_launch_browser),
        "logging_enabled": bool(config.logging.enabled),
        "logging_level": config.logging.level,
        "web_sessions_jsonl_enabled": bool(config.execution.web_sessions_jsonl_enabled),
        "log_full_sessions": bool(config.execution.log_full_sessions),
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

_pull_jobs: Dict[str, Dict[str, Any]] = {}


_pull_controls: Dict[str, Dict[str, Any]] = {}


@ui_router.get("/hardware-advisor")
async def get_hardware_advisor_endpoint(request: Request, scan_ollama: bool = False):
    """Returns host GPU/VRAM/CPU/RAM specs, presets across VRAM tiers, and local Ollama install status."""
    try:
        from core.hardware_advisor import get_hardware_advice
        orchestrator = getattr(request.app.state, "orchestrator", None)
        ol_driver = getattr(orchestrator, "ollama", None) if orchestrator else None
        ol_online = False
        ol_models: List[str] = []
        if ol_driver is not None:
            try:
                ol_models = await ol_driver.list_models(force=bool(scan_ollama))
                ol_online = await ol_driver.is_authenticated(force=bool(scan_ollama))
            except Exception:
                pass
        advice = await asyncio.to_thread(get_hardware_advice, ol_online, ol_models)
        return {"ok": True, "status": "ok", "advisor": advice}
    except Exception as e:
        return {"ok": False, "status": "error", "error": str(e)}


@ui_router.post("/hardware-advisor/pull")
async def pull_hardware_advisor_pair(request: Request):
    """Pulls selected preset or model list via Ollama streaming /api/pull with live progress and cancellation."""
    try:
        from core.hardware_advisor import get_hardware_advice, get_preset_by_id
        from core.ollama_launcher import ollama_launcher

        body: Dict[str, Any] = {}
        try:
            raw = await request.body()
            if raw:
                parsed = json.loads(raw.decode("utf-8"))
                if isinstance(parsed, dict):
                    body = parsed
        except Exception:
            body = {}

        orchestrator = getattr(request.app.state, "orchestrator", None)
        ol_driver = getattr(orchestrator, "ollama", None) if orchestrator else None
        if ol_driver is None:
            from core.drivers.ollama import OllamaDriver
            ol_driver = OllamaDriver()

        if ollama_launcher.find_executable() is None and not await ollama_launcher.is_running(ol_driver.base_url, force=True):
            if bool(body.get("auto_install")):
                inst_res = await ollama_launcher.install_ollama(timeout=300.0)
                if not inst_res.get("ok"):
                    return {
                        "ok": False,
                        "status": inst_res.get("status") or "not_installed",
                        "install_required": True,
                        "error": inst_res.get("error") or "Не удалось автоматически установить Ollama.",
                        "download_url": inst_res.get("download_url") or "https://ollama.com/download",
                    }
            else:
                return {
                    "ok": False,
                    "status": "not_installed",
                    "install_required": True,
                    "error": "Ollama не установлена на этом ПК. Нажмите «Установить Ollama» или скачайте с https://ollama.com/download.",
                    "download_url": "https://ollama.com/download",
                }

        started = await ollama_launcher.ensure_running(timeout=20.0, base_url=ol_driver.base_url, force=True)
        if not started:
            return {
                "ok": False,
                "status": ollama_launcher.last_status or "error",
                "install_required": ollama_launcher.last_status == "not_installed",
                "error": f"Не удалось запустить Ollama на {ol_driver.base_url} (status={ollama_launcher.last_status}). Проверьте установку и доступность локального сервиса Ollama.",
            }

        try:
            import shutil
            from core.config import get_data_dir
            models_dir = os.getenv("OLLAMA_MODELS", "").strip() or str(Path.home() / ".ollama")
            check_target = Path(models_dir) if Path(models_dir).exists() else get_data_dir()
            disk_stat = await asyncio.to_thread(shutil.disk_usage, str(check_target))
            free_gb = disk_stat.free / (1024 ** 3)
            if free_gb < 1.5:
                return {
                    "ok": False,
                    "status": "insufficient_disk_space",
                    "error": f"Недостаточно свободного места на диске ({free_gb:.1f} ГБ, требуется минимум 1.5 ГБ для скачивания локальной модели).",
                }
        except Exception:
            pass

        models_to_pull: List[str] = []
        raw_models = body.get("models")
        if isinstance(raw_models, list):
            models_to_pull = [str(m).strip() for m in raw_models if str(m).strip()]
        elif isinstance(raw_models, str) and raw_models.strip():
            models_to_pull = [m.strip() for m in raw_models.split(",") if m.strip()]
        elif body.get("model"):
            models_to_pull = [str(body["model"]).strip()]
        elif body.get("preset_id"):
            preset = get_preset_by_id(str(body["preset_id"]))
            if preset and isinstance(preset.get("models"), list):
                models_to_pull = [str(m).strip() for m in preset["models"] if str(m).strip()]

        if not models_to_pull:
            advice = await asyncio.to_thread(get_hardware_advice, True, [])
            rec = advice["recommended"]
            models_to_pull = [rec["coder"], rec["analyst"]]

        job_id = f"pull-{uuid.uuid4().hex[:8]}"
        cancel_event = asyncio.Event()
        _pull_jobs[job_id] = {
            "job_id": job_id,
            "status": "running",
            "models": models_to_pull,
            "current_model": models_to_pull[0],
            "percent": 0,
            "percent_float": 0.0,
            "completed": 0,
            "total": 0,
            "speed_mb_s": 0.0,
            "layer": "",
            "stage": "starting",
            "detail": f"Подготовка установки {', '.join(models_to_pull)}...",
            "done": False,
            "cancelled": False,
            "error": None,
        }

        async def _run_pull():
            job = _pull_jobs[job_id]
            try:
                for idx, m_name in enumerate(models_to_pull):
                    if cancel_event.is_set():
                        raise asyncio.CancelledError("Cancelled before model start")
                    job["current_model"] = m_name
                    job["stage"] = "downloading"
                    job["detail"] = f"[{idx + 1}/{len(models_to_pull)}] Скачивание {m_name}..."

                    def _on_prog(p: Dict[str, Any]):
                        pct_f = float(p.get("percent_float") or 0.0)
                        pct = int(p.get("percent") or 0)
                        comp = int(p.get("completed") or 0)
                        tot = int(p.get("total") or 0)
                        spd = float(p.get("speed_mb_s") or 0.0)
                        digest = str(p.get("digest") or "")
                        st = str(p.get("status") or "downloading")
                        job["percent"] = pct
                        job["percent_float"] = pct_f
                        job["completed"] = comp
                        job["total"] = tot
                        job["speed_mb_s"] = spd
                        job["layer"] = digest
                        job["stage"] = st
                        mb_str = f" {comp / (1024 * 1024):.1f}/{tot / (1024 * 1024):.1f} МБ" if tot > 0 else ""
                        spd_str = f" · {spd:.1f} МБ/с" if spd > 0 else ""
                        job["detail"] = f"[{idx + 1}/{len(models_to_pull)}] {m_name}: {st}{mb_str} ({pct_f:.1f}%{spd_str})"

                    ok = await ol_driver.pull_model(m_name, progress_cb=_on_prog, cancel_event=cancel_event)
                    if not ok:
                        if cancel_event.is_set():
                            raise asyncio.CancelledError("Cancelled")
                        job["status"] = "error"
                        job["stage"] = "error"
                        job["error"] = getattr(ol_driver, "last_pull_error", None) or f"Не удалось скачать {m_name}"
                        job["detail"] = job["error"]
                        job["done"] = True
                        return
                job["status"] = "done"
                job["stage"] = "done"
                job["percent"] = 100
                job["percent_float"] = 100.0
                job["detail"] = f"Установлены: {', '.join(models_to_pull)}"
                job["done"] = True
                try:
                    installed = await ol_driver.list_models(force=True)
                    if installed:
                        await asyncio.to_thread(config_healer.sync_discovered_models, "ollama", installed)
                        await model_registry.get_models(force_refresh=True, ollama_driver=ol_driver, mesh=mesh)
                except Exception:
                    pass
            except asyncio.CancelledError:
                job["status"] = "cancelled"
                job["stage"] = "cancelled"
                job["cancelled"] = True
                job["done"] = True
                job["error"] = None
                job["detail"] = "Скачивание отменено пользователем"
            except Exception as exc:
                job["status"] = "error"
                job["stage"] = "error"
                job["error"] = str(exc)
                job["detail"] = f"Ошибка: {exc}"
                job["done"] = True

        task = asyncio.create_task(_run_pull())
        _pull_controls[job_id] = {"cancel_event": cancel_event, "task": task}
        return {"ok": True, "status": "started", "job_id": job_id, "models": models_to_pull}
    except Exception as e:
        return {"ok": False, "status": "error", "error": str(e)}


@ui_router.get("/hardware-advisor/pull/{job_id}")
async def get_pull_progress(job_id: str):
    """Returns progress of an active hardware-advisor Ollama pull job."""
    job = _pull_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задача установки не найдена")
    return job


@ui_router.post("/hardware-advisor/pull/{job_id}/cancel")
async def cancel_pull_job(job_id: str):
    """Cancels an active Ollama pull stream immediately."""
    job = _pull_jobs.get(job_id)
    if not job:
        raise HTTPException(status_code=404, detail="Задача установки не найдена")
    ctrl = _pull_controls.get(job_id)
    if ctrl:
        ev = ctrl.get("cancel_event")
        task = ctrl.get("task")
        if ev is not None:
            ev.set()
        if task is not None and not task.done():
            task.cancel()
            try:
                await asyncio.wait_for(asyncio.shield(task), timeout=3.0)
            except (asyncio.CancelledError, asyncio.TimeoutError, Exception):
                pass
    job["status"] = "cancelled"
    job["stage"] = "cancelled"
    job["cancelled"] = True
    job["done"] = True
    job["error"] = None
    job["detail"] = "Скачивание отменено пользователем"
    return {"ok": True, "status": "cancelled", "job": job}


@ui_router.get("/local-models/scan")
async def scan_local_ollama_models(request: Request, autostart: bool = True):
    """Scans locally installed Ollama models via GET /api/tags (ollama list)."""
    import httpx
    from core.ollama_launcher import ollama_launcher
    from core.providers import build_httpx_client_kwargs

    orchestrator = getattr(request.app.state, "orchestrator", None)
    ol_driver = getattr(orchestrator, "ollama", None) if orchestrator else None
    base_url = getattr(ol_driver, "base_url", "http://127.0.0.1:11434") if ol_driver else "http://127.0.0.1:11434"
    clean_base = str(base_url).rstrip("/")
    if clean_base.endswith("/v1"):
        clean_base = clean_base[:-3]

    if autostart:
        await ollama_launcher.ensure_running(timeout=15.0, base_url=clean_base, force=True)

    tags_url = f"{clean_base}/api/tags"
    kwargs = build_httpx_client_kwargs("direct", tags_url, 5.0)
    kwargs["trust_env"] = False
    models_out: List[Dict[str, Any]] = []
    online = False
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            r = await client.get(tags_url)
            if r.status_code == 200:
                online = True
                data = r.json() or {}
                for item in data.get("models") or []:
                    name = str(item.get("name") or "").strip()
                    if not name:
                        continue
                    size_bytes = int(item.get("size") or 0)
                    models_out.append({
                        "name": name,
                        "size_gb": round(size_bytes / (1024 ** 3), 2) if size_bytes > 0 else 0.0,
                    })
    except Exception as exc:
        return {"ok": False, "online": False, "models": [], "error": str(exc)}

    if models_out:
        try:
            await asyncio.to_thread(config_healer.sync_discovered_models, "ollama", [m["name"] for m in models_out])
        except Exception:
            pass
    return {"ok": True, "online": online, "models": models_out}


class ManualLocalModelRequest(BaseModel):
    model: str = Field(..., min_length=1, description="Ollama model tag, e.g. qwen2.5-coder:7b-instruct-q4_K_M")
    role: str = Field(default="executor", description="Target role: executor|coder|auditor|architect|tier4")


@ui_router.post("/local-models/connect")
async def connect_manual_local_model(payload: ManualLocalModelRequest, request: Request):
    """Registers an arbitrary/pre-installed Ollama model tag and binds it to a role without re-downloading."""
    clean_tag = str(payload.model or "").strip()
    if clean_tag.startswith("ollama/"):
        clean_tag = clean_tag[len("ollama/"):]
    if not clean_tag:
        raise HTTPException(status_code=400, detail="Укажите тег модели Ollama")

    role = str(payload.role or "executor").strip().lower()
    orchestrator = getattr(request.app.state, "orchestrator", None)
    ol_driver = getattr(orchestrator, "ollama", None) if orchestrator else None

    try:
        cfg, _ = await asyncio.to_thread(config_healer.load_or_create)
        existing_ollama: List[str] = []
        for acc in cfg.accounts:
            if acc.provider == "ollama":
                existing_ollama = [m.id for m in (acc.models or []) if getattr(m, "id", None)]
                break
        if clean_tag not in existing_ollama:
            existing_ollama.append(clean_tag)
        await asyncio.to_thread(config_healer.sync_discovered_models, "ollama", existing_ollama)
    except Exception as exc:
        logger.warning(f"[UI] Manual local model registry sync note: {exc}")

    full_id = f"ollama/{clean_tag}"
    if role in ("executor", "coder"):
        config.policies.executor_model = clean_tag
        config.cascade.coder_model = clean_tag
        if orchestrator is not None:
            orchestrator.executor_model = clean_tag
    elif role in ("auditor", "reviewer"):
        config.policies.reviewer_model = clean_tag
        config.cascade.auditor_model = clean_tag
        if orchestrator is not None:
            orchestrator.reviewer_model = clean_tag
    elif role == "architect":
        config.policies.architect_model = clean_tag
        config.cascade.architect_model = clean_tag
        if orchestrator is not None:
            orchestrator.architect_model = clean_tag

    await asyncio.to_thread(save_config, config)
    try:
        await model_registry.get_models(force_refresh=True, ollama_driver=ol_driver, mesh=mesh)
    except Exception:
        pass

    return {
        "ok": True,
        "status": "connected",
        "model": full_id,
        "role": role,
        "message": f"Модель {full_id} подключена (роль: {role})",
    }


@ui_router.get("/probe")
@ui_router.post("/probe")
async def run_model_probe_endpoint(request: Request, timeout_s: float = 15.0):
    """Runs diagnostic Model Probe across ZCA routes and local Ollama (safe offline)."""
    try:
        from core.model_probe import run_model_probe
        orchestrator = getattr(request.app.state, "orchestrator", None)
        return await run_model_probe(orchestrator=orchestrator, timeout_s=max(1.0, min(60.0, float(timeout_s))))
    except Exception as e:
        return {"ok": False, "status": "error", "error": str(e), "probes": []}


@ui_router.get("/updates/check")
async def check_for_updates():
    """Checks GitHub releases for latest version."""
    import asyncio
    from core.updater import check_github_updates
    return await asyncio.to_thread(check_github_updates)
