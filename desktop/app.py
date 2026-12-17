"""
zero-copy-agent Unified Desktop Application (v1.0-beta)
All-in-One Desktop Window + System Tray.
Runs FastAPI/Uvicorn, WebView2 native desktop window, and System Tray in a single unified process.
"""
import os
import sys
import socket
import ctypes
import logging
import threading
import time
import subprocess
from pathlib import Path

# Add project root to sys.path (safe for frozen PyInstaller packages)
if getattr(sys, "frozen", False):
    ROOT_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
else:
    ROOT_DIR = Path(__file__).resolve().parent.parent
    if str(ROOT_DIR) not in sys.path:
        sys.path.insert(0, str(ROOT_DIR))

# Logging configuration (honors --data-dir / --workspace / ZCA_DATA_DIR before creating log file)
from core.config import apply_workspace_dir_from_argv, get_log_file_path
apply_workspace_dir_from_argv()
LOG_FILE = get_log_file_path()
LOG_DIR = LOG_FILE.parent
LOG_DIR.mkdir(parents=True, exist_ok=True)

logging.basicConfig(
    filename=str(LOG_FILE),
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    encoding="utf-8"
)

class DualWriter:
    def __init__(self, stream, log_func):
        self.stream = stream
        self.log_func = log_func
        self._in_write = False
        self._encoding = getattr(stream, "encoding", "utf-8") or "utf-8"
        self._errors = getattr(stream, "errors", "replace") or "replace"

    @property
    def encoding(self):
        return self._encoding

    @property
    def errors(self):
        return self._errors

    def write(self, message):
        if self._in_write:
            return len(message) if message else 0
        self._in_write = True
        try:
            if self.stream:
                try:
                    self.stream.write(message)
                    self.stream.flush()
                except Exception:
                    pass
            try:
                msg = str(message).strip()
                if msg:
                    self.log_func(msg)
            except Exception:
                pass
        finally:
            self._in_write = False
        return len(message) if message else 0

    def flush(self):
        if self.stream:
            try:
                self.stream.flush()
            except Exception:
                pass

    def isatty(self):
        if self.stream and hasattr(self.stream, "isatty"):
            try:
                return bool(self.stream.isatty())
            except Exception:
                return False
        return False

    def fileno(self):
        if self.stream and hasattr(self.stream, "fileno"):
            try:
                return self.stream.fileno()
            except Exception:
                pass
        raise OSError("fileno not supported")

if sys.stdout is None or not hasattr(sys.stdout, "write"):
    sys.stdout = DualWriter(None, logging.info)
else:
    sys.stdout = DualWriter(sys.stdout, logging.info)

if sys.stderr is None or not hasattr(sys.stderr, "write"):
    sys.stderr = DualWriter(None, logging.error)
else:
    sys.stderr = DualWriter(sys.stderr, logging.error)

from core.config import config, get_runtime_cwd
from desktop.app_icon import create_default_icon, ensure_icon_file

# Check GUI availability
HAS_WEBVIEW = False
HAS_PYSTRAY = False
try:
    import webview
    HAS_WEBVIEW = True
except Exception as e:
    logging.warning(f"pywebview is not available: {e}")

try:
    import pystray
    from pystray import MenuItem
    HAS_PYSTRAY = True
except Exception as e:
    logging.warning(f"pystray is not available: {e}")


def is_gui_supported() -> bool:
    """Returns True if display environment and GUI libraries are available."""
    if not (HAS_WEBVIEW and HAS_PYSTRAY):
        return False
    if sys.platform.startswith("linux"):
        if not os.getenv("DISPLAY") and not os.getenv("WAYLAND_DISPLAY"):
            return False
    return True


class SingleInstanceGuard:
    """Prevents starting duplicate zero-copy-agent instances bound to the same port."""

    def __init__(self, port: int = 8000):
        self.port = int(port)
        self._mutex_handle = None
        self._lock_fh = None
        from core.config import get_data_dir
        self._lock_path = get_data_dir() / f"zca_{self.port}.lock"

    def acquire(self):
        """Returns (True, None) if acquired, or (False, reason) if another instance is active."""
        # 1. Check Windows named Mutex first
        if sys.platform == "win32":
            try:
                kernel32 = ctypes.windll.kernel32
                mutex_name = f"Local\\ZeroCopyAgent_Port_{self.port}"
                handle = kernel32.CreateMutexW(None, False, mutex_name)
                last_err = kernel32.GetLastError()
                if not handle:
                    return False, f"Не удалось создать системный мьютекс для порта {self.port}"
                if last_err == 183:  # ERROR_ALREADY_EXISTS
                    kernel32.CloseHandle(handle)
                    return False, f"Экземпляр zero-copy-agent уже запущен (порт {self.port})"
                self._mutex_handle = handle
            except Exception as e:
                logging.debug(f"[SingleInstance] Windows mutex check skipped: {e}")

        # 2. Cross-platform advisory file lock
        try:
            self._lock_path.parent.mkdir(parents=True, exist_ok=True)
            fh = open(self._lock_path, "a+", encoding="utf-8")
            if sys.platform == "win32":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            fh.seek(0)
            fh.truncate()
            fh.write(str(os.getpid()))
            fh.flush()
            self._lock_fh = fh
        except OSError:
            self.release()
            return False, f"Экземпляр zero-copy-agent уже удерживает lock-файл порта {self.port}"
        except Exception as e:
            logging.debug(f"[SingleInstance] File lock warning: {e}")

        # 3. Verify target TCP port is not already actively bound
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.25)
                if s.connect_ex(("127.0.0.1", self.port)) == 0:
                    self.release()
                    return False, f"Порт {self.port} уже занят активным процессом"
        except Exception:
            pass

        return True, None

    def release(self):
        if self._lock_fh is not None:
            try:
                if sys.platform == "win32":
                    import msvcrt
                    self._lock_fh.seek(0)
                    msvcrt.locking(self._lock_fh.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(self._lock_fh.fileno(), fcntl.LOCK_UN)
            except Exception:
                pass
            try:
                self._lock_fh.close()
            except Exception:
                pass
            self._lock_fh = None
        if self._lock_path.exists():
            try:
                self._lock_path.unlink()
            except Exception:
                pass
        if sys.platform == "win32" and self._mutex_handle is not None:
            try:
                ctypes.windll.kernel32.CloseHandle(self._mutex_handle)
            except Exception:
                pass
            self._mutex_handle = None




class ZeroCopyUnifiedApp:
    def __init__(self, port: int = None, start_hidden: bool = False):
        cli_port = None
        if port is not None:
            try:
                p_int = int(port)
                if 1 <= p_int <= 65535:
                    cli_port = p_int
            except (TypeError, ValueError):
                cli_port = None
        self._cli_port_override = cli_port is not None
        self.configured_port = int(getattr(config.server, "port", 8000) or 8000)
        self.preferred_port = cli_port or self.configured_port or 8000
        self.port = self.preferred_port
        # Ensure runtime endpoints, banners, and IDE sync use the actual active port
        config.server.port = self.port
        self.host = config.server.host or "0.0.0.0"
        self.client_host = "127.0.0.1" if self.host in ("0.0.0.0", "::", "") else self.host
        self.api_url = f"http://{self.client_host}:{self.port}/v1"
        self.mcp_url = f"http://{self.client_host}:{self.port}/sse"
        self.start_hidden = start_hidden

        self.server_thread = None
        self.uvicorn_server = None
        self.tray_icon = None
        self.window = None
        self.stop_event = threading.Event()
        self.is_running = True
        self._notified_tray_hide = False
        self._instance_guard = None
        self._restarting = False
        self._restart_lock = threading.Lock()

    def copy_to_clipboard(self, text: str) -> bool:
        """Copies text to system clipboard."""
        try:
            import pyperclip
            pyperclip.copy(text)
            return True
        except ImportError:
            if sys.platform == "win32":
                subprocess.run(["clip"], input=text.encode("utf-8"), check=False)
                return True
            elif sys.platform == "darwin":
                subprocess.run(["pbcopy"], input=text.encode(), check=False)
                return True
            elif sys.platform.startswith("linux"):
                try:
                    subprocess.run(["xclip", "-selection", "clipboard"], input=text.encode(), check=False)
                    return True
                except FileNotFoundError:
                    pass
        return False

    def notify_tray(self, message: str, title: str = "zero-copy-agent"):
        """Displays balloon notification in system tray."""
        if self.tray_icon and hasattr(self.tray_icon, "notify"):
            try:
                self.tray_icon.notify(message, title=title)
            except Exception:
                pass

    def start_api_server(self):
        """Starts FastAPI/Uvicorn in dedicated background thread."""
        import uvicorn
        from main import app

        app.state.desktop_app = self

        uv_config = uvicorn.Config(
            app=app,
            host=self.host,
            port=self.port,
            log_level="warning",
            loop="asyncio",
            use_colors=False
        )
        self.uvicorn_server = uvicorn.Server(uv_config)
        app.state.uvicorn_server = self.uvicorn_server

        def run_server():
            logging.info(f"Starting API server on http://{self.client_host}:{self.port}")
            self.uvicorn_server.run()

        self.server_thread = threading.Thread(target=run_server, daemon=True)
        self.server_thread.start()

    def show_window(self, icon=None, item=None):
        """Restores and brings main window to front."""
        if self.window:
            try:
                self.window.show()
                self.window.restore()
            except Exception as e:
                logging.error(f"Error restoring window: {e}")

    def hide_window(self):
        """Hides main window to tray."""
        if self.window:
            self.window.hide()

    def open_browser_auth(self, provider: str, account_id: str = None):
        """Launches interactive browser authentication in separate isolated subprocess."""
        try:
            prov = provider.strip().lower()
            # If local API server is running, delegate to api_web_auth to release background engine safely
            try:
                import urllib.request
                target_url = f"http://{self.client_host}:{self.port}/v1/providers/web-auth/{prov}"
                if account_id:
                    target_url += f"?account_id={account_id}"
                req = urllib.request.Request(target_url, data=b"", method="POST")
                with urllib.request.urlopen(req, timeout=4) as resp:
                    if resp.status == 200:
                        self.notify_tray(f"Открывается окно входа для {prov.upper()}...", title="zero-copy-agent Auth")
                        return
            except Exception as net_ex:
                logging.debug(f"[Desktop App] Delegating auth to HTTP API skipped ({net_ex}), spawning directly.")

            if getattr(sys, "frozen", False):
                cmd = [sys.executable, "--auth", prov]
            else:
                cmd = [sys.executable, str(Path(__file__).resolve()), "--auth", prov]
            if account_id:
                cmd.extend(["--account-id", account_id])
            cwd_path = get_runtime_cwd()
            logging.info(f"Spawning browser auth subprocess: {cmd} (cwd={cwd_path})")
            subprocess.Popen(cmd, cwd=str(cwd_path))
            self.notify_tray(f"Открывается окно входа для {prov.upper()}...", title="zero-copy-agent Auth")
        except Exception as e:
            logging.exception(f"Failed to spawn auth subprocess for {provider}: {e}")
            if sys.platform == "win32":
                try:
                    import ctypes
                    ctypes.windll.user32.MessageBoxW(
                        0,
                        f"Не удалось запустить процесс авторизации для {provider}:\n\n{e}",
                        "zero-copy-agent | Ошибка запуска авторизации",
                        0x10 | 0x0
                    )
                except Exception:
                    pass

    def auto_setup_ides(self):
        """Configures all detected IDEs in 1 click."""
        try:
            from core.ide_setup import configure_targets
            results = configure_targets(["all"])
            configured = [name for name, ok, _ in results if ok]
            msg = "Настроены среды:\n" + "\n".join(f"• {c}" for c in configured)
            self.notify_tray(msg, title="zero-copy-agent IDE")
        except Exception as e:
            self.notify_tray(f"Ошибка настройки: {e}", title="zero-copy-agent IDE")

    def stop(self, icon=None, item=None):
        """Cleanly terminates the application, waiting for Uvicorn lifespan shutdown."""
        if not self.is_running:
            return
        logging.info("Stopping zero-copy-agent application gracefully...")
        self.is_running = False
        self.stop_event.set()

        if self.uvicorn_server:
            self.uvicorn_server.should_exit = True
        if self.server_thread and self.server_thread.is_alive() and threading.current_thread() is not self.server_thread:
            self.server_thread.join(timeout=4.5)

        if self.tray_icon:
            try:
                self.tray_icon.stop()
            except Exception:
                pass
        if self.window:
            try:
                self.window.destroy()
            except Exception:
                pass
        if self._instance_guard is not None:
            try:
                self._instance_guard.release()
            except Exception:
                pass
        if threading.current_thread() is threading.main_thread():
            sys.exit(0)
        os._exit(0)

    def _is_server_alive(self) -> bool:
        """Checks whether local Uvicorn server is active and port is accepting connections."""
        if not self.is_running or self._restarting:
            return False
        if self.uvicorn_server and getattr(self.uvicorn_server, "should_exit", False):
            return False
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(0.15)
                return s.connect_ex((self.client_host, self.port)) == 0
        except Exception:
            return False

    def _get_tray_server_status_text(self, item=None) -> str:
        """Dynamic status label evaluated by pystray when opening tray menu."""
        if self._restarting:
            return "Статус: Перезапуск сервера..."
        if self._is_server_alive():
            return f"Статус: Сервер работает (:{self.port})"
        return "Статус: Сервер остановлен"

    def _refresh_tray_menu(self):
        """Triggers pystray to re-evaluate dynamic menu labels."""
        if self.tray_icon and hasattr(self.tray_icon, "update_menu"):
            try:
                self.tray_icon.update_menu()
            except Exception:
                pass

    def restart_server(self, icon=None, item=None):
        """Tray-compatible callback (strictly 2 args for pystray.MenuItem) restarting server on current port."""
        self.restart_server_on_port(new_port=None)

    def restart_server_on_port(self, new_port: int = None):
        """Gracefully restarts local FastAPI/Uvicorn server on the same or a new port without socket hangs."""
        def _do_restart():
            if not self._restart_lock.acquire(blocking=False):
                return
            try:
                target_port = self.port
                if new_port is not None:
                    try:
                        cand = int(new_port)
                        if 1 <= cand <= 65535:
                            target_port = cand
                    except (TypeError, ValueError):
                        pass

                old_port = self.port
                logging.info(f"Restarting local server on {self.client_host}:{target_port} (was {old_port})...")
                self._restarting = True
                self._refresh_tray_menu()

                if self.uvicorn_server:
                    self.uvicorn_server.should_exit = True
                if self.server_thread and self.server_thread.is_alive() and threading.current_thread() is not self.server_thread:
                    self.server_thread.join(timeout=5.0)

                # Wait briefly until previous TCP socket is released before rebinding
                release_deadline = time.time() + 3.0
                while time.time() < release_deadline:
                    try:
                        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                            s.settimeout(0.15)
                            if s.connect_ex((self.client_host, old_port)) != 0:
                                break
                    except Exception:
                        break
                    time.sleep(0.1)

                if target_port != old_port:
                    new_guard = SingleInstanceGuard(port=target_port)
                    acquired, reason = new_guard.acquire()
                    if not acquired:
                        logging.error(f"[Restart] Cannot switch to port {target_port}: {reason}; staying on {old_port}")
                        self.notify_tray(f"Не удалось переключить порт на {target_port}: {reason}", title="zero-copy-agent")
                        target_port = old_port
                    else:
                        if self._instance_guard is not None:
                            try:
                                self._instance_guard.release()
                            except Exception:
                                pass
                        self._instance_guard = new_guard
                        self.port = target_port
                        self.preferred_port = target_port
                        self.configured_port = target_port
                        self.api_url = f"http://{self.client_host}:{self.port}/v1"
                        self.mcp_url = f"http://{self.client_host}:{self.port}/sse"
                        config.server.port = self.port
                        if self.tray_icon is not None:
                            try:
                                self.tray_icon.title = f"zero-copy-agent (Порт {self.port})"
                            except Exception:
                                pass

                self.start_api_server()
                if self.window is not None:
                    try:
                        from main import app as fastapi_app
                        fastapi_app.state.desktop_window = self.window
                    except Exception:
                        pass

                ready_deadline = time.time() + 10.0
                ready = False
                while time.time() < ready_deadline:
                    try:
                        with socket.create_connection((self.client_host, self.port), timeout=0.3):
                            ready = True
                            break
                    except (OSError, ConnectionRefusedError):
                        time.sleep(0.08)

                if ready and target_port != old_port and self.window is not None:
                    try:
                        self.window.load_url(f"http://{self.client_host}:{self.port}/")
                    except Exception:
                        pass

                self._restarting = False
                self._refresh_tray_menu()
                if ready:
                    self.notify_tray(f"Сервер перезапущен на порту {self.port}", title="zero-copy-agent")
                else:
                    self.notify_tray("Сервер перезапущен, но порт отвечает с задержкой", title="zero-copy-agent")
            except Exception as e:
                self._restarting = False
                self._refresh_tray_menu()
                logging.exception(f"Failed to restart server: {e}")
                self.notify_tray(f"Ошибка перезапуска сервера: {e}", title="zero-copy-agent")
            finally:
                self._restart_lock.release()

        threading.Thread(target=_do_restart, daemon=True).start()

    def setup_tray(self):
        """Builds system tray icon and minimal menu."""
        if not HAS_PYSTRAY:
            return None

        icon_path = ensure_icon_file()
        try:
            from PIL import Image
            image = Image.open(icon_path)
        except Exception:
            image = create_default_icon(64)

        menu = pystray.Menu(
            pystray.MenuItem("Открыть zero-copy-agent", self.show_window, default=True),
            pystray.MenuItem(self._get_tray_server_status_text, lambda icon, item: None, enabled=False),
            pystray.Menu.SEPARATOR,
            pystray.MenuItem("Перезапустить сервер", self.restart_server),
            pystray.MenuItem("Выход", self.stop),
        )

        self.tray_icon = pystray.Icon(
            name="zero-copy-agent",
            icon=image,
            title=f"zero-copy-agent (Порт {self.port})",
            menu=menu
        )
        return self.tray_icon

    def run(self, force_cli: bool = False):
        """Main application lifecycle."""
        guard = SingleInstanceGuard(port=self.port)
        acquired, reason = guard.acquire()
        if not acquired:
            logging.error(f"[SingleInstance] Startup aborted: {reason}")
            print(f"[ERROR] {reason}")
            if not force_cli and sys.platform == "win32":
                try:
                    ctypes.windll.user32.MessageBoxW(0, reason, "zero-copy-agent", 0x30)
                except Exception:
                    pass
            sys.exit(1)
        self._instance_guard = guard

        # 1. Start background API
        self.start_api_server()

        # If headless or CLI requested
        if force_cli or not is_gui_supported():
            print(f"\n[CLI Mode] zero-copy-agent запущен в фоновом консольном режиме")
            print(f"  API Endpoint : {self.api_url}")
            print(f"  Web Dashboard: http://{self.client_host}:{self.port}/")
            print(f"  Swagger Docs : http://{self.client_host}:{self.port}/docs")
            print(f"  Нажмите CTRL+C для остановки.\n")
            try:
                while self.is_running:
                    time.sleep(1)
            except KeyboardInterrupt:
                self.stop()
            return

        # 2. Build and start system tray in background thread
        tray = self.setup_tray()
        if tray:
            tray_thread = threading.Thread(target=tray.run, daemon=True)
            tray_thread.start()

        # 3. Wait for FastAPI server socket to be active and ready to accept HTTP
        def wait_for_server(host: str, port: int, timeout: float = 12.0) -> bool:
            start_time = time.time()
            while time.time() - start_time < timeout:
                try:
                    with socket.create_connection((host, port), timeout=0.3):
                        return True
                except (OSError, ConnectionRefusedError):
                    time.sleep(0.08)
            return False

        ready = wait_for_server(self.client_host, self.port, timeout=12.0)
        if not ready:
            logging.warning("Server took longer than expected to bind port, proceeding anyway...")

        # 4. Create unified desktop window in main thread (socket is 100% active, prevents ERR_CONNECTION_REFUSED)
        self.window = webview.create_window(
            title="zero-copy-agent",
            url=f"http://{self.client_host}:{self.port}/",
            width=1180,
            height=760,
            min_size=(960, 620),
            hidden=self.start_hidden,
            background_color="#0b0f17",
            text_select=True
        )

        from main import app as fastapi_app
        fastapi_app.state.desktop_window = self.window
        fastapi_app.state.desktop_app = self

        def on_closing():
            """Intercept close [X] button -> hide to tray instead of killing server."""
            if not self.stop_event.is_set():
                self.window.hide()
                if not self._notified_tray_hide:
                    self._notified_tray_hide = True
                    self.notify_tray(
                        "Приложение свернуто в трей и продолжает работать.\nДважды кликните по иконке, чтобы открыть окно.",
                        title="zero-copy-agent"
                    )
                return False
            return True

        self.window.events.closing += on_closing

        # Blocking GUI event loop in main thread
        try:
            logging.info("Starting webview GUI event loop...")
            webview.start(debug=False)
            logging.info("webview GUI event loop exited normally.")
        except Exception as e:
            logging.exception(f"Fatal error in webview.start: {e}")
        finally:
            self.stop()


def main():
    if "--auth" in sys.argv:
        provider = "gemini"
        account_id = None
        try:
            idx = sys.argv.index("--auth")
            if len(sys.argv) > idx + 1:
                provider = sys.argv[idx + 1]
            if "--account-id" in sys.argv:
                acc_idx = sys.argv.index("--account-id")
                if len(sys.argv) > acc_idx + 1:
                    account_id = sys.argv[acc_idx + 1]
            logging.info(f"Main entrypoint executing desktop auth for '{provider}' (account_id={account_id})")
            from core.auth import authenticate_desktop
            authenticate_desktop(provider, account_id=account_id)
            sys.exit(0)
        except Exception as e:
            logging.exception(f"Fatal error during desktop authentication for {provider}: {e}")
            if sys.platform == "win32":
                try:
                    import ctypes
                    ctypes.windll.user32.MessageBoxW(
                        0,
                        f"Произошла ошибка при авторизации в {provider}:\n\n{e}",
                        "zero-copy-agent | Ошибка авторизации",
                        0x10 | 0x0
                    )
                except Exception:
                    pass
            sys.exit(1)

    if "--help" in sys.argv or "-h" in sys.argv:
        print("zero-copy-agent — Unified Desktop Application & AI Gateway")
        print("\nИспользование:")
        print("  zero-copy-agent [ОПЦИИ]")
        print("\nОпции:")
        print("  --cli, --headless   Запуск в консольном/фоновом режиме без окна")
        print("  --minimized         Запуск сразу в системном трее (без открытия окна)")
        print("  --auth <provider>   Запуск помощника авторизации (gemini, chatgpt, claude)")
        print("  --port <port>       Указать порт сервера (по умолчанию 8000)")
        print("  --data-dir <dir>    Указать изолированную папку данных, логов и профиля браузера")
        print("  --workspace <dir>   Синоним --data-dir")
        print("  --version           Показать версию")
        print("  --help, -h          Показать эту справку")
        sys.exit(0)

    if "--version" in sys.argv:
        from core import __version__
        print(f"zero-copy-agent v{__version__}")
        sys.exit(0)


    force_cli = ("--cli" in sys.argv) or ("--headless" in sys.argv)
    start_hidden = ("--minimized" in sys.argv) or ("--tray-only" in sys.argv)

    port = parse_cli_port(sys.argv[1:])

    app = ZeroCopyUnifiedApp(port=port, start_hidden=start_hidden)
    app.run(force_cli=force_cli)


def parse_cli_port(argv=None):
    """Parses --port <n> or --port=<n> from CLI arguments and validates range 1..65535."""
    args = list(sys.argv[1:] if argv is None else argv)
    raw = None
    for idx, token in enumerate(args):
        if token == "--port" and idx + 1 < len(args):
            raw = args[idx + 1]
            break
        if token.startswith("--port="):
            raw = token.split("=", 1)[1]
            break
    if raw is None:
        return None
    try:
        val = int(str(raw).strip())
        if 1 <= val <= 65535:
            return val
    except (TypeError, ValueError):
        pass
    logging.warning(f"[CLI] Ignoring invalid --port value: {raw!r}")
    return None


if __name__ == "__main__":
    main()
