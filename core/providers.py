"""
API Presets and Universal Provider Gateways for zero-copy-agent.
Supports OpenAI-compatible, Anthropic Messages, and Google Gemini REST protocols,
unified HTTP proxy resolution, careful Base URL normalization, and live model discovery.
"""
import os
import re
import time
import socket
import asyncio
import logging
import threading
from collections import OrderedDict
from typing import Dict, List, Optional, Any, Tuple, Iterable
from urllib.parse import urlsplit, urlunsplit
import httpx

logger = logging.getLogger("zcao.providers")

VALID_PROXY_SCHEMES = {"http", "https", "socks5", "socks5h", "socks4"}
DIRECT_PROXY_MODES = {"direct", "none", "off", "false", "no"}
AUTO_PROXY_MODES = {"", "auto"}

SUPPORTED_PROTOCOLS = ("openai_compatible", "anthropic", "gemini")

GOOGLE_EXCLUDED_MODEL_KEYWORDS: Tuple[str, ...] = (
    "tts",
    "audio",
    "image",
    "embedding",
    "lyria",
    "robotics",
    "aqa",
    "transcribe",
    "translate",
    "live",
    "nano-banana",
    "genie",
    "computer-use",
    "deep-research",
    "decision",
    "antigravity",
    "omni",
)

PRIORITY_GEMINI_MODELS: Tuple[str, ...] = (
    "gemini-4-hydrogen",
    "gemini-4-neon",
    "gemini-4-argon",
    "gemini-4-carbon",
    "gemini-3.8-flash",
    "gemini-2.5-pro",
    "gemini-2.5-flash",
)

API_PRESETS: Dict[str, Dict[str, Any]] = {
    "deepseek": {
        "id": "deepseek",
        "name": "DeepSeek API",
        "protocol": "openai_compatible",
        "base_url": "https://api.deepseek.com/v1",
        "default_models": ["deepseek-chat", "deepseek-reasoner"],
        "description": "Официальный API DeepSeek V3 и DeepSeek R1 (DeepThink)",
        "auth_type": "Bearer",
        "doc_url": "https://platform.deepseek.com"
    },
    "qwen": {
        "id": "qwen",
        "name": "Qwen / DashScope (Alibaba)",
        "protocol": "openai_compatible",
        "base_url": "https://dashscope-intl.aliyuncs.com/compatible-mode/v1",
        "default_models": ["qwen-max", "qwen-plus", "qwen-turbo", "qwen-coder-turbo"],
        "description": "Alibaba Cloud DashScope (OpenAI-совместимый режим)",
        "auth_type": "Bearer",
        "doc_url": "https://help.aliyun.com/dashscope"
    },
    "grok": {
        "id": "grok",
        "name": "xAI Grok API",
        "protocol": "openai_compatible",
        "base_url": "https://api.x.ai/v1",
        "default_models": ["grok-3", "grok-3-mini", "grok-2-1212", "grok-beta"],
        "description": "Официальный API xAI Grok 3 и Grok 2",
        "auth_type": "Bearer",
        "doc_url": "https://docs.x.ai"
    },
    "openrouter": {
        "id": "openrouter",
        "name": "OpenRouter",
        "protocol": "openai_compatible",
        "base_url": "https://openrouter.ai/api/v1",
        "default_models": ["deepseek/deepseek-r1", "anthropic/claude-3.7-sonnet", "openai/gpt-4o"],
        "description": "Единый агрегатор всех мировых LLM (OpenRouter Gateway)",
        "auth_type": "Bearer",
        "doc_url": "https://openrouter.ai"
    },
    "groq": {
        "id": "groq",
        "name": "Groq LPU Fast Inference",
        "protocol": "openai_compatible",
        "base_url": "https://api.groq.com/openai/v1",
        "default_models": ["llama-3.3-70b-versatile", "deepseek-r1-distill-llama-70b", "mixtral-8x7b-32768"],
        "description": "Сверхбыстрый LPU-инференс для открытых моделей",
        "auth_type": "Bearer",
        "doc_url": "https://console.groq.com"
    },
    "gemini": {
        "id": "gemini",
        "name": "Google Gemini API",
        "protocol": "gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta",
        "default_models": list(PRIORITY_GEMINI_MODELS),
        "description": "Google AI Studio / Gemini REST API",
        "auth_type": "x-goog-api-key",
        "doc_url": "https://aistudio.google.com"
    },
    "openai": {
        "id": "openai",
        "name": "OpenAI API",
        "protocol": "openai_compatible",
        "base_url": "https://api.openai.com/v1",
        "default_models": ["gpt-4o", "gpt-4o-mini", "o1", "o3-mini"],
        "description": "Официальный API OpenAI ChatGPT и reasoning моделей",
        "auth_type": "Bearer",
        "doc_url": "https://platform.openai.com"
    },
    "anthropic": {
        "id": "anthropic",
        "name": "Anthropic Claude API",
        "protocol": "anthropic",
        "base_url": "https://api.anthropic.com/v1",
        "default_models": ["claude-3-7-sonnet", "claude-3-5-sonnet", "claude-3-haiku"],
        "description": "Официальный Messages API Anthropic Claude",
        "auth_type": "x-api-key",
        "doc_url": "https://console.anthropic.com"
    },
    "custom": {
        "id": "custom",
        "name": "Custom API Provider",
        "protocol": "openai_compatible",
        "base_url": "",
        "default_models": [],
        "description": "Любой сторонний сервер, реселлер или локальный шлюз",
        "auth_type": "Bearer",
        "doc_url": ""
    }
}


def is_local_url(url: Optional[str]) -> bool:
    """Returns True if URL points to a loopback/local address."""
    if not url:
        return False
    low = url.strip().lower()
    if "://" in low:
        host = (urlsplit(low).hostname or "").lower()
        return host in ("127.0.0.1", "localhost", "::1", "0.0.0.0")
    return any(h in low for h in ("127.0.0.1", "localhost", "::1", "0.0.0.0"))


def _validate_proxy_url(raw_url: Optional[str]) -> Optional[str]:
    """Validates and normalizes a proxy URL; returns None if invalid or a mode keyword."""
    if not raw_url:
        return None
    val = str(raw_url).strip()
    if not val:
        return None
    low = val.lower()
    if low in DIRECT_PROXY_MODES or low in AUTO_PROXY_MODES:
        return None

    candidate = val if "://" in val else f"http://{val}"
    try:
        parsed = urlsplit(candidate)
    except Exception:
        return None

    if parsed.scheme.lower() not in VALID_PROXY_SCHEMES or not parsed.netloc:
        logger.warning(f"[Proxy] Ignoring invalid proxy URL: '{val}'")
        return None
    return candidate


_PROXY_PROBE_LOCK = threading.Lock()
_PROXY_PROBE_CACHE: Optional[Tuple[float, Optional[str]]] = None
_PROXY_PROBE_TTL_SECONDS = 10.0


def _probe_local_gateway_proxy() -> Optional[str]:
    """Probes 127.0.0.1:7890 / localhost:7890 with a short TTL cache to avoid blocking async hot-paths."""
    global _PROXY_PROBE_CACHE
    now = time.monotonic()
    with _PROXY_PROBE_PROBE_GUARD if False else _PROXY_PROBE_LOCK:
        if _PROXY_PROBE_CACHE is not None and (now - _PROXY_PROBE_CACHE[0]) < _PROXY_PROBE_TTL_SECONDS:
            return _PROXY_PROBE_CACHE[1]

        detected: Optional[str] = None
        for host in ("127.0.0.1", "localhost"):
            s = None
            try:
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.settimeout(0.2)
                if s.connect_ex((host, 7890)) == 0:
                    detected = f"http://{host}:7890"
                    break
            except Exception:
                pass
            finally:
                if s is not None:
                    try:
                        s.close()
                    except Exception:
                        pass
        _PROXY_PROBE_CACHE = (time.monotonic(), detected)
        return detected


def detect_proxy() -> Optional[str]:
    """Detects active system or local gateway proxy (env vars first, cached local port probe second)."""
    for var in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        env_proxy = os.environ.get(var)
        valid = _validate_proxy_url(env_proxy)
        if valid:
            return valid

    return _probe_local_gateway_proxy()


async def detect_proxy_async() -> Optional[str]:
    """Non-blocking async proxy detection for async routes and orchestrator hot-paths."""
    for var in ("HTTPS_PROXY", "HTTP_PROXY", "ALL_PROXY", "https_proxy", "http_proxy", "all_proxy"):
        env_proxy = os.environ.get(var)
        valid = _validate_proxy_url(env_proxy)
        if valid:
            return valid
    return await asyncio.to_thread(_probe_local_gateway_proxy)


def resolve_http_proxy(proxy_setting: Optional[str] = "auto", target_url: Optional[str] = None) -> Optional[str]:
    """
    Single source of truth for resolving HTTP proxy settings for httpx / Playwright.
    Never returns string modes ('direct', 'auto', 'none', ''). Returns valid proxy URL or None.
    """
    if target_url and is_local_url(target_url):
        return None

    if proxy_setting is None:
        return detect_proxy()

    raw = str(proxy_setting).strip()
    low = raw.lower()
    if low in DIRECT_PROXY_MODES:
        return None
    if low in AUTO_PROXY_MODES:
        return detect_proxy()

    return _validate_proxy_url(raw)


def build_httpx_client_kwargs(
    proxy_setting: Optional[str],
    target_url: str,
    timeout: Any
) -> Dict[str, Any]:
    """Builds safe httpx.AsyncClient kwargs using resolve_http_proxy() with max_retries=0."""
    resolved = resolve_http_proxy(proxy_setting, target_url=target_url)
    transport_kwargs: Dict[str, Any] = {"retries": 0}
    if resolved:
        transport_kwargs["proxy"] = resolved
    kwargs: Dict[str, Any] = {
        "timeout": timeout,
        "trust_env": False,
        "transport": httpx.AsyncHTTPTransport(**transport_kwargs),
    }
    if resolved:
        kwargs["proxy"] = resolved
    return kwargs


def get_preset(provider_id: str) -> Optional[Dict[str, Any]]:
    """Returns preset definition for provider ID or None if not found."""
    if not provider_id:
        return None
    low = provider_id.strip().lower()
    if low in ("google", "google-ai", "google_gemini"):
        low = "gemini"
    return API_PRESETS.get(low)


def list_presets() -> List[Dict[str, Any]]:
    """Returns list of all available API presets."""
    return list(API_PRESETS.values())


def normalize_protocol(
    protocol: Optional[str],
    provider: Optional[str] = None,
    base_url: Optional[str] = None
) -> str:
    """Normalizes protocol name to one of: openai_compatible | anthropic | gemini."""
    if protocol:
        p = str(protocol).strip().lower()
        if p in ("gemini_web_cookies", "gemini-web-cookies", "gemini_web"):
            return "gemini_web_cookies"
        if p in ("anthropic", "claude", "anthropic_messages"):
            return "anthropic"
        if p in ("gemini", "google", "google_gemini"):
            return "gemini"
        if p in ("openai", "openai_compatible", "openai-compatible", "openai_compat"):
            return "openai_compatible"

    url_low = (base_url or "").strip().lower()
    if "/v1beta/openai" in url_low or url_low.rstrip("/").endswith("/openai"):
        return "openai_compatible"

    prov_low = (provider or "").strip().lower()
    if prov_low in ("anthropic", "claude"):
        return "anthropic"
    if prov_low in ("gemini", "google", "google_gemini"):
        return "gemini"
    return "openai_compatible"


def normalize_base_url(
    base_url: Optional[str],
    protocol: str = "openai_compatible",
    provider: Optional[str] = None
) -> str:
    """
    Normalizes provider Base URL carefully:
    - Appends /v1 only when no path is provided for openai_compatible / anthropic
    - Never creates /v1/v1 and never corrupts non-standard subpaths (/api/v1, /openai/v1, /custom/path)
    - Strips accidental full endpoint tails (/chat/completions, /messages, /models)
    """
    proto = normalize_protocol(protocol, provider=provider, base_url=base_url)
    raw = (base_url or "").strip().rstrip("/")
    if not raw:
        preset = get_preset(provider) if provider else None
        if preset and preset.get("base_url"):
            raw = str(preset["base_url"]).strip().rstrip("/")
        elif proto == "anthropic":
            raw = "https://api.anthropic.com/v1"
        elif proto == "gemini":
            raw = "https://generativelanguage.googleapis.com/v1beta"
        else:
            raw = "https://api.openai.com/v1"

    if not raw.startswith(("http://", "https://")):
        raw = f"http://{raw}"
    raw = raw.replace("://0.0.0.0", "://127.0.0.1")

    parsed = urlsplit(raw)
    path = parsed.path.rstrip("/")

    if proto == "openai_compatible":
        for suffix in ("/chat/completions", "/completions", "/models"):
            if path.lower().endswith(suffix):
                path = path[: -len(suffix)].rstrip("/")
                break
        if not path:
            path = "/v1"
    elif proto == "anthropic":
        for suffix in ("/messages", "/models"):
            if path.lower().endswith(suffix):
                path = path[: -len(suffix)].rstrip("/")
                break
        if not path:
            path = "/v1"
    elif proto == "gemini":
        if "generativelanguage.googleapis.com" in parsed.netloc.lower() and path.lower().endswith("/v1beta/openai"):
            path = path[: -len("/openai")].rstrip("/")
        if path.lower().endswith("/models"):
            path = path[: -len("/models")].rstrip("/")
        if not path:
            path = "/v1beta"

    normalized = urlunsplit((parsed.scheme, parsed.netloc, path, "", ""))
    return normalized.rstrip("/")


def build_provider_headers(protocol: str, api_key: str, target_url: str = "") -> Dict[str, str]:
    """Constructs protocol-appropriate auth headers without duplicating secrets."""
    proto = normalize_protocol(protocol)
    key = (api_key or "").strip()
    if proto == "anthropic":
        headers = {
            "x-api-key": key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
        }
        # Third-party Anthropic gateways/resellers may expect Bearer alongside x-api-key
        if key and "api.anthropic.com" not in (target_url or "").lower():
            headers["Authorization"] = f"Bearer {key}"
        return headers
    if proto == "gemini":
        headers = {"Content-Type": "application/json"}
        if key:
            headers["x-goog-api-key"] = key
        return headers
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    return headers


def build_provider_models_request(
    protocol: str,
    base_url: Optional[str],
    api_key: str,
    provider: Optional[str] = None
) -> Tuple[str, Dict[str, str]]:
    """Builds (models_url, headers) for model discovery and ping across all 3 protocols."""
    proto = normalize_protocol(protocol, provider=provider, base_url=base_url)
    norm_base = normalize_base_url(base_url, protocol=proto, provider=provider)
    url = f"{norm_base}/models"
    headers = build_provider_headers(proto, api_key, target_url=url)
    return url, headers


def _extract_message_text(content: Any) -> str:
    """Flattens OpenAI string or multipart content blocks into plain text."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: List[str] = []
        for item in content:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                if item.get("text"):
                    parts.append(str(item["text"]))
                elif item.get("type") == "text" and "content" in item:
                    parts.append(str(item["content"]))
        return "\n".join(p for p in parts if p)
    return str(content)


GEMINI_UNSUPPORTED_SCHEMA_KEYS = {
    "additionalProperties",
    "examples",
    "$schema",
    "$id",
    "$defs",
    "definitions",
    "default",
    "title",
    "const",
    "exclusiveMinimum",
    "exclusiveMaximum",
    "minLength",
    "maxLength",
    "pattern",
    "$comment",
    "$ref",
    "propertyNames",
    "unevaluatedProperties",
}


def _resolve_local_json_ref(ref: str, root_defs: Dict[str, Any]) -> Optional[Dict[str, Any]]:
    """Resolves local '#/$defs/Name' or '#/definitions/Name' references safely."""
    if not isinstance(ref, str) or not ref.startswith("#/"):
        return None
    parts = ref[2:].split("/")
    if len(parts) >= 2 and parts[0] in ("$defs", "definitions"):
        target = root_defs.get(parts[1])
        if isinstance(target, dict):
            return target
    return None


def _normalize_gemini_type_field(raw_type: Any) -> str:
    """Converts JSON Schema type (including union arrays like ['string', 'null']) to a single string."""
    if isinstance(raw_type, list):
        non_null = [str(t).strip() for t in raw_type if t and str(t).strip().lower() != "null"]
        return non_null[0] if non_null else "string"
    if isinstance(raw_type, str) and raw_type.strip():
        return raw_type.strip()
    return "string"


def _sanitize_gemini_schema(
    schema: Any,
    root_defs: Optional[Dict[str, Any]] = None,
    _seen_refs: Optional[set] = None,
) -> Any:
    """Recursively strips unsupported JSON Schema keywords for Google Gemini REST functionDeclarations."""
    if not isinstance(schema, dict):
        return schema

    if root_defs is None:
        root_defs = {}
        for key in ("$defs", "definitions"):
            bucket = schema.get(key)
            if isinstance(bucket, dict):
                root_defs.update(bucket)

    seen = _seen_refs if _seen_refs is not None else set()

    # Inline $ref if present before stripping $defs/$ref
    working = dict(schema)
    ref_val = working.get("$ref")
    if isinstance(ref_val, str) and ref_val not in seen:
        resolved = _resolve_local_json_ref(ref_val, root_defs)
        if resolved is not None:
            next_seen = seen | {ref_val}
            merged = dict(resolved)
            for k, v in working.items():
                if k != "$ref":
                    merged[k] = v
            return _sanitize_gemini_schema(merged, root_defs=root_defs, _seen_refs=next_seen)

    # Collapse trivial nullable anyOf / oneOf patterns: [{"type": T}, {"type": "null"}]
    for union_key in ("anyOf", "oneOf"):
        variants = working.get(union_key)
        if isinstance(variants, list):
            non_null_variants = [
                v for v in variants
                if not (isinstance(v, dict) and str(v.get("type", "")).lower() == "null")
            ]
            if len(non_null_variants) == 1 and isinstance(non_null_variants[0], dict):
                collapsed = dict(non_null_variants[0])
                for k, v in working.items():
                    if k != union_key and k not in collapsed:
                        collapsed[k] = v
                working = collapsed
                break

    cleaned: Dict[str, Any] = {}
    for k, v in working.items():
        if k in GEMINI_UNSUPPORTED_SCHEMA_KEYS:
            continue
        if k == "type":
            cleaned["type"] = _normalize_gemini_type_field(v)
        elif k == "properties" and isinstance(v, dict):
            cleaned["properties"] = {
                str(prop_name): _sanitize_gemini_schema(prop_schema, root_defs=root_defs, _seen_refs=seen)
                for prop_name, prop_schema in v.items()
                if isinstance(prop_schema, dict)
            }
        elif k == "items":
            if isinstance(v, dict):
                cleaned["items"] = _sanitize_gemini_schema(v, root_defs=root_defs, _seen_refs=seen)
            elif isinstance(v, list) and v:
                cleaned["items"] = _sanitize_gemini_schema(v[0], root_defs=root_defs, _seen_refs=seen)
        elif k in ("anyOf", "oneOf", "allOf") and isinstance(v, list):
            cleaned[k] = [_sanitize_gemini_schema(item, root_defs=root_defs, _seen_refs=seen) for item in v]
        elif k == "required" and isinstance(v, list):
            req_list = [str(x) for x in v if x is not None]
            if req_list:
                cleaned["required"] = req_list
        else:
            cleaned[k] = v

    if "properties" in cleaned and "type" not in cleaned:
        cleaned["type"] = "object"
    elif "enum" in cleaned and "type" not in cleaned:
        cleaned["type"] = "string"

    return cleaned


_GEMINI_THOUGHT_SIG_LOCK = threading.Lock()
_GEMINI_THOUGHT_SIG_CACHE: "OrderedDict[str, str]" = OrderedDict()
_GEMINI_THOUGHT_SIG_MAX = 500
GEMINI_THOUGHT_SIG_FALLBACK = "skip_thought_signature_validator"


def remember_gemini_thought_signature(call_id: Optional[str], signature: Optional[str]) -> None:
    """Stores Gemini thoughtSignature by OpenAI tool_call_id in a thread-safe bounded cache."""
    cid = str(call_id or "").strip()
    sig = str(signature or "").strip()
    if not cid or not sig:
        return
    with _GEMINI_THOUGHT_SIG_LOCK:
        if cid in _GEMINI_THOUGHT_SIG_CACHE:
            _GEMINI_THOUGHT_SIG_CACHE.move_to_end(cid)
        _GEMINI_THOUGHT_SIG_CACHE[cid] = sig
        while len(_GEMINI_THOUGHT_SIG_CACHE) > _GEMINI_THOUGHT_SIG_MAX:
            _GEMINI_THOUGHT_SIG_CACHE.popitem(last=False)


def get_gemini_thought_signature(call_id: Optional[str]) -> Optional[str]:
    """Retrieves cached Gemini thoughtSignature for tool_call_id if present."""
    cid = str(call_id or "").strip()
    if not cid:
        return None
    with _GEMINI_THOUGHT_SIG_LOCK:
        sig = _GEMINI_THOUGHT_SIG_CACHE.get(cid)
        if sig is not None:
            _GEMINI_THOUGHT_SIG_CACHE.move_to_end(cid)
        return sig


def _build_gemini_tool_config(tool_choice: Any) -> Optional[Dict[str, Any]]:
    """Maps OpenAI tool_choice to Gemini toolConfig.functionCallingConfig."""
    if tool_choice is None:
        return None
    fc_cfg: Optional[Dict[str, Any]] = None
    if isinstance(tool_choice, str):
        tc_low = tool_choice.strip().lower()
        if tc_low == "auto":
            fc_cfg = {"mode": "AUTO"}
        elif tc_low in ("required", "any"):
            fc_cfg = {"mode": "ANY"}
        elif tc_low == "none":
            fc_cfg = {"mode": "NONE"}
    elif isinstance(tool_choice, dict):
        tc_type = str(tool_choice.get("type") or "").strip().lower()
        fn_name = (tool_choice.get("function") or {}).get("name") or tool_choice.get("name")
        if fn_name:
            fc_cfg = {"mode": "ANY", "allowedFunctionNames": [str(fn_name)]}
        elif tc_type == "auto":
            fc_cfg = {"mode": "AUTO"}
        elif tc_type in ("required", "any"):
            fc_cfg = {"mode": "ANY"}
        elif tc_type == "none":
            fc_cfg = {"mode": "NONE"}
    if not fc_cfg:
        return None
    return {"functionCallingConfig": fc_cfg}


def build_provider_chat_request(
    protocol: str,
    base_url: Optional[str],
    api_key: str,
    model_id: str,
    messages: List[Dict[str, Any]],
    stream: bool = False,
    provider: Optional[str] = None,
    max_tokens: int = 4096,
    tools: Optional[List[Dict[str, Any]]] = None,
    tool_choice: Optional[Any] = None,
) -> Tuple[str, str, Dict[str, str], Dict[str, Any]]:
    """Builds (protocol, url, headers, payload) for openai_compatible, anthropic, and gemini."""
    import json as _json

    proto = normalize_protocol(protocol, provider=provider, base_url=base_url)
    norm_base = normalize_base_url(base_url, protocol=proto, provider=provider)

    safe_messages = messages or [{"role": "user", "content": ""}]
    system_parts = [
        _extract_message_text(m.get("content"))
        for m in safe_messages
        if (m.get("role") or "").lower() in ("system", "developer") and _extract_message_text(m.get("content"))
    ]
    non_system = [m for m in safe_messages if (m.get("role") or "").lower() not in ("system", "developer")]
    if not non_system:
        non_system = [{"role": "user", "content": "\n".join(system_parts) if system_parts else ""}]
        system_parts = []

    if proto == "anthropic":
        url = f"{norm_base}/messages"
        headers = build_provider_headers(proto, api_key, target_url=url)
        anthropic_msgs: List[Dict[str, Any]] = []
        for m in non_system:
            raw_role = (m.get("role") or "").lower()
            role = "assistant" if raw_role == "assistant" else "user"
            blocks: List[Dict[str, Any]] = []
            text_val = _extract_message_text(m.get("content"))

            if raw_role == "tool":
                blocks.append({
                    "type": "tool_result",
                    "tool_use_id": str(m.get("tool_call_id") or "call_0"),
                    "content": text_val,
                })
            else:
                if text_val:
                    blocks.append({"type": "text", "text": text_val})
                if raw_role == "assistant" and isinstance(m.get("tool_calls"), list):
                    for tc in m["tool_calls"]:
                        fn = tc.get("function") or {}
                        raw_args = fn.get("arguments") or "{}"
                        try:
                            parsed_args = _json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                        except Exception:
                            parsed_args = {"raw": raw_args}
                        blocks.append({
                            "type": "tool_use",
                            "id": str(tc.get("id") or "toolu_0"),
                            "name": str(fn.get("name") or "tool"),
                            "input": parsed_args if isinstance(parsed_args, dict) else {"value": parsed_args},
                        })

            if not blocks:
                blocks = [{"type": "text", "text": ""}]

            if anthropic_msgs and anthropic_msgs[-1]["role"] == role:
                prev = anthropic_msgs[-1]["content"]
                if isinstance(prev, str):
                    prev = [{"type": "text", "text": prev}] if prev else []
                if len(blocks) == 1 and blocks[0].get("type") == "text" and prev and all(b.get("type") == "text" for b in prev):
                    prev_text = "\n\n".join(b["text"] for b in prev if b.get("text"))
                    anthropic_msgs[-1]["content"] = f"{prev_text}\n\n{blocks[0]['text']}" if prev_text else blocks[0]["text"]
                else:
                    anthropic_msgs[-1]["content"] = prev + blocks
            else:
                msg_content: Any = blocks[0]["text"] if (len(blocks) == 1 and blocks[0].get("type") == "text") else blocks
                anthropic_msgs.append({"role": role, "content": msg_content})

        if anthropic_msgs and anthropic_msgs[0]["role"] != "user":
            anthropic_msgs.insert(0, {"role": "user", "content": "(context)"})

        payload: Dict[str, Any] = {
            "model": model_id,
            "max_tokens": max_tokens or 4096,
            "messages": anthropic_msgs,
        }
        if system_parts:
            payload["system"] = "\n\n".join(system_parts)
        if tools:
            ant_tools = []
            for t in tools:
                fn = t.get("function") if t.get("type") == "function" else t
                if isinstance(fn, dict) and fn.get("name"):
                    ant_tools.append({
                        "name": fn["name"],
                        "description": fn.get("description") or "",
                        "input_schema": fn.get("parameters") or {"type": "object", "properties": {}},
                    })
            if ant_tools:
                payload["tools"] = ant_tools
        if tool_choice is not None:
            if tool_choice == "auto":
                payload["tool_choice"] = {"type": "auto"}
            elif tool_choice == "required":
                payload["tool_choice"] = {"type": "any"}
            elif isinstance(tool_choice, dict) and tool_choice.get("function", {}).get("name"):
                payload["tool_choice"] = {"type": "tool", "name": tool_choice["function"]["name"]}
        if stream:
            payload["stream"] = True
        return proto, url, headers, payload

    if proto == "gemini":
        clean_model = model_id[len("models/"):] if model_id.startswith("models/") else model_id
        action = ":streamGenerateContent?alt=sse" if stream else ":generateContent"
        url = f"{norm_base}/models/{clean_model}{action}"
        headers = build_provider_headers(proto, api_key, target_url=url)
        contents = []
        call_id_to_name: Dict[str, str] = {}
        for m in non_system:
            raw_role = (m.get("role") or "").lower()
            g_role = "model" if raw_role == "assistant" else "user"
            parts: List[Dict[str, Any]] = []
            text_val = _extract_message_text(m.get("content"))

            if raw_role == "tool":
                cid = str(m.get("tool_call_id") or "")
                fn_name = str(m.get("name") or call_id_to_name.get(cid) or "tool")
                try:
                    resp_obj = _json.loads(text_val) if text_val else {}
                    if not isinstance(resp_obj, dict):
                        resp_obj = {"result": resp_obj}
                except Exception:
                    resp_obj = {"result": text_val}
                parts.append({"functionResponse": {"name": fn_name, "response": resp_obj}})
            else:
                if text_val or not m.get("tool_calls"):
                    parts.append({"text": text_val})
                if raw_role == "assistant" and isinstance(m.get("tool_calls"), list):
                    for tc in m["tool_calls"]:
                        fn = tc.get("function") or {}
                        fn_name = str(fn.get("name") or "tool")
                        cid = str(tc.get("id") or "")
                        if cid:
                            call_id_to_name[cid] = fn_name
                        raw_args = fn.get("arguments") or "{}"
                        try:
                            args_obj = _json.loads(raw_args) if isinstance(raw_args, str) else (raw_args or {})
                        except Exception:
                            args_obj = {}
                        thought_sig = (
                            tc.get("thoughtSignature")
                            or tc.get("thought_signature")
                            or fn.get("thoughtSignature")
                            or fn.get("thought_signature")
                            or get_gemini_thought_signature(cid)
                            or GEMINI_THOUGHT_SIG_FALLBACK
                        )
                        parts.append({
                            "functionCall": {"name": fn_name, "args": args_obj},
                            "thoughtSignature": str(thought_sig),
                        })

            if not parts:
                parts.append({"text": ""})

            if contents and raw_role == "tool" and contents[-1].get("role") == "user" and any(
                "functionResponse" in p for p in contents[-1].get("parts", [])
            ):
                contents[-1]["parts"].extend(parts)
            else:
                contents.append({
                    "role": g_role,
                    "parts": parts,
                })
        payload = {"contents": contents}
        if system_parts:
            payload["systemInstruction"] = {
                "parts": [{"text": "\n\n".join(system_parts)}]
            }
        if tools:
            fn_decls = []
            for t in tools:
                fn = t.get("function") if t.get("type") == "function" else t
                if isinstance(fn, dict) and fn.get("name"):
                    decl: Dict[str, Any] = {
                        "name": fn["name"],
                        "description": fn.get("description") or "",
                    }
                    if fn.get("parameters"):
                        decl["parameters"] = _sanitize_gemini_schema(fn["parameters"])
                    fn_decls.append(decl)
            if fn_decls:
                payload["tools"] = [{"functionDeclarations": fn_decls}]
                tool_cfg = _build_gemini_tool_config(tool_choice)
                if tool_cfg:
                    payload["toolConfig"] = tool_cfg
        return proto, url, headers, payload

    # openai_compatible
    url = f"{norm_base}/chat/completions"
    headers = build_provider_headers("openai_compatible", api_key, target_url=url)
    oai_messages: List[Dict[str, Any]] = []
    for m in safe_messages:
        msg_obj: Dict[str, Any] = {"role": str(m.get("role") or "user").lower()}
        if "content" in m and m["content"] is not None:
            msg_obj["content"] = m["content"]
        elif not m.get("tool_calls"):
            msg_obj["content"] = ""
        if m.get("name"):
            msg_obj["name"] = m["name"]
        if m.get("tool_calls"):
            msg_obj["tool_calls"] = m["tool_calls"]
        if m.get("tool_call_id"):
            msg_obj["tool_call_id"] = m["tool_call_id"]
        oai_messages.append(msg_obj)

    payload = {
        "model": model_id,
        "messages": oai_messages,
    }
    if tools:
        payload["tools"] = tools
    if tool_choice is not None:
        payload["tool_choice"] = tool_choice
    if stream:
        payload["stream"] = True
    return "openai_compatible", url, headers, payload


def is_google_provider_context(
    protocol: Optional[str] = None,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
) -> bool:
    """Returns True if the source/protocol represents Google Gemini / AI Studio."""
    proto = (protocol or "").strip().lower()
    prov = (provider or "").strip().lower()
    url_low = (base_url or "").strip().lower()
    return (
        proto in ("gemini", "google", "google_gemini")
        or prov in ("gemini", "google", "google-ai", "google_gemini")
        or "generativelanguage.googleapis.com" in url_low
    )


def normalize_google_model_id(model_id: Any) -> str:
    """Strips Google 'models/' resource prefix and whitespace cleanly."""
    raw = str(model_id or "").strip()
    if not raw:
        return ""
    return re.sub(r"^(?:models/)+", "", raw, flags=re.IGNORECASE).strip()


def is_relevant_google_model(
    model_id: Any,
    supported_methods: Optional[Any] = None,
) -> bool:
    """
    Returns True only for Google text/chat/code models.
    Excludes non-chat modalities (tts, audio, image, embedding, lyria, robotics, aqa, etc.).
    """
    clean = normalize_google_model_id(model_id)
    if not clean:
        return False

    if isinstance(supported_methods, (list, tuple, set)) and len(supported_methods) > 0:
        if "generateContent" not in supported_methods:
            return False

    low = clean.lower()
    if any(kw in low for kw in GOOGLE_EXCLUDED_MODEL_KEYWORDS):
        return False
    if re.search(r"(?:^|[-_/])veo(?:$|[-_.0-9])", low):
        return False
    return True


def _looks_like_google_model_id(model_id: str) -> bool:
    """Returns True when a raw model ID from a generic gateway belongs to Google family/format."""
    low = (model_id or "").strip().lower()
    return low.startswith((
        "models/",
        "gemini",
        "lyria",
        "aqa",
        "nano-banana",
        "genie",
        "imagen",
        "robotics",
        "embedding-",
        "text-embedding",
    ))


def _sort_google_models(model_ids: Iterable[str]) -> List[str]:
    """Places priority flagship Gemini models first, then remaining clean models sorted."""
    unique = {normalize_google_model_id(m) for m in model_ids if normalize_google_model_id(m)}
    priority = [m for m in PRIORITY_GEMINI_MODELS if m in unique]
    priority_set = set(priority)
    rest = sorted(m for m in unique if m not in priority_set)
    return priority + rest


def filter_google_models(models: Iterable[Any]) -> List[str]:
    """
    Filters, normalizes (strips 'models/'), deduplicates, and prioritizes Google text/chat/code models.
    Accepts either raw model ID strings or Google /models dict objects.
    """
    kept: List[str] = []
    seen = set()
    for item in models or ():
        if isinstance(item, dict):
            raw_id = item.get("id") or item.get("name") or ""
            methods = item.get("supportedGenerationMethods")
        else:
            raw_id = str(item or "")
            methods = None

        if not is_relevant_google_model(raw_id, supported_methods=methods):
            continue
        clean = normalize_google_model_id(raw_id)
        if clean and clean not in seen:
            seen.add(clean)
            kept.append(clean)
    return _sort_google_models(kept)


def _extract_models_from_response(
    data: Any,
    protocol: str,
    provider: Optional[str] = None,
    base_url: Optional[str] = None,
) -> List[str]:
    """Parses model IDs from OpenAI (/data), Anthropic (/data), or Gemini (/models) responses."""
    is_google = is_google_provider_context(protocol, provider, base_url)
    if isinstance(data, dict):
        if is_google or "models" in data:
            raw_models = data.get("models") or data.get("data") or []
        else:
            raw_models = data.get("data") or []
    elif isinstance(data, list):
        raw_models = data
    else:
        raw_models = []

    if is_google:
        return filter_google_models(raw_models)

    result: List[str] = []
    for m in raw_models:
        if isinstance(m, dict):
            raw_mid = m.get("id") or m.get("name")
            methods = m.get("supportedGenerationMethods")
        elif isinstance(m, str):
            raw_mid = m.strip()
            methods = None
        else:
            continue

        if not raw_mid:
            continue
        mid = str(raw_mid).strip()
        if _looks_like_google_model_id(mid):
            if not is_relevant_google_model(mid, supported_methods=methods):
                continue
            mid = normalize_google_model_id(mid)
        if mid:
            result.append(mid)

    return sorted(set(result))


async def discover_remote_models(
    base_url: str,
    api_key: str,
    timeout_seconds: float = 8.0,
    protocol: str = "openai_compatible",
    proxy: Optional[str] = "auto",
    provider: Optional[str] = None,
) -> List[str]:
    """
    Discovers available models from /models for openai_compatible, anthropic, or gemini.
    Returns list of model IDs or empty list if unsupported/unreachable.
    """
    if not base_url:
        return []

    proto = normalize_protocol(protocol, provider=provider, base_url=base_url)
    models_url, headers = build_provider_models_request(proto, base_url, api_key, provider=provider)
    client_kwargs = build_httpx_client_kwargs(proxy, models_url, timeout_seconds)

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(models_url, headers=headers)
            if resp.status_code == 200:
                data = resp.json()
                result = _extract_models_from_response(data, proto, provider=provider, base_url=base_url)
                logger.info(f"[Providers] Discovered {len(result)} models ({proto}) from {models_url}")
                return result
            else:
                logger.debug(f"[Providers] GET {models_url} returned {resp.status_code}")
    except Exception as e:
        logger.debug(f"[Providers] Model discovery failed for {models_url}: {e}")

    return []


async def probe_provider_account(
    protocol: Optional[str],
    base_url: Optional[str],
    api_key: str,
    proxy: Optional[str] = "auto",
    provider: Optional[str] = None,
    test_model: Optional[str] = None,
    timeout_seconds: float = 10.0,
) -> Dict[str, Any]:
    """
    Performs live connectivity + authentication check and optional model discovery
    across openai_compatible, anthropic, and gemini protocols.
    """
    t0 = time.perf_counter()
    proto = normalize_protocol(protocol, provider=provider, base_url=base_url)
    norm_base = normalize_base_url(base_url, protocol=proto, provider=provider)
    models_url, headers = build_provider_models_request(proto, norm_base, api_key, provider=provider)
    client_kwargs = build_httpx_client_kwargs(proxy, models_url, timeout_seconds)

    try:
        async with httpx.AsyncClient(**client_kwargs) as client:
            resp = await client.get(models_url, headers=headers)
            latency_ms = max(1, int((time.perf_counter() - t0) * 1000))

            if resp.status_code in (200, 201):
                try:
                    models = _extract_models_from_response(
                        resp.json(),
                        proto,
                        provider=provider,
                        base_url=norm_base,
                    )
                except Exception:
                    models = []
                detail = (
                    f"Подключено ({proto}), найдено моделей: {len(models)}"
                    if models
                    else f"API-ключ активен ({proto})"
                )
                return {
                    "ok": True,
                    "status": "ok",
                    "protocol": proto,
                    "base_url": norm_base,
                    "latency_ms": latency_ms,
                    "models": models,
                    "detail": detail,
                }

            if resp.status_code in (401, 403):
                return {
                    "ok": False,
                    "status": "offline",
                    "protocol": proto,
                    "base_url": norm_base,
                    "latency_ms": latency_ms,
                    "models": [],
                    "detail": f"Ошибка авторизации / неверный ключ (HTTP {resp.status_code})",
                }

            # Fallback probe if server doesn't implement GET /models (404 / 405 / 501)
            if resp.status_code in (404, 405, 501) and test_model:
                _, chat_url, chat_headers, chat_payload = build_provider_chat_request(
                    proto,
                    norm_base,
                    api_key,
                    test_model,
                    [{"role": "user", "content": "ping"}],
                    stream=False,
                    provider=provider,
                    max_tokens=1,
                )
                t_chat = time.perf_counter()
                chat_resp = await client.post(chat_url, headers=chat_headers, json=chat_payload)
                latency_ms = max(1, int((time.perf_counter() - t_chat) * 1000))
                if chat_resp.status_code in (200, 201):
                    return {
                        "ok": True,
                        "status": "ok",
                        "protocol": proto,
                        "base_url": norm_base,
                        "latency_ms": latency_ms,
                        "models": [],
                        "detail": f"API-ключ активен ({proto}, /models не поддерживается)",
                    }
                if chat_resp.status_code in (401, 403):
                    return {
                        "ok": False,
                        "status": "offline",
                        "protocol": proto,
                        "base_url": norm_base,
                        "latency_ms": latency_ms,
                        "models": [],
                        "detail": f"Ошибка авторизации / неверный ключ (HTTP {chat_resp.status_code})",
                    }
                return {
                    "ok": False,
                    "status": "offline",
                    "protocol": proto,
                    "base_url": norm_base,
                    "latency_ms": latency_ms,
                    "models": [],
                    "detail": f"Ошибка шлюза ({proto}, HTTP {chat_resp.status_code})",
                }

            return {
                "ok": False,
                "status": "offline",
                "protocol": proto,
                "base_url": norm_base,
                "latency_ms": latency_ms,
                "models": [],
                "detail": f"Сервер вернул HTTP {resp.status_code} ({proto})",
            }
    except Exception as e:
        return {
            "ok": False,
            "status": "offline",
            "protocol": proto,
            "base_url": norm_base,
            "latency_ms": None,
            "models": [],
            "detail": f"Ошибка соединения: {type(e).__name__}: {e}",
        }


# ---------------------------------------------------------------------------
# Sprint 4 Extension Points (Interface-only scaffolding for paid Claude Sonnet)
# ---------------------------------------------------------------------------

class BudgetGuard:
    """Thread-safe atomic budget reservation guard for paid escalation providers."""

    def __init__(self, max_budget_usd: float = 0.0):
        import threading
        self.max_budget_usd = max(0.0, float(max_budget_usd))
        self.spent_usd = 0.0
        self.reserved_usd = 0.0
        self._lock = threading.Lock()
        self._reservations: Dict[str, float] = {}

    def reserve(self, reservation_id: str, estimated_usd: float) -> bool:
        amount = max(0.0, float(estimated_usd))
        with self._lock:
            if (self.spent_usd + self.reserved_usd + amount) > self.max_budget_usd:
                return False
            self.reserved_usd += amount
            self._reservations[reservation_id] = amount
            return True

    def commit(self, reservation_id: str, actual_usd: float) -> None:
        with self._lock:
            est = self._reservations.pop(reservation_id, 0.0)
            self.reserved_usd = max(0.0, self.reserved_usd - est)
            self.spent_usd += max(0.0, float(actual_usd))

    def release(self, reservation_id: str) -> None:
        with self._lock:
            est = self._reservations.pop(reservation_id, 0.0)
            self.reserved_usd = max(0.0, self.reserved_usd - est)


class AnthropicAdapter:
    """
    Interface scaffold for paid Claude Sonnet 5.5 escalation (not activated in web_local).
    Enforces: escalation_only mode, 1h cache_control, push ratelimit headers, no temp/top_p/top_k/forced tool_choice.
    """

    MODEL_ID = "claude-sonnet-5-5"
    MODE = "escalation_only"

    def __init__(self, budget_guard: Optional[BudgetGuard] = None):
        self.budget_guard = budget_guard or BudgetGuard(0.0)
        self.last_ratelimits: Dict[str, str] = {}

    def parse_ratelimit_headers(self, headers: Dict[str, Any]) -> Dict[str, str]:
        parsed = {
            str(k).lower(): str(v)
            for k, v in (headers or {}).items()
            if str(k).lower().startswith("anthropic-ratelimit-")
        }
        self.last_ratelimits.update(parsed)
        return parsed

    def build_request_payload(
        self,
        messages: List[Dict[str, Any]],
        system_prompt: Optional[str] = None,
        max_tokens: int = 4096,
        tools: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        payload: Dict[str, Any] = {
            "model": self.MODEL_ID,
            "max_tokens": int(max_tokens),
            "messages": list(messages),
        }
        if system_prompt:
            payload["system"] = [
                {
                    "type": "text",
                    "text": system_prompt,
                    "cache_control": {"type": "ephemeral", "ttl": "1h"},
                }
            ]
        if tools:
            payload["tools"] = list(tools)
        # Explicitly omit temperature, top_p, top_k, and forced tool_choice per Anthropic vNext spec
        return payload
