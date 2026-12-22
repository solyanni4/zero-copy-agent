"""
Browser Session Engine for zero-copy-agent.
Manages headless persistent contexts, driver lifecycle, stealth, proxy routing,
session keep-alive daemon (SKD), and LRU multi-account isolation.
"""
import asyncio
import json
import os
import random
import re
import sys
import threading
import time
import logging
from collections import deque
from pathlib import Path
from typing import AsyncGenerator, Optional, Dict, Any, List

from core.config import config, get_runtime_cwd, assert_model_not_blocked
from core.providers import resolve_http_proxy
from core.drivers import (
    GeminiDriver,
    AIStudioWebDriver,
    AIStudioRateLimitError,
    ChatGPTDriver,
    ClaudeDriver,
    DeepSeekDriver,
    QwenDriver,
    GrokDriver,
    MockDriver,
    BaseDriver
)

logger = logging.getLogger("zcao.browser")

PROVIDER_URLS = {
    "gemini": "https://gemini.google.com/app",
    "aistudio-web": "https://aistudio.google.com/prompts/new_chat",
    "chatgpt": "https://chatgpt.com",
    "claude": "https://claude.ai/chats",
    "deepseek": "https://chat.deepseek.com",
    "qwen": "https://chat.qwen.ai",
    "grok": "https://grok.com"
}

def get_model_badge(model_id: str) -> str:
    m = model_id.lower()
    if "neon" in m:
        label = "Gemini 4 Neon (Deeper Analysis)"
    elif "hydrogen" in m:
        label = "Gemini 4 Hydrogen (Everyday Help)"
    elif "auto" in m:
        label = "Gemini Auto (Adaptive)"
    elif "gemini" in m:
        label = "Gemini Advanced (Живая веб-подписка)"
    elif "chatgpt" in m or "gpt" in m:
        label = "ChatGPT Plus / GPT-4o (Живая веб-подписка)"
    elif "claude" in m:
        label = "Claude Pro (Живая веб-подписка)"
    elif "deepseek" in m:
        label = "DeepSeek V3/R1 (Живая веб-подписка)"
    elif "qwen" in m:
        label = "Qwen Max/Coder (Живая веб-подписка)"
    elif "grok" in m:
        label = "xAI Grok 3 (Живая веб-подписка)"
    else:
        label = f"{model_id} (Живая веб-сессия)"
    return f"**[zero-copy-agent | {label}]**\n\n"

def _mask_web_secrets(text: str) -> str:
    """Masks API keys/tokens before optional JSONL trace persistence."""
    out = str(text or "")
    out = re.sub(r"\b(AQ\.[A-Za-z0-9_-]{6})[A-Za-z0-9_-]+([A-Za-z0-9_-]{4})\b", r"\1***\2", out)
    out = re.sub(r"\b(AIza[A-Za-z0-9_-]{4})[A-Za-z0-9_-]+([A-Za-z0-9_-]{4})\b", r"\1***\2", out)
    out = re.sub(r"\b(sk-[A-Za-z0-9_-]{4})[A-Za-z0-9_-]+([A-Za-z0-9_-]{4})\b", r"\1***\2", out)
    return out


class WebSessionInspector:
    """Thread-safe in-memory ring buffer (default 50 entries) for Chrome Bridge & Local GPU session inspection."""

    def __init__(self, max_entries: int = 50):
        self.max_entries = max(1, int(max_entries))
        self._lock = threading.Lock()
        self._io_lock = threading.Lock()
        self._entries: deque = deque(maxlen=self.max_entries)
        self._by_id: Dict[str, Dict[str, Any]] = {}

    @staticmethod
    def _is_full_logging_enabled() -> bool:
        try:
            exec_cfg = getattr(config, "execution", None)
            return bool(getattr(exec_cfg, "log_full_sessions", False))
        except Exception:
            return False

    def record_start(
        self,
        request_id: str,
        account: str,
        model: str,
        prompt_text: str,
        stage: str = "chrome_bridge",
        task_id: Optional[str] = None,
        channel: Optional[str] = None,
        tier: Optional[Any] = None,
        contour: Optional[str] = None,
        role_tag: Optional[str] = None,
        route_stage: Optional[str] = None,
        route_reason: Optional[str] = None,
    ) -> None:
        from core.config import normalize_role_tag, resolve_contour
        now = time.time()
        acc_str = str(account or "")
        st_str = str(stage or "chrome_bridge")
        raw_ch = str(channel or "").strip()
        if raw_ch:
            eff_channel = "Local GPU" if raw_ch.lower() in ("ollama", "local gpu", "local_gpu") else raw_ch
        elif acc_str.lower() == "ollama" or "local_gpu" in st_str.lower() or str(model or "").lower().startswith("ollama/"):
            eff_channel = "Local GPU"
        else:
            eff_channel = (
                "aistudio-web" if (acc_str == "aistudio-web" or "aistudio" in st_str.lower()) else "gemini-web"
            )
        eff_contour = str(contour or "").strip() or resolve_contour(
            channel=eff_channel,
            account_id=acc_str,
        )
        eff_role_tag = normalize_role_tag(role_tag, stage=st_str)
        eff_tier = tier
        is_dep = False
        try:
            from core.tier_policy import tier_policy
            is_dep = tier_policy.is_deprecated_model(model)
            if eff_tier is None:
                eff_tier = 0 if eff_contour == "local:ollama" else tier_policy.find_tier_for_model(str(model or ""))
        except Exception:
            if eff_tier is None and eff_contour == "local:ollama":
                eff_tier = 0
        capture_full = self._is_full_logging_enabled()
        raw_prompt = str(prompt_text or "")
        entry: Dict[str, Any] = {
            "request_id": request_id,
            "task_id": str(task_id or request_id),
            "timestamp": now,
            "account": acc_str,
            "channel": eff_channel,
            "contour": eff_contour,
            "role_tag": eff_role_tag,
            "route_stage": str(route_stage or "") or None,
            "route_reason": str(route_reason or "")[:200] or None,
            "model": str(model or ""),
            "tier": eff_tier,
            "deprecated": bool(is_dep),
            "stage": st_str,
            "status": "started",
            "duration_ms": 0,
            "latency_ms": 0,
            "prompt_chars": len(raw_prompt),
            "response_chars": 0,
            "tokens": None,
            "payload_captured": capture_full,
            "prompt_text": raw_prompt if capture_full else "",
            "response_text": "",
            "extracted_files": [],
            "error": None,
        }
        with self._lock:
            if len(self._entries) == self._entries.maxlen and self._entries:
                oldest = self._entries[0]
                if oldest.get("request_id") != request_id:
                    self._by_id.pop(oldest.get("request_id"), None)
            self._entries.append(entry)
            self._by_id[request_id] = entry

    def record_finish(
        self,
        request_id: str,
        status: str,
        duration_ms: int,
        response_text: str = "",
        error: Optional[str] = None,
        extracted_files: Optional[List[str]] = None,
        tokens: Optional[int] = None,
        metadata: Optional[Dict[str, Any]] = None,
    ) -> None:
        raw_resp = str(response_text or "")
        capture_now = self._is_full_logging_enabled()
        norm_status = str(status or "done").strip().lower()
        if norm_status not in ("started", "done", "refusal", "error", "cooldown"):
            norm_status = "error"
        with self._lock:
            entry = self._by_id.get(request_id)
            if entry is None:
                return
            ms = max(0, int(duration_ms))
            entry["status"] = norm_status
            entry["duration_ms"] = ms
            entry["latency_ms"] = ms
            entry["response_chars"] = len(raw_resp)
            keep_full = bool(entry.get("payload_captured")) or capture_now
            entry["payload_captured"] = keep_full
            entry["response_text"] = raw_resp if keep_full else ""
            if tokens is not None:
                try:
                    entry["tokens"] = int(tokens)
                except Exception:
                    pass
            if extracted_files is not None:
                entry["extracted_files"] = [str(f) for f in extracted_files]
            if isinstance(metadata, dict):
                for key in (
                    "vram_placement",
                    "vram_placement_label",
                    "vram_ratio",
                    "tok_per_sec",
                    "placement_hint",
                    "local_llm_profile",
                ):
                    if key in metadata and metadata[key] is not None:
                        entry[key] = metadata[key]
            entry["error"] = str(error) if error else None
            snapshot = dict(entry)
        self._maybe_write_jsonl(snapshot)

    def record_cooldown_skip(
        self,
        account: str,
        model: str,
        contour: str,
        reason: str,
        stage: str = "router",
        role_tag: Optional[str] = None,
    ) -> str:
        """Records an immediate cooldown/fallback notice consistently in ring buffer and JSONL."""
        import uuid
        rid = f"cd-{uuid.uuid4().hex[:10]}"
        self.record_start(
            rid,
            account=account,
            model=model,
            prompt_text="",
            stage=stage,
            channel=contour,
            contour=contour,
            role_tag=role_tag,
        )
        self.record_finish(rid, status="cooldown", duration_ms=0, error=reason)
        return rid

    def attach_latest_extracted_files(
        self,
        files: List[str],
        stage: Optional[str] = None,
        request_id: Optional[str] = None,
    ) -> None:
        if not files:
            return
        matched_id: Optional[str] = None
        merged_files: List[str] = []
        with self._lock:
            candidates = list(reversed(self._entries))
            target_entry = None
            if request_id:
                target_entry = self._by_id.get(request_id)
            if target_entry is None:
                for entry in candidates:
                    if stage and entry.get("stage") != stage:
                        continue
                    if entry.get("status") == "done":
                        target_entry = entry
                        break
            if target_entry is not None:
                existing = list(target_entry.get("extracted_files") or [])
                for f in files:
                    sf = str(f)
                    if sf not in existing:
                        existing.append(sf)
                target_entry["extracted_files"] = existing
                matched_id = str(target_entry.get("request_id") or "") or None
                merged_files = list(existing)
        if matched_id:
            self._update_jsonl_extracted_files(matched_id, merged_files)

    def _update_jsonl_extracted_files(self, request_id: str, extracted_files: List[str]) -> None:
        try:
            from core.config import config as app_cfg, get_data_dir
            exec_cfg = getattr(app_cfg, "execution", None)
            jsonl_on = bool(getattr(exec_cfg, "web_sessions_jsonl_enabled", False))
            full_on = bool(getattr(exec_cfg, "log_full_sessions", False))
            if not jsonl_on and not full_on:
                return
            log_path = get_data_dir() / "web_sessions.jsonl"
            with self._io_lock:
                if not log_path.exists():
                    return
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                updated = False
                for idx in range(len(lines) - 1, -1, -1):
                    raw_line = lines[idx].strip()
                    if not raw_line:
                        continue
                    try:
                        obj = json.loads(raw_line)
                    except Exception:
                        continue
                    if isinstance(obj, dict) and obj.get("request_id") == request_id:
                        obj["extracted_files"] = [str(f) for f in extracted_files]
                        lines[idx] = json.dumps(obj, ensure_ascii=False)
                        updated = True
                        break
                if updated:
                    log_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
        except Exception as exc:
            logger.debug(f"[WebSessionInspector] JSONL extracted_files update skipped: {exc}")

    def _maybe_write_jsonl(self, entry: Dict[str, Any]) -> None:
        try:
            from core.config import config as app_cfg, get_data_dir
            exec_cfg = getattr(app_cfg, "execution", None)
            jsonl_on = bool(getattr(exec_cfg, "web_sessions_jsonl_enabled", False))
            full_on = bool(getattr(exec_cfg, "log_full_sessions", False))
            if not jsonl_on and not full_on:
                return
            max_lines = max(10, int(getattr(exec_cfg, "web_sessions_jsonl_max_entries", 200) or 200))
            log_path = get_data_dir() / "web_sessions.jsonl"
            log_path.parent.mkdir(parents=True, exist_ok=True)
            safe_entry = dict(entry)
            if safe_entry.get("payload_captured"):
                safe_entry["prompt_text"] = _mask_web_secrets(safe_entry.get("prompt_text", ""))
                safe_entry["response_text"] = _mask_web_secrets(safe_entry.get("response_text", ""))
            else:
                safe_entry["prompt_text"] = ""
                safe_entry["response_text"] = ""
            if safe_entry.get("error"):
                safe_entry["error"] = _mask_web_secrets(safe_entry["error"])

            with self._io_lock:
                existing: List[str] = []
                if log_path.exists():
                    existing = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
                existing.append(json.dumps(safe_entry, ensure_ascii=False))
                if len(existing) > max_lines:
                    existing = existing[-max_lines:]
                log_path.write_text("\n".join(existing) + "\n", encoding="utf-8")
        except Exception as exc:
            logger.debug(f"[WebSessionInspector] JSONL write skipped: {exc}")

    def list_previews(
        self,
        limit: int = 50,
        account: Optional[str] = None,
        status: Optional[str] = None,
        contour: Optional[str] = None,
        role_tag: Optional[str] = None,
    ) -> List[Dict[str, Any]]:
        with self._lock:
            items = list(reversed(self._entries))
        out: List[Dict[str, Any]] = []
        contour_q = str(contour or "").strip().lower()
        role_q = str(role_tag or "").strip().lower()
        for e in items:
            if contour_q:
                e_cont = str(e.get("contour") or "").strip().lower()
                if contour_q not in e_cont:
                    continue
            if role_q:
                e_role = str(e.get("role_tag") or "").strip().lower()
                if role_q != e_role:
                    continue
            if account:
                q_low = account.lower()
                hay = f"{e.get('account', '')} {e.get('channel', '')} {e.get('contour', '')} {e.get('role_tag', '')} {e.get('model', '')}".lower()
                if q_low not in hay:
                    continue
            if status and status.lower() != str(e.get("status", "")).lower():
                continue
            out.append({
                "request_id": e["request_id"],
                "task_id": e.get("task_id") or e["request_id"],
                "timestamp": e["timestamp"],
                "account": e["account"],
                "channel": e.get("channel") or "gemini-web",
                "contour": e.get("contour") or "google:gemini-web",
                "role_tag": e.get("role_tag"),
                "route_stage": e.get("route_stage"),
                "route_reason": e.get("route_reason"),
                "model": e["model"],
                "tier": e.get("tier"),
                "deprecated": bool(e.get("deprecated", False)),
                "stage": e["stage"],
                "status": e["status"],
                "duration_ms": e["duration_ms"],
                "latency_ms": e.get("latency_ms", e["duration_ms"]),
                "prompt_chars": e["prompt_chars"],
                "response_chars": e["response_chars"],
                "tokens": e.get("tokens"),
                "payload_captured": bool(e.get("payload_captured", False)),
                "prompt_preview": (e["prompt_text"] or "")[:160],
                "response_preview": (e["response_text"] or "")[:160],
                "extracted_files": list(e.get("extracted_files") or []),
                "vram_placement": e.get("vram_placement"),
                "vram_placement_label": e.get("vram_placement_label"),
                "vram_ratio": e.get("vram_ratio"),
                "tok_per_sec": e.get("tok_per_sec"),
                "placement_hint": e.get("placement_hint"),
                "local_llm_profile": e.get("local_llm_profile"),
                "error": e["error"],
            })
            if len(out) >= limit:
                break
        return out

    def get_detail(self, request_id: str) -> Optional[Dict[str, Any]]:
        with self._lock:
            entry = self._by_id.get(request_id)
            return dict(entry) if entry else None


web_session_inspector = WebSessionInspector(max_entries=50)


class BrowserSessionEngine:
    def __init__(self):
        from core.config import get_data_dir, is_isolated_workspace_active
        if is_isolated_workspace_active():
            self.profile_dir = (get_data_dir() / "browser_profile").resolve()
        else:
            raw_user_data = Path(config.browser.user_data_dir)
            if not raw_user_data.is_absolute():
                self.profile_dir = (get_runtime_cwd() / raw_user_data).resolve()
            else:
                self.profile_dir = raw_user_data.resolve()
        self.headless = config.browser.headless
        self.max_active_contexts: int = getattr(config.browser, "max_active_contexts", 3)
        self.playwright = None
        self._contexts: Dict[str, Any] = {}
        self._locks: Dict[Tuple[str, int], asyncio.Lock] = {}
        self._loop_locks: Dict[int, asyncio.Lock] = {}
        self._last_used: Dict[str, float] = {}
        self._tab_last_finish: Dict[str, float] = {}
        self._pages: Dict[str, Any] = {}
        self._drivers: Dict[str, BaseDriver] = {}
        self.active_provider = config.browser.provider
        self.is_ready = False
        self.mock_driver = MockDriver()
        self.keepalive_task = None
        self._bridge_is_connected_cb = None
        self._bridge_send_cb = None

    def set_bridge_callbacks(self, is_connected=None, send_prompt=None) -> None:
        """Registers Browser Bridge WebSocket callbacks from main.py."""
        self._bridge_is_connected_cb = is_connected
        self._bridge_send_cb = send_prompt

    def is_bridge_connected(self) -> bool:
        if self._bridge_is_connected_cb:
            try:
                return bool(self._bridge_is_connected_cb())
            except Exception:
                return False
        return False

    def _has_existing_bridge_profile(self) -> bool:
        try:
            from core.browser_launcher import browser_launcher
            return browser_launcher.has_existing_profile() is not None
        except Exception:
            return False

    def _is_bridge_browser_running(self) -> bool:
        try:
            from core.browser_launcher import browser_launcher
            return browser_launcher.is_running()
        except Exception:
            return False

    async def _wait_for_bridge_ws(self, timeout: float = 4.0) -> bool:
        deadline = time.monotonic() + max(0.2, timeout)
        while time.monotonic() < deadline:
            if self.is_bridge_connected():
                return True
            if not self._is_bridge_browser_running():
                return False
            await asyncio.sleep(0.25)
        return self.is_bridge_connected()

    @staticmethod
    def _create_driver_for_provider(provider: str, page: Any) -> BaseDriver:
        if provider in ("aistudio-web", "aistudio", "aistudio_web"):
            return AIStudioWebDriver(page)
        if provider == "chatgpt":
            return ChatGPTDriver(page)
        if provider == "claude":
            return ClaudeDriver(page)
        if provider == "deepseek":
            return DeepSeekDriver(page)
        if provider == "qwen":
            return QwenDriver(page)
        if provider == "grok":
            return GrokDriver(page)
        return GeminiDriver(page)

    async def _enforce_tab_human_cooldown(self, tab_key: str) -> float:
        """Applies randomized human-rhythm delay (default 12-25s) between consecutive prompts on the same tab."""
        try:
            min_s = float(os.getenv("ZCA_TAB_COOLDOWN_MIN_SEC", str(getattr(config.browser, "tab_cooldown_min_sec", 12.0))))
        except Exception:
            min_s = 12.0
        try:
            max_s = float(os.getenv("ZCA_TAB_COOLDOWN_MAX_SEC", str(getattr(config.browser, "tab_cooldown_max_sec", 25.0))))
        except Exception:
            max_s = 25.0
        min_s = max(0.0, min_s)
        max_s = max(min_s, max_s)
        if max_s <= 0.0:
            return 0.0
        last_ts = self._tab_last_finish.get(tab_key)
        if last_ts is None:
            return 0.0
        target_gap = random.uniform(min_s, max_s)
        elapsed = time.monotonic() - last_ts
        if elapsed < target_gap:
            delay = target_gap - elapsed
            await asyncio.sleep(delay)
            return delay
        return 0.0

    @staticmethod
    async def _get_or_open_cdp_tab(ctx: Any, prov: str, target_url: str) -> Any:
        """Keeps AI Studio and Gemini Chat isolated in separate tabs."""
        pages = list(getattr(ctx, "pages", None) or [])
        if prov in ("aistudio-web", "aistudio", "aistudio_web"):
            for p in pages:
                if "aistudio.google.com" in (getattr(p, "url", "") or ""):
                    return p
            for p in pages:
                u = getattr(p, "url", "") or ""
                if not u or u == "about:blank":
                    return p
            return await ctx.new_page()
        if prov == "gemini":
            for p in pages:
                if "gemini.google.com" in (getattr(p, "url", "") or ""):
                    return p
            for p in pages:
                u = getattr(p, "url", "") or ""
                if "aistudio.google.com" not in u:
                    return p
            return await ctx.new_page()
        return pages[0] if pages else await ctx.new_page()

    @staticmethod
    async def _reset_hung_cdp_page(ctx: Any, page: Any, target_url: str) -> None:
        """Closes or resets a hung CDP tab after TimeoutError/CancelledError so the next query gets a clean context."""
        if not page:
            return
        try:
            is_closed_fn = getattr(page, "is_closed", None)
            if callable(is_closed_fn) and is_closed_fn():
                return
        except Exception:
            pass
        try:
            pages = list(getattr(ctx, "pages", None) or [])
            if len(pages) > 1 and hasattr(page, "close"):
                await asyncio.wait_for(page.close(), timeout=4.0)
                return
        except Exception:
            pass
        try:
            if hasattr(page, "goto"):
                await asyncio.wait_for(page.goto("about:blank", wait_until="domcontentloaded", timeout=5000), timeout=6.0)
                await asyncio.wait_for(page.goto(target_url, wait_until="domcontentloaded", timeout=10000), timeout=12.0)
        except Exception:
            pass

    async def query_aistudio(
        self,
        prompt: str,
        model_id: str,
        *,
        system_instructions: Optional[str] = None,
        thinking_level: Optional[str] = None,
        structured_output: bool = False,
        min_output_length: int = 65536,
        fallback_models: Optional[List[str]] = None,
        stage: str = "aistudio_web",
        task_id: Optional[str] = None,
        role_tag: Optional[str] = None,
    ) -> str:
        """Executes a prompt in an isolated AI Studio tab with per_tab_concurrency=1 and fail-fast cooldown."""
        assert_model_not_blocked(model_id)
        from core.browser_launcher import browser_launcher
        from core.mesh import mesh
        import uuid

        target_url = PROVIDER_URLS["aistudio-web"]
        req_corr_id = task_id or f"aistudio-{uuid.uuid4().hex[:12]}"
        lock = self._get_lock("tab:aistudio-web")
        async with lock:
            await self._enforce_tab_human_cooldown("aistudio-web")
            cdp_url = await browser_launcher.ensure_cdp_running(url=target_url, timeout=15.0)
            if not cdp_url:
                raise RuntimeError("Не удалось запустить изолированный Chrome (CDP) для AI Studio.")

            t0 = time.monotonic()
            web_session_inspector.record_start(
                req_corr_id,
                account="aistudio-web",
                model=model_id,
                prompt_text=prompt,
                stage=stage,
                task_id=req_corr_id,
                channel="aistudio-web",
                contour="google:aistudio",
                role_tag=role_tag,
            )
            await self._ensure_playwright()
            browser = await self.playwright.chromium.connect_over_cdp(cdp_url)
            ctx = None
            page = None
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await self._get_or_open_cdp_tab(ctx, "aistudio-web", target_url)
                driver = AIStudioWebDriver(page)
                if not await driver.is_authenticated():
                    raise AIStudioRateLimitError(
                        "Веб-сессия AI Studio не авторизована в Isolated Chrome (CDP)."
                    )
                ext_timeout = float(os.getenv("ZCA_WEB_WATCHDOG_TIMEOUT_S", "165")) + 15.0
                try:
                    response = await asyncio.wait_for(
                        driver.send_prompt(
                            prompt,
                            model=model_id,
                            system_instructions=system_instructions,
                            thinking_level=thinking_level,
                            structured_output=structured_output,
                            min_output_length=min_output_length,
                            fallback_models=fallback_models,
                        ),
                        timeout=ext_timeout,
                    )
                except asyncio.TimeoutError as to_err:
                    elapsed_s = max(1, int(round(time.monotonic() - t0)))
                    raw_to = str(to_err).strip()
                    to_msg = raw_to if raw_to else f"Watchdog: AI Studio не ответила за {elapsed_s}s (лимит {int(ext_timeout)}s)"
                    await self._reset_hung_cdp_page(ctx, page, target_url)
                    raise AIStudioRateLimitError(to_msg) from to_err
                browser_launcher.touch_activity()
                dur_ms = int((time.monotonic() - t0) * 1000)
                web_session_inspector.record_finish(
                    req_corr_id, status="done", duration_ms=dur_ms, response_text=str(response or "")
                )
                try:
                    mesh.record_channel_call("google:aistudio", model=model_id, success=True, latency_ms=dur_ms)
                except Exception:
                    pass
                return response
            except asyncio.CancelledError:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                mesh.mark_contour_cooldown("google:aistudio", cooldown_seconds=180.0, reason="cdp_step_timeout", model_id=model_id)
                try:
                    mesh.record_channel_call(
                        "google:aistudio", model=model_id, success=False, latency_ms=elapsed_ms, error="cdp_step_timeout", trip_immediately=True
                    )
                except Exception:
                    pass
                web_session_inspector.record_finish(
                    req_corr_id,
                    status="error",
                    duration_ms=elapsed_ms,
                    error=f"Watchdog: запрос AI Studio отменён по таймауту шага ({max(1, elapsed_ms // 1000)}s)",
                )
                await self._reset_hung_cdp_page(ctx, page, target_url)
                raise
            except AIStudioRateLimitError as rl_err:
                from core.config import normalize_model_id
                cd_min = float(getattr(config.browser, "aistudio_cooldown_min_sec", 900.0))
                cd_max = float(getattr(config.browser, "aistudio_cooldown_max_sec", 3600.0))
                cd_dur = random.uniform(cd_min, max(cd_min, cd_max))
                mesh.mark_channel_cooldown("aistudio-web", cooldown_seconds=cd_dur, reason=str(rl_err))
                norm_m = normalize_model_id(model_id)
                if norm_m:
                    mesh.mark_channel_cooldown(f"aistudio-web:{norm_m}", cooldown_seconds=cd_dur, reason=str(rl_err))
                try:
                    mesh.record_channel_call(
                        "google:aistudio",
                        model=model_id,
                        success=False,
                        latency_ms=int((time.monotonic() - t0) * 1000),
                        error=str(rl_err),
                        base_cooldown_sec=cd_dur,
                        trip_immediately=True,
                    )
                except Exception:
                    pass
                web_session_inspector.record_finish(
                    req_corr_id,
                    status="error",
                    duration_ms=int((time.monotonic() - t0) * 1000),
                    response_text=str(rl_err),
                    error=str(rl_err),
                )
                raise
            except Exception as exc:
                web_session_inspector.record_finish(
                    req_corr_id, status="error", duration_ms=int((time.monotonic() - t0) * 1000), error=str(exc)
                )
                raise
            finally:
                self._tab_last_finish["aistudio-web"] = time.monotonic()
                try:
                    await browser.close()
                except Exception:
                    pass

    async def _ensure_playwright(self) -> None:
        if not self.playwright:
            from playwright.async_api import async_playwright
            self.playwright = await async_playwright().start()

    async def ping_cdp(self, cdp_url: str, provider: str = "gemini") -> tuple[bool, str]:
        """Verifies CDP endpoint and page authentication without launching a second Chrome."""
        from core.browser_launcher import browser_launcher
        if not await asyncio.to_thread(browser_launcher.is_cdp_ready, 2.0):
            return False, "Isolated Chrome (CDP) не отвечает"
        browser_launcher.touch_activity()
        try:
            await self._ensure_playwright()
            browser = await self.playwright.chromium.connect_over_cdp(cdp_url)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                driver = self._create_driver_for_provider(provider, page)
                is_auth = await driver.is_authenticated()
                if is_auth:
                    return True, "Isolated Chrome (CDP)"
                return False, "Isolated Chrome (CDP): требуется авторизация (нажмите Вход)"
            finally:
                await browser.close()
        except Exception as exc:
            return False, f"Isolated Chrome (CDP) ошибка: {exc}"

    async def discover_web_models(
        self,
        cdp_url: Optional[str] = None,
        providers: Optional[List[str]] = None,
        account_id: Optional[str] = None,
    ) -> Dict[str, Any]:
        """
        Reads live available model lists from authenticated CDP tabs (gemini-web / aistudio-web),
        saves them into Data Dir `discovered_web_models.json`, and never overwrites QuotaMesh cooldowns.
        """
        from core.browser_launcher import browser_launcher
        from core.model_catalog import save_discovered_web_models

        target_cdp = cdp_url or browser_launcher.get_cdp_url()
        if not target_cdp or not await asyncio.to_thread(browser_launcher.is_cdp_ready, 2.0):
            return {
                "ok": False,
                "discovered": [],
                "channels": {},
                "errors": ["Isolated Chrome (CDP) не отвечает"],
            }

        target_provs = list(providers or ["gemini", "aistudio-web"])
        channels_found: Dict[str, List[str]] = {}
        all_found: List[str] = []
        errors: List[str] = []

        browser_launcher.touch_activity()
        try:
            await self._ensure_playwright()
            browser = await self.playwright.chromium.connect_over_cdp(target_cdp)
            try:
                ctx = browser.contexts[0] if browser.contexts else None
                if ctx is None:
                    return {
                        "ok": False,
                        "discovered": [],
                        "channels": {},
                        "errors": ["Нет открытого контекста CDP Chrome"],
                    }
                for prov in target_provs:
                    ch_key = "aistudio-web" if prov in ("aistudio-web", "aistudio", "aistudio_web") else "gemini-web"
                    target_url = (
                        "https://aistudio.google.com/prompts/new_chat"
                        if ch_key == "aistudio-web"
                        else "https://gemini.google.com/app"
                    )
                    try:
                        page = await self._get_or_open_cdp_tab(ctx, prov, target_url)
                        driver = self._create_driver_for_provider(prov, page)
                        if not hasattr(driver, "list_available_models"):
                            continue
                        is_auth = await driver.is_authenticated()
                        if not is_auth:
                            errors.append(f"{ch_key}: требуется авторизация")
                            continue
                        raw_models = await driver.list_available_models()
                        saved, _ = save_discovered_web_models(ch_key, raw_models, account_id=account_id)
                        channels_found[ch_key] = saved
                        for m in saved:
                            if m not in all_found:
                                all_found.append(m)
                    except Exception as exc:
                        errors.append(f"{ch_key}: {exc}")
            finally:
                await browser.close()
        except Exception as exc:
            errors.append(str(exc))

        return {
            "ok": bool(all_found),
            "discovered": all_found,
            "channels": channels_found,
            "errors": errors,
        }

    async def _execute_cdp_query(
        self,
        prompt: str,
        model_id: str,
        target_acc: str,
        prov: str,
        stage: str = "cdp",
        role_tag: Optional[str] = None,
    ) -> str:
        """Executes a prompt via on-demand isolated background Chrome over CDP."""
        assert_model_not_blocked(model_id)
        from core.browser_launcher import browser_launcher
        from core.config import resolve_contour
        target_url = PROVIDER_URLS.get(prov, "https://gemini.google.com/app")
        cdp_url = await browser_launcher.ensure_cdp_running(url=target_url, timeout=15.0)
        if not cdp_url:
            self._record_web_failure(prov, target_acc, cooldown_seconds=120.0, reason="cdp_launch_failed", model_id=model_id)
            raise RuntimeError(f"Не удалось запустить изолированный Chrome (CDP) для '{target_acc}' ({prov}).")

        logger.info(f"[ENGINE] Routing '{target_acc}' ({prov}) via Isolated Chrome (CDP) at {cdp_url}")
        import uuid
        req_corr_id = f"cdp-{uuid.uuid4().hex[:12]}"
        eff_contour = resolve_contour(provider=prov, channel="cdp", account_id=target_acc)
        lock = self._get_lock(f"tab:{prov}:{target_acc}")
        async with lock:
            await self._enforce_tab_human_cooldown(prov)
            t0 = time.monotonic()
            web_session_inspector.record_start(
                req_corr_id,
                account=target_acc,
                model=model_id,
                prompt_text=prompt,
                stage=stage,
                channel=f"{prov}-web" if prov == "gemini" else prov,
                contour=eff_contour,
                role_tag=role_tag,
            )
            await self._ensure_playwright()
            browser = await self.playwright.chromium.connect_over_cdp(cdp_url)
            ctx = None
            page = None
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = await self._get_or_open_cdp_tab(ctx, prov, target_url)
                driver = self._create_driver_for_provider(prov, page)
                if not await driver.is_authenticated():
                    self._record_web_failure(prov, target_acc, cooldown_seconds=180.0, reason="auth_required", model_id=model_id)
                    raise RuntimeError(
                        f"Веб-сессия '{target_acc}' ({prov}) не авторизована в Isolated Chrome (CDP). Нажмите 'Вход'."
                    )
                ext_timeout = float(os.getenv("ZCA_WEB_WATCHDOG_TIMEOUT_S", "165")) + 15.0
                try:
                    response = await asyncio.wait_for(driver.send_prompt(prompt), timeout=ext_timeout)
                except asyncio.TimeoutError as to_err:
                    elapsed_s = max(1, int(round(time.monotonic() - t0)))
                    raw_to = str(to_err).strip()
                    to_msg = (
                        f"{raw_to} (elapsed={elapsed_s}s)"
                        if raw_to
                        else f"Watchdog: веб-сессия '{target_acc}' ({prov}) не ответила за {elapsed_s}s (лимит {int(ext_timeout)}s)"
                    )
                    raise TimeoutError(to_msg) from to_err
                browser_launcher.touch_activity()
                self._last_used[target_acc] = time.time()
                self._record_web_success(prov, target_acc)
                web_session_inspector.record_finish(
                    req_corr_id, status="done", duration_ms=int((time.monotonic() - t0) * 1000), response_text=str(response or "")
                )
                return response
            except asyncio.CancelledError:
                elapsed_ms = int((time.monotonic() - t0) * 1000)
                self._record_web_failure(prov, target_acc, cooldown_seconds=120.0, reason="cdp_step_timeout", model_id=model_id)
                web_session_inspector.record_finish(
                    req_corr_id,
                    status="error",
                    duration_ms=elapsed_ms,
                    error=f"Watchdog: CDP запрос '{target_acc}' отменён по таймауту шага ({max(1, elapsed_ms // 1000)}s)",
                )
                await self._reset_hung_cdp_page(ctx, page, target_url)
                raise
            except Exception as e:
                cd_sec = 300.0 if isinstance(e, TimeoutError) else None
                self._record_web_failure(prov, target_acc, cooldown_seconds=cd_sec, reason=str(e), model_id=model_id)
                web_session_inspector.record_finish(
                    req_corr_id, status="error", duration_ms=int((time.monotonic() - t0) * 1000), error=str(e)
                )
                if isinstance(e, TimeoutError):
                    await self._reset_hung_cdp_page(ctx, page, target_url)
                if isinstance(e, RuntimeError):
                    raise
                raise RuntimeError(f"Ошибка Isolated Chrome (CDP) для '{target_acc}' ({prov}): {e}") from e
            finally:
                self._tab_last_finish[prov] = time.monotonic()
                try:
                    await browser.close()
                except Exception:
                    pass

    async def _execute_bridge_query(
        self,
        prompt: str,
        model_id: str,
        target_acc: str,
        prov: str,
        request_id: Optional[str] = None,
        stage: str = "bridge_ws",
        role_tag: Optional[str] = None,
    ) -> str:
        """Executes a prompt over active Browser Bridge WebSocket (Priority 1) with per_tab_concurrency=1."""
        import inspect
        import uuid
        from core.config import resolve_contour
        req_corr_id = request_id or f"cb-{uuid.uuid4().hex[:12]}"
        eff_contour = resolve_contour(provider=prov, channel="bridge_ws", account_id=target_acc)
        lock = self._get_lock(f"bridge:{target_acc}")
        logger.info(f"[ENGINE] Routing '{target_acc}' ({prov}) via Browser Bridge (WS) req={req_corr_id}")
        t0 = time.monotonic()
        started_recorded = False
        try:
            ext_timeout = float(os.getenv("ZCA_WEB_WATCHDOG_TIMEOUT_S", "165")) + 15.0
            async with lock:
                t0 = time.monotonic()
                web_session_inspector.record_start(
                    req_corr_id,
                    account=target_acc,
                    model=model_id,
                    prompt_text=prompt,
                    stage=stage,
                    channel=f"{prov}-web" if prov == "gemini" else prov,
                    contour=eff_contour,
                    role_tag=role_tag,
                )
                started_recorded = True
                sig = inspect.signature(self._bridge_send_cb)
                try:
                    if len(sig.parameters) >= 3 or any(p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()):
                        bridge_res = await asyncio.wait_for(
                            self._bridge_send_cb(prompt, model_id, request_id=req_corr_id),
                            timeout=ext_timeout,
                        )
                    else:
                        bridge_res = await asyncio.wait_for(
                            self._bridge_send_cb(prompt, model_id),
                            timeout=ext_timeout,
                        )
                except asyncio.TimeoutError as to_err:
                    elapsed_s = max(1, int(round(time.monotonic() - t0)))
                    self._record_web_failure(prov, target_acc, cooldown_seconds=300.0, reason="bridge_watchdog_timeout", model_id=model_id)
                    raw_to = str(to_err).strip()
                    to_msg = raw_to if raw_to else f"Watchdog: Browser Bridge не ответил за {elapsed_s}s (лимит {int(ext_timeout)}s)"
                    raise TimeoutError(to_msg) from to_err
            if isinstance(bridge_res, dict) and bridge_res.get("ok"):
                self._last_used[target_acc] = time.time()
                self._record_web_success(prov, target_acc)
                txt = str(bridge_res.get("text") or "")
                web_session_inspector.record_finish(
                    req_corr_id, status="done", duration_ms=int((time.monotonic() - t0) * 1000), response_text=txt
                )
                return txt
            self._record_web_failure(prov, target_acc, cooldown_seconds=120.0 if (isinstance(bridge_res, dict) and bridge_res.get("auth_required")) else None, reason="bridge_error", model_id=model_id)
            if isinstance(bridge_res, dict) and bridge_res.get("auth_required"):
                raise RuntimeError(
                    f"Веб-сессия '{target_acc}' ({prov}) не авторизована. Повторите вход через браузер."
                )
            err_msg = bridge_res.get("error") if isinstance(bridge_res, dict) else None
            raise RuntimeError(err_msg or f"Ошибка Browser Bridge для '{target_acc}' ({prov})")
        except Exception as exc:
            if started_recorded:
                web_session_inspector.record_finish(
                    req_corr_id, status="error", duration_ms=int((time.monotonic() - t0) * 1000), error=str(exc)
                )
            raise

    @property
    def context(self):
        if self._contexts:
            return next(iter(self._contexts.values()))
        return None

    @context.setter
    def context(self, val):
        if val is None:
            self._contexts.clear()
        else:
            self._contexts["default"] = val

    @property
    def page(self):
        if self._pages:
            return next(iter(self._pages.values()))
        return None

    @page.setter
    def page(self, val):
        if val is None:
            self._pages.clear()
        else:
            self._pages["default"] = val

    @property
    def lock(self) -> asyncio.Lock:
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        if loop_id not in self._loop_locks:
            self._loop_locks[loop_id] = asyncio.Lock()
        return self._loop_locks[loop_id]

    def _get_lock(self, account_id: str) -> asyncio.Lock:
        try:
            loop_id = id(asyncio.get_running_loop())
        except RuntimeError:
            loop_id = 0
        key = (account_id, loop_id)
        if key not in self._locks:
            self._locks[key] = asyncio.Lock()
        return self._locks[key]

    async def initialize(self):
        """Initializes the background browser runtime in lazy standby mode without pre-locking profiles."""
        try:
            from playwright.async_api import async_playwright
            if not self.playwright:
                self.playwright = await async_playwright().start()
            self.is_ready = True
            logger.info("[ENGINE] Playwright browser runtime ready in lazy multi-account standby mode.")
            self.keepalive_task = asyncio.create_task(self._keepalive_loop())
        except Exception as e:
            logger.warning(f"[ENGINE-WARN] Could not initialize Playwright runtime ({e}). Running in Standby mode.")
            self.is_ready = False

    async def close_account(self, account_id: str):
        """Cleanly closes browser context for a specific account without affecting others."""
        ctx = self._contexts.pop(account_id, None)
        self._pages.pop(account_id, None)
        self._drivers.pop(account_id, None)
        self._last_used.pop(account_id, None)
        if ctx:
            try:
                await ctx.close()
                logger.info(f"[ENGINE] Successfully closed browser context for account '{account_id}'")
            except Exception as e:
                logger.warning(f"[ENGINE] Error closing context for '{account_id}': {e}")

    async def ensure_bridge_or_browser_ready(self) -> bool:
        """Auto-launches background Browser Bridge browser when enabled and bridge WS is offline."""
        if self.is_bridge_connected():
            return True
        if self._is_bridge_browser_running():
            return await self._wait_for_bridge_ws(timeout=4.0)
        if not getattr(config.browser, "auto_launch_browser", True):
            return False
        if self._bridge_send_cb is None and self.playwright is not None:
            return False
        if self.playwright is not None and not self._has_existing_bridge_profile():
            return False
        try:
            from core.browser_launcher import browser_launcher
            return await browser_launcher.ensure_background_running(timeout=5.0)
        except Exception as exc:
            logger.debug(f"[ENGINE] BrowserLauncher auto-launch skipped: {exc}")
            return False

    async def ensure_account_ready(self, account_id: str) -> bool:
        """Initializes or reconnects browser context for a specific account ID."""
        acc_id = account_id.strip()
        lock = self._get_lock(acc_id)
        async with lock:
            return await self._ensure_account_ready_unlocked(acc_id)

    @staticmethod
    def _infer_web_provider(model_or_account: str) -> str:
        low = (model_or_account or "").strip().lower()
        if "deepseek" in low:
            return "deepseek"
        if "qwen" in low or "qwq" in low:
            return "qwen"
        if "grok" in low:
            return "grok"
        if "chatgpt" in low or "gpt" in low:
            return "chatgpt"
        if "claude" in low:
            return "claude"
        return "gemini"

    def _get_account_provider(self, account_id: str, model_id: str = "") -> str:
        try:
            from core.healer import config_healer
            cfg, _ = config_healer.load_or_create()
            acc = next((a for a in cfg.accounts if a.id == account_id), None)
            if acc and acc.provider:
                return acc.provider.strip().lower()
        except Exception:
            pass
        return self._infer_web_provider(f"{account_id} {model_id}")

    @staticmethod
    def _record_web_success(provider: str, account_id: str) -> None:
        try:
            from core.mesh import mesh
            mesh.record_web_success(provider, account_id)
        except Exception:
            pass

    @staticmethod
    def _record_web_failure(
        provider: str,
        account_id: str,
        cooldown_seconds: Optional[float] = None,
        reason: str = "",
        model_id: Optional[str] = None,
    ) -> None:
        try:
            from core.mesh import mesh
            mesh.record_web_failure(
                provider,
                account_id,
                cooldown_seconds=cooldown_seconds,
                reason=reason,
                model_id=model_id,
            )
        except Exception:
            pass

    async def _ensure_account_ready_unlocked(self, account_id: str) -> bool:
        """Initializes or reconnects browser context for account_id (caller must hold self._get_lock)."""
        acc_id = account_id.strip()
        if acc_id in self._contexts:
            page = self._pages.get(acc_id)
            if page and not page.is_closed():
                self._last_used[acc_id] = time.time()
                return True
            # Stale or closed, clean up before re-launching
            await self.close_account(acc_id)

        from core.healer import config_healer
        cfg, _ = config_healer.load_or_create()
        acc = next((a for a in cfg.accounts if a.id == acc_id), None)
        provider = (acc.provider.strip().lower() if acc and acc.provider else self._infer_web_provider(acc_id))
        p_dir_rel = acc.profile_dir if (acc and acc.profile_dir) else f"browser_profiles/{acc_id}"

        profile_path = (get_runtime_cwd() / p_dir_rel).resolve()
        profile_path.mkdir(parents=True, exist_ok=True)

        # LRU Eviction check
        if len(self._contexts) >= self.max_active_contexts:
            candidates = [aid for aid in self._last_used if aid != acc_id and aid in self._contexts]
            if candidates:
                lru_id = min(candidates, key=self._last_used.get)
                logger.info(f"[ENGINE] LRU limit reached ({self.max_active_contexts}). Evicting account '{lru_id}'...")
                await self.close_account(lru_id)

        if not self.playwright:
            try:
                from playwright.async_api import async_playwright
                self.playwright = await async_playwright().start()
            except Exception as pw_err:
                logger.error(f"[ENGINE] Could not start playwright: {pw_err}")
                return False

        proxy_server = resolve_http_proxy(getattr(acc, "proxy", "auto") if acc else "auto")
        proxy_cfg = {"server": proxy_server} if proxy_server else None

        launch_args = [
            "--disable-blink-features=AutomationControlled",
            "--no-first-run",
            "--no-default-browser-check",
            "--disable-infobars"
        ]
        is_frozen = getattr(sys, "frozen", False)
        channels = ["chrome", "msedge"] if is_frozen else ["chrome", "msedge", None]

        context = None
        last_err = None
        for channel in channels:
            try:
                kwargs = {
                    "user_data_dir": str(profile_path),
                    "headless": self.headless,
                    "viewport": {"width": 1280, "height": 800},
                    "args": launch_args,
                    "ignore_default_args": ["--enable-automation"]
                }
                if channel:
                    kwargs["channel"] = channel
                if proxy_cfg:
                    kwargs["proxy"] = proxy_cfg
                context = await self.playwright.chromium.launch_persistent_context(**kwargs)
                break
            except Exception as e:
                last_err = e
                continue

        if not context:
            logger.error(f"[ENGINE] Failed to launch context for '{acc_id}': {last_err}")
            return False

        try:
            await context.add_init_script("""
                Object.defineProperty(navigator, 'webdriver', {
                    get: () => undefined
                });
            """)
        except Exception:
            pass

        page = context.pages[0] if context.pages else await context.new_page()
        target_url = PROVIDER_URLS.get(provider, "https://gemini.google.com/app")
        if page.url == "about:blank":
            try:
                await page.goto(target_url, wait_until="domcontentloaded", timeout=25000)
            except Exception as nav_e:
                logger.warning(f"[ENGINE] Initial navigation for '{acc_id}' timed out or errored: {nav_e}")

        if provider == "chatgpt":
            driver = ChatGPTDriver(page)
        elif provider == "claude":
            driver = ClaudeDriver(page)
        elif provider == "deepseek":
            driver = DeepSeekDriver(page)
        elif provider == "qwen":
            driver = QwenDriver(page)
        elif provider == "grok":
            driver = GrokDriver(page)
        else:
            driver = GeminiDriver(page)

        self._contexts[acc_id] = context
        self._pages[acc_id] = page
        self._drivers[acc_id] = driver
        self._last_used[acc_id] = time.time()
        self.is_ready = True
        logger.info(f"[ENGINE] Account '{acc_id}' ready (channel={channel or 'chromium'}, profile={profile_path})")
        return True

    def get_driver(self, account_id: str) -> BaseDriver:
        return self._drivers.get(account_id, self.mock_driver)

    def resolve_target_account(self, model_id: str, account_id: Optional[str] = None) -> Optional[str]:
        prov = self._infer_web_provider(model_id)
        try:
            from core.mesh import mesh
            contour = mesh._provider_to_contour(prov)
            if mesh.is_contour_in_cooldown(contour, model_id=model_id)[0]:
                return None
            if account_id:
                if mesh.is_web_account_in_cooldown(prov, account_id, model_id=model_id)[0]:
                    return None
                return account_id
            if mesh.has_web_pool(prov):
                return mesh.get_active_web_account(prov)
        except Exception:
            if account_id:
                return account_id

        if account_id:
            return account_id

        from core.healer import config_healer
        cfg, _ = config_healer.load_or_create()
        matching = [
            a for a in cfg.accounts
            if a.provider == prov and a.auth_type == "browser_session" and a.status == "active"
        ]
        if matching:
            return matching[0].id
        return None

    async def _keepalive_loop(self):
        """Periodically pings active web sessions every 90 minutes to keep cookies fresh."""
        while True:
            try:
                await asyncio.sleep(5400)  # 90 minutes
                active_ids = list(self._contexts.keys())
                for aid in active_ids:
                    page = self._pages.get(aid)
                    if page and not page.is_closed():
                        lock = self._get_lock(aid)
                        async with lock:
                            logger.info(f"[KEEP-ALIVE] Refreshing web subscription session for '{aid}'...")
                            if "gemini.google.com" in page.url:
                                await page.goto("https://gemini.google.com/app", wait_until="domcontentloaded", timeout=20000)
                            elif "chatgpt.com" in page.url:
                                await page.goto("https://chatgpt.com", wait_until="domcontentloaded", timeout=20000)
                            elif "deepseek.com" in page.url:
                                await page.goto("https://chat.deepseek.com", wait_until="domcontentloaded", timeout=20000)
                            elif "qwen.ai" in page.url:
                                await page.goto("https://chat.qwen.ai", wait_until="domcontentloaded", timeout=20000)
                            elif "grok.com" in page.url:
                                await page.goto("https://grok.com", wait_until="domcontentloaded", timeout=20000)
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.debug(f"[KEEP-ALIVE-WARN] Could not ping sessions: {e}")

    async def close(self):
        """Gracefully closes all browser contexts and stops playwright runtime."""
        if self.keepalive_task:
            self.keepalive_task.cancel()
        for aid in list(self._contexts.keys()):
            await self.close_account(aid)
        if self.playwright:
            try:
                await self.playwright.stop()
            except Exception:
                pass
            self.playwright = None
        self.is_ready = False

    async def query(
        self,
        prompt: str,
        model_id: str,
        account_id: Optional[str] = None,
        *,
        stage: str = "cdp",
        role_tag: Optional[str] = None,
    ) -> str:
        """Executes query through selected account driver with strict error reporting."""
        assert_model_not_blocked(model_id)
        if (model_id or "").strip().lower() == "mock-test":
            return await self.mock_driver.send_prompt(prompt)

        target_acc = self.resolve_target_account(model_id, account_id)
        if not target_acc:
            prov_guess = self._infer_web_provider(model_id)
            try:
                from core.mesh import mesh
                contour = mesh._provider_to_contour(prov_guess)
                in_cd, cd_reason = (
                    mesh.is_web_account_in_cooldown(prov_guess, account_id, model_id=model_id)
                    if account_id
                    else mesh.is_contour_in_cooldown(contour, model_id=model_id)
                )
                if in_cd or mesh.has_web_pool(prov_guess):
                    raise RuntimeError(
                        f"Веб-контур '{contour}' (модель '{model_id}') временно в кулдауне ({cd_reason or 'cooldown'})."
                    )
            except RuntimeError:
                raise
            except Exception:
                pass
            raise RuntimeError(
                f"Нет активной веб-сессии для модели '{model_id}'. Авторизуйте провайдера или укажите API-ключ."
            )

        prov = self._get_account_provider(target_acc, model_id)
        if self._bridge_send_cb is not None:
            if self.is_bridge_connected():
                return await self._execute_bridge_query(
                    prompt, model_id, target_acc, prov, stage=stage or "bridge_ws", role_tag=role_tag
                )
            if prov == "gemini":
                return await self._execute_cdp_query(
                    prompt, model_id, target_acc, prov, stage=stage or "cdp", role_tag=role_tag
                )

        await self.ensure_bridge_or_browser_ready()

        lock = self._get_lock(target_acc)
        async with lock:
            ready = await self._ensure_account_ready_unlocked(target_acc)
            if not ready:
                self._record_web_failure(prov, target_acc)
                raise RuntimeError(f"Веб-контекст аккаунта '{target_acc}' ({prov}) не удалось инициализировать.")

            driver = self.get_driver(target_acc)
            if driver == self.mock_driver:
                self._record_web_failure(prov, target_acc)
                raise RuntimeError(f"Веб-драйвер для аккаунта '{target_acc}' ({prov}) не инициализирован.")

            try:
                if not await driver.is_authenticated():
                    self._record_web_failure(prov, target_acc)
                    raise RuntimeError(
                        f"Веб-сессия '{target_acc}' ({prov}) не авторизована. Повторите вход через браузер."
                    )

                ext_timeout = float(os.getenv("ZCA_WEB_WATCHDOG_TIMEOUT_S", "165")) + 15.0
                try:
                    response = await asyncio.wait_for(driver.send_prompt(prompt), timeout=ext_timeout)
                except asyncio.TimeoutError as to_err:
                    raise TimeoutError(
                        f"Watchdog: веб-сессия '{target_acc}' ({prov}) не ответила за {int(ext_timeout)}s"
                    ) from to_err
                self._last_used[target_acc] = time.time()
                self._record_web_success(prov, target_acc)
                return response
            except Exception as e:
                self._record_web_failure(prov, target_acc)
                logger.error(f"[ENGINE-ERR] Driver execution failed on '{target_acc}' ({prov}): {e}")
                if isinstance(e, RuntimeError):
                    raise
                raise RuntimeError(f"Ошибка веб-сессии '{target_acc}' ({prov}): {e}") from e

    async def query_stream(
        self,
        prompt: str,
        model_id: str,
        account_id: Optional[str] = None,
        *,
        stage: str = "cdp",
        role_tag: Optional[str] = None,
    ) -> AsyncGenerator[str, None]:
        """Streams response tokens from web session without silent MockDriver fallback."""
        assert_model_not_blocked(model_id)
        if (model_id or "").strip().lower() == "mock-test":
            async for token in self.mock_driver.send_prompt_stream(prompt):
                yield token
            return

        target_acc = self.resolve_target_account(model_id, account_id)
        if not target_acc:
            prov_guess = self._infer_web_provider(model_id)
            try:
                from core.mesh import mesh
                contour = mesh._provider_to_contour(prov_guess)
                in_cd, cd_reason = (
                    mesh.is_web_account_in_cooldown(prov_guess, account_id, model_id=model_id)
                    if account_id
                    else mesh.is_contour_in_cooldown(contour, model_id=model_id)
                )
                if in_cd or mesh.has_web_pool(prov_guess):
                    raise RuntimeError(
                        f"Веб-контур '{contour}' (модель '{model_id}') временно в кулдауне ({cd_reason or 'cooldown'})."
                    )
            except RuntimeError:
                raise
            except Exception:
                pass
            raise RuntimeError(
                f"Нет активной веб-сессии для модели '{model_id}'. Авторизуйте провайдера или укажите API-ключ."
            )

        prov = self._get_account_provider(target_acc, model_id)
        if self._bridge_send_cb is not None:
            if self.is_bridge_connected():
                text = await self._execute_bridge_query(
                    prompt, model_id, target_acc, prov, stage=stage or "bridge_ws", role_tag=role_tag
                )
                yield text
                return
            if prov == "gemini":
                text = await self._execute_cdp_query(
                    prompt, model_id, target_acc, prov, stage=stage or "cdp", role_tag=role_tag
                )
                yield text
                return

        await self.ensure_bridge_or_browser_ready()

        lock = self._get_lock(target_acc)
        async with lock:
            ready = await self._ensure_account_ready_unlocked(target_acc)
            if not ready:
                self._record_web_failure(prov, target_acc)
                raise RuntimeError(f"Веб-контекст аккаунта '{target_acc}' ({prov}) не удалось инициализировать.")

            driver = self.get_driver(target_acc)
            if driver == self.mock_driver:
                self._record_web_failure(prov, target_acc)
                raise RuntimeError(f"Веб-драйвер для аккаунта '{target_acc}' ({prov}) не инициализирован.")

            try:
                if not await driver.is_authenticated():
                    self._record_web_failure(prov, target_acc)
                    raise RuntimeError(
                        f"Веб-сессия '{target_acc}' ({prov}) не авторизована. Повторите вход через браузер."
                    )

                async for token in driver.send_prompt_stream(prompt):
                    yield token

                self._last_used[target_acc] = time.time()
                self._record_web_success(prov, target_acc)
            except Exception as e:
                self._record_web_failure(prov, target_acc)
                logger.error(f"[ENGINE-ERR] Stream execution failed on '{target_acc}' ({prov}): {e}")
                if isinstance(e, RuntimeError):
                    raise
                raise RuntimeError(f"Ошибка стрима веб-сессии '{target_acc}' ({prov}): {e}") from e

engine = BrowserSessionEngine()
