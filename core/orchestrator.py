"""
Hybrid Orchestrator & Dynamic Aliases Engine for zero-copy-agent.
Routes requests across Local GPU/Ollama, Cloud API Pools, Web Sessions,
executes the 2-Step 'Architect' Cascade, and tracks Token Economics via SQLite WAL.
"""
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
from core.config import config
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

DEFAULT_ALIASES = {
    "tier:local-fast": "ollama/qwen2.5-coder:14b",
    "tier:coding-top": "gemini-4-neon",
    "tier:reasoning-top": "gemini-4-neon",
    "tier:architect": "cascade:architect",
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
            pool = mesh._pools.get(cand.lower(), [])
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
                return cand, matched_state, True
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
            if mesh._pools.get(cand.lower()):
                return cand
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
            ollama_models = await self.ollama.list_models()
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
        pool = mesh._pools.get(provider.lower(), [])
        max_attempts = max(1, len(pool))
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
                    elif resp.status_code in (429, 500, 502, 503, 504):
                        mesh.record_failure(
                            provider,
                            key,
                            resp.status_code,
                            model=model_id,
                            response_text=resp.text,
                            headers=dict(resp.headers),
                        )
                        last_error = f"HTTP {resp.status_code}: {resp.text[:200]}"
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
        pool = mesh._pools.get(provider.lower(), [])
        max_attempts = max(1, len(pool))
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
            ollama_models = await self.ollama.list_models()
            for m in ollama_models:
                if "qwen2.5-coder:14b" in m:
                    self.aliases["tier:local-fast"] = f"ollama/{m}"
                elif "qwen2.5-coder" in m and "tier:local-fast" not in self.aliases:
                    self.aliases["tier:local-fast"] = f"ollama/{m}"

            # Auto-sync discovered models to subscriptions
            if len(ollama_models) > 0:
                config_healer.sync_discovered_models("ollama", ollama_models)
        except Exception as e:
            logger.debug(f"[Orchestrator] Ollama discovery error: {e}")

        # Check remote models discovery for active API accounts across all 3 protocols (parallel + 20s TTL cache)
        now_disc = time.time()
        should_probe_remote = force or (now_disc - getattr(self, "_last_discovery", 0.0)) >= 20.0
        if should_probe_remote:
            try:
                cfg, _ = config_healer.load_or_create()
                probe_targets = []
                for acc in cfg.accounts:
                    if acc.auth_type == "api_key" and acc.status == "active" and acc.api_key:
                        b_url = acc.base_url
                        if not b_url:
                            preset = get_preset(acc.provider)
                            if preset:
                                b_url = preset.get("base_url")
                        acc_proto = normalize_protocol(getattr(acc, "protocol", None), provider=acc.provider, base_url=b_url)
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
    ) -> str:
        """Routes non-streaming query to target provider or cascade pipeline with metric and activity logging."""
        start_time = time.time()
        eff_req_id = req_id or f"orch-{uuid.uuid4().hex[:8]}"
        if not activity_tracker.is_request_active(eff_req_id):
            activity_tracker.log_event(
                req_id=eff_req_id,
                status="started",
                source="API",
                action="orchestrator.query",
                requested_model=model_id,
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

        # Target resolution based on operational mode (bypass cascade when tools are supplied)
        has_tools = bool(tools) or tool_choice is not None
        eff_inject_signature = inject_signature and not has_tools
        target = self._resolve_target_for_mode(model_id, has_tools=has_tools)

        route_prov = None
        route_model = target
        route_chan = None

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
                activity_tracker.log_event(
                    req_id=eff_req_id, status="started", requested_model=model_id,
                    actual_model=route_model, provider=route_prov, channel=route_chan,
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
                activity_tracker.log_event(
                    req_id=eff_req_id, status="started", requested_model=model_id,
                    actual_model=route_model, provider=route_prov, channel=route_chan,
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
                except Exception as api_err:
                    # Level 1 (Horizontal): try same model via Web Cookies / Chrome Bridge if no tools
                    web_res = None
                    if not has_tools and self._has_healthy_web_for_model(target, provider):
                        try:
                            web_res = await self._try_same_model_web_query(
                                target, provider, compressed_prompt, sanitized_messages, eff_inject_signature
                            )
                        except Exception as web_err:
                            logger.warning(f"[Orchestrator] Level-1 Web failover error for '{target}': {web_err}")
                    if web_res is not None:
                        content, route_prov, route_model, route_chan = web_res
                        routed = route_model
                    elif self._is_auto_routing_mode():
                        # Level 2 (Vertical): step down VERTICAL_MODEL_GRADATION -> Ollama
                        next_cand = await self._find_next_vertical_candidate(target, has_tools=has_tools)
                        if next_cand is None:
                            raise api_err
                        cand_model, cand_kind = next_cand
                        logger.warning(f"[Orchestrator] Level-2 vertical gradation: {target} -> {cand_model} ({cand_kind}) after: {api_err}")
                        content, route_prov, route_model, route_chan = await self._execute_vertical_fallback_query(
                            cand_model, cand_kind, compressed_prompt, sanitized_messages,
                            tools, tool_choice, max_tokens, eff_req_id, eff_inject_signature,
                        )
                        routed = route_model
                    else:
                        raise api_err
            # 5. Ollama Local Model (uses native /api/chat when messages or tools are provided)
            elif target.startswith("ollama/") or (target in await self.ollama.list_models()):
                if getattr(getattr(config, "policies", None), "auto_launch_ollama", True):
                    try:
                        if not await self.ollama.is_authenticated():
                            from core.ollama_launcher import ollama_launcher
                            await ollama_launcher.ensure_running(base_url=self.ollama.base_url)
                    except Exception:
                        pass
                clean_ollama = target[len("ollama/"):] if target.startswith("ollama/") else target
                route_prov, route_model, route_chan = "ollama", clean_ollama, "Local GPU"
                activity_tracker.log_event(
                    req_id=eff_req_id, status="started", requested_model=model_id,
                    actual_model=route_model, provider=route_prov, channel=route_chan,
                )
                try:
                    if has_tools or (sanitized_messages and len(sanitized_messages) > 1):
                        chat_msgs = sanitized_messages or [{"role": "user", "content": compressed_prompt}]
                        resp, ol_tcs = await self.ollama.send_chat(
                            chat_msgs,
                            model=target,
                            tools=tools,
                            tool_choice=tool_choice,
                        )
                        if ol_tcs:
                            self._store_tool_calls(eff_req_id, ol_tcs)
                    else:
                        resp = await self.ollama.send_prompt(compressed_prompt, model=target)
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
                route_prov, route_model, route_chan = "gemini-web", target, "Web Cookies"
                activity_tracker.log_event(
                    req_id=eff_req_id, status="started", requested_model=model_id,
                    actual_model=route_model, provider=route_prov, channel=route_chan,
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
                        activity_tracker.log_event(
                            req_id=eff_req_id, status="started", requested_model=model_id,
                            actual_model=route_model, provider=route_prov, channel=route_chan,
                        )
                        resp = await self.browser_engine.query(compressed_prompt, target)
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
                    route_prov = self._resolve_chrome_bridge_provider(target, provider)
                    route_model = target
                    route_chan = "Chrome Bridge"
                    activity_tracker.log_event(
                        req_id=eff_req_id, status="started", requested_model=model_id,
                        actual_model=route_model, provider=route_prov, channel=route_chan,
                    )
                    resp = await self.browser_engine.query(compressed_prompt, target)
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
        if req_id:
            analytics.record_completion(req_id, model_id, routed, p_tokens, c_tokens, duration, raw_prompt_tokens=orig_p_tokens)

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
            elif target.startswith("ollama/") or (target in await self.ollama.list_models()):
                if getattr(getattr(config, "policies", None), "auto_launch_ollama", True):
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
        from core.config import config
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

        last_error = None
        for candidate in candidates:
            resolved_candidate = candidate
            if candidate in DEFAULT_PROVIDER_MODELS:
                resolved_candidate = DEFAULT_PROVIDER_MODELS[candidate][0]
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
                prov = self._detect_provider(resolved_candidate)
                logger.warning(f"[Cascade] Candidate '{resolved_candidate}' failed for role '{role}': {e}. Failing over...")
                if prov:
                    key = mesh.get_active_key(prov)
                    if key:
                        mesh.record_failure(prov, key, 500)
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
        arch_model = getattr(self, "architect_model", "gemini-advanced")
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
