"""
Unified in-memory ring-buffer log collector for zero-copy-agent.
Captures Python logging (ZCA server, MCP, cascade, browser_session, tracebacks)
and Local LLM (Ollama) request telemetry + optional Ollama server.log tail.
"""
from __future__ import annotations

import hashlib
import logging
import os
import re
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

import httpx

from core.providers import build_httpx_client_kwargs

MAX_LOG_ENTRIES = 1000


def _normalize_level(level: str) -> str:
    lvl = (level or "INFO").strip().upper()
    if lvl in ("WARNING", "WARN"):
        return "WARN"
    if lvl in ("CRITICAL", "FATAL", "ERROR", "ERR"):
        return "ERROR"
    if lvl == "DEBUG":
        return "DEBUG"
    return "INFO"


class LogRingBuffer:
    """Thread-safe ring buffer holding the most recent 1000 log entries."""

    def __init__(self, maxlen: int = MAX_LOG_ENTRIES) -> None:
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=maxlen)
        self._lock = threading.RLock()
        self._seq = 0

    def append(
        self,
        source: str,
        level: str,
        message: str,
        logger_name: str = "",
        ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        now_ts = float(ts) if ts is not None else time.time()
        dt = datetime.fromtimestamp(now_ts)
        norm_source = "local_llm" if source == "local_llm" else "zca_server"
        norm_level = _normalize_level(level)

        with self._lock:
            self._seq += 1
            entry = {
                "id": self._seq,
                "ts": now_ts,
                "time": dt.strftime("%H:%M:%S"),
                "timestamp": dt.strftime("%Y-%m-%d %H:%M:%S"),
                "source": norm_source,
                "level": norm_level,
                "logger": logger_name or norm_source,
                "message": str(message or "").rstrip(),
            }
            self._entries.append(entry)
            return entry

    def query(
        self,
        source: str = "all",
        level: str = "all",
        limit: int = 300,
    ) -> List[Dict[str, Any]]:
        src = (source or "all").strip().lower()
        lvl = (level or "all").strip().lower()
        max_items = max(1, min(MAX_LOG_ENTRIES, int(limit or 300)))

        with self._lock:
            items = list(self._entries)

        if src in ("zca_server", "local_llm"):
            items = [e for e in items if e["source"] == src]

        if lvl == "error":
            items = [e for e in items if e["level"] == "ERROR"]
        elif lvl == "warn":
            items = [e for e in items if e["level"] in ("WARN", "ERROR")]

        return items[-max_items:]

    def clear(self, source: str = "all") -> int:
        src = (source or "all").strip().lower()
        with self._lock:
            if src not in ("zca_server", "local_llm"):
                count = len(self._entries)
                self._entries.clear()
                return count
            kept = [e for e in self._entries if e["source"] != src]
            removed = len(self._entries) - len(kept)
            self._entries.clear()
            self._entries.extend(kept)
            return removed

    def export_text(self, source: str = "all", level: str = "all", limit: int = MAX_LOG_ENTRIES) -> str:
        rows = self.query(source=source, level=level, limit=limit)
        lines = [
            f"[{r['timestamp']}] [{r['source']}] [{r['level']}] {r['logger']}: {r['message']}"
            for r in rows
        ]
        return "\n".join(lines) + ("\n" if lines else "")


log_buffer = LogRingBuffer(maxlen=MAX_LOG_ENTRIES)


_HTTP_SUCCESS_RE = re.compile(r'HTTP/[\d.]+"?\s+(?:2\d{2}|304)\b')


class HttpAccessNoiseFilter(logging.Filter):
    """Drops noisy 2xx/304 HTTP access & polling logs while keeping 4xx/5xx, warnings, errors, and tracebacks."""

    def filter(self, record: logging.LogRecord) -> bool:
        if record.levelno >= logging.WARNING or record.exc_info:
            return True

        name = (record.name or "").lower()
        if name == "uvicorn.access" and isinstance(record.args, tuple) and len(record.args) >= 5:
            try:
                status_code = int(record.args[4])
                if 200 <= status_code < 300 or status_code == 304:
                    return False
                return True
            except (TypeError, ValueError):
                pass

        try:
            msg = record.getMessage()
        except Exception:
            msg = str(record.msg or "")

        if name in ("uvicorn.access", "httpx", "httpcore") or _HTTP_SUCCESS_RE.search(msg):
            if _HTTP_SUCCESS_RE.search(msg):
                return False
        return True


def install_access_log_filters() -> None:
    """Attaches HttpAccessNoiseFilter to uvicorn.access and httpx loggers idempotently."""
    for logger_name in ("uvicorn.access", "httpx"):
        target_logger = logging.getLogger(logger_name)
        if not any(isinstance(f, HttpAccessNoiseFilter) for f in target_logger.filters):
            target_logger.addFilter(HttpAccessNoiseFilter())


class ZCALogHandler(logging.Handler):
    """Captures standard Python logging records (including full tracebacks) into log_buffer."""

    def __init__(self) -> None:
        super().__init__()
        self.addFilter(HttpAccessNoiseFilter())

    def emit(self, record: logging.LogRecord) -> None:
        try:
            msg = self.format(record)
            name = record.name or ""
            low_name = name.lower()
            low_msg = msg.lower()
            if "ollama" in low_name or low_msg.startswith("[ollama]") or "[local llm]" in low_msg:
                source = "local_llm"
            else:
                source = "zca_server"
            log_buffer.append(
                source=source,
                level=record.levelname,
                message=msg,
                logger_name=name,
                ts=record.created,
            )
        except Exception:
            pass


_handler_installed = False
_handler_lock = threading.Lock()


def install_log_handler() -> None:
    """Attaches ZCALogHandler to the root logger and HttpAccessNoiseFilter to noisy HTTP loggers once."""
    global _handler_installed
    install_access_log_filters()
    with _handler_lock:
        if _handler_installed:
            return
        root = logging.getLogger()
        for existing in root.handlers:
            if isinstance(existing, ZCALogHandler):
                _handler_installed = True
                return
        handler = ZCALogHandler()
        handler.setLevel(logging.INFO)
        handler.setFormatter(logging.Formatter("%(message)s"))
        root.addHandler(handler)
        _handler_installed = True


def log_local_llm(level: str, message: str, logger_name: str = "ollama") -> Dict[str, Any]:
    """Records a structured Local LLM (Ollama) telemetry event into the ring buffer."""
    return log_buffer.append(
        source="local_llm",
        level=level,
        message=message,
        logger_name=logger_name,
    )


_ollama_log_lock = threading.Lock()
_ollama_log_seen: Deque[str] = deque(maxlen=400)


def get_default_ollama_log_path() -> Optional[Path]:
    local_app = os.environ.get("LOCALAPPDATA")
    if not local_app:
        return None
    return Path(local_app) / "Ollama" / "server.log"


def read_ollama_server_log_tail(
    log_path: Optional[Path] = None,
    max_lines: int = 60,
) -> int:
    """
    Safely reads the tail of Windows %LOCALAPPDATA%\\Ollama\\server.log if present.
    Never raises if the file is missing, empty, or locked. Returns count of newly ingested lines.
    """
    target = log_path if log_path is not None else get_default_ollama_log_path()
    if target is None:
        return 0
    try:
        if not target.is_file():
            return 0
        with target.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            chunk_size = min(size, 32768)
            if chunk_size <= 0:
                return 0
            fh.seek(size - chunk_size, os.SEEK_SET)
            raw = fh.read(chunk_size).decode("utf-8", errors="replace")
    except OSError:
        return 0
    except Exception:
        return 0

    lines = [ln.strip() for ln in raw.splitlines() if ln.strip()][-max(1, int(max_lines)):]
    added = 0
    with _ollama_log_lock:
        for ln in lines:
            digest = hashlib.sha1(ln.encode("utf-8", errors="ignore")).hexdigest()
            if digest in _ollama_log_seen:
                continue
            _ollama_log_seen.append(digest)
            low = ln.lower()
            if "level=error" in low or " error" in low or "panic" in low or "failed" in low:
                lvl = "ERROR"
            elif "level=warn" in low or " warn" in low:
                lvl = "WARN"
            else:
                lvl = "INFO"
            log_buffer.append(
                source="local_llm",
                level=lvl,
                message=f"[ollama/server.log] {ln}",
                logger_name="ollama.server",
            )
            added += 1
    return added


async def fetch_ollama_runtime_status(base_url: str = "http://127.0.0.1:11434") -> Dict[str, Any]:
    """Queries Ollama /api/ps (VRAM loaded models) and /api/tags (installed models)."""
    clean_base = (base_url or "http://127.0.0.1:11434").rstrip("/")
    result: Dict[str, Any] = {
        "online": False,
        "base_url": clean_base,
        "loaded_models": [],
        "installed_models": [],
        "vram_active": False,
    }
    try:
        ps_url = f"{clean_base}/api/ps"
        tags_url = f"{clean_base}/api/tags"
        kwargs = build_httpx_client_kwargs("direct", ps_url, 2.0)
        async with httpx.AsyncClient(**kwargs) as client:
            ps_resp = await client.get(ps_url)
            if ps_resp.status_code == 200:
                result["online"] = True
                ps_data = ps_resp.json() or {}
                loaded = []
                for m in ps_data.get("models", []) or []:
                    if isinstance(m, dict) and m.get("name"):
                        loaded.append({
                            "name": m.get("name"),
                            "size_vram": m.get("size_vram", 0),
                            "size": m.get("size", 0),
                        })
                result["loaded_models"] = loaded
                result["vram_active"] = len(loaded) > 0

            tags_resp = await client.get(tags_url)
            if tags_resp.status_code == 200:
                result["online"] = True
                tags_data = tags_resp.json() or {}
                result["installed_models"] = [
                    m.get("name") for m in (tags_data.get("models", []) or []) if isinstance(m, dict) and m.get("name")
                ]
    except Exception:
        pass
    return result
