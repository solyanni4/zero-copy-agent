"""
Incremental Line-Level Audit & Baseline Baking Utility for zero-copy-agent.
Supports full static line/AST/syntax audits (`--mode check --full`),
baseline baking into `.audit_baked.json` (`--mode bake`),
and incremental diff-window (±3 lines) checks skipping verified lines (`[BAKED / SKIP]`).
"""
from __future__ import annotations

import argparse
import ast
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Set, Tuple

EXCLUDED_DIRS: Set[str] = {
    ".venv",
    "__pycache__",
    "dist",
    "build",
    ".git",
    ".pytest_cache",
    "browser_profiles",
    ".zca_staging",
    "node_modules",
    ".specify",
}

SCAN_EXTS: Tuple[str, ...] = (".py", ".js", ".html", ".css")

_FORBIDDEN_MODEL_DEFAULTS = ("gemini-advanced", "gemini-4-carbon")
_ALLOWED_MODEL_FILES = {
    "core/attribution.py",
    "core/config.py",
    "core/model_probe.py",
    "core/orchestrator.py",
    "core/providers.py",
    "core/registry.py",
    "core/storage.py",
    "core/tier_policy.py",
    "core/drivers/gemini.py",
    "core/drivers/gemini_decision.py",
    "core/drivers/gemini_web_cookies.py",
    "scripts/audit_baked.py",
}


class _HtmlTagBalanceParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.open_scripts = 0
        self.open_styles = 0

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t == "script":
            self.open_scripts += 1
        elif t == "style":
            self.open_styles += 1

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t == "script":
            self.open_scripts = max(0, self.open_scripts - 1)
        elif t == "style":
            self.open_styles = max(0, self.open_styles - 1)


def collect_source_files(root: Path) -> List[Path]:
    """Collects all source files under root excluding virtualenv/cache/build directories."""
    root_resolved = root.resolve()
    collected: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = sorted(d for d in dirnames if d not in EXCLUDED_DIRS and not d.startswith(".tmp"))
        rel_dir = Path(dirpath).relative_to(root_resolved).as_posix()
        in_scope_dir = (
            rel_dir == "."
            or rel_dir.startswith("core")
            or rel_dir.startswith("static")
            or rel_dir.startswith("tests")
            or rel_dir.startswith("scripts")
            or rel_dir.startswith("desktop")
        )
        if not in_scope_dir:
            continue
        for fname in sorted(filenames):
            p = Path(dirpath) / fname
            if p.suffix.lower() in SCAN_EXTS:
                if rel_dir == "." and fname not in ("main.py", "test_client.py"):
                    continue
                collected.append(p)
    return sorted(collected)


def _compute_python_block_contexts(src: str) -> Dict[int, str]:
    """Maps 1-based line numbers to enclosing Class.func context via AST."""
    line_ctx: Dict[int, str] = {}
    try:
        tree = ast.parse(src)
    except SyntaxError:
        return line_ctx

    def _visit(node: ast.AST, prefix: str) -> None:
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
                name = f"{prefix}.{child.name}" if prefix else child.name
                start = getattr(child, "lineno", 1)
                end = getattr(child, "end_lineno", start) or start
                for ln in range(start, end + 1):
                    line_ctx[ln] = name
                _visit(child, name)
            else:
                _visit(child, prefix)

    _visit(tree, "module")
    return line_ctx


def _compute_js_block_contexts(lines: List[str]) -> Dict[int, str]:
    ctx: Dict[int, str] = {}
    current = "module"
    fn_re = re.compile(r"^\s*(?:export\s+)?(?:async\s+)?function\s+([A-Za-z0-9_$]+)|^\s*class\s+([A-Za-z0-9_$]+)")
    for idx, ln in enumerate(lines, 1):
        m = fn_re.match(ln)
        if m:
            current = m.group(1) or m.group(2) or current
        ctx[idx] = current
    return ctx


def _compute_generic_block_contexts(lines: List[str], ext: str) -> Dict[int, str]:
    ctx: Dict[int, str] = {}
    current = "root"
    for idx, ln in enumerate(lines, 1):
        s = ln.strip()
        if ext == ".css" and s.endswith("{"):
            current = s[:-1].strip()[:48] or current
        elif ext == ".html":
            m = re.match(r"<([A-Za-z0-9-]+)\b[^>]*id=[\"']([^\"']+)[\"']", s)
            if m:
                current = f"{m.group(1)}#{m.group(2)}"
        ctx[idx] = current
    return ctx


def compute_line_hashes(rel_path: str, text: str) -> Tuple[str, Dict[int, str]]:
    """Computes file SHA-256 and per-line SHA-256 hashes bound to block context."""
    norm_text = text.replace("\r\n", "\n").replace("\r", "\n")
    file_sha = hashlib.sha256(norm_text.encode("utf-8", errors="replace")).hexdigest()
    lines = norm_text.splitlines()
    ext = Path(rel_path).suffix.lower()

    if ext == ".py":
        block_map = _compute_python_block_contexts(norm_text)
    elif ext == ".js":
        block_map = _compute_js_block_contexts(lines)
    else:
        block_map = _compute_generic_block_contexts(lines, ext)

    baked_lines: Dict[int, str] = {}
    for idx, raw_line in enumerate(lines, 1):
        ctx = block_map.get(idx, "module")
        payload = f"{rel_path}:{ctx}:{raw_line.strip()}"
        baked_lines[idx] = hashlib.sha256(payload.encode("utf-8", errors="replace")).hexdigest()
    return file_sha, baked_lines


def _audit_python_file(rel_path: str, norm_text: str, active_lines: Optional[Set[int]] = None) -> List[Dict[str, Any]]:
    issues: List[Dict[str, Any]] = []
    try:
        compile(norm_text, rel_path, "exec", dont_inherit=True)
        tree = ast.parse(norm_text, filename=rel_path)
    except SyntaxError as exc:
        issues.append({
            "file": rel_path,
            "line": exc.lineno or 1,
            "severity": "error",
            "rule": "python_syntax",
            "message": f"SyntaxError: {exc.msg}",
        })
        return issues

    def _in_scope(line_no: int) -> bool:
        return active_lines is None or line_no in active_lines

    for node in ast.walk(tree):
        if isinstance(node, ast.ExceptHandler) and node.type is None:
            ln = getattr(node, "lineno", 1)
            raw_ln = norm_text.splitlines()[ln - 1] if 0 < ln <= len(norm_text.splitlines()) else ""
            if _in_scope(ln) and "noqa: bare-except" not in raw_ln:
                issues.append({
                    "file": rel_path,
                    "line": ln,
                    "severity": "warning",
                    "rule": "bare_except",
                    "message": "Bare 'except:' handler swallows BaseException",
                })
        elif isinstance(node, ast.Dict):
            seen_keys: Dict[Any, int] = {}
            for k in node.keys:
                if isinstance(k, ast.Constant) and isinstance(k.value, (str, int, float, bool)):
                    key_id = (type(k.value), k.value)
                    ln = getattr(k, "lineno", 1)
                    if key_id in seen_keys and _in_scope(ln):
                        issues.append({
                            "file": rel_path,
                            "line": ln,
                            "severity": "error",
                            "rule": "duplicate_dict_key",
                            "message": f"Duplicate dictionary key {k.value!r} (first at line {seen_keys[key_id]})",
                        })
                    else:
                        seen_keys[key_id] = ln
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", []) or []
            for idx, stmt in enumerate(body[:-1]):
                if isinstance(stmt, (ast.Return, ast.Raise)):
                    nxt_ln = getattr(body[idx + 1], "lineno", 1)
                    if _in_scope(nxt_ln):
                        issues.append({
                            "file": rel_path,
                            "line": nxt_ln,
                            "severity": "warning",
                            "rule": "unreachable_code",
                            "message": "Unreachable statement after return/raise",
                        })
                    break

    if not rel_path.startswith("tests/") and rel_path not in _ALLOWED_MODEL_FILES:
        for idx, line_txt in enumerate(norm_text.splitlines(), 1):
            if not _in_scope(idx):
                continue
            low = line_txt.lower()
            if line_txt.lstrip().startswith("#"):
                continue
            for legacy in _FORBIDDEN_MODEL_DEFAULTS:
                if legacy in low and "blocked" not in low and "deprecated" not in low and "legacy" not in low:
                    issues.append({
                        "file": rel_path,
                        "line": idx,
                        "severity": "warning",
                        "rule": "legacy_model_ref",
                        "message": f"Unexpected legacy/blocked model reference '{legacy}'",
                    })
    return issues


def _audit_js_file(abs_path: Path, rel_path: str) -> List[Dict[str, Any]]:
    issues: List[Dict[str, Any]] = []
    node_bin = shutil.which("node")
    if not node_bin:
        return issues
    try:
        proc = subprocess.run([node_bin, "--check", str(abs_path)], capture_output=True, text=True, timeout=15)
        if proc.returncode != 0:
            err = (proc.stderr or proc.stdout or "node --check failed").strip()
            issues.append({
                "file": rel_path,
                "line": 1,
                "severity": "error",
                "rule": "js_syntax",
                "message": err[:300],
            })
    except Exception as exc:
        issues.append({
            "file": rel_path,
            "line": 1,
            "severity": "warning",
            "rule": "js_check_error",
            "message": str(exc),
        })
    return issues


def _audit_html_file(rel_path: str, norm_text: str) -> List[Dict[str, Any]]:
    parser = _HtmlTagBalanceParser()
    parser.feed(norm_text)
    parser.close()
    issues: List[Dict[str, Any]] = []
    if parser.open_scripts > 0 or parser.open_styles > 0:
        issues.append({
            "file": rel_path,
            "line": 1,
            "severity": "error",
            "rule": "html_unclosed_tag",
            "message": f"Unclosed <script> ({parser.open_scripts}) or <style> ({parser.open_styles}) tag",
        })
    return issues


def _audit_css_file(rel_path: str, norm_text: str) -> List[Dict[str, Any]]:
    cleaned = re.sub(r"/\*[\s\S]*?\*/", "", norm_text)
    cleaned = re.sub(r"(['\"])(?:\\.|(?!\1).)*\1", "", cleaned)
    depth = 0
    for idx, line in enumerate(cleaned.splitlines(), 1):
        depth += line.count("{") - line.count("}")
        if depth < 0:
            return [{
                "file": rel_path,
                "line": idx,
                "severity": "error",
                "rule": "css_brace_mismatch",
                "message": "Unexpected closing '}' in CSS",
            }]
    if depth != 0:
        return [{
            "file": rel_path,
            "line": max(1, len(norm_text.splitlines())),
            "severity": "error",
            "rule": "css_brace_mismatch",
            "message": f"Unclosed '{{' brace balance in CSS (depth={depth})",
        }]
    return []


def compute_incremental_active_lines(
    current_hashes: Dict[int, str],
    baked_lines: Dict[str, str],
    context_radius: int = 3,
) -> Tuple[Set[int], Set[int]]:
    """
    Returns (active_lines_to_audit, skipped_baked_lines).
    Any changed/new line expands the audit window by ±context_radius lines;
    unchanged lines outside all dirty windows are marked [BAKED / SKIP].
    """
    total = len(current_hashes)
    dirty_centers: List[int] = []
    for ln in range(1, total + 1):
        prev_hash = baked_lines.get(str(ln))
        if prev_hash != current_hashes.get(ln):
            dirty_centers.append(ln)

    if not dirty_centers and len(baked_lines) == total:
        return set(), set(range(1, total + 1))

    active: Set[int] = set()
    for center in dirty_centers:
        lo = max(1, center - context_radius)
        hi = min(total, center + context_radius)
        for j in range(lo, hi + 1):
            active.add(j)

    skipped = {ln for ln in range(1, total + 1) if ln not in active}
    return active, skipped


def run_audit(
    root: Path,
    baseline_path: Path,
    mode: str = "check",
    full: bool = False,
) -> Dict[str, Any]:
    root_resolved = root.resolve()
    files = collect_source_files(root_resolved)

    baseline_data: Dict[str, Any] = {}
    if baseline_path.is_file() and not full and mode == "check":
        try:
            baseline_data = json.loads(baseline_path.read_text(encoding="utf-8"))
        except Exception:
            baseline_data = {}
    prev_files = baseline_data.get("files") if isinstance(baseline_data.get("files"), dict) else {}

    all_issues: List[Dict[str, Any]] = []
    file_reports: List[Dict[str, Any]] = []
    baked_payload_files: Dict[str, Any] = {}
    total_lines = 0
    total_audited_lines = 0
    total_skipped_lines = 0

    for abs_path in files:
        rel_path = abs_path.relative_to(root_resolved).as_posix()
        raw_text = abs_path.read_text(encoding="utf-8", errors="replace")
        norm_text = raw_text.replace("\r\n", "\n").replace("\r", "\n")
        file_sha, line_hashes = compute_line_hashes(rel_path, norm_text)
        n_lines = len(line_hashes)
        total_lines += n_lines

        prev_entry = prev_files.get(rel_path) if isinstance(prev_files, dict) else None
        if mode == "check" and not full and isinstance(prev_entry, dict):
            if prev_entry.get("file_sha256") == file_sha:
                active_lines: Set[int] = set()
                skipped_lines: Set[int] = set(range(1, n_lines + 1))
            else:
                active_lines, skipped_lines = compute_incremental_active_lines(
                    line_hashes, prev_entry.get("baked_lines") or {}, context_radius=3
                )
        else:
            active_lines = set(range(1, n_lines + 1))
            skipped_lines = set()

        total_audited_lines += len(active_lines)
        total_skipped_lines += len(skipped_lines)

        file_issues: List[Dict[str, Any]] = []
        if active_lines:
            ext = abs_path.suffix.lower()
            if ext == ".py":
                file_issues = _audit_python_file(rel_path, norm_text, active_lines=active_lines)
            elif ext == ".js":
                file_issues = _audit_js_file(abs_path, rel_path)
            elif ext == ".html":
                file_issues = _audit_html_file(rel_path, norm_text)
            elif ext == ".css":
                file_issues = _audit_css_file(rel_path, norm_text)
            all_issues.extend(file_issues)

        status_tag = "[BAKED / SKIP]" if (n_lines > 0 and not active_lines) else "AUDITED"
        file_reports.append({
            "file": rel_path,
            "status": status_tag,
            "total_lines": n_lines,
            "audited_lines": len(active_lines),
            "skipped_lines": len(skipped_lines),
            "issues": len(file_issues),
        })

        baked_payload_files[rel_path] = {
            "file_sha256": file_sha,
            "baked_lines": {str(k): v for k, v in line_hashes.items()},
        }

    errors = [i for i in all_issues if i.get("severity") == "error"]
    warnings = [i for i in all_issues if i.get("severity") == "warning"]

    baked_written = False
    if mode == "bake" and not errors:
        out_doc = {
            "version": 1,
            "baked_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "files": baked_payload_files,
        }
        baseline_path.write_text(json.dumps(out_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        baked_written = True

    return {
        "mode": mode,
        "full": full,
        "files_scanned": len(files),
        "total_lines": total_lines,
        "audited_lines": total_audited_lines,
        "skipped_baked_lines": total_skipped_lines,
        "errors_count": len(errors),
        "warnings_count": len(warnings),
        "baked_written": baked_written,
        "baseline_path": str(baseline_path),
        "issues": all_issues,
        "files": file_reports,
    }


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Incremental line-level audit & baseline baker for ZCA.")
    parser.add_argument("--root", default=str(Path(__file__).resolve().parent.parent), help="Project root directory.")
    parser.add_argument("--mode", choices=("check", "bake"), default="check", help="Audit mode: check or bake.")
    parser.add_argument("--full", action="store_true", help="Force full audit ignoring .audit_baked.json cache.")
    parser.add_argument("--baseline", default=".audit_baked.json", help="Baseline JSON filename or path.")
    parser.add_argument("--json", action="store_true", dest="as_json", help="Print full JSON report.")
    args = parser.parse_args(argv)

    root = Path(args.root).resolve()
    baseline = Path(args.baseline)
    if not baseline.is_absolute():
        baseline = root / baseline

    report = run_audit(root=root, baseline_path=baseline, mode=args.mode, full=args.full)
    if args.as_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(
            f"[audit_baked] mode={report['mode']} files={report['files_scanned']} "
            f"lines={report['total_lines']} audited={report['audited_lines']} "
            f"skipped=[BAKED / SKIP]:{report['skipped_baked_lines']} "
            f"errors={report['errors_count']} warnings={report['warnings_count']}"
        )
        for iss in report["issues"][:50]:
            print(f"  [{iss['severity'].upper()}] {iss['file']}:{iss['line']} ({iss['rule']}): {iss['message']}")
        if report["baked_written"]:
            print(f"[audit_baked] Baseline baked -> {report['baseline_path']}")

    return 1 if report["errors_count"] > 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
