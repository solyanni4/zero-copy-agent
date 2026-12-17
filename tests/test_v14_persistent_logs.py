"""Tests for persistent log storage across restarts and reliable UI/API log clearing."""
from __future__ import annotations

from pathlib import Path
from fastapi.testclient import TestClient

import main
from core.activity_tracker import ActivityTracker
from core.log_collector import (
    LogRingBuffer,
    log_buffer,
    read_ollama_server_log_tail,
)
from main import app


def test_log_ring_buffer_persists_across_restart_and_redacts_secrets(tmp_path: Path):
    storage = tmp_path / "zca_logs.jsonl"
    buf1 = LogRingBuffer(maxlen=50, storage_path=storage)
    buf1.append("zca_server", "INFO", "Server started OK", logger_name="zca.main", ts=1700000001.0)
    buf1.append(
        "local_llm",
        "WARN",
        "Rejected header sk-proj-supersecret1234567890 and AIzaSyDummySecretKey1234567890",
        logger_name="ollama",
        ts=1700000002.0,
    )

    assert storage.is_file()
    raw_disk = storage.read_text(encoding="utf-8")
    assert "sk-proj-supersecret" not in raw_disk
    assert "AIzaSyDummySecret" not in raw_disk
    assert "***REDACTED***" in raw_disk

    # Simulate process restart with a fresh LogRingBuffer instance reading the same file
    buf2 = LogRingBuffer(maxlen=50, storage_path=storage)
    rows = buf2.query(limit=10)
    assert len(rows) == 2
    assert rows[0]["message"] == "Server started OK"
    assert rows[1]["source"] == "local_llm"
    assert "***REDACTED***" in rows[1]["message"]

    # Subsequent appends continue monotonic IDs without colliding
    next_entry = buf2.append("zca_server", "INFO", "After restart")
    assert next_entry["id"] > rows[-1]["id"]
    assert buf2.count() == 3


def test_log_ring_buffer_rotation_bounds_disk_file_and_keeps_latest(tmp_path: Path):
    storage = tmp_path / "rotated_logs.jsonl"
    buf = LogRingBuffer(maxlen=10, storage_path=storage, max_file_lines=15)
    for i in range(35):
        buf.append("zca_server", "INFO", f"entry-{i}", ts=1700000100.0 + i)

    disk_lines = [ln for ln in storage.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(disk_lines) <= 15

    # Reload after restart keeps exact latest 10 entries
    reloaded = LogRingBuffer(maxlen=10, storage_path=storage, max_file_lines=15)
    msgs = [r["message"] for r in reloaded.query(limit=20)]
    assert msgs == [f"entry-{i}" for i in range(25, 35)]


def test_clear_all_empties_disk_and_prevents_ollama_resurrection_across_restart(tmp_path: Path):
    storage = tmp_path / "zca_logs.jsonl"
    ollama_log = tmp_path / "server.log"
    ollama_log.write_text(
        "time=2026-12-15 level=INFO msg=\"loaded qwen2.5-coder:14b\"\n"
        "time=2026-12-15 level=ERROR msg=\"CUDA alloc failed\"\n",
        encoding="utf-8",
    )

    buf = LogRingBuffer(maxlen=50, storage_path=storage)
    added1 = read_ollama_server_log_tail(log_path=ollama_log, max_lines=20, target_buffer=buf)
    assert added1 == 2
    assert buf.count() == 2

    # Clear all logs and verify memory + disk file are empty
    removed = buf.clear(source="all")
    assert removed == 2
    assert buf.query(limit=50) == []
    assert storage.read_text(encoding="utf-8") == ""

    # Immediate re-poll must NOT resurrect cleared Ollama lines
    assert read_ollama_server_log_tail(log_path=ollama_log, max_lines=20, target_buffer=buf) == 0
    assert buf.query(limit=50) == []

    # Simulate process restart: still empty and polling existing Ollama file still returns 0
    restarted = LogRingBuffer(maxlen=50, storage_path=storage)
    assert restarted.query(limit=50) == []
    assert read_ollama_server_log_tail(log_path=ollama_log, max_lines=20, target_buffer=restarted) == 0
    assert restarted.query(limit=50) == []

    # Writing a genuinely new line to Ollama server.log ingests only that new line
    with ollama_log.open("a", encoding="utf-8") as fh:
        fh.write("time=2026-12-15 level=INFO msg=\"new request ok\"\n")
    assert read_ollama_server_log_tail(log_path=ollama_log, max_lines=20, target_buffer=restarted) == 1
    msgs = [r["message"] for r in restarted.query(limit=50)]
    assert len(msgs) == 1
    assert "new request ok" in msgs[0]


def test_selective_clear_keeps_other_sources_on_disk(tmp_path: Path):
    storage = tmp_path / "selective.jsonl"
    buf = LogRingBuffer(maxlen=50, storage_path=storage)
    buf.append("zca_server", "INFO", "Keep server log")
    buf.append("local_llm", "INFO", "Drop ollama log")
    buf.append("zca_server", "ERROR", "Keep server error")

    removed = buf.clear(source="local_llm")
    assert removed == 1

    reloaded = LogRingBuffer(maxlen=50, storage_path=storage)
    rows = reloaded.query(limit=20)
    assert [r["message"] for r in rows] == ["Keep server log", "Keep server error"]


def test_activity_tracker_persistence_and_clear(tmp_path: Path):
    act_storage = tmp_path / "activity_events.jsonl"
    tracker1 = ActivityTracker(max_events=20, storage_path=act_storage)
    tracker1.log_event(
        req_id="req-persist-1",
        status="started",
        source="API",
        requested_model="gemini-4-neon",
        actual_model="gemini-4-neon",
        provider="google",
        channel="Chrome Bridge",
    )
    tracker1.log_event(
        req_id="req-persist-1",
        status="done",
        duration_ms=250,
    )

    tracker2 = ActivityTracker(max_events=20, storage_path=act_storage)
    events = tracker2.get_recent_events(limit=10)
    assert len(events) == 2
    assert tracker2.get_state()["last_completed"]["req_id"] == "req-persist-1"

    tracker2.clear()
    assert tracker2.get_recent_events(limit=10) == []
    assert act_storage.read_text(encoding="utf-8") == ""

    tracker3 = ActivityTracker(max_events=20, storage_path=act_storage)
    assert tracker3.get_recent_events(limit=10) == []

    # Also test configure_storage() attaches disk without deadlock and merges in-memory events
    tracker4 = ActivityTracker(max_events=20)
    tracker4.log_event(req_id="req-mem-1", status="done", duration_ms=10)
    loaded = tracker4.configure_storage(act_storage, auto_load=True)
    assert loaded == 0
    assert len(tracker4.get_recent_events(limit=10)) == 1
    tracker5 = ActivityTracker(max_events=20)
    loaded5 = tracker5.configure_storage(act_storage, auto_load=True)
    assert loaded5 == 1
    assert tracker5.get_recent_events(limit=10)[0]["req_id"] == "req-mem-1"


def test_api_logs_persistence_and_clear_endpoints(tmp_path: Path, monkeypatch):
    orig_storage = log_buffer.storage_path
    orig_entries = log_buffer.query(limit=1000)
    api_storage = tmp_path / "api_logs.jsonl"
    ollama_log = tmp_path / "api_ollama_server.log"
    ollama_log.write_text("time=2026-12-15 level=INFO msg=\"api ollama boot\"\n", encoding="utf-8")

    async def fake_ollama_status(base_url: str = "http://127.0.0.1:11434"):
        return {
            "online": True,
            "base_url": base_url,
            "loaded_models": [],
            "installed_models": ["qwen2.5-coder:14b"],
            "vram_active": False,
        }

    monkeypatch.setattr(main, "fetch_ollama_runtime_status", fake_ollama_status)
    monkeypatch.setattr(
        main,
        "read_ollama_server_log_tail",
        lambda *a, **kw: read_ollama_server_log_tail(log_path=ollama_log, max_lines=60),
    )

    try:
        log_buffer.clear(source="all")
        log_buffer.configure_storage(api_storage, auto_load=False)
        log_buffer.append("zca_server", "INFO", "Persisted HTTP entry 1")

        client = TestClient(app)

        # GET /api/logs includes persisted ZCA entry + Ollama tail entry
        r_get = client.get("/api/logs?source=all&level=all&limit=100")
        assert r_get.status_code == 200
        d_get = r_get.json()
        assert d_get["persisted"] is True
        assert d_get["total_stored"] >= 2
        assert any("Persisted HTTP entry 1" in row["message"] for row in d_get["logs"])
        assert any("api ollama boot" in row["message"] for row in d_get["logs"])

        # POST /api/logs/clear?source=all empties buffer & disk without Ollama resurrection
        r_clear = client.post("/api/logs/clear?source=all")
        assert r_clear.status_code == 200
        d_clear = r_clear.json()
        assert d_clear["status"] == "ok"
        assert d_clear["removed"] >= 2
        assert d_clear["remaining"] == 0
        assert d_clear["cleared_disk"] is True
        assert api_storage.read_text(encoding="utf-8") == ""

        # Subsequent GET /api/logs poll remains empty
        r_after = client.get("/api/logs?source=all&level=all&limit=100")
        assert r_after.status_code == 200
        assert r_after.json()["logs"] == []

        # Also test JSON body support on /api/logs/clear
        log_buffer.append("zca_server", "INFO", "Entry to clear via JSON body")
        log_buffer.append("local_llm", "INFO", "Keep other source")
        r_json_clear = client.post("/api/logs/clear", json={"source": "zca_server"})
        assert r_json_clear.status_code == 200
        dj = r_json_clear.json()
        assert dj["source"] == "zca_server"
        assert dj["removed"] == 1
        assert dj["remaining"] == 1
    finally:
        log_buffer.configure_storage(None, auto_load=False)
        log_buffer.clear(source="all")
        for row in orig_entries:
            log_buffer.append(
                source=row.get("source", "zca_server"),
                level=row.get("level", "INFO"),
                message=row.get("message", ""),
                logger_name=row.get("logger", ""),
                ts=row.get("ts"),
            )
        if orig_storage is not None:
            log_buffer.configure_storage(orig_storage, auto_load=False)


def test_ui_clear_logs_controls_and_race_guard_present():
    repo_root = Path(__file__).resolve().parent.parent
    html_text = (repo_root / "static" / "index.html").read_text(encoding="utf-8")
    js_text = (repo_root / "static" / "app.js").read_text(encoding="utf-8")

    assert 'id="btn-clear-realtime-logs"' in html_text
    assert 'onclick="clearRealtimeLogs()"' in html_text
    assert 'id="btn-clear-activity-feed"' in html_text
    assert 'id="logs-storage-hint"' in html_text

    assert "/api/logs/clear" in js_text
    assert "_logsRequestGen" in js_text
    assert "if (!res.ok) throw new Error" in js_text
