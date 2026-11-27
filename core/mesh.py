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
            "cooldown_seconds": 0.0,
            "reset_at": None,
            "detail": "0/0 Free Tier (нулевой лимит квоты)",
        }

    is_rpd = any(
        tok in combined_meta
        for tok in ("perday", "per_day", "requestsperday", "requests_per_day", "rpd", "daily")
    )
    if is_rpd:
        secs, reset_ts = seconds_until_pacific_midnight(ts)
        return {
            "reason": "rpd_exhausted",
            "cooldown_seconds": secs,
            "reset_at": reset_ts,
            "detail": "Исчерпан суточный лимит (RPD, сброс в 00:00 PT)",
        }

    eff_delay = retry_delay if retry_delay is not None else (retry_after if retry_after is not None else 60.0)
    return {
        "reason": "rpm_cooldown",
        "cooldown_seconds": float(eff_delay),
        "reset_at": ts + float(eff_delay),
        "detail": f"Минутный лимит (RPM/TPM, пауза {int(round(eff_delay))}s)",
    }


def _key_fingerprint(account_id: str, key: str) -> str:
    digest = hashlib.sha256(key.encode("utf-8", errors="ignore")).hexdigest()[:16]
    return f"{account_id}:{digest}"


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
        now = time.time()
        if now < self.tripped_until:
            return False
        if model:
            norm_m = model.strip().lower()
            if norm_m in self.zero_quota_models:
                return False
            if norm_m and now < self.model_cooldowns.get(norm_m, 0.0):
                return False
        return True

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
        self._lock = threading.Lock()
        if state_path is not None:
            self._state_path: Path = state_path
        elif os.getenv("ZCA_DATA_DIR", "").strip():
            from core.config import get_data_dir
            self._state_path = get_data_dir() / "quota_state.json"
        else:
            self._state_path = get_runtime_cwd() / "quota_state.json"
        self._persisted_rpd_usage: Dict[str, Dict[str, Any]] = {}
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
                "rpd_usage": self._persisted_rpd_usage,
                "updated_at": time.time(),
            }
            tmp_path = self._state_path.with_name(f"{self._state_path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
            tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
            os.replace(tmp_path, self._state_path)
        except Exception as e:
            logger.debug(f"[QuotaMesh] Failed to save quota_state.json: {e}")

    def sync_active_accounts(self, accounts: List[Any]):
        """Atomically synchronizes registered and active provider keys and web sessions preserving health state."""
        with self._lock:
            new_pools: Dict[str, List[KeyState]] = {}
            new_web_pools: Dict[str, List[KeyState]] = {}
            active_fps: Set[str] = set()

            for acc in accounts:
                status = getattr(acc, "status", "active")
                if status != "active":
                    continue
                provider = getattr(acc, "provider", "").lower()
                auth_type = getattr(acc, "auth_type", "api_key")
                acc_id = getattr(acc, "id", "")

                api_key = getattr(acc, "api_key", None)
                if api_key and str(api_key).strip():
                    clean_key = str(api_key).strip()
                    acc_protocol = getattr(acc, "protocol", None) or "openai_compatible"
                    acc_base_url = getattr(acc, "base_url", None)
                    acc_proxy = getattr(acc, "proxy", None) or "auto"
                    acc_models = [
                        getattr(m, "id", m) if not isinstance(m, str) else m
                        for m in (getattr(acc, "models", []) or [])
                        if getattr(m, "status", "active") == "active"
                    ]
                    if provider not in new_pools:
                        new_pools[provider] = []
                    existing_state = next(
                        (k for k in self._pools.get(provider, []) if k.key == clean_key and k.account_id == acc_id),
                        None
                    )
                    if existing_state:
                        existing_state.protocol = acc_protocol
                        existing_state.base_url = acc_base_url
                        existing_state.proxy = acc_proxy
                        existing_state.models = acc_models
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
                    fp = _key_fingerprint(acc_id, clean_key)
                    active_fps.add(fp)
                    for zq_m in self._persisted_zero_quota.get(fp, []):
                        ks.mark_zero_quota(zq_m)
                    today_pt = get_pacific_day_key()
                    rpd_entry = self._persisted_rpd_usage.get(fp)
                    if isinstance(rpd_entry, dict) and rpd_entry.get("day") == today_pt:
                        for m_key, cnt_val in (rpd_entry.get("counts") or {}).items():
                            if m_key not in ks._model_rpd_counts:
                                ks._model_rpd_counts[m_key] = (today_pt, int(cnt_val))
                    new_pools[provider].append(ks)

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

    def get_active_key_state(
        self,
        provider: str,
        model_id: Optional[str] = None,
        model: Optional[str] = None,
    ) -> Optional[KeyState]:
        """Returns the next healthy KeyState using thread-safe round-robin, or None if all keys are in cooldown."""
        provider_name = provider.lower()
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
        with self._lock:
            pool = self._web_pools.get(provider_name, [])
            if not pool:
                return None

            start_idx = self._web_index.get(provider_name, 0)
            n = len(pool)
            for i in range(n):
                idx = (start_idx + i) % n
                state = pool[idx]
                if state.is_healthy():
                    self._web_index[provider_name] = (idx + 1) % n
                    state.mark_request()
                    return state.account_id

        logger.warning(f"[QuotaMesh] All web accounts for '{provider_name}' are in cooldown.")
        return None

    def record_web_success(self, provider: str, account_id: str, latency_ms: Optional[float] = None):
        """Marks web account request success."""
        provider_name = provider.lower()
        with self._lock:
            pool = self._web_pools.get(provider_name, [])
            for state in pool:
                if state.account_id == account_id:
                    state.total_successes += 1
                    if latency_ms is not None:
                        state.record_latency(latency_ms)
                    state.reset()
                    break

    def record_web_failure(self, provider: str, account_id: str):
        """Records error on web account and trips breaker after repeated failures."""
        provider_name = provider.lower()
        with self._lock:
            pool = self._web_pools.get(provider_name, [])
            for state in pool:
                if state.account_id == account_id:
                    state.consecutive_failures += 1
                    if state.consecutive_failures >= 3:
                        state.trip(cooldown_seconds=120.0)
                    break

    def record_success(
        self,
        provider: str,
        key: str,
        latency_ms: Optional[float] = None,
        model: Optional[str] = None,
        tokens: Optional[int] = None,
    ):
        """Marks request success, updates token usage, and resets failure/model cooldown state."""
        provider_name = provider.lower()
        with self._lock:
            pool = self._pools.get(provider_name, [])
            for state in pool:
                if state.key == key:
                    state.total_successes += 1
                    if latency_ms is not None:
                        state.record_latency(latency_ms)
                    if tokens is not None and model:
                        state.record_tokens(model, tokens)
                    state.reset(model=model)
                    break

    def record_usage(self, provider: str, key: str, model: Optional[str], tokens: int):
        """Records token consumption for sliding TPM counter."""
        if not tokens or tokens <= 0 or not model:
            return
        provider_name = provider.lower()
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

        provider_name = provider.lower()
        with self._lock:
            pool = self._pools.get(provider_name, [])
            for state in pool:
                if state.key == key:
                    if status_code == 429:
                        info = classify_rate_limit_429(
                            body_text=response_text,
                            headers=headers,
                            response_json=response_json,
                        )
                        reason = info["reason"]
                        if model:
                            if reason == "zero_quota":
                                state.mark_zero_quota(model, detail=info["detail"])
                                fp = _key_fingerprint(state.account_id, state.key)
                                norm_m = model.strip().lower()
                                lst = self._persisted_zero_quota.setdefault(fp, [])
                                if norm_m not in lst:
                                    lst.append(norm_m)
                                    self._save_persisted_state()
                            else:
                                norm_m = model.strip().lower()
                                if reason == "rpd_exhausted":
                                    state._rpd_exhausted_day[norm_m] = get_pacific_day_key()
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
                    elif status_code in (402, 401, 403):
                        state.trip(cooldown_seconds=300.0)
                    else:
                        state.consecutive_failures += 1
                        if state.consecutive_failures >= 3:
                            state.trip(cooldown_seconds=120.0)
                    break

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
