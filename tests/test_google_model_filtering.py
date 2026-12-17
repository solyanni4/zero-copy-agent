from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch
import yaml
import pytest
from fastapi.testclient import TestClient

from core.healer import AccountSubscription, ConfigHealer, SubscriptionModel, SubscriptionsConfig
from core.mesh import mesh
from core.orchestrator import HybridOrchestrator
from core.providers import (
    PRIORITY_GEMINI_MODELS,
    discover_remote_models,
    filter_google_models,
    is_relevant_google_model,
    normalize_google_model_id,
)
from core.registry import ModelRegistry
from main import app


def test_filter_google_models_excludes_zoo_normalizes_and_deduplicates():
    """Verify dirty Google model lists collapse cleanly to relevant chat/code models without 'models/' prefix."""
    dirty_models = [
        "models/lyria-3.5",
        "models/lyria-realtime-exp",
        "models/gemini-2.5-flash-tts",
        "models/gemini-2.5-pro-preview-tts",
        "models/gemini-embedding-001",
        "models/embedding-001",
        "models/text-embedding-004",
        "models/gemini-2.5-flash-native-audio-dialog",
        "models/gemini-2.5-flash-image",
        "models/imagen-3.0-generate-002",
        "models/gemini-robotics-er-1.5-preview",
        "models/aqa",
        "models/gemini-transcribe-1",
        "models/gemini-translate-1",
        "models/gemini-2.0-flash-live-001",
        "models/nano-banana-pro-preview",
        "models/genie-3",
        "models/gemini-2.5-computer-use-preview-10-2025",
        "models/deep-research-pro-preview-12-2025",
        "models/gemini-decision-exp",
        "models/gemini-omni-preview",
        "models/veo-2.0-generate-001",
        # Valid chat/code models + duplicates + mixed case prefix
        "gemini-2.5-flash",
        "models/gemini-4-hydrogen",
        "gemini-4-hydrogen",
        "MODELS/gemini-4-neon",
        "models/gemini-4-argon",
        "models/gemini-4-carbon",
        "models/gemini-3.8-flash",
        "models/gemini-2.5-pro",
        "models/gemini-2.5-flash",
        "models/gemini-2.5-flash-lite",
    ]

    cleaned = filter_google_models(dirty_models)

    assert cleaned == [
        "gemini-4-hydrogen",
        "gemini-4-neon",
        "gemini-4-argon",
        "gemini-4-carbon",
        "gemini-3.8-flash",
        "gemini-2.5-pro",
        "gemini-2.5-flash",
        "gemini-2.5-flash-lite",
    ]
    assert all(not m.startswith("models/") for m in cleaned)
    assert len(cleaned) == len(set(cleaned))
    assert normalize_google_model_id("models/gemini-4-hydrogen") == "gemini-4-hydrogen"
    assert is_relevant_google_model("models/gemini-2.5-flash-lite") is True
    assert is_relevant_google_model("models/lyria-3.5") is False


@pytest.mark.asyncio
async def test_discover_remote_models_filters_google_and_preserves_non_google():
    """Verify discover_remote_models filters native Gemini and Google OpenAI-compat payloads without hurting OpenAI."""
    mock_client = AsyncMock()

    gemini_resp = MagicMock()
    gemini_resp.status_code = 200
    gemini_resp.json.return_value = {
        "models": [
            {"name": "models/lyria-3.5", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-2.5-flash-tts", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-embedding-001", "supportedGenerationMethods": ["embedContent"]},
            {"name": "models/gemini-2.5-flash-image", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-robotics-er-1.5-preview", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/aqa", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/nano-banana-pro-preview", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent"]},
            {"id": "gemini-4-hydrogen", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4-neon", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4-argon", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-4-carbon", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-3.8-flash", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-2.5-pro", "supportedGenerationMethods": ["generateContent"]},
            {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent"]},
        ]
    }

    compat_resp = MagicMock()
    compat_resp.status_code = 200
    compat_resp.json.return_value = {
        "data": [
            {"id": "models/lyria-3.5"},
            {"id": "models/gemini-2.5-flash-tts"},
            {"id": "models/gemini-embedding-001"},
            {"id": "models/gemini-4-hydrogen"},
        ]
    }

    openai_resp = MagicMock()
    openai_resp.status_code = 200
    openai_resp.json.return_value = {
        "data": [
            {"id": "gpt-4o"},
            {"id": "gpt-4o-audio-preview"},
        ]
    }

    mock_client.get.side_effect = [gemini_resp, compat_resp, openai_resp]

    with patch("core.providers.httpx.AsyncClient") as mock_ac:
        mock_ac.return_value.__aenter__.return_value = mock_client

        native = await discover_remote_models(
            "https://generativelanguage.googleapis.com/v1beta",
            "AIzaSyDummyKey12345678",
            protocol="gemini",
            proxy="direct",
            provider="gemini",
        )
        assert native == list(PRIORITY_GEMINI_MODELS)

        compat = await discover_remote_models(
            "https://generativelanguage.googleapis.com/v1beta/openai",
            "AIzaSyDummyKey12345678",
            protocol="openai_compatible",
            proxy="direct",
            provider="google",
        )
        assert compat == ["gemini-4-hydrogen"]

        openai_models = await discover_remote_models(
            "https://api.openai.com/v1",
            "sk-openai-dummy-12345678",
            protocol="openai_compatible",
            proxy="direct",
            provider="openai",
        )
        assert "gpt-4o" in openai_models
        assert "gpt-4o-audio-preview" in openai_models


@pytest.mark.asyncio
async def test_healer_orchestrator_registry_and_api_expose_clean_gemini_catalog(tmp_path: Path):
    """Verify dirty YAML, sync_discovered_models, orchestrator discovery, /v1/models, and UI expose clean Gemini models."""
    sub_file = tmp_path / "subscriptions.yaml"
    dirty_yaml = {
        "schema_version": 2,
        "accounts": [
            {
                "id": "gemini-api-1",
                "provider": "gemini",
                "protocol": "gemini",
                "auth_type": "api_key",
                "status": "active",
                "api_key": "AIzaSyDirtyTestKey123456",
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "models": [
                    {"id": "models/lyria-3.5"},
                    {"id": "models/gemini-2.5-flash-tts"},
                    {"id": "models/gemini-embedding-001"},
                    {"id": "models/gemini-4-hydrogen"},
                    {"id": "gemini-4-hydrogen"},
                    {"id": "models/gemini-3.8-flash"},
                ],
            }
        ],
        "user_aliases": {},
    }
    sub_file.write_text(yaml.safe_dump(dirty_yaml, allow_unicode=True), encoding="utf-8")

    healer = ConfigHealer(target_path=sub_file)
    cfg, fixes = healer.load_or_create()
    loaded_ids = [m.id for m in cfg.accounts[0].models]
    assert loaded_ids == ["gemini-4-hydrogen", "gemini-3.8-flash"]
    assert any("Filtered irrelevant Google model" in f for f in fixes)

    # sync_discovered_models saves normalized list and removes dirty entries
    healer.sync_discovered_models(
        "gemini",
        [
            "models/lyria-3.5",
            "models/gemini-2.5-flash-tts",
            "models/gemini-embedding-001",
            "models/gemini-4-hydrogen",
            "models/gemini-4-neon",
            "models/gemini-4-argon",
            "models/gemini-4-carbon",
            "models/gemini-3.8-flash",
            "models/gemini-2.5-pro",
            "models/gemini-2.5-flash",
        ],
        account_id="gemini-api-1",
    )
    saved_cfg, _ = healer.load_or_create()
    saved_ids = [m.id for m in saved_cfg.accounts[0].models]
    assert all(m in saved_ids for m in PRIORITY_GEMINI_MODELS)
    assert all(not m.startswith("models/") for m in saved_ids)
    assert "lyria-3.5" not in saved_ids
    assert "gemini-2.5-flash-tts" not in saved_ids

    # End-to-end Orchestrator + Registry + /v1/models + UI HTML check
    reg = ModelRegistry(ttl_seconds=0.1)
    orch = HybridOrchestrator(browser_engine=MagicMock(is_ready=False))
    clean_acc = AccountSubscription(
        id="google-api",
        provider="google",
        protocol="gemini",
        auth_type="api_key",
        status="active",
        api_key="AIzaSyCleanApiKey12345678",
        base_url="https://generativelanguage.googleapis.com/v1beta",
        proxy="direct",
        models=[SubscriptionModel(id=mid, status="active") for mid in PRIORITY_GEMINI_MODELS]
        + [SubscriptionModel(id="models/lyria-3.5", status="active")],
    )
    clean_sub_cfg = SubscriptionsConfig(accounts=[clean_acc])

    from core.config import ExecutionProfile, config as app_cfg
    client = TestClient(app)
    try:
        with patch("core.healer.config_healer.load_or_create", return_value=(clean_sub_cfg, [])), \
             patch("core.healer.config_healer.atomic_save"), \
             patch("core.orchestrator.model_registry", reg), \
             patch.object(app_cfg.execution, "profile", ExecutionProfile.API_MIXED), \
             patch("core.orchestrator.discover_remote_models", new=AsyncMock(return_value=["models/lyria-3.5", "models/gemini-4-hydrogen"])):
            mesh.sync_active_accounts(clean_sub_cfg.accounts)
            cards = await orch.discover_models(force=True, include_inactive=False)
            card_ids = [c.id for c in cards]
            for expected in PRIORITY_GEMINI_MODELS:
                assert expected in card_ids
            assert "lyria-3.5" not in card_ids
            assert "models/lyria-3.5" not in card_ids

            api_res = client.get("/v1/models?refresh=true", headers={"Accept": "application/json"})
            assert api_res.status_code == 200
            api_ids = [m["id"] for m in api_res.json()["data"]]
            for expected in PRIORITY_GEMINI_MODELS:
                assert expected in api_ids
            assert all(not mid.startswith("models/") for mid in api_ids)
            assert "lyria-3.5" not in api_ids
    finally:
        mesh.clear()

    html = client.get("/").text
    for expected in PRIORITY_GEMINI_MODELS:
        assert expected in html
