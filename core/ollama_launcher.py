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
        if self._async_lock is None:
            self._async_lock = asyncio.Lock()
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

    async def is_running(self, base_url: str = "http://127.0.0.1:11434") -> bool:
        """Checks if Ollama API responds on /api/tags within 1.5s."""
        clean_base = (base_url or "http://127.0.0.1:11434").replace("://0.0.0.0", "://127.0.0.1").rstrip("/")
        if clean_base.endswith("/v1"):
            clean_base = clean_base[:-3]
        tags_url = f"{clean_base}/api/tags"
        try:
            async with httpx.AsyncClient(**build_httpx_client_kwargs("direct", tags_url, 1.5)) as client:
                resp = await client.get(tags_url)
                return resp.status_code == 200
        except Exception:
            return False

    def _spawn_serve(self, exe_path: Path) -> subprocess.Popen:
        kwargs: Dict[str, Any] = {
            "stdout": subprocess.DEVNULL,
            "stderr": subprocess.DEVNULL,
            "stdin": subprocess.DEVNULL,
        }
        if sys.platform == "win32":
            create_no_win = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            detached = getattr(subprocess, "DETACHED_PROCESS", 0x00000008)
            kwargs["creationflags"] = create_no_win | detached
        return subprocess.Popen([str(exe_path), "serve"], **kwargs)

    async def ensure_running(
        self,
        timeout: float = 15.0,
        base_url: str = "http://127.0.0.1:11434",
    ) -> bool:
        """Ensures local Ollama server is running, launching 'ollama serve' silently if needed."""
        if await self.is_running(base_url):
            self.last_status = "running"
            return True

        async with self._get_lock():
            if await self.is_running(base_url):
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
                if await self.is_running(base_url):
                    self.last_status = "running"
                    return True
                if self._process is not None and self._process.poll() is not None:
                    self.last_status = "error"
                    return False
                await asyncio.sleep(0.5)

            self.last_status = "timeout"
            return False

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
