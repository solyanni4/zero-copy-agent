"""Unit tests for Antigravity toggle, Data Dir persistence, and extensible IDE discovery layer."""
from __future__ import annotations

import json
from pathlib import Path

from fastapi.testclient import TestClient


def test_antigravity_toggle_and_policy_persist_in_data_dir(tmp_path: Path, monkeypatch):
    from core.config import (
        AppConfig,
        get_user_settings_path,
        is_ide_enabled,
        load_config,
        save_config,
    )

    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("CONFIG_PATH", raising=False)

    cfg = AppConfig()
    assert is_ide_enabled("antigravity", cfg) is True
    assert cfg.ide_integrations.auto_connect_policy == "allowed_only"

    cfg.ide_integrations.antigravity_enabled = False
    cfg.ide_integrations.auto_connect_policy = "manual"
    assert save_config(cfg) is True

    settings_file = get_user_settings_path()
    assert settings_file.is_file()
    raw = json.loads(settings_file.read_text(encoding="utf-8"))
    assert raw["ide_integrations"]["antigravity_enabled"] is False
    assert raw["ide_integrations"]["auto_connect_policy"] == "manual"

    reloaded = load_config()
    assert reloaded.ide_integrations.antigravity_enabled is False
    assert reloaded.ide_integrations.enabled_ides["antigravity"] is False
    assert reloaded.ide_integrations.auto_connect_policy == "manual"
    assert is_ide_enabled("antigravity", reloaded) is False


def test_antigravity_disabled_blocks_sync_configure_and_policy_routing(tmp_path: Path, monkeypatch):
    from core.config import config as app_cfg, is_provider_enabled_by_policy
    from core.ide_setup import configure_targets, detect_antigravity, sync_ide_if_needed

    fake_home = tmp_path / "home"
    (fake_home / ".gemini" / "config").mkdir(parents=True, exist_ok=True)
    mcp_file = fake_home / ".gemini" / "config" / "mcp_config.json"
    original_payload = {"mcpServers": {"other-tool": {"url": "http://127.0.0.1:9999/mcp"}}}
    mcp_file.write_text(json.dumps(original_payload), encoding="utf-8")

    monkeypatch.setattr(Path, "home", lambda: fake_home)
    monkeypatch.setattr("core.ide_setup._effective_ide_data_dir", lambda: tmp_path / "zca_data")

    saved_ag = app_cfg.ide_integrations.antigravity_enabled
    saved_map = dict(app_cfg.ide_integrations.enabled_ides)
    saved_pol = app_cfg.ide_integrations.auto_connect_policy
    try:
        # 1) Disabled Antigravity -> policy check rejects, detect reports disabled_by_user, sync/configure skip
        app_cfg.ide_integrations.antigravity_enabled = False
        app_cfg.ide_integrations.enabled_ides["antigravity"] = False
        app_cfg.ide_integrations.auto_connect_policy = "allowed_only"

        ok_pol, reason = is_provider_enabled_by_policy(provider="antigravity")
        assert ok_pol is False
        assert reason == "disabled_by_user:antigravity"

        det = detect_antigravity()
        assert det["enabled_by_user"] is False
        assert det["status"] == "disabled_by_user"
        assert det["configured"] is False

        res_cfg = configure_targets(["antigravity"], dry_run=False, port=8015)
        assert res_cfg[0][1] is False
        assert "отключено пользователем" in res_cfg[0][2]
        assert json.loads(mcp_file.read_text(encoding="utf-8")) == original_payload

        sync_res = sync_ide_if_needed("1.5.0", port=8015, state_file=tmp_path / "sync1.json")
        assert "Google Antigravity" not in sync_res.get("synced_targets", [])
        assert json.loads(mcp_file.read_text(encoding="utf-8")) == original_payload

        # 2) Enabled Antigravity with manual policy -> still skips auto-sync
        app_cfg.ide_integrations.antigravity_enabled = True
        app_cfg.ide_integrations.enabled_ides["antigravity"] = True
        app_cfg.ide_integrations.auto_connect_policy = "manual"
        sync_manual = sync_ide_if_needed("1.5.0", port=8015, state_file=tmp_path / "sync2.json")
        assert sync_manual["status"] == "skipped"
        assert json.loads(mcp_file.read_text(encoding="utf-8")) == original_payload

        # 3) Enabled Antigravity with allowed_only -> syncs with active port 8015
        app_cfg.ide_integrations.auto_connect_policy = "allowed_only"
        sync_ok = sync_ide_if_needed("1.5.0", port=8015, state_file=tmp_path / "sync3.json")
        assert sync_ok["status"] == "synced"
        assert "Google Antigravity" in sync_ok["synced_targets"]
        updated = json.loads(mcp_file.read_text(encoding="utf-8"))
        assert updated["mcpServers"]["zero-copy-agent"]["url"] == "http://127.0.0.1:8015/mcp"
        assert updated["mcpServers"]["other-tool"]["url"] == "http://127.0.0.1:9999/mcp"
    finally:
        app_cfg.ide_integrations.antigravity_enabled = saved_ag
        app_cfg.ide_integrations.enabled_ides = saved_map
        app_cfg.ide_integrations.auto_connect_policy = saved_pol


def test_ide_discovery_registry_readonly_extensible_and_resilient(tmp_path: Path, monkeypatch):
    from core.config import AppConfig
    from core.ide_discovery import (
        AntigravityDetector,
        BaseIDEDetector,
        DetectedIDE,
        IDEDiscoveryRegistry,
    )

    empty_home = tmp_path / "empty_home"
    empty_home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(Path, "home", lambda: empty_home)
    monkeypatch.setattr("core.ide_discovery.list_active_process_names", lambda timeout=2.0: set())

    # Empty host with zero active/installed IDEs must return clean empty discovery
    reg = IDEDiscoveryRegistry()
    reg.register(AntigravityDetector())
    cfg = AppConfig()
    snap_empty = reg.discover_all(cfg, check_processes=True, port=8012)
    assert snap_empty["ok"] is True
    assert snap_empty["active_ides"] == []
    assert snap_empty["auto_connect_candidates"] == []
    assert snap_empty["ides"][0]["status"] == "not_found"

    # Existing Antigravity config is read safely without overwriting user edits
    mcp_cfg = empty_home / ".gemini" / "config" / "mcp_config.json"
    mcp_cfg.parent.mkdir(parents=True, exist_ok=True)
    raw_content = json.dumps({"mcpServers": {"zero-copy-agent": {"url": "http://127.0.0.1:8012/mcp"}}})
    mcp_cfg.write_text(raw_content, encoding="utf-8")

    class CustomEditorDetector(BaseIDEDetector):
        ide_id = "zed"
        display_name = "Zed Editor"
        process_hints = ("zed",)

        def detect(self, active_processes: set[str], port: int) -> DetectedIDE:
            active = self.is_process_active(active_processes)
            return DetectedIDE(
                id=self.ide_id,
                name=self.display_name,
                installed=True,
                configured=False,
                active=active,
                details="Custom detector",
            )

    reg.register(CustomEditorDetector())
    monkeypatch.setattr(
        "core.ide_discovery.list_active_process_names",
        lambda timeout=2.0: {"antigravity.exe", "zed.exe"},
    )

    # allowed_only -> antigravity is candidate, zed is not yet explicitly allowed
    cfg.ide_integrations.auto_connect_policy = "allowed_only"
    snap_allowed = reg.discover_all(cfg, check_processes=True, port=8012)
    assert set(snap_allowed["active_ides"]) == {"antigravity", "zed"}
    assert snap_allowed["auto_connect_candidates"] == ["antigravity"]
    assert mcp_cfg.read_text(encoding="utf-8") == raw_content

    # auto_discover -> both enabled active IDEs become candidates
    cfg.ide_integrations.auto_connect_policy = "auto_discover"
    snap_auto = reg.discover_all(cfg, check_processes=True, port=8012)
    assert set(snap_auto["auto_connect_candidates"]) == {"antigravity", "zed"}

    # manual -> zero auto candidates
    cfg.ide_integrations.auto_connect_policy = "manual"
    snap_manual = reg.discover_all(cfg, check_processes=True, port=8012)
    assert snap_manual["auto_connect_candidates"] == []

    # Broken detector must not crash discovery
    class BrokenDetector(BaseIDEDetector):
        ide_id = "broken"
        display_name = "Broken IDE"

        def detect(self, active_processes: set[str], port: int) -> DetectedIDE:
            raise RuntimeError("boom")

    reg.register(BrokenDetector())
    snap_resilient = reg.discover_all(cfg, check_processes=True, port=8012)
    assert snap_resilient["ok"] is True
    assert any(item["id"] == "broken" and item["status"] == "not_found" for item in snap_resilient["ides"])


def test_ui_api_antigravity_toggle_and_discovery_endpoints(monkeypatch):
    import main as main_mod
    from core.config import config as app_cfg

    monkeypatch.setattr("core.ui_api.save_config", lambda cfg: True)
    monkeypatch.setattr("core.ide_discovery.list_active_process_names", lambda timeout=2.0: set())

    saved_ag = app_cfg.ide_integrations.antigravity_enabled
    saved_map = dict(app_cfg.ide_integrations.enabled_ides)
    saved_pol = app_cfg.ide_integrations.auto_connect_policy
    client = TestClient(main_mod.app)
    try:
        r_off = client.post("/v1/ui/antigravity/toggle", json={"enabled": False})
        assert r_off.status_code == 200
        d_off = r_off.json()
        assert d_off["antigravity_enabled"] is False
        assert d_off["antigravity_status"] == "disabled_by_user"

        r_health = client.get("/api/health")
        assert r_health.status_code == 200
        assert r_health.json()["antigravity_enabled"] is False
        assert r_health.json()["antigravity_disabled_by_user"] is True

        r_apply = client.post("/v1/integrations/apply/antigravity")
        assert r_apply.status_code == 200
        assert r_apply.json()["status"] == "disabled"

        r_disc = client.get("/v1/ui/ide-discovery")
        assert r_disc.status_code == 200
        disc = r_disc.json()
        assert disc["antigravity_enabled"] is False
        ag_row = next(x for x in disc["ides"] if x["id"] == "antigravity")
        assert ag_row["status"] == "disabled_by_user"

        r_on = client.post("/v1/ui/antigravity/toggle", json={"enabled": True})
        assert r_on.status_code == 200
        assert r_on.json()["antigravity_enabled"] is True
    finally:
        app_cfg.ide_integrations.antigravity_enabled = saved_ag
        app_cfg.ide_integrations.enabled_ides = saved_map
        app_cfg.ide_integrations.auto_connect_policy = saved_pol
