"""
Ollama Local Inference Driver for zero-copy-agent.
Directly communicates with local Ollama runtime (http://127.0.0.1:11434).
Zero cloud tokens, ultra-low latency, and 100% offline-ready.
"""
import asyncio
import json
import os
import platform
import re
import time
import uuid
import logging
from typing import Any, AsyncGenerator, Dict, List, Optional, Tuple
import httpx
from core.drivers.base import BaseDriver
from core.providers import build_httpx_client_kwargs
from core.log_collector import log_local_llm


class LocalLLMRefusalError(RuntimeError):
    """Raised when a local model emits a safety/capability refusal instead of code."""


_REFUSAL_CODE_HINTS = (
    "```",
    "=== file:",
    "def ",
    "class ",
    "function ",
    "import ",
    "export ",
    "<!doctype",
    "<html",
)

_LLM_REFUSAL_MARKERS = (
    "i'm sorry, but i can't assist",
    "i'm sorry, i can't assist",
    "i cannot assist with that",
    "i can't assist with that",
    "i can't help with that",
    "i cannot help with that",
    "i apologize, but i cannot",
    "i cannot fulfill this request",
    "i can't fulfill this request",
    "i'm just a language model",
    "i am just a language model",
    "as an ai",
    "as a language model",
    "i don't understand and can't answer",
    "я не могу помочь с этим",
    "извините, но я не могу",
    "я просто языковая модель",
    "я всего лишь языковая модель",
    "как языковая модель",
    "как искусственный интеллект",
    "эта задача не для меня",
    "эта задача мне не под силу",
    "я не понимаю вас и не могу ответить",
    "я вас не понимаю и не могу ответить",
    "я не понимаю ваш запрос",
    "я не могу выполнить этот запрос",
    "я не могу ответить на этот запрос",
    "я пока не умею",
    "не могу помочь с этим запросом",
)


def _has_code_markers(text: str) -> bool:
    low = str(text or "").lower()
    if any(hint in low for hint in _REFUSAL_CODE_HINTS):
        return True
    stripped = str(text or "").strip()
    if (stripped.startswith("{") and stripped.endswith("}")) or (stripped.startswith("[") and stripped.endswith("]")):
        try:
            parsed = json.loads(stripped)
            if isinstance(parsed, (dict, list)) and len(parsed) > 0:
                return True
        except Exception:
            pass
    return False


_EMBEDDING_MODEL_MARKERS: Tuple[str, ...] = (
    "embed",
    "nomic-embed",
    "bge-",
    "mxbai-embed",
    "snowflake-arctic-embed",
    "e5-",
    "minilm",
)


def is_embedding_model(model_id: Optional[str]) -> bool:
    """Returns True if model_id identifies an embedding-only model unsuitable for /api/chat."""
    low = str(model_id or "").strip().lower()
    if low.startswith("ollama/"):
        low = low[len("ollama/"):]
    if not low:
        return False
    return any(marker in low for marker in _EMBEDDING_MODEL_MARKERS)


def detect_llm_refusal(text: str) -> Optional[str]:
    """Detects short non-code/non-JSON LLM refusal boilerplate from local or web models."""
    cleaned = str(text or "").strip()
    if not cleaned or len(cleaned) >= 480 or _has_code_markers(cleaned):
        return None
    low = cleaned.lower()
    for marker in _LLM_REFUSAL_MARKERS:
        if marker in low:
            return cleaned
    return None


def detect_memory_architecture(
    system: Optional[str] = None,
    machine: Optional[str] = None,
) -> Dict[str, Any]:
    """Detects host memory model without CUDA-specific checks (handles Apple Silicon Unified Memory)."""
    sys_name = str(system if system is not None else platform.system() or "").strip()
    mach_name = str(machine if machine is not None else platform.machine() or "").strip()
    is_apple_silicon = sys_name.lower() == "darwin" and mach_name.lower() in ("arm64", "aarch64")
    return {
        "system": sys_name or "unknown",
        "machine": mach_name or "unknown",
        "unified_memory": is_apple_silicon,
        "memory_mode": "unified_memory" if is_apple_silicon else "discrete_or_shared",
    }


def _match_ollama_ps_entry(models: Any, model_name: Optional[str]) -> Optional[Dict[str, Any]]:
    if not isinstance(models, list) or not models:
        return None
    target = str(model_name or "").strip()
    if target.lower().startswith("ollama/"):
        target = target[len("ollama/"):]
    if not target:
        for item in models:
            if isinstance(item, dict) and (item.get("name") or item.get("model")):
                return item
        return None

    target_low = target.lower()
    target_base = target_low.split(":", 1)[0]
    for item in models:
        if not isinstance(item, dict):
            continue
        cand = str(item.get("name") or item.get("model") or "").strip().lower()
        if cand == target_low:
            return item
    for item in models:
        if not isinstance(item, dict):
            continue
        cand = str(item.get("name") or item.get("model") or "").strip().lower()
        cand_base = cand.split(":", 1)[0]
        if cand_base == target_base and (
            target_low == target_base or cand == f"{target_base}:latest" or target_low == f"{cand_base}:latest"
        ):
            return item
    return None


def analyze_ollama_ps_placement(
    ps_payload: Optional[Dict[str, Any]],
    model_name: Optional[str] = None,
    *,
    profile: str = "auto",
    tok_per_sec: Optional[float] = None,
    system: Optional[str] = None,
    machine: Optional[str] = None,
) -> Dict[str, Any]:
    """Parses Ollama /api/ps payload into VRAM/RAM placement ratios, status label, and optional hint."""
    from core.config import normalize_local_llm_profile

    prof = normalize_local_llm_profile(profile)
    arch = detect_memory_architecture(system=system, machine=machine)
    unified = bool(arch["unified_memory"])
    clean_model = str(model_name or "").strip()
    if clean_model.lower().startswith("ollama/"):
        clean_model = clean_model[len("ollama/"):]

    speed_val: Optional[float] = None
    if tok_per_sec is not None:
        try:
            speed_val = round(max(0.0, float(tok_per_sec)), 2)
        except (TypeError, ValueError):
            speed_val = None

    if not isinstance(ps_payload, dict):
        hint = None
        if prof == "performance" and not unified and speed_val is not None and speed_val < 10.0:
            hint = (
                f"Модель {clean_model or 'ollama'} работает со скоростью {speed_val:.1f} tok/s "
                "(ниже 10 tok/s). Проверьте размер контекста (num_ctx) или выбор GPU в настройках Ollama."
            )
        return {
            "available": False,
            "model": clean_model or None,
            "placement": "unavailable",
            "status_label": "Недоступно",
            "vram_ratio": None,
            "ram_ratio": None,
            "size": 0,
            "size_vram": 0,
            "unified_memory": unified,
            "memory_mode": arch["memory_mode"],
            "profile": prof,
            "tok_per_sec": speed_val,
            "hint": hint,
        }

    entry = _match_ollama_ps_entry(ps_payload.get("models"), clean_model)
    if entry is None:
        hint = None
        if prof == "performance" and not unified and speed_val is not None and speed_val < 10.0:
            hint = (
                f"Модель {clean_model or 'ollama'} работает со скоростью {speed_val:.1f} tok/s "
                "(ниже 10 tok/s). Проверьте размер контекста (num_ctx) или выбор GPU в настройках Ollama."
            )
        return {
            "available": True,
            "model": clean_model or None,
            "placement": "idle",
            "status_label": "Модель не в памяти",
            "vram_ratio": None,
            "ram_ratio": None,
            "size": 0,
            "size_vram": 0,
            "unified_memory": unified,
            "memory_mode": arch["memory_mode"],
            "profile": prof,
            "tok_per_sec": speed_val,
            "hint": hint,
        }

    matched_name = str(entry.get("name") or entry.get("model") or clean_model or "ollama")
    try:
        size = max(0, int(entry.get("size") or 0))
    except (TypeError, ValueError):
        size = 0
    try:
        size_vram = max(0, int(entry.get("size_vram") or 0))
    except (TypeError, ValueError):
        size_vram = 0

    vram_ratio = round(max(0.0, min(100.0, (size_vram / size) * 100.0)), 1) if size > 0 else 0.0
    ram_ratio = round(max(0.0, 100.0 - vram_ratio), 1)

    if unified:
        placement = "unified_memory"
        status_label = "Unified Memory"
        hint = None
    else:
        if vram_ratio >= 99.5:
            placement = "gpu"
            status_label = "GPU (100% VRAM)"
        elif vram_ratio > 0.0:
            v_int = int(round(vram_ratio))
            r_int = max(0, 100 - v_int)
            placement = "hybrid"
            status_label = f"HYBRID ({v_int}% VRAM / {r_int}% RAM)"
        else:
            placement = "cpu_igpu"
            status_label = "CPU / iGPU (0% VRAM)"

        hint = None
        if prof == "performance" and (vram_ratio < 50.0 or (speed_val is not None and speed_val < 10.0)):
            speed_part = f", {speed_val:.1f} tok/s" if speed_val is not None else ""
            hint = (
                f"Модель {matched_name} работает частично/полностью на CPU/RAM "
                f"(VRAM: {int(round(vram_ratio))}%{speed_part}). "
                "Проверьте размер контекста (num_ctx) или выбор GPU в настройках Ollama."
            )

    return {
        "available": True,
        "model": matched_name,
        "placement": placement,
        "status_label": status_label,
        "vram_ratio": vram_ratio,
        "ram_ratio": ram_ratio,
        "size": size,
        "size_vram": size_vram,
        "unified_memory": unified,
        "memory_mode": arch["memory_mode"],
        "profile": prof,
        "tok_per_sec": speed_val,
        "hint": hint,
    }


def _compute_tok_per_sec(
    eval_count: Optional[Any],
    eval_duration_ns: Optional[Any],
    duration_ms: int,
) -> Optional[float]:
    try:
        cnt = int(eval_count) if eval_count is not None else 0
    except (TypeError, ValueError):
        return None
    if cnt <= 0:
        return None
    try:
        ns = int(eval_duration_ns) if eval_duration_ns is not None else 0
    except (TypeError, ValueError):
        ns = 0
    if ns > 0:
        return round(cnt / (ns / 1_000_000_000.0), 2)
    if duration_ms > 0:
        return round(cnt / (duration_ms / 1000.0), 2)
    return None


def _inspect_ollama_start(
    model: str,
    prompt_text: str,
    stage: str = "local_gpu",
    role_tag: Optional[str] = None,
) -> str:
    req_id = f"ol-{uuid.uuid4().hex[:12]}"
    try:
        from core.browser_session import web_session_inspector
        web_session_inspector.record_start(
            req_id,
            account="ollama",
            model=model,
            prompt_text=prompt_text,
            stage=stage,
            task_id=req_id,
            channel="Local GPU",
            contour="local:ollama",
            role_tag=role_tag,
            tier=0,
        )
    except Exception:
        pass
    return req_id


def _inspect_ollama_finish(
    req_id: str,
    status: str,
    duration_ms: int,
    response_text: str = "",
    error: Optional[str] = None,
    tokens: Optional[int] = None,
    model: Optional[str] = None,
    metadata: Optional[Dict[str, Any]] = None,
) -> None:
    try:
        from core.browser_session import web_session_inspector
        web_session_inspector.record_finish(
            req_id,
            status=status,
            duration_ms=duration_ms,
            response_text=response_text,
            error=error,
            tokens=tokens,
            metadata=metadata,
        )
    except Exception:
        pass
    if model:
        _record_local_health(model=model, success=(status == "done"), latency_ms=duration_ms, error=error)


def _record_local_health(
    *,
    model: str,
    success: bool,
    latency_ms: Optional[float] = None,
    error: Optional[str] = None,
) -> None:
    try:
        from core.mesh import mesh
        if hasattr(mesh, "record_channel_call"):
            clean = str(model or "").strip()
            norm = clean if clean.startswith("ollama/") else f"ollama/{clean}"
            mesh.record_channel_call(
                "local:ollama",
                model=norm,
                success=success,
                latency_ms=latency_ms,
                error=error,
            )
    except Exception:
        pass

class OllamaDriver(BaseDriver):
    def __init__(self, base_url: str = "http://127.0.0.1:11434"):
        super().__init__(page=None)
        clean = (base_url or "http://127.0.0.1:11434").rstrip("/")
        if clean.lower().endswith("/v1"):
            clean = clean[:-3].rstrip("/")
        if not clean.startswith("http://") and not clean.startswith("https://"):
            clean = f"http://{clean}"
        clean = clean.replace("://0.0.0.0", "://127.0.0.1")
        self.base_url = clean
        self.default_model = "qwen2.5:0.5b"
        self.is_local = any(h in self.base_url for h in ("127.0.0.1", "localhost", "::1", "0.0.0.0"))
        self._proxy_mode = "direct" if self.is_local else "auto"
        self.max_parallel = max(1, int(os.getenv("ZCA_OLLAMA_MAX_PARALLEL", "1")))
        self._semaphore = asyncio.Semaphore(self.max_parallel)
        self._eco_semaphore = asyncio.Semaphore(1)
        self.last_placement_info: Optional[Dict[str, Any]] = None

    @classmethod
    def _get_active_local_profile(cls) -> Tuple[str, int]:
        from core.config import config as app_cfg, normalize_local_llm_eco_num_ctx, normalize_local_llm_profile

        exec_cfg = getattr(app_cfg, "execution", None)
        pol_cfg = getattr(app_cfg, "policies", None)
        raw_prof = getattr(exec_cfg, "local_llm_profile", None) or getattr(pol_cfg, "local_llm_profile", "auto")
        raw_ctx = getattr(exec_cfg, "local_llm_eco_num_ctx", None)
        if raw_ctx is None:
            raw_ctx = getattr(pol_cfg, "local_llm_eco_num_ctx", None)
        return normalize_local_llm_profile(raw_prof), normalize_local_llm_eco_num_ctx(raw_ctx)

    def _get_effective_semaphore(self, profile: Optional[str] = None) -> asyncio.Semaphore:
        from core.config import normalize_local_llm_profile

        active_prof, _ = self._get_active_local_profile()
        eff_prof = normalize_local_llm_profile(profile) if profile is not None else active_prof
        if eff_prof == "eco":
            return self._eco_semaphore
        return self._semaphore

    async def is_authenticated(self, force: bool = False) -> bool:
        """Returns True if local Ollama daemon is active and responsive."""
        if not force:
            from core.config import config as app_cfg, is_provider_enabled_by_policy
            ok, _ = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=app_cfg.execution)
            if not ok:
                return False
        try:
            tags_url = f"{self.base_url}/api/tags"
            kwargs = build_httpx_client_kwargs(self._proxy_mode, tags_url, 2.0)
            async with httpx.AsyncClient(**kwargs) as client:
                r = await client.get(tags_url)
                return r.status_code == 200
        except Exception:
            return False

    async def list_models(self, force: bool = False, include_embeddings: bool = True) -> List[str]:
        """Returns list of models installed locally in Ollama."""
        if not force:
            from core.config import config as app_cfg, is_provider_enabled_by_policy
            ok, _ = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=app_cfg.execution)
            if not ok:
                return []
        try:
            tags_url = f"{self.base_url}/api/tags"
            kwargs = build_httpx_client_kwargs(self._proxy_mode, tags_url, 3.0)
            async with httpx.AsyncClient(**kwargs) as client:
                r = await client.get(tags_url)
                if r.status_code == 200:
                    data = r.json()
                    models = [m.get("name") for m in data.get("models", []) if m.get("name")]
                    if not include_embeddings:
                        models = [m for m in models if not is_embedding_model(m)]
                    return models
        except Exception as e:
            logging.debug(f"[OLLAMA] list_models check failed: {e}")
        return []

    async def list_chat_models(self, force: bool = False) -> List[str]:
        """Returns installed Ollama models suitable for /api/chat (strictly excluding embedding models)."""
        return [m for m in await self.list_models(force=force, include_embeddings=True) if not is_embedding_model(m)]

    async def embed(
        self,
        text: str,
        model: str = "nomic-embed-text",
        timeout: float = 0.8,
        policy: Optional[Any] = None,
    ) -> Optional[List[float]]:
        """Computes text embedding via local Ollama /api/embeddings; strictly returns None in web_only."""
        from core.config import config as app_cfg, is_provider_enabled_by_policy
        ok, _ = is_provider_enabled_by_policy(
            provider="ollama",
            auth_type="local",
            policy=policy if policy is not None else getattr(app_cfg, "execution", None),
        )
        if not ok:
            return None
        clean_model = str(model or "nomic-embed-text").strip()
        if clean_model.startswith("ollama/"):
            clean_model = clean_model[len("ollama/"):]
        if not clean_model or not str(text or "").strip():
            return None
        url = f"{self.base_url}/api/embeddings"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, url, max(0.2, float(timeout)))
        if self.is_local:
            kwargs["trust_env"] = False
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                r = await client.post(url, json={"model": clean_model, "prompt": str(text)})
                if r.status_code != 200:
                    return None
                data = r.json()
                emb = data.get("embedding")
                if isinstance(emb, list) and emb:
                    return [float(x) for x in emb]
        except Exception as exc:
            logging.debug(f"[OLLAMA] embed failed for {clean_model}: {exc}")
        return None

    async def classify_json(
        self,
        prompt: str,
        model: str,
        timeout: float = 0.8,
        policy: Optional[Any] = None,
    ) -> Optional[Dict[str, Any]]:
        """Runs a tiny JSON-only local classification call via /api/chat; strictly returns None in web_only."""
        from core.config import config as app_cfg, is_provider_enabled_by_policy
        ok, _ = is_provider_enabled_by_policy(
            provider="ollama",
            auth_type="local",
            policy=policy if policy is not None else getattr(app_cfg, "execution", None),
        )
        if not ok:
            return None
        clean_model = str(model or "").strip()
        if clean_model.startswith("ollama/"):
            clean_model = clean_model[len("ollama/"):]
        if not clean_model:
            return None
        url = f"{self.base_url}/api/chat"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, url, max(0.2, float(timeout)))
        if self.is_local:
            kwargs["trust_env"] = False
        payload = {
            "model": clean_model,
            "messages": [{"role": "user", "content": str(prompt)}],
            "stream": False,
            "format": "json",
            "options": {"temperature": 0.0, "num_predict": 160},
        }
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                r = await client.post(url, json=payload)
                if r.status_code != 200:
                    return None
                data = r.json()
                msg = data.get("message") or {}
                raw_txt = str(msg.get("content") if isinstance(msg, dict) else data.get("response", "") or "").strip()
                if not raw_txt:
                    return None
                obj = json.loads(raw_txt)
                return obj if isinstance(obj, dict) else None
        except Exception as exc:
            logging.debug(f"[OLLAMA] classify_json failed for {clean_model}: {exc}")
        return None

    @staticmethod
    def is_thinking_model(model: Optional[str]) -> bool:
        """Detects reasoning/thinking models (e.g. deepseek-r1:14b) that emit <think> before content."""
        low = str(model or "").lower()
        return any(marker in low for marker in ("deepseek-r1", "qwq", "-r1:", "reasoning"))

    @classmethod
    def _build_ollama_options(
        cls,
        model: Optional[str] = None,
        max_tokens: Optional[int] = None,
        profile: Optional[str] = None,
        eco_num_ctx: Optional[int] = None,
    ) -> Dict[str, Any]:
        """Builds Ollama runtime options respecting local_llm_profile (auto/eco/performance)."""
        from core.config import normalize_local_llm_eco_num_ctx, normalize_local_llm_profile

        active_prof, active_eco_ctx = cls._get_active_local_profile()
        eff_prof = normalize_local_llm_profile(profile) if profile is not None else active_prof
        eff_eco_ctx = normalize_local_llm_eco_num_ctx(eco_num_ctx) if eco_num_ctx is not None else active_eco_ctx

        if eff_prof == "eco":
            num_ctx = eff_eco_ctx
        else:
            try:
                num_ctx = int(os.getenv("ZCA_OLLAMA_NUM_CTX", "8192"))
            except ValueError:
                num_ctx = 8192

        num_predict = int(max_tokens) if max_tokens and int(max_tokens) > 0 else 8192
        if cls.is_thinking_model(model):
            num_predict = max(num_predict, 2048)
        return {
            "num_ctx": num_ctx,
            "num_predict": num_predict,
            "temperature": 0.2,
        }

    async def inspect_model_placement(
        self,
        model: Optional[str] = None,
        *,
        timeout: float = 1.5,
        profile: Optional[str] = None,
        tok_per_sec: Optional[float] = None,
        system: Optional[str] = None,
        machine: Optional[str] = None,
    ) -> Dict[str, Any]:
        """Queries GET <base_url>/api/ps with short timeout and safe fallback for non-Ollama servers."""
        from core.config import normalize_local_llm_profile

        active_prof, _ = self._get_active_local_profile()
        eff_prof = normalize_local_llm_profile(profile) if profile is not None else active_prof
        ps_url = f"{self.base_url}/api/ps"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, ps_url, max(0.2, float(timeout)))
        if self.is_local:
            kwargs["trust_env"] = False
        ps_payload: Optional[Dict[str, Any]] = None
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.get(ps_url)
                if resp.status_code == 200:
                    parsed = resp.json()
                    if isinstance(parsed, dict):
                        ps_payload = parsed
        except Exception as exc:
            logging.debug(f"[OLLAMA] /api/ps unavailable at {ps_url}: {exc}")

        info = analyze_ollama_ps_placement(
            ps_payload,
            model_name=model,
            profile=eff_prof,
            tok_per_sec=tok_per_sec,
            system=system,
            machine=machine,
        )
        self.last_placement_info = info
        return info

    async def _finalize_placement_telemetry(
        self,
        model: str,
        *,
        duration_ms: int,
        eval_count: Optional[Any] = None,
        eval_duration_ns: Optional[Any] = None,
    ) -> Dict[str, Any]:
        tok_s = _compute_tok_per_sec(eval_count, eval_duration_ns, duration_ms)
        placement = await self.inspect_model_placement(model=model, timeout=1.5, tok_per_sec=tok_s)
        meta = {
            "model": model,
            "local_llm_profile": placement.get("profile"),
            "vram_placement": placement.get("placement"),
            "vram_placement_label": placement.get("status_label"),
            "vram_ratio": placement.get("vram_ratio"),
            "ram_ratio": placement.get("ram_ratio"),
            "unified_memory": placement.get("unified_memory"),
            "tok_per_sec": placement.get("tok_per_sec"),
            "placement_hint": placement.get("hint"),
        }
        speed_txt = f" speed={tok_s:.1f}tok/s" if tok_s is not None else ""
        log_local_llm(
            "INFO",
            f"[Ollama] Размещение {model}: {placement.get('status_label')}{speed_txt} (profile={placement.get('profile')})",
            meta=meta,
        )
        if placement.get("hint"):
            log_local_llm("WARN", f"[Ollama] {placement['hint']}", meta=meta)
        return meta

    async def unload_model(self, model: str) -> bool:
        """Unloads a model from Ollama VRAM immediately by sending keep_alive=0."""
        from core.config import config as app_cfg, is_provider_enabled_by_policy
        ok, _ = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=app_cfg.execution)
        if not ok:
            return False
        clean_model = (model or "").strip()
        if clean_model.startswith("ollama/"):
            clean_model = clean_model[len("ollama/"):]
        if not clean_model:
            return False

        url = f"{self.base_url}/api/generate"
        payload = {"model": clean_model, "prompt": "", "keep_alive": 0, "stream": False}
        kwargs = build_httpx_client_kwargs(self._proxy_mode, url, 10.0)
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                r = await client.post(url, json=payload)
                r.raise_for_status()
            log_local_llm("INFO", f"[Ollama] Выгружена модель из VRAM: {clean_model} (keep_alive=0)")
            return True
        except Exception as exc:
            log_local_llm("WARN", f"[Ollama] Не удалось выгрузить {clean_model}: {exc}")
            return False

    async def _pull_model_via_cli(
        self,
        clean_model: str,
        progress_cb=None,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> bool:
        """Fallback pull via `ollama pull <model>` CLI if HTTP /api/pull returned connection/HTTP error."""
        import subprocess
        import sys
        from core.ollama_launcher import ollama_launcher

        exe = ollama_launcher.find_executable()
        if exe is None:
            return False

        env = os.environ.copy()
        host_val = self.base_url.replace("http://", "").replace("https://", "").rstrip("/")
        if host_val:
            env.setdefault("OLLAMA_HOST", host_val)

        kwargs: Dict[str, Any] = {
            "stdout": asyncio.subprocess.PIPE,
            "stderr": asyncio.subprocess.STDOUT,
            "env": env,
        }
        if sys.platform == "win32":
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)

        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(str(exe), "pull", clean_model, **kwargs)
            last_lines: List[str] = []
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    try:
                        proc.kill()
                    except Exception:
                        pass
                    raise asyncio.CancelledError("Download cancelled by user")
                assert proc.stdout is not None
                try:
                    raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=1.0)
                except asyncio.TimeoutError:
                    if proc.returncode is not None:
                        break
                    continue
                if not raw_line:
                    break
                line = re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", raw_line.decode("utf-8", errors="replace")).strip()
                if not line:
                    continue
                last_lines.append(line)
                last_lines = last_lines[-10:]
                pct_m = re.search(r"(\d{1,3}(?:\.\d+)?)\s*%", line)
                pct_f = min(100.0, float(pct_m.group(1))) if pct_m else 0.0
                if progress_cb:
                    progress_cb({
                        "model": clean_model,
                        "status": line[:80],
                        "digest": "",
                        "completed": 0,
                        "total": 0,
                        "percent": int(pct_f),
                        "percent_float": pct_f,
                        "speed_mb_s": 0.0,
                    })
            rc = await proc.wait()
            if rc == 0:
                if progress_cb:
                    progress_cb({
                        "model": clean_model,
                        "status": "success",
                        "digest": "",
                        "completed": 1,
                        "total": 1,
                        "percent": 100,
                        "percent_float": 100.0,
                        "speed_mb_s": 0.0,
                    })
                log_local_llm("INFO", f"[Ollama] Модель установлена через CLI: {clean_model}")
                return True
            self.last_pull_error = f"CLI 'ollama pull {clean_model}' завершился с кодом {rc}: {' | '.join(last_lines[-3:])}"
            return False
        except asyncio.CancelledError:
            self.last_pull_error = "Отменено пользователем"
            raise
        except Exception as exc:
            self.last_pull_error = f"Ошибка CLI pull для '{clean_model}': {exc}"
            return False

    async def pull_model(
        self,
        model: str,
        progress_cb=None,
        cancel_event: Optional[asyncio.Event] = None,
    ) -> bool:
        """Pulls an Ollama model via streaming POST /api/pull with live progress, CLI fallback, and cancellation."""
        self.last_pull_error: Optional[str] = None
        clean_model = (model or "").strip()
        if clean_model.startswith("ollama/"):
            clean_model = clean_model[len("ollama/"):]
        if not clean_model:
            self.last_pull_error = "Пустое имя модели"
            return False

        clean_base = self.base_url.rstrip("/")
        if clean_base.lower().endswith("/v1"):
            clean_base = clean_base[:-3].rstrip("/")
        url = f"{clean_base}/api/pull"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, url, 30.0)
        kwargs["timeout"] = httpx.Timeout(connect=15.0, read=180.0, write=30.0, pool=15.0)
        if self.is_local:
            kwargs["trust_env"] = False
        log_local_llm("INFO", f"[Ollama] Скачивание модели: {clean_model}")
        t_prev = time.monotonic()
        bytes_prev = 0
        speed_mb_s = 0.0
        saw_any_chunk = False
        last_status_text = ""
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                async with client.stream("POST", url, json={"name": clean_model, "stream": True}) as resp:
                    resp.raise_for_status()
                    async for line in resp.aiter_lines():
                        if cancel_event is not None and cancel_event.is_set():
                            raise asyncio.CancelledError("Download cancelled by user")
                        if not line:
                            continue
                        try:
                            chunk = json.loads(line)
                        except Exception:
                            continue
                        saw_any_chunk = True
                        if chunk.get("error"):
                            raise RuntimeError(str(chunk["error"]))
                        last_status_text = str(chunk.get("status") or last_status_text)
                        total = int(chunk.get("total") or 0)
                        completed = int(chunk.get("completed") or 0)
                        pct_float = round((completed / total) * 100.0, 2) if total > 0 else (100.0 if last_status_text == "success" else 0.0)
                        pct = int(pct_float)
                        now_m = time.monotonic()
                        dt = now_m - t_prev
                        if dt >= 0.25 and completed >= bytes_prev:
                            speed_mb_s = round(((completed - bytes_prev) / (1024 * 1024)) / dt, 2)
                            t_prev = now_m
                            bytes_prev = completed
                        elif completed < bytes_prev:
                            t_prev = now_m
                            bytes_prev = completed
                        if progress_cb:
                            progress_cb({
                                "model": clean_model,
                                "status": chunk.get("status", "downloading"),
                                "digest": str(chunk.get("digest") or "")[:19],
                                "completed": completed,
                                "total": total,
                                "percent": pct,
                                "percent_float": pct_float,
                                "speed_mb_s": speed_mb_s,
                            })
            if not saw_any_chunk:
                raise RuntimeError("Ollama завершила поток загрузки без данных")
            log_local_llm("INFO", f"[Ollama] Модель установлена: {clean_model}")
            return True
        except asyncio.CancelledError:
            self.last_pull_error = "Отменено пользователем"
            log_local_llm("INFO", f"[Ollama] Скачивание отменено: {clean_model}")
            raise
        except httpx.ConnectError as exc:
            self.last_pull_error = f"Нет связи с сервером Ollama ({self.base_url}): {exc}"
            log_local_llm("WARN", f"[Ollama] {self.last_pull_error}; пробую CLI fallback")
            if await self._pull_model_via_cli(clean_model, progress_cb=progress_cb, cancel_event=cancel_event):
                return True
            log_local_llm("ERROR", f"[Ollama] {self.last_pull_error}")
            return False
        except httpx.TimeoutException:
            self.last_pull_error = f"Таймаут загрузки модели '{clean_model}' (сервер Ollama не присылал данные 180 с)"
            log_local_llm("ERROR", f"[Ollama] {self.last_pull_error}")
            return False
        except httpx.HTTPStatusError as exc:
            code = exc.response.status_code if exc.response is not None else 0
            detail = ""
            try:
                detail = exc.response.text[:200] if exc.response is not None else ""
            except Exception:
                pass
            self.last_pull_error = f"Ошибка Ollama HTTP {code} при загрузке '{clean_model}': {detail or exc}"
            log_local_llm("WARN", f"[Ollama] {self.last_pull_error}; пробую CLI fallback")
            if await self._pull_model_via_cli(clean_model, progress_cb=progress_cb, cancel_event=cancel_event):
                return True
            log_local_llm("ERROR", f"[Ollama] {self.last_pull_error}")
            return False
        except Exception as exc:
            self.last_pull_error = str(exc)
            log_local_llm("ERROR", f"[Ollama] Ошибка установки {clean_model}: {exc}")
            return False

    async def send_prompt(
        self,
        prompt: str,
        model: Optional[str] = None,
        system_prompt: Optional[str] = None,
        stage: str = "local_gpu",
        role_tag: Optional[str] = None,
        min_useful_chars: int = 0,
    ) -> str:
        """Non-streaming query to Ollama /api/chat with system+user roles to prevent premature EOS."""
        chosen_model = model or self.default_model
        if chosen_model.startswith("ollama/"):
            chosen_model = chosen_model[len("ollama/"):]
        if is_embedding_model(chosen_model):
            raise ValueError(f"Модель эмбеддингов '{chosen_model}' не поддерживает /api/chat (используйте /api/embeddings).")

        sys_msg = system_prompt or (
            "You are an expert senior software engineer. "
            "Always output complete, valid, production-ready code without truncation."
        )
        keep_alive = os.getenv("ZCA_OLLAMA_KEEP_ALIVE", "10m")
        payload = {
            "model": chosen_model,
            "messages": [
                {"role": "system", "content": sys_msg},
                {"role": "user", "content": prompt},
            ],
            "stream": False,
            "keep_alive": keep_alive,
            "options": self._build_ollama_options(model=chosen_model),
        }
        chat_url = f"{self.base_url}/api/chat"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, chat_url, 600.0)
        t0 = time.monotonic()
        insp_id = _inspect_ollama_start(
            chosen_model,
            f"[system]\n{sys_msg}\n\n[user]\n{prompt}",
            stage=stage,
            role_tag=role_tag,
        )
        log_local_llm("INFO", f"[Ollama] Старт генерации (/api/chat) model={chosen_model}")
        try:
            async with self._get_effective_semaphore():
                async with httpx.AsyncClient(**kwargs) as client:
                    r = await client.post(chat_url, json=payload)
                    r.raise_for_status()
                    data = r.json()
                    dur_ms = int((time.monotonic() - t0) * 1000)
                    eval_cnt = data.get("eval_count")
                    eval_dur_ns = data.get("eval_duration")
                    placement_meta = await self._finalize_placement_telemetry(
                        chosen_model,
                        duration_ms=dur_ms,
                        eval_count=eval_cnt,
                        eval_duration_ns=eval_dur_ns,
                    )
                    tok_part = f" tokens={eval_cnt}" if eval_cnt is not None else ""
                    log_local_llm("INFO", f"[Ollama] Готово model={chosen_model} duration={dur_ms}ms{tok_part}")
                    msg = data.get("message") or {}
                    content = msg.get("content") if isinstance(msg, dict) else None
                    if content is None:
                        content = data.get("response", "")
                    out_txt = str(content or "").strip()
                    refusal_msg = detect_llm_refusal(out_txt)
                    if refusal_msg:
                        _inspect_ollama_finish(
                            insp_id,
                            "refusal",
                            dur_ms,
                            response_text=out_txt,
                            error=f"LLM refusal: {refusal_msg}",
                            tokens=eval_cnt,
                            model=chosen_model,
                            metadata=placement_meta,
                        )
                        raise LocalLLMRefusalError(refusal_msg)
                    if min_useful_chars > 0 and len(out_txt) < min_useful_chars and not _has_code_markers(out_txt):
                        err_short = f"Ответ локальной модели слишком короткий ({len(out_txt)} < {min_useful_chars} симв.) без кода"
                        _inspect_ollama_finish(
                            insp_id,
                            "error",
                            dur_ms,
                            response_text=out_txt,
                            error=err_short,
                            tokens=eval_cnt,
                            model=chosen_model,
                            metadata=placement_meta,
                        )
                        raise RuntimeError(err_short)
                    _inspect_ollama_finish(
                        insp_id,
                        "done",
                        dur_ms,
                        response_text=out_txt,
                        tokens=eval_cnt,
                        model=chosen_model,
                        metadata=placement_meta,
                    )
                    return out_txt
        except LocalLLMRefusalError:
            raise
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            _inspect_ollama_finish(insp_id, "error", dur_ms, error=str(exc), model=chosen_model)
            log_local_llm("ERROR", f"[Ollama] Ошибка model={chosen_model} duration={dur_ms}ms: {exc}")
            raise

    @staticmethod
    def _prepare_chat_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        """Normalizes OpenAI messages (including tool_calls and role='tool') for Ollama /api/chat."""
        prepared: List[Dict[str, Any]] = []
        for m in messages or []:
            if not isinstance(m, dict):
                continue
            role = str(m.get("role") or "user").lower()
            raw_content = m.get("content")
            if isinstance(raw_content, list):
                text_val = "\n".join(
                    str(p.get("text")) if isinstance(p, dict) and p.get("text") else (str(p) if isinstance(p, str) else "")
                    for p in raw_content
                ).strip()
            elif raw_content is None:
                text_val = ""
            else:
                text_val = str(raw_content)

            item: Dict[str, Any] = {"role": role, "content": text_val}
            if m.get("name"):
                item["name"] = str(m["name"])
            if m.get("tool_call_id"):
                item["tool_call_id"] = str(m["tool_call_id"])
            if isinstance(m.get("tool_calls"), list) and m["tool_calls"]:
                ol_tcs = []
                for tc in m["tool_calls"]:
                    fn = tc.get("function") or {}
                    raw_args = fn.get("arguments")
                    if isinstance(raw_args, str):
                        try:
                            args_dict = json.loads(raw_args) if raw_args.strip() else {}
                        except Exception:
                            args_dict = {"raw": raw_args}
                    elif isinstance(raw_args, dict):
                        args_dict = raw_args
                    else:
                        args_dict = {}
                    ol_tcs.append({
                        "function": {
                            "name": str(fn.get("name") or "tool"),
                            "arguments": args_dict,
                        }
                    })
                item["tool_calls"] = ol_tcs
            prepared.append(item)
        return prepared

    @staticmethod
    def _normalize_ollama_tool_calls(raw_calls: Any, start_index: int = 0) -> Optional[List[Dict[str, Any]]]:
        """Converts Ollama /api/chat tool_calls to OpenAI-compatible tool_calls."""
        if not isinstance(raw_calls, list) or not raw_calls:
            return None
        normalized: List[Dict[str, Any]] = []
        for idx, tc in enumerate(raw_calls):
            if not isinstance(tc, dict):
                continue
            fn = tc.get("function") or {}
            args_val = fn.get("arguments")
            if isinstance(args_val, dict):
                args_str = json.dumps(args_val, ensure_ascii=False)
            elif isinstance(args_val, str):
                args_str = args_val
            else:
                args_str = "{}"
            normalized.append({
                "index": start_index + idx,
                "id": str(tc.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
                "type": "function",
                "function": {
                    "name": str(fn.get("name") or "tool"),
                    "arguments": args_str,
                },
            })
        return normalized or None

    @staticmethod
    def _extract_allowed_tool_names(tools: Optional[List[Dict[str, Any]]]) -> set[str]:
        names: set[str] = set()
        for t in tools or []:
            if not isinstance(t, dict):
                continue
            fn = t.get("function")
            if isinstance(fn, dict) and fn.get("name"):
                names.add(str(fn["name"]))
            elif t.get("name"):
                names.add(str(t["name"]))
        return names

    @staticmethod
    def _extract_tool_calls_from_text(text: str, allowed_tool_names: set[str]) -> Optional[List[Dict[str, Any]]]:
        """
        Fallback parser for models (e.g. qwen2.5-coder:14b) that emit tool calls
        as raw JSON, <tool_call>...</tool_call>, or ```json ... ``` inside message.content.
        """
        if not text or not isinstance(text, str) or not allowed_tool_names:
            return None
        stripped = text.strip()
        if not stripped:
            return None

        candidates: List[str] = []
        tc_blocks = re.findall(r"<tool_call>\s*(.*?)\s*</tool_call>", stripped, flags=re.DOTALL | re.IGNORECASE)
        if tc_blocks:
            for block in tc_blocks:
                inner = block.strip()
                fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", inner, flags=re.DOTALL | re.IGNORECASE)
                if fence:
                    inner = fence.group(1).strip()
                if inner:
                    candidates.append(inner)
        elif stripped.startswith("```"):
            fence = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", stripped, flags=re.DOTALL | re.IGNORECASE)
            if fence:
                inner = fence.group(1).strip()
                if inner:
                    candidates.append(inner)
        elif stripped.startswith("{") or stripped.startswith("["):
            candidates.append(stripped)
        else:
            return None

        if not candidates:
            return None

        parsed_items: List[Dict[str, Any]] = []
        for cand in candidates:
            try:
                obj = json.loads(cand)
            except Exception:
                return None
            if isinstance(obj, dict):
                parsed_items.append(obj)
            elif isinstance(obj, list) and obj:
                for el in obj:
                    if not isinstance(el, dict):
                        return None
                    parsed_items.append(el)
            else:
                return None

        normalized: List[Dict[str, Any]] = []
        for idx, item in enumerate(parsed_items):
            name = item.get("name")
            if not isinstance(name, str) or name not in allowed_tool_names:
                return None
            if "arguments" not in item:
                return None
            raw_args = item["arguments"]
            if isinstance(raw_args, dict):
                args_str = json.dumps(raw_args, ensure_ascii=False)
            elif isinstance(raw_args, str):
                try:
                    parsed_args = json.loads(raw_args)
                except Exception:
                    return None
                if not isinstance(parsed_args, dict):
                    return None
                args_str = raw_args.strip()
            else:
                return None

            normalized.append({
                "index": idx,
                "id": str(item.get("id") or f"call_{uuid.uuid4().hex[:8]}"),
                "type": "function",
                "function": {
                    "name": name,
                    "arguments": args_str,
                },
            })
        return normalized or None

    async def send_chat(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
        stage: str = "local_gpu_chat",
        role_tag: Optional[str] = None,
        min_useful_chars: int = 0,
    ) -> Tuple[str, Optional[List[Dict[str, Any]]]]:
        """Non-streaming chat completion via Ollama /api/chat with native tools support."""
        chosen_model = model or self.default_model
        if chosen_model.startswith("ollama/"):
            chosen_model = chosen_model[len("ollama/"):]
        if is_embedding_model(chosen_model):
            raise ValueError(f"Модель эмбеддингов '{chosen_model}' не поддерживает /api/chat (используйте /api/embeddings).")

        prep_msgs = self._prepare_chat_messages(messages)
        prompt_for_log = "\n".join(f"[{m.get('role', 'user')}] {m.get('content', '')}" for m in prep_msgs)
        payload: Dict[str, Any] = {
            "model": chosen_model,
            "messages": prep_msgs,
            "stream": False,
            "options": self._build_ollama_options(model=chosen_model),
        }
        if tools:
            payload["tools"] = tools

        allowed_tool_names = self._extract_allowed_tool_names(tools) if tools else set()
        chat_url = f"{self.base_url}/api/chat"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, chat_url, 600.0)
        t0 = time.monotonic()
        insp_id = _inspect_ollama_start(chosen_model, prompt_for_log, stage=stage, role_tag=role_tag)
        try:
            async with self._get_effective_semaphore():
                async with httpx.AsyncClient(**kwargs) as client:
                    r = await client.post(chat_url, json=payload)
                    r.raise_for_status()
                    data = r.json()
                    dur_ms = int((time.monotonic() - t0) * 1000)
                    eval_cnt = data.get("eval_count")
                    eval_dur_ns = data.get("eval_duration")
                    placement_meta = await self._finalize_placement_telemetry(
                        chosen_model,
                        duration_ms=dur_ms,
                        eval_count=eval_cnt,
                        eval_duration_ns=eval_dur_ns,
                    )
                    msg = data.get("message") or {}
                    content = str(msg.get("content") or "").strip()
                    tcs = self._normalize_ollama_tool_calls(msg.get("tool_calls"))
                    if not tcs and allowed_tool_names and content:
                        extracted = self._extract_tool_calls_from_text(content, allowed_tool_names)
                        if extracted:
                            _inspect_ollama_finish(
                                insp_id,
                                "done",
                                dur_ms,
                                response_text=content,
                                tokens=eval_cnt,
                                model=chosen_model,
                                metadata=placement_meta,
                            )
                            return "", extracted
                    if not tcs:
                        refusal_msg = detect_llm_refusal(content)
                        if refusal_msg:
                            _inspect_ollama_finish(
                                insp_id,
                                "refusal",
                                dur_ms,
                                response_text=content,
                                error=f"LLM refusal: {refusal_msg}",
                                tokens=eval_cnt,
                                model=chosen_model,
                                metadata=placement_meta,
                            )
                            raise LocalLLMRefusalError(refusal_msg)
                        if min_useful_chars > 0 and len(content) < min_useful_chars and not _has_code_markers(content):
                            err_short = f"Ответ локальной модели слишком короткий ({len(content)} < {min_useful_chars} симв.) без кода"
                            _inspect_ollama_finish(
                                insp_id,
                                "error",
                                dur_ms,
                                response_text=content,
                                error=err_short,
                                tokens=eval_cnt,
                                model=chosen_model,
                                metadata=placement_meta,
                            )
                            raise RuntimeError(err_short)
                    _inspect_ollama_finish(
                        insp_id,
                        "done",
                        dur_ms,
                        response_text=content or json.dumps(tcs or [], ensure_ascii=False),
                        tokens=eval_cnt,
                        model=chosen_model,
                        metadata=placement_meta,
                    )
                    return content, tcs
        except LocalLLMRefusalError:
            raise
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            _inspect_ollama_finish(insp_id, "error", dur_ms, error=str(exc))
            raise

    async def send_chat_stream(
        self,
        messages: List[Dict[str, Any]],
        model: Optional[str] = None,
        tools: Optional[List[Dict[str, Any]]] = None,
        tool_choice: Optional[Any] = None,
    ) -> AsyncGenerator[Any, None]:
        """Streaming chat completion via Ollama /api/chat supporting tools and tool_calls."""
        chosen_model = model or self.default_model
        if chosen_model.startswith("ollama/"):
            chosen_model = chosen_model[len("ollama/"):]
        if is_embedding_model(chosen_model):
            raise ValueError(f"Модель эмбеддингов '{chosen_model}' не поддерживает /api/chat (используйте /api/embeddings).")

        prep_msgs = self._prepare_chat_messages(messages)
        prompt_for_log = "\n".join(f"[{m.get('role', 'user')}] {m.get('content', '')}" for m in prep_msgs)
        payload: Dict[str, Any] = {
            "model": chosen_model,
            "messages": prep_msgs,
            "stream": True,
            "options": self._build_ollama_options(model=chosen_model),
        }
        if tools:
            payload["tools"] = tools

        allowed_tool_names = self._extract_allowed_tool_names(tools) if tools else set()
        buffering_state = "undecided" if allowed_tool_names else "passthrough"
        text_buffer = ""

        chat_url = f"{self.base_url}/api/chat"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, chat_url, 600.0)
        tc_index = 0
        t0 = time.monotonic()
        ttft_ms: Optional[int] = None
        token_chunks = 0
        eval_count: Optional[int] = None
        eval_duration_ns: Optional[int] = None
        stream_collected: List[str] = []
        insp_id = _inspect_ollama_start(chosen_model, prompt_for_log, stage="local_gpu_stream")
        log_local_llm("INFO", f"[Ollama] Старт стрима (/api/chat) model={chosen_model}")
        try:
            async with self._get_effective_semaphore():
                async with httpx.AsyncClient(**kwargs) as client:
                    async with client.stream("POST", chat_url, json=payload) as response:
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if not line:
                                continue
                            try:
                                chunk = json.loads(line)
                            except Exception:
                                continue
                            if chunk.get("eval_count") is not None:
                                eval_count = chunk.get("eval_count")
                            if chunk.get("eval_duration") is not None:
                                eval_duration_ns = chunk.get("eval_duration")
                            msg = chunk.get("message") or {}
                            raw_tcs = msg.get("tool_calls")
                            if raw_tcs:
                                if ttft_ms is None:
                                    ttft_ms = int((time.monotonic() - t0) * 1000)
                                norm_tcs = self._normalize_ollama_tool_calls(raw_tcs, start_index=tc_index)
                                if norm_tcs:
                                    if text_buffer:
                                        yield text_buffer
                                        text_buffer = ""
                                    buffering_state = "passthrough"
                                    tc_index += len(norm_tcs)
                                    yield {"__zca_tool_calls__": norm_tcs}
                            token = msg.get("content") or ""
                            if token:
                                if ttft_ms is None:
                                    ttft_ms = int((time.monotonic() - t0) * 1000)
                                token_chunks += 1
                                stream_collected.append(token)
                                if buffering_state == "passthrough":
                                    yield token
                                elif buffering_state == "buffering":
                                    text_buffer += token
                                else:
                                    text_buffer += token
                                    stripped_start = text_buffer.lstrip()
                                    if stripped_start:
                                        low = stripped_start.lower()
                                        if (
                                            stripped_start.startswith("{")
                                            or stripped_start.startswith("[")
                                            or low.startswith("<tool_call>")
                                            or stripped_start.startswith("```")
                                        ):
                                            buffering_state = "buffering"
                                        elif "<tool_call>".startswith(low) or "```".startswith(stripped_start):
                                            pass
                                        else:
                                            buffering_state = "passthrough"
                                            yield text_buffer
                                            text_buffer = ""
                            if chunk.get("done", False):
                                break
            dur_ms = int((time.monotonic() - t0) * 1000)
            tok_total = eval_count if eval_count is not None else token_chunks
            placement_meta = await self._finalize_placement_telemetry(
                chosen_model,
                duration_ms=dur_ms,
                eval_count=tok_total,
                eval_duration_ns=eval_duration_ns,
            )
            _inspect_ollama_finish(
                insp_id,
                "done",
                dur_ms,
                response_text="".join(stream_collected),
                tokens=tok_total,
                model=chosen_model,
                metadata=placement_meta,
            )
            log_local_llm(
                "INFO",
                f"[Ollama] Стрим завершён model={chosen_model} ttft={ttft_ms or dur_ms}ms duration={dur_ms}ms tokens={tok_total}",
            )
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            _inspect_ollama_finish(insp_id, "error", dur_ms, error=str(exc), model=chosen_model)
            log_local_llm("ERROR", f"[Ollama] Ошибка стрима model={chosen_model} duration={dur_ms}ms: {exc}")
            raise

        if text_buffer:
            if tc_index == 0 and allowed_tool_names:
                extracted = self._extract_tool_calls_from_text(text_buffer, allowed_tool_names)
                if extracted:
                    yield {"__zca_tool_calls__": extracted}
                    text_buffer = ""
            if text_buffer:
                yield text_buffer

    async def send_prompt_stream(self, prompt: str, model: Optional[str] = None) -> AsyncGenerator[str, None]:
        """Streaming query to Ollama /api/chat with system+user roles and code options."""
        chosen_model = model or self.default_model
        if chosen_model.startswith("ollama/"):
            chosen_model = chosen_model[len("ollama/"):]
        if is_embedding_model(chosen_model):
            raise ValueError(f"Модель эмбеддингов '{chosen_model}' не поддерживает /api/chat (используйте /api/embeddings).")

        payload = {
            "model": chosen_model,
            "messages": [
                {
                    "role": "system",
                    "content": "You are an expert senior software engineer. Output complete, valid code without truncation.",
                },
                {"role": "user", "content": prompt},
            ],
            "stream": True,
            "options": self._build_ollama_options(model=chosen_model),
        }
        chat_url = f"{self.base_url}/api/chat"
        kwargs = build_httpx_client_kwargs(self._proxy_mode, chat_url, 600.0)
        t0 = time.monotonic()
        insp_id = _inspect_ollama_start(chosen_model, prompt, stage="local_gpu_stream")
        collected: List[str] = []
        eval_cnt: Optional[int] = None
        eval_dur_ns: Optional[int] = None
        try:
            async with self._get_effective_semaphore():
                async with httpx.AsyncClient(**kwargs) as client:
                    async with client.stream("POST", chat_url, json=payload) as response:
                        response.raise_for_status()
                        async for line in response.aiter_lines():
                            if line:
                                try:
                                    chunk = json.loads(line)
                                    if chunk.get("eval_count") is not None:
                                        eval_cnt = chunk.get("eval_count")
                                    if chunk.get("eval_duration") is not None:
                                        eval_dur_ns = chunk.get("eval_duration")
                                    msg = chunk.get("message") or {}
                                    token = msg.get("content") if isinstance(msg, dict) else chunk.get("response", "")
                                    if token:
                                        collected.append(token)
                                        yield token
                                    if chunk.get("done", False):
                                        break
                                except Exception:
                                    continue
            dur_ms = int((time.monotonic() - t0) * 1000)
            placement_meta = await self._finalize_placement_telemetry(
                chosen_model,
                duration_ms=dur_ms,
                eval_count=eval_cnt,
                eval_duration_ns=eval_dur_ns,
            )
            _inspect_ollama_finish(
                insp_id,
                "done",
                dur_ms,
                response_text="".join(collected),
                tokens=eval_cnt,
                model=chosen_model,
                metadata=placement_meta,
            )
        except Exception as exc:
            dur_ms = int((time.monotonic() - t0) * 1000)
            _inspect_ollama_finish(insp_id, "error", dur_ms, error=str(exc), model=chosen_model)
            raise
