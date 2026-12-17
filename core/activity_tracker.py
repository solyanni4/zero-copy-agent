"""
End-to-End Activity Tracker & Live Model Indicator for zero-copy-agent.
Records every request across API, IDE, MCP, and Web UI channels through a single
public method `log_event()`, redacting secrets and streaming updates to the UI via SSE.
"""
import asyncio
import json
import logging
import os
import re
import tempfile
import threading
import time
from collections import deque
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Deque, Dict, List, Optional, Tuple

logger = logging.getLogger("zcao.activity")

_SECRET_REDACTION_PATTERNS = [
    re.compile(r"\bsk-(?:ant-|proj-|or-)?[A-Za-z0-9_-]{12,160}\b"),
    re.compile(r"\bAIzaSy[A-Za-z0-9_-]{20,80}\b"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9_]{20,255}\b"),
    re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._-]{12,}"),
    re.compile(r"(?i)((?:x-api-key|x-goog-api-key|api_key)\s*[:=]\s*[\"']?)[^\s\"',;]{8,}"),
]


def _redact_secrets(text: Optional[str]) -> Optional[str]:
    """Masks any API keys or bearer tokens from log messages and error details."""
    if not text:
        return text
    cleaned = str(text)
    for pat in _SECRET_REDACTION_PATTERNS:
        if pat.groups:
            cleaned = pat.sub(r"\1***REDACTED***", cleaned)
        else:
            cleaned = pat.sub("***REDACTED***", cleaned)
    return cleaned


def format_actual_target(provider: Optional[str], actual_model: Optional[str]) -> Optional[str]:
    """Formats clean 'provider:model' string (e.g., 'anthropic-1:claude-sonnet-5-5', 'ollama:qwen2.5-coder:14b')."""
    prov = (provider or "").strip()
    model = (actual_model or "").strip()
    if prov.lower() == "ollama" and model.lower().startswith("ollama/"):
        model = model[len("ollama/"):]
    if prov and model:
        if model.lower().startswith(f"{prov.lower()}:"):
            return model
        return f"{prov}:{model}"
    return model or prov or None


class ActivityTracker:
    """Thread-safe and async-safe tracker for all live and historical ZCA activity."""

    def __init__(
        self,
        max_events: int = 200,
        storage_path: Optional[Path] = None,
        auto_load: bool = True,
    ):
        self._lock = threading.RLock()
        self._max_events = max(1, int(max_events or 200))
        self._events: Deque[Dict[str, Any]] = deque(maxlen=self._max_events)
        self._active_requests: Dict[str, Dict[str, Any]] = {}
        self._last_completed: Optional[Dict[str, Any]] = None
        self._ide_fallback_notice: Optional[Dict[str, Any]] = None
        self._subscribers: List[Tuple[asyncio.Queue, Optional[asyncio.AbstractEventLoop]]] = []
        self._seq = 0
        self._storage_path: Optional[Path] = Path(storage_path) if storage_path else None
        self._persisted_lines = 0
        if self._storage_path is not None and auto_load:
            self.load_from_disk()

    @property
    def storage_path(self) -> Optional[Path]:
        with self._lock:
            return self._storage_path

    def configure_storage(self, storage_path: Optional[Path], auto_load: bool = True) -> int:
        with self._lock:
            if storage_path is None:
                self._storage_path = None
                self._persisted_lines = 0
                return 0
            new_path = Path(storage_path)
            already_same = self._storage_path == new_path
            existing_mem = list(self._events)
            self._storage_path = new_path
            if not auto_load:
                if existing_mem and not already_same:
                    self._rewrite_disk_locked()
                return 0
            loaded = self.load_from_disk()
            if existing_mem and not already_same:
                seen_ids = {(e.get("req_id"), e.get("status"), e.get("timestamp")) for e in self._events}
                unsaved = [
                    e for e in reversed(existing_mem)
                    if (e.get("req_id"), e.get("status"), e.get("timestamp")) not in seen_ids
                ]
                if unsaved:
                    for item in unsaved:
                        self._events.appendleft(item)
                    self._rewrite_disk_locked()
            return loaded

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
            chronological = list(reversed(self._events))
            lines = [json.dumps(ev, ensure_ascii=False) for ev in chronological]
            content = ("\n".join(lines) + "\n") if lines else ""
            self._atomic_write_text(self._storage_path, content)
            self._persisted_lines = len(lines)
        except Exception:
            pass

    def _append_disk_locked(self, entry: Dict[str, Any]) -> None:
        if not self._storage_path:
            return
        try:
            self._storage_path.parent.mkdir(parents=True, exist_ok=True)
            with self._storage_path.open("a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(entry, ensure_ascii=False) + "\n")
                fh.flush()
            self._persisted_lines += 1
            if self._persisted_lines > self._max_events * 2:
                self._rewrite_disk_locked()
        except Exception:
            pass

    def load_from_disk(self) -> int:
        with self._lock:
            self._events.clear()
            self._last_completed = None
            if not self._storage_path or not self._storage_path.is_file():
                self._persisted_lines = 0
                return 0
            loaded: Deque[Dict[str, Any]] = deque(maxlen=self._max_events)
            valid = 0
            max_seq = 0
            try:
                with self._storage_path.open("r", encoding="utf-8", errors="replace") as fh:
                    for idx, raw_line in enumerate(fh, start=1):
                        s = raw_line.strip()
                        if not s:
                            continue
                        try:
                            ev = json.loads(s)
                        except json.JSONDecodeError:
                            continue
                        if not isinstance(ev, dict):
                            continue
                        valid += 1
                        try:
                            max_seq = max(max_seq, int(ev.get("seq") or idx))
                        except (TypeError, ValueError):
                            pass
                        loaded.appendleft(ev)
            except Exception:
                return 0
            self._events = loaded
            self._seq = max(self._seq, max_seq, valid)
            self._persisted_lines = valid
            for ev in self._events:
                if ev.get("status") in ("done", "error"):
                    self._last_completed = dict(ev)
                    break
            return len(self._events)

    def set_ide_fallback_notice(self, reason: str, job_id: str = "") -> Dict[str, Any]:
        with self._lock:
            self._ide_fallback_notice = {
                "active": True,
                "reason": _redact_secrets(reason) or "Каналы ZCA недоступны",
                "job_id": str(job_id or ""),
                "timestamp": time.time(),
            }
            return dict(self._ide_fallback_notice)

    def clear_ide_fallback_notice(self) -> None:
        with self._lock:
            self._ide_fallback_notice = None

    def get_ide_fallback_notice(self) -> Optional[Dict[str, Any]]:
        with self._lock:
            return dict(self._ide_fallback_notice) if self._ide_fallback_notice else None

    def stop_all_active(self, reason: str = "Остановлено пользователем") -> int:
        with self._lock:
            active_ids = list(self._active_requests.keys())
        stopped = 0
        for rid in active_ids:
            try:
                self.log_event(
                    req_id=rid,
                    status="error",
                    stage_state="error",
                    error=reason,
                    detail=reason,
                )
                stopped += 1
            except Exception:
                pass
        return stopped

    def is_request_active(self, req_id: str) -> bool:
        """Returns True if req_id is currently tracked as active."""
        if not req_id:
            return False
        with self._lock:
            return req_id in self._active_requests

    def log_event(
        self,
        req_id: str,
        status: str,
        source: Optional[str] = None,
        action: Optional[str] = None,
        requested_model: Optional[str] = None,
        actual_model: Optional[str] = None,
        provider: Optional[str] = None,
        channel: Optional[str] = None,
        contour: Optional[str] = None,
        role_tag: Optional[str] = None,
        ttft_ms: Optional[int] = None,
        duration_ms: Optional[int] = None,
        error: Optional[str] = None,
        detail: Optional[str] = None,
        stage: Optional[str] = None,
        stage_state: Optional[str] = None,
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
        tokens_saved: Optional[int] = None,
        selection_reason: Optional[str] = None,
        fallback_reason: Optional[str] = None,
        downgraded: Optional[bool] = None,
    ) -> Dict[str, Any]:
        """
        Single unified public method to record any ZCA lifecycle event.
        status: 'started' | 'streaming' | 'done' | 'error' | 'info'
        stage: 'ingress' | 'privacy' | 'router' | 'target'
        stage_state: 'active' | 'ok' | 'timeout' | 'error'
        """
        now_perf = time.perf_counter()
        now_iso = datetime.now(timezone.utc).isoformat()
        now_hms = time.strftime("%H:%M:%S")
        clean_status = (status or "info").strip().lower()
        clean_error = _redact_secrets(error)
        raw_detail = _redact_secrets(detail)
        rid = (req_id or f"evt-{int(time.time() * 1000)}").strip()

        with self._lock:
            self._seq += 1
            existing = self._active_requests.get(rid)

            eff_source = source or (existing.get("source") if existing else "API")
            eff_action = action or (existing.get("action") if existing else "chat.completions")
            eff_req_model = requested_model or (existing.get("requested_model") if existing else None)
            eff_act_model = actual_model or (existing.get("actual_model") if existing else None)
            eff_provider = provider or (existing.get("provider") if existing else None)
            eff_channel = channel or (existing.get("channel") if existing else None)
            from core.config import normalize_role_tag, resolve_contour
            eff_contour = contour or (existing.get("contour") if existing else None)
            if not eff_contour and (eff_provider or eff_channel):
                eff_contour = resolve_contour(
                    provider=eff_provider,
                    channel=eff_channel,
                    source=eff_source,
                )
            eff_role_tag = normalize_role_tag(role_tag, stage=stage or eff_action) or (existing.get("role_tag") if existing else None)
            clean_detail = raw_detail or (existing.get("detail") if existing else None)

            eff_stage = (
                stage
                or ("target" if clean_status == "streaming" or eff_channel else (existing.get("stage") if existing else "ingress"))
            )
            if stage_state:
                eff_state = stage_state
            elif clean_status == "done":
                eff_state = "ok"
            elif clean_status == "error":
                err_low = (clean_error or "").lower()
                eff_state = "timeout" if ("timeout" in err_low or "timed out" in err_low or "таймаут" in err_low) else "error"
            elif clean_status in ("started", "streaming"):
                eff_state = "active"
            else:
                eff_state = "idle"

            eff_pt = prompt_tokens if prompt_tokens is not None else (existing.get("prompt_tokens") if existing else None)
            eff_ct = completion_tokens if completion_tokens is not None else (existing.get("completion_tokens") if existing else None)
            eff_saved = tokens_saved if tokens_saved is not None else (existing.get("tokens_saved") if existing else None)

            start_perf = existing.get("start_perf", now_perf) if existing else now_perf
            computed_ttft = ttft_ms if ttft_ms is not None else (existing.get("ttft_ms") if existing else None)
            if clean_status == "streaming" and computed_ttft is None and existing is not None:
                computed_ttft = max(1, int((now_perf - start_perf) * 1000))

            computed_dur = duration_ms
            if clean_status in ("done", "error") and computed_dur is None and existing is not None:
                computed_dur = max(1, int((now_perf - start_perf) * 1000))

            actual_target = format_actual_target(eff_provider, eff_act_model)

            # Deduplicate repeated status='started' for an already active request (e.g. main.py + orchestrator)
            if clean_status == "started" and existing is not None:
                existing["source"] = eff_source
                existing["action"] = eff_action
                if eff_req_model:
                    existing["requested_model"] = eff_req_model
                if eff_act_model:
                    existing["actual_model"] = eff_act_model
                if eff_provider:
                    existing["provider"] = eff_provider
                if eff_channel:
                    existing["channel"] = eff_channel
                if eff_contour:
                    existing["contour"] = eff_contour
                if eff_role_tag:
                    existing["role_tag"] = eff_role_tag
                existing["stage"] = eff_stage
                existing["state"] = eff_state
                if clean_detail:
                    existing["detail"] = clean_detail
                existing["actual_target"] = format_actual_target(
                    existing.get("provider"),
                    existing.get("actual_model"),
                )
                for ev in self._events:
                    if ev.get("req_id") == rid and ev.get("status") == "started":
                        ev["source"] = existing["source"]
                        ev["action"] = existing["action"]
                        ev["requested_model"] = existing["requested_model"]
                        ev["actual_model"] = existing["actual_model"]
                        ev["provider"] = existing["provider"]
                        ev["actual_target"] = existing["actual_target"]
                        ev["channel"] = existing["channel"]
                        ev["contour"] = existing.get("contour")
                        ev["role_tag"] = existing.get("role_tag")
                        ev["stage"] = existing.get("stage", eff_stage)
                        ev["state"] = existing.get("state", eff_state)
                        ev["detail"] = existing["detail"]
                        updated_entry = dict(ev)
                        break
                else:
                    updated_entry = dict(existing)
                self._rewrite_disk_locked()
                live_snapshot = self._build_state_locked()
                subscribers = list(self._subscribers)
                if subscribers:
                    self._notify_subscribers(subscribers, {
                        "type": "activity",
                        "event": updated_entry,
                        "live": live_snapshot,
                    })
                return updated_entry

            if clean_status in ("started", "streaming"):
                self._active_requests[rid] = {
                    "req_id": rid,
                    "status": clean_status,
                    "source": eff_source,
                    "action": eff_action,
                    "requested_model": eff_req_model,
                    "actual_model": eff_act_model,
                    "provider": eff_provider,
                    "actual_target": actual_target,
                    "channel": eff_channel,
                    "contour": eff_contour,
                    "role_tag": eff_role_tag,
                    "stage": eff_stage,
                    "state": eff_state,
                    "prompt_tokens": eff_pt,
                    "completion_tokens": eff_ct,
                    "tokens_saved": eff_saved,
                    "start_perf": start_perf,
                    "started_at": existing.get("started_at", time.time()) if existing else time.time(),
                    "ttft_ms": computed_ttft,
                    "detail": clean_detail,
                }
            elif clean_status in ("done", "error"):
                self._active_requests.pop(rid, None)

            entry = {
                "seq": self._seq,
                "req_id": rid,
                "timestamp": now_iso,
                "time": now_hms,
                "status": clean_status,
                "source": eff_source,
                "action": eff_action,
                "requested_model": eff_req_model,
                "actual_model": eff_act_model,
                "provider": eff_provider,
                "actual_target": actual_target,
                "channel": eff_channel,
                "contour": eff_contour,
                "role_tag": eff_role_tag,
                "stage": eff_stage,
                "selection_reason": _redact_secrets(selection_reason) if selection_reason else None,
                "fallback_reason": _redact_secrets(fallback_reason) if fallback_reason else None,
                "downgraded": bool(downgraded) if downgraded is not None else bool(fallback_reason),
                "state": eff_state,
                "prompt_tokens": eff_pt,
                "completion_tokens": eff_ct,
                "tokens_saved": eff_saved,
                "ttft_ms": computed_ttft,
                "duration_ms": computed_dur,
                "error": clean_error,
                "detail": clean_detail,
            }
            self._events.appendleft(entry)
            self._append_disk_locked(entry)

            if clean_status in ("done", "error"):
                self._last_completed = dict(entry)

            live_snapshot = self._build_state_locked()
            subscribers = list(self._subscribers)

        role_prefix = f"[{eff_role_tag}] " if eff_role_tag else ""
        route_str = f"{eff_req_model or '?'} -> {role_prefix}{actual_target or '?'}"
        chan_str = f"[{eff_contour or eff_channel or eff_action}]"
        if clean_status == "error":
            logger.warning(f"[Activity] [{eff_source}] {chan_str} {route_str} ERROR ({computed_dur or 0}ms): {clean_error}")
        elif clean_status in ("started", "done"):
            ttft_part = f" ttft={computed_ttft}ms" if computed_ttft is not None else ""
            dur_part = f" total={computed_dur}ms" if computed_dur is not None else ""
            logger.info(f"[Activity] [{eff_source}] {chan_str} {route_str} status={clean_status}{ttft_part}{dur_part}")

        if subscribers:
            self._notify_subscribers(subscribers, {
                "type": "activity",
                "event": entry,
                "live": live_snapshot,
            })

        return entry

    def _build_state_locked(self) -> Dict[str, Any]:
        """Builds live state snapshot (caller must hold self._lock)."""
        if not self._active_requests:
            return {
                "status": "IDLE",
                "stage_status": "idle",
                "stage": self._last_completed.get("stage", "idle") if self._last_completed else "idle",
                "state": self._last_completed.get("state", "idle") if self._last_completed else "idle",
                "active_count": 0,
                "req_id": None,
                "source": None,
                "action": None,
                "requested_model": None,
                "actual_model": None,
                "provider": None,
                "actual_target": None,
                "channel": None,
                "contour": None,
                "role_tag": None,
                "ttft_ms": None,
                "active_requests": [],
                "last_completed": dict(self._last_completed) if self._last_completed else None,
            }

        active_list = list(self._active_requests.values())
        latest = active_list[-1]
        return {
            "status": latest.get("status", "started").upper(),
            "stage_status": latest.get("status", "started"),
            "stage": latest.get("stage", "router"),
            "state": latest.get("state", "active"),
            "active_count": len(active_list),
            "req_id": latest.get("req_id"),
            "source": latest.get("source"),
            "action": latest.get("action"),
            "requested_model": latest.get("requested_model"),
            "actual_model": latest.get("actual_model"),
            "provider": latest.get("provider"),
            "actual_target": latest.get("actual_target"),
            "channel": latest.get("channel"),
            "contour": latest.get("contour"),
            "role_tag": latest.get("role_tag"),
            "ttft_ms": latest.get("ttft_ms"),
            "active_requests": [
                {
                    "req_id": r["req_id"],
                    "status": r["status"],
                    "source": r["source"],
                    "actual_target": r["actual_target"],
                    "channel": r["channel"],
                    "contour": r.get("contour"),
                    "role_tag": r.get("role_tag"),
                    "ttft_ms": r["ttft_ms"],
                }
                for r in active_list
            ],
            "last_completed": dict(self._last_completed) if self._last_completed else None,
        }

    def get_state(self) -> Dict[str, Any]:
        """Returns current real-time status snapshot ('IDLE' or active model/provider/channel)."""
        with self._lock:
            return self._build_state_locked()

    def get_recent_events(self, limit: int = 50) -> List[Dict[str, Any]]:
        """Returns recent activity events ordered newest-first."""
        safe_limit = max(1, min(200, int(limit or 50)))
        with self._lock:
            return [dict(e) for e in list(self._events)[:safe_limit]]

    def clear(self):
        """Clears stored activity events (memory and disk) and resets active tracking."""
        with self._lock:
            self._events.clear()
            self._active_requests.clear()
            self._last_completed = None
            self._rewrite_disk_locked()
            live_snapshot = self._build_state_locked()
            subscribers = list(self._subscribers)
        if subscribers:
            self._notify_subscribers(subscribers, {
                "type": "snapshot",
                "events": [],
                "live": live_snapshot,
            })

    def subscribe(self) -> Tuple[asyncio.Queue, Optional[asyncio.AbstractEventLoop]]:
        """Subscribes an SSE listener queue bound to the current event loop."""
        q: asyncio.Queue = asyncio.Queue(maxsize=100)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        sub = (q, loop)
        with self._lock:
            self._subscribers.append(sub)
        return sub

    def unsubscribe(self, sub: Tuple[asyncio.Queue, Optional[asyncio.AbstractEventLoop]]):
        """Removes an SSE listener queue."""
        with self._lock:
            if sub in self._subscribers:
                self._subscribers.remove(sub)

    @staticmethod
    def _push_to_queue(q: asyncio.Queue, payload: Dict[str, Any]):
        try:
            if q.full():
                try:
                    q.get_nowait()
                except asyncio.QueueEmpty:
                    pass
            q.put_nowait(payload)
        except Exception:
            pass

    def _notify_subscribers(
        self,
        subscribers: List[Tuple[asyncio.Queue, Optional[asyncio.AbstractEventLoop]]],
        payload: Dict[str, Any],
    ):
        try:
            current_loop = asyncio.get_running_loop()
        except RuntimeError:
            current_loop = None

        for q, sub_loop in subscribers:
            if sub_loop and not sub_loop.is_closed():
                if current_loop is sub_loop:
                    self._push_to_queue(q, payload)
                else:
                    try:
                        sub_loop.call_soon_threadsafe(self._push_to_queue, q, payload)
                    except Exception:
                        pass
            else:
                self._push_to_queue(q, payload)


activity_tracker = ActivityTracker()
