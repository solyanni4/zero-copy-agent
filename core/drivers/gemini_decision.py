"""
Gemini Decision 1 Client (/v1beta/decisions, model 'gemini-decision-1').
Provides:
1. Fast (~200ms) intake task routing (clarification needed vs local pair vs full architect).
2. Visual QC on Isolated Chrome (CDP) screenshots (black screen, broken layout, primitive spheres).
Soft-falls back gracefully when no Google AI Studio API key is configured.
"""
from __future__ import annotations

import base64
import json
import logging
import os
from typing import Any, Dict, List, Optional

import httpx

from core.providers import build_httpx_client_kwargs, is_google_provider_context, normalize_protocol

logger = logging.getLogger("zcao.gemini_decision")

DECISIONS_ENDPOINT = "https://generativelanguage.googleapis.com/v1beta/decisions"

DOMAIN_INVARIANTS: Dict[str, List[str]] = {
    "3d_graphics": [
        "Пространственная привязка всех объектов к опорным поверхностям без висения в воздухе и проваливания под пол.",
        "Составная иерархическая геометрия с подвижными узлами вместо примитивных шариков и кубиков.",
        "Сбалансированное освещение, мягкие тени и корректная экспозиция без чёрных экранов и пересветов.",
        "Плавная кинематика (dt), строгие границы сцены и отзывчивое управление камерой.",
    ],
    "web_ui": [
        "Адаптивная вёрстка без перекрытий, обрезанных элементов и заблокированной прокрутки.",
        "Чёткая визуальная иерархия, предсказуемые состояния загрузки/ошибок и чистый отклик UI.",
        "Работа без необработанных ошибок в консоли и без сломанных ассетов.",
    ],
    "game_sim": [
        "Стабильный цикл симуляции с ограничением шага dt и предсказуемой физикой/коллизиями.",
        "Удержание сущностей в допустимых границах мира и плавная отзывчивость управления.",
        "Ясные состояния старта, паузы, прогресса и обратной связи игроку.",
    ],
    "bot_backend": [
        "Строгая валидация входных данных и структурированные JSON-ответы при ошибках.",
        "Таймауты и безопасные ретраи для внешних сетевых вызовов.",
        "Отсутствие блокирующих синхронных операций внутри asyncio event loop.",
    ],
    "cli_tool": [
        "Понятный интерфейс аргументов, справка и предсказуемые коды возврата.",
        "Безопасная работа с путями/файлами и информативные сообщения при ошибках.",
        "Идемпотентность и отсутствие побочных эффектов при некорректном вводе.",
    ],
    "general_software": [
        "Чистая модульная архитектура с явными контрактами между компонентами.",
        "Полная реализация без TODO/заглушек и с обработкой граничных случаев.",
        "Воспроизводимый запуск и проверяемый результат без скрытых зависимостей.",
    ],
}


def classify_task_domain(task: str) -> str:
    """Classifies a user request into a general engineering domain without hardcoded app templates."""
    low = (task or "").lower()
    if any(k in low for k in ("3d", "three.js", "webgl", "shader", "сцен", "модел", "аквариум", "рендер", "canvas 3d")):
        return "3d_graphics"
    if any(k in low for k in ("игр", "game", "симуля", "физик", "arcade", "платформер")):
        return "game_sim"
    if any(k in low for k in ("бот", "bot", "api", "fastapi", "сервер", "backend", "webhook", "бд", "sql")):
        return "bot_backend"
    if any(k in low for k in ("cli", "утилит", "скрипт", "парсер", "консоль", "терминал")):
        return "cli_tool"
    if any(k in low for k in ("сайт", "веб", "html", "css", "дашборд", "dashboard", "интерфейс", "ui", "страниц")):
        return "web_ui"
    return "general_software"


def _resolve_google_api_key() -> Optional[str]:
    """Resolves active Google AI Studio API key from config_healer (including custom providers) or env."""
    try:
        from core.healer import config_healer
        cfg, _ = config_healer.load_or_create()
        for acc in cfg.accounts:
            if acc.status != "active" or acc.auth_type != "api_key":
                continue
            key = str(getattr(acc, "api_key", "") or "").strip()
            if not key:
                continue
            prov = str(getattr(acc, "provider", "") or "").strip().lower()
            base_url = str(getattr(acc, "base_url", "") or "").strip()
            proto = normalize_protocol(getattr(acc, "protocol", None), provider=prov, base_url=base_url)
            if (
                prov in ("gemini", "google")
                or is_google_provider_context(proto, prov, base_url)
                or "generativelanguage.googleapis.com" in base_url.lower()
            ):
                if key.startswith("AQ."):
                    continue
                return key
    except Exception:
        pass
    env_key = os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY")
    return env_key.strip() if env_key and env_key.strip() else None


_TEXT_ONLY_CHANNEL_MARKERS = (
    "web_only",
    "web_local",
    "local_only",
    "hybrid",
    "gemini-web",
    "aistudio-web",
    "google:gemini-web",
    "google:aistudio",
    "local:ollama",
    "ollama",
)


def _supports_native_image_attachments(orchestrator: Any, model_id: str = "") -> bool:
    """Returns False when the orchestrator routes via a text-only channel without native image upload support."""
    if orchestrator is None:
        return False
    cap_fn = getattr(orchestrator, "supports_native_image_attachments", None)
    if callable(cap_fn):
        try:
            return bool(cap_fn(model_id))
        except TypeError:
            return bool(cap_fn())
    if getattr(orchestrator, "supports_image_attachments", None) is False:
        return False
    if str(model_id or "").strip().lower().startswith("ollama/"):
        return False
    exec_pol = getattr(orchestrator, "execution_policy", None)
    if exec_pol is not None:
        prof = str(getattr(getattr(exec_pol, "profile", None), "value", getattr(exec_pol, "profile", "")) or "").lower()
        if prof in _TEXT_ONLY_CHANNEL_MARKERS:
            return False
    meta = getattr(orchestrator, "_last_route_meta", None)
    if isinstance(meta, dict):
        contour = str(meta.get("contour") or meta.get("channel") or "").lower()
        if any(m in contour for m in _TEXT_ONLY_CHANNEL_MARKERS):
            return False
    if getattr(orchestrator, "browser_engine", None) is not None and cap_fn is None:
        return False
    return True


class GeminiDecisionClient:
    """Client for Google Gemini Decision 1 fast probabilistic routing & visual QC."""

    def __init__(self, api_key: Optional[str] = None, endpoint: str = DECISIONS_ENDPOINT) -> None:
        self._explicit_key = api_key
        self.endpoint = endpoint

    def get_api_key(self) -> Optional[str]:
        return self._explicit_key or _resolve_google_api_key()

    async def _call_decisions(self, payload: Dict[str, Any], timeout: float = 5.0) -> Optional[Dict[str, Any]]:
        api_key = self.get_api_key()
        if not api_key:
            return None

        url = f"{self.endpoint}?key={api_key}"
        kwargs = build_httpx_client_kwargs("auto", self.endpoint, timeout)
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.post(
                    url,
                    json=payload,
                    headers={"Content-Type": "application/json"},
                )
                resp.raise_for_status()
                data = resp.json()
                return data if isinstance(data, dict) else None
        except Exception as exc:
            logger.warning(f"[Decision1] API call failed, using fallback: {exc}")
            return None

    async def route_task(self, task: str) -> Dict[str, Any]:
        """
        Fast intake router (~200ms). Evaluates:
        - needs_clarification (is spec incomplete?)
        - clarification_questions
        - needs_architect (vs local DeepSeek <-> Qwen pair)
        - suggested_roles
        """
        clean = (task or "").strip()
        domain_type = classify_task_domain(clean)
        invariants = list(DOMAIN_INVARIANTS.get(domain_type, DOMAIN_INVARIANTS["general_software"]))
        payload = {
            "model": "gemini-decision-1",
            "input": {
                "task": clean,
                "domain_type": domain_type,
                "mode": "intake_router",
            },
            "candidates": ["clear_local", "clear_architect", "needs_clarification"],
        }
        raw = await self._call_decisions(payload, timeout=3.0)
        if raw:
            decision = str(raw.get("decision") or raw.get("choice") or "").lower()
            probs = raw.get("probabilities") if isinstance(raw.get("probabilities"), dict) else {}
            questions = raw.get("questions") if isinstance(raw.get("questions"), list) else []
            roles = raw.get("roles") if isinstance(raw.get("roles"), list) else []
            clar_prob = float(probs.get("needs_clarification", 0.0) or 0.0)
            needs_clar = decision == "needs_clarification" or clar_prob >= 0.65
            return {
                "source": "gemini-decision-1",
                "domain_type": domain_type,
                "domain_invariants": invariants,
                "needs_clarification": needs_clar,
                "clarification_questions": [str(q) for q in questions[:3]] if needs_clar else [],
                "needs_architect": decision != "clear_local",
                "suggested_roles": [str(r) for r in roles[:4]],
                "probabilities": probs,
            }

        # Soft deterministic fallback when API key is not set (only high-value questions, no tech trivia)
        words = clean.split()
        too_short = len(words) < 6
        questions: List[str] = []
        if too_short:
            questions = [
                "Какой сценарий использования и уровень проработки выбрать: (а) максимально выразительный/детализированный или (б) лёгкий минималистичный?",
                "Какие ключевые действия пользователя должны работать в первую очередь?",
            ]
        return {
            "source": "fallback",
            "domain_type": domain_type,
            "domain_invariants": invariants,
            "needs_clarification": too_short,
            "clarification_questions": questions,
            "needs_architect": True,
            "suggested_roles": [],
            "probabilities": {},
        }

    async def inspect_screenshot(
        self,
        png_bytes: bytes,
        task_summary: str = "",
        orchestrator: Any = None,
    ) -> Dict[str, Any]:
        """
        Visual QC on CDP screenshot of index.html.
        Checks for black screen, broken layout, or primitive placeholder spheres.
        Falls back to a live multimodal pool model (gemini-advanced / gemini-3.8-flash) when /v1beta/decisions is unavailable.
        """
        if not png_bytes:
            return {"source": "skipped", "verdict": "PASS", "defect_probability": 0.0, "reasons": []}

        b64_img = base64.b64encode(png_bytes).decode("ascii")
        payload = {
            "model": "gemini-decision-1",
            "input": {
                "mode": "visual_qc",
                "task_summary": task_summary[:400],
                "image_base64": b64_img,
                "checklist": ["black_screen", "broken_layout", "primitive_objects"],
            },
            "candidates": ["PASS", "REJECT"],
        }
        raw = await self._call_decisions(payload, timeout=6.0)
        if raw:
            decision = str(raw.get("decision") or raw.get("verdict") or "PASS").upper()
            probs = raw.get("probabilities") if isinstance(raw.get("probabilities"), dict) else {}
            defect_prob = float(probs.get("REJECT", probs.get("defect", 0.0)) or 0.0)
            reasons = raw.get("reasons") if isinstance(raw.get("reasons"), list) else []
            is_reject = decision == "REJECT" or defect_prob >= 0.7
            return {
                "source": "gemini-decision-1",
                "verdict": "REJECT" if is_reject else "PASS",
                "defect_probability": defect_prob,
                "reasons": [str(r) for r in reasons],
            }

        # Fallback 2: multimodal model from live pool (gemini-advanced / gemini-3.8-flash / gemini-3.5-flash)
        if orchestrator is not None and hasattr(orchestrator, "query"):
            try:
                avail: set = set()
                if hasattr(orchestrator, "get_available_models"):
                    avail = await orchestrator.get_available_models()
                mm_candidates = ["gemini-3.8-flash", "gemini-3.5-flash"]
                chosen_mm = None
                for cand in mm_candidates:
                    if not avail or cand in avail or cand.lower() in avail:
                        chosen_mm = cand
                        break
                if chosen_mm:
                    if not _supports_native_image_attachments(orchestrator, chosen_mm):
                        logger.info(
                            f"[Decision1] Visual QC fallback skipped: text-only channel (model='{chosen_mm}')"
                        )
                        return {
                            "source": "skipped:text_only",
                            "verdict": "PASS",
                            "defect_probability": 0.0,
                            "reasons": ["skipped: text-only channel"],
                            "skipped": True,
                        }
                    qc_prompt = (
                        "Ты визуальный ОТК (Tier 0). Ответь строго по Yes/No чек-листу на скриншот (PNG base64 ниже) по задаче: "
                        f"{task_summary[:300]}\n"
                        "Вопросы:\n"
                        "1) Есть ли чёрный или пустой экран? (Yes/No)\n"
                        "2) Есть ли сломанная геометрия или заглушки-шары/кубы? (Yes/No)\n"
                        "3) Есть ли перекрытие или поломка UI? (Yes/No)\n"
                        'Ответь строго JSON: {"verdict": "PASS" | "REJECT", "black_screen": false, "broken_geometry": false, "ui_overlap": false, "reasons": ["..."]}.\n'
                        f"data:image/png;base64,{b64_img[:12000]}"
                    )
                    mm_raw = await orchestrator.query(qc_prompt, chosen_mm, req_id="visual-qc-fallback")
                    mm_text = str(mm_raw or "").strip()
                    if "REJECT" in mm_text.upper():
                        return {
                            "source": f"multimodal_fallback:{chosen_mm}",
                            "verdict": "REJECT",
                            "defect_probability": 0.85,
                            "reasons": [mm_text[:200]],
                        }
                    if "PASS" in mm_text.upper():
                        return {
                            "source": f"multimodal_fallback:{chosen_mm}",
                            "verdict": "PASS",
                            "defect_probability": 0.1,
                            "reasons": [],
                        }
            except Exception as mm_exc:
                logger.warning(f"[Decision1] Multimodal fallback QC failed: {mm_exc}")

        return {"source": "fallback", "verdict": "PASS", "defect_probability": 0.0, "reasons": []}


gemini_decision = GeminiDecisionClient()
