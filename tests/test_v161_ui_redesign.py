"""Unit tests for zero-copy-agent v1.6.1 UX redesign: themes, Simple/Advanced mode, nav, live pipeline endpoint."""
from html.parser import HTMLParser
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from core.ui_api import ui_router
from core.version import __version__

ROOT = Path(__file__).resolve().parents[1]


class _DivBalanceParser(HTMLParser):
    def __init__(self):
        super().__init__()
        self.depth = 0
        self.extra = 0

    def handle_starttag(self, tag, attrs):
        if tag == "div":
            self.depth += 1

    def handle_endtag(self, tag):
        if tag == "div":
            self.depth -= 1
            if self.depth < 0:
                self.extra += 1
                self.depth = 0


def test_version_is_161():
    assert __version__ == "1.6.1"


def test_index_html_has_balanced_divs_and_v161_assets():
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")
    parser = _DivBalanceParser()
    parser.feed(html)
    assert parser.depth == 0, f"Unclosed <div> count: {parser.depth}"
    assert parser.extra == 0, f"Extra </div> count: {parser.extra}"

    assert "v1.6.1" in html
    assert "styles.css?v=1.6.1" in html
    assert "app.js?v=1.6.1" in html
    assert "posl. запросы" not in html
    assert "посл. запросы" in html


def test_index_html_has_simple_advanced_toggle_themes_and_4_primary_nav_items():
    html = (ROOT / "static" / "index.html").read_text(encoding="utf-8")

    assert 'data-ui-mode="simple"' in html
    assert 'data-theme="light"' in html
    assert 'id="ui-mode-switch"' in html
    assert 'id="btn-theme-toggle"' in html
    assert 'id="simple-dashboard"' in html
    assert 'id="simple-inline-diff"' in html
    assert 'id="simple-qa-feed"' in html
    assert 'id="activity-bottom-bar"' in html
    assert 'id="nav-more-details"' in html
    assert "wip-badge" in html
    assert "wip-only" in html
    assert "wip-feature-group" in html
    assert "в разработке · не протестировано" in html
    assert ">Простой</button>" in html

    for label in ("Dashboard", "Модели и пул", "Логи и сессии", "Настройки"):
        assert label in html

    # Preserved v1.5.x DOM IDs for backward compatibility
    for preserved_id in (
        "ollama-install-progress-wrap",
        "ollama-install-progress-bar",
        "btn-cancel-ollama-install",
        "btn-discover-web-models",
    ):
        assert f'id="{preserved_id}"' in html


def test_styles_and_app_js_support_dark_theme_and_simple_mode():
    css = (ROOT / "static" / "styles.css").read_text(encoding="utf-8")
    js = (ROOT / "static" / "app.js").read_text(encoding="utf-8")

    assert '[data-theme="dark"]' in css
    assert 'body[data-ui-mode="simple"]' in css
    assert 'body[data-ui-mode="advanced"]' in css
    assert ".simple-dashboard" in css
    assert ".activity-bottom-bar" in css
    assert ".ide-fallback-banner" in css

    assert "function applyTheme(" in js
    assert "function toggleTheme(" in js
    assert "function setUiMode(" in js
    assert "function updateBottomActivityBar(" in js
    assert "async function runSimplePrompt(" in js
    assert "startRealExecution(text)" in js
    assert "async function refreshSimpleDashboard(" in js
    assert "/v1/ui/pipeline/live" in js


def test_ui_pipeline_live_endpoint_returns_summary_and_diff(tmp_path):
    app = FastAPI()
    app.include_router(ui_router)
    client = TestClient(app)

    resp = client.get("/v1/ui/pipeline/live", params={"workspace_dir": str(tmp_path), "max_diff_chars": 1000})
    assert resp.status_code == 200
    data = resp.json()
    assert data["ok"] is True
    assert "status" in data
    assert "recent_exchanges" in data
    assert isinstance(data["recent_exchanges"], list)
    assert "diff" in data
