"""
Silent background launcher for local Ollama server on Windows/cross-platform.
Auto-detects ollama.exe in PATH or standard Windows install directories,
checks http://127.0.0.1:11434/api/tags, and starts 'ollama serve' without console window.
"""
from __future__ import annotations

import asyncio
import atexit
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from core.config import config
from core.providers import build_httpx_client_kwargs

logger = logging.getLogger("zcao.ollama_launcher")


class OllamaLauncher:
    """Manages local Ollama server auto-detection and silent background startup."""

    def __init__(self) -> None:
        self._process: Optional[subprocess.Popen] = None
        self._async_lock: Optional[asyncio.Lock] = None
        self.started_by_zca: bool = False
        self.last_status: str = "unknown"  # "unknown" | "running" | "starting" | "not_installed" | "timeout"
        atexit.register(self.shutdown)

    def _get_lock(self) -> asyncio.Lock:
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        if self._async_lock is None or getattr(self, "_async_lock_loop_id", None) != loop_id:
            self._async_lock = asyncio.Lock()
            self._async_lock_loop_id = loop_id
        return self._async_lock

    def find_executable(self, binary_override: Optional[str] = None) -> Optional[Path]:
        """Finds ollama.exe via config override, PATH (shutil.which), or standard Windows paths."""
        policies_cfg = getattr(config, "policies", None)
        explicit = binary_override or (
            getattr(policies_cfg, "ollama_binary_path", None) if policies_cfg else None
        )
        if explicit:
            p = Path(str(explicit).strip())
            if p.is_file():
                return p

        which_hit = shutil.which("ollama")
        if which_hit:
            p = Path(which_hit)
            if p.is_file():
                return p

        candidates: List[Path] = []
        local_app = os.environ.get("LOCALAPPDATA")
        if local_app:
            candidates.append(Path(local_app) / "Programs" / "Ollama" / "ollama.exe")
        prog_files = os.environ.get("PROGRAMFILES") or os.environ.get("ProgramFiles")
        if prog_files:
            candidates.append(Path(prog_files) / "Ollama" / "ollama.exe")
        prog_files_x86 = os.environ.get("ProgramFiles(x86)")
        if prog_files_x86:
            candidates.append(Path(prog_files_x86) / "Ollama" / "ollama.exe")

        for cand in candidates:
            if cand.is_file():
                return cand
        return None

    async def is_running(self, base_url: str = "http://127.0.0.1:11434", force: bool = False) -> bool:
        """Checks if Ollama API responds on /api/tags within 1.5s."""
        if not force:
            from core.config import config as app_cfg, is_provider_enabled_by_policy
            ok, reason = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=app_cfg.execution)
            if not ok:
                self.last_status = "disabled_by_user" if reason == "disabled_by_user:local_llm" else "disabled_by_policy"
                return False
        clean_base = (base_url or "http://127.0.0.1:11434").replace("://0.0.0.0", "://127.0.0.1").rstrip("/")
        if clean_base.endswith("/v1"):
            clean_base = clean_base[:-3]
        tags_url = f"{clean_base}/api/tags"
        try:
            kwargs = build_httpx_client_kwargs("direct", tags_url, 1.5)
            kwargs["trust_env"] = False
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.get(tags_url)
                return resp.status_code == 200
        except Exception:
            return False

    def _spawn_serve(self, exe_path: Path) -> subprocess.Popen:
        env = os.environ.copy()
        env.setdefault("OLLAMA_FLASH_ATTENTION", "1")
        env.setdefault("OLLAMA_KV_CACHE_TYPE", "q8_0")
        env.setdefault("OLLAMA_HOST", "127.0.0.1:11434")
        kwargs: Dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
            "env": env,
        }
        if sys.platform == "win32":
            # Never combine CREATE_NO_WINDOW and DETACHED_PROCESS on Windows (mutually exclusive in CreateProcess)
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
        else:
            kwargs["start_new_session"] = True
        return subprocess.Popen([str(exe_path), "serve"], **kwargs)

    async def ensure_running(
        self,
        timeout: float = 15.0,
        base_url: str = "http://127.0.0.1:11434",
        force: bool = False,
    ) -> bool:
        """Ensures local Ollama server is running, launching 'ollama serve' silently if needed."""
        if not force:
            from core.config import config as app_cfg, is_provider_enabled_by_policy
            ok, reason = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=app_cfg.execution)
            if not ok:
                self.last_status = "disabled_by_user" if reason == "disabled_by_user:local_llm" else "disabled_by_policy"
                return False
        if await self.is_running(base_url, force=force):
            self.last_status = "running"
            return True

        async with self._get_lock():
            if await self.is_running(base_url, force=force):
                self.last_status = "running"
                return True

            exe = self.find_executable()
            if exe is None:
                self.last_status = "not_installed"
                logger.info("[OllamaLauncher] ollama.exe not found (status=not_installed).")
                return False

            if self._process is None or self._process.poll() is not None:
                try:
                    self._process = await asyncio.to_thread(self._spawn_serve, exe)
                    self.started_by_zca = True
                    self.last_status = "starting"
                    logger.info(f"[OllamaLauncher] Started silent 'ollama serve' (pid={self._process.pid}, exe={exe})")
                except Exception as exc:
                    self.last_status = "error"
                    logger.warning(f"[OllamaLauncher] Failed to start Ollama: {exc}")
                    return False

            deadline = time.monotonic() + max(0.5, float(timeout))
            while time.monotonic() < deadline:
                if await self.is_running(base_url, force=force):
                    self.last_status = "running"
                    return True
                if self._process is not None and self._process.poll() is not None:
                    self.last_status = "error"
                    return False
                await asyncio.sleep(0.5)

            self.last_status = "timeout"
            return False

    async def _install_ollama_via_setup_exe(self, timeout: float = 180.0) -> Dict[str, Any]:
        """Downloads official OllamaSetup.exe to a temp file and runs silent install on Windows."""
        setup_url = "https://ollama.com/download/OllamaSetup.exe"
        tmp_path: Optional[Path] = None
        try:
            fd, raw_tmp = tempfile.mkstemp(prefix="OllamaSetup_", suffix=".exe")
            os.close(fd)
            tmp_path = Path(raw_tmp)

            kwargs = build_httpx_client_kwargs("auto", setup_url, 30.0)
            kwargs["timeout"] = httpx.Timeout(connect=15.0, read=120.0, write=30.0, pool=15.0)
            async with httpx.AsyncClient(**kwargs, follow_redirects=True) as client:
                async with client.stream("GET", setup_url) as resp:
                    resp.raise_for_status()
                    with tmp_path.open("wb") as fh:
                        async for chunk in resp.aiter_bytes(chunk_size=65536):
                            if chunk:
                                fh.write(chunk)

            def _run_setup() -> subprocess.CompletedProcess:
                kw: Dict[str, Any] = {
                    "capture_output": True,
                    "text": True,
                    "encoding": "utf-8",
                    "errors": "replace",
                    "timeout": max(30.0, float(timeout)),
                }
                if sys.platform == "win32":
                    kw["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
                return subprocess.run([str(tmp_path), "/VERYSILENT", "/NORESTART"], **kw)

            proc = await asyncio.to_thread(_run_setup)
            found = self.find_executable()
            if proc.returncode == 0 or found is not None:
                self.last_status = "installed"
                return {
                    "ok": True,
                    "status": "installed",
                    "executable": str(found) if found else None,
                    "message": f"Ollama успешно установлена{f': {found}' if found else ''}.",
                }
            err_tail = ((proc.stderr or "") + "\n" + (proc.stdout or "")).strip()[-300:]
            self.last_status = "error"
            return {
                "ok": False,
                "status": "error",
                "error": f"OllamaSetup.exe завершился с кодом {proc.returncode}: {err_tail or 'ошибка установки'}. Скачайте вручную: https://ollama.com/download/windows",
                "download_url": "https://ollama.com/download/windows",
            }
        except subprocess.TimeoutExpired:
            self.last_status = "install_timeout"
            return {
                "ok": False,
                "status": "timeout",
                "error": f"Установка OllamaSetup.exe превысила таймаут ({int(timeout)} с). Установите вручную с https://ollama.com/download/windows.",
                "download_url": "https://ollama.com/download/windows",
            }
        except Exception as exc:
            self.last_status = "error"
            return {
                "ok": False,
                "status": "manual_install_required",
                "error": f"Не удалось скачать или запустить OllamaSetup.exe: {exc}. Установите вручную с https://ollama.com/download/windows.",
                "download_url": "https://ollama.com/download/windows",
            }
        finally:
            if tmp_path is not None and tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass

    async def install_ollama(self, timeout: float = 300.0) -> Dict[str, Any]:
        """Attempts safe unattended installation of Ollama (winget on Windows, with OllamaSetup.exe fallback)."""
        existing = self.find_executable()
        if existing is not None:
            return {
                "ok": True,
                "status": "already_installed",
                "executable": str(existing),
                "message": f"Ollama уже установлена: {existing}",
            }

        if sys.platform != "win32":
            self.last_status = "not_installed"
            return {
                "ok": False,
                "status": "manual_install_required",
                "error": "Автоустановка поддерживается на Windows. Установите Ollama вручную: https://ollama.com/download",
                "download_url": "https://ollama.com/download",
            }

        winget = shutil.which("winget")
        if not winget:
            self.last_status = "installing"
            return await self._install_ollama_via_setup_exe(timeout=min(180.0, float(timeout)))

        cmd = [
            winget,
            "install",
            "--id",
            "Ollama.Ollama",
            "-e",
            "--silent",
            "--accept-package-agreements",
            "--accept-source-agreements",
        ]

        def _run_install() -> subprocess.CompletedProcess:
            kwargs: Dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": max(30.0, float(timeout)),
            }
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            return subprocess.run(cmd, **kwargs)

        try:
            self.last_status = "installing"
            proc = await asyncio.to_thread(_run_install)
        except subprocess.TimeoutExpired:
            self.last_status = "install_timeout"
            return {
                "ok": False,
                "status": "timeout",
                "error": f"Установка Ollama превысила таймаут ({int(timeout)} с). Попробуйте установить вручную с https://ollama.com/download.",
                "download_url": "https://ollama.com/download/windows",
            }
        except Exception as exc:
            logger.warning(f"[OllamaLauncher] winget install exception: {exc}; trying OllamaSetup.exe fallback")
            return await self._install_ollama_via_setup_exe(timeout=min(180.0, float(timeout)))

        found = self.find_executable()
        if proc.returncode in (0, -1978335189) or found is not None:
            self.last_status = "installed"
            return {
                "ok": True,
                "status": "installed",
                "executable": str(found) if found else None,
                "message": f"Ollama успешно установлена{f': {found}' if found else ''}.",
            }

        logger.warning(f"[OllamaLauncher] winget exited {proc.returncode}; trying OllamaSetup.exe fallback")
        return await self._install_ollama_via_setup_exe(timeout=min(180.0, float(timeout)))

    def shutdown(self) -> None:
        """Stops Ollama child process only if it was started by ZCA."""
        if not self.started_by_zca or self._process is None:
            return
        try:
            if self._process.poll() is None:
                self._process.terminate()
                try:
                    self._process.wait(timeout=3.0)
                except subprocess.TimeoutExpired:
                    self._process.kill()
                    self._process.wait(timeout=2.0)
        except Exception:
            pass
        finally:
            self._process = None
            self.started_by_zca = False

    def get_status_dict(self) -> Dict[str, Any]:
        exe = self.find_executable()
        return {
            "installed": exe is not None,
            "executable": str(exe) if exe else None,
            "started_by_zca": self.started_by_zca,
            "status": self.last_status,
        }


ollama_launcher = OllamaLauncher()
