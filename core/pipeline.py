"""
Autonomous Hierarchical Development Pipeline for zero-copy-agent.
Features:
- Gemini Decision 1 intake router + visual QC on CDP screenshots
- Customer dialogue pause (waiting_for_user) + reply_to_pipeline resumption
- Chief Architect prompt compression & modular file-level contracts
- Per-module Tiered Escalation (tier_0 -> tier_1 -> tier_2 -> tier_3, max 2 attempts/tier)
- Sequential DeepSeek <-> Qwen VRAM swap (unload keep_alive=0 before loading next model)
- Internal worker <-> Architect Q&A (NEED_CLARIFICATION, max 2 per module)
- Zero-token Hard Gate (python -m py_compile, node --check, LocalHardGate)
- Free WebSearch troubleshooting injection on REJECT or stagnation
"""
from __future__ import annotations

import asyncio
import functools
import hashlib
import http.server
import json
import logging
import os
import re
import shutil
import socketserver
import threading
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

from core.audit import (
    LocalHardGate,
    ValidationOutcome,
    ValidationResult,
    collect_workspace_bare_imports,
    compact_prompt_preserving_file_graph,
    deterministic_pre_fix,
    extract_file_graph_block,
    extract_project_files_from_spec,
    find_workspace_vendor_js,
    sanitize_extracted_project_files,
    strip_web_ui_code_chrome,
    strip_zca_attribution_banner,
    validator_registry,
)
from core.drivers.gemini_decision import DOMAIN_INVARIANTS, classify_task_domain, gemini_decision
from core.drivers.ollama import LocalLLMRefusalError, detect_llm_refusal, is_embedding_model
from core.web_search import search_solution

logger = logging.getLogger("zcao.pipeline")

MAX_ATTEMPTS_PER_TIER = 2
MAX_REPAIR_ATTEMPTS_PER_FILE = 2
MAX_CLARIFICATIONS_PER_MODULE = 2
MAX_TIER = 3
MAX_FILE_PROMPT_CHARS_OLLAMA = 7500

TIER_MODELS: Dict[int, List[str]] = {
    0: ["qwen2.5-coder:14b"],
    1: ["gemini-3.8-flash", "gemini-4-hydrogen", "gemini-4-neon", "gemini-3-flash-preview"],
    2: ["gemini-4-hydrogen", "gemma-4-31b-it", "gemini-4-neon", "gemini-3.1-pro-preview", "gemini-3-flash-preview"],
    3: ["gemini-4-neon", "gemini-4-hydrogen", "gemini-3.8-flash", "gemini-3-flash-preview"],
}


def _is_zero_quota(model_id: str) -> bool:
    try:
        from core.mesh import mesh
        if hasattr(mesh, "is_model_zero_quota_everywhere"):
            return bool(mesh.is_model_zero_quota_everywhere(model_id))
    except Exception:
        pass
    return False


def _has_healthy_web_session() -> bool:
    try:
        from core.mesh import mesh
        web_pool = getattr(mesh, "_web_pools", {}).get("gemini", [])
        return any(s.is_healthy() for s in web_pool)
    except Exception:
        return False


class ManualChainStoppedError(RuntimeError):
    """Raised in manual orchestration mode when a step fails and on_step_failure == 'stop'."""


def resolve_tier_model(
    tier: int,
    orchestrator: Any = None,
    available_models: Optional[set] = None,
    task_class: Optional[str] = None,
    exclude_models: Optional[set] = None,
    role_tag: Optional[str] = None,
) -> str:
    """Selects an available model for the requested tier (0..3) or manual chain using ExecutionProfile, local_llm_enabled, and exclusions."""
    from core.config import (
        is_model_blocked,
        normalize_orchestration_mode,
        resolve_manual_chain_candidates,
    )
    from core.tier_policy import tier_policy

    excluded = {str(m).strip().lower() for m in (exclude_models or ()) if str(m or "").strip()}
    clamped = max(0, min(MAX_TIER, int(tier)))
    local_allowed = True
    orch_mode = "auto"
    on_failure = "next"
    manual_cands: List[Tuple[str, str]] = []
    try:
        from core.config import config as app_cfg
        eff_policy = getattr(orchestrator, "execution_policy", None) or getattr(app_cfg, "execution", None)
        prof_val = str(getattr(getattr(eff_policy, "profile", None), "value", getattr(eff_policy, "profile", "web_local"))).lower()
        local_allowed = bool(
            getattr(eff_policy, "local_llm_enabled", True)
            and getattr(getattr(app_cfg, "policies", None), "local_llm_enabled", True)
        )
        orch_cfg = getattr(app_cfg, "orchestration", None)
        orch_mode = normalize_orchestration_mode(getattr(orch_cfg, "mode", "auto"))
        on_failure = "stop" if str(getattr(orch_cfg, "on_step_failure", "next") or "next").lower() == "stop" else "next"
        if orch_mode == "manual":
            manual_cands = resolve_manual_chain_candidates(app_cfg, role_tag=role_tag)
    except Exception:
        prof_val = "web_local"

    if orch_mode == "manual" and manual_cands:
        for _, cand_model in manual_cands:
            if not is_model_blocked(cand_model) and cand_model.lower() not in excluded:
                return cand_model
        if on_failure == "stop":
            raise ManualChainStoppedError("Ручная цепочка остановлена после сбоя шага (on_step_failure=stop).")
        return manual_cands[0][1]

    forbid_ollama = (
        (not local_allowed)
        or (prof_val == "web_only")
        or (prof_val == "web_local" and str(task_class or "").lower() in ("creative_complex", "architecture"))
    )
    if clamped == 0 and forbid_ollama:
        clamped = 2

    candidates = list(TIER_MODELS.get(clamped, TIER_MODELS[0]))

    if clamped == 0 and not forbid_ollama:
        qwen_cands: List[str] = []
        deepseek_cands: List[str] = []
        other_local: List[str] = []
        if available_models:
            for m in sorted(str(x) for x in available_models):
                low_m = m.lower()
                if is_embedding_model(m):
                    continue
                is_local_tag = m.startswith("ollama/") or ":" in m
                if not is_local_tag:
                    continue
                cand = m if m.startswith("ollama/") else f"ollama/{m}"
                if "qwen2.5-coder" in low_m:
                    if cand not in qwen_cands:
                        qwen_cands.append(cand)
                elif "deepseek-r1" in low_m or "deepseek-coder" in low_m:
                    if cand not in deepseek_cands:
                        deepseek_cands.append(cand)
                elif cand not in other_local:
                    other_local.append(cand)
        local_cands: List[str] = qwen_cands + deepseek_cands + other_local
        default_local = f"ollama/{candidates[0]}"
        if default_local not in local_cands:
            local_cands.append(default_local)
        for lc in local_cands:
            if lc.lower() not in excluded:
                return lc
        return local_cands[0]

    # Keep non-deprecated models ahead of deprecated models at all times
    candidates.sort(key=lambda m: 1 if tier_policy.is_deprecated_model(m) else 0)
    cross_tier_web = candidates + [
        m
        for t in (3, 2, 1)
        for m in TIER_MODELS.get(t, [])
        if m not in candidates
    ]
    cross_tier_web.sort(key=lambda m: 1 if tier_policy.is_deprecated_model(m) else 0)

    web_ok = _has_healthy_web_session()

    def _usable(mid: str) -> bool:
        if is_model_blocked(mid) or tier_policy.is_deprecated_expired(mid):
            return False
        if not _is_zero_quota(mid):
            return True
        return web_ok and mid.lower() in (
            "gemini-4-neon",
            "gemini-4-hydrogen",
            "gemini-3.8-flash",
            "gemma-4-31b-it",
            "gemma-4-26b-a4b-it",
        )

    def _pick_from(cand_list: List[str], *, honor_excluded: bool) -> Optional[str]:
        if available_models:
            for m in cand_list:
                if honor_excluded and m.lower() in excluded:
                    continue
                if (m in available_models or m.lower() in available_models) and _usable(m):
                    return m
        try:
            from core.mesh import mesh
            for m in cand_list:
                if honor_excluded and m.lower() in excluded:
                    continue
                if mesh.is_model_available(m) and _usable(m):
                    return m
        except Exception:
            pass
        for m in cand_list:
            if honor_excluded and m.lower() in excluded:
                continue
            if _usable(m):
                return m
        return None

    picked = _pick_from(candidates, honor_excluded=True)
    if picked:
        return picked
    if excluded:
        picked = _pick_from(cross_tier_web, honor_excluded=True)
        if picked:
            return picked
    picked = _pick_from(candidates, honor_excluded=False)
    if picked:
        return picked
    return "gemini-4-neon" if forbid_ollama else "ollama/qwen2.5-coder:14b"


def _summarize_existing_files(workspace: Path, exclude_file: str = "", max_files: int = 12) -> str:
    """Builds a concise contract summary of already created project files (symbols/exports)."""
    if not workspace.is_dir():
        return ""
    summaries: List[str] = []
    exts = {".py", ".js", ".ts", ".jsx", ".tsx", ".html", ".css"}
    for p in sorted(workspace.rglob("*")):
        if not p.is_file() or p.suffix.lower() not in exts:
            continue
        rel = p.relative_to(workspace).as_posix()
        if rel == exclude_file:
            continue
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except Exception:
            continue
        imports: List[str] = []
        sigs: List[str] = []
        for line in text.splitlines():
            s = line.strip()
            if not s:
                continue
            if re.match(r"^(?:import\s+|from\s+\S+\s+import\s+|<script\b[^>]*\bsrc=)", s):
                imports.append(s[:100])
                continue
            m_sig = re.match(
                r"^((?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function\s+[A-Za-z_][A-Za-z0-9_]*\s*\([^)]*\)|"
                r"def\s+[A-Za-z_][A-Za-z0-9_]*\s*\([^)]*\)(?:\s*->\s*[^:]+)?|"
                r"class\s+[A-Za-z_][A-Za-z0-9_]*(?:\s*\([^)]*\)|\s+extends\s+[A-Za-z_][A-Za-z0-9_]*)?|"
                r"constructor\s*\([^)]*\)|"
                r"(?:export\s+)?(?:const|let|var)\s+[A-Za-z_][A-Za-z0-9_]*\s*=\s*(?:async\s+)?(?:\([^)]*\)\s*=>|function\s*\([^)]*\))))",
                s,
            )
            if m_sig:
                sigs.append(m_sig.group(1).strip())
                continue
            m_ns = re.match(r"^((?:window|App)\.[A-Za-z0-9_.]+)\s*=", s)
            if m_ns:
                sigs.append(m_ns.group(1))

        sigs = list(dict.fromkeys(sigs))[:12]
        imports = list(dict.fromkeys(imports))[:6]
        parts: List[str] = []
        if imports:
            parts.append("imports=[" + "; ".join(imports) + "]")
        if sigs:
            parts.append("sigs=[" + ", ".join(sigs) + "]")
        if parts:
            summaries.append(f"- {rel}: " + " | ".join(parts))
        else:
            snippet = " ".join(text.splitlines()[:4])[:140]
            summaries.append(f"- {rel}: {snippet}")
        if len(summaries) >= max_files:
            break
    return "\n".join(summaries)


def resolve_local_analyst_model(available_models: Optional[set] = None) -> Optional[str]:
    """Finds an installed DeepSeek-R1 analyst model in the live pool, if available."""
    if not available_models:
        return None
    for cand in ("deepseek-r1:14b", "deepseek-r1:8b", "deepseek-r1:1.5b"):
        if cand in available_models or f"ollama/{cand}" in available_models:
            return f"ollama/{cand}"
    for m in available_models:
        if "deepseek-r1" in str(m).lower():
            return str(m) if str(m).startswith("ollama/") else f"ollama/{m}"
    return None


def _is_contract_or_empty_error(errs: List[str]) -> bool:
    """Detects structural contract / empty-code failures where repeating the same prompt is futile."""
    joined = " ".join(str(e).lower() for e in (errs or []))
    return any(marker in joined for marker in ("не вернул код для", "empty output", "contract"))


def should_escalate_tier(tier_errors: List[List[str]]) -> bool:
    """
    Returns True when a module should escalate to tier + 1:
    - After 2 attempts on the current tier without reducing error count, OR
    - When the last two attempts produced the exact same error signature.
    """
    if len(tier_errors) < MAX_ATTEMPTS_PER_TIER:
        return False
    prev_errs = tier_errors[-2]
    curr_errs = tier_errors[-1]
    if not curr_errs:
        return False
    if len(curr_errs) >= len(prev_errs):
        return True
    return set(curr_errs) == set(prev_errs)


def _quote_unquoted_json_keys(raw_json: str) -> str:
    """Normalizes JS-style object keys without double quotes (and single-quoted keys) to strict JSON keys."""
    s = str(raw_json or "")
    if not s:
        return s
    out: List[str] = []
    stack: List[str] = []
    in_str: Optional[str] = None
    escape = False
    expect_key = False
    n = len(s)
    i = 0
    while i < n:
        ch = s[i]
        if in_str is not None:
            out.append(ch)
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == in_str:
                if in_str == '"':
                    j = i + 1
                    while j < n and s[j] in " \t\r\n":
                        j += 1
                    if j >= n or s[j] in (",", "}", "]", ":"):
                        in_str = None
                        expect_key = False
                else:
                    in_str = None
                    expect_key = False
            i += 1
            continue

        if ch in " \t\r\n":
            out.append(ch)
            i += 1
            continue

        if ch == "{":
            stack.append("{")
            expect_key = True
            out.append(ch)
            i += 1
            continue
        if ch == "[":
            stack.append("[")
            expect_key = False
            out.append(ch)
            i += 1
            continue
        if ch in ("}", "]"):
            if stack:
                stack.pop()
            expect_key = False
            out.append(ch)
            i += 1
            continue
        if ch == ",":
            expect_key = bool(stack and stack[-1] == "{")
            out.append(ch)
            i += 1
            continue
        if ch == ":":
            expect_key = False
            out.append(ch)
            i += 1
            continue

        if ch == '"':
            in_str = '"'
            out.append(ch)
            i += 1
            continue

        if ch == "'":
            j = i + 1
            sq_chars: List[str] = []
            esc_sq = False
            closed = False
            while j < n:
                c2 = s[j]
                if esc_sq:
                    sq_chars.append(c2)
                    esc_sq = False
                elif c2 == "\\":
                    esc_sq = True
                elif c2 == "'":
                    closed = True
                    j += 1
                    break
                else:
                    sq_chars.append(c2)
                j += 1
            if closed:
                raw_sq = "".join(sq_chars).replace('"', '\\"')
                out.append(f'"{raw_sq}"')
                expect_key = False
                i = j
                continue
            in_str = "'"
            out.append(ch)
            i += 1
            continue

        if expect_key and (ch.isalpha() or ch in ("_", "$")):
            j = i + 1
            while j < n and (s[j].isalnum() or s[j] in ("_", "$", "-")):
                j += 1
            k = j
            while k < n and s[k] in " \t\r\n":
                k += 1
            if k < n and s[k] == ":":
                out.append(f'"{s[i:j]}"')
                expect_key = False
                i = j
                continue

        out.append(ch)
        if expect_key:
            expect_key = False
        i += 1
    return "".join(out)


def _repair_unescaped_json_quotes(raw_json: str) -> str:
    """Repairs common LLM JSON defects: unescaped double quotes inside string values, raw newlines, trailing commas."""
    s = str(raw_json or "").strip()
    if not s:
        return s
    s = re.sub(r",\s*([}\]])", r"\1", s)
    out: List[str] = []
    in_str = False
    escape = False
    n = len(s)
    for i, ch in enumerate(s):
        if not in_str:
            if ch == '"':
                in_str = True
            out.append(ch)
            continue
        if escape:
            escape = False
            out.append(ch)
            continue
        if ch == "\\":
            escape = True
            out.append(ch)
            continue
        if ch in ("\n", "\r"):
            if ch == "\n":
                out.append("\\n")
            continue
        if ch == '"':
            # Peek ahead past whitespace: closing quote if next significant char is delimiter or EOF
            j = i + 1
            while j < n and s[j] in " \t\r\n":
                j += 1
            if j >= n or s[j] in (",", "}", "]", ":"):
                in_str = False
                out.append('"')
            else:
                out.append('\\"')
            continue
        out.append(ch)
    return "".join(out)


def _extract_json_dict(raw: str) -> Optional[Dict[str, Any]]:
    text = (raw or "").strip()
    if not text:
        return None
    candidates: List[str] = []
    fence = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        candidates.append(fence.group(1).strip())
    brace = re.search(r"(\{.*\})", text, flags=re.DOTALL)
    if brace:
        b_txt = brace.group(1).strip()
        if b_txt not in candidates:
            candidates.append(b_txt)
    if not candidates:
        candidates.append(text)

    for cand in candidates:
        for attempt_fn in (
            lambda s: s,
            _repair_unescaped_json_quotes,
            lambda s: _repair_unescaped_json_quotes(_quote_unquoted_json_keys(s)),
        ):
            try:
                obj = json.loads(attempt_fn(cand))
                if isinstance(obj, dict):
                    return obj
            except Exception:
                continue
    return None


def _looks_like_raw_source(raw: str, target_file: str) -> bool:
    """Heuristically detects raw source code returned without markdown code fences (e.g. from CDP)."""
    text = (raw or "").strip()
    if not text or len(text) < 20 or text.upper().startswith("NEED_CLARIFICATION:"):
        return False
    ext = Path(target_file).suffix.lower()
    if ext in (".html", ".htm"):
        return any(m in text.lower() for m in ("<!doctype", "<html", "<head", "<body", "<script"))
    if ext == ".css":
        return ("{" in text and "}" in text and ":" in text)
    if ext == ".py":
        return any(
            re.search(pat, text, flags=re.MULTILINE)
            for pat in (r"^\s*(?:import|from)\s+\w+", r"^\s*(?:async\s+)?def\s+\w+\s*\(", r"^\s*class\s+\w+")
        )
    if ext in (".js", ".mjs", ".ts", ".jsx", ".tsx"):
        return any(
            re.search(pat, text, flags=re.MULTILINE)
            for pat in (
                r"^\s*(?:import|export)\s+",
                r"^\s*(?:async\s+)?function\s+\w+\s*\(",
                r"^\s*class\s+\w+",
                r"^\s*(?:const|let|var)\s+\w+\s*=",
                r"^\s*\(\s*function\s*\(",
            )
        )
    return "\n" in text and any(ch in text for ch in ("{", "}", "(", ")", ";"))


def _should_trigger_web_search(error_text: str) -> bool:
    """Disables WebSearch on local syntax/parsing/import/export/contract/404 errors; keeps it for external library issues."""
    low = str(error_text or "").lower()
    if not low.strip():
        return False
    local_only_markers = (
        "syntaxerror",
        "indentationerror",
        "jsondecodeerror",
        "unexpected token",
        "unexpected identifier",
        "не вернул код для",
        "=== file:",
        "batch_parse_error",
        "[truncated]",
        "truncated",
        "пустой файл",
        "файл не создан",
        "local_import",
        "локальный импорт",
        "не найден в workspace",
        "локальный ассет",
        "отсутствует в workspace",
        "missing export",
        "does not provide an export",
        "cannot find module './",
        "cannot find module '../",
        "failed to resolve module specifier",
        "relative references must start with",
        "status of 404",
        "404 (file not found)",
        "file not found",
        "визуальный отк",
        "html_asset",
        "html_importmap",
        "обрыв кода",
        "unclosed",
    )
    if any(m in low for m in local_only_markers):
        return False
    if "err_module_not_found" in low and any(p in low for p in ("'./", "'../", "\"./", "\"../", "file://", "workspace", "/src/")):
        return False
    if "failed to load resource" in low or "responded with a status of 404" in low or "http 404" in low:
        if any(h in low for h in ("127.0.0.1", "localhost", "::1", "workspace", "/src/", "index.html", "style.css")) or "https://" not in low:
            return False
    return True


def _build_importmap_guard_note(
    workspace: Optional[Path],
    target_file: str,
    error_context: str = "",
) -> str:
    """Protects <script type='importmap'> from accidental removal when JS modules use bare specifiers."""
    if not str(target_file or "").lower().endswith((".html", ".htm")):
        return ""
    bare_imports = collect_workspace_bare_imports(workspace) if workspace is not None else set()
    low_ctx = str(error_context or "").lower()
    triggered = bool(bare_imports) or any(
        tok in low_ctx for tok in ("importmap", "node_modules", "failed to resolve module specifier")
    )
    if not triggered:
        return ""
    vendor_files = find_workspace_vendor_js(workspace) if workspace is not None else []
    bare_label = ", ".join(sorted(bare_imports)[:6]) if bare_imports else "three, three/addons/..."
    if vendor_files:
        target_advice = (
            f"Найдены локальные vendor-файлы: {', '.join(vendor_files[:6])}. "
            "Замени несуществующий ./node_modules/... на реальный ./vendor/... путь либо на рабочий CDN URL."
        )
    else:
        target_advice = (
            "Локальной папки ./node_modules/ или ./vendor/ в workspace нет, поэтому замени ./node_modules/... "
            "на рабочий CDN URL (например https://unpkg.com/three@0.170.0/build/three.module.js и "
            "\"three/addons/\": \"https://unpkg.com/three@0.170.0/examples/jsm/\")."
        )
    return (
        "\nПРАВИЛО ДЛЯ IMPORTMAP (КРИТИЧНО):\n"
        f"- КАТЕГОРИЧЕСКИ ЗАПРЕЩЕНО удалять `<script type=\"importmap\">`, так как в JS-модулях используются bare imports ({bare_label}).\n"
        f"- {target_advice}\n"
        "- Сохрани точный маппинг всех bare specifiers в <script type=\"importmap\">."
    )


def _canonicalize_batch_rel(rel_raw: str, expected_files: Optional[List[str]] = None) -> str:
    rel = str(rel_raw or "").strip().strip("`'\"").replace("\\", "/")
    rel = re.sub(r"^(?:\./|/)+", "", rel)
    if not rel or not expected_files:
        return rel
    low = rel.lower()
    for exp in expected_files:
        exp_clean = str(exp or "").strip().replace("\\", "/").lstrip("/")
        if exp_clean.lower() == low:
            return exp_clean
    base_low = Path(rel).name.lower()
    base_matches = [exp for exp in expected_files if Path(str(exp)).name.lower() == base_low]
    if len(base_matches) == 1:
        return base_matches[0]
    return rel


def _parse_batch_markers(raw: str, expected_files: Optional[List[str]] = None) -> Dict[str, str]:
    """Parses `=== FILE: relative/path ===` multi-file batch sections produced by Chrome Bridge."""
    text = strip_web_ui_code_chrome(strip_zca_attribution_banner(str(raw or "")))
    pattern = re.compile(
        r"^[ \t]*(?:[#*>/-]*\s*|<!--\s*)?(?:\*\*|`)?===\s*FILE:\s*([^\r\n=]+?)(?:\s*===|(?=[ \t]*(?:\*\*|`)?(?:\s*-->)?[ \t]*$))(?:\*\*|`)?(?:\s*-->)?[ \t]*(.*)$",
        flags=re.MULTILINE | re.IGNORECASE,
    )
    matches = list(pattern.finditer(text))
    if not matches:
        return {}
    out: Dict[str, str] = {}
    for idx, m in enumerate(matches):
        rel = _canonicalize_batch_rel(m.group(1), expected_files=expected_files)
        trailing = (m.group(2) or "").strip()
        start = m.end()
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(text)
        section = text[start:end].strip("\r\n")
        if trailing and not re.match(r"^```[a-z0-9_-]*$", trailing, flags=re.IGNORECASE):
            section = f"{trailing}\n{section}".strip("\r\n")
        section = re.sub(
            r"\n?[ \t]*===\s*END(?:\s+OF)?\s+FILE(?:S)?\s*===[ \t]*[\s\S]*$",
            "",
            section,
            flags=re.IGNORECASE,
        ).strip("\r\n")
        if idx + 1 == len(matches) and not rel.lower().endswith((".html", ".htm")):
            m_tail_html = re.search(
                r"\n(?:[^\n]{0,120}\n)?(?:```(?:html|htm)\b[\s\S]*$|===\s*END\s+OF\s+FILES\s*===[\s\S]*$|<!DOCTYPE\s+html\b[\s\S]*$|<html\b[\s\S]*$)",
                section,
                flags=re.IGNORECASE,
            )
            if m_tail_html and m_tail_html.start() > 0:
                prefix_cand = section[: m_tail_html.start()].strip()
                if prefix_cand:
                    section = prefix_cand
        body = strip_web_ui_code_chrome(deterministic_pre_fix(section, rel), rel)
        if rel.lower().endswith((".html", ".htm")) and body.strip():
            body = re.sub(r"^\s*```(?:html|htm)?\s*\r?\n?", "", body, flags=re.IGNORECASE)
            body = re.sub(r"\r?\n?```\s*$", "", body).strip()
        if rel and body.strip():
            out[rel] = body
    return out


def _group_modules_into_batches(modules: List[Dict[str, Any]], max_files_per_batch: int = 3) -> List[List[Dict[str, Any]]]:
    """Groups closely related modules into batches of 2-3 files for Chrome Bridge throughput."""
    batches: List[List[Dict[str, Any]]] = []
    cur: List[Dict[str, Any]] = []
    cur_files = 0
    for mod in modules:
        m_files = len(mod.get("files") or []) or 1
        if cur and (cur_files + m_files > max_files_per_batch):
            batches.append(cur)
            cur = []
            cur_files = 0
        cur.append(mod)
        cur_files += m_files
    if cur:
        batches.append(cur)
    return batches


_WEB_TASK_HINTS = (
    "three.js",
    "webgl",
    "es modules",
    "es module",
    "importmap",
    "index.html",
    "style.css",
    "canvas",
    "glsl",
    "<script",
    "браузер",
    "веб-прилож",
    "веб-сцен",
    "3d-аквариум",
    "3d аквариум",
)


def _is_web_project_task(task: str) -> bool:
    low = str(task or "").lower()
    if re.search(r"[\w./\\-]+\.(?:html|css|mjs|jsx|tsx)\b", low):
        return True
    return any(h in low for h in _WEB_TASK_HINTS)


def _format_file_for_review(rel: str, full_text: str, max_chars: int, syntax_ok: bool) -> str:
    """Formats file content for architect_review, sending full text when within budget or head+tail with explicit completeness note."""
    text = str(full_text or "")
    total_chars = len(text)
    total_lines = len(text.splitlines())
    if total_chars <= max_chars:
        return f"=== {rel} (ПОЛНЫЙ ФАЙЛ: {total_lines} строк, {total_chars} симв.) ===\n{text}"

    usable = max(500, int(max_chars) - 260)
    head_budget = max(250, int(usable * 0.58))
    tail_budget = max(200, usable - head_budget)
    if head_budget + tail_budget >= total_chars:
        return f"=== {rel} (ПОЛНЫЙ ФАЙЛ: {total_lines} строк, {total_chars} симв.) ===\n{text}"

    head = text[:head_budget]
    nl_head = head.rfind("\n")
    if nl_head > int(head_budget * 0.6):
        head = head[:nl_head]

    tail_start = max(len(head) + 1, total_chars - tail_budget)
    tail = text[tail_start:]
    nl_tail = tail.find("\n")
    if 0 <= nl_tail < int(len(tail) * 0.4):
        tail = tail[nl_tail + 1 :]

    omitted = max(0, total_chars - len(head) - len(tail))
    gate_label = "OK" if syntax_ok else "см. ошибки"
    from core.audit import detect_truncation as _detect_truncation
    trunc_issue = _detect_truncation(text, rel)
    closing_label = "OK (файл завершён корректно)" if not trunc_issue else f"требует проверки ({trunc_issue})"
    header = (
        f"=== {rel} (ПРЕВЬЮ ПО ЛИМИТУ ПРОМПТА: показаны начало и конец; "
        f"полный файл на диске = {total_lines} строк / {total_chars} симв., "
        f"синтаксис Hard Gate: {gate_label}, закрывающие конструкции: {closing_label}) ==="
    )
    mid = (
        f"\n... [ПРОПУЩЕНО {omitted} симв. в середине файла для экономии контекста; "
        f"файл на диске ПОЛНЫЙ и НЕ обрезан] ...\n"
    )
    return f"{header}\n{head}{mid}{tail}"


_RECONCILE_CODE_EXTS: Tuple[str, ...] = (
    ".html", ".htm", ".css", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".py"
)


def _reconcile_decomposed_modules_with_spec(
    task: str,
    modules: List[Dict[str, Any]],
    is_web_task: bool,
) -> List[Dict[str, Any]]:
    """Ensures explicitly named spec files (especially index.html, style.css, src/main.js, src/renderer.js) are never dropped by compact decompose."""
    if not modules:
        return modules
    spec_files = [
        f for f in extract_project_files_from_spec(task)
        if f.lower().endswith(_RECONCILE_CODE_EXTS)
    ]
    covered = {
        str(f).strip().replace("\\", "/").lstrip("./").lstrip("/").lower()
        for m in modules
        for f in (m.get("files") or [])
    }
    missing = [f for f in spec_files if f.lower() not in covered]
    has_js = any(f.lower().endswith((".js", ".mjs", ".ts", ".tsx", ".jsx")) for f in covered)
    has_html = any(f.lower().endswith((".html", ".htm")) for f in covered)
    if is_web_task and has_js and not has_html and "index.html" not in {m.lower() for m in missing}:
        missing.insert(0, "index.html")

    if not missing:
        return modules

    out = [dict(m, files=list(m.get("files") or [])) for m in modules]
    shell_missing = [f for f in missing if f.lower().endswith((".html", ".htm", ".css"))]
    code_missing = [f for f in missing if f not in shell_missing]

    if shell_missing:
        target_shell = next(
            (
                m for m in out
                if "shell" in str(m.get("role") or "").lower()
                or any(str(x).lower().endswith((".html", ".htm", ".css")) for x in m.get("files") or [])
            ),
            None,
        )
        if target_shell is not None:
            for f in shell_missing:
                if f not in target_shell["files"]:
                    target_shell["files"].append(f)
        else:
            out.insert(0, {
                "role": "web_shell",
                "files": shell_missing,
                "instructions": f"Точка входа и оболочка проекта ({', '.join(shell_missing)}) по спецификации: {str(task or '')[:1200]}",
            })

    if code_missing:
        target_entry = next(
            (
                m for m in out
                if any(k in str(m.get("role") or "").lower() for k in ("app", "main", "entry", "core", "render"))
            ),
            None,
        )
        if target_entry is not None and len(target_entry["files"]) + len(code_missing) <= 4:
            for f in code_missing:
                if f not in target_entry["files"]:
                    target_entry["files"].append(f)
        else:
            out.append({
                "role": "web_entry" if is_web_task else "core_extra",
                "files": code_missing[:6],
                "instructions": f"Обязательные модули из спецификации ({', '.join(code_missing[:6])}): {str(task or '')[:1200]}",
            })
    return out


def _infer_fallback_modules_from_task(task: str) -> Tuple[str, List[Dict[str, Any]]]:
    """Builds realistic module & contract tree from task text (never defaults web tasks to main_impl.py)."""
    cleaned_files = extract_project_files_from_spec(task)

    web_files = [f for f in cleaned_files if f.lower().endswith((".html", ".css", ".js", ".mjs", ".ts", ".jsx", ".tsx"))]
    if web_files:
        shell_files = [f for f in web_files if f.lower().endswith((".html", ".css"))]
        script_files = [f for f in web_files if f.lower().endswith((".js", ".mjs", ".ts", ".jsx", ".tsx"))]
        mods: List[Dict[str, Any]] = []
        if shell_files:
            mods.append({"role": "web_shell", "files": shell_files[:4], "instructions": task})
        if script_files:
            mods.append({"role": "web_scripts", "files": script_files[:12], "instructions": task})
        if mods:
            contract = "Дерево модулей (из ТЗ):\n" + "\n".join(f"- {m['role']}: {', '.join(m['files'])}" for m in mods)
            return contract, mods

    if _is_web_project_task(task):
        mods = [
            {"role": "web_shell", "files": ["index.html", "style.css"], "instructions": task},
            {"role": "web_app", "files": ["src/main.js"], "instructions": task},
        ]
        contract = "Модули веб-проекта:\n- web_shell: index.html, style.css\n- web_app: src/main.js"
        return contract, mods

    py_files = [f for f in cleaned_files if f.lower().endswith(".py")]
    if py_files:
        mods = [{"role": "core_impl", "files": py_files[:5], "instructions": task}]
        return f"Модули:\n- core_impl: {', '.join(py_files[:5])}", mods

    return "Модули:\n- core_impl: main_impl.py", [{"role": "core_impl", "files": ["main_impl.py"], "instructions": task}]


def _is_lang_compatible_with_file(lang: str, code: str, target_file: str) -> bool:
    """Prevents cross-language leakage (e.g. HTML/JS code written into a .py target file)."""
    ext = Path(str(target_file or "")).suffix.lower()
    lang_low = str(lang or "").strip().lower()
    code_low = str(code or "").lstrip().lower()

    if ext == ".py":
        if lang_low in ("js", "javascript", "mjs", "ts", "typescript", "jsx", "tsx", "html", "htm", "css", "scss"):
            return False
        if any(
            code_low.startswith(p)
            for p in (
                "<!doctype",
                "<html",
                "<head",
                "<body",
                "export function ",
                "export default ",
                "export const ",
                "import * as three",
                "document.queryselector",
                "window.addeventlistener",
            )
        ):
            return False
        return True

    if ext in (".js", ".mjs", ".ts", ".jsx", ".tsx"):
        if lang_low in ("py", "python", "html", "htm", "css", "scss"):
            return False
        if re.match(r"^(?:def\s+\w+\s*\(|from\s+\w+\s+import\s+|<!doctype|<html)", code_low):
            return False
        return True

    if ext in (".html", ".htm"):
        return lang_low not in ("py", "python", "css", "scss", "js", "javascript", "ts", "typescript")

    if ext in (".css", ".scss"):
        return lang_low not in ("py", "python", "html", "htm", "js", "javascript", "ts", "typescript")

    return True


def _parse_generated_files(raw: str, expected_files: List[str]) -> Dict[str, str]:
    """
    Deterministic code extractor before Hard Gate:
    Parses JSON files map, `=== FILE: ... ===` batches, markdown code blocks (stripping prose & Web UI chrome),
    or verified raw source code. Rejects cross-language mismatches and phantom module_N files.
    """
    single_rel = expected_files[0].strip().lstrip("/\\") if len(expected_files or []) == 1 else ""
    raw = strip_web_ui_code_chrome(strip_zca_attribution_banner(raw or ""), single_rel)
    parsed_json = _extract_json_dict(raw)
    if parsed_json and isinstance(parsed_json.get("files"), dict):
        out: Dict[str, str] = {}
        for k, v in parsed_json["files"].items():
            if isinstance(k, str) and isinstance(v, str):
                clean_k = k.strip().lstrip("/\\")
                fixed_v = strip_web_ui_code_chrome(deterministic_pre_fix(v, clean_k), clean_k)
                if _is_lang_compatible_with_file("", fixed_v, clean_k):
                    out[clean_k] = fixed_v
        if out:
            return out

    batch_files = _parse_batch_markers(raw, expected_files=expected_files)
    if batch_files:
        missing_expected = [f for f in (expected_files or []) if not batch_files.get(f)]
        if missing_expected:
            blocks_extra = LocalHardGate.extract_code_blocks(raw)
            assigned_bodies = {v.strip() for v in batch_files.values() if v}
            for miss in list(missing_expected):
                miss_low = miss.lower()
                miss_base = Path(miss).name.lower()
                recovered = ""
                for lang, hint, code in blocks_extra:
                    norm_hint = _canonicalize_batch_rel(hint, expected_files=[miss]) if hint else ""
                    if norm_hint.lower() == miss_low or Path(norm_hint).name.lower() == miss_base:
                        cand = strip_web_ui_code_chrome(deterministic_pre_fix(code, miss), miss)
                        if cand.strip() and _is_lang_compatible_with_file(lang, cand, miss):
                            recovered = cand
                            break
                if not recovered and miss_low.endswith((".html", ".htm")):
                    for lang, _, code in blocks_extra:
                        if lang.lower() in ("html", "htm") and re.search(r"<!DOCTYPE\s+html|<html\b", code, re.IGNORECASE):
                            cand = strip_web_ui_code_chrome(deterministic_pre_fix(code, miss), miss)
                            if cand.strip() and cand.strip() not in assigned_bodies:
                                recovered = cand
                                break
                if not recovered and miss_low.endswith((".html", ".htm")):
                    m_doc = re.search(
                        r"(?:<!DOCTYPE\s+html[^>]*>[\s\S]*?</html\s*>|<html\b[^>]*>[\s\S]*?</html\s*>)",
                        raw,
                        flags=re.IGNORECASE,
                    )
                    if m_doc:
                        cand = strip_web_ui_code_chrome(deterministic_pre_fix(m_doc.group(0), miss), miss)
                        if cand.strip() and cand.strip() not in assigned_bodies:
                            recovered = cand
                if recovered:
                    batch_files[miss] = recovered
                    assigned_bodies.add(recovered.strip())
        return batch_files

    blocks = LocalHardGate.extract_code_blocks(raw)
    if len(expected_files) == 1:
        exp_key = expected_files[0].strip().lstrip("/\\")
        exp_name = Path(exp_key).name.lower()
        compat_blocks = [
            (lang, hint, code)
            for lang, hint, code in blocks
            if _is_lang_compatible_with_file(lang, code, exp_key)
        ]
        if compat_blocks:
            for _, hint, code in compat_blocks:
                norm_hint = (hint or "").strip().replace("\\", "/").lstrip("/").lower()
                if norm_hint and (norm_hint == exp_key.lower() or Path(norm_hint).name.lower() == exp_name):
                    return {exp_key: strip_web_ui_code_chrome(deterministic_pre_fix(code, exp_key), exp_key)}
            best_code = max((c for _, _, c in compat_blocks), key=len)
            return {exp_key: strip_web_ui_code_chrome(deterministic_pre_fix(best_code, exp_key), exp_key)}
        if blocks:
            # Explicit fenced blocks existed, all mismatched target language -> reject cleanly instead of writing JS into .py
            return {}
    elif blocks:
        files: Dict[str, str] = {}
        for idx, (lang, hint, code) in enumerate(blocks):
            rel = (hint or "").strip().lstrip("/\\")
            if not rel and idx < len(expected_files):
                rel = expected_files[idx]
            elif not rel:
                continue
            fixed_c = strip_web_ui_code_chrome(deterministic_pre_fix(code, rel), rel)
            if _is_lang_compatible_with_file(lang, fixed_c, rel):
                files[rel] = fixed_c
        if files:
            return files
        return {}

    if expected_files:
        exp_key = expected_files[0].strip().lstrip("/\\")
        pre_cleaned = strip_web_ui_code_chrome(deterministic_pre_fix(raw, exp_key), exp_key).strip()
        if _looks_like_raw_source(pre_cleaned, exp_key) and _is_lang_compatible_with_file("", pre_cleaned, exp_key):
            return {exp_key: pre_cleaned}
        lines = pre_cleaned.splitlines()
        for i, ln in enumerate(lines[:10]):
            s = ln.strip()
            if re.match(
                r"^(?:#!|from\s+\S+\s+import\s+|import\s+|def\s+|async\s+def\s+|class\s+|export\s+|"
                r"const\s+|let\s+|var\s+|function\s+|<!doctype|<html\b|/\*)",
                s,
                re.IGNORECASE,
            ):
                tail = strip_web_ui_code_chrome("\n".join(lines[i:]).strip(), exp_key).strip()
                if _looks_like_raw_source(tail, exp_key) and _is_lang_compatible_with_file("", tail, exp_key):
                    return {exp_key: tail}
                break
    return {}


def _extract_clarification_question(raw: str) -> Optional[str]:
    match = re.search(r"NEED_CLARIFICATION:\s*(.+)", raw or "", flags=re.IGNORECASE)
    return match.group(1).strip() if match else None


def _safe_write_files(workspace: Path, files: Dict[str, str]) -> List[str]:
    written: List[str] = []
    ws_resolved = workspace.resolve()
    ws_resolved.mkdir(parents=True, exist_ok=True)
    for rel_path, content in files.items():
        clean_rel = rel_path.strip().replace("\\", "/").lstrip("/")
        if not clean_rel or ".." in Path(clean_rel).parts:
            continue
        target = (ws_resolved / clean_rel).resolve()
        if ws_resolved not in target.parents and target != ws_resolved:
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        fixed_content = deterministic_pre_fix(content, clean_rel)
        target.write_text(fixed_content, encoding="utf-8")
        written.append(clean_rel)
    return written


def _order_web_files_for_generation(files: List[str]) -> List[str]:
    """Orders CSS/JSON/JS modules before HTML shells so cross-file references resolve cleanly."""
    def _rank(path_str: str) -> Tuple[int, str]:
        low = str(path_str or "").strip().lower()
        if low.endswith((".css", ".scss", ".json")):
            return (0, low)
        if low.endswith((".js", ".mjs", ".ts", ".jsx", ".tsx")):
            return (1, low)
        if low.endswith((".html", ".htm")):
            return (3, low)
        return (2, low)

    return sorted(list(files or []), key=_rank)


def _order_modules_for_generation(modules: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Orders files within each module and schedules HTML-containing modules after assets/scripts."""
    ordered: List[Dict[str, Any]] = []
    for mod in modules or []:
        m_copy = dict(mod)
        m_copy["files"] = _order_web_files_for_generation(list(mod.get("files") or []))
        ordered.append(m_copy)

    def _mod_rank(mod: Dict[str, Any]) -> int:
        files = [str(f).lower() for f in (mod.get("files") or [])]
        if files and all(f.endswith((".css", ".scss", ".json")) for f in files):
            return 0
        if any(f.endswith((".html", ".htm")) for f in files):
            return 2
        return 1

    ordered.sort(key=_mod_rank)
    return ordered


def _stage_and_validate_files(
    workspace: Path,
    files: Dict[str, str],
    req_id: str,
    pending_files: Optional[set] = None,
) -> Tuple[List[str], List[ValidationResult], List[str]]:
    """
    Writes candidate files into an isolated staging directory, runs CPU-only ValidatorRegistry
    (without invoking any LLM cascade), and commits to workspace when non-blocking.
    """
    ws_resolved = workspace.resolve()
    ws_resolved.mkdir(parents=True, exist_ok=True)
    safe_req = re.sub(r"[^a-zA-Z0-9_-]+", "_", str(req_id or "stage"))[:32]
    staging_root = ws_resolved / ".zca_staging" / safe_req
    staging_root.mkdir(parents=True, exist_ok=True)

    staged_paths: List[str] = []
    results: List[ValidationResult] = []
    blocking_errors: List[str] = []

    try:
        # Mirror existing workspace files (shallow/non-staging) into staging so relative import checks see them
        for existing in ws_resolved.rglob("*"):
            if not existing.is_file():
                continue
            rel_ex = existing.relative_to(ws_resolved).as_posix()
            if rel_ex.startswith(".zca_staging/"):
                continue
            dst_ex = staging_root / rel_ex
            dst_ex.parent.mkdir(parents=True, exist_ok=True)
            if not dst_ex.exists():
                shutil.copy2(existing, dst_ex)

        staged_paths = _safe_write_files(staging_root, files)
        results = validate_files_in_cpu_contour(staging_root, staged_paths, pending_files=pending_files)
        for vr in results:
            if vr.is_blocking():
                prefix = "[TRUNCATED] " if vr.outcome == ValidationOutcome.TRUNCATED else ""
                line_info = f" (line {vr.line})" if vr.line else ""
                blocking_errors.append(f"{prefix}{vr.file}{line_info}: {vr.message}")

        if not blocking_errors:
            committed = _safe_write_files(ws_resolved, files)
            return committed, results, []
        return staged_paths, results, blocking_errors
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)
        staging_parent = ws_resolved / ".zca_staging"
        if staging_parent.is_dir():
            try:
                if not any(staging_parent.iterdir()):
                    staging_parent.rmdir()
            except Exception:
                pass


def validate_files_in_cpu_contour(
    workspace: Path,
    file_paths: List[str],
    pending_files: Optional[set] = None,
) -> List[ValidationResult]:
    """Runs isolated CPU-only ValidatorRegistry across file_paths (never triggers LLM cascades)."""
    results: List[ValidationResult] = []
    for rel in file_paths:
        target = (workspace / rel).resolve()
        if not target.is_file():
            results.append(ValidationResult(
                outcome=ValidationOutcome.FAIL,
                file=rel,
                rule="missing_file",
                message=f"Файл не создан: {rel}",
            ))
            continue
        content = target.read_text(encoding="utf-8", errors="replace")
        if not content.strip():
            results.append(ValidationResult(
                outcome=ValidationOutcome.FAIL,
                file=rel,
                rule="empty_file",
                message=f"Пустой файл: {rel}",
            ))
            continue
        results.append(validator_registry.validate(rel, content, workspace=workspace, pending_files=pending_files))
    return results


def run_local_hard_gate(
    workspace: Path,
    file_paths: List[str],
    pending_files: Optional[set] = None,
) -> List[str]:
    """Runs deterministic in-process / CPU checks; returns only blocking FAIL/TRUNCATED errors."""
    errors: List[str] = []
    for vr in validate_files_in_cpu_contour(workspace, file_paths, pending_files=pending_files):
        if vr.is_blocking():
            prefix = "[TRUNCATED] " if vr.outcome == ValidationOutcome.TRUNCATED else ""
            line_info = f" (line {vr.line})" if vr.line else ""
            errors.append(f"{prefix}{vr.file}{line_info}: {vr.message}")
    return errors


async def verify_web_via_cdp(workspace: Path) -> Tuple[List[str], Optional[bytes]]:
    """
    If index.html exists, opens it in Isolated Chrome (CDP) or falls back to Playwright headless Chromium,
    collects console.error / pageerror / HTTP>=400, verifies non-zero canvas/root render,
    and captures a PNG screenshot for Gemini Decision 1 visual QC.
    """
    index_file = workspace / "index.html"
    if not index_file.is_file():
        return [], None

    cdp_url: Optional[str] = None
    try:
        from core.browser_launcher import browser_launcher
        from core.browser_session import engine
        try:
            cdp_url = await browser_launcher.ensure_cdp_running(timeout=8.0)
        except Exception:
            cdp_url = None
    except Exception:
        return [], None

    class _QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

    handler = functools.partial(_QuietHandler, directory=str(workspace))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    runtime_errors: List[str] = []
    screenshot_bytes: Optional[bytes] = None
    try:
        await engine._ensure_playwright()
        browser = None
        launched_headless = False
        if cdp_url:
            try:
                browser = await engine.playwright.chromium.connect_over_cdp(cdp_url)
            except Exception as cdp_exc:
                logger.debug(f"[Pipeline] CDP connect failed ({cdp_exc}); falling back to Playwright headless")
                browser = None
        if browser is None:
            browser = await engine.playwright.chromium.launch(headless=True)
            launched_headless = True
        page = None
        try:
            if launched_headless:
                ctx = await browser.new_context()
            else:
                ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()
            page.on("pageerror", lambda exc: runtime_errors.append(f"pageerror: {exc}"))
            page.on(
                "console",
                lambda msg: runtime_errors.append(f"console.error: {msg.text}")
                if msg.type == "error"
                else None,
            )
            page.on(
                "response",
                lambda resp: runtime_errors.append(f"http_error {resp.status}: {resp.url}")
                if getattr(resp, "status", 0) >= 400
                else None,
            )
            await page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded", timeout=10000)
            await asyncio.sleep(2.0)
            try:
                dom_probe = await page.evaluate(
                    """() => {
                        const root = document.querySelector('#app, #root, main') || document.body;
                        const rootRect = root ? root.getBoundingClientRect() : { width: 0, height: 0 };
                        const textLen = (document.body && document.body.innerText || '').trim().length;
                        const canvases = Array.from(document.querySelectorAll('canvas'));
                        const svgs = Array.from(document.querySelectorAll('svg'));
                        let zeroCanvas = false;
                        let blankCanvas = false;
                        for (const c of canvases) {
                            const r = c.getBoundingClientRect();
                            if (c.width <= 0 || c.height <= 0 || r.width <= 0 || r.height <= 0) {
                                zeroCanvas = true;
                                continue;
                            }
                            try {
                                const ctx2d = c.getContext('2d');
                                if (ctx2d) {
                                    const sampleW = Math.min(32, c.width);
                                    const sampleH = Math.min(32, c.height);
                                    const data = ctx2d.getImageData(0, 0, sampleW, sampleH).data;
                                    let nonZero = false;
                                    for (let i = 0; i < data.length; i += 4) {
                                        if (data[i + 3] > 0 && (data[i] > 2 || data[i + 1] > 2 || data[i + 2] > 2)) {
                                            nonZero = true;
                                            break;
                                        }
                                    }
                                    if (!nonZero) blankCanvas = true;
                                }
                            } catch (e) {}
                        }
                        return {
                            rootWidth: rootRect.width || 0,
                            rootHeight: rootRect.height || 0,
                            textLen,
                            canvasCount: canvases.length,
                            svgCount: svgs.length,
                            zeroCanvas,
                            blankCanvas,
                        };
                    }"""
                )
                if dom_probe:
                    if dom_probe.get("rootWidth", 0) <= 0 or dom_probe.get("rootHeight", 0) <= 0:
                        runtime_errors.append("empty_render: корневой контейнер имеет нулевые размеры")
                    if dom_probe.get("zeroCanvas"):
                        runtime_errors.append("blank_canvas: элемент <canvas> имеет нулевые размеры")
                    elif dom_probe.get("blankCanvas"):
                        runtime_errors.append("blank_canvas: <canvas> полностью пустой/чёрный")
                    elif (
                        dom_probe.get("textLen", 0) == 0
                        and dom_probe.get("canvasCount", 0) == 0
                        and dom_probe.get("svgCount", 0) == 0
                    ):
                        runtime_errors.append("empty_render: страница пустая (нет текста, canvas или svg)")
            except Exception:
                pass
            try:
                screenshot_bytes = await page.screenshot(type="png")
            except Exception:
                screenshot_bytes = None
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            try:
                await browser.close()
            except Exception:
                pass
    except Exception as exc:
        logger.debug(f"[Pipeline] CDP web check skipped/note: {exc}")
    finally:
        httpd.shutdown()
        httpd.server_close()
    return runtime_errors, screenshot_bytes


async def verify_web_runtime(workspace: Path) -> Tuple[List[str], Optional[bytes]]:
    """Optional Playwright runtime post-check gate for generated web projects (index.html)."""
    return await verify_web_via_cdp(workspace)


class AutonomousPipeline:
    """Orchestrates Decision 1 routing, Q&A, VRAM-swapped execution, visual QC, and review."""

    def __init__(
        self,
        orchestrator: Any,
        status_cb: Optional[Callable[[Dict[str, Any]], None]] = None,
        ask_user_cb: Optional[Callable[[List[str]], Awaitable[str]]] = None,
    ) -> None:
        self.orchestrator = orchestrator
        self.status_cb = status_cb
        self.ask_user_cb = ask_user_cb
        self._available_models: Optional[set] = None
        self._routing_decisions: List[Dict[str, Any]] = []
        self._active_local_model: Optional[str] = None
        self._project_contract: str = ""
        self._task_class: str = "auto"
        self._hard_stopped_files: set = set()

    def _record_decision(
        self,
        stage: str,
        requested_model: str,
        actual_model: str,
        selection_reason: str,
        fallback_reason: Optional[str] = None,
        downgraded: bool = False,
        tier: int = 0,
    ) -> None:
        entry = {
            "stage": stage,
            "tier": tier,
            "requested_model": requested_model,
            "actual_model": actual_model,
            "selection_reason": selection_reason,
            "fallback_reason": fallback_reason,
            "downgraded": downgraded,
        }
        self._routing_decisions.append(entry)
        logger.info(
            f"[PipelineRouter] stage={stage} tier_{tier} requested={requested_model} "
            f"actual={actual_model} downgraded={downgraded} reason={fallback_reason or selection_reason}"
        )

    def _emit(self, step: str, tier: int = 0, module: str = "", message: str = "") -> None:
        if self.status_cb:
            self.status_cb({"step": step, "tier": tier, "module": module, "message": message})

    async def _refresh_available_models(self) -> Optional[set]:
        if hasattr(self.orchestrator, "get_available_models"):
            try:
                self._available_models = await self.orchestrator.get_available_models()
            except Exception:
                self._available_models = None
        return self._available_models

    async def _call_model(
        self,
        prompt: str,
        model_id: str,
        req_id: str,
        stage: str = "model_call",
        tier: int = 0,
        system_instructions: Optional[str] = None,
        structured_output: bool = False,
        thinking_level: Optional[str] = None,
        role_tag: Optional[str] = None,
        allow_ollama_fallback: bool = True,
    ) -> str:
        from core.config import (
            assert_model_not_blocked,
            config as app_cfg,
            normalize_orchestration_mode,
            normalize_role_tag,
            resolve_manual_chain_candidates,
        )
        assert_model_not_blocked(model_id)
        eff_role_tag = normalize_role_tag(role_tag, stage=stage)
        orch_cfg = getattr(app_cfg, "orchestration", None)
        orch_mode = normalize_orchestration_mode(getattr(orch_cfg, "mode", "auto"))
        on_step_failure = "stop" if str(getattr(orch_cfg, "on_step_failure", "next") or "next").lower() == "stop" else "next"
        manual_chain = resolve_manual_chain_candidates(app_cfg, role_tag=eff_role_tag) if orch_mode == "manual" else []
        eff_allow_ollama_fb = bool(allow_ollama_fallback and self._is_local_ollama_allowed_and_available())

        if model_id and model_id.startswith("ollama/"):
            prev_local = getattr(self, "_active_local_model", None)
            if prev_local and prev_local != model_id:
                await self._unload_local_model(prev_local)
            self._active_local_model = model_id

        async def _invoke_single(cand_model: str, cand_contour: Optional[str] = None) -> str:
            import inspect
            assert_model_not_blocked(cand_model)
            if cand_model.startswith("ollama/"):
                prev_loc = getattr(self, "_active_local_model", None)
                if prev_loc and prev_loc != cand_model:
                    await self._unload_local_model(prev_loc)
                self._active_local_model = cand_model
            q_params = inspect.signature(self.orchestrator.query).parameters
            has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in q_params.values())
            supports_extra = ("channel" in q_params) or has_varkw
            supports_inject = ("inject_signature" in q_params) or has_varkw
            supports_role = ("role_tag" in q_params) or has_varkw
            has_aistudio = hasattr(getattr(self.orchestrator, "browser_engine", None), "query_aistudio")
            extra_kw: Dict[str, Any] = {}
            if supports_inject:
                extra_kw["inject_signature"] = False
            if supports_role and eff_role_tag:
                extra_kw["role_tag"] = eff_role_tag
            if supports_extra and not str(cand_model or "").startswith("ollama/"):
                from core.mesh import mesh
                if cand_contour in ("google:aistudio", "aistudio-web"):
                    ch = "aistudio-web"
                elif cand_contour in ("google:gemini-web", "gemini-web"):
                    ch = "gemini-web"
                elif has_aistudio:
                    ch = None if mesh.is_channel_in_cooldown("aistudio-web")[0] else "aistudio-web"
                else:
                    ch = None
                return await self.orchestrator.query(
                    prompt,
                    cand_model,
                    req_id=req_id,
                    channel=ch,
                    system_instructions=system_instructions,
                    structured_output=structured_output,
                    thinking_level=thinking_level,
                    **extra_kw,
                )
            return await self.orchestrator.query(prompt, cand_model, req_id=req_id, **extra_kw)

        try:
            manual_contour = None
            if manual_chain:
                for mc_contour, mc_model in manual_chain:
                    if mc_model.lower() == str(model_id or "").strip().lower():
                        manual_contour = mc_contour
                        break
            res = await _invoke_single(model_id, cand_contour=manual_contour)
            meta = getattr(self.orchestrator, "_last_route_meta", None)
            if isinstance(meta, dict) and meta.get("actual_model"):
                self._record_decision(
                    stage=stage,
                    requested_model=model_id,
                    actual_model=str(meta.get("actual_model")),
                    selection_reason=str(meta.get("selection_reason") or f"Штатный выбор tier_{tier} ({model_id})"),
                    fallback_reason=meta.get("fallback_reason"),
                    downgraded=bool(meta.get("downgraded", False)),
                    tier=tier,
                )
            else:
                self._record_decision(
                    stage=stage,
                    requested_model=model_id,
                    actual_model=model_id,
                    selection_reason=f"Штатный выбор tier_{tier} ({model_id})",
                    fallback_reason=None,
                    downgraded=False,
                    tier=tier,
                )
            return res
        except LocalLLMRefusalError:
            if orch_mode == "manual" and manual_chain and on_step_failure == "stop":
                raise ManualChainStoppedError(f"Ручная цепочка остановлена на модели '{model_id}' (отказ/отписка, on_step_failure=stop).")
            if orch_mode != "manual" or not manual_chain:
                raise
            primary_exc: Exception = LocalLLMRefusalError(f"Модель '{model_id}' вернула отказ/отписку.")
        except Exception as exc:
            if isinstance(getattr(exc, "__cause__", None), LocalLLMRefusalError) and orch_mode != "manual":
                raise exc.__cause__
            primary_exc = exc

        if orch_mode == "manual" and manual_chain:
            if on_step_failure == "stop":
                raise ManualChainStoppedError(f"Ручная цепочка остановлена на '{model_id}': {primary_exc}") from primary_exc
            remaining = [
                (c, m) for c, m in manual_chain
                if m.lower() != str(model_id or "").strip().lower()
            ]
            last_manual_exc: Exception = primary_exc
            for next_contour, next_model in remaining:
                try:
                    res = await _invoke_single(next_model, cand_contour=next_contour)
                    ref_msg = detect_llm_refusal(res)
                    if ref_msg:
                        raise LocalLLMRefusalError(f"Модель '{next_model}' вернула отписку: {ref_msg}")
                    self._record_decision(
                        stage=stage,
                        requested_model=model_id,
                        actual_model=next_model,
                        selection_reason=f"Ручная цепочка: переход на '{next_model}' ({next_contour})",
                        fallback_reason=f"Шаг '{model_id}' не сработал ({last_manual_exc}); переход к '{next_model}'",
                        downgraded=True,
                        tier=tier,
                    )
                    return res
                except Exception as step_exc:
                    last_manual_exc = step_exc
            raise ManualChainStoppedError(
                f"Все модели ручной цепочки завершились с ошибкой (последняя: {last_manual_exc})"
            ) from last_manual_exc

        if hasattr(self.orchestrator, "query_three_tier_cascade"):
            import inspect
            logger.warning(f"[Pipeline] Model '{model_id}' failed ({primary_exc}), falling back to 3-tier cascade...")
            c_params = inspect.signature(self.orchestrator.query_three_tier_cascade).parameters
            c_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in c_params.values())
            c_kw: Dict[str, Any] = {}
            if ("role_tag" in c_params or c_varkw) and eff_role_tag:
                c_kw["role_tag"] = eff_role_tag
            if "allow_ollama_fallback" in c_params or c_varkw:
                c_kw["allow_ollama_fallback"] = eff_allow_ollama_fb
            elif (not eff_allow_ollama_fb) and ("task_class" in c_params or c_varkw):
                c_kw["task_class"] = "architecture"
            res, used_model = await self.orchestrator.query_three_tier_cascade(prompt, req_id=req_id, **c_kw)
            meta = getattr(self.orchestrator, "_last_route_meta", None) or {}
            fb = f"Модель '{model_id}' отказала ({primary_exc})"
            if meta.get("fallback_reason"):
                fb += f"; {meta['fallback_reason']}"
            self._record_decision(
                stage=stage,
                requested_model=model_id,
                actual_model=used_model,
                selection_reason=f"Фоллбэк каскада на '{used_model}'",
                fallback_reason=fb,
                downgraded=True,
                tier=tier,
            )
            return res
        raise primary_exc

    async def _unload_local_model(self, model_id: str) -> None:
        """Frees VRAM before swapping between DeepSeek and Qwen."""
        if not model_id or not model_id.startswith("ollama/"):
            return
        ol = getattr(self.orchestrator, "ollama", None)
        if ol is not None and hasattr(ol, "unload_model"):
            await ol.unload_model(model_id)

    def _resolve_decompose_model(self, exclude_models: Optional[set] = None) -> str:
        """Selects planner/JSON model from manual chain (when manual) or Tier 3 (excluding failed/deprecated models)."""
        from core.config import config as app_cfg, is_model_blocked, normalize_orchestration_mode, resolve_manual_chain_candidates
        from core.tier_policy import tier_policy

        orch_cfg = getattr(app_cfg, "orchestration", None)
        if normalize_orchestration_mode(getattr(orch_cfg, "mode", "auto")) == "manual":
            manual_cands = resolve_manual_chain_candidates(app_cfg, role_tag="architect")
            if manual_cands:
                return resolve_tier_model(
                    3,
                    self.orchestrator,
                    getattr(self, "_available_models", None),
                    task_class="architecture",
                    exclude_models=exclude_models,
                    role_tag="architect",
                )

        excluded = {str(m).strip().lower() for m in (exclude_models or ()) if str(m or "").strip()}
        try:
            eff_policy = getattr(self.orchestrator, "execution_policy", None) or getattr(app_cfg, "execution", None)
            prof_val = str(getattr(getattr(eff_policy, "profile", None), "value", getattr(eff_policy, "profile", "web_only"))).lower()
        except Exception:
            prof_val = "web_only"

        try:
            t3_decision = tier_policy.resolve_tier(3, execution_profile=prof_val)
            t3_cands = [t3_decision.model] + list(t3_decision.fallback_models or [])
        except Exception:
            t3_cands = ["gemini-3.8-flash", "gemma-4-26b-a4b-it", "gemini-4-neon", "gemini-4-hydrogen"]

        filtered = [
            m for m in t3_cands
            if not is_model_blocked(m)
            and not tier_policy.is_deprecated_expired(m)
            and not tier_policy.is_deprecated_model(m)
            and m.lower() not in excluded
        ]
        avail = getattr(self, "_available_models", None)
        if avail:
            avail_low = {str(a).lower() for a in avail}
            for m in filtered:
                if m in avail or m.lower() in avail_low:
                    return m
            return resolve_tier_model(
                1,
                self.orchestrator,
                avail,
                task_class="architecture",
                exclude_models=exclude_models,
            )
        if filtered:
            return filtered[0]
        return resolve_tier_model(
            3,
            self.orchestrator,
            avail,
            task_class="architecture",
            exclude_models=exclude_models,
        )

    async def _decompose(
        self,
        task: str,
        req_id: str,
        suggested_roles: Optional[List[str]] = None,
        domain_invariants: Optional[List[str]] = None,
    ) -> Tuple[str, List[Dict[str, Any]], List[str]]:
        self._emit("decompose", tier=3, message="Главный Архитектор сжимает ТЗ, формирует рубрику качества и разбивает на модули")
        arch_model = self._resolve_decompose_model()
        roles_hint = f"Рекомендованные роли: {', '.join(suggested_roles)}. " if suggested_roles else ""
        prompt = (
            "Ты Главный Архитектор. Сожми задачу пользователя без потери требований, "
            "сформулируй 4-6 конкретных критериев приёмки и анти-заглушек (quality_rubric) строго под эту задачу, "
            "составь компактный project_contract (до 2000 символов: дерево файлов, экспортируемые функции/классы и сигнатуры, "
            "общие константы, инварианты координат/форматов) и разбей проект на чистые модули.\n"
            f"{roles_hint}"
            "Ответь СТРОГО валидным JSON:\n"
            '{"compressed_spec": "...", "project_contract": "...", '
            '"quality_rubric": ["критерий 1", "критерий 2", "критерий 3", "критерий 4"], '
            '"modules": [{"role": "module_name", "files": ["file1.ext"], "instructions": "..."}]}\n\n'
            f"ЗАДАЧА:\n{task}"
        )
        decompose_timeout = float(os.getenv("ZCA_DECOMPOSE_TIMEOUT_S", "55"))
        raw = ""
        decompose_failed = False
        decompose_prompt = (
            compact_prompt_preserving_file_graph(prompt, max_chars=7400)
            if str(arch_model or "").startswith("ollama/") and len(prompt) > 7400
            else prompt
        )
        try:
            raw = await asyncio.wait_for(
                self._call_model(
                    decompose_prompt,
                    arch_model,
                    req_id=f"{req_id}-arch",
                    stage="decompose",
                    tier=3,
                    structured_output=True,
                    thinking_level="Low",
                    role_tag="architect",
                ),
                timeout=decompose_timeout,
            )
        except Exception as dec_exc:
            decompose_failed = True
            logger.warning(f"[Pipeline] Decompose timed out/failed on '{arch_model}' ({dec_exc}); resetting hung CDP & falling back...")
            arch_low = str(arch_model).lower()
            if any(k in arch_low for k in ("argon", "carbon", "neon", "web", "flash", "gemma")):
                try:
                    from core.browser_launcher import browser_launcher
                    if hasattr(browser_launcher, "force_reset"):
                        await browser_launcher.force_reset()
                except Exception:
                    pass
                try:
                    from core.mesh import mesh
                    acc_id = mesh.get_active_web_account("gemini")
                    if acc_id:
                        mesh.record_web_failure("gemini", acc_id)
                except Exception:
                    pass

        parsed = _extract_json_dict(raw) if raw else None
        if decompose_failed or not (parsed and isinstance(parsed.get("modules"), list) and parsed["modules"]):
            fb_model = self._resolve_decompose_model(exclude_models={arch_model})
            if fb_model == arch_model:
                fb_model = resolve_tier_model(
                    2,
                    self.orchestrator,
                    self._available_models,
                    task_class="architecture",
                    exclude_models={arch_model},
                )
            try:
                fb_prompt = (
                    compact_prompt_preserving_file_graph(prompt, max_chars=7400)
                    if str(fb_model or "").startswith("ollama/") and len(prompt) > 7400
                    else prompt
                )
                raw_fb = await asyncio.wait_for(
                    self._call_model(
                        fb_prompt,
                        fb_model,
                        req_id=f"{req_id}-arch-fb",
                        stage="decompose_fallback",
                        tier=3,
                        structured_output=True,
                        thinking_level="Low",
                        role_tag="architect",
                    ),
                    timeout=decompose_timeout,
                )
                parsed_fb = _extract_json_dict(raw_fb) if raw_fb else None
                if parsed_fb and isinstance(parsed_fb.get("modules"), list) and parsed_fb["modules"]:
                    parsed = parsed_fb
            except Exception:
                pass
        fallback_rubric = list(domain_invariants or DOMAIN_INVARIANTS["general_software"])[:6]
        is_web_task = _is_web_project_task(task)
        if parsed and isinstance(parsed.get("modules"), list) and parsed["modules"]:
            modules = []
            for idx, m in enumerate(parsed["modules"][:12], 1):
                if not isinstance(m, dict):
                    continue
                role = str(m.get("role") or f"module_{idx}").strip()
                files = sanitize_extracted_project_files([str(f).strip() for f in (m.get("files") or []) if str(f).strip()])
                instr = str(m.get("instructions") or task).strip()
                default_ext_file = f"src/{role}.js" if is_web_task else f"{role}.py"
                modules.append({"role": role, "files": files or [default_ext_file], "instructions": instr})
            modules = _reconcile_decomposed_modules_with_spec(task, modules, is_web_task)
            raw_rubric = parsed.get("quality_rubric")
            rubric = (
                [str(r).strip() for r in raw_rubric if str(r).strip()][:6]
                if isinstance(raw_rubric, list) and len(raw_rubric) >= 2
                else fallback_rubric
            )
            if modules:
                raw_contract = str(parsed.get("project_contract") or "").strip()
                all_mod_files = [f for m in modules for f in (m.get("files") or [])]
                if not raw_contract:
                    tree_lines = [f"- {m['role']}: {', '.join(m['files'])}" for m in modules]
                    raw_contract = "Дерево модулей:\n" + "\n".join(tree_lines)
                    if domain_invariants:
                        raw_contract += "\nИнварианты:\n- " + "\n- ".join(domain_invariants[:4])
                else:
                    missing_in_contract = [f for f in all_mod_files if f.lower() not in raw_contract.lower()]
                    if missing_in_contract:
                        raw_contract = f"Обязательные файлы: {', '.join(all_mod_files)}\n" + raw_contract
                self._project_contract = raw_contract[:2048]
                return str(parsed.get("compressed_spec") or task), modules, rubric

        fb_contract, fb_modules = _infer_fallback_modules_from_task(task)
        fb_modules = _reconcile_decomposed_modules_with_spec(task, fb_modules, is_web_task)
        self._project_contract = fb_contract[:2048]
        return task, fb_modules, fallback_rubric

    def _build_compact_ollama_prompt(
        self,
        role: str,
        target_file: str,
        compressed_spec: str,
        instructions: str,
        err_ctx: str,
    ) -> str:
        """Builds a compact <= 7500-char single-file prompt prioritizing contract/neighbor interfaces over long spec."""
        header = f"Роль: {role}\nЦелевой файл (пиши ТОЛЬКО один этот файл): {target_file}\n"
        footer = (
            f"\n\nВерни ТОЛЬКО полный чистый рабочий исходный код файла '{target_file}' "
            "без пояснений, без JSON-обёрток, без вопросов об уточнении и без лишнего текста."
        )
        compact_err = str(err_ctx or "")[:3600]
        compact_instr = str(instructions or "")[:1500]
        graph_block = ""
        combined_graph_src = f"{getattr(self, '_project_contract', '')}\n{compressed_spec or ''}"
        if len(str(compressed_spec or "")) > 1200 and "ОБЯЗАТЕЛЬНЫЙ ГРАФ ФАЙЛОВ" not in compact_err:
            graph_block = extract_file_graph_block(combined_graph_src, max_block_chars=1100)
        graph_section = f"\n{graph_block}" if graph_block else ""
        fixed_overhead = len(header) + len(footer) + len(compact_err) + len(compact_instr) + len(graph_section) + 32
        spec_budget = max(400, min(2000, MAX_FILE_PROMPT_CHARS_OLLAMA - fixed_overhead))
        compact_spec = str(compressed_spec or "")[:spec_budget]
        mod_prompt = (
            f"{header}"
            f"Спецификация: {compact_spec}\n"
            f"Инструкция: {compact_instr}"
            f"{graph_section}\n"
            f"{compact_err}"
            f"{footer}"
        )
        if len(mod_prompt) > MAX_FILE_PROMPT_CHARS_OLLAMA:
            mod_prompt = mod_prompt[:MAX_FILE_PROMPT_CHARS_OLLAMA]
        return mod_prompt

    def _is_local_ollama_allowed_and_available(self) -> bool:
        """Returns True if local_llm_enabled and active profile permit local:ollama and an Ollama model/driver is available."""
        try:
            from core.config import config as app_cfg
            eff_policy = getattr(self.orchestrator, "execution_policy", None) or getattr(app_cfg, "execution", None)
            if getattr(eff_policy, "local_llm_enabled", True) is False or getattr(getattr(app_cfg, "policies", None), "local_llm_enabled", True) is False:
                return False
            prof_val = str(
                getattr(getattr(eff_policy, "profile", None), "value", getattr(eff_policy, "profile", "web_local"))
            ).lower()
        except Exception:
            prof_val = "web_local"
        if prof_val == "web_only":
            return False
        if any(str(m).startswith("ollama/") for m in (self._available_models or ())):
            return True
        return getattr(self.orchestrator, "ollama", None) is not None

    def _pick_local_ollama_model(self, exclude_models: Optional[set] = None) -> Optional[str]:
        """Selects an untried local Ollama coder model (preferring qwen2.5-coder over deepseek-r1)."""
        excluded = {str(m).strip().lower() for m in (exclude_models or ()) if str(m or "").strip()}
        avail = list(self._available_models or ())
        ollama_avail = [
            str(m)
            for m in avail
            if str(m).startswith("ollama/") and not is_embedding_model(m) and str(m).strip().lower() not in excluded
        ]
        for preferred in ("ollama/qwen2.5-coder:14b", "ollama/qwen2.5-coder:7b", "ollama/qwen2.5-coder:3b"):
            if preferred in ollama_avail:
                return preferred
        non_r1 = [m for m in ollama_avail if "deepseek-r1" not in m.lower()]
        if non_r1:
            return non_r1[0]
        if ollama_avail:
            return ollama_avail[0]
        if getattr(self.orchestrator, "ollama", None) is not None and "ollama/qwen2.5-coder:14b" not in excluded:
            return "ollama/qwen2.5-coder:14b"
        return None

    @staticmethod
    def _is_contour_cb_open(mesh_obj: Any, aliases: Tuple[str, ...]) -> bool:
        """Returns True if any Circuit Breaker for contour aliases is OPEN and no CLOSED health record exists."""
        if not hasattr(mesh_obj, "get_channel_health_snapshot"):
            return False
        snap = mesh_obj.get_channel_health_snapshot() or {}
        matches = [
            hv for hk, hv in snap.items()
            if any(
                hk == a or hk.startswith(f"{a}:") or str(hv.get("channel") or "").lower() == a
                for a in aliases
            )
        ]
        if not matches:
            return False
        return any(str(h.get("cb_state") or "").upper() == "OPEN" for h in matches) and not any(
            str(h.get("cb_state") or "").upper() == "CLOSED" for h in matches
        )

    def _are_cloud_contours_unavailable(self) -> bool:
        """Returns True when BOTH web contours are in cooldown/OPEN CB AND no healthy cloud API key exists."""
        try:
            from core.mesh import mesh
            gw_contour_cd = bool(mesh.is_contour_in_cooldown("google:gemini-web")[0])
            gw_pool = (getattr(mesh, "_web_pools", None) or {}).get("gemini", [])
            gw_down = gw_contour_cd or self._is_contour_cb_open(mesh, ("google:gemini-web", "gemini-web", "gemini")) or (
                bool(gw_pool) and all(mesh.is_web_account_in_cooldown("gemini", st.account_id)[0] for st in gw_pool)
            )
            as_contour_cd = bool(mesh.is_contour_in_cooldown("google:aistudio")[0]) or bool(
                mesh.is_channel_in_cooldown("aistudio-web")[0]
            )
            as_pool = (getattr(mesh, "_web_pools", None) or {}).get("aistudio-web", [])
            as_down = as_contour_cd or self._is_contour_cb_open(mesh, ("google:aistudio", "aistudio-web", "aistudio")) or (
                bool(as_pool) and all(mesh.is_web_account_in_cooldown("aistudio-web", st.account_id)[0] for st in as_pool)
            )
            has_healthy_api = any(
                st.is_healthy()
                for pool in (getattr(mesh, "_pools", None) or {}).values()
                for st in pool
            )
            return bool(gw_down and as_down and not has_healthy_api)
        except Exception:
            return False

    async def _run_module_file(
        self,
        role: str,
        target_file: str,
        instructions: str,
        compressed_spec: str,
        workspace: Path,
        req_id: str,
        start_tier: int = 0,
        external_feedback: str = "",
        search_hints: str = "",
        quality_rubric: Optional[List[str]] = None,
        pending_files: Optional[set] = None,
    ) -> Tuple[int, List[str], List[str]]:
        """Generates and validates a single file with VRAM swap (DeepSeek <-> Qwen), Q&A, refusal guard, and contract-loop guard."""
        tier = max(0, min(MAX_TIER, start_tier))
        tier_error_history: List[List[str]] = []
        last_written: List[str] = []
        last_errors: List[str] = []
        clarifications_used = 0
        clarification_notes: List[str] = []
        contract_fail_streak = 0
        repair_attempts = 0
        last_file_sha: Optional[str] = None
        seen_error_signatures: set = set()
        failed_models_on_file: set = set()

        analyst_model = resolve_local_analyst_model(self._available_models)
        analyst_report = ""

        # Step 2a: Run DeepSeek analyst pre-pass only when explicitly enabled (avoid 45s+ <think> overhead on routine coding)
        if tier == 0 and analyst_model and os.getenv("ZCA_ENABLE_LOCAL_ANALYST", "").strip() == "1":
            self._emit("analyze_module", tier=0, module=role, message=f"DeepSeek анализирует контракт для {target_file}")
            try:
                ana_prompt = (
                    f"Проанализируй задачу для файла '{target_file}' (роль '{role}') и составь краткий технический план.\n"
                    f"Спецификация: {compressed_spec}\nИнструкция: {instructions}"
                )
                analyst_report = await self._call_model(ana_prompt, analyst_model, req_id=f"{req_id}-{role}-ana", role_tag="architect")
            except Exception as exc:
                logger.debug(f"[Pipeline] Analyst pre-pass skipped: {exc}")
            finally:
                await self._unload_local_model(analyst_model)
                self._active_local_model = None

        while tier <= MAX_TIER:
            attempts_on_tier = len(tier_error_history)
            if attempts_on_tier >= MAX_ATTEMPTS_PER_TIER:
                if tier == MAX_TIER:
                    break
                tier += 1
                tier_error_history = []
                continue

            model_id = resolve_tier_model(
                tier,
                self.orchestrator,
                self._available_models,
                task_class=getattr(self, "_task_class", None),
                exclude_models=failed_models_on_file,
                role_tag="fixer" if (external_feedback or last_errors) else "coder",
            )
            if not str(model_id or "").startswith("ollama/") and self._are_cloud_contours_unavailable():
                local_m = (
                    self._pick_local_ollama_model(exclude_models=failed_models_on_file)
                    if self._is_local_ollama_allowed_and_available()
                    else None
                )
                if local_m:
                    logger.info(
                        f"[Pipeline] Cloud contours unavailable for '{target_file}'; routing directly to local:ollama '{local_m}' (<=7500 chars)."
                    )
                    model_id = local_m
                else:
                    if not last_errors:
                        last_errors = [
                            f"Все каналы недоступны (облачные контуры в cooldown/OPEN, локальные модели для '{target_file}' исчерпаны)."
                        ]
                    self._hard_stopped_files.add(target_file)
                    break
            is_fixer = bool(
                external_feedback
                or last_errors
                or any(tok in str(req_id or "") for tok in ("-rework", "-webfix", "-brep", "-force"))
            )
            eff_role_tag = "fixer" if is_fixer else "coder"
            self._emit("execute_module", tier=tier, module=role, message=f"Файл '{target_file}' на tier_{tier} ({model_id}) [{eff_role_tag}]")

            existing_ctx = _summarize_existing_files(workspace, exclude_file=target_file)
            err_ctx = ""
            if getattr(self, "_project_contract", ""):
                err_ctx += f"\nPROJECT CONTRACT (ОБЯЗАТЕЛЬНО СОБЛЮДАЙ):\n{self._project_contract}"
            if existing_ctx:
                err_ctx += f"\nУЖЕ СОЗДАННЫЕ ФАЙЛЫ ПРОЕКТА (СОБЛЮДАЙ КОНТРАКТЫ И СИГНАТУРЫ):\n{existing_ctx}"
            disk_target = workspace / target_file
            if disk_target.is_file() and (external_feedback or last_errors or "-rework" in req_id):
                try:
                    current_disk_code = disk_target.read_text(encoding="utf-8", errors="replace")[:3000]
                    if current_disk_code.strip():
                        err_ctx += f"\nТЕКУЩАЯ ВЕРСИЯ ФАЙЛА '{target_file}' НА ДИСКЕ (ОБНОВИ ЕЁ СОГЛАСОВАННО):\n{current_disk_code}"
                except Exception:
                    pass
            if analyst_report:
                err_ctx += f"\nОТЧЁТ АНАЛИТИКА (DeepSeek):\n{analyst_report[:1500]}"
            if quality_rubric:
                err_ctx += "\nКРИТЕРИИ КАЧЕСТВА И АНТИ-ЗАГЛУШКИ:\n- " + "\n- ".join(quality_rubric[:6])
            if clarification_notes:
                err_ctx += "\nУТОЧНЕНИЯ АРХИТЕКТОРА:\n- " + "\n- ".join(clarification_notes)
            if last_errors:
                err_ctx += "\nПРЕДЫДУЩИЕ ОШИБКИ (ИСПРАВЬ ИХ):\n- " + "\n- ".join(last_errors)
            if external_feedback:
                err_ctx += f"\nЗАМЕЧАНИЯ АРХИТЕКТОРА:\n{external_feedback}"
            if search_hints:
                err_ctx += f"\nПОДСКАЗКИ ИЗ WEB SEARCH:\n{search_hints}"
            err_ctx += _build_importmap_guard_note(workspace, target_file, error_context=err_ctx)

            if str(model_id or "").startswith("ollama/"):
                # Keep per-file Ollama prompts compact (<= 7500 chars) to avoid context overflow and capability refusals
                mod_prompt = self._build_compact_ollama_prompt(role, target_file, compressed_spec, instructions, err_ctx)
            else:
                mod_prompt = (
                    f"Роль: {role}\n"
                    f"Целевой файл (пиши ТОЛЬКО его): {target_file}\n"
                    f"Спецификация: {compressed_spec}\n"
                    f"Инструкция: {instructions}\n"
                    f"{err_ctx}\n\n"
                    "Если в контракте есть критичная нестыковка, можешь ответить одной строкой: "
                    "NEED_CLARIFICATION: <вопрос>. Иначе верни полный код файла в формате "
                    f"```lang:{target_file}\n...\n``` или JSON {{\"files\": {{\"{target_file}\": \"...\"}}}}."
                )

            sys_instr = ""
            if getattr(self, "_project_contract", ""):
                sys_instr = (
                    f"PROJECT CONTRACT:\n{self._project_contract}\n\n"
                    f"Формат вывода: === FILE: {target_file} === или ```lang:{target_file}."
                )
            refusal_msg: Optional[str] = None
            raw_code = ""
            try:
                raw_code = await self._call_model(
                    mod_prompt,
                    model_id,
                    req_id=f"{req_id}-{role}-t{tier}",
                    stage=f"model_call_{eff_role_tag}",
                    tier=tier,
                    system_instructions=sys_instr or None,
                    thinking_level="High" if tier >= 2 else "Medium",
                    role_tag=eff_role_tag,
                )
                refusal_msg = detect_llm_refusal(raw_code)
            except LocalLLMRefusalError as ref_exc:
                refusal_msg = str(ref_exc)
            except Exception as call_exc:
                if not str(model_id or "").startswith("ollama/") and self._is_local_ollama_allowed_and_available():
                    local_m = self._pick_local_ollama_model(exclude_models=failed_models_on_file)
                    if local_m:
                        logger.warning(
                            f"[Pipeline] Cloud call failed for '{target_file}' ({call_exc}); "
                            f"retrying per-file via local:ollama '{local_m}' (<=7500 chars)."
                        )
                        compact_prompt = self._build_compact_ollama_prompt(
                            role, target_file, compressed_spec, instructions, err_ctx
                        )
                        model_id = local_m
                        try:
                            raw_code = await self._call_model(
                                compact_prompt,
                                local_m,
                                req_id=f"{req_id}-{role}-local",
                                stage=f"model_call_{eff_role_tag}",
                                tier=0,
                                role_tag=eff_role_tag,
                            )
                            refusal_msg = detect_llm_refusal(raw_code)
                        except LocalLLMRefusalError as ref_exc2:
                            refusal_msg = str(ref_exc2)
                        except Exception as local_exc:
                            if local_m:
                                failed_models_on_file.add(str(local_m).strip().lower())
                            last_errors = [f"Local fallback failed for '{target_file}': {local_exc}"]
                            if self._are_cloud_contours_unavailable():
                                self._hard_stopped_files.add(target_file)
                                break
                            tier = min(MAX_TIER + 1, tier + 1)
                            continue
                    else:
                        if self._are_cloud_contours_unavailable():
                            if model_id:
                                failed_models_on_file.add(str(model_id).strip().lower())
                            last_errors = [str(call_exc)]
                            self._hard_stopped_files.add(target_file)
                            break
                        raise
                elif str(model_id or "").startswith("ollama/") and not self._are_cloud_contours_unavailable() and tier < MAX_TIER:
                    if model_id:
                        failed_models_on_file.add(str(model_id).strip().lower())
                    last_errors = [f"Локальный контур '{model_id}' не ответил для '{target_file}': {call_exc}"]
                    tier = 1
                    tier_error_history = []
                    logger.warning(
                        f"[Pipeline] Local tier_0 '{model_id}' failed for '{target_file}' ({call_exc}); "
                        f"escalating to live web channel (tier_1) before IDE fallback."
                    )
                    continue
                else:
                    if self._are_cloud_contours_unavailable():
                        if model_id:
                            failed_models_on_file.add(str(model_id).strip().lower())
                        last_errors = [str(call_exc)]
                        self._hard_stopped_files.add(target_file)
                        break
                    raise

            if refusal_msg:
                if model_id:
                    failed_models_on_file.add(str(model_id).strip().lower())
                ref_err = f"Модель '{model_id}' вернула отказ (refusal): {refusal_msg}"
                last_errors = [ref_err]
                repair_attempts += 1
                logger.warning(f"[Pipeline] LLM refusal on '{model_id}' for '{target_file}': {refusal_msg}; rotating immediately.")
                if tier < MAX_TIER:
                    same_tier_alt = resolve_tier_model(
                        tier,
                        self.orchestrator,
                        self._available_models,
                        task_class=getattr(self, "_task_class", None),
                        exclude_models=failed_models_on_file,
                    )
                    if same_tier_alt == model_id or str(same_tier_alt).startswith("ollama/"):
                        tier += 1
                        tier_error_history = []
                continue

            # Check internal symbiosis (Worker -> Architect Q&A)
            question = _extract_clarification_question(raw_code)
            if question and clarifications_used < MAX_CLARIFICATIONS_PER_MODULE:
                clarifications_used += 1
                self._emit("clarification", tier=tier, module=role, message=f"Уточнение у Архитектора ({clarifications_used}/{MAX_CLARIFICATIONS_PER_MODULE})")
                arch_model = resolve_tier_model(
                    2,
                    self.orchestrator,
                    self._available_models,
                    exclude_models=failed_models_on_file,
                )
                arch_ans = await self._call_model(
                    f"Ответь кратко и чётко на техническое уточнение по контракту файла '{target_file}':\n{question}",
                    arch_model,
                    req_id=f"{req_id}-{role}-clar{clarifications_used}",
                    stage="clarification",
                    tier=2,
                    role_tag="architect",
                )
                clarification_notes.append(f"В: {question} -> О: {arch_ans.strip()}")
                continue

            parsed_files = _parse_generated_files(raw_code, [target_file])
            if parsed_files:
                try:
                    from core.browser_session import web_session_inspector
                    web_session_inspector.attach_latest_extracted_files(list(parsed_files.keys()))
                except Exception:
                    pass
            try:
                from core.mesh import mesh as zca_mesh
                meta = getattr(self.orchestrator, "_last_route_meta", None) or {}
                meta_ch = meta.get("contour")
                parse_model = meta.get("actual_model") or model_id
                parse_ch = meta_ch or ("local:ollama" if str(parse_model or "").startswith("ollama/") else "google:aistudio")
                zca_mesh.record_parse_outcome(parse_ch, parse_model, clean_parse=bool(parsed_files))
            except Exception:
                pass
            validation_results: List[ValidationResult] = []
            if not parsed_files:
                errs = [f"Модуль '{role}' не вернул код для '{target_file}'."]
                file_sha = None
            else:
                target_content = parsed_files.get(target_file) or next(iter(parsed_files.values()), "")
                file_sha = hashlib.sha256(
                    deterministic_pre_fix(target_content, target_file).encode("utf-8", errors="ignore")
                ).hexdigest()
                last_written, validation_results, errs = _stage_and_validate_files(
                    workspace, parsed_files, req_id=f"{req_id}-{role}", pending_files=pending_files
                )

            if not errs:
                return tier, last_written, []

            if model_id:
                failed_models_on_file.add(str(model_id).strip().lower())

            # Anti-rework guard: never retry the exact same model on unchanged sha256 or repeated error signature
            cur_sigs = {vr.signature() for vr in validation_results if vr.is_blocking()}
            same_sha = (file_sha is not None and last_file_sha is not None and file_sha == last_file_sha)
            same_sig = bool(cur_sigs and cur_sigs.issubset(seen_error_signatures))
            if file_sha is not None:
                last_file_sha = file_sha
            seen_error_signatures.update(cur_sigs)

            repair_attempts += 1
            next_tier_num = min(MAX_TIER, tier + 1)
            next_tier_model = (
                resolve_tier_model(
                    next_tier_num,
                    self.orchestrator,
                    self._available_models,
                    task_class=getattr(self, "_task_class", None),
                    exclude_models=failed_models_on_file,
                )
                if tier < MAX_TIER
                else model_id
            )
            same_tier_alt = resolve_tier_model(
                tier,
                self.orchestrator,
                self._available_models,
                task_class=getattr(self, "_task_class", None),
                exclude_models=failed_models_on_file,
            )
            can_escalate_to_stronger = (repair_attempts <= MAX_REPAIR_ATTEMPTS_PER_FILE) and (
                (tier < MAX_TIER and next_tier_model != model_id) or (same_tier_alt != model_id)
            )
            if (same_sha or same_sig) and not can_escalate_to_stronger:
                logger.warning(f"[Pipeline] Anti-rework hard stop for '{target_file}': unchanged sha256={same_sha}, repeated_sig={same_sig}.")
                self._hard_stopped_files.add(target_file)
                return tier, last_written, errs
            if repair_attempts > MAX_REPAIR_ATTEMPTS_PER_FILE:
                logger.warning(f"[Pipeline] Reached max_repair_attempts_per_file={MAX_REPAIR_ATTEMPTS_PER_FILE} for '{target_file}'.")
                self._hard_stopped_files.add(target_file)
                return tier, last_written, errs
            if (same_sha or same_sig) and can_escalate_to_stronger:
                if tier < MAX_TIER and next_tier_model != model_id:
                    tier += 1
                tier_error_history = []
                last_errors = errs
                logger.info(f"[Pipeline] Anti-rework skipping futile retry on '{model_id}', rotating '{target_file}' on tier_{tier}.")
                continue

            last_errors = errs
            tier_error_history.append(errs)
            logger.warning(f"[Pipeline] File '{target_file}' tier_{tier} failed Hard Gate: {errs}")

            # UNVERIFIED/SKIPPED never trigger contract_recovery; only empty/contract errors do
            has_unverified_only = bool(validation_results) and all(
                vr.outcome in (ValidationOutcome.UNVERIFIED, ValidationOutcome.SKIPPED)
                for vr in validation_results
            )
            if not has_unverified_only and _is_contract_or_empty_error(errs):
                contract_fail_streak += 1
            else:
                contract_fail_streak = 0

            # When a local tier_0 model returns empty/non-code and no second local model exists, escalate to tier_1 immediately
            if (
                tier == 0
                and str(model_id or "").startswith("ollama/")
                and same_tier_alt == model_id
                and _is_contract_or_empty_error(errs)
                and tier < MAX_TIER
            ):
                tier = 1
                tier_error_history = []
                logger.info(f"[Pipeline] Local model '{model_id}' failed contract for '{target_file}'; escalating immediately to tier_1.")
                continue

            if contract_fail_streak >= 2:
                self._emit("contract_recovery", tier=tier, module=role, message=f"Прямая пересборка контракта для '{target_file}'")
                force_tier = min(MAX_TIER, max(tier, 2))
                force_model = resolve_tier_model(
                    force_tier,
                    self.orchestrator,
                    self._available_models,
                    task_class=getattr(self, "_task_class", None),
                    exclude_models=failed_models_on_file,
                )
                force_prompt = (
                    f"ПРЯМАЯ ГЕНЕРАЦИЯ ФАЙЛА БЕЗ ПОЯСНЕНИЙ И ОБЁРТОК.\n"
                    f"Верни ТОЛЬКО полный рабочий исходный код файла '{target_file}'.\n"
                    f"НЕ пиши NEED_CLARIFICATION и НЕ задавай вопросов.\n"
                    f"Спецификация: {compressed_spec[:1200]}\n"
                    f"Задача файла: {instructions[:800]}\n"
                    f"{err_ctx}\n"
                    f"Формат ответа строго:\n```text:{target_file}\n<полный код>\n```"
                )
                try:
                    forced_raw = await self._call_model(
                        force_prompt,
                        force_model,
                        req_id=f"{req_id}-{role}-force",
                        stage="contract_recovery",
                        tier=force_tier,
                        role_tag="fixer",
                    )
                    forced_files = _parse_generated_files(forced_raw, [target_file])
                    if forced_files:
                        try:
                            from core.browser_session import web_session_inspector
                            web_session_inspector.attach_latest_extracted_files(list(forced_files.keys()))
                        except Exception:
                            pass
                        last_written, _, forced_errs = _stage_and_validate_files(
                            workspace, forced_files, req_id=f"{req_id}-{role}-force", pending_files=pending_files
                        )
                        if not forced_errs:
                            return force_tier, last_written, []
                        last_errors = forced_errs
                except Exception as force_exc:
                    last_errors = [f"Contract recovery failed for '{target_file}': {force_exc}"]
                logger.warning(f"[Pipeline] Stopping futile escalation for '{target_file}' after contract recovery attempt.")
                self._hard_stopped_files.add(target_file)
                break

            if should_escalate_tier(tier_error_history):
                if not search_hints and _should_trigger_web_search(errs[0]):
                    search_hints = await search_solution(errs[0], max_results=3)
                if tier < MAX_TIER:
                    tier += 1
                    tier_error_history = []
                    logger.info(f"[Pipeline] Escalating file '{target_file}' to tier_{tier}")
                else:
                    break

        return tier, last_written, last_errors

    async def _run_module_batch(
        self,
        batch_modules: List[Dict[str, Any]],
        compressed_spec: str,
        workspace: Path,
        req_id: str,
        quality_rubric: Optional[List[str]] = None,
        pending_files: Optional[set] = None,
    ) -> Tuple[int, List[str], Dict[str, List[str]]]:
        """Generates a batch of 2-3 closely related files in one Chrome Bridge request with === FILE: ... === delimiters."""
        batch_modules = _order_modules_for_generation(batch_modules)
        expected_files = _order_web_files_for_generation([f for m in batch_modules for f in (m.get("files") or [])])
        failed_batch_models: set = set()
        files_spec = "\n".join(
            f"- {f} (роль {m['role']}): {m['instructions']}"
            for m in batch_modules
            for f in (m.get("files") or [])
        )
        contract_block = f"\nPROJECT CONTRACT:\n{self._project_contract}\n" if getattr(self, "_project_contract", "") else ""
        rubric_block = "\nКРИТЕРИИ КАЧЕСТВА:\n- " + "\n- ".join(quality_rubric[:6]) if quality_rubric else ""
        batch_prompt = (
            "Сгенерируй пакет взаимосвязанных файлов в одном ответе.\n"
            "Для КАЖДОГО файла используй точный разделитель строки:\n"
            "=== FILE: relative/path ===\n"
            "<полный код файла>\n\n"
            f"Спецификация: {compressed_spec}\n"
            f"{contract_block}{rubric_block}\n"
            f"ФАЙЛЫ ПАКЕТА:\n{files_spec}"
        )
        max_batch_attempts = 2
        seen_batch_hashes: set = set()
        last_batch_sig: Optional[str] = None
        parsed: Dict[str, str] = {}
        raw_batch = ""
        batch_sys = (
            f"PROJECT CONTRACT:\n{self._project_contract}\n\n"
            "Разделяй файлы строго строкой: === FILE: relative/path ==="
        )
        batch_cloud_failed = False
        if self._are_cloud_contours_unavailable() and self._is_local_ollama_allowed_and_available():
            logger.info(
                f"[Pipeline] Cloud/web contours in cooldown and API pool empty; splitting multi-file batch "
                f"({len(expected_files)} files) directly into per-file local:ollama tasks."
            )
            batch_cloud_failed = True
        else:
            for attempt in range(max_batch_attempts):
                model_id = resolve_tier_model(
                    2,
                    self.orchestrator,
                    self._available_models,
                    task_class=getattr(self, "_task_class", None),
                    exclude_models=failed_batch_models,
                )
                if str(model_id or "").startswith("ollama/"):
                    logger.info(f"[Pipeline] Skipping multi-file batch on local:ollama ({model_id}); switching to per-file generation.")
                    batch_cloud_failed = True
                    break
                batch_role = "coder" if attempt == 0 else "fixer"
                attempt_prompt = batch_prompt
                if attempt > 0:
                    attempt_prompt += (
                        "\n\nПОВТОРНАЯ ПОПЫТКА (исправь формат): верни КАЖДЫЙ файл строго с разделителем "
                        "`=== FILE: relative/path ===` без пропусков."
                    )
                refusal_msg: Optional[str] = None
                try:
                    raw_batch = await self._call_model(
                        attempt_prompt,
                        model_id,
                        req_id=f"{req_id}-batch",
                        stage="model_batch",
                        tier=2,
                        system_instructions=batch_sys,
                        thinking_level="Medium",
                        role_tag=batch_role,
                        allow_ollama_fallback=False,
                    )
                    refusal_msg = detect_llm_refusal(raw_batch)
                except LocalLLMRefusalError as ref_exc:
                    refusal_msg = str(ref_exc)
                except Exception as batch_exc:
                    if model_id:
                        failed_batch_models.add(str(model_id).strip().lower())
                    batch_cloud_failed = True
                    logger.warning(f"[Pipeline] Batch call failed on '{model_id}' ({batch_exc}); switching to per-file generation.")
                    break

                if refusal_msg:
                    if model_id:
                        failed_batch_models.add(str(model_id).strip().lower())
                    batch_cloud_failed = True
                    logger.warning(f"[Pipeline] Batch model '{model_id}' returned refusal ({refusal_msg}); aborting batch retry and rotating.")
                    break

                resp_hash = hashlib.sha256((raw_batch or "").encode("utf-8", errors="replace")).hexdigest()
                parsed = _parse_generated_files(raw_batch, expected_files)
                missing_in_batch = [f for f in expected_files if not parsed.get(f)]
                try:
                    from core.mesh import mesh as zca_mesh
                    meta = getattr(self.orchestrator, "_last_route_meta", None) or {}
                    meta_ch = meta.get("contour")
                    parse_model = meta.get("actual_model") or model_id
                    parse_ch = meta_ch or ("local:ollama" if str(parse_model or "").startswith("ollama/") else "google:aistudio")
                    zca_mesh.record_parse_outcome(parse_ch, parse_model, clean_parse=(bool(parsed) and not missing_in_batch))
                except Exception:
                    pass
                if parsed:
                    try:
                        from core.browser_session import web_session_inspector
                        web_session_inspector.attach_latest_extracted_files(list(parsed.keys()))
                    except Exception:
                        pass
                if not missing_in_batch:
                    break
                if model_id:
                    failed_batch_models.add(str(model_id).strip().lower())
                err_sig = f"batch_parse_error:{','.join(sorted(missing_in_batch))}"
                if resp_hash in seen_batch_hashes or err_sig == last_batch_sig:
                    logger.warning(f"[Pipeline] Batch anti-rework stop ({err_sig}, hash={resp_hash[:8]})")
                    batch_cloud_failed = True
                    break
                seen_batch_hashes.add(resp_hash)
                last_batch_sig = err_sig
            if not parsed or any(not parsed.get(f) for f in expected_files):
                if self._are_cloud_contours_unavailable():
                    batch_cloud_failed = True

        per_file_start_tier = 0 if (batch_cloud_failed and self._is_local_ollama_allowed_and_available()) else 2

        all_written: List[str] = []
        mod_errors: Dict[str, List[str]] = {}
        batch_pending = set(pending_files or ()) - set(parsed.keys())
        validated_together = False
        if parsed and len(parsed) > 1:
            written_all, _, errs_all = _stage_and_validate_files(
                workspace, parsed, req_id=f"{req_id}-batch", pending_files=batch_pending
            )
            if not errs_all:
                all_written.extend(f for f in written_all if f not in all_written)
                validated_together = True

        file_to_mod = {f: m for m in batch_modules for f in _order_web_files_for_generation(m.get("files") or [])}
        for idx, target_file in enumerate(expected_files):
            if validated_together and target_file in all_written:
                continue
            mod = file_to_mod[target_file]
            role = mod["role"]
            later_files = set(pending_files or ()) | set(expected_files[idx + 1:])
            cand = parsed.get(target_file)
            if cand:
                written, _, errs = _stage_and_validate_files(
                    workspace, {target_file: cand}, req_id=f"{req_id}-{role}", pending_files=later_files
                )
                if not errs:
                    all_written.extend(f for f in written if f not in all_written)
                    continue
            # Targeted single-file generation/repair for failed or split file:
            # primary split without failed candidate uses coder role (-split), repair of failed batch uses fixer (-brep)
            per_file_req_id = f"{req_id}-brep" if cand is not None else f"{req_id}-split"
            _, rep_written, rep_errs = await self._run_module_file(
                role=role,
                target_file=target_file,
                instructions=mod["instructions"],
                compressed_spec=compressed_spec,
                workspace=workspace,
                req_id=per_file_req_id,
                start_tier=per_file_start_tier,
                quality_rubric=quality_rubric,
                pending_files=later_files,
            )
            all_written.extend(f for f in rep_written if f not in all_written)
            if rep_errs:
                mod_errors.setdefault(role, []).extend(rep_errs)
        return per_file_start_tier, all_written, mod_errors

    def _build_compact_review_prompt(
        self,
        compressed_spec: str,
        workspace: Path,
        all_files: List[str],
        local_report: List[str],
        quality_rubric: Optional[List[str]] = None,
    ) -> str:
        rep_text = "Локальные проверки пройдены (0 ошибок)." if not local_report else ("Локальные ошибки:\n- " + "\n- ".join(local_report))
        existing_pairs: List[Tuple[str, str]] = []
        for rel in all_files[:10]:
            p = workspace / rel
            if p.is_file():
                existing_pairs.append((rel, p.read_text(encoding="utf-8", errors="replace")))
        previews: List[str] = []
        budget = 5600
        if existing_pairs:
            per_file_cap = max(1100, budget // len(existing_pairs))
            for idx, (rel, full_text) in enumerate(existing_pairs):
                if budget <= 200:
                    break
                remaining_slots = max(1, len(existing_pairs) - idx)
                alloc = min(max(per_file_cap, budget // remaining_slots), budget)
                chunk = _format_file_for_review(rel, full_text, max_chars=alloc, syntax_ok=not local_report)
                previews.append(chunk)
                budget -= len(chunk) + 20
        prompt = (
            "Ты Главный Архитектор-аудитор. Проверь собранные файлы и отчёт локальных проверок.\n"
            "ВАЖНО: если заголовок файла содержит 'ПРЕВЬЮ ПО ЛИМИТУ ПРОМПТА', середина скрыта для экономии контекста, "
            "но файл на диске ПОЛНЫЙ — НЕ ставь REJECT за мнимую обрезку текста при пройденном Hard Gate.\n"
            "Ответь СТРОГО JSON:\n"
            '{"verdict": "APPROVE" | "REJECT", "summary": "...", "module_feedback": {"filename_or_role": "что исправить"}}\n\n'
            f"СПЕЦИФИКАЦИЯ:\n{str(compressed_spec or '')[:1400]}\n\n{rep_text[:900]}\n\n" + "\n\n".join(previews)
        )
        return prompt[:MAX_FILE_PROMPT_CHARS_OLLAMA]

    async def _review(
        self,
        compressed_spec: str,
        workspace: Path,
        all_files: List[str],
        local_report: List[str],
        req_id: str,
        quality_rubric: Optional[List[str]] = None,
    ) -> Tuple[bool, str, Dict[str, str]]:
        self._emit("architect_review", tier=3, message="Приёмка Архитектора")
        arch_model = resolve_tier_model(3, self.orchestrator, self._available_models, role_tag="auditor")
        use_compact = str(arch_model or "").startswith("ollama/") or (
            self._are_cloud_contours_unavailable() and self._is_local_ollama_allowed_and_available()
        )
        if use_compact and not str(arch_model or "").startswith("ollama/"):
            arch_model = self._pick_local_ollama_model() or arch_model

        if str(arch_model or "").startswith("ollama/"):
            prompt = self._build_compact_review_prompt(
                compressed_spec, workspace, all_files, local_report, quality_rubric=quality_rubric
            )
        else:
            existing_pairs: List[Tuple[str, str]] = []
            for rel in all_files[:12]:
                p = workspace / rel
                if p.is_file():
                    existing_pairs.append((rel, p.read_text(encoding="utf-8", errors="replace")))
            file_previews: List[str] = []
            total_budget = 48000
            for idx, (rel, full_text) in enumerate(existing_pairs):
                remaining_slots = max(1, len(existing_pairs) - idx)
                per_file_cap = min(18000, max(4500, total_budget // remaining_slots))
                formatted = _format_file_for_review(
                    rel,
                    full_text,
                    max_chars=per_file_cap,
                    syntax_ok=not local_report,
                )
                file_previews.append(formatted)
                total_budget = max(3500, total_budget - len(formatted))

            rep_text = "Локальные проверки пройдены (0 ошибок)." if not local_report else ("Локальные ошибки:\n- " + "\n- ".join(local_report))
            rubric_text = (
                "\nРУБРИКА КАЧЕСТВА (ПРОВЕРЬ ВЫПОЛНЕНИЕ КАЖДОГО ПУНКТА):\n- " + "\n- ".join(quality_rubric[:6])
                if quality_rubric
                else ""
            )
            prompt = (
                "Ты Главный Архитектор-аудитор. Проверь собранные файлы, рубрику качества и отчёт локальных проверок.\n"
                "ВАЖНО: если заголовок файла содержит 'ПОЛНЫЙ ФАЙЛ' — он передан целиком. "
                "Если заголовок содержит 'ПРЕВЬЮ ПО ЛИМИТУ ПРОМПТА' — файл на диске ПОЛНЫЙ (проверено локальным Hard Gate), "
                "и середина скрыта только для лимита промпта; НЕ отклоняй файл из-за превью.\n"
                "Ответь СТРОГО JSON:\n"
                '{"verdict": "APPROVE" | "REJECT", "summary": "...", "module_feedback": {"filename_or_role": "что исправить"}}\n\n'
                f"СПЕЦИФИКАЦИЯ:\n{compressed_spec}{rubric_text}\n\n{rep_text}\n\n" + "\n\n".join(file_previews)
            )
        try:
            raw = await self._call_model(
                prompt,
                arch_model,
                req_id=f"{req_id}-review",
                stage="review",
                tier=3,
                role_tag="auditor",
            )
        except Exception as rev_exc:
            raw = ""
            if not str(arch_model or "").startswith("ollama/") and self._is_local_ollama_allowed_and_available():
                local_m = self._pick_local_ollama_model()
                if local_m:
                    compact_rev = self._build_compact_review_prompt(
                        compressed_spec, workspace, all_files, local_report, quality_rubric=quality_rubric
                    )
                    try:
                        raw = await self._call_model(
                            compact_rev,
                            local_m,
                            req_id=f"{req_id}-review-local",
                            stage="review",
                            tier=0,
                            role_tag="auditor",
                        )
                    except Exception:
                        raw = ""
            if not raw:
                if all_files and not local_report:
                    return True, f"Приёмка выполнена по локальному Hard Gate (облачные контуры в кулдауне: {rev_exc})", {}
                raise
        parsed = _extract_json_dict(raw)
        if not parsed:
            if not local_report and ("APPROVE" in raw.upper() or "REJECT" not in raw.upper()):
                return True, raw.strip()[:500], {}
            return False, raw.strip()[:500], {}

        verdict = str(parsed.get("verdict") or "").strip().upper() == "APPROVE"
        summary = str(parsed.get("summary") or "").strip()
        fb = parsed.get("module_feedback") if isinstance(parsed.get("module_feedback"), dict) else {}
        return verdict, summary, {str(k): str(v) for k, v in fb.items()}

    def _expand_vasya_task(self, task: str, route: Dict[str, Any]) -> Tuple[str, str, List[str]]:
        """
        Universal 2-step expansion ('Vasya principle') without domain-specific templates:
        Step A: Classify general domain & attach engineering invariants for that class.
        """
        clean = (task or "").strip()
        domain_type = str(route.get("domain_type") or classify_task_domain(clean))
        invariants = list(
            route.get("domain_invariants")
            or DOMAIN_INVARIANTS.get(domain_type)
            or DOMAIN_INVARIANTS["general_software"]
        )
        words = clean.split()
        if len(words) >= 18 and not route.get("needs_clarification"):
            return clean, domain_type, invariants

        inv_block = "\n- ".join(invariants)
        expanded = (
            f"{clean}\n[Авто-разворачивание ({domain_type}) под текущий стек:\n- {inv_block}\n"
            "Реализуй цельный, полностью рабочий продукт без примитивных заглушек и TODO.]"
        )
        return expanded, domain_type, invariants

    async def run(
        self,
        task: str,
        workspace_dir: str,
        req_id: str = "pipe",
        needs_assets: bool = False,
        asset_specs: Optional[List[Any]] = None,
        asset_executor: Optional[Callable[..., Any]] = None,
    ) -> Dict[str, Any]:
        workspace = Path(workspace_dir).resolve()
        workspace.mkdir(parents=True, exist_ok=True)
        self._hard_stopped_files = set()
        self._routing_decisions = []
        await self._refresh_available_models()

        # Step 0: Pre-Tier 0 local classifier (heuristic -> optional semantic/local LLM) -> cloud Gemini Decision 1
        from core.adaptive_router import adaptive_pre_tier0
        from core.config import config as app_cfg
        eff_policy = getattr(self.orchestrator, "execution_policy", None) or getattr(app_cfg, "execution", None)
        eff_prof = str(getattr(getattr(eff_policy, "profile", None), "value", getattr(eff_policy, "profile", "web_only"))).lower()
        pre_thresh = float(getattr(eff_policy, "pre_tier0_heuristic_threshold", 0.78) if eff_policy is not None else 0.78)

        cloud_route_cache: Dict[str, Any] = {}

        async def _cloud_tier0_once(t_text: str) -> Dict[str, Any]:
            res = await gemini_decision.route_task(t_text)
            if isinstance(res, dict):
                cloud_route_cache["route"] = res
            return res

        pre_dec = await adaptive_pre_tier0.classify(
            task,
            execution_profile=eff_prof,
            policy=eff_policy,
            ollama_driver=None if eff_prof == "web_only" else getattr(self.orchestrator, "ollama", None),
            installed_models=sorted(m[len("ollama/"):] for m in (self._available_models or ()) if str(m).startswith("ollama/")) or None,
            cloud_tier0_fn=_cloud_tier0_once if getattr(eff_policy, "pre_tier0_enabled", True) else None,
            heuristic_threshold=pre_thresh,
        )
        self._emit("intake_router", tier=1, message=f"Pre-Tier 0 ({pre_dec.decided_by}): {pre_dec.reason}")
        if "route" in cloud_route_cache:
            route = cloud_route_cache["route"]
        elif pre_dec.confidence >= pre_thresh and not (self.ask_user_cb is not None and len(str(task or "").split()) < 6):
            domain_type = classify_task_domain(task)
            route = {
                "source": f"pre-tier0:{pre_dec.decided_by}",
                "domain_type": domain_type,
                "domain_invariants": list(DOMAIN_INVARIANTS.get(domain_type, DOMAIN_INVARIANTS["general_software"])),
                "needs_clarification": False,
                "clarification_questions": [],
                "needs_architect": pre_dec.target_tier in (1, 3),
                "suggested_roles": [],
                "probabilities": {"confidence": pre_dec.confidence},
            }
        else:
            self._emit("intake_router", tier=1, message="Быстрый роутинг и оценка ТЗ через gemini-decision-1")
            route = await gemini_decision.route_task(task)
        self._record_decision(
            stage="pre_tier0",
            requested_model=pre_dec.decided_by,
            actual_model=f"tier_{pre_dec.target_tier}",
            selection_reason=f"{pre_dec.decided_by} (conf={pre_dec.confidence:.2f}, cheap_first={pre_dec.cheap_first}): {pre_dec.reason}",
            downgraded=False,
            tier=pre_dec.target_tier,
        )
        if not needs_assets and pre_dec.needs_assets:
            needs_assets = True
        effective_task, domain_type, domain_invariants = self._expand_vasya_task(task, route)
        if route.get("needs_clarification") and self.ask_user_cb is not None:
            questions = (route.get("clarification_questions") or [
                "Какой уровень детализации и ключевой интерактивности нужен? (можно ответить 'делай на свой вкус')"
            ])[:3]
            self._emit("waiting_for_user", tier=1, message="; ".join(questions))
            clarify_timeout = float(os.getenv("ZCA_CLARIFY_TIMEOUT_S", "120"))
            user_answer = ""
            try:
                user_answer = await asyncio.wait_for(self.ask_user_cb(questions), timeout=clarify_timeout)
            except asyncio.TimeoutError:
                logger.info("[Pipeline] Clarify wait timed out; applying strong default ('Vasya principle').")
            ans_clean = (user_answer or "").strip()
            if not ans_clean or "на свой вкус" in ans_clean.lower():
                effective_task += "\n[Дефолт стека: делай на свой вкус — максимально качественно, красиво и без заглушек.]"
            else:
                effective_task += f"\n[Ответ пользователя: {ans_clean}]"

        from core.orchestrator import classify_task_class
        self._task_class = classify_task_class(task)
        compressed_spec, modules, quality_rubric = await self._decompose(
            effective_task,
            req_id,
            suggested_roles=route.get("suggested_roles"),
            domain_invariants=domain_invariants,
        )
        modules = _order_modules_for_generation(modules)
        module_tiers: Dict[str, int] = {m["role"]: 0 for m in modules}
        all_written: List[str] = []
        module_errors: Dict[str, List[str]] = {}
        generated_assets_list: List[Dict[str, Any]] = []
        planned_all_files = [f for m in modules for f in (m.get("files") or [])]

        if needs_assets:
            try:
                from core.asset_generator import AssetSpec, tier5_asset_generator, should_activate_tier5
                from core.mesh import mesh as zca_mesh
                t5_ok, _ = should_activate_tier5(task, needs_assets=needs_assets, domain_type=domain_type)
                if t5_ok:
                    parsed_specs: List[AssetSpec] = []
                    for item in (asset_specs or []):
                        if isinstance(item, AssetSpec):
                            parsed_specs.append(item)
                        elif isinstance(item, dict):
                            parsed_specs.append(
                                AssetSpec(
                                    name=str(item.get("name") or "asset"),
                                    kind=str(item.get("kind") or "image"),
                                    prompt=str(item.get("prompt") or task[:200]),
                                    rel_path=str(item.get("rel_path") or f"assets/{item.get('name') or 'asset'}.png"),
                                )
                            )
                    if not parsed_specs:
                        parsed_specs = [
                            AssetSpec(
                                name="hero_texture",
                                kind="image",
                                prompt=f"Clean seamless surface texture / visual illustration for: {compressed_spec[:240]}",
                                rel_path="assets/hero_texture.png",
                            )
                        ]
                    gen_assets = await tier5_asset_generator.generate_assets(
                        workspace,
                        parsed_specs,
                        needs_assets=True,
                        task=task,
                        domain_type=domain_type,
                        executor=asset_executor,
                        mesh_obj=zca_mesh,
                    )
                    contract_section = tier5_asset_generator.format_assets_contract_section(gen_assets)
                    if contract_section:
                        self._project_contract = (
                            f"{self._project_contract}\n\n{contract_section}" if self._project_contract else contract_section
                        )[:2800]
                    for ga in gen_assets:
                        generated_assets_list.append({
                            "name": ga.name,
                            "rel_path": ga.rel_path,
                            "kind": ga.kind,
                            "model": ga.model,
                            "status": ga.status,
                            "warning": ga.warning,
                        })
                        if ga.status == "generated" and ga.rel_path not in all_written:
                            all_written.append(ga.rel_path)
            except Exception as asset_exc:
                logger.warning(f"[Pipeline] Tier 5 asset stage skipped safely: {asset_exc}")

        # Use module_batching (2-3 files per request) when routing via Chrome Bridge
        try:
            from core.config import config as app_cfg
            eff_prof = str(getattr(getattr(app_cfg, "execution", None), "profile", "web_local")).lower()
        except Exception:
            eff_prof = "web_local"
        use_batching = (len(modules) >= 2) and (
            eff_prof in ("web_only", "hybrid") or self._task_class in ("creative_complex", "architecture")
        ) and os.getenv("ZCA_DISABLE_MODULE_BATCHING", "") != "1"

        remaining_planned = set(planned_all_files)
        if use_batching and hasattr(self.orchestrator, "query"):
            for batch in _group_modules_into_batches(modules, max_files_per_batch=3):
                batch_files = {f for m in batch for f in (m.get("files") or [])}
                remaining_planned -= batch_files
                used_tier, written, batch_errs = await self._run_module_batch(
                    batch_modules=batch,
                    compressed_spec=compressed_spec,
                    workspace=workspace,
                    req_id=req_id,
                    quality_rubric=quality_rubric,
                    pending_files=remaining_planned,
                )
                for m in batch:
                    module_tiers[m["role"]] = max(module_tiers.get(m["role"], 0), used_tier)
                for f in written:
                    if f not in all_written:
                        all_written.append(f)
                for r_name, r_errs in batch_errs.items():
                    module_errors.setdefault(r_name, []).extend(r_errs)
        else:
            # Modular execution: one file at a time (assets/scripts before HTML shells)
            for mod in modules:
                role = mod["role"]
                for target_file in mod["files"]:
                    remaining_planned.discard(target_file)
                    used_tier, written, errs = await self._run_module_file(
                        role=role,
                        target_file=target_file,
                        instructions=mod["instructions"],
                        compressed_spec=compressed_spec,
                        workspace=workspace,
                        req_id=req_id,
                        start_tier=0,
                        quality_rubric=quality_rubric,
                        pending_files=remaining_planned,
                    )
                    module_tiers[role] = max(module_tiers.get(role, 0), used_tier)
                    for f in written:
                        if f not in all_written:
                            all_written.append(f)
                    if errs:
                        module_errors.setdefault(role, []).extend(errs)

        # Final cross-file Hard Gate after all modules are generated (resolves deferred HTML/JS references)
        if all_written and not module_errors:
            cross_errs = run_local_hard_gate(workspace, all_written, pending_files=None)
            if cross_errs:
                module_errors.setdefault("cross_file_gate", []).extend(cross_errs)

        web_errors, screenshot_bytes = await verify_web_via_cdp(workspace)
        if web_errors and all_written:
            # At most 1 targeted runtime repair pass with real browser logs
            repair_file = next(
                (f for f in all_written if any(Path(f).name in err for err in web_errors)),
                "index.html" if "index.html" in all_written else all_written[0],
            )
            repair_mod = next((m for m in modules if repair_file in (m.get("files") or [])), modules[0])
            runtime_log = "\n".join(web_errors[:8])
            contract_ctx = f"\n\nPROJECT CONTRACT:\n{self._project_contract}" if getattr(self, "_project_contract", "") else ""
            try:
                _, _, _ = await self._run_module_file(
                    role=repair_mod["role"],
                    target_file=repair_file,
                    instructions=repair_mod["instructions"],
                    compressed_spec=compressed_spec,
                    workspace=workspace,
                    req_id=f"{req_id}-webfix",
                    start_tier=2,
                    external_feedback=f"Исправь ошибки рантайма браузера (Playwright Runtime Gate):\n{runtime_log}{contract_ctx}",
                    quality_rubric=quality_rubric,
                )
                web_errors, screenshot_bytes = await verify_web_via_cdp(workspace)
            except Exception as web_fix_exc:
                logger.warning(f"[Pipeline] Playwright runtime single repair skipped: {web_fix_exc}")
        local_report = [e for errs in module_errors.values() for e in errs] + web_errors

        # Step 3a: Visual QC via Gemini Decision 1 before calling heavy Architect
        visual_qc_rejected = False
        feedback_map: Dict[str, str] = {}
        summary = ""
        approved = False

        if screenshot_bytes:
            self._emit("visual_qc", tier=1, message="Визуальный ОТК скриншота через gemini-decision-1")
            qc = await gemini_decision.inspect_screenshot(
                screenshot_bytes,
                task_summary=compressed_spec,
                orchestrator=self.orchestrator,
            )
            if qc.get("skipped") or str(qc.get("source") or "").startswith("skipped"):
                skip_reason = "; ".join(qc.get("reasons") or ["skipped: text-only channel"])
                logger.info(f"[Pipeline] Visual QC skipped: {skip_reason}")
                self._emit("visual_qc", tier=1, message=f"Визуальный ОТК пропущен ({skip_reason})")
            elif qc.get("verdict") == "REJECT":
                visual_qc_rejected = True
                summary = "Визуальный ОТК (gemini-decision-1) отклонил рендер: " + "; ".join(qc.get("reasons") or ["брак вёрстки/рендера"])
                local_report.append(summary)

        if not visual_qc_rejected:
            approved, summary, feedback_map = await self._review(
                compressed_spec,
                workspace,
                all_written,
                local_report,
                req_id,
                quality_rubric=quality_rubric,
            )

        from core.config import config as app_cfg, normalize_orchestration_mode
        orch_mode = normalize_orchestration_mode(getattr(getattr(app_cfg, "orchestration", None), "mode", "auto"))
        needs_polish = False
        polish_hints: List[Dict[str, str]] = []

        if not approved:
            target_mods = [
                m for m in modules
                if m["role"] in feedback_map
                or m["role"] in module_errors
                or any(f in feedback_map for f in m["files"])
            ] or modules

            target_files_flat = [f for m in target_mods for f in (m.get("files") or [])]
            all_hard_stopped = bool(target_files_flat) and all(
                f in getattr(self, "_hard_stopped_files", set()) for f in target_files_flat
            )
            final_feedback_map: Dict[str, str] = dict(feedback_map or {})
            if not all_hard_stopped:
                search_query = "; ".join(local_report[:2]) if local_report else (summary[:160] or effective_task[:120])
                snippets = ""
                if not local_report or any(_should_trigger_web_search(err) for err in local_report):
                    snippets = await search_solution(search_query, max_results=4)

                for mod in target_mods:
                    role = mod["role"]
                    next_tier = min(MAX_TIER, module_tiers.get(role, 0) + 1)
                    if pre_dec.cheap_first and pre_dec.escalation_tier == 1 and next_tier < 1:
                        next_tier = 1
                    for target_file in mod["files"]:
                        fb_text = feedback_map.get(target_file) or feedback_map.get(role) or summary
                        if feedback_map and target_file not in feedback_map and role not in feedback_map:
                            continue
                        try:
                            used_tier, written, errs = await self._run_module_file(
                                role=role,
                                target_file=target_file,
                                instructions=mod["instructions"],
                                compressed_spec=compressed_spec,
                                workspace=workspace,
                                req_id=f"{req_id}-rework",
                                start_tier=next_tier,
                                external_feedback=fb_text,
                                search_hints=snippets,
                                quality_rubric=quality_rubric,
                            )
                            module_tiers[role] = max(module_tiers.get(role, 0), used_tier)
                            for f in written:
                                if f not in all_written:
                                    all_written.append(f)
                            if errs:
                                module_errors[role] = errs
                            else:
                                module_errors.pop(role, None)
                        except Exception as rework_exc:
                            logger.warning(f"[Pipeline] Rework failed safely for '{target_file}' ({role}): {rework_exc}")
                            module_errors[role] = [f"Rework skipped after error: {rework_exc}"]

                web_errors, _ = await verify_web_via_cdp(workspace)
                local_report = [e for errs in module_errors.values() for e in errs] + web_errors
                try:
                    approved, summary, final_feedback_map = await self._review(
                        compressed_spec,
                        workspace,
                        all_written,
                        local_report,
                        f"{req_id}-final",
                        quality_rubric=quality_rubric,
                    )
                except Exception as rev_exc:
                    logger.warning(f"[Pipeline] Final review fallback after error: {rev_exc}")
                    approved = len(all_written) > 0 and not local_report
                    summary = f"Завершено с резервной проверкой ({rev_exc})"
            else:
                logger.warning(
                    f"[Pipeline] Skipping rework cycle: all target files hit hard stop ({sorted(self._hard_stopped_files)})."
                )

            if not approved and orch_mode == "auto" and all_written and not local_report:
                # Hybrid auto mode: after 1 rework pass, base files passed Hard Gate -> hand off subtle polish points to IDE
                needs_polish = True
                for target_k, hint_v in (final_feedback_map or feedback_map or {}).items():
                    if str(hint_v or "").strip():
                        polish_hints.append({"target": str(target_k), "hint": str(hint_v).strip()[:400]})
                if not polish_hints:
                    polish_hints.append({
                        "target": all_written[0],
                        "hint": (summary or "Требуется точечная финишная полировка UI/архитектуры в IDE.")[:400],
                    })
                logger.info(
                    f"[Pipeline] Mode 'auto' (Hybrid): base files verified by Hard Gate; returning {len(polish_hints)} polish_hints for IDE."
                )

        if getattr(self, "_active_local_model", None):
            await self._unload_local_model(self._active_local_model)
            self._active_local_model = None

        compute_owner = "zca"
        fallback_reason: Optional[str] = None
        if needs_polish:
            status_out = "needs_polish"
        else:
            status_out = "approved" if approved else "failed"
        joined_err = " | ".join(str(x) for x in (local_report or [])).lower() + " " + str(summary or "").lower()
        exhaustion_markers = (
            "cooldown",
            "кулдаун",
            "timeout",
            "таймаут",
            "permission denied",
            "не вернул код",
            "unavailable",
            "rate limit",
            "quota",
            "watchdog",
            "отказала",
        )
        from core.config import is_ide_enabled
        antigravity_allowed = is_ide_enabled("antigravity", app_cfg)
        if not approved and not needs_polish and (
            not all_written
            or bool(getattr(self, "_hard_stopped_files", set()))
            or any(m in joined_err for m in exhaustion_markers)
        ):
            if antigravity_allowed:
                compute_owner = "ide_fallback"
                status_out = "fallback_to_ide"
                fallback_reason = "; ".join(local_report[:3]) if local_report else (summary or "Каналы ZCA недоступны")
                logger.warning(f"[ZCA -> IDE Fallback] [google:antigravity] {fallback_reason}")
                try:
                    from core.activity_tracker import activity_tracker
                    activity_tracker.set_ide_fallback_notice(fallback_reason, job_id=req_id)
                    activity_tracker.log_event(
                        req_id=req_id,
                        status="info",
                        source="MCP",
                        action="fallback_to_ide",
                        provider="antigravity",
                        channel="Antigravity IDE",
                        contour="google:antigravity",
                        role_tag="architect",
                        detail=fallback_reason,
                    )
                except Exception:
                    pass
                try:
                    from core.browser_session import web_session_inspector
                    web_session_inspector.record_cooldown_skip(
                        account="antigravity-ide",
                        model="ide-delegate",
                        contour="google:antigravity",
                        reason=fallback_reason,
                        stage="fallback_to_ide",
                        role_tag="architect",
                    )
                except Exception:
                    pass
                self._emit("fallback_to_ide", tier=max(module_tiers.values(), default=0), message=fallback_reason)
            else:
                compute_owner = "zca"
                status_out = "failed"
                fallback_reason = "Подключение к Antigravity отключено пользователем; автопереключение на контур IDE не выполнено."
                summary = f"{summary} ({fallback_reason})".strip()
                self._emit("failed", tier=max(module_tiers.values(), default=0), message=summary)
        else:
            self._emit(status_out if needs_polish else ("completed" if approved else "failed"), tier=max(module_tiers.values(), default=0), message=summary)

        any_downgraded = any(bool(d.get("downgraded")) for d in self._routing_decisions)
        return {
            "status": status_out,
            "orchestration_mode": orch_mode,
            "needs_polish": needs_polish,
            "polish_hints": polish_hints,
            "compute_owner": compute_owner,
            "fallback_reason": fallback_reason,
            "workspace_dir": str(workspace),
            "files": all_written,
            "generated_assets": generated_assets_list,
            "module_tiers": module_tiers,
            "local_errors": local_report,
            "routing_decisions": list(self._routing_decisions),
            "downgraded": any_downgraded,
            "summary": summary,
        }


_IDE_REWORK_LOCK = threading.Lock()
_IDE_REWORK_COUNTERS: Dict[str, int] = {}


def reset_ide_rework_counters() -> None:
    """Clears in-memory IDE rework loop counters (primarily for unit tests)."""
    with _IDE_REWORK_LOCK:
        _IDE_REWORK_COUNTERS.clear()


async def execute_ide_rework(
    *,
    workspace_dir: str,
    target_file: str,
    issues: Any,
    task_id: Optional[str] = None,
    current_code: Optional[str] = None,
    mode: Optional[str] = None,
    max_reworks: Optional[int] = None,
    orchestrator: Any = None,
) -> Dict[str, Any]:
    """
    Targeted IDE -> ZCA rework loop:
    Sends only compact target file + IDE issues (never the giant initial spec),
    honors mode (auto/full_zca/manual) and local_llm_enabled, enforces max_reworks limit,
    runs Hard Gate validation, writes updated file, and returns a concise report.
    """
    from core.config import (
        config as app_cfg,
        normalize_orchestration_mode,
        resolve_manual_chain_candidates,
    )

    ws_root = Path(workspace_dir).resolve()
    rel_clean = str(target_file or "").strip().replace("\\", "/").lstrip("/")
    if not rel_clean:
        return {"ok": False, "status": "error", "error": "Параметр target_file обязателен."}

    target_abs = (ws_root / rel_clean).resolve()
    try:
        if not target_abs.is_relative_to(ws_root):
            return {"ok": False, "status": "error", "error": f"Недопустимый путь файла: {target_file}"}
    except Exception:
        return {"ok": False, "status": "error", "error": f"Недопустимый путь файла: {target_file}"}

    orch_cfg = getattr(app_cfg, "orchestration", None)
    eff_mode = normalize_orchestration_mode(mode if mode is not None else getattr(orch_cfg, "mode", "auto"))
    default_limit = int(getattr(orch_cfg, "max_ide_reworks", 2) or 2)
    limit = max(1, int(max_reworks if max_reworks is not None else default_limit))
    counter_key = str(task_id or f"{ws_root}::{rel_clean}")

    with _IDE_REWORK_LOCK:
        cur_count = int(_IDE_REWORK_COUNTERS.get(counter_key, 0))
    if cur_count >= limit:
        return {
            "ok": False,
            "status": "rework_limit_reached",
            "task_id": counter_key,
            "target_file": rel_clean,
            "mode": eff_mode,
            "rework_count": cur_count,
            "max_reworks": limit,
            "remaining_reworks": 0,
            "message": f"Достигнут лимит возвратов из IDE ({cur_count}/{limit}) — выполните финальную правку локально в IDE.",
        }

    if current_code is None:
        if target_abs.is_file():
            code_text = target_abs.read_text(encoding="utf-8", errors="replace")
        else:
            return {"ok": False, "status": "error", "error": f"Файл '{rel_clean}' не найден в {ws_root}"}
    else:
        code_text = str(current_code)

    if isinstance(issues, (list, tuple)):
        issue_lines = [f"- {str(x).strip()}" for x in issues if str(x or "").strip()]
        issues_block = "\n".join(issue_lines)
    else:
        issues_block = str(issues or "").strip()
    if not issues_block:
        return {"ok": False, "status": "error", "error": "Список замечаний issues пуст."}

    importmap_guard = _build_importmap_guard_note(ws_root, rel_clean, error_context=issues_block)
    code_snippet = code_text[:28000]
    prompt = (
        f"Выполни точечную доработку файла '{rel_clean}' по замечаниям из IDE.\n"
        f"ЗАМЕЧАНИЯ / ОШИБКИ (ИСПРАВЬ ИХ):\n{issues_block[:4000]}{importmap_guard}\n\n"
        f"ТЕКУЩИЙ КОД ФАЙЛА '{rel_clean}':\n```\n{code_snippet}\n```\n\n"
        f"Верни ТОЛЬКО обновлённый полный код файла '{rel_clean}' в одном блоке ```...``` или === FILE: {rel_clean} === без лишних пояснений."
    )

    if orchestrator is None:
        return {"ok": False, "status": "error", "error": "Orchestrator не инициализирован."}

    eff_policy = getattr(orchestrator, "execution_policy", None) or getattr(app_cfg, "execution", None)
    local_allowed = bool(
        getattr(eff_policy, "local_llm_enabled", True)
        and getattr(getattr(app_cfg, "policies", None), "local_llm_enabled", True)
    )
    on_failure = "stop" if str(getattr(orch_cfg, "on_step_failure", "next") or "next").lower() == "stop" else "next"

    candidates: List[Tuple[str, str]] = []
    if eff_mode == "manual":
        candidates = resolve_manual_chain_candidates(app_cfg, role_tag="fixer")
    if not candidates:
        web_cands = [
            ("google:gemini-web", "gemini-4-neon"),
            ("google:gemini-web", "gemini-4-hydrogen"),
            ("google:aistudio", "gemini-3.8-flash"),
        ]
        candidates.extend(web_cands)
        if local_allowed and getattr(orchestrator, "ollama", None) is not None:
            candidates.append(("local:ollama", "ollama/qwen2.5-coder:14b"))

    last_err: Optional[str] = None
    used_model = ""
    used_contour = ""
    updated_code = ""
    validation_errors: List[str] = []

    import inspect
    q_params = inspect.signature(orchestrator.query).parameters
    has_varkw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in q_params.values())
    supports_channel = ("channel" in q_params) or has_varkw
    supports_inject = ("inject_signature" in q_params) or has_varkw
    supports_role = ("role_tag" in q_params) or has_varkw

    for idx, (cand_contour, cand_model) in enumerate(candidates):
        is_loc = cand_contour == "local:ollama" or cand_model.startswith("ollama/")
        if is_loc and not local_allowed:
            continue
        req_tag = f"ide-rework-{cur_count + 1}-{idx}"
        try:
            extra_kw: Dict[str, Any] = {}
            if supports_inject:
                extra_kw["inject_signature"] = False
            if supports_role:
                extra_kw["role_tag"] = "fixer"
            if supports_channel and not is_loc:
                if cand_contour in ("google:aistudio", "aistudio-web"):
                    extra_kw["channel"] = "aistudio-web"
                elif cand_contour in ("google:gemini-web", "gemini-web"):
                    extra_kw["channel"] = "gemini-web"

            eff_prompt = (
                compact_prompt_preserving_file_graph(prompt, max_chars=7400)
                if is_loc and len(prompt) > 7400
                else prompt
            )
            raw = await orchestrator.query(eff_prompt, cand_model, req_id=req_tag, **extra_kw)
            ref_msg = detect_llm_refusal(raw)
            if ref_msg:
                raise LocalLLMRefusalError(f"Отписка модели '{cand_model}': {ref_msg}")

            parsed = _parse_generated_files(raw, [rel_clean])
            cand_body = parsed.get(rel_clean)
            if not cand_body:
                raise ValueError(f"Модель '{cand_model}' не вернула валидный код для '{rel_clean}'")

            try:
                from core.browser_session import web_session_inspector
                web_session_inspector.attach_latest_extracted_files([rel_clean])
            except Exception:
                pass

            cand_body = deterministic_pre_fix(cand_body, rel_clean)
            ws_root.mkdir(parents=True, exist_ok=True)
            _, _, errs = _stage_and_validate_files(ws_root, {rel_clean: cand_body}, req_id=req_tag)
            updated_code = cand_body
            validation_errors = list(errs)
            used_model = cand_model
            used_contour = cand_contour
            break
        except Exception as exc:
            last_err = str(exc)
            if eff_mode == "manual" and on_failure == "stop":
                break

    if not updated_code:
        return {
            "ok": False,
            "status": "error",
            "task_id": counter_key,
            "target_file": rel_clean,
            "mode": eff_mode,
            "rework_count": cur_count,
            "max_reworks": limit,
            "remaining_reworks": max(0, limit - cur_count),
            "error": last_err or "Не удалось получить валидную правку от моделей ZCA.",
        }

    with _IDE_REWORK_LOCK:
        new_count = int(_IDE_REWORK_COUNTERS.get(counter_key, 0)) + 1
        _IDE_REWORK_COUNTERS[counter_key] = new_count

    return {
        "ok": True,
        "status": "reworked",
        "task_id": counter_key,
        "target_file": rel_clean,
        "mode": eff_mode,
        "rework_count": new_count,
        "max_reworks": limit,
        "remaining_reworks": max(0, limit - new_count),
        "model_used": used_model,
        "contour_used": used_contour,
        "validation_errors": validation_errors,
        "updated_chars": len(updated_code),
        "changes_summary": f"Файл '{rel_clean}' обновлён моделью {used_model} ({used_contour}), ошибок Hard Gate: {len(validation_errors)}.",
    }
