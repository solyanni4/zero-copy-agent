"""Unit tests for Dev environment isolation (ZCA_DATA_DIR, ZCA_PORT, HistoryManager)."""
from __future__ import annotations

from pathlib import Path

from core.config import get_data_dir, load_config
from core.ide_setup import HistoryManager


def test_get_data_dir_respects_zca_data_dir_and_creates_it(tmp_path: Path, monkeypatch):
    """get_data_dir() uses ZCA_DATA_DIR when set and creates missing directory."""
    custom_dir = tmp_path / "custom_sandbox" / "nested"
    assert not custom_dir.exists()
    monkeypatch.setenv("ZCA_DATA_DIR", str(custom_dir))

    resolved = get_data_dir()
    assert resolved == custom_dir
    assert resolved.is_dir()

    hm = HistoryManager()
    assert hm.backup_dir == custom_dir / "backups"
    assert hm.history_file == custom_dir / "backups" / "history.json"


def test_load_config_respects_zca_port(tmp_path: Path, monkeypatch):
    """load_config() overrides server.port from ZCA_PORT environment variable."""
    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("ZCA_PORT", "8001")

    cfg = load_config()
    assert cfg.server.port == 8001
