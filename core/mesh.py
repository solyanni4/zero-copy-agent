"""
Multi-Account Quota Mesh & Circuit Breaker for zero-copy-agent.
Distributes requests across multiple API keys and browser web-sessions per provider,
handles rate limits (429/404/5xx), tracks RPM/TPM/RPD usage, persists 0/0 Free Tier
flags per key, and performs seamless idempotent failover.
"""
import hashlib
import json
import logging
import os
import random
import re
import threading
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

from core.config import get_runtime_cwd

logger = logging.getLogger("zcao.mesh")

try:
    from zoneinfo import ZoneInfo
    _PT_TZ = ZoneInfo("America/Los_Angeles")
except Exception:
    _PT_TZ = None


def _pacific_now(now_ts: Optional[float] = None) -> datetime:
    ts = time.time() if now_ts is None else float(now_ts)
    dt_utc = datetime.fromtimestamp(ts, tz=timezone.utc)
    if _PT_TZ is not None:
        try:
            return dt_utc.astimezone(_PT_TZ)
        except Exception:
            pass
    # Safe PST (-08:00) fallback if tzdata is missing on Windows
    return dt_utc.astimezone(timezone(timedelta(hours=-8)))


def get_pacific_day_key(now_ts: Optional[float] = None) -> str:
    return _pacific_now(now_ts).strftime("%Y-%m-%d")


def seconds_until_pacific_midnight(now_ts: Optional[float] = None) -> Tuple[float, float]:
    """Returns (seconds_remaining, next_midnight_unix_ts) in America/Los_Angeles."""
    ts = time.time() if now_ts is None else float(now_ts)
    pt_now = _pacific_now(ts)
    next_midnight = (pt_now + timedelta(days=1)).replace(hour=0, minute=0, second=0, microsecond=0)
    delta = max(1.0, (next_midnight - pt_now).total_seconds())
    return delta, ts + delta


def _parse_delay_seconds(raw_val: Any) -> Optional[float]:
    if raw_val is None:
        return None
    if isinstance(raw_val, (int, float)):
        return max(1.0, float(raw_val))
    s = str(raw_val).strip().lower()
    if not s:
        return None
    if re.fullmatch(r"\d+(?:\.\d+)?", s):
        return max(1.0, float(s))
    total = 0.0
    matched = False
    for num, unit in re.findall(r"(\d+(?:\.\d+)?)\s*(ms|s|m|h)", s):
        matched = True
        val = float(num)
        if unit == "ms":
            total += val / 1000.0
        elif unit == "s":
            total += val
        elif unit == "m":
            total += val * 60.0
        elif unit == "h":
            total += val * 3600.0
    return max(1.0, total) if matched else None


def classify_rate_limit_429(
    body_text: Optional[str] = None,
    headers: Optional[Dict[str, Any]] = None,
    response_json: Optional[Any] = None,
    now_ts: Optional[float] = None,
) -> Dict[str, Any]:
    """
    Classifies an HTTP 429 (RESOURCE_EXHAUSTED) response into:
      - 'zero_quota': 0/0 Free Tier (limit: 0 / quotaValue: '0')
      - 'rpd_exhausted': PerDay / RPD limit -> cooldown until 00:00 PT
      - 'rpm_cooldown': PerMinute / RPM / TPM limit -> retryDelay / Retry-After / 60s
    """
    ts = time.time() if now_ts is None else float(now_ts)
    text = str(body_text or "")
    parsed = response_json
    if parsed is None and text.strip().startswith("{"):
        try:
            parsed = json.loads(text)
        except Exception:
            parsed = None

    headers_low = {str(k).lower(): v for k, v in (headers or {}).items()}
    retry_after = _parse_delay_seconds(headers_low.get("retry-after"))
    retry_delay = None
    quota_ids: List[str] = []
    quota_metrics: List[str] = []
    quota_values: List[str] = []
    has_explicit_zero = False

    def _walk(obj: Any):
        nonlocal retry_delay, has_explicit_zero
        if isinstance(obj, dict):
            for k, v in obj.items():
                kl = str(k).lower()
                if kl in ("retrydelay", "retry_delay", "retry_after") and retry_delay is None:
                    d = _parse_delay_seconds(v)
                    if d is not None:
                        retry_delay = d
                elif kl in ("quotaid", "quota_id"):
                    quota_ids.append(str(v))
                elif kl in ("quotametric", "quota_metric"):
                    quota_metrics.append(str(v))
                elif kl in ("quotavalue", "quota_value", "limit", "quota_limit"):
                    sv = str(v).strip()
                    quota_values.append(sv)
                    if sv in ("0", "0.0"):
                        has_explicit_zero = True
                elif kl == "quotadimensions" and isinstance(v, dict):
                    pass
                _walk(v)
        elif isinstance(obj, list):
            for item in obj:
                _walk(item)

    if parsed is not None:
        _walk(parsed)

    if retry_delay is None:
        m_delay = re.search(r'"?retryDelay"?\s*:\s*"?([0-9]+(?:\.[0-9]+)?\s*(?:ms|s|m|h)?)"?', text, re.IGNORECASE)
        if m_delay:
            retry_delay = _parse_delay_seconds(m_delay.group(1))

    if not has_explicit_zero:
        if re.search(r'(?:limit\s*:\s*0\b|"quotaValue"\s*:\s*"?0"?|"quota_limit"\s*:\s*0\b|\b0\s*/\s*0\b)', text, re.IGNORECASE):
            has_explicit_zero = True

    combined_meta = " ".join(quota_ids + quota_metrics + [text]).lower()

    if has_explicit_zero:
        return {
            "reason": "zero_quota",
            "state_class": "DENIED",
            "cooldown_seconds": 3600.0,
            "reset_at": ts + 3600.0,
            "detail": "0/0 Free Tier (DENIED, retryDelay ignored)",
        }

    is_rpd = any(
        tok in combined_meta
        for tok in ("perday", "per_day", "requestsperday", "requests_per_day", "rpd", "daily")
    )
    if is_rpd:
        secs, reset_ts = seconds_until_pacific_midnight(ts)
        return {
            "reason": "rpd_exhausted",
            "state_class": "EXHAUSTED",
            "cooldown_seconds": secs,
            "reset_at": reset_ts,
            "detail": "Исчерпан суточный лимит (EXHAUSTED, сброс в 00:00 PT)",
        }

    eff_delay = retry_delay if retry_delay is not None else (retry_after if retry_after is not None else 60.0)
    return {
        "reason": "rpm_cooldown",
        "state_class": "COOLDOWN",
        "cooldown_seconds": float(eff_delay),
        "reset_at": ts + float(eff_delay),
        "detail": f"Минутный лимит (COOLDOWN, пауза {int(round(eff_delay))}s)",
    }


def validate_api_key(
    api_key: Optional[str],
    protocol: Optional[str] = None,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
) -> Tuple[bool, str]:
    """Validates API key format without rejecting modern Google AI Studio AQ.* keys."""
    raw = "" if api_key is None else str(api_key)
    clean = raw.strip()
    if not clean:
        return False, "empty_key"
    if len(clean) < 4:
        return False, "key_too_short"
    if any(ch.isspace() for ch in clean):
        return False, "whitespace_in_key"
    low = clean.lower()
    if low in ("your-api-key", "your_api_key", "changeme", "placeholder", "example", "none", "null") or low.startswith("your-"):
        return False, "placeholder_key"
    return True, "ok"


def is_valid_google_api_key(
    api_key: Optional[str],
    protocol: Optional[str] = None,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
) -> bool:
    """Checks API key validity (accepts both AIza* and AQ.* Google AI Studio tokens)."""
    ok, _ = validate_api_key(api_key, protocol=protocol, provider=provider, base_url=base_url)
    return ok


def resolve_pool_key(
    provider: Optional[str],
    protocol: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Maps per-slot provider names (e.g. api1..api6 with protocol=gemini) to a shared QuotaMesh pool."""
    prov_low = str(provider or "").strip().lower()
    proto_low = str(protocol or "").strip().lower()
    url_low = str(base_url or "").strip().lower()

    if (
        prov_low in ("gemini", "google")
        or proto_low == "gemini"
        or "generativelanguage.googleapis.com" in url_low
    ):
        return "gemini"
    if prov_low in ("openai", "chatgpt"):
        return "openai"
    return prov_low or proto_low or "custom"


def _mask_key_preview(key: str) -> str:
    clean = str(key or "").strip()
    if len(clean) > 10:
        return f"{clean[:6]}...{clean[-4:]}"
    return "***" if clean else ""


def _key_fingerprint(account_id: str, key: str, project_id: Optional[str] = None) -> str:
    scope = str(project_id or account_id or "").strip()
    digest = hashlib.sha256(key.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"{scope}:{digest}"


def _project_model_key(project_id: Optional[str], account_id: str, key: str, model: str) -> str:
    scope = str(project_id or "").strip() or _key_fingerprint(account_id, key)
    return f"{scope}::{model.strip().lower()}"


DENIED_BACKOFF_SCHEDULE_S = (3600.0, 21600.0, 86400.0)  # 1h -> 6h -> 24h


DEFAULT_FREE_TIER_LIMITS: Dict[str, Dict[str, int]] = {
    "gemini-4-hydrogen": {"rpm": 5, "tpm": 250000, "rpd": 20},
    "gemini-3.8-flash": {"rpm": 5, "tpm": 250000, "rpd": 20},
    "gemini-3.5-flash-lite": {"rpm": 15, "tpm": 250000, "rpd": 500},
}


class KeyState:
    def __init__(
        self,
        key: str,
        account_id: Optional[str] = None,
        auth_type: str = "api_key",
        protocol: str = "openai_compatible",
        base_url: Optional[str] = None,
        proxy: Optional[str] = "auto",
        models: Optional[List[str]] = None,
    ):
        self.key = key
        self.account_id = account_id or key
        self.auth_type = auth_type
        self.protocol = protocol or "openai_compatible"
        self.base_url = base_url
        self.proxy = proxy or "auto"
        self.models = list(models) if models else []
        self.consecutive_failures = 0
        self.tripped_until = 0.0
        self.model_cooldowns: Dict[str, float] = {}
        self.model_cooldown_reasons: Dict[str, Dict[str, Any]] = {}
        self.zero_quota_models: Set[str] = set()
        self.total_requests = 0
        self.total_successes = 0
        self.total_failures = 0
        self.provider: str = ""
        self.project_id: Optional[str] = None
        self.status_class: str = "HEALTHY"
        self.denied_models: Dict[str, Dict[str, Any]] = {}
        self.last_error: Optional[str] = None
        self.last_http_status: Optional[int] = None
        self.last_error_at: Optional[float] = None
        self.ewma_ms: Optional[float] = None
        self.rpm_limit: Optional[int] = None
        self.quota_limits: Dict[str, Dict[str, int]] = {}
        self._request_timestamps: deque = deque(maxlen=500)
        self._model_rpm_ts: Dict[str, deque] = {}
        self._model_tpm_events: Dict[str, deque] = {}
        self._model_rpd_counts: Dict[str, Tuple[str, int]] = {}
        self._rpm_exhausted_until: Dict[str, float] = {}
        self._rpd_exhausted_day: Dict[str, str] = {}

    def get_model_limits(self, model: str) -> Dict[str, Optional[int]]:
        norm_m = (model or "").strip().lower()
        custom = self.quota_limits.get(norm_m) or {}
        defaults = DEFAULT_FREE_TIER_LIMITS.get(norm_m) or {}
        rpm_lim = custom.get("rpm") if custom.get("rpm") is not None else (defaults.get("rpm") or self.rpm_limit)
        tpm_lim = custom.get("tpm") if custom.get("tpm") is not None else defaults.get("tpm")
        rpd_lim = custom.get("rpd") if custom.get("rpd") is not None else defaults.get("rpd")
        return {"rpm": rpm_lim, "tpm": tpm_lim, "rpd": rpd_lim}

    def mark_request(self, model: Optional[str] = None):
        now = time.time()
        self.total_requests += 1
        self._request_timestamps.append(now)
        if model:
            norm_m = model.strip().lower()
            if norm_m:
                dq = self._model_rpm_ts.setdefault(norm_m, deque(maxlen=500))
                dq.append(now)
                day_key = get_pacific_day_key(now)
                prev_day, prev_cnt = self._model_rpd_counts.get(norm_m, (day_key, 0))
                self._model_rpd_counts[norm_m] = (day_key, (prev_cnt + 1) if prev_day == day_key else 1)

    def record_tokens(self, model: Optional[str], tokens: int):
        if not model or not tokens or tokens <= 0:
            return
        norm_m = model.strip().lower()
        if not norm_m:
            return
        now = time.time()
        dq = self._model_tpm_events.setdefault(norm_m, deque(maxlen=500))
        dq.append((now, int(tokens)))

    def get_rpm_used(self) -> int:
        cutoff = time.time() - 60.0
        while self._request_timestamps and self._request_timestamps[0] < cutoff:
            self._request_timestamps.popleft()
        return len(self._request_timestamps)

    def get_model_usage(self, model: str, now_ts: Optional[float] = None) -> Dict[str, Any]:
        now = time.time() if now_ts is None else float(now_ts)
        norm_m = (model or "").strip().lower()
        cutoff = now - 60.0

        rpm_dq = self._model_rpm_ts.get(norm_m)
        rpm_val = 0
        if rpm_dq:
            while rpm_dq and rpm_dq[0] < cutoff:
                rpm_dq.popleft()
            rpm_val = len(rpm_dq)

        tpm_dq = self._model_tpm_events.get(norm_m)
        tpm_val = 0
        if tpm_dq:
            while tpm_dq and tpm_dq[0][0] < cutoff:
                tpm_dq.popleft()
            tpm_val = sum(t for _, t in tpm_dq)

        day_key = get_pacific_day_key(now)
        prev_day, prev_cnt = self._model_rpd_counts.get(norm_m, (day_key, 0))
        rpd_val = prev_cnt if prev_day == day_key else 0

        limits = self.get_model_limits(norm_m)
        rpm_lim = limits["rpm"]
        tpm_lim = limits["tpm"]
        rpd_lim = limits["rpd"]

        if now < self._rpm_exhausted_until.get(norm_m, 0.0):
            rpm_rem = 0 if rpm_lim is not None else None
        else:
            rpm_rem = max(0, rpm_lim - rpm_val) if rpm_lim is not None else None

        tpm_rem = max(0, tpm_lim - tpm_val) if tpm_lim is not None else None

        if self._rpd_exhausted_day.get(norm_m) == day_key:
            rpd_rem = 0 if rpd_lim is not None else None
        else:
            rpd_rem = max(0, rpd_lim - rpd_val) if rpd_lim is not None else None

        return {
            "rpm": rpm_val,
            "rpm_limit": rpm_lim,
            "rpm_remaining": rpm_rem,
            "tpm": tpm_val,
            "tpm_limit": tpm_lim,
            "tpm_remaining": tpm_rem,
            "rpd": rpd_val,
            "rpd_limit": rpd_lim,
            "rpd_remaining": rpd_rem,
        }

    def record_latency(self, latency_ms: float):
        if latency_ms is None or latency_ms < 0:
            return
        alpha = 0.3
        if self.ewma_ms is None:
            self.ewma_ms = round(float(latency_ms), 1)
        else:
            self.ewma_ms = round(alpha * float(latency_ms) + (1.0 - alpha) * self.ewma_ms, 1)

    def is_healthy(self, model: Optional[str] = None) -> bool:
        if getattr(self, "status_class", "HEALTHY") == "INVALID_KEY":
            return False
        now = time.time()
        if now < self.tripped_until:
            return False
        if model:
            norm_m = model.strip().lower()
            denied_info = getattr(self, "denied_models", {}).get(norm_m)
            if isinstance(denied_info, dict):
                if now < float(denied_info.get("until", 0.0)):
                    return False
            elif norm_m in self.zero_quota_models:
                return False
            if norm_m and now < self.model_cooldowns.get(norm_m, 0.0):
                return False
        return True

    def mark_denied(self, model: str, now_ts: Optional[float] = None, detail: str = "") -> float:
        """Marks (project, model) as DENIED with 1h -> 6h -> 24h exponential backoff (ignoring retryDelay)."""
        norm_m = (model or "").strip().lower()
        if not norm_m:
            return 0.0
        now = time.time() if now_ts is None else float(now_ts)
        prev = self.denied_models.get(norm_m) or {}
        attempts = int(prev.get("attempts", 0)) + 1
        idx = min(attempts - 1, len(DENIED_BACKOFF_SCHEDULE_S) - 1)
        backoff_s = DENIED_BACKOFF_SCHEDULE_S[idx]
        until = now + backoff_s
        self.denied_models[norm_m] = {
            "attempts": attempts,
            "until": until,
            "detail": detail or "0/0 Free Tier (DENIED)",
        }
        self.zero_quota_models.add(norm_m)
        self.model_cooldown_reasons[norm_m] = {
            "reason": "zero_quota",
            "state_class": "DENIED",
            "until": until,
            "reset_at": until,
            "detail": detail or f"DENIED ({int(backoff_s // 3600)}h backoff)",
        }
        return until

    def trip(self, cooldown_seconds: float = 300.0):
        self.tripped_until = time.time() + cooldown_seconds
        id_display = self.account_id if self.auth_type == "browser_session" else f"...{self.key[-4:] if len(self.key) > 4 else '***'}"
        logger.warning(f"[QuotaMesh] Circuit tripped for account/key '{id_display}'. Cooldown: {cooldown_seconds}s")

    def trip_model(
        self,
        model: str,
        seconds: float = 300.0,
        reason: str = "rpm_cooldown",
        reset_at: Optional[float] = None,
        detail: str = "",
    ):
        norm_m = (model or "").strip().lower()
        if not norm_m:
            self.trip(cooldown_seconds=seconds)
            return
        now = time.time()
        until = now + max(1.0, float(seconds))
        self.model_cooldowns[norm_m] = until
        self.model_cooldown_reasons[norm_m] = {
            "reason": reason,
            "until": until,
            "reset_at": reset_at or until,
            "detail": detail,
        }
        id_display = self.account_id if self.auth_type == "browser_session" else f"...{self.key[-4:] if len(self.key) > 4 else '***'}"
        logger.warning(f"[QuotaMesh] Model '{norm_m}' tripped ({reason}) for '{id_display}'. Cooldown: {round(seconds, 1)}s")

    def mark_zero_quota(self, model: str, detail: str = ""):
        norm_m = (model or "").strip().lower()
        if not norm_m:
            return
        self.zero_quota_models.add(norm_m)
        self.model_cooldown_reasons[norm_m] = {
            "reason": "zero_quota",
            "until": 0.0,
            "reset_at": None,
            "detail": detail or "0/0 Free Tier",
        }
        id_display = self.account_id if self.auth_type == "browser_session" else f"...{self.key[-4:] if len(self.key) > 4 else '***'}"
        logger.warning(f"[QuotaMesh] Model '{norm_m}' marked zero_quota (0/0 Free Tier) for '{id_display}'")

    def reset(self, model: Optional[str] = None):
        self.consecutive_failures = 0
        if model:
            norm_m = model.strip().lower()
            self.model_cooldowns.pop(norm_m, None)
            self._rpm_exhausted_until.pop(norm_m, None)
            if norm_m not in self.zero_quota_models:
                self.model_cooldown_reasons.pop(norm_m, None)
        else:
            self.tripped_until = 0.0
            self.model_cooldowns.clear()
            self._rpm_exhausted_until.clear()
            self.model_cooldown_reasons = {
                m: info for m, info in self.model_cooldown_reasons.items()
                if m in self.zero_quota_models
            }


class QuotaMesh:
    """Manages multi-account keys and browser sessions with health failover across providers."""

    def __init__(self, state_path: Optional[Path] = None):
        self._pools: Dict[str, List[KeyState]] = {}
        self._index: Dict[str, int] = {}
        self._web_pools: Dict[str, List[KeyState]] = {}
        self._web_index: Dict[str, int] = {}
        self._provider_aliases: Dict[str, str] = {}
        self._rejected_tokens: List[Dict[str, Any]] = []
        self._disabled_accounts: List[Dict[str, Any]] = []
        self._lock = threading.Lock()
        from core.config import get_data_dir, is_isolated_workspace_active
        if state_path is not None:
            self._state_path: Path = state_path
        elif is_isolated_workspace_active():
            self._state_path = get_data_dir() / "quota_state.json"
        else:
            self._state_path = get_runtime_cwd() / "quota_state.json"
        self._persisted_rpd_usage: Dict[str, Dict[str, Any]] = {}
        self._persisted_denied_quotas: Dict[str, Dict[str, Any]] = {}
        self._persisted_invalid_keys: Dict[str, Dict[str, Any]] = {}
        self._persisted_rpd_exhausted: Dict[str, str] = {}
        self._channel_cooldowns: Dict[str, Dict[str, Any]] = {}
        self._channel_health: Dict[str, Dict[str, Any]] = {}
        self._persisted_zero_quota: Dict[str, List[str]] = self._load_persisted_state()
        self._bridge_usage: Dict[str, Any] = {
            "status": "unknown",
            "windows": [],
            "updated_at": None,
            "raw_preview": "",
            "rate_limited": False,
        }

    def _load_persisted_state(self) -> Dict[str, List[str]]:
        if not self._state_path.exists():
            return {}
        try:
            raw = json.loads(self._state_path.read_text(encoding="utf-8"))
            today_pt = get_pacific_day_key()
            rpd_raw = raw.get("rpd_usage", {})
            if isinstance(rpd_raw, dict):
                self._persisted_rpd_usage = {
                    str(fp): entry
                    for fp, entry in rpd_raw.items()
                    if isinstance(entry, dict) and entry.get("day") == today_pt and isinstance(entry.get("counts"), dict)
                }
            dq_raw = raw.get("denied_quotas", {})
            if isinstance(dq_raw, dict):
                self._persisted_denied_quotas = {
                    str(k): v for k, v in dq_raw.items() if isinstance(v, dict)
                }
            ik_raw = raw.get("invalid_keys", {})
            if isinstance(ik_raw, dict):
                self._persisted_invalid_keys = {
                    str(k): v for k, v in ik_raw.items() if isinstance(v, dict)
                }
            re_raw = raw.get("rpd_exhausted", {})
            if isinstance(re_raw, dict):
                self._persisted_rpd_exhausted = {
                    str(k): str(v) for k, v in re_raw.items() if str(v) == today_pt
                }
            cc_raw = raw.get("channel_cooldowns", {})
            if isinstance(cc_raw, dict):
                now_ts = time.time()
                self._channel_cooldowns = {
                    str(k).strip().lower(): v
                    for k, v in cc_raw.items()
                    if isinstance(v, dict) and float(v.get("until_ts", 0.0) or 0.0) > now_ts
                }
            ch_raw = raw.get("channel_health", {})
            if isinstance(ch_raw, dict):
                loaded_health: Dict[str, Dict[str, Any]] = {}
                for hk, hv in ch_raw.items():
                    if not isinstance(hv, dict):
                        continue
                    rec = dict(hv)
                    rec["half_open_probe_in_flight"] = False
                    norm_hk = str(hk).strip().lower()
                    rec_ch = str(rec.get("channel") or norm_hk.rsplit(":", 1)[0] if ":" in norm_hk else norm_hk).strip().lower()
                    rec_model = rec.get("model")
                    if not self._is_valid_channel_model_pair(rec_ch, rec_model):
                        continue
                    loaded_health[norm_hk] = rec
                deduped_health: Dict[str, Any] = {}
                for raw_k, raw_v in loaded_health.items():
                    if not isinstance(raw_v, dict):
                        continue
                    ch_val = str(raw_v.get("channel") or raw_k.split(":", 1)[0] or "unknown").strip().lower()
                    mod_val = self.normalize_health_model(ch_val, raw_v.get("model"))
                    canon_k = self._health_key(ch_val, mod_val)
                    if canon_k.startswith("local:ollama:ollama/"):
                        canon_k = "local:ollama:" + canon_k[len("local:ollama:ollama/"):]
                    norm_rec = dict(raw_v)
                    norm_rec["key"] = canon_k
                    norm_rec["channel"] = ch_val
                    norm_rec["model"] = mod_val
                    existing = deduped_health.get(canon_k)
                    if existing is None or float(norm_rec.get("updated_at") or 0.0) >= float(existing.get("updated_at") or 0.0):
                        deduped_health[canon_k] = norm_rec
                self._channel_health = deduped_health
            zq = raw.get("zero_quota", {})
            if isinstance(zq, dict):
                return {str(k): [str(m).strip().lower() for m in v if m] for k, v in zq.items() if isinstance(v, list)}
        except Exception as e:
            logger.debug(f"[QuotaMesh] Failed to load quota_state.json: {e}")
        return {}

    def _save_persisted_state(self) -> None:
        try:
            self._state_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "zero_quota": self._persisted_zero_quota,
                "denied_quotas": self._persisted_denied_quotas,
                "invalid_keys": self._persisted_invalid_keys,
                "rpd_exhausted": self._persisted_rpd_exhausted,
                "rpd_usage": self._persisted_rpd_usage,
                "channel_cooldowns": self._channel_cooldowns,
                "channel_health": self._channel_health,
                "updated_at": time.time(),
            }
            tmp_path = self._state_path.with_name(f"{self._state_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._state_path)
        except Exception as e:
            logger.debug(f"[QuotaMesh] Failed to save quota_state.json: {e}")

    def _resolve_pool_name(self, provider: str) -> str:
        """Resolves provider/account alias (e.g. api1..api6 or google) to canonical pool key."""
        prov_low = str(provider or "").strip().lower()
        if prov_low in self._pools:
            return prov_low
        if prov_low in getattr(self, "_provider_aliases", {}):
            return self._provider_aliases[prov_low]
        if prov_low == "google" and "gemini" in self._pools:
            return "gemini"
        if prov_low == "gemini" and "google" in self._pools:
            return "google"
        if prov_low == "chatgpt" and "openai" in self._pools:
            return "openai"
        return prov_low

    def sync_active_accounts(self, accounts: List[Any], execution_policy: Optional[Any] = None):
        """Atomically synchronizes registered and active provider keys and web sessions preserving health state."""
        from core.config import is_provider_enabled_by_policy

        with self._lock:
            self._rejected_tokens = []
            self._disabled_accounts = []
            new_pools: Dict[str, List[KeyState]] = {}
            new_web_pools: Dict[str, List[KeyState]] = {}
            new_aliases: Dict[str, str] = {}
            active_fps: Set[str] = set()

            for acc in accounts:
                status = getattr(acc, "status", "active")
                provider = getattr(acc, "provider", "").lower()
                auth_type = getattr(acc, "auth_type", "api_key")
                acc_id = getattr(acc, "id", "")
                acc_protocol = getattr(acc, "protocol", None) or "openai_compatible"
                acc_base_url = getattr(acc, "base_url", None)
                acc_enabled = getattr(acc, "enabled", True)

                if status != "active" or acc_enabled is False:
                    self._disabled_accounts.append({
                        "account_id": acc_id or provider,
                        "provider": provider,
                        "auth_type": auth_type,
                        "reason": "disabled_by_config" if acc_enabled is False else f"status:{status}",
                    })
                    continue

                if execution_policy is not None:
                    allowed, policy_reason = is_provider_enabled_by_policy(
                        provider=provider,
                        auth_type=auth_type,
                        protocol=acc_protocol,
                        base_url=acc_base_url,
                        policy=execution_policy,
                        account_enabled=acc_enabled,
                    )
                    if not allowed:
                        self._disabled_accounts.append({
                            "account_id": acc_id or provider,
                            "provider": provider,
                            "auth_type": auth_type,
                            "reason": policy_reason,
                        })
                        continue

                api_key = getattr(acc, "api_key", None)
                if api_key and str(api_key).strip():
                    clean_key = str(api_key).strip()
                    acc_protocol = getattr(acc, "protocol", None) or "openai_compatible"
                    acc_base_url = getattr(acc, "base_url", None)
                    acc_proxy = getattr(acc, "proxy", None) or "auto"
                    is_ok, reject_reason = validate_api_key(clean_key, protocol=acc_protocol, provider=provider, base_url=acc_base_url)
                    if not is_ok:
                        logger.warning(f"[QuotaMesh] Skipping invalid API key ({reject_reason}) for account '{acc_id or provider}'.")
                        self._rejected_tokens.append({
                            "account_id": acc_id or provider,
                            "provider": provider,
                            "masked_key": _mask_key_preview(clean_key),
                            "reason": reject_reason,
                        })
                        continue
                    pool_key = resolve_pool_key(provider, protocol=acc_protocol, base_url=acc_base_url)
                    if provider and provider != pool_key:
                        new_aliases[provider] = pool_key
                    if acc_id and acc_id.strip().lower() != pool_key:
                        new_aliases[acc_id.strip().lower()] = pool_key
                    acc_models = [
                        getattr(m, "id", m) if not isinstance(m, str) else m
                        for m in (getattr(acc, "models", []) or [])
                        if getattr(m, "status", "active") == "active"
                    ]
                    if pool_key not in new_pools:
                        new_pools[pool_key] = []
                    existing_state = next(
                        (
                            k for k in (self._pools.get(pool_key, []) + self._pools.get(provider, []))
                            if k.key == clean_key and k.account_id == acc_id
                        ),
                        None
                    )
                    if existing_state:
                        existing_state.protocol = acc_protocol
                        existing_state.base_url = acc_base_url
                        existing_state.proxy = acc_proxy
                        existing_state.models = acc_models
                        existing_state.provider = provider or pool_key
                        ks = existing_state
                    else:
                        ks = KeyState(
                            clean_key,
                            account_id=acc_id,
                            auth_type="api_key",
                            protocol=acc_protocol,
                            base_url=acc_base_url,
                            proxy=acc_proxy,
                            models=acc_models,
                        )
                        ks.provider = provider or pool_key
                    ks.project_id = getattr(acc, "project_id", None)
                    fp = _key_fingerprint(acc_id, clean_key, project_id=ks.project_id)
                    active_fps.add(fp)
                    if fp in getattr(self, "_persisted_invalid_keys", {}):
                        ik_info = self._persisted_invalid_keys[fp]
                        ks.status_class = "INVALID_KEY"
                        ks.tripped_until = float("inf")
                        ks.last_http_status = ik_info.get("http_status")
                        ks.last_error = ik_info.get("detail") or "INVALID_KEY"
                    for zq_m in self._persisted_zero_quota.get(fp, []):
                        ks.mark_zero_quota(zq_m)
                    scope_prefix = f"{str(ks.project_id or '').strip() or fp}::"
                    now_ts = time.time()
                    for pmk, dq_info in getattr(self, "_persisted_denied_quotas", {}).items():
                        if pmk.startswith(scope_prefix) and isinstance(dq_info, dict):
                            m_name = pmk[len(scope_prefix):]
                            ks.denied_models[m_name] = dict(dq_info)
                            if now_ts < float(dq_info.get("until", 0.0)):
                                ks.zero_quota_models.add(m_name)
                    today_pt = get_pacific_day_key()
                    for pmk, exh_day in getattr(self, "_persisted_rpd_exhausted", {}).items():
                        if pmk.startswith(scope_prefix) and exh_day == today_pt:
                            m_name = pmk[len(scope_prefix):]
                            ks._rpd_exhausted_day[m_name] = today_pt
                            _, reset_ts = seconds_until_pacific_midnight(now_ts)
                            ks.trip_model(m_name, seconds=max(60.0, reset_ts - now_ts), reason="rpd_exhausted", reset_at=reset_ts)
                    rpd_entry = self._persisted_rpd_usage.get(fp)
                    if isinstance(rpd_entry, dict) and rpd_entry.get("day") == today_pt:
                        for m_key, cnt_val in (rpd_entry.get("counts") or {}).items():
                            if m_key not in ks._model_rpd_counts:
                                ks._model_rpd_counts[m_key] = (today_pt, int(cnt_val))
                    new_pools[pool_key].append(ks)

                elif auth_type == "browser_session":
                    acc_models = [
                        getattr(m, "id", m) if not isinstance(m, str) else m
                        for m in (getattr(acc, "models", []) or [])
                        if getattr(m, "status", "active") == "active"
                    ]
                    if provider not in new_web_pools:
                        new_web_pools[provider] = []
                    existing_state = next((k for k in self._web_pools.get(provider, []) if k.account_id == acc_id), None)
                    if existing_state:
                        existing_state.models = acc_models
                        new_web_pools[provider].append(existing_state)
                    else:
                        new_web_pools[provider].append(
                            KeyState(acc_id, account_id=acc_id, auth_type="browser_session", models=acc_models)
                        )

            self._pools = new_pools
            self._web_pools = new_web_pools
            self._provider_aliases = new_aliases
            for prov in new_pools:
                if prov not in self._index:
                    self._index[prov] = 0
            for prov in new_web_pools:
                if prov not in self._web_index:
                    self._web_index[prov] = 0

            # Auto-prune zero_quota entries for deleted/rotated keys
            stale_fps = [fp for fp in self._persisted_zero_quota if fp not in active_fps]
            if stale_fps:
                for fp in stale_fps:
                    self._persisted_zero_quota.pop(fp, None)
                self._save_persisted_state()

    def register_keys(self, provider: str, keys: List[str]):
        """Registers a list of API keys for a provider."""
        provider_name = provider.lower()
        with self._lock:
            if provider_name not in self._pools:
                self._pools[provider_name] = []
                self._index[provider_name] = 0

            existing = {k.key for k in self._pools[provider_name]}
            for key in keys:
                if key and key not in existing:
                    ks = KeyState(key.strip())
                    fp = _key_fingerprint(ks.account_id, ks.key)
                    for zq_m in self._persisted_zero_quota.get(fp, []):
                        ks.mark_zero_quota(zq_m)
                    self._pools[provider_name].append(ks)

    def get_pool_health(self) -> Dict[str, Any]:
        """Returns structured health of API key pools, web pools, per-key statuses, and rejected tokens."""
        with self._lock:
            now = time.time()
            api_summary: Dict[str, Dict[str, int]] = {}
            key_statuses: List[Dict[str, Any]] = []
            for prov, pool in self._pools.items():
                healthy = sum(1 for s in pool if s.is_healthy())
                api_summary[prov] = {
                    "total": len(pool),
                    "healthy": healthy,
                    "cooldown": max(0, len(pool) - healthy),
                }
                for s in pool:
                    is_ok = s.is_healthy()
                    rem_s = max(0, int(round(s.tripped_until - now))) if not is_ok and s.tripped_until not in (0.0, float("inf")) and s.tripped_until > now else 0
                    key_statuses.append({
                        "account_id": s.account_id,
                        "provider": getattr(s, "provider", "") or prov,
                        "pool": prov,
                        "masked_key": _mask_key_preview(s.key),
                        "status": "healthy" if is_ok else getattr(s, "status_class", "cooldown").lower(),
                        "state_class": "HEALTHY" if is_ok else getattr(s, "status_class", "COOLDOWN"),
                        "reason": None if is_ok else (s.last_error or "cooldown"),
                        "http_status": s.last_http_status,
                        "cooldown_remaining_s": rem_s,
                        "total_requests": s.total_requests,
                        "total_successes": s.total_successes,
                        "total_failures": getattr(s, "total_failures", 0),
                    })
            for rej in getattr(self, "_rejected_tokens", []):
                key_statuses.append({
                    "account_id": rej.get("account_id"),
                    "provider": rej.get("provider"),
                    "pool": None,
                    "masked_key": rej.get("masked_key", ""),
                    "status": "rejected",
                    "reason": rej.get("reason", "rejected"),
                    "http_status": None,
                    "cooldown_remaining_s": 0,
                    "total_requests": 0,
                    "total_successes": 0,
                    "total_failures": 0,
                })
            web_summary: Dict[str, Dict[str, int]] = {}
            for prov, pool in self._web_pools.items():
                healthy = sum(1 for s in pool if s.is_healthy())
                web_summary[prov] = {
                    "total": len(pool),
                    "healthy": healthy,
                    "cooldown": max(0, len(pool) - healthy),
                }
            return {
                "api_pools": api_summary,
                "web_pools": web_summary,
                "rejected_tokens": list(getattr(self, "_rejected_tokens", [])),
                "disabled_accounts": list(getattr(self, "_disabled_accounts", [])),
                "key_statuses": key_statuses,
            }

    def get_account_health(self, account_id: str) -> Optional[Dict[str, Any]]:
        """Returns QuotaMesh status detail for a specific account_id."""
        target = str(account_id or "").strip()
        if not target:
            return None
        health = self.get_pool_health()
        for ks in health.get("key_statuses", []):
            if ks.get("account_id") == target:
                return ks
        return None

    def get_active_key_state(
        self,
        provider: str,
        model_id: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Optional[KeyState]:
        """Returns the next healthy KeyState using thread-safe round-robin, or None if all keys are in cooldown."""
        provider_name = self._resolve_pool_name(provider)
        eff_model = model or model_id
        with self._lock:
            pool = self._pools.get(provider_name, [])
            if not pool:
                return None

            target_pool = pool
            if eff_model:
                low_model = eff_model.strip().lower()
                matching = [s for s in pool if s.models and any(m.lower() == low_model for m in s.models)]
                if matching:
                    target_pool = matching

            start_idx = self._index.get(provider_name, 0)
            n = len(target_pool)
            for i in range(n):
                idx = (start_idx + i) % n
                state = target_pool[idx]
                if state.is_healthy(eff_model):
                    self._index[provider_name] = (idx + 1) % n
                    state.mark_request(eff_model)
                    if eff_model:
                        norm_m = eff_model.strip().lower()
                        day_key, cnt_val = state._model_rpd_counts.get(norm_m, (get_pacific_day_key(), 0))
                        fp = _key_fingerprint(state.account_id, state.key)
                        entry = self._persisted_rpd_usage.get(fp)
                        if not isinstance(entry, dict) or entry.get("day") != day_key:
                            entry = {"day": day_key, "counts": {}}
                        entry["counts"][norm_m] = cnt_val
                        self._persisted_rpd_usage[fp] = entry
                        self._save_persisted_state()
                    return state

        logger.warning(f"[QuotaMesh] All keys for '{provider_name}' (model='{eff_model or '*'}') are in cooldown.")
        return None

    def get_active_key(self, provider: str) -> Optional[str]:
        """Returns the next healthy API key using round-robin rotation."""
        state = self.get_active_key_state(provider)
        return state.key if state else None

    def get_active_web_account(self, provider: str) -> Optional[str]:
        """Returns the next healthy browser_session account ID using thread-safe round-robin, or None."""
        provider_name = provider.lower()
        contour = self._provider_to_contour(provider_name)
        in_contour_cd, _ = self.is_contour_in_cooldown(contour)
        if in_contour_cd:
            logger.warning(f"[QuotaMesh] Contour '{contour}' is in cooldown; skipping '{provider_name}' web accounts.")
            return None

        with self._lock:
            pool = self._web_pools.get(provider_name, [])
            if not pool:
                return None

            start_idx = self._web_index.get(provider_name, 0)
            n = len(pool)
            for i in range(n):
                idx = (start_idx + i) % n
                state = pool[idx]
                if state.is_healthy() and not self._is_contour_key_in_cooldown_locked(contour, account_id=state.account_id)[0]:
                    self._web_index[provider_name] = (idx + 1) % n
                    state.mark_request()
                    return state.account_id

        logger.warning(f"[QuotaMesh] All web accounts for '{provider_name}' are in cooldown.")
        return None

    def has_web_pool(self, provider: str) -> bool:
        """Returns True if at least one browser_session account is registered for provider."""
        provider_name = str(provider or "").strip().lower()
        with self._lock:
            return bool(self._web_pools.get(provider_name))

    @staticmethod
    def _provider_to_contour(provider: str) -> str:
        prov = str(provider or "").strip().lower()
        if prov in ("aistudio-web", "aistudio", "aistudio_web", "google:aistudio"):
            return "google:aistudio"
        if prov in ("gemini", "gemini-web", "google", "google:gemini-web"):
            return "google:gemini-web"
        if prov in ("ollama", "local:ollama"):
            return "local:ollama"
        return f"{prov or 'external'}:web"

    @staticmethod
    def _is_valid_channel_model_pair(channel: str, model: Optional[str]) -> bool:
        """Prevents mismatched fallback/phantom health keys such as local:ollama:gemini-3.8-flash."""
        if not model:
            return True
        ch = str(channel or "").strip().lower()
        m = str(model or "").strip().lower()
        if not m:
            return True
        if ch == "local:ollama" or ch.startswith("ollama"):
            if m.startswith("ollama/"):
                return True
            cloud_prefixes = (
                "gemini-",
                "gemma-",
                "claude-",
                "gpt-",
                "grok-",
                "o1-",
                "o3-",
                "o4-",
                "antigravity",
                "lyria-",
                "genie-",
                "genie_",
            )
            if m.startswith(cloud_prefixes):
                return False
            return True
        if ch.startswith(("google:", "aistudio", "gemini-web", "api:")) or ch in (
            "gemini",
            "google",
            "anthropic",
            "openai",
            "deepseek",
            "qwen",
            "grok",
        ):
            if m.startswith("ollama/"):
                return False
        return True

    @staticmethod
    def _channel_aliases(channel: str) -> Tuple[str, ...]:
        ch = str(channel or "").strip().lower()
        if ch in ("aistudio-web", "google:aistudio"):
            return ("aistudio-web", "google:aistudio")
        if ch in ("gemini-web", "google:gemini-web", "gemini"):
            return ("google:gemini-web", "gemini-web")
        return (ch,) if ch else ()

    def _is_contour_key_in_cooldown_locked(
        self,
        contour: str,
        account_id: Optional[str] = None,
        model_id: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> Tuple[bool, Optional[str]]:
        now = float(now_ts if now_ts is not None else time.time())
        from core.config import normalize_model_id
        aliases = self._channel_aliases(contour)
        acc = str(account_id or "").strip().lower()
        norm_m = normalize_model_id(model_id) if model_id else ""

        keys_to_check: List[str] = list(aliases)
        for base in aliases:
            if acc:
                keys_to_check.append(f"{base}:{acc}")
            if norm_m:
                keys_to_check.append(f"{base}:{norm_m}")
            if acc and norm_m:
                keys_to_check.append(f"{base}:{acc}:{norm_m}")

        expired: List[str] = []
        matched_reason: Optional[str] = None
        for key in keys_to_check:
            entry = self._channel_cooldowns.get(key)
            if not entry:
                continue
            until = float(entry.get("until_ts", 0.0) or 0.0)
            if now < until:
                matched_reason = str(entry.get("reason") or "cooldown")
                break
            expired.append(key)

        if expired:
            for k in expired:
                self._channel_cooldowns.pop(k, None)
            self._save_persisted_state()
        return (matched_reason is not None), matched_reason

    def mark_contour_cooldown(
        self,
        contour: str,
        cooldown_seconds: Optional[float] = None,
        reason: str = "",
        account_id: Optional[str] = None,
        model_id: Optional[str] = None,
    ) -> float:
        """Marks an isolated contour (or contour+account / contour+account+model) in persisted cooldown."""
        from core.config import normalize_model_id
        base = str(contour or "").strip().lower()
        if not base:
            return 0.0
        parts = [base]
        if account_id and str(account_id).strip():
            parts.append(str(account_id).strip().lower())
        if model_id and str(model_id).strip():
            norm_m = normalize_model_id(model_id)
            if norm_m:
                parts.append(norm_m)
        return self.mark_channel_cooldown(":".join(parts), cooldown_seconds=cooldown_seconds, reason=reason)

    def is_contour_in_cooldown(
        self,
        contour: str,
        account_id: Optional[str] = None,
        model_id: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Checks persisted cooldown for contour / account / model without conflating isolated contours."""
        c = str(contour or "").strip().lower()
        if not c:
            return False, None
        with self._lock:
            return self._is_contour_key_in_cooldown_locked(c, account_id=account_id, model_id=model_id, now_ts=now_ts)

    def is_web_account_in_cooldown(
        self,
        provider: str,
        account_id: str,
        model_id: Optional[str] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Synchronized cooldown check across KeyState health and persisted contour/account/model cooldowns."""
        prov = str(provider or "").strip().lower()
        acc = str(account_id or "").strip()
        contour = self._provider_to_contour(prov)
        with self._lock:
            in_cd, cd_reason = self._is_contour_key_in_cooldown_locked(contour, account_id=acc or None, model_id=model_id)
            if in_cd:
                return True, cd_reason
            for state in self._web_pools.get(prov, []):
                if state.account_id == acc and not state.is_healthy(model_id):
                    rem = max(1, int(round(state.tripped_until - time.time()))) if state.tripped_until > time.time() else 0
                    return True, f"account '{acc}' circuit breaker ({rem}s)"
        return False, None

    def is_model_available(self, model_id: str) -> bool:
        """Returns True if model_id is not blocked and has an active healthy API key or web account."""
        from core.config import is_model_blocked
        from core.drivers.ollama import is_embedding_model
        if not model_id or is_model_blocked(model_id) or is_embedding_model(model_id):
            return False
        low = str(model_id).strip().lower()
        if low.startswith("ollama/"):
            return True
        with self._lock:
            if any(k in low for k in ("nano-banana", "lyria")):
                return not self._is_contour_key_in_cooldown_locked("google:aistudio", model_id=model_id)[0]
            if not self._pools and not self._web_pools:
                return not self._is_contour_key_in_cooldown_locked("google:aistudio", model_id=model_id)[0]
            for pool in self._pools.values():
                for st in pool:
                    if st.is_healthy(model_id):
                        if not st.models or any(str(m).strip().lower() == low for m in st.models):
                            return True
            for prov, pool in self._web_pools.items():
                contour = self._provider_to_contour(prov)
                in_c_cd, _ = self._is_contour_key_in_cooldown_locked(contour, model_id=model_id)
                if in_c_cd:
                    continue
                for st in pool:
                    if st.is_healthy(model_id) and not self._is_contour_key_in_cooldown_locked(
                        contour, account_id=st.account_id, model_id=model_id
                    )[0]:
                        if not st.models or any(str(m).strip().lower() == low for m in st.models):
                            return True
        return False

    def record_web_success(self, provider: str, account_id: str, latency_ms: Optional[float] = None):
        """Marks web account request success."""
        provider_name = provider.lower()
        contour = self._provider_to_contour(provider_name)
        with self._lock:
            pool = self._web_pools.get(provider_name, [])
            for state in pool:
                if state.account_id == account_id:
                    state.total_successes += 1
                    if latency_ms is not None:
                        state.record_latency(latency_ms)
                    state.reset()
                    break
            acc_key = f"{contour}:{str(account_id or '').strip().lower()}"
            removed = False
            for k in list(self._channel_cooldowns.keys()):
                if k == acc_key or k.startswith(f"{acc_key}:"):
                    self._channel_cooldowns.pop(k, None)
                    removed = True
            if removed:
                self._save_persisted_state()
            self._record_channel_call_locked(
                contour,
                model=None,
                success=True,
                latency_ms=latency_ms,
                save=False,
            )
            self._save_persisted_state()

    def record_web_failure(
        self,
        provider: str,
        account_id: str,
        cooldown_seconds: Optional[float] = None,
        reason: str = "",
        model_id: Optional[str] = None,
    ):
        """Records error on web account and trips breaker + persisted contour cooldown on timeout or repeated failures."""
        provider_name = provider.lower()
        contour = self._provider_to_contour(provider_name)
        tripped_dur: Optional[float] = None
        with self._lock:
            pool = self._web_pools.get(provider_name, [])
            for state in pool:
                if state.account_id == account_id:
                    state.consecutive_failures += 1
                    if cooldown_seconds is not None and float(cooldown_seconds) > 0:
                        tripped_dur = float(cooldown_seconds)
                        state.trip(cooldown_seconds=tripped_dur)
                    elif state.consecutive_failures >= 3:
                        tripped_dur = 120.0
                        state.trip(cooldown_seconds=tripped_dur)
                    break
            self._record_channel_call_locked(
                contour,
                model=model_id,
                success=False,
                error=reason or "web_failure",
                base_cooldown_sec=float(tripped_dur or 120.0),
                trip_immediately=bool(cooldown_seconds is not None and float(cooldown_seconds) > 0),
                save=False,
            )
            self._save_persisted_state()
        if tripped_dur is not None and account_id:
            self.mark_contour_cooldown(
                contour,
                cooldown_seconds=tripped_dur,
                reason=reason or "web_failure",
                account_id=account_id,
                model_id=model_id,
            )

    def record_success(
        self,
        provider: str,
        key: str,
        latency_ms: Optional[float] = None,
        model: Optional[str] = None,
        tokens: Optional[int] = None,
    ):
        """Marks request success, updates token usage, and resets failure/model cooldown state."""
        provider_name = self._resolve_pool_name(provider)
        with self._lock:
            pool = self._pools.get(provider_name, [])
            for state in pool:
                if state.key == key:
                    state.total_successes += 1
                    state.status_class = "HEALTHY"
                    state.last_error = None
                    state.last_http_status = None
                    state.last_error_at = None
                    if latency_ms is not None:
                        state.record_latency(latency_ms)
                    if tokens is not None and model:
                        state.record_tokens(model, tokens)
                    state.reset(model=model)
                    break
            api_contour = self._provider_to_contour(provider_name) if provider_name in ("gemini", "google", "aistudio-web") else f"api:{provider_name}"
            self._record_channel_call_locked(
                api_contour,
                model=model,
                success=True,
                latency_ms=latency_ms,
                save=True,
            )

    def record_usage(self, provider: str, key: str, model: Optional[str], tokens: int):
        """Records token consumption for sliding TPM counter."""
        if not tokens or tokens <= 0 or not model:
            return
        provider_name = self._resolve_pool_name(provider)
        with self._lock:
            for state in self._pools.get(provider_name, []):
                if state.key == key:
                    state.record_tokens(model, tokens)
                    break

    def record_failure(
        self,
        provider: str,
        key: str,
        status_code: Optional[int] = None,
        model: Optional[str] = None,
        response_text: Optional[str] = None,
        headers: Optional[Dict[str, Any]] = None,
        response_json: Optional[Any] = None,
    ):
        """
        Records error with strict HTTP semantics:
          - HTTP 404: model not found / unsupported -> NEVER trips the key.
          - HTTP 429: classifies into zero_quota / rpd_exhausted / rpm_cooldown per (key, model).
          - HTTP 401/402/403: trips the key.
          - Network/5xx: increments consecutive_failures and trips after 3 consecutive failures.
        """
        if status_code == 404:
            logger.info(f"[QuotaMesh] Ignoring HTTP 404 for '{provider}/{model or '*'}' (key remains active).")
            return

        provider_name = self._resolve_pool_name(provider)
        with self._lock:
            pool = self._pools.get(provider_name, [])
            for state in pool:
                if state.key == key:
                    state.total_failures = getattr(state, "total_failures", 0) + 1
                    state.last_http_status = status_code
                    state.last_error_at = time.time()
                    err_snippet = (str(response_text or "").strip().replace("\n", " "))[:180]
                    state.last_error = err_snippet or (f"HTTP {status_code}" if status_code else "request_failed")
                    if status_code == 429:
                        info = classify_rate_limit_429(
                            body_text=response_text,
                            headers=headers,
                            response_json=response_json,
                        )
                        reason = info["reason"]
                        state.status_class = info.get("state_class", "COOLDOWN")
                        if model:
                            norm_m = model.strip().lower()
                            pmk = _project_model_key(getattr(state, "project_id", None), state.account_id, state.key, norm_m)
                            if reason == "zero_quota":
                                state.mark_denied(norm_m, detail=info["detail"])
                                self._persisted_denied_quotas[pmk] = dict(state.denied_models[norm_m])
                                fp = _key_fingerprint(state.account_id, state.key, project_id=getattr(state, "project_id", None))
                                lst = self._persisted_zero_quota.setdefault(fp, [])
                                if norm_m not in lst:
                                    lst.append(norm_m)
                                self._save_persisted_state()
                            else:
                                if reason == "rpd_exhausted":
                                    today_pt = get_pacific_day_key()
                                    state._rpd_exhausted_day[norm_m] = today_pt
                                    self._persisted_rpd_exhausted[pmk] = today_pt
                                    self._save_persisted_state()
                                else:
                                    state._rpm_exhausted_until[norm_m] = time.time() + max(1.0, float(info["cooldown_seconds"]))
                                state.trip_model(
                                    model,
                                    seconds=info["cooldown_seconds"],
                                    reason=reason,
                                    reset_at=info.get("reset_at"),
                                    detail=info["detail"],
                                )
                        else:
                            secs = info["cooldown_seconds"] if info["cooldown_seconds"] > 0 else 60.0
                            state.trip(cooldown_seconds=secs)
                    elif status_code in (401, 403):
                        state.status_class = "INVALID_KEY"
                        state.tripped_until = float("inf")
                        fp = _key_fingerprint(state.account_id, state.key, project_id=getattr(state, "project_id", None))
                        self._persisted_invalid_keys[fp] = {
                            "account_id": state.account_id,
                            "http_status": status_code,
                            "detail": state.last_error or f"HTTP {status_code}",
                        }
                        self._save_persisted_state()
                        logger.warning(f"[QuotaMesh] Key '{state.account_id}' marked INVALID_KEY (HTTP {status_code}).")
                    elif status_code == 402:
                        state.status_class = "EXHAUSTED"
                        state.trip(cooldown_seconds=3600.0)
                    elif status_code in (503, 529):
                        import random
                        state.status_class = "DEGRADED"
                        state.consecutive_failures += 1
                        if model:
                            norm_m = model.strip().lower()
                            d_key, d_cnt = state._model_rpd_counts.get(norm_m, (get_pacific_day_key(), 0))
                            if d_cnt > 0:
                                state._model_rpd_counts[norm_m] = (d_key, d_cnt - 1)
                        jitter = random.uniform(1.0, 5.0)
                        state.trip(cooldown_seconds=20.0 + jitter)
                    else:
                        state.status_class = "DEGRADED"
                        state.consecutive_failures += 1
                        if state.consecutive_failures >= 3:
                            state.trip(cooldown_seconds=120.0)
                    break
            api_contour = self._provider_to_contour(provider_name) if provider_name in ("gemini", "google", "aistudio-web") else f"api:{provider_name}"
            self._record_channel_call_locked(
                api_contour,
                model=model,
                success=False,
                error=err_snippet or (f"HTTP {status_code}" if status_code else "request_failed"),
                trip_immediately=(status_code in (401, 402, 403)),
                save=True,
            )

    report_failure = record_failure

    def is_model_zero_quota_everywhere(self, model_id: str, provider: Optional[str] = None) -> bool:
        """Returns True if at least one active key covers model_id and ALL covering keys marked it zero_quota."""
        if not model_id:
            return False
        norm_m = model_id.strip().lower()
        with self._lock:
            pools_to_check = (
                [self._pools.get(provider.lower(), [])]
                if provider
                else list(self._pools.values())
            )
            matching_states: List[KeyState] = []
            for pool in pools_to_check:
                for st in pool:
                    if st.models:
                        if any(m.strip().lower() == norm_m for m in st.models):
                            matching_states.append(st)
                    elif norm_m in st.zero_quota_models:
                        matching_states.append(st)
            if not matching_states:
                return False
            return all(norm_m in st.zero_quota_models for st in matching_states)

    def get_zero_quota_hidden_models(self) -> List[str]:
        """Returns sorted list of models marked zero_quota across all active keys of their provider."""
        with self._lock:
            candidates: Set[str] = set()
            for pool in self._pools.values():
                for st in pool:
                    candidates.update(st.zero_quota_models)
        return sorted(m for m in candidates if self.is_model_zero_quota_everywhere(m))

    def reset_zero_quotas(self) -> int:
        """Clears all zero_quota flags in memory and quota_state.json, returning count of reset model entries."""
        count = 0
        with self._lock:
            for pool in self._pools.values():
                for st in pool:
                    count += len(st.zero_quota_models)
                    for m in list(st.zero_quota_models):
                        st.model_cooldown_reasons.pop(m, None)
                    st.zero_quota_models.clear()
            self._persisted_zero_quota.clear()
            self._save_persisted_state()
        return count

    def get_quota_snapshot(self, now_ts: Optional[float] = None) -> Dict[str, Any]:
        """Returns live RPM/TPM/RPD counters, cooldown statuses, and zero_quota hidden models."""
        now = time.time() if now_ts is None else float(now_ts)
        _, next_rpd_reset = seconds_until_pacific_midnight(now)
        items: List[Dict[str, Any]] = []
        by_account: Dict[str, Dict[str, Any]] = {}
        pool_totals: Dict[str, Dict[str, Any]] = {}

        with self._lock:
            for provider, pool in self._pools.items():
                for st in pool:
                    acc_models: Set[str] = {m.strip().lower() for m in st.models if m}
                    acc_models.update(st.model_cooldowns.keys())
                    acc_models.update(st.zero_quota_models)
                    acc_models.update(st._model_rpm_ts.keys())
                    acc_models.update(st._model_rpd_counts.keys())
                    if not acc_models:
                        acc_models.add("*")

                    acc_status = "ok"
                    acc_remaining = 0
                    acc_reset_at = None
                    acc_rpm_total = st.get_rpm_used()
                    acc_tpm_total = 0
                    acc_rpd_total = 0
                    acc_rpd_limit_total = 0
                    acc_rpd_rem_total = 0
                    acc_has_rpd_lim = False
                    acc_zero_models: List[str] = sorted(st.zero_quota_models)

                    if now < st.tripped_until:
                        acc_status = "rpm_cooldown"
                        acc_remaining = max(1, int(round(st.tripped_until - now)))
                        acc_reset_at = st.tripped_until

                    for norm_m in sorted(acc_models):
                        usage = st.get_model_usage(norm_m, now_ts=now) if norm_m != "*" else {
                            "rpm": st.get_rpm_used(), "rpm_limit": st.rpm_limit, "rpm_remaining": None,
                            "tpm": 0, "tpm_limit": None, "tpm_remaining": None,
                            "rpd": 0, "rpd_limit": None, "rpd_remaining": None,
                        }
                        if norm_m != "*":
                            acc_tpm_total += usage["tpm"]
                            acc_rpd_total += usage["rpd"]
                            if norm_m not in st.zero_quota_models and usage["rpd_limit"] is not None:
                                acc_has_rpd_lim = True
                                acc_rpd_limit_total += usage["rpd_limit"]
                                acc_rpd_rem_total += (usage["rpd_remaining"] or 0)

                        reason_info = st.model_cooldown_reasons.get(norm_m, {})
                        cd_until = st.model_cooldowns.get(norm_m, 0.0)
                        if norm_m in st.zero_quota_models:
                            m_status = "zero_quota"
                            rem_s = 0
                            rst_at = None
                        elif now < cd_until:
                            m_status = reason_info.get("reason") or "rpm_cooldown"
                            rem_s = max(1, int(round(cd_until - now)))
                            rst_at = reason_info.get("reset_at") or cd_until
                            if acc_status == "ok":
                                acc_status = m_status
                                acc_remaining = rem_s
                                acc_reset_at = rst_at
                        elif now < st.tripped_until:
                            m_status = "rpm_cooldown"
                            rem_s = max(1, int(round(st.tripped_until - now)))
                            rst_at = st.tripped_until
                        else:
                            m_status = "ok"
                            rem_s = 0
                            rst_at = None

                        items.append({
                            "provider": provider,
                            "account_id": st.account_id,
                            "model": norm_m,
                            "status": m_status,
                            "cooldown_remaining_s": rem_s,
                            "reset_at": rst_at,
                            "rpd_reset_at": next_rpd_reset,
                            "rpm": usage["rpm"],
                            "rpm_limit": usage["rpm_limit"],
                            "rpm_remaining": usage["rpm_remaining"],
                            "tpm": usage["tpm"],
                            "tpm_limit": usage["tpm_limit"],
                            "tpm_remaining": usage["tpm_remaining"],
                            "rpd": usage["rpd"],
                            "rpd_limit": usage["rpd_limit"],
                            "rpd_remaining": usage["rpd_remaining"],
                            "detail": reason_info.get("detail", ""),
                        })

                        if norm_m != "*" and norm_m not in st.zero_quota_models:
                            pt = pool_totals.setdefault(norm_m, {
                                "rpm_used": 0, "rpm_limit": 0, "rpm_remaining": 0,
                                "tpm_used": 0, "tpm_limit": 0, "tpm_remaining": 0,
                                "rpd_used": 0, "rpd_limit": 0, "rpd_remaining": 0,
                                "active_keys": 0,
                            })
                            pt["active_keys"] += 1
                            pt["rpm_used"] += usage["rpm"]
                            pt["tpm_used"] += usage["tpm"]
                            pt["rpd_used"] += usage["rpd"]
                            if usage["rpm_limit"] is not None:
                                pt["rpm_limit"] += usage["rpm_limit"]
                                pt["rpm_remaining"] += (usage["rpm_remaining"] or 0)
                            if usage["tpm_limit"] is not None:
                                pt["tpm_limit"] += usage["tpm_limit"]
                                pt["tpm_remaining"] += (usage["tpm_remaining"] or 0)
                            if usage["rpd_limit"] is not None:
                                pt["rpd_limit"] += usage["rpd_limit"]
                                pt["rpd_remaining"] += (usage["rpd_remaining"] or 0)

                    by_account[st.account_id] = {
                        "provider": provider,
                        "status": acc_status,
                        "cooldown_remaining_s": acc_remaining,
                        "reset_at": acc_reset_at,
                        "rpd_reset_at": next_rpd_reset,
                        "rpm": acc_rpm_total,
                        "tpm": acc_tpm_total,
                        "rpd": acc_rpd_total,
                        "rpd_limit": acc_rpd_limit_total if acc_has_rpd_lim else None,
                        "rpd_remaining": acc_rpd_rem_total if acc_has_rpd_lim else None,
                        "zero_quota_models": acc_zero_models,
                    }

        hidden_models = self.get_zero_quota_hidden_models()
        for hm in hidden_models:
            pool_totals.pop(hm.strip().lower(), None)

        pool_totals = {
            m: t for m, t in pool_totals.items()
            if (t.get("rpd_limit") or 0) > 0 or (t.get("rpm_limit") or 0) > 0
        }

        return {
            "items": items,
            "by_account": by_account,
            "pool_totals": pool_totals,
            "hidden_zero_quota_models": hidden_models,
            "rpd_reset_at": next_rpd_reset,
        }

    def get_account_telemetry(self, account_id: str) -> Dict[str, Any]:
        """Returns real-time RPM/EWMA telemetry for account_id (or nulls if unmeasured)."""
        with self._lock:
            for pool in list(self._pools.values()) + list(self._web_pools.values()):
                for state in pool:
                    if state.account_id == account_id:
                        return {
                            "rpm_used": state.get_rpm_used(),
                            "rpm_limit": state.rpm_limit,
                            "ewma_ms": state.ewma_ms,
                            "is_healthy": state.is_healthy(),
                        }
        return {"rpm_used": None, "rpm_limit": None, "ewma_ms": None, "is_healthy": None}

    def get_mesh_status(self) -> Dict[str, dict]:
        """Returns diagnostic status of all registered pools."""
        summary = {}
        with self._lock:
            for provider, pool in self._pools.items():
                healthy = sum(1 for k in pool if k.is_healthy())
                summary[provider] = {
                    "total_keys": len(pool),
                    "healthy_keys": healthy,
                    "tripped_keys": len(pool) - healthy
                }
            for provider, pool in self._web_pools.items():
                healthy = sum(1 for k in pool if k.is_healthy())
                web_key = f"{provider}_web"
                summary[web_key] = {
                    "total_accounts": len(pool),
                    "healthy_accounts": healthy,
                    "tripped_accounts": len(pool) - healthy
                }
        return summary

    def get_active_accounts(self) -> List[Dict[str, Any]]:
        """Returns active accounts registered in the quota mesh with healthy key pools."""
        accounts = []
        with self._lock:
            for provider, pool in self._pools.items():
                healthy = [k for k in pool if k.is_healthy()]
                if healthy:
                    merged_models: List[str] = []
                    for k in healthy:
                        for m in getattr(k, "models", []) or []:
                            if m not in merged_models and m.strip().lower() not in k.zero_quota_models:
                                merged_models.append(m)
                    accounts.append({
                        "id": f"{provider}-mesh",
                        "provider": provider,
                        "auth_type": "api_key",
                        "status": "active",
                        "keys_count": len(pool),
                        "healthy_count": len(healthy),
                        "models": merged_models,
                    })
            for provider, pool in self._web_pools.items():
                healthy = [k for k in pool if k.is_healthy()]
                if healthy:
                    for k in healthy:
                        accounts.append({
                            "id": k.account_id,
                            "provider": provider,
                            "auth_type": "browser_session",
                            "status": "active",
                            "keys_count": 1,
                            "healthy_count": 1,
                            "models": list(getattr(k, "models", []) or []),
                        })
        return accounts

    def mark_channel_cooldown(
        self,
        channel: str,
        cooldown_seconds: Optional[float] = None,
        reason: str = "",
    ) -> float:
        """Places an execution channel (e.g. aistudio-web) in persisted cooldown (default 15-60 min)."""
        ch = str(channel or "").strip().lower()
        if not ch:
            return 0.0
        dur = float(cooldown_seconds) if cooldown_seconds is not None else random.uniform(900.0, 3600.0)
        dur = max(1.0, dur)
        now = time.time()
        with self._lock:
            self._channel_cooldowns[ch] = {
                "until_ts": now + dur,
                "reason": str(reason or "rate_limit")[:300],
                "cooldown_seconds": dur,
                "updated_at": now,
            }
            self._save_persisted_state()
        logger.warning(f"[QuotaMesh] Channel '{ch}' placed in cooldown for {int(dur)}s ({reason})")
        return dur

    def is_channel_in_cooldown(self, channel: str, now_ts: Optional[float] = None) -> Tuple[bool, Optional[str]]:
        """Returns (True, reason) if channel or its canonical contour cooldown is active, cleaning expired entries automatically."""
        ch = str(channel or "").strip().lower()
        if not ch:
            return False, None
        now = float(now_ts if now_ts is not None else time.time())
        candidates = self._channel_aliases(ch) or (ch,)
        expired: List[str] = []
        matched: Optional[str] = None
        with self._lock:
            for key in candidates:
                entry = self._channel_cooldowns.get(key)
                if not entry:
                    continue
                until = float(entry.get("until_ts", 0.0) or 0.0)
                if now < until:
                    matched = str(entry.get("reason") or "cooldown")
                    break
                expired.append(key)
            if expired:
                for key in expired:
                    self._channel_cooldowns.pop(key, None)
                self._save_persisted_state()
        return (matched is not None), matched

    def is_channel_model_in_cooldown(
        self,
        channel: str,
        model_id: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> Tuple[bool, Optional[str]]:
        """Checks channel-level and optional channel:model cooldown keys."""
        in_cd, reason = self.is_channel_in_cooldown(channel, now_ts=now_ts)
        if in_cd:
            return True, reason
        if model_id:
            from core.config import normalize_model_id
            norm = normalize_model_id(model_id)
            if norm:
                for base in (self._channel_aliases(channel) or (str(channel or "").strip().lower(),)):
                    in_m_cd, m_reason = self.is_channel_in_cooldown(f"{base}:{norm}", now_ts=now_ts)
                    if in_m_cd:
                        return True, m_reason
        return False, None

    def clear_channel_cooldown(self, channel: str) -> None:
        ch = str(channel or "").strip().lower()
        prefixes = set(self._channel_aliases(ch))
        if ch:
            prefixes.add(ch)
        with self._lock:
            removed = False
            for k in list(self._channel_cooldowns.keys()):
                if any(k == p or k.startswith(f"{p}:") for p in prefixes):
                    self._channel_cooldowns.pop(k, None)
                    removed = True
            if removed:
                self._save_persisted_state()

    def clear_all_channel_cooldowns(self) -> int:
        with self._lock:
            cnt = len(self._channel_cooldowns)
            if cnt:
                self._channel_cooldowns.clear()
                self._save_persisted_state()
            return cnt

    def get_channel_cooldowns(self, now_ts: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        """Returns active persisted channel cooldowns from quota_state.json for dashboard diagnostics."""
        now = float(now_ts if now_ts is not None else time.time())
        active: Dict[str, Dict[str, Any]] = {}
        expired: List[str] = []
        with self._lock:
            for ch, entry in list(self._channel_cooldowns.items()):
                until = float(entry.get("until_ts", 0.0) or 0.0)
                if now < until:
                    active[ch] = {
                        "channel": ch,
                        "until_ts": until,
                        "remaining_sec": max(1, int(round(until - now))),
                        "reason": str(entry.get("reason") or "cooldown"),
                        "cooldown_seconds": float(entry.get("cooldown_seconds", 0.0) or 0.0),
                    }
                else:
                    expired.append(ch)
            if expired:
                for ch in expired:
                    self._channel_cooldowns.pop(ch, None)
                self._save_persisted_state()
        return active

    @staticmethod
    def normalize_health_model(channel: str, model: Optional[str]) -> Optional[str]:
        """Strips duplicated provider prefixes (e.g. `local:ollama` + `ollama/qwen...` -> `qwen...`)."""
        if not model:
            return None
        ch = str(channel or "").strip().lower()
        m = str(model).strip().lower()
        if not m:
            return None
        if ch in ("local:ollama", "ollama") and m.startswith("ollama/"):
            return m[len("ollama/"):]
        return m

    @staticmethod
    def _health_key(channel: str, model: Optional[str] = None) -> str:
        ch = str(channel or "unknown").strip().lower()
        norm_m = QuotaMesh.normalize_health_model(ch, model)
        if norm_m:
            return f"{ch}:{norm_m}"
        return ch

    @staticmethod
    def _percentile(values: List[float], pct: float) -> Optional[float]:
        if not values:
            return None
        ordered = sorted(float(v) for v in values)
        if len(ordered) == 1:
            return round(ordered[0], 1)
        idx = (len(ordered) - 1) * (pct / 100.0)
        lo = int(idx)
        hi = min(len(ordered) - 1, lo + 1)
        frac = idx - lo
        return round(ordered[lo] * (1.0 - frac) + ordered[hi] * frac, 1)

    def _get_or_init_health_locked(self, channel: str, model: Optional[str] = None) -> Dict[str, Any]:
        norm_m = self.normalize_health_model(channel, model)
        key = self._health_key(channel, norm_m)
        rec = self._channel_health.get(key)
        if rec is None:
            rec = {
                "key": key,
                "channel": str(channel or "unknown").strip().lower(),
                "model": norm_m,
                "latencies_ms": [],
                "outcomes": [],
                "parse_results": [],
                "quota_ratio": 1.0,
                "cb_state": "CLOSED",
                "consecutive_failures": 0,
                "trip_count": 0,
                "open_until": 0.0,
                "half_open_probe_in_flight": False,
                "last_error": None,
                "updated_at": time.time(),
            }
            self._channel_health[key] = rec
        return rec

    def _record_channel_call_locked(
        self,
        channel: str,
        *,
        model: Optional[str] = None,
        success: bool,
        latency_ms: Optional[float] = None,
        error: Optional[str] = None,
        quota_ratio: Optional[float] = None,
        failure_threshold: int = 3,
        base_cooldown_sec: float = 120.0,
        trip_immediately: bool = False,
        now_ts: Optional[float] = None,
        save: bool = True,
    ) -> Dict[str, Any]:
        if not self._is_valid_channel_model_pair(channel, model):
            logger.debug(f"[QuotaMesh] Skipping mismatched channel/model health record: {channel}:{model}")
            return {}
        now = float(now_ts if now_ts is not None else time.time())
        rec = self._get_or_init_health_locked(channel, model=model)
        outcomes = list(rec.get("outcomes") or [])
        outcomes.append(bool(success))
        rec["outcomes"] = outcomes[-20:]
        if latency_ms is not None and float(latency_ms) >= 0:
            lats = list(rec.get("latencies_ms") or [])
            lats.append(round(float(latency_ms), 1))
            rec["latencies_ms"] = lats[-20:]
        if quota_ratio is not None:
            rec["quota_ratio"] = max(0.0, min(1.0, float(quota_ratio)))
        rec["updated_at"] = now

        if success:
            rec["consecutive_failures"] = 0
            rec["trip_count"] = 0
            rec["open_until"] = 0.0
            rec["half_open_probe_in_flight"] = False
            rec["cb_state"] = "CLOSED"
            rec["last_error"] = None
        else:
            rec["consecutive_failures"] = int(rec.get("consecutive_failures") or 0) + 1
            rec["last_error"] = str(error or "failure")[:200]
            was_half_open = rec.get("cb_state") == "HALF_OPEN"
            if was_half_open or trip_immediately or rec["consecutive_failures"] >= max(1, int(failure_threshold)):
                trips = int(rec.get("trip_count") or 0)
                backoff = min(900.0, max(1.0, float(base_cooldown_sec)) * (2 ** min(trips, 3)))
                rec["cb_state"] = "OPEN"
                rec["open_until"] = now + backoff
                rec["trip_count"] = trips + 1
                rec["half_open_probe_in_flight"] = False
        if save:
            self._save_persisted_state()
        return dict(rec)

    def record_channel_call(
        self,
        channel: str,
        *,
        model: Optional[str] = None,
        success: bool,
        latency_ms: Optional[float] = None,
        error: Optional[str] = None,
        quota_ratio: Optional[float] = None,
        failure_threshold: int = 3,
        base_cooldown_sec: float = 120.0,
        trip_immediately: bool = False,
        now_ts: Optional[float] = None,
    ) -> Dict[str, Any]:
        """Records call latency/outcome for rolling-window Health Score and Circuit Breaker state."""
        with self._lock:
            return self._record_channel_call_locked(
                channel,
                model=model,
                success=success,
                latency_ms=latency_ms,
                error=error,
                quota_ratio=quota_ratio,
                failure_threshold=failure_threshold,
                base_cooldown_sec=base_cooldown_sec,
                trip_immediately=trip_immediately,
                now_ts=now_ts,
                save=True,
            )

    def record_parse_outcome(
        self,
        channel: str,
        model: Optional[str],
        *,
        clean_parse: bool,
    ) -> None:
        """Tracks valid `=== FILE: ... ===` / clean code extraction rate in rolling window."""
        if not self._is_valid_channel_model_pair(channel, model):
            logger.debug(f"[QuotaMesh] Skipping mismatched parse outcome: {channel}:{model}")
            return
        with self._lock:
            rec = self._get_or_init_health_locked(channel, model=model)
            parses = list(rec.get("parse_results") or [])
            parses.append(bool(clean_parse))
            rec["parse_results"] = parses[-20:]
            rec["updated_at"] = time.time()
            self._save_persisted_state()

    def evaluate_circuit_breaker(
        self,
        key: str,
        *,
        acquire_probe: bool = False,
        now_ts: Optional[float] = None,
    ) -> Tuple[bool, str]:
        """Evaluates CLOSED/OPEN/HALF_OPEN transition and enforces single-probe HALF_OPEN execution."""
        now = float(now_ts if now_ts is not None else time.time())
        norm_key = str(key or "").strip().lower()
        if norm_key.startswith("local:ollama:ollama/"):
            norm_key = "local:ollama:" + norm_key[len("local:ollama:ollama/"):]
        with self._lock:
            rec = self._channel_health.get(norm_key)
            if not rec:
                return True, "CLOSED"
            state = str(rec.get("cb_state") or "CLOSED").upper()
            open_until = float(rec.get("open_until") or 0.0)
            if state == "OPEN":
                if now < open_until:
                    return False, "OPEN"
                rec["cb_state"] = "HALF_OPEN"
                rec["half_open_probe_in_flight"] = bool(acquire_probe)
                self._save_persisted_state()
                return True, "HALF_OPEN"
            if state == "HALF_OPEN":
                if rec.get("half_open_probe_in_flight"):
                    return False, "HALF_OPEN"
                if acquire_probe:
                    rec["half_open_probe_in_flight"] = True
                    self._save_persisted_state()
                return True, "HALF_OPEN"
            return True, "CLOSED"

    def _compute_health_score_locked(self, rec: Optional[Dict[str, Any]], now: float) -> float:
        if not rec:
            return 85.0
        state = str(rec.get("cb_state") or "CLOSED").upper()
        open_until = float(rec.get("open_until") or 0.0)
        if state == "OPEN" and now < open_until:
            return 0.0
        outcomes = list(rec.get("outcomes") or [])
        if not outcomes and state == "CLOSED":
            return 85.0
        succ_rate = (sum(1 for x in outcomes if x) / len(outcomes)) if outcomes else 0.85
        parses = list(rec.get("parse_results") or [])
        parse_rate = (sum(1 for x in parses if x) / len(parses)) if parses else succ_rate
        lats = list(rec.get("latencies_ms") or [])
        p50 = self._percentile(lats, 50.0) if lats else None
        if p50 is None:
            lat_factor = 0.85
        else:
            lat_factor = max(0.15, min(1.0, 1.0 - (max(0.0, p50 - 1500.0) / 60000.0)))
        quota_ratio = float(rec.get("quota_ratio") if rec.get("quota_ratio") is not None else 1.0)
        score = 100.0 * (0.45 * succ_rate + 0.25 * parse_rate + 0.15 * lat_factor + 0.15 * quota_ratio)
        if state == "HALF_OPEN" or (state == "OPEN" and now >= open_until):
            score = min(score, 45.0)
        return round(max(0.0, min(100.0, score)), 1)

    def _lookup_candidate_health_locked(
        self,
        model_id: str,
        channel: Optional[str],
        now: float,
    ) -> Tuple[float, str]:
        m_low = str(model_id or "").strip().lower()
        ch_low = str(channel or "").strip().lower()
        candidates_rec: List[Dict[str, Any]] = []
        if ch_low:
            exact = self._channel_health.get(f"{ch_low}:{m_low}")
            if exact:
                candidates_rec.append(exact)
            ch_only = self._channel_health.get(ch_low)
            if ch_only and not exact:
                candidates_rec.append(ch_only)
        for hk, rec in self._channel_health.items():
            if rec.get("model") == m_low or hk.endswith(f":{m_low}"):
                if rec not in candidates_rec:
                    candidates_rec.append(rec)
        if not candidates_rec:
            return 85.0, "CLOSED"
        # Use best matching record when multiple channels exist for a model, preferring exact channel match first
        best = candidates_rec[0]
        state = str(best.get("cb_state") or "CLOSED").upper()
        if state == "OPEN" and now >= float(best.get("open_until") or 0.0):
            state = "HALF_OPEN"
        return self._compute_health_score_locked(best, now), state

    def rank_candidates_by_health(
        self,
        candidates: List[str],
        *,
        channel: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> List[str]:
        """Ranks model candidates by live Health Score while preserving BLOCKED_PAID_MODELS, embeddings ban, and deprecated ordering."""
        from core.config import is_model_blocked
        from core.drivers.ollama import is_embedding_model
        now = float(now_ts if now_ts is not None else time.time())
        clean = [m for m in candidates if m and not is_model_blocked(m) and not is_embedding_model(m)]
        if len(clean) <= 1:
            return clean
        with self._lock:
            scored: List[Tuple[int, float, int, str, str]] = []
            for idx, m in enumerate(clean):
                score, cb_state = self._lookup_candidate_health_locked(m, channel=channel, now=now)
                in_cd = self._is_contour_key_in_cooldown_locked(
                    self._provider_to_contour(channel or ""),
                    model_id=m,
                    now_ts=now,
                )[0]
                is_open = 1 if (cb_state == "OPEN" or in_cd) else 0
                scored.append((is_open, -score, idx, m, cb_state))
        non_open = [item for item in scored if item[0] == 0]
        pool = non_open if non_open else scored
        pool.sort(key=lambda it: (it[0], it[1], it[2]))
        return [it[3] for it in pool]

    def _get_contour_cooldown_info_locked(
        self,
        contour: str,
        model_id: Optional[str] = None,
        now_ts: Optional[float] = None,
    ) -> Tuple[bool, int, Optional[str]]:
        """Checks active contour/model cooldowns and exhausted web pools for CB synchronization."""
        now = float(now_ts if now_ts is not None else time.time())
        from core.config import normalize_model_id

        c_low = str(contour or "").strip().lower()
        if not c_low:
            return False, 0, None
        aliases = self._channel_aliases(c_low) or (c_low,)
        norm_m = normalize_model_id(model_id) if model_id else ""

        keys_to_check: List[str] = list(aliases)
        if norm_m:
            for base in aliases:
                keys_to_check.append(f"{base}:{norm_m}")

        max_rem = 0
        matched_reason: Optional[str] = None
        for k in keys_to_check:
            entry = self._channel_cooldowns.get(k)
            if not entry:
                continue
            until = float(entry.get("until_ts", 0.0) or 0.0)
            if now < until:
                rem = max(1, int(round(until - now)))
                if rem > max_rem:
                    max_rem = rem
                    matched_reason = str(entry.get("reason") or "cooldown")

        # Also check web pool exhaustion if web accounts exist for this contour
        web_prov = "gemini" if any(a in ("google:gemini-web", "gemini-web") for a in aliases) else (
            "aistudio-web" if any(a in ("google:aistudio", "aistudio-web") for a in aliases) else ""
        )
        if web_prov and self._web_pools.get(web_prov):
            pool = self._web_pools[web_prov]
            any_ready = False
            pool_rem = 0
            pool_reason: Optional[str] = None
            for st in pool:
                acc_cd, acc_r = self._is_contour_key_in_cooldown_locked(c_low, account_id=st.account_id, model_id=model_id, now_ts=now)
                st_healthy = st.is_healthy(model_id) and not acc_cd
                if st_healthy:
                    any_ready = True
                    break
                if st.tripped_until > now:
                    pool_rem = max(pool_rem, max(1, int(round(st.tripped_until - now))))
                    pool_reason = pool_reason or f"account '{st.account_id}' cooldown"
                if acc_cd:
                    for base in aliases:
                        ek = self._channel_cooldowns.get(f"{base}:{st.account_id}") or (
                            self._channel_cooldowns.get(f"{base}:{st.account_id}:{norm_m}") if norm_m else None
                        )
                        if ek and float(ek.get("until_ts", 0.0) or 0.0) > now:
                            pool_rem = max(pool_rem, max(1, int(round(float(ek.get("until_ts", 0.0)) - now))))
                            pool_reason = pool_reason or acc_r
            if not any_ready and pool_rem > max_rem:
                max_rem = pool_rem
                matched_reason = matched_reason or pool_reason

        if max_rem > 0:
            return True, max_rem, matched_reason
        return False, 0, None

    def reset_circuit_breaker(self, key: Optional[str] = None) -> int:
        """Manually resets one, prefix-matched, or all Circuit Breakers & matching cooldowns back to CLOSED."""
        target = str(key or "").strip().lower()
        target_aliases = set(self._channel_aliases(target)) if target else set()
        if target:
            target_aliases.add(target)
        count = 0
        with self._lock:
            for hk, rec in list(self._channel_health.items()):
                rec_ch = str(rec.get("channel") or "").strip().lower()
                matched = (
                    not target
                    or hk == target
                    or hk.startswith(f"{target}:")
                    or rec_ch in target_aliases
                    or any(hk == a or hk.startswith(f"{a}:") for a in target_aliases)
                )
                if matched:
                    if rec.get("cb_state") != "CLOSED" or int(rec.get("consecutive_failures") or 0) > 0:
                        count += 1
                    rec["cb_state"] = "CLOSED"
                    rec["consecutive_failures"] = 0
                    rec["trip_count"] = 0
                    rec["open_until"] = 0.0
                    rec["half_open_probe_in_flight"] = False
                    rec["last_error"] = None
            for ck in list(self._channel_cooldowns.keys()):
                if not target or any(ck == a or ck.startswith(f"{a}:") for a in target_aliases):
                    self._channel_cooldowns.pop(ck, None)
                    count += 1
            for prov, pool in self._web_pools.items():
                contour = self._provider_to_contour(prov)
                if not target or contour in target_aliases or prov in target_aliases:
                    for st in pool:
                        if not st.is_healthy():
                            count += 1
                        st.reset()
            self._save_persisted_state()
        return count

    def get_channel_health_snapshot(self, now_ts: Optional[float] = None) -> Dict[str, Dict[str, Any]]:
        """Returns live health metrics (score 0-100, CB state synced with cooldowns, latencies, parse_rate)."""
        now = float(now_ts if now_ts is not None else time.time())
        snap: Dict[str, Dict[str, Any]] = {}
        with self._lock:
            dirty = False
            for hk, rec in list(self._channel_health.items()):
                rec_ch = str(rec.get("channel") or (hk.rsplit(":", 1)[0] if ":" in hk else hk)).strip().lower()
                rec_model = rec.get("model")
                if not self._is_valid_channel_model_pair(rec_ch, rec_model):
                    self._channel_health.pop(hk, None)
                    dirty = True
                    continue
                state = str(rec.get("cb_state") or "CLOSED").upper()
                open_until = float(rec.get("open_until") or 0.0)
                if state == "OPEN" and now >= open_until:
                    rec["cb_state"] = "HALF_OPEN"
                    rec["half_open_probe_in_flight"] = False
                    state = "HALF_OPEN"
                    dirty = True
                lats = list(rec.get("latencies_ms") or [])
                outcomes = list(rec.get("outcomes") or [])
                parses = list(rec.get("parse_results") or [])
                score = self._compute_health_score_locked(rec, now)
                open_rem = max(0, int(round(open_until - now))) if state == "OPEN" else 0
                last_err = rec.get("last_error")

                cd_active, cd_rem, cd_reason = self._get_contour_cooldown_info_locked(
                    rec_ch, model_id=rec_model, now_ts=now
                )
                if cd_active and cd_rem > 0:
                    state = "OPEN"
                    open_rem = max(open_rem, cd_rem)
                    score = 0.0
                    if not last_err:
                        last_err = cd_reason

                succ_pct = round(100.0 * sum(1 for x in outcomes if x) / len(outcomes), 1) if outcomes else (0.0 if cd_active else 100.0)
                parse_pct = round(100.0 * sum(1 for x in parses if x) / len(parses), 1) if parses else None
                avg_ms = round(sum(lats) / len(lats), 1) if lats else None
                snap[hk] = {
                    "key": hk,
                    "channel": rec.get("channel"),
                    "model": rec_model,
                    "health_score": score,
                    "cb_state": state,
                    "open_remaining_s": open_rem,
                    "cooldown_active": bool(cd_active and cd_rem > 0),
                    "cooldown_remaining_s": cd_rem if cd_active else 0,
                    "cooldown_reason": cd_reason if cd_active else None,
                    "p50_ms": self._percentile(lats, 50.0),
                    "p95_ms": self._percentile(lats, 95.0),
                    "avg_ms": avg_ms,
                    "success_rate": succ_pct,
                    "parse_rate": parse_pct,
                    "sample_count": len(outcomes),
                    "consecutive_failures": int(rec.get("consecutive_failures") or 0),
                    "last_error": last_err,
                }

            # Ensure active channel_cooldowns with no health entry yet also surface as OPEN in /api/health
            for ck, entry in list(self._channel_cooldowns.items()):
                until = float(entry.get("until_ts", 0.0) or 0.0)
                if now >= until:
                    continue
                rem_s = max(1, int(round(until - now)))
                reason = str(entry.get("reason") or "cooldown")
                ck_low = str(ck or "").strip().lower()
                parts = ck_low.split(":")
                if len(parts) >= 2 and parts[0] in ("google", "local", "api", "external"):
                    base_ch = f"{parts[0]}:{parts[1]}"
                    tail_model = ":".join(parts[2:]) if len(parts) > 2 else None
                else:
                    base_ch = self._provider_to_contour(parts[0])
                    tail_model = ":".join(parts[1:]) if len(parts) > 1 else None
                if not self._is_valid_channel_model_pair(base_ch, tail_model):
                    continue
                aliases = self._channel_aliases(base_ch) or (base_ch,)
                already_covered = any(
                    hv.get("cb_state") == "OPEN"
                    and (
                        hk == ck_low
                        or any(hk == a or hk.startswith(f"{a}:") for a in aliases)
                    )
                    for hk, hv in snap.items()
                )
                if not already_covered:
                    syn_key = f"{base_ch}:{tail_model}" if tail_model else base_ch
                    snap[syn_key] = {
                        "key": syn_key,
                        "channel": base_ch,
                        "model": tail_model,
                        "health_score": 0.0,
                        "cb_state": "OPEN",
                        "open_remaining_s": rem_s,
                        "cooldown_active": True,
                        "cooldown_remaining_s": rem_s,
                        "cooldown_reason": reason,
                        "p50_ms": None,
                        "p95_ms": None,
                        "avg_ms": None,
                        "success_rate": 0.0,
                        "parse_rate": None,
                        "sample_count": 0,
                        "consecutive_failures": 1,
                        "last_error": reason,
                    }

            if dirty:
                self._save_persisted_state()
        return snap

    def reset_account(self, account_id: str):
        """Resets circuit breaker, error count, and cooldown for account_id."""
        with self._lock:
            for pool in list(self._pools.values()) + list(self._web_pools.values()):
                for state in pool:
                    if state.account_id == account_id:
                        state.reset()

    def clear(self):
        """Clears all registered key pools and indices."""
        with self._lock:
            self._pools.clear()
            self._index.clear()
            self._web_pools.clear()
            self._web_index.clear()
            self._persisted_zero_quota.clear()
            self._channel_cooldowns.clear()
            self._channel_health.clear()
            self._bridge_usage = {
                "status": "unknown",
                "windows": [],
                "updated_at": None,
                "raw_preview": "",
                "rate_limited": False,
            }

    def update_bridge_usage(self, payload: Dict[str, Any]) -> Dict[str, Any]:
        """Stores latest Gemini /usage snapshot from Chrome Bridge and updates web session health."""
        data = payload if isinstance(payload, dict) else {}
        raw_text = str(data.get("raw_text") or data.get("raw_preview") or "")
        raw_text = re.sub(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}", "[email]", raw_text).strip()[:600]

        windows: List[Dict[str, Any]] = []
        for w in data.get("windows") or []:
            if not isinstance(w, dict):
                continue
            try:
                pct = min(100, max(0, int(round(float(w.get("percent", 0))))))
            except Exception:
                continue
            windows.append({
                "name": str(w.get("name") or "Usage").strip()[:40],
                "percent": pct,
                "reset_text": str(w.get("reset_text") or "").strip()[:120],
            })

        if not windows and raw_text:
            for line in raw_text.splitlines():
                m_pct = re.search(r"(\d{1,3})\s*%", line)
                if not m_pct:
                    continue
                pct = min(100, max(0, int(m_pct.group(1))))
                low = line.lower()
                w_name = "5h" if re.search(r"5\s*h|5\s*час|hourly|session", low) else (
                    "Week" if re.search(r"week|недел|7\s*d", low) else (
                        "Daily" if re.search(r"day|daily|сут", low) else "Usage"
                    )
                )
                windows.append({"name": w_name, "percent": pct, "reset_text": ""})

        # Disambiguate generic 'Usage' labels (first -> 5h, second -> Week)
        generic_indices = [idx for idx, w in enumerate(windows) if w.get("name") in ("Usage", "Window 1", "Window 2")]
        if len(generic_indices) >= 1 and not any(w.get("name") == "5h" for w in windows):
            windows[generic_indices[0]]["name"] = "5h"
        if len(generic_indices) >= 2 and not any(w.get("name") in ("Week", "Weekly") for w in windows):
            windows[generic_indices[1]]["name"] = "Week"

        req_status = str(data.get("status") or "").strip().lower()
        if req_status == "auth_required":
            eff_status = "auth_required"
        elif windows:
            eff_status = "ok"
        else:
            eff_status = req_status or "parse_error"

        rate_limited = any(w.get("percent", 0) >= 99 for w in windows)
        now_ts = time.time()

        with self._lock:
            self._bridge_usage = {
                "status": eff_status,
                "windows": windows,
                "updated_at": now_ts,
                "raw_preview": raw_text,
                "rate_limited": rate_limited,
            }
            gemini_web_pool = self._web_pools.get("gemini", [])
            for st in gemini_web_pool:
                if rate_limited:
                    st.trip(cooldown_seconds=1800.0)
                elif eff_status == "ok":
                    st.reset()

        return dict(self._bridge_usage)

    def get_bridge_usage(self) -> Dict[str, Any]:
        with self._lock:
            return dict(self._bridge_usage)


mesh = QuotaMesh()
