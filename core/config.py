import os
import sys
import uuid
from pathlib import Path
from typing import List, Optional, Dict
import yaml
from pydantic import BaseModel, Field

def get_runtime_cwd() -> Path:
    """
    Returns the persistent runtime directory for zero-copy-agent.
    For frozen PyInstaller binaries, returns the directory containing the executable.
    CRITICAL: Never returns temporary extracted directory _MEIPASS.
    For source execution, returns repository root.
    """
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent.parent


def get_data_dir() -> Path:
    """
    Returns the user data directory for zero-copy-agent.
    Uses ZCA_DATA_DIR environment variable when set, otherwise ~/.zero-copy-agent.
    Creates the directory if it does not exist.
    """
    env_dir = os.getenv("ZCA_DATA_DIR", "").strip()
    data_dir = (Path(env_dir).expanduser() if env_dir else (Path.home() / ".zero-copy-agent")).resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_config_path() -> Path:
    env_path = os.getenv("CONFIG_PATH")
    if env_path:
        return Path(env_path)

    if os.getenv("ZCA_DATA_DIR", "").strip():
        return get_data_dir() / "config.yaml"

    # 1. Custom config in current working directory
    cwd_path = Path.cwd() / "config.yaml"
    if cwd_path.exists():
        return cwd_path

    # 2. Config next to executable (for frozen binaries)
    if getattr(sys, "frozen", False):
        exe_dir_path = Path(sys.executable).parent / "config.yaml"
        if exe_dir_path.exists():
            return exe_dir_path
        
        # 3. Bundled config extracted by PyInstaller
        meipass = getattr(sys, "_MEIPASS", None)
        if meipass:
            bundle_path = Path(meipass) / "config.yaml"
            if bundle_path.exists():
                return bundle_path

    return Path("config.yaml")

CONFIG_PATH = get_config_path()

class ModelConfig(BaseModel):
    id: str
    name: str
    provider: str

def _default_server_port() -> int:
    raw = os.getenv("ZCA_PORT", "").strip()
    if raw.isdigit():
        val = int(raw)
        if 1 <= val <= 65535:
            return val
    return 8000


class ServerConfig(BaseModel):
    host: str = Field(default_factory=lambda: os.getenv("ZCA_HOST", "127.0.0.1"))
    port: int = Field(default_factory=_default_server_port)
    workers: int = 1

class BrowserConfig(BaseModel):
    headless: bool = True
    user_data_dir: str = "./browser_profiles"
    provider: str = "gemini"
    timeout_seconds: int = 60
    max_active_contexts: int = 3
    auto_launch_browser: bool = True
    background_browser_headless: bool = True
    preferred_browser: Optional[str] = None
    browser_executable_path: Optional[str] = None

class ModelsGroupConfig(BaseModel):
    default: str = "gemini-advanced"
    available: List[ModelConfig] = Field(default_factory=list)

class ObsidianConfig(BaseModel):
    enabled: bool = False
    vault_path: str = ""

class UxConfig(BaseModel):
    inject_model_signature: bool = True
    header_attribution: bool = True
    hide_inactive_models: bool = True
    display_names_override: Dict[str, str] = Field(default_factory=dict)

class RoleConfig(BaseModel):
    primary: str = "gemini-4-neon"
    fallback_order: List[str] = Field(default_factory=list)

class CascadeConfig(BaseModel):
    max_rework_iterations: int = 2
    enable_local_gate: bool = True
    enable_architect_audit: bool = True
    architect_model: str = "gemini-4-neon"
    coder_model: str = "qwen2.5-coder:14b"
    auditor_model: str = "gemini-4-neon"
    executor_model: Optional[str] = None
    reviewer_model: Optional[str] = None
    hard_gate_cmd: str = "python -m py_compile"
    mode: str = "auto"
    planner: Optional[RoleConfig] = Field(
        default_factory=lambda: RoleConfig(
            primary="gemini-4-neon",
            fallback_order=["gemini-4-hydrogen", "gemini-3.8-flash", "gemini-2.5-pro"]
        )
    )
    coder: Optional[RoleConfig] = Field(
        default_factory=lambda: RoleConfig(
            primary="qwen2.5-coder:14b",
            fallback_order=["qwen2.5-coder:7b", "gemini-4-neon", "gemini-3.8-flash"]
        )
    )
    reviewer: Optional[RoleConfig] = Field(
        default_factory=lambda: RoleConfig(
            primary="gemini-4-neon",
            fallback_order=["gemini-4-hydrogen", "gemini-2.5-pro"]
        )
    )
    fallback_order: List[str] = Field(
        default_factory=lambda: ["gemini", "ollama"]
    )

class PoliciesConfig(BaseModel):
    dlp_enabled: bool = True
    air_gapped: bool = False
    compression_enabled: bool = True
    mode: str = "auto"
    breakpoint_enabled: bool = False
    offloading_enabled: bool = False
    auto_launch_ollama: bool = True
    ollama_binary_path: Optional[str] = None
    max_rework_iterations: int = 2
    active_model: str = "cascade:architect"
    architect_model: str = "gemini-4-neon"
    executor_model: str = "qwen2.5-coder:14b"
    reviewer_model: str = "gemini-4-neon"

class AppConfig(BaseModel):
    version: str = "1.0.0"
    server: ServerConfig = Field(default_factory=ServerConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    models: ModelsGroupConfig = Field(default_factory=ModelsGroupConfig)
    obsidian: ObsidianConfig = Field(default_factory=ObsidianConfig)
    ux: UxConfig = Field(default_factory=UxConfig)
    cascade: CascadeConfig = Field(default_factory=CascadeConfig)
    policies: PoliciesConfig = Field(default_factory=PoliciesConfig)

def load_config() -> AppConfig:
    cfg_path = get_config_path()
    cfg: AppConfig
    if cfg_path.exists():
        try:
            with open(cfg_path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            cfg = AppConfig(**data)
        except Exception as e:
            print(f"[WARN] Error loading {cfg_path}: {e}. Falling back to default settings.")
            cfg = AppConfig()
    else:
        cfg = AppConfig()

    env_port = os.getenv("ZCA_PORT", "").strip()
    if env_port.isdigit():
        port_val = int(env_port)
        if 1 <= port_val <= 65535:
            cfg.server.port = port_val
    return cfg

def save_config(cfg: AppConfig) -> bool:
    """Atomically writes AppConfig to config.yaml via unique temp file (pid + uuid) and os.replace."""
    cfg_path = get_config_path()
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_name(f"{cfg_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        data = cfg.model_dump() if hasattr(cfg, "model_dump") else cfg.dict()
        with open(tmp_path, "w", encoding="utf-8") as f:
            yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        with open(tmp_path, "r", encoding="utf-8") as f:
            reparsed = yaml.safe_load(f) or {}
        AppConfig(**reparsed)
        os.replace(tmp_path, cfg_path)
        return True
    except Exception as e:
        print(f"[ERROR] Failed to save config to {cfg_path}: {e}")
        return False
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass

config = load_config()
