"""
Adaptive Multi-Stage Pre-Tier 0 Router & Semantic Embedding Classifier (ZCA v1.4.0).

Pipeline stages:
1. HeuristicPreTier0 (<1ms, 0 network calls; always active even in web_only)
2. SemanticEmbeddingRouter (optional, active ONLY when local Ollama is allowed and embedding model is installed)
3. LocalMicroLLMRouter (optional, active ONLY when local Ollama is allowed and a tiny classifier model is installed)
4. Cloud Tier 0 fallback (caller delegates to gemini-decision-1 / gemini-3.8-flash when local confidence is low)

Includes uncertainty-laundering protection (`cheap-first` to Tier 2/3 with automatic escalation to Tier 1 on gate failure)
so ambiguous or verifiable routine/bugfix tasks do not unnecessarily burn Tier 1 quotas.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple

logger = logging.getLogger("zcao.adaptive_router")

LOCAL_CLASSIFIER_CANDIDATES: Tuple[str, ...] = (
    "gemma3:1b",
    "gemma-4-e2b",
    "qwen2.5:0.5b",
    "qwen2.5:1.5b",
    "qwen2.5-coder:1.5b",
    "qwen2.5-coder:3b",
)


@dataclass
class PreTier0Decision:
    """Result of Pre-Tier 0 local/adaptive request evaluation."""

    task_class: str
    target_tier: int
    confidence: float
    needs_assets: bool
    decided_by: str  # "heuristic" | "semantic-embed" | "local-router" | "cloud-tier0"
    reason: str
    cheap_first: bool = False
    escalation_tier: Optional[int] = None
    latency_ms: float = 0.0
    scores: Dict[str, float] = field(default_factory=dict)
    timestamp: float = field(default_factory=time.time)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "task_class": self.task_class,
            "target_tier": int(self.target_tier),
            "confidence": round(float(self.confidence), 3),
            "needs_assets": bool(self.needs_assets),
            "decided_by": self.decided_by,
            "reason": self.reason,
            "cheap_first": bool(self.cheap_first),
            "escalation_tier": self.escalation_tier,
            "latency_ms": round(float(self.latency_ms), 2),
            "scores": dict(self.scores),
            "timestamp": self.timestamp,
        }


def cosine_similarity(vec_a: List[float], vec_b: List[float]) -> float:
    """Computes cosine similarity in pure Python without external numerical dependencies."""
    if not vec_a or not vec_b or len(vec_a) != len(vec_b):
        return 0.0
    dot = 0.0
    norm_a = 0.0
    norm_b = 0.0
    for a, b in zip(vec_a, vec_b):
        fa = float(a)
        fb = float(b)
        dot += fa * fb
        norm_a += fa * fa
        norm_b += fb * fb
    if norm_a <= 0.0 or norm_b <= 0.0:
        return 0.0
    return dot / (math.sqrt(norm_a) * math.sqrt(norm_b))


_RESEARCH_MARKERS = (
    "deep research",
    "глубокий анализ",
    "исследование рынка",
    "сравнительный отчёт",
    "deep-research",
    "systematic review",
    "whitepaper",
)

_CREATIVE_3D_MARKERS = (
    "three.js",
    "webgl",
    "glsl",
    "shader",
    "шейдер",
    "3d",
    "3д",
    "аквариум",
    "aquarium",
    "физик",
    "physics engine",
    "raymarching",
    "raycast",
    "blender",
    "интерактивная сцена",
    "game loop",
    "canvas animation",
    "симуляц",
)

_ARCH_MARKERS = (
    "архитектур",
    "architecture",
    "спроектируй",
    "refactor",
    "рефакторинг",
    "микросервис",
    "microservice",
    "state machine",
    "distributed",
    "многомодульн",
    "pipeline",
    "оркестратор",
)

_ASSET_VISUAL_AUDIO_MARKERS = (
    "3d",
    "three.js",
    "webgl",
    "аквариум",
    "aquarium",
    "игр",
    "game",
    "текстур",
    "texture",
    "спрайт",
    "sprite",
    "витрин",
    "звуков",
    "sound effect",
    "sfx",
    "audio loop",
    "музык",
    "иллюстрац",
    "illustration",
)

_UI_ICON_CRUD_EXCLUSIONS = (
    "crud",
    "иконк",
    "icon",
    "svg icon",
    "таблиц",
    "admin panel",
    "админк",
    "кнопк",
)

_TRACEBACK_JSON_MARKERS = (
    "traceback (most recent call last)",
    "syntaxerror",
    "typeerror:",
    "attributeerror:",
    "modulenotfounderror",
    "importerror",
    "assertionerror",
    "json schema",
    "json-схем",
    "строго json",
    "project_contract",
    "decompose",
    "декомпозиц",
    "распиши контракт",
    "http 429",
    "http 500",
    "console.error",
    "stacktrace",
    "стектрейс",
)

_ROUTINE_MARKERS = (
    "pydantic",
    "dto",
    "dataclass",
    "docstring",
    "readme",
    "typo",
    "опечатк",
    "комментар",
    "юнит-тест",
    "unit test",
    "pytest",
    "config",
    "конфиг",
    "шаблон",
    "boilerplate",
    "одностроч",
    "переименуй",
    "rename",
    "форматирован",
    "getter",
    "setter",
    "поправь цвет",
)

_UI_MEDIUM_MARKERS = (
    "ui",
    "интерфейс",
    "дашборд",
    "dashboard",
    "кнопк",
    "модал",
    "modal",
    "вкладк",
    "форма",
    "tailwind",
    "css",
    "html",
    "endpoint",
    "эндпоинт",
    "api route",
    "fastapi",
    "crud",
)

_VERIFIABLE_MARKERS = (
    "pytest",
    "test",
    "тест",
    "linter",
    "eslint",
    "node --check",
    "hard gate",
    "runtime gate",
    "синтакс",
    "typecheck",
    "mypy",
)

_FILE_MENTION_RE = re.compile(
    r"(?:^|[\s`'\"(])([A-Za-z0-9_./-]+\.(?:py|js|mjs|ts|tsx|jsx|html|css|json|yaml|yml))\b"
)


class HeuristicPreTier0:
    """Fast deterministic feature detector (~0.2ms, zero network calls)."""

    @staticmethod
    def extract_features(prompt: str) -> Dict[str, Any]:
        text = str(prompt or "").strip()
        low = text.lower()
        file_mentions = sorted(set(_FILE_MENTION_RE.findall(text)))
        has_traceback = any(m in low for m in _TRACEBACK_JSON_MARKERS)
        has_3d = any(m in low for m in _CREATIVE_3D_MARKERS)
        has_arch = any(m in low for m in _ARCH_MARKERS)
        has_research = any(m in low for m in _RESEARCH_MARKERS)
        has_routine = any(m in low for m in _ROUTINE_MARKERS)
        has_ui_medium = any(m in low for m in _UI_MEDIUM_MARKERS)
        has_verifiable = any(m in low for m in _VERIFIABLE_MARKERS)
        wants_json = ("json" in low) and any(k in low for k in ("schema", "схем", "строго", "format", "парс", "contract"))
        has_asset_cues = any(m in low for m in _ASSET_VISUAL_AUDIO_MARKERS)
        only_icon_or_crud = any(m in low for m in _UI_ICON_CRUD_EXCLUSIONS) and not has_3d and not ("игр" in low or "game" in low)
        return {
            "chars": len(text),
            "words": len(text.split()),
            "file_count": len(file_mentions),
            "files": file_mentions,
            "has_traceback": has_traceback,
            "has_3d": has_3d,
            "has_arch": has_arch,
            "has_research": has_research,
            "has_routine": has_routine,
            "has_ui_medium": has_ui_medium,
            "has_verifiable": has_verifiable,
            "wants_json": wants_json,
            "needs_assets": bool(has_asset_cues and not only_icon_or_crud),
        }

    def classify(
        self,
        prompt: str,
        *,
        execution_profile: str = "web_only",
        explicit_task_class: Optional[str] = None,
    ) -> PreTier0Decision:
        t0 = time.perf_counter()
        feat = self.extract_features(prompt)
        prof = str(execution_profile or "web_only").strip().lower()
        exp_tc = str(explicit_task_class or "").strip().lower()
        routine_tier = 2 if prof == "web_only" else 4

        if exp_tc == "research" or feat["has_research"]:
            return PreTier0Decision(
                task_class="research",
                target_tier=6,
                confidence=0.92,
                needs_assets=False,
                decided_by="heuristic",
                reason="Обнаружен запрос на глубокое исследование (Tier 6).",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if exp_tc in ("creative_complex", "architecture") or feat["has_3d"]:
            tc = exp_tc if exp_tc in ("creative_complex", "architecture") else "creative_complex"
            return PreTier0Decision(
                task_class=tc,
                target_tier=1,
                confidence=0.90 if feat["has_3d"] or exp_tc else 0.85,
                needs_assets=feat["needs_assets"],
                decided_by="heuristic",
                reason="Сложная 3D/WebGL/физическая или архитектурная задача -> Tier 1.",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if feat["has_arch"] and (feat["file_count"] >= 3 or feat["words"] >= 20):
            return PreTier0Decision(
                task_class="architecture",
                target_tier=1,
                confidence=0.86,
                needs_assets=feat["needs_assets"],
                decided_by="heuristic",
                reason="Многомодульная архитектурная задача -> Tier 1.",
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if feat["has_traceback"] or feat["wants_json"]:
            return PreTier0Decision(
                task_class="planner_json",
                target_tier=3,
                confidence=0.84,
                needs_assets=False,
                decided_by="heuristic",
                reason="Разбор стектрейса/логов или строгий JSON/контракт -> Tier 3 (cheap-first).",
                cheap_first=True,
                escalation_tier=1,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if exp_tc == "routine" or (
            feat["has_routine"]
            and not feat["has_arch"]
            and feat["file_count"] <= 2
            and feat["chars"] <= 1400
        ):
            return PreTier0Decision(
                task_class="routine",
                target_tier=routine_tier,
                confidence=0.88,
                needs_assets=False,
                decided_by="heuristic",
                reason=f"Рутинная/точечная задача (DTO, тест, правка) -> Tier {routine_tier} (cheap-first).",
                cheap_first=True,
                escalation_tier=2,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if feat["has_ui_medium"] or (1 <= feat["file_count"] <= 2 and feat["words"] >= 6):
            return PreTier0Decision(
                task_class="medium_code",
                target_tier=2,
                confidence=0.80,
                needs_assets=False,
                decided_by="heuristic",
                reason="Средняя UI/функциональная задача -> Tier 2 (cheap-first с эскалацией в Tier 1).",
                cheap_first=True,
                escalation_tier=1,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if feat["words"] < 6 and not (feat["file_count"] or feat["has_routine"] or feat["has_traceback"] or feat["wants_json"]):
            # Very short underspecified request: route cheap-first (never Tier 1) and allow clarification/Tier 0
            return PreTier0Decision(
                task_class="medium_code",
                target_tier=2,
                confidence=0.45,
                needs_assets=False,
                decided_by="heuristic",
                reason="Слишком короткий запрос (<6 слов): требуется уточнение/Tier 0 или cheap-first Tier 2.",
                cheap_first=True,
                escalation_tier=1,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        if feat["words"] <= 12 and feat["chars"] <= 220 and not feat["has_arch"] and (feat["has_routine"] or feat["file_count"] == 1):
            # Small concrete routine request -> never launder uncertainty into Tier 1
            return PreTier0Decision(
                task_class="routine",
                target_tier=routine_tier,
                confidence=0.79,
                needs_assets=False,
                decided_by="heuristic",
                reason=f"Короткий локальный запрос -> Tier {routine_tier} (защита от перекоса в Tier 1).",
                cheap_first=True,
                escalation_tier=2,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # Low-confidence ambiguous task: explicitly cheap-first (Tier 2 or Tier 3) with escalation_tier=1
        cheap_tier = 3 if feat["wants_json"] else 2
        conf = 0.62 if feat["has_verifiable"] else 0.52
        return PreTier0Decision(
            task_class="medium_code",
            target_tier=cheap_tier,
            confidence=conf,
            needs_assets=False,
            decided_by="heuristic",
            reason=(
                f"Неоднозначный запрос без явных признаков Tier 1 -> стратегия cheap-first (Tier {cheap_tier} -> Tier 1)."
            ),
            cheap_first=True,
            escalation_tier=1,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )


DEFAULT_SEMANTIC_CLUSTERS: Dict[str, Dict[str, Any]] = {
    "tier_1_architecture_3d": {
        "tier": 1,
        "task_class": "creative_complex",
        "text": (
            "Сложная 3D графика Three.js WebGL шейдеры GLSL интерактивная физическая симуляция игра "
            "многомодульная архитектура оркестрация распределённая система с нуля"
        ),
    },
    "tier_2_medium_ui": {
        "tier": 2,
        "task_class": "medium_code",
        "text": (
            "Веб интерфейс дашборд HTML CSS форма кнопка модальное окно REST API FastAPI эндпоинт "
            "исправление бага среднего модуля UI компонент"
        ),
    },
    "tier_3_decompose_logs": {
        "tier": 3,
        "task_class": "planner_json",
        "text": (
            "Декомпозиция спецификации project_contract строгий JSON schema разбор стектрейса лога ошибки "
            "Traceback SyntaxError диагностика"
        ),
    },
    "tier_4_routine": {
        "tier": 4,
        "task_class": "routine",
        "text": (
            "Простая рутинная правка DTO dataclass pydantic схема юнит-тест pytest docstring конфиг "
            "бойлерплейт переименование опечатка форматирование"
        ),
    },
    "tier_5_assets": {
        "tier": 5,
        "task_class": "creative_complex",
        "needs_assets": True,
        "text": (
            "Сгенерировать медиа ассеты текстура спрайт иллюстрация фоновый звук sound effect "
            "музыкальный луп для 3D сцены или игры"
        ),
    },
    "tier_6_research": {
        "tier": 6,
        "task_class": "research",
        "text": (
            "Глубокое исследование deep research сравнительный аналитический отчёт обзор литературы "
            "многоисточниковый анализ рынка и стандартов"
        ),
    },
}


class SemanticEmbeddingRouter:
    """
    Vector classifier over local Ollama embeddings (e.g. nomic-embed-text).
    Maintains a disk-cached centroid table and strictly executes ZERO calls in `web_only`.
    """

    def __init__(
        self,
        embed_model: str = "nomic-embed-text",
        cache_path: Optional[Path] = None,
        clusters: Optional[Dict[str, Dict[str, Any]]] = None,
    ) -> None:
        self.embed_model = str(embed_model or "nomic-embed-text").strip()
        self._explicit_cache_path = cache_path
        self.clusters: Dict[str, Dict[str, Any]] = clusters or dict(DEFAULT_SEMANTIC_CLUSTERS)
        self._lock = threading.Lock()
        self._centroids: Dict[str, List[float]] = {}
        self._loaded_key: Optional[str] = None

    def _get_cache_path(self) -> Path:
        if self._explicit_cache_path is not None:
            return self._explicit_cache_path
        try:
            from core.config import get_data_dir, is_isolated_workspace_active
            if is_isolated_workspace_active():
                return get_data_dir() / "semantic_clusters_cache.json"
        except Exception:
            pass
        return Path.home() / ".zero-copy-agent" / "semantic_clusters_cache.json"

    def _cluster_fingerprint(self) -> str:
        raw = json.dumps(
            {
                "model": self.embed_model,
                "clusters": {k: v.get("text", "") for k, v in sorted(self.clusters.items())},
            },
            sort_keys=True,
            ensure_ascii=False,
        )
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:16]

    def _load_cached_centroids(self) -> bool:
        fp = self._cluster_fingerprint()
        with self._lock:
            if self._loaded_key == fp and len(self._centroids) == len(self.clusters):
                return True
        path = self._get_cache_path()
        if not path.is_file():
            return False
        try:
            doc = json.loads(path.read_text(encoding="utf-8"))
            if doc.get("fingerprint") != fp or doc.get("embed_model") != self.embed_model:
                return False
            vecs = doc.get("centroids") or {}
            if not isinstance(vecs, dict) or any(k not in vecs or not vecs[k] for k in self.clusters):
                return False
            with self._lock:
                self._centroids = {k: [float(x) for x in vecs[k]] for k in self.clusters}
                self._loaded_key = fp
            return True
        except Exception:
            return False

    def _save_cached_centroids(self) -> None:
        fp = self._cluster_fingerprint()
        path = self._get_cache_path()
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock:
                payload = {
                    "embed_model": self.embed_model,
                    "fingerprint": fp,
                    "centroids": self._centroids,
                    "updated_at": time.time(),
                }
            tmp = path.with_name(f"{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
            os.replace(tmp, path)
        except Exception as exc:
            logger.debug(f"[SemanticRouter] Failed to persist cluster cache: {exc}")

    @staticmethod
    def is_embed_model_installed(embed_model: str, installed_models: Optional[List[str]]) -> bool:
        if installed_models is None:
            return True
        base = embed_model.lower().split(":")[0]
        for m in installed_models:
            ml = str(m or "").strip().lower().replace("ollama/", "")
            if ml == embed_model.lower() or ml.split(":")[0] == base:
                return True
        return False

    async def ensure_centroids(
        self,
        ollama_driver: Any,
        *,
        policy: Optional[Any] = None,
        timeout_s: float = 0.8,
    ) -> bool:
        if self._load_cached_centroids():
            return True
        if ollama_driver is None or not hasattr(ollama_driver, "embed"):
            return False
        new_vecs: Dict[str, List[float]] = {}
        for key, meta in self.clusters.items():
            vec = await ollama_driver.embed(
                str(meta.get("text") or ""),
                model=self.embed_model,
                timeout=timeout_s,
                policy=policy,
            )
            if not vec:
                return False
            new_vecs[key] = vec
        with self._lock:
            self._centroids = new_vecs
            self._loaded_key = self._cluster_fingerprint()
        self._save_cached_centroids()
        return True

    async def classify(
        self,
        prompt: str,
        *,
        ollama_driver: Any,
        execution_profile: str = "web_only",
        policy: Optional[Any] = None,
        installed_models: Optional[List[str]] = None,
        min_similarity: float = 0.72,
        min_margin: float = 0.06,
        timeout_s: float = 0.8,
    ) -> Optional[PreTier0Decision]:
        prof = str(execution_profile or "web_only").strip().lower()
        if prof == "web_only" or ollama_driver is None or not hasattr(ollama_driver, "embed"):
            return None
        if not self.is_embed_model_installed(self.embed_model, installed_models):
            return None

        t0 = time.perf_counter()
        if not await self.ensure_centroids(ollama_driver, policy=policy, timeout_s=timeout_s):
            return None
        q_vec = await ollama_driver.embed(prompt, model=self.embed_model, timeout=timeout_s, policy=policy)
        if not q_vec:
            return None

        with self._lock:
            centroids = dict(self._centroids)
        sims: List[Tuple[str, float]] = []
        for k, c_vec in centroids.items():
            sims.append((k, cosine_similarity(q_vec, c_vec)))
        sims.sort(key=lambda it: it[1], reverse=True)
        if not sims:
            return None
        top_key, top_sim = sims[0]
        second_sim = sims[1][1] if len(sims) > 1 else 0.0
        margin = top_sim - second_sim
        if top_sim < min_similarity or margin < min_margin:
            return None

        meta = self.clusters[top_key]
        target_tier = int(meta.get("tier", 2))
        task_class = str(meta.get("task_class", "medium_code"))
        needs_assets = bool(meta.get("needs_assets", False))
        # Uncertainty laundering guard: medium/routine never goes to Tier 1 via semantic router alone
        cheap_first = target_tier in (2, 3, 4)
        return PreTier0Decision(
            task_class=task_class,
            target_tier=target_tier,
            confidence=round(top_sim, 3),
            needs_assets=needs_assets,
            decided_by="semantic-embed",
            reason=f"Векторное сходство ({self.embed_model}) с '{top_key}': {top_sim:.2f} (отрыв +{margin:.2f}).",
            cheap_first=cheap_first,
            escalation_tier=1 if target_tier in (2, 3) else (2 if target_tier == 4 else None),
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            scores={k: round(v, 3) for k, v in sims[:4]},
        )


class LocalMicroLLMRouter:
    """
    Optional tiny local LLM classifier (e.g. gemma3:1b / gemma-4-e2b / qwen2.5:0.5b).
    Strict timeout (<=800ms) and strictly disabled in `web_only`.
    """

    @staticmethod
    def pick_model(installed_models: Optional[List[str]], configured_model: Optional[str] = None) -> Optional[str]:
        if configured_model:
            return str(configured_model).strip()
        if not installed_models:
            return None
        norm_inst = {str(m or "").strip().lower().replace("ollama/", ""): str(m).replace("ollama/", "") for m in installed_models}
        for cand in LOCAL_CLASSIFIER_CANDIDATES:
            if cand.lower() in norm_inst:
                return norm_inst[cand.lower()]
        return None

    async def classify(
        self,
        prompt: str,
        *,
        ollama_driver: Any,
        execution_profile: str = "web_only",
        policy: Optional[Any] = None,
        installed_models: Optional[List[str]] = None,
        configured_model: Optional[str] = None,
        timeout_s: float = 0.8,
        confidence_threshold: float = 0.78,
    ) -> Optional[PreTier0Decision]:
        prof = str(execution_profile or "web_only").strip().lower()
        if prof == "web_only" or ollama_driver is None or not hasattr(ollama_driver, "classify_json"):
            return None
        chosen = self.pick_model(installed_models, configured_model=configured_model)
        if not chosen:
            return None

        t0 = time.perf_counter()
        cls_prompt = (
            "Classify the software task strictly as JSON with keys: "
            '{"task_class": "creative_complex|architecture|medium_code|planner_json|routine|research", '
            '"target_tier": 1|2|3|4|6, "confidence": 0.0-1.0, "needs_assets": false}.\n'
            "Use tier 1 ONLY for complex 3D/WebGL/physics/architecture; tier 2 for UI/medium code; "
            "tier 3 for logs/JSON decomposition; tier 4 for routine/DTO/tests; tier 6 for deep research.\n"
            f"Task:\n{str(prompt or '')[:1200]}"
        )
        raw = await ollama_driver.classify_json(cls_prompt, model=chosen, timeout=timeout_s, policy=policy)
        if not isinstance(raw, dict):
            return None
        try:
            tc = str(raw.get("task_class") or "medium_code").strip().lower()
            tier = int(raw.get("target_tier") or 2)
            conf = float(raw.get("confidence") or 0.0)
            needs_assets = bool(raw.get("needs_assets", False))
        except Exception:
            return None
        if tier not in (1, 2, 3, 4, 5, 6):
            tier = 2
        if conf < confidence_threshold:
            return None
        # Anti uncertainty-laundering: routine never lands in Tier 1
        if tc == "routine" and tier == 1:
            tier = 4
        return PreTier0Decision(
            task_class=tc,
            target_tier=tier,
            confidence=conf,
            needs_assets=needs_assets,
            decided_by="local-router",
            reason=f"Локальный классификатор '{chosen}' ({conf:.2f}) -> Tier {tier}.",
            cheap_first=(tier in (2, 3, 4)),
            escalation_tier=1 if tier in (2, 3) else None,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
        )


class AdaptivePreTier0Router:
    """Orchestrates Heuristic -> Semantic Embeddings -> Local Micro-LLM -> Cloud Tier 0 fallback."""

    def __init__(self, max_history: int = 50) -> None:
        self.heuristic = HeuristicPreTier0()
        self.semantic = SemanticEmbeddingRouter()
        self.micro_llm = LocalMicroLLMRouter()
        self._lock = threading.Lock()
        self._history: deque = deque(maxlen=max(10, int(max_history)))

    def record_decision(self, decision: PreTier0Decision, prompt_preview: str = "") -> None:
        item = decision.to_dict()
        item["prompt_preview"] = str(prompt_preview or "")[:120]
        with self._lock:
            self._history.appendleft(item)

    def get_recent_decisions(self, limit: int = 25) -> List[Dict[str, Any]]:
        with self._lock:
            return list(self._history)[: max(1, int(limit))]

    def clear_history(self) -> None:
        with self._lock:
            self._history.clear()

    async def classify(
        self,
        prompt: str,
        *,
        execution_profile: str = "web_only",
        policy: Optional[Any] = None,
        ollama_driver: Any = None,
        installed_models: Optional[List[str]] = None,
        explicit_task_class: Optional[str] = None,
        cloud_tier0_fn: Optional[Callable[[str], Awaitable[Optional[Dict[str, Any]]]]] = None,
        heuristic_threshold: Optional[float] = None,
    ) -> PreTier0Decision:
        prof = str(execution_profile or "web_only").strip().lower()
        threshold = float(
            heuristic_threshold
            if heuristic_threshold is not None
            else (getattr(policy, "pre_tier0_heuristic_threshold", 0.78) if policy is not None else 0.78)
        )
        sem_enabled = bool(getattr(policy, "semantic_router_enabled", True)) if policy is not None else True
        embed_model = str(getattr(policy, "semantic_embed_model", "nomic-embed-text") or "nomic-embed-text")
        local_router_model = getattr(policy, "local_router_model", None) if policy is not None else None
        timeout_s = max(0.2, min(2.0, float(getattr(policy, "local_router_timeout_ms", 800) or 800) / 1000.0))

        # 1. Fast zero-token deterministic detector (always runs)
        h_dec = self.heuristic.classify(
            prompt,
            execution_profile=prof,
            explicit_task_class=explicit_task_class,
        )
        if h_dec.confidence >= threshold:
            self.record_decision(h_dec, prompt)
            return h_dec

        # 2. Optional Semantic & Local Micro-LLM layers (strictly bypassed in web_only!)
        local_allowed = (prof != "web_only") and (ollama_driver is not None)
        if local_allowed:
            avail_local = installed_models
            if avail_local is None and hasattr(ollama_driver, "list_models"):
                try:
                    avail_local = await asyncio.wait_for(ollama_driver.list_models(), timeout=0.6)
                except Exception:
                    avail_local = []

            if sem_enabled:
                self.semantic.embed_model = embed_model
                sem_dec = await self.semantic.classify(
                    prompt,
                    ollama_driver=ollama_driver,
                    execution_profile=prof,
                    policy=policy,
                    installed_models=avail_local,
                    timeout_s=timeout_s,
                )
                if sem_dec is not None:
                    self.record_decision(sem_dec, prompt)
                    return sem_dec

            micro_dec = await self.micro_llm.classify(
                prompt,
                ollama_driver=ollama_driver,
                execution_profile=prof,
                policy=policy,
                installed_models=avail_local,
                configured_model=local_router_model,
                timeout_s=timeout_s,
                confidence_threshold=threshold,
            )
            if micro_dec is not None:
                self.record_decision(micro_dec, prompt)
                return micro_dec

        # 3. Cloud Tier 0 escalation ONLY when caller provides cloud_tier0_fn
        if cloud_tier0_fn is not None:
            try:
                cloud_raw = await cloud_tier0_fn(prompt)
                if isinstance(cloud_raw, dict) and cloud_raw.get("source") != "fallback":
                    c_tier = int(cloud_raw.get("target_tier") or (1 if cloud_raw.get("needs_architect") else 2))
                    c_tc = str(cloud_raw.get("task_class") or h_dec.task_class)
                    # Anti uncertainty-laundering on cloud response for small routine tasks
                    if c_tc == "routine" and c_tier == 1:
                        c_tier = 2 if prof == "web_only" else 4
                    c_dec = PreTier0Decision(
                        task_class=c_tc,
                        target_tier=c_tier,
                        confidence=float(cloud_raw.get("confidence") or 0.75),
                        needs_assets=bool(cloud_raw.get("needs_assets", h_dec.needs_assets)),
                        decided_by="cloud-tier0",
                        reason=f"Облачный Tier 0 ({cloud_raw.get('source', 'gemini-decision-1')}) -> Tier {c_tier}.",
                        cheap_first=(c_tier in (2, 3, 4)),
                        escalation_tier=1 if c_tier in (2, 3) else None,
                    )
                    self.record_decision(c_dec, prompt)
                    return c_dec
            except Exception as exc:
                logger.debug(f"[PreTier0] Cloud Tier 0 fallback error: {exc}")

        # 4. Final safe cheap-first fallback (never elevates uncertainty to Tier 1)
        self.record_decision(h_dec, prompt)
        return h_dec


adaptive_pre_tier0 = AdaptivePreTier0Router()
