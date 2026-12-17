"""Unit tests for OllamaLauncher, UI ollama-autolaunch API, and MCP local profile resolution."""
from __future__ import annotations

import types
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi.testclient import TestClient

from core import mcp_server
from core.config import config
from core.ollama_launcher import OllamaLauncher
from main import app


def test_find_executable_via_path_and_localappdata(tmp_path: Path, monkeypatch):
    """Finds ollama.exe via shutil.which first, then %LOCALAPPDATA%\\Programs\\Ollama\\ollama.exe."""
    monkeypatch.setattr(config.policies, "ollama_binary_path", None)
    launcher = OllamaLauncher()

    which_exe = tmp_path / "path_ollama" / "ollama.exe"
    which_exe.parent.mkdir(parents=True)
    which_exe.write_bytes(b"MZ")

    monkeypatch.setattr("core.ollama_launcher.shutil.which", lambda name: str(which_exe))
    assert launcher.find_executable() == which_exe

    # Fallback to %LOCALAPPDATA%\Programs\Ollama\ollama.exe when PATH misses
    monkeypatch.setattr("core.ollama_launcher.shutil.which", lambda name: None)
    local_app = tmp_path / "LocalApp"
    local_exe = local_app / "Programs" / "Ollama" / "ollama.exe"
    local_exe.parent.mkdir(parents=True)
    local_exe.write_bytes(b"MZ")
    monkeypatch.setenv("LOCALAPPDATA", str(local_app))
    monkeypatch.delenv("PROGRAMFILES", raising=False)
    monkeypatch.delenv("ProgramFiles", raising=False)
    monkeypatch.delenv("ProgramFiles(x86)", raising=False)

    assert launcher.find_executable() == local_exe


@pytest.mark.asyncio
async def test_ensure_running_skips_popen_when_already_online(monkeypatch):
    """If 127.0.0.1:11434/api/tags already responds, subprocess.Popen is never called."""
    from core.config import ExecutionProfile
    monkeypatch.setattr(config.execution, "profile", ExecutionProfile.WEB_LOCAL)
    launcher = OllamaLauncher()
    monkeypatch.setattr(launcher, "is_running", AsyncMock(return_value=True))
    popen_mock = MagicMock()
    monkeypatch.setattr("core.ollama_launcher.subprocess.Popen", popen_mock)

    ok = await launcher.ensure_running(timeout=2.0)
    assert ok is True
    assert popen_mock.call_count == 0
    assert launcher.started_by_zca is False


@pytest.mark.asyncio
async def test_ensure_running_starts_silent_serve_and_waits(tmp_path: Path, monkeypatch):
    """When offline, launches 'ollama serve' with CREATE_NO_WINDOW and waits for /api/tags."""
    from core.config import ExecutionProfile
    monkeypatch.setattr(config.execution, "profile", ExecutionProfile.WEB_LOCAL)
    launcher = OllamaLauncher()
    exe = tmp_path / "ollama.exe"
    exe.write_bytes(b"MZ")
    monkeypatch.setattr(launcher, "find_executable", lambda: exe)

    # False (initial) -> False (inside lock) -> False (1st poll) -> True (2nd poll)
    monkeypatch.setattr(launcher, "is_running", AsyncMock(side_effect=[False, False, False, True]))

    spawned_calls = []

    def _fake_popen(cmd, **kwargs):
        spawned_calls.append((cmd, kwargs))
        proc = MagicMock()
        proc.pid = 4242
        proc.poll.return_value = None
        return proc

    monkeypatch.setattr("core.ollama_launcher.subprocess.Popen", _fake_popen)

    ok = await launcher.ensure_running(timeout=3.0)
    assert ok is True
    assert launcher.started_by_zca is True
    assert len(spawned_calls) == 1
    cmd, kw = spawned_calls[0]
    assert cmd == [str(exe), "serve"]
    assert kw.get("creationflags", 0) & getattr(__import__("subprocess"), "CREATE_NO_WINDOW", 0) != 0

    launcher.shutdown()


@pytest.mark.asyncio
async def test_ensure_running_handles_not_installed(monkeypatch):
    """Returns False and sets status='not_installed' without crashing when ollama.exe is missing."""
    from core.config import ExecutionProfile
    monkeypatch.setattr(config.execution, "profile", ExecutionProfile.WEB_LOCAL)
    launcher = OllamaLauncher()
    monkeypatch.setattr(launcher, "is_running", AsyncMock(return_value=False))
    monkeypatch.setattr(launcher, "find_executable", lambda: None)

    ok = await launcher.ensure_running(timeout=1.0)
    assert ok is False
    assert launcher.last_status == "not_installed"


@pytest.mark.asyncio
async def test_mcp_local_profile_never_uses_cloud_model_with_ollama_prefix(monkeypatch):
    """Regression: zca_delegate profile='local' picks real Ollama model, never ollama/gemini-4-hydrogen."""
    fake_orch = types.SimpleNamespace(
        offloading_enabled=True,
        executor_model="gemini-4-hydrogen",
        ollama=types.SimpleNamespace(
            base_url="http://127.0.0.1:11434",
            list_models=AsyncMock(return_value=["nomic-embed-text:latest", "qwen2.5-coder:14b"]),
        ),
    )
    monkeypatch.setattr("core.ollama_launcher.ollama_launcher.ensure_running", AsyncMock(return_value=True))
    resolved = await mcp_server._resolve_offload_model_async(fake_orch, "local")
    assert resolved == "ollama/qwen2.5-coder:14b"


def test_ui_ollama_autolaunch_toggle_endpoint(monkeypatch):
    """POST /v1/ui/ollama-autolaunch persists flag and reflects in GET /v1/ui/status."""
    monkeypatch.setattr("core.ui_api.save_config", lambda cfg: True)
    orig = config.policies.auto_launch_ollama
    try:
        client = TestClient(app)
        r1 = client.post("/v1/ui/ollama-autolaunch", json={"enabled": False})
        assert r1.status_code == 200
        assert r1.json()["auto_launch_ollama"] is False

        st = client.get("/v1/ui/status").json()
        assert st["auto_launch_ollama"] is False
        assert "ollama_launcher" in st

        r2 = client.post("/v1/ui/ollama-autolaunch", json={"enabled": True})
        assert r2.status_code == 200
        assert r2.json()["auto_launch_ollama"] is True
    finally:
        config.policies.auto_launch_ollama = orig
