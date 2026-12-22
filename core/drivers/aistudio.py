"""
Web Driver for Google AI Studio Playground (https://aistudio.google.com/prompts/new_chat).
Uses isolated /prompts/new_chat per request, ARIA-based Run settings,
native System instructions, copy-button Markdown extraction (excluding Thinking),
and strict fail-fast rate-limit / paid-model guards.
"""
from __future__ import annotations

import asyncio
import logging
import os
from typing import AsyncGenerator, List, Optional

from core.config import assert_model_not_blocked, is_model_blocked
from core.drivers.base import BaseDriver

logger = logging.getLogger("zcao.driver.aistudio")

RATE_LIMIT_ERROR_MARKERS = (
    "quota exceeded",
    "rate limit",
    "an internal error",
    "model isn't available right now",
    "too many requests",
    "resource exhausted",
    "permission denied",
    "check your account permissions",
    "project settings",
    "something went wrong",
    "failed to generate content",
    "you do not have permission",
    "access denied",
    "not available in your region",
    "service is currently unavailable",
)

_CODE_HINT_MARKERS = ("```", "=== file:", "def ", "function ", "class ", "import ")


def detect_aistudio_text_error(text: str) -> Optional[str]:
    """Detects error banners/messages accidentally extracted as model text from AI Studio DOM."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return None
    low = cleaned.lower()
    if len(cleaned) <= 400:
        for marker in RATE_LIMIT_ERROR_MARKERS:
            if marker in low:
                return cleaned
    if len(cleaned) <= 240 and (low.startswith("error ") or low.startswith("error:")):
        if not any(hint in low for hint in _CODE_HINT_MARKERS):
            return cleaned
    return None


async def _safe_click(elem, timeout: int = 3000) -> None:
    """Clicks a Playwright element or mock safely without forcing unsupported kwargs."""
    try:
        await elem.click(timeout=timeout)
    except TypeError:
        await elem.click()


class AIStudioRateLimitError(RuntimeError):
    """Raised immediately on AI Studio rate-limit or availability banners (triggers channel cooldown)."""

    def __init__(self, reason: str) -> None:
        self.reason = str(reason or "rate_limit")
        super().__init__(self.reason)


class AIStudioWebDriver(BaseDriver):
    URL = "https://aistudio.google.com/prompts/new_chat"
    default_model = "gemini-4-neon"

    def __init__(self, page):
        super().__init__(page)
        self.last_selected_model: Optional[str] = None

    async def is_authenticated(self) -> bool:
        if not self.page:
            return False
        try:
            if "aistudio.google.com" not in (self.page.url or ""):
                await self.page.goto(self.URL, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(1.0)

            for _ in range(8):
                cur_url = self.page.url or ""
                if "accounts.google.com" in cur_url:
                    return False

                signin_btn = await self.page.query_selector(
                    'a[href*="ServiceLogin"], a[href*="InteractiveLogin"], button:has-text("Sign in"), button:has-text("Войти")'
                )
                if signin_btn:
                    return False

                input_elem = await self.page.query_selector(
                    'textarea[aria-label*="Type something"], textarea[aria-label*="prompt"], ms-prompt-input-wrapper textarea, [role="textbox"], textarea'
                )
                if input_elem:
                    return True

                await asyncio.sleep(1.0)
            return False
        except Exception:
            return False

    async def _detect_error_banner(self) -> Optional[str]:
        if not self.page:
            return None
        try:
            text = await self.page.evaluate(
                """() => {
                    const sels = [
                        '[role="alert"]',
                        '.mat-mdc-snack-bar-container',
                        '.error-message',
                        'ms-error-banner',
                        'ms-error-chunk',
                        '.error-container',
                        '[data-test-id*="error"]',
                        'mat-error',
                        '[class*="error-banner"]',
                    ];
                    const parts = [];
                    for (const s of sels) {
                        for (const el of document.querySelectorAll(s)) {
                            const t = (el.innerText || el.textContent || '').trim();
                            if (t) parts.push(t);
                        }
                    }
                    return parts.join(' | ');
                }"""
            )
            err_msg = detect_aistudio_text_error(text)
            if err_msg:
                return err_msg
        except Exception:
            pass
        return None

    async def _set_toggle_by_label(self, label_keywords: List[str], desired_state: bool) -> None:
        if not self.page:
            return
        try:
            await self.page.evaluate(
                """([keywords, desired]) => {
                    const controls = Array.from(document.querySelectorAll('[role="switch"], input[type="checkbox"], button[role="switch"], mat-slide-toggle button'));
                    for (const el of controls) {
                        const aria = (el.getAttribute('aria-label') || '').toLowerCase();
                        const ctx = (el.closest('div, label, ms-run-settings-item, .setting-row')?.innerText || '').toLowerCase();
                        const matched = keywords.some(k => aria.includes(k) || ctx.includes(k));
                        if (!matched) continue;
                        const ariaChecked = el.getAttribute('aria-checked');
                        const isChecked = ariaChecked !== null ? (ariaChecked === 'true') : Boolean(el.checked);
                        if (Boolean(isChecked) !== Boolean(desired)) {
                            el.click();
                        }
                    }
                }""",
                [label_keywords, bool(desired_state)],
            )
        except Exception:
            pass

    async def _configure_run_settings(
        self,
        model: str,
        thinking_level: Optional[str] = None,
        structured_output: bool = False,
        min_output_length: int = 65536,
        fallback_models: Optional[List[str]] = None,
    ) -> str:
        assert_model_not_blocked(model)
        candidates = [model] + [m for m in (fallback_models or []) if m != model and not is_model_blocked(m)]
        selected_model = model

        # 1. Select model from Run settings selector with soft fallback
        try:
            selector_btn = await self.page.query_selector(
                'button[aria-label*="Model"], [role="combobox"][aria-label*="Model"], ms-model-selector button'
            )
            if selector_btn:
                await _safe_click(selector_btn, timeout=3000)
                await asyncio.sleep(0.2)
                picked = await self.page.evaluate(
                    """(cands) => {
                        const opts = Array.from(document.querySelectorAll('[role="option"], mat-option, ms-model-option, button[data-model-id]'));
                        for (const cand of cands) {
                            const low = cand.toLowerCase();
                            const match = opts.find(o => {
                                if (o.getAttribute('aria-disabled') === 'true' || o.hasAttribute('disabled')) return false;
                                const txt = (o.innerText || o.getAttribute('data-model-id') || o.getAttribute('aria-label') || '').toLowerCase();
                                return txt.includes(low);
                            });
                            if (match) {
                                match.click();
                                return cand;
                            }
                        }
                        return null;
                    }""",
                    candidates,
                )
                if picked:
                    selected_model = str(picked)
                    await asyncio.sleep(0.2)
        except Exception as exc:
            logger.debug(f"[AIStudioDriver] Model selector note: {exc}")

        self.last_selected_model = selected_model

        # 2. Thinking level (High / Medium / Low)
        if thinking_level:
            try:
                await self.page.evaluate(
                    """(lvl) => {
                        const target = String(lvl || '').trim().toLowerCase();
                        if (!target) return false;
                        const trigger = document.querySelector('[role="combobox"][aria-label*="Thinking"], button[aria-label*="Thinking"], select[aria-label*="Thinking"]');
                        if (trigger && trigger.tagName === 'SELECT') {
                            for (const opt of trigger.options) {
                                if ((opt.text || opt.value || '').toLowerCase().includes(target)) {
                                    trigger.value = opt.value;
                                    trigger.dispatchEvent(new Event('change', { bubbles: true }));
                                    return true;
                                }
                            }
                        }
                        if (trigger) trigger.click();
                        const choices = Array.from(document.querySelectorAll('[role="option"], mat-option, [role="radio"], button'));
                        const hit = choices.find(c => {
                            const t = (c.innerText || c.getAttribute('aria-label') || '').trim().toLowerCase();
                            return t === target || (t.includes(target) && t.includes('thinking'));
                        });
                        if (hit) {
                            hit.click();
                            return true;
                        }
                        return false;
                    }""",
                    thinking_level,
                )
            except Exception:
                pass

        # 3. Ensure Output length >= 65536
        if min_output_length and int(min_output_length) > 0:
            try:
                await self.page.evaluate(
                    """(minLen) => {
                        const inp = document.querySelector('input[aria-label*="Output length"], input[aria-label*="Max output"], input[aria-label*="Token limit"]');
                        if (!inp) return false;
                        const cur = parseInt(inp.value || '0', 10) || 0;
                        if (cur < minLen) {
                            inp.value = String(minLen);
                            inp.dispatchEvent(new Event('input', { bubbles: true }));
                            inp.dispatchEvent(new Event('change', { bubbles: true }));
                        }
                        return true;
                    }""",
                    int(min_output_length),
                )
            except Exception:
                pass

        # 4. Force Grounding with Google Search = OFF and Code execution = OFF
        await self._set_toggle_by_label(["grounding with google search", "google search", "grounding"], False)
        await self._set_toggle_by_label(["code execution"], False)

        # 5. Structured outputs ON on decompose / OFF otherwise
        await self._set_toggle_by_label(["structured output", "structured outputs"], bool(structured_output))
        return selected_model

    async def list_available_models(self) -> List[str]:
        """Reads visible enabled model options from AI Studio Run settings without altering current selection."""
        if not self.page:
            return []
        from core.model_catalog import normalize_web_model_label

        found: List[str] = []
        seen: set = set()
        try:
            selector_btn = await self.page.query_selector(
                'button[aria-label*="Model"], [role="combobox"][aria-label*="Model"], ms-model-selector button'
            )
            if not selector_btn:
                return []
            await _safe_click(selector_btn, timeout=3000)
            await asyncio.sleep(0.25)
            raw_items = await self.page.evaluate(
                """() => {
                    const out = [];
                    const opts = Array.from(document.querySelectorAll('[role="option"], mat-option, ms-model-option, button[data-model-id]'));
                    for (const o of opts) {
                        if (o.getAttribute('aria-disabled') === 'true' || o.hasAttribute('disabled')) continue;
                        const mid = (o.getAttribute('data-model-id') || '').trim();
                        const txt = (o.innerText || o.getAttribute('aria-label') || '').trim();
                        if (mid) out.push(mid);
                        else if (txt) out.push(txt);
                    }
                    return out;
                }"""
            )
            try:
                if hasattr(self.page, "keyboard") and self.page.keyboard:
                    await self.page.keyboard.press("Escape")
            except Exception:
                pass
            for raw in raw_items or []:
                norm = normalize_web_model_label(str(raw))
                if norm and norm not in seen:
                    seen.add(norm)
                    found.append(norm)
        except Exception as exc:
            logger.debug(f"[AIStudioDriver] list_available_models failed: {exc}")
        return found

    async def _fill_system_instructions(self, system_instructions: Optional[str]) -> None:
        text = str(system_instructions or "").strip()
        if not text or not self.page:
            return
        try:
            sys_sel = 'textarea[aria-label*="System instructions"], [role="textbox"][aria-label*="System instructions"]'
            sys_elem = await self.page.query_selector(sys_sel)
            if not sys_elem:
                toggle_btn = await self.page.query_selector(
                    'button[aria-label*="System instructions"], button:has-text("System instructions")'
                )
                if toggle_btn:
                    await _safe_click(toggle_btn, timeout=3000)
                    await asyncio.sleep(0.2)
                    sys_elem = await self.page.query_selector(sys_sel)

            if sys_elem:
                await self.page.evaluate(
                    """([el, val]) => {
                        el.focus();
                        if ('value' in el) el.value = val;
                        else el.innerText = val;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                        el.dispatchEvent(new Event('change', { bubbles: true }));
                    }""",
                    [sys_elem, text],
                )
                await asyncio.sleep(0.15)
        except Exception as exc:
            logger.debug(f"[AIStudioDriver] System instructions fill note: {exc}")

    async def _extract_final_markdown(self) -> str:
        if not self.page:
            return ""
        # 1. Preferred: capture text copied by native Copy button of the last model turn (excluding Thinking block)
        try:
            await self.page.evaluate(
                """() => {
                    window.__zcaCopiedText = null;
                    if (!navigator.clipboard) navigator.clipboard = {};
                    const orig = navigator.clipboard.writeText ? navigator.clipboard.writeText.bind(navigator.clipboard) : null;
                    navigator.clipboard.writeText = async (txt) => {
                        window.__zcaCopiedText = String(txt ?? '');
                        if (orig) {
                            try { await orig(txt); } catch (e) {}
                        }
                    };
                }"""
            )
            clicked = await self.page.evaluate(
                """() => {
                    const turns = Array.from(document.querySelectorAll('ms-chat-turn[data-turn-role="Model"], [data-turn-role="Model"], ms-prompt-chunk.model-response, .model-turn'));
                    const container = turns.length ? turns[turns.length - 1] : document;
                    const btns = Array.from(container.querySelectorAll('button[aria-label*="Copy"], button[mattooltip*="Copy"]')).filter(b => !b.closest('ms-thought-chunk, [data-thought], .thinking-block'));
                    if (!btns.length) return false;
                    btns[btns.length - 1].click();
                    return true;
                }"""
            )
            if clicked:
                await asyncio.sleep(0.15)
                copied = await self.page.evaluate("() => window.__zcaCopiedText")
                if copied and str(copied).strip():
                    return str(copied).strip()
        except Exception as exc:
            logger.debug(f"[AIStudioDriver] Copy extractor fallback to DOM: {exc}")

        # 2. Fallback: clone last model turn DOM and strip all Thinking / thought nodes
        try:
            dom_text = await self.page.evaluate(
                """() => {
                    const turns = Array.from(document.querySelectorAll('ms-chat-turn[data-turn-role="Model"], [data-turn-role="Model"], ms-prompt-chunk.model-response, .model-turn'));
                    if (!turns.length) return '';
                    const clone = turns[turns.length - 1].cloneNode(true);
                    const thoughtSels = ['ms-thought-chunk', '[data-thought]', '.thinking-block', 'details'];
                    for (const s of thoughtSels) {
                        for (const node of clone.querySelectorAll(s)) node.remove();
                    }
                    for (const panel of clone.querySelectorAll('mat-expansion-panel')) {
                        const head = (panel.querySelector('mat-expansion-panel-header')?.innerText || '').toLowerCase();
                        if (head.includes('thought') || head.includes('thinking') || head.includes('размышл')) {
                            panel.remove();
                        }
                    }
                    return (clone.innerText || clone.textContent || '').trim();
                }"""
            )
            return str(dom_text or "").strip()
        except Exception:
            return ""

    async def send_prompt(
        self,
        prompt: str,
        *,
        model: Optional[str] = None,
        system_instructions: Optional[str] = None,
        thinking_level: Optional[str] = None,
        structured_output: bool = False,
        min_output_length: int = 65536,
        auto_continue: bool = True,
        fallback_models: Optional[List[str]] = None,
        max_wait_s: Optional[int] = None,
        stall_timeout_s: Optional[float] = None,
    ) -> str:
        eff_max_wait = int(max_wait_s if max_wait_s is not None else os.getenv("ZCA_WEB_WATCHDOG_TIMEOUT_S", "165"))
        eff_stall_timeout = float(stall_timeout_s if stall_timeout_s is not None else os.getenv("ZCA_WEB_STALL_TIMEOUT_S", "45"))
        target_model = model or self.default_model
        assert_model_not_blocked(target_model)

        if not self.page:
            raise RuntimeError("Browser page not initialized")

        # Strict context isolation: always open /prompts/new_chat for each new batch/task
        await self.page.goto(self.URL, wait_until="domcontentloaded", timeout=20000)
        await asyncio.sleep(0.5)

        banner_err = await self._detect_error_banner()
        if banner_err:
            raise AIStudioRateLimitError(banner_err)

        await self._configure_run_settings(
            target_model,
            thinking_level=thinking_level,
            structured_output=structured_output,
            min_output_length=min_output_length,
            fallback_models=fallback_models,
        )
        await self._fill_system_instructions(system_instructions)

        input_selectors = [
            'textarea[aria-label*="Type something"]',
            'textarea[aria-label*="prompt"]',
            'ms-prompt-input-wrapper textarea',
            '[role="textbox"]:not([aria-label*="System instructions"])',
            'textarea:not([aria-label*="System instructions"])',
        ]
        input_elem = None
        for sel in input_selectors:
            try:
                input_elem = await self.page.wait_for_selector(sel, timeout=2500)
                if input_elem:
                    break
            except Exception:
                continue

        if not input_elem:
            banner_err = await self._detect_error_banner()
            if banner_err:
                raise AIStudioRateLimitError(banner_err)
            raise RuntimeError("Could not locate AI Studio prompt input. Ensure Google account is signed in.")

        try:
            await input_elem.click(force=True, timeout=2000)
        except Exception:
            pass

        filled_natively = False
        if hasattr(input_elem, "fill"):
            try:
                await input_elem.fill(prompt, timeout=3000)
                filled_natively = True
            except Exception:
                filled_natively = False

        if not filled_natively:
            await self.page.evaluate(
                """([el, text]) => {
                    el.focus();
                    if (el.tagName === 'TEXTAREA') {
                        const setter = Object.getOwnPropertyDescriptor(window.HTMLTextAreaElement.prototype, 'value')?.set;
                        if (setter) setter.call(el, text);
                        else el.value = text;
                    } else if ('value' in el) {
                        el.value = text;
                    } else {
                        el.innerText = text;
                    }
                    try {
                        el.dispatchEvent(new InputEvent('input', { bubbles: true, inputType: 'insertText', data: text }));
                    } catch (e) {
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                    }
                    el.dispatchEvent(new Event('change', { bubbles: true }));
                }""",
                [input_elem, prompt],
            )
        await asyncio.sleep(0.2)

        # Submit with Ctrl+Enter (native Run shortcut)
        await self.page.keyboard.press("Control+Enter")
        await asyncio.sleep(0.3)

        stop_sel = 'button[aria-label*="Stop"], button:has-text("Stop")'
        run_active_sel = (
            'button[aria-label*="Run"]:not([disabled]):not([aria-disabled="true"]):not(.mat-mdc-button-disabled), '
            'button:has-text("Run"):not([disabled]):not([aria-disabled="true"]):not(.mat-mdc-button-disabled)'
        )
        if not await self.page.query_selector(stop_sel):
            run_btn = await self.page.query_selector(run_active_sel)
            if run_btn:
                can_click = True
                if hasattr(run_btn, "is_enabled"):
                    try:
                        can_click = bool(await run_btn.is_enabled())
                    except Exception:
                        can_click = True
                if can_click:
                    try:
                        await _safe_click(run_btn, timeout=3000)
                    except Exception as click_exc:
                        logger.debug(f"[AIStudioDriver] Run button click note: {click_exc}")

        waited = 0.0
        step = 0.5
        continues = 0
        saw_stop = False
        last_dom_len = 0
        last_growth_at = 0.0
        poll_tick = 0
        while waited < float(eff_max_wait):
            banner_err = await self._detect_error_banner()
            if banner_err:
                raise AIStudioRateLimitError(banner_err)

            if auto_continue and continues < 3:
                cont_btn = await self.page.query_selector(
                    'button:has-text("Continue generating"), button[aria-label*="Continue"], button:has-text("Continue")'
                )
                if cont_btn:
                    await _safe_click(cont_btn, timeout=3000)
                    continues += 1
                    last_growth_at = waited
                    await asyncio.sleep(step)
                    waited += step
                    continue

            stop_btn = await self.page.query_selector(stop_sel)
            if stop_btn:
                saw_stop = True
                poll_tick += 1
                if poll_tick % 4 == 0:
                    try:
                        cur_len = await self.page.evaluate(
                            """() => {
                                const turns = document.querySelectorAll('ms-chat-turn[data-turn-role="Model"], [data-turn-role="Model"], ms-prompt-chunk.model-response, .model-turn');
                                if (!turns.length) return 0;
                                return (turns[turns.length - 1].innerText || '').length;
                            }"""
                        )
                        cur_int = int(cur_len or 0)
                        if cur_int > last_dom_len:
                            last_dom_len = cur_int
                            last_growth_at = waited
                    except Exception:
                        pass
                if waited - last_growth_at >= eff_stall_timeout:
                    raise AIStudioRateLimitError(
                        f"Watchdog stall: AI Studio не генерирует текст {int(eff_stall_timeout)}s"
                    )
                await asyncio.sleep(step)
                waited += step
                continue

            run_btn = await self.page.query_selector(run_active_sel)
            if run_btn and (saw_stop or waited >= step):
                extracted = await self._extract_final_markdown()
                if extracted:
                    err_text = detect_aistudio_text_error(extracted)
                    if err_text:
                        raise AIStudioRateLimitError(err_text)
                    return extracted
                if saw_stop:
                    break

            await asyncio.sleep(step)
            waited += step

        banner_err = await self._detect_error_banner()
        if banner_err:
            raise AIStudioRateLimitError(banner_err)

        extracted = await self._extract_final_markdown()
        if extracted:
            err_text = detect_aistudio_text_error(extracted)
            if err_text:
                raise AIStudioRateLimitError(err_text)
            return extracted
        raise TimeoutError(f"AI Studio response timed out after {eff_max_wait}s")

    async def send_prompt_stream(self, prompt: str, **kwargs) -> AsyncGenerator[str, None]:
        text = await self.send_prompt(prompt, **kwargs)
        yield text
