"""Tests for serving the built frontend from the API server (backend/api.py, scripts/serve.py).

Offline with FakeModel (no API key, no API calls). Each test builds a small stand-in for
frontend/dist in tmp_path, so the results never depend on whether npm run build has been run.
Need data/hmda.duckdb (scripts/build_db.py).
"""
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

import serve
from api import create_app
from model_client import FakeModel
from prompt import build_prompt_context
from request_log import MemoryRecorder
from sql_guard import SqlGuard

ROOT = Path(__file__).resolve().parent.parent
DB_PATH = ROOT / "data" / "hmda.duckdb"

pytestmark = pytest.mark.skipif(not DB_PATH.exists(), reason="run scripts/build_db.py first")

QUESTION = "Is there data on credit scores?"
REFUSAL = {"reply": {"kind": "refusal", "reason": "outside_coverage",
                     "message": "The data has no credit scores."}}
INDEX_HTML = '<!doctype html><html><body><div id="root"></div><script src="/assets/app.js"></script></body></html>'
APP_JS = "console.log('hmda')"


@pytest.fixture(scope="module")
def guard():
    return SqlGuard(DB_PATH)


@pytest.fixture(scope="module")
def context(guard):
    return build_prompt_context(guard.schema)


@pytest.fixture
def dist(tmp_path):
    root = tmp_path / "dist"
    (root / "assets").mkdir(parents=True)
    (root / "index.html").write_text(INDEX_HTML, encoding="utf-8")
    (root / "assets" / "app.js").write_text(APP_JS, encoding="utf-8")
    (root / "assets" / "app.css").write_text("body { margin: 0 }", encoding="utf-8")
    return root


def client_for(guard, context, model, frontend_dir=None):
    app = create_app(guard=guard, model=model, context=context, frontend_dir=frontend_dir)
    return TestClient(app, raise_server_exceptions=False)


# --- With a build ---------------------------------------------------------------------------

def test_root_serves_index_html(guard, context, dist):
    response = client_for(guard, context, FakeModel({}), dist).get("/")
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/html")
    assert response.text == INDEX_HTML


@pytest.mark.parametrize("path, content_type", [
    ("/assets/app.js", "javascript"),
    ("/assets/app.css", "text/css"),
])
def test_assets_are_served_with_their_type(guard, context, dist, path, content_type):
    response = client_for(guard, context, FakeModel({}), dist).get(path)
    assert response.status_code == 200
    assert content_type in response.headers["content-type"]


def test_missing_asset_is_404_not_index_html(guard, context, dist):
    response = client_for(guard, context, FakeModel({}), dist).get("/assets/missing.js")
    assert response.status_code == 404
    assert INDEX_HTML not in response.text


def test_api_routes_still_work_with_the_frontend_mounted(guard, context, dist):
    model = FakeModel({QUESTION: REFUSAL})
    client = client_for(guard, context, model, dist)

    health = client.get("/api/health")
    assert health.status_code == 200
    assert health.json()["status"] == "ok"

    ask = client.post("/api/ask", json={"question": QUESTION})
    assert ask.status_code == 200
    assert ask.headers["content-type"] == "application/json"
    assert ask.json()["status"] == "refused"
    assert len(model.calls) == 1

    assert client.post("/api/ask", json={"question": ""}).status_code == 422
    assert client.get("/openapi.json").status_code == 200


@pytest.mark.parametrize("method, path", [
    ("GET", "/api/unknown"),
    ("POST", "/api/unknown"),
    ("GET", "/api/ask/extra"),
    ("GET", "/api/"),
    ("DELETE", "/api/health/x"),
])
def test_unknown_api_paths_get_json_404_not_the_frontend(guard, context, dist, method, path):
    model = FakeModel({})
    response = client_for(guard, context, model, dist).request(method, path)
    assert response.status_code == 404
    assert response.json() == {"detail": "Not found"}
    assert model.calls == []


@pytest.mark.parametrize("method, path, allow", [
    ("GET", "/api/ask", "POST"),
    ("POST", "/api/health", "GET"),
])
def test_wrong_method_on_an_api_route_is_still_405(guard, context, dist, method, path, allow):
    model = FakeModel({})
    without = client_for(guard, context, model).request(method, path)
    response = client_for(guard, context, model, dist).request(method, path)
    assert response.status_code == without.status_code == 405
    assert response.headers["allow"] == without.headers["allow"] == allow
    assert model.calls == []


def test_unknown_api_catch_all_is_not_in_the_api_docs(guard, context, dist):
    paths = client_for(guard, context, FakeModel({}), dist).get("/openapi.json").json()["paths"]
    assert set(paths) == {"/api/health", "/api/ask"}


# --- Without a build ------------------------------------------------------------------------

def test_without_frontend_dir_the_app_is_api_only(guard, context):
    client = client_for(guard, context, FakeModel({}))
    assert client.get("/").status_code == 404
    assert client.get("/api/health").status_code == 200


def test_create_app_rejects_a_directory_without_index_html(guard, context, tmp_path):
    (tmp_path / "assets").mkdir()
    with pytest.raises(ValueError, match="npm run build"):
        create_app(guard=guard, model=FakeModel({}), context=context, frontend_dir=tmp_path)


def test_serve_starts_api_only_when_the_build_is_missing(tmp_path):
    model = FakeModel({QUESTION: REFUSAL})
    client = TestClient(serve.build_app(1, model=model, frontend_dir=tmp_path / "dist",
                                        recorder=MemoryRecorder()))
    assert client.get("/").status_code == 404
    assert client.get("/api/health").status_code == 200
    assert client.post("/api/ask", json={"question": QUESTION}).json()["status"] == "refused"


def test_serve_serves_the_build_when_present(dist):
    client = TestClient(serve.build_app(1, model=FakeModel({}), frontend_dir=dist,
                                        recorder=MemoryRecorder()))
    assert client.get("/").text == INDEX_HTML
    assert client.get("/assets/app.js").text == APP_JS


def test_serve_reports_a_missing_build_at_startup(monkeypatch, capsys, tmp_path):
    started = []
    monkeypatch.setattr(serve, "FRONTEND_DIR", tmp_path / "dist")
    monkeypatch.setattr(serve, "build_app", lambda limit: object())
    monkeypatch.setattr("sys.argv", ["serve.py"])
    monkeypatch.setattr("uvicorn.run", lambda app, **kwargs: started.append(kwargs))

    assert serve.main() == 0
    assert "No frontend build" in capsys.readouterr().out
    assert started  # the API still starts

