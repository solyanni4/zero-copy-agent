"""Unit tests for unified log ring-buffer, filtering, Ollama server.log tail, and /api/logs endpoints."""
from __future__ import annotations

import logging
from pathlib import Path
from fastapi.testclient import TestClient

from core.log_collector import (
    LogRingBuffer,
    log_buffer,
    read_ollama_server_log_tail,
)
from main import app


def test_log_ring_buffer_capacity_and_filtering():
    buf = LogRingBuffer(maxlen=5)
    for i in range(7):
        buf.append("zca_server", "INFO", f"msg-{i}")
    rows = buf.query(limit=10)
    assert len(rows) == 5
    assert [r["message"] for r in rows] == ["msg-2", "msg-3", "msg-4", "msg-5", "msg-6"]

    buf.clear()
    buf.append("zca_server", "INFO", "mcp ok")
    buf.append("zca_server", "ERROR", "mcp timeout")
    buf.append("local_llm", "WARNING", "ollama slow")
    buf.append("local_llm", "ERROR", "ollama oom")

    assert len(buf.query(source="zca_server")) == 2
    assert len(buf.query(source="local_llm")) == 2
    err_only = buf.query(source="all", level="error")
    assert [r["message"] for r in err_only] == ["mcp timeout", "ollama oom"]
    assert len(buf.query(source="local_llm", level="error")) == 1
    assert "mcp timeout" in buf.export_text(source="zca_server", level="error")


def test_read_ollama_server_log_tail_missing_and_present(tmp_path: Path):
    # Missing file never raises and returns 0
    missing = tmp_path / "does_not_exist.log"
    assert read_ollama_server_log_tail(log_path=missing) == 0

    # Existing file ingests lines into local_llm without duplicates on second read
    log_file = tmp_path / "server.log"
    log_file.write_text(
        "time=2026-11-27 level=INFO msg=\"loaded qwen2.5-coder:14b\"\n"
        "time=2026-11-27 level=ERROR msg=\"CUDA out of memory\"\n",
        encoding="utf-8",
    )
    log_buffer.clear()
    added1 = read_ollama_server_log_tail(log_path=log_file, max_lines=20)
    assert added1 == 2
    added2 = read_ollama_server_log_tail(log_path=log_file, max_lines=20)
    assert added2 == 0

    llm_errs = log_buffer.query(source="local_llm", level="error")
    assert any("CUDA out of memory" in r["message"] for r in llm_errs)


def test_api_logs_and_export_endpoints(monkeypatch):
    log_buffer.clear()
    logging.getLogger("zca.test").error("Simulated MCP failure")
    log_buffer.append("local_llm", "INFO", "[Ollama] Старт генерации model=qwen2.5-coder:14b")

    async def fake_ollama_status(base_url: str = "http://127.0.0.1:11434"):
        return {
            "online": True,
            "base_url": base_url,
            "loaded_models": [{"name": "qwen2.5-coder:14b", "size_vram": 9000000000}],
            "installed_models": ["qwen2.5-coder:14b"],
            "vram_active": True,
        }

    monkeypatch.setattr("main.read_ollama_server_log_tail", lambda *a, **kw: 0)
    monkeypatch.setattr("main.fetch_ollama_runtime_status", fake_ollama_status)

    client = TestClient(app)
    r_all = client.get("/api/logs?source=all&level=all&limit=100")
    assert r_all.status_code == 200
    d_all = r_all.json()
    assert d_all["zca_server_status"] == "online"
    assert d_all["ollama"]["online"] is True
    assert d_all["ollama"]["loaded_models"][0]["name"] == "qwen2.5-coder:14b"
    assert len(d_all["logs"]) >= 2

    r_err = client.get("/api/logs?source=zca_server&level=error&limit=50")
    assert r_err.status_code == 200
    assert any("Simulated MCP failure" in row["message"] for row in r_err.json()["logs"])

    r_exp = client.get("/api/logs/export?source=all&level=all")
    assert r_exp.status_code == 200
    assert "Simulated MCP failure" in r_exp.text


def test_http_access_noise_filter_drops_2xx_304_and_keeps_4xx_5xx_and_errors():
    from core.log_collector import HttpAccessNoiseFilter, install_access_log_filters

    flt = HttpAccessNoiseFilter()
    install_access_log_filters()
    assert any(isinstance(f, HttpAccessNoiseFilter) for f in logging.getLogger("uvicorn.access").filters)

    # 1. uvicorn.access 200 and 304 are dropped
    rec_200 = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:123", "GET", "/api/logs", "1.1", 200), None)
    rec_304 = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:123", "GET", "/static/app.js", "1.1", 304), None)
    rec_httpx = logging.LogRecord("httpx", logging.INFO, "", 0, 'HTTP Request: GET http://127.0.0.1:11434/api/tags "HTTP/1.1 200 OK"', (), None)
    assert flt.filter(rec_200) is False
    assert flt.filter(rec_304) is False
    assert flt.filter(rec_httpx) is False

    # 2. 404, 500, WARNING, ERROR, and tracebacks pass through
    rec_404 = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:123", "GET", "/missing", "1.1", 404), None)
    rec_500 = logging.LogRecord("uvicorn.access", logging.INFO, "", 0, '%s - "%s %s HTTP/%s" %d', ("127.0.0.1:123", "POST", "/v1/chat", "1.1", 500), None)
    rec_err = logging.LogRecord("zca.mcp", logging.ERROR, "", 0, "MCP timeout after 600s", (), None)
    assert flt.filter(rec_404) is True
    assert flt.filter(rec_500) is True
    assert flt.filter(rec_err) is True

    # 3. Verify ZCALogHandler skips 200 OK and captures 500/ERROR into log_buffer
    from core.log_collector import ZCALogHandler

    log_buffer.clear()
    handler = ZCALogHandler()
    handler.setFormatter(logging.Formatter("%(message)s"))
    handler.handle(rec_httpx)
    handler.handle(rec_500)
    handler.handle(rec_err)
    rows = log_buffer.query(source="zca_server", level="all", limit=50)
    msgs = [r["message"] for r in rows]
    assert not any("200 OK" in m for m in msgs)
    assert any("500" in m for m in msgs)
    assert any("MCP timeout" in m for m in msgs)
