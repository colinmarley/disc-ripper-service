"""RIPPER_SERVICE_TOKEN: inbound checks, outbound header, CORS, startup warning."""

import json
import re
from unittest.mock import patch
from uuid import uuid4

import httpx
import pytest
from fastapi.routing import APIRoute

from config.settings import settings

TOKEN = "test-token-0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
_RealAsyncClient = httpx.AsyncClient


@pytest.fixture
def token(monkeypatch):
    monkeypatch.setattr(settings, "ripper_service_token", TOKEN)
    return TOKEN


@pytest.fixture
def no_token(monkeypatch):
    monkeypatch.setattr(settings, "ripper_service_token", "")


def _all_routes():
    """(method, concrete path) for every API route, path params filled in."""
    from main import app

    out = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        path = re.sub(r"\{[^}]+\}", "1", route.path) or "/"
        for method in sorted(route.methods - {"HEAD", "OPTIONS"}):
            out.append((method, path))
    return out


# ── inbound, token set ───────────────────────────────────────────────────────

def test_health_open_with_token_set(token, client):
    assert client.get("/health").status_code == 200


def test_missing_token_is_401(token, client):
    resp = client.get("/jobs")
    assert resp.status_code == 401
    assert resp.json() == {"detail": "Missing or invalid service token"}
    assert TOKEN not in resp.text


@pytest.mark.parametrize("header", [
    f"Bearer {TOKEN}x",
    "Bearer ",
    "Bearer",
    f"Basic {TOKEN}",
    TOKEN,
    "Bearer wrong",
])
def test_wrong_token_is_401(token, client, header):
    assert client.get("/jobs", headers={"Authorization": header}).status_code == 401


def test_right_token_is_200(token, client):
    assert client.get("/jobs", headers=AUTH).status_code == 200
    assert client.get("/disc/status", headers=AUTH).status_code == 200


def test_bearer_scheme_is_case_insensitive(token, client):
    resp = client.get("/jobs", headers={"Authorization": f"bearer {TOKEN}"})
    assert resp.status_code == 200


def test_token_with_whitespace_in_env_still_matches(monkeypatch, client):
    monkeypatch.setattr(settings, "ripper_service_token", f"  {TOKEN}\n")
    assert client.get("/jobs", headers=AUTH).status_code == 200


def test_every_route_except_health_requires_token(token, client):
    routes = _all_routes()
    assert len(routes) > 20  # sanity: the routers really are mounted
    for method, path in routes:
        resp = client.request(method, path)
        if path == "/health":
            assert resp.status_code == 200, path
        else:
            assert resp.status_code == 401, f"{method} {path} is not protected"


@pytest.mark.parametrize("path", [
    "/",                       # service description
    "/docs", "/redoc", "/openapi.json",
    "/jobs/1/log",             # SSE stream
    "/jobs/1/files/0/stream",  # file download
    "/disc/scans/1/raw",
    "/no-such-route",          # anything added later
    "/health/",                # only the exact /health is open
])
def test_root_docs_streams_and_unknown_paths_are_protected(token, client, path):
    assert client.get(path).status_code == 401


def test_root_describes_the_service_with_the_token(token, client):
    resp = client.get("/", headers=AUTH)
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("application/json")
    body = resp.json()
    assert body["name"] == "disc-ripper-service"
    assert body["version"]
    assert body["health"] == "/health" and body["docs"] == "/docs"


def test_rejected_post_does_not_reach_the_route(token, client):
    resp = client.post("/jobs/start", json={
        "disc_type": "dvd", "media_type": "movie", "title": "X", "mkv_title_indices": [0],
    })
    assert resp.status_code == 401
    assert client.get("/jobs", headers=AUTH).json() == []


# ── inbound, token unset ─────────────────────────────────────────────────────

def test_unset_token_leaves_routes_open(no_token, client):
    assert client.get("/jobs").status_code == 200
    assert client.get("/disc/status").status_code == 200
    assert client.get("/openapi.json").status_code == 200
    assert client.get("/health").status_code == 200


def test_unset_token_ignores_any_authorization_header(no_token, client):
    resp = client.get("/jobs", headers={"Authorization": "Bearer anything"})
    assert resp.status_code == 200


def test_warning_logged_only_when_token_unset(monkeypatch):
    from main import _warn_if_no_service_token

    monkeypatch.setattr(settings, "ripper_service_token", "")
    assert _warn_if_no_service_token() is True
    monkeypatch.setattr(settings, "ripper_service_token", "   ")
    assert _warn_if_no_service_token() is True
    monkeypatch.setattr(settings, "ripper_service_token", TOKEN)
    assert _warn_if_no_service_token() is False


# ── CORS ─────────────────────────────────────────────────────────────────────

def test_no_cross_origin_access_by_default(no_token, client):
    resp = client.get("/jobs", headers={"Origin": "http://elsewhere.example"})
    assert resp.status_code == 200
    assert "access-control-allow-origin" not in resp.headers

    pre = client.options("/jobs", headers={
        "Origin": "http://elsewhere.example",
        "Access-Control-Request-Method": "GET",
    })
    assert "access-control-allow-origin" not in pre.headers


def test_cors_origins_parsed_from_comma_list(monkeypatch):
    monkeypatch.setattr(settings, "cors_allowed_origins", " http://a.example , ,http://b.example")
    assert settings.cors_origins == ["http://a.example", "http://b.example"]
    monkeypatch.setattr(settings, "cors_allowed_origins", "")
    assert settings.cors_origins == []


# ── outbound ─────────────────────────────────────────────────────────────────

class _Recorder:
    """Patches a module's httpx.AsyncClient with a real client on a mock transport."""

    def __init__(self, response_json=None, status=200):
        self.requests: list[httpx.Request] = []
        self._json = {} if response_json is None else response_json
        self._status = status

    def _handler(self, request):
        self.requests.append(request)
        return httpx.Response(self._status, json=self._json)

    def factory(self, *args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(self._handler)
        return _RealAsyncClient(*args, **kwargs)


async def _call_every_catalog_function():
    from services import catalog_client as cc

    await cc.search_discs(title="Inception", barcode="123")
    await cc.get_disc("d1")
    await cc.create_disc({"title": "New"})
    await cc.link_delivered_files(["/a.mkv"], "d1")
    await cc.check_disc("d1")
    await cc.put_rip_record("job-1", {"job_id": "job-1"})


async def test_catalog_calls_send_token_when_set(token):
    rec = _Recorder()
    with patch("services.catalog_client.httpx.AsyncClient", rec.factory):
        await _call_every_catalog_function()

    assert len(rec.requests) == 6
    for req in rec.requests:
        assert str(req.url).startswith(settings.media_manager_api_url)
        assert req.headers.get("authorization") == f"Bearer {TOKEN}", req.url


async def test_catalog_calls_send_no_auth_when_unset(no_token):
    rec = _Recorder()
    with patch("services.catalog_client.httpx.AsyncClient", rec.factory):
        await _call_every_catalog_function()

    assert len(rec.requests) == 6
    for req in rec.requests:
        assert "authorization" not in req.headers, req.url


async def test_tmdb_calls_never_send_service_token(token, monkeypatch):
    from services import tmdb_service

    monkeypatch.setattr(settings, "tmdb_api_key", "tmdb-test-key")
    rec = _Recorder(response_json={"results": []})
    with patch("services.tmdb_service.httpx.AsyncClient", rec.factory):
        await tmdb_service.search("Inception", "movie")
        await tmdb_service.get_details("movie", 27205)
        await tmdb_service.get_season(1399, 1)

    assert len(rec.requests) == 3
    for req in rec.requests:
        assert "authorization" not in req.headers
        assert TOKEN not in str(req.url)


async def test_localai_call_never_sends_service_token(token, monkeypatch):
    from db.database import SessionLocal
    from db.models import RipJob
    from services import analysis_service

    monkeypatch.setattr(settings, "localai_api_key", "localai-test-key")
    job_id = str(uuid4())
    with SessionLocal() as db:
        db.add(RipJob(
            id=job_id, disc_type="dvd", media_type="movie", title="T", year=2000,
            status="failed", error="boom", mkv_title_indices=[0], output_paths=[], log="x",
        ))
        db.commit()

    content = json.dumps({"error_type": "e", "error_summary": "s",
                          "suggested_fix": "f", "claude_prompt": "p"})
    rec = _Recorder(response_json={"choices": [{"message": {"content": content}}]})
    with patch("services.analysis_service.httpx.AsyncClient", rec.factory):
        await analysis_service.analyze_failed_job(job_id)

    assert len(rec.requests) == 1
    req = rec.requests[0]
    assert req.headers.get("authorization") == "Bearer localai-test-key"
    assert TOKEN not in req.headers.get("authorization", "")
