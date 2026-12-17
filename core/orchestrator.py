"""
Hybrid Orchestrator & Dynamic Aliases Engine for zero-copy-agent.
Routes requests across Local GPU/Ollama, Cloud API Pools, Web Sessions,
executes the 2-Step 'Architect' Cascade, and tracks Token Economics via SQLite WAL.
"""
import os
import re
import time
import uuid
import asyncio
import logging
from pathlib import Path
from typing import AsyncGenerator, Dict, List, Optional, Tuple, Any
from core.drivers.ollama import OllamaDriver
from core.drivers.mock import MockDriver
from core.models import ModelCard
from core.storage import analytics
from core.compression import compressor
from core.shield import shield
from core.attribution import format_badge, format_cascade_badge, get_display_name
from core.registry import model_registry
from core.healer import config_healer
from core.audit import LocalHardGate, ArchitectAudit
from core.activity_tracker import activity_tracker
import json
import httpx
from core.mesh import mesh
from core.config import (
    config,
    is_provider_enabled_by_policy,
    assert_model_not_blocked,
    is_model_blocked,
    resolve_contour,
    normalize_role_tag,
)
from core.providers import (
    build_httpx_client_kwargs,
    build_provider_chat_request,
    discover_remote_models,
    filter_google_models,
    get_preset,
    is_google_provider_context,
    normalize_base_url,
    normalize_protocol,
    remember_gemini_thought_signature,
)

logger = logging.getLogger("zcao.orchestrator")

def classify_task_class(task: str, explicit_task_class: Optional[str] = None) -> str:
    """
    Classifies task complexity for web_local / web_only routing:
    - creative_complex: 3D, Three.js, WebGL, GLSL/shaders, Canvas/SVG graphics, rich interactive UI
    - architecture: architecture, decomposition, refactoring, multi-module contracts
    - routine: configs, DTO/schemas, unit tests, boilerplate, short isolated edits
    """
    raw = str(explicit_task_class or "auto").strip().lower()
    if raw in ("creative_complex", "architecture", "routine", "research"):
        return raw
    low = re.sub(r"^\s*\[PRE_DECOMPOSED\]\s*", "", str(task or ""), flags=re.IGNORECASE).lower()
    creative_markers = (
        "three.js", "threejs", "webgl", "glsl", "shader", "шейдер", "3d",
        "canvas", "svg", "animation", "анимац", "дашборд", "dashboard",
        "визуализ", "симуляц", "аквариум", "интерактив",
    )
    if any(m in low for m in creative_markers):
        return "creative_complex"
    arch_markers = (
        "архитектур", "спроектир", "decompose", "refactor", "рефактор",
        "микросервис", "contract", "pipeline", "пайплайн", "система",
    )
    if any(m in low for m in arch_markers):
        return "architecture"
    return "routine"


DEFAULT_ALIASES = {
    "tier:local-fast": "ollama/qwen2.5-coder:14b",
    "tier:coding-top": "gemini-4-neon",
    "tier:reasoning-top": "gemini-4-neon",
    "tier:architect": "cascade:architect",
    "zca/fast": "ollama/qwen2.5-coder:14b",
    "zca/deep": "gemini-4-neon",
}

VERTICAL_MODEL_GRADATION: List[str] = [
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
]

class HybridOrchestrator:
    def __init__(self, browser_engine, ollama_url: str = "http://127.0.0.1:11434"):
        self.browser_engine = browser_engine
        self.ollama = OllamaDriver(base_url=ollama_url)
        self.mock = MockDriver()
        self.aliases: Dict[str, str] = dict(DEFAULT_ALIASES)
        self._cached_models: List[ModelCard] = []
        self._last_discovery = 0.0

        # Closed-Loop Audit & Verification components
        self.gate = LocalHardGate()
        self.auditor = ArchitectAudit()
        cascade_cfg = getattr(config, "cascade", None)
        policies_cfg = getattr(config, "policies", None)

        self.max_rework_iterations = (
            getattr(policies_cfg, "max_rework_iterations", None)
            if policies_cfg is not None and "max_rework_iterations" in getattr(policies_cfg, "model_fields_set", set())
            else getattr(cascade_cfg, "max_rework_iterations", 2)
        )
        if self.max_rework_iterations is None:
            self.max_rework_iterations = 2
        self.enable_local_gate = getattr(cascade_cfg, "enable_local_gate", True)
        self.enable_architect_audit = getattr(cascade_cfg, "enable_architect_audit", True)

        # Operational Policies & Web UI Controls (loaded persistently from config)
        self.dlp_enabled: bool = getattr(policies_cfg, "dlp_enabled", True) if policies_cfg is not None else True
        self.air_gapped: bool = getattr(policies_cfg, "air_gapped", False) if policies_cfg is not None else False
        self.compression_enabled: bool = getattr(policies_cfg, "compression_enabled", True) if policies_cfg is not None else True
        self.mode: str = (
            getattr(policies_cfg, "mode", None)
            if policies_cfg is not None and "mode" in getattr(policies_cfg, "model_fields_set", set())
            else getattr(cascade_cfg, "mode", "auto")
        ) or "auto"  # "auto" | "cascade" | "manual"
        self.breakpoint_enabled: bool = getattr(policies_cfg, "breakpoint_enabled", False) if policies_cfg is not None else False
        self.offloading_enabled: bool = getattr(policies_cfg, "offloading_enabled", False) if policies_cfg is not None else False
        self.active_model: str = getattr(policies_cfg, "active_model", "cascade:architect") if policies_cfg is not None else "cascade:architect"
        self.architect_model: str = getattr(cascade_cfg, "architect_model", "gemini-4-neon") or "gemini-4-neon"
        self.executor_model: str = getattr(cascade_cfg, "executor_model", None) or getattr(cascade_cfg, "coder_model", "qwen2.5-coder:14b") or "qwen2.5-coder:14b"
        self.reviewer_model: str = getattr(cascade_cfg, "reviewer_model", None) or getattr(cascade_cfg, "auditor_model", "gemini-4-neon") or "gemini-4-neon"
        self._init_architect_model: str = self.architect_model
        self._init_executor_model: str = self.executor_model
        self._init_reviewer_model: str = self.reviewer_model

    def supports_native_image_attachments(self, model_id: str = "") -> bool:
        """Chrome Bridge text sessions and local Ollama text endpoints do not send native binary image attachments."""
        return False

    def resolve_model_id(self, requested_id: str) -> str:
        """Resolves dynamic aliases like 'tier:local-fast' to target model IDs."""
        req = (requested_id or "").strip().lower()
        if req in self.aliases:
            resolved = self.aliases[req]
            logger.info(f"[Orchestrator] Resolved alias '{req}' -> '{resolved}'")
            return resolved
        return requested_id

    def _resolve_target_for_mode(self, model_id: str, has_tools: bool = False) -> str:
        """Resolves target model according to mode without routing tool-calling IDE requests into text cascade."""
        req_clean = (model_id or "").strip()
        req_low = req_clean.lower()
        if req_low == "mock-test":
            return "mock-test"
        if has_tools:
            if req_clean and req_low not in ("auto", "default", "cascade:architect", "tier:architect"):
                resolved = self.resolve_model_id(req_clean)
                if resolved.lower() != "cascade:architect":
                    return resolved
            if req_low in ("cascade:architect", "tier:architect"):
                candidates = (
                    getattr(self, "architect_model", None),
                    getattr(self, "active_model", None),
                    getattr(getattr(config, "models", None), "default", None),
                    "gemini-4-hydrogen",
                )
            else:
                candidates = (
                    getattr(self, "active_model", None),
                    getattr(self, "architect_model", None),
                    getattr(getattr(config, "models", None), "default", None),
                    "gemini-4-hydrogen",
                )
            for fallback_cand in candidates:
                if isinstance(fallback_cand, str) and fallback_cand.strip():
                    resolved_fb = self.resolve_model_id(fallback_cand.strip())
                    if resolved_fb.lower() != "cascade:architect":
                        return resolved_fb
            return "gemini-4-hydrogen"

        if self.mode == "cascade":
            if req_clean and req_low not in ("auto", "default", "cascade:architect", "tier:architect"):
                return self.resolve_model_id(req_clean)
            return "cascade:architect"
        if self.mode == "manual":
            if req_clean and req_low not in ("auto", "default") and not req_low.startswith("cascade:"):
                return self.resolve_model_id(req_clean)
            return self.resolve_model_id(self.active_model or req_clean)
        return self.resolve_model_id(req_clean)

    @staticmethod
    def _restore_tool_calls_secrets(tool_calls: Optional[List[Dict[str, Any]]], vault: Any) -> Optional[List[Dict[str, Any]]]:
        """Restores DLP placeholders inside serialized function arguments for tool_calls."""
        if not tool_calls or vault is None or len(vault) == 0:
            return tool_calls
        restored_tcs: List[Dict[str, Any]] = []
        for tc in tool_calls:
            tc_copy = dict(tc)
            fn = tc_copy.get("function")
            if isinstance(fn, dict) and isinstance(fn.get("arguments"), str):
                fn_copy = dict(fn)
                fn_copy["arguments"] = shield.restore(fn_copy["arguments"], vault)
                tc_copy["function"] = fn_copy
            restored_tcs.append(tc_copy)
        return restored_tcs

    def _resolve_mesh_provider_and_state(self, target: str) -> Tuple[Optional[str], Any, bool]:
        """Finds matching QuotaMesh provider (including google/gemini & openai/chatgpt aliases) without double-counting requests."""
        detected = self._detect_provider(target)
        candidates: List[str] = []
        if detected:
            candidates.append(detected)
            if detected == "gemini":
                candidates.append("google")
            elif detected == "google":
                candidates.append("gemini")
            elif detected == "openai":
                candidates.append("chatgpt")
            elif detected == "chatgpt":
                candidates.append("openai")
        for cand in candidates:
            pool_name = mesh._resolve_pool_name(cand) if hasattr(mesh, "_resolve_pool_name") else cand.lower()
            pool = mesh._pools.get(pool_name, [])
            if pool and any(s.is_healthy(target) if callable(getattr(s, "is_healthy", None)) else getattr(s, "is_healthy", True) for s in pool):
                low_model = (target or "").strip().lower()
                matched_state = next(
                    (
                        s for s in pool
                        if (s.is_healthy(target) if callable(getattr(s, "is_healthy", None)) else getattr(s, "is_healthy", True))
                        and s.models
                        and any(m.lower() == low_model for m in s.models)
                    ),
                    None,
                )
                return pool_name, matched_state, True
        return detected, None, False

    @staticmethod
    def _extract_total_tokens(data: Any) -> int:
        if not isinstance(data, dict):
            return 0
        usage = data.get("usage")
        if isinstance(usage, dict):
            tot = usage.get("total_tokens")
            if isinstance(tot, (int, float)) and tot > 0:
                return int(tot)
            pt = usage.get("prompt_tokens") or usage.get("input_tokens") or 0
            ct = usage.get("completion_tokens") or usage.get("output_tokens") or 0
            if (pt + ct) > 0:
                return int(pt + ct)
        um = data.get("usageMetadata")
        if isinstance(um, dict):
            tot = um.get("totalTokenCount")
            if isinstance(tot, (int, float)) and tot > 0:
                return int(tot)
            pt = um.get("promptTokenCount") or 0
            ct = um.get("candidatesTokenCount") or 0
            if (pt + ct) > 0:
                return int(pt + ct)
        return 0

    def _has_any_registered_pool(self, target: str, provider_hint: Optional[str] = None) -> Optional[str]:
        """Returns provider name if a pool exists for target (even when all keys are in 429 cooldown)."""
        candidates: List[str] = []
        for p in (provider_hint, self._detect_provider(target)):
            if p and p not in candidates:
                candidates.append(p)
        for cand in candidates:
            pool_name = mesh._resolve_pool_name(cand) if hasattr(mesh, "_resolve_pool_name") else cand.lower()
            if mesh._pools.get(pool_name):
                return pool_name
        return None

    def _is_auto_routing_mode(self) -> bool:
        """Level-2 vertical gradation is allowed only in auto/cascade modes, never in manual."""
        mode = str(getattr(self, "mode", "auto") or "auto").strip().lower()
        return mode in ("auto", "cascade")

    def _has_healthy_browser_for_model(self, target: str, provider_hint: Optional[str] = None) -> bool:
        """Checks whether Chrome Bridge has an active, ready session for target's provider."""
        if getattr(self, "air_gapped", False):
            return False
        if not getattr(self.browser_engine, "is_ready", False):
            return False
        prov = (provider_hint or self._detect_provider(target) or "").lower()
        sessions = getattr(self.browser_engine, "sessions", None)
        if isinstance(sessions, dict) and sessions:
            mapped = "gemini" if prov in ("gemini", "google", "gemini-web") else prov
            if mapped and mapped in sessions:
                sess = sessions.get(mapped)
                return bool(getattr(sess, "connected", True))
        return prov in ("gemini", "google", "gemini-web", "openai", "chatgpt", "anthropic", "claude", "")

    def _has_healthy_web_for_model(self, target: str, provider_hint: Optional[str] = None) -> bool:
        """Checks whether any non-API web backend (Cookies or Chrome Bridge) is ready for target."""
        if getattr(self, "air_gapped", False):
            return False
        if config_healer.find_active_gemini_web_cookies_account(target) is not None:
            return True
        return self._has_healthy_browser_for_model(target, provider_hint)

    def _resolve_cascade_channel(self) -> str:
        """Determines actual display channel ('Chrome Bridge' vs 'API') for cascade:architect."""
        arch_target = getattr(self, "architect_model", "gemini-4-neon") or "gemini-4-neon"
        arch_prov = self._detect_provider(arch_target)
        has_api_key = bool(arch_prov and mesh.get_active_key(arch_prov))
        bridge_fn = getattr(self.browser_engine, "is_bridge_connected", None)
        bridge_connected = bool(bridge_fn()) if callable(bridge_fn) else False
        has_web = (
            bridge_connected
            or self._has_healthy_browser_for_model(arch_target, arch_prov)
            or bool(arch_prov and mesh.get_active_web_account(arch_prov))
        )
        if has_web and not has_api_key:
            return "Chrome Bridge"
        return "API"

    async def _find_next_vertical_candidate(
        self, failed_target: str, has_tools: bool = False
    ) -> Optional[Tuple[str, str]]:
        """Level-2 vertical gradation: picks the next healthy model down VERTICAL_MODEL_GRADATION or Ollama."""
        low_failed = (failed_target or "").strip().lower()
        start_idx = 0
        for idx, m in enumerate(VERTICAL_MODEL_GRADATION):
            if m.lower() == low_failed:
                start_idx = idx + 1
                break

        for cand in VERTICAL_MODEL_GRADATION[start_idx:]:
            if cand.lower() == low_failed:
                continue
            _, _, has_key = self._resolve_mesh_provider_and_state(cand)
            if has_key:
                return cand, "api"
            if not has_tools and self._has_healthy_web_for_model(cand):
                return cand, "web"

        try:
            from core.drivers.ollama import is_embedding_model
            ollama_models = [m for m in (await self.ollama.list_models()) if not is_embedding_model(m)]
        except Exception:
            ollama_models = []
        if ollama_models:
            fast_alias = self.aliases.get("tier:local-fast", "")
            clean_alias = fast_alias[len("ollama/"):] if fast_alias.startswith("ollama/") else fast_alias
            chosen = clean_alias if clean_alias and clean_alias in ollama_models else ollama_models[0]
            return chosen, "ollama"
        return None

    async def _try_same_model_web_query(
        self,
        target: str,
        provider: Optional[str],
        compressed_prompt: str,
        sanitized_messages: Optional[List[Dict[str, Any]]],
        eff_inject_signature: bool,
    ) -> Optional[Tuple[str, str, str, str]]:
        """Level-1 horizontal failover to same-model Web Cookies or ready Chrome Bridge."""
        if getattr(self, "air_gapped", False):
            return None
        gemini_cookies_acc = config_healer.find_active_gemini_web_cookies_account(target)
        if gemini_cookies_acc is not None:
            from core.drivers.gemini_web_cookies import gemini_web_cookies_pool, GeminiWebCookiesError
            driver = gemini_web_cookies_pool.get_driver(
                account_id=gemini_cookies_acc.id,
                secure_1psid=getattr(gemini_cookies_acc, "secure_1psid", "") or "",
                secure_1psidts=getattr(gemini_cookies_acc, "secure_1psidts", None),
                proxy=getattr(gemini_cookies_acc, "proxy", None) or "auto",
            )
            try:
                parts: List[str] = []
                async for tok in driver.stream(
                    sanitized_messages,
                    prompt=compressed_prompt,
                    model=target,
                    air_gapped=self.air_gapped,
                ):
                    parts.append(tok)
                resp = "".join(parts)
                content = (format_badge(target, role="Gemini Web · Cookies") + resp) if eff_inject_signature else resp
                return content, "gemini-web", target, "Web Cookies"
            except GeminiWebCookiesError as e:
                logger.warning(f"[Orchestrator] Level-1 Web Cookies failover failed for '{target}': {e}")

        if self._has_healthy_browser_for_model(target, provider):
            route_prov = self._resolve_chrome_bridge_provider(target, provider)
            resp = await self.browser_engine.query(compressed_prompt, target)
            content = (format_badge(target) + resp) if eff_inject_signature else resp
            return content, route_prov, target, "Chrome Bridge"
        return None

    async def _execute_vertical_fallback_query(
        self,
        cand_model: str,
        cand_kind: str,
        compressed_prompt: str,
        sanitized_messages: Optional[List[Dict[str, Any]]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[Any],
        max_tokens: Optional[int],
        eff_req_id: str,
        eff_inject_signature: bool,
    ) -> Tuple[str, str, str, str]:
        """Executes Level-2 vertical fallback for query()."""
        if cand_kind == "api":
            cand_prov, cand_state, _ = self._resolve_mesh_provider_and_state(cand_model)
            route_prov = self._resolve_api_provider_label(cand_prov, cand_model, state=cand_state)
            resp = await self._query_api_provider(
                cand_prov,
                cand_model,
                compressed_prompt,
                messages=sanitized_messages,
                tools=tools,
                tool_choice=tool_choice,
                max_tokens=max_tokens,
                req_id=eff_req_id,
            )
            badge = format_badge(cand_model, role=f"API Pool · {cand_prov.capitalize()} (Градация)") if eff_inject_signature else ""
            return badge + resp, route_prov, cand_model, "API"
        if cand_kind == "web":
            web_res = await self._try_same_model_web_query(
                cand_model, None, compressed_prompt, sanitized_messages, eff_inject_signature
            )
            if web_res is not None:
                return web_res
            raise RuntimeError(f"Вертикальный фоллбэк на веб-сессию для '{cand_model}' не удался.")
        # ollama
        has_tools = bool(tools)
        if has_tools or (sanitized_messages and len(sanitized_messages) > 1):
            chat_msgs = sanitized_messages or [{"role": "user", "content": compressed_prompt}]
            resp = await self.ollama.send_chat(chat_msgs, model=cand_model, tools=tools, tool_choice=tool_choice)
        else:
            resp = await self.ollama.send_prompt(compressed_prompt, model=cand_model)
        badge = format_badge(cand_model, role="Local GPU (Градация)") if eff_inject_signature and not isinstance(resp, dict) else ""
        content = (badge + resp) if isinstance(resp, str) else resp
        return content, "ollama", cand_model, "Local GPU"

    async def _stream_same_model_web(
        self,
        target: str,
        provider: Optional[str],
        compressed_prompt: str,
        sanitized_messages: Optional[List[Dict[str, Any]]],
        eff_inject_signature: bool,
    ) -> AsyncGenerator[str, None]:
        """Level-1 horizontal stream failover to Web Cookies or ready Chrome Bridge."""
        gemini_cookies_acc = config_healer.find_active_gemini_web_cookies_account(target)
        if gemini_cookies_acc is not None:
            from core.drivers.gemini_web_cookies import gemini_web_cookies_pool, GeminiWebCookiesError
            driver = gemini_web_cookies_pool.get_driver(
                account_id=gemini_cookies_acc.id,
                secure_1psid=getattr(gemini_cookies_acc, "secure_1psid", "") or "",
                secure_1psidts=getattr(gemini_cookies_acc, "secure_1psidts", None),
                proxy=getattr(gemini_cookies_acc, "proxy", None) or "auto",
            )
            badge_sent = False
            try:
                async for tok in driver.stream(
                    sanitized_messages,
                    prompt=compressed_prompt,
                    model=target,
                    air_gapped=self.air_gapped,
                ):
                    if eff_inject_signature and not badge_sent:
                        badge_sent = True
                        yield format_badge(target, role="Gemini Web · Cookies")
                    yield tok
                return
            except GeminiWebCookiesError as e:
                logger.warning(f"[Orchestrator] Level-1 Web Cookies stream failover failed for '{target}': {e}")

        if self._has_healthy_browser_for_model(target, provider):
            badge_sent = False
            async for tok in self.browser_engine.query_stream(compressed_prompt, target):
                if eff_inject_signature and not badge_sent:
                    badge_sent = True
                    yield format_badge(target)
                yield tok
            return
        raise RuntimeError(f"Нет здорового веб-источника для модели '{target}'.")

    async def _stream_vertical_fallback(
        self,
        cand_model: str,
        cand_kind: str,
        compressed_prompt: str,
        sanitized_messages: Optional[List[Dict[str, Any]]],
        tools: Optional[List[Dict[str, Any]]],
        tool_choice: Optional[Any],
        max_tokens: Optional[int],
        eff_inject_signature: bool,
    ) -> AsyncGenerator[Any, None]:
        """Executes Level-2 vertical fallback for query_stream()."""
        if cand_kind == "api":
            cand_prov, _, _ = self._resolve_mesh_provider_and_state(cand_model)
            if eff_inject_signature:
                yield format_badge(cand_model, role=f"API Pool · {cand_prov.capitalize()} (Градация)")
            async for tok in self._query_api_provider_stream(
                cand_prov,
                cand_model,
                compressed_prompt,
                messages=sanitized_messages,
                tools=tools,
                tool_choice=tool_choice,
                max_tokens=max_tokens,
            ):
                yield tok
            return
        if cand_kind == "web":
            async for tok in self._stream_same_model_web(
                cand_model, None, compressed_prompt, sanitized_messages, eff_inject_signature
            ):
                yield tok
            return
        # ollama
        has_tools = bool(tools)
        badge_sent = False
        if has_tools or (sanitized_messages and len(sanitized_messages) > 1):
            chat_msgs = sanitized_messages or [{"role": "user", "content": compressed_prompt}]
            stream_gen = self.ollama.send_chat_stream(chat_msgs, model=cand_model, tools=tools, tool_choice=tool_choice)
        else:
            stream_gen = self.ollama.send_prompt_stream(compressed_prompt, model=cand_model)
        async for tok in stream_gen:
            if eff_inject_signature and not badge_sent and not isinstance(tok, dict):
                badge_sent = True
                yield format_badge(cand_model, role="Local GPU (Градация)")
            yield tok

    def _find_active_api_account_for_model(self, model_id: str):
        """Finds an active API-key account in subscriptions.yaml hosting model_id."""
        if not model_id:
            return None
        try:
            return config_healer.find_active_api_account_for_model(model_id)
        except Exception:
            return None

    def _detect_provider(self, target: str) -> Optional[str]:
        """Infers provider name from active registered accounts first, then model ID prefixes."""
        if not target:
            return None
        low = target.strip().lower()
        if low.startswith("ollama/"):
            return None

        # 1. Check explicitly configured active accounts first (prevents prefix hijacking for custom gateways)
        try:
            cfg, _ = config_healer.load_or_create()
            active_accs = [a for a in cfg.accounts if getattr(a, "status", "active") == "active"]
            for acc in active_accs:
                for m in acc.models:
                    if getattr(m, "status", "active") == "active" and m.id == target.strip():
                        return acc.provider.lower()
            for acc in active_accs:
                for m in acc.models:
                    if getattr(m, "status", "active") == "active" and m.id.lower() == low:
                        return acc.provider.lower()
        except Exception:
            pass

        # 2. Fallback heuristic prefix matching
        low_clean = low[len("models/"):] if low.startswith("models/") else low
        if low_clean.startswith(("deepseek", "deep-seek")):
            return "deepseek"
        elif low_clean.startswith(("qwen", "qwq")):
            return "qwen"
        elif low_clean.startswith("grok"):
            return "grok"
        elif low_clean.startswith(("gpt-", "o1", "o3", "chatgpt")):
            return "openai"
        elif low_clean.startswith("claude-"):
            return "anthropic"
        elif low_clean.startswith("gemini-"):
            return "gemini"
        elif "/" in low_clean and any(p in low_clean for p in ("deepseek/", "anthropic/", "openai/", "meta-llama/")):
            return "openrouter"
        elif any(g in low_clean for g in ("llama-3", "mixtral")):
            return "groq"
        return None

    def _lookup_account_meta(self, provider: str, key: str, key_state: Any = None) -> Tuple[Optional[str], Optional[str], Optional[str]]:
        """Returns (protocol, base_url, proxy) for a given provider + key from key_state or subscriptions.yaml."""
        proto = getattr(key_state, "protocol", None) if key_state else None
        base_url = getattr(key_state, "base_url", None) if key_state else None
        proxy = getattr(key_state, "proxy", None) if key_state else None
        prov = (provider or "").lower()

        if not (proto and base_url and proxy):
            try:
                cfg, _ = config_healer.load_or_create()
                acc = next((a for a in cfg.accounts if a.provider == prov and a.api_key == key), None)
                if not acc:
                    acc = next((a for a in cfg.accounts if a.api_key == key), None)
                if acc:
                    proto = proto or getattr(acc, "protocol", None)
                    base_url = base_url or getattr(acc, "base_url", None)
                    proxy = proxy or getattr(acc, "proxy", None)
            except Exception:
                pass

        preset = get_preset(prov)
        if not base_url and preset:
            base_url = preset.get("base_url")
        if not proto and preset:
            proto = preset.get("protocol")
        resolved_proto = normalize_protocol(proto, provider=prov, base_url=base_url)
        return resolved_proto, base_url, (proxy or "auto")

    def pop_tool_calls(self, req_id: str) -> Optional[List[Dict[str, Any]]]:
        """Retrieves and clears captured tool_calls for a completed non-streaming request."""
        store = getattr(self, "_req_tool_calls", None)
        if not store or not req_id:
            return None
        return store.pop(req_id, None)

    def _store_tool_calls(self, req_id: str, tool_calls: Optional[List[Dict[str, Any]]]) -> None:
        if not req_id or not tool_calls:
            return
        if not hasattr(self, "_req_tool_calls"):
            self._req_tool_calls = {}
        self._req_tool_calls[req_id] = tool_calls

    def _resolve_api_endpoint(
        self,
        provider: str,
        key: str,
        model_id: str,
        prompt: str,
        stream: bool = False,
        messages: Optional[List[Dict[str, Any]]] = None,
        key_state: Any = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        max_tokens: Optional[int] = None,
    ):
        proto, base_url, _ = self._lookup_account_meta(provider, key, key_state=key_state)
        msg_list = messages if messages else [{"role": "user", "content": prompt}]
        return build_provider_chat_request(
            protocol=proto,
            base_url=base_url,
            api_key=key,
            model_id=model_id,
            messages=msg_list,
            stream=stream,
            provider=provider,
            max_tokens=max_tokens or 4096,
            tools=tools,
            tool_choice=tool_choice,
        )

    async def _query_api_provider(
        self,
        provider: str,
        model_id: str,
        prompt: str,
        messages: Optional[List[Dict[str, Any]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        max_tokens: Optional[int] = None,
        req_id: str = "",
    ) -> str:
        """Routes prompt to official or custom cloud API via QuotaMesh with automatic failover on 429/5xx."""
        pool = mesh._pools.get(mesh._resolve_pool_name(provider) if hasattr(mesh, "_resolve_pool_name") else provider.lower(), [])
        cfg_limit = getattr(getattr(self, "config", None), "max_api_key_attempts", None)
        env_limit = os.getenv("ZCA_MAX_API_KEY_ATTEMPTS")
        if env_limit is not None:
            max_cfg_keys = max(1, int(env_limit))
        elif cfg_limit is not None:
            max_cfg_keys = max(1, int(cfg_limit))
        else:
            max_cfg_keys = max(6, len(pool))
        max_attempts = max(1, min(max_cfg_keys, len(pool)))
        last_error = None
        timeout = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)

        for _ in range(max_attempts):
            state = mesh.get_active_key_state(provider, model_id=model_id) if hasattr(mesh, "get_active_key_state") else None
            key = state.key if state else mesh.get_active_key(provider)
            if not key:
                break
            try:
                api_type, url, headers, payload = self._resolve_api_endpoint(
                    provider,
                    key,
                    model_id,
                    prompt,
                    stream=False,
                    messages=messages,
                    key_state=state,
                    tools=tools,
                    tool_choice=tool_choice,
                    max_tokens=max_tokens,
                )
                _, _, proxy_setting = self._lookup_account_meta(provider, key, key_state=state)
                client_kwargs = build_httpx_client_kwargs(proxy_setting, url, timeout)
                req_t0 = time.time()
                async with httpx.AsyncClient(**client_kwargs) as client:
                    resp = await client.post(url, headers=headers, json=payload)

                    if resp.status_code == 200:
                        data = resp.json()
                        tokens_used = self._extract_total_tokens(data)
                        mesh.record_success(
                            provider,
                            key,
                            latency_ms=(time.time() - req_t0) * 1000.0,
                            model=model_id,
                            tokens=tokens_used or None,
                        )
                        if api_type == "openai_compatible":
                            msg = data["choices"][0]["message"]
                            if msg.get("tool_calls"):
                                self._store_tool_calls(req_id, msg["tool_calls"])
                            content = msg.get("content") or msg.get("reasoning_content") or ""
                            return content
                        elif api_type == "anthropic":
                            blocks = data.get("content", [])
                            tcs = []
                            for b in blocks:
                                if b.get("type") == "tool_use":
                                    tcs.append({
                                        "id": b.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                                        "type": "function",
                                        "function": {
                                            "name": b.get("name") or "tool",
                                            "arguments": json.dumps(b.get("input") or {}, ensure_ascii=False),
                                        },
                                    })
                            if tcs:
                                self._store_tool_calls(req_id, tcs)
                            return "".join(b.get("text", "") for b in blocks if b.get("type") == "text")
                        elif api_type == "gemini":
                            candidates = data.get("candidates") or []
                            parts = (candidates[0].get("content") or {}).get("parts", []) if candidates else []
                            tcs = []
                            for p in parts:
                                if isinstance(p, dict) and isinstance(p.get("functionCall"), dict):
                                    fc = p["functionCall"]
                                    call_id = f"call_{uuid.uuid4().hex[:8]}"
                                    thought_sig = p.get("thoughtSignature") or p.get("thought_signature")
                                    if thought_sig:
                                        remember_gemini_thought_signature(call_id, thought_sig)
                                    tcs.append({
                                        "id": call_id,
                                        "type": "function",
                                        "function": {
                                            "name": fc.get("name") or "tool",
                                            "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                                        },
                                    })
                            if tcs:
                                self._store_tool_calls(req_id, tcs)
                            return "".join(p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p)
                    elif resp.status_code in (400, 429, 500, 502, 503, 504):
                        mesh.record_failure(
                            provider,
                            key,
                            resp.status_code,
                            model=model_id,
                            response_text=resp.text,
                            headers=dict(resp.headers),
                        )
                        last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
                        if resp.status_code == 429 and state is not None and hasattr(state, "zero_quota_models"):
                            if model_id.strip().lower() in getattr(state, "zero_quota_models", set()):
                                # Cache 0/0 Free Tier across sibling keys in this pool to avoid 6x wasted retries
                                for sib in pool:
                                    if hasattr(sib, "mark_zero_quota"):
                                        sib.mark_zero_quota(model_id, detail="0/0 Free Tier (cached across pool)")
                                logger.warning(f"[Orchestrator] {provider}/{model_id} returned 0/0 Free Tier; skipping remaining API keys.")
                                break
                        logger.warning(f"[Orchestrator] Key failure for {provider}/{model_id} ({resp.status_code}). Failing over...")
                        continue
                    else:
                        mesh.record_failure(
                            provider,
                            key,
                            resp.status_code,
                            model=model_id,
                            response_text=resp.text,
                            headers=dict(resp.headers),
                        )
                        raise RuntimeError(f"Provider {provider} ({api_type}) API error ({resp.status_code}): {resp.text[:300]}")
            except httpx.RequestError as e:
                err_detail = str(e) or type(e).__name__
                mesh.record_failure(provider, key, 500, model=model_id)
                last_error = err_detail
                logger.warning(f"[Orchestrator] Network error calling {provider} API: {err_detail}. Retrying next key...")
                continue

        if last_error is None:
            raise RuntimeError(
                f"Все API-ключи для провайдера '{provider}' и модели '{model_id}' временно в кулдауне по лимиту квоты (HTTP 429). "
                f"Подождите восстановления или выберите другую модель."
            )
        raise RuntimeError(f"Все API-ключи для провайдера '{provider}' исчерпали квоту или недоступны: {last_error}")

    async def _query_api_provider_stream(
        self,
        provider: str,
        model_id: str,
        prompt: str,
        messages: Optional[List[Dict[str, Any]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        max_tokens: Optional[int] = None,
    ) -> AsyncGenerator[Any, None]:
        """Streams response from cloud API provider (openai_compatible, anthropic, gemini) with key failover."""
        pool = mesh._pools.get(mesh._resolve_pool_name(provider) if hasattr(mesh, "_resolve_pool_name") else provider.lower(), [])
        cfg_limit = getattr(getattr(self, "config", None), "max_api_key_attempts", None)
        env_limit = os.getenv("ZCA_MAX_API_KEY_ATTEMPTS")
        if env_limit is not None:
            max_cfg_keys = max(1, int(env_limit))
        elif cfg_limit is not None:
            max_cfg_keys = max(1, int(cfg_limit))
        else:
            max_cfg_keys = max(6, len(pool))
        max_attempts = max(1, min(max_cfg_keys, len(pool)))
        last_error = None
        timeout = httpx.Timeout(connect=10.0, read=300.0, write=30.0, pool=10.0)

        for _ in range(max_attempts):
            state = mesh.get_active_key_state(provider, model_id=model_id) if hasattr(mesh, "get_active_key_state") else None
            key = state.key if state else mesh.get_active_key(provider)
            if not key:
                break
            try:
                api_type, url, headers, payload = self._resolve_api_endpoint(
                    provider,
                    key,
                    model_id,
                    prompt,
                    stream=True,
                    messages=messages,
                    key_state=state,
                    tools=tools,
                    tool_choice=tool_choice,
                    max_tokens=max_tokens,
                )
                _, _, proxy_setting = self._lookup_account_meta(provider, key, key_state=state)
                client_kwargs = build_httpx_client_kwargs(proxy_setting, url, timeout)
                req_t0 = time.time()
                async with httpx.AsyncClient(**client_kwargs) as client:
                    async with client.stream("POST", url, headers=headers, json=payload) as response:
                        if response.status_code in (429, 500, 502, 503, 504):
                            err_body = (await response.aread()).decode("utf-8", errors="ignore")
                            mesh.record_failure(
                                provider,
                                key,
                                response.status_code,
                                model=model_id,
                                response_text=err_body,
                                headers=dict(response.headers),
                            )
                            last_error = f"HTTP {response.status_code}: {err_body[:200]}"
                            continue
                        elif response.status_code != 200:
                            body = await response.aread()
                            err_body = body.decode("utf-8", errors="ignore")
                            mesh.record_failure(
                                provider,
                                key,
                                response.status_code,
                                model=model_id,
                                response_text=err_body,
                                headers=dict(response.headers),
                            )
                            raise RuntimeError(f"Provider {provider} ({api_type}) stream error ({response.status_code}): {err_body[:300]}")

                        mesh.record_success(provider, key, latency_ms=(time.time() - req_t0) * 1000.0, model=model_id)
                        if api_type == "openai_compatible":
                            deferred_empty_args: Dict[int, bool] = {}
                            saw_nonempty_args: set = set()
                            async for line in response.aiter_lines():
                                line = line.strip()
                                if line.startswith("data: ") and line != "data: [DONE]":
                                    try:
                                        chunk_data = json.loads(line[6:])
                                        choices = chunk_data.get("choices", [])
                                        if choices:
                                            delta = choices[0].get("delta", {})
                                            raw_tcs = delta.get("tool_calls")
                                            if isinstance(raw_tcs, list) and raw_tcs:
                                                norm_tcs = []
                                                for idx, tc in enumerate(raw_tcs):
                                                    if not isinstance(tc, dict):
                                                        continue
                                                    tc_copy = dict(tc)
                                                    tc_idx = tc_copy.setdefault("index", idx)
                                                    fn = tc_copy.get("function")
                                                    if isinstance(fn, dict):
                                                        fn_copy = dict(fn)
                                                        raw_args = fn_copy.get("arguments")
                                                        if raw_args == "{}" and (tc_copy.get("id") or fn_copy.get("name")) and tc_idx not in saw_nonempty_args:
                                                            fn_copy["arguments"] = ""
                                                            deferred_empty_args[tc_idx] = True
                                                        elif isinstance(raw_args, str) and raw_args:
                                                            saw_nonempty_args.add(tc_idx)
                                                            deferred_empty_args.pop(tc_idx, None)
                                                        tc_copy["function"] = fn_copy
                                                    norm_tcs.append(tc_copy)
                                                if norm_tcs:
                                                    yield {"__zca_tool_calls__": norm_tcs}
                                            content = delta.get("content") or delta.get("reasoning_content")
                                            if content:
                                                yield content
                                    except Exception:
                                        pass
                            if deferred_empty_args:
                                yield {
                                    "__zca_tool_calls__": [
                                        {"index": tc_idx, "function": {"arguments": "{}"}}
                                        for tc_idx in sorted(deferred_empty_args)
                                    ]
                                }
                        elif api_type == "anthropic":
                            tool_blocks: Dict[int, int] = {}
                            pending_start_inputs: Dict[int, Dict[str, Any]] = {}
                            saw_json_delta: set = set()
                            tc_next_index = 0
                            async for line in response.aiter_lines():
                                line = line.strip()
                                if line.startswith("data: "):
                                    try:
                                        chunk_data = json.loads(line[6:])
                                        ev_type = chunk_data.get("type")
                                        if ev_type == "content_block_start":
                                            cb = chunk_data.get("content_block") or {}
                                            if cb.get("type") == "tool_use":
                                                b_idx = int(chunk_data.get("index", 0))
                                                tc_idx = tc_next_index
                                                tc_next_index += 1
                                                tool_blocks[b_idx] = tc_idx
                                                cb_input = cb.get("input")
                                                if isinstance(cb_input, dict) and cb_input:
                                                    pending_start_inputs[b_idx] = cb_input
                                                yield {
                                                    "__zca_tool_calls__": [{
                                                        "index": tc_idx,
                                                        "id": cb.get("id") or f"call_{uuid.uuid4().hex[:8]}",
                                                        "type": "function",
                                                        "function": {
                                                            "name": cb.get("name") or "tool",
                                                            "arguments": "",
                                                        },
                                                    }]
                                                }
                                        elif ev_type == "content_block_delta":
                                            delta = chunk_data.get("delta", {})
                                            if delta.get("type") == "text_delta":
                                                txt = delta.get("text", "")
                                                if txt:
                                                    yield txt
                                            elif delta.get("type") == "input_json_delta":
                                                b_idx = int(chunk_data.get("index", 0))
                                                tc_idx = tool_blocks.get(b_idx, 0)
                                                saw_json_delta.add(b_idx)
                                                part_json = delta.get("partial_json", "")
                                                if part_json:
                                                    yield {
                                                        "__zca_tool_calls__": [{
                                                            "index": tc_idx,
                                                            "function": {"arguments": part_json},
                                                        }]
                                                    }
                                        elif ev_type == "content_block_stop":
                                            b_idx = int(chunk_data.get("index", 0))
                                            if b_idx in pending_start_inputs and b_idx not in saw_json_delta:
                                                fallback_input = pending_start_inputs.pop(b_idx)
                                                yield {
                                                    "__zca_tool_calls__": [{
                                                        "index": tool_blocks.get(b_idx, 0),
                                                        "function": {
                                                            "arguments": json.dumps(fallback_input, ensure_ascii=False)
                                                        },
                                                    }]
                                                }
                                            else:
                                                pending_start_inputs.pop(b_idx, None)
                                        elif ev_type == "error":
                                            err_obj = chunk_data.get("error", {})
                                            raise RuntimeError(err_obj.get("message") or str(chunk_data))
                                    except RuntimeError:
                                        raise
                                    except Exception:
                                        pass
                            for b_idx, fallback_input in list(pending_start_inputs.items()):
                                if b_idx not in saw_json_delta:
                                    yield {
                                        "__zca_tool_calls__": [{
                                            "index": tool_blocks.get(b_idx, 0),
                                            "function": {
                                                "arguments": json.dumps(fallback_input, ensure_ascii=False)
                                            },
                                        }]
                                    }
                        elif api_type == "gemini":
                            gemini_fc_index = 0
                            async for line in response.aiter_lines():
                                line = line.strip()
                                if not line or line == "data: [DONE]":
                                    continue
                                raw_json = line[6:].strip() if line.startswith("data:") else line
                                if not raw_json.startswith("{"):
                                    continue
                                try:
                                    chunk_data = json.loads(raw_json)
                                    candidates = chunk_data.get("candidates") or []
                                    if candidates:
                                        parts = (candidates[0].get("content") or {}).get("parts", [])
                                        fc_items = []
                                        text_fragments = []
                                        for p in parts:
                                            if not isinstance(p, dict):
                                                continue
                                            if isinstance(p.get("functionCall"), dict):
                                                fc = p["functionCall"]
                                                call_id = f"call_{uuid.uuid4().hex[:8]}"
                                                thought_sig = p.get("thoughtSignature") or p.get("thought_signature")
                                                if thought_sig:
                                                    remember_gemini_thought_signature(call_id, thought_sig)
                                                fc_items.append({
                                                    "index": gemini_fc_index,
                                                    "id": call_id,
                                                    "type": "function",
                                                    "function": {
                                                        "name": fc.get("name") or "tool",
                                                        "arguments": json.dumps(fc.get("args") or {}, ensure_ascii=False),
                                                    },
                                                })
                                                gemini_fc_index += 1
                                            elif "text" in p and p.get("text"):
                                                text_fragments.append(str(p["text"]))
                                        if fc_items:
                                            yield {"__zca_tool_calls__": fc_items}
                                        txt = "".join(text_fragments)
                                        if txt:
                                            yield txt
                                except Exception:
                                    pass
                        return
            except httpx.RequestError as e:
                err_detail = str(e) or type(e).__name__
                mesh.record_failure(provider, key, 500, model=model_id)
                last_error = err_detail
                logger.warning(f"[Orchestrator] Network error streaming {provider} API: {err_detail}. Retrying next key...")
                continue

        if last_error is None:
            raise RuntimeError(
                f"Все API-ключи для провайдера '{provider}' и модели '{model_id}' временно в кулдауне по лимиту квоты (HTTP 429). "
                f"Подождите восстановления или выберите другую модель."
            )
        raise RuntimeError(f"Все API-ключи для провайдера '{provider}' исчерпали квоту или недоступны: {last_error}")

    async def discover_models(self, force: bool = False, include_inactive: bool = False) -> List[ModelCard]:
        """
        Discovers models from Ollama, Cloud API accounts, Web Drivers, and registers dynamic aliases.
        Uses ModelRegistry for filtering only currently connected models,
        and auto-syncs newly discovered models into config_healer.
        """
        # Check and update aliases dynamically if ollama has coder models
        try:
            from core.drivers.ollama import is_embedding_model
            raw_ollama = await self.ollama.list_models()
            ollama_models = [m for m in raw_ollama if not is_embedding_model(m)]
            for m in ollama_models:
                if "qwen2.5-coder:14b" in m:
                    self.aliases["tier:local-fast"] = f"ollama/{m}"
                elif "qwen2.5-coder" in m and "tier:local-fast" not in self.aliases:
                    self.aliases["tier:local-fast"] = f"ollama/{m}"

            # Auto-sync discovered models to subscriptions (chat/code only; embeddings stay out of chat pool)
            if len(ollama_models) > 0:
                config_healer.sync_discovered_models("ollama", ollama_models)
        except Exception as e:
            logger.debug(f"[Orchestrator] Ollama discovery error: {e}")

        # Check remote models discovery for active API accounts permitted by ExecutionPolicy (15-60m TTL, single-flight)
        from core.config import is_provider_enabled_by_policy
        eff_policy = getattr(config, "execution", None)
        cloud_ttl_s = float(os.getenv("ZCA_CLOUD_DISCOVERY_TTL_S", "1800"))
        now_disc = time.time()
        should_probe_remote = force or (now_disc - getattr(self, "_last_discovery", 0.0)) >= cloud_ttl_s
        if should_probe_remote:
            disc_lock = getattr(self, "_discovery_lock", None)
            if disc_lock is None:
                disc_lock = asyncio.Lock()
                self._discovery_lock = disc_lock
            async with disc_lock:
                if force or (time.time() - getattr(self, "_last_discovery", 0.0)) >= cloud_ttl_s:
                    try:
                        cfg, _ = config_healer.load_or_create()
                        probe_targets = []
                        for acc in cfg.accounts:
                            if acc.auth_type != "api_key" or acc.status != "active" or not acc.api_key:
                                continue
                            if getattr(acc, "enabled", True) is False:
                                continue
                            b_url = acc.base_url
                            if not b_url:
                                preset = get_preset(acc.provider)
                                if preset:
                                    b_url = preset.get("base_url")
                            acc_proto = normalize_protocol(getattr(acc, "protocol", None), provider=acc.provider, base_url=b_url)
                            allowed, _ = is_provider_enabled_by_policy(
                                provider=acc.provider,
                                auth_type=acc.auth_type,
                                protocol=acc_proto,
                                base_url=b_url,
                                policy=eff_policy,
                                account_enabled=getattr(acc, "enabled", True),
                            )
                            if not allowed:
                                continue
                            acc_proxy = getattr(acc, "proxy", "auto") or "auto"
                            if b_url or acc_proto in ("anthropic", "gemini"):
                                effective_url = b_url or normalize_base_url(None, protocol=acc_proto, provider=acc.provider)
                                probe_targets.append((acc, acc_proto, acc_proxy, effective_url))

                        if probe_targets:
                            results = await asyncio.gather(
                                *[
                                    discover_remote_models(
                                        effective_url,
                                        acc.api_key,
                                        protocol=acc_proto,
                                        proxy=acc_proxy,
                                        provider=acc.provider,
                                    )
                                    for acc, acc_proto, acc_proxy, effective_url in probe_targets
                                ],
                                return_exceptions=True,
                            )
                            for (acc, acc_proto, _, effective_url), discovered in zip(probe_targets, results):
                                if isinstance(discovered, Exception) or not discovered:
                                    continue
                                if is_google_provider_context(acc_proto, acc.provider, effective_url):
                                    discovered = filter_google_models(discovered)
                                if discovered:
                                    config_healer.sync_discovered_models(acc.provider, discovered, account_id=acc.id)
                        self._last_discovery = time.time()
                    except Exception as disc_err:
                        logger.debug(f"[Orchestrator] Remote API model discovery warning: {disc_err}")

        # Fetch models filtered by live provider connectivity
        cards = await model_registry.get_models(
            include_inactive=include_inactive,
            ollama_driver=self.ollama,
            browser_engine=self.browser_engine,
            aliases=self.aliases,
            force_refresh=force,
            mesh=mesh
        )

        self._cached_models = cards
        return cards

    def _resolve_api_provider_label(self, provider: str, model_id: str, state: Any = None) -> str:
        """Returns concrete account ID (e.g. 'anthropic-1') or provider name for live telemetry."""
        if state and getattr(state, "account_id", None) and state.account_id != getattr(state, "key", None):
            return str(state.account_id)
        acc = self._find_active_api_account_for_model(model_id)
        if acc and getattr(acc, "id", None):
            return str(acc.id)
        return (provider or "api").lower()

    @staticmethod
    def _resolve_chrome_bridge_provider(target: str, provider_hint: Optional[str] = None) -> str:
        """Normalizes browser/Chrome Bridge provider name (e.g. 'gemini' -> 'google')."""
        p = (provider_hint or "").strip().lower()
        low = (target or "").strip().lower()
        if p in ("aistudio-web", "aistudio", "aistudio_web"):
            return "gemini-web"
        if p == "gemini" or (not p and "gemini" in low):
            return "google"
        if p:
            return p
        if low == "mock-test":
            return "mock"
        if low.startswith(("gpt-", "chatgpt", "o1", "o3")):
            return "openai"
        if low.startswith("claude"):
            return "anthropic"
        if low.startswith("deepseek"):
            return "deepseek"
        if low.startswith("qwen"):
            return "qwen"
        if low.startswith("grok"):
            return "grok"
        return "browser"

    def _sanitize_messages_list(
        self,
        messages: Optional[List[Dict[str, Any]]],
        req_id: str,
        vault: Optional[Any],
    ) -> Optional[List[Dict[str, Any]]]:
        """Sanitizes full multi-turn messages (including multipart blocks & tool metadata) via shared SessionVault."""
        if not messages:
            return None
        cleaned: List[Dict[str, Any]] = []
        active_vault = vault
        for m in messages:
            if not isinstance(m, dict):
                continue
            item: Dict[str, Any] = {"role": str(m.get("role") or "user")}
            raw_content = m.get("content")
            if isinstance(raw_content, str):
                if self.dlp_enabled:
                    san_c, active_vault = shield.sanitize(raw_content, req_id=req_id, vault=active_vault)
                    item["content"] = san_c
                else:
                    item["content"] = raw_content
            elif isinstance(raw_content, list):
                new_parts: List[Any] = []
                for p in raw_content:
                    if isinstance(p, dict) and isinstance(p.get("text"), str) and self.dlp_enabled:
                        san_t, active_vault = shield.sanitize(p["text"], req_id=req_id, vault=active_vault)
                        p_copy = dict(p)
                        p_copy["text"] = san_t
                        new_parts.append(p_copy)
                    else:
                        new_parts.append(p)
                item["content"] = new_parts
            elif raw_content is not None:
                val_str = str(raw_content)
                if self.dlp_enabled:
                    san_c, active_vault = shield.sanitize(val_str, req_id=req_id, vault=active_vault)
                    item["content"] = san_c
                else:
                    item["content"] = val_str
            else:
                item["content"] = None

            if m.get("name"):
                item["name"] = m["name"]
            if m.get("tool_calls"):
                item["tool_calls"] = m["tool_calls"]
            if m.get("tool_call_id"):
                item["tool_call_id"] = m["tool_call_id"]
            cleaned.append(item)
        return cleaned

    @staticmethod
    async def _invoke_supported(fn, *args, **kwargs):
        """Calls async fn passing only keyword args accepted by its signature (safe for test mocks)."""
        import inspect
        try:
            sig = inspect.signature(fn)
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values())
            filtered_kw = kwargs if has_varkw else {k: v for k, v in kwargs.items() if k in sig.parameters}
        except Exception:
            filtered_kw = {}
        return await fn(*args, **filtered_kw)

    async def query(
        self,
        prompt: str,
        model_id: str,
        req_id: str = "",
        inject_signature: bool = True,
        messages: Optional[List[Dict[str, Any]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        max_tokens: Optional[int] = None,
        channel: Optional[str] = None,
        system_instructions: Optional[str] = None,
        structured_output: bool = False,
        thinking_level: Optional[str] = None,
        fallback_models: Optional[List[str]] = None,
        role_tag: Optional[str] = None,
    ) -> str:
        """Routes non-streaming query to target provider or cascade pipeline with metric and activity logging."""
        assert_model_not_blocked(model_id)
        start_time = time.time()
        eff_req_id = req_id or f"orch-{uuid.uuid4().hex[:8]}"
        eff_role_tag = normalize_role_tag(role_tag, stage=req_id or "orchestrator.query")
        if not activity_tracker.is_request_active(eff_req_id):
            activity_tracker.log_event(
                req_id=eff_req_id,
                status="started",
                source="API",
                action="orchestrator.query",
                requested_model=model_id,
                role_tag=eff_role_tag,
            )

        # 1. DLP Sanitization (Security Shield)
        if self.dlp_enabled:
            sanitized_prompt, vault = shield.sanitize(prompt, req_id=req_id)
            sanitized_messages = self._sanitize_messages_list(messages, req_id=req_id, vault=vault)
            if req_id and len(vault) > 0:
                analytics.record_event(req_id, "dlp_sanitized", model_id, f"Masked {len(vault)} sensitive patterns", vault.summary())
        else:
            sanitized_prompt = prompt
            vault = None
            sanitized_messages = self._sanitize_messages_list(messages, req_id=req_id, vault=None)

        # 2. L1/L2 Compression
        if self.compression_enabled:
            compressed_prompt, orig_p_tokens, p_tokens = compressor.compress_text(sanitized_prompt)
            if req_id and orig_p_tokens > p_tokens:
                analytics.record_event(req_id, "bpe_compressed", model_id, f"Compressed tokens: {orig_p_tokens} -> {p_tokens} (saved {orig_p_tokens - p_tokens})")
        else:
            compressed_prompt = sanitized_prompt
            orig_p_tokens = len(prompt) // 4
            p_tokens = orig_p_tokens

        # 2b. Optional Prompt Translation (strictly behind config.prompt_translation.enabled=false flag)
        translation_meta: Optional[Dict[str, Any]] = None
        pt_cfg = getattr(config, "prompt_translation", None)
        if pt_cfg is not None and bool(getattr(pt_cfg, "enabled", False)):
            from core.prompt_translator import maybe_translate_prompt

            async def _translate_via_local(protected_txt: str) -> str:
                ol_drv = getattr(self, "ollama", None)
                pt_model = getattr(pt_cfg, "model", None) or "qwen2.5-coder:14b"
                if ol_drv is not None and hasattr(ol_drv, "send_prompt"):
                    sys_tr = (
                        "Translate Russian prose into clear, concise English engineering instructions. "
                        "Keep ALL placeholders like __ZCA_PROT_0001__ verbatim without altering or removing any of them."
                    )
                    return await ol_drv.send_prompt(
                        protected_txt,
                        model=pt_model,
                        system_prompt=sys_tr,
                        stage="prompt_translation",
                    )
                return ""

            pt_res = await maybe_translate_prompt(
                compressed_prompt,
                cfg=pt_cfg,
                translator_fn=_translate_via_local,
            )
            if pt_res.translated:
                compressed_prompt = pt_res.text
                translation_meta = {
                    "translated": True,
                    "original_chars": len(pt_res.original_text),
                    "translated_chars": len(pt_res.text),
                    "protected_count": pt_res.protected_count,
                    "original_preview": pt_res.original_text[:300],
                }
                analytics.record_event(
                    req_id or eff_req_id,
                    "prompt_translated",
                    model_id,
                    f"Translated prompt {len(pt_res.original_text)} -> {len(pt_res.text)} chars (protected={pt_res.protected_count})",
                )

        # Target resolution based on operational mode (bypass cascade when tools are supplied)
        has_tools = bool(tools) or tool_choice is not None
        eff_inject_signature = inject_signature and not has_tools
        target = self._resolve_target_for_mode(model_id, has_tools=has_tools)

        route_prov = None
        route_model = target
        route_chan = None
        route_contour: Optional[str] = None
        selection_reason: Optional[str] = None
        fallback_reason: Optional[str] = None
        downgraded = False

        try:
            activity_tracker.log_event(
                req_id=eff_req_id, status="started", requested_model=model_id,
                stage="privacy", stage_state="active", role_tag=eff_role_tag,
            )
            # Air-Gapped Enforcement
            if self.air_gapped:
                ollama_active = await self.ollama.list_models()
                is_local = target.startswith("ollama/") or (target in ollama_active) or target == "mock-test"
                if not is_local:
                    err_msg = f"[Air-Gap Policy] Внешний сетевой вызов заблокирован для модели '{target}'. Разрешены только локальные модели (Ollama)."
                    logger.warning(err_msg)
                    if req_id:
                        analytics.record_event(req_id, "air_gap_blocked", target, err_msg)
                    raise RuntimeError(err_msg)

            # Provider API via QuotaMesh check (including google/gemini & openai/chatgpt aliases)
            provider, key_state, has_mesh_key = self._resolve_mesh_provider_and_state(target)
            if not has_mesh_key and hasattr(mesh, "is_model_zero_quota_everywhere") and mesh.is_model_zero_quota_everywhere(target):
                raise RuntimeError(
                    f"Модель '{target}' недоступна на текущем тарифе: 0/0 Free Tier. "
                    f"Включите биллинг или сбросьте статус квот в разделе «Модели и пул»."
                )

            # 3. Cascade 'Architect' Mode (only when no IDE tools/tool_choice supplied)
            if target == "cascade:architect" and not has_tools:
                route_prov, route_model, route_chan = "cascade", "cascade:architect", self._resolve_cascade_channel()
                route_contour = "google:gemini-web" if route_chan == "Chrome Bridge" else "google:api"
                activity_tracker.log_event(
                    req_id=eff_req_id, status="started", requested_model=model_id,
                    actual_model=route_model, provider=route_prov, channel=route_chan,
                    contour=route_contour, role_tag=eff_role_tag,
                )
                if req_id:
                    analytics.record_event(req_id, "cascade_start", target, "Executing 2-Step Architect Cascade")
                content = await self._run_cascade_architect(compressed_prompt, req_id=req_id, inject_signature=eff_inject_signature)
                routed = "cascade:architect"
            # 4. Official or Custom Cloud Provider API (OpenAI / Anthropic / Gemini) via QuotaMesh
            elif has_mesh_key:
                route_prov = self._resolve_api_provider_label(provider, target, state=key_state)
                route_model = target
                route_chan = "API"
                route_contour = resolve_contour(provider=provider, channel="API", auth_type="api_key", account_id=route_prov)
                activity_tracker.log_event(
                    req_id=eff_req_id, status="started", requested_model=model_id,
                    actual_model=route_model, provider=route_prov, channel=route_chan,
                    contour=route_contour, role_tag=eff_role_tag,
                )
                if req_id:
                    analytics.record_event(req_id, "api_mesh_routing", target, f"Routing via {provider} API pool")
                try:
                    resp = await self._query_api_provider(
                        provider,
                        target,
                        compressed_prompt,
                        messages=sanitized_messages,
                        tools=tools,
                        tool_choice=tool_choice,
                        max_tokens=max_tokens,
                        req_id=eff_req_id,
                    )
                    if eff_inject_signature:
                        badge = format_badge(target, role=f"API Pool · {provider.capitalize()}")
                        content = badge + resp
                    else:
                        content = resp
                    routed = target
                    selection_reason = f"Штатный выбор API-пула ({route_prov}) для '{target}'"
                except Exception as api_err:
                    # Level 1 (Horizontal): try same model via Web Cookies / Chrome Bridge if no tools
                    web_res = None
                    web_err_msg = None
                    if not has_tools and self._has_healthy_web_for_model(target, provider):
                        try:
                            web_res = await self._try_same_model_web_query(
                                target, provider, compressed_prompt, sanitized_messages, eff_inject_signature
                            )
                        except Exception as web_err:
                            web_err_msg = str(web_err)
                            logger.warning(f"[Orchestrator] Level-1 Web failover error for '{target}': {web_err}")
                    if web_res is not None:
                        content, route_prov, route_model, route_chan = web_res
                        route_contour = resolve_contour(provider=route_prov, channel=route_chan)
                        routed = route_model
                        fallback_reason = f"API '{target}' ({provider}) отказал ({api_err}) -> горизонтальный фоллбэк на {route_chan}"
                        selection_reason = fallback_reason
                    elif self._is_auto_routing_mode():
                        # Level 2 (Vertical): step down VERTICAL_MODEL_GRADATION -> Ollama
                        next_cand = await self._find_next_vertical_candidate(target, has_tools=has_tools)
                        if next_cand is None:
                            raise api_err
                        cand_model, cand_kind = next_cand
                        fallback_reason = (
                            f"API '{target}' отказал ({api_err})"
                            + (f"; Web-фоллбэк: {web_err_msg}" if web_err_msg else "")
                            + f" -> вертикальный переход на '{cand_model}' ({cand_kind})"
                        )
                        selection_reason = fallback_reason
                        downgraded = True
                        logger.warning(f"[Orchestrator] {fallback_reason}")
                        content, route_prov, route_model, route_chan = await self._execute_vertical_fallback_query(
                            cand_model, cand_kind, compressed_prompt, sanitized_messages,
                            tools, tool_choice, max_tokens, eff_req_id, eff_inject_signature,
                        )
                        route_contour = resolve_contour(provider=route_prov, channel=route_chan)
                        routed = route_model
                    else:
                        raise api_err
            # 5. Ollama Local Model (uses native /api/chat when messages or tools are provided)
            elif is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=config.execution)[0] and (
                target.startswith("ollama/") or (target in await self.ollama.list_models())
            ):
                _ol_prof = str(getattr(getattr(getattr(config, "execution", None), "profile", None), "value", getattr(getattr(config, "execution", None), "profile", "web_only"))).lower()
                if _ol_prof != "web_only" and getattr(getattr(config, "policies", None), "auto_launch_ollama", False):
                    try:
                        if not await self.ollama.is_authenticated():
                            from core.ollama_launcher import ollama_launcher
                            await ollama_launcher.ensure_running(base_url=self.ollama.base_url)
                    except Exception:
                        pass
                clean_ollama = target[len("ollama/"):] if target.startswith("ollama/") else target
                route_prov, route_model, route_chan, route_contour = "ollama", clean_ollama, "Local GPU", "local:ollama"
                activity_tracker.log_event(
                    req_id=eff_req_id, status="started", requested_model=model_id,
                    actual_model=route_model, provider=route_prov, channel=route_chan,
                    contour=route_contour, role_tag=eff_role_tag,
                )
                try:
                    if has_tools or (sanitized_messages and len(sanitized_messages) > 1):
                        chat_msgs = sanitized_messages or [{"role": "user", "content": compressed_prompt}]
                        resp, ol_tcs = await self._invoke_supported(
                            self.ollama.send_chat,
                            chat_msgs,
                            model=target,
                            tools=tools,
                            tool_choice=tool_choice,
                            stage=req_id or "local_gpu_chat",
                            role_tag=eff_role_tag,
                        )
                        if ol_tcs:
                            self._store_tool_calls(eff_req_id, ol_tcs)
                    else:
                        resp = await self._invoke_supported(
                            self.ollama.send_prompt,
                            compressed_prompt,
                            model=target,
                            stage=req_id or "local_gpu",
                            role_tag=eff_role_tag,
                        )
                except Exception as e:
                    logger.error(f"[Orchestrator] Ollama error for '{target}': {e}")
                    raise RuntimeError(f"Ошибка локальной модели Ollama '{target}': {e}") from e
                if eff_inject_signature:
                    badge = format_badge(target, role="Local GPU")
                    content = badge + resp
                else:
                    content = resp
                routed = target
            # 6. Gemini Web (Cookies) HTTP-replay driver (stateless, lock-serialized)
            elif (gemini_cookies_acc := config_healer.find_active_gemini_web_cookies_account(target)) is not None:
                if has_tools:
                    raise RuntimeError(
                        f"Запрос с tools для модели '{target}' не может быть выполнен через Gemini Web (Cookies): "
                        f"подключите API-провайдер в QuotaMesh или локальную модель Ollama с поддержкой tools."
                    )
                from core.drivers.gemini_web_cookies import gemini_web_cookies_pool, GeminiWebCookiesError
                route_prov, route_model, route_chan, route_contour = "gemini-web", target, "Web Cookies", "google:gemini-web"
                activity_tracker.log_event(
                    req_id=eff_req_id, status="started", requested_model=model_id,
                    actual_model=route_model, provider=route_prov, channel=route_chan,
                    contour=route_contour, role_tag=eff_role_tag,
                )
                driver = gemini_web_cookies_pool.get_driver(
                    account_id=gemini_cookies_acc.id,
                    secure_1psid=getattr(gemini_cookies_acc, "secure_1psid", "") or "",
                    secure_1psidts=getattr(gemini_cookies_acc, "secure_1psidts", None),
                    proxy=getattr(gemini_cookies_acc, "proxy", None) or "auto",
                )
                try:
                    parts: List[str] = []
                    async for tok in driver.stream(
                        sanitized_messages,
                        prompt=compressed_prompt,
                        model=target,
                        air_gapped=self.air_gapped,
                    ):
                        parts.append(tok)
                    resp = "".join(parts)
                except GeminiWebCookiesError as e:
                    raise RuntimeError(f"[{e.code}] {e}") from e
                content = (format_badge(target, role="Gemini Web · Cookies") + resp) if eff_inject_signature else resp
                routed = target
            # 7. Browser Session Engine / Chrome Bridge (strictly rejects tool-calling fallback to Standby/Demo)
            else:
                cooldown_prov = self._has_any_registered_pool(target, provider)
                if cooldown_prov:
                    if not has_tools and self._has_healthy_browser_for_model(target, provider):
                        route_prov = self._resolve_chrome_bridge_provider(target, provider)
                        route_model, route_chan = target, "Chrome Bridge"
                        route_contour = resolve_contour(provider=route_prov, channel=route_chan)
                        activity_tracker.log_event(
                            req_id=eff_req_id, status="started", requested_model=model_id,
                            actual_model=route_model, provider=route_prov, channel=route_chan,
                            contour=route_contour, role_tag=eff_role_tag,
                        )
                        resp = await self._invoke_supported(
                            self.browser_engine.query,
                            compressed_prompt,
                            target,
                            stage=req_id or "cdp",
                            role_tag=eff_role_tag,
                        )
                        content = (format_badge(target) + resp) if eff_inject_signature else resp
                        routed = target
                    elif self._is_auto_routing_mode():
                        next_cand = await self._find_next_vertical_candidate(target, has_tools=has_tools)
                        if next_cand is not None:
                            cand_model, cand_kind = next_cand
                            logger.warning(f"[Orchestrator] Level-2 vertical gradation (pool cooldown): {target} -> {cand_model} ({cand_kind})")
                            content, route_prov, route_model, route_chan = await self._execute_vertical_fallback_query(
                                cand_model, cand_kind, compressed_prompt, sanitized_messages,
                                tools, tool_choice, max_tokens, eff_req_id, eff_inject_signature,
                            )
                            route_contour = resolve_contour(provider=route_prov, channel=route_chan)
                            routed = route_model
                        else:
                            raise RuntimeError(
                                f"Все API-ключи провайдера '{cooldown_prov}' для модели '{target}' временно в кулдауне по лимиту квоты (HTTP 429). "
                                f"Подождите восстановления или переключитесь на другую модель."
                            )
                    else:
                        raise RuntimeError(
                            f"Все API-ключи провайдера '{cooldown_prov}' для модели '{target}' временно в кулдауне по лимиту квоты (HTTP 429). "
                            f"Подождите восстановления или переключитесь на другую модель."
                        )
                else:
                    if has_tools:
                        raise RuntimeError(
                            f"Запрос с tools для модели '{target}' не может быть выполнен через веб-сессию или Standby-заглушку: "
                            f"подключите API-провайдер в QuotaMesh или локальную модель Ollama с поддержкой tools."
                        )
                    is_browser_ready = getattr(self.browser_engine, "is_ready", False)
                    _ai_cd = (
                        mesh.is_channel_model_in_cooldown("aistudio-web", target)[0]
                        if hasattr(mesh, "is_channel_model_in_cooldown")
                        else mesh.is_channel_in_cooldown("aistudio-web")[0]
                    )
                    use_aistudio = (
                        (channel == "aistudio-web" or str(model_id or "").strip().lower().startswith("aistudio-web/"))
                        and hasattr(self.browser_engine, "query_aistudio")
                        and not _ai_cd
                    )
                    if use_aistudio:
                        route_prov, route_model, route_chan, route_contour = "aistudio-web", target, "AI Studio Web", "google:aistudio"
                        activity_tracker.log_event(
                            req_id=eff_req_id, status="started", requested_model=model_id,
                            actual_model=route_model, provider=route_prov, channel=route_chan,
                            contour=route_contour, role_tag=eff_role_tag,
                        )
                        try:
                            from core.drivers.aistudio import AIStudioRateLimitError
                            resp = await self._invoke_supported(
                                self.browser_engine.query_aistudio,
                                compressed_prompt,
                                target,
                                system_instructions=system_instructions,
                                thinking_level=thinking_level,
                                structured_output=structured_output,
                                fallback_models=fallback_models,
                                stage=req_id or "aistudio_web",
                                task_id=eff_req_id,
                                role_tag=eff_role_tag,
                            )
                            from core.drivers.ollama import LocalLLMRefusalError, detect_llm_refusal
                            ref_hit = detect_llm_refusal(resp)
                            if ref_hit:
                                try:
                                    mesh.record_channel_call(
                                        route_contour,
                                        model=route_model,
                                        success=False,
                                        error=f"web_refusal: {ref_hit[:100]}",
                                    )
                                except Exception:
                                    pass
                                raise LocalLLMRefusalError(
                                    f"Веб-модель '{route_model}' ({route_contour}) вернула отписку: {ref_hit[:140]}"
                                )
                        except Exception as ai_exc:
                            from core.config import SecurityPolicyError
                            if isinstance(ai_exc, SecurityPolicyError):
                                raise
                            from core.tier_policy import tier_policy, GEMINI_CHAT_COMPATIBLE_MODELS
                            if not isinstance(ai_exc, AIStudioRateLimitError) and not hasattr(self.browser_engine, "query"):
                                raise
                            logger.warning(f"[Orchestrator] google:aistudio failed ({ai_exc}); failing over to google:gemini-web tab")
                            raw_cands = [
                                m for m in (fallback_models or []) + list(GEMINI_CHAT_COMPATIBLE_MODELS)
                                if not is_model_blocked(m) and not tier_policy.is_deprecated_expired(m)
                            ]
                            raw_cands.sort(key=lambda m: 1 if tier_policy.is_deprecated_model(m) else 0)
                            fb_model = raw_cands[0] if raw_cands else "gemini-4-neon"
                            target = fb_model
                            route_prov = "gemini-web"
                            route_model, route_chan, route_contour = fb_model, "Chrome Bridge", "google:gemini-web"
                            fallback_reason = f"google:aistudio сбой ({ai_exc}); переключение на google:gemini-web ({fb_model})"
                            downgraded = True
                            activity_tracker.log_event(
                                req_id=eff_req_id, status="started", requested_model=model_id,
                                actual_model=route_model, provider=route_prov, channel=route_chan,
                                contour=route_contour, role_tag=eff_role_tag,
                                detail=fallback_reason,
                            )
                            resp = await self._invoke_supported(
                                self.browser_engine.query,
                                compressed_prompt,
                                fb_model,
                                stage=req_id or "cdp",
                                role_tag=eff_role_tag,
                            )
                            from core.drivers.ollama import LocalLLMRefusalError, detect_llm_refusal
                            ref_hit = detect_llm_refusal(resp)
                            if ref_hit:
                                try:
                                    mesh.record_channel_call(
                                        route_contour,
                                        model=route_model,
                                        success=False,
                                        error=f"web_refusal: {ref_hit[:100]}",
                                    )
                                except Exception:
                                    pass
                                raise LocalLLMRefusalError(
                                    f"Веб-модель '{route_model}' ({route_contour}) вернула отписку: {ref_hit[:140]}"
                                )
                    else:
                        route_prov = self._resolve_chrome_bridge_provider(target, provider)
                        route_model = target
                        route_chan = "Chrome Bridge"
                        safe_prov = "gemini-web" if route_prov in ("aistudio-web", "aistudio", "aistudio_web") else route_prov
                        route_contour = resolve_contour(provider=safe_prov, channel=route_chan)
                        activity_tracker.log_event(
                            req_id=eff_req_id, status="started", requested_model=model_id,
                            actual_model=route_model, provider=route_prov, channel=route_chan,
                            contour=route_contour, role_tag=eff_role_tag,
                        )
                        resp = await self._invoke_supported(
                            self.browser_engine.query,
                            compressed_prompt,
                            target,
                            stage=req_id or "cdp",
                            role_tag=eff_role_tag,
                        )
                        from core.drivers.ollama import LocalLLMRefusalError, detect_llm_refusal
                        ref_hit = detect_llm_refusal(resp)
                        if ref_hit:
                            try:
                                mesh.record_channel_call(
                                    route_contour,
                                    model=route_model,
                                    success=False,
                                    error=f"web_refusal: {ref_hit[:100]}",
                                )
                            except Exception:
                                pass
                            raise LocalLLMRefusalError(
                                f"Веб-модель '{route_model}' ({route_contour}) вернула отписку: {ref_hit[:140]}"
                            )
                    if eff_inject_signature:
                        if not is_browser_ready and target != "mock-test":
                            badge = format_badge("mock-test", role="Демо-симулятор (Сессия не подключена)")
                        else:
                            badge = format_badge(target)
                        content = badge + resp
                    else:
                        content = resp
                    routed = target
        except Exception as err:
            activity_tracker.log_event(
                req_id=eff_req_id,
                status="error",
                requested_model=model_id,
                actual_model=route_model,
                provider=route_prov,
                channel=route_chan,
                contour=route_contour,
                role_tag=eff_role_tag,
                error=str(err),
            )
            raise

        # 7. DLP De-Sanitization (Restore original secrets in output and stored tool_calls)
        if vault is not None and len(vault) > 0:
            final_content = shield.restore(content, vault)
            store = getattr(self, "_req_tool_calls", None)
            if store:
                target_tc_key = eff_req_id if eff_req_id in store else (req_id if req_id and req_id in store else None)
                if target_tc_key:
                    store[target_tc_key] = self._restore_tool_calls_secrets(store[target_tc_key], vault)
            if req_id:
                analytics.record_event(req_id, "dlp_restored", model_id, f"Restored {len(vault)} secrets in output")
        else:
            final_content = content

        duration = time.time() - start_time
        c_tokens = len(final_content) // 4
        if not selection_reason:
            selection_reason = f"Штатный маршрут через {route_contour or route_chan or 'router'} ({route_prov or 'auto'}) для '{route_model}'"
        self._last_route_meta = {
            "requested_model": model_id,
            "actual_model": route_model,
            "provider": route_prov,
            "channel": route_chan,
            "contour": route_contour,
            "role_tag": eff_role_tag,
            "selection_reason": selection_reason,
            "fallback_reason": fallback_reason,
            "downgraded": downgraded,
            "duration_ms": max(1, int(duration * 1000)),
        }
        if translation_meta is not None:
            self._last_route_meta["prompt_translation"] = translation_meta
        logger.info(
            f"[Router] requested={model_id} actual={route_model} contour={route_contour} role={eff_role_tag or '-'} channel={route_chan} "
            f"downgraded={downgraded} reason={fallback_reason or selection_reason}"
        )
        if req_id:
            analytics.record_completion(req_id, model_id, routed, p_tokens, c_tokens, duration, raw_prompt_tokens=orig_p_tokens)

        activity_tracker.log_event(
            req_id=eff_req_id,
            status="done",
            requested_model=model_id,
            actual_model=route_model,
            provider=route_prov,
            channel=route_chan,
            contour=route_contour,
            role_tag=eff_role_tag,
            stage="target",
            stage_state="ok",
            detail=fallback_reason or selection_reason,
            selection_reason=selection_reason,
            fallback_reason=fallback_reason,
            downgraded=downgraded,
            prompt_tokens=p_tokens,
            completion_tokens=c_tokens,
            tokens_saved=max(0, orig_p_tokens - p_tokens),
            duration_ms=max(1, int(duration * 1000)),
        )
        return final_content

    async def query_stream(
        self,
        prompt: str,
        model_id: str,
        req_id: str = "",
        inject_signature: bool = True,
        messages: Optional[List[Dict[str, Any]]] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        max_tokens: Optional[int] = None,
    ) -> AsyncGenerator[Any, None]:
        """Routes streaming query to target provider or cascade pipeline with metric and activity logging."""
        assert_model_not_blocked(model_id)
        start_time = time.time()
        eff_req_id = req_id or f"orch-{uuid.uuid4().hex[:8]}"
        if not activity_tracker.is_request_active(eff_req_id):
            activity_tracker.log_event(
                req_id=eff_req_id,
                status="started",
                source="API",
                action="orchestrator.stream",
                requested_model=model_id,
            )

        # 1. DLP Sanitization
        if self.dlp_enabled:
            sanitized_prompt, vault = shield.sanitize(prompt, req_id=req_id)
            sanitized_messages = self._sanitize_messages_list(messages, req_id=req_id, vault=vault)
            if req_id and len(vault) > 0:
                analytics.record_event(req_id, "dlp_sanitized", model_id, f"Masked {len(vault)} sensitive patterns", vault.summary())
        else:
            sanitized_prompt = prompt
            vault = None
            sanitized_messages = self._sanitize_messages_list(messages, req_id=req_id, vault=None)

        # 2. L1/L2 Compression
        if self.compression_enabled:
            compressed_prompt, orig_p_tokens, p_tokens = compressor.compress_text(sanitized_prompt)
            if req_id and orig_p_tokens > p_tokens:
                analytics.record_event(req_id, "bpe_compressed", model_id, f"Compressed tokens: {orig_p_tokens} -> {p_tokens} (saved {orig_p_tokens - p_tokens})")
        else:
            compressed_prompt = sanitized_prompt
            orig_p_tokens = len(prompt) // 4
            p_tokens = orig_p_tokens

        # 2b. Optional Prompt Translation (strictly behind config.prompt_translation.enabled=false flag)
        translation_meta: Optional[Dict[str, Any]] = None
        pt_cfg = getattr(config, "prompt_translation", None)
        if pt_cfg is not None and bool(getattr(pt_cfg, "enabled", False)):
            from core.prompt_translator import maybe_translate_prompt

            async def _translate_via_local(protected_txt: str) -> str:
                ol_drv = getattr(self, "ollama", None)
                pt_model = getattr(pt_cfg, "model", None) or "qwen2.5-coder:14b"
                if ol_drv is not None and hasattr(ol_drv, "send_prompt"):
                    sys_tr = (
                        "Translate Russian prose into clear, concise English engineering instructions. "
                        "Keep ALL placeholders like __ZCA_PROT_0001__ verbatim without altering or removing any of them."
                    )
                    return await ol_drv.send_prompt(
                        protected_txt,
                        model=pt_model,
                        system_prompt=sys_tr,
                        stage="prompt_translation",
                    )
                return ""

            pt_res = await maybe_translate_prompt(
                compressed_prompt,
                cfg=pt_cfg,
                translator_fn=_translate_via_local,
            )
            if pt_res.translated:
                compressed_prompt = pt_res.text
                translation_meta = {
                    "translated": True,
                    "original_chars": len(pt_res.original_text),
                    "translated_chars": len(pt_res.text),
                    "protected_count": pt_res.protected_count,
                    "original_preview": pt_res.original_text[:300],
                }
                analytics.record_event(
                    req_id or eff_req_id,
                    "prompt_translated",
                    model_id,
                    f"Translated prompt {len(pt_res.original_text)} -> {len(pt_res.text)} chars (protected={pt_res.protected_count})",
                )

        # Target resolution based on operational mode (bypass cascade when tools are supplied)
        has_tools = bool(tools) or tool_choice is not None
        eff_inject_signature = inject_signature and not has_tools
        target = self._resolve_target_for_mode(model_id, has_tools=has_tools)

        routed = target
        chunks = []
        stream_buffer = ""
        route_prov = None
        route_model = target
        route_chan = None
        selection_reason: Optional[str] = None
        fallback_reason: Optional[str] = None
        downgraded = False
        first_token_logged = False
        first_token_ms: Optional[float] = None

        def _mark_first_token():
            nonlocal first_token_logged, first_token_ms
            if not first_token_logged:
                first_token_logged = True
                first_token_ms = max(1.0, (time.time() - start_time) * 1000.0)
                activity_tracker.log_event(
                    req_id=eff_req_id,
                    status="streaming",
                    requested_model=model_id,
                    actual_model=route_model,
                    provider=route_prov,
                    channel=route_chan,
                    ttft_ms=int(first_token_ms),
                )

        try:
            activity_tracker.log_event(
                req_id=eff_req_id, status="started", requested_model=model_id,
                stage="privacy", stage_state="active",
            )
            # Air-Gapped Enforcement
            if self.air_gapped:
                ollama_active = await self.ollama.list_models()
                is_local = target.startswith("ollama/") or (target in ollama_active) or target == "mock-test"
                if not is_local:
                    err_msg = f"[Air-Gap Policy] Внешний сетевой вызов заблокирован для модели '{target}'. Разрешены только локальные модели (Ollama)."
                    logger.warning(err_msg)
                    if req_id:
                        analytics.record_event(req_id, "air_gap_blocked", target, err_msg)
                    raise RuntimeError(err_msg)

            provider, key_state, has_mesh_key = self._resolve_mesh_provider_and_state(target)
            if not has_mesh_key and hasattr(mesh, "is_model_zero_quota_everywhere") and mesh.is_model_zero_quota_everywhere(target):
                raise RuntimeError(
                    f"Модель '{target}' недоступна на текущем тарифе: 0/0 Free Tier. "
                    f"Включите биллинг или сбросьте статус квот в разделе «Модели и пул»."
                )

            if target == "cascade:architect" and not has_tools:
                route_prov, route_model, route_chan = "cascade", "cascade:architect", self._resolve_cascade_channel()
            elif has_mesh_key:
                route_prov = self._resolve_api_provider_label(provider, target, state=key_state)
                route_model = target
                route_chan = "API"
            elif is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=config.execution)[0] and (
                target.startswith("ollama/") or (target in await self.ollama.list_models())
            ):
                _ol_prof = str(getattr(getattr(getattr(config, "execution", None), "profile", None), "value", getattr(getattr(config, "execution", None), "profile", "web_only"))).lower()
                if _ol_prof != "web_only" and getattr(getattr(config, "policies", None), "auto_launch_ollama", False):
                    try:
                        if not await self.ollama.is_authenticated():
                            from core.ollama_launcher import ollama_launcher
                            await ollama_launcher.ensure_running(base_url=self.ollama.base_url)
                    except Exception:
                        pass
                clean_ollama = target[len("ollama/"):] if target.startswith("ollama/") else target
                route_prov, route_model, route_chan = "ollama", clean_ollama, "Local GPU"
            elif (gemini_cookies_acc := config_healer.find_active_gemini_web_cookies_account(target)) is not None:
                if has_tools:
                    raise RuntimeError(
                        f"Запрос с tools для модели '{target}' не может быть выполнен через Gemini Web (Cookies): "
                        f"подключите API-провайдер в QuotaMesh или локальную модель Ollama с поддержкой tools."
                    )
                route_prov, route_model, route_chan = "gemini-web", target, "Web Cookies"
            else:
                cooldown_prov = self._has_any_registered_pool(target, provider)
                if cooldown_prov:
                    if not has_tools and self._has_healthy_browser_for_model(target, provider):
                        route_prov = self._resolve_chrome_bridge_provider(target, provider)
                        route_model = target
                        route_chan = "Chrome Bridge"
                    elif self._is_auto_routing_mode():
                        next_cand = await self._find_next_vertical_candidate(target, has_tools=has_tools)
                        if next_cand is None:
                            raise RuntimeError(
                                f"Все API-ключи провайдера '{cooldown_prov}' для модели '{target}' временно в кулдауне по лимиту квоты (HTTP 429). "
                                f"Подождите восстановления или переключитесь на другую модель."
                            )
                        cand_model, cand_kind = next_cand
                        logger.warning(f"[Orchestrator] Level-2 vertical gradation stream (pool cooldown): {target} -> {cand_model} ({cand_kind})")
                        target = cand_model
                        if cand_kind == "api":
                            provider, key_state, has_mesh_key = self._resolve_mesh_provider_and_state(target)
                            route_prov = self._resolve_api_provider_label(provider, target, state=key_state)
                            route_model, route_chan = target, "API"
                        elif cand_kind == "web":
                            gemini_cookies_acc = config_healer.find_active_gemini_web_cookies_account(target)
                            if gemini_cookies_acc is not None:
                                route_prov, route_model, route_chan = "gemini-web", target, "Web Cookies"
                            else:
                                route_prov = self._resolve_chrome_bridge_provider(target, None)
                                route_model, route_chan = target, "Chrome Bridge"
                        else:
                            route_prov, route_model, route_chan = "ollama", target, "Local GPU"
                    else:
                        raise RuntimeError(
                            f"Все API-ключи провайдера '{cooldown_prov}' для модели '{target}' временно в кулдауне по лимиту квоты (HTTP 429). "
                            f"Подождите восстановления или переключитесь на другую модель."
                        )
                else:
                    if has_tools:
                        raise RuntimeError(
                            f"Запрос с tools для модели '{target}' не может быть выполнен через веб-сессию или Standby-заглушку: "
                            f"подключите API-провайдер в QuotaMesh или локальную модель Ollama с поддержкой tools."
                        )
                    route_prov = self._resolve_chrome_bridge_provider(target, provider)
                    route_model = target
                    route_chan = "Chrome Bridge"

            activity_tracker.log_event(
                req_id=eff_req_id,
                status="started",
                requested_model=model_id,
                actual_model=route_model,
                provider=route_prov,
                channel=route_chan,
            )

            # Generator selector
            async def _get_stream():
                nonlocal route_prov, route_model, route_chan
                if target == "cascade:architect" and not has_tools:
                    async for tok in self._run_cascade_architect_stream(compressed_prompt, req_id=req_id, inject_signature=eff_inject_signature):
                        _mark_first_token()
                        yield tok
                elif has_mesh_key:
                    emitted_any = False
                    try:
                        async for tok in self._query_api_provider_stream(
                            provider,
                            target,
                            compressed_prompt,
                            messages=sanitized_messages,
                            tools=tools,
                            tool_choice=tool_choice,
                            max_tokens=max_tokens,
                        ):
                            if eff_inject_signature and not emitted_any and not isinstance(tok, dict):
                                yield format_badge(target, role=f"API Pool · {provider.capitalize()}")
                            emitted_any = True
                            _mark_first_token()
                            yield tok
                    except Exception as api_err:
                        if emitted_any:
                            raise api_err
                        if not has_tools and self._has_healthy_web_for_model(target, provider):
                            try:
                                async for tok in self._stream_same_model_web(
                                    target, provider, compressed_prompt, sanitized_messages, eff_inject_signature
                                ):
                                    _mark_first_token()
                                    yield tok
                                return
                            except Exception as web_err:
                                logger.warning(f"[Orchestrator] Level-1 Web stream failover failed for '{target}': {web_err}")
                        if self._is_auto_routing_mode():
                            next_cand = await self._find_next_vertical_candidate(target, has_tools=has_tools)
                            if next_cand is not None:
                                cand_model, cand_kind = next_cand
                                logger.warning(f"[Orchestrator] Level-2 vertical gradation stream: {target} -> {cand_model} ({cand_kind}) after: {api_err}")
                                async for tok in self._stream_vertical_fallback(
                                    cand_model, cand_kind, compressed_prompt, sanitized_messages,
                                    tools, tool_choice, max_tokens, eff_inject_signature,
                                ):
                                    _mark_first_token()
                                    yield tok
                                return
                        raise api_err
                elif route_chan == "Local GPU":
                    try:
                        badge_sent = False
                        if has_tools or (sanitized_messages and len(sanitized_messages) > 1):
                            chat_msgs = sanitized_messages or [{"role": "user", "content": compressed_prompt}]
                            stream_gen = self.ollama.send_chat_stream(
                                chat_msgs,
                                model=target,
                                tools=tools,
                                tool_choice=tool_choice,
                            )
                        else:
                            stream_gen = self.ollama.send_prompt_stream(compressed_prompt, model=target)
                        async for tok in stream_gen:
                            if eff_inject_signature and not badge_sent and not isinstance(tok, dict):
                                badge_sent = True
                                yield format_badge(target, role="Local GPU")
                            _mark_first_token()
                            yield tok
                    except Exception as e:
                        logger.error(f"[Orchestrator] Ollama stream failed for '{target}': {e}")
                        raise RuntimeError(f"Ошибка стрима локальной модели Ollama '{target}': {e}") from e
                elif route_chan == "Web Cookies" and gemini_cookies_acc is not None:
                    from core.drivers.gemini_web_cookies import gemini_web_cookies_pool, GeminiWebCookiesError
                    driver = gemini_web_cookies_pool.get_driver(
                        account_id=gemini_cookies_acc.id,
                        secure_1psid=getattr(gemini_cookies_acc, "secure_1psid", "") or "",
                        secure_1psidts=getattr(gemini_cookies_acc, "secure_1psidts", None),
                        proxy=getattr(gemini_cookies_acc, "proxy", None) or "auto",
                    )
                    badge_sent = False
                    try:
                        async for tok in driver.stream(
                            sanitized_messages,
                            prompt=compressed_prompt,
                            model=target,
                            air_gapped=self.air_gapped,
                        ):
                            if eff_inject_signature and not badge_sent:
                                badge_sent = True
                                yield format_badge(target, role="Gemini Web · Cookies")
                            _mark_first_token()
                            yield tok
                    except GeminiWebCookiesError as e:
                        raise RuntimeError(f"[{e.code}] {e}") from e
                else:
                    badge_sent = False
                    async for tok in self.browser_engine.query_stream(compressed_prompt, target):
                        if eff_inject_signature and not badge_sent:
                            badge_sent = True
                            yield format_badge(target)
                        _mark_first_token()
                        yield tok

            async for raw_token in _get_stream():
                if isinstance(raw_token, dict):
                    if vault is not None and len(vault) > 0 and "__zca_tool_calls__" in raw_token:
                        yield {
                            "__zca_tool_calls__": self._restore_tool_calls_secrets(
                                raw_token["__zca_tool_calls__"], vault
                            )
                        }
                    else:
                        yield raw_token
                    continue

                if vault is not None and len(vault) > 0:
                    flushable, stream_buffer = shield.restore_stream_chunk(raw_token, vault, buffer=stream_buffer)
                    if flushable:
                        chunks.append(flushable)
                        yield flushable
                else:
                    chunks.append(raw_token)
                    yield raw_token

            if stream_buffer:
                if vault is not None and len(vault) > 0:
                    restored_last = shield.restore(stream_buffer, vault)
                else:
                    restored_last = stream_buffer
                chunks.append(restored_last)
                yield restored_last

            duration = time.time() - start_time
            full_content = "".join(chunks)
            c_tokens = len(full_content) // 4
            if req_id:
                analytics.record_completion(
                    req_id, model_id, routed, p_tokens, c_tokens, duration,
                    raw_prompt_tokens=orig_p_tokens, ttft_ms=first_token_ms,
                )
                if vault is not None and len(vault) > 0:
                    analytics.record_event(req_id, "dlp_restored", model_id, f"Restored {len(vault)} secrets in stream output")

            activity_tracker.log_event(
                req_id=eff_req_id,
                status="done",
                requested_model=model_id,
                actual_model=route_model,
                provider=route_prov,
                channel=route_chan,
                stage="target",
                stage_state="ok",
                prompt_tokens=p_tokens,
                completion_tokens=c_tokens,
                tokens_saved=max(0, orig_p_tokens - p_tokens),
                duration_ms=max(1, int(duration * 1000)),
            )
        except asyncio.CancelledError:
            activity_tracker.log_event(
                req_id=eff_req_id,
                status="error",
                requested_model=model_id,
                actual_model=route_model,
                provider=route_prov,
                channel=route_chan,
                error="Cancelled by client",
            )
            raise
        except Exception as err:
            activity_tracker.log_event(
                req_id=eff_req_id,
                status="error",
                requested_model=model_id,
                actual_model=route_model,
                provider=route_prov,
                channel=route_chan,
                error=str(err),
            )
            raise

    @staticmethod
    def _is_embedding_model(model_name: str) -> bool:
        """Returns True for embedding-only models that must never be selected as code/chat generators."""
        low = (model_name or "").lower()
        return any(marker in low for marker in ("embed", "nomic-embed", "bge-", "e5-", "minilm"))

    async def _query_model(self, model_id: str, prompt: str) -> str:
        """
        Routes cascade steps strictly via the provider owning resolved_id (or MockEngine in tests).
        Never forwards model_id to an unrelated provider and respects air_gapped.
        """
        from core.healer import DEFAULT_PROVIDER_MODELS
        resolved_id = self.resolve_model_id(model_id)
        if resolved_id in DEFAULT_PROVIDER_MODELS:
            resolved_id = DEFAULT_PROVIDER_MODELS[resolved_id][0]

        provider = self._detect_provider(resolved_id)
        is_explicit_ollama = resolved_id.startswith("ollama/")

        if getattr(self, "air_gapped", False):
            try:
                ollama_models = await self.ollama.list_models()
            except Exception:
                ollama_models = []
            is_local = is_explicit_ollama or (resolved_id in ollama_models) or resolved_id == "mock-test"
            if not is_local:
                raise RuntimeError(
                    f"[Air-Gap Policy] Внешний вызов заблокирован для модели '{resolved_id}'. Разрешены только локальные модели (Ollama)."
                )
            if resolved_id == "mock-test":
                return await self.mock.send_prompt(prompt)
            return await self.ollama.send_prompt(prompt, model=resolved_id)

        browser_is_ready = getattr(self.browser_engine, "is_ready", None)
        if browser_is_ready is None and hasattr(self.browser_engine, "query"):
            return await self.browser_engine.query(prompt, resolved_id)

        # 1. Active Web Session for the resolved provider
        if browser_is_ready is True and provider and mesh.get_active_web_account(provider):
            return await self.browser_engine.query(prompt, resolved_id)

        # 2. Active Cloud API key for the resolved provider
        if provider and mesh.get_active_key(provider):
            return await self._query_api_provider(provider, resolved_id, prompt)

        # 3. Local GPU via Ollama
        if is_explicit_ollama:
            return await self.ollama.send_prompt(prompt, model=resolved_id)
        try:
            if await self.ollama.is_authenticated():
                ollama_models = await self.ollama.list_models()
                if resolved_id in ollama_models or "qwen2.5-coder" in resolved_id:
                    return await self.ollama.send_prompt(prompt, model=resolved_id)
        except Exception as ol_err:
            logger.warning(f"[Orchestrator] Ollama probe failed for '{resolved_id}': {ol_err}")

        # 4. Browser session engine if ready (enforces target account presence & auth internally)
        if browser_is_ready is True:
            return await self.browser_engine.query(prompt, resolved_id)

        raise RuntimeError(
            f"Нет доступного API-ключа или активной веб-сессии для модели '{model_id}' (провайдер: '{provider or 'unknown'}')."
        )

    async def _query_model_stream(self, model_id: str, prompt: str) -> AsyncGenerator[str, None]:
        """Streams prompt response strictly via owning provider, Ollama GPU, or Browser Engine."""
        from core.healer import DEFAULT_PROVIDER_MODELS
        resolved_id = self.resolve_model_id(model_id)
        if resolved_id in DEFAULT_PROVIDER_MODELS:
            resolved_id = DEFAULT_PROVIDER_MODELS[resolved_id][0]

        provider = self._detect_provider(resolved_id)
        is_explicit_ollama = resolved_id.startswith("ollama/")

        if getattr(self, "air_gapped", False):
            try:
                ollama_models = await self.ollama.list_models()
            except Exception:
                ollama_models = []
            is_local = is_explicit_ollama or (resolved_id in ollama_models) or resolved_id == "mock-test"
            if not is_local:
                raise RuntimeError(
                    f"[Air-Gap Policy] Внешний вызов заблокирован для модели '{resolved_id}'. Разрешены только локальные модели (Ollama)."
                )
            if resolved_id == "mock-test":
                async for chunk in self.mock.send_prompt_stream(prompt):
                    yield chunk
                return
            async for chunk in self.ollama.send_prompt_stream(prompt, model=resolved_id):
                yield chunk
            return

        browser_is_ready = getattr(self.browser_engine, "is_ready", None)
        if browser_is_ready is None and hasattr(self.browser_engine, "query_stream"):
            async for chunk in self.browser_engine.query_stream(prompt, resolved_id):
                yield chunk
            return

        if browser_is_ready is True and provider and mesh.get_active_web_account(provider):
            async for chunk in self.browser_engine.query_stream(prompt, resolved_id):
                yield chunk
            return

        if provider and mesh.get_active_key(provider):
            async for chunk in self._query_api_provider_stream(provider, resolved_id, prompt):
                yield chunk
            return

        if is_explicit_ollama:
            async for chunk in self.ollama.send_prompt_stream(prompt, model=resolved_id):
                yield chunk
            return
        try:
            if await self.ollama.is_authenticated():
                ollama_models = await self.ollama.list_models()
                if resolved_id in ollama_models or "qwen2.5-coder" in resolved_id:
                    async for chunk in self.ollama.send_prompt_stream(prompt, model=resolved_id):
                        yield chunk
                    return
        except Exception as ol_err:
            logger.warning(f"[Orchestrator] Ollama stream probe failed for '{resolved_id}': {ol_err}")

        if browser_is_ready is True:
            async for chunk in self.browser_engine.query_stream(prompt, resolved_id):
                yield chunk
            return

        raise RuntimeError(
            f"Нет доступного API-ключа или активной веб-сессии для модели '{model_id}' (провайдер: '{provider or 'unknown'}')."
        )

    async def get_available_models(self) -> set[str]:
        """Returns set of model IDs currently backed by active API keys, web sessions, or running Ollama."""
        available: set[str] = set()
        eff_policy = getattr(self, "execution_policy", None) or getattr(config, "execution", None)
        local_allowed, _ = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=eff_policy)
        try:
            cfg, _ = config_healer.load_or_create()
            for acc in cfg.accounts:
                if acc.status != "active":
                    continue
                if acc.provider == "ollama" and not local_allowed:
                    continue
                if acc.auth_type == "api_key" and not (acc.api_key and str(acc.api_key).strip()):
                    continue
                if acc.auth_type == "gemini_web_cookies" and not (getattr(acc, "secure_1psid", None) and str(acc.secure_1psid).strip()):
                    continue
                for m in acc.models:
                    if getattr(m, "status", "active") == "active" and m.id:
                        available.add(m.id)
                        available.add(m.id.lower())
                        if acc.provider == "ollama" and not m.id.startswith("ollama/"):
                            available.add(f"ollama/{m.id}")
        except Exception as exc:
            logger.debug(f"[Orchestrator] get_available_models config check note: {exc}")

        if local_allowed:
            try:
                from core.drivers.ollama import is_embedding_model
                ollama_models = await self.ollama.list_models()
                for m in ollama_models:
                    if m and not is_embedding_model(m):
                        available.add(m)
                        available.add(m.lower())
                        available.add(f"ollama/{m}")
                        available.add(f"ollama/{m.lower()}")
            except Exception:
                pass

        return available

    async def query_three_tier_cascade(
        self,
        prompt: str,
        req_id: str = "",
        preferred_local_model: Optional[str] = None,
        task_class: Optional[str] = None,
        role_tag: Optional[str] = None,
        allow_ollama_fallback: bool = True,
    ) -> Tuple[str, str]:
        """
        Resilient 3-tier default cascade:
        1) Tier 1 (Web-first): gemini-4-neon via CDP Browser Bridge (auto-launching isolated Chrome if needed).
        2) Tier 2 (API pool): vertical model gradation across valid API keys (gemini-3-flash-preview, gemini-4-*, skipping 0/0 Free Tier).
        3) Tier 3 (Local GPU fallback): Ollama qwen2.5-coder:14b primary (deepseek-r1:14b only when explicitly requested).
        """
        last_error: Optional[Exception] = None
        attempts_reasons: List[str] = []
        from core.tier_policy import tier_policy
        from core.drivers.ollama import LocalLLMRefusalError
        web_tier_model = "gemini-4-neon"
        eff_role_tag = normalize_role_tag(role_tag, stage=req_id or "cascade")

        eff_policy = getattr(self, "execution_policy", None) or getattr(config, "execution", None)
        eff_prof = getattr(eff_policy, "profile", "web_local") if eff_policy is not None else "web_local"
        eff_prof_str = getattr(eff_prof, "value", str(eff_prof)).lower()
        cross_fb = bool(getattr(eff_policy, "cross_provider_fallback", False)) if eff_policy is not None else False
        allow_web_tier = (not getattr(self, "air_gapped", False)) and (eff_prof_str != "local_only") and (getattr(self, "browser_engine", None) is not None)
        allow_cloud_api_tier = (
            (not getattr(self, "air_gapped", False))
            and (eff_prof_str in ("api_mixed", "paid_escalation"))
            and (cross_fb or not allow_web_tier)
        )

        # Tier 1: Web-first (gemini-4-neon via CDP Browser Bridge)
        if allow_web_tier:
            t1_start = time.monotonic()
            web_acc_id = mesh.get_active_web_account("gemini") if hasattr(mesh, "get_active_web_account") else None
            web_cd_map = getattr(self, "_web_cooldown_until", None)
            if not isinstance(web_cd_map, dict):
                web_cd_map = {}
                self._web_cooldown_until = web_cd_map
            cd_key = web_acc_id or "gemini"
            is_local_cd = time.monotonic() < web_cd_map.get(cd_key, 0.0)
            in_gemini_web_cd, gw_cd_reason = (
                mesh.is_contour_in_cooldown("google:gemini-web")
                if hasattr(mesh, "is_contour_in_cooldown")
                else (False, None)
            )
            # Skip web tier immediately if web pool is in cooldown, Circuit Breaker is OPEN, or recently timed out on CDP
            web_pool_exists = bool(getattr(mesh, "_web_pools", {}).get("gemini"))
            gw_cb_open = False
            gw_cb_reason = None
            as_cb_open = False
            if hasattr(mesh, "get_channel_health_snapshot"):
                try:
                    snap = mesh.get_channel_health_snapshot() or {}
                    gw_recs = [hv for hk, hv in snap.items() if hk.startswith(("google:gemini-web", "gemini-web"))]
                    as_recs = [hv for hk, hv in snap.items() if hk.startswith(("google:aistudio", "aistudio-web"))]
                    gw_cb_open = bool(gw_recs) and any(h.get("cb_state") == "OPEN" for h in gw_recs) and not any(h.get("cb_state") == "CLOSED" for h in gw_recs)
                    if gw_cb_open:
                        gw_cb_reason = next(
                            (h.get("cooldown_reason") or h.get("last_error") for h in gw_recs if h.get("cb_state") == "OPEN"),
                            None,
                        )
                    as_cb_open = bool(as_recs) and any(h.get("cb_state") == "OPEN" for h in as_recs) and not any(h.get("cb_state") == "CLOSED" for h in as_recs)
                except Exception:
                    pass
            if is_local_cd or in_gemini_web_cd or gw_cb_open or (web_pool_exists and not web_acc_id):
                skip_detail = gw_cd_reason or gw_cb_reason or "веб-контур в кулдауне или Circuit Breaker OPEN"
                attempts_reasons.append(f"{web_tier_model} (google:gemini-web): {skip_detail}")
                logger.info(f"[Router] Skipping Tier 1 web '{web_tier_model}' (google:gemini-web in cooldown/OPEN: {skip_detail}).")
            else:
                try:
                    if not getattr(self.browser_engine, "is_ready", False):
                        try:
                            from core.browser_launcher import browser_launcher
                            if hasattr(browser_launcher, "ensure_background_running"):
                                await browser_launcher.ensure_background_running()
                        except Exception as launch_err:
                            logger.debug(f"[3TierCascade] Isolated Chrome auto-launch skipped: {launch_err}")

                    if getattr(self.browser_engine, "is_ready", None) is not False:
                        cdp_timeout = float(os.getenv("ZCA_CDP_STEP_TIMEOUT_S", "55"))
                        web_res = None
                        actual_web_model = web_tier_model
                        used_aistudio = False
                        if hasattr(self.browser_engine, "query_aistudio") and not mesh.is_channel_in_cooldown("aistudio-web")[0] and not as_cb_open:
                            try:
                                aistudio_model = "gemini-4-neon"
                                web_res = await asyncio.wait_for(
                                    self._invoke_supported(
                                        self.browser_engine.query_aistudio,
                                        prompt,
                                        aistudio_model,
                                        stage=req_id or "aistudio_web",
                                        role_tag=eff_role_tag,
                                    ),
                                    timeout=cdp_timeout,
                                )
                                actual_web_model = aistudio_model
                                used_aistudio = True
                            except Exception as ai_exc:
                                logger.warning(f"[3TierCascade] google:aistudio failed ({ai_exc}); failing over to google:gemini-web tab")
                                web_res = None
                                used_aistudio = False
                        if web_res is None:
                            web_res = await asyncio.wait_for(
                                self._invoke_supported(
                                    self.browser_engine.query,
                                    prompt,
                                    web_tier_model,
                                    stage=req_id or "cdp",
                                    role_tag=eff_role_tag,
                                ),
                                timeout=cdp_timeout,
                            )
                            used_aistudio = False
                        if web_res and not any(
                            kw in str(web_res)
                            for kw in ("[ENGINE-STANDBY]", "[STANDBY]", "Session not authenticated", "Could not locate")
                        ):
                            dur_ms = max(1, int((time.monotonic() - t1_start) * 1000))
                            eff_contour = "google:aistudio" if used_aistudio else "google:gemini-web"
                            eff_channel = "AI Studio Web" if used_aistudio else "Chrome Bridge"
                            reason = f"Штатный Web-first выбор '{actual_web_model}' ({eff_contour})"
                            self._last_route_meta = {
                                "requested_model": actual_web_model,
                                "actual_model": actual_web_model,
                                "provider": "aistudio-web" if used_aistudio else "gemini-web",
                                "channel": eff_channel,
                                "contour": eff_contour,
                                "role_tag": eff_role_tag,
                                "selection_reason": reason,
                                "fallback_reason": None,
                                "downgraded": False,
                                "duration_ms": dur_ms,
                            }
                            logger.info(f"[3TierCascade] actual={actual_web_model} contour={eff_contour} reason={reason}")
                            return str(web_res), actual_web_model
                        attempts_reasons.append(f"{web_tier_model} (google:gemini-web): вернула пустой или Standby-ответ")
                        web_cd_map[cd_key] = time.monotonic() + 120.0
                        if web_acc_id:
                            mesh.record_web_failure("gemini", web_acc_id, cooldown_seconds=120.0, reason="empty_or_standby", model_id=web_tier_model)
                        else:
                            mesh.mark_contour_cooldown("google:gemini-web", cooldown_seconds=120.0, reason="empty_or_standby", model_id=web_tier_model)
                            mesh.record_channel_call("google:gemini-web", model=web_tier_model, success=False, error="empty_or_standby", base_cooldown_sec=120.0, trip_immediately=True)
                    else:
                        attempts_reasons.append(f"{web_tier_model} (google:gemini-web): браузерная сессия не готова")
                except Exception as web_err:
                    dur_ms = max(1, int((time.monotonic() - t1_start) * 1000))
                    last_error = web_err
                    raw_msg = str(web_err).strip() or type(web_err).__name__
                    err_label = (
                        f"{raw_msg} (таймаут за {dur_ms}мс)"
                        if isinstance(web_err, asyncio.TimeoutError) or "timeout" in raw_msg.lower()
                        else f"{raw_msg} за {dur_ms}мс"
                    )
                    attempts_reasons.append(f"{web_tier_model} (google:gemini-web): {err_label}")
                    logger.warning(f"[Router] Tier 1 web '{web_tier_model}' failed ({err_label}); resetting hung CDP & failing over")
                    web_cd_map[cd_key] = time.monotonic() + 120.0
                    if web_acc_id:
                        mesh.record_web_failure("gemini", web_acc_id, cooldown_seconds=120.0, reason=err_label, model_id=web_tier_model)
                    else:
                        mesh.mark_contour_cooldown("google:gemini-web", cooldown_seconds=120.0, reason=err_label, model_id=web_tier_model)
                        mesh.record_channel_call("google:gemini-web", model=web_tier_model, success=False, error=err_label, base_cooldown_sec=120.0, trip_immediately=True)
                    try:
                        from core.browser_launcher import browser_launcher
                        if hasattr(browser_launcher, "force_reset"):
                            await browser_launcher.force_reset()
                    except Exception:
                        pass
                    if req_id:
                        activity_tracker.log_event(
                            req_id=req_id, status="info", requested_model=web_tier_model,
                            stage="router", stage_state="idle",
                            contour="google:gemini-web", role_tag=eff_role_tag,
                            detail=f"CDP сброшен после сбоя ({err_label}), переход на следующий контур",
                        )

        # Tier 2: Dynamic API pool (only when enabled by ExecutionProfile; never triggered from web_local)
        if allow_cloud_api_tier:
            default_ladder = [
                "gemini-3-flash-preview",
                "gemini-4-neon",
                "gemini-4-hydrogen",
                "gemini-3.8-flash",
            ]
            dynamic_models: List[str] = []
            try:
                avail = await self.get_available_models()
                for m_id in sorted(avail):
                    low_m = str(m_id).lower()
                    if low_m.startswith("ollama/") or low_m in ("gemini-advanced", "gemini-2.5-flash", "mock-test"):
                        continue
                    if m_id not in dynamic_models and low_m not in [d.lower() for d in dynamic_models]:
                        dynamic_models.append(m_id)
            except Exception:
                pass
            # Merge: default vertical ladder priority + any extra dynamic models from active pool
            api_ladder: List[str] = []
            for m in default_ladder + dynamic_models:
                if m not in api_ladder and m.lower() not in [x.lower() for x in api_ladder]:
                    api_ladder.append(m)

            for api_model in api_ladder:
                if hasattr(mesh, "is_model_zero_quota_everywhere") and mesh.is_model_zero_quota_everywhere(api_model):
                    continue
                prov = self._detect_provider(api_model)
                if not prov:
                    continue
                pool = mesh._pools.get(prov.lower(), [])
                if not pool and not mesh.get_active_key(prov):
                    continue
                t2_start = time.monotonic()
                try:
                    api_res = await self._query_api_provider(prov, api_model, prompt, req_id=req_id)
                    if api_res:
                        dur_ms = max(1, int((time.monotonic() - t2_start) * 1000))
                        fb_reason = "; ".join(attempts_reasons) if attempts_reasons else None
                        sel_reason = (
                            f"Фоллбэк на API '{api_model}' ({prov}) после: {fb_reason}"
                            if fb_reason
                            else f"Штатный выбор API '{api_model}' ({prov})"
                        )
                        api_contour = resolve_contour(provider=prov, channel="API", auth_type="api_key")
                        self._last_route_meta = {
                            "requested_model": attempts_reasons[0].split(" ")[0] if attempts_reasons else api_model,
                            "actual_model": api_model,
                            "provider": prov,
                            "channel": "API",
                            "contour": api_contour,
                            "role_tag": eff_role_tag,
                            "selection_reason": sel_reason,
                            "fallback_reason": fb_reason,
                            "downgraded": bool(fb_reason),
                            "duration_ms": dur_ms,
                        }
                        logger.info(f"[3TierCascade] actual={api_model} contour={api_contour} downgraded={bool(fb_reason)} reason={sel_reason}")
                        return api_res, api_model
                except Exception as api_err:
                    dur_ms = max(1, int((time.monotonic() - t2_start) * 1000))
                    last_error = api_err
                    attempts_reasons.append(f"{api_model} ({prov}): {api_err} за {dur_ms}мс")
                    logger.warning(f"[3TierCascade] Tier 2 API '{api_model}' exhausted/failed ({dur_ms}ms): {api_err}")
                    continue

        # Tier 3: Hardware-adaptive Local GPU fallback (Ollama) — forbidden in web_only and multi-file batches;
        # compacts single-file prompts >8000 chars safely and allows emergency survival fallback in web_local after cloud exhaustion.
        eff_policy = getattr(self, "execution_policy", None) or getattr(config, "execution", None)
        eff_prof = getattr(eff_policy, "profile", "web_local") if eff_policy is not None else "web_local"
        eff_prof_str = getattr(eff_prof, "value", str(eff_prof)).lower()
        eff_task_class = classify_task_class(prompt, task_class)
        prompt_str = str(prompt or "")
        is_multi_file_batch = ("=== FILE:" in prompt_str and "Сгенерируй пакет" in prompt_str)
        is_oversized_single = (not is_multi_file_batch) and (len(prompt_str) > 8000)
        web_local_blocked = (
            eff_prof_str == "web_local"
            and eff_task_class in ("creative_complex", "architecture")
            and not attempts_reasons
        )
        local_allowed_policy, _ = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=eff_policy)
        allow_ollama_tier = (
            allow_ollama_fallback
            and local_allowed_policy
            and not is_multi_file_batch
            and (eff_prof_str != "web_only")
            and (eff_prof_str == "hybrid" or not web_local_blocked)
        )
        if not allow_ollama_tier and is_multi_file_batch:
            logger.info("[3TierCascade] Skipping Tier 3 local:ollama for oversized/multi-file batch (>8000 chars); requires per-file generation.")
            attempts_reasons.append("local:ollama: пропущен мультифайловый/большой батч (>8000 симв.)")
        ollama_prompt = prompt_str
        if allow_ollama_tier and is_oversized_single:
            from core.audit import compact_prompt_preserving_file_graph
            ollama_prompt = compact_prompt_preserving_file_graph(prompt_str, max_chars=7400)
            logger.info(
                f"[3TierCascade] Compacted oversized single-file prompt ({len(prompt_str)} -> {len(ollama_prompt)} chars) for Tier 3 local:ollama."
            )
        ollama_drv = getattr(self, "ollama", None) if allow_ollama_tier else None
        if ollama_drv is not None:
            from core.drivers.ollama import is_embedding_model
            try:
                raw_inst = await ollama_drv.list_models()
                installed = [m for m in raw_inst if m and not is_embedding_model(m)]
            except Exception:
                installed = []

            try:
                from core.hardware_advisor import get_hardware_advice
                hw_advice = await asyncio.to_thread(get_hardware_advice, bool(installed), installed)
                vram_gb = float(hw_advice.get("vram_gb") or 0.0)
                total_ram_gb = float(hw_advice.get("total_ram_gb") or 0.0)
                rec_pair = hw_advice.get("recommended") or {}
                rec_coder = rec_pair.get("coder")
                rec_analyst = rec_pair.get("analyst")
            except Exception:
                vram_gb, total_ram_gb, rec_coder, rec_analyst = 0.0, 16.0, None, None

            # Skip local layer cleanly if no models are installed and hardware is too constrained
            if not installed and vram_gb <= 0.0 and total_ram_gb < 12.0:
                logger.info("[3TierCascade] Tier 3 Local GPU skipped (no Ollama models and insufficient hardware).")
            else:
                local_candidates: List[str] = []
                # Keep qwen2.5-coder:14b as primary local fallback; deepseek-r1 only when explicitly requested or coder absent
                pref_low = str(preferred_local_model or "").lower()
                ordered_local = [preferred_local_model, rec_coder, "qwen2.5-coder:14b"]
                if "deepseek" in pref_low or "r1" in pref_low:
                    ordered_local.extend([rec_analyst, "deepseek-r1:14b"])
                for cand in ordered_local:
                    if cand and not is_embedding_model(cand):
                        clean_c = cand[len("ollama/"):] if cand.startswith("ollama/") else cand
                        if clean_c not in local_candidates and (not installed or clean_c in installed):
                            local_candidates.append(clean_c)
                for inst in installed:
                    if inst and inst not in local_candidates and not is_embedding_model(inst) and "deepseek-r1" not in inst.lower():
                        local_candidates.append(inst)
                if not local_candidates and (vram_gb >= 6.0 or total_ram_gb >= 16.0):
                    local_candidates = ["qwen2.5-coder:14b"]

                for local_m in local_candidates:
                    prev_local = getattr(self, "_last_local_model", None)
                    if prev_local and prev_local != local_m and hasattr(ollama_drv, "unload_model"):
                        await ollama_drv.unload_model(prev_local)
                    t3_start = time.monotonic()
                    try:
                        local_res = await self._invoke_supported(
                            ollama_drv.send_prompt,
                            ollama_prompt,
                            model=local_m,
                            stage=req_id or "local_gpu",
                            role_tag=eff_role_tag,
                        )
                        self._last_local_model = local_m
                        dur_ms = max(1, int((time.monotonic() - t3_start) * 1000))
                        fb_reason = "; ".join(attempts_reasons) if attempts_reasons else None
                        sel_reason = (
                            f"Локальный GPU-фоллбэк на 'ollama/{local_m}' (VRAM={vram_gb}GB) после: {fb_reason}"
                            if fb_reason
                            else f"Штатный выбор локальной GPU 'ollama/{local_m}'"
                        )
                        self._last_route_meta = {
                            "requested_model": attempts_reasons[0].split(" ")[0] if attempts_reasons else f"ollama/{local_m}",
                            "actual_model": f"ollama/{local_m}",
                            "provider": "ollama",
                            "channel": "Local GPU",
                            "contour": "local:ollama",
                            "role_tag": eff_role_tag,
                            "selection_reason": sel_reason,
                            "fallback_reason": fb_reason,
                            "downgraded": bool(fb_reason),
                            "duration_ms": dur_ms,
                        }
                        logger.info(f"[3TierCascade] actual=ollama/{local_m} contour=local:ollama downgraded={bool(fb_reason)} reason={sel_reason}")
                        return local_res, f"ollama/{local_m}"
                    except LocalLLMRefusalError as ref_err:
                        dur_ms = max(1, int((time.monotonic() - t3_start) * 1000))
                        last_error = ref_err
                        attempts_reasons.append(f"ollama/{local_m} [refusal]: {ref_err} за {dur_ms}мс")
                        logger.warning(f"[3TierCascade] Tier 3 Ollama '{local_m}' refused ({dur_ms}ms): {ref_err}")
                        continue
                    except Exception as ol_err:
                        dur_ms = max(1, int((time.monotonic() - t3_start) * 1000))
                        last_error = ol_err
                        attempts_reasons.append(f"ollama/{local_m}: {ol_err} за {dur_ms}мс")
                        logger.warning(f"[3TierCascade] Tier 3 Ollama '{local_m}' failed ({dur_ms}ms): {ol_err}")
                        continue

        eff_err = last_error or ("; ".join(attempts_reasons) if attempts_reasons else "каналы недоступны или в кулдауне")
        raise RuntimeError(f"Все 3 уровня каскада (Web -> API pool -> Local GPU) исчерпаны: {eff_err}")

    async def query_role_with_fallback(
        self,
        role: str,
        prompt: str,
        req_id: str = ""
    ) -> Tuple[str, str]:
        """
        Executes prompt for a cascade role (planner, coder, reviewer) with automatic
        seamless failover across candidate models/providers from fallback_order.
        Recovers from 429 rate limits, timeouts, Standby responses, or web-session losses
        without interrupting the cascade.
        """
        from core.healer import DEFAULT_PROVIDER_MODELS
        from core.config import (
    config,
    is_provider_enabled_by_policy,
    assert_model_not_blocked,
    is_model_blocked,
    resolve_contour,
    normalize_role_tag,
)
        cascade_cfg = getattr(getattr(self, "config", None), "cascade", None) or getattr(config, "cascade", None)
        role_cfg = getattr(cascade_cfg, role, None) if cascade_cfg else None
        has_custom_instance_cfg = getattr(self, "config", None) is not None

        if role == "planner":
            policy_val = getattr(self, "architect_model", None)
            init_val = getattr(self, "_init_architect_model", None)
            fallback_default = "gemini-4-neon"
        elif role == "coder":
            policy_val = getattr(self, "executor_model", None)
            init_val = getattr(self, "_init_executor_model", None)
            fallback_default = "qwen2.5-coder:14b"
        elif role == "reviewer":
            policy_val = getattr(self, "reviewer_model", None)
            init_val = getattr(self, "_init_reviewer_model", None)
            fallback_default = "gemini-4-neon"
        else:
            policy_val = None
            init_val = None
            fallback_default = None

        cfg_primary = getattr(role_cfg, "primary", None) if role_cfg else None
        if has_custom_instance_cfg and policy_val == init_val and cfg_primary:
            primary = cfg_primary
        else:
            primary = policy_val or cfg_primary or fallback_default

        candidates: List[str] = []
        if primary:
            candidates.append(primary)

        if role_cfg and hasattr(role_cfg, "fallback_order") and role_cfg.fallback_order:
            for fb in role_cfg.fallback_order:
                if fb and fb not in candidates:
                    candidates.append(fb)

        global_fb = getattr(cascade_cfg, "fallback_order", None) if cascade_cfg else None
        if not global_fb:
            global_fb = ["gemini", "ollama"]
        for g in global_fb:
            if g and g not in candidates:
                candidates.append(g)

        available_models = await self.get_available_models()
        last_error = None
        for candidate in candidates:
            resolved_candidate = candidate
            if candidate in DEFAULT_PROVIDER_MODELS:
                resolved_candidate = DEFAULT_PROVIDER_MODELS[candidate][0]
            if available_models:
                cand_low = resolved_candidate.lower()
                is_live = (
                    resolved_candidate in available_models
                    or cand_low in available_models
                    or f"ollama/{cand_low}" in available_models
                    or (cand_low.startswith("ollama/") and cand_low[len("ollama/"):] in available_models)
                )
                detected_prov = self._detect_provider(resolved_candidate) if hasattr(self, "_detect_provider") else None
                is_known_provider_model = bool(
                    candidate in DEFAULT_PROVIDER_MODELS
                    or detected_prov
                    or cand_low.startswith("ollama/")
                )
                if not is_live and is_known_provider_model:
                    logger.debug(f"[Cascade] Skipping '{resolved_candidate}' (provider/model not active in live pool).")
                    continue
            if hasattr(mesh, "is_model_zero_quota_everywhere") and mesh.is_model_zero_quota_everywhere(resolved_candidate):
                logger.info(f"[Cascade] Skipping '{resolved_candidate}' (0/0 Free Tier zero_quota on all active keys).")
                continue

            logger.info(f"[Cascade] Trying role '{role}' via candidate '{resolved_candidate}'...")
            try:
                res = await self._query_model(resolved_candidate, prompt)

                # Check for Standby response or unauthenticated fallback
                if not res or any(kw in res for kw in ("[ENGINE-STANDBY]", "[STANDBY]", "Session not authenticated", "Could not locate")):
                    logger.warning(f"[Cascade] Candidate '{resolved_candidate}' returned Standby/Unauthenticated response. Failing over...")
                    prov = self._detect_provider(resolved_candidate)
                    if prov:
                        mesh.record_web_failure(prov, resolved_candidate)
                    continue

                logger.info(f"[Cascade] Role '{role}' succeeded via '{resolved_candidate}'")
                return res, resolved_candidate
            except Exception as e:
                last_error = e
                logger.warning(f"[Cascade] Candidate '{resolved_candidate}' failed for role '{role}': {e}. Failing over...")
                continue

        raise RuntimeError(f"Все кандидаты в каскаде для роли '{role}' ({candidates}) исчерпали квоту или недоступны: {last_error}")

    async def _run_cascade_architect(
        self,
        user_prompt: str,
        req_id: str = "",
        inject_signature: bool = True,
        existing_plan: Optional[str] = None
    ) -> str:
        """
        Closed-Loop Architect Cascade:
        Step 1: Architectural Blueprint (Plan) via Architect
        Step 2: Code Execution via local GPU / fast engine
        Step 3: Local Hard Gate (0 tokens: AST, YAML, JSON, PowerShell, Bash)
        Step 4: Architect Audit (diff-based semantic verification)
        Step 5: Automated Rework Loop (up to max_rework_iterations with escalation)
        """
        arch_model = getattr(self, "architect_model", "gemini-4-neon")
        coder_target = getattr(self, "executor_model", None)

        if existing_plan:
            plan = existing_plan
            used_arch = arch_model
        else:
            logger.info(f"[Cascade] Step 1: Architectural Blueprint...")
            if req_id:
                analytics.record_event(req_id, "cascade_step1", arch_model, "Generating Architectural Blueprint")
            plan_prompt = (
                f"Ты — ведущий системный архитектор. Сформируй краткий структурированный технический план "
                f"и архитектурный чертёж для задачи:\n\n{user_prompt}"
            )
            plan, used_arch = await self.query_role_with_fallback("planner", plan_prompt, req_id=req_id)

        # Breakpoint verification
        if self.breakpoint_enabled:
            logger.info("[Cascade] Breakpoint active. Pausing after architectural plan.")
            if req_id:
                analytics.record_event(req_id, "cascade_breakpoint", used_arch, "Cascade paused at breakpoint after architectural plan")
            badge = format_cascade_badge(used_arch, "pending", status="PAUSED", iterations=0) if inject_signature else ""
            return (
                f"{badge}"
                f"### [Breakpoint] Архитектурный план сформирован (Ожидает подтверждения):\n{plan}\n\n"
                f"> **Точка останова активна.** Проверьте спецификацию архитектора перед переходом к генерации кода."
            )

        async def _call_executor(prompt_text: str) -> Tuple[str, str]:
            resolved_coder = self.resolve_model_id(coder_target) if coder_target else ""
            is_explicit_ollama = resolved_coder.startswith("ollama/")
            clean_coder = resolved_coder[len("ollama/"):] if is_explicit_ollama else resolved_coder

            if clean_coder and self._is_embedding_model(clean_coder):
                raise RuntimeError(f"Модель '{coder_target}' является embedding-моделью и не может выполнять генерацию кода.")

            ollama_ok = False
            try:
                ollama_ok = await self.ollama.is_authenticated()
            except Exception:
                ollama_ok = False

            ollama_code_models: List[str] = []
            if ollama_ok:
                try:
                    raw_ollama = await self.ollama.list_models()
                    ollama_code_models = [m for m in raw_ollama if not self._is_embedding_model(m)]
                except Exception as e:
                    logger.warning(f"[Cascade] Failed to list Ollama models: {e}")

            coder_provider = self._detect_provider(resolved_coder) if resolved_coder else None
            is_explicit_cloud = bool(
                resolved_coder
                and not is_explicit_ollama
                and clean_coder not in ollama_code_models
                and coder_provider in ("gemini", "anthropic", "claude", "chatgpt", "openai", "deepseek", "qwen", "grok", "api")
            )

            # Honor explicit cloud/API executor choice without overriding with local ollama_models[0]
            if is_explicit_cloud and not getattr(self, "air_gapped", False):
                try:
                    resp = await self._query_model(resolved_coder, prompt_text)
                    return resp, resolved_coder
                except Exception as e:
                    logger.warning(f"[Cascade] Selected executor '{resolved_coder}' failed ({e}). Falling back to role coder pool.")

            if ollama_ok:
                try:
                    chosen_coder: Optional[str] = None
                    if clean_coder and clean_coder in ollama_code_models:
                        chosen_coder = clean_coder
                    elif is_explicit_ollama and clean_coder:
                        chosen_coder = clean_coder
                    elif not clean_coder:
                        chosen_coder = next((m for m in ollama_code_models if "qwen2.5-coder" in m), None)

                    if chosen_coder:
                        resp = await self.ollama.send_prompt(prompt_text, model=chosen_coder)
                        return resp, chosen_coder
                except Exception as e:
                    logger.warning(f"[Cascade] Local Ollama execution failed ({e}). Falling back to role coder pool.")

            # Fallback to role-based coder pool
            try:
                resp, chosen = await self.query_role_with_fallback("coder", prompt_text, req_id=req_id)
                return resp, chosen
            except Exception as fb_err:
                logger.warning(f"[Cascade] Role coder pool exhausted ({fb_err}). Falling back to planner {used_arch}...")
                resp = await self._query_model(used_arch, prompt_text)
                return resp, used_arch

        base_max_rework = getattr(self, "max_rework_iterations", 2)
        max_rework = base_max_rework
        current_code = ""
        executor_id = used_arch
        iteration = 0
        final_status = "PASS"
        last_audit_issues: List[Dict[str, Any]] = []

        while iteration <= max_rework:
            iteration_num = iteration + 1
            if iteration == 0:
                logger.info(f"[Cascade] Step 2: Implementation via local/fast engine (attempt {iteration_num})...")
                if req_id:
                    analytics.record_event(req_id, "cascade_step2", "executor", f"Generating code implementation (attempt {iteration_num})")
                code_prompt = (
                    f"Используя архитектурный план:\n{plan}\n\n"
                    f"Напиши чистую, готовую к продакшену реализацию для задачи:\n{user_prompt}"
                )
            else:
                logger.info(f"[Cascade] Rework Iteration {iteration}/{max_rework}...")
                if req_id:
                    analytics.record_event(req_id, "rework_iteration", "executor", f"Rework iteration {iteration}/{max_rework}", {"issues": last_audit_issues})

                issues_summary = "\n".join([
                    f"- [{i.get('severity', 'critical').upper()}] {i.get('file', 'code')}: {i.get('description', '')} -> {i.get('fix_instruction', '')}"
                    for i in last_audit_issues
                ])
                code_prompt = (
                    f"Архитектурный аудит или проверка синтаксиса отклонили предыдущую реализацию (Итерация {iteration}/{max_rework}).\n\n"
                    f"ЗАМЕЧАНИЯ ДЛЯ ИСПРАВЛЕНИЯ:\n{issues_summary}\n\n"
                    f"АРХИТЕКТУРНЫЙ ПЛАН:\n{plan}\n\n"
                    f"ПРЕДЫДУЩИЙ КОД:\n{current_code}\n\n"
                    f"Исправь ВСЕ указанные замечания и выдай исправленную реализацию."
                )

            current_code, executor_id = await _call_executor(code_prompt)

            # Если executor_id совпадает с used_arch, сокращаем повторный аудит до 1 прохода во избежание таймаутов
            if executor_id == used_arch:
                max_rework = min(base_max_rework, 1)

            # --- 1. LOCAL HARD GATE (0 tokens) ---
            if self.enable_local_gate:
                gate_passed, gate_issues = self.gate.validate_code(current_code)
                if not gate_passed:
                    logger.warning(f"[Cascade] Local Hard Gate REJECTED implementation (iteration {iteration_num}): {len(gate_issues)} issues")
                    if req_id:
                        analytics.record_event(req_id, "local_gate", "hard_gate", f"Local Hard Gate Failed ({len(gate_issues)} syntax/contract issues)", {"issues": gate_issues})
                    last_audit_issues = gate_issues
                    iteration += 1
                    if iteration > max_rework:
                        final_status = "ESCALATED"
                        break
                    continue
                else:
                    if req_id:
                        analytics.record_event(req_id, "local_gate", "hard_gate", "Local Hard Gate Passed (0 token syntax verified)")

            # --- 2. ARCHITECT AUDIT (semantic diff-based check) ---
            if self.enable_architect_audit:
                logger.info(f"[Cascade] Step 3: Architect Audit (iteration {iteration_num})...")
                audit_prompt = self.auditor.build_audit_prompt(plan, current_code)
                raw_audit, used_reviewer = await self.query_role_with_fallback("reviewer", audit_prompt, req_id=req_id)
                audit_res = self.auditor.parse_audit_response(raw_audit)
                verdict = audit_res.get("verdict", "PASS")
                audit_issues = audit_res.get("issues", [])
                critical_issues = [i for i in audit_issues if i.get("severity") == "critical"]

                if req_id:
                    analytics.record_event(req_id, "architect_audit", used_reviewer, f"Architect Audit verdict: {verdict} ({len(audit_issues)} issues)", audit_res)

                if verdict == "PASS" and not critical_issues:
                    logger.info(f"[Cascade] Architect Audit PASSED on iteration {iteration_num}.")
                    if req_id:
                        analytics.record_event(req_id, "cascade_pass", "cascade:architect", f"Cascade successfully completed in {iteration_num} iteration(s)")
                    final_status = "PASS"
                    break
                else:
                    logger.warning(f"[Cascade] Architect Audit REJECTED on iteration {iteration_num}: {len(audit_issues)} issues")
                    last_audit_issues = audit_issues or [{"file": "general", "severity": "critical", "description": "Реализация не соответствует архитектурному плану", "fix_instruction": "Перепишите в строгом соответствии с планом."}]
                    iteration += 1
                    if iteration > max_rework:
                        final_status = "ESCALATED"
                        break
                    continue
            else:
                final_status = "PASS"
                break

        if final_status == "ESCALATED":
            if req_id:
                analytics.record_event(req_id, "cascade_escalated", "cascade:architect", f"Cascade exceeded max rework iterations ({max_rework}). Escalated.")
            badge = format_cascade_badge(used_arch, executor_id, status="ESCALATED", iterations=iteration) if inject_signature else ""
            escalation_report = "\n".join([
                f"- **{i.get('file', 'General')}** [{i.get('severity', 'warning')}]: {i.get('description', '')} (*Инструкция: {i.get('fix_instruction', '')}*)"
                for i in last_audit_issues
            ])
            return (
                f"{badge}"
                f"### [Внимание] Требуется ручное подтверждение (Статус: ESCALATED)\n"
                f"Автоматический цикл доработки исчерпал лимит итераций ({max_rework}).\n\n"
                f"**Нерешённые замечания аудитора:**\n{escalation_report}\n\n"
                f"---\n### [Plan] Исходный архитектурный план:\n{plan}\n\n"
                f"---\n### [Code] Последняя версия реализации:\n{current_code}"
            )

        badge = format_cascade_badge(used_arch, executor_id, status="PASS", iterations=iteration + 1) if inject_signature else ""
        return (
            f"{badge}"
            f"### [Plan] Архитектурный план (Шаг 1):\n{plan}\n\n"
            f"---\n### [Code] Реализация (Шаг 2):\n{current_code}"
        )

    async def _run_cascade_architect_stream(
        self,
        user_prompt: str,
        req_id: str = "",
        inject_signature: bool = True
    ) -> AsyncGenerator[str, None]:
        """Streaming version of Closed-Loop Architect Cascade without duplicate plan generation."""
        arch_model = getattr(self, "architect_model", "gemini-4-neon")
        if req_id:
            analytics.record_event(req_id, "cascade_step1", arch_model, "Streaming Architectural Blueprint")
        if inject_signature:
            yield "**[ZCAO Cascade: Архитектор (Шаг 1: Проектирование)]**\n\n"
        plan_prompt = (
            f"Ты — ведущий системный архитектор. Сформируй краткий структурированный технический план "
            f"и архитектурный чертёж для задачи:\n\n{user_prompt}"
        )
        plan_tokens = []
        try:
            async for token in self._query_model_stream(arch_model, plan_prompt):
                plan_tokens.append(token)
                yield token
        except Exception as e:
            logger.warning(f"[Cascade] Stream planning failed on {arch_model} ({e}). Falling back to query_role_with_fallback...")
            fallback_plan, _ = await self.query_role_with_fallback("planner", plan_prompt, req_id=req_id)
            plan_tokens.append(fallback_plan)
            yield fallback_plan

        plan = "".join(plan_tokens)

        # Respect breakpoint_enabled
        if self.breakpoint_enabled:
            if req_id:
                analytics.record_event(req_id, "cascade_breakpoint", arch_model, "Cascade paused at breakpoint after architectural plan")
            yield "\n\n---\n**[Breakpoint] Выполнение приостановлено:** Архитектурный план сформирован. Проверьте план перед запуском генерации кода."
            return

        if inject_signature:
            yield "\n\n---\n**[ZCAO Cascade: Запуск замкнутого цикла реализации и аудита...]**\n\n"

        # Execute full closed-loop cascade reusing the generated plan
        result_full = await self._run_cascade_architect(
            user_prompt,
            req_id=req_id,
            inject_signature=False,
            existing_plan=plan
        )
        if "### [Code] Реализация (Шаг 2):" in result_full:
            code_part = result_full.split("### [Code] Реализация (Шаг 2):", 1)[1]
            yield f"### [Code] Реализация (Шаг 2, проверено аудитором):{code_part}"
        elif "### [Внимание] Требуется ручное подтверждение" in result_full:
            yield f"\n\n{result_full}"
        else:
            yield f"\n\n{result_full}"

    async def plan_and_execute_task(
        self,
        goal: str,
        workspace_dir: Optional[str] = None,
        resume: bool = True
    ) -> str:
        """
        Decomposes and executes large complex goals using DAG-Planner,
        Local Worker with AST/Test-gates, and Final Integrator.
        """
        from core.task_planner import run_dag_pipeline
        ws_path = Path(workspace_dir).resolve() if workspace_dir else Path.cwd()

        res = await run_dag_pipeline(
            goal=goal,
            workspace_dir=ws_path,
            orchestrator=self,
            resume=resume,
            architect_model=self.architect_model,
            executor_model=self.executor_model,
            reviewer_model=self.reviewer_model,
        )

        status_icon = "[OK]" if res["status"] == "completed" else "[FAILED]"
        summary_lines = [
            f"{status_icon} План исполнения задачи: '{goal}'",
            f"ID задачи: {res.get('task_id')}",
            f"Статус: {res.get('status', '').upper()}",
            f"Шагов выполнено: {res.get('steps_count', 0)}"
        ]
        if res.get("final_audit"):
            summary_lines.append(f"\n### Архитектурный аудит:\n{res['final_audit']}")
        if res.get("error"):
            summary_lines.append(f"\n[ОШИБКА]: {res['error']}")
            summary_lines.append("План сохранен в .zca/task_plan.json. Вы можете возобновить выполнение вызовом с resume=True.")

        return "\n".join(summary_lines)

    async def route(
        self,
        task: str,
        profile: Optional[str] = None,
        snapshot: Optional[Any] = None,
        allowed_providers: Optional[Set[str]] = None,
        req_id: str = "",
        timeout_s: Optional[float] = None,
        task_class: Optional[str] = None,
        role_tag: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Single in-process routing entrypoint shared by HTTP API and mcp.zca_delegate.
        Reads immutable model snapshot directly (0 loopback HTTP calls).
        Enforces web_only and task_class (creative_complex/architecture -> Chrome Bridge, routine -> Ollama).
        """
        from core.config import ExecutionPolicyConfig, ExecutionProfile, resolve_execution_channel
        from core.tier_policy import tier_policy
        from core.adaptive_router import adaptive_pre_tier0
        import inspect

        eff_policy = getattr(self, "execution_policy", None) or getattr(config, "execution", None) or ExecutionPolicyConfig()
        prof_val = getattr(eff_policy.profile, "value", str(eff_policy.profile)).lower()
        eff_task_class = classify_task_class(task, task_class)

        pre_dec = None
        if getattr(eff_policy, "pre_tier0_enabled", True):
            try:
                pre_dec = await adaptive_pre_tier0.classify(
                    task,
                    execution_profile=prof_val,
                    policy=eff_policy,
                    ollama_driver=None if prof_val == "web_only" else getattr(self, "ollama", None),
                    explicit_task_class=task_class,
                )
                if not task_class and pre_dec.task_class in ("creative_complex", "architecture", "routine", "research"):
                    eff_task_class = pre_dec.task_class
            except Exception as pre_exc:
                logger.debug(f"[Router] Pre-Tier0 skipped cleanly: {pre_exc}")

        if prof_val == ExecutionProfile.LOCAL_ONLY.value:
            profile_allowed = {"ollama", "mock"}
        elif prof_val == ExecutionProfile.WEB_ONLY.value:
            profile_allowed = {"chrome_bridge", "aistudio_web", "aistudio-web", "gemini", "mock"}
        elif prof_val in (ExecutionProfile.WEB_LOCAL.value, ExecutionProfile.HYBRID.value):
            profile_allowed = {"chrome_bridge", "aistudio_web", "aistudio-web", "gemini", "ollama", "mock"}
        elif prof_val == ExecutionProfile.API_MIXED.value:
            profile_allowed = {"chrome_bridge", "aistudio_web", "aistudio-web", "gemini", "google_api", "ollama", "mock", "external_api"}
        else:
            profile_allowed = {"chrome_bridge", "aistudio_web", "aistudio-web", "gemini", "google_api", "ollama", "mock", "external_api", "anthropic_paid"}

        if allowed_providers is not None:
            norm_req = {str(p).strip().lower() for p in allowed_providers if str(p).strip()}
            effective_allowed = norm_req.intersection(profile_allowed)
            if norm_req and not effective_allowed:
                return {
                    "status": "PROVIDER_NOT_ALLOWED",
                    "error": f"Запрошенные провайдеры {sorted(norm_req)} запрещены профилем '{prof_val}'.",
                    "allowed_providers": sorted(profile_allowed),
                }
        else:
            effective_allowed = set(profile_allowed)

        # In web_local, creative_complex and architecture tasks NEVER fall down to Ollama unless explicitly forced
        req_prof = (profile or "fast").strip().lower()
        explicit_ollama_only = (req_prof in ("local", "zca/fast", "tier:local-fast")) or (
            allowed_providers is not None and {str(p).strip().lower() for p in allowed_providers} == {"ollama"}
        )
        if (
            prof_val in (ExecutionProfile.WEB_LOCAL.value, ExecutionProfile.WEB_ONLY.value)
            and eff_task_class in ("creative_complex", "architecture", "research")
            and not explicit_ollama_only
        ):
            effective_allowed.discard("ollama")

        tier_id = pre_dec.target_tier if (pre_dec is not None and not task_class) else tier_policy.classify_tier(task, eff_task_class)
        aistudio_ready = not mesh.is_channel_in_cooldown("aistudio-web")[0]
        is_auto_mode = self._is_auto_routing_mode() if hasattr(self, "_is_auto_routing_mode") else True
        tier_decision = tier_policy.resolve_tier(
            tier_id,
            execution_profile=prof_val,
            aistudio_available=aistudio_ready,
            allow_explicit_research=(eff_task_class == "research"),
            allow_explicit_assets=bool(pre_dec and pre_dec.needs_assets),
            auto_health_rank=is_auto_mode,
        )

        cards = list(snapshot) if snapshot is not None else list(model_registry.get_snapshot_cards(include_inactive=False))
        snap_ids = {getattr(c, "id", str(c)) for c in cards if not is_model_blocked(getattr(c, "id", str(c)))}

        if eff_task_class == "research":
            candidates = [tier_decision.model]
            if snapshot is None:
                snap_ids = set()
        elif prof_val == ExecutionProfile.WEB_ONLY.value or (
            prof_val in (ExecutionProfile.WEB_LOCAL.value, ExecutionProfile.HYBRID.value)
            and eff_task_class in ("creative_complex", "architecture")
            and not explicit_ollama_only
        ):
            candidates = [tier_decision.model] + list(tier_decision.fallback_models)
            for compat_m in ("gemini-4-neon", "gemini-4-hydrogen", "gemini-3.8-flash"):
                if not is_model_blocked(compat_m) and not tier_policy.is_deprecated_expired(compat_m) and compat_m not in candidates:
                    candidates.append(compat_m)
            if prof_val == ExecutionProfile.HYBRID.value and "ollama/qwen2.5-coder:14b" not in candidates:
                candidates.append("ollama/qwen2.5-coder:14b")
        elif explicit_ollama_only or (
            prof_val in (ExecutionProfile.WEB_LOCAL.value, ExecutionProfile.HYBRID.value) and eff_task_class == "routine" and req_prof != "smart"
        ):
            candidates = ["ollama/qwen2.5-coder:14b", "qwen2.5-coder:14b"]
            if snapshot is None:
                snap_ids = set()
        elif req_prof in ("smart", "deep", "zca/deep", "tier:coding-top"):
            candidates = [tier_decision.model] + list(tier_decision.fallback_models) + ["gemini-4-neon", "gemini-3.8-flash", "ollama/qwen2.5-coder:14b"]
        else:
            candidates = [tier_decision.model] + list(tier_decision.fallback_models) + ["gemini-3.8-flash", "gemini-4-neon", "ollama/qwen2.5-coder:14b"]

        candidates = [
            c for c in candidates
            if not is_model_blocked(c) and not tier_policy.is_deprecated_expired(c)
        ]
        if is_auto_mode and len(candidates) > 1 and not explicit_ollama_only and hasattr(mesh, "rank_candidates_by_health"):
            try:
                candidates = mesh.rank_candidates_by_health(candidates, channel=tier_decision.channel)
            except Exception:
                pass

        chosen_model: Optional[str] = None
        for cand in candidates:
            prov_guess = "ollama" if cand.startswith("ollama/") or ":" in cand else ("chrome_bridge" if (cand.startswith("gemini-4-") or cand.startswith("gemma-4-") or cand.startswith("deep-research-")) and prof_val in ("web_local", "web_only", "hybrid") else (self._detect_provider(cand) or "gemini"))
            chan_guess = resolve_execution_channel(prov_guess, auth_type="browser_session" if prov_guess == "chrome_bridge" else ("local" if prov_guess == "ollama" else "api_key"))
            if prov_guess in effective_allowed or chan_guess in effective_allowed:
                if not snap_ids or cand in snap_ids or cand.replace("ollama/", "") in snap_ids:
                    chosen_model = cand
                    break

        if not chosen_model:
            chosen_model = candidates[0] if prof_val == "web_only" else candidates[-1]
            prov_guess = "ollama" if chosen_model.startswith("ollama/") or ":" in chosen_model else "chrome_bridge"
            if prov_guess not in effective_allowed:
                return {
                    "status": "PROVIDER_NOT_ALLOWED",
                    "error": f"Нет доступных моделей в разрешённых провайдерах {sorted(effective_allowed)}.",
                    "allowed_providers": sorted(effective_allowed),
                }

        assert_model_not_blocked(chosen_model)
        eff_timeout = float(timeout_s) if timeout_s is not None else (tier_decision.timeout_s if eff_task_class == "research" else None)

        eff_role_tag = normalize_role_tag(role_tag, stage=eff_task_class)
        q_sig = inspect.signature(self.query)
        q_params = q_sig.parameters
        has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in q_params.values())
        supports_aistudio_kw = ("channel" in q_params) or has_varkw
        supports_role_kw = ("role_tag" in q_params) or has_varkw
        extra_role_kw = {"role_tag": eff_role_tag} if supports_role_kw else {}
        if supports_aistudio_kw and tier_decision.channel == "aistudio-web" and not chosen_model.startswith("ollama/"):
            coro = self.query(
                task,
                chosen_model,
                req_id=req_id,
                channel="aistudio-web",
                thinking_level=tier_decision.thinking_level,
                structured_output=tier_decision.structured_output,
                fallback_models=tier_decision.fallback_models,
                **extra_role_kw,
            )
        else:
            coro = self.query(task, chosen_model, req_id=req_id, **extra_role_kw)

        text = await (asyncio.wait_for(coro, timeout=eff_timeout) if eff_timeout else coro)
        meta = dict(getattr(self, "_last_route_meta", None) or {})
        eff_channel = meta.get("channel") or tier_decision.channel
        eff_provider = meta.get("provider") or self._detect_provider(chosen_model) or "ollama"
        eff_contour = meta.get("contour") or resolve_contour(provider=eff_provider, channel=eff_channel)
        if pre_dec is not None:
            meta.setdefault("route_stage", pre_dec.decided_by)
            meta.setdefault("route_reason", pre_dec.reason)
            meta.setdefault("confidence", round(float(pre_dec.confidence), 3))
            meta.setdefault("cheap_first", bool(pre_dec.cheap_first))
            meta.setdefault("needs_assets", bool(pre_dec.needs_assets))
        return {
            "status": "ok",
            "model": meta.get("actual_model") or chosen_model,
            "provider": eff_provider,
            "tier": tier_decision.tier,
            "channel": eff_channel,
            "contour": eff_contour,
            "role_tag": meta.get("role_tag") or eff_role_tag,
            "task_class": eff_task_class,
            "route_stage": pre_dec.decided_by if pre_dec else "policy",
            "route_reason": pre_dec.reason if pre_dec else "tier_policy",
            "cheap_first": bool(pre_dec.cheap_first) if pre_dec else False,
            "needs_assets": bool(pre_dec.needs_assets) if pre_dec else False,
            "text": text,
            "route_meta": meta,
        }
