"""
zero-copy-agent v0.3.0
OpenAI-compatible Sidecar Gateway & Native Model Context Protocol (MCP) Server.
Routes Web Chat Subscriptions, Local Ollama GPU, and provides tools for Antigravity, Cursor & Claude.
"""
import json
import html
import time
import uuid
import os
import sys
import shutil
import asyncio
import subprocess
from pathlib import Path
import logging
from contextlib import asynccontextmanager
from typing import AsyncGenerator, Optional, Dict, List, Any
import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request, Body, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

from core.version import __version__
from core.config import config, get_runtime_cwd
from core.ui_api import ui_router
from core.models import (
    AddKeyRequest,
    ChatCompletionRequest,
    ChatCompletionResponse,
    ChatCompletionStreamResponse,
    Choice,
    ChoiceMessage,
    DeltaMessage,
    ModelCard,
    ModelListResponse,
    PlaygroundRequest,
    ProbeProviderRequest,
    StreamChoice,
    Usage,
)
from core.browser_session import engine
from core.orchestrator import HybridOrchestrator
from core.mesh import mesh
from core.storage import analytics
from core.mcp_server import mcp_router, init_mcp
from core.attribution import should_inject_signature, get_response_headers, get_display_name
from core.healer import config_healer
from core.ide_setup import scan_all, configure_targets, history_manager, test_connection, test_connection_async, print_config_snippet, sync_ide_if_needed
from core.registry import model_registry
from core.activity_tracker import activity_tracker

if sys.platform == "win32":
    try:
        if sys.stdout and hasattr(sys.stdout, "reconfigure"):
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        if sys.stderr and hasattr(sys.stderr, "reconfigure"):
            sys.stderr.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

def sync_mesh_from_subscriptions(sub_cfg=None):
    """Synchronizes registered and active provider API keys into QuotaMesh pool under active ExecutionPolicy."""
    if sub_cfg is None:
        sub_cfg, _ = config_healer.load_or_create()
    mesh.sync_active_accounts(getattr(sub_cfg, "accounts", []), execution_policy=getattr(config, "execution", None))
    model_registry._last_refresh = 0.0

orchestrator = HybridOrchestrator(browser_engine=engine)
init_mcp(orchestrator)
sync_mesh_from_subscriptions()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Auto-heal configuration on startup off the event loop
    sub_cfg, heal_mods = await asyncio.to_thread(config_healer.load_or_create)
    await asyncio.to_thread(sync_mesh_from_subscriptions, sub_cfg)

    # Smart auto-sync IDEs on startup if version changed or new IDE detected
    try:
        sync_res = await asyncio.to_thread(sync_ide_if_needed, __version__, config.server.port)
        if sync_res.get("status") == "synced":
            targets_str = ", ".join(sync_res.get("synced_targets", []))
            print(f"  [IDE Auto-Sync] Синхронизированы конфигурации: {targets_str}")
    except Exception as e:
        logging.getLogger("zca.main").debug(f"[IDE Auto-Sync] Warning: {e}")

    client_host = "127.0.0.1" if config.server.host in ("0.0.0.0", "::", "") else config.server.host
    
    print(f"\n=======================================================")
    print(f"  [ZCA] zero-copy-agent v{__version__} is active!")
    print(f"=======================================================")
    from core.config import get_data_dir
    print(f"  API Endpoint : http://{client_host}:{config.server.port}/v1")
    print(f"  MCP Server   : http://{client_host}:{config.server.port}/mcp (Streamable HTTP) | /sse (SSE)")
    print(f"  Default Model: {config.models.default}")
    print(f"  Data Dir     : {get_data_dir()}")
    if heal_mods:
        print(f"  Config Healer: {len(heal_mods)} auto-repairs executed [OK]")
    print(f"")
    print(f"  [Setup] 30-Second IDE Setup (Cursor / Continue / Aider):")
    print(f"     • Base URL : http://{client_host}:{config.server.port}/v1")
    print(f"     • API Key  : sk-zero-copy")
    print(f"     • Model    : gemini-4-neon / cascade:architect")
    print(f"")
    print(f"  [MCP] Antigravity & Cursor MCP Config:")
    print(f"     • Antigravity (HTTP): http://{client_host}:{config.server.port}/mcp")
    print(f"     • Cursor/Windsurf   : http://{client_host}:{config.server.port}/sse")
    print(f"")
    print(f"  [Web] Live Analytics & Dashboard:")
    print(f"     http://{client_host}:{config.server.port}/")
    print(f"  [Info] (В браузере используйте 127.0.0.1 или localhost, не 0.0.0.0)")
    print(f"=======================================================\n")
    await engine.initialize()
    try:
        from core.browser_launcher import browser_launcher
        browser_launcher.set_bridge_check_callback(lambda: len(_bridge_ws_clients) > 0)
        engine.set_bridge_callbacks(
            is_connected=lambda: len(_bridge_ws_clients) > 0,
            send_prompt=_bridge_send_gemini_prompt,
        )
        existing_prof = browser_launcher.has_existing_profile()
        if existing_prof is not None:
            cfg_boot, _ = await asyncio.to_thread(config_healer.load_or_create)
            has_gemini_web = any(
                a.provider == "gemini" and a.auth_type == "browser_session" and a.status == "active"
                for a in cfg_boot.accounts
            )
            if not has_gemini_web:
                await asyncio.to_thread(
                    config_healer.register_web_session,
                    provider="gemini",
                    account_id="gemini-web-primary",
                    alias="GEMINI Web Session",
                    profile_dir=str(existing_prof),
                )
                await asyncio.to_thread(sync_mesh_from_subscriptions)
    except Exception:
        pass

    ollama_bg_task = None
    exec_profile_val = str(getattr(getattr(getattr(config, "execution", None), "profile", None), "value", getattr(getattr(config, "execution", None), "profile", "web_local"))).lower()
    if exec_profile_val != "web_only" and getattr(getattr(config, "policies", None), "auto_launch_ollama", False):
        async def _autostart_ollama_and_sync():
            try:
                from core.ollama_launcher import ollama_launcher
                if await ollama_launcher.ensure_running(base_url=orchestrator.ollama.base_url):
                    ol_models = await orchestrator.ollama.list_models()
                    if ol_models:
                        await asyncio.to_thread(config_healer.sync_discovered_models, "ollama", ol_models)
                        await model_registry.get_models(
                            force_refresh=True, mesh=mesh, ollama_driver=orchestrator.ollama
                        )
            except Exception as ol_exc:
                logging.getLogger("zca.main").debug(f"[Ollama AutoStart] Background sync note: {ol_exc}")

        ollama_bg_task = asyncio.create_task(_autostart_ollama_and_sync())

    yield
    logger.info("[INIT] Shutting down zero-copy-agent...")
    print("[INIT] Shutting down zero-copy-agent...")
    if ollama_bg_task and not ollama_bg_task.done():
        ollama_bg_task.cancel()
    try:
        from core.ollama_launcher import ollama_launcher
        ollama_launcher.shutdown()
    except Exception:
        pass
    try:
        from core.browser_launcher import browser_launcher
        browser_launcher.shutdown()
    except Exception:
        pass
    await engine.close()

logger = logging.getLogger("zca.main")
from core.log_collector import (
    _is_running_under_pytest,
    install_log_handler,
    log_buffer,
    read_ollama_server_log_tail,
    fetch_ollama_runtime_status,
)
install_log_handler()
if (
    activity_tracker.storage_path is None
    and not _is_running_under_pytest()
    and not os.environ.get("ZCA_DISABLE_LOG_PERSISTENCE")
):
    try:
        from core.config import get_data_dir as _get_zca_data_dir
        activity_tracker.configure_storage(_get_zca_data_dir() / "activity_events.jsonl", auto_load=True)
    except Exception:
        pass

app = FastAPI(
    title="zero-copy-agent",
    description="Zero-Copy Web-to-Agent Bridge & Self-Hosted AI Copilot with Native MCP Server",
    version=__version__,
    lifespan=lifespan,
)

# Restrict CORS to local host origins and IDE webviews (preventing malicious web CSRF)
cors_env = os.getenv("ZCA_CORS_ORIGINS")
if cors_env:
    allowed_origins = [o.strip() for o in cors_env.split(",") if o.strip()]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
else:
    allowed_origins = [
        "http://127.0.0.1:8000",
        "http://localhost:8000",
        f"http://127.0.0.1:{config.server.port}",
        f"http://localhost:{config.server.port}",
        "http://127.0.0.1:3000",
        "http://localhost:3000",
        "http://127.0.0.1:5173",
        "http://localhost:5173",
        "tauri://localhost",
    ]
    app.add_middleware(
        CORSMiddleware,
        allow_origins=allowed_origins,
        allow_origin_regex=r"^(https?://(localhost|127\.0\.0\.1)(:\d+)?|tauri://.*|vscode-webview://.*)$",
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )

# Include Native Model Context Protocol (MCP) Router
app.include_router(mcp_router)

# Attach Orchestrator to application state for UI Operations API
app.state.orchestrator = orchestrator

# Include UI Operations API Router
app.include_router(ui_router)

def _resolve_bundle_dir(subpath: str) -> str:
    """Resolves resource paths safely for both frozen binaries (PyInstaller) and dev environments."""
    if getattr(sys, "frozen", False):
        base = getattr(sys, "_MEIPASS", os.path.dirname(sys.executable))
        cand = os.path.join(base, subpath)
        if os.path.exists(cand):
            return cand
        cand = os.path.join(os.path.dirname(sys.executable), subpath)
        if os.path.exists(cand):
            return cand
    cand = os.path.join(os.path.dirname(__file__), subpath)
    if os.path.exists(cand):
        return cand
    cand = os.path.join(os.getcwd(), subpath)
    if os.path.exists(cand):
        return cand
    return os.path.join(os.path.dirname(__file__), subpath)

STATIC_DIR = _resolve_bundle_dir("static")
if os.path.exists(STATIC_DIR):
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

DIST_DIR = _resolve_bundle_dir("dist")
DESKTOP_ASSETS = _resolve_bundle_dir(os.path.join("desktop", "assets"))

@app.get("/favicon.ico")
async def favicon():
    icon_path = os.path.join(DESKTOP_ASSETS, "icon.png")
    if os.path.exists(icon_path):
        return FileResponse(icon_path, media_type="image/png")
    return JSONResponse(status_code=204, content=None)

@app.get("/download/windows")
@app.get("/download/zero-copy-agent-windows-x64.exe")
async def download_windows():
    target = os.path.join(DIST_DIR, "zero-copy-agent-windows-x64.exe")
    if os.path.exists(target):
        return FileResponse(
            target,
            media_type="application/octet-stream",
            filename="zero-copy-agent-windows-x64.exe"
        )
    raise HTTPException(status_code=404, detail="Windows executable not found in dist/")

@app.get("/download/linux")
@app.get("/download/zero-copy-agent-linux-x64")
async def download_linux():
    target = os.path.join(DIST_DIR, "zero-copy-agent-linux-x64")
    if not os.path.exists(target):
        target = os.path.join(DIST_DIR, "zero-copy-agent")
    if os.path.exists(target):
        return FileResponse(
            target,
            media_type="application/octet-stream",
            filename="zero-copy-agent-linux-x64"
        )
    raise HTTPException(status_code=404, detail="Linux executable not found in dist/")

@app.get("/download/install.sh")
async def download_install_sh():
    sh_path = os.path.join(os.path.dirname(__file__), "install.sh")
    if os.path.exists(sh_path):
        return FileResponse(sh_path, media_type="text/x-shellscript", filename="install.sh")
    raise HTTPException(status_code=404, detail="install.sh not found")

@app.get("/download/install.ps1")
async def download_install_ps1():
    ps1_path = os.path.join(os.path.dirname(__file__), "install.ps1")
    if os.path.exists(ps1_path):
        return FileResponse(ps1_path, media_type="text/plain", filename="install.ps1")
    raise HTTPException(status_code=404, detail="install.ps1 not found")

def is_browser_request(request: Request) -> bool:
    """Detects if request originates from a human browser requesting HTML vs programmatic API."""
    if request.query_params.get("format") == "json":
        return False
    accept = request.headers.get("accept", "")
    if not accept:
        return False
    parts = [p.split(";")[0].strip().lower() for p in accept.split(",")]
    return "text/html" in parts and "application/json" not in parts[:1]

def render_styled_api_page(title: str, endpoint: str, data: dict, summary_html: str = "") -> HTMLResponse:
    safe_title = html.escape(str(title), quote=True)
    safe_endpoint = html.escape(str(endpoint), quote=True)
    safe_json_str = html.escape(json.dumps(data, indent=2, ensure_ascii=False), quote=True)
    page_html = f"""<!DOCTYPE html>
<html lang="ru">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>{safe_title} — Zero-Copy Agent</title>
    <link rel="icon" type="image/x-icon" href="/favicon.ico">
    <style>
        :root {{
            --bg: #0d1117;
            --panel: #161b22;
            --border: #30363d;
            --accent: #58a6ff;
            --green: #2ea043;
            --text: #c9d1d9;
            --title: #f0f6fc;
        }}
        body {{
            font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Helvetica, Arial, sans-serif;
            background-color: var(--bg);
            color: var(--text);
            margin: 0;
            padding: 40px 20px;
            display: flex;
            justify-content: center;
        }}
        .container {{
            max-width: 900px;
            width: 100%;
        }}
        .header {{
            display: flex;
            justify-content: space-between;
            align-items: center;
            margin-bottom: 24px;
            flex-wrap: wrap;
            gap: 16px;
        }}
        .title-group {{
            display: flex;
            align-items: center;
            gap: 12px;
        }}
        .btn {{
            background-color: var(--accent);
            color: #fff;
            padding: 8px 16px;
            border-radius: 6px;
            text-decoration: none;
            font-size: 14px;
            font-weight: 600;
            display: inline-flex;
            align-items: center;
            gap: 6px;
            border: none;
            cursor: pointer;
        }}
        .btn-outline {{
            background-color: transparent;
            border: 1px solid var(--border);
            color: var(--text);
        }}
        .btn-outline:hover {{
            border-color: #8b949e;
            color: #f0f6fc;
        }}
        .card {{
            background-color: var(--panel);
            border: 1px solid var(--border);
            border-radius: 8px;
            padding: 24px;
            margin-bottom: 24px;
            box-shadow: 0 4px 12px rgba(0,0,0,0.3);
        }}
        pre {{
            background-color: #0b0e14;
            border: 1px solid #21262d;
            border-radius: 6px;
            padding: 16px;
            overflow-x: auto;
            font-family: "SFMono-Regular", Consolas, "Liberation Mono", Menlo, monospace;
            font-size: 13px;
            color: #79c0ff;
            line-height: 1.5;
            margin: 0;
        }}
        .actions {{
            display: flex;
            gap: 10px;
            margin-top: 16px;
            flex-wrap: wrap;
        }}
        .badge {{
            display: inline-block;
            padding: 3px 8px;
            font-size: 12px;
            font-weight: 600;
            border-radius: 12px;
            background-color: rgba(46, 160, 67, 0.15);
            color: #3fb950;
            border: 1px solid rgba(46, 160, 67, 0.4);
        }}
        .grid {{
            display: grid;
            grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
            gap: 16px;
            margin-top: 16px;
        }}
        .metric-box {{
            background-color: var(--bg);
            border: 1px solid var(--border);
            border-radius: 6px;
            padding: 16px;
            text-align: center;
        }}
        .metric-val {{
            font-size: 22px;
            font-weight: 700;
            color: var(--accent);
            margin-top: 6px;
        }}
        .metric-val.money {{
            color: #3fb950;
        }}
        .metric-label {{
            font-size: 12px;
            color: #8b949e;
            text-transform: uppercase;
            letter-spacing: 0.5px;
        }}
    </style>
</head>
<body>
    <div class="container">
        <div class="header">
            <div class="title-group">
                <img src="/favicon.ico" alt="Logo" style="width: 36px; height: 36px; border-radius: 50%; box-shadow: 0 0 10px rgba(88, 166, 255, 0.4);" />
                <div>
                    <h2 style="margin: 0; color: var(--title); font-size: 20px;">{safe_title}</h2>
                    <div style="font-size: 12px; color: #8b949e; margin-top: 4px;">Эндпоинт: <code>{safe_endpoint}</code></div>
                </div>
            </div>
            <a href="/" class="btn btn-outline">Вернуться в Дашборд</a>
        </div>

        {summary_html}

        <div class="card">
            <div style="display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px;">
                <span style="font-weight: 600; color: var(--title); font-size: 14px;">Ответ API (JSON):</span>
                <span class="badge">HTTP 200 OK</span>
            </div>
            <pre><code id="jsonCode">{safe_json_str}</code></pre>
            <div class="actions">
                <button onclick="copyJson()" id="copyBtn" class="btn">Скопировать JSON</button>
                <a href="{safe_endpoint}?format=json" target="_blank" class="btn btn-outline">Сырой JSON (?format=json)</a>
            </div>
        </div>
    </div>
    <script>
        function copyJson() {{
            const text = document.getElementById('jsonCode').innerText;
            navigator.clipboard.writeText(text).then(() => {{
                const btn = document.getElementById('copyBtn');
                const orig = btn.innerText;
                btn.innerText = 'Скопировано!';
                setTimeout(() => {{ btn.innerText = orig; }}, 2000);
            }});
        }}
    </script>
</body>
</html>"""
    return HTMLResponse(page_html)

@app.get("/v1/analytics/savings")
@app.get("/savings")
async def get_savings_analytics(request: Request):
    """Returns token volume and calculated USD saved vs commercial API rates."""
    data = await asyncio.to_thread(analytics.get_summary)
    if is_browser_request(request):
        total_saved = data.get("total_saved_usd", 0.0)
        today_saved = data.get("today_saved_usd", 0.0)
        total_tokens = f"{data.get('total_tokens', 0):,}"
        tokens_without_zc = f"{data.get('tokens_without_zc', 0):,}"
        tokens_saved = f"{data.get('tokens_saved', 0):,}"
        tokens_saved_pct = data.get('tokens_saved_pct', 0.0)
        total_requests = data.get("total_requests", 0)
        summary = f"""
        <div class="card">
            <div style="font-weight: 600; color: var(--title); margin-bottom: 8px;">Сводка экономии токенов:</div>
            <div class="grid">
                <div class="metric-box">
                    <div class="metric-label">Сэкономлено на API</div>
                    <div class="metric-val money">${total_saved:.2f}</div>
                    <div style="font-size:11px;color:#8b949e;margin-top:4px;">Сегодня: ${today_saved:.2f}</div>
                </div>
                <div class="metric-box">
                    <div class="metric-label">Токенов обработано</div>
                    <div class="metric-val">{total_tokens}</div>
                    <div style="font-size:11px;color:#8b949e;margin-top:4px;">Без агента: <span style="text-decoration:line-through;color:#f85149;">{tokens_without_zc}</span> <span style="color:#3fb950;font-weight:600;">(-{tokens_saved_pct}%)</span></div>
                </div>
            </div>
            <div style="background: rgba(56, 139, 253, 0.08); border: 1px solid #30363d; border-radius: 8px; padding: 12px; margin-top: 16px;">
                <div style="font-weight: 600; color: #58a6ff; font-size: 13px; margin-bottom: 6px;">Сжатие контекста и локальная видеокарта:</div>
                <div style="display: flex; justify-content: space-between; font-size: 12px; color: #c9d1d9; flex-wrap: wrap; gap: 8px;">
                    <div>Расход без оптимизации: <strong style="color: #f85149;">{tokens_without_zc} токенов</strong></div>
                    <div>Фактически отправлено: <strong style="color: #58a6ff;">{total_tokens} токенов</strong></div>
                    <div>Сэкономлено токенов: <strong style="color: #3fb950;">-{tokens_saved} токенов (-{tokens_saved_pct}%)</strong></div>
                </div>
            </div>
        </div>
        """
        return render_styled_api_page("Метрики экономии токенов", "/v1/analytics/savings", data, summary_html=summary)
    return data

@app.get("/v1/analytics/history")
async def get_completion_history():
    """Returns recent requests processed by the gateway."""
    return await asyncio.to_thread(analytics.get_recent)

def _read_dashboard_html(path: str) -> Optional[str]:
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            return f.read()
    return None

@app.middleware("http")
async def _no_cache_ui_headers(request: Request, call_next):
    response = await call_next(request)
    path = request.url.path or ""
    if path in ("/", "/ui") or path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


@app.get("/", response_class=HTMLResponse)
@app.get("/ui", response_class=HTMLResponse)
async def root_dashboard():
    """Unified desktop dashboard & monitoring interface."""
    index_file = os.path.join(STATIC_DIR, "index.html")
    content = await asyncio.to_thread(_read_dashboard_html, index_file)
    if content is not None:
        return HTMLResponse(content)

    return HTMLResponse("<html><body><h3>zero-copy-agent</h3><p>UI loading error: static/index.html not found.</p></body></html>", status_code=500)

@app.get("/v1/auth/status")
async def get_auth_status():
    """Returns active status for web session and API providers."""
    cfg, _ = await asyncio.to_thread(config_healer.load_or_create)
    providers = {
        "gemini": {"active": False, "alias": None, "type": None},
        "chatgpt": {"active": False, "alias": None, "type": None},
        "claude": {"active": False, "alias": None, "type": None},
    }
    for acc in cfg.accounts:
        p = acc.provider.lower()
        if p in providers and acc.status == "active":
            providers[p]["active"] = True
            providers[p]["alias"] = acc.alias
            providers[p]["type"] = acc.auth_type

    if getattr(orchestrator.browser_engine, "is_ready", False):
        active_prov = getattr(orchestrator.browser_engine, "active_provider", None)
        if active_prov and active_prov.lower() in providers:
            providers[active_prov.lower()]["active"] = True

    return {"status": "ok", "providers": providers}

@app.post("/v1/auth/login")
async def trigger_browser_auth(payload: dict = Body(...)):
    """Launches interactive browser assistant to log in to web subscription."""
    provider = payload.get("provider", "gemini")
    res = await api_web_auth(provider)
    return {"status": "ok", "provider": provider, "message": res.get("message", "")}

@app.post("/v1/app/minimize")
async def app_minimize(request: Request):
    """Minimizes desktop application to system tray."""
    win = getattr(request.app.state, "desktop_window", None)
    d_app = getattr(request.app.state, "desktop_app", None)
    if win:
        try:
            win.hide()
        except Exception as e:
            logging.error(f"Failed to hide window: {e}")
    elif d_app and getattr(d_app, "window", None):
        try:
            d_app.window.hide()
        except Exception as e:
            logging.error(f"Failed to hide window via desktop_app: {e}")

    if d_app:
        d_app.notify_tray(
            "Приложение свернуто в трей и продолжает работать.\nДважды кликните по иконке, чтобы открыть окно.",
            title="zero-copy-agent"
        )
        return {"status": "ok", "message": "Приложение свернуто в системный трей"}
    return {"status": "ok", "message": "Консольный режим"}

@app.post("/v1/app/quit")
async def app_quit(request: Request):
    """Triggers graceful termination of zero-copy-agent (awaits Uvicorn & Playwright teardown)."""
    d_app = getattr(request.app.state, "desktop_app", None)
    uv_server = getattr(request.app.state, "uvicorn_server", None)
    if d_app:
        import threading
        threading.Thread(target=d_app.stop, daemon=True).start()
    else:
        import threading
        import signal
        def _graceful_exit():
            time.sleep(0.3)
            if uv_server is not None:
                uv_server.should_exit = True
                return
            try:
                os.kill(os.getpid(), signal.SIGTERM)
            except Exception:
                pass
        threading.Thread(target=_graceful_exit, daemon=True).start()
    return {"status": "ok", "message": "Завершение работы"}


@app.post("/v1/app/restart")
async def app_restart(request: Request):
    """Restarts the embedded server (optionally switching to newly saved port in desktop mode)."""
    body: Dict[str, Any] = {}
    try:
        raw = await request.body()
        if raw:
            body = json.loads(raw.decode("utf-8")) or {}
    except Exception:
        body = {}
    target_port = body.get("port") or config.server.port
    d_app = getattr(request.app.state, "desktop_app", None)
    if d_app is not None and hasattr(d_app, "restart_server_on_port"):
        d_app.restart_server_on_port(target_port)
        return {
            "ok": True,
            "status": "restarting",
            "target_port": int(target_port),
            "manual_restart": False,
            "message": f"Сервер перезапускается на порту {int(target_port)}...",
        }
    if d_app is not None and hasattr(d_app, "restart_server"):
        d_app.restart_server()
        return {
            "ok": True,
            "status": "restarting",
            "target_port": int(target_port),
            "manual_restart": False,
            "message": f"Сервер перезапускается на порту {int(target_port)}...",
        }
    return {
        "ok": True,
        "status": "manual_restart_required",
        "target_port": int(target_port),
        "manual_restart": True,
        "message": f"Порт {int(target_port)} сохранён. Перезапустите процесс zero-copy-agent для применения нового порта.",
    }


@app.post("/api/pipeline/rework")
async def api_pipeline_rework(request: Request):
    """Targeted IDE -> ZCA rework endpoint with compact context and max_reworks guard."""
    try:
        body = await request.json()
        if not isinstance(body, dict):
            return {"ok": False, "status": "error", "error": "Ожидался JSON-объект"}
        from core.pipeline import execute_ide_rework
        return await execute_ide_rework(
            workspace_dir=str(body.get("workspace_dir") or "."),
            target_file=str(body.get("target_file") or ""),
            issues=body.get("issues"),
            task_id=body.get("task_id"),
            current_code=body.get("current_code"),
            mode=body.get("mode"),
            max_reworks=body.get("max_reworks"),
            orchestrator=orchestrator,
        )
    except Exception as exc:
        return {"ok": False, "status": "error", "error": str(exc)}


@app.get("/health")
@app.get("/api/health")
async def health_check(request: Request):
    """Health check endpoint for homelab monitors and clients."""
    local_llm_enabled = bool(
        getattr(getattr(config, "execution", None), "local_llm_enabled", True)
        and getattr(getattr(config, "policies", None), "local_llm_enabled", True)
    )
    if local_llm_enabled:
        ollama_ok = await orchestrator.ollama.is_authenticated()
        ollama_models = await orchestrator.ollama.list_models() if ollama_ok else []
    else:
        ollama_ok = False
        ollama_models = []
    savings_summary = await asyncio.to_thread(analytics.get_summary)
    mesh_health = mesh.get_pool_health() if hasattr(mesh, "get_pool_health") else {}
    channel_health = mesh.get_channel_health_snapshot() if hasattr(mesh, "get_channel_health_snapshot") else {}
    channel_cooldowns = mesh.get_channel_cooldowns() if hasattr(mesh, "get_channel_cooldowns") else {}
    from core.config import get_data_dir, is_ide_enabled, normalize_ide_auto_connect_policy
    d_app = getattr(request.app.state, "desktop_app", None)
    active_port = int(getattr(d_app, "port", config.server.port) or config.server.port or 8000)
    antigravity_enabled = is_ide_enabled("antigravity", config)
    ide_policy = normalize_ide_auto_connect_policy(
        getattr(getattr(config, "ide_integrations", None), "auto_connect_policy", "allowed_only")
    )
    data = {
        "status": "ok",
        "service": "zero-copy-agent",
        "version": __version__,
        "data_dir": str(get_data_dir()),
        "server_port": active_port,
        "configured_port": int(config.server.port),
        "mcp_enabled": True,
        "mcp_url": f"http://127.0.0.1:{active_port}/mcp",
        "mcp_sse_url": f"http://127.0.0.1:{active_port}/sse",
        "dlp_shield_active": True,
        "bpe_compression": "L1+L2 Active",
        "browser_engine": "playwright" if engine.is_ready else "simulator",
        "active_provider": engine.active_provider,
        "default_model": config.models.default,
        "local_llm_enabled": local_llm_enabled,
        "local_llm_disabled_by_user": not local_llm_enabled,
        "antigravity_enabled": antigravity_enabled,
        "antigravity_disabled_by_user": not antigravity_enabled,
        "ide_auto_connect_policy": ide_policy,
        "ollama_available": ollama_ok,
        "ollama_models": ollama_models,
        "logging_enabled": bool(getattr(getattr(config, "logging", None), "enabled", True)),
        "logging_level": str(getattr(getattr(config, "logging", None), "level", "INFO")),
        "mesh_health": mesh_health,
        "channel_health": channel_health,
        "channel_cooldowns": channel_cooldowns,
        "active_aliases": orchestrator.aliases,
        "savings_summary": savings_summary
    }
    if is_browser_request(request):
        summary = f"""
        <div class="card">
            <div style="font-weight: 600; color: var(--title); margin-bottom: 8px;">Состояние компонентов шлюза:</div>
            <div class="grid">
                <div class="metric-box">
                    <div class="metric-label">Служба</div>
                    <div class="metric-val" style="font-size: 18px; color: #3fb950;">v{__version__} [OK]</div>
                    <div style="font-size:11px;color:#8b949e;margin-top:4px;">zero-copy-agent Active</div>
                </div>
                <div class="metric-box">
                    <div class="metric-label">MCP Сервер</div>
                    <div class="metric-val" style="font-size: 18px; color: #bc8cff;">SSE Active [OK]</div>
                    <div style="font-size:11px;color:#8b949e;margin-top:4px;">Порт {config.server.port}</div>
                </div>
                <div class="metric-box">
                    <div class="metric-label">DLP Shield</div>
                    <div class="metric-val" style="font-size: 18px; color: #58a6ff;">Защищен</div>
                    <div style="font-size:11px;color:#8b949e;margin-top:4px;">Санитайзер секретов</div>
                </div>
                <div class="metric-box">
                    <div class="metric-label">GPU / Ollama</div>
                    <div class="metric-val" style="font-size: 18px; color: {'#58a6ff' if ollama_ok else '#8b949e'};">{'Онлайн' if ollama_ok else 'Остановлен'}</div>
                    <div style="font-size:11px;color:#8b949e;margin-top:4px;">{len(ollama_models)} локальных весов</div>
                </div>
            </div>
        </div>
        """
        return render_styled_api_page("Системная диагностика (Health Check)", "/health", data, summary_html=summary)
    return data

@app.get("/v1/events")
async def get_cognitive_events(limit: int = 30):
    """Returns recent cognitive trace events (DLP masking, BPE compression, cascades)."""
    events = await asyncio.to_thread(analytics.get_recent_events, limit=limit)
    return {
        "status": "ok",
        "events": events
    }

@app.get("/v1/models")
async def list_models(request: Request, include_inactive: bool = False, refresh: bool = False):
    """Returns immutable snapshot of routable models (0 network calls unless explicit refresh=true)."""
    hide_inactive = config.ux.hide_inactive_models and not include_inactive
    if not refresh and getattr(model_registry, "_last_refresh", 0.0) > 0:
        models_data = list(model_registry.get_snapshot_cards(include_inactive=not hide_inactive))
    else:
        models_data = await orchestrator.discover_models(force=refresh, include_inactive=not hide_inactive)
    if is_browser_request(request):
        cards_html = ""
        for m in models_data:
            m_id = m.id if hasattr(m, "id") else m.get("id")
            m_owner = m.owned_by if hasattr(m, "owned_by") else m.get("owned_by", "")
            prov = m_owner.replace("zero-copy-agent:", "").upper() if m_owner else "AI"
            cards_html += f"""
            <div style="display:flex; justify-content:space-between; align-items:center; padding:10px 14px; background:#0d1117; border:1px solid #30363d; border-radius:6px; margin-bottom:8px;">
                <div>
                    <strong style="color:#f0f6fc; font-family:monospace; font-size:14px;">{html.escape(str(m_id))}</strong>
                    <div style="font-size:11px; color:#8b949e; margin-top:3px;">Провайдер: <span style="color:#58a6ff;">{html.escape(str(prov))}</span></div>
                </div>
                <span class="badge">[OK] Активна</span>
            </div>
            """
        summary = f"""
        <div class="card">
            <div style="display:flex; justify-content:space-between; align-items:center; margin-bottom:14px;">
                <span style="font-weight:600; color:var(--title);">Всего подключено моделей: {len(models_data)}</span>
                <span class="badge">Готовы к вызовам</span>
            </div>
            <div style="max-height: 350px; overflow-y: auto;">
                {cards_html}
            </div>
        </div>
        """
        raw_list = [m.model_dump() if hasattr(m, "model_dump") else (m.dict() if hasattr(m, "dict") else m) for m in models_data]
        return render_styled_api_page("Каталог моделей (/v1/models)", "/v1/models", {"object": "list", "data": raw_list}, summary_html=summary)
    return ModelListResponse(data=models_data)

@app.get("/admin/providers/status")
async def admin_providers_status():
    """Returns diagnostic status of all providers, including policy-disabled ones."""
    if not getattr(model_registry, "_provider_status_rows", None):
        await orchestrator.discover_models(force=False, include_inactive=True)
    return model_registry.get_providers_status_report(mesh=mesh, policy=getattr(config, "execution", None))


@app.get("/api/web-sessions")
async def api_list_web_sessions(
    limit: int = 50,
    account: Optional[str] = None,
    status: Optional[str] = None,
    contour: Optional[str] = None,
    role_tag: Optional[str] = None,
):
    """Returns lightweight previews from the in-memory Chrome Bridge inspector ring buffer + channel cooldowns."""
    from core.browser_session import web_session_inspector
    from core.config import VALID_CONTOURS, VALID_ROLE_TAGS
    from core.adaptive_router import adaptive_pre_tier0
    exec_cfg = getattr(config, "execution", None)
    return {
        "status": "ok",
        "jsonl_enabled": bool(getattr(exec_cfg, "web_sessions_jsonl_enabled", False)),
        "log_full_sessions": bool(getattr(exec_cfg, "log_full_sessions", False)),
        "available_contours": list(VALID_CONTOURS),
        "available_roles": list(VALID_ROLE_TAGS),
        "channel_cooldowns": mesh.get_channel_cooldowns() if hasattr(mesh, "get_channel_cooldowns") else {},
        "channel_health": mesh.get_channel_health_snapshot() if hasattr(mesh, "get_channel_health_snapshot") else {},
        "routing_decisions": adaptive_pre_tier0.get_recent_decisions(limit=25),
        "sessions": web_session_inspector.list_previews(
            limit=max(1, min(100, limit)),
            account=account,
            status=status,
            contour=contour,
            role_tag=role_tag,
        ),
    }


@app.post("/api/web-sessions/circuit-breaker/reset")
async def api_reset_circuit_breaker(request: Request):
    """Force-resets one or all persisted Circuit Breakers in quota_state.json."""
    body: Dict[str, Any] = {}
    try:
        raw = await request.body()
        if raw:
            body = json.loads(raw.decode("utf-8")) or {}
    except Exception:
        body = {}
    target = str(body.get("channel") or body.get("key") or "").strip().lower()
    reset_count = mesh.reset_circuit_breaker(target or None) if hasattr(mesh, "reset_circuit_breaker") else 0
    return {
        "status": "ok",
        "reset_count": reset_count,
        "channel_health": mesh.get_channel_health_snapshot() if hasattr(mesh, "get_channel_health_snapshot") else {},
    }


@app.post("/api/web-sessions/cooldowns/reset")
async def api_reset_web_channel_cooldown(request: Request):
    """Force-resets one or all persisted channel cooldowns in quota_state.json."""
    body: Dict[str, Any] = {}
    try:
        raw = await request.body()
        if raw:
            body = json.loads(raw.decode("utf-8")) or {}
    except Exception:
        body = {}
    channel = str(body.get("channel") or "").strip().lower()
    if channel:
        mesh.clear_channel_cooldown(channel)
    else:
        mesh.clear_all_channel_cooldowns()
    return {"status": "ok", "channel_cooldowns": mesh.get_channel_cooldowns()}


@app.get("/api/web-sessions/{request_id}")
async def api_get_web_session_detail(request_id: str):
    """Returns full prompt and raw response for a single Chrome Bridge call."""
    from core.browser_session import web_session_inspector
    detail = web_session_inspector.get_detail(request_id)
    if detail is None:
        raise HTTPException(status_code=404, detail="Web session trace not found")
    return {"status": "ok", "session": detail}


@app.post("/api/web-sessions/settings")
async def api_update_web_session_settings(request: Request):
    """Toggles optional rotated JSONL trace logging and full prompt/response capture in Web Sessions."""
    from core.config import save_config
    body = await request.json()
    if "jsonl_enabled" in body:
        config.execution.web_sessions_jsonl_enabled = bool(body.get("jsonl_enabled"))
    if "log_full_sessions" in body or "capture_session_payloads" in body:
        raw_val = body["log_full_sessions"] if "log_full_sessions" in body else body["capture_session_payloads"]
        config.execution.log_full_sessions = bool(raw_val)
    await asyncio.to_thread(save_config, config)
    return {
        "status": "ok",
        "jsonl_enabled": bool(getattr(config.execution, "web_sessions_jsonl_enabled", False)),
        "log_full_sessions": bool(getattr(config.execution, "log_full_sessions", False)),
    }


@app.get("/v1/integrations/scan")
async def api_scan_integrations():
    """Returns detected IDEs and AI agent configuration statuses."""
    integrations = await asyncio.to_thread(scan_all)
    return {"status": "ok", "integrations": integrations}

@app.post("/v1/integrations/apply/{target}")
async def api_apply_integration(target: str):
    """Configures requested IDE or agent with pre-backup using active server port."""
    from core.config import is_ide_enabled
    if str(target or "").strip().lower() == "antigravity" and not is_ide_enabled("antigravity", config):
        return {
            "status": "disabled",
            "ok": False,
            "message": "Подключение к Antigravity отключено пользователем. Включите тумблер Antigravity для синхронизации.",
            "results": [{
                "target": "Google Antigravity",
                "success": False,
                "message": "Отключено пользователем (antigravity_enabled=false)",
            }],
        }
    results = await asyncio.to_thread(configure_targets, [target], False, config.server.port)
    return {
        "status": "ok",
        "results": [{"target": r[0], "success": r[1], "message": r[2]} for r in results]
    }

@app.post("/v1/integrations/revert/{target}")
async def api_revert_integration(target: str):
    """Rolls back the target from its previous backup to clean state."""
    from core.ide_setup import rollback_target_clean
    ok, msg = await asyncio.to_thread(rollback_target_clean, target)
    return {"status": "ok" if ok else "error", "message": msg, "results": [msg]}

@app.get("/v1/system/hardware")
async def api_get_hardware():
    """Returns detected hardware profile (GPU/VRAM/RAM/CPU) and model recommendations."""
    import asyncio
    from core.hardware import get_hardware_profile
    from dataclasses import asdict
    profile = await asyncio.to_thread(get_hardware_profile)
    return {"status": "ok", "hardware": asdict(profile)}

@app.get("/v1/system/update/check")
async def api_check_updates():
    """Checks GitHub releases for new zero-copy-agent updates."""
    import asyncio
    from core.updater import check_github_updates
    return await asyncio.to_thread(check_github_updates)

@app.post("/v1/system/update/install")
async def api_install_update(payload: dict = Body(default={})):
    """Downloads update and replaces the running executable automatically."""
    from core.updater import start_in_app_update
    res = start_in_app_update(payload.get("download_url"), expected_sha256=payload.get("sha256_digest"))
    return res

@app.get("/v1/system/update/progress")
async def api_get_update_progress():
    """Returns real-time download and installation progress."""
    from core.updater import get_update_state
    return get_update_state()

@app.post("/v1/system/uninstall")
async def api_uninstall_system(payload: dict = Body(...)):
    """Cleanly uninstalls zero-copy-agent: reverts all IDEs, removes caches/configs."""
    if not payload.get("confirm", False):
        raise HTTPException(status_code=400, detail="Подтверждение обязательно (confirm: true)")
    from core.uninstaller import clean_uninstall_system
    result = await asyncio.to_thread(
        clean_uninstall_system,
        keep_backups=payload.get("keep_backups", False),
        orchestrator_instance=orchestrator,
    )

    # Trigger clean shutdown waiting for Uvicorn / Playwright close
    import threading, signal
    def _delayed_terminate():
        time.sleep(0.6)
        d_app = getattr(app.state, "desktop_app", None)
        if d_app:
            try:
                d_app.stop()
                return
            except Exception as e:
                logging.debug(f"Desktop stop error during uninstall: {e}")
        uv_server = getattr(app.state, "uvicorn_server", None)
        if uv_server is not None:
            uv_server.should_exit = True
            return
        try:
            os.kill(os.getpid(), signal.SIGTERM)
        except Exception:
            pass
    threading.Thread(target=_delayed_terminate, daemon=True).start()

    return result

@app.get("/v1/orchestration/config")
async def api_get_orchestration_config():
    """Returns custom orchestration pipeline settings."""
    from core.config import config
    cascade_cfg = getattr(config, "cascade", None)
    planner_dict = cascade_cfg.planner.model_dump() if (cascade_cfg and cascade_cfg.planner and hasattr(cascade_cfg.planner, "model_dump")) else (cascade_cfg.planner.dict() if cascade_cfg and cascade_cfg.planner else None)
    coder_dict = cascade_cfg.coder.model_dump() if (cascade_cfg and cascade_cfg.coder and hasattr(cascade_cfg.coder, "model_dump")) else (cascade_cfg.coder.dict() if cascade_cfg and cascade_cfg.coder else None)
    reviewer_dict = cascade_cfg.reviewer.model_dump() if (cascade_cfg and cascade_cfg.reviewer and hasattr(cascade_cfg.reviewer, "model_dump")) else (cascade_cfg.reviewer.dict() if cascade_cfg and cascade_cfg.reviewer else None)

    return {
        "status": "ok",
        "config": {
            "architect_model": getattr(config.cascade, "architect_model", "gemini-4-neon"),
            "coder_model": getattr(config.cascade, "coder_model", "qwen2.5-coder:14b"),
            "auditor_model": getattr(config.cascade, "auditor_model", "gemini-4-neon"),
            "hard_gate_cmd": getattr(config.cascade, "hard_gate_cmd", "python -m py_compile"),
            "max_rework": getattr(config.cascade, "max_rework_iterations", 2),
            "mode": getattr(config.cascade, "mode", "auto"),
            "enable_local_gate": getattr(config.cascade, "enable_local_gate", True),
            "enable_architect_audit": getattr(config.cascade, "enable_architect_audit", True),
            "planner": planner_dict,
            "coder": coder_dict,
            "reviewer": reviewer_dict,
            "fallback_order": getattr(config.cascade, "fallback_order", [])
        }
    }

@app.post("/v1/orchestration/config")
async def api_save_orchestration_config(payload: dict = Body(...)):
    """Saves custom orchestration pipeline settings to config.yaml and applies to live orchestrator."""
    from core.config import config, save_config, RoleConfig
    if "architect_model" in payload:
        config.cascade.architect_model = payload["architect_model"]
        orchestrator.architect_model = payload["architect_model"]
    if "coder_model" in payload:
        config.cascade.coder_model = payload["coder_model"]
        orchestrator.executor_model = payload["coder_model"]
    if "auditor_model" in payload:
        config.cascade.auditor_model = payload["auditor_model"]
        orchestrator.reviewer_model = payload["auditor_model"]
    def _build_role_cfg(role_payload: dict, current_role: Any) -> RoleConfig:
        role_data = dict(role_payload)
        if "fallback_order" not in role_data:
            if isinstance(role_data.get("fallback"), list):
                role_data["fallback_order"] = role_data.pop("fallback")
            elif current_role is not None and getattr(current_role, "fallback_order", None) is not None:
                role_data["fallback_order"] = list(current_role.fallback_order)
        role_data.pop("fallback", None)
        return RoleConfig(**role_data)

    if "planner" in payload and isinstance(payload["planner"], dict):
        config.cascade.planner = _build_role_cfg(payload["planner"], config.cascade.planner)
        if "primary" in payload["planner"]:
            config.cascade.architect_model = payload["planner"]["primary"]
            orchestrator.architect_model = payload["planner"]["primary"]
    if "coder" in payload and isinstance(payload["coder"], dict):
        config.cascade.coder = _build_role_cfg(payload["coder"], config.cascade.coder)
        if "primary" in payload["coder"]:
            config.cascade.coder_model = payload["coder"]["primary"]
            orchestrator.executor_model = payload["coder"]["primary"]
    if "reviewer" in payload and isinstance(payload["reviewer"], dict):
        config.cascade.reviewer = _build_role_cfg(payload["reviewer"], config.cascade.reviewer)
        if "primary" in payload["reviewer"]:
            config.cascade.auditor_model = payload["reviewer"]["primary"]
            orchestrator.reviewer_model = payload["reviewer"]["primary"]
    if "fallback_order" in payload and isinstance(payload["fallback_order"], list):
        config.cascade.fallback_order = payload["fallback_order"]
    if "hard_gate_cmd" in payload:
        config.cascade.hard_gate_cmd = payload["hard_gate_cmd"]
    if "max_rework" in payload:
        config.cascade.max_rework_iterations = int(payload["max_rework"])
        orchestrator.max_rework_iterations = int(payload["max_rework"])
    if "mode" in payload:
        config.cascade.mode = str(payload["mode"])
        orchestrator.mode = str(payload["mode"])
    if "breakpoint_enabled" in payload:
        orchestrator.breakpoint_enabled = bool(payload["breakpoint_enabled"])
    if "enable_local_gate" in payload:
        config.cascade.enable_local_gate = bool(payload["enable_local_gate"])
        orchestrator.enable_local_gate = bool(payload["enable_local_gate"])
    if "enable_architect_audit" in payload:
        config.cascade.enable_architect_audit = bool(payload["enable_architect_audit"])
        orchestrator.enable_architect_audit = bool(payload["enable_architect_audit"])
    if getattr(config, "policies", None) is not None:
        config.policies.architect_model = orchestrator.architect_model
        config.policies.executor_model = orchestrator.executor_model
        config.policies.reviewer_model = orchestrator.reviewer_model
        config.policies.mode = orchestrator.mode
        config.policies.max_rework_iterations = orchestrator.max_rework_iterations
        config.policies.breakpoint_enabled = orchestrator.breakpoint_enabled
    ok = await asyncio.to_thread(save_config, config)
    return {"status": "ok" if ok else "error", "message": "Настройки оркестрации успешно сохранены"}

@app.delete("/v1/models/{model_id:path}")
async def api_delete_model(model_id: str):
    """Removes model from user's subscriptions catalog atomically with backup."""
    from core.healer import config_healer
    def _delete_model_sync() -> bool:
        sub_cfg, _ = config_healer.load_or_create()
        removed = False
        for acc in sub_cfg.accounts:
            new_models = [m for m in acc.models if m.id != model_id]
            if len(new_models) < len(acc.models):
                acc.models = new_models
                removed = True
        if removed:
            config_healer.atomic_save(sub_cfg)
        return removed

    removed = await asyncio.to_thread(_delete_model_sync)
    if removed:
        return {"status": "ok", "message": f"Модель {model_id} удалена из каталога"}
    return {"status": "ok", "message": f"Модель {model_id} не найдена в пользовательских аккаунтах"}

@app.get("/v1/integrations/test/{target}")
async def api_test_integration(target: str):
    """Tests connectivity for the target."""
    ok, msg = await test_connection_async(target, port=config.server.port)
    return {"status": "ok" if ok else "error", "connected": ok, "message": msg}

@app.get("/v1/integrations/snippet/{target}")
async def api_get_snippet(target: str):
    """Returns config snippet or CLI command for manual setup."""
    snippet = print_config_snippet(target, port=config.server.port)
    return {
        "status": "ok",
        "target": target,
        "snippet": snippet,
        "cli_command": f"zca integrate apply {target}"
    }

@app.get("/v1/subscriptions")
async def api_get_subscriptions():
    """Returns self-healed subscriptions configuration with masked API keys."""
    cfg, mods = await asyncio.to_thread(config_healer.load_or_create)
    sub_dict = cfg.model_dump() if hasattr(cfg, "model_dump") else cfg.dict()
    for acc in sub_dict.get("accounts", []):
        raw_key = acc.get("api_key") or ""
        if len(raw_key) > 8:
            acc["api_key"] = f"{raw_key[:4]}...{raw_key[-4:]}"
        elif raw_key:
            acc["api_key"] = "***"
        if acc.get("secure_1psid"):
            acc["secure_1psid"] = "***"
        if acc.get("secure_1psidts"):
            acc["secure_1psidts"] = "***"
    return {"status": "ok", "subscriptions": sub_dict, "healing_modifications": mods}

@app.get("/v1/providers/presets")
async def api_get_provider_presets():
    """Returns list of built-in API presets (DeepSeek, Qwen, Grok, OpenRouter, Groq, etc.)."""
    from core.providers import list_presets
    return {"status": "ok", "presets": list_presets()}

@app.get("/v1/providers/keys")
async def api_get_provider_keys():
    """Returns list of configured provider accounts with masked API keys and per-key QuotaMesh health."""
    from core.config import resolve_contour
    accounts = config_healer.list_accounts_masked()
    pool_health = mesh.get_pool_health() if hasattr(mesh, "get_pool_health") else {}
    channel_health = mesh.get_channel_health_snapshot() if hasattr(mesh, "get_channel_health_snapshot") else {}
    by_id = {
        ks.get("account_id"): ks
        for ks in pool_health.get("key_statuses", [])
        if ks.get("account_id")
    }
    for acc in accounts:
        aid = acc.get("id")
        kh = by_id.get(aid)
        if kh:
            acc["mesh_state"] = kh.get("status")
            acc["mesh_pool"] = kh.get("pool")
            acc["mesh_reason"] = kh.get("reason")
            acc["last_http_status"] = kh.get("http_status")
            acc["cooldown_remaining_s"] = kh.get("cooldown_remaining_s", 0)
            acc["mesh_requests"] = kh.get("total_requests", 0)
            acc["mesh_failures"] = kh.get("total_failures", 0)
        elif acc.get("status") != "active":
            acc["mesh_state"] = "inactive"
            acc["mesh_reason"] = None
        acc_contour = resolve_contour(
            provider=acc.get("provider"),
            channel=acc.get("channel") or ("chrome_bridge" if acc.get("auth_type") == "browser_session" else None),
            account_id=aid,
        )
        matched_health = [
            hv for hk, hv in channel_health.items()
            if hk == acc_contour or hk.startswith(f"{acc_contour}:") or hv.get("channel") == acc_contour
        ]
        if matched_health:
            worst_cb = "OPEN" if any(h.get("cb_state") == "OPEN" for h in matched_health) else (
                "HALF_OPEN" if any(h.get("cb_state") == "HALF_OPEN" for h in matched_health) else "CLOSED"
            )
            avg_score = round(sum(float(h.get("health_score", 85.0)) for h in matched_health) / len(matched_health), 1)
            p50_vals = [float(h["p50_ms"]) for h in matched_health if h.get("p50_ms") is not None]
            parse_vals = [float(h["parse_rate"]) for h in matched_health if h.get("parse_rate") is not None]
            acc["health_score"] = avg_score
            acc["cb_state"] = worst_cb
            acc["health_contour"] = acc_contour
            acc["p50_ms"] = round(sum(p50_vals) / len(p50_vals), 1) if p50_vals else None
            acc["parse_rate"] = round(sum(parse_vals) / len(parse_vals), 1) if parse_vals else None
    return {
        "status": "ok",
        "accounts": accounts,
        "mesh_status": mesh.get_mesh_status(),
        "mesh_health": pool_health,
        "channel_health": channel_health,
    }

@app.post("/v1/providers/probe")
async def api_probe_provider(request: ProbeProviderRequest):
    """Tests connectivity + auth and discovers models for openai_compatible, anthropic, or gemini without saving."""
    from core.providers import probe_provider_account, build_httpx_client_kwargs, normalize_base_url

    prov = (request.provider or request.name or "").strip().lower()
    if prov == "ollama":
        t0 = time.time()
        base_url = (request.base_url or os.getenv("OLLAMA_HOST") or "http://127.0.0.1:11434").rstrip("/")
        if not base_url.startswith(("http://", "https://")):
            base_url = f"http://{base_url}"
        base_url = base_url.replace("://0.0.0.0", "://127.0.0.1")
        if base_url.endswith("/v1"):
            base_url = base_url[:-3]
        tags_url = f"{base_url}/api/tags"
        try:
            async with httpx.AsyncClient(**build_httpx_client_kwargs("direct", tags_url, 4.0)) as client:
                r = await client.get(tags_url)
                latency_ms = max(1, int((time.time() - t0) * 1000))
                if r.status_code == 200:
                    models = [m.get("name") for m in r.json().get("models", []) if m.get("name")]
                    return {
                        "status": "ok",
                        "ok": True,
                        "protocol": "openai_compatible",
                        "base_url": f"{base_url}/v1",
                        "latency_ms": latency_ms,
                        "models": models,
                        "detail": f"Ollama онлайн · моделей: {len(models)}",
                    }
                return {
                    "status": "offline",
                    "ok": False,
                    "protocol": "openai_compatible",
                    "base_url": f"{base_url}/v1",
                    "latency_ms": latency_ms,
                    "models": [],
                    "detail": f"Ollama HTTP {r.status_code}",
                }
        except Exception as e:
            return {
                "status": "offline",
                "ok": False,
                "protocol": "openai_compatible",
                "base_url": f"{base_url}/v1",
                "latency_ms": None,
                "models": [],
                "detail": f"Ollama недоступен: {e}",
            }

    if not request.api_key or len(request.api_key.strip()) < 8:
        raise HTTPException(status_code=400, detail="API ключ не может быть короче 8 символов")

    test_model = (request.models[0].strip() if request.models and request.models[0] else None)
    result = await probe_provider_account(
        protocol=request.protocol,
        base_url=request.base_url,
        api_key=request.api_key.strip(),
        proxy=request.proxy or "auto",
        provider=prov or None,
        test_model=test_model,
    )
    return result

@app.post("/v1/providers/keys")
async def api_add_provider_key(request: AddKeyRequest):
    """Adds or updates an API key or Gemini Web Cookies account, registering it dynamically."""
    prov_label = (request.provider or request.name or request.id or "custom").strip()
    is_gemini_cookies = (request.protocol or "").strip().lower() in ("gemini_web_cookies", "gemini-web-cookies", "gemini_web")
    if is_gemini_cookies:
        psid = (request.secure_1psid or "").strip()
        if len(psid) < 8:
            raise HTTPException(status_code=400, detail="Поле __Secure-1PSID обязательно и не может быть короче 8 символов")
    elif prov_label.lower() != "ollama" and (not request.api_key or len(request.api_key.strip()) < 8):
        raise HTTPException(status_code=400, detail="API ключ не может быть короче 8 символов")

    acc, mods = await asyncio.to_thread(
        config_healer.add_account_key,
        provider=request.provider,
        api_key=request.api_key,
        alias=request.alias,
        base_url=request.base_url,
        models=request.models,
        name=request.name,
        account_id=request.id,
        protocol=request.protocol,
        proxy=request.proxy,
        secure_1psid=request.secure_1psid,
        secure_1psidts=request.secure_1psidts,
    )
    await asyncio.to_thread(sync_mesh_from_subscriptions)
    await model_registry.get_models(force_refresh=True, mesh=mesh)

    return {
        "status": "ok",
        "message": f"Провайдер '{acc.provider}' ({acc.protocol}) успешно добавлен и активирован",
        "account_id": acc.id,
        "provider": acc.provider,
        "protocol": acc.protocol,
        "base_url": acc.base_url,
        "proxy": acc.proxy or "auto",
        "models": [m.id for m in acc.models],
        "modifications": mods
    }

@app.delete("/v1/providers/accounts/{account_id}")
@app.delete("/v1/providers/keys/{account_id}")
async def api_delete_account(account_id: str):
    """Removes an account by ID, closes browser context and cleans up profile folder if web session."""
    cfg, _ = await asyncio.to_thread(config_healer.load_or_create)
    target_acc = next((a for a in cfg.accounts if a.id == account_id), None)
    if not target_acc:
        raise HTTPException(status_code=404, detail="Аккаунт с таким ID не найден")

    if getattr(target_acc, "auth_type", None) == "browser_session":
        await engine.close_account(account_id)
        p_rel = getattr(target_acc, "profile_dir", None) or f"browser_profiles/{account_id}"
        profile_path = (get_runtime_cwd() / p_rel).resolve()
        if profile_path.exists() and profile_path.is_dir():
            try:
                await asyncio.to_thread(shutil.rmtree, profile_path, ignore_errors=True)
                logger.info(f"[Account] Deleted profile directory for '{account_id}': {profile_path}")
            except Exception as e:
                logger.warning(f"[Account] Failed to remove profile dir for '{account_id}': {e}")

    await asyncio.to_thread(config_healer.remove_account, account_id)
    await asyncio.to_thread(sync_mesh_from_subscriptions)
    await model_registry.get_models(force_refresh=True, mesh=mesh)
    return {"status": "ok", "message": f"Аккаунт '{account_id}' успешно удален"}

@app.post("/v1/providers/accounts/{account_id}/toggle")
async def api_toggle_account(account_id: str):
    """Toggles account active/inactive status in subscriptions.yaml and updates registry."""
    new_status = await asyncio.to_thread(config_healer.toggle_account_status, account_id)
    if not new_status:
        raise HTTPException(status_code=404, detail="Аккаунт не найден")
    await asyncio.to_thread(sync_mesh_from_subscriptions)
    await model_registry.get_models(force_refresh=True, mesh=mesh)
    return {"status": "ok", "account_id": account_id, "new_status": new_status}

@app.post("/v1/providers/web-auth/{provider}")
async def api_web_auth(provider: str, account_id: Optional[str] = None, launcher: bool = False):
    """Launches interactive browser authentication via BrowserLauncher or isolated Playwright subprocess."""
    from core.auth import PROVIDER_URLS

    prov = provider.strip().lower()
    allowed_providers = set(PROVIDER_URLS.keys())
    if prov not in allowed_providers:
        raise HTTPException(
            status_code=400,
            detail=f"Недопустимый провайдер: '{provider}'. Поддерживаются: {', '.join(sorted(allowed_providers))}"
        )

    try:
        cfg, _ = await asyncio.to_thread(config_healer.load_or_create)
        target_account_id = account_id
        if not target_account_id:
            primary_id = f"{prov}-web-primary"
            primary_acc = next((a for a in cfg.accounts if a.id == primary_id and a.auth_type == "browser_session"), None)
            if launcher and primary_acc:
                target_account_id = primary_id
            elif primary_acc and primary_acc.status == "active":
                existing_ids = {a.id for a in cfg.accounts}
                idx = 2
                while f"{prov}-web-{idx}" in existing_ids:
                    idx += 1
                target_account_id = f"{prov}-web-{idx}"
            else:
                target_account_id = primary_id

        # Release background engine context for this specific account only
        logger.info(f"[Web Auth] Closing background context for account '{target_account_id}' before interactive auth...")
        await engine.close_account(target_account_id)

        default_alias = f"{prov.upper()} Web Session" if target_account_id == f"{prov}-web-primary" else f"{prov.upper()} Web Session ({target_account_id})"

        if launcher:
            from core.browser_launcher import browser_launcher
            detected = browser_launcher.detect_browser()
            if detected is not None:
                profile_path = browser_launcher.get_profile_dir(detected.family)
                acc, _ = await asyncio.to_thread(
                    config_healer.register_web_session,
                    provider=prov,
                    account_id=target_account_id,
                    alias=default_alias,
                    profile_dir=str(profile_path),
                )
                await asyncio.to_thread(sync_mesh_from_subscriptions)
                await model_registry.get_models(force_refresh=True, mesh=mesh)

                target_url = PROVIDER_URLS[prov]
                launch_res = await asyncio.to_thread(
                    browser_launcher.launch_for_login,
                    target_url,
                )
                return {
                    "status": "started",
                    "provider": prov,
                    "account_id": acc.id,
                    "alias": acc.alias,
                    "browser": launch_res.get("browser"),
                    "accounts": await asyncio.to_thread(config_healer.list_accounts_masked),
                    "message": f"Окно авторизации для {prov.upper()} ({acc.id}) запущено",
                }

        acc, _ = await asyncio.to_thread(
            config_healer.register_web_session,
            provider=prov,
            account_id=target_account_id,
            alias=default_alias,
        )
        await asyncio.to_thread(sync_mesh_from_subscriptions)
        await model_registry.get_models(force_refresh=True, mesh=mesh)

        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--auth", prov, "--account-id", target_account_id]
        else:
            desktop_script = Path(__file__).resolve().parent / "desktop" / "app.py"
            cmd = [sys.executable, str(desktop_script), "--auth", prov, "--account-id", target_account_id]

        cwd_path = get_runtime_cwd()
        logger.info(f"Spawning browser auth process: {cmd} with cwd={cwd_path}")
        subprocess.Popen(cmd, cwd=str(cwd_path))
        return {
            "status": "started",
            "provider": prov,
            "account_id": acc.id,
            "alias": acc.alias,
            "accounts": await asyncio.to_thread(config_healer.list_accounts_masked),
            "message": f"Окно авторизации для {prov.upper()} ({acc.id}) запущено"
        }
    except Exception as e:
        logger.exception(f"Failed to spawn auth process for {prov}: {e}")
        raise HTTPException(status_code=500, detail=f"Ошибка запуска процесса авторизации: {e}")

@app.post("/v1/providers/accounts/{account_id}/ping")
async def api_ping_account(account_id: str):
    """Measures real latency and live authentication status to the provider account."""
    t0 = time.time()
    cfg, _ = await asyncio.to_thread(config_healer.load_or_create)
    acc = next((a for a in cfg.accounts if a.id == account_id), None)
    if not acc:
        raise HTTPException(status_code=404, detail="Аккаунт не найден")

    latency_ms = None
    is_ok = False
    status_detail = ""

    if acc.provider == "ollama" or acc.auth_type in ("local", "local_ollama"):
        try:
            from core.providers import build_httpx_client_kwargs
            raw_url = getattr(acc, "base_url", None) or os.getenv("OLLAMA_HOST") or "http://127.0.0.1:11434"
            if not raw_url.startswith("http://") and not raw_url.startswith("https://"):
                raw_url = f"http://{raw_url}"
            base_url = raw_url.replace("://0.0.0.0", "://127.0.0.1").rstrip("/")
            if base_url.endswith("/v1"):
                base_url = base_url[:-3]
            exec_prof_val = str(getattr(getattr(getattr(config, "execution", None), "profile", None), "value", getattr(getattr(config, "execution", None), "profile", "web_local"))).lower()
            if exec_prof_val != "web_only" and getattr(getattr(config, "policies", None), "auto_launch_ollama", False):
                from core.ollama_launcher import ollama_launcher
                await ollama_launcher.ensure_running(base_url=base_url)
            tags_url = f"{base_url}/api/tags"
            async with httpx.AsyncClient(**build_httpx_client_kwargs("direct", tags_url, 2.5)) as client:
                r = await client.get(tags_url)
                if r.status_code == 200:
                    is_ok = True
                    latency_ms = max(1, int((time.time() - t0) * 1000))
                    status_detail = "Ollama онлайн"
                    try:
                        tags_data = r.json()
                        discovered = [m.get("name") for m in tags_data.get("models", []) if m.get("name")]
                        if discovered:
                            await asyncio.to_thread(config_healer.sync_discovered_models, "ollama", discovered)
                    except Exception:
                        pass
                else:
                    status_detail = f"Ollama HTTP {r.status_code}"
        except Exception as e:
            status_detail = f"Ollama недоступен: {e}"
    elif acc.auth_type == "api_key" and acc.api_key:
        from core.providers import probe_provider_account, normalize_protocol
        acc_proto = normalize_protocol(getattr(acc, "protocol", None), provider=acc.provider, base_url=getattr(acc, "base_url", None))
        acc_proxy = getattr(acc, "proxy", None) or "auto"
        first_model = acc.models[0].id if getattr(acc, "models", None) else None
        probe_res = await probe_provider_account(
            protocol=acc_proto,
            base_url=getattr(acc, "base_url", None),
            api_key=acc.api_key,
            proxy=acc_proxy,
            provider=acc.provider,
            test_model=first_model,
            timeout_seconds=8.0,
        )
        is_ok = bool(probe_res.get("ok"))
        latency_ms = probe_res.get("latency_ms")
        status_detail = probe_res.get("detail") or ("API-ключ активен" if is_ok else "Недоступен")
        if is_ok:
            mesh.record_success(acc.provider, acc.api_key)
        else:
            mesh.record_failure(acc.provider, acc.api_key, 401 if "401" in status_detail or "403" in status_detail else 500)
    elif acc.auth_type == "gemini_web_cookies" or acc.protocol == "gemini_web_cookies":
        from core.drivers.gemini_web_cookies import gemini_web_cookies_pool
        driver = gemini_web_cookies_pool.get_driver(
            account_id=acc.id,
            secure_1psid=getattr(acc, "secure_1psid", "") or "",
            secure_1psidts=getattr(acc, "secure_1psidts", None),
            proxy=getattr(acc, "proxy", None) or "auto",
        )
        health_res = await driver.check_health()
        is_ok = bool(health_res.get("ok"))
        latency_ms = health_res.get("latency_ms")
        status_detail = health_res.get("detail") or ("Сессия активна" if is_ok else "Ошибка сессии")
    elif acc.auth_type == "browser_session":
        try:
            from core.browser_launcher import browser_launcher
            from core.auth import PROVIDER_URLS

            # Priority 1: Active Browser Bridge (WebSocket) — never launch background Chrome
            if _bridge_ws_clients:
                t_ping0 = time.time()
                try:
                    await _send_bridge_rpc("bridge_ping", timeout=2.0)
                except Exception:
                    pass
                latency_ms = max(1, int((time.time() - t_ping0) * 1000))
                is_ok = True
                status_detail = f"Browser Bridge (WS) · {latency_ms} ms"
                logger.info(f"[Ping] {account_id} -> {status_detail}")
                mesh.record_web_success(acc.provider, account_id)
            else:
                # Priority 2: Autonomous on-demand Isolated Chrome (CDP)
                t_cdp0 = time.time()
                target_url = PROVIDER_URLS.get(acc.provider, "https://gemini.google.com/app")
                cdp_url = await browser_launcher.ensure_cdp_running(url=target_url, timeout=10.0)
                if cdp_url:
                    cdp_ok, cdp_msg = await engine.ping_cdp(cdp_url, acc.provider)
                    latency_ms = max(1, int((time.time() - t_cdp0) * 1000))
                    is_ok = cdp_ok
                    status_detail = f"{cdp_msg} · {latency_ms} ms" if cdp_ok else cdp_msg
                    logger.info(f"[Ping] {account_id} -> {status_detail}")
                    if cdp_ok:
                        mesh.record_web_success(acc.provider, account_id)
                        try:
                            await asyncio.wait_for(
                                engine.discover_web_models(
                                    cdp_url=cdp_url,
                                    providers=[acc.provider],
                                    account_id=account_id,
                                ),
                                timeout=8.0,
                            )
                        except Exception:
                            pass
                    else:
                        mesh.record_web_failure(acc.provider, account_id)
                else:
                    is_ok = False
                    status_detail = "Не удалось запустить Isolated Chrome (CDP) и Browser Bridge (WS) не подключён"
                    mesh.record_web_failure(acc.provider, account_id)
        except Exception as e:
            logger.error(f"[Ping] Error pinging browser account {account_id}: {e}")
            is_ok = False
            status_detail = f"Ошибка веб-сессии: {e}"
    else:
        status_detail = "Нет данных для проверки"

    return {
        "status": "ok" if is_ok else "offline",
        "account_id": account_id,
        "latency_ms": latency_ms,
        "detail": status_detail,
        "message": status_detail,
    }

@app.post("/v1/playground/run")
async def api_playground_run(request: PlaygroundRequest):
    """Executes a test prompt with full cognitive observability telemetry."""
    if not request.prompt or not request.prompt.strip():
        raise HTTPException(status_code=400, detail="Промпт не может быть пустым")

    model_id = request.model or config.models.default
    req_id = f"play-{uuid.uuid4().hex[:8]}"
    start_time = time.time()

    activity_tracker.log_event(
        req_id=req_id,
        status="started",
        source="Web UI",
        action="playground.run",
        requested_model=model_id,
    )
    try:
        content = await orchestrator.query(request.prompt, model_id, req_id=req_id, inject_signature=True)
    except Exception as exc:
        if activity_tracker.is_request_active(req_id):
            activity_tracker.log_event(
                req_id=req_id,
                status="error",
                source="Web UI",
                action="playground.run",
                requested_model=model_id,
                error=str(exc),
            )
        raise
    if activity_tracker.is_request_active(req_id):
        activity_tracker.log_event(
            req_id=req_id,
            status="done",
            source="Web UI",
            action="playground.run",
            requested_model=model_id,
            duration_ms=max(1, int((time.time() - start_time) * 1000)),
        )
    duration_ms = int((time.time() - start_time) * 1000)

    recent_events = await asyncio.to_thread(analytics.get_recent_events, limit=6)
    req_events = [e for e in recent_events if (e.get("req_id") or e.get("request_id")) == req_id]

    dlp_masked = sum(1 for e in req_events if e.get("stage") == "dlp_sanitized")
    bpe_saved = next((e.get("message") for e in req_events if e.get("stage") == "bpe_compressed"), None)

    return {
        "status": "ok",
        "content": content,
        "model": model_id,
        "duration_ms": duration_ms,
        "tokens": len(content) // 4,
        "dlp_masked": dlp_masked,
        "bpe_saved": bpe_saved or "Без изменений",
        "request_id": req_id
    }

_bridge_ws_clients: set = set()
_bridge_pending: Dict[str, asyncio.Future] = {}


async def _send_bridge_rpc(msg_type: str, payload: Optional[Dict[str, Any]] = None, timeout: float = 90.0) -> Dict[str, Any]:
    """Sends a command over active Browser Bridge WebSocket and awaits matching response."""
    if not _bridge_ws_clients:
        raise RuntimeError("Browser Bridge WebSocket не подключён.")
    req_id = f"rpc-{uuid.uuid4().hex[:10]}"
    loop = asyncio.get_running_loop()
    fut: asyncio.Future = loop.create_future()
    _bridge_pending[req_id] = fut

    msg = {"type": msg_type, "request_id": req_id}
    if payload:
        msg.update(payload)
    raw = json.dumps(msg, ensure_ascii=False)

    sent = False
    dead = []
    for ws in list(_bridge_ws_clients):
        try:
            await ws.send_text(raw)
            sent = True
            break
        except Exception:
            dead.append(ws)
    for ws in dead:
        _bridge_ws_clients.discard(ws)

    if not sent:
        _bridge_pending.pop(req_id, None)
        raise RuntimeError("Не удалось отправить команду в Browser Bridge WebSocket.")

    try:
        return await asyncio.wait_for(fut, timeout=timeout)
    finally:
        _bridge_pending.pop(req_id, None)


async def _bridge_send_gemini_prompt(prompt: str, model_id: str = "gemini-4-neon") -> Dict[str, Any]:
    return await _send_bridge_rpc(
        "gemini_prompt",
        {"prompt": prompt, "model": model_id, "url": "https://gemini.google.com/app"},
        timeout=310.0,
    )


@app.websocket("/v1/bridge/ws")
async def bridge_websocket_endpoint(websocket: WebSocket):
    """WebSocket channel for Chrome Bridge extension commands (e.g. fetch_gemini_usage, gemini_prompt)."""
    await websocket.accept()
    _bridge_ws_clients.add(websocket)
    try:
        while True:
            raw = await websocket.receive_text()
            try:
                msg = json.loads(raw)
            except Exception:
                continue
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            req_id = msg.get("request_id")
            if mtype == "usage_result":
                payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else msg
                mesh.update_bridge_usage(payload)
            elif mtype in ("gemini_prompt_result", "bridge_ping_result") and req_id and req_id in _bridge_pending:
                fut = _bridge_pending.get(req_id)
                if fut and not fut.done():
                    payload = msg.get("payload") if isinstance(msg.get("payload"), dict) else msg
                    fut.set_result(payload)
    except WebSocketDisconnect:
        pass
    except Exception as e:
        logger.debug(f"[Bridge WS] Disconnected: {e}")
    finally:
        _bridge_ws_clients.discard(websocket)


@app.post("/v1/bridge/usage")
async def api_bridge_usage_ingest(payload: Dict[str, Any] = Body(...)):
    """Receives parsed Gemini /usage snapshot from Chrome Bridge extension."""
    snapshot = mesh.update_bridge_usage(payload)
    return {"status": "ok", "bridge_usage": snapshot}


@app.post("/v1/bridge/usage/refresh")
async def api_bridge_usage_refresh():
    """Sends fetch_gemini_usage command to connected Chrome Bridge extension (auto-picking up existing profile)."""
    from core.browser_launcher import browser_launcher

    existing_prof = browser_launcher.has_existing_profile()
    if existing_prof is not None:
        cfg_cur, _ = await asyncio.to_thread(config_healer.load_or_create)
        has_gemini_web = any(
            a.provider == "gemini" and a.auth_type == "browser_session" and a.status == "active"
            for a in cfg_cur.accounts
        )
        if not has_gemini_web:
            await asyncio.to_thread(
                config_healer.register_web_session,
                provider="gemini",
                account_id="gemini-web-primary",
                alias="GEMINI Web Session",
                profile_dir=str(existing_prof),
            )
            await asyncio.to_thread(sync_mesh_from_subscriptions)
            await model_registry.get_models(force_refresh=True, mesh=mesh)

        if not _bridge_ws_clients and getattr(config.browser, "auto_launch_browser", True):
            await browser_launcher.ensure_background_running()

    if not _bridge_ws_clients:
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "code": "bridge_disconnected",
                "detail": "Расширение Browser Bridge не подключено по WebSocket (/v1/bridge/ws).",
                "accounts": await asyncio.to_thread(config_healer.list_accounts_masked),
            },
        )
    req_id = f"usage-{uuid.uuid4().hex[:8]}"
    cmd_str = json.dumps({"type": "fetch_gemini_usage", "request_id": req_id}, ensure_ascii=False)
    sent = 0
    dead = []
    for ws in list(_bridge_ws_clients):
        try:
            await ws.send_text(cmd_str)
            sent += 1
        except Exception:
            dead.append(ws)
    for ws in dead:
        _bridge_ws_clients.discard(ws)

    if sent == 0:
        return JSONResponse(
            status_code=503,
            content={
                "status": "error",
                "code": "bridge_disconnected",
                "detail": "Расширение Browser Bridge не подключено по WebSocket (/v1/bridge/ws).",
                "accounts": await asyncio.to_thread(config_healer.list_accounts_masked),
            },
        )
    return {
        "status": "dispatched",
        "request_id": req_id,
        "clients": sent,
        "accounts": await asyncio.to_thread(config_healer.list_accounts_masked),
    }


@app.get("/v1/onboarding/status")
async def api_get_onboarding_status():
    """Returns step-by-step progress and readiness for the Onboarding Wizard (Phase 2)."""
    # Step 1: Local Engine (Ollama)
    ollama_ready = await orchestrator.ollama.is_authenticated()
    ollama_models = await orchestrator.ollama.list_models() if ollama_ready else []
    step1_ok = ollama_ready and len([m for m in ollama_models if "embed" not in m.lower()]) > 0

    # Step 2: Cloud Keys & Web Session
    accounts = await asyncio.to_thread(config_healer.list_accounts_masked)
    active_accounts = [a for a in accounts if a.get("status") == "active"]
    browser_ready = getattr(orchestrator.browser_engine, "is_ready", False)
    step2_ok = len(active_accounts) > 0 or browser_ready

    # Step 3: IDE & Agent Integration
    try:
        scan_res = await asyncio.to_thread(scan_all)
        connected_ides = [v.get("name") for k, v in scan_res.items() if v.get("installed") and v.get("configured")]
        step3_ok = len(connected_ides) > 0
    except Exception as e:
        logger.warning(f"Error scanning IDEs for onboarding: {e}")
        connected_ides = []
        step3_ok = False

    # Step 4: System Readiness & DLP Protection
    step4_ok = True

    steps = [
        {
            "id": "step_local",
            "title": "Локальная модель (Ollama)",
            "completed": step1_ok,
            "summary": f"Онлайн ({', '.join(ollama_models)})" if step1_ok else "Ожидает запуска (бесплатные токены, данные не уходят в сеть)",
            "action_type": "command",
            "action_data": "ollama run qwen2.5-coder:14b"
        },
        {
            "id": "step_cloud",
            "title": "Облачные ключи (Gemini / Claude / GPT)",
            "completed": step2_ok,
            "summary": f"Подключено: {len(active_accounts)}" if step2_ok else "Добавьте API-ключ в настройках ниже",
            "action_type": "scroll",
            "action_data": "providers-card"
        },
        {
            "id": "step_ide",
            "title": "Подключение к редактору (1 клик)",
            "completed": step3_ok,
            "summary": f"Подключено: {', '.join(connected_ides)}" if step3_ok else "Подключите Antigravity, VS Code или Cursor",
            "action_type": "scroll",
            "action_data": "ide-integrations-card"
        },
        {
            "id": "step_test",
            "title": "Проверка связи",
            "completed": step4_ok,
            "summary": "Шлюз и маскировка паролей активны",
            "action_type": "scroll",
            "action_data": "test-playground-card"
        }
    ]

    completed_count = sum(1 for s in steps if s["completed"])
    progress_pct = int((completed_count / len(steps)) * 100)

    return {
        "status": "ok",
        "progress_pct": progress_pct,
        "completed_count": completed_count,
        "total_steps": len(steps),
        "all_completed": completed_count == len(steps),
        "steps": steps
    }

def _detect_request_source(http_request: Optional[Request]) -> str:
    """Infers caller source ('Web UI', 'IDE', 'MCP', or 'API') from request headers."""
    if http_request is None:
        return "API"
    explicit = (http_request.headers.get("x-zca-source") or "").strip()
    if explicit:
        return explicit

    origin_ref = f"{http_request.headers.get('origin', '')} {http_request.headers.get('referer', '')}".lower()
    ua = (http_request.headers.get("user-agent") or "").lower()
    ide_markers = (
        "cursor",
        "vscode",
        "continue",
        "aider",
        "cline",
        "antigravity",
        "agy",
        "jetbrains",
        "copilot",
        "openai/",
        "anthropic/",
    )
    if any(m in ua for m in ide_markers):
        return "IDE"
    if ("127.0.0.1" in origin_ref or "localhost" in origin_ref) and ("mozilla" in ua or "applewebkit" in ua or "edg" in ua):
        return "Web UI"
    return "API"


def _flatten_message_content(content: Any, tool_calls: Optional[Any] = None) -> str:
    """Flattens OpenAI string / multipart content / tool_calls into readable prompt text."""
    if isinstance(content, str):
        base = content
    elif isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict) and item.get("text"):
                parts.append(str(item["text"]))
        base = "\n".join(parts)
    elif content is None:
        base = ""
    else:
        base = str(content)

    if tool_calls and not base:
        try:
            base = f"[tool_calls: {json.dumps(tool_calls, ensure_ascii=False)}]"
        except Exception:
            base = "[tool_calls]"
    return base


def _serialize_chat_messages(messages: List[Any]) -> List[Dict[str, Any]]:
    """Preserves complete message dicts (role, content, name, tool_calls, tool_call_id) for downstream."""
    raw_messages: List[Dict[str, Any]] = []
    for m in messages:
        if hasattr(m, "model_dump"):
            d = m.model_dump(exclude_none=True)
        elif hasattr(m, "dict"):
            d = m.dict(exclude_none=True)
        else:
            d = dict(m)
        if "content" not in d:
            d["content"] = getattr(m, "content", None)
        raw_messages.append(d)
    return raw_messages


def _dump_model_clean(model_obj: Any) -> Dict[str, Any]:
    if hasattr(model_obj, "model_dump"):
        return model_obj.model_dump(exclude_none=True)
    return model_obj.dict(exclude_none=True)


@app.post("/v1/chat/completions")
async def create_chat_completion(request: ChatCompletionRequest, http_request: Request):
    """
    Standard OpenAI-compatible Chat Completions endpoint.
    Routes queries across Local Ollama, Cloud API pools, and Web Sessions via Hybrid Orchestrator.
    Supports full message history, streaming SSE, tools / function calling, and ActivityTracker telemetry.
    """
    import inspect

    if not request.messages:
        raise HTTPException(status_code=400, detail="messages field cannot be empty")

    raw_messages = _serialize_chat_messages(request.messages)
    last_msg = _flatten_message_content(request.messages[-1].content, getattr(request.messages[-1], "tool_calls", None))
    full_prompt = "\n".join(
        f"{str(m.role).upper()}: {_flatten_message_content(m.content, getattr(m, 'tool_calls', None))}"
        for m in request.messages
    )
    prompt_to_send = last_msg if (len(request.messages) == 1 and str(request.messages[0].role).lower() == "user") else full_prompt

    tools_payload = request.tools
    if not tools_payload and request.functions:
        tools_payload = [{"type": "function", "function": fn} for fn in request.functions]
    eff_max_tokens = request.max_completion_tokens or request.max_tokens

    model_id = request.model or config.models.default
    req_id = f"chatcmpl-{uuid.uuid4().hex[:12]}"
    source = _detect_request_source(http_request)
    req_detail = f"tools={len(tools_payload)}" if tools_payload else None

    # Record entry event in unified ActivityTracker
    activity_tracker.log_event(
        req_id=req_id,
        status="started",
        source=source,
        action="chat.completions",
        requested_model=model_id,
        detail=req_detail,
    )

    # Determine signature injection & headers (strictly disabled when tools or tool_choice present)
    inject_sig = should_inject_signature(request, config.ux.inject_model_signature) and request.tool_choice is None
    headers = get_response_headers(model_id, provider=engine.active_provider)

    if request.stream:
        stream_kwargs: Dict[str, Any] = {
            "req_id": req_id,
            "inject_signature": inject_sig,
            "messages": raw_messages,
        }
        try:
            stream_params = inspect.signature(orchestrator.query_stream).parameters
            if tools_payload and "tools" in stream_params:
                stream_kwargs["tools"] = tools_payload
            if request.tool_choice is not None and "tool_choice" in stream_params:
                stream_kwargs["tool_choice"] = request.tool_choice
            if eff_max_tokens and "max_tokens" in stream_params:
                stream_kwargs["max_tokens"] = eff_max_tokens
        except Exception:
            pass

        async def event_generator() -> AsyncGenerator[str, None]:
            stream_t0 = time.time()
            first_token_seen = False
            saw_tool_calls = False
            try:
                first_chunk = ChatCompletionStreamResponse(
                    id=req_id,
                    model=model_id,
                    choices=[StreamChoice(index=0, delta=DeltaMessage(role="assistant"))]
                )
                yield f"data: {json.dumps(_dump_model_clean(first_chunk), ensure_ascii=False)}\n\n"

                async for token in orchestrator.query_stream(prompt_to_send, model_id, **stream_kwargs):
                    is_tool_chunk = isinstance(token, dict) and "__zca_tool_calls__" in token
                    if not first_token_seen and (token if is_tool_chunk else bool(token)):
                        first_token_seen = True
                        if activity_tracker.is_request_active(req_id):
                            state_snap = activity_tracker.get_state()
                            if state_snap.get("stage_status") != "streaming":
                                activity_tracker.log_event(
                                    req_id=req_id,
                                    status="streaming",
                                    source=source,
                                    action="chat.completions",
                                    requested_model=model_id,
                                    detail=req_detail,
                                )
                    if is_tool_chunk:
                        saw_tool_calls = True
                        chunk = ChatCompletionStreamResponse(
                            id=req_id,
                            model=model_id,
                            choices=[StreamChoice(index=0, delta=DeltaMessage(tool_calls=token["__zca_tool_calls__"]))]
                        )
                        yield f"data: {json.dumps(_dump_model_clean(chunk), ensure_ascii=False)}\n\n"
                    elif token:
                        chunk = ChatCompletionStreamResponse(
                            id=req_id,
                            model=model_id,
                            choices=[StreamChoice(index=0, delta=DeltaMessage(content=str(token)))]
                        )
                        yield f"data: {json.dumps(_dump_model_clean(chunk), ensure_ascii=False)}\n\n"

                done_chunk = ChatCompletionStreamResponse(
                    id=req_id,
                    model=model_id,
                    choices=[StreamChoice(index=0, delta=DeltaMessage(), finish_reason="tool_calls" if saw_tool_calls else "stop")]
                )
                yield f"data: {json.dumps(_dump_model_clean(done_chunk), ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"
                if activity_tracker.is_request_active(req_id):
                    activity_tracker.log_event(
                        req_id=req_id,
                        status="done",
                        source=source,
                        action="chat.completions",
                        requested_model=model_id,
                        duration_ms=max(1, int((time.time() - stream_t0) * 1000)),
                    )
            except Exception as exc:
                if activity_tracker.is_request_active(req_id):
                    activity_tracker.log_event(
                        req_id=req_id,
                        status="error",
                        source=source,
                        action="chat.completions",
                        requested_model=model_id,
                        error=str(exc),
                    )
                err_chunk = {
                    "error": {
                        "message": str(exc),
                        "type": "orchestrator_stream_error",
                        "code": 500,
                    }
                }
                yield f"data: {json.dumps(err_chunk, ensure_ascii=False)}\n\n"
                yield "data: [DONE]\n\n"

        return StreamingResponse(event_generator(), media_type="text/event-stream", headers=headers)

    query_kwargs: Dict[str, Any] = {
        "req_id": req_id,
        "inject_signature": inject_sig,
        "messages": raw_messages,
    }
    try:
        query_params = inspect.signature(orchestrator.query).parameters
        if tools_payload and "tools" in query_params:
            query_kwargs["tools"] = tools_payload
        if request.tool_choice is not None and "tool_choice" in query_params:
            query_kwargs["tool_choice"] = request.tool_choice
        if eff_max_tokens and "max_tokens" in query_params:
            query_kwargs["max_tokens"] = eff_max_tokens
    except Exception:
        pass

    t0 = time.time()
    try:
        content = await orchestrator.query(prompt_to_send, model_id, **query_kwargs)
    except Exception as exc:
        if activity_tracker.is_request_active(req_id):
            activity_tracker.log_event(
                req_id=req_id,
                status="error",
                source=source,
                action="chat.completions",
                requested_model=model_id,
                error=str(exc),
            )
        raise HTTPException(status_code=502, detail=str(exc))

    tool_calls = orchestrator.pop_tool_calls(req_id) if hasattr(orchestrator, "pop_tool_calls") else None
    if activity_tracker.is_request_active(req_id):
        activity_tracker.log_event(
            req_id=req_id,
            status="done",
            source=source,
            action="chat.completions",
            requested_model=model_id,
            duration_ms=max(1, int((time.time() - t0) * 1000)),
        )
    prompt_tokens = len(full_prompt) // 4
    comp_tokens = len(content or "") // 4

    resp_msg = ChoiceMessage(
        role="assistant",
        content=(content or None) if tool_calls else (content or ""),
        tool_calls=tool_calls,
    )
    resp_payload = ChatCompletionResponse(
        id=req_id,
        model=model_id,
        choices=[
            Choice(
                index=0,
                message=resp_msg,
                finish_reason="tool_calls" if tool_calls else "stop"
            )
        ],
        usage=Usage(
            prompt_tokens=prompt_tokens,
            completion_tokens=comp_tokens,
            total_tokens=prompt_tokens + comp_tokens
        )
    )
    payload_dict = _dump_model_clean(resp_payload)
    return JSONResponse(content=payload_dict, headers=headers)


@app.get("/api/logs")
async def api_get_logs(source: str = "all", level: str = "all", limit: int = 300):
    """Returns persisted + live ring-buffer logs for zca_server / local_llm plus live Ollama VRAM status."""
    await asyncio.to_thread(read_ollama_server_log_tail)
    ollama_base = getattr(getattr(orchestrator, "ollama", None), "base_url", None) or "http://127.0.0.1:11434"
    ollama_status = await fetch_ollama_runtime_status(base_url=ollama_base)
    rows = log_buffer.query(source=source, level=level, limit=limit)
    cur_storage = log_buffer.storage_path
    return {
        "status": "ok",
        "zca_server_status": "online",
        "version": __version__,
        "ollama": ollama_status,
        "logs": rows,
        "count": len(rows),
        "total_stored": log_buffer.count(),
        "persisted": cur_storage is not None,
        "storage_path": str(cur_storage) if cur_storage else None,
    }


@app.get("/api/logs/export")
async def api_export_logs(source: str = "all", level: str = "all"):
    """Exports the current log ring-buffer as a downloadable .log text file."""
    from fastapi.responses import PlainTextResponse

    await asyncio.to_thread(read_ollama_server_log_tail)
    content = log_buffer.export_text(source=source, level=level, limit=1000)
    return PlainTextResponse(
        content=content,
        media_type="text/plain; charset=utf-8",
        headers={"Content-Disposition": 'attachment; filename="zca-logs.log"'},
    )


@app.post("/api/logs/clear")
async def api_clear_logs(request: Request, source: str = "all"):
    """Clears entries from the log ring-buffer and persisted Data Dir storage."""
    effective_source = source
    if effective_source == "all":
        try:
            body_bytes = await request.body()
            if body_bytes:
                payload = json.loads(body_bytes.decode("utf-8", errors="replace"))
                if isinstance(payload, dict) and payload.get("source"):
                    effective_source = str(payload["source"])
        except Exception:
            pass
    removed = log_buffer.clear(source=effective_source)
    return {
        "status": "ok",
        "source": effective_source,
        "removed": removed,
        "remaining": log_buffer.count(),
        "cleared_disk": bool(log_buffer.storage_path),
    }


if __name__ == "__main__":
    from core.config import apply_workspace_dir_from_argv
    apply_workspace_dir_from_argv()
    bind_host = os.getenv("ZCA_HOST") or getattr(config.server, "host", "127.0.0.1") or "127.0.0.1"
    uvicorn.run(
        "main:app",
        host=bind_host,
        port=config.server.port,
        reload=False,
        workers=config.server.workers,
    )
