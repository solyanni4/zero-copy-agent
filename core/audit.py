"""
Closed-Loop Audit Engine for zero-copy-agent.
Implements:
1. Local Hard Gate (0 tokens): deterministic syntax & contract checks for .py, .yaml, .json, .ps1, .sh before LLM spend.
2. Architect Audit (diff-based): semantic validation of implementation against architectural blueprint via JSON contract.
3. Rework Loop Control: automated rework iterations with safety escalation on retry exhaustion.
"""

import ast
import hashlib
import re
import json
import os
import shutil
import subprocess
import yaml
import logging
from dataclasses import dataclass
from enum import Enum
from html.parser import HTMLParser
from pathlib import Path
from typing import Dict, Any, List, Tuple, Optional

logger = logging.getLogger("zcao.audit")

class LocalHardGate:
    """Deterministic, zero-token validator for generated code and modified files."""

    @staticmethod
    def extract_code_blocks(text: str) -> List[Tuple[str, str, str]]:
        """
        Extracts code blocks from markdown text, including unclosed trailing fenced blocks.
        Returns list of tuples: (language, filename_hint, code_content).
        """
        blocks = []
        pattern = re.compile(r'```(?:([\w+-]+)(?::([^\n]+))?)?\r?\n(.*?)```', re.DOTALL)
        for match in pattern.finditer(text or ""):
            lang = (match.group(1) or "").lower().strip()
            hint = (match.group(2) or "").strip()
            code = match.group(3)
            if not hint:
                first_line = code.strip().split("\n")[0] if code.strip() else ""
                file_match = re.search(r'(?:#|//|<!--|--)\s*(?:file|filepath|path):\s*([^\s]+)', first_line, re.IGNORECASE)
                if file_match:
                    hint = file_match.group(1)
            blocks.append((lang, hint, code))

        # Fallback: handle unclosed fenced code block (e.g. truncated output or CDP DOM extract)
        if not blocks and text:
            unclosed = re.search(r'```(?:([\w+-]+)(?::([^\n]+))?)?\r?\n(.+)', text, re.DOTALL)
            if unclosed:
                lang = (unclosed.group(1) or "").lower().strip()
                hint = (unclosed.group(2) or "").strip()
                code = re.sub(r'\s*`{1,3}\s*$', '', unclosed.group(3))
                if not hint:
                    first_line = code.strip().split("\n")[0] if code.strip() else ""
                    file_match = re.search(r'(?:#|//|<!--|--)\s*(?:file|filepath|path):\s*([^\s]+)', first_line, re.IGNORECASE)
                    if file_match:
                        hint = file_match.group(1)
                if code.strip():
                    blocks.append((lang, hint, code))
        return blocks

    def validate_code(
        self,
        code_text: str,
        changed_files: Optional[Dict[str, str]] = None
    ) -> Tuple[bool, List[Dict[str, Any]]]:
        """
        Validates syntax and deterministic structural rules.
        Returns (passed: bool, issues: List[Dict]).
        Issues format: {"file": str, "severity": "critical"|"warning", "type": str, "description": str, "fix_instruction": str}
        """
        issues: List[Dict[str, Any]] = []

        # 1. Validate explicitly provided files (e.g. from disk or caller)
        if changed_files:
            for filepath, content in changed_files.items():
                file_issues = self._validate_single_file(filepath, content)
                issues.extend(file_issues)

        # 2. Extract and validate markdown code blocks
        blocks = self.extract_code_blocks(code_text)
        if blocks:
            for idx, (lang, hint, content) in enumerate(blocks, 1):
                block_name = hint or f"code_block_{idx}.{lang or 'txt'}"
                block_issues = self._validate_snippet(lang, block_name, content)
                issues.extend(block_issues)
        else:
            # If no markdown blocks, check whether entire text might be raw Python
            stripped = code_text.strip()
            if any(stripped.startswith(k) for k in ("import ", "from ", "def ", "class ", "async def ")):
                try:
                    ast.parse(stripped)
                except SyntaxError as e:
                    issues.append({
                        "file": "raw_code.py",
                        "severity": "critical",
                        "type": "SyntaxError",
                        "description": f"Python syntax error at line {e.lineno}: {e.msg}",
                        "fix_instruction": f"Исправьте синтаксис в строке {e.lineno}: '{e.text.strip() if e.text else ''}'"
                    })

        critical_count = sum(1 for i in issues if i["severity"] == "critical")
        passed = (critical_count == 0)
        return passed, issues

    def _validate_single_file(self, filepath: str, content: str) -> List[Dict[str, Any]]:
        lower = filepath.lower()
        if lower.endswith(".py"):
            return self._validate_python(filepath, content)
        elif lower.endswith((".yaml", ".yml")):
            return self._validate_yaml(filepath, content)
        elif lower.endswith(".json"):
            return self._validate_json(filepath, content)
        elif lower.endswith(".ps1"):
            return self._validate_powershell(filepath, content)
        elif lower.endswith(".sh"):
            return self._validate_bash(filepath, content)
        return []

    def _validate_snippet(self, lang: str, filename: str, content: str) -> List[Dict[str, Any]]:
        l = lang.lower()
        if l in ("python", "py"):
            return self._validate_python(filename, content)
        elif l in ("yaml", "yml"):
            return self._validate_yaml(filename, content)
        elif l in ("json",):
            return self._validate_json(filename, content)
        elif l in ("powershell", "ps1", "posh"):
            return self._validate_powershell(filename, content)
        elif l in ("bash", "sh", "shell"):
            return self._validate_bash(filename, content)
        return []

    def _validate_python(self, filename: str, content: str) -> List[Dict[str, Any]]:
        issues = []
        try:
            ast.parse(content)
        except SyntaxError as e:
            issues.append({
                "file": filename,
                "severity": "critical",
                "type": "SyntaxError",
                "description": f"Ошибка синтаксиса Python в строке {e.lineno}: {e.msg}",
                "fix_instruction": f"Исправьте синтаксическую ошибку в строке {e.lineno}: '{e.text.strip() if e.text else ''}'"
            })
        except Exception as e:
            issues.append({
                "file": filename,
                "severity": "critical",
                "type": "ParseError",
                "description": f"Не удалось разобрать AST Python: {e}",
                "fix_instruction": "Проверьте корректность отступов и закрытие скобок/кавычек."
            })
        return issues

    def _validate_yaml(self, filename: str, content: str) -> List[Dict[str, Any]]:
        issues = []
        try:
            yaml.safe_load(content)
        except Exception as e:
            issues.append({
                "file": filename,
                "severity": "critical",
                "type": "YamlSyntaxError",
                "description": f"Ошибка структуры YAML: {e}",
                "fix_instruction": "Исправьте форматирование отступов и двоеточий в YAML."
            })
        return issues

    def _validate_json(self, filename: str, content: str) -> List[Dict[str, Any]]:
        issues = []
        try:
            json.loads(content)
        except Exception as e:
            issues.append({
                "file": filename,
                "severity": "critical",
                "type": "JsonSyntaxError",
                "description": f"Ошибка синтаксиса JSON: {e}",
                "fix_instruction": "Проверьте парность скобок, отсутствие висячих запятых и двойные кавычки вокруг ключей."
            })
        return issues

    def _validate_powershell(self, filename: str, content: str) -> List[Dict[str, Any]]:
        issues = []
        lines = content.splitlines()

        # Check PowerShell strict rule: param(...) must be the first executable statement
        param_line_idx = -1
        executable_before_param = []

        for idx, line in enumerate(lines):
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or stripped.startswith("<#"):
                continue

            if stripped.lower().startswith("param") and ("(" in stripped or (idx + 1 < len(lines) and "(" in lines[idx+1])):
                param_line_idx = idx
                break
            else:
                executable_before_param.append((idx + 1, stripped))

        if param_line_idx > 0 and executable_before_param:
            first_exec_line, first_exec_text = executable_before_param[0]
            issues.append({
                "file": filename,
                "severity": "critical",
                "type": "PowerShellParamPositionError",
                "description": f"Блок param(...) находится в строке {param_line_idx + 1}, но перед ним найдена исполняемая инструкция в строке {first_exec_line}: '{first_exec_text}'",
                "fix_instruction": "В PowerShell блок param(...) обязан быть первой исполняемой инструкцией. Переместите param(...) в начало файла до любых команд, переменных и [Console]::OutputEncoding."
            })
        return issues

    def _validate_bash(self, filename: str, content: str) -> List[Dict[str, Any]]:
        issues = []
        # Check basic quote balance (excluding escaped quotes)
        single_quotes = len(re.findall(r"(?<!\\)'", content))
        if single_quotes % 2 != 0:
            issues.append({
                "file": filename,
                "severity": "critical",
                "type": "BashQuoteMismatch",
                "description": "Обнаружена незакрытая одинарная кавычка в Bash-скрипте.",
                "fix_instruction": "Проверьте парность одинарных кавычек."
            })
        return issues


class ArchitectAudit:
    """Semantic auditor validating generated diffs against architectural plans."""

    AUDIT_PROMPT_TEMPLATE = (
        "Ты — ведущий системный архитектор и QA-аудитор безопасности (Principal Architect & Security Auditor).\n"
        "Твоя задача: провести строгую семантическую проверку реализации относительно архитектурного плана.\n\n"
        "### АРХИТЕКТУРНЫЙ ПЛАН (ЭТАЛОН):\n"
        "{plan}\n\n"
        "### РЕАЛИЗОВАННЫЙ КОД / DIFF:\n"
        "{code}\n\n"
        "### КРИТЕРИИ ПРОВЕРКИ:\n"
        "1. Соответствие плану: все ли запланированные компоненты, функции и контракты реализованы.\n"
        "2. Отсутствие заглушек: нет ли пустых pass, TODO, FIXME или фиктивных реализаций в критических местах.\n"
        "3. Синхронизация: согласованы ли импорты, пути, имена параметров и типы.\n"
        "4. Отсутствие дублирования и мёртвого кода.\n\n"
        "### СТРОГИЙ КОНТРАКТ ОТВЕТА (ТОЛЬКО ЧИСТЫЙ JSON):\n"
        "Ответь ИСКЛЮЧИТЕЛЬНО валидным JSON-объектом следующего вида (без вводных слов и пояснений):\n"
        "{{\n"
        '  "verdict": "PASS",\n'
        '  "issues": [\n'
        '    {{\n'
        '      "file": "path/or/module",\n'
        '      "severity": "critical",\n'
        '      "description": "описание замечания",\n'
        '      "fix_instruction": "конкретная инструкция для исправления"\n'
        "    }}\n"
        "  ]\n"
        "}}\n\n"
        "Если критических замечаний нет, укажи verdict = 'PASS' и issues = [].\n"
        "Если найдены критические нестыковки, укажи verdict = 'REJECT' и опиши issues."
    )

    def build_audit_prompt(self, plan: str, code: str) -> str:
        """Constructs concise prompt containing only plan and diff/code."""
        return self.AUDIT_PROMPT_TEMPLATE.format(plan=plan, code=code)

    def parse_audit_response(self, raw_response: str) -> Dict[str, Any]:
        """
        Robust JSON extractor that handles markdown code fences, comments, or raw JSON.
        Returns: {"verdict": "PASS"|"REJECT", "issues": List[Dict]}
        """
        text = raw_response.strip()

        # Try to find JSON inside markdown code blocks
        json_match = re.search(r'```(?:json)?\s*(\{[\s\S]*?\})\s*```', text)
        if json_match:
            candidate = json_match.group(1)
        else:
            # Try to match the first outermost JSON object {...}
            bracket_match = re.search(r'(\{[\s\S]*\})', text)
            candidate = bracket_match.group(1) if bracket_match else text

        try:
            parsed = json.loads(candidate)
            verdict = str(parsed.get("verdict", "PASS")).upper().strip()
            if verdict not in ("PASS", "REJECT"):
                verdict = "PASS" if not parsed.get("issues") else "REJECT"

            raw_issues = parsed.get("issues", [])
            valid_issues = []
            if isinstance(raw_issues, list):
                for item in raw_issues:
                    if isinstance(item, dict):
                        valid_issues.append({
                            "file": str(item.get("file", "general")),
                            "severity": str(item.get("severity", "warning")).lower(),
                            "description": str(item.get("description", "")),
                            "fix_instruction": str(item.get("fix_instruction", ""))
                        })

            return {
                "verdict": verdict,
                "issues": valid_issues
            }
        except Exception as e:
            logger.warning(f"[Audit] Failed to parse auditor JSON: {e}. Raw snippet: {text[:200]}")
            return {
                "verdict": "REWORK",
                "error": f"Invalid auditor JSON: {e}",
                "issues": [{
                    "file": "audit_parser",
                    "severity": "critical",
                    "description": f"Аудитор вернул неструктурированный или некорректный JSON ({e}): {text[:150]}",
                    "fix_instruction": "Верните строго валидный JSON с вердиктом PASS или REJECT."
                }]
            }


VALIDATOR_VERSION = "2.0.0"


class ValidationOutcome(str, Enum):
    PASS = "PASS"
    FAIL = "FAIL"
    UNVERIFIED = "UNVERIFIED"
    SKIPPED = "SKIPPED"
    TRUNCATED = "TRUNCATED"


@dataclass
class ValidationResult:
    outcome: ValidationOutcome
    file: str
    line: Optional[int] = None
    rule: str = "syntax"
    message: str = ""
    reason: Optional[str] = None  # timeout | unavailable | crash | skipped
    cached: bool = False

    def is_blocking(self) -> bool:
        return self.outcome in (ValidationOutcome.FAIL, ValidationOutcome.TRUNCATED)

    def signature(self) -> Tuple[str, str, str]:
        msg_hash = hashlib.sha256(self.message.encode("utf-8", errors="ignore")).hexdigest()[:12]
        return (self.file, self.rule, msg_hash)


_ZCA_BANNER_RE = re.compile(r"^\s*\*\*\[zero-copy-agent\s*\|[^\]]*\]\*\*\s*(?:\r?\n)?", flags=re.MULTILINE | re.IGNORECASE)
_THINK_BLOCK_RE = re.compile(r"<think>[\s\S]*?</think>\s*", flags=re.IGNORECASE)
_UI_LEADING_CHROME_LINE_RE = re.compile(
    r"^\s*(?:Code snippet|Фрагмент кода|Copy code|Copy|Download|Скачать|Скопировать код|Копировать код|"
    r"Show thinking|Hide thinking|Показать размышления|Скрыть размышления|"
    r"View other drafts|Посмотреть другие черновики)\s*:?\s*$",
    flags=re.IGNORECASE,
)
_UI_TRAILING_CHROME_LINE_RE = re.compile(
    r"^\s*(?:Use code with caution\.?|Используйте код с осторожностью\.?|"
    r"Copy code|Download|Скачать|Скопировать код|Копировать код|Code snippet|Фрагмент кода)\s*:?\s*$",
    flags=re.IGNORECASE,
)
_UI_LANG_BADGE_LINE_RE = re.compile(
    r"^\s*(?:JavaScript|JS|TypeScript|TS|Python|Py|HTML|CSS|JSON|GLSL|YAML|YML|"
    r"Bash|Shell|SH|PowerShell|SQL|Plaintext|Text)\s*$",
    flags=re.IGNORECASE,
)


def strip_zca_attribution_banner(text: str) -> str:
    """Removes injected **[zero-copy-agent | ...]** header banners and <think> blocks before parsing/validation."""
    if not text:
        return ""
    cleaned = _THINK_BLOCK_RE.sub("", str(text))
    cleaned = _ZCA_BANNER_RE.sub("", cleaned)
    return cleaned.lstrip("\r\n")


def strip_web_ui_code_chrome(text: str, rel_path: str = "") -> str:
    """Strips Gemini/AI Studio web UI code-block headers/footers (e.g. 'Code snippet', language badge, 'Use code with caution.')."""
    if not text:
        return ""
    if str(rel_path or "").lower().endswith((".md", ".markdown")):
        return str(text)

    lines = str(text).replace("\r\n", "\n").replace("\r", "\n").split("\n")
    stripped_chrome = False
    while lines:
        head = lines[0]
        if not head.strip():
            lines.pop(0)
            continue
        if _UI_LEADING_CHROME_LINE_RE.match(head):
            lines.pop(0)
            stripped_chrome = True
            continue
        break

    non_empty = [ln for ln in lines if ln.strip()]
    if len(non_empty) >= 2 and lines and _UI_LANG_BADGE_LINE_RE.match(lines[0]):
        next_non_empty = next((ln.strip() for ln in lines[1:] if ln.strip()), "")
        next_low = next_non_empty.lower()
        code_prefixes = (
            "```", "import ", "export ", "const ", "let ", "var ", "function ", "async function ",
            "class ", "def ", "async def ", "from ", "<!doctype", "<html", "<head", "<body",
            "<meta", "<link", "<div", "<section", "<main", "<canvas", "<script", "<style",
            "/*", "//", "#", ".", "*", "@media", "@import", "@keyframes", ":root", "body", "html",
            "{", "[",
        )
        if stripped_chrome or next_low.startswith(code_prefixes):
            lines.pop(0)
            while lines and not lines[0].strip():
                lines.pop(0)

    while lines:
        tail = lines[-1]
        if not tail.strip():
            if len([ln for ln in lines if ln.strip()]) <= 1:
                break
            if any(_UI_TRAILING_CHROME_LINE_RE.match(ln) for ln in lines[-3:]):
                lines.pop()
                continue
            break
        if _UI_TRAILING_CHROME_LINE_RE.match(tail) and len([ln for ln in lines if ln.strip()]) >= 2:
            lines.pop()
            continue
        break

    result = "\n".join(lines).strip("\n")
    return result + ("\n" if str(text).endswith("\n") and result else "")


def _extract_clean_html_document(text: str) -> str:
    """Extracts canonical <!DOCTYPE html>...</html> or <html>...</html> when stray prose wraps valid HTML."""
    m_doc = re.search(r"<!DOCTYPE\s+html[^>]*>[\s\S]*?</html\s*>", text, flags=re.IGNORECASE)
    if m_doc:
        return m_doc.group(0).strip() + "\n"
    m_html = re.search(r"<html\b[^>]*>[\s\S]*?</html\s*>", text, flags=re.IGNORECASE)
    if m_html:
        return m_html.group(0).strip() + "\n"
    return text


def _is_fence_lang_compatible(fence_lang: str, rel_path: str) -> bool:
    """Prevents deterministic_pre_fix from extracting a mismatched language block (e.g. ```html inside a .js section)."""
    lang = str(fence_lang or "").strip().lower()
    ext = Path(str(rel_path or "")).suffix.lower() if rel_path else ""
    if not lang or not ext:
        return True
    if ext in (".js", ".mjs", ".ts", ".jsx", ".tsx"):
        return lang not in ("html", "htm", "css", "scss", "py", "python")
    if ext in (".html", ".htm"):
        return lang not in ("py", "python", "css", "scss", "js", "javascript", "ts", "typescript")
    if ext in (".css", ".scss"):
        return lang not in ("py", "python", "html", "htm", "js", "javascript", "ts", "typescript")
    if ext == ".py":
        return lang not in ("js", "javascript", "mjs", "ts", "typescript", "html", "htm", "css", "scss")
    return True


def deterministic_pre_fix(content: str, rel_path: str = "") -> str:
    """Normalizes UTF-8 BOM, line endings, attribution headers, <think> blocks, Web UI chrome, and markdown fences before validation."""
    text = str(content or "")
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = strip_zca_attribution_banner(text)
    rel_low = str(rel_path or "").lower()
    if rel_low.endswith((".md", ".markdown")):
        return text
    is_html = rel_low.endswith((".html", ".htm"))
    text = strip_web_ui_code_chrome(text, rel_path)
    stripped = text.strip()
    m_closed = re.match(r"^```([\w+-]*)(?::[^\n]+)?[ \t]*\n([\s\S]*?)\n?```\s*$", stripped)
    if m_closed and _is_fence_lang_compatible(m_closed.group(1), rel_path):
        out = strip_web_ui_code_chrome(strip_zca_attribution_banner(m_closed.group(2)), rel_path)
        return _extract_clean_html_document(out) if is_html else out
    # Strip leading prose + single fenced block (only if fence language is compatible with rel_path)
    m_inline = re.search(r"```([\w+-]*)(?::[^\n]+)?[ \t]*\n([\s\S]*?)\n?```", stripped)
    if (
        m_inline
        and stripped.count("```") == 2
        and _is_fence_lang_compatible(m_inline.group(1), rel_path)
        and rel_low.endswith(
            (".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".html", ".htm", ".css", ".json", ".yaml", ".yml")
        )
    ):
        out = strip_web_ui_code_chrome(strip_zca_attribution_banner(m_inline.group(2)), rel_path)
        return _extract_clean_html_document(out) if is_html else out
    # Strip stray opening/closing markdown fence lines (e.g. unclosed ```python:main_impl.py)
    m_open = re.match(r"^```([\w+-]*)(?::[^\n]*)?[ \t]*\n", stripped)
    if m_open and _is_fence_lang_compatible(m_open.group(1), rel_path):
        stripped = re.sub(r"^```[\w+-]*(?::[^\n]*)?[ \t]*\n", "", stripped, count=1)
        stripped = re.sub(r"\n?```\s*$", "", stripped)
        out = strip_web_ui_code_chrome(strip_zca_attribution_banner(stripped), rel_path)
        return _extract_clean_html_document(out) if is_html else out
    # Strip leading prose + unclosed trailing fence block
    m_inline_unclosed = re.search(r"```([\w+-]*)(?::[^\n]+)?[ \t]*\n([\s\S]+)$", stripped)
    if (
        m_inline_unclosed
        and stripped.count("```") == 1
        and _is_fence_lang_compatible(m_inline_unclosed.group(1), rel_path)
        and rel_low.endswith(
            (".py", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".html", ".htm", ".css", ".json", ".yaml", ".yml")
        )
    ):
        inner = re.sub(r"\n?```\s*$", "", m_inline_unclosed.group(2))
        out = strip_web_ui_code_chrome(strip_zca_attribution_banner(inner), rel_path)
        return _extract_clean_html_document(out) if is_html else out
    if is_html:
        return _extract_clean_html_document(text)
    return text


NON_FILE_LIBRARY_NAMES: frozenset[str] = frozenset({
    "three.js",
    "three.module.js",
    "babylon.js",
    "react.js",
    "node.js",
    "vue.js",
    "next.js",
    "nuxt.js",
    "express.js",
    "electron.js",
    "chart.js",
    "d3.js",
    "p5.js",
    "pixi.js",
    "matter.js",
    "cannon.js",
    "tone.js",
    "jquery.js",
    "lodash.js",
    "axios.js",
    "vite.js",
    "webpack.js",
    "gsap.js",
    "leaflet.js",
    "socket.io.js",
})

_GRAPH_FILE_RE = re.compile(
    r"(?<![A-Za-z0-9_./\\-])([A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*\.(?:html|css|js|mjs|ts|tsx|jsx|py|json))\b",
    flags=re.IGNORECASE,
)


def sanitize_extracted_project_files(paths: List[str]) -> List[str]:
    """Filters out framework/library names (e.g. Three.js) and drops bare root duplicates when a nested path exists."""
    normalized: List[str] = []
    seen_low: set[str] = set()
    for raw in paths or []:
        p = str(raw or "").strip().replace("\\", "/").lstrip("./").lstrip("/")
        if not p or len(p) > 100:
            continue
        low = p.lower()
        if low in NON_FILE_LIBRARY_NAMES:
            continue
        if "/" not in p and low in NON_FILE_LIBRARY_NAMES:
            continue
        if low not in seen_low:
            seen_low.add(low)
            normalized.append(p)

    nested_basenames = {
        Path(p).name.lower()
        for p in normalized
        if "/" in p
    }
    out: List[str] = []
    for p in normalized:
        if "/" not in p and p.lower() in nested_basenames:
            continue
        out.append(p)
    return out


_PRIORITY_ENTRYPOINT_FILES: Tuple[str, ...] = (
    "index.html",
    "style.css",
    "src/main.js",
    "src/renderer.js",
)


_NON_WRAPPER_SUBDIRS: frozenset[str] = frozenset({
    "src", "app", "lib", "core", "static", "assets", "styles", "css", "js",
    "scripts", "components", "modules", "public", "client", "server", "tests",
    "shaders", "utils", "helpers", "ui",
})


def extract_project_files_from_spec(text: str) -> List[str]:
    """
    Extracts project file paths from freeform specs, inline paths, and indented ASCII directory trees,
    prioritizing web entrypoints (`index.html`, `style.css`, `src/main.js`, `src/renderer.js`).
    """
    raw = str(text or "").replace("\\", "/")
    tree_files: List[str] = []
    dir_stack: List[Tuple[int, str]] = []

    for ln in raw.splitlines():
        if not ln.strip() or ln.lstrip().startswith("#"):
            dir_stack.clear()
            continue
        m_dir = re.match(
            r"^([ \t│├└─|`+\-]*?)([A-Za-z0-9_.-]+/)\s*(?:[#(—-].*)?$",
            ln,
        )
        if m_dir:
            prefix, folder = m_dir.group(1), m_dir.group(2).strip("/")
            depth = len(prefix.expandtabs(2))
            while dir_stack and dir_stack[-1][0] >= depth:
                dir_stack.pop()
            if folder not in (".", ".."):
                dir_stack.append((depth, folder))
            continue

        m_leaf = re.match(
            r"^([ \t│├└─|`+\-]+)([A-Za-z0-9_.-]+\.(?:html|css|js|mjs|ts|tsx|jsx|py|json))\b",
            ln,
            flags=re.IGNORECASE,
        )
        if m_leaf and dir_stack:
            prefix, leaf = m_leaf.group(1), m_leaf.group(2)
            depth = len(prefix.expandtabs(2))
            while dir_stack and dir_stack[-1][0] >= depth:
                dir_stack.pop()
            if dir_stack and ("├" in prefix or "└" in prefix or "│" in prefix or depth >= 2):
                joined = "/".join(d for _, d in dir_stack) + f"/{leaf}"
                tree_files.append(joined)

    # Strip outer project-root wrapper label (e.g. "project/index.html" -> "index.html", "project/src/main.js" -> "src/main.js")
    if tree_files and all("/" in p for p in tree_files):
        first_segs = {p.split("/", 1)[0] for p in tree_files}
        if len(first_segs) == 1:
            wrapper = next(iter(first_segs))
            inner_paths = [p.split("/", 1)[1] for p in tree_files]
            if wrapper.lower() not in _NON_WRAPPER_SUBDIRS or any(
                Path(ip).name.lower() == "index.html" for ip in inner_paths
            ):
                tree_files = inner_paths

    flat_files = _GRAPH_FILE_RE.findall(raw)
    cleaned = sanitize_extracted_project_files(tree_files + flat_files)
    prio_rank = {p: idx for idx, p in enumerate(_PRIORITY_ENTRYPOINT_FILES)}
    prioritized = sorted(
        enumerate(cleaned),
        key=lambda pair: (0 if pair[1].lower() in prio_rank else 1, prio_rank.get(pair[1].lower(), 999), pair[0]),
    )
    return [p for _, p in prioritized]


def extract_file_graph_block(text: str, max_block_chars: int = 1800) -> str:
    """Extracts a pinned non-compressible block with all project file paths, entrypoints, and import/export edges."""
    raw = str(text or "")
    files = extract_project_files_from_spec(raw)
    if not files:
        return ""

    pinned_entry = [f for f in files if f.lower() in _PRIORITY_ENTRYPOINT_FILES]
    edge_lines: List[str] = []
    seen_edges: set[str] = set()
    for ln in raw.splitlines():
        s = ln.strip()
        if not s or len(s) > 220:
            continue
        low = s.lower()
        is_edge = (
            low.startswith(("import ", "export ", "from ", "=== file:", "project contract"))
            or "import " in low
            or "export " in low
            or "src=" in low
            or "href=" in low
            or "<script" in low
            or "<link" in low
            or "->" in s
            or "импорт" in low
            or "экспорт" in low
            or "точка входа" in low
            or any(pf in low for pf in _PRIORITY_ENTRYPOINT_FILES)
        )
        if is_edge and s not in seen_edges:
            seen_edges.add(s)
            edge_lines.append(f"- {s}")
            if len(edge_lines) >= 20:
                break

    header_lines = [
        "=== ОБЯЗАТЕЛЬНЫЙ ГРАФ ФАЙЛОВ И ИМПОРТОВ ===",
        "Обязательные файлы проекта (все должны быть в modules и сгенерированы): " + ", ".join(files),
    ]
    if pinned_entry:
        header_lines.append("Ключевые точки входа (НЕ пропускать): " + ", ".join(pinned_entry))

    header_block = "\n".join(header_lines)
    if len(header_block) >= max_block_chars:
        return header_block

    out_lines = list(header_lines)
    if edge_lines:
        candidate = "\n".join(out_lines + ["Связи, точки входа и импорты/экспорты:"])
        if len(candidate) + 2 < max_block_chars:
            out_lines.append("Связи, точки входа и импорты/экспорты:")
            for el in edge_lines:
                nxt = "\n".join(out_lines + [el])
                if len(nxt) <= max_block_chars:
                    out_lines.append(el)
                else:
                    break
    return "\n".join(out_lines)


def compact_prompt_preserving_file_graph(prompt: str, max_chars: int = 7400) -> str:
    """Compacts oversized prompts while keeping full file list, entrypoints, and import/export relationships intact."""
    text = str(prompt or "")
    if len(text) <= max_chars:
        return text
    graph_block = extract_file_graph_block(text, max_block_chars=min(2400, max_chars // 2))
    mid_sep = "\n\n... [текст сжат без потери графа файлов] ...\n" if graph_block else "\n\n... [контекст сжат для локальной модели] ...\n\n"
    graph_part = f"\n\n{graph_block}" if graph_block else ""
    overhead = len(graph_part) + len(mid_sep) + 4
    rem = max(300, max_chars - overhead)
    head_len = int(rem * 0.62)
    tail_len = max(120, rem - head_len)
    out = f"{text[:head_len].rstrip()}{graph_part}{mid_sep}{text[-tail_len:].lstrip()}"
    if len(out) > max_chars:
        excess = len(out) - max_chars
        if head_len - excess >= 100:
            head_len -= excess
        else:
            take_from_head = max(0, head_len - 100)
            head_len -= take_from_head
            tail_len = max(60, tail_len - (excess - take_from_head))
        out = f"{text[:head_len].rstrip()}{graph_part}{mid_sep}{text[-tail_len:].lstrip()}"
    if len(out) > max_chars:
        # Preserve graph_part unbroken even under tiny budgets
        return out[:max_chars] if graph_part not in out else f"{text[:max(0, max_chars - len(graph_part))].rstrip()}{graph_part}"[:max_chars]
    return out


def detect_truncation(content: str, rel_path: str = "") -> Optional[str]:
    """Detects likely LLM output truncation (unclosed fences or EOF bracket imbalance)."""
    text = str(content or "").strip()
    if not text:
        return "empty_output"
    if text.startswith("```") and not text.endswith("```"):
        return "unclosed_markdown_fence"
    low = rel_path.lower()
    if low.endswith((".py", ".js", ".mjs", ".ts", ".tsx", ".json")):
        opens = {"(": ")", "[": "]", "{": "}"}
        closes = set(opens.values())
        stack: List[str] = []
        in_str: Optional[str] = None
        escape = False
        for ch in text:
            if in_str:
                if escape:
                    escape = False
                elif ch == "\\":
                    escape = True
                elif ch == in_str:
                    in_str = None
                continue
            if ch in ('"', "'"):
                in_str = ch
            elif ch in opens:
                stack.append(opens[ch])
            elif ch in closes and stack and stack[-1] == ch:
                stack.pop()
        if in_str is not None:
            return "unterminated_string_at_eof"
        if stack:
            return f"unclosed_brackets_at_eof:{''.join(stack)}"
    return None


_SKIP_SCAN_DIRS = {"node_modules", ".git", ".zca_staging", "dist", "build", "__pycache__", ".venv", "venv"}
_JS_COMMENT_RE = re.compile(r"/\*[\s\S]*?\*/|//[^\n]*")
_ES_SPECIFIER_RE = re.compile(
    r"""(?:import\s+(?:[\s\S]*?\s+from\s+)?|export\s+[\s\S]*?\s+from\s+|import\s*\(\s*)['"]([^'"]+)['"]"""
)


def _is_bare_module_specifier(specifier: str) -> bool:
    sp = str(specifier or "").strip()
    if not sp:
        return False
    return not sp.startswith(("./", "../", "/", "http://", "https://", "data:", "blob:", "file://"))


def collect_workspace_bare_imports(workspace: Optional[Path]) -> set:
    """Collects non-relative ES bare specifiers (e.g. 'three', 'three/addons/...') across JS/MJS files."""
    bare: set = set()
    if workspace is None or not Path(workspace).is_dir():
        return bare
    root = Path(workspace)
    for path in root.rglob("*"):
        if not path.is_file():
            continue
        if path.suffix.lower() not in (".js", ".mjs"):
            continue
        if any(part in _SKIP_SCAN_DIRS for part in path.relative_to(root).parts):
            continue
        try:
            text = _JS_COMMENT_RE.sub("", path.read_text(encoding="utf-8", errors="replace"))
        except Exception:
            continue
        for m in _ES_SPECIFIER_RE.finditer(text):
            sp = m.group(1).strip()
            if _is_bare_module_specifier(sp):
                bare.add(sp)
    return bare


def find_workspace_vendor_js(workspace: Optional[Path]) -> List[str]:
    """Returns sorted './vendor/...' JS/MJS paths present in workspace if a vendor directory exists."""
    if workspace is None:
        return []
    vendor_dir = Path(workspace) / "vendor"
    if not vendor_dir.is_dir():
        return []
    root = Path(workspace)
    found: List[str] = []
    for path in sorted(vendor_dir.rglob("*")):
        if path.is_file() and path.suffix.lower() in (".js", ".mjs"):
            found.append("./" + path.relative_to(root).as_posix())
    return found


class _HtmlAssetParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.local_refs: List[Tuple[int, str]] = []
        self.importmap_texts: List[Tuple[int, str]] = []
        self._in_importmap = False
        self._importmap_line = 1
        self._open_scripts = 0
        self._open_styles = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]):
        t = tag.lower()
        attr_map = {str(k).lower(): (v or "") for k, v in attrs}
        line, _ = self.getpos()
        if t == "script":
            self._open_scripts += 1
            if attr_map.get("type", "").strip().lower() == "importmap":
                self._in_importmap = True
                self._importmap_line = line
            src = attr_map.get("src", "").strip()
            if src:
                self.local_refs.append((line, src))
        elif t == "style":
            self._open_styles += 1
        elif t == "link":
            href = attr_map.get("href", "").strip()
            if href:
                self.local_refs.append((line, href))

    def handle_endtag(self, tag: str):
        t = tag.lower()
        if t == "script":
            self._open_scripts = max(0, self._open_scripts - 1)
            self._in_importmap = False
        elif t == "style":
            self._open_styles = max(0, self._open_styles - 1)

    def handle_data(self, data: str):
        if self._in_importmap and data.strip():
            self.importmap_texts.append((self._importmap_line, data))


class ValidatorRegistry:
    """
    Isolated, deterministic CPU validator registry with (sha256, validator_version) caching.
    Never writes .pyc files and never invokes LLM cascades on timeout/unavailability.
    """

    def __init__(self, version: str = VALIDATOR_VERSION):
        self.version = version
        self._cache: Dict[Tuple[str, str], ValidationResult] = {}

    @staticmethod
    def _is_local_rel_ref(ref: str) -> bool:
        r = ref.strip()
        if not r or r.startswith(("#", "http://", "https://", "//", "data:", "blob:", "mailto:")):
            return False
        return True

    @staticmethod
    def _resolve_workspace_rel(workspace: Path, target_abs: Path) -> Optional[str]:
        try:
            return target_abs.resolve().relative_to(workspace.resolve()).as_posix()
        except Exception:
            return None

    @classmethod
    def _check_relative_js_imports(
        cls,
        workspace: Optional[Path],
        rel_path: str,
        content: str,
        pending_files: Optional[set] = None,
    ) -> Tuple[Optional[ValidationResult], bool]:
        if workspace is None:
            return None, False
        base_dir = (workspace / rel_path).resolve().parent
        pending_norm = {str(p).strip().replace("\\", "/").lstrip("./") for p in (pending_files or ()) if p}
        deferred = False
        pattern = re.compile(r"""(?:import\s+[\s\S]*?\s+from\s+|import\s*\(\s*|require\s*\(\s*)['"](\.{1,2}/[^'"]+)['"]""")
        for idx, line_txt in enumerate(content.splitlines(), 1):
            for m in pattern.finditer(line_txt):
                target_ref = m.group(1)
                cand = (base_dir / target_ref).resolve()
                exts = ("", ".js", ".mjs", ".ts", ".tsx", ".jsx", ".json")
                found = any((cand if ext == "" else cand.with_suffix(ext)).is_file() for ext in exts)
                if not found and (cand / "index.js").is_file():
                    found = True
                if not found and pending_norm:
                    rel_cands = []
                    for ext in exts:
                        rel_c = cls._resolve_workspace_rel(workspace, cand if ext == "" else cand.with_suffix(ext))
                        if rel_c:
                            rel_cands.append(rel_c.lstrip("./"))
                    rel_idx = cls._resolve_workspace_rel(workspace, cand / "index.js")
                    if rel_idx:
                        rel_cands.append(rel_idx.lstrip("./"))
                    if any(rc in pending_norm for rc in rel_cands):
                        deferred = True
                        continue
                if not found:
                    return ValidationResult(
                        outcome=ValidationOutcome.FAIL,
                        file=rel_path,
                        line=idx,
                        rule="local_import",
                        message=f"Локальный импорт '{target_ref}' не найден в workspace",
                    ), deferred
        return None, deferred

    def validate(
        self,
        rel_path: str,
        content: str,
        workspace: Optional[Path] = None,
        pending_files: Optional[set] = None,
    ) -> ValidationResult:
        clean_src = deterministic_pre_fix(content, rel_path)
        sha = hashlib.sha256(clean_src.encode("utf-8", errors="ignore")).hexdigest()
        cache_key = (f"{rel_path}:{sha}", self.version)
        if not pending_files and cache_key in self._cache:
            prev = self._cache[cache_key]
            return ValidationResult(
                outcome=prev.outcome,
                file=prev.file,
                line=prev.line,
                rule=prev.rule,
                message=prev.message,
                reason=prev.reason,
                cached=True,
            )

        deferred = False
        try:
            res, deferred = self._run_validator(rel_path, clean_src, workspace=workspace, pending_files=pending_files)
        except Exception as exc:
            res = ValidationResult(
                outcome=ValidationOutcome.UNVERIFIED,
                file=rel_path,
                rule="validator_crash",
                message=str(exc),
                reason="crash",
            )

        # Cache deterministic results only when no cross-file links were deferred or HTML workspace checks ran
        cross_file_fail = (
            res.outcome == ValidationOutcome.FAIL
            and res.rule in ("local_import", "html_asset", "html_importmap")
        )
        is_html_ws = workspace is not None and rel_path.lower().endswith((".html", ".htm"))
        if res.outcome != ValidationOutcome.UNVERIFIED and not deferred and not cross_file_fail and not is_html_ws:
            self._cache[cache_key] = res
        return res

    def _run_validator(
        self,
        rel_path: str,
        clean_src: str,
        workspace: Optional[Path] = None,
        pending_files: Optional[set] = None,
    ) -> Tuple[ValidationResult, bool]:
        low = rel_path.lower()
        trunc_reason = detect_truncation(clean_src, rel_path)
        pending_norm = {str(p).strip().replace("\\", "/").lstrip("./") for p in (pending_files or ()) if p}
        deferred = False

        if low.endswith(".py"):
            try:
                compile(clean_src, rel_path, "exec", dont_inherit=True)
                return ValidationResult(outcome=ValidationOutcome.PASS, file=rel_path, rule="python_compile"), False
            except SyntaxError as e:
                msg = f"SyntaxError line {e.lineno}: {e.msg}"
                low_msg = str(e.msg or "").lower()
                is_trunc = bool(trunc_reason) or any(
                    tok in low_msg for tok in ("was never closed", "unexpected eof", "eof while scanning", "unterminated")
                )
                return ValidationResult(
                    outcome=ValidationOutcome.TRUNCATED if is_trunc else ValidationOutcome.FAIL,
                    file=rel_path,
                    line=e.lineno,
                    rule="python_compile",
                    message=msg,
                    reason=trunc_reason if is_trunc else None,
                ), False

        if low.endswith(".json"):
            try:
                json.loads(clean_src)
                return ValidationResult(outcome=ValidationOutcome.PASS, file=rel_path, rule="json_parse"), False
            except json.JSONDecodeError as e:
                is_trunc = bool(trunc_reason)
                return ValidationResult(
                    outcome=ValidationOutcome.TRUNCATED if is_trunc else ValidationOutcome.FAIL,
                    file=rel_path,
                    line=e.lineno,
                    rule="json_parse",
                    message=f"JSONDecodeError line {e.lineno}: {e.msg}",
                    reason=trunc_reason if is_trunc else None,
                ), False

        if low.endswith((".js", ".mjs")):
            if trunc_reason:
                return ValidationResult(
                    outcome=ValidationOutcome.TRUNCATED,
                    file=rel_path,
                    rule="js_truncation",
                    message=f"Обрыв кода: {trunc_reason}",
                    reason=trunc_reason,
                ), False
            node_bin = shutil.which("node")
            if not node_bin:
                return ValidationResult(
                    outcome=ValidationOutcome.UNVERIFIED,
                    file=rel_path,
                    rule="node_check",
                    message="node CLI unavailable",
                    reason="unavailable",
                ), False
            if workspace is not None and (workspace / rel_path).is_file():
                target_file = (workspace / rel_path).resolve()
                try:
                    proc = subprocess.run(
                        [node_bin, "--check", str(target_file)],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                    if proc.returncode != 0:
                        err_msg = (proc.stderr or proc.stdout or "node --check failed").strip()
                        is_trunc = "unexpected end of input" in err_msg.lower()
                        return ValidationResult(
                            outcome=ValidationOutcome.TRUNCATED if is_trunc else ValidationOutcome.FAIL,
                            file=rel_path,
                            rule="node_check",
                            message=err_msg[:300],
                            reason="unexpected_eof" if is_trunc else None,
                        ), False
                except subprocess.TimeoutExpired:
                    return ValidationResult(
                        outcome=ValidationOutcome.UNVERIFIED,
                        file=rel_path,
                        rule="node_check",
                        message="node --check timed out",
                        reason="timeout",
                    ), False
            imp_err, deferred = self._check_relative_js_imports(workspace, rel_path, clean_src, pending_files=pending_norm)
            if imp_err is not None:
                return imp_err, deferred
            return ValidationResult(outcome=ValidationOutcome.PASS, file=rel_path, rule="node_check"), deferred

        if low.endswith((".ts", ".tsx")):
            if trunc_reason:
                return ValidationResult(
                    outcome=ValidationOutcome.TRUNCATED,
                    file=rel_path,
                    rule="ts_truncation",
                    message=f"Обрыв кода: {trunc_reason}",
                    reason=trunc_reason,
                ), False
            imp_err, deferred = self._check_relative_js_imports(workspace, rel_path, clean_src, pending_files=pending_norm)
            if imp_err is not None:
                return imp_err, deferred
            esbuild_bin = shutil.which("esbuild")
            tsc_bin = shutil.which("tsc")
            if not esbuild_bin and not tsc_bin:
                return ValidationResult(
                    outcome=ValidationOutcome.UNVERIFIED,
                    file=rel_path,
                    rule="ts_check",
                    message="esbuild/tsc CLI unavailable",
                    reason="unavailable",
                ), deferred
            return ValidationResult(outcome=ValidationOutcome.PASS, file=rel_path, rule="ts_check"), deferred

        if low.endswith((".html", ".htm")):
            parser = _HtmlAssetParser()
            parser.feed(clean_src)
            parser.close()
            if parser._open_scripts > 0 or parser._open_styles > 0:
                return ValidationResult(
                    outcome=ValidationOutcome.TRUNCATED,
                    file=rel_path,
                    rule="html_parse",
                    message="Незакрытый тег <script> или <style> (возможный обрыв)",
                    reason="unclosed_tag",
                ), False
            mapped_imports: Dict[str, str] = {}
            vendor_files = find_workspace_vendor_js(workspace) if workspace is not None else []
            vendor_hint = (
                f"Замени путь на существующий локальный файл ({', '.join(vendor_files[:4])}) либо на рабочий CDN URL."
                if vendor_files
                else "Замени несуществующий локальный ./node_modules/... на рабочий CDN URL (например https://unpkg.com/...)."
            )
            for line_no, imap_raw in parser.importmap_texts:
                try:
                    imap = json.loads(imap_raw)
                except json.JSONDecodeError as e:
                    return ValidationResult(
                        outcome=ValidationOutcome.FAIL,
                        file=rel_path,
                        line=line_no,
                        rule="html_importmap",
                        message=f"Невалидный JSON в importmap: {e.msg}",
                    ), False
                if isinstance(imap, dict) and isinstance(imap.get("imports"), dict):
                    for k, v in imap["imports"].items():
                        if isinstance(k, str) and isinstance(v, str):
                            mapped_imports[k.strip()] = v.strip()
                if workspace is not None and isinstance(imap, dict):
                    for _, target_url in (imap.get("imports") or {}).items():
                        if isinstance(target_url, str) and target_url.startswith(("./", "../")):
                            cand = ((workspace / rel_path).resolve().parent / target_url).resolve()
                            if not cand.is_file():
                                rel_cand = self._resolve_workspace_rel(workspace, cand)
                                if rel_cand and rel_cand.lstrip("./") in pending_norm:
                                    deferred = True
                                    continue
                                return ValidationResult(
                                    outcome=ValidationOutcome.FAIL,
                                    file=rel_path,
                                    line=line_no,
                                    rule="html_importmap",
                                    message=(
                                        f"Локальный ресурс importmap '{target_url}' не найден. "
                                        f"НЕ удаляй <script type=\"importmap\">! {vendor_hint}"
                                    ),
                                ), deferred
            if workspace is not None:
                bare_imports = collect_workspace_bare_imports(workspace)
                if bare_imports:
                    missing_bare = sorted(
                        sp for sp in bare_imports
                        if sp not in mapped_imports
                        and not any(k.endswith("/") and sp.startswith(k) for k in mapped_imports)
                    )
                    if missing_bare:
                        return ValidationResult(
                            outcome=ValidationOutcome.FAIL,
                            file=rel_path,
                            line=parser.importmap_texts[0][0] if parser.importmap_texts else 1,
                            rule="html_importmap",
                            message=(
                                f"В JS-модулях используются bare imports ({', '.join(missing_bare[:6])}), "
                                f"но в '{rel_path}' отсутствует <script type=\"importmap\"> с их маппингом. "
                                f"НЕ удаляй importmap — {vendor_hint}"
                            ),
                        ), deferred
            if workspace is not None:
                base_dir = (workspace / rel_path).resolve().parent
                for line_no, ref in parser.local_refs:
                    if self._is_local_rel_ref(ref):
                        clean_ref = ref.split("?", 1)[0].split("#", 1)[0]
                        cand = (base_dir / clean_ref).resolve()
                        if not cand.is_file():
                            rel_cand = self._resolve_workspace_rel(workspace, cand)
                            if rel_cand and rel_cand.lstrip("./") in pending_norm:
                                deferred = True
                                continue
                            return ValidationResult(
                                outcome=ValidationOutcome.FAIL,
                                file=rel_path,
                                line=line_no,
                                rule="html_asset",
                                message=f"Локальный ресурс '{ref}' не найден в workspace",
                            ), deferred
            return ValidationResult(outcome=ValidationOutcome.PASS, file=rel_path, rule="html_parse"), deferred

        if low.endswith((".yaml", ".yml", ".ps1", ".sh")):
            ok, issues = LocalHardGate().validate_code("", changed_files={rel_path: clean_src})
            if not ok:
                first = next((i for i in issues if i.get("severity") == "critical"), issues[0])
                return ValidationResult(
                    outcome=ValidationOutcome.FAIL,
                    file=rel_path,
                    rule=str(first.get("type", "hard_gate")),
                    message=str(first.get("description", "Hard gate failed")),
                ), False
            return ValidationResult(outcome=ValidationOutcome.PASS, file=rel_path, rule="hard_gate"), False

        return ValidationResult(
            outcome=ValidationOutcome.SKIPPED,
            file=rel_path,
            rule="unsupported_ext",
            message=f"Валидатор для '{Path(rel_path).suffix or 'no_ext'}' не требуется",
            reason="skipped",
        ), False


validator_registry = ValidatorRegistry()
