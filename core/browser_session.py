"""
Browser Session Engine for zero-copy-agent.
Manages headless persistent contexts, driver lifecycle, stealth, proxy routing,
session keep-alive daemon (SKD), and LRU multi-account isolation.
"""
import asyncio
import os
import sys
import time
import logging
from pathlib import Path
from typing import AsyncGenerator, Optional, Dict, Any

from core.config import config, get_runtime_cwd
from core.providers import resolve_http_proxy
from core.drivers import (
    GeminiDriver,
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

class BrowserSessionEngine:
    def __init__(self):
        raw_user_data = Path(config.browser.user_data_dir)
        if not raw_user_data.is_absolute():
            self.profile_dir = (get_runtime_cwd() / raw_user_data).resolve()
        else:
            self.profile_dir = raw_user_data.resolve()
        self.headless = config.browser.headless
        self.max_active_contexts: int = getattr(config.browser, "max_active_contexts", 3)
        self.playwright = None
        self._contexts: Dict[str, Any] = {}
        self._locks: Dict[str, asyncio.Lock] = {}
        self._last_used: Dict[str, float] = {}
        self._pages: Dict[str, Any] = {}
        self._drivers: Dict[str, BaseDriver] = {}
        self.active_provider = config.browser.provider
        self.lock = asyncio.Lock()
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

    async def _execute_cdp_query(self, prompt: str, model_id: str, target_acc: str, prov: str) -> str:
        """Executes a prompt via on-demand isolated background Chrome over CDP."""
        from core.browser_launcher import browser_launcher
        target_url = PROVIDER_URLS.get(prov, "https://gemini.google.com/app")
        cdp_url = await browser_launcher.ensure_cdp_running(url=target_url, timeout=15.0)
        if not cdp_url:
            self._record_web_failure(prov, target_acc)
            raise RuntimeError(f"Не удалось запустить изолированный Chrome (CDP) для '{target_acc}' ({prov}).")

        logger.info(f"[ENGINE] Routing '{target_acc}' ({prov}) via Isolated Chrome (CDP) at {cdp_url}")
        lock = self._get_lock(target_acc)
        async with lock:
            await self._ensure_playwright()
            browser = await self.playwright.chromium.connect_over_cdp(cdp_url)
            try:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
                page = ctx.pages[0] if ctx.pages else await ctx.new_page()
                driver = self._create_driver_for_provider(prov, page)
                if not await driver.is_authenticated():
                    self._record_web_failure(prov, target_acc)
                    raise RuntimeError(
                        f"Веб-сессия '{target_acc}' ({prov}) не авторизована в Isolated Chrome (CDP). Нажмите 'Вход'."
                    )
                response = await driver.send_prompt(prompt)
                browser_launcher.touch_activity()
                self._last_used[target_acc] = time.time()
                self._record_web_success(prov, target_acc)
                return response
            except Exception as e:
                self._record_web_failure(prov, target_acc)
                if isinstance(e, TimeoutError):
                    try:
                        await page.goto(target_url, wait_until="domcontentloaded", timeout=15000)
                    except Exception:
                        pass
                if isinstance(e, RuntimeError):
                    raise
                raise RuntimeError(f"Ошибка Isolated Chrome (CDP) для '{target_acc}' ({prov}): {e}") from e
            finally:
                try:
                    await browser.close()
                except Exception:
                    pass

    async def _execute_bridge_query(self, prompt: str, model_id: str, target_acc: str, prov: str) -> str:
        """Executes a prompt over active Browser Bridge WebSocket (Priority 1)."""
        logger.info(f"[ENGINE] Routing '{target_acc}' ({prov}) via Browser Bridge (WS)")
        bridge_res = await self._bridge_send_cb(prompt, model_id)
        if isinstance(bridge_res, dict) and bridge_res.get("ok"):
            self._last_used[target_acc] = time.time()
            self._record_web_success(prov, target_acc)
            return str(bridge_res.get("text") or "")
        self._record_web_failure(prov, target_acc)
        if isinstance(bridge_res, dict) and bridge_res.get("auth_required"):
            raise RuntimeError(
                f"Веб-сессия '{target_acc}' ({prov}) не авторизована. Повторите вход через браузер."
            )
        err_msg = bridge_res.get("error") if isinstance(bridge_res, dict) else None
        raise RuntimeError(err_msg or f"Ошибка Browser Bridge для '{target_acc}' ({prov})")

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

    def _get_lock(self, account_id: str) -> asyncio.Lock:
        if account_id not in self._locks:
            self._locks[account_id] = asyncio.Lock()
        return self._locks[account_id]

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
    def _record_web_failure(provider: str, account_id: str) -> None:
        try:
            from core.mesh import mesh
            mesh.record_web_failure(provider, account_id)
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
        if account_id:
            return account_id
        prov = self._infer_web_provider(model_id)

        try:
            from core.mesh import mesh
            mesh_acc = mesh.get_active_web_account(prov)
            if mesh_acc:
                return mesh_acc
        except Exception:
            pass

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

    async def query(self, prompt: str, model_id: str, account_id: Optional[str] = None) -> str:
        """Executes query through selected account driver with strict error reporting."""
        if (model_id or "").strip().lower() == "mock-test":
            return await self.mock_driver.send_prompt(prompt)

        target_acc = self.resolve_target_account(model_id, account_id)
        if not target_acc:
            raise RuntimeError(
                f"Нет активной веб-сессии для модели '{model_id}'. Авторизуйте провайдера или укажите API-ключ."
            )

        prov = self._get_account_provider(target_acc, model_id)
        if self._bridge_send_cb is not None:
            if self.is_bridge_connected():
                return await self._execute_bridge_query(prompt, model_id, target_acc, prov)
            if prov == "gemini":
                return await self._execute_cdp_query(prompt, model_id, target_acc, prov)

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

                response = await driver.send_prompt(prompt)
                self._last_used[target_acc] = time.time()
                self._record_web_success(prov, target_acc)
                return response
            except Exception as e:
                self._record_web_failure(prov, target_acc)
                logger.error(f"[ENGINE-ERR] Driver execution failed on '{target_acc}' ({prov}): {e}")
                if isinstance(e, RuntimeError):
                    raise
                raise RuntimeError(f"Ошибка веб-сессии '{target_acc}' ({prov}): {e}") from e

    async def query_stream(self, prompt: str, model_id: str, account_id: Optional[str] = None) -> AsyncGenerator[str, None]:
        """Streams response tokens from web session without silent MockDriver fallback."""
        if (model_id or "").strip().lower() == "mock-test":
            async for token in self.mock_driver.send_prompt_stream(prompt):
                yield token
            return

        target_acc = self.resolve_target_account(model_id, account_id)
        if not target_acc:
            raise RuntimeError(
                f"Нет активной веб-сессии для модели '{model_id}'. Авторизуйте провайдера или укажите API-ключ."
            )

        prov = self._get_account_provider(target_acc, model_id)
        if self._bridge_send_cb is not None:
            if self.is_bridge_connected():
                text = await self._execute_bridge_query(prompt, model_id, target_acc, prov)
                yield text
                return
            if prov == "gemini":
                text = await self._execute_cdp_query(prompt, model_id, target_acc, prov)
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
