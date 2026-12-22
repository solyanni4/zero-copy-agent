"""
Native Model Context Protocol (MCP) Server for zero-copy-agent.
Provides an SSE-based and HTTP-based JSON-RPC 2.0 interface compliant with the MCP specification.
Enables Google Antigravity, Cursor IDE, Claude Desktop, and Cline to call zero-copy-agent tools.
"""
import asyncio
import json
import os
import time
import uuid
import logging
from typing import Dict, Any, Optional
from fastapi import APIRouter, Request, Response, HTTPException
from fastapi.responses import StreamingResponse, JSONResponse

from core import __version__
from core.storage import analytics
from core.compression import compressor
from core.activity_tracker import activity_tracker

logger = logging.getLogger("zcao.mcp")

mcp_router = APIRouter(tags=["mcp"])

# Active SSE client sessions: session_id -> asyncio.Queue
active_sessions: Dict[str, asyncio.Queue] = {}

# Asynchronous cascade jobs: job_id -> state dict
_cascade_jobs: Dict[str, Dict[str, Any]] = {}
_cascade_tasks: Dict[str, asyncio.Task] = {}

# Asynchronous autonomous pipeline jobs: job_id -> state dict
_pipeline_jobs: Dict[str, Dict[str, Any]] = {}
_pipeline_tasks: Dict[str, asyncio.Task] = {}


def get_active_jobs_count() -> int:
    """Returns count of currently running background cascade and pipeline jobs."""
    cnt = 0
    for j in list(_pipeline_jobs.values()):
        if j.get("status") in ("running", "waiting_for_user"):
            cnt += 1
    for j in list(_cascade_jobs.values()):
        if j.get("status") in ("running", "queued"):
            cnt += 1
    return cnt


def cancel_all_active_jobs(reason: str = "Остановлено пользователем через UI") -> Dict[str, int]:
    """Cancels all running background pipeline and cascade asyncio tasks and updates their status."""
    cancelled_pipelines = 0
    cancelled_cascades = 0

    for job_id, task in list(_pipeline_tasks.items()):
        if not task.done():
            task.cancel()
            cancelled_pipelines += 1
        job = _pipeline_jobs.get(job_id)
        if job and job.get("status") in ("running", "waiting_for_user"):
            job["status"] = "stopped"
            job["step"] = "stopped"
            job["error"] = reason
            job.setdefault("logs", []).append(f"[stopped] {reason}")
            job["updated_at"] = time.time()
            evt = job.get("_reply_event")
            if evt is not None:
                job["_user_answer"] = ""
                evt.set()

    for job_id, task in list(_cascade_tasks.items()):
        if not task.done():
            task.cancel()
            cancelled_cascades += 1
        job = _cascade_jobs.get(job_id)
        if job and job.get("status") in ("running", "queued"):
            job["status"] = "stopped"
            job["stage"] = "stopped"
            job["error"] = reason
            job["updated_at"] = time.time()

    return {
        "cancelled_pipelines": cancelled_pipelines,
        "cancelled_cascades": cancelled_cascades,
    }

# Reference to the orchestrator instance (injected from main.py)
_orchestrator = None

def init_mcp(orchestrator_instance):
    """Initializes the MCP router with the running HybridOrchestrator."""
    global _orchestrator
    _orchestrator = orchestrator_instance

TOOLS_MANIFEST = [
    {
        "name": "start_autonomous_pipeline",
        "description": "ОСНОВНОЙ инструмент: запускает автономный иерархический конвейер разработки (сжатие ТЗ, динамические роли, лестница эскалации tier_0..tier_3, Hard Gate, CDP-проверка, WebSearch и приёмка Архитектора) в фоне и сразу возвращает job_id. Если get_pipeline_status вернёт status='fallback_to_ide' или compute_owner='ide_fallback', обязательно предупреди пользователя в чате с указанием fallback_reason перед тем, как выполнять задачу силами IDE.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Описание задачи разработки."
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Рабочая директория проекта для записи файлов."
                }
            },
            "required": ["task", "workspace_dir"]
        }
    },
    {
        "name": "cascade_architect",
        "description": "LEGACY: используй ТОЛЬКО для точечных правок в 1 файл. Для любых многофайловых, веб- и 3D-проектов ВСЕГДА используй start_autonomous_pipeline. Запускает двухэтапный каскад 'Архитектор' -> локальная GPU/быстрая модель.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Описание точечной задачи в 1 файл."
                }
            },
            "required": ["task"]
        }
    },
    {
        "name": "start_cascade",
        "description": "Запускает каскад 'Архитектор' асинхронно в фоне и сразу возвращает job_id, чтобы избежать таймаутов MCP-клиента на тяжёлых задачах с локальной GPU.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Описание архитектурной задачи для фонового каскада."
                }
            },
            "required": ["task"]
        }
    },
    {
        "name": "get_cascade_status",
        "description": "Возвращает текущий статус, этап и итоговый результат фонового каскада по job_id.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Идентификатор задачи, возвращённый start_cascade."
                }
            },
            "required": ["job_id"]
        }
    },
    {
        "name": "get_pipeline_status",
        "description": "Возвращает статус (running | waiting_for_user | approved | failed | fallback_to_ide), текущий шаг/тир, compute_owner ('zca' | 'ide_fallback'), fallback_reason, вопросы пользователю, последние события лога и финальный результат автономного конвейера по job_id. При status=='fallback_to_ide' или compute_owner=='ide_fallback' обязательно уведомить пользователя в чате с причиной fallback_reason перед самостоятельной генерацией кода.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Идентификатор задачи, возвращённый start_autonomous_pipeline."
                }
            },
            "required": ["job_id"]
        }
    },
    {
        "name": "reply_to_pipeline",
        "description": "Передаёт ответ пользователя в приостановленный (waiting_for_user) автономный конвейер и возобновляет его работу.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Идентификатор задачи."
                },
                "answer": {
                    "type": "string",
                    "description": "Ответ пользователя (или 'делай на свой вкус' для продолжения со стандартными допущениями)."
                }
            },
            "required": ["job_id", "answer"]
        }
    },
    {
        "name": "local_gpu_code",
        "description": "Мгновенное локальное исполнение кода на GPU через Ollama (Qwen2.5-Coder 14B) с нулевой задержкой, 100% приватностью и без платы за токены.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Инструкция или задача по написанию, анализу или оптимизации кода."
                },
                "model": {
                    "type": "string",
                    "description": "Имя локальной модели (по умолчанию 'qwen2.5-coder:14b').",
                    "default": "qwen2.5-coder:14b"
                }
            },
            "required": ["prompt"]
        }
    },
    {
        "name": "gemini_deep_analysis",
        "description": "Отправляет запрос в модель Gemini Deep Analysis для углублённого логического анализа и аудита архитектуры.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Аналитический или архитектурный запрос."
                }
            },
            "required": ["prompt"]
        }
    },
    {
        "name": "get_token_savings",
        "description": "Возвращает текущие метрики экономии токенов и рассчитанную сумму в долларах ($), сэкономленную относительно официальных API OpenAI, Anthropic и Google.",
        "inputSchema": {
            "type": "object",
            "properties": {}
        }
    },
    {
        "name": "compress_code_context",
        "description": "Выполняет интеллектуальное L1-сжатие контекста кода (устранение избыточных пустых строк, хвостовых пробелов и мусора) с экономией до 35% токенов.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "code": {
                    "type": "string",
                    "description": "Исходный код или текстовый контекст для сжатия."
                }
            },
            "required": ["code"]
        }
    },
    {
        "name": "plan_and_execute_task",
        "description": "Автоматическая декомпозиция и пошаговое выполнение крупных многофайловых задач по модели DAG-Planner + Local Worker с AST/Test-гейтами и Final Integrator. Поддерживает контрольные точки (.zca/task_plan.json) и возобновление (resume).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "goal": {
                    "type": "string",
                    "description": "Цель крупной задачи (например: 'Добавить систему аутентификации JWT и тесты к ней')."
                },
                "workspace_dir": {
                    "type": "string",
                    "description": "Абсолютный или относительный путь к рабочей директории проекта (по умолчанию текущая)."
                },
                "resume": {
                    "type": "boolean",
                    "description": "Возобновить выполнение с первого незавершенного шага из сохраненного чекпоинта .zca/task_plan.json (по умолчанию true).",
                    "default": True
                }
            },
            "required": ["goal"]
        }
    },
    {
        "name": "zca_delegate",
        "description": "Активное делегирование задачи в пул моделей ZCA (fast -> gemini-3.5-flash-lite, local -> Ollama, smart -> gemini-4-neon/hydrogen/claude через двухуровневый фейловер) для экономии лимитов IDE.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "prompt": {
                    "type": "string",
                    "description": "Инструкция или задача для выполнения."
                },
                "context": {
                    "type": "string",
                    "description": "Дополнительный контекст (код, фрагмент файла и т.п.).",
                    "default": ""
                },
                "profile": {
                    "type": "string",
                    "description": "Профиль маршрутизации: fast | local | smart.",
                    "enum": ["fast", "local", "smart"],
                    "default": "fast"
                },
                "allowed_providers": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Ограничение разрешённых провайдеров (сужается относительно родителя и активного профиля)."
                },
                "max_depth": {
                    "type": "integer",
                    "description": "Максимальная глубина вложенного делегирования.",
                    "default": 3
                },
                "depth": {
                    "type": "integer",
                    "description": "Текущая глубина вызова.",
                    "default": 0
                },
                "pre_decomposed": {
                    "type": "boolean",
                    "description": "Флаг, что задача уже декомпозирована родителем.",
                    "default": False
                },
                "idempotency_key": {
                    "type": "string",
                    "description": "Ключ идемпотентности для защиты от дублей."
                },
                "task_class": {
                    "type": "string",
                    "description": "Класс задачи: creative_complex | architecture | routine | auto.",
                    "enum": ["creative_complex", "architecture", "routine", "auto"],
                    "default": "auto"
                }
            },
            "required": ["prompt"]
        }
    },
    {
        "name": "zca_summarize_logs",
        "description": "Делает краткую выжимку длинных логов или трейсбеков (~15 строк) через профиль fast (gemini-3.5-flash-lite).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "raw_output": {
                    "type": "string",
                    "description": "Сырой вывод терминала, логов или traceback."
                },
                "focus": {
                    "type": "string",
                    "description": "На чём сфокусировать выжимку (по умолчанию 'errors').",
                    "default": "errors"
                }
            },
            "required": ["raw_output"]
        }
    },
    {
        "name": "zca_generate_tests",
        "description": "Генерирует pytest-тесты для переданного кода через профиль fast или local.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "target_code": {
                    "type": "string",
                    "description": "Исходный код модуля или функции для покрытия тестами."
                },
                "requirements": {
                    "type": "string",
                    "description": "Дополнительные требования и сценарии проверки.",
                    "default": ""
                },
                "profile": {
                    "type": "string",
                    "description": "Профиль маршрутизации: fast | local.",
                    "enum": ["fast", "local"],
                    "default": "fast"
                }
            },
            "required": ["target_code"]
        }
    },
    {
        "name": "zca_rework_from_ide",
        "description": "Точечный возврат файла из IDE обратно в ZCA по конкретным замечаниям/ошибкам с лимитом итераций (по умолчанию max_reworks=2).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_dir": {
                    "type": "string",
                    "description": "Рабочая директория проекта."
                },
                "target_file": {
                    "type": "string",
                    "description": "Относительный путь целевого файла (например, 'src/main.js')."
                },
                "issues": {
                    "type": ["string", "array"],
                    "description": "Компактный список замечаний, ошибок или логов от IDE."
                },
                "task_id": {
                    "type": "string",
                    "description": "Идентификатор задачи для подсчёта лимита возвратов."
                },
                "current_code": {
                    "type": "string",
                    "description": "Опционально: текущий код файла (если не передан, читается с диска)."
                },
                "mode": {
                    "type": "string",
                    "description": "Режим оркестрации: auto | full_zca | manual.",
                    "enum": ["auto", "full_zca", "manual"]
                },
                "max_reworks": {
                    "type": "integer",
                    "description": "Максимум возвратов из IDE для этой задачи (по умолчанию 2).",
                    "default": 2
                }
            },
            "required": ["workspace_dir", "target_file", "issues"]
        }
    },
    {
        "name": "zca_status",
        "description": "Возвращает компактную сводку текущего или последнего прогона конвейера (стадия, активные файлы, Health/CB каналов, vram_ratio локальной модели, tokens_saved, последние ошибки).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "job_id": {
                    "type": "string",
                    "description": "Опциональный идентификатор задачи (по умолчанию активная или последняя)."
                }
            }
        }
    },
    {
        "name": "zca_get_diff",
        "description": "Возвращает компактный unified diff изменённых файлов в workspace, чтобы IDE не читала файлы целиком.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "workspace_dir": {
                    "type": "string",
                    "description": "Путь к директории проекта."
                },
                "max_chars": {
                    "type": "integer",
                    "description": "Максимум символов diff в ответе (по умолчанию 8000).",
                    "default": 8000
                },
                "target_files": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Опциональный фильтр конкретных файлов."
                }
            },
            "required": ["workspace_dir"]
        }
    }
]

MCP_RESOURCES_MANIFEST = [
    {
        "uri": "zca://pipeline/current",
        "name": "Current ZCA Pipeline Status",
        "description": "Компактное состояние текущего или последнего запуска автономного конвейера ZCA.",
        "mimeType": "application/json",
    },
    {
        "uri": "zca://quota/savings",
        "name": "ZCA Quota & Token Savings",
        "description": "Сводка сэкономленных токенов, бюджета и здоровья каналов QuotaMesh.",
        "mimeType": "application/json",
    },
]

_STAGE_PROGRESS_PCT: Dict[str, int] = {
    "queued": 5,
    "decompose": 15,
    "tier_0": 35,
    "execute_module": 45,
    "model_batch": 55,
    "contract_recovery": 65,
    "hard_gate": 75,
    "visual_qc": 85,
    "review": 92,
    "approved": 100,
    "fallback_to_ide": 100,
    "failed": 100,
    "stopped": 100,
}


async def send_mcp_notification(
    method: str,
    params: Dict[str, Any],
    session_id: Optional[str] = None,
) -> int:
    """Pushes a JSON-RPC 2.0 MCP notification to target SSE session (or all active sessions)."""
    payload = {
        "jsonrpc": "2.0",
        "method": method,
        "params": params,
    }
    targets = []
    if session_id and session_id in active_sessions:
        targets = [active_sessions[session_id]]
    elif not session_id:
        targets = list(active_sessions.values())
    sent = 0
    for q in targets:
        try:
            q.put_nowait(payload)
            sent += 1
        except Exception:
            pass
    return sent


def _get_local_vram_summary() -> Dict[str, Any]:
    try:
        from core.drivers.ollama import ollama_driver
        ps = getattr(ollama_driver, "_last_placement", None)
        if isinstance(ps, dict):
            return {
                "label": ps.get("label"),
                "vram_ratio": ps.get("vram_ratio"),
                "ram_ratio": ps.get("ram_ratio"),
                "tok_per_sec": ps.get("tok_per_sec"),
            }
    except Exception:
        pass
    return {"label": None, "vram_ratio": None, "ram_ratio": None, "tok_per_sec": None}


def build_zca_status_summary(job_id: Optional[str] = None) -> Dict[str, Any]:
    """Builds a compact status summary suitable for MCP `zca_status` and `zca://pipeline/current`."""
    from core.mesh import mesh

    job = None
    if job_id:
        job = _pipeline_jobs.get(str(job_id).strip())
    if job is None and _pipeline_jobs:
        running = [j for j in _pipeline_jobs.values() if j.get("status") in ("running", "waiting_for_user")]
        pool = running if running else list(_pipeline_jobs.values())
        job = max(pool, key=lambda j: float(j.get("updated_at") or 0.0))

    summary_sav = analytics.get_summary()
    ch_health_raw = mesh.get_channel_health_snapshot() if hasattr(mesh, "get_channel_health_snapshot") else {}
    compact_health = {
        k: {
            "health_score": v.get("health_score"),
            "cb_state": v.get("cb_state"),
            "cooldown_active": bool(v.get("cooldown_active")),
        }
        for k, v in (ch_health_raw or {}).items()
    }
    local_vram = _get_local_vram_summary()

    return {
        "version": __version__,
        "job_id": job.get("job_id") if job else None,
        "status": job.get("status") if job else "idle",
        "stage": job.get("step") if job else "idle",
        "tier": job.get("tier") if job else 0,
        "active_files": list(job.get("active_files") or []) if job else [],
        "module": job.get("module", "") if job else "",
        "tokens_saved": int(summary_sav.get("tokens_saved", 0) or 0),
        "saved_usd": float(summary_sav.get("total_saved_usd", 0.0) or 0.0),
        "local_vram": local_vram,
        "channel_health": compact_health,
        "last_errors": (job.get("logs", [])[-5:] if job else []),
        "fallback_reason": job.get("fallback_reason") if job else None,
        "ide_handoff": job.get("ide_handoff") if job else None,
    }


def read_mcp_resource(uri: str) -> Dict[str, Any]:
    """Reads structured JSON content for supported `zca://` MCP resources."""
    from core.mesh import mesh

    clean_uri = str(uri or "").strip()
    if clean_uri == "zca://pipeline/current":
        data = build_zca_status_summary()
        return {"uri": clean_uri, "mimeType": "application/json", "text": json.dumps(data, ensure_ascii=False)}
    if clean_uri == "zca://quota/savings":
        sav = analytics.get_summary()
        ch = mesh.get_channel_health_snapshot() if hasattr(mesh, "get_channel_health_snapshot") else {}
        data = {
            "version": __version__,
            "tokens_saved": int(sav.get("tokens_saved", 0) or 0),
            "tokens_saved_pct": float(sav.get("tokens_saved_pct", 0.0) or 0.0),
            "total_saved_usd": float(sav.get("total_saved_usd", 0.0) or 0.0),
            "total_requests": int(sav.get("total_requests", 0) or 0),
            "channel_count": len(ch or {}),
            "cooldowns": mesh.get_channel_cooldowns() if hasattr(mesh, "get_channel_cooldowns") else {},
        }
        return {"uri": clean_uri, "mimeType": "application/json", "text": json.dumps(data, ensure_ascii=False)}
    raise ValueError(f"Ресурс не найден: {clean_uri}")

def _resolve_gemini_analysis_model(orchestrator_obj: Any, requested_model: Any = None) -> str:
    """Resolves explicit, active, or configured Gemini model without hardcoding a dead ID."""
    from core.config import config as _cfg

    if isinstance(requested_model, str) and requested_model.strip():
        return requested_model.strip()

    active_m = getattr(orchestrator_obj, "active_model", None)
    if (
        isinstance(active_m, str)
        and active_m.strip()
        and active_m.strip().lower() != "cascade:architect"
        and "gemini" in active_m.lower()
    ):
        return active_m.strip()

    arch_m = getattr(orchestrator_obj, "architect_model", None)
    if isinstance(arch_m, str) and arch_m.strip() and "gemini" in arch_m.lower():
        return arch_m.strip()

    cascade_cfg = getattr(_cfg, "cascade", None)
    cfg_arch = getattr(cascade_cfg, "architect_model", None) if cascade_cfg else None
    if isinstance(cfg_arch, str) and cfg_arch.strip() and "gemini" in cfg_arch.lower():
        return cfg_arch.strip()

    models_cfg = getattr(_cfg, "models", None)
    cfg_def = getattr(models_cfg, "default", None) if models_cfg else None
    if isinstance(cfg_def, str) and cfg_def.strip() and "gemini" in cfg_def.lower():
        return cfg_def.strip()

    return "gemini-4-hydrogen"


_OFFLOAD_DISABLED_RESPONSE = json.dumps(
    {
        "status": "disabled",
        "message": "ZCA Offloading выключен в UI. Выполни задачу самостоятельно.",
    },
    ensure_ascii=False,
)


def _is_offloading_enabled(orchestrator_obj: Any) -> bool:
    """Checks whether MCP Offloading is enabled on orchestrator or persisted config."""
    from core.config import config as _cfg

    if orchestrator_obj is not None and hasattr(orchestrator_obj, "offloading_enabled"):
        return bool(getattr(orchestrator_obj, "offloading_enabled", False))
    policies_cfg = getattr(_cfg, "policies", None)
    return bool(getattr(policies_cfg, "offloading_enabled", False)) if policies_cfg else False


async def _resolve_offload_model_async(orchestrator_obj: Any, profile: str) -> str:
    """Maps offload profile ('fast' | 'local' | 'smart') to concrete target model ID."""
    prof = (profile or "fast").strip().lower()
    if prof == "local":
        from core.config import config as _cfg
        _exec_p = str(getattr(getattr(getattr(_cfg, "execution", None), "profile", None), "value", getattr(getattr(_cfg, "execution", None), "profile", "web_only"))).lower()
        if _exec_p != "web_only" and getattr(getattr(_cfg, "policies", None), "auto_launch_ollama", False):
            try:
                from core.ollama_launcher import ollama_launcher
                ollama_drv = getattr(orchestrator_obj, "ollama", None)
                base_u = getattr(ollama_drv, "base_url", "http://127.0.0.1:11434") if ollama_drv else "http://127.0.0.1:11434"
                await ollama_launcher.ensure_running(base_url=base_u)
            except Exception:
                pass

        available_local: list[str] = []
        ollama_drv = getattr(orchestrator_obj, "ollama", None)
        if ollama_drv is not None and hasattr(ollama_drv, "list_models"):
            try:
                raw_models = await ollama_drv.list_models()
                available_local = [m for m in (raw_models or []) if m and "embed" not in m.lower()]
            except Exception:
                available_local = []

        if not available_local:
            try:
                from core.healer import config_healer
                cfg_subs, _ = await asyncio.to_thread(config_healer.load_or_create)
                for acc in cfg_subs.accounts:
                    if getattr(acc, "provider", "").lower() == "ollama" and getattr(acc, "status", "active") == "active":
                        for m in getattr(acc, "models", []) or []:
                            mid = getattr(m, "id", m)
                            clean_mid = mid[len("ollama/"):] if str(mid).startswith("ollama/") else str(mid)
                            if clean_mid and "embed" not in clean_mid.lower() and clean_mid not in available_local:
                                available_local.append(clean_mid)
            except Exception:
                pass

        exec_m = str(getattr(orchestrator_obj, "executor_model", "") or "").strip()
        clean_exec = exec_m[len("ollama/"):] if exec_m.startswith("ollama/") else exec_m

        if available_local:
            if clean_exec and clean_exec in available_local:
                chosen = clean_exec
            elif "qwen2.5-coder:14b" in available_local:
                chosen = "qwen2.5-coder:14b"
            else:
                chosen = available_local[0]
        else:
            is_cloud_name = clean_exec.lower().startswith(("gemini-", "claude-", "gpt-", "o1", "o3", "grok-", "deepseek-"))
            chosen = clean_exec if (clean_exec and not is_cloud_name) else "qwen2.5-coder:14b"

        return f"ollama/{chosen}"
    if prof == "smart":
        return "gemini-4-neon"
    active_m = str(getattr(orchestrator_obj, "active_model", "") or "").strip()
    return active_m or "gemini-4-neon"


def _resolve_offload_model(orchestrator_obj: Any, profile: str) -> str:
    """Synchronous wrapper kept for compatibility; prefers safe non-cloud local fallback."""
    prof = (profile or "fast").strip().lower()
    if prof == "local":
        exec_m = str(getattr(orchestrator_obj, "executor_model", "") or "").strip()
        clean_exec = exec_m[len("ollama/"):] if exec_m.startswith("ollama/") else exec_m
        is_cloud_name = clean_exec.lower().startswith(("gemini-", "claude-", "gpt-", "o1", "o3", "grok-", "deepseek-"))
        chosen = clean_exec if (clean_exec and not is_cloud_name) else "qwen2.5-coder:14b"
        return f"ollama/{chosen}"
    if prof == "smart":
        return "gemini-4-neon"
    active_m = str(getattr(orchestrator_obj, "active_model", "") or "").strip()
    return active_m or "gemini-4-neon"


_DELEGATE_IDEMPOTENCY_CACHE: Dict[str, str] = {}


async def execute_zca_delegate(
    orchestrator: Any,
    arguments: Dict[str, Any],
    mcp_req_id: str,
) -> str:
    """Executes zca_delegate in-process with provider narrowing, depth guard, idempotency, and execution-start timeout."""
    prompt = arguments.get("prompt", "")
    if not prompt:
        return "Ошибка: параметр 'prompt' обязателен."
    depth = int(arguments.get("depth") or 0)
    max_depth = int(arguments.get("max_depth") or 3)
    if depth > max_depth:
        return json.dumps({
            "status": "MAX_DEPTH_EXCEEDED",
            "error": f"Глубина делегирования {depth} превышает max_depth={max_depth}.",
        }, ensure_ascii=False)

    idem_key = str(arguments.get("idempotency_key") or "").strip()
    if idem_key and idem_key in _DELEGATE_IDEMPOTENCY_CACHE:
        return _DELEGATE_IDEMPOTENCY_CACHE[idem_key]

    context = arguments.get("context", "") or ""
    profile = (arguments.get("profile") or "fast").strip().lower()
    pre_decomposed = bool(arguments.get("pre_decomposed", False))
    full_prompt = f"{prompt}\n\nКонтекст:\n{context}" if context.strip() else prompt
    if pre_decomposed:
        full_prompt = f"[PRE_DECOMPOSED]\n{full_prompt}"

    from core.config import ExecutionProfile, config as app_cfg
    eff_policy = getattr(orchestrator, "execution_policy", None) or getattr(app_cfg, "execution", None)
    prof_val = getattr(getattr(eff_policy, "profile", None), "value", str(getattr(eff_policy, "profile", "web_local"))).lower()
    if prof_val == ExecutionProfile.LOCAL_ONLY.value:
        active_profile_allowed = {"ollama", "mock"}
    elif prof_val == ExecutionProfile.WEB_ONLY.value:
        active_profile_allowed = {"chrome_bridge", "gemini", "mock"}
    elif prof_val in (ExecutionProfile.WEB_LOCAL.value, ExecutionProfile.HYBRID.value):
        active_profile_allowed = {"chrome_bridge", "gemini", "ollama", "mock"}
    elif prof_val == ExecutionProfile.API_MIXED.value:
        active_profile_allowed = {"chrome_bridge", "gemini", "google_api", "ollama", "mock", "external_api"}
    else:
        active_profile_allowed = {"chrome_bridge", "gemini", "google_api", "ollama", "mock", "external_api", "anthropic_paid"}

    parent_raw = arguments.get("parent_allowed_providers")
    parent_allowed = {str(p).strip().lower() for p in parent_raw} if isinstance(parent_raw, list) and parent_raw else active_profile_allowed
    child_req_raw = arguments.get("allowed_providers")
    child_requested = {str(p).strip().lower() for p in child_req_raw} if isinstance(child_req_raw, list) and child_req_raw else parent_allowed

    effective_allowed = child_requested.intersection(parent_allowed).intersection(active_profile_allowed)
    if isinstance(child_req_raw, list) and child_req_raw and not effective_allowed:
        return json.dumps({
            "status": "PROVIDER_NOT_ALLOWED",
            "error": f"Запрошенные провайдеры {sorted(child_requested)} не входят в пересечение с родителем и профилем '{prof_val}'.",
            "allowed_providers": sorted(parent_allowed.intersection(active_profile_allowed)),
        }, ensure_ascii=False)

    timeout_s = float(arguments.get("timeout_seconds") or 360.0)
    task_class = (arguments.get("task_class") or "auto").strip().lower()
    if hasattr(orchestrator, "route"):
        res_obj = await orchestrator.route(
            full_prompt,
            profile=profile,
            allowed_providers=effective_allowed,
            req_id=mcp_req_id,
            timeout_s=timeout_s,
            task_class=task_class,
        )
        if res_obj.get("status") == "PROVIDER_NOT_ALLOWED":
            return json.dumps(res_obj, ensure_ascii=False)
        out_text = str(res_obj.get("text") or "")
    else:
        out_text = await _run_offload_query("zca_delegate", full_prompt, profile, mcp_req_id)

    if idem_key:
        _DELEGATE_IDEMPOTENCY_CACHE[idem_key] = out_text
    return out_text


async def _run_offload_query(
    tool_name: str,
    prompt: str,
    profile: str,
    mcp_req_id: str,
) -> str:
    """Executes an offloaded prompt through orchestrator (with DLP shield) and logs to ActivityTracker."""
    global _orchestrator
    target_model = await _resolve_offload_model_async(_orchestrator, profile)
    action_name = f"mcp.{tool_name}"
    activity_tracker.log_event(
        req_id=mcp_req_id,
        status="started",
        source="MCP",
        action=action_name,
        requested_model=target_model,
    )
    try:
        res = await asyncio.wait_for(
            _orchestrator.query(prompt, target_model, req_id=mcp_req_id),
            timeout=360.0,
        )
        if activity_tracker.is_request_active(mcp_req_id):
            activity_tracker.log_event(
                req_id=mcp_req_id,
                status="done",
                source="MCP",
                action=action_name,
                requested_model=target_model,
                actual_model=target_model,
                provider="mcp",
                channel="MCP",
            )
        return res
    except asyncio.TimeoutError:
        logger.error(f"[MCP] Timeout executing tool '{tool_name}' after 360s")
        activity_tracker.log_event(
            req_id=mcp_req_id,
            status="error",
            source="MCP",
            action=action_name,
            requested_model=target_model,
            error="Timeout after 360s",
        )
        return f"[TIMEOUT] Превышено время ожидания инструмента '{tool_name}' (360s)."
    except Exception as exc:
        if activity_tracker.is_request_active(mcp_req_id):
            activity_tracker.log_event(
                req_id=mcp_req_id,
                status="error",
                source="MCP",
                action=action_name,
                requested_model=target_model,
                error=str(exc),
            )
        raise


async def _run_with_mcp_progress(
    coro,
    tool_name: str,
    session_id: Optional[str] = None,
    progress_token: Optional[Any] = None,
    timeout_s: float = 600.0,
    interval_s: float = 10.0,
):
    """Runs a long MCP coroutine while emitting periodic notifications/progress keep-alives."""
    started = time.monotonic()
    token = progress_token if progress_token is not None else f"zca-{tool_name}"
    stop_evt = asyncio.Event()

    async def _keepalive_loop():
        tick = 0
        while not stop_evt.is_set():
            try:
                await asyncio.wait_for(stop_evt.wait(), timeout=interval_s)
                break
            except asyncio.TimeoutError:
                pass
            tick += 1
            elapsed = int(time.monotonic() - started)
            live = activity_tracker.get_state() or {}
            stage = live.get("action") or tool_name
            model = live.get("actual_model") or live.get("requested_model") or ""
            msg = f"[{elapsed}s] {stage}" + (f" ({model})" if model else "")
            logger.info(f"[MCP Progress] {tool_name}: {msg}")
            if session_id and session_id in active_sessions:
                notif = {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": token,
                        "progress": min(99, tick * 10),
                        "total": 100,
                        "message": msg,
                    },
                }
                await active_sessions[session_id].put(notif)

    hb_task = asyncio.create_task(_keepalive_loop())
    try:
        return await asyncio.wait_for(coro, timeout=timeout_s)
    finally:
        stop_evt.set()
        hb_task.cancel()
        try:
            await hb_task
        except asyncio.CancelledError:
            pass


async def _run_cascade_job(job_id: str, task: str) -> None:
    """Executes an asynchronous cascade_architect job in the background."""
    job = _cascade_jobs.get(job_id)
    if not job:
        return
    timeout_s = float(os.getenv("ZCA_CASCADE_TIMEOUT_S", "600"))
    try:
        job["stage"] = "running_cascade"
        job["updated_at"] = time.time()
        res = await asyncio.wait_for(
            _orchestrator.query(task, "cascade:architect", req_id=job_id),
            timeout=timeout_s,
        )
        job["status"] = "done"
        job["stage"] = "completed"
        job["result"] = res
        job["updated_at"] = time.time()
        if activity_tracker.is_request_active(job_id):
            activity_tracker.log_event(
                req_id=job_id, status="done", source="MCP",
                action="mcp.start_cascade", requested_model="cascade:architect",
                actual_model="cascade:architect", provider="mcp", channel="MCP",
            )
    except asyncio.CancelledError:
        job["status"] = "stopped"
        job["stage"] = "stopped"
        job["error"] = "Остановлено пользователем"
        job["updated_at"] = time.time()
        logger.warning(f"[MCP] Async cascade job '{job_id}' cancelled by user")
    except asyncio.TimeoutError:
        job["status"] = "error"
        job["stage"] = "timeout"
        job["error"] = f"Timeout after {int(timeout_s)}s"
        job["updated_at"] = time.time()
        logger.error(f"[MCP] Async cascade job '{job_id}' timed out after {int(timeout_s)}s")
    except Exception as exc:
        job["status"] = "error"
        job["stage"] = "failed"
        job["error"] = str(exc)
        job["updated_at"] = time.time()
        logger.error(f"[MCP] Async cascade job '{job_id}' failed: {exc}")
    finally:
        _cascade_tasks.pop(job_id, None)


async def _run_autonomous_pipeline_job(job_id: str, task: str, workspace_dir: str) -> None:
    """Executes AutonomousPipeline in the background and supports waiting_for_user Q&A."""
    from core.pipeline import AutonomousPipeline

    job = _pipeline_jobs.get(job_id)
    if not job:
        return

    def _on_status(evt: Dict[str, Any]) -> None:
        step = evt.get("step", job.get("step"))
        job["step"] = step
        job["tier"] = evt.get("tier", job.get("tier", 0))
        job["module"] = evt.get("module", "")
        if step == "waiting_for_user":
            job["status"] = "waiting_for_user"
        msg = evt.get("message") or ""
        if msg:
            logs = job.setdefault("logs", [])
            logs.append(f"[{job['step']}|tier_{job['tier']}] {msg}")
            if len(logs) > 30:
                del logs[:-30]
        if evt.get("file"):
            af = job.setdefault("active_files", [])
            f_str = str(evt["file"])
            if f_str not in af:
                af.append(f_str)
                if len(af) > 12:
                    del af[:-12]
        job["updated_at"] = time.time()

        # Stream real-time MCP progress & logging notifications to connected IDE clients
        prog_pct = int(evt.get("progress") or _STAGE_PROGRESS_PCT.get(str(step).lower(), min(95, 20 + int(job.get("tier", 0)) * 18)))
        local_vram = _get_local_vram_summary()
        vram_tag = f" | {local_vram['label']}" if local_vram.get("label") else ""
        sav_tok = int(analytics.get_summary().get("tokens_saved", 0) or 0)
        ch_model = evt.get("model") or evt.get("channel") or f"tier_{job['tier']}"
        prog_msg = f"[{job['step']}] {evt.get('file') or job.get('module') or ''} ({ch_model}{vram_tag}) · saved={sav_tok} tok"
        try:
            loop = asyncio.get_running_loop()
            tok = job.get("_progress_token") or job_id
            sid = job.get("_session_id")
            loop.create_task(
                send_mcp_notification(
                    "notifications/progress",
                    {
                        "progressToken": tok,
                        "progress": prog_pct,
                        "total": 100,
                        "message": prog_msg.strip(),
                    },
                    session_id=sid,
                )
            )
            loop.create_task(
                send_mcp_notification(
                    "notifications/message",
                    {
                        "level": "info",
                        "logger": "zero-copy-agent",
                        "data": msg or prog_msg.strip(),
                    },
                    session_id=sid,
                )
            )
        except Exception:
            pass

    async def _ask_user(questions: list[str]) -> str:
        reply_evt = asyncio.Event()
        job["status"] = "waiting_for_user"
        job["questions"] = questions
        job["_reply_event"] = reply_evt
        job["updated_at"] = time.time()
        await reply_evt.wait()
        job["status"] = "running"
        job["questions"] = []
        return str(job.get("_user_answer") or "делай на свой вкус")

    try:
        pipe = AutonomousPipeline(_orchestrator, status_cb=_on_status, ask_user_cb=_ask_user)
        res = await pipe.run(task=task, workspace_dir=workspace_dir, req_id=job_id)
        job["status"] = res.get("status", "approved")
        job["result"] = res
        job["routing_decisions"] = res.get("routing_decisions", [])
        job["downgraded"] = bool(res.get("downgraded", False))
        job["compute_owner"] = res.get("compute_owner", "zca")
        job["fallback_reason"] = res.get("fallback_reason")
        job["needs_polish"] = bool(res.get("needs_polish", False))
        job["polish_hints"] = list(res.get("polish_hints") or [])
        job["orchestration_mode"] = res.get("orchestration_mode")
        if res.get("status") == "fallback_to_ide" and res.get("fallback_reason"):
            job["ide_notice"] = (
                f"Конвейер ZCA исчерпал доступные каналы (причина: {res['fallback_reason']}), "
                f"дальнейшая генерация выполняется силами IDE."
            )
        job["updated_at"] = time.time()
    except asyncio.CancelledError:
        job["status"] = "stopped"
        job["step"] = "stopped"
        job["error"] = "Остановлено пользователем"
        job.setdefault("logs", []).append("[stopped] Остановлено пользователем")
        job["updated_at"] = time.time()
        logger.warning(f"[MCP] Autonomous pipeline job '{job_id}' cancelled by user")
    except Exception as exc:
        err_str = str(exc)
        low_err = err_str.lower()
        is_channel_exhausted = any(
            k in low_err
            for k in (
                "cooldown",
                "кулдаун",
                "timeout",
                "таймаут",
                "rate limit",
                "quota",
                "unavailable",
                "permission denied",
                "исчерпаны",
                "каскада",
                "watchdog",
            )
        )
        from core.config import is_ide_enabled
        antigravity_allowed = is_ide_enabled("antigravity")
        route_to_ide = bool(is_channel_exhausted and antigravity_allowed)
        job["status"] = "fallback_to_ide" if route_to_ide else "failed"
        job["error"] = err_str
        job["compute_owner"] = "ide_fallback" if route_to_ide else "zca"
        job["fallback_reason"] = (
            err_str
            if route_to_ide
            else ("Подключение к Antigravity отключено пользователем" if is_channel_exhausted else None)
        )
        if route_to_ide:
            job["ide_notice"] = (
                f"Конвейер ZCA исчерпал доступные каналы (причина: {err_str}), "
                f"дальнейшая генерация выполняется силами IDE."
            )
            try:
                from core.agent_bus import build_ide_handoff_payload
                job["ide_handoff"] = build_ide_handoff_payload(
                    workspace_dir=workspace_dir,
                    target_files=list(job.get("active_files") or []),
                    reason=err_str,
                    last_error=err_str,
                    task_id=job_id,
                )
            except Exception as handoff_exc:
                logger.debug(f"[MCP] Failed to build IDE handoff envelope: {handoff_exc}")
            activity_tracker.set_ide_fallback_notice(err_str, job_id=job_id)
            activity_tracker.log_event(
                req_id=job_id,
                status="info",
                source="MCP",
                action="fallback_to_ide",
                provider="antigravity",
                channel="Antigravity IDE",
                contour="google:antigravity",
                role_tag="architect",
                detail=err_str,
            )
            logger.warning(f"[ZCA -> IDE Fallback] [google:antigravity] {err_str}")
        job["logs"].append(f"[{job['status']}] {err_str}")
        job["updated_at"] = time.time()
        logger.error(f"[MCP] Autonomous pipeline job '{job_id}' failed: {exc}")
    finally:
        _pipeline_tasks.pop(job_id, None)


async def execute_tool(
    name: str,
    arguments: Optional[Dict[str, Any]],
    session_id: Optional[str] = None,
    progress_token: Optional[Any] = None,
) -> str:
    """Executes the requested tool and returns the text response."""
    global _orchestrator
    if not _orchestrator:
        return "[ERROR] Ошибка: Оркестратор шлюза не инициализирован."

    arguments = arguments or {}
    mcp_req_id = f"mcp-{uuid.uuid4().hex[:8]}"

    if name == "start_cascade":
        task = arguments.get("task", "")
        if not task:
            return json.dumps({"status": "error", "error": "Параметр 'task' обязателен."}, ensure_ascii=False)
        job_id = f"job-{uuid.uuid4().hex[:8]}"
        now = time.time()
        _cascade_jobs[job_id] = {
            "job_id": job_id,
            "status": "running",
            "stage": "queued",
            "started_at": now,
            "updated_at": now,
            "result": None,
            "error": None,
        }
        activity_tracker.log_event(
            req_id=job_id, status="started", source="MCP",
            action="mcp.start_cascade", requested_model="cascade:architect",
        )
        _cascade_tasks[job_id] = asyncio.create_task(_run_cascade_job(job_id, task))
        return json.dumps(
            {
                "job_id": job_id,
                "status": "running",
                "message": "Каскад запущен в фоне. Проверяйте прогресс через get_cascade_status.",
            },
            ensure_ascii=False,
        )

    elif name == "get_cascade_status":
        job_id = str(arguments.get("job_id") or "").strip()
        job = _cascade_jobs.get(job_id)
        if not job:
            return json.dumps(
                {"job_id": job_id, "status": "not_found", "error": f"Задача '{job_id}' не найдена."},
                ensure_ascii=False,
            )
        live = activity_tracker.get_state() or {}
        elapsed_s = round(time.time() - float(job["started_at"]), 1)
        payload = {
            "job_id": job["job_id"],
            "status": job["status"],
            "stage": live.get("action") if job["status"] == "running" and live.get("active") else job["stage"],
            "active_model": live.get("actual_model") or live.get("requested_model") if job["status"] == "running" else None,
            "elapsed_s": elapsed_s,
            "result": job["result"],
            "error": job["error"],
        }
        return json.dumps(payload, ensure_ascii=False)

    elif name == "start_autonomous_pipeline":
        task = str(arguments.get("task") or "").strip()
        workspace_dir = str(arguments.get("workspace_dir") or ".").strip()
        if not task:
            return json.dumps({"status": "error", "error": "Параметр 'task' обязателен."}, ensure_ascii=False)
        job_id = f"pipe-{uuid.uuid4().hex[:8]}"
        now = time.time()
        _pipeline_jobs[job_id] = {
            "job_id": job_id,
            "status": "running",
            "step": "queued",
            "tier": 0,
            "module": "",
            "logs": ["[queued] Задача поставлена в очередь"],
            "started_at": now,
            "updated_at": now,
            "result": None,
            "error": None,
            "_session_id": session_id,
            "_progress_token": progress_token or job_id,
            "active_files": [],
        }
        _pipeline_tasks[job_id] = asyncio.create_task(_run_autonomous_pipeline_job(job_id, task, workspace_dir))
        return json.dumps({"job_id": job_id, "status": "running"}, ensure_ascii=False)

    elif name == "get_pipeline_status":
        job_id = str(arguments.get("job_id") or "").strip()
        job = _pipeline_jobs.get(job_id)
        if not job:
            return json.dumps(
                {"job_id": job_id, "status": "not_found", "error": f"Задача '{job_id}' не найдена."},
                ensure_ascii=False,
            )
        res_obj = job.get("result") or {}
        compute_owner = job.get("compute_owner") or res_obj.get("compute_owner") or ("ide_fallback" if job["status"] == "fallback_to_ide" else "zca")
        fb_reason = job.get("fallback_reason") or res_obj.get("fallback_reason")
        ide_notice = job.get("ide_notice") or (
            f"Конвейер ZCA исчерпал доступные каналы (причина: {fb_reason}), дальнейшая генерация выполняется силами IDE."
            if compute_owner == "ide_fallback" and fb_reason
            else None
        )
        return json.dumps(
            {
                "job_id": job["job_id"],
                "status": job["status"],
                "step": job["step"],
                "tier": job["tier"],
                "module": job.get("module", ""),
                "questions": job.get("questions", []),
                "elapsed_s": round(time.time() - float(job["started_at"]), 1),
                "recent_logs": job.get("logs", [])[-10:],
                "routing_decisions": job.get("routing_decisions", [])[-15:],
                "downgraded": bool(job.get("downgraded", False)),
                "compute_owner": compute_owner,
                "fallback_reason": fb_reason,
                "ide_notice": ide_notice,
                "orchestration_mode": job.get("orchestration_mode") or res_obj.get("orchestration_mode"),
                "needs_polish": bool(job.get("needs_polish") or res_obj.get("needs_polish")),
                "polish_hints": job.get("polish_hints") or res_obj.get("polish_hints") or [],
                "result": job["result"],
                "error": job["error"],
            },
            ensure_ascii=False,
        )

    elif name == "reply_to_pipeline":
        job_id = str(arguments.get("job_id") or "").strip()
        answer = str(arguments.get("answer") or "делай на свой вкус").strip()
        job = _pipeline_jobs.get(job_id)
        if not job:
            return json.dumps({"job_id": job_id, "status": "not_found"}, ensure_ascii=False)
        job["_user_answer"] = answer
        job["user_answer"] = answer
        if job.get("status") == "waiting_for_user":
            job["status"] = "running"
        job["updated_at"] = time.time()
        job["logs"].append(f"[user_reply] {answer[:120]}")
        evt = job.get("_reply_event")
        if evt is not None:
            evt.set()
        return json.dumps({"job_id": job_id, "status": "resumed", "answer": answer}, ensure_ascii=False)

    elif name == "cascade_architect":
        task = arguments.get("task", "")
        if not task:
            return "Ошибка: параметр 'task' обязателен."
        activity_tracker.log_event(
            req_id=mcp_req_id, status="started", source="MCP",
            action="mcp.cascade_architect", requested_model="cascade:architect",
        )
        cascade_timeout = float(os.getenv("ZCA_CASCADE_TIMEOUT_S", "600"))
        try:
            res = await _run_with_mcp_progress(
                _orchestrator.query(task, "cascade:architect", req_id=mcp_req_id),
                tool_name=name,
                session_id=session_id,
                progress_token=progress_token,
                timeout_s=cascade_timeout,
                interval_s=10.0,
            )
            if activity_tracker.is_request_active(mcp_req_id):
                activity_tracker.log_event(
                    req_id=mcp_req_id, status="done", source="MCP",
                    action="mcp.cascade_architect", requested_model="cascade:architect",
                    actual_model="cascade:architect", provider="mcp", channel="MCP",
                )
            return res
        except asyncio.TimeoutError:
            logger.error(f"[MCP] Timeout executing tool '{name}' after {int(cascade_timeout)}s")
            activity_tracker.log_event(
                req_id=mcp_req_id, status="error", source="MCP",
                action="mcp.cascade_architect", requested_model="cascade:architect",
                error=f"Timeout after {int(cascade_timeout)}s",
            )
            return f"[TIMEOUT] Превышено время ожидания ответа инструмента 'cascade_architect' (таймаут {int(cascade_timeout)} секунд). Используйте start_cascade + get_cascade_status для фонового выполнения."
        except Exception as exc:
            if activity_tracker.is_request_active(mcp_req_id):
                activity_tracker.log_event(
                    req_id=mcp_req_id, status="error", source="MCP",
                    action="mcp.cascade_architect", requested_model="cascade:architect",
                    error=str(exc),
                )
            raise

    elif name == "local_gpu_code":
        prompt = arguments.get("prompt", "")
        model = arguments.get("model", "qwen2.5-coder:14b")
        if not prompt:
            return "Ошибка: параметр 'prompt' обязателен."
        activity_tracker.log_event(
            req_id=mcp_req_id, status="started", source="MCP",
            action="mcp.local_gpu_code", requested_model=f"ollama/{model}",
        )
        try:
            res = await _orchestrator.query(prompt, f"ollama/{model}", req_id=mcp_req_id)
            if activity_tracker.is_request_active(mcp_req_id):
                activity_tracker.log_event(
                    req_id=mcp_req_id, status="done", source="MCP",
                    action="mcp.local_gpu_code", requested_model=f"ollama/{model}",
                    actual_model=model, provider="ollama", channel="Local GPU",
                )
            return res
        except Exception as exc:
            if activity_tracker.is_request_active(mcp_req_id):
                activity_tracker.log_event(
                    req_id=mcp_req_id, status="error", source="MCP",
                    action="mcp.local_gpu_code", requested_model=f"ollama/{model}",
                    error=str(exc),
                )
            raise

    elif name == "gemini_deep_analysis":
        prompt = arguments.get("prompt", "")
        if not prompt:
            return "Ошибка: параметр 'prompt' обязателен."
        target_model = _resolve_gemini_analysis_model(_orchestrator, arguments.get("model"))
        activity_tracker.log_event(
            req_id=mcp_req_id, status="started", source="MCP",
            action="mcp.gemini_deep_analysis", requested_model=target_model,
        )
        try:
            res = await asyncio.wait_for(
                _orchestrator.query(prompt, target_model, req_id=mcp_req_id),
                timeout=360.0
            )
            if activity_tracker.is_request_active(mcp_req_id):
                activity_tracker.log_event(
                    req_id=mcp_req_id, status="done", source="MCP",
                    action="mcp.gemini_deep_analysis", requested_model=target_model,
                    actual_model=target_model, provider="google", channel="MCP",
                )
            return res
        except asyncio.TimeoutError:
            logger.error(f"[MCP] Timeout executing tool '{name}' after 360s")
            activity_tracker.log_event(
                req_id=mcp_req_id, status="error", source="MCP",
                action="mcp.gemini_deep_analysis", requested_model=target_model,
                error="Timeout after 360s",
            )
            return "[TIMEOUT] Превышено время ожидания ответа инструмента 'gemini_deep_analysis' (таймаут 360 секунд). Попробуйте повторить запрос с более компактным промптом."
        except Exception as exc:
            if activity_tracker.is_request_active(mcp_req_id):
                activity_tracker.log_event(
                    req_id=mcp_req_id, status="error", source="MCP",
                    action="mcp.gemini_deep_analysis", requested_model=target_model,
                    error=str(exc),
                )
            raise

    elif name == "get_token_savings":
        activity_tracker.log_event(
            req_id=mcp_req_id, status="started", source="MCP",
            action="mcp.get_token_savings", requested_model="get_token_savings",
            actual_model="get_token_savings", provider="mcp", channel="MCP",
        )
        summary = analytics.get_summary()
        local_status = "Офлайн [OFFLINE]"
        if _orchestrator and getattr(_orchestrator, "ollama", None):
            try:
                if await _orchestrator.ollama.is_authenticated():
                    models = await _orchestrator.ollama.list_models()
                    if models:
                        local_status = f"{models[0]} (Онлайн [OK])"
                    else:
                        local_status = "Ollama активен (0 моделей) [OFFLINE]"
            except Exception:
                pass
        activity_tracker.log_event(
            req_id=mcp_req_id, status="done", source="MCP",
            action="mcp.get_token_savings", requested_model="get_token_savings",
            actual_model="get_token_savings", provider="mcp", channel="MCP",
        )
        return (
            f"**Метрики экономии Zero-Copy Agent:**\n"
            f"- Сэкономлено на API: **${summary.get('total_saved_usd', 0.0):.2f}** (Сегодня: ${summary.get('today_saved_usd', 0.0):.2f})\n"
            f"- Всего токенов: **{summary.get('total_tokens', 0):,}**\n"
            f"- Запросов выполнено: **{summary.get('total_requests', 0)}**\n"
            f"- Локальный GPU: **{local_status}**"
        )

    elif name == "compress_code_context":
        activity_tracker.log_event(
            req_id=mcp_req_id, status="started", source="MCP",
            action="mcp.compress_code_context", requested_model="compress_code_context",
            actual_model="compress_code_context", provider="mcp", channel="MCP",
        )
        code = arguments.get("code", "")
        compressed, orig_t, comp_t = compressor.compress_text(code)
        saved = orig_t - comp_t
        pct = (saved / orig_t * 100) if orig_t > 0 else 0
        activity_tracker.log_event(
            req_id=mcp_req_id, status="done", source="MCP",
            action="mcp.compress_code_context", requested_model="compress_code_context",
            actual_model="compress_code_context", provider="mcp", channel="MCP",
        )
        return (
            f"**Результат L1-сжатия:**\n"
            f"- До: ~{orig_t} токенов | После: ~{comp_t} токенов | Сэкономлено: {saved} токенов ({pct:.1f}%)\n\n"
            f"```\n{compressed}\n```"
        )

    elif name == "plan_and_execute_task":
        goal = arguments.get("goal", "")
        workspace_dir = arguments.get("workspace_dir")
        resume = arguments.get("resume", True)
        if not goal:
            return "Ошибка: параметр 'goal' обязателен."
        activity_tracker.log_event(
            req_id=mcp_req_id, status="started", source="MCP",
            action="mcp.plan_and_execute_task", requested_model="plan_and_execute_task",
            actual_model="dag-planner", provider="mcp", channel="MCP",
        )
        try:
            res = await asyncio.wait_for(
                _orchestrator.plan_and_execute_task(goal, workspace_dir=workspace_dir, resume=resume),
                timeout=300.0
            )
            activity_tracker.log_event(
                req_id=mcp_req_id, status="done", source="MCP",
                action="mcp.plan_and_execute_task", requested_model="plan_and_execute_task",
                actual_model="dag-planner", provider="mcp", channel="MCP",
            )
            return res
        except asyncio.TimeoutError:
            logger.error(f"[MCP] Timeout executing tool '{name}' after 300s")
            activity_tracker.log_event(
                req_id=mcp_req_id, status="error", source="MCP",
                action="mcp.plan_and_execute_task", requested_model="plan_and_execute_task",
                actual_model="dag-planner", provider="mcp", channel="MCP",
                error="Timeout after 300s",
            )
            return "[TIMEOUT] Выполнение крупной задачи превысило лимит 300 секунд. Прогресс сохранен в .zca/task_plan.json. Вы можете продолжить вызовом с resume=True."
        except Exception as exc:
            activity_tracker.log_event(
                req_id=mcp_req_id, status="error", source="MCP",
                action="mcp.plan_and_execute_task", requested_model="plan_and_execute_task",
                actual_model="dag-planner", provider="mcp", channel="MCP",
                error=str(exc),
            )
            raise

    elif name == "zca_delegate":
        if not _is_offloading_enabled(_orchestrator):
            return _OFFLOAD_DISABLED_RESPONSE
        return await execute_zca_delegate(_orchestrator, arguments, mcp_req_id)

    elif name == "zca_summarize_logs":
        if not _is_offloading_enabled(_orchestrator):
            return _OFFLOAD_DISABLED_RESPONSE
        raw_output = arguments.get("raw_output", "")
        if not raw_output:
            return "Ошибка: параметр 'raw_output' обязателен."
        focus = (arguments.get("focus") or "errors").strip()
        full_prompt = (
            f"Сделай краткую выжимку следующих логов или трейсбека (примерно до 15 строк). "
            f"Фокус анализа: {focus}.\n\n{raw_output}"
        )
        return await _run_offload_query("zca_summarize_logs", full_prompt, "fast", mcp_req_id)

    elif name == "zca_generate_tests":
        if not _is_offloading_enabled(_orchestrator):
            return _OFFLOAD_DISABLED_RESPONSE
        target_code = arguments.get("target_code", "")
        if not target_code:
            return "Ошибка: параметр 'target_code' обязателен."
        requirements = (arguments.get("requirements") or "").strip()
        profile = (arguments.get("profile") or "fast").strip().lower()
        if profile not in ("fast", "local"):
            profile = "fast"
        req_block = f"\n\nДополнительные требования:\n{requirements}" if requirements else ""
        full_prompt = (
            f"Напиши чистые unit-тесты на pytest для следующего кода.{req_block}\n\n```python\n{target_code}\n```"
        )
        return await _run_offload_query("zca_generate_tests", full_prompt, profile, mcp_req_id)

    elif name == "zca_rework_from_ide":
        from core.pipeline import execute_ide_rework
        res = await execute_ide_rework(
            workspace_dir=str(arguments.get("workspace_dir") or "."),
            target_file=str(arguments.get("target_file") or ""),
            issues=arguments.get("issues"),
            task_id=arguments.get("task_id"),
            current_code=arguments.get("current_code"),
            mode=arguments.get("mode"),
            max_reworks=arguments.get("max_reworks"),
            orchestrator=_orchestrator,
        )
        return json.dumps(res, ensure_ascii=False)

    elif name == "zca_status":
        summary = build_zca_status_summary(job_id=arguments.get("job_id"))
        return json.dumps(summary, ensure_ascii=False)

    elif name == "zca_get_diff":
        from core.agent_bus import build_compact_workspace_diff
        diff_res = build_compact_workspace_diff(
            workspace_dir=str(arguments.get("workspace_dir") or "."),
            max_chars=int(arguments.get("max_chars") or 8000),
            target_files=arguments.get("target_files"),
        )
        return json.dumps(diff_res, ensure_ascii=False)

    return f"Неизвестный инструмент: '{name}'"

async def handle_jsonrpc(req: Dict[str, Any], session_id: Optional[str] = None) -> Optional[Dict[str, Any]]:
    """Handles standard MCP JSON-RPC 2.0 messages."""
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params", {})

    logger.debug(f"[MCP] Handling method: {method} (id={req_id})")

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": "2024-11-05",
                "capabilities": {
                    "tools": {},
                    "logging": {},
                    "resources": {"subscribe": False, "listChanged": False},
                },
                "serverInfo": {
                    "name": "zero-copy-agent",
                    "version": __version__
                }
            }
        }

    elif method == "resources/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"resources": MCP_RESOURCES_MANIFEST},
        }

    elif method == "resources/read":
        uri = str(params.get("uri") or "")
        try:
            res_obj = read_mcp_resource(uri)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {"contents": [res_obj]},
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32002, "message": str(exc)},
            }

    elif method in ("notifications/initialized", "initialized"):
        logger.info("[MCP] Client initialized session successfully.")
        return None

    elif method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "tools": TOOLS_MANIFEST
            }
        }

    elif method == "tools/call":
        tool_name = params.get("name")
        arguments = params.get("arguments") or {}
        meta = params.get("_meta") if isinstance(params.get("_meta"), dict) else {}
        progress_token = meta.get("progressToken")
        try:
            result_text = await execute_tool(
                tool_name,
                arguments,
                session_id=session_id,
                progress_token=progress_token,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [
                        {
                            "type": "text",
                            "text": result_text
                        }
                    ]
                }
            }
        except Exception as e:
            logger.error(f"[MCP] Tool execution error ({tool_name}): {e}", exc_info=True)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {
                    "code": -32603,
                    "message": f"Ошибка исполнения инструмента: {str(e)}"
                }
            }

    elif method == "ping":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {}
        }

    # Unknown method
    if req_id is not None:
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {
                "code": -32601,
                "message": f"Метод не найден: {method}"
            }
        }
    return None

@mcp_router.get("/sse")
@mcp_router.get("/mcp/sse")
async def mcp_sse_endpoint(request: Request):
    """
    Standard Model Context Protocol (MCP) Server-Sent Events (SSE) connection endpoint.
    Used by Google Antigravity, Cursor, and Claude Desktop.
    """
    session_id = str(uuid.uuid4())
    queue = asyncio.Queue()
    active_sessions[session_id] = queue
    logger.info(f"[MCP] New SSE client connected: session {session_id}")
    activity_tracker.log_event(
        req_id=f"sse-{session_id[:8]}",
        status="info",
        source="MCP",
        action="mcp.sse",
        actual_model="sse",
        provider="mcp",
        channel="MCP",
        detail=f"SSE клиент подключён (session={session_id[:8]})",
    )

    async def event_generator():
        try:
            # 1. Send initial 'endpoint' event as mandated by MCP SSE specification
            endpoint_url = f"/messages?session_id={session_id}"
            yield f"event: endpoint\ndata: {endpoint_url}\n\n"

            # 2. Stream message events pushed to the queue
            while True:
                if await request.is_disconnected():
                    break
                try:
                    data = await asyncio.wait_for(queue.get(), timeout=10.0)
                    yield f"event: message\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"
                except asyncio.TimeoutError:
                    # Keep-alive comment ping
                    yield ": keep-alive\n\n"
        finally:
            active_sessions.pop(session_id, None)
            logger.info(f"[MCP] SSE client disconnected: session {session_id}")
            activity_tracker.log_event(
                req_id=f"sse-{session_id[:8]}",
                status="info",
                source="MCP",
                action="mcp.sse",
                actual_model="sse",
                provider="mcp",
                channel="MCP",
                detail=f"SSE клиент отключён (session={session_id[:8]})",
            )

    return StreamingResponse(
        event_generator(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no"
        }
    )

@mcp_router.post("/messages")
async def mcp_messages_endpoint(request: Request):
    """
    Receives JSON-RPC 2.0 messages from SSE-connected clients.
    """
    session_id = request.query_params.get("session_id") or request.query_params.get("sessionId")
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    response_msg = await handle_jsonrpc(body, session_id)

    # If connected to SSE session, forward response to the SSE stream
    if session_id and session_id in active_sessions and response_msg:
        await active_sessions[session_id].put(response_msg)

    # Also return response in HTTP body for maximum client compatibility
    if response_msg:
        return JSONResponse(status_code=200, content=response_msg)
    return Response(status_code=202)

@mcp_router.post("/mcp")
async def mcp_direct_jsonrpc(request: Request):
    """
    Stateless HTTP JSON-RPC endpoint for modern MCP clients.
    """
    try:
        body = await request.json()
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid JSON body")

    response_msg = await handle_jsonrpc(body)
    if response_msg:
        return JSONResponse(status_code=200, content=response_msg)
    return Response(status_code=204)
