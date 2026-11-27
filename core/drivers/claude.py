"""
Web Driver for Anthropic Claude (https://claude.ai/chats).
Supports Claude Pro / Sonnet / Opus web chat interface.
"""
import asyncio
import logging
from typing import AsyncGenerator
from core.drivers.base import BaseDriver

logger = logging.getLogger("zcao.driver.claude")


class ClaudeDriver(BaseDriver):
    URL = "https://claude.ai/chats"

    async def is_authenticated(self) -> bool:
        if not self.page:
            return False
        try:
            if "claude.ai" not in self.page.url:
                await self.page.goto(self.URL, wait_until="domcontentloaded", timeout=20000)
                await asyncio.sleep(1)

            for _ in range(8):
                if any(x in self.page.url for x in ("/login", "/signin", "/auth")):
                    return False

                login_btn = await self.page.query_selector(
                    'button:has-text("Continue with Google"), button:has-text("Continue with email"), '
                    'button:has-text("Log in"), button:has-text("Sign in"), a[href*="login"]'
                )
                if login_btn:
                    return False

                input_elem = await self.page.query_selector(
                    'div.ProseMirror[contenteditable="true"], div[contenteditable="true"], textarea'
                )
                if input_elem:
                    return True

                await asyncio.sleep(1)

            return False
        except Exception as e:
            logger.debug(f"[Claude] is_authenticated check error: {e}")
            return False

    async def send_prompt(self, prompt: str) -> str:
        if not self.page:
            raise RuntimeError("Browser page not initialized")

        if "claude.ai" not in self.page.url:
            await self.page.goto(self.URL, wait_until="domcontentloaded", timeout=20000)
            await asyncio.sleep(2)

        input_selectors = [
            'div.ProseMirror[contenteditable="true"]',
            'div[contenteditable="true"]',
            'textarea',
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
            raise RuntimeError("Could not locate Claude prompt area. Please ensure you are logged in.")

        try:
            await input_elem.click(force=True, timeout=2000)
        except Exception:
            pass

        await self.page.evaluate(
            '''([el, text]) => {
                el.focus();
                if (el.tagName && el.tagName.toLowerCase() === 'textarea') {
                    el.value = text;
                    el.dispatchEvent(new Event('input', { bubbles: true }));
                } else {
                    try {
                        document.execCommand('insertText', false, text);
                    } catch (e) {}
                    if (!el.innerText || el.innerText.trim() === '') {
                        el.innerText = text;
                        el.dispatchEvent(new Event('input', { bubbles: true }));
                    }
                }
            }''',
            [input_elem, prompt]
        )
        await asyncio.sleep(0.3)

        send_selectors = [
            'button[aria-label="Send Message"]',
            'button[aria-label*="Send"]',
            'button[type="submit"]',
        ]
        clicked = False
        for btn_sel in send_selectors:
            btn = await self.page.query_selector(btn_sel)
            if btn:
                try:
                    await btn.click()
                    clicked = True
                    break
                except Exception:
                    continue

        if not clicked:
            await self.page.keyboard.press("Enter")

        await asyncio.sleep(2)
        max_wait = 90
        waited = 0
        last_text = ""
        while waited < max_wait:
            await asyncio.sleep(1)
            waited += 1

            stop_btn = await self.page.query_selector(
                'button[aria-label*="Stop"], button:has-text("Stop generating")'
            )
            if not stop_btn and waited > 3:
                current_text = await self._extract_last_response()
                if current_text and current_text == last_text:
                    return current_text
                last_text = current_text

        if last_text:
            return last_text
        raise RuntimeError("Не удалось получить или извлечь ответ от Claude DOM в пределах таймаута.")

    async def send_prompt_stream(self, prompt: str) -> AsyncGenerator[str, None]:
        full_response = await self.send_prompt(prompt)
        chunks = full_response.split(" ")
        for i, chunk in enumerate(chunks):
            yield chunk + (" " if i < len(chunks) - 1 else "")
            await asyncio.sleep(0.01)

    async def _extract_last_response(self) -> str:
        response_selectors = [
            'div.font-claude-message',
            'div[data-is-streaming="false"] .font-claude-markdown',
            'div.prose',
            '.markdown',
        ]
        for sel in response_selectors:
            elems = await self.page.query_selector_all(sel)
            if elems:
                text = await elems[-1].inner_text()
                if text and text.strip():
                    return text.strip()
        return ""
