"""
Native Model Context Protocol (MCP) Server for zero-copy-agent.
Provides an SSE-based and HTTP-based JSON-RPC 2.0 interface compliant with the MCP specification.
Enables Google Antigravity, Cursor IDE, Claude Desktop, and Cline to call zero-copy-agent tools.
"""
import asyncio
import json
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

# Reference to the orchestrator instance (injected from main.py)
_orchestrator = None

def init_mcp(orchestrator_instance):
    """Initializes the MCP router with the running HybridOrchestrator."""
    global _orchestrator
    _orchestrator = orchestrator_instance

TOOLS_MANIFEST = [
    {
        "name": "cascade_architect",
        "description": "Запускает замкнутый двухэтапный каскад 'Архитектор': Шаг 1 (проектирование системного плана через облачную модель/API-ключ) -> Шаг 2 (генерация чистого кода через локальную GPU Ollama или быструю модель).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task": {
                    "type": "string",
                    "description": "Описание архитектурной задачи, сервиса, функции или рефакторинга."
                }
            },
            "required": ["task"]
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
    }
]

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
        if getattr(getattr(_cfg, "policies", None), "auto_launch_ollama", True):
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
    return "gemini-3.5-flash-lite"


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
    return "gemini-3.5-flash-lite"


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
            timeout=180.0,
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
        logger.error(f"[MCP] Timeout executing tool '{tool_name}' after 180s")
        activity_tracker.log_event(
            req_id=mcp_req_id,
            status="error",
            source="MCP",
            action=action_name,
            requested_model=target_model,
            error="Timeout after 180s",
        )
        return f"[TIMEOUT] Превышено время ожидания инструмента '{tool_name}' (180s)."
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


async def execute_tool(name: str, arguments: Optional[Dict[str, Any]]) -> str:
    """Executes the requested tool and returns the text response."""
    global _orchestrator
    if not _orchestrator:
        return "[ERROR] Ошибка: Оркестратор шлюза не инициализирован."

    arguments = arguments or {}
    mcp_req_id = f"mcp-{uuid.uuid4().hex[:8]}"

    if name == "cascade_architect":
        task = arguments.get("task", "")
        if not task:
            return "Ошибка: параметр 'task' обязателен."
        activity_tracker.log_event(
            req_id=mcp_req_id, status="started", source="MCP",
            action="mcp.cascade_architect", requested_model="cascade:architect",
        )
        try:
            res = await asyncio.wait_for(
                _orchestrator.query(task, "cascade:architect", req_id=mcp_req_id),
                timeout=180.0
            )
            if activity_tracker.is_request_active(mcp_req_id):
                activity_tracker.log_event(
                    req_id=mcp_req_id, status="done", source="MCP",
                    action="mcp.cascade_architect", requested_model="cascade:architect",
                    actual_model="cascade:architect", provider="mcp", channel="MCP",
                )
            return res
        except asyncio.TimeoutError:
            logger.error(f"[MCP] Timeout executing tool '{name}' after 180s")
            activity_tracker.log_event(
                req_id=mcp_req_id, status="error", source="MCP",
                action="mcp.cascade_architect", requested_model="cascade:architect",
                error="Timeout after 180s",
            )
            return "[TIMEOUT] Превышено время ожидания ответа инструмента 'cascade_architect' (таймаут 180 секунд). Попробуйте разбить задачу на части или уменьшить число итераций каскада."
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
                timeout=180.0
            )
            if activity_tracker.is_request_active(mcp_req_id):
                activity_tracker.log_event(
                    req_id=mcp_req_id, status="done", source="MCP",
                    action="mcp.gemini_deep_analysis", requested_model=target_model,
                    actual_model=target_model, provider="google", channel="MCP",
                )
            return res
        except asyncio.TimeoutError:
            logger.error(f"[MCP] Timeout executing tool '{name}' after 180s")
            activity_tracker.log_event(
                req_id=mcp_req_id, status="error", source="MCP",
                action="mcp.gemini_deep_analysis", requested_model=target_model,
                error="Timeout after 180s",
            )
            return "[TIMEOUT] Превышено время ожидания ответа инструмента 'gemini_deep_analysis' (таймаут 180 секунд). Попробуйте повторить запрос с более компактным промптом."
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
        prompt = arguments.get("prompt", "")
        if not prompt:
            return "Ошибка: параметр 'prompt' обязателен."
        context = arguments.get("context", "") or ""
        profile = (arguments.get("profile") or "fast").strip().lower()
        full_prompt = f"{prompt}\n\nКонтекст:\n{context}" if context.strip() else prompt
        return await _run_offload_query("zca_delegate", full_prompt, profile, mcp_req_id)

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
                    "tools": {}
                },
                "serverInfo": {
                    "name": "zero-copy-agent",
                    "version": __version__
                }
            }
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
        try:
            result_text = await execute_tool(tool_name, arguments)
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
