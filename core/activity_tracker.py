"""
End-to-End Activity Tracker & Live Model Indicator for zero-copy-agent.
Records every request across API, IDE, MCP, and Web UI channels through a single
public method `log_event()`, redacting secrets and streaming updates to the UI via SSE.
"""
import asyncio
import logging
import re
import threading
import time
from collections import deque
from datetime import datetime, timezone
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

    def __init__(self, max_events: int = 200):
        self._lock = threading.Lock()
        self._events: Deque[Dict[str, Any]] = deque(maxlen=max_events)
        self._active_requests: Dict[str, Dict[str, Any]] = {}
        self._last_completed: Optional[Dict[str, Any]] = None
        self._subscribers: List[Tuple[asyncio.Queue, Optional[asyncio.AbstractEventLoop]]] = []
        self._seq = 0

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
        ttft_ms: Optional[int] = None,
        duration_ms: Optional[int] = None,
        error: Optional[str] = None,
        detail: Optional[str] = None,
        stage: Optional[str] = None,
        stage_state: Optional[str] = None,
        prompt_tokens: Optional[int] = None,
        completion_tokens: Optional[int] = None,
        tokens_saved: Optional[int] = None,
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
                        ev["stage"] = existing.get("stage", eff_stage)
                        ev["state"] = existing.get("state", eff_state)
                        ev["detail"] = existing["detail"]
                        updated_entry = dict(ev)
                        break
                else:
                    updated_entry = dict(existing)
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
                "stage": eff_stage,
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

            if clean_status in ("done", "error"):
                self._last_completed = dict(entry)

            live_snapshot = self._build_state_locked()
            subscribers = list(self._subscribers)

        route_str = f"{eff_req_model or '?'} -> {actual_target or '?'}"
        chan_str = f"[{eff_channel or eff_action}]"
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
            "ttft_ms": latest.get("ttft_ms"),
            "active_requests": [
                {
                    "req_id": r["req_id"],
                    "status": r["status"],
                    "source": r["source"],
                    "actual_target": r["actual_target"],
                    "channel": r["channel"],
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
        """Clears stored activity events and resets active tracking."""
        with self._lock:
            self._events.clear()
            self._active_requests.clear()
            self._last_completed = None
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
