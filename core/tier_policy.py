"""
Multi-tier model routing matrix (Tier 0-6) and deprecation/allowlist enforcement.
Reads tier_policy.yaml with safe built-in defaults for frozen/isolated runs.
"""
from __future__ import annotations

import copy
import logging
import sys
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Dict, List, Optional

import yaml

from core.config import (
    BLOCKED_PAID_MODELS,
    SecurityPolicyError,
    get_runtime_cwd,
    is_model_blocked,
    normalize_model_id,
)

logger = logging.getLogger("zcao.tier_policy")

DEFAULT_TIER_POLICY: Dict[str, Any] = {
    "version": 1.4,
    "blocked_paid_models": sorted(BLOCKED_PAID_MODELS),
    "deprecated_models": {
        "gemini-4-argon": {
            "sunset_date": "2026-12-15",
            "redirect_target": "gemini-4-carbon",
            "replacement": "gemini-4-neon",
            "note": "Выводится из Google AI Studio 2026-12-15 с автоперенаправлением на платный gemini-4-carbon.",
        }
    },
    "tiers": {
        0: {
            "name": "dispatch_visual_qc",
            "models": ["gemini-decision-1", "gemini-3.8-flash"],
            "channel": "aistudio-web",
            "fallback_channel": "gemini",
            "thinking_level": "Low",
            "structured_output": False,
            "min_output_length": 65536,
            "timeout_s": 30,
        },
        1: {
            "name": "architecture_3d_complex",
            "models": ["gemini-4-neon", "gemini-4-argon"],
            "channel": "aistudio-web",
            "fallback_channel": "gemini",
            "thinking_level": "High",
            "structured_output": False,
            "min_output_length": 65536,
            "fallback_tiers": [2],
            "timeout_s": 180,
        },
        2: {
            "name": "medium_code_ui_fixes",
            "models": ["gemini-4-hydrogen", "gemma-4-31b-it", "gemini-3.1-pro-preview"],
            "channel": "aistudio-web",
            "fallback_channel": "gemini",
            "thinking_level": "Medium",
            "structured_output": False,
            "min_output_length": 65536,
            "fallback_tiers": [3],
            "timeout_s": 120,
        },
        3: {
            "name": "planner_json",
            "models": ["gemini-3.8-flash", "gemma-4-26b-a4b-it"],
            "channel": "aistudio-web",
            "fallback_channel": "gemini",
            "thinking_level": "Low",
            "structured_output": True,
            "min_output_length": 65536,
            "fallback_tiers": [2],
            "timeout_s": 90,
        },
        4: {
            "name": "routine_offline",
            "models": ["gemini-3.5-flash-lite", "gemini-3.1-flash-lite", "ollama/qwen2.5-coder:14b"],
            "channel": "aistudio-web",
            "fallback_channel": "ollama",
            "thinking_level": "Low",
            "structured_output": False,
            "min_output_length": 65536,
            "fallback_tiers": [3, 2],
            "timeout_s": 60,
        },
        5: {
            "name": "asset_generation",
            "models": ["gemini-nano-banana-2.1", "lyria-3.5", "lyria-3-clip-preview"],
            "image_models": ["gemini-nano-banana-2.1"],
            "audio_models": ["lyria-3.5", "lyria-3-clip-preview"],
            "channel": "aistudio-web",
            "fallback_channel": "placeholder",
            "thinking_level": "Low",
            "structured_output": False,
            "min_output_length": 65536,
            "explicit_only": True,
            "timeout_s": 120,
        },
        6: {
            "name": "deep_research",
            "models": ["deep-research-preview-04-2026"],
            "channel": "aistudio-web",
            "fallback_channel": "gemini",
            "thinking_level": "High",
            "structured_output": False,
            "min_output_length": 65536,
            "explicit_only": True,
            "timeout_s": 600,
        },
    },
}

GEMINI_CHAT_COMPATIBLE_MODELS = (
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-3.8-flash",
    "gemini-3.1-pro-preview",
)


@dataclass
class TierRouteDecision:
    tier: int
    model: str
    channel: str
    thinking_level: Optional[str] = None
    structured_output: bool = False
    min_output_length: int = 65536
    timeout_s: float = 120.0
    fallback_models: List[str] = field(default_factory=list)
    fallback_channel: str = "gemini"
    deprecated_used: bool = False


class TierPolicyManager:
    """Loads tier_policy.yaml and resolves Tier 0-6 routing decisions safely."""

    def __init__(self, policy_path: Optional[Path] = None) -> None:
        self._explicit_path = policy_path
        self._data: Dict[str, Any] = self._load_policy_data()

    def _find_policy_path(self) -> Optional[Path]:
        if self._explicit_path and self._explicit_path.is_file():
            return self._explicit_path
        candidates = [
            Path.cwd() / "tier_policy.yaml",
            get_runtime_cwd() / "tier_policy.yaml",
        ]
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            candidates.append(Path(meipass) / "tier_policy.yaml")
        for p in candidates:
            if p.is_file():
                return p
        return None

    def _load_policy_data(self) -> Dict[str, Any]:
        data = copy.deepcopy(DEFAULT_TIER_POLICY)
        path = self._find_policy_path()
        if path:
            try:
                loaded = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
                if isinstance(loaded, dict):
                    if isinstance(loaded.get("deprecated_models"), dict):
                        data["deprecated_models"] = loaded["deprecated_models"]
                    if isinstance(loaded.get("tiers"), dict):
                        norm_tiers: Dict[int, Dict[str, Any]] = {}
                        for k, v in loaded["tiers"].items():
                            try:
                                norm_tiers[int(k)] = dict(v or {})
                            except Exception:
                                continue
                        if norm_tiers:
                            data["tiers"] = norm_tiers
                    if isinstance(loaded.get("blocked_paid_models"), list):
                        data["blocked_paid_models"] = list(loaded["blocked_paid_models"])
            except Exception as exc:
                logger.warning(f"[TierPolicy] Failed to parse {path}: {exc}; using built-in defaults.")
        return data

    def reload(self) -> None:
        self._data = self._load_policy_data()

    def is_deprecated_expired(self, model_id: Optional[str], today: Optional[date] = None) -> bool:
        norm = normalize_model_id(model_id)
        if not norm:
            return False
        dep_map = dict(self._data.get("deprecated_models") or {})
        try:
            from core.model_catalog import get_catalog_deprecated_map
            for k, v in get_catalog_deprecated_map().items():
                dep_map.setdefault(k, v)
        except Exception:
            pass
        meta = dep_map.get(norm)
        if not isinstance(meta, dict):
            return False
        raw_sunset = str(meta.get("sunset_date") or "").strip()
        if not raw_sunset:
            return False
        try:
            sunset = date.fromisoformat(raw_sunset)
        except Exception:
            return False
        cur = today or date.today()
        return cur >= sunset

    def is_deprecated_model(self, model_id: Optional[str]) -> bool:
        norm = normalize_model_id(model_id)
        dep_map = dict(self._data.get("deprecated_models") or {})
        try:
            from core.model_catalog import get_catalog_deprecated_map
            for k, v in get_catalog_deprecated_map().items():
                dep_map.setdefault(k, v)
        except Exception:
            pass
        return norm in dep_map

    def _is_model_permitted(
        self,
        model_id: str,
        execution_profile: str = "web_only",
        today: Optional[date] = None,
    ) -> bool:
        from core.drivers.ollama import is_embedding_model
        if is_embedding_model(model_id):
            return False
        if is_model_blocked(model_id):
            return False
        try:
            from core.model_catalog import is_model_blocked_dynamic
            if is_model_blocked_dynamic(model_id):
                return False
        except Exception:
            pass
        if self.is_deprecated_expired(model_id, today=today):
            return False
        prof = str(execution_profile or "web_only").strip().lower()
        is_ol = model_id.strip().lower().startswith("ollama/")
        if prof == "web_only" and is_ol:
            return False
        if prof == "local_only" and not is_ol:
            return False
        return True

    def get_allowed_models(self, today: Optional[date] = None, execution_profile: str = "web_only") -> List[str]:
        out: List[str] = []
        tiers = self._data.get("tiers") or {}
        for tid in sorted(tiers.keys()):
            for m in tiers[tid].get("models") or []:
                if self._is_model_permitted(m, execution_profile=execution_profile, today=today) and m not in out:
                    out.append(m)
        out.sort(key=lambda m: 1 if self.is_deprecated_model(m) else 0)
        return out

    def find_tier_for_model(self, model_id: str) -> Optional[int]:
        norm = normalize_model_id(model_id)
        for tid, cfg in (self._data.get("tiers") or {}).items():
            for m in cfg.get("models") or []:
                if normalize_model_id(m) == norm or m.strip().lower() == model_id.strip().lower():
                    return int(tid)
        try:
            from core.model_catalog import get_model_metadata
            meta = get_model_metadata(norm)
            if isinstance(meta, dict) and meta.get("tier") is not None:
                return int(meta["tier"])
        except Exception:
            pass
        return None

    def get_fallback_models(
        self,
        model_id: str,
        execution_profile: str = "web_only",
        today: Optional[date] = None,
    ) -> List[str]:
        norm_req = normalize_model_id(model_id)
        tid = self.find_tier_for_model(model_id)
        if tid is None:
            tid = 2
        tiers = self._data.get("tiers") or {}
        cfg = tiers.get(tid) or {}
        ordered_tiers = [tid] + [int(t) for t in (cfg.get("fallback_tiers") or [])]

        out: List[str] = []
        for t in ordered_tiers:
            t_cfg = tiers.get(t) or {}
            for m in t_cfg.get("models") or []:
                if normalize_model_id(m) == norm_req:
                    continue
                if self._is_model_permitted(m, execution_profile=execution_profile, today=today) and m not in out:
                    out.append(m)
        out.sort(key=lambda m: 1 if self.is_deprecated_model(m) else 0)
        return out

    def classify_tier(
        self,
        task: str = "",
        task_class: Optional[str] = None,
        stage: Optional[str] = None,
    ) -> int:
        st = str(stage or "").strip().lower()
        if st in ("dispatch", "visual_qc", "tier0"):
            return 0
        if st in ("decompose", "project_contract", "traceback", "architect_review"):
            return 3

        tc = str(task_class or "").strip().lower()
        if tc == "research":
            return 6
        if tc in ("creative_complex", "architecture"):
            return 1
        if tc == "routine":
            return 4

        from core.orchestrator import classify_task_class
        inferred = classify_task_class(task, None)
        if inferred in ("creative_complex", "architecture"):
            return 1
        if inferred == "routine":
            return 4
        return 2

    def resolve_tier(
        self,
        tier: int,
        execution_profile: str = "web_only",
        aistudio_available: bool = True,
        today: Optional[date] = None,
        allow_explicit_research: bool = False,
        allow_explicit_assets: bool = False,
        auto_health_rank: bool = False,
    ) -> TierRouteDecision:
        prof = str(execution_profile or "web_only").strip().lower()
        tid = int(tier)
        tiers = self._data.get("tiers") or {}
        if tid not in tiers:
            tid = 2
        cfg = tiers[tid]

        if cfg.get("explicit_only"):
            if tid == 5 and not allow_explicit_assets:
                raise ValueError("Tier 5 (asset_generation) требует явного флага needs_assets=True.")
            if tid == 6 and not allow_explicit_research:
                raise ValueError(f"Tier {tid} ({cfg.get('name')}) требует явного флага research.")

        if prof == "local_only":
            ol_models = [
                m for m in (tiers.get(4, {}).get("models") or [])
                if m.startswith("ollama/") and self._is_model_permitted(m, prof, today=today)
            ]
            if not ol_models:
                raise SecurityPolicyError("В профиле local_only нет доступных моделей.")
            return TierRouteDecision(
                tier=4,
                model=ol_models[0],
                channel="ollama",
                thinking_level=None,
                structured_output=bool(cfg.get("structured_output", False)),
                min_output_length=int(cfg.get("min_output_length", 65536)),
                timeout_s=float(cfg.get("timeout_s", 60.0)),
                fallback_models=ol_models[1:],
                fallback_channel="ollama",
            )

        candidate_tiers = [tid] + [int(t) for t in (cfg.get("fallback_tiers") or [])]
        raw_candidates: List[str] = []
        for t in candidate_tiers:
            t_cfg = tiers.get(t) or {}
            for m in t_cfg.get("models") or []:
                if self._is_model_permitted(m, prof, today=today) and m not in raw_candidates:
                    raw_candidates.append(m)

        if not raw_candidates:
            raise SecurityPolicyError(f"Не найдено разрешённых моделей для Tier {tid} и профиля '{prof}'.")

        raw_candidates.sort(key=lambda m: 1 if self.is_deprecated_model(m) else 0)

        eff_channel = str(cfg.get("channel") or "aistudio-web")
        fb_channel = str(cfg.get("fallback_channel") or "gemini")

        if not aistudio_available and eff_channel == "aistudio-web":
            # Fail over cleanly to second web tab (gemini.google.com) without dropping below Tier 2 for Tier 1
            if tid == 4 and prof in ("web_local", "hybrid", "api_mixed") and any(m.startswith("ollama/") for m in raw_candidates):
                ol_pick = next(m for m in raw_candidates if m.startswith("ollama/"))
                return TierRouteDecision(
                    tier=tid,
                    model=ol_pick,
                    channel="ollama",
                    thinking_level=None,
                    structured_output=bool(cfg.get("structured_output", False)),
                    min_output_length=int(cfg.get("min_output_length", 65536)),
                    timeout_s=float(cfg.get("timeout_s", 60.0)),
                    fallback_models=[],
                    fallback_channel="ollama",
                )
            eff_channel = "gemini"
            compat = [
                m for m in raw_candidates
                if normalize_model_id(m) in GEMINI_CHAT_COMPATIBLE_MODELS
            ]
            if not compat:
                compat = [m for m in ("gemini-4-neon", "gemini-4-hydrogen") if self._is_model_permitted(m, prof, today=today)]
            raw_candidates = compat

        chosen = raw_candidates[0]
        if auto_health_rank and len(raw_candidates) > 1:
            try:
                from core.mesh import mesh
                rank_channel = "ollama" if (chosen.startswith("ollama/")) else eff_channel
                ranked = mesh.rank_candidates_by_health(raw_candidates, channel=rank_channel)
                if ranked:
                    ranked.sort(key=lambda m: 1 if self.is_deprecated_model(m) else 0)
                    raw_candidates = ranked
                    chosen = raw_candidates[0]
            except Exception:
                pass
        return TierRouteDecision(
            tier=tid,
            model=chosen,
            channel="ollama" if chosen.startswith("ollama/") else eff_channel,
            thinking_level=cfg.get("thinking_level"),
            structured_output=bool(cfg.get("structured_output", False)),
            min_output_length=int(cfg.get("min_output_length", 65536)),
            timeout_s=float(cfg.get("timeout_s", 120.0)),
            fallback_models=raw_candidates[1:],
            fallback_channel=fb_channel,
            deprecated_used=self.is_deprecated_model(chosen),
        )


tier_policy = TierPolicyManager()
