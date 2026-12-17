"""
Live CDP Chrome selector smoke check for Google AI Studio (aistudio-web).
Usage:
    python scripts/smoke_aistudio.py --headed
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path
from typing import Any, Dict, List

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from core.browser_launcher import browser_launcher  # noqa: E402
from core.browser_session import engine  # noqa: E402
from core.drivers.aistudio import AIStudioWebDriver  # noqa: E402


def parse_args(argv: List[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Live CDP smoke check for Google AI Studio selectors.")
    parser.add_argument("--headed", action="store_true", help="Launch or attach to visible Chrome window.")
    parser.add_argument("--cdp-url", default="http://127.0.0.1:9222", help="Chrome DevTools CDP URL.")
    parser.add_argument("--model", default="gemini-4-neon", help="Target AI Studio model.")
    parser.add_argument("--thinking", default="Low", help="Thinking level (High|Medium|Low).")
    parser.add_argument("--structured", action="store_true", help="Enable Structured outputs toggle check.")
    parser.add_argument(
        "--prompt",
        default="Верни ровно один markdown fenced block с кодом: ```python\nprint('smoke_ok')\n```",
        help="Prompt sent during smoke test.",
    )
    return parser.parse_args(argv)


async def run_smoke(args: argparse.Namespace) -> Dict[str, Any]:
    target_url = AIStudioWebDriver.URL
    cdp_url = args.cdp_url
    if args.headed:
        launched = await browser_launcher.ensure_cdp_running(url=target_url, timeout=15.0)
        if launched:
            cdp_url = launched

    await engine._ensure_playwright()
    browser = await engine.playwright.chromium.connect_over_cdp(cdp_url)
    report: Dict[str, Any] = {
        "ok": False,
        "cdp_url": cdp_url,
        "requested_model": args.model,
        "selected_model": None,
        "thinking_stripped": False,
        "response_preview": "",
    }
    try:
        ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
        page = await engine._get_or_open_cdp_tab(ctx, "aistudio-web", target_url)
        driver = AIStudioWebDriver(page)
        authed = await driver.is_authenticated()
        report["authenticated"] = authed
        if not authed:
            report["error"] = "AI Studio session is not authenticated in Chrome CDP."
            return report

        out = await driver.send_prompt(
            args.prompt,
            model=args.model,
            system_instructions="Отвечай строго одним fenced-блоком кода без рассуждений.",
            thinking_level=args.thinking,
            structured_output=bool(args.structured),
            min_output_length=65536,
            max_wait_s=90,
        )
        low_out = out.lower()
        thinking_leaked = ("ms-thought-chunk" in low_out) or low_out.startswith("thinking process")
        report["selected_model"] = driver.last_selected_model
        report["thinking_stripped"] = not thinking_leaked
        report["response_preview"] = out[:300]
        report["ok"] = bool(out.strip()) and not thinking_leaked
        return report
    finally:
        await browser.close()


def main(argv: List[str] | None = None) -> int:
    args = parse_args(argv)
    try:
        report = asyncio.run(run_smoke(args))
    except Exception as exc:
        report = {"ok": False, "error": str(exc)}
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report.get("ok") else 1


if __name__ == "__main__":
    raise SystemExit(main())
