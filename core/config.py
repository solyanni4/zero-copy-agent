import os
import sys
import json
import socket
import uuid
from enum import Enum
from pathlib import Path
from typing import Any, List, Optional, Dict, Tuple
import yaml
from pydantic import BaseModel, ConfigDict, Field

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


def apply_workspace_dir_from_argv(argv: Optional[list[str]] = None) -> Optional[Path]:
    """Parses --data-dir / --workspace from CLI args and sets ZCA_DATA_DIR before subsystem init."""
    args = list(sys.argv[1:] if argv is None else argv)
    raw_dir: Optional[str] = None
    for idx, token in enumerate(args):
        if token in ("--data-dir", "--workspace") and idx + 1 < len(args):
            raw_dir = args[idx + 1]
            break
        if token.startswith("--data-dir="):
            raw_dir = token.split("=", 1)[1]
            break
        if token.startswith("--workspace="):
            raw_dir = token.split("=", 1)[1]
            break
    if raw_dir and str(raw_dir).strip():
        resolved = Path(str(raw_dir).strip()).expanduser().resolve()
        resolved.mkdir(parents=True, exist_ok=True)
        os.environ["ZCA_DATA_DIR"] = str(resolved)
        return resolved
    return None


def is_isolated_workspace_active() -> bool:
    """Returns True when ZCA_DATA_DIR is set or a local .zca/ / zca.config.json marker exists in CWD."""
    if os.getenv("ZCA_DATA_DIR", "").strip():
        return True
    try:
        cwd = Path.cwd()
        return (cwd / ".zca").is_dir() or (cwd / "zca.config.json").is_file()
    except Exception:
        return False


def get_data_dir() -> Path:
    """
    Returns the user data directory for zero-copy-agent.
    Priority: ZCA_DATA_DIR (--data-dir/--workspace) -> local .zca/ or zca.config.json in CWD -> ~/.zero-copy-agent.
    Creates the directory if it does not exist.
    """
    env_dir = os.getenv("ZCA_DATA_DIR", "").strip()
    if env_dir:
        data_dir = Path(env_dir).expanduser().resolve()
    else:
        cwd = Path.cwd()
        if (cwd / ".zca").is_dir():
            data_dir = (cwd / ".zca").resolve()
        elif (cwd / "zca.config.json").is_file():
            data_dir = cwd.resolve()
        else:
            data_dir = (Path.home() / ".zero-copy-agent").resolve()
    data_dir.mkdir(parents=True, exist_ok=True)
    return data_dir


def get_log_file_path() -> Path:
    """Returns path to zero-copy-agent.log inside isolated data_dir when active, else %LOCALAPPDATA%/zero-copy-agent."""
    if is_isolated_workspace_active():
        log_dir = get_data_dir()
    else:
        log_dir = Path(os.getenv("LOCALAPPDATA", str(Path.home()))) / "zero-copy-agent"
        log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir / "zero-copy-agent.log"


def get_config_path() -> Path:
    env_path = os.getenv("CONFIG_PATH")
    if env_path:
        return Path(env_path)

    if is_isolated_workspace_active():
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


class LoggingConfig(BaseModel):
    enabled: bool = True
    level: str = "INFO"


def normalize_logging_level(level: Optional[str]) -> str:
    lvl = str(level or "INFO").strip().upper()
    if lvl in ("WARNING", "WARN"):
        return "WARN"
    if lvl in ("ERROR", "ERR", "CRITICAL", "FATAL"):
        return "ERROR"
    if lvl == "DEBUG":
        return "DEBUG"
    return "INFO"


def is_port_in_use(port: int, host: str = "127.0.0.1") -> bool:
    """Checks whether a TCP port is already actively listening on the local host."""
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            s.settimeout(0.25)
            return s.connect_ex((host, int(port))) == 0
    except Exception:
        return False


def validate_server_port(
    port: Any,
    *,
    current_port: Optional[int] = None,
    host: str = "127.0.0.1",
    check_busy: bool = True,
) -> Dict[str, Any]:
    """Validates a server TCP port (1..65535) and produces warnings for privileged (<1024) or busy ports."""
    try:
        if isinstance(port, bool):
            raise ValueError("bool")
        port_int = int(str(port).strip())
    except Exception:
        return {
            "valid": False,
            "port": None,
            "warnings": [],
            "port_busy": False,
            "privileged": False,
            "error": "Порт должен быть целым числом в диапазоне 1–65535.",
        }

    if port_int < 1 or port_int > 65535:
        return {
            "valid": False,
            "port": port_int,
            "warnings": [],
            "port_busy": False,
            "privileged": False,
            "error": f"Порт {port_int} вне допустимого диапазона 1–65535.",
        }

    warnings: List[str] = []
    privileged = port_int < 1024
    if privileged:
        warnings.append(
            f"Порт {port_int} относится к привилегированным (<1024) — на Windows/Linux могут потребоваться права администратора."
        )

    port_busy = False
    if check_busy and (current_port is None or int(current_port) != port_int):
        port_busy = is_port_in_use(port_int, host=host)
        if port_busy:
            warnings.append(
                f"Порт {port_int} сейчас занят другим процессом — выберите другой порт или освободите его перед перезапуском."
            )

    return {
        "valid": True,
        "port": port_int,
        "warnings": warnings,
        "port_busy": port_busy,
        "privileged": privileged,
        "error": None,
    }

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
    tab_cooldown_min_sec: float = 12.0
    tab_cooldown_max_sec: float = 25.0
    aistudio_cooldown_min_sec: float = 900.0
    aistudio_cooldown_max_sec: float = 3600.0

class ModelsGroupConfig(BaseModel):
    default: str = "gemini-3-flash-preview"
    available: List[ModelConfig] = Field(default_factory=list)
    catalog_url: str = "https://raw.githubusercontent.com/solyanni4/zero-copy-agent/main/models_catalog.json"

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

class LocalLLMProfile(str, Enum):
    AUTO = "auto"
    ECO = "eco"
    PERFORMANCE = "performance"


VALID_LOCAL_LLM_PROFILES = ("auto", "eco", "performance")
DEFAULT_ECO_NUM_CTX = 4096


def normalize_local_llm_profile(value: Optional[Any]) -> str:
    """Normalizes local LLM resource profile strictly to 'auto', 'eco', or 'performance'."""
    raw = getattr(value, "value", value)
    norm = str(raw or "auto").strip().lower()
    return norm if norm in VALID_LOCAL_LLM_PROFILES else "auto"


def normalize_local_llm_eco_num_ctx(value: Optional[Any]) -> int:
    """Normalizes eco profile context window size into a safe 512..32768 range (default 4096)."""
    if value is None or isinstance(value, bool):
        return DEFAULT_ECO_NUM_CTX
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return DEFAULT_ECO_NUM_CTX
    return max(512, min(32768, parsed))


class PoliciesConfig(BaseModel):
    dlp_enabled: bool = True
    air_gapped: bool = False
    compression_enabled: bool = True
    mode: str = "auto"
    breakpoint_enabled: bool = False
    offloading_enabled: bool = False
    local_llm_enabled: bool = True
    local_llm_profile: str = "auto"
    local_llm_eco_num_ctx: int = DEFAULT_ECO_NUM_CTX
    auto_launch_ollama: bool = False
    ollama_binary_path: Optional[str] = None
    max_rework_iterations: int = 2
    active_model: str = "cascade:architect"
    architect_model: str = "gemini-4-neon"
    executor_model: str = "qwen2.5-coder:14b"
    reviewer_model: str = "gemini-4-neon"

class ExecutionProfile(str, Enum):
    LOCAL_ONLY = "local_only"
    WEB_ONLY = "web_only"
    WEB_LOCAL = "web_local"
    HYBRID = "hybrid"
    API_MIXED = "api_mixed"
    PAID_ESCALATION = "paid_escalation"


class ExecutionPolicyConfig(BaseModel):
    model_config = ConfigDict(use_enum_values=True)
    profile: ExecutionProfile = ExecutionProfile.WEB_ONLY
    local_llm_enabled: bool = True
    local_llm_profile: str = "auto"
    local_llm_eco_num_ctx: int = DEFAULT_ECO_NUM_CTX
    auto_select_hybrid: bool = False
    explicit_web_only: bool = False
    cross_provider_fallback: bool = False
    enabled_providers: Dict[str, bool] = Field(default_factory=dict)
    web_sessions_jsonl_enabled: bool = False
    web_sessions_jsonl_max_entries: int = 200
    log_full_sessions: bool = False
    pre_tier0_enabled: bool = True
    pre_tier0_heuristic_threshold: float = 0.78
    semantic_router_enabled: bool = True
    semantic_embed_model: str = "nomic-embed-text"
    local_router_model: Optional[str] = None
    local_router_timeout_ms: int = 800


def detect_installed_local_ollama_models() -> List[str]:
    """Scans local Ollama manifests on disk without making any HTTP request to :11434."""
    env_dir = os.getenv("OLLAMA_MODELS", "").strip()
    candidates = [Path(env_dir)] if env_dir else [
        Path.home() / ".ollama" / "models",
        Path("C:/Users") / os.getenv("USERNAME", "") / ".ollama" / "models" if os.name == "nt" else Path("/usr/share/ollama/.ollama/models"),
    ]
    found: List[str] = []
    seen = set()
    for base in candidates:
        manifests_root = base / "manifests"
        if not manifests_root.is_dir():
            continue
        try:
            for p in manifests_root.rglob("*"):
                if not p.is_file():
                    continue
                parts = p.relative_to(manifests_root).parts
                if len(parts) < 2:
                    continue
                tag = parts[-1]
                model_name = parts[-2]
                full = f"{model_name}:{tag}"
                if "embed" in full.lower() or full in seen:
                    continue
                seen.add(full)
                found.append(full)
        except Exception:
            continue
    return found


def resolve_effective_execution_profile(
    policy: Optional[ExecutionPolicyConfig],
    *,
    local_models_found: bool,
) -> ExecutionProfile:
    """Resolves hybrid vs web_only automatically when auto_select_hybrid=True and explicit_web_only=False."""
    if policy is None:
        return ExecutionProfile.HYBRID if local_models_found else ExecutionProfile.WEB_ONLY
    raw_prof = getattr(policy, "profile", ExecutionProfile.WEB_ONLY)
    try:
        cur_prof = ExecutionProfile(getattr(raw_prof, "value", str(raw_prof)).strip().lower())
    except Exception:
        cur_prof = ExecutionProfile.WEB_ONLY
    if getattr(policy, "explicit_web_only", False) or not getattr(policy, "auto_select_hybrid", False):
        return cur_prof
    return ExecutionProfile.HYBRID if local_models_found else ExecutionProfile.WEB_ONLY


BLOCKED_PAID_MODELS: frozenset[str] = frozenset({
    "gemini-4-carbon",
    "antigravity-preview-09-2026",
    "genie-4",
})


class SecurityPolicyError(RuntimeError):
    """Raised when a blocked paid model is requested before touching any browser/API."""


def normalize_model_id(model_id: Optional[str]) -> str:
    raw = str(model_id or "").strip().lower()
    for prefix in ("aistudio-web/", "aistudio/", "models/", "google/", "gemini/"):
        if raw.startswith(prefix):
            raw = raw[len(prefix):]
    return raw


def is_model_blocked(model_id: Optional[str]) -> bool:
    return normalize_model_id(model_id) in BLOCKED_PAID_MODELS


def assert_model_not_blocked(model_id: Optional[str]) -> None:
    norm = normalize_model_id(model_id)
    if norm in BLOCKED_PAID_MODELS:
        raise SecurityPolicyError(
            f"Модель '{model_id}' заблокирована политикой безопасности (BLOCKED_PAID_MODELS)."
        )


def resolve_execution_channel(
    provider: Optional[str],
    auth_type: Optional[str] = None,
    protocol: Optional[str] = None,
    base_url: Optional[str] = None,
) -> str:
    """Classifies an account/provider into canonical execution channel for policy enforcement."""
    prov = str(provider or "").strip().lower()
    auth = str(auth_type or "").strip().lower()
    proto = str(protocol or "").strip().lower()
    url = str(base_url or "").strip().lower()

    if prov == "mock":
        return "mock"
    if prov == "ollama" or auth == "local":
        return "ollama"
    if prov in ("aistudio-web", "aistudio", "aistudio_web"):
        return "aistudio_web"
    if auth in ("browser_session", "gemini_web_cookies") or proto == "gemini_web_cookies":
        return "chrome_bridge"
    if proto == "anthropic" or prov in ("anthropic", "claude"):
        return "anthropic_paid" if auth == "api_key" else "chrome_bridge"
    if (
        proto == "gemini"
        or prov in ("gemini", "google", "google_api")
        or "generativelanguage.googleapis.com" in url
    ):
        return "google_api" if auth == "api_key" else "chrome_bridge"
    if auth == "api_key":
        return "external_api"
    return "chrome_bridge"


VALID_CONTOURS: Tuple[str, ...] = (
    "google:gemini-web",
    "google:aistudio",
    "google:api",
    "google:antigravity",
    "local:ollama",
)

VALID_ROLE_TAGS: Tuple[str, ...] = (
    "architect",
    "coder",
    "fixer",
    "auditor",
)


def resolve_contour(
    provider: Optional[str] = None,
    channel: Optional[str] = None,
    auth_type: Optional[str] = None,
    protocol: Optional[str] = None,
    base_url: Optional[str] = None,
    account_id: Optional[str] = None,
    source: Optional[str] = None,
) -> str:
    """Maps provider/channel/auth metadata to a canonical isolated contour ID without conflating Google contours."""
    prov = str(provider or "").strip().lower()
    ch = str(channel or "").strip().lower()
    auth = str(auth_type or "").strip().lower()
    proto = str(protocol or "").strip().lower()
    url = str(base_url or "").strip().lower()
    acc = str(account_id or "").strip().lower()
    src = str(source or "").strip().lower()

    if any(t in ("google:antigravity", "antigravity", "ide_fallback", "ide-fallback") for t in (prov, ch, src, acc)):
        return "google:antigravity"
    if "antigravity" in ch or "antigravity" in src or "ide_fallback" in ch:
        return "google:antigravity"

    aistudio_tokens = ("aistudio-web", "aistudio", "aistudio_web", "ai studio web", "google:aistudio")
    if prov in aistudio_tokens or ch in aistudio_tokens or acc in aistudio_tokens:
        return "google:aistudio"

    ollama_tokens = ("ollama", "local gpu", "local_gpu", "local:ollama")
    if prov == "ollama" or auth == "local" or ch in ollama_tokens or acc == "ollama":
        return "local:ollama"

    is_google = (
        prov in ("gemini", "google", "google_api", "gemini-web", "google:gemini-web", "google:api")
        or ch in ("google:gemini-web", "google:api", "gemini-web", "web cookies", "chrome bridge", "chrome_bridge", "cdp", "bridge_ws")
        or proto in ("gemini", "gemini_web_cookies")
        or "generativelanguage.googleapis.com" in url
        or "gemini-web" in acc
    )
    if is_google:
        if ch in ("google:api", "api", "google_api") or (auth == "api_key" and ch not in ("chrome bridge", "gemini-web", "web cookies", "cdp", "bridge_ws")):
            return "google:api"
        return "google:gemini-web"

    if prov == "mock" or ch == "mock":
        return "mock:local"
    transport = "api" if auth == "api_key" or ch == "api" else ("web" if auth in ("browser_session", "gemini_web_cookies") or ch in ("chrome bridge", "cdp", "bridge_ws", "web cookies") else (ch or "api"))
    clean_prov = prov or "external"
    return f"{clean_prov}:{transport}"


def normalize_role_tag(role_tag: Optional[str] = None, stage: Optional[str] = None) -> Optional[str]:
    """Normalizes or infers model role tag: architect | coder | fixer | auditor."""
    raw = str(role_tag or "").strip().lower().strip("[]")
    if raw in VALID_ROLE_TAGS:
        return raw
    role_aliases = {
        "planner": "architect",
        "design": "architect",
        "decompose": "architect",
        "arch": "architect",
        "impl": "coder",
        "generate": "coder",
        "executor": "coder",
        "repair": "fixer",
        "heal": "fixer",
        "rework": "fixer",
        "review": "auditor",
        "verify": "auditor",
        "reviewer": "auditor",
    }
    if raw in role_aliases:
        return role_aliases[raw]

    st = str(stage or "").strip().lower()
    if not st:
        return None
    if any(k in st for k in ("review", "audit", "visual_qc", "qc")):
        return "auditor"
    if any(k in st for k in ("rework", "repair", "fix", "brep", "webfix", "force", "contract_recovery", "heal")):
        return "fixer"
    if any(k in st for k in ("decompose", "arch", "plan", "clar")):
        return "architect"
    if any(k in st for k in ("impl", "batch", "model_call", "local_gpu", "execute", "coder")):
        return "coder"
    return None


def is_provider_enabled_by_policy(
    provider: Optional[str],
    auth_type: Optional[str] = None,
    protocol: Optional[str] = None,
    base_url: Optional[str] = None,
    policy: Optional[ExecutionPolicyConfig] = None,
    account_enabled: Optional[bool] = True,
) -> Tuple[bool, str]:
    """Checks whether a provider/account is permitted by explicit enabled flag and ExecutionProfile."""
    if account_enabled is False:
        return False, "disabled_by_config"

    eff_policy = policy or ExecutionPolicyConfig()
    prov_low = str(provider or "").strip().lower()
    channel = resolve_execution_channel(provider, auth_type, protocol, base_url)

    if prov_low and eff_policy.enabled_providers.get(prov_low) is False:
        return False, f"disabled_by_config:{prov_low}"
    if eff_policy.enabled_providers.get(channel) is False:
        return False, f"disabled_by_config:{channel}"
    if channel == "ollama" and getattr(eff_policy, "local_llm_enabled", True) is False:
        return False, "disabled_by_user:local_llm"
    if prov_low in ("antigravity", "google:antigravity", "ide_fallback") or str(auth_type or "").strip().lower() in ("antigravity", "ide_fallback"):
        if not is_ide_enabled("antigravity"):
            return False, "disabled_by_user:antigravity"

    prof = eff_policy.profile
    if isinstance(prof, str):
        try:
            prof = ExecutionProfile(prof.strip().lower())
        except Exception:
            prof = ExecutionProfile.WEB_LOCAL

    if prof == ExecutionProfile.LOCAL_ONLY:
        if channel in ("ollama", "mock"):
            return True, "ok"
        return False, f"disabled_by_profile:{prof.value}"

    if prof == ExecutionProfile.WEB_ONLY:
        if channel in ("chrome_bridge", "aistudio_web", "mock"):
            return True, "ok"
        return False, f"disabled_by_profile:{prof.value}"

    if prof in (ExecutionProfile.WEB_LOCAL, ExecutionProfile.HYBRID):
        if channel in ("chrome_bridge", "aistudio_web", "ollama", "mock"):
            return True, "ok"
        return False, f"disabled_by_profile:{prof.value}"

    if prof == ExecutionProfile.API_MIXED:
        if channel in ("chrome_bridge", "aistudio_web", "ollama", "mock", "google_api", "external_api"):
            return True, "ok"
        return False, f"disabled_by_profile:{prof.value}"

    # PAID_ESCALATION permits all configured providers
    return True, "ok"


class PromptTranslationConfig(BaseModel):
    enabled: bool = False
    min_chars: int = 2500
    cyrillic_ratio_threshold: float = 0.25
    model: Optional[str] = None


class OrchestrationMode(str, Enum):
    AUTO = "auto"
    FULL_ZCA = "full_zca"
    MANUAL = "manual"


def normalize_orchestration_mode(raw: Optional[str]) -> str:
    val = str(raw or "auto").strip().lower()
    if val in ("full_zca", "full-zca", "cascade", "only_zca"):
        return "full_zca"
    if val == "manual":
        return "manual"
    return "auto"


class ManualChainStep(BaseModel):
    contour: str = "google:gemini-web"
    model: str
    enabled: bool = True


class ManualChainPreset(BaseModel):
    name: str
    steps: List[ManualChainStep] = Field(default_factory=list)
    role_overrides: Dict[str, str] = Field(default_factory=dict)
    on_step_failure: str = "next"  # "next" | "stop"


class OrchestrationConfig(BaseModel):
    mode: str = "auto"  # "auto" | "full_zca" | "manual"
    manual_chain: List[ManualChainStep] = Field(default_factory=list)
    role_overrides: Dict[str, str] = Field(default_factory=dict)
    on_step_failure: str = "next"  # "next" | "stop"
    active_preset: Optional[str] = None
    presets: Dict[str, ManualChainPreset] = Field(default_factory=dict)
    max_ide_reworks: int = 2


def _is_local_ollama_step(contour: str, model: str) -> bool:
    c = str(contour or "").strip().lower()
    m = str(model or "").strip().lower()
    if c in ("local:ollama", "ollama", "local"):
        return True
    if m.startswith("ollama/"):
        return True
    if ":" in m and not m.startswith(("gemini", "gemma", "claude", "gpt", "grok")):
        return True
    return False


def resolve_manual_chain_candidates(
    cfg: "AppConfig",
    role_tag: Optional[str] = None,
) -> List[Tuple[str, str]]:
    """Returns ordered (contour, model) pairs for manual mode, respecting role_overrides and local_llm_enabled."""
    orch = getattr(cfg, "orchestration", None)
    if orch is None:
        return []
    local_allowed = bool(
        getattr(getattr(cfg, "execution", None), "local_llm_enabled", True)
        and getattr(getattr(cfg, "policies", None), "local_llm_enabled", True)
    )
    out: List[Tuple[str, str]] = []
    seen = set()

    role_key = str(role_tag or "").strip().lower()
    role_ov = (getattr(orch, "role_overrides", None) or {}).get(role_key) if role_key else None
    if role_ov and str(role_ov).strip():
        ov_model = str(role_ov).strip()
        ov_contour = "local:ollama" if _is_local_ollama_step("", ov_model) else "google:gemini-web"
        if ov_contour == "local:ollama" and not ov_model.startswith("ollama/"):
            ov_model = f"ollama/{ov_model}"
        if local_allowed or not _is_local_ollama_step(ov_contour, ov_model):
            key = (ov_contour, ov_model.lower())
            seen.add(key)
            out.append((ov_contour, ov_model))

    for step in getattr(orch, "manual_chain", None) or []:
        if not getattr(step, "enabled", True):
            continue
        m_raw = str(getattr(step, "model", "") or "").strip()
        if not m_raw:
            continue
        c_raw = str(getattr(step, "contour", "") or "google:gemini-web").strip() or "google:gemini-web"
        is_loc = _is_local_ollama_step(c_raw, m_raw)
        if is_loc and not local_allowed:
            continue
        eff_model = f"ollama/{m_raw}" if (is_loc and not m_raw.startswith("ollama/")) else m_raw
        eff_contour = "local:ollama" if is_loc else c_raw
        key = (eff_contour, eff_model.lower())
        if key not in seen:
            seen.add(key)
            out.append((eff_contour, eff_model))
    return out


class IdeAutoConnectPolicy(str, Enum):
    MANUAL = "manual"
    ALLOWED_ONLY = "allowed_only"
    AUTO_DISCOVER = "auto_discover"


def normalize_ide_auto_connect_policy(raw: Optional[str]) -> str:
    val = str(raw or "allowed_only").strip().lower()
    if val in ("manual", "off", "none"):
        return IdeAutoConnectPolicy.MANUAL.value
    if val in ("auto_discover", "auto-discover", "auto", "discover"):
        return IdeAutoConnectPolicy.AUTO_DISCOVER.value
    return IdeAutoConnectPolicy.ALLOWED_ONLY.value


class IdeIntegrationsConfig(BaseModel):
    antigravity_enabled: bool = True
    auto_connect_policy: str = "allowed_only"
    enabled_ides: Dict[str, bool] = Field(default_factory=lambda: {"antigravity": True})


def _sync_ide_integrations(cfg: "AppConfig") -> None:
    ide_cfg = getattr(cfg, "ide_integrations", None)
    if ide_cfg is None:
        ide_cfg = IdeIntegrationsConfig()
        cfg.ide_integrations = ide_cfg
    ide_cfg.auto_connect_policy = normalize_ide_auto_connect_policy(getattr(ide_cfg, "auto_connect_policy", "allowed_only"))
    enabled_map = dict(getattr(ide_cfg, "enabled_ides", None) or {})
    ag_flag = bool(getattr(ide_cfg, "antigravity_enabled", True))
    if enabled_map.get("antigravity") is False or ag_flag is False:
        ide_cfg.antigravity_enabled = False
        enabled_map["antigravity"] = False
    else:
        ide_cfg.antigravity_enabled = True
        enabled_map["antigravity"] = True
    ide_cfg.enabled_ides = enabled_map


def is_ide_enabled(ide_id: str, cfg: Optional["AppConfig"] = None) -> bool:
    """Returns True unless the user explicitly disabled the target IDE integration."""
    target_cfg = cfg if cfg is not None else globals().get("config")
    ide_cfg = getattr(target_cfg, "ide_integrations", None) if target_cfg is not None else None
    if ide_cfg is None:
        return True
    key = str(ide_id or "").strip().lower()
    enabled_map = getattr(ide_cfg, "enabled_ides", None) or {}
    if key in ("antigravity", "google:antigravity", "agy"):
        if getattr(ide_cfg, "antigravity_enabled", True) is False:
            return False
        if enabled_map.get("antigravity") is False:
            return False
        return True
    return enabled_map.get(key, True) is not False


class AppConfig(BaseModel):
    version: str = "1.0.0"
    server: ServerConfig = Field(default_factory=ServerConfig)
    browser: BrowserConfig = Field(default_factory=BrowserConfig)
    models: ModelsGroupConfig = Field(default_factory=ModelsGroupConfig)
    obsidian: ObsidianConfig = Field(default_factory=ObsidianConfig)
    ux: UxConfig = Field(default_factory=UxConfig)
    cascade: CascadeConfig = Field(default_factory=CascadeConfig)
    policies: PoliciesConfig = Field(default_factory=PoliciesConfig)
    execution: ExecutionPolicyConfig = Field(default_factory=ExecutionPolicyConfig)
    logging: LoggingConfig = Field(default_factory=LoggingConfig)
    prompt_translation: PromptTranslationConfig = Field(default_factory=PromptTranslationConfig)
    orchestration: OrchestrationConfig = Field(default_factory=OrchestrationConfig)
    ide_integrations: IdeIntegrationsConfig = Field(default_factory=IdeIntegrationsConfig)


def _is_under_pytest() -> bool:
    return "pytest" in sys.modules or bool(os.environ.get("PYTEST_CURRENT_TEST"))


def get_user_settings_path() -> Path:
    """Returns path to persistent user settings JSON inside ZCA Data Dir."""
    return get_data_dir() / "user_settings.json"


def _sync_local_llm_settings(cfg: "AppConfig") -> None:
    """Keeps local_llm_enabled, local_llm_profile, and local_llm_eco_num_ctx synchronized."""
    if getattr(cfg.policies, "local_llm_enabled", True) is False or getattr(cfg.execution, "local_llm_enabled", True) is False:
        cfg.policies.local_llm_enabled = False
        cfg.execution.local_llm_enabled = False
    else:
        cfg.policies.local_llm_enabled = True
        cfg.execution.local_llm_enabled = True

    ex_prof = normalize_local_llm_profile(getattr(cfg.execution, "local_llm_profile", "auto"))
    pol_prof = normalize_local_llm_profile(getattr(cfg.policies, "local_llm_profile", "auto"))
    eff_prof = ex_prof if ex_prof != "auto" else pol_prof
    cfg.execution.local_llm_profile = eff_prof
    cfg.policies.local_llm_profile = eff_prof

    ex_ctx = normalize_local_llm_eco_num_ctx(getattr(cfg.execution, "local_llm_eco_num_ctx", DEFAULT_ECO_NUM_CTX))
    pol_ctx = normalize_local_llm_eco_num_ctx(getattr(cfg.policies, "local_llm_eco_num_ctx", DEFAULT_ECO_NUM_CTX))
    eff_ctx = ex_ctx if ex_ctx != DEFAULT_ECO_NUM_CTX else pol_ctx
    cfg.execution.local_llm_eco_num_ctx = eff_ctx
    cfg.policies.local_llm_eco_num_ctx = eff_ctx


def _extract_user_settings_snapshot(cfg: AppConfig) -> Dict[str, Any]:
    exec_prof = getattr(cfg.execution, "profile", ExecutionProfile.WEB_ONLY)
    exec_prof_str = getattr(exec_prof, "value", str(exec_prof))
    local_enabled = bool(
        getattr(cfg.execution, "local_llm_enabled", True)
        and getattr(cfg.policies, "local_llm_enabled", True)
    )
    local_profile = normalize_local_llm_profile(
        getattr(cfg.execution, "local_llm_profile", getattr(cfg.policies, "local_llm_profile", "auto"))
    )
    eco_num_ctx = normalize_local_llm_eco_num_ctx(
        getattr(cfg.execution, "local_llm_eco_num_ctx", getattr(cfg.policies, "local_llm_eco_num_ctx", DEFAULT_ECO_NUM_CTX))
    )
    return {
        "server": {
            "port": int(getattr(cfg.server, "port", 8000) or 8000),
            "host": str(getattr(cfg.server, "host", "127.0.0.1") or "127.0.0.1"),
        },
        "local_llm": {
            "enabled": local_enabled,
            "profile": local_profile,
            "eco_num_ctx": eco_num_ctx,
            "auto_launch_ollama": bool(getattr(cfg.policies, "auto_launch_ollama", False)),
        },
        "logging": {
            "enabled": bool(getattr(cfg.logging, "enabled", True)),
            "level": normalize_logging_level(getattr(cfg.logging, "level", "INFO")),
            "web_sessions_jsonl_enabled": bool(getattr(cfg.execution, "web_sessions_jsonl_enabled", False)),
            "log_full_sessions": bool(getattr(cfg.execution, "log_full_sessions", False)),
        },
        "browser": {
            "auto_launch_browser": bool(getattr(cfg.browser, "auto_launch_browser", True)),
        },
        "execution": {
            "profile": exec_prof_str,
            "local_llm_enabled": local_enabled,
            "local_llm_profile": local_profile,
            "local_llm_eco_num_ctx": eco_num_ctx,
            "web_sessions_jsonl_enabled": bool(getattr(cfg.execution, "web_sessions_jsonl_enabled", False)),
            "log_full_sessions": bool(getattr(cfg.execution, "log_full_sessions", False)),
        },
        "policies": {
            "dlp_enabled": bool(getattr(cfg.policies, "dlp_enabled", True)),
            "air_gapped": bool(getattr(cfg.policies, "air_gapped", False)),
            "compression_enabled": bool(getattr(cfg.policies, "compression_enabled", True)),
            "mode": str(getattr(cfg.policies, "mode", "auto") or "auto"),
            "breakpoint_enabled": bool(getattr(cfg.policies, "breakpoint_enabled", False)),
            "offloading_enabled": bool(getattr(cfg.policies, "offloading_enabled", False)),
            "local_llm_enabled": local_enabled,
            "auto_launch_ollama": bool(getattr(cfg.policies, "auto_launch_ollama", False)),
            "max_rework_iterations": int(getattr(cfg.policies, "max_rework_iterations", 2)),
            "active_model": str(getattr(cfg.policies, "active_model", "cascade:architect") or "cascade:architect"),
            "architect_model": str(getattr(cfg.policies, "architect_model", "gemini-4-neon") or "gemini-4-neon"),
            "executor_model": str(getattr(cfg.policies, "executor_model", "qwen2.5-coder:14b") or "qwen2.5-coder:14b"),
            "reviewer_model": str(getattr(cfg.policies, "reviewer_model", "gemini-4-neon") or "gemini-4-neon"),
        },
        "orchestration": {
            "mode": normalize_orchestration_mode(getattr(getattr(cfg, "orchestration", None), "mode", "auto")),
            "manual_chain": [
                s.model_dump() if hasattr(s, "model_dump") else s.dict()
                for s in (getattr(getattr(cfg, "orchestration", None), "manual_chain", None) or [])
            ],
            "role_overrides": dict(getattr(getattr(cfg, "orchestration", None), "role_overrides", None) or {}),
            "on_step_failure": (
                "stop"
                if str(getattr(getattr(cfg, "orchestration", None), "on_step_failure", "next") or "next").lower() == "stop"
                else "next"
            ),
            "active_preset": getattr(getattr(cfg, "orchestration", None), "active_preset", None),
            "presets": {
                k: (v.model_dump() if hasattr(v, "model_dump") else v.dict())
                for k, v in (getattr(getattr(cfg, "orchestration", None), "presets", None) or {}).items()
            },
            "max_ide_reworks": max(1, min(10, int(getattr(getattr(cfg, "orchestration", None), "max_ide_reworks", 2) or 2))),
        },
        "ide_integrations": {
            "antigravity_enabled": is_ide_enabled("antigravity", cfg),
            "auto_connect_policy": normalize_ide_auto_connect_policy(
                getattr(getattr(cfg, "ide_integrations", None), "auto_connect_policy", "allowed_only")
            ),
            "enabled_ides": dict(getattr(getattr(cfg, "ide_integrations", None), "enabled_ides", None) or {"antigravity": True}),
        },
    }


def _apply_user_settings_dict(cfg: AppConfig, data: Dict[str, Any]) -> None:
    if not isinstance(data, dict):
        return
    srv = data.get("server")
    if isinstance(srv, dict):
        raw_port = srv.get("port")
        if isinstance(raw_port, int) and not isinstance(raw_port, bool) and 1 <= raw_port <= 65535:
            cfg.server.port = raw_port
        if isinstance(srv.get("host"), str) and srv["host"].strip():
            cfg.server.host = srv["host"].strip()

    log_sec = data.get("logging")
    if isinstance(log_sec, dict):
        if "enabled" in log_sec:
            cfg.logging.enabled = bool(log_sec["enabled"])
        if "level" in log_sec:
            cfg.logging.level = normalize_logging_level(log_sec["level"])
        if "web_sessions_jsonl_enabled" in log_sec:
            cfg.execution.web_sessions_jsonl_enabled = bool(log_sec["web_sessions_jsonl_enabled"])
        if "log_full_sessions" in log_sec:
            cfg.execution.log_full_sessions = bool(log_sec["log_full_sessions"])

    br_sec = data.get("browser")
    if isinstance(br_sec, dict) and "auto_launch_browser" in br_sec:
        cfg.browser.auto_launch_browser = bool(br_sec["auto_launch_browser"])

    ex_sec = data.get("execution")
    if isinstance(ex_sec, dict):
        if "profile" in ex_sec:
            try:
                cfg.execution.profile = ExecutionProfile(str(ex_sec["profile"]).strip().lower())
            except Exception:
                pass
        if "local_llm_enabled" in ex_sec:
            cfg.execution.local_llm_enabled = bool(ex_sec["local_llm_enabled"])
            cfg.policies.local_llm_enabled = bool(ex_sec["local_llm_enabled"])
        if "local_llm_profile" in ex_sec:
            prof_val = normalize_local_llm_profile(ex_sec["local_llm_profile"])
            cfg.execution.local_llm_profile = prof_val
            cfg.policies.local_llm_profile = prof_val
        if "local_llm_eco_num_ctx" in ex_sec:
            ctx_val = normalize_local_llm_eco_num_ctx(ex_sec["local_llm_eco_num_ctx"])
            cfg.execution.local_llm_eco_num_ctx = ctx_val
            cfg.policies.local_llm_eco_num_ctx = ctx_val
        if "web_sessions_jsonl_enabled" in ex_sec:
            cfg.execution.web_sessions_jsonl_enabled = bool(ex_sec["web_sessions_jsonl_enabled"])
        if "log_full_sessions" in ex_sec:
            cfg.execution.log_full_sessions = bool(ex_sec["log_full_sessions"])

    pol_sec = data.get("policies")
    if isinstance(pol_sec, dict):
        for field in (
            "dlp_enabled",
            "air_gapped",
            "compression_enabled",
            "breakpoint_enabled",
            "offloading_enabled",
            "local_llm_enabled",
            "auto_launch_ollama",
        ):
            if field in pol_sec:
                setattr(cfg.policies, field, bool(pol_sec[field]))
        if "mode" in pol_sec and isinstance(pol_sec["mode"], str):
            cfg.policies.mode = pol_sec["mode"]
            cfg.cascade.mode = pol_sec["mode"]
        if "max_rework_iterations" in pol_sec:
            try:
                clamped = max(0, min(5, int(pol_sec["max_rework_iterations"])))
                cfg.policies.max_rework_iterations = clamped
                cfg.cascade.max_rework_iterations = clamped
            except Exception:
                pass
        for sfield in ("active_model", "architect_model", "executor_model", "reviewer_model"):
            if sfield in pol_sec and isinstance(pol_sec[sfield], str) and pol_sec[sfield].strip():
                setattr(cfg.policies, sfield, pol_sec[sfield].strip())
        if "local_llm_profile" in pol_sec:
            prof_val = normalize_local_llm_profile(pol_sec["local_llm_profile"])
            cfg.policies.local_llm_profile = prof_val
            cfg.execution.local_llm_profile = prof_val
        if "local_llm_eco_num_ctx" in pol_sec:
            ctx_val = normalize_local_llm_eco_num_ctx(pol_sec["local_llm_eco_num_ctx"])
            cfg.policies.local_llm_eco_num_ctx = ctx_val
            cfg.execution.local_llm_eco_num_ctx = ctx_val

    llm_sec = data.get("local_llm")
    if isinstance(llm_sec, dict):
        if "enabled" in llm_sec:
            val = bool(llm_sec["enabled"])
            cfg.execution.local_llm_enabled = val
            cfg.policies.local_llm_enabled = val
        if "profile" in llm_sec:
            prof_val = normalize_local_llm_profile(llm_sec["profile"])
            cfg.execution.local_llm_profile = prof_val
            cfg.policies.local_llm_profile = prof_val
        if "eco_num_ctx" in llm_sec:
            ctx_val = normalize_local_llm_eco_num_ctx(llm_sec["eco_num_ctx"])
            cfg.execution.local_llm_eco_num_ctx = ctx_val
            cfg.policies.local_llm_eco_num_ctx = ctx_val
        if "auto_launch_ollama" in llm_sec:
            cfg.policies.auto_launch_ollama = bool(llm_sec["auto_launch_ollama"])

    orch_sec = data.get("orchestration")
    if isinstance(orch_sec, dict):
        try:
            cfg.orchestration = OrchestrationConfig(**orch_sec)
            cfg.orchestration.mode = normalize_orchestration_mode(cfg.orchestration.mode)
            cfg.orchestration.on_step_failure = "stop" if str(cfg.orchestration.on_step_failure).lower() == "stop" else "next"
            cfg.orchestration.max_ide_reworks = max(1, min(10, int(cfg.orchestration.max_ide_reworks or 2)))
        except Exception as exc:
            print(f"[WARN] Invalid orchestration user_settings section ignored: {exc}")

    ide_sec = data.get("ide_integrations")
    if isinstance(ide_sec, dict):
        try:
            if getattr(cfg, "ide_integrations", None) is None:
                cfg.ide_integrations = IdeIntegrationsConfig()
            if "auto_connect_policy" in ide_sec:
                cfg.ide_integrations.auto_connect_policy = normalize_ide_auto_connect_policy(ide_sec["auto_connect_policy"])
            if isinstance(ide_sec.get("enabled_ides"), dict):
                cfg.ide_integrations.enabled_ides = {
                    str(k).strip().lower(): bool(v)
                    for k, v in ide_sec["enabled_ides"].items()
                    if str(k or "").strip()
                }
            if "antigravity_enabled" in ide_sec:
                ag_val = bool(ide_sec["antigravity_enabled"])
                cfg.ide_integrations.antigravity_enabled = ag_val
                cfg.ide_integrations.enabled_ides["antigravity"] = ag_val
            _sync_ide_integrations(cfg)
        except Exception as exc:
            print(f"[WARN] Invalid ide_integrations user_settings section ignored: {exc}")


def save_user_settings(cfg: AppConfig) -> bool:
    """Atomically saves persistent user settings to Data Dir (user_settings.json)."""
    if _is_under_pytest() and not is_isolated_workspace_active():
        return True
    settings_path = get_user_settings_path()
    settings_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = settings_path.with_name(f"{settings_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    try:
        payload = _extract_user_settings_snapshot(cfg)
        with open(tmp_path, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp_path, settings_path)
        return True
    except Exception as e:
        print(f"[ERROR] Failed to save user settings to {settings_path}: {e}")
        return False
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass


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

    # Apply persisted user settings from Data Dir (unless explicitly isolated via CONFIG_PATH without ZCA_DATA_DIR)
    should_overlay_user_settings = (
        not os.getenv("CONFIG_PATH")
        or is_isolated_workspace_active()
    )
    if should_overlay_user_settings and not (_is_under_pytest() and not is_isolated_workspace_active()):
        settings_path = get_user_settings_path()
        if settings_path.is_file():
            try:
                with open(settings_path, "r", encoding="utf-8") as sf:
                    user_data = json.load(sf) or {}
                _apply_user_settings_dict(cfg, user_data)
            except Exception as e:
                print(f"[WARN] Error loading {settings_path}: {e}")

    # Keep local_llm_* settings synchronized between policies and execution
    _sync_local_llm_settings(cfg)

    _sync_ide_integrations(cfg)

    cfg.logging.level = normalize_logging_level(getattr(cfg.logging, "level", "INFO"))
    _sync_ide_integrations(cfg)

    if (
        cfg.execution.local_llm_enabled
        and getattr(cfg.execution, "auto_select_hybrid", False)
        and not getattr(cfg.execution, "explicit_web_only", False)
    ):
        local_models = detect_installed_local_ollama_models()
        cfg.execution.profile = resolve_effective_execution_profile(
            cfg.execution, local_models_found=bool(local_models)
        )

    env_port = os.getenv("ZCA_PORT", "").strip()
    if env_port.isdigit():
        port_val = int(env_port)
        if 1 <= port_val <= 65535:
            cfg.server.port = port_val
    env_prof = os.getenv("ZCA_EXECUTION_PROFILE", "").strip().lower()
    if env_prof:
        try:
            cfg.execution.profile = ExecutionProfile(env_prof)
        except Exception:
            pass
    if getattr(cfg.policies, "air_gapped", False):
        cfg.execution.profile = ExecutionProfile.LOCAL_ONLY
    if str(getattr(cfg.models, "default", "") or "").strip().lower() in ("gemini-advanced", "gemini-2.5-flash"):
        cfg.models.default = "gemini-4-neon"
    return cfg


def save_config(cfg: AppConfig) -> bool:
    """Atomically writes AppConfig to config.yaml and persists user_settings.json into Data Dir."""
    # Keep local_llm_* settings synchronized before writing
    _sync_local_llm_settings(cfg)

    _sync_ide_integrations(cfg)

    cfg_path = get_config_path()
    # Never write back into PyInstaller's temporary _MEIPASS directory
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        try:
            if Path(cfg_path).resolve().is_relative_to(Path(meipass).resolve()):
                cfg_path = get_data_dir() / "config.yaml"
        except Exception:
            pass

    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = cfg_path.with_name(f"{cfg_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    config_ok = False
    try:
        data = cfg.model_dump(mode="json") if hasattr(cfg, "model_dump") else cfg.dict()
        with open(tmp_path, "w", encoding="utf-8") as f:
            yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)
        with open(tmp_path, "r", encoding="utf-8") as f:
            reparsed = yaml.safe_load(f) or {}
        AppConfig(**reparsed)
        os.replace(tmp_path, cfg_path)
        config_ok = True
    except Exception as e:
        print(f"[ERROR] Failed to save config to {cfg_path}: {e}")
        config_ok = False
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except Exception:
                pass

    settings_ok = save_user_settings(cfg)
    return bool(config_ok and settings_ok)

config = load_config()
