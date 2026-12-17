"""
Built-in Model Probe for zero-copy-agent.
Probes available ZCA routes (API/Web/aliases) and local Ollama models,
measuring response latency and classifying OK / TIMEOUT / EMPTY / SKIP / OFFLINE.
Safe to run offline: unreachable backends are marked OFFLINE without raising.
"""
from __future__ import annotations

import asyncio
import time
from typing import Any, Dict, List, Optional

from core.drivers.ollama import OllamaDriver

PROBE_PROMPT = (
    "Output ONLY a single Python one-liner that computes sum(x * x for x in range(5)). "
    "No explanation, no markdown."
)


_PROBE_CACHE: Dict[str, Dict[str, Any]] = {}


def _is_embedding_model(model_id: str) -> bool:
    low = (model_id or "").lower()
    return any(marker in low for marker in ("embed", "nomic-embed", "bge-", "e5-", "minilm"))


def _is_web_bridge_model(model_id: str, orchestrator: Any = None) -> bool:
    low = (model_id or "").strip().lower()
    if low in ("gemini-4-argon", "gemini-4-carbon", "gemini-4-neon", "gemini-4-hydrogen", "gemini-3.8-flash"):
        if orchestrator is not None:
            try:
                from core.mesh import mesh
                if hasattr(mesh, "is_model_zero_quota_everywhere") and mesh.is_model_zero_quota_everywhere(low):
                    return True
            except Exception:
                pass
        return low in ("gemini-4-argon", "gemini-4-carbon")
    return "web" in low


def invalidate_probe_cache(channel: Optional[str] = None) -> None:
    """Clears cached probe entries (all or for a specific channel such as 'api', 'bridge', 'ollama')."""
    if channel is None:
        _PROBE_CACHE.clear()
        return
    ch_low = channel.strip().lower()
    for key in list(_PROBE_CACHE.keys()):
        if key.startswith(f"{ch_low}:"):
            _PROBE_CACHE.pop(key, None)


async def run_model_probe(
    orchestrator: Any = None,
    timeout_s: Optional[float] = None,
    api_timeout_s: float = 7.0,
    bridge_timeout_s: float = 22.0,
    include_ollama_direct: bool = True,
    use_cache: bool = True,
) -> Dict[str, Any]:
    """Probes live ZCA models/aliases and local Ollama models with channel-aware timeouts and session cache."""
    probes: List[Dict[str, Any]] = []
    eff_api_timeout = float(timeout_s) if timeout_s is not None else float(api_timeout_s)
    eff_bridge_timeout = max(float(bridge_timeout_s), eff_api_timeout) if timeout_s is None else float(timeout_s)

    # 1. Probe ZCA Orchestrator models & aliases
    if orchestrator is None:
        probes.append({
            "source": "ZCA Orchestrator",
            "model": "*",
            "status": "OFFLINE",
            "ms": 0,
            "output": "Orchestrator not initialized",
        })
    else:
        candidates: List[str] = []
        try:
            if hasattr(orchestrator, "get_available_models"):
                avail = await orchestrator.get_available_models()
                candidates.extend(sorted(str(m) for m in avail if not str(m).startswith("ollama/")))
        except Exception:
            pass

        for alias in ("tier:local-fast", "tier:coding-top", "tier:architect"):
            if alias not in candidates:
                candidates.append(alias)

        seen_low = set()
        unique_candidates: List[str] = []
        for c in candidates:
            low = c.lower()
            if low not in seen_low:
                seen_low.add(low)
                unique_candidates.append(c)

        for mid in unique_candidates[:20]:
            if _is_embedding_model(mid):
                probes.append({"source": "ZCA", "model": mid, "status": "SKIP", "ms": 0, "output": "embedding"})
                continue

            is_bridge = _is_web_bridge_model(mid, orchestrator=orchestrator)
            channel_name = "bridge" if is_bridge else "api"
            cache_key = f"{channel_name}:{mid.lower()}"
            if use_cache and cache_key in _PROBE_CACHE:
                probes.append(dict(_PROBE_CACHE[cache_key]))
                continue

            step_timeout = eff_bridge_timeout if is_bridge else eff_api_timeout
            t0 = time.perf_counter()
            max_tok = 2048 if OllamaDriver.is_thinking_model(mid) else 128
            try:
                res = await asyncio.wait_for(
                    orchestrator.query(PROBE_PROMPT, mid, req_id="probe", inject_signature=False, max_tokens=max_tok),
                    timeout=step_timeout,
                )
                ms = max(1, int((time.perf_counter() - t0) * 1000))
                text = str(res or "").strip()
                status = "OK" if text else "EMPTY"
                entry = {"source": "ZCA", "channel": channel_name, "model": mid, "status": status, "ms": ms, "output": text[:160]}
                if status == "OK":
                    _PROBE_CACHE[cache_key] = dict(entry)
                else:
                    invalidate_probe_cache(channel_name)
                probes.append(entry)
            except asyncio.TimeoutError:
                ms = max(1, int((time.perf_counter() - t0) * 1000))
                invalidate_probe_cache(channel_name)
                probes.append({"source": "ZCA", "channel": channel_name, "model": mid, "status": "TIMEOUT", "ms": ms, "output": f"Timed out after {step_timeout}s"})
            except Exception as exc:
                ms = max(1, int((time.perf_counter() - t0) * 1000))
                err_str = str(exc)
                low_err = err_str.lower()
                st = "OFFLINE" if any(k in low_err for k in ("connect", "offline", "недоступ", "refused")) else "ERROR"
                invalidate_probe_cache(channel_name)
                probes.append({"source": "ZCA", "channel": channel_name, "model": mid, "status": st, "ms": ms, "output": err_str[:160]})

    # 2. Probe local Ollama directly
    if include_ollama_direct:
        ol = getattr(orchestrator, "ollama", None) if orchestrator is not None else OllamaDriver()
        if ol is None:
            ol = OllamaDriver()
        try:
            ol_online = await ol.is_authenticated()
            ol_models = await ol.list_models() if ol_online else []
        except Exception:
            ol_online = False
            ol_models = []

        if not ol_online:
            invalidate_probe_cache("ollama")
            probes.append({
                "source": "Ollama Direct",
                "channel": "ollama",
                "model": "*",
                "status": "OFFLINE",
                "ms": 0,
                "output": "Ollama server is offline",
            })
        else:
            for mname in ol_models:
                if _is_embedding_model(mname):
                    probes.append({"source": "Ollama Direct", "channel": "ollama", "model": mname, "status": "SKIP", "ms": 0, "output": "embedding"})
                    continue
                cache_key = f"ollama:{mname.lower()}"
                if use_cache and cache_key in _PROBE_CACHE:
                    probes.append(dict(_PROBE_CACHE[cache_key]))
                    continue
                t0 = time.perf_counter()
                try:
                    res = await asyncio.wait_for(ol.send_prompt(PROBE_PROMPT, model=mname), timeout=eff_api_timeout)
                    ms = max(1, int((time.perf_counter() - t0) * 1000))
                    text = str(res or "").strip()
                    status = "OK" if text else "EMPTY"
                    entry = {
                        "source": "Ollama Direct",
                        "channel": "ollama",
                        "model": mname,
                        "status": status,
                        "ms": ms,
                        "output": text[:160],
                    }
                    if status == "OK":
                        _PROBE_CACHE[cache_key] = dict(entry)
                    else:
                        invalidate_probe_cache("ollama")
                    probes.append(entry)
                except asyncio.TimeoutError:
                    ms = max(1, int((time.perf_counter() - t0) * 1000))
                    invalidate_probe_cache("ollama")
                    probes.append({"source": "Ollama Direct", "channel": "ollama", "model": mname, "status": "TIMEOUT", "ms": ms, "output": f"Timed out after {eff_api_timeout}s"})
                except Exception as exc:
                    ms = max(1, int((time.perf_counter() - t0) * 1000))
                    invalidate_probe_cache("ollama")
                    probes.append({"source": "Ollama Direct", "channel": "ollama", "model": mname, "status": "OFFLINE", "ms": ms, "output": str(exc)[:160]})
                finally:
                    if hasattr(ol, "unload_model"):
                        try:
                            await ol.unload_model(mname)
                        except Exception:
                            pass

    summary = {
        "total": len(probes),
        "ok": sum(1 for p in probes if p["status"] == "OK"),
        "timeout": sum(1 for p in probes if p["status"] == "TIMEOUT"),
        "empty": sum(1 for p in probes if p["status"] == "EMPTY"),
        "skip": sum(1 for p in probes if p["status"] == "SKIP"),
        "offline": sum(1 for p in probes if p["status"] == "OFFLINE"),
        "error": sum(1 for p in probes if p["status"] == "ERROR"),
    }
    return {"ok": True, "status": "ok", "summary": summary, "probes": probes}
