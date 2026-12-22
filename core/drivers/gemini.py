"""
Web Driver for Google Gemini Advanced (https://gemini.google.com/app).
"""
import asyncio
import os
import re
from typing import AsyncGenerator, Tuple
from core.drivers.base import BaseDriver

class GeminiDriver(BaseDriver):
    URL = "https://gemini.google.com/app"

    async def is_authenticated(self) -> bool:
        if not self.page:
            return False
        try:
            if "gemini.google.com" not in self.page.url:
                await self.page.goto(self.URL, wait_until="domcontentloaded", timeout=15000)
                await asyncio.sleep(1)

            # Ожидаем загрузку SPA в цикле до 8 секунд с шагом 1 сек
            for _ in range(8):
                # Проверяем редирект на форму авторизации Google
                if "accounts.google.com" in self.page.url:
                    return False

                # Проверяем явные кнопки входа
                signin_btn = await self.page.query_selector(
                    'a[href*="ServiceLogin"], a[href*="InteractiveLogin"], button:has-text("Sign in"), button:has-text("Войти")'
                )
                if signin_btn:
                    return False

                # Проверяем наличие поля ввода чата (признак авторизованной сессии)
                input_elem = await self.page.query_selector(
                    'rich-textarea, div.ql-editor[contenteditable="true"], div[contenteditable="true"], textarea'
                )
                if input_elem:
                    return True

                await asyncio.sleep(1)

            return False
        except Exception:
            return False

    async def send_prompt(self, prompt: str) -> str:
        if not self.page:
            raise RuntimeError("Browser page not initialized")

        # 1. Navigate if needed
        if "gemini.google.com" not in self.page.url:
            await self.page.goto(self.URL, wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(2)

        # 1.5 Auto-dismiss consent and overlay banners if present
        try:
            await self.page.evaluate('''() => {
                const buttons = Array.from(document.querySelectorAll('button, a'));
                for (const b of buttons) {
                    const txt = (b.innerText || '').toLowerCase().trim();
                    if (txt === 'accept all' || txt === 'принять все' || txt === 'i agree' || txt === 'got it' || txt === 'понятно' || txt === 'dismiss' || txt === 'close') {
                        b.click();
                    }
                }
            }''')
        except Exception:
            pass

        # 2. Locate input area
        input_selectors = [
            'div.ql-editor[contenteditable="true"]',
            'rich-textarea div[contenteditable="true"]',
            'div[contenteditable="true"]',
            'textarea'
        ]
        input_elem = None
        for sel in input_selectors:
            try:
                input_elem = await self.page.wait_for_selector(sel, timeout=3000)
                if input_elem:
                    break
            except Exception:
                continue

        if not input_elem:
            raise RuntimeError("Could not locate Gemini input area. Please ensure you are logged in.")

        # 3. Snapshot previous last response before submitting new prompt
        prev_count, prev_text = await self._snapshot_response_state()

        # Enter prompt
        try:
            await input_elem.click(force=True, timeout=2000)
        except Exception:
            pass
        # Fast insertion via evaluate to support multiline code snippets
        await self.page.evaluate(
            '''([el, text]) => {
                el.focus();
                el.innerText = text;
                el.dispatchEvent(new Event('input', { bubbles: true }));
            }''',
            [input_elem, prompt]
        )
        await asyncio.sleep(0.3)

        # 4. Click Send or press Enter
        send_selectors = [
            'button[aria-label*="Send"]',
            'button[aria-label*="Отправить"]',
            'button.send-button',
            'button[data-testid*="send"]'
        ]
        clicked = False
        for btn_sel in send_selectors:
            btn = await self.page.query_selector(btn_sel)
            if btn and await btn.is_enabled():
                await btn.click()
                clicked = True
                break

        if not clicked:
            # Fallback to Enter key
            await self.page.keyboard.press("Enter")

        # 5. Wait for new generation with upper watchdog & streaming stall detector
        await asyncio.sleep(2)
        max_wait = int(os.getenv("ZCA_WEB_WATCHDOG_TIMEOUT_S", "165"))
        stall_timeout = float(os.getenv("ZCA_WEB_STALL_TIMEOUT_S", "75"))
        waited = 0
        last_text = ""
        last_seen_len = 0
        last_raw_len = 0
        last_growth_at = 0
        saw_generation_signal = False
        while waited < max_wait:
            await asyncio.sleep(1)
            waited += 1

            stop_btn = await self.page.query_selector(
                'button[aria-label*="Stop"], button[aria-label*="Остановить"]'
            )
            if stop_btn:
                saw_generation_signal = True
                if waited % 3 == 0:
                    cur_c, cur_t = await self._snapshot_response_state()
                    raw_len = await self._snapshot_raw_progress_len()
                    is_fresh = bool(cur_t) and (cur_c > prev_count or cur_t != prev_text)
                    grew_clean = is_fresh and len(cur_t) > last_seen_len
                    grew_raw = raw_len > last_raw_len
                    if grew_clean:
                        last_seen_len = len(cur_t)
                    if grew_raw:
                        last_raw_len = raw_len
                    if grew_clean or grew_raw:
                        last_growth_at = waited
                if waited - last_growth_at >= stall_timeout:
                    raise TimeoutError(
                        f"Watchdog: генерация Gemini зависла (нет прироста текста {int(stall_timeout)}s)"
                    )
                continue

            cur_count, current_text = await self._snapshot_response_state()
            raw_len = await self._snapshot_raw_progress_len()
            if raw_len > last_raw_len:
                last_raw_len = raw_len
                last_growth_at = waited
            is_new_response = (
                bool(current_text)
                and (
                    cur_count > prev_count
                    or current_text != prev_text
                    or saw_generation_signal
                )
            )
            if current_text and is_new_response and len(current_text) != last_seen_len:
                last_seen_len = len(current_text)
                last_growth_at = waited
            if waited > 3 and is_new_response:
                if current_text == last_text:
                    return current_text
                last_text = current_text
            if waited - last_growth_at >= stall_timeout and not current_text and raw_len == 0:
                raise TimeoutError(
                    f"Watchdog: ответ от Gemini не начал формироваться за {int(stall_timeout)}s"
                )

        if not last_text:
            raise TimeoutError(f"Превышен таймаут ожидания DOM-ответа от Gemini ({max_wait}s) или ответ пуст.")
        raise TimeoutError(f"Ответ от Gemini не стабилизировался в течение {max_wait}s.")

    async def send_prompt_stream(self, prompt: str) -> AsyncGenerator[str, None]:
        full_response = await self.send_prompt(prompt)
        chunks = full_response.split(" ")
        for i, chunk in enumerate(chunks):
            yield chunk + (" " if i < len(chunks) - 1 else "")
            await asyncio.sleep(0.01)

    @staticmethod
    def _clean_thoughts_text(raw: str) -> str:
        """Strips serialized <model-thoughts> tags and Gemini UI code-block chrome lines."""
        cleaned = re.sub(r"<model-thoughts>[\s\S]*?</model-thoughts>", "", raw or "", flags=re.IGNORECASE)
        cleaned = re.sub(r"</?model-thoughts>", "", cleaned, flags=re.IGNORECASE)
        cleaned = re.sub(
            r"^\s*(?:Code snippet|Фрагмент кода|Copy code|Download|Скачать|Скопировать код|Копировать код|"
            r"Use code with caution\.?|Используйте код с осторожностью\.?)\s*:?\s*$",
            "",
            cleaned,
            flags=re.MULTILINE | re.IGNORECASE,
        )
        return cleaned.strip()

    async def _extract_element_clean_text(self, elem) -> str:
        """Extracts inner text of Gemini response element excluding <model-thoughts>, UI buttons, chips, and code-block chrome."""
        try:
            raw_clean = await elem.evaluate(
                """(el) => {
                    const target = el.querySelector('.markdown, message-content') || el;
                    const clone = target.cloneNode(true);
                    clone.querySelectorAll(
                        'model-thoughts, .model-thoughts, [data-test-id*="thoughts"], .thoughts-container, ' +
                        'button, [role="button"], .suggestion-chip, .quick-reply-chip, ' +
                        '.response-footer, .message-actions, [data-testid*="action"], [data-testid*="feedback"], ' +
                        '.code-block-decoration, .code-block-header, [data-test-id*="code-block-header"], ' +
                        '[class*="code-block-header"], [class*="code-block-decoration"], ' +
                        '.code-block-footer, [class*="code-block-footer"], .disclaimer, [class*="disclaimer"], ' +
                        '.copy-button, [aria-label*="Copy code"], [aria-label*="Скопировать"]'
                    ).forEach(n => n.remove());

                    const walk = (node) => {
                        if (!node) return '';
                        if (node.nodeType === Node.TEXT_NODE) return node.nodeValue || '';
                        if (node.nodeType !== Node.ELEMENT_NODE) return '';
                        const tag = (node.tagName || '').toLowerCase();
                        if (tag === 'br') return '\\n';
                        if (tag === 'pre') return '\\n\\n' + (node.textContent || '').trimEnd() + '\\n\\n';
                        let out = '';
                        for (const ch of node.childNodes) out += walk(ch);
                        if (['p','div','li','h1','h2','h3','h4','h5','h6','blockquote','section','article'].includes(tag)) {
                            const t = out.trim();
                            if (!t) return '';
                            return tag === 'li' ? ('\\n- ' + t) : ('\\n\\n' + t + '\\n\\n');
                        }
                        return out;
                    };
                    const structured = walk(clone).replace(/[ \\t]+\\n/g, '\\n').replace(/\\n{3,}/g, '\\n\\n').trim();
                    return structured || clone.innerText || '';
                }"""
            )
            if isinstance(raw_clean, str):
                cleaned = self._clean_thoughts_text(raw_clean)
                if cleaned:
                    return cleaned
        except Exception:
            pass
        text = await elem.inner_text()
        return self._clean_thoughts_text(text)

    async def _snapshot_raw_progress_len(self) -> int:
        """Measures raw DOM text length (including <model-thoughts>) to avoid killing active thinking turns."""
        if not self.page or not hasattr(self.page, "evaluate"):
            return 0
        try:
            raw_len = await self.page.evaluate(
                """() => {
                    const sels = ['.model-response-text', 'message-content', '.response-container-content', 'div.markdown', 'model-thoughts'];
                    let maxLen = 0;
                    for (const s of sels) {
                        const els = document.querySelectorAll(s);
                        if (els && els.length) {
                            const txt = els[els.length - 1].innerText || els[els.length - 1].textContent || '';
                            if (txt.length > maxLen) maxLen = txt.length;
                        }
                    }
                    return maxLen;
                }"""
            )
            return int(raw_len or 0)
        except Exception:
            return 0

    async def _snapshot_response_state(self) -> Tuple[int, str]:
        """Captures current response count and sanitized last response text before/during generation."""
        response_selectors = [
            '.model-response-text',
            'message-content',
            '.response-container-content',
            'div.markdown'
        ]
        for sel in response_selectors:
            elems = await self.page.query_selector_all(sel)
            if elems:
                text = await self._extract_element_clean_text(elems[-1])
                if text:
                    return len(elems), text
                return len(elems), ""
        return 0, ""

    async def _extract_last_response(self) -> str:
        _, text = await self._snapshot_response_state()
        return text

    async def list_available_models(self):
        """Reads visible model switcher items on gemini.google.com without changing current selection."""
        if not self.page:
            return []
        from core.model_catalog import normalize_web_model_label

        found = []
        seen = set()
        try:
            btn = await self.page.query_selector(
                'button[data-test-id*="bard-mode-menu-button"], bard-mode-switcher button, button[aria-label*="model" i], button[aria-label*="модел" i]'
            )
            if not btn:
                return []
            try:
                await btn.click(timeout=3000)
            except TypeError:
                await btn.click()
            await asyncio.sleep(0.25)
            raw_items = await self.page.evaluate(
                """() => {
                    const out = [];
                    const sels = ['[role="menuitem"]', '[role="menuitemradio"]', '[role="option"]', '.mat-mdc-menu-item', 'button[data-test-id*="mode"]'];
                    for (const s of sels) {
                        for (const el of document.querySelectorAll(s)) {
                            if (el.getAttribute('aria-disabled') === 'true' || el.hasAttribute('disabled')) continue;
                            const txt = (el.innerText || el.getAttribute('aria-label') || '').trim();
                            if (txt) out.push(txt);
                        }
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
        except Exception:
            pass
        return found
