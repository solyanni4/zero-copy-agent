"""
Unified persistent ring-buffer log collector for zero-copy-agent.
Captures Python logging (ZCA server, MCP, cascade, browser_session, tracebacks)
and Local LLM (Ollama) request telemetry + optional Ollama server.log tail.
Persists entries as rotated JSONL in ZCA Data Dir across task completion and restarts.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import sys
import tempfile
import threading
import time
from collections import deque
from datetime import datetime
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional

import httpx

from core.providers import build_httpx_client_kwargs

MAX_LOG_ENTRIES = 1000
MAX_PERSISTED_LOG_ENTRIES = 2000
MAX_PERSISTED_LOG_BYTES = 2 * 1024 * 1024

_SECRET_REDACTION_PATTERNS = [
    re.compile(r"\bsk-(?:ant-|proj-|or-)?[A-Za-z0-9_-]{12,160}\b"),
    re.compile(r"\bAIzaSy[A-Za-z0-9_-]{20,80}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,255}\b"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._-]{12,}"),
    re.compile(r"(?i)((?:x-api-key|x-goog-api-key|api_key)\s*[:=]\s*[\"']?)[^\s\"',;]{8,}"),
]


def _redact_log_secrets(text: Optional[str]) -> str:
    """Masks any API keys or bearer tokens from persisted log messages."""
    if not text:
        return ""
    cleaned = str(text)
    for pat in _SECRET_REDACTION_PATTERNS:
        if pat.groups:
            cleaned = pat.sub(r"\1***REDACTED***", cleaned)
        else:
            cleaned = pat.sub("***REDACTED***", cleaned)
    return cleaned


def _is_running_under_pytest() -> bool:
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def get_default_log_storage_path() -> Path:
    from core.config import get_data_dir

    return get_data_dir() / "zca_logs.jsonl"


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
    """Thread-safe ring buffer holding up to `maxlen` log entries with optional JSONL persistence."""

    def __init__(
        self,
        maxlen: int = MAX_LOG_ENTRIES,
        storage_path: Optional[Path] = None,
        max_file_lines: int = MAX_PERSISTED_LOG_ENTRIES,
        max_file_bytes: int = MAX_PERSISTED_LOG_BYTES,
        auto_load: bool = True,
    ) -> None:
        self._maxlen = max(1, int(maxlen or MAX_LOG_ENTRIES))
        self._entries: Deque[Dict[str, Any]] = deque(maxlen=self._maxlen)
        self._lock = threading.RLock()
        self._seq = 0
        self._storage_path: Optional[Path] = Path(storage_path) if storage_path else None
        self._state_path: Optional[Path] = (
            self._storage_path.with_suffix(".state.json") if self._storage_path else None
        )
        self._max_file_lines = max(self._maxlen, int(max_file_lines or MAX_PERSISTED_LOG_ENTRIES))
        self._max_file_bytes = max(1024, int(max_file_bytes or MAX_PERSISTED_LOG_BYTES))
        self._persisted_lines = 0
        self._persisted_bytes = 0
        self._ollama_offsets: Dict[str, int] = {}

        if self._storage_path is not None and auto_load:
            self.load_from_disk()

    @property
    def storage_path(self) -> Optional[Path]:
        with self._lock:
            return self._storage_path

    def count(self) -> int:
        with self._lock:
            return len(self._entries)

    def configure_storage(self, storage_path: Optional[Path], auto_load: bool = True) -> int:
        """Attaches or detaches disk JSONL storage, optionally loading and merging persisted logs."""
        with self._lock:
            if storage_path is None:
                self._storage_path = None
                self._state_path = None
                self._persisted_lines = 0
                self._persisted_bytes = 0
                return 0

            new_path = Path(storage_path)
            new_state = new_path.with_suffix(".state.json")
            already_same = self._storage_path == new_path
            existing_mem = list(self._entries)
            self._storage_path = new_path
            self._state_path = new_state

            if not auto_load:
                if existing_mem and not already_same:
                    self._rewrite_disk_locked()
                return 0

            loaded = self.load_from_disk()
            if existing_mem and not already_same:
                seen_keys = {
                    (
                        e.get("timestamp"),
                        e.get("source"),
                        e.get("level"),
                        e.get("logger"),
                        e.get("message"),
                    )
                    for e in self._entries
                }
                unsaved = [
                    e
                    for e in existing_mem
                    if (
                        e.get("timestamp"),
                        e.get("source"),
                        e.get("level"),
                        e.get("logger"),
                        e.get("message"),
                    )
                    not in seen_keys
                ]
                if unsaved:
                    combined = sorted(
                        list(self._entries) + unsaved,
                        key=lambda row: (float(row.get("ts") or 0.0), int(row.get("id") or 0)),
                    )[-self._maxlen :]
                    self._entries = deque(combined, maxlen=self._maxlen)
                    max_id = max((int(e.get("id") or 0) for e in self._entries), default=0)
                    self._seq = max(self._seq, max_id)
                    self._rewrite_disk_locked()
            return loaded

    def _normalize_loaded_entry(self, raw: Dict[str, Any], fallback_id: int) -> Optional[Dict[str, Any]]:
        if not isinstance(raw, dict):
            return None
        try:
            raw_ts = float(raw.get("ts")) if raw.get("ts") is not None else time.time()
        except (TypeError, ValueError):
            raw_ts = time.time()
        dt = datetime.fromtimestamp(raw_ts)
        try:
            entry_id = int(raw.get("id") or fallback_id)
        except (TypeError, ValueError):
            entry_id = fallback_id
        src = "local_llm" if raw.get("source") == "local_llm" else "zca_server"
        lvl = _normalize_level(str(raw.get("level") or "INFO"))
        logger_name = str(raw.get("logger") or src)
        message = _redact_log_secrets(str(raw.get("message") or "")).rstrip()
        return {
            "id": entry_id,
            "ts": raw_ts,
            "time": str(raw.get("time") or dt.strftime("%H:%M:%S")),
            "timestamp": str(raw.get("timestamp") or dt.strftime("%Y-%m-%d %H:%M:%S")),
            "source": src,
            "level": lvl,
            "logger": logger_name,
            "message": message,
            **({"meta": dict(raw["meta"])} if isinstance(raw.get("meta"), dict) and raw.get("meta") else {}),
        }

    def _load_state_locked(self) -> None:
        if not self._state_path:
            return
        try:
            if not self._state_path.is_file():
                return
            data = json.loads(self._state_path.read_text(encoding="utf-8", errors="replace") or "{}")
            offsets = data.get("ollama_offsets")
            if isinstance(offsets, dict):
                clean: Dict[str, int] = {}
                for k, v in offsets.items():
                    try:
                        clean[str(k)] = max(0, int(v))
                    except (TypeError, ValueError):
                        continue
                self._ollama_offsets = clean
        except Exception:
            pass

    def _save_state_locked(self) -> None:
        if not self._state_path:
            return
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = json.dumps({"ollama_offsets": self._ollama_offsets}, ensure_ascii=False)
            self._atomic_write_text(self._state_path, payload)
        except Exception:
            pass

    @staticmethod
    def _atomic_write_text(target: Path, content: str) -> None:
        target.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{target.stem}_",
            suffix=".tmp",
            dir=str(target.parent),
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(content)
                fh.flush()
            os.replace(tmp_name, target)
        finally:
            if os.path.exists(tmp_name):
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass

    def _rewrite_disk_locked(self) -> None:
        if not self._storage_path:
            return
        try:
            lines = [json.dumps(entry, ensure_ascii=False) for entry in self._entries]
            content = ("\n".join(lines) + "\n") if lines else ""
            self._atomic_write_text(self._storage_path, content)
            self._persisted_lines = len(lines)
            self._persisted_bytes = len(content.encode("utf-8"))
        except Exception:
            pass

    def _append_disk_locked(self, entry: Dict[str, Any]) -> None:
        if not self._storage_path:
            return
        try:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            line = json.dumps(entry, ensure_ascii=False) + "\n"
            with self._storage_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(line)
                fh.flush()
            self._persisted_lines += 1
            self._persisted_bytes += len(line.encode("utf-8"))
            if (
                self._persisted_lines > self._max_file_lines
                or self._persisted_bytes > self._max_file_bytes
            ):
                self._rewrite_disk_locked()
        except Exception:
            pass

    def load_from_disk(self) -> int:
        """Loads persisted log entries and Ollama read watermarks from disk into the ring buffer."""
        with self._lock:
            self._load_state_locked()
            self._entries.clear()
            if not self._storage_path or not self._storage_path.is_file():
                self._persisted_lines = 0
                self._persisted_bytes = 0
                return 0

            loaded: Deque[Dict[str, Any]] = deque(maxlen=self._maxlen)
            valid_lines = 0
            max_id = 0
            file_bytes = 0
            try:
                file_bytes = self._storage_path.stat().st_size
                with self._storage_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for idx, raw_line in enumerate(fh, start=1):
                        s = raw_line.strip()
                        if not s:
                            continue
                        try:
                            parsed = json.loads(s)
                        except json.JSONDecodeError:
                            continue
                        norm = self._normalize_loaded_entry(parsed, fallback_id=idx)
                        if norm is None:
                            continue
                        valid_lines += 1
                        if norm["id"] > max_id:
                            max_id = norm["id"]
                        loaded.append(norm)
            except Exception:
                return 0

            self._entries = loaded
            self._seq = max(self._seq, max_id, valid_lines)
            self._persisted_lines = valid_lines
            self._persisted_bytes = file_bytes
            return len(self._entries)

    def get_ollama_offset(self, key: str) -> Optional[int]:
        with self._lock:
            return self._ollama_offsets.get(key)

    def set_ollama_offset(self, key: str, offset: int) -> None:
        with self._lock:
            norm = max(0, int(offset))
            if self._ollama_offsets.get(key) == norm:
                return
            self._ollama_offsets[key] = norm
            self._save_state_locked()

    def _advance_ollama_log_watermark_locked(self, log_path: Optional[Path] = None) -> None:
        candidates: List[Path] = []
        default_path = get_default_ollama_log_path()
        if default_path is not None and default_path.is_file():
            candidates.append(default_path)
        if log_path is not None:
            candidates.append(Path(log_path))
        for existing_key in list(self._ollama_offsets.keys()):
            candidates.append(Path(existing_key))

        changed = False
        seen_keys = set()
        for cand in candidates:
            try:
                key = str(cand.resolve())
                if key in seen_keys:
                    continue
                seen_keys.add(key)
                if cand.is_file():
                    size = cand.stat().st_size
                else:
                    size = 0
                if self._ollama_offsets.get(key) != size:
                    self._ollama_offsets[key] = size
                    changed = True
            except OSError:
                continue
        if changed:
            self._save_state_locked()

    def advance_ollama_log_watermark(self, log_path: Optional[Path] = None) -> None:
        with self._lock:
            self._advance_ollama_log_watermark_locked(log_path=log_path)

    def append(
        self,
        source: str,
        level: str,
        message: str,
        logger_name: str = "",
        ts: Optional[float] = None,
        meta: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        now_ts = float(ts) if ts is not None else time.time()
        dt = datetime.fromtimestamp(now_ts)
        norm_source = "local_llm" if source == "local_llm" else "zca_server"
        norm_level = _normalize_level(level)
        clean_msg = _redact_log_secrets(str(message or "")).rstrip()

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
                "message": clean_msg,
            }
            if isinstance(meta, dict) and meta:
                entry["meta"] = dict(meta)
            self._entries.append(entry)
            self._append_disk_locked(entry)
            return entry

    def query(
        self,
        source: str = "all",
        level: str = "all",
        limit: int = 300,
    ) -> List[Dict[str, Any]]:
        src = (source or "all").strip().lower()
        lvl = (level or "all").strip().lower()
        max_items = max(1, min(self._maxlen, int(limit or 300)))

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
                self._rewrite_disk_locked()
                self._advance_ollama_log_watermark_locked()
                return count
            kept = [e for e in self._entries if e["source"] != src]
            removed = len(self._entries) - len(kept)
            self._entries.clear()
            self._entries.extend(kept)
            self._rewrite_disk_locked()
            if src == "local_llm":
                self._advance_ollama_log_watermark_locked()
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
        if not _logging_enabled:
            return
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
_installed_handler: Optional[ZCALogHandler] = None
_logging_enabled = True
_logging_level = "INFO"

_LEVEL_MAP = {
    "DEBUG": logging.DEBUG,
    "INFO": logging.INFO,
    "WARN": logging.WARNING,
    "WARNING": logging.WARNING,
    "ERROR": logging.ERROR,
}


def apply_logging_settings(enabled: Optional[bool] = None, level: Optional[str] = None) -> Dict[str, Any]:
    """Applies runtime logging enabled flag and level to ZCALogHandler and root logger."""
    global _logging_enabled, _logging_level
    with _handler_lock:
        if enabled is not None:
            _logging_enabled = bool(enabled)
        if level is not None:
            _logging_level = _normalize_level(level)
        lvl_num = _LEVEL_MAP.get(_logging_level, logging.INFO)
        if _installed_handler is not None:
            _installed_handler.setLevel(lvl_num)
        root = logging.getLogger()
        if _logging_enabled and root.level > lvl_num:
            root.setLevel(lvl_num)
        return {"enabled": _logging_enabled, "level": _logging_level}


def get_logging_settings() -> Dict[str, Any]:
    return {"enabled": _logging_enabled, "level": _logging_level}


def install_log_handler() -> None:
    """Attaches ZCALogHandler to the root logger, configures Data Dir persistence, and installs HTTP filters once."""
    global _handler_installed, _installed_handler
    install_access_log_filters()
    with _handler_lock:
        if (
            log_buffer.storage_path is None
            and not _is_running_under_pytest()
            and not os.environ.get("ZCA_DISABLE_LOG_PERSISTENCE")
        ):
            try:
                log_buffer.configure_storage(get_default_log_storage_path(), auto_load=True)
            except Exception:
                pass
        if not _handler_installed:
            root = logging.getLogger()
            existing_handler = None
            for existing in root.handlers:
                if isinstance(existing, ZCALogHandler):
                    existing_handler = existing
                    break
            if existing_handler is not None:
                _installed_handler = existing_handler
            else:
                handler = ZCALogHandler()
                handler.setLevel(logging.INFO)
                handler.setFormatter(logging.Formatter("%(message)s"))
                root.addHandler(handler)
                _installed_handler = handler
            _handler_installed = True

    try:
        from core.config import config as app_cfg
        log_cfg = getattr(app_cfg, "logging", None)
        if log_cfg is not None:
            apply_logging_settings(
                enabled=bool(getattr(log_cfg, "enabled", True)),
                level=str(getattr(log_cfg, "level", "INFO")),
            )
    except Exception:
        pass


def log_local_llm(
    level: str,
    message: str,
    logger_name: str = "ollama",
    meta: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Records a structured Local LLM (Ollama) telemetry event into the ring buffer."""
    return log_buffer.append(
        source="local_llm",
        level=level,
        message=message,
        logger_name=logger_name,
        meta=meta,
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
    target_buffer: Optional[LogRingBuffer] = None,
) -> int:
    """
    Safely reads unseen tail bytes of Windows %LOCALAPPDATA%\\Ollama\\server.log if present.
    Respects persisted per-file byte offsets so cleared logs are never resurrected across polls or restarts.
    """
    target = log_path if log_path is not None else get_default_ollama_log_path()
    if target is None:
        return 0
    buf = target_buffer if target_buffer is not None else log_buffer
    try:
        if not target.is_file():
            return 0
        key = str(target.resolve())
        with _ollama_log_lock:
            prev_offset = buf.get_ollama_offset(key)
            with target.open("rb") as fh:
                fh.seek(0, os.SEEK_END)
                size = fh.tell()
                if size <= 0:
                    buf.set_ollama_offset(key, 0)
                    return 0
                if prev_offset is not None and prev_offset == size:
                    return 0
                effective_prev = 0 if (prev_offset is None or prev_offset > size) else prev_offset
                start_pos = max(effective_prev, max(0, size - 32768))
                read_len = size - start_pos
                if read_len <= 0:
                    buf.set_ollama_offset(key, size)
                    return 0
                fh.seek(start_pos, os.SEEK_SET)
                raw = fh.read(read_len).decode("utf-8", errors="replace")

            lines = [ln.strip() for ln in raw.splitlines() if ln.strip()][-max(1, int(max_lines)):]
            added = 0
            for ln in lines:
                digest = hashlib.sha1(f"{key}|{start_pos}|{ln}".encode("utf-8", errors="ignore")).hexdigest()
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
                buf.append(
                    source="local_llm",
                    level=lvl,
                    message=f"[ollama/server.log] {ln}",
                    logger_name="ollama.server",
                )
                added += 1
            buf.set_ollama_offset(key, size)
            return added
    except OSError:
        return 0
    except Exception:
        return 0


async def fetch_ollama_runtime_status(base_url: str = "http://127.0.0.1:11434") -> Dict[str, Any]:
    """Queries Ollama /api/ps (VRAM loaded models) and /api/tags (installed models)."""
    from core.config import config as app_cfg, is_provider_enabled_by_policy, normalize_local_llm_profile
    from core.drivers.ollama import analyze_ollama_ps_placement, detect_memory_architecture

    clean_base = (base_url or "http://127.0.0.1:11434").rstrip("/")
    if clean_base.lower().endswith("/v1"):
        clean_base = clean_base[:-3].rstrip("/")
    local_profile = normalize_local_llm_profile(
        getattr(getattr(app_cfg, "execution", None), "local_llm_profile", None)
        or getattr(getattr(app_cfg, "policies", None), "local_llm_profile", "auto")
    )
    mem_arch = detect_memory_architecture()
    result: Dict[str, Any] = {
        "online": False,
        "base_url": clean_base,
        "loaded_models": [],
        "installed_models": [],
        "vram_active": False,
        "local_llm_profile": local_profile,
        "memory_architecture": mem_arch,
        "placement": None,
        "placement_hint": None,
    }
    ollama_ok, ollama_reason = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=app_cfg.execution)
    if not ollama_ok:
        result["disabled_by_policy"] = True
        result["disabled_by_user"] = ollama_reason == "disabled_by_user:local_llm"
        result["disabled_reason"] = ollama_reason
        return result
    try:
        ps_url = f"{clean_base}/api/ps"
        tags_url = f"{clean_base}/api/tags"
        kwargs = build_httpx_client_kwargs("direct", ps_url, 1.5)
        if any(h in clean_base for h in ("127.0.0.1", "localhost", "::1", "0.0.0.0")):
            kwargs["trust_env"] = False
        async with httpx.AsyncClient(**kwargs) as client:
            ps_resp = await client.get(ps_url)
            if ps_resp.status_code == 200:
                result["online"] = True
                ps_data = ps_resp.json() or {}
                loaded = []
                for m in ps_data.get("models", []) or []:
                    if isinstance(m, dict) and m.get("name"):
                        pl = analyze_ollama_ps_placement(
                            ps_data,
                            model_name=str(m.get("name")),
                            profile=local_profile,
                        )
                        loaded.append({
                            "name": m.get("name"),
                            "size_vram": pl.get("size_vram", m.get("size_vram", 0)),
                            "size": pl.get("size", m.get("size", 0)),
                            "vram_ratio": pl.get("vram_ratio"),
                            "ram_ratio": pl.get("ram_ratio"),
                            "placement": pl.get("placement"),
                            "status_label": pl.get("status_label"),
                            "unified_memory": bool(pl.get("unified_memory")),
                            "hint": pl.get("hint"),
                        })
                result["loaded_models"] = loaded
                result["vram_active"] = len(loaded) > 0
                if loaded:
                    result["placement"] = loaded[0]
                    hints = [str(item["hint"]) for item in loaded if item.get("hint")]
                    if hints:
                        result["placement_hint"] = hints[0]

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
