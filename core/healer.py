"""
Auto-Healing Subscriptions & Configuration Engine for zero-copy-agent.
Validates Pydantic schemas, repairs deprecated model IDs, merges duplicate accounts,
populates newly discovered models, and performs atomic file operations with .bak rotation.
"""

import os
import re
import sys
import uuid
import yaml
import shutil
import logging
from pathlib import Path
from datetime import datetime
from typing import Dict, Any, List, Optional, Tuple, Set
from pydantic import BaseModel, Field

from core.attribution import get_display_name
from core.config import get_data_dir, get_runtime_cwd

logger = logging.getLogger("zcao.healer")

# Known deprecated model mappings to current replacements
MODEL_MIGRATIONS: Dict[str, str] = {
    "gemini-1.5-pro": "gemini-2.5-pro",
    "gemini-1.5-flash": "gemini-3-flash-preview",
    "gemini-1.0-pro": "gemini-4-neon",
    "gpt-4": "gpt-4o",
    "chatgpt-4": "chatgpt-plus",
    "gpt-3.5-turbo": "gpt-4o-mini",
    "claude-3-sonnet": "claude-3-7-sonnet",
    "claude-2.1": "claude-3-7-sonnet",
}

DEFAULT_PROVIDER_MODELS: Dict[str, List[str]] = {
    "gemini": [
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.1-pro-preview",
    ],
    "aistudio-web": [
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemma-4-31b-it",
        "gemma-4-26b-a4b-it",
        "gemini-3.5-flash-lite",
    ],
    "google": [
        "gemini-4-neon",
        "gemini-4-hydrogen",
        "gemini-3.8-flash",
        "gemini-3.1-pro-preview",
    ],
    "chatgpt": ["gpt-4o", "gpt-4o-mini", "chatgpt-plus"],
    "claude": ["claude-3-7-sonnet", "claude-pro"],
    "deepseek": ["deepseek-chat", "deepseek-reasoner"],
    "qwen": ["qwen-max", "qwen-coder", "qwq"],
    "grok": ["grok-3", "grok-3-mini"],
    "openrouter": ["deepseek/deepseek-r1", "anthropic/claude-3.7-sonnet", "openai/gpt-4o"],
    "groq": ["llama-3.3-70b-versatile", "deepseek-r1-distill-llama-70b", "mixtral-8x7b-32768"],
    "custom": ["custom-model"],
    "ollama": ["qwen2.5-coder:14b"],
    "mock": ["mock-test"],
}

class SubscriptionModel(BaseModel):
    id: str
    display_name: Optional[str] = None
    status: str = "active"  # "active" | "expired" | "disabled"
    capabilities: List[str] = Field(default_factory=list)

class AccountSubscription(BaseModel):
    id: str
    provider: str  # "gemini" | "chatgpt" | "claude" | "deepseek" | "qwen" | "grok" | "ollama" | "mock" | custom name
    name: Optional[str] = None
    protocol: Optional[str] = None  # "openai_compatible" | "anthropic" | "gemini"
    auth_type: str = "browser_session"  # "api_key" | "browser_session" | "local"
    status: str = "active"  # "active" | "expired" | "disabled"
    enabled: bool = True
    project_id: Optional[str] = None
    alias: Optional[str] = None
    api_key: Optional[str] = None
    secure_1psid: Optional[str] = None
    secure_1psidts: Optional[str] = None
    base_url: Optional[str] = None
    proxy: Optional[str] = "auto"  # "direct" | "auto" | proxy URL
    profile_dir: Optional[str] = None
    models: List[SubscriptionModel] = Field(default_factory=list)

class SubscriptionsConfig(BaseModel):
    schema_version: int = 2
    updated_at: Optional[str] = None
    accounts: List[AccountSubscription] = Field(default_factory=list)
    user_aliases: Dict[str, str] = Field(default_factory=dict)

class HealingReport(BaseModel):
    healed: bool = False
    modifications: List[str] = Field(default_factory=list)
    backup_path: Optional[str] = None
    config: Optional[SubscriptionsConfig] = None

class ConfigHealer:
    """Manages schema validation, self-healing, and atomic persistence for subscriptions."""

    def __init__(self, target_path: Optional[Path] = None):
        from core.config import is_isolated_workspace_active
        if target_path is not None:
            self.target_path = target_path
        elif is_isolated_workspace_active():
            self.target_path = get_data_dir() / "subscriptions.yaml"
        else:
            self.target_path = get_runtime_cwd() / "subscriptions.yaml"

    def load_or_create(self) -> Tuple[SubscriptionsConfig, List[str]]:
        """Loads subscriptions.yaml or creates default starter schema if missing."""
        modifications: List[str] = []
        if not self.target_path.exists():
            default_config = self._create_default_config()
            modifications.append("Initialized default subscriptions.yaml schema v2")
            return default_config, modifications

        try:
            with open(self.target_path, "r", encoding="utf-8") as f:
                raw_data = yaml.safe_load(f) or {}
        except Exception as e:
            logger.warning(f"[Healer] Failed to read {self.target_path}: {e}. Creating fallback.")
            raw_data = {}
            modifications.append(f"Repaired corrupted file syntax: {e}")

        config, fix_log = self._heal_dictionary(raw_data)
        modifications.extend(fix_log)

        # One-time legacy migration from browser_profile to browser_profiles/{account_id}
        migration_log = self._migrate_legacy_browser_profile(config.accounts)
        if migration_log:
            modifications.extend(migration_log)
            try:
                self.atomic_save(config)
            except Exception as e:
                logger.warning(f"[Healer] Failed to save config after migration: {e}")

        return config, modifications

    def _migrate_legacy_browser_profile(self, accounts: List[AccountSubscription]) -> List[str]:
        """Performs gentle one-time migration from legacy browser_profile to browser_profiles/{account_id}."""
        fixes: List[str] = []
        runtime_cwd = get_runtime_cwd()
        old_dir = runtime_cwd / "browser_profile"
        new_profiles_dir = runtime_cwd / "browser_profiles"

        if old_dir.exists() and old_dir.is_dir():
            try:
                has_files = any(old_dir.iterdir())
            except Exception:
                has_files = False

            if has_files and not new_profiles_dir.exists():
                new_profiles_dir.mkdir(parents=True, exist_ok=True)
                web_accs = [a for a in accounts if a.auth_type == "browser_session"]
                target_ids = [a.id for a in web_accs] if web_accs else ["gemini-web-primary", "chatgpt-web-primary"]

                for tid in target_ids:
                    dest = new_profiles_dir / tid
                    if not dest.exists():
                        try:
                            shutil.copytree(old_dir, dest)
                            fixes.append(f"Migrated legacy browser_profile to browser_profiles/{tid}")
                            logger.info(f"[Healer] Migrated legacy profile to {dest}")
                        except Exception as e:
                            logger.warning(f"[Healer] Migration error for {tid}: {e}")
        return fixes

    def _create_default_config(self) -> SubscriptionsConfig:
        """Creates initial clean config structure without phantom accounts."""
        return SubscriptionsConfig(
            schema_version=2,
            updated_at=datetime.now().isoformat(),
            accounts=[],
            user_aliases={}
        )

    def _heal_dictionary(self, raw_data: Dict[str, Any]) -> Tuple[SubscriptionsConfig, List[str]]:
        """Validates and heals dictionary fields before Pydantic parsing."""
        fixes: List[str] = []

        # 1. Check schema_version
        version = raw_data.get("schema_version", 1)
        if version < 2:
            raw_data["schema_version"] = 2
            fixes.append(f"Migrated schema_version from {version} to 2")

        # 2. Check accounts list
        raw_accounts = raw_data.get("accounts")
        if not isinstance(raw_accounts, list):
            raw_accounts = []
            raw_data["accounts"] = raw_accounts
            fixes.append("Initialized missing accounts list")

        # 3. Deduplicate accounts and heal models
        seen_account_ids: Set[str] = set()
        cleaned_accounts: List[Dict[str, Any]] = []

        for acc in raw_accounts:
            if not isinstance(acc, dict):
                continue

            acc_id = str(acc.get("id", "")).strip()
            if not acc_id:
                acc_id = f"acc-{len(cleaned_accounts) + 1}"
                acc["id"] = acc_id
                fixes.append(f"Assigned ID {acc_id} to unlabelled account")

            if acc_id in seen_account_ids:
                fixes.append(f"Removed duplicate account ID: {acc_id}")
                continue
            seen_account_ids.add(acc_id)

            provider = str(acc.get("provider", "mock")).lower()
            acc["provider"] = provider

            from core.providers import (
                normalize_protocol,
                is_google_provider_context,
                normalize_google_model_id,
                is_relevant_google_model,
                filter_google_models,
            )

            if acc.get("auth_type") == "api_key" and not acc.get("protocol"):
                acc["protocol"] = normalize_protocol(None, provider=provider, base_url=acc.get("base_url"))

            is_google_acc = is_google_provider_context(acc.get("protocol"), provider, acc.get("base_url"))

            if acc.get("auth_type") == "browser_session":
                if not acc.get("profile_dir"):
                    acc["profile_dir"] = f"browser_profiles/{acc_id}"
                    fixes.append(f"Set profile_dir to 'browser_profiles/{acc_id}' for account '{acc_id}'")

            # Heal models inside account
            raw_models = acc.get("models")
            if not isinstance(raw_models, list):
                raw_models = []
                acc["models"] = raw_models

            seen_model_ids: Set[str] = set()
            cleaned_models: List[Dict[str, Any]] = []

            for m in raw_models:
                if isinstance(m, str):
                    m = {"id": m}
                if not isinstance(m, dict):
                    continue

                mid = str(m.get("id", "")).strip()
                if not mid:
                    continue

                # Normalize Google 'models/' prefix and drop non-chat models (tts/audio/embedding/lyria/etc.)
                if is_google_acc or mid.lower().startswith("models/"):
                    norm_mid = normalize_google_model_id(mid)
                    if norm_mid != mid:
                        fixes.append(f"Normalized model ID '{mid}' -> '{norm_mid}' in account '{acc_id}'")
                        mid = norm_mid
                        m["id"] = mid
                    if not is_relevant_google_model(mid):
                        fixes.append(f"Filtered irrelevant Google model '{mid}' in account '{acc_id}'")
                        continue

                # Migrate deprecated model IDs
                if mid in MODEL_MIGRATIONS:
                    new_id = MODEL_MIGRATIONS[mid]
                    fixes.append(f"Migrated deprecated model ID '{mid}' -> '{new_id}' in account '{acc_id}'")
                    mid = new_id
                    m["id"] = mid

                if mid in seen_model_ids:
                    continue
                seen_model_ids.add(mid)

                # Ensure display_name
                if not m.get("display_name"):
                    m["display_name"] = get_display_name(mid)

                if "status" not in m:
                    m["status"] = "active"

                cleaned_models.append(m)

            # If models list is empty, populate sensible defaults for provider
            if len(cleaned_models) == 0 and provider in DEFAULT_PROVIDER_MODELS:
                for def_m in DEFAULT_PROVIDER_MODELS[provider]:
                    cleaned_models.append({
                        "id": def_m,
                        "display_name": get_display_name(def_m),
                        "status": "active"
                    })
                fixes.append(f"Populated default models for provider '{provider}' in account '{acc_id}'")

            acc["models"] = cleaned_models
            cleaned_accounts.append(acc)

        raw_data["accounts"] = cleaned_accounts

        # Ensure user_aliases dictionary
        if not isinstance(raw_data.get("user_aliases"), dict):
            raw_data["user_aliases"] = {}
            fixes.append("Initialized missing user_aliases dictionary")

        raw_data["updated_at"] = datetime.now().isoformat()

        # Parse with Pydantic
        try:
            config = SubscriptionsConfig(**raw_data)
        except Exception as e:
            logger.error(f"[Healer] Pydantic parsing failed: {e}. Falling back to default.")
            config = self._create_default_config()
            fixes.append(f"Reset schema to safe defaults due to validation error: {e}")

        return config, fixes

    def sync_discovered_models(
        self,
        provider: str,
        active_model_ids: List[str],
        account_id: Optional[str] = None
    ) -> List[str]:
        """
        Dynamically synchronizes newly discovered models into the config:
        - Appends new models with status='active'
        - Normalizes & filters Google models (removes 'models/' prefix and non-chat zoo)
        - Marks removed models as status='expired' (never silently drops user models)
        """
        from core.providers import (
            is_google_provider_context,
            normalize_google_model_id,
            is_relevant_google_model,
            filter_google_models,
        )

        config, _ = self.load_or_create()
        modifications: List[str] = []

        # Find matching account
        acc = None
        if account_id:
            acc = next((a for a in config.accounts if a.id == account_id), None)
        if not acc:
            acc = next((a for a in config.accounts if a.provider == provider), None)
        if not acc:
            # Create new account for discovered provider
            acc = AccountSubscription(
                id=f"{provider}-auto",
                provider=provider,
                auth_type="local" if provider == "ollama" else "api_key",
                status="active",
                alias=f"{provider.capitalize()} (Auto-Discovered)",
                models=[]
            )
            config.accounts.append(acc)
            modifications.append(f"Added new auto-discovered account for provider '{provider}'")

        is_google_acc = is_google_provider_context(
            getattr(acc, "protocol", None),
            acc.provider,
            getattr(acc, "base_url", None),
        )
        if is_google_acc:
            active_model_ids = filter_google_models(active_model_ids)
            cleaned_acc_models: List[SubscriptionModel] = []
            seen_clean: Set[str] = set()
            for m in acc.models:
                norm_id = normalize_google_model_id(m.id)
                if not is_relevant_google_model(norm_id):
                    modifications.append(f"Removed irrelevant Google model '{m.id}' from '{acc.id}'")
                    continue
                if norm_id in seen_clean:
                    modifications.append(f"Removed duplicate model '{m.id}' from '{acc.id}'")
                    continue
                if norm_id != m.id:
                    modifications.append(f"Normalized model ID '{m.id}' -> '{norm_id}' in '{acc.id}'")
                    m.id = norm_id
                    if not m.display_name or m.display_name.startswith("models/"):
                        m.display_name = get_display_name(norm_id)
                seen_clean.add(norm_id)
                cleaned_acc_models.append(m)
            acc.models = cleaned_acc_models

        existing_ids = {m.id: m for m in acc.models}
        current_active_set = set(active_model_ids)

        # 1. Add newly discovered
        for mid in active_model_ids:
            if mid not in existing_ids:
                acc.models.append(
                    SubscriptionModel(
                        id=mid,
                        display_name=get_display_name(mid),
                        status="active"
                    )
                )
                modifications.append(f"Discovered and registered new model '{mid}' in '{acc.id}'")
            elif existing_ids[mid].status != "active":
                existing_ids[mid].status = "active"
                modifications.append(f"Re-activated model '{mid}' in '{acc.id}'")

        # 2. Mark absent as expired (if ollama returned live list)
        if provider == "ollama" and len(active_model_ids) > 0:
            for mid, model_obj in existing_ids.items():
                if mid not in current_active_set and model_obj.status == "active":
                    model_obj.status = "expired"
                    modifications.append(f"Marked unmounted model '{mid}' as expired in '{acc.id}'")

        if len(modifications) > 0:
            self.atomic_save(config)

        return modifications

    def atomic_save(self, config: SubscriptionsConfig) -> HealingReport:
        """
        Saves SubscriptionsConfig atomically:
        1. Writes to unique temporary file (pid + uuid)
        2. Validates serialized YAML
        3. Creates backup (.yaml.bak)
        4. Replaces target file via os.replace and cleans temp file in finally
        """
        self.target_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self.target_path.with_name(f"{self.target_path.name}.{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        bak_path = self.target_path.with_suffix(".yaml.bak")

        data = config.model_dump() if hasattr(config, "model_dump") else config.dict()
        data["updated_at"] = datetime.now().isoformat()

        try:
            # Step 1: Write to unique .tmp
            with open(tmp_path, "w", encoding="utf-8") as f:
                yaml.dump(data, f, default_flow_style=False, allow_unicode=True, sort_keys=False)

            # Step 2: Validate temp file parses cleanly
            try:
                with open(tmp_path, "r", encoding="utf-8") as f:
                    reparsed = yaml.safe_load(f)
                SubscriptionsConfig(**reparsed)
            except Exception as e:
                raise RuntimeError(f"Atomic validation failed for temp config: {e}")

            # Step 3: Backup existing target if present
            if self.target_path.exists():
                shutil.copy2(self.target_path, bak_path)

            # Step 4: Atomic replacement
            os.replace(tmp_path, self.target_path)
        finally:
            if tmp_path.exists():
                try:
                    tmp_path.unlink()
                except Exception:
                    pass

        if sys.platform != "win32":
            try:
                os.chmod(self.target_path, 0o600)
            except Exception:
                pass
        logger.info(f"[Healer] Saved config atomically to {self.target_path} (backup: {bak_path.name})")

        return HealingReport(
            healed=True,
            modifications=["Saved atomically with schema validation"],
            backup_path=str(bak_path),
            config=config
        )

    def list_accounts_masked(self) -> List[Dict[str, Any]]:
        """Returns all configured accounts with masked sensitive API keys and live QuotaMesh telemetry."""
        from core.mesh import mesh
        config, _ = self.load_or_create()
        results = []
        for acc in config.accounts:
            raw_key = acc.api_key or ""
            if acc.auth_type == "gemini_web_cookies" or acc.protocol == "gemini_web_cookies":
                has_ts = bool(getattr(acc, "secure_1psidts", None))
                masked = "Cookies: 1PSID + 1PSIDTS" if has_ts else ("Cookies: 1PSID" if getattr(acc, "secure_1psid", None) else "Cookies: не заданы")
            elif len(raw_key) > 8:
                masked = f"{raw_key[:4]}...{raw_key[-4:]}"
            elif raw_key:
                masked = "***"
            else:
                masked = "— (Веб-сессия / Локально)"

            tel = mesh.get_account_telemetry(acc.id) if hasattr(mesh, "get_account_telemetry") else {}

            results.append({
                "id": acc.id,
                "provider": acc.provider,
                "name": acc.name or acc.alias or acc.id,
                "protocol": acc.protocol or ("openai_compatible" if acc.auth_type == "api_key" else acc.auth_type),
                "auth_type": acc.auth_type,
                "status": acc.status,
                "alias": acc.alias or acc.name or acc.id,
                "api_key_masked": masked,
                "base_url": acc.base_url,
                "proxy": acc.proxy or "auto",
                "profile_dir": acc.profile_dir or (f"browser_profiles/{acc.id}" if acc.auth_type == "browser_session" else None),
                "models_count": len(acc.models),
                "models": [m.id for m in acc.models],
                "rpm_used": tel.get("rpm_used"),
                "rpm_limit": tel.get("rpm_limit"),
                "ewma_ms": tel.get("ewma_ms"),
            })
        return results

    def add_account_key(
        self,
        provider: Optional[str] = None,
        api_key: str = "",
        alias: Optional[str] = None,
        base_url: Optional[str] = None,
        models: Optional[List[str]] = None,
        name: Optional[str] = None,
        account_id: Optional[str] = None,
        protocol: Optional[str] = None,
        proxy: Optional[str] = "auto",
        secure_1psid: Optional[str] = None,
        secure_1psidts: Optional[str] = None,
    ) -> Tuple[AccountSubscription, List[str]]:
        """Adds or updates an API account with arbitrary provider name, protocol, base_url, proxy, and models."""
        from core.providers import (
            normalize_protocol,
            normalize_base_url,
            API_PRESETS,
            is_google_provider_context,
            filter_google_models,
        )
        config, modifications = self.load_or_create()

        raw_name = (name or "").strip()
        raw_prov = (provider or "").strip().lower()
        explicit_id = (account_id or "").strip() or None

        if (not raw_prov or raw_prov == "custom") and raw_name:
            prov_src = raw_name.lower()
        else:
            prov_src = raw_prov or raw_name.lower() or (explicit_id.lower() if explicit_id else "custom")
        prov = re.sub(r"[^a-z0-9_-]+", "-", prov_src).strip("-") or "custom"

        key_clean = (api_key or "").strip()
        psid_clean = (secure_1psid or "").strip() or None
        psidts_clean = (secure_1psidts or "").strip() or None
        clean_proto = normalize_protocol(protocol, provider=prov, base_url=base_url)
        is_gemini_cookies = clean_proto == "gemini_web_cookies"
        if is_gemini_cookies:
            prov = "gemini-web"

        raw_base = (base_url or "").strip()
        if not is_gemini_cookies and (raw_base or prov in API_PRESETS):
            clean_base = normalize_base_url(raw_base or None, protocol=clean_proto, provider=prov)
        else:
            clean_base = None

        proxy_clean = (proxy or "auto").strip() if proxy is not None else "auto"

        clean_models_input: List[str] = []
        if models:
            for item in models:
                mid = str(item or "").strip()
                if mid and mid not in clean_models_input:
                    clean_models_input.append(mid)
            if is_google_provider_context(clean_proto, prov, clean_base):
                clean_models_input = filter_google_models(clean_models_input)

        # Match by explicit account ID first, or same provider + key + base_url
        existing = None
        if explicit_id:
            existing = next((a for a in config.accounts if a.id == explicit_id), None)
        if not existing and key_clean:
            existing = next(
                (
                    a for a in config.accounts
                    if a.provider == prov
                    and a.api_key == key_clean
                    and (not clean_base or (a.base_url or "") == clean_base)
                ),
                None
            )

        if existing:
            existing.status = "active"
            existing.provider = prov
            if raw_name:
                existing.name = raw_name
            if alias:
                existing.alias = alias
            existing.protocol = clean_proto
            if is_gemini_cookies:
                existing.auth_type = "gemini_web_cookies"
                existing.api_key = None
                if psid_clean:
                    existing.secure_1psid = psid_clean
                existing.secure_1psidts = psidts_clean
            elif key_clean:
                existing.api_key = key_clean
            if clean_base:
                existing.base_url = clean_base
            if proxy is not None:
                existing.proxy = proxy_clean
            if clean_models_input:
                existing.models = [
                    SubscriptionModel(id=mid, display_name=get_display_name(mid), status="active")
                    for mid in clean_models_input
                ]
            modifications.append(f"Обновлен существующий аккаунт '{existing.id}' ({clean_proto})")
            target_acc = existing
        else:
            existing_ids = {a.id for a in config.accounts}
            if explicit_id and explicit_id not in existing_ids:
                acc_id = explicit_id
            elif raw_name and raw_name not in existing_ids:
                acc_id = raw_name
            elif prov not in existing_ids:
                acc_id = prov
            else:
                idx = 1
                while f"{prov}-{idx}" in existing_ids:
                    idx += 1
                acc_id = f"{prov}-{idx}"

            preset_defaults = (["gemini-web"] if is_gemini_cookies else ((API_PRESETS.get(prov) or {}).get("default_models") or DEFAULT_PROVIDER_MODELS.get(prov) or []))
            m_list = clean_models_input if clean_models_input else list(preset_defaults)
            models_objs = [
                SubscriptionModel(
                    id=mid,
                    display_name=get_display_name(mid),
                    status="active"
                )
                for mid in m_list
            ]
            target_acc = AccountSubscription(
                id=acc_id,
                provider=prov,
                name=raw_name or acc_id,
                protocol=clean_proto,
                auth_type="gemini_web_cookies" if is_gemini_cookies else "api_key",
                status="active",
                alias=alias or raw_name or (f"Gemini Web Cookies ({acc_id})" if is_gemini_cookies else f"{prov.capitalize()} Key ({acc_id})"),
                api_key=None if is_gemini_cookies else key_clean,
                secure_1psid=psid_clean if is_gemini_cookies else None,
                secure_1psidts=psidts_clean if is_gemini_cookies else None,
                base_url=clean_base,
                proxy=proxy_clean,
                models=models_objs
            )
            config.accounts.append(target_acc)
            modifications.append(f"Добавлен новый аккаунт '{acc_id}' для провайдера '{prov}' ({clean_proto})")

        self.atomic_save(config)
        return target_acc, modifications

    def find_active_gemini_web_cookies_account(self, model_id: str) -> Optional[AccountSubscription]:
        """Finds an active Gemini Web (Cookies) account matching the requested model ID."""
        if not model_id:
            return None
        config, _ = self.load_or_create()
        target_low = model_id.strip().lower()
        cookie_accs = [
            a for a in config.accounts
            if a.status == "active"
            and (a.auth_type == "gemini_web_cookies" or a.protocol == "gemini_web_cookies")
            and a.secure_1psid
            and str(a.secure_1psid).strip()
        ]
        for acc in cookie_accs:
            for m in acc.models:
                if getattr(m, "status", "active") == "active" and m.id.strip().lower() == target_low:
                    return acc
        if target_low in ("gemini-web", "gemini-web-cookies") and cookie_accs:
            return cookie_accs[0]
        return None

    def find_active_api_account_for_model(self, model_id: str) -> Optional[AccountSubscription]:
        """Finds an active API-key account explicitly hosting the requested model ID."""
        if not model_id:
            return None
        config, _ = self.load_or_create()
        target_exact = model_id.strip()
        target_low = target_exact.lower()
        active_api = [
            a for a in config.accounts
            if a.status == "active" and a.auth_type == "api_key" and a.api_key and str(a.api_key).strip()
        ]
        for acc in active_api:
            for m in acc.models:
                if getattr(m, "status", "active") == "active" and m.id == target_exact:
                    return acc
        for acc in active_api:
            for m in acc.models:
                if getattr(m, "status", "active") == "active" and m.id.lower() == target_low:
                    return acc
        return None

    def register_web_session(
        self,
        provider: str,
        account_id: Optional[str] = None,
        alias: Optional[str] = None,
        models: Optional[List[str]] = None,
        profile_dir: Optional[str] = None
    ) -> Tuple[AccountSubscription, List[str]]:
        """Registers or activates a web browser session account in subscriptions.yaml."""
        config, modifications = self.load_or_create()
        prov = provider.strip().lower()

        target_acc = None
        if account_id:
            target_acc = next((a for a in config.accounts if a.id == account_id), None)
            if target_acc:
                target_acc.status = "active"
                if alias:
                    target_acc.alias = alias
                if profile_dir:
                    target_acc.profile_dir = profile_dir
                elif not target_acc.profile_dir:
                    target_acc.profile_dir = f"browser_profiles/{target_acc.id}"
                modifications.append(f"Активирована веб-сессия '{target_acc.id}' для '{prov}'")

        if not target_acc:
            if not account_id:
                primary_id = f"{prov}-web-primary"
                primary_acc = next((a for a in config.accounts if a.id == primary_id and a.auth_type == "browser_session"), None)
                if primary_acc:
                    if primary_acc.status != "active":
                        target_acc = primary_acc
                        target_acc.status = "active"
                        if alias:
                            target_acc.alias = alias
                        if profile_dir:
                            target_acc.profile_dir = profile_dir
                        elif not target_acc.profile_dir:
                            target_acc.profile_dir = f"browser_profiles/{target_acc.id}"
                        modifications.append(f"Активирована веб-сессия '{target_acc.id}' для '{prov}'")
                    else:
                        existing_ids = {a.id for a in config.accounts}
                        idx = 2
                        while f"{prov}-web-{idx}" in existing_ids:
                            idx += 1
                        acc_id = f"{prov}-web-{idx}"
                else:
                    acc_id = primary_id
            else:
                acc_id = account_id

            if not target_acc:
                m_list = models or DEFAULT_PROVIDER_MODELS.get(prov, [f"{prov}-default"])
                sub_models = [
                    SubscriptionModel(
                        id=mid,
                        display_name=get_display_name(mid),
                        status="active"
                    )
                    for mid in m_list
                ]
                final_pdir = profile_dir or f"browser_profiles/{acc_id}"
                default_alias = alias or (
                    "ChatGPT Free / Plus (Веб-сессия)" if prov == "chatgpt"
                    else f"{prov.upper()} Web Session ({acc_id})"
                )
                target_acc = AccountSubscription(
                    id=acc_id,
                    provider=prov,
                    auth_type="browser_session",
                    status="active",
                    alias=default_alias,
                    api_key=None,
                    profile_dir=final_pdir,
                    models=sub_models
                )
                config.accounts.append(target_acc)
                modifications.append(f"Добавлен веб-аккаунт '{acc_id}' для '{prov}' (профиль: {final_pdir})")

        self.atomic_save(config)
        return target_acc, modifications

    def remove_account(self, account_id: str) -> bool:
        """Removes or disables an account by ID."""
        config, _ = self.load_or_create()
        initial_len = len(config.accounts)
        config.accounts = [a for a in config.accounts if a.id != account_id]
        if len(config.accounts) < initial_len:
            self.atomic_save(config)
            return True
        return False

    def toggle_account_status(self, account_id: str) -> Optional[str]:
        """Toggles account status between active and inactive in subscriptions.yaml."""
        config, _ = self.load_or_create()
        for acc in config.accounts:
            if acc.id == account_id:
                new_status = "inactive" if acc.status == "active" else "active"
                acc.status = new_status
                self.atomic_save(config)
                return new_status
        return None

# Global singleton
config_healer = ConfigHealer()
