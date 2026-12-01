"""
Version reporting (v2.12.0): /api/version and the page footer read "_version"
from the bundled model_config.json, the single place the release version is
set.
"""

import json
import re
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent.parent / "app"


def _bundled_version() -> str:
    return json.loads((APP_DIR / "model_config.json").read_text(encoding="utf-8"))["_version"]


def test_bundled_version_is_semantic():
    assert re.fullmatch(r"\d+\.\d+\.\d+", _bundled_version())


def test_api_version_reports_the_bundled_version_uncached(monkeypatch):
    from fastapi.testclient import TestClient
    import app.main as main

    resp = TestClient(main.app).get("/api/version")
    assert resp.status_code == 200
    assert resp.json() == {"version": _bundled_version()}
    assert resp.headers["cache-control"] == "no-store"


def test_missing_version_reads_as_null(monkeypatch):
    from fastapi.testclient import TestClient
    import app.config as config
    import app.main as main

    monkeypatch.setattr(config, "_app_version", None)
    monkeypatch.setattr(config, "load_model_config", lambda: {})
    resp = TestClient(main.app).get("/api/version")
    assert resp.json() == {"version": None}


def test_footer_shows_the_version_from_the_api():
    html = (APP_DIR / "static" / "index.html").read_text(encoding="utf-8")
    footer = html[html.index("<footer>"):html.index("</footer>")]
    assert re.search(r'<div class="footer-version hidden" id="app-version"></div>', footer)
    assert "fetch('/api/version'" in html
    # The version is not hard-coded into the page (comments may cite releases).
    assert not re.search(r"TSCTide v\d", html)
