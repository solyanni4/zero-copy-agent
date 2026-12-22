"""
Unified Agent Bus envelope, compact workspace diff generator, and optional
git-worktree / staging isolation helpers for parallel ZCA <-> IDE sessions.
"""
from __future__ import annotations

import json
import logging
import shutil
import subprocess
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Literal, Optional

logger = logging.getLogger("zcao.agent_bus")

EnvelopeIntent = Literal["code", "review", "fix", "status", "diff"]


@dataclass
class AgentTaskEnvelope:
    """ACP-ready structured envelope shared across pipeline stages, IDE tools, and future CLI harnesses."""

    sender: str
    target_files: List[str] = field(default_factory=list)
    intent: str = "code"
    context_summary: str = ""
    diff: str = ""
    task_id: str = field(default_factory=lambda: f"env-{uuid.uuid4().hex[:10]}")
    schema_version: str = "1.0"
    timestamp: float = field(default_factory=time.time)
    metadata: Dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        clean_intent = str(self.intent or "code").strip().lower()
        if clean_intent not in ("code", "review", "fix", "status", "diff"):
            clean_intent = "code"
        self.intent = clean_intent
        self.target_files = [str(f).strip().replace("\\", "/") for f in (self.target_files or []) if str(f).strip()]
        self.sender = str(self.sender or "zca").strip()
        self.context_summary = str(self.context_summary or "")[:4000]
        self.diff = str(self.diff or "")[:12000]

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), ensure_ascii=False)

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "AgentTaskEnvelope":
        return cls(
            sender=str(data.get("sender") or "unknown"),
            target_files=list(data.get("target_files") or []),
            intent=str(data.get("intent") or "code"),
            context_summary=str(data.get("context_summary") or ""),
            diff=str(data.get("diff") or ""),
            task_id=str(data.get("task_id") or f"env-{uuid.uuid4().hex[:10]}"),
            schema_version=str(data.get("schema_version") or "1.0"),
            timestamp=float(data.get("timestamp") or time.time()),
            metadata=dict(data.get("metadata") or {}),
        )


def build_ide_handoff_payload(
    *,
    workspace_dir: str,
    target_files: List[str],
    reason: str,
    last_error: str = "",
    task_id: Optional[str] = None,
    max_diff_chars: int = 4000,
) -> Dict[str, Any]:
    """
    Constructs a compact structured handoff payload for IDE delegation (`fallback_to_ide`),
    including an AgentTaskEnvelope and an MCP `sampling/createMessage`-compatible prompt spec.
    """
    diff_info = build_compact_workspace_diff(
        workspace_dir=workspace_dir,
        target_files=target_files or None,
        max_chars=max_diff_chars,
    )
    summary_parts = [f"Причина передачи в IDE: {reason.strip()}"]
    if last_error.strip():
        summary_parts.append(f"Последняя ошибка: {last_error.strip()[:1200]}")
    context_summary = "\n".join(summary_parts)

    env = AgentTaskEnvelope(
        sender="zca-pipeline",
        target_files=list(target_files or diff_info.get("changed_files") or []),
        intent="fix",
        context_summary=context_summary,
        diff=str(diff_info.get("diff") or ""),
        task_id=str(task_id or f"handoff-{uuid.uuid4().hex[:8]}"),
        metadata={"fallback_reason": reason, "is_git": bool(diff_info.get("is_git"))},
    )
    return {
        "envelope": env.to_dict(),
        "sampling_request": {
            "method": "sampling/createMessage",
            "params": {
                "messages": [
                    {
                        "role": "user",
                        "content": {
                            "type": "text",
                            "text": (
                                f"Точечная доработка файлов {', '.join(env.target_files) or '(не указаны)'}.\n"
                                f"{context_summary}\n"
                                f"{('DIFF:\n' + env.diff) if env.diff else ''}"
                            ).strip(),
                        },
                    }
                ],
                "maxTokens": 4096,
            },
        },
    }


def _is_git_repo(root: Path) -> bool:
    if not shutil.which("git"):
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "rev-parse", "--is-inside-work-tree"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        return proc.returncode == 0 and proc.stdout.strip().lower() == "true"
    except Exception:
        return False


def build_compact_workspace_diff(
    workspace_dir: str,
    *,
    max_chars: int = 8000,
    target_files: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Returns a compact unified diff of modified files in `workspace_dir` so IDEs do not
    re-read whole files from disk. Falls back to file-listing summary for non-git folders.
    """
    root = Path(workspace_dir or ".").resolve()
    if not root.is_dir():
        return {
            "ok": False,
            "is_git": False,
            "changed_files": [],
            "diff": "",
            "truncated": False,
            "summary": f"Директория не найдена: {root}",
        }

    limit = max(500, int(max_chars or 8000))
    clean_targets = [str(f).strip().replace("\\", "/") for f in (target_files or []) if str(f).strip()]

    if _is_git_repo(root):
        changed_files: List[str] = []
        try:
            st_cmd = ["git", "-C", str(root), "status", "--short"]
            if clean_targets:
                st_cmd.extend(["--", *clean_targets])
            st_proc = subprocess.run(st_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=8)
            for line in (st_proc.stdout or "").splitlines():
                if len(line) >= 4:
                    rel = line[3:].strip().replace("\\", "/")
                    if rel and rel not in changed_files:
                        changed_files.append(rel)

            diff_cmd = ["git", "-C", str(root), "diff", "--no-color", "--unified=3"]
            if clean_targets:
                diff_cmd.extend(["--", *clean_targets])
            d_proc = subprocess.run(diff_cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=10)
            raw_diff = d_proc.stdout or ""
            truncated = len(raw_diff) > limit
            compact_diff = raw_diff[:limit] + ("\n... [diff truncated]" if truncated else "")
            return {
                "ok": True,
                "is_git": True,
                "changed_files": changed_files,
                "diff": compact_diff,
                "truncated": truncated,
                "summary": f"git diff: {len(changed_files)} изменено ({len(compact_diff)} симв.)",
            }
        except Exception as exc:
            logger.debug(f"[AgentBus] git diff failed: {exc}")

    # Non-git fallback: summarize matching files with line counts
    skip_dirs = {".git", "node_modules", "__pycache__", ".venv", "venv", ".zca_staging", ".zca_worktrees"}
    found_files: List[str] = []
    preview_lines: List[str] = []
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        rel = path.relative_to(root).as_posix()
        if any(part in skip_dirs for part in path.relative_to(root).parts):
            continue
        if clean_targets and rel not in clean_targets:
            continue
        try:
            line_cnt = len(path.read_text(encoding="utf-8", errors="replace").splitlines())
        except Exception:
            line_cnt = 0
        found_files.append(rel)
        preview_lines.append(f"M/U {rel} ({line_cnt} lines)")
    text_out = "\n".join(preview_lines)
    truncated = len(text_out) > limit
    return {
        "ok": True,
        "is_git": False,
        "changed_files": found_files,
        "diff": text_out[:limit],
        "truncated": truncated,
        "summary": f"non-git workspace: {len(found_files)} файлов",
    }


def prepare_isolated_workspace(
    workspace_dir: str,
    task_id: str,
    *,
    use_worktree: bool = False,
) -> Dict[str, Any]:
    """
    Optionally prepares an isolated execution directory for parallel agent sessions.
    Uses `git worktree add --detach` when `use_worktree=True` inside a git repo,
    and cleanly falls back to `.zca_staging/<task_id>` otherwise.
    """
    root = Path(workspace_dir or ".").resolve()
    safe_id = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in str(task_id or "task"))[:40]
    if not use_worktree:
        return {"isolated": False, "mode": "direct", "path": str(root), "worktree_root": None}

    if _is_git_repo(root):
        wt_path = root / ".zca_worktrees" / safe_id
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "worktree", "add", "--detach", str(wt_path), "HEAD"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=15,
            )
            if proc.returncode == 0 and wt_path.is_dir():
                return {
                    "isolated": True,
                    "mode": "git_worktree",
                    "path": str(wt_path),
                    "worktree_root": str(root),
                }
        except Exception as exc:
            logger.debug(f"[AgentBus] git worktree add failed, falling back to staging: {exc}")

    staging_path = root / ".zca_staging" / safe_id
    staging_path.mkdir(parents=True, exist_ok=True)
    return {
        "isolated": True,
        "mode": "staging",
        "path": str(staging_path),
        "worktree_root": str(root),
    }


def cleanup_isolated_workspace(isolation_info: Optional[Dict[str, Any]]) -> None:
    """Safely removes a temporary git worktree created by `prepare_isolated_workspace`."""
    if not isinstance(isolation_info, dict) or not isolation_info.get("isolated"):
        return
    mode = isolation_info.get("mode")
    path = Path(str(isolation_info.get("path") or ""))
    wt_root = isolation_info.get("worktree_root")
    if mode == "git_worktree" and wt_root and path.exists():
        try:
            subprocess.run(
                ["git", "-C", str(wt_root), "worktree", "remove", "--force", str(path)],
                capture_output=True,
                text=True,
                timeout=10,
            )
        except Exception:
            pass
