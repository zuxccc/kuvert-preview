"""Built UI and API share one origin and enforce local security boundaries."""

import re
from pathlib import Path

import pytest

from backend.app import create_app
from backend.storage import Store
from test_backend import FakeSecrets, TestClient


def test_built_ui_assets_and_protected_api(tmp_path):
    dist = Path(__file__).resolve().parents[1] / "frontend" / "dist"
    if not (dist / "index.html").exists():
        pytest.skip("Build frontend before running the static bundle smoke test")
    app = create_app(store=Store(tmp_path / "mail.db"), secret_store=FakeSecrets(), token="static-test")
    client = TestClient(app, "http://127.0.0.1:8765", {})
    page = client.get("/")
    assert page.status_code == 200
    assert "root" in page.text
    assert "frame-ancestors 'none'" in page.headers["content-security-policy"]
    assets = re.findall(r'(?:src|href)="(/assets/[^\"]+)"', page.text)
    assert assets
    for asset in assets:
        response = client.get(asset)
        assert response.status_code == 200
        assert response.headers["cache-control"] == "no-store"
    assert client.get("/api/accounts").status_code == 401
    assert client.get("/", headers={"Host": "evil.example:8765"}).status_code == 403
    assert (
        client.get("/api/session", headers={"Authorization": "Bearer static-test"}).json()["sending_enabled"]
        is False
    )
