"""
Optional Prompt Translation Layer (ZCA v1.4.0 post-release).

Feature-flagged (`prompt_translation.enabled: false` by default).
When enabled and prompt exceeds `min_chars` with predominantly Cyrillic prose, translates
descriptive text to English while strictly protecting code blocks, `=== FILE: ... ===` markers,
file paths, signatures, JSON schemas, error codes, and technical identifiers.
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("zcao.prompt_translator")


@dataclass
class PromptTranslationResult:
    """Result of optional prompt translation preserving original prompt metadata."""

    text: str
    translated: bool
    original_text: str
    protected_count: int
    reason: str


def cyrillic_ratio(text: str) -> float:
    """Computes fraction of Cyrillic letters among all alphabetic characters."""
    if not text:
        return 0.0
    cyr = 0
    total = 0
    for ch in text:
        if ch.isalpha():
            total += 1
            if ("\u0410" <= ch <= "\u044f") or ch in ("\u0401", "\u0451"):
                cyr += 1
    return (cyr / total) if total > 0 else 0.0


def should_translate_prompt(text: str, cfg: Any = None) -> bool:
    """Returns True strictly when feature flag is enabled, length >= min_chars, and Cyrillic ratio exceeds threshold."""
    if cfg is None or not bool(getattr(cfg, "enabled", False)):
        return False
    raw = str(text or "")
    min_chars = int(getattr(cfg, "min_chars", 2500) or 2500)
    if len(raw) < min_chars:
        return False
    threshold = float(getattr(cfg, "cyrillic_ratio_threshold", 0.25) or 0.25)
    return cyrillic_ratio(raw) >= threshold


_PROTECT_PATTERNS: Tuple[re.Pattern, ...] = (
    # 1. Fenced code blocks
    re.compile(r"```[\s\S]*?```"),
    # 2. Batch file markers
    re.compile(r"===\s*FILE:\s*[^\r\n=]+?\s*==="),
    # 3. Inline code spans
    re.compile(r"`[^`\r\n]+`"),
    # 4. JSON schema / key-value objects
    re.compile(r"\{[^{}]*\"[^\"\r\n]+\"\s*:[^{}]*\}", flags=re.DOTALL),
    # 5. Function / class / export signatures
    re.compile(
        r"(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function|def|class)\s+[A-Za-z_][A-Za-z0-9_]*\s*\([^)\r\n]*\)"
    ),
    re.compile(r"export\s+(?:const|let|var)\s+[A-Za-z_][A-Za-z0-9_]*"),
    # 6. Windows / POSIX paths and source/config filenames
    re.compile(
        r"(?:[A-Za-z]:\\|/)?(?:[A-Za-z0-9_.-]+[/\\])*[A-Za-z0-9_.-]+"
        r"\.(?:py|js|mjs|ts|tsx|jsx|html|css|scss|json|yaml|yml|md|exe|log|jsonl)\b"
    ),
    # 7. URLs
    re.compile(r"https?://[^\s<>\"']+"),
    # 8. HTTP / Error codes & exceptions
    re.compile(r"\b(?:HTTP\s+\d{3}|[A-Z][A-Za-z0-9_]*Error|Exception|E[A-Z]{3,})\b"),
    # 9. CLI flags & dot-paths
    re.compile(r"(?<!\w)--[A-Za-z0-9][A-Za-z0-9_-]*\b"),
    # 10. snake_case / UPPER_SNAKE_CASE / camelCase technical identifiers (avoiding ZCA placeholder tokens)
    re.compile(r"\b(?!__ZCA_PROT_)(?:[A-Za-z][a-z0-9]*_[A-Za-z0-9_]+|[A-Z][A-Z0-9_]{2,}|[a-z]+[A-Z][A-Za-z0-9]*)\b"),
)


def protect_technical_tokens(text: str) -> Tuple[str, Dict[str, str]]:
    """Replaces code, paths, markers, signatures, JSON schemas, and error codes with immutable placeholders."""
    mapping: Dict[str, str] = {}
    counter = 1
    out = str(text or "")

    def _sub(match: re.Match) -> str:
        nonlocal counter
        val = match.group(0)
        if "__ZCA_PROT_" in val:
            return val
        ph = f"__ZCA_PROT_{counter:04d}__"
        mapping[ph] = val
        counter += 1
        return ph

    for pat in _PROTECT_PATTERNS:
        out = pat.sub(_sub, out)
    return out, mapping


def restore_technical_tokens(text: str, mapping: Dict[str, str]) -> Tuple[str, bool]:
    """Restores protected tokens verbatim; returns (restored_text, all_placeholders_intact)."""
    out = str(text or "")
    if not mapping:
        return out, True
    all_intact = all(ph in out for ph in mapping)
    for ph, original in reversed(list(mapping.items())):
        out = out.replace(ph, original)
    return out, all_intact


async def maybe_translate_prompt(
    prompt: str,
    cfg: Any = None,
    *,
    translator_fn: Optional[Callable[[str], Awaitable[str]]] = None,
) -> PromptTranslationResult:
    """
    Translates descriptive Cyrillic parts of long prompts when enabled, leaving protected tokens untouched.
    Strictly no-op when disabled or below threshold; rolls back to original prompt on any corruption.
    """
    raw = str(prompt or "")
    if not should_translate_prompt(raw, cfg):
        return PromptTranslationResult(
            text=raw,
            translated=False,
            original_text=raw,
            protected_count=0,
            reason="disabled_or_below_threshold",
        )

    protected_text, mapping = protect_technical_tokens(raw)
    if translator_fn is None:
        return PromptTranslationResult(
            text=raw,
            translated=False,
            original_text=raw,
            protected_count=len(mapping),
            reason="no_translator_fn",
        )

    try:
        translated_protected = await translator_fn(protected_text)
        if not translated_protected or not str(translated_protected).strip():
            return PromptTranslationResult(
                text=raw,
                translated=False,
                original_text=raw,
                protected_count=len(mapping),
                reason="empty_translation",
            )
        restored, intact = restore_technical_tokens(str(translated_protected), mapping)
        if not intact:
            logger.warning("[PromptTranslator] Protected placeholder corruption detected; reverting to original prompt.")
            return PromptTranslationResult(
                text=raw,
                translated=False,
                original_text=raw,
                protected_count=len(mapping),
                reason="placeholder_corruption_rollback",
            )
        logger.info(
            f"[PromptTranslator] Translated long Russian prompt ({len(raw)} -> {len(restored)} chars, "
            f"protected={len(mapping)} tokens)."
        )
        return PromptTranslationResult(
            text=restored,
            translated=True,
            original_text=raw,
            protected_count=len(mapping),
            reason="ok",
        )
    except Exception as exc:
        logger.warning(f"[PromptTranslator] Translation failed safely; using original prompt ({exc}).")
        return PromptTranslationResult(
            text=raw,
            translated=False,
            original_text=raw,
            protected_count=len(mapping),
            reason=f"error:{exc}",
        )
