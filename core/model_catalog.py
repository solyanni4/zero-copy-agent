"""
Dynamic Model Discovery & Hot-Patch Metadata Catalog for zero-copy-agent.

Two complementary layers (zero 24/7 background polling, never overwrites QuotaMesh cooldowns):
1. CDP web-session discovery cache (`Data Dir / discovered_web_models.json`)
2. Hot-patch metadata catalog (`models_catalog.json` bundled + optional remote fetch into
   `Data Dir / models_catalog_cache.json`) for tier hints, pricing, deprecated/blocked_paid flags.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import httpx

from core.config import get_data_dir, get_runtime_cwd, is_model_blocked

logger = logging.getLogger("zcao.model_catalog")

DEFAULT_REMOTE_CATALOG_URL = (
    "https://raw.githubusercontent.com/solyanni4/zero-copy-agent/main/models_catalog.json"
)

_MODEL_ID_TOKEN_RE = re.compile(
    r"\b((?:gemini|gemma|claude|gpt|deepseek|qwen|grok|o[134])[-_][a-z0-9][a-z0-9._-]{1,48})\b",
    flags=re.IGNORECASE,
)
_HUMAN_GEMINI_RE = re.compile(
    r"\b(gemini|gemma)\s+(\d+(?:\.\d+)?)\s+([a-z0-9][a-z0-9.\- ]{1,32})\b",
    flags=re.IGNORECASE,
)
_NOISE_WORDS = {
    "sign in",
    "login",
    "upgrade",
    "settings",
    "help",
    "feedback",
    "create new",
    "new chat",
    "more models",
    "view all",
    "copy",
    "delete",
    "close",
    "cancel",
    "thinking",
    "fast",
    "default",
    "auto",
    "all models",
    "manage",
    "account",
}
_TRAILING_UI_TOKENS = (
    "new",
    "beta",
    "experimental",
    "deeper analysis",
    "everyday help",
    "reasoning",
    "recommended",
    "free",
    "paid",
    "active",
    "selected",
    "default",
)


def _atomic_write_json(target: Path, payload: Dict[str, Any]) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.with_name(f"{target.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, target)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass


def get_bundled_catalog_path() -> Path:
    candidates = [
        get_runtime_cwd() / "models_catalog.json",
        Path(__file__).resolve().parent.parent / "models_catalog.json",
    ]
    for c in candidates:
        if c.is_file():
            return c
    return candidates[0]


def get_catalog_cache_path() -> Path:
    return get_data_dir() / "models_catalog_cache.json"


def get_discovered_web_models_path() -> Path:
    return get_data_dir() / "discovered_web_models.json"


def get_remote_catalog_url() -> str:
    env_url = os.getenv("ZCA_MODELS_CATALOG_URL", "").strip()
    if env_url:
        return env_url
    try:
        from core.config import config

        cfg_url = str(getattr(getattr(config, "models", None), "catalog_url", "") or "").strip()
        if cfg_url:
            return cfg_url
    except Exception:
        pass
    return DEFAULT_REMOTE_CATALOG_URL


def normalize_web_model_label(raw_text: str) -> Optional[str]:
    """
    Converts a raw UI dropdown label or `data-model-id` into a canonical lowercase model ID.
    Returns None for UI junk labels, non-model items, or blocked paid models.
    """
    text = str(raw_text or "").strip()
    if not text or len(text) > 160:
        return None
    if text.lower().startswith("models/"):
        text = text.split("/", 1)[1].strip()

    first_line = text.splitlines()[0].strip()
    low_first = first_line.lower()
    if not first_line or low_first in _NOISE_WORDS:
        return None

    # 1. Explicit canonical model ID token inside text (e.g. `gemini-4-helium` or `gemma-4-31b-it`)
    m_id = _MODEL_ID_TOKEN_RE.search(text)
    if m_id:
        cand = m_id.group(1).lower().strip("._-").replace("_", "-")
        if not cand or is_model_blocked(cand) or _is_blocked_by_catalog(cand):
            return None
        return cand

    # 2. Human-readable Gemini/Gemma label (e.g. `Gemini 4 Helium (Preview)` -> `gemini-4-helium`)
    clean_line = re.sub(r"\([^)]*\)", " ", first_line)
    clean_line = re.sub(r"[·|•/]+", " ", clean_line)
    clean_line = re.sub(r"\s+", " ", clean_line).strip()
    m_hu = _HUMAN_GEMINI_RE.search(clean_line)
    if m_hu:
        family = m_hu.group(1).lower()
        ver = m_hu.group(2).lower()
        rest_tokens = [tok for tok in re.split(r"[\s_-]+", m_hu.group(3).lower().strip()) if tok]
        filtered_tokens: List[str] = []
        for tok in rest_tokens:
            if tok in _TRAILING_UI_TOKENS:
                break
            if re.fullmatch(r"[a-z0-9.]+", tok):
                filtered_tokens.append(tok)
            if len(filtered_tokens) >= 4:
                break
        if not filtered_tokens:
            return None
        cand = f"{family}-{ver}-" + "-".join(filtered_tokens)
        cand = re.sub(r"-{2,}", "-", cand).strip("-")
        if len(cand) < 8 or is_model_blocked(cand) or _is_blocked_by_catalog(cand):
            return None
        return cand

    return None


def _read_json_dict(path: Path) -> Optional[Dict[str, Any]]:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def load_effective_catalog() -> Dict[str, Any]:
    """Merges bundled `models_catalog.json` with optional `Data Dir / models_catalog_cache.json` overlay."""
    base = _read_json_dict(get_bundled_catalog_path()) or {
        "schema_version": 1,
        "updated_at": None,
        "blocked_paid_models": [],
        "deprecated_models": {},
        "models": {},
    }
    overlay = _read_json_dict(get_catalog_cache_path())
    source = "bundled"
    if overlay and isinstance(overlay.get("models"), dict):
        merged: Dict[str, Any] = {
            "schema_version": overlay.get("schema_version", base.get("schema_version", 1)),
            "updated_at": overlay.get("updated_at") or base.get("updated_at"),
            "blocked_paid_models": sorted(
                set(str(x).strip().lower() for x in (base.get("blocked_paid_models") or []))
                | set(str(x).strip().lower() for x in (overlay.get("blocked_paid_models") or []))
            ),
            "deprecated_models": {
                **(base.get("deprecated_models") or {}),
                **(overlay.get("deprecated_models") or {}),
            },
            "models": {
                **(base.get("models") or {}),
                **(overlay.get("models") or {}),
            },
        }
        source = "remote_cache"
        merged["source"] = source
        return merged

    out = dict(base)
    out["source"] = source
    return out


def _is_blocked_by_catalog(model_id: str) -> bool:
    norm = str(model_id or "").strip().lower()
    if not norm:
        return False
    cat = load_effective_catalog()
    blocked = {str(x).strip().lower() for x in (cat.get("blocked_paid_models") or [])}
    if norm in blocked:
        return True
    meta = (cat.get("models") or {}).get(norm)
    return bool(isinstance(meta, dict) and meta.get("blocked_paid"))


def is_model_blocked_dynamic(model_id: str) -> bool:
    """Checks both hardcoded security policy and hot-patch catalog blocked_paid flags."""
    return is_model_blocked(model_id) or _is_blocked_by_catalog(model_id)


def get_model_metadata(model_id: str) -> Optional[Dict[str, Any]]:
    norm = str(model_id or "").strip().lower()
    if not norm:
        return None
    if norm.startswith("models/"):
        norm = norm.split("/", 1)[1]
    cat = load_effective_catalog()
    models_map = cat.get("models") or {}
    meta = models_map.get(norm)
    return dict(meta) if isinstance(meta, dict) else None


def get_catalog_deprecated_map() -> Dict[str, Dict[str, Any]]:
    cat = load_effective_catalog()
    dep = cat.get("deprecated_models")
    return dict(dep) if isinstance(dep, dict) else {}


async def refresh_remote_models_catalog(
    url: Optional[str] = None,
    timeout: float = 8.0,
) -> Dict[str, Any]:
    """
    Fetches lightweight `models_catalog.json` hot-patch from GitHub (or configured URL).
    On network or validation failure, keeps previous cache intact and returns ok=False.
    """
    target_url = (url or get_remote_catalog_url()).strip()
    if not target_url.startswith(("http://", "https://")):
        return {"ok": False, "source": "invalid_url", "error": f"Invalid catalog URL: {target_url}"}
    try:
        from core.providers import build_httpx_client_kwargs

        kwargs = build_httpx_client_kwargs("auto", target_url, timeout)
        async with httpx.AsyncClient(**kwargs, follow_redirects=True) as client:
            resp = await client.get(target_url)
            resp.raise_for_status()
            data = resp.json()
        if not isinstance(data, dict) or not isinstance(data.get("models"), dict):
            return {
                "ok": False,
                "source": "invalid_payload",
                "error": "models_catalog.json missing required 'models' dictionary",
            }
        cache_payload = {
            "schema_version": int(data.get("schema_version") or 1),
            "updated_at": data.get("updated_at"),
            "fetched_at": time.time(),
            "source_url": target_url,
            "blocked_paid_models": list(data.get("blocked_paid_models") or []),
            "deprecated_models": dict(data.get("deprecated_models") or {}),
            "models": dict(data.get("models") or {}),
        }
        cache_path = get_catalog_cache_path()
        _atomic_write_json(cache_path, cache_payload)
        return {
            "ok": True,
            "source": "remote",
            "url": target_url,
            "updated_at": cache_payload["updated_at"],
            "models_count": len(cache_payload["models"]),
            "cache_path": str(cache_path),
        }
    except Exception as exc:
        logger.warning(f"[ModelCatalog] Remote catalog refresh failed ({target_url}): {exc}")
        fallback = load_effective_catalog()
        return {
            "ok": False,
            "source": fallback.get("source", "bundled"),
            "url": target_url,
            "models_count": len(fallback.get("models") or {}),
            "error": str(exc),
        }


def get_discovered_web_models(channel: Optional[str] = None) -> List[str]:
    """Reads cached web-session models from `Data Dir / discovered_web_models.json`."""
    raw = _read_json_dict(get_discovered_web_models_path()) or {}
    channels_map = raw.get("channels") if isinstance(raw.get("channels"), dict) else {}
    items: List[str] = []
    if channel:
        items = [str(m) for m in (channels_map.get(channel) or [])]
    else:
        for ch_list in channels_map.values():
            if isinstance(ch_list, list):
                items.extend(str(m) for m in ch_list)
        if not items and isinstance(raw.get("models"), list):
            items = [str(m) for m in raw.get("models", [])]

    seen: set = set()
    clean: List[str] = []
    for m in items:
        mid = str(m or "").strip().lower()
        if not mid or mid in seen or is_model_blocked_dynamic(mid):
            continue
        seen.add(mid)
        clean.append(mid)
    return clean


def get_discovered_web_models_snapshot() -> Dict[str, Any]:
    raw = _read_json_dict(get_discovered_web_models_path()) or {}
    cat = load_effective_catalog()
    return {
        "updated_at": raw.get("updated_at"),
        "channels": raw.get("channels") if isinstance(raw.get("channels"), dict) else {},
        "models": get_discovered_web_models(),
        "catalog_source": cat.get("source", "bundled"),
        "catalog_updated_at": cat.get("updated_at"),
        "catalog_models_count": len(cat.get("models") or {}),
    }


def save_discovered_web_models(
    channel: str,
    models: List[str],
    account_id: Optional[str] = None,
) -> Tuple[List[str], Path]:
    """
    Normalizes, filters blocked paid models, and saves discovered CDP web-session models
    to `Data Dir / discovered_web_models.json`. Never overwrites QuotaMesh cooldowns.
    """
    ch_key = str(channel or "gemini-web").strip().lower()
    clean_models: List[str] = []
    seen: set = set()
    for raw_m in models or []:
        norm = normalize_web_model_label(raw_m)
        if norm and norm not in seen:
            seen.add(norm)
            clean_models.append(norm)

    target = get_discovered_web_models_path()
    existing = _read_json_dict(target) or {}
    channels_map = existing.get("channels") if isinstance(existing.get("channels"), dict) else {}
    # Keep previous cache intact if parser returned empty (safe fallback on DOM changes)
    if clean_models:
        channels_map[ch_key] = clean_models
    elif ch_key not in channels_map:
        channels_map[ch_key] = []

    all_merged: List[str] = []
    seen_all: set = set()
    for ch_list in channels_map.values():
        if isinstance(ch_list, list):
            for m in ch_list:
                ms = str(m or "").strip().lower()
                if ms and ms not in seen_all and not is_model_blocked_dynamic(ms):
                    seen_all.add(ms)
                    all_merged.append(ms)

    payload = {
        "schema_version": 1,
        "updated_at": time.time(),
        "last_channel": ch_key,
        "last_account_id": account_id,
        "channels": channels_map,
        "models": all_merged,
    }
    _atomic_write_json(target, payload)
    return clean_models, target
