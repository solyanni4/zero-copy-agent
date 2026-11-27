"""Unit tests for two-level model routing (horizontal -> vertical) and aggregated QuotaMesh pool_totals."""
import types
import pytest
from unittest.mock import AsyncMock, MagicMock

from core.mesh import QuotaMesh
from core.orchestrator import HybridOrchestrator, VERTICAL_MODEL_GRADATION


class _ReadyBrowserEngine:
    is_ready = True

    def __init__(self, reply: str = "bridge-ok"):
        self.reply = reply
        self.calls = []
        self.sessions = {"gemini": types.SimpleNamespace(connected=True)}

    async def query(self, prompt: str, model: str = "gemini-4-hydrogen") -> str:
        self.calls.append((prompt, model))
        return self.reply

    async def query_stream(self, prompt: str, model: str = "gemini-4-hydrogen"):
        self.calls.append((prompt, model))
        yield self.reply


@pytest.mark.asyncio
async def test_level1_horizontal_failover_api_to_chrome_bridge_same_model(monkeypatch):
    """When API keys fail/exhaust for gemini-4-hydrogen, Level 1 keeps the same model via Chrome Bridge."""
    browser = _ReadyBrowserEngine(reply="same-model-web-reply")
    orch = HybridOrchestrator(browser_engine=browser)
    orch.mode = "auto"

    fake_state = MagicMock()
    monkeypatch.setattr(orch, "_resolve_mesh_provider_and_state", lambda m: ("gemini", fake_state, True))
    monkeypatch.setattr(orch, "_query_api_provider", AsyncMock(side_effect=RuntimeError("HTTP 429")))
    monkeypatch.setattr("core.orchestrator.config_healer.find_active_gemini_web_cookies_account", lambda m: None)

    res = await orch.query("Привет", model_id="gemini-4-hydrogen", inject_signature=False)
    assert res == "same-model-web-reply"
    assert len(browser.calls) == 1
    assert browser.calls[0][1] == "gemini-4-hydrogen"


@pytest.mark.asyncio
async def test_level2_vertical_gradation_in_auto_mode_only(monkeypatch):
    """In auto mode, if all sources for gemini-4-hydrogen fail, Level 2 steps down to gemini-3.8-flash."""
    browser = _ReadyBrowserEngine(reply="unused")
    browser.is_ready = False
    orch = HybridOrchestrator(browser_engine=browser)
    orch.mode = "auto"

    fake_state = MagicMock()

    def _resolve(m):
        if m == "gemini-4-hydrogen":
            return "gemini", fake_state, True
        if m == "gemini-3.8-flash":
            return "gemini", fake_state, True
        return None, None, False

    async def _api_query(provider, model, prompt, **kwargs):
        if model == "gemini-4-hydrogen":
            raise RuntimeError("429 exhausted")
        return f"ok-from-{model}"

    monkeypatch.setattr(orch, "_resolve_mesh_provider_and_state", _resolve)
    monkeypatch.setattr(orch, "_query_api_provider", _api_query)
    monkeypatch.setattr("core.orchestrator.config_healer.find_active_gemini_web_cookies_account", lambda m: None)
    monkeypatch.setattr(orch.ollama, "list_models", AsyncMock(return_value=[]))

    assert "gemini-3.8-flash" in VERTICAL_MODEL_GRADATION
    res = await orch.query("Привет", model_id="gemini-4-hydrogen", inject_signature=False)
    assert res == "ok-from-gemini-3.8-flash"


@pytest.mark.asyncio
async def test_manual_mode_forbids_hidden_vertical_fallback(monkeypatch):
    """In manual mode, exhausting gemini-4-hydrogen must raise an explicit error without vertical fallback."""
    browser = _ReadyBrowserEngine(reply="unused")
    browser.is_ready = False
    orch = HybridOrchestrator(browser_engine=browser)
    orch.mode = "manual"

    fake_state = MagicMock()

    def _resolve(m):
        if m == "gemini-4-hydrogen":
            return "gemini", fake_state, True
        if m == "gemini-3.8-flash":
            return "gemini", fake_state, True
        return None, None, False

    monkeypatch.setattr(orch, "_resolve_mesh_provider_and_state", _resolve)
    monkeypatch.setattr(orch, "_query_api_provider", AsyncMock(side_effect=RuntimeError("429 exhausted")))
    monkeypatch.setattr("core.orchestrator.config_healer.find_active_gemini_web_cookies_account", lambda m: None)
    monkeypatch.setattr(orch.ollama, "list_models", AsyncMock(return_value=["qwen2.5-coder:14b"]))

    with pytest.raises(RuntimeError, match="429 exhausted"):
        await orch.query("Привет", model_id="gemini-4-hydrogen", inject_signature=False)


def test_quota_mesh_pool_totals_and_429_zeroing(tmp_path):
    """QuotaMesh aggregates RPD/RPM across active keys and forces remaining=0 on HTTP 429."""
    m = QuotaMesh(state_path=tmp_path / "quota_state.json")
    m.register_keys("gemini", ["key-a", "key-b"])
    m.sync_active_accounts([
        types.SimpleNamespace(
            id="acc-a", alias="Key A", provider="gemini", api_key="key-a", status="active",
            models=[types.SimpleNamespace(id="gemini-4-hydrogen", status="active")],
            rpm_limit=None, tpm_limit=None, rpd_limit=None,
        ),
        types.SimpleNamespace(
            id="acc-b", alias="Key B", provider="gemini", api_key="key-b", status="active",
            models=[types.SimpleNamespace(id="gemini-4-hydrogen", status="active")],
            rpm_limit=None, tpm_limit=None, rpd_limit=None,
        ),
        types.SimpleNamespace(
            id="acc-custom", alias="Custom", provider="custom-1", api_key="key-c", status="active",
            models=[types.SimpleNamespace(id="claude-sonnet-4-5", status="active")],
            rpm_limit=None, tpm_limit=None, rpd_limit=None,
        ),
    ])

    chosen_state = m.get_active_key_state("gemini", model="gemini-4-hydrogen")
    assert chosen_state is not None and chosen_state.key == "key-a"
    m.record_usage("gemini", "key-a", tokens=100, model="gemini-4-hydrogen")
    snap = m.get_quota_snapshot()
    assert "claude-sonnet-4-5" not in snap["pool_totals"]
    tot = snap["pool_totals"]["gemini-4-hydrogen"]
    assert tot["active_keys"] == 2
    assert tot["rpd_limit"] == 40
    assert tot["rpd_used"] == 1
    assert tot["rpd_remaining"] == 39
    assert tot["rpm_limit"] == 10
    assert tot["rpm_remaining"] == 9

    # HTTP 429 PerDay on key-b zeroes key-b's remaining RPD and RPM in pool_totals
    m.record_failure(
        "gemini", "key-b", status_code=429,
        response_text="GenerateRequestsPerDayPerProjectPerModel-FreeTier", model="gemini-4-hydrogen",
    )
    snap2 = m.get_quota_snapshot()
    tot2 = snap2["pool_totals"]["gemini-4-hydrogen"]
    assert tot2["rpd_remaining"] == 19
    assert snap2["by_account"]["acc-b"]["rpd_remaining"] == 0
    assert snap2["by_account"]["acc-b"]["status"] == "rpd_exhausted"


def test_bridge_usage_disambiguates_generic_labels(tmp_path):
    """Two generic 'Usage' windows from Chrome Bridge are labeled as 5h and Week."""
    m = QuotaMesh(state_path=tmp_path / "quota_state.json")
    res = m.update_bridge_usage({
        "windows": [
            {"name": "Usage", "percent": 18, "reset_text": "Resets in 2h"},
            {"name": "Usage", "percent": 42, "reset_text": "Resets Sunday"},
        ]
    })
    names = [w["name"] for w in res["windows"]]
    assert names == ["5h", "Week"]
