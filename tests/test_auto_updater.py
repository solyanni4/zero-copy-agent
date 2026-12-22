"""Unit tests for GitHub self-updater contract, safety guard, and SHA-256 verification."""
import hashlib
import json
from pathlib import Path
from unittest.mock import MagicMock, patch

from core import updater


def test_check_github_updates_returns_both_legacy_and_new_fields():
    fake_release = {
        "tag_name": "v9.9.9",
        "html_url": "https://github.com/solyanni4/zero-copy-agent/releases/tag/v9.9.9",
        "body": "Bug fixes and stability improvements",
        "assets": [
            {
                "name": "zero-copy-agent.exe",
                "browser_download_url": "https://github.com/solyanni4/zero-copy-agent/releases/download/v9.9.9/zero-copy-agent.exe",
                "digest": "sha256:abcdef0123456789",
            }
        ],
    }
    mock_resp = MagicMock()
    mock_resp.status = 200
    mock_resp.read.return_value = json.dumps(fake_release).encode("utf-8")
    mock_resp.__enter__.return_value = mock_resp
    mock_resp.__exit__.return_value = False

    mock_opener = MagicMock()
    mock_opener.open.return_value = mock_resp

    with patch("urllib.request.build_opener", return_value=mock_opener):
        res = updater.check_github_updates(current_version="1.6.1")

    assert res["status"] == "ok"
    assert res["has_update"] is True
    assert res["update_available"] is True
    assert res["version"] == "1.6.1"
    assert res["current_version"] == "1.6.1"
    assert res["latest_version"] == "9.9.9"
    assert res["sha256_digest"] == "abcdef0123456789"
    assert res["download_url"].endswith("zero-copy-agent.exe")


def test_check_github_updates_offline_contract():
    with patch("urllib.request.build_opener", side_effect=OSError("offline")):
        res = updater.check_github_updates(current_version="1.6.1")
    assert res["status"] == "offline"
    assert res["has_update"] is False
    assert res["update_available"] is False
    assert res["current_version"] == "1.6.1"


def test_start_in_app_update_blocks_overwriting_python_exe():
    with patch.object(updater, "get_current_exe_path", return_value=Path(r"C:\Python314\python.exe")):
        with patch.object(updater.sys, "frozen", False, create=True):
            res = updater.start_in_app_update("https://example.com/zero-copy-agent.exe")
    assert res["status"] == "error"
    state = updater.get_update_state()
    assert state["status"] == "error"
    assert "progress" in state
    assert "done" in state


def test_verify_file_sha256(tmp_path):
    f = tmp_path / "app.exe"
    payload = b"zero-copy-agent binary payload"
    f.write_bytes(payload)
    digest = hashlib.sha256(payload).hexdigest()
    assert updater._verify_file_sha256(f, digest) is True
    assert updater._verify_file_sha256(f, "0" * 64) is False
    assert updater._verify_file_sha256(f, "") is True
