"""
Universal cross-browser launcher for Browser Bridge (Chromium family + Mozilla Firefox).
Auto-detects installed browsers on Windows, manages isolated profiles under
~/.zero-copy-agent/browser_profile/<engine>, loads the Browser Bridge extension,
and handles clean shutdown on exit or interactive login.
"""
from __future__ import annotations

import asyncio
import atexit
import logging
import os
import shutil
import socket
import subprocess
import sys
import time
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from core.config import config, get_data_dir, get_runtime_cwd

logger = logging.getLogger("zcao.browser_launcher")

FIREFOX_XPI_NAME = "browser-bridge@zero-copy-agent.local.xpi"


@dataclass(frozen=True)
class DetectedBrowser:
    name: str
    family: str  # "chromium" | "firefox"
    executable: Path


def _windows_search_roots() -> List[Path]:
    roots: List[Path] = []
    for env_var in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA", "APPDATA"):
        val = os.environ.get(env_var)
        if val:
            p = Path(val)
            if p not in roots:
                roots.append(p)
    return roots


_CHROMIUM_CANDIDATES: List[Tuple[str, List[str]]] = [
    ("chrome", ["Google/Chrome/Application/chrome.exe"]),
    ("msedge", ["Microsoft/Edge/Application/msedge.exe"]),
    ("yandex", ["Yandex/YandexBrowser/Application/browser.exe"]),
    ("brave", ["BraveSoftware/Brave-Browser/Application/brave.exe"]),
    ("vivaldi", ["Vivaldi/Application/vivaldi.exe"]),
    (
        "opera",
        [
            "Programs/Opera/opera.exe",
            "Programs/Opera/launcher.exe",
            "Opera/opera.exe",
            "Opera/launcher.exe",
        ],
    ),
]

_FIREFOX_CANDIDATES: List[Tuple[str, List[str]]] = [
    ("firefox", ["Mozilla Firefox/firefox.exe"]),
]


class BrowserLauncher:
    """Manages background and interactive browser instances with isolated profiles."""

    def __init__(self) -> None:
        self._process: Optional[subprocess.Popen] = None
        self._active_engine: Optional[str] = None
        self._cdp_port: Optional[int] = None
        self._last_activity_ts: float = time.monotonic()
        self._idle_timeout_s: float = 900.0
        self._idle_task: Optional[asyncio.Task] = None
        self._async_lock: Optional[asyncio.Lock] = None
        self._bridge_check_cb: Optional[Callable[[], bool]] = None
        atexit.register(self.shutdown)

    def touch_activity(self) -> None:
        """Updates last-used timestamp for the background CDP browser idle watchdog."""
        self._last_activity_ts = time.monotonic()

    @staticmethod
    def pick_free_cdp_port(preferred: int = 9222) -> int:
        """Returns preferred port if free on 127.0.0.1, otherwise picks an available ephemeral port."""
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", preferred))
                return preferred
            except OSError:
                pass
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.bind(("127.0.0.1", 0))
            return int(s.getsockname()[1])

    def get_cdp_url(self) -> Optional[str]:
        if self._cdp_port and self.is_running():
            return f"http://127.0.0.1:{self._cdp_port}"
        return None

    def is_cdp_ready(self, timeout: float = 1.0) -> bool:
        """Checks if CDP /json/version endpoint on 127.0.0.1:<port> responds."""
        url = self.get_cdp_url()
        if not url:
            return False
        try:
            with urllib.request.urlopen(f"{url}/json/version", timeout=timeout) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _get_lock(self) -> asyncio.Lock:
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        if self._async_lock is None or getattr(self, "_async_lock_loop_id", None) != loop_id:
            self._async_lock = asyncio.Lock()
            self._async_lock_loop_id = loop_id
        return self._async_lock

    def set_bridge_check_callback(self, cb: Optional[Callable[[], bool]]) -> None:
        self._bridge_check_cb = cb

    def get_extension_dir(self) -> Path:
        """Resolves Browser Bridge extension directory in both source and PyInstaller _MEIPASS."""
        if getattr(sys, "frozen", False):
            meipass = getattr(sys, "_MEIPASS", None)
            if meipass:
                cand = (Path(meipass) / "chrome_extension").resolve()
                if cand.is_dir():
                    return cand
            runtime_cand = (get_runtime_cwd() / "chrome_extension").resolve()
            if runtime_cand.is_dir():
                return runtime_cand
        return (Path(__file__).resolve().parent.parent / "chrome_extension").resolve()

    def get_profile_dir(self, engine_family: str) -> Path:
        """Returns isolated browser profile directory (<data_dir>/browser_profile/<engine>)."""
        family = "firefox" if engine_family == "firefox" else "chromium"
        profile_dir = get_data_dir() / "browser_profile" / family
        profile_dir.mkdir(parents=True, exist_ok=True)
        return profile_dir

    def has_existing_profile(self, engine_family: Optional[str] = None) -> Optional[Path]:
        """Returns an existing non-empty browser_profile directory if the user already logged in."""
        base_dir = get_data_dir() / "browser_profile"
        if not base_dir.is_dir():
            return None

        candidates: List[Path] = []
        if engine_family:
            family = "firefox" if engine_family == "firefox" else "chromium"
            candidates.append(base_dir / family)
        else:
            candidates.extend([base_dir / "chromium", base_dir / "firefox"])

        for cand in candidates:
            try:
                if cand.is_dir() and any(cand.iterdir()):
                    return cand
            except OSError:
                continue

        # Fallback: check if files were placed directly in <data_dir>/browser_profile
        try:
            for item in base_dir.iterdir():
                if item.name not in ("chromium", "firefox"):
                    return base_dir
        except OSError:
            pass
        return None

    def _find_firefox_xpi_source(self) -> Optional[Path]:
        """Looks for a signed Firefox .xpi package in bundled or runtime extensions/ folders."""
        search_dirs: List[Path] = []
        if getattr(sys, "frozen", False) and getattr(sys, "_MEIPASS", None):
            search_dirs.append(Path(sys._MEIPASS) / "extensions")
        search_dirs.append(get_runtime_cwd() / "extensions")
        search_dirs.append(Path(__file__).resolve().parent.parent / "extensions")

        for folder in search_dirs:
            exact = folder / FIREFOX_XPI_NAME
            if exact.is_file():
                return exact
            if folder.is_dir():
                for item in folder.glob("*.xpi"):
                    if item.is_file():
                        return item
        return None

    def _ensure_firefox_xpi(self, profile_dir: Path) -> Optional[Path]:
        """Copies signed .xpi into <profile_dir>/extensions/ if available."""
        src = self._find_firefox_xpi_source()
        if src is None:
            return None
        dest_dir = profile_dir / "extensions"
        dest_dir.mkdir(parents=True, exist_ok=True)
        dest = dest_dir / FIREFOX_XPI_NAME
        try:
            if not dest.exists() or dest.stat().st_mtime < src.stat().st_mtime:
                shutil.copy2(src, dest)
            return dest
        except Exception as exc:
            logger.warning(f"[BrowserLauncher] Failed to copy Firefox XPI: {exc}")
            return None

    def detect_browser(
        self,
        preferred_browser: Optional[str] = None,
        executable_override: Optional[str] = None,
        search_roots: Optional[List[Path]] = None,
    ) -> Optional[DetectedBrowser]:
        """Auto-detects installed browsers in priority order (Chromium family -> Firefox)."""
        browser_cfg = getattr(config, "browser", None)
        explicit_exe = executable_override or (
            getattr(browser_cfg, "browser_executable_path", None) if browser_cfg else None
        )
        if explicit_exe:
            exe_path = Path(explicit_exe)
            if exe_path.is_file():
                low = exe_path.name.lower()
                family = "firefox" if "firefox" in low else "chromium"
                return DetectedBrowser(name=exe_path.stem.lower(), family=family, executable=exe_path)

        pref = (
            preferred_browser
            or (getattr(browser_cfg, "preferred_browser", None) if browser_cfg else None)
            or ""
        ).strip().lower()

        roots = search_roots if search_roots is not None else _windows_search_roots()

        def _scan(candidates: List[Tuple[str, List[str]]], family: str) -> List[DetectedBrowser]:
            found: List[DetectedBrowser] = []
            for name, rel_paths in candidates:
                for root in roots:
                    for rel in rel_paths:
                        cand = root / rel
                        if cand.is_file():
                            found.append(DetectedBrowser(name=name, family=family, executable=cand))
                            break
                    else:
                        continue
                    break
            return found

        chromium_found = _scan(_CHROMIUM_CANDIDATES, "chromium")
        firefox_found = _scan(_FIREFOX_CANDIDATES, "firefox")
        all_found = chromium_found + firefox_found

        if pref:
            for item in all_found:
                if item.name == pref or item.family == pref or pref in item.executable.name.lower():
                    return item

        return all_found[0] if all_found else None

    def build_launch_args(
        self,
        browser: DetectedBrowser,
        url: str = "https://gemini.google.com",
        headless: bool = False,
        cdp_port: Optional[int] = None,
    ) -> List[str]:
        """Builds command-line flags for Chromium-family or Firefox."""
        profile_dir = self.get_profile_dir(browser.family)

        if browser.family == "firefox":
            self._ensure_firefox_xpi(profile_dir)
            args = [str(browser.executable), "-profile", str(profile_dir), "-no-remote"]
            if headless:
                args.append("--headless")
            if url:
                args.append(url)
            return args

        ext_override = (
            os.getenv("ZCA_CHROME_EXTENSION_DIR")
            or getattr(getattr(config, "browser", None), "extension_dir", None)
        )
        ext_dir = Path(str(ext_override).strip()).resolve() if ext_override else self.get_extension_dir()

        args = [
            str(browser.executable),
            f"--user-data-dir={profile_dir}",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-background-networking",
            "--disable-sync",
            "--disable-default-apps",
            "--disable-background-timer-throttling",
            "--metrics-recording-only",
        ]
        if cdp_port is not None:
            args.append(f"--remote-debugging-port={int(cdp_port)}")
            if ext_override and ext_dir.is_dir():
                args.append(f"--load-extension={ext_dir}")
        else:
            if ext_dir.is_dir():
                args.extend([
                    f"--load-extension={ext_dir}",
                    f"--disable-extensions-except={ext_dir}",
                ])
            else:
                logger.warning(f"[BrowserLauncher] Extension directory not found: {ext_dir}")
        if headless:
            args.extend(["--headless=new", "--disable-gpu", "--window-position=-32000,-32000"])
        else:
            args.append("--new-window")
        if url:
            args.append(url)
        return args

    def is_running(self) -> bool:
        """Returns True if managed browser child process is currently alive."""
        return self._process is not None and self._process.poll() is None

    def _has_profile_lock_files(self, engine_family: str) -> bool:
        profile_dir = self.get_profile_dir(engine_family)
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile", "parent.lock"):
            lock_path = profile_dir / lock_name
            try:
                if lock_path.exists() or lock_path.is_symlink():
                    return True
            except OSError:
                continue
        return False

    def _terminate_orphaned_profile_processes(self, engine_family: str) -> int:
        """Terminates only orphaned browser processes holding ZCA's isolated browser_profile."""
        if sys.platform != "win32":
            return 0
        profile_dir = str(self.get_profile_dir(engine_family)).replace("'", "''")
        ps_script = (
            f"$target = '{profile_dir}'.ToLowerInvariant(); "
            "$names = @('chrome.exe','msedge.exe','browser.exe','brave.exe','vivaldi.exe','opera.exe','firefox.exe'); "
            "$procs = Get-CimInstance Win32_Process -ErrorAction SilentlyContinue | Where-Object { "
            "$names -contains ($_.Name.ToLowerInvariant()) -and $_.CommandLine -and $_.CommandLine.ToLowerInvariant().Contains($target) "
            "}; "
            "$count = 0; "
            "foreach ($p in $procs) { "
            "try { Stop-Process -Id $p.ProcessId -Force -ErrorAction Stop; $count++ } catch {} "
            "}; "
            "Write-Output $count"
        )
        try:
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 0  # SW_HIDE
            res = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_script],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                text=True,
                timeout=3.5,
                startupinfo=si,
            )
            killed = int((res.stdout or "0").strip().splitlines()[-1]) if (res.stdout or "").strip() else 0
            if killed > 0:
                logger.info(f"[BrowserLauncher] Terminated {killed} orphaned process(es) for profile {profile_dir}")
                time.sleep(0.3)
            return killed
        except Exception as exc:
            logger.debug(f"[BrowserLauncher] Orphan process cleanup note: {exc}")
            return 0

    def _cleanup_stale_locks(self, engine_family: str) -> None:
        """Removes stale profile lock files after child process exits."""
        profile_dir = self.get_profile_dir(engine_family)
        for lock_name in ("SingletonLock", "SingletonCookie", "SingletonSocket", "lockfile", "parent.lock"):
            lock_path = profile_dir / lock_name
            try:
                if lock_path.exists() or lock_path.is_symlink():
                    lock_path.unlink(missing_ok=True)
            except Exception:
                pass

    def shutdown(self) -> None:
        """Terminates managed browser process cleanly without leaving zombie locks."""
        proc = self._process
        eng = self._active_engine
        if proc is not None:
            try:
                if proc.poll() is None:
                    proc.terminate()
                    try:
                        proc.wait(timeout=3.0)
                    except subprocess.TimeoutExpired:
                        proc.kill()
                        proc.wait(timeout=2.0)
            except Exception as exc:
                logger.debug(f"[BrowserLauncher] Shutdown error: {exc}")
            finally:
                self._process = None
                self._active_engine = None
                self._cdp_port = None
        if eng:
            self._cleanup_stale_locks(eng)

    def _spawn(self, args: List[str], minimized: bool = False, capture_err: bool = False) -> subprocess.Popen:
        kwargs: Dict[str, object] = {
            "stdin": subprocess.DEVNULL,
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.PIPE if capture_err else subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            si = subprocess.STARTUPINFO()
            si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
            si.wShowWindow = 6 if minimized else 1  # SW_MINIMIZE vs SW_SHOWNORMAL
            kwargs["startupinfo"] = si
        return subprocess.Popen(args, **kwargs)  # type: ignore[arg-type]

    def launch_for_login(self, url: str = "https://gemini.google.com") -> Dict[str, object]:
        """Launches a visible browser window for one-time user authentication."""
        browser = self.detect_browser()
        if browser is None:
            raise RuntimeError("Не найден совместимый браузер (Chrome / Edge / Яндекс / Brave / Vivaldi / Opera / Firefox).")

        if self.is_running():
            logger.info("[BrowserLauncher] Stopping background browser before visible login launch...")
            self.shutdown()
            time.sleep(0.5)
        if self._has_profile_lock_files(browser.family):
            self._terminate_orphaned_profile_processes(browser.family)
        self._cleanup_stale_locks(browser.family)

        ext_dir = self.get_extension_dir()
        if browser.family == "chromium" and not ext_dir.is_dir():
            logger.warning(f"[BrowserLauncher] Browser Bridge extension missing at {ext_dir}")

        args = self.build_launch_args(browser, url=url, headless=False)
        proc = self._spawn(args, minimized=False, capture_err=True)
        time.sleep(0.4)
        rc = proc.poll()
        if rc == 21:
            logger.warning("[BrowserLauncher] Browser exited with code 21 (profile in use); cleaning locks and retrying...")
            if proc.stderr is not None:
                try:
                    proc.stderr.close()
                except Exception:
                    pass
            self._terminate_orphaned_profile_processes(browser.family)
            self._cleanup_stale_locks(browser.family)
            time.sleep(0.5)
            proc = self._spawn(args, minimized=False, capture_err=True)
            time.sleep(0.4)
            rc = proc.poll()

        if rc is not None and rc != 0:
            err_text = ""
            try:
                if proc.stderr is not None:
                    err_text = proc.stderr.read().decode("utf-8", errors="replace").strip()
            except Exception:
                pass
            logger.error(f"[BrowserLauncher] Browser exited immediately (rc={rc}): {err_text}")
            raise RuntimeError(
                f"Браузер '{browser.name}' завершился сразу после запуска (код {rc})"
                + (f": {err_text[:300]}" if err_text else ".")
            )
        if proc.stderr is not None:
            try:
                proc.stderr.close()
            except Exception:
                pass

        self._process = proc
        self._active_engine = browser.family
        logger.info(f"[BrowserLauncher] Launched visible {browser.name} for login: {url}")
        return {
            "status": "started",
            "browser": browser.name,
            "family": browser.family,
            "executable": str(browser.executable),
            "pid": proc.pid,
        }

    def _ensure_idle_watchdog(self) -> None:
        if self._idle_task is not None and not self._idle_task.done():
            return
        try:
            loop = asyncio.get_running_loop()
            self._idle_task = loop.create_task(self._idle_watchdog_loop())
        except RuntimeError:
            pass

    async def _idle_watchdog_loop(self) -> None:
        """Closes idle background CDP browser after _idle_timeout_s (default 15 min) without requests."""
        try:
            while self.is_running():
                await asyncio.sleep(60.0)
                if not self.is_running():
                    break
                if (time.monotonic() - self._last_activity_ts) >= self._idle_timeout_s:
                    logger.info("[BrowserLauncher] Idle timeout reached; closing background CDP browser.")
                    self.shutdown()
                    break
        except asyncio.CancelledError:
            return

    async def ensure_cdp_running(
        self,
        url: str = "https://gemini.google.com/app",
        timeout: float = 15.0,
    ) -> Optional[str]:
        """Launches isolated background Chrome with --remote-debugging-port and returns CDP HTTP URL."""
        async with self._get_lock():
            browser = self.detect_browser()
            if browser is None:
                logger.warning("[BrowserLauncher] No supported browser found for CDP auto-launch.")
                return None

            if not self.is_running():
                if self._has_profile_lock_files(browser.family):
                    await asyncio.to_thread(self._terminate_orphaned_profile_processes, browser.family)
                await asyncio.to_thread(self._cleanup_stale_locks, browser.family)
                cdp_port = self.pick_free_cdp_port(9222) if browser.family == "chromium" else None
                browser_cfg = getattr(config, "browser", None)
                use_headless = bool(getattr(browser_cfg, "background_browser_headless", True))
                args = self.build_launch_args(browser, url=url, headless=use_headless, cdp_port=cdp_port)
                self._process = await asyncio.to_thread(self._spawn, args, not use_headless)
                await asyncio.sleep(0.35)
                if self._process.poll() == 21:
                    logger.warning("[BrowserLauncher] Background CDP browser exited with code 21; cleaning locks and retrying...")
                    await asyncio.to_thread(self._terminate_orphaned_profile_processes, browser.family)
                    await asyncio.to_thread(self._cleanup_stale_locks, browser.family)
                    await asyncio.sleep(0.4)
                    self._process = await asyncio.to_thread(self._spawn, args, not use_headless)
                self._active_engine = browser.family
                self._cdp_port = cdp_port if self.is_running() else None
                logger.info(
                    f"[BrowserLauncher] Started isolated CDP {browser.name} "
                    f"(headless={use_headless}, cdp_port={self._cdp_port}, pid={self._process.pid})"
                )

            self.touch_activity()
            self._ensure_idle_watchdog()

            if not self._cdp_port:
                return None

            deadline = time.monotonic() + max(0.5, float(timeout))
            while time.monotonic() < deadline:
                if await asyncio.to_thread(self.is_cdp_ready, 0.8):
                    return self.get_cdp_url()
                if not self.is_running():
                    return None
                await asyncio.sleep(0.25)

            return self.get_cdp_url() if await asyncio.to_thread(self.is_cdp_ready, 0.8) else None

    async def force_reset(self, engine_family: str = "chromium") -> bool:
        """Forcibly terminates any hung isolated browser process, clears locks, and frees CDP port 9222."""
        async with self._get_lock():
            try:
                await asyncio.to_thread(self.shutdown)
            except Exception as exc:
                logger.debug(f"[BrowserLauncher] force_reset shutdown note: {exc}")
            try:
                await asyncio.to_thread(self._terminate_orphaned_profile_processes, engine_family)
                await asyncio.to_thread(self._cleanup_stale_locks, engine_family)
            except Exception as exc:
                logger.debug(f"[BrowserLauncher] force_reset cleanup note: {exc}")
            self._process = None
            self._cdp_port = None
            logger.warning("[BrowserLauncher] Isolated CDP browser process forcibly reset (port 9222 released).")
            return True

    async def ensure_background_running(
        self,
        url: str = "https://gemini.google.com",
        timeout: float = 15.0,
        is_bridge_connected: Optional[Callable[[], bool]] = None,
    ) -> bool:
        """Ensures background CDP browser is running unless Browser Bridge WS is already connected."""
        bridge_cb = is_bridge_connected or self._bridge_check_cb
        if bridge_cb and bridge_cb():
            return True

        cdp_url = await self.ensure_cdp_running(url=url, timeout=timeout)
        if cdp_url:
            return True
        return bool(bridge_cb and bridge_cb())

    def get_status_dict(self) -> Dict[str, object]:
        """Returns detected browser info and current child process status for UI."""
        detected = self.detect_browser()
        return {
            "detected": detected is not None,
            "name": detected.name if detected else None,
            "family": detected.family if detected else None,
            "executable": str(detected.executable) if detected else None,
            "running": self.is_running(),
            "pid": self._process.pid if self.is_running() and self._process else None,
            "cdp_url": self.get_cdp_url(),
            "cdp_port": self._cdp_port if self.is_running() else None,
        }


browser_launcher = BrowserLauncher()
