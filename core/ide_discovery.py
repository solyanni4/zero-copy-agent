"""Extensible IDE & development environment discovery layer for zero-copy-agent.

Stage 1 focuses on safe, read-only Antigravity detection + a pluggable detector registry
and auto-connect policy model so additional IDEs can be discovered without rewriting core routing.
"""
from __future__ import annotations

import csv
import io
import json
import logging
import re
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from core.config import (
    AppConfig,
    config as global_config,
    is_ide_enabled,
    normalize_ide_auto_connect_policy,
)

logger = logging.getLogger("zcao.ide_discovery")


@dataclass
class DetectedIDE:
    """Normalized read-only snapshot of a detected IDE or CLI coding environment."""

    id: str
    name: str
    installed: bool
    configured: bool
    active: bool = False
    config_path: Optional[str] = None
    enabled_by_user: bool = True
    auto_connect_allowed: bool = False
    status: str = "not_found"  # disabled_by_user | active_connected | connected | active_unconfigured | installed | not_found
    details: str = ""
    configured_port: Optional[int] = None
    endpoints: Dict[str, str] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return asdict(self)


def _extract_port_from_url(url: Optional[str]) -> Optional[int]:
    if not url:
        return None
    m = re.search(r":(\d{2,5})(?:/|$)", str(url).strip())
    if not m:
        return None
    try:
        p = int(m.group(1))
        return p if 1 <= p <= 65535 else None
    except ValueError:
        return None


def list_active_process_names(timeout: float = 2.0) -> set[str]:
    """Safely enumerates lowercase active process names without interfering with running IDEs."""
    names: set[str] = set()
    try:
        import psutil  # type: ignore

        for proc in psutil.process_iter(attrs=["name"]):
            try:
                p_name = (proc.info.get("name") or "").strip().lower()
                if p_name:
                    names.add(p_name)
            except Exception:
                continue
        if names:
            return names
    except Exception:
        pass

    try:
        if sys.platform == "win32":
            kwargs: Dict[str, Any] = {
                "capture_output": True,
                "text": True,
                "encoding": "utf-8",
                "errors": "replace",
                "timeout": max(0.5, float(timeout)),
                "creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
            }
            res = subprocess.run(["tasklist", "/FO", "CSV", "/NH"], **kwargs)
            if res.returncode == 0 and res.stdout:
                reader = csv.reader(io.StringIO(res.stdout))
                for row in reader:
                    if row and row[0].strip():
                        names.add(row[0].strip().lower())
        else:
            res = subprocess.run(
                ["ps", "-eo", "comm="],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=max(0.5, float(timeout)),
            )
            if res.returncode == 0 and res.stdout:
                for ln in res.stdout.splitlines():
                    tok = ln.strip().lower()
                    if tok:
                        names.add(tok)
    except Exception:
        return set()
    return names


class BaseIDEDetector:
    """Base contract for pluggable IDE / environment detectors (strictly read-only)."""

    ide_id: str = ""
    display_name: str = ""
    process_hints: Tuple[str, ...] = ()

    def is_process_active(self, active_processes: set[str]) -> bool:
        if not active_processes or not self.process_hints:
            return False
        for proc_name in active_processes:
            low = proc_name.lower()
            for hint in self.process_hints:
                if hint in low:
                    return True
        return False

    def detect(self, active_processes: set[str], port: int) -> DetectedIDE:
        raise NotImplementedError


class AntigravityDetector(BaseIDEDetector):
    """Read-only detector for Google Antigravity IDE / CLI MCP configuration."""

    ide_id = "antigravity"
    display_name = "Google Antigravity (Все версии)"
    process_hints = ("antigravity", "agy")

    def detect(self, active_processes: set[str], port: int) -> DetectedIDE:
        home = Path.home()
        mcp_config = home / ".gemini" / "config" / "mcp_config.json"
        antigravity_dir = home / ".gemini" / "antigravity"

        installed = mcp_config.exists() or antigravity_dir.exists()
        configured = False
        configured_port: Optional[int] = None
        details_parts: List[str] = []

        if mcp_config.exists():
            try:
                data = json.loads(mcp_config.read_text(encoding="utf-8"))
                servers = data.get("mcpServers", {}) if isinstance(data, dict) else {}
                zca_entry = servers.get("zero-copy-agent")
                if isinstance(zca_entry, dict):
                    configured = True
                    configured_port = _extract_port_from_url(zca_entry.get("url") or zca_entry.get("serverUrl"))
                    details_parts.append("MCP server подключен ('zero-copy-agent')")
                existing = list(servers.keys())
                details_parts.append(f"Активные MCP: {', '.join(existing) if existing else 'нет'}")
            except Exception:
                details_parts.append("Не удалось прочитать mcp_config.json")

        active = self.is_process_active(active_processes)
        if active:
            installed = True
            details_parts.append("Процесс активен")

        return DetectedIDE(
            id=self.ide_id,
            name=self.display_name,
            installed=installed,
            configured=configured,
            active=active,
            config_path=str(mcp_config) if (mcp_config.exists() or installed) else None,
            details="; ".join(details_parts) if details_parts else ("Найдена директория .gemini" if installed else "Не обнаружено"),
            configured_port=configured_port,
            endpoints={
                "mcp": f"http://127.0.0.1:{port}/mcp",
                "openai": f"http://127.0.0.1:{port}/v1",
            },
        )


class LegacySetupDetector(BaseIDEDetector):
    """Adapter bridging existing read-only detect_* probes from core.ide_setup into the discovery registry."""

    def __init__(
        self,
        ide_id: str,
        display_name: str,
        probe_fn: Callable[[], Dict[str, Any]],
        process_hints: Tuple[str, ...] = (),
        transport: str = "sse",
    ) -> None:
        self.ide_id = ide_id
        self.display_name = display_name
        self._probe_fn = probe_fn
        self.process_hints = process_hints
        self._transport = transport

    def detect(self, active_processes: set[str], port: int) -> DetectedIDE:
        info = self._probe_fn() or {}
        installed = bool(info.get("installed", False))
        configured = bool(info.get("configured", False))
        active = self.is_process_active(active_processes)
        if active:
            installed = True
        cfg_path = info.get("mcp_config") or info.get("path")
        details = str(info.get("details") or "")
        if active and "активен" not in details.lower():
            details = f"{details}; Процесс активен".strip("; ")

        endpoints = {"openai": f"http://127.0.0.1:{port}/v1"}
        if self._transport == "mcp":
            endpoints["mcp"] = f"http://127.0.0.1:{port}/mcp"
        else:
            endpoints["sse"] = f"http://127.0.0.1:{port}/sse"

        return DetectedIDE(
            id=self.ide_id,
            name=str(info.get("name") or self.display_name),
            installed=installed,
            configured=configured,
            active=active,
            config_path=str(cfg_path) if cfg_path else None,
            details=details or ("Установлена" if installed else "Не обнаружено"),
            endpoints=endpoints,
        )


class IDEDiscoveryRegistry:
    """Extensible registry of IDE detectors with policy-aware auto-connect evaluation."""

    def __init__(self) -> None:
        self._detectors: Dict[str, BaseIDEDetector] = {}

    def register(self, detector: BaseIDEDetector) -> None:
        key = str(getattr(detector, "ide_id", "") or "").strip().lower()
        if not key:
            raise ValueError("Detector must define non-empty ide_id")
        self._detectors[key] = detector

    def unregister(self, ide_id: str) -> bool:
        return self._detectors.pop(str(ide_id or "").strip().lower(), None) is not None

    def list_detectors(self) -> List[str]:
        return list(self._detectors.keys())

    def discover_all(
        self,
        cfg: Optional[AppConfig] = None,
        *,
        check_processes: bool = True,
        port: Optional[int] = None,
    ) -> Dict[str, Any]:
        target_cfg = cfg if cfg is not None else global_config
        active_port = int(port or getattr(getattr(target_cfg, "server", None), "port", 8000) or 8000)
        ide_cfg = getattr(target_cfg, "ide_integrations", None)
        policy = normalize_ide_auto_connect_policy(getattr(ide_cfg, "auto_connect_policy", "allowed_only"))
        enabled_map = dict(getattr(ide_cfg, "enabled_ides", None) or {"antigravity": True})
        ag_enabled = is_ide_enabled("antigravity", target_cfg)

        active_procs = list_active_process_names() if check_processes else set()
        results: List[Dict[str, Any]] = []
        active_ides: List[str] = []
        auto_candidates: List[str] = []

        for ide_id, detector in self._detectors.items():
            try:
                item = detector.detect(active_procs, active_port)
            except Exception as exc:
                logger.debug(f"[IDEDiscovery] Detector '{ide_id}' note: {exc}")
                item = DetectedIDE(
                    id=ide_id,
                    name=getattr(detector, "display_name", ide_id),
                    installed=False,
                    configured=False,
                    active=False,
                    status="not_found",
                    details=f"Ошибка сканирования: {exc}",
                )

            user_enabled = is_ide_enabled(ide_id, target_cfg)
            item.enabled_by_user = user_enabled

            if policy == "manual":
                auto_allowed = False
            elif policy == "allowed_only":
                explicit_allow = enabled_map.get(ide_id) is True if ide_id != "antigravity" else ag_enabled
                auto_allowed = bool(user_enabled and explicit_allow and (item.installed or item.active))
            else:  # auto_discover
                auto_allowed = bool(user_enabled and (item.installed or item.active))
            item.auto_connect_allowed = auto_allowed

            if not user_enabled:
                item.status = "disabled_by_user"
                item.details = "Отключено пользователем"
            elif item.active and item.configured:
                item.status = "active_connected"
            elif item.configured:
                item.status = "connected"
            elif item.active:
                item.status = "active_unconfigured"
            elif item.installed:
                item.status = "installed"
            else:
                item.status = "not_found"

            if item.active:
                active_ides.append(item.id)
            if item.auto_connect_allowed:
                auto_candidates.append(item.id)
            results.append(item.to_dict())

        return {
            "ok": True,
            "policy": policy,
            "antigravity_enabled": ag_enabled,
            "active_port": active_port,
            "ides": results,
            "active_ides": active_ides,
            "auto_connect_candidates": auto_candidates,
        }


def build_default_ide_discovery_registry() -> IDEDiscoveryRegistry:
    """Builds the default registry starting with Antigravity plus pluggable adapters for other IDEs."""
    from core import ide_setup

    reg = IDEDiscoveryRegistry()
    reg.register(AntigravityDetector())
    reg.register(
        LegacySetupDetector(
            "vscode",
            "Visual Studio Code (Continue)",
            ide_setup.detect_vscode,
            process_hints=("code.exe", "code-insiders"),
            transport="openai",
        )
    )
    reg.register(
        LegacySetupDetector(
            "cursor",
            "Cursor IDE",
            ide_setup.detect_cursor,
            process_hints=("cursor",),
            transport="sse",
        )
    )
    reg.register(
        LegacySetupDetector(
            "windsurf",
            "Windsurf (Codeium)",
            ide_setup.detect_windsurf,
            process_hints=("windsurf",),
            transport="sse",
        )
    )
    reg.register(
        LegacySetupDetector(
            "claude",
            "Claude Desktop / Code",
            ide_setup.detect_claude,
            process_hints=("claude",),
            transport="sse",
        )
    )
    reg.register(
        LegacySetupDetector(
            "jetbrains",
            "JetBrains IDEs",
            ide_setup.detect_jetbrains,
            process_hints=("pycharm", "idea", "webstorm", "goland", "rider", "clion"),
            transport="openai",
        )
    )
    return reg


ide_discovery_registry = build_default_ide_discovery_registry()
