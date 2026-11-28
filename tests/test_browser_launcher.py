"""Unit tests for universal BrowserLauncher, Firefox XPI builder, and UI browser-autolaunch API."""
from __future__ import annotations

import zipfile
from pathlib import Path
from unittest.mock import MagicMock

import pytest
from fastapi.testclient import TestClient

from core.browser_launcher import BrowserLauncher, DetectedBrowser
from core.config import config
from main import app
from scripts.build_firefox_xpi import build_firefox_xpi


def _touch(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"MZ")
    return path


def test_browser_detection_priority_chrome_edge_yandex_firefox(tmp_path: Path, monkeypatch):
    """BrowserLauncher respects priority: Chrome -> Edge -> Yandex -> ... -> Firefox."""
    monkeypatch.setattr(config.browser, "browser_executable_path", None)
    monkeypatch.setattr(config.browser, "preferred_browser", None)
    launcher = BrowserLauncher()

    ff = _touch(tmp_path / "Mozilla Firefox/firefox.exe")
    ya = _touch(tmp_path / "Yandex/YandexBrowser/Application/browser.exe")
    edge = _touch(tmp_path / "Microsoft/Edge/Application/msedge.exe")
    chrome = _touch(tmp_path / "Google/Chrome/Application/chrome.exe")

    d1 = launcher.detect_browser(search_roots=[tmp_path])
    assert d1 is not None and d1.name == "chrome" and d1.executable == chrome

    chrome.unlink()
    d2 = launcher.detect_browser(search_roots=[tmp_path])
    assert d2 is not None and d2.name == "msedge" and d2.executable == edge

    edge.unlink()
    d3 = launcher.detect_browser(search_roots=[tmp_path])
    assert d3 is not None and d3.name == "yandex" and d3.executable == ya

    # Explicit preference selects Firefox even when Yandex is installed
    d_ff = launcher.detect_browser(preferred_browser="firefox", search_roots=[tmp_path])
    assert d_ff is not None and d_ff.name == "firefox" and d_ff.family == "firefox" and d_ff.executable == ff

    ya.unlink()
    d4 = launcher.detect_browser(search_roots=[tmp_path])
    assert d4 is not None and d4.name == "firefox" and d4.executable == ff


def test_build_launch_args_chromium_and_firefox(tmp_path: Path, monkeypatch):
    """Verifies exact CLI flags for Chromium-family and Firefox isolated profiles."""
    monkeypatch.delenv("ZCA_DATA_DIR", raising=False)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    launcher = BrowserLauncher()

    chrome_b = DetectedBrowser("chrome", "chromium", tmp_path / "chrome.exe")
    args_ch = launcher.build_launch_args(chrome_b, url="https://gemini.google.com/app", headless=True)
    joined = " ".join(args_ch)
    assert f"--user-data-dir={tmp_path / '.zero-copy-agent' / 'browser_profile' / 'chromium'}" in args_ch
    assert any(a.startswith("--load-extension=") for a in args_ch)
    assert any(a.startswith("--disable-extensions-except=") for a in args_ch)
    assert "--no-first-run" in args_ch
    assert "--no-default-browser-check" in args_ch
    assert "--headless=new" in args_ch
    assert "https://gemini.google.com/app" in joined

    ff_b = DetectedBrowser("firefox", "firefox", tmp_path / "firefox.exe")
    args_ff = launcher.build_launch_args(ff_b, url="https://gemini.google.com", headless=True)
    assert args_ff[0] == str(tmp_path / "firefox.exe")
    assert "-profile" in args_ff
    assert str(tmp_path / ".zero-copy-agent" / "browser_profile" / "firefox") in args_ff
    assert "--headless" in args_ff
    assert args_ff[-1] == "https://gemini.google.com"


@pytest.mark.asyncio
async def test_ensure_background_running_skips_if_alive_and_login_shuts_down_first(tmp_path: Path, monkeypatch):
    """Prevents duplicate background spawn when alive, and calls shutdown() before launch_for_login()."""
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    launcher = BrowserLauncher()
    fake_browser = DetectedBrowser("msedge", "chromium", _touch(tmp_path / "msedge.exe"))
    monkeypatch.setattr(launcher, "detect_browser", lambda *a, **kw: fake_browser)

    spawned_procs = []

    def _fake_popen(args, **kwargs):
        proc = MagicMock()
        proc.pid = 1000 + len(spawned_procs)
        proc.poll.return_value = None  # alive
        spawned_procs.append((args, proc))
        return proc

    monkeypatch.setattr("core.browser_launcher.subprocess.Popen", _fake_popen)

    # 1st background start spawns once
    ok1 = await launcher.ensure_background_running(timeout=0.5, is_bridge_connected=lambda: False)
    assert len(spawned_procs) == 1
    assert ok1 is False  # bridge never connected in mock

    # 2nd call while process is alive must NOT spawn another process
    await launcher.ensure_background_running(timeout=0.5, is_bridge_connected=lambda: False)
    assert len(spawned_procs) == 1

    # launch_for_login must terminate the running background proc first, then launch visible window
    bg_proc = spawned_procs[0][1]
    res = launcher.launch_for_login("https://gemini.google.com/app")
    assert bg_proc.terminate.called
    assert len(spawned_procs) == 2
    login_args = spawned_procs[1][0]
    assert "--headless=new" not in login_args
    assert "--headless" not in login_args
    assert "--new-window" in login_args
    assert res["status"] == "started"
    assert res["browser"] == "msedge"

    launcher.shutdown()


def test_launch_for_login_raises_with_stderr_on_early_exit_and_meipass(tmp_path: Path, monkeypatch):
    """Logs stderr and raises RuntimeError on early browser exit; resolves _MEIPASS extension dir."""
    ext_dir = tmp_path / "meipass" / "chrome_extension"
    ext_dir.mkdir(parents=True)
    monkeypatch.setattr("core.browser_launcher.sys.frozen", True, raising=False)
    monkeypatch.setattr("core.browser_launcher.sys._MEIPASS", str(tmp_path / "meipass"), raising=False)

    launcher = BrowserLauncher()
    assert launcher.get_extension_dir() == ext_dir.resolve()

    fake_browser = DetectedBrowser("chrome", "chromium", _touch(tmp_path / "chrome.exe"))
    monkeypatch.setattr(launcher, "detect_browser", lambda *a, **kw: fake_browser)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)

    bad_proc = MagicMock()
    bad_proc.poll.return_value = 21
    bad_proc.stderr = MagicMock()
    bad_proc.stderr.read.return_value = b"Failed to create SingletonLock"
    monkeypatch.setattr("core.browser_launcher.subprocess.Popen", lambda *a, **kw: bad_proc)
    monkeypatch.setattr("core.browser_launcher.time.sleep", lambda s: None)

    with pytest.raises(RuntimeError, match="SingletonLock"):
        launcher.launch_for_login("https://gemini.google.com/app")


def test_build_firefox_xpi_and_ui_browser_autolaunch_endpoint(tmp_path: Path, monkeypatch):
    """Verifies Firefox XPI packaging and /v1/ui/browser-autolaunch + /v1/ui/status."""
    xpi_path = build_firefox_xpi(out_path=tmp_path / "bridge.xpi")
    assert xpi_path.is_file()
    with zipfile.ZipFile(xpi_path, "r") as zf:
        names = set(zf.namelist())
        assert {"manifest.json", "background.js", "content_gemini.js"}.issubset(names)
        assert b"browser-bridge@zero-copy-agent.local" in zf.read("manifest.json")

    monkeypatch.setattr("core.ui_api.save_config", lambda cfg: True)
    orig = config.browser.auto_launch_browser
    try:
        client = TestClient(app)
        r1 = client.post("/v1/ui/browser-autolaunch", json={"enabled": False})
        assert r1.status_code == 200
        assert r1.json()["auto_launch_browser"] is False

        st = client.get("/v1/ui/status").json()
        assert st["auto_launch_browser"] is False
        assert "detected_browser" in st

        r2 = client.post("/v1/ui/browser-autolaunch", json={"enabled": True})
        assert r2.status_code == 200
        assert r2.json()["auto_launch_browser"] is True
    finally:
        config.browser.auto_launch_browser = orig


def test_web_auth_launcher_registers_session_and_returns_accounts(tmp_path: Path, monkeypatch):
    """Verifies /v1/providers/web-auth/{prov}?launcher=true registers the web session in subscriptions.yaml."""
    from core.browser_launcher import DetectedBrowser, browser_launcher
    from core.healer import ConfigHealer

    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    temp_healer = ConfigHealer(target_path=tmp_path / "subscriptions.yaml")
    monkeypatch.setattr("main.config_healer", temp_healer)
    monkeypatch.setattr("main.sync_mesh_from_subscriptions", lambda *a, **kw: None)

    fake_exe = tmp_path / "chrome.exe"
    fake_exe.write_bytes(b"")
    fake_browser = DetectedBrowser(name="chrome", family="chromium", executable=fake_exe)
    monkeypatch.setattr(browser_launcher, "detect_browser", lambda: fake_browser)

    launched_urls = []
    monkeypatch.setattr(
        browser_launcher,
        "launch_for_login",
        lambda url="https://gemini.google.com": (launched_urls.append(url) or {"status": "started", "browser": "chrome"}),
    )

    client = TestClient(app)
    resp = client.post("/v1/providers/web-auth/gemini?launcher=true")
    assert resp.status_code == 200
    data = resp.json()
    assert data["status"] == "started"
    assert data["account_id"] == "gemini-web-primary"
    assert data["alias"] == "GEMINI Web Session"
    assert launched_urls == ["https://gemini.google.com/app"]
    assert any(a["id"] == "gemini-web-primary" and a.get("auth_type") == "browser_session" for a in data["accounts"])

    # Repeated click with launcher=true should reuse primary instead of creating gemini-web-2
    resp2 = client.post("/v1/providers/web-auth/gemini?launcher=true")
    assert resp2.status_code == 200
    assert resp2.json()["account_id"] == "gemini-web-primary"

    # Also works for other web providers (e.g. chatgpt)
    resp3 = client.post("/v1/providers/web-auth/chatgpt?launcher=true")
    assert resp3.status_code == 200
    assert resp3.json()["account_id"] == "chatgpt-web-primary"
    assert launched_urls[-1] == "https://chatgpt.com"


def test_has_existing_profile_and_bridge_usage_refresh_autopickup(tmp_path: Path, monkeypatch):
    """Verifies existing <ZCA_DATA_DIR>/browser_profile is auto-picked up on /v1/bridge/usage/refresh."""
    from core.browser_launcher import BrowserLauncher, browser_launcher
    from core.healer import ConfigHealer

    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    launcher = BrowserLauncher()
    assert launcher.has_existing_profile() is None

    # Empty dir created by get_profile_dir() is NOT considered populated
    prof = launcher.get_profile_dir("chromium")
    assert launcher.has_existing_profile() is None

    # Populated profile is detected
    (prof / "Local State").write_text("{}", encoding="utf-8")
    assert launcher.has_existing_profile() == prof

    temp_healer = ConfigHealer(target_path=tmp_path / "subscriptions.yaml")
    monkeypatch.setattr("main.config_healer", temp_healer)
    monkeypatch.setattr("main.sync_mesh_from_subscriptions", lambda *a, **kw: None)

    called_bg = []

    async def fake_ensure_bg(*args, **kwargs):
        called_bg.append(True)
        return False

    monkeypatch.setattr(browser_launcher, "ensure_background_running", fake_ensure_bg)

    client = TestClient(app)
    resp = client.post("/v1/bridge/usage/refresh")
    assert resp.status_code == 503
    data = resp.json()
    assert called_bg == [True]
    assert any(a["id"] == "gemini-web-primary" and a["status"] == "active" for a in data["accounts"])


@pytest.mark.asyncio
async def test_active_browser_bridge_ping_query_and_ui_status(tmp_path: Path, monkeypatch):
    """Verifies active Browser Bridge WS makes query, ping, and /v1/ui/status succeed without cookie-auth errors."""
    import main
    from core.browser_launcher import browser_launcher
    from core.browser_session import engine
    from core.healer import ConfigHealer

    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    temp_healer = ConfigHealer(target_path=tmp_path / "subscriptions.yaml")
    temp_healer.register_web_session(
        provider="gemini",
        account_id="gemini-web-primary",
        alias="GEMINI Web Session",
        profile_dir=str(tmp_path / "browser_profile" / "chromium"),
    )
    monkeypatch.setattr("main.config_healer", temp_healer)
    monkeypatch.setattr("core.healer.config_healer", temp_healer)

    class _FakeWS:
        async def send_text(self, text: str) -> None:
            return None

    fake_ws = _FakeWS()
    main._bridge_ws_clients.add(fake_ws)
    browser_launcher.set_bridge_check_callback(lambda: len(main._bridge_ws_clients) > 0)

    async def fake_rpc(msg_type: str, payload=None, timeout: float = 90.0):
        if msg_type == "bridge_ping":
            return {"ok": True}
        return {"ok": True, "text": "Bridge reply OK"}

    monkeypatch.setattr("main._send_bridge_rpc", fake_rpc)
    engine.set_bridge_callbacks(
        is_connected=lambda: len(main._bridge_ws_clients) > 0,
        send_prompt=lambda prompt, model_id="gemini-advanced": fake_rpc("gemini_prompt", {"prompt": prompt, "model": model_id}),
    )

    pw_calls = []

    async def forbid_playwright(*args, **kwargs):
        pw_calls.append(True)
        raise AssertionError("Playwright must not be called when Browser Bridge is active")

    monkeypatch.setattr(engine, "ensure_account_ready", forbid_playwright)
    monkeypatch.setattr(engine, "_ensure_account_ready_unlocked", forbid_playwright)

    try:
        # 1. Query on gemini-advanced / gemini-web-primary routes through active Bridge without auth error or Playwright
        out = await engine.query("Привет", "gemini-advanced", account_id="gemini-web-primary")
        assert out == "Bridge reply OK"
        assert pw_calls == []

        # 2. Ping returns ok with latency_ms and does NOT invoke Playwright
        client = TestClient(app)
        ping_resp = client.post("/v1/providers/accounts/gemini-web-primary/ping")
        assert ping_resp.status_code == 200
        ping_data = ping_resp.json()
        assert ping_data["status"] == "ok"
        assert ping_data["latency_ms"] >= 1
        assert "Browser Bridge" in ping_data["detail"]
        assert pw_calls == []

        # 3. /v1/ui/status exposes bridge_connected=True
        st = client.get("/v1/ui/status").json()
        assert st["bridge_connected"] is True

        # 4. When WS is disconnected, ping falls back to Priority 2: Isolated Chrome (CDP)
        main._bridge_ws_clients.discard(fake_ws)
        monkeypatch.setattr(browser_launcher, "ensure_cdp_running", AsyncMock(return_value="http://127.0.0.1:9222") if False else (lambda *a, **kw: _async_val("http://127.0.0.1:9222")))
        monkeypatch.setattr(engine, "ping_cdp", lambda cdp_url, prov="gemini": _async_val((True, "Isolated Chrome (CDP)")))
        ping_cdp = client.post("/v1/providers/accounts/gemini-web-primary/ping")
        assert ping_cdp.status_code == 200
        assert ping_cdp.json()["status"] == "ok"
        assert "Isolated Chrome (CDP)" in ping_cdp.json()["detail"]
        assert pw_calls == []
    finally:
        main._bridge_ws_clients.discard(fake_ws)


async def _async_val(val):
    return val


@pytest.mark.asyncio
async def test_hybrid_ws_priority_and_cdp_fallback(tmp_path: Path, monkeypatch):
    """Verifies Priority 1 (Browser Bridge WS without launching CDP) and Priority 2 (on-demand Isolated Chrome CDP)."""
    import main
    from core.browser_launcher import browser_launcher
    from core.browser_session import engine
    from core.healer import ConfigHealer

    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    temp_healer = ConfigHealer(target_path=tmp_path / "subscriptions.yaml")
    temp_healer.register_web_session(
        provider="gemini",
        account_id="gemini-web-primary",
        alias="GEMINI Web Session",
        profile_dir=str(tmp_path / "browser_profile" / "chromium"),
    )
    monkeypatch.setattr("main.config_healer", temp_healer)
    monkeypatch.setattr("core.healer.config_healer", temp_healer)

    class _FakeWS:
        async def send_text(self, text: str) -> None:
            return None

    async def fake_rpc(msg_type: str, payload=None, timeout: float = 90.0):
        return {"ok": True, "text": "WS Bridge Reply"}

    monkeypatch.setattr("main._send_bridge_rpc", fake_rpc)
    engine.set_bridge_callbacks(
        is_connected=lambda: len(main._bridge_ws_clients) > 0,
        send_prompt=lambda prompt, model_id="gemini-advanced": fake_rpc("gemini_prompt", {"prompt": prompt, "model": model_id}),
    )

    cdp_launch_calls = []

    async def fake_ensure_cdp(*args, **kwargs):
        cdp_launch_calls.append(True)
        return "http://127.0.0.1:9222"

    monkeypatch.setattr(browser_launcher, "ensure_cdp_running", fake_ensure_cdp)

    fake_ws = _FakeWS()
    try:
        # Scenario 1: WS connected -> ping and query go via Browser Bridge (WS), CDP is NOT launched
        main._bridge_ws_clients.add(fake_ws)
        client = TestClient(app)

        ping_ws = client.post("/v1/providers/accounts/gemini-web-primary/ping")
        assert ping_ws.status_code == 200
        assert ping_ws.json()["status"] == "ok"
        assert "Browser Bridge (WS)" in ping_ws.json()["detail"]

        out_ws = await engine.query("Ping WS", "gemini-advanced", account_id="gemini-web-primary")
        assert out_ws == "WS Bridge Reply"
        assert cdp_launch_calls == []

        # Scenario 2: WS disconnected -> on-demand Isolated Chrome (CDP) is launched without --load-extension
        main._bridge_ws_clients.discard(fake_ws)
        cdp_args = browser_launcher.build_launch_args(
            DetectedBrowser("chrome", "chromium", tmp_path / "chrome.exe"),
            url="https://gemini.google.com/app",
            headless=True,
            cdp_port=9222,
        )
        assert "--remote-debugging-port=9222" in cdp_args
        assert not any(a.startswith("--load-extension=") for a in cdp_args)

        monkeypatch.setattr(engine, "ping_cdp", lambda cdp_url, prov="gemini": _async_val((True, "Isolated Chrome (CDP)")))
        ping_cdp = client.post("/v1/providers/accounts/gemini-web-primary/ping")
        assert ping_cdp.status_code == 200
        assert ping_cdp.json()["status"] == "ok"
        assert "Isolated Chrome (CDP)" in ping_cdp.json()["detail"]
        assert len(cdp_launch_calls) == 1

        # Mock connect_over_cdp for engine.query via CDP
        fake_page = MagicMock()
        fake_page.url = "https://gemini.google.com/app"
        fake_ctx = MagicMock()
        fake_ctx.pages = [fake_page]
        fake_cdp_browser = MagicMock()
        fake_cdp_browser.contexts = [fake_ctx]
        fake_cdp_browser.close = lambda: _async_val(None)

        fake_pw = MagicMock()
        fake_pw.chromium.connect_over_cdp = lambda url: _async_val(fake_cdp_browser)
        orig_pw = engine.playwright
        engine.playwright = fake_pw

        fake_driver = MagicMock()
        fake_driver.is_authenticated = lambda: _async_val(True)
        fake_driver.send_prompt = lambda p: _async_val(f"CDP Reply: {p}")
        monkeypatch.setattr(engine, "_create_driver_for_provider", lambda prov, page: fake_driver)

        try:
            out_cdp = await engine.query("Hello CDP", "gemini-advanced", account_id="gemini-web-primary")
            assert out_cdp == "CDP Reply: Hello CDP"
            assert len(cdp_launch_calls) == 2
        finally:
            engine.playwright = orig_pw
    finally:
        main._bridge_ws_clients.discard(fake_ws)


def test_user_data_dir_isolation_and_exit_21_retry(tmp_path: Path, monkeypatch):
    """Verifies isolated --user-data-dir flags and automatic retry after cleaning locks on exit code 21."""
    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    launcher = BrowserLauncher()
    fake_browser = DetectedBrowser("chrome", "chromium", _touch(tmp_path / "chrome.exe"))
    monkeypatch.setattr(launcher, "detect_browser", lambda *a, **kw: fake_browser)

    args = launcher.build_launch_args(fake_browser, url="https://gemini.google.com/app", headless=True)
    expected_profile = str(tmp_path / "browser_profile" / "chromium")
    assert f"--user-data-dir={expected_profile}" in args
    assert "--no-first-run" in args
    assert "--no-default-browser-check" in args
    assert "--window-position=-32000,-32000" in args

    # Create a stale lockfile to verify cleanup
    lockfile = Path(expected_profile) / "lockfile"
    lockfile.write_text("stale", encoding="utf-8")

    cleanup_calls = []
    monkeypatch.setattr(launcher, "_terminate_orphaned_profile_processes", lambda fam: cleanup_calls.append(fam) or 1)
    monkeypatch.setattr("core.browser_launcher.time.sleep", lambda s: None)

    proc1 = MagicMock()
    proc1.pid = 111
    proc1.poll.return_value = 21
    proc1.stderr = MagicMock()

    proc2 = MagicMock()
    proc2.pid = 222
    proc2.poll.return_value = None
    proc2.stderr = MagicMock()

    procs = [proc1, proc2]
    monkeypatch.setattr("core.browser_launcher.subprocess.Popen", lambda *a, **kw: procs.pop(0))

    res = launcher.launch_for_login("https://gemini.google.com/app")
    assert res["status"] == "started"
    assert res["pid"] == 222
    assert len(cleanup_calls) == 2
    assert not lockfile.exists()
    launcher.shutdown()


@pytest.mark.asyncio
async def test_two_sequential_cdp_browser_session_calls(tmp_path: Path, monkeypatch):
    """Verifies two sequential CDP queries (gemini-4-neon -> gemini-4-argon) succeed without hanging or lock leaks."""
    from core.browser_launcher import browser_launcher
    from core.browser_session import engine
    from core.healer import ConfigHealer

    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    temp_healer = ConfigHealer(target_path=tmp_path / "subscriptions.yaml")
    temp_healer.register_web_session(
        provider="gemini",
        account_id="gemini-web-primary",
        alias="GEMINI Web Session",
        profile_dir=str(tmp_path / "browser_profile" / "chromium"),
    )
    monkeypatch.setattr("core.healer.config_healer", temp_healer)
    monkeypatch.setattr(browser_launcher, "ensure_cdp_running", lambda *a, **kw: _async_val("http://127.0.0.1:9222"))

    engine.set_bridge_callbacks(is_connected=lambda: False, send_prompt=lambda *a, **kw: _async_val({"ok": False}))

    close_count = 0
    fake_page = MagicMock()
    fake_page.url = "https://gemini.google.com/app"
    fake_ctx = MagicMock()
    fake_ctx.pages = [fake_page]
    fake_cdp_browser = MagicMock()
    fake_cdp_browser.contexts = [fake_ctx]

    async def fake_close():
        nonlocal close_count
        close_count += 1

    fake_cdp_browser.close = fake_close
    fake_pw = MagicMock()
    fake_pw.chromium.connect_over_cdp = lambda url: _async_val(fake_cdp_browser)

    orig_pw = engine.playwright
    engine.playwright = fake_pw

    fake_driver = MagicMock()
    fake_driver.is_authenticated = lambda: _async_val(True)
    fake_driver.send_prompt = lambda p: _async_val(f"OK:{p}")
    monkeypatch.setattr(engine, "_create_driver_for_provider", lambda prov, page: fake_driver)

    try:
        r1 = await engine.query("Step 1 plan", "gemini-4-neon", account_id="gemini-web-primary")
        r2 = await engine.query("Step 3 audit", "gemini-4-argon", account_id="gemini-web-primary")
        assert r1 == "OK:Step 1 plan"
        assert r2 == "OK:Step 3 audit"
        assert close_count == 2
    finally:
        engine.playwright = orig_pw


@pytest.mark.asyncio
async def test_mcp_progress_keepalive_and_async_cascade_jobs(monkeypatch):
    """Verifies MCP notifications/progress keep-alive and start_cascade -> get_cascade_status lifecycle."""
    import asyncio
    import json
    from core import mcp_server

    async def slow_query(prompt: str, model: str, req_id: str = ""):
        await asyncio.sleep(0.15)
        return f"Done:{model}:{prompt}"

    fake_orch = MagicMock()
    fake_orch.query = slow_query
    orig_orch = mcp_server._orchestrator
    mcp_server.init_mcp(fake_orch)

    sess_id = "test-sse-sess"
    q: asyncio.Queue = asyncio.Queue()
    mcp_server.active_sessions[sess_id] = q
    try:
        # 1. Progress keep-alive notification emitted while coroutine runs
        res_prog = await mcp_server._run_with_mcp_progress(
            slow_query("arch", "cascade:architect"),
            tool_name="cascade_architect",
            session_id=sess_id,
            progress_token="tok-1",
            timeout_s=5.0,
            interval_s=0.05,
        )
        assert res_prog == "Done:cascade:architect:arch"
        assert not q.empty()
        notif = await q.get()
        assert notif["method"] == "notifications/progress"
        assert notif["params"]["progressToken"] == "tok-1"

        # 2. start_cascade -> job_id -> get_cascade_status
        start_raw = await mcp_server.execute_tool("start_cascade", {"task": "Build service"})
        start_data = json.loads(start_raw)
        assert start_data["status"] == "running"
        job_id = start_data["job_id"]

        await asyncio.sleep(0.25)
        status_raw = await mcp_server.execute_tool("get_cascade_status", {"job_id": job_id})
        status_data = json.loads(status_raw)
        assert status_data["status"] == "done"
        assert status_data["result"] == "Done:cascade:architect:Build service"
    finally:
        mcp_server.active_sessions.pop(sess_id, None)
        mcp_server._orchestrator = orig_orch
