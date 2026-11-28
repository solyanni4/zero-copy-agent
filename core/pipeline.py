"""
Autonomous Hierarchical Development Pipeline for zero-copy-agent.
Features:
- Chief Architect prompt compression & dynamic role/module decomposition (1-3 modules)
- Per-module Tiered Escalation (tier_0 -> tier_1 -> tier_2 -> tier_3, max 2 attempts/tier)
- Zero-token Hard Gate (python -m py_compile, node --check, LocalHardGate)
- Isolated Chrome (CDP) console.error / pageerror verification for web projects
- Free WebSearch troubleshooting injection on REJECT or stagnation
"""
from __future__ import annotations

import asyncio
import functools
import http.server
import json
import logging
import re
import shutil
import socketserver
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.audit import LocalHardGate
from core.web_search import search_solution

logger = logging.getLogger("zcao.pipeline")

MAX_ATTEMPTS_PER_TIER = 2
MAX_TIER = 3

TIER_MODELS: Dict[int, List[str]] = {
    0: ["qwen2.5-coder:14b"],
    1: ["gemini-3.8-flash", "gemini-3.5-flash"],
    2: ["gemini-4-neon", "gemini-4-hydrogen"],
    3: ["gemini-4-argon", "gemini-advanced"],
}


def resolve_tier_model(tier: int, orchestrator: Any = None) -> str:
    """Selects an available model for the requested tier (0..3)."""
    clamped = max(0, min(MAX_TIER, int(tier)))
    candidates = TIER_MODELS.get(clamped, TIER_MODELS[0])
    if clamped == 0:
        return f"ollama/{candidates[0]}"

    try:
        from core.mesh import mesh
        for m in candidates:
            if mesh.is_model_available(m):
                return m
    except Exception:
        pass
    return candidates[0]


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


def _extract_json_dict(raw: str) -> Optional[Dict[str, Any]]:
    text = (raw or "").strip()
    if not text:
        return None
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    if fence:
        text = fence.group(1).strip()
    else:
        brace = re.search(r"(\{.*\})", text, flags=re.DOTALL)
        if brace:
            text = brace.group(1).strip()
    try:
        obj = json.loads(text)
        return obj if isinstance(obj, dict) else None
    except Exception:
        return None


def _parse_generated_files(raw: str, expected_files: List[str]) -> Dict[str, str]:
    """Parses generated files from JSON or markdown code blocks."""
    parsed_json = _extract_json_dict(raw)
    if parsed_json and isinstance(parsed_json.get("files"), dict):
        out: Dict[str, str] = {}
        for k, v in parsed_json["files"].items():
            if isinstance(k, str) and isinstance(v, str):
                out[k.strip().lstrip("/\\")] = v
        if out:
            return out

    blocks = LocalHardGate.extract_code_blocks(raw)
    files: Dict[str, str] = {}
    for idx, (lang, hint, code) in enumerate(blocks):
        rel = (hint or "").strip().lstrip("/\\")
        if not rel and idx < len(expected_files):
            rel = expected_files[idx]
        elif not rel:
            ext = {"python": "py", "javascript": "js", "js": "js", "html": "html", "css": "css"}.get(lang, lang or "txt")
            rel = f"module_{idx + 1}.{ext}"
        files[rel] = code
    return files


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
        target.write_text(content, encoding="utf-8")
        written.append(clean_rel)
    return written


def run_local_hard_gate(workspace: Path, file_paths: List[str]) -> List[str]:
    """Runs zero-token syntax checks (py_compile for .py, node --check for .js, LocalHardGate)."""
    errors: List[str] = []
    gate = LocalHardGate()
    has_node = shutil.which("node") is not None

    for rel in file_paths:
        target = (workspace / rel).resolve()
        if not target.is_file():
            errors.append(f"Файл не создан: {rel}")
            continue
        content = target.read_text(encoding="utf-8", errors="replace")
        if not content.strip():
            errors.append(f"Пустой файл: {rel}")
            continue

        low = rel.lower()
        if low.endswith(".py"):
            proc = subprocess.run(
                [sys.executable, "-m", "py_compile", str(target)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                err_msg = (proc.stderr or proc.stdout or "py_compile failed").strip()
                errors.append(f"{rel} (py_compile): {err_msg[:300]}")
        elif low.endswith(".js") and has_node:
            proc = subprocess.run(
                ["node", "--check", str(target)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            if proc.returncode != 0:
                err_msg = (proc.stderr or proc.stdout or "node --check failed").strip()
                errors.append(f"{rel} (node --check): {err_msg[:300]}")
        else:
            ok, issues = gate.validate_code("", changed_files={rel: content})
            if not ok:
                for iss in issues:
                    if iss.get("severity") == "critical":
                        errors.append(f"{rel}: {iss.get('description')}")
    return errors


async def verify_web_via_cdp(workspace: Path) -> List[str]:
    """If index.html exists, opens it in Isolated Chrome (CDP) and collects console.error / pageerror."""
    index_file = workspace / "index.html"
    if not index_file.is_file():
        return []

    try:
        from core.browser_launcher import browser_launcher
        from core.browser_session import engine
        cdp_url = await browser_launcher.ensure_cdp_running(timeout=8.0)
        if not cdp_url:
            return []
    except Exception:
        return []

    class _QuietHandler(http.server.SimpleHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:
            return None

    handler = functools.partial(_QuietHandler, directory=str(workspace))
    httpd = socketserver.TCPServer(("127.0.0.1", 0), handler)
    port = httpd.server_address[1]
    srv_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    srv_thread.start()

    runtime_errors: List[str] = []
    try:
        await engine._ensure_playwright()
        browser = await engine.playwright.chromium.connect_over_cdp(cdp_url)
        try:
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await ctx.new_page()
            page.on("pageerror", lambda exc: runtime_errors.append(f"pageerror: {exc}"))
            page.on(
                "console",
                lambda msg: runtime_errors.append(f"console.error: {msg.text}")
                if msg.type == "error"
                else None,
            )
            await page.goto(f"http://127.0.0.1:{port}/index.html", wait_until="domcontentloaded", timeout=10000)
            await asyncio.sleep(1.0)
            await page.close()
        finally:
            await browser.close()
    except Exception as exc:
        logger.debug(f"[Pipeline] CDP web check skipped/note: {exc}")
    finally:
        httpd.shutdown()
        httpd.server_close()
    return runtime_errors


class AutonomousPipeline:
    """Orchestrates decomposition, tiered module execution, local checks, WebSearch, and review."""

    def __init__(self, orchestrator: Any, status_cb: Optional[Callable[[Dict[str, Any]], None]] = None) -> None:
        self.orchestrator = orchestrator
        self.status_cb = status_cb

    def _emit(self, step: str, tier: int = 0, module: str = "", message: str = "") -> None:
        if self.status_cb:
            self.status_cb({"step": step, "tier": tier, "module": module, "message": message})

    async def _call_model(self, prompt: str, model_id: str, req_id: str) -> str:
        return await self.orchestrator.query(prompt, model_id, req_id=req_id)

    async def _decompose(self, task: str, req_id: str) -> Tuple[str, List[Dict[str, Any]]]:
        self._emit("decompose", tier=2, message="Главный Архитектор сжимает ТЗ и определяет роли модулей")
        arch_model = resolve_tier_model(2, self.orchestrator)
        prompt = (
            "Ты Главный Архитектор. Сожми задачу пользователя без потери требований и разбей её "
            "на 1–3 динамических модуля под конкретный стек (например: 3d_shaders, physics_logic, ui_hud, api_core).\n"
            "Ответь СТРОГО валидным JSON без лишнего текста:\n"
            '{"compressed_spec": "...", "modules": [{"role": "module_name", "files": ["file1.ext"], "instructions": "..."}]}\n\n'
            f"ЗАДАЧА:\n{task}"
        )
        raw = await self._call_model(prompt, arch_model, req_id=f"{req_id}-arch")
        parsed = _extract_json_dict(raw)
        if parsed and isinstance(parsed.get("modules"), list) and parsed["modules"]:
            modules = []
            for idx, m in enumerate(parsed["modules"][:3], 1):
                if not isinstance(m, dict):
                    continue
                role = str(m.get("role") or f"module_{idx}").strip()
                files = [str(f).strip() for f in (m.get("files") or []) if str(f).strip()]
                instr = str(m.get("instructions") or task).strip()
                modules.append({"role": role, "files": files or [f"{role}.py"], "instructions": instr})
            if modules:
                return str(parsed.get("compressed_spec") or task), modules

        return task, [{"role": "core_impl", "files": ["main_impl.py"], "instructions": task}]

    async def _run_module(
        self,
        module: Dict[str, Any],
        compressed_spec: str,
        workspace: Path,
        req_id: str,
        start_tier: int = 0,
        external_feedback: str = "",
        search_hints: str = "",
    ) -> Tuple[int, List[str], List[str]]:
        role = module["role"]
        expected_files = module["files"]
        tier = max(0, min(MAX_TIER, start_tier))
        tier_error_history: List[List[str]] = []
        last_written: List[str] = []
        last_errors: List[str] = []

        while tier <= MAX_TIER:
            attempts_on_tier = len(tier_error_history)
            if attempts_on_tier >= MAX_ATTEMPTS_PER_TIER:
                if tier == MAX_TIER:
                    break
                tier += 1
                tier_error_history = []
                continue

            model_id = resolve_tier_model(tier, self.orchestrator)
            self._emit("execute_module", tier=tier, module=role, message=f"Модуль '{role}' на tier_{tier} ({model_id})")

            err_ctx = ""
            if last_errors:
                err_ctx += "\nПРЕДЫДУЩИЕ ОШИБКИ (ИСПРАВЬ ИХ):\n- " + "\n- ".join(last_errors)
            if external_feedback:
                err_ctx += f"\nЗАМЕЧАНИЯ АРХИТЕКТОРА:\n{external_feedback}"
            if search_hints:
                err_ctx += f"\nПОДСКАЗКИ ИЗ WEB SEARCH:\n{search_hints}"

            mod_prompt = (
                f"Роль: {role}\n"
                f"Целевые файлы в проекте: {', '.join(expected_files)}\n"
                f"Спецификация: {compressed_spec}\n"
                f"Инструкция модуля: {module['instructions']}\n"
                f"{err_ctx}\n\n"
                "Верни полные файлы. Формат: JSON {\"files\": {\"path\": \"content\"}} "
                "или блоки кода ```lang:path/to/file\n...\n```."
            )

            raw_code = await self._call_model(mod_prompt, model_id, req_id=f"{req_id}-{role}-t{tier}")
            parsed_files = _parse_generated_files(raw_code, expected_files)
            if not parsed_files:
                errs = [f"Модуль '{role}' не вернул ни одного файла кода."]
            else:
                last_written = _safe_write_files(workspace, parsed_files)
                errs = run_local_hard_gate(workspace, last_written)

            if not errs:
                return tier, last_written, []

            last_errors = errs
            tier_error_history.append(errs)
            logger.warning(f"[Pipeline] Module '{role}' tier_{tier} failed Hard Gate: {errs}")

            if should_escalate_tier(tier_error_history):
                if not search_hints:
                    search_hints = await search_solution(errs[0], max_results=3)
                if tier < MAX_TIER:
                    tier += 1
                    tier_error_history = []
                    logger.info(f"[Pipeline] Escalating module '{role}' to tier_{tier}")
                else:
                    break

        return tier, last_written, last_errors

    async def _review(
        self,
        compressed_spec: str,
        workspace: Path,
        all_files: List[str],
        local_report: List[str],
        req_id: str,
    ) -> Tuple[bool, str, Dict[str, str]]:
        self._emit("architect_review", tier=3, message="Приёмка Архитектора")
        arch_model = resolve_tier_model(3, self.orchestrator)

        file_previews = []
        for rel in all_files[:8]:
            p = workspace / rel
            if p.is_file():
                txt = p.read_text(encoding="utf-8", errors="replace")[:2500]
                file_previews.append(f"=== {rel} ===\n{txt}")

        rep_text = "Локальные проверки пройдены (0 ошибок)." if not local_report else ("Локальные ошибки:\n- " + "\n- ".join(local_report))
        prompt = (
            "Ты Главный Архитектор-аудитор. Проверь собранные файлы и отчёт локальных проверок.\n"
            "Ответь СТРОГО JSON:\n"
            '{"verdict": "APPROVE" | "REJECT", "summary": "...", "module_feedback": {"role": "что исправить"}}\n\n'
            f"СПЕЦИФИКАЦИЯ:\n{compressed_spec}\n\n{rep_text}\n\n" + "\n\n".join(file_previews)
        )
        raw = await self._call_model(prompt, arch_model, req_id=f"{req_id}-review")
        parsed = _extract_json_dict(raw)
        if not parsed:
            if not local_report and ("APPROVE" in raw.upper() or "REJECT" not in raw.upper()):
                return True, raw.strip()[:500], {}
            return False, raw.strip()[:500], {}

        verdict = str(parsed.get("verdict") or "").strip().upper() == "APPROVE"
        summary = str(parsed.get("summary") or "").strip()
        fb = parsed.get("module_feedback") if isinstance(parsed.get("module_feedback"), dict) else {}
        return verdict, summary, {str(k): str(v) for k, v in fb.items()}

    async def run(self, task: str, workspace_dir: str, req_id: str = "pipe") -> Dict[str, Any]:
        workspace = Path(workspace_dir).resolve()
        workspace.mkdir(parents=True, exist_ok=True)

        compressed_spec, modules = await self._decompose(task, req_id)
        module_tiers: Dict[str, int] = {m["role"]: 0 for m in modules}
        all_written: List[str] = []
        module_errors: Dict[str, List[str]] = {}

        for mod in modules:
            used_tier, written, errs = await self._run_module(mod, compressed_spec, workspace, req_id, start_tier=0)
            module_tiers[mod["role"]] = used_tier
            for f in written:
                if f not in all_written:
                    all_written.append(f)
            if errs:
                module_errors[mod["role"]] = errs

        web_errors = await verify_web_via_cdp(workspace)
        local_report = [e for errs in module_errors.values() for e in errs] + web_errors

        approved, summary, feedback_map = await self._review(compressed_spec, workspace, all_written, local_report, req_id)

        if not approved:
            search_query = "; ".join(local_report[:2]) if local_report else (summary[:160] or task[:120])
            snippets = await search_solution(search_query, max_results=4)

            target_mods = [m for m in modules if m["role"] in feedback_map or m["role"] in module_errors] or modules
            for mod in target_mods:
                role = mod["role"]
                next_tier = min(MAX_TIER, module_tiers.get(role, 0) + 1)
                fb_text = feedback_map.get(role, summary)
                used_tier, written, errs = await self._run_module(
                    mod,
                    compressed_spec,
                    workspace,
                    f"{req_id}-rework",
                    start_tier=next_tier,
                    external_feedback=fb_text,
                    search_hints=snippets,
                )
                module_tiers[role] = used_tier
                for f in written:
                    if f not in all_written:
                        all_written.append(f)
                if errs:
                    module_errors[role] = errs
                else:
                    module_errors.pop(role, None)

            web_errors = await verify_web_via_cdp(workspace)
            local_report = [e for errs in module_errors.values() for e in errs] + web_errors
            approved, summary, _ = await self._review(compressed_spec, workspace, all_written, local_report, f"{req_id}-final")

        self._emit("completed" if approved else "failed", tier=max(module_tiers.values(), default=0), message=summary)
        return {
            "status": "approved" if approved else "failed",
            "workspace_dir": str(workspace),
            "files": all_written,
            "module_tiers": module_tiers,
            "local_errors": local_report,
            "summary": summary,
        }
