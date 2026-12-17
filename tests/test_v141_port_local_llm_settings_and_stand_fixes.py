"""Unit tests for ZCA v1.4.0 updates: server port, local LLM toggle/install, persistent settings/logging, refusal guard, and v14_stand fixes."""
from __future__ import annotations

import json
import logging
import socket
from pathlib import Path

import pytest


def test_validate_server_port_range_privileged_and_busy():
    from core.config import validate_server_port

    assert validate_server_port(0, check_busy=False)["valid"] is False
    assert validate_server_port(65536, check_busy=False)["valid"] is False
    assert validate_server_port("abc", check_busy=False)["valid"] is False
    assert validate_server_port(True, check_busy=False)["valid"] is False

    priv = validate_server_port(80, check_busy=False)
    assert priv["valid"] is True
    assert priv["privileged"] is True
    assert any("<1024" in w for w in priv["warnings"])

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as srv:
        srv.bind(("127.0.0.1", 0))
        srv.listen(1)
        busy_port = srv.getsockname()[1]

        res_busy = validate_server_port(busy_port, current_port=8000, check_busy=True)
        assert res_busy["valid"] is True
        assert res_busy["port_busy"] is True
        assert any("занят" in w for w in res_busy["warnings"])

        # Same active port must not be flagged as busy
        res_self = validate_server_port(busy_port, current_port=busy_port, check_busy=True)
        assert res_self["valid"] is True
        assert res_self["port_busy"] is False


def test_cli_port_parsing_and_persistence_in_data_dir(tmp_path: Path, monkeypatch):
    from core.config import AppConfig, load_config, save_config, get_user_settings_path
    from desktop.app import parse_cli_port

    monkeypatch.setenv("ZCA_DATA_DIR", str(tmp_path))
    monkeypatch.delenv("ZCA_PORT", raising=False)
    monkeypatch.delenv("CONFIG_PATH", raising=False)

    assert parse_cli_port(["--headless", "--port", "8012"]) == 8012
    assert parse_cli_port(["--port=8019"]) == 8019
    assert parse_cli_port(["--port", "99999"]) is None

    cfg = AppConfig()
    cfg.server.port = 8014
    cfg.policies.local_llm_enabled = False
    cfg.execution.local_llm_enabled = False
    cfg.logging.enabled = True
    cfg.logging.level = "DEBUG"
    cfg.execution.web_sessions_jsonl_enabled = True
    assert save_config(cfg) is True
    assert get_user_settings_path().is_file()

    reloaded = load_config()
    assert reloaded.server.port == 8014
    assert reloaded.execution.local_llm_enabled is False
    assert reloaded.policies.local_llm_enabled is False
    assert reloaded.logging.enabled is True
    assert reloaded.logging.level == "DEBUG"
    assert reloaded.execution.web_sessions_jsonl_enabled is True


def test_local_llm_toggle_blocks_ollama_policy():
    from core.config import ExecutionPolicyConfig, ExecutionProfile, is_provider_enabled_by_policy

    pol = ExecutionPolicyConfig(profile=ExecutionProfile.HYBRID, local_llm_enabled=False)
    ok, reason = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=pol)
    assert ok is False
    assert reason == "disabled_by_user:local_llm"

    pol_on = ExecutionPolicyConfig(profile=ExecutionProfile.HYBRID, local_llm_enabled=True)
    ok2, reason2 = is_provider_enabled_by_policy(provider="ollama", auth_type="local", policy=pol_on)
    assert ok2 is True
    assert reason2 == "ok"


def test_logging_settings_runtime_toggle():
    from core.log_collector import ZCALogHandler, apply_logging_settings, log_buffer

    handler = ZCALogHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    rec = logging.LogRecord("zcao.test", logging.INFO, __file__, 1, "hello-persist-log", (), None)

    apply_logging_settings(enabled=False, level="INFO")
    before = log_buffer.count()
    handler.emit(rec)
    assert log_buffer.count() == before

    apply_logging_settings(enabled=True, level="DEBUG")
    handler.emit(rec)
    assert log_buffer.count() >= before + 1
    apply_logging_settings(enabled=True, level="INFO")


@pytest.mark.asyncio
async def test_ollama_launcher_ensure_running_force_and_install_fallback(monkeypatch):
    from core.ollama_launcher import OllamaLauncher

    launcher = OllamaLauncher()
    calls = []

    async def fake_is_running(base_url="http://127.0.0.1:11434", force=False):
        calls.append(force)
        return len(calls) >= 3

    class FakeProc:
        pid = 4321
        def poll(self):
            return None

    monkeypatch.setattr(launcher, "is_running", fake_is_running)
    monkeypatch.setattr(launcher, "find_executable", lambda binary_override=None: Path("C:/fake/ollama.exe"))
    monkeypatch.setattr(launcher, "_spawn_serve", lambda exe: FakeProc())

    ok = await launcher.ensure_running(timeout=2.0, force=True)
    assert ok is True
    assert all(calls), f"force=True must be forwarded on every poll, got {calls}"

    # Missing binary & missing winget & offline setup download -> graceful manual_install_required without hanging
    import httpx

    class OfflineAsyncClient:
        def __init__(self, *a, **kw):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, *a, **kw):
            raise httpx.ConnectError("offline")

    launcher2 = OllamaLauncher()
    monkeypatch.setattr(launcher2, "find_executable", lambda binary_override=None: None)
    monkeypatch.setattr("shutil.which", lambda name: None)
    monkeypatch.setattr("httpx.AsyncClient", OfflineAsyncClient)
    res = await launcher2.install_ollama(timeout=5.0)
    assert res["ok"] is False
    assert res["status"] == "manual_install_required"
    assert "ollama.com" in res["error"]


def test_ide_setup_uses_custom_port(tmp_path: Path, monkeypatch):
    from core.ide_setup import configure_antigravity

    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    ok, _ = configure_antigravity(dry_run=False, port=8015)
    assert ok is True
    cfg_file = tmp_path / ".gemini" / "config" / "mcp_config.json"
    data = json.loads(cfg_file.read_text(encoding="utf-8"))
    assert data["mcpServers"]["zero-copy-agent"]["url"] == "http://127.0.0.1:8015/mcp"


def test_web_model_refusal_guard():
    from core.drivers.ollama import detect_llm_refusal

    assert detect_llm_refusal("Я просто языковая модель и пока не умею решать такие задачи.") is not None
    assert detect_llm_refusal("Эта задача не для меня, обратитесь к специалисту.") is not None
    assert detect_llm_refusal("Я не понимаю вас и не могу ответить.") is not None
    assert detect_llm_refusal("I'm just a language model, so I can't help with that.") is not None

    # Valid code and valid JSON must NOT trigger refusal
    assert detect_llm_refusal('{"verdict": "APPROVE", "summary": "ok"}') is None
    assert detect_llm_refusal("```html\n<!DOCTYPE html><html><body>OK</body></html>\n```") is None


def test_v14_stand_architect_review_formatting_and_closing_marker():
    from core.pipeline import _format_file_for_review

    short_html = "<!DOCTYPE html>\n<html><body><h1>Hello</h1></body></html>"
    full_fmt = _format_file_for_review("index.html", short_html, max_chars=2500, syntax_ok=True)
    assert "ПОЛНЫЙ ФАЙЛ" in full_fmt
    assert "</html>" in full_fmt

    long_html = "<!DOCTYPE html>\n<html><body>\n" + ("<p>line</p>\n" * 400) + "</body></html>"
    prev_fmt = _format_file_for_review("index.html", long_html, max_chars=1200, syntax_ok=True)
    assert "ПРЕВЬЮ ПО ЛИМИТУ ПРОМПТА" in prev_fmt
    assert "закрывающие конструкции: OK" in prev_fmt
    assert "</html>" in prev_fmt


def test_v14_stand_batch_parse_index_html_variants():
    from core.pipeline import _parse_generated_files

    raw_batch = (
        "=== FILE: index.html ===\r\n"
        "```html\r\n"
        "<!DOCTYPE html>\r\n"
        "<html lang=\"ru\"><head><link rel=\"stylesheet\" href=\"style.css\"></head>\r\n"
        "<body><script type=\"module\" src=\"src/main.js\"></script></body></html>\r\n"
        "```\r\n"
        "=== FILE: style.css ===\r\n"
        "```css\r\nbody { margin: 0; }\r\n```\r\n"
        "=== END OF FILES ===\r\n"
    )
    parsed = _parse_generated_files(raw_batch, ["index.html", "style.css"])
    assert "index.html" in parsed
    assert "style.css" in parsed
    assert "<!DOCTYPE html>" in parsed["index.html"]
    assert "```" not in parsed["index.html"]
    assert "END OF FILES" not in parsed["index.html"]


def test_v14_stand_long_tz_compaction_preserves_all_target_files():
    from core.audit import compact_prompt_preserving_file_graph

    filler = "Подробное описание механики симуляции, освещения, теней, камеры и анимации. " * 140
    long_tz = (
        "Создай веб-проект со следующими файлами:\n"
        "- index.html (точка входа)\n"
        "- style.css (стили интерфейса)\n"
        "- src/main.js (инициализация и цикл)\n"
        "- src/renderer.js (рендеринг сцены)\n\n"
        + filler
    )
    assert len(long_tz) > 10000
    compacted = compact_prompt_preserving_file_graph(long_tz, max_chars=7395)
    assert len(compacted) <= 7395
    for expected in ("index.html", "style.css", "src/main.js", "src/renderer.js"):
        assert expected in compacted


def test_v14_stand_mesh_rejects_phantom_keys_and_syncs_cooldown_open():
    from core.mesh import QuotaMesh

    m = QuotaMesh()
    # Phantom mismatched pair must be rejected
    assert m._is_valid_channel_model_pair("local:ollama", "gemini-3.8-flash") is False
    rec = m.record_channel_call("local:ollama", model="gemini-3.8-flash", success=False, error="phantom")
    assert rec == {}

    # Active cooldown must surface as OPEN in health snapshot
    m.mark_channel_cooldown("google:aistudio", cooldown_seconds=300.0, reason="permission denied")
    snap = m.get_channel_health_snapshot()
    aistudio_entries = [v for k, v in snap.items() if "aistudio" in k]
    assert aistudio_entries
    assert any(e["cb_state"] == "OPEN" and e["cooldown_active"] is True for e in aistudio_entries)


def test_pystray_menu_item_accepts_restart_server_callback():
    from desktop.app import ZeroCopyUnifiedApp, pystray, MenuItem

    app_obj = ZeroCopyUnifiedApp(port=8012)
    if pystray is not None and MenuItem is not None:
        item = MenuItem("Перезапустить сервер", app_obj.restart_server)
        assert item is not None
    assert hasattr(app_obj, "restart_server_on_port")

