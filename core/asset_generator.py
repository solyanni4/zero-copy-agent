"""
Tier 5 Optional Media Asset Generator (gemini-nano-banana-2.1, lyria-3.5 / lyria-3-clip-preview).
Activates strictly when needs_assets=True (never for small SVG/CSS UI icons or ordinary CRUD apps),
writes outputs under assets/ before code generation, and injects exact paths into project_contract
with graceful placeholder/fallback handling on quota or access errors.
"""
from __future__ import annotations

import logging
import shutil
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable, List, Optional, Tuple

logger = logging.getLogger("zcao.tier5_assets")

IMAGE_ASSET_MODELS: Tuple[str, ...] = ("gemini-nano-banana-2.1",)
AUDIO_ASSET_MODELS: Tuple[str, ...] = ("lyria-3.5", "lyria-3-clip-preview")

CRUD_OR_UI_ICON_MARKERS: Tuple[str, ...] = (
    "crud",
    "ui icon",
    "ui-иконк",
    "иконк",
    "favicon",
    "svg icon",
    "админк",
    "таблиц",
    "todo list",
    "форма входа",
    "rest api",
)

RICH_MEDIA_MARKERS: Tuple[str, ...] = (
    "игр",
    "game",
    "3d",
    "three.js",
    "webgl",
    "витрин",
    "showcase",
    "сцен",
    "спрайт",
    "sprite",
    "текстур",
    "texture",
    "саундтрек",
    "audio",
    "звук",
    "иллюстрац",
)


@dataclass
class AssetSpec:
    name: str
    kind: str  # "image" | "audio"
    prompt: str
    rel_path: str


@dataclass
class GeneratedAsset:
    name: str
    rel_path: str
    kind: str
    model: str
    status: str  # "generated" | "placeholder_fallback"
    warning: Optional[str] = None


def _normalize_asset_rel_path(raw_path: str, name: str, kind: str) -> str:
    clean = str(raw_path or "").replace("\\", "/").strip().lstrip("/")
    parts = [p for p in clean.split("/") if p and p not in (".", "..")]
    if parts and parts[0].lower() == "assets":
        parts = parts[1:]
    if not parts:
        ext = ".mp3" if kind == "audio" else ".png"
        safe_name = "".join(ch if ch.isalnum() or ch in ("-", "_") else "_" for ch in (name or "asset")).strip("_") or "asset"
        parts = [f"{safe_name}{ext}"]
    return "assets/" + "/".join(parts)


def should_activate_tier5(
    task: str,
    needs_assets: Optional[bool] = None,
    domain_type: Optional[str] = None,
) -> Tuple[bool, str]:
    """Enforces strict activation rules for Tier 5 asset generation."""
    if needs_assets is not True:
        return False, "needs_assets_false"

    low = str(task or "").lower()
    has_crud_or_icon = any(m in low for m in CRUD_OR_UI_ICON_MARKERS)
    has_rich_media = any(m in low for m in RICH_MEDIA_MARKERS) or (domain_type in ("3d_graphics", "game_sim"))
    if has_crud_or_icon and not has_rich_media:
        return False, "blocked_for_ui_icons_or_crud"
    return True, "ok"


class Tier5AssetGenerator:
    """Generates image/audio media assets under assets/ without crashing build pipelines."""

    IMAGE_MODELS = IMAGE_ASSET_MODELS
    AUDIO_MODELS = AUDIO_ASSET_MODELS

    def _pick_model(self, kind: str, mesh_obj: Any = None) -> Optional[str]:
        candidates = self.AUDIO_MODELS if str(kind).lower() == "audio" else self.IMAGE_MODELS
        for m in candidates:
            if mesh_obj is not None and hasattr(mesh_obj, "is_model_available"):
                try:
                    if not mesh_obj.is_model_available(m):
                        continue
                except Exception:
                    pass
            return m
        return None

    async def generate_assets(
        self,
        workspace: Path,
        specs: List[AssetSpec],
        *,
        needs_assets: bool,
        task: str = "",
        domain_type: Optional[str] = None,
        executor: Optional[Callable[[AssetSpec, str], Awaitable[Any]]] = None,
        mesh_obj: Any = None,
    ) -> List[GeneratedAsset]:
        ok, reason = should_activate_tier5(task, needs_assets=needs_assets, domain_type=domain_type)
        if not ok:
            logger.info(f"[Tier5Assets] Skipped asset generation ({reason})")
            return []

        if not specs:
            return []

        ws = workspace.resolve()
        (ws / "assets").mkdir(parents=True, exist_ok=True)

        channel_blocked_reason: Optional[str] = None
        if mesh_obj is not None and hasattr(mesh_obj, "is_channel_in_cooldown"):
            try:
                in_cd, cd_reason = mesh_obj.is_channel_in_cooldown("aistudio-web")
                if in_cd:
                    channel_blocked_reason = f"aistudio-web cooldown: {cd_reason or 'rate_limit'}"
            except Exception:
                pass

        results: List[GeneratedAsset] = []
        for spec in specs:
            kind = "audio" if str(spec.kind).strip().lower() == "audio" else "image"
            safe_rel = _normalize_asset_rel_path(spec.rel_path, spec.name, kind)
            target_path = (ws / safe_rel).resolve()
            if not str(target_path).startswith(str((ws / "assets").resolve())):
                logger.warning(f"[Tier5Assets] Unsafe asset path '{spec.rel_path}' rejected")
                results.append(
                    GeneratedAsset(
                        name=spec.name,
                        rel_path=safe_rel,
                        kind=kind,
                        model="placeholder",
                        status="placeholder_fallback",
                        warning="unsafe_asset_path",
                    )
                )
                continue

            chosen_model = self._pick_model(kind, mesh_obj=mesh_obj)
            if channel_blocked_reason or not chosen_model or executor is None:
                warn_msg = channel_blocked_reason or (
                    f"Модель для '{kind}' недоступна" if not chosen_model else "Asset executor не задан"
                )
                logger.warning(f"[Tier5Assets] Fallback placeholder for '{safe_rel}': {warn_msg}")
                results.append(
                    GeneratedAsset(
                        name=spec.name,
                        rel_path=safe_rel,
                        kind=kind,
                        model=chosen_model or "placeholder",
                        status="placeholder_fallback",
                        warning=warn_msg,
                    )
                )
                continue

            try:
                payload = await executor(spec, chosen_model)
                target_path.parent.mkdir(parents=True, exist_ok=True)
                if isinstance(payload, (bytes, bytearray)) and len(payload) > 0:
                    target_path.write_bytes(bytes(payload))
                elif isinstance(payload, Path) and payload.is_file():
                    if payload.resolve() != target_path:
                        shutil.copy2(payload, target_path)
                else:
                    raise RuntimeError("Asset generator returned empty payload")

                results.append(
                    GeneratedAsset(
                        name=spec.name,
                        rel_path=safe_rel,
                        kind=kind,
                        model=chosen_model,
                        status="generated",
                    )
                )
            except Exception as exc:
                logger.warning(f"[Tier5Assets] Asset '{safe_rel}' failed on '{chosen_model}', using placeholder: {exc}")
                results.append(
                    GeneratedAsset(
                        name=spec.name,
                        rel_path=safe_rel,
                        kind=kind,
                        model=chosen_model,
                        status="placeholder_fallback",
                        warning=str(exc),
                    )
                )

        return results

    @staticmethod
    def format_assets_contract_section(assets: List[GeneratedAsset]) -> str:
        if not assets:
            return ""
        lines = ["GENERATED ASSETS (assets/):"]
        for a in assets:
            if a.status == "generated":
                lines.append(f"- {a.rel_path} ({a.kind}, model={a.model}) [generated]")
            else:
                lines.append(f"- {a.rel_path} ({a.kind}) [placeholder/fallback: {a.warning or 'unavailable'}]")
        return "\n".join(lines)


tier5_asset_generator = Tier5AssetGenerator()
