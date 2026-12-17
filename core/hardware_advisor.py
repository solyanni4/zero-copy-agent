"""
Hardware Advisor for zero-copy-agent.
Detects GPU / VRAM / CPU / RAM via core.hardware and recommends optimal
local LLM presets across all VRAM tiers (4-6GB / 8GB / 12+GB / 24+GB / CPU).
"""
from __future__ import annotations

from typing import Any, Dict, List, Optional

from core.hardware import get_hardware_profile

LOCAL_LLM_PRESETS: List[Dict[str, Any]] = [
    {
        "id": "low_4_6gb",
        "label": "До 4–6 ГБ VRAM / CPU (Компактная пара)",
        "min_vram_gb": 0.0,
        "min_ram_gb": 8.0,
        "vram_req": "4–6 ГБ VRAM / CPU",
        "disk_gb": 3.2,
        "coder": "qwen2.5-coder:3b",
        "analyst": "deepseek-r1:1.5b",
        "models": ["qwen2.5-coder:3b", "deepseek-r1:1.5b"],
        "note": "Лёгкие модели Q4 для видеокарт 4–6 ГБ VRAM или работы на CPU/RAM.",
    },
    {
        "id": "single_qwen_3b",
        "label": "Лёгкий кодер (Qwen 3B Q4)",
        "min_vram_gb": 0.0,
        "min_ram_gb": 8.0,
        "vram_req": "3–4 ГБ VRAM / CPU",
        "disk_gb": 2.0,
        "coder": "qwen2.5-coder:3b",
        "analyst": "qwen2.5-coder:3b",
        "models": ["qwen2.5-coder:3b"],
        "note": "Минимальный быстрый пресет одной модели для рутинных правок.",
    },
    {
        "id": "single_qwen_7b",
        "label": "Универсальный кодер (Qwen 7B Q4)",
        "min_vram_gb": 5.5,
        "min_ram_gb": 16.0,
        "vram_req": "6 ГБ VRAM",
        "disk_gb": 4.7,
        "coder": "qwen2.5-coder:7b",
        "analyst": "qwen2.5-coder:7b",
        "models": ["qwen2.5-coder:7b"],
        "note": "Оптимальный кодер Q4, помещающийся целиком в 6–8 ГБ видеопамяти.",
    },
    {
        "id": "mid_8gb",
        "label": "8 ГБ VRAM (Сбалансированная пара)",
        "min_vram_gb": 7.0,
        "min_ram_gb": 16.0,
        "vram_req": "8 ГБ VRAM",
        "disk_gb": 9.6,
        "coder": "qwen2.5-coder:7b",
        "analyst": "deepseek-r1:8b",
        "models": ["qwen2.5-coder:7b", "deepseek-r1:8b"],
        "note": "Сбалансированная связка 7B/8B для видеокарт с 8 ГБ VRAM.",
    },
    {
        "id": "high_12gb",
        "label": "12+ ГБ VRAM (Расширенный: Qwen 14B + R1 14B)",
        "min_vram_gb": 11.0,
        "min_ram_gb": 16.0,
        "vram_req": "12+ ГБ VRAM",
        "disk_gb": 18.0,
        "coder": "qwen2.5-coder:14b",
        "analyst": "deepseek-r1:14b",
        "models": ["qwen2.5-coder:14b", "deepseek-r1:14b"],
        "note": "Расширенный пресет для 12 ГБ VRAM со свопом при переключении ролей.",
    },
    {
        "id": "ultra_24gb",
        "label": "20+ ГБ VRAM (Ultra: Qwen 32B + R1 14B)",
        "min_vram_gb": 20.0,
        "min_ram_gb": 32.0,
        "vram_req": "24+ ГБ VRAM",
        "disk_gb": 28.0,
        "coder": "qwen2.5-coder:32b",
        "analyst": "deepseek-r1:14b",
        "models": ["qwen2.5-coder:32b", "deepseek-r1:14b"],
        "note": "Максимум локального качества для 24 ГБ VRAM.",
    },
]


def get_preset_by_id(preset_id: str) -> Optional[Dict[str, Any]]:
    pid = str(preset_id or "").strip().lower()
    for p in LOCAL_LLM_PRESETS:
        if p["id"] == pid:
            return dict(p)
    return None


def recommend_model_pair(vram_gb: float, total_ram_gb: float = 16.0) -> Dict[str, Any]:
    """Recommends a (Qwen coder, DeepSeek-R1 analyst) pair based on available VRAM & RAM."""
    vram = float(vram_gb or 0.0)
    ram = float(total_ram_gb or 0.0)

    if vram >= 20.0:
        return {
            "preset_id": "ultra_24gb",
            "tier_label": "20+ GB VRAM (Ultra)",
            "vram_req": "24+ ГБ VRAM",
            "disk_gb": 28.0,
            "coder": "qwen2.5-coder:32b",
            "analyst": "deepseek-r1:14b",
            "note": "Максимум качества для 24 ГБ VRAM с последовательным свопом.",
        }
    if vram >= 11.0:
        return {
            "preset_id": "high_12gb",
            "tier_label": "12 GB VRAM (RTX 4070 / 3060)",
            "vram_req": "12+ ГБ VRAM",
            "disk_gb": 18.0,
            "coder": "qwen2.5-coder:14b",
            "analyst": "deepseek-r1:14b",
            "alt_analyst": "deepseek-r1:8b",
            "note": "Оптимально для 12 ГБ VRAM (с последовательным свопом при переключении).",
        }
    if vram >= 7.0:
        return {
            "preset_id": "mid_8gb",
            "tier_label": "8 GB VRAM",
            "vram_req": "8 ГБ VRAM",
            "disk_gb": 9.6,
            "coder": "qwen2.5-coder:7b",
            "analyst": "deepseek-r1:8b",
            "note": "Быстрая связка 7B/8B для видеокарт с 8 ГБ VRAM.",
        }
    if vram >= 4.0 or ram >= 16.0:
        return {
            "preset_id": "single_qwen_7b" if vram >= 5.5 else "low_4_6gb",
            "tier_label": "4–6 GB VRAM / CPU (16+ GB RAM)",
            "vram_req": "4–6 ГБ VRAM / CPU",
            "disk_gb": 3.2 if vram < 5.5 else 4.7,
            "coder": "qwen2.5-coder:7b" if vram >= 5.5 else "qwen2.5-coder:3b",
            "analyst": "deepseek-r1:1.5b",
            "note": "Лёгкая связка для 4–6 ГБ VRAM или работы без мощной дискретной GPU.",
        }
    return {
        "preset_id": "low_4_6gb",
        "tier_label": "Low-RAM / Minimal (<4 GB VRAM)",
        "vram_req": "4–6 ГБ VRAM / CPU",
        "disk_gb": 3.2,
        "coder": "qwen2.5-coder:3b",
        "analyst": "deepseek-r1:1.5b",
        "note": "Компактные модели Q4 для минимального потребления памяти.",
    }


def build_presets_for_hardware(
    vram_gb: float,
    total_ram_gb: float,
    installed_models: List[str],
) -> List[Dict[str, Any]]:
    rec = recommend_model_pair(vram_gb, total_ram_gb)
    installed_set = {str(m).strip().lower() for m in (installed_models or []) if m}
    out: List[Dict[str, Any]] = []
    for p in LOCAL_LLM_PRESETS:
        fits = (vram_gb >= p["min_vram_gb"]) or (p["min_vram_gb"] == 0.0 and total_ram_gb >= p["min_ram_gb"])
        is_installed = all(m.lower() in installed_set for m in p["models"])
        item = dict(p)
        item["fits_hardware"] = bool(fits)
        item["recommended"] = (p["id"] == rec["preset_id"])
        item["installed"] = bool(is_installed)
        out.append(item)
    return out


def get_hardware_advice(
    ollama_online: bool = False,
    installed_models: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """Returns detected host specs plus recommended preset, all presets for hardware, and install status."""
    profile = get_hardware_profile(force_refresh=False)
    pair = recommend_model_pair(profile.vram_gb, profile.total_ram_gb)
    raw_models = list(installed_models) if installed_models else list(profile.ollama_models or [])
    installed = set(str(m).lower() for m in raw_models if m)
    presets = build_presets_for_hardware(profile.vram_gb, profile.total_ram_gb, raw_models)

    return {
        "gpu_name": profile.gpu_name,
        "gpu_vendor": profile.gpu_vendor,
        "vram_gb": profile.vram_gb,
        "total_ram_gb": profile.total_ram_gb,
        "cpu_name": profile.cpu_name,
        "cpu_cores": profile.cpu_cores,
        "ollama_online": bool(ollama_online or profile.ollama_online),
        "recommended": pair,
        "presets": presets,
        "installed_models": raw_models,
        "coder_installed": pair["coder"].lower() in installed,
        "analyst_installed": pair["analyst"].lower() in installed,
    }
