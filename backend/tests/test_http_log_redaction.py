"""
The TMDB key travels as an api_key query parameter, so anything that prints a
request URL can leak it: httpx's own INFO line ("HTTP Request: GET <url>") and
the message of httpx.HTTPStatusError. These tests pin both shut.
"""

import logging
from unittest.mock import patch

import httpx
import pytest

from config.settings import settings
from homelab_logging import QUIET_HTTP_LOGGERS, setup_logging
from homelab_logging.config import LoggingConfig
from services import tmdb_service

SECRET = "SECRETVALUE"


class _ListHandler(logging.Handler):
    def __init__(self):
        super().__init__(level=logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record):
        self.records.append(record)


@pytest.fixture
def root_capture():
    """Run setup_logging at DEBUG, then capture every record that reaches root."""
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    saved_quiet = {n: logging.getLogger(n).level for n in QUIET_HTTP_LOGGERS}

    setup_logging(LoggingConfig(project="test", service="test", log_level="DEBUG"))
    capture = _ListHandler()
    root.addHandler(capture)
    try:
        yield capture
    finally:
        root.handlers = saved_handlers
        root.setLevel(saved_level)
        for name, level in saved_quiet.items():
            logging.getLogger(name).setLevel(level)


@pytest.fixture
def tmdb_key():
    original = settings.tmdb_api_key
    settings.tmdb_api_key = SECRET
    yield
    settings.tmdb_api_key = original


def _all_text(records):
    out = []
    for r in records:
        out.append(r.getMessage())
        out.append(str(r.msg))
        out.append(repr(r.args))
    return "\n".join(out)


def test_httpx_request_line_does_not_log_query_string(root_capture):
    seen = []

    def handler(request):
        seen.append(str(request.url))
        return httpx.Response(200, json={"ok": True})

    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        resp = client.get(
            "https://tmdb.example.test/3/search/movie",
            params={"api_key": SECRET, "query": "Inception"},
        )

    assert resp.status_code == 200
    assert SECRET in seen[0]  # the key is still sent to the server
    assert SECRET not in _all_text(root_capture.records)
    for name in QUIET_HTTP_LOGGERS:
        assert logging.getLogger(name).getEffectiveLevel() >= logging.WARNING


def test_httpx_warnings_still_reach_root(root_capture):
    logging.getLogger("httpx").warning("pool exhausted")
    assert any(r.getMessage() == "pool exhausted" for r in root_capture.records)


def test_repeat_setup_keeps_http_loggers_quiet(root_capture):
    # Several modules call setup_logging() at import; none may undo the level.
    setup_logging(LoggingConfig(project="test", service="test", log_level="DEBUG"))
    assert logging.getLogger("httpx").getEffectiveLevel() >= logging.WARNING
    assert logging.getLogger("httpcore").getEffectiveLevel() >= logging.WARNING


def test_redact_api_key_masks_status_error_message(tmdb_key):
    request = httpx.Request(
        "GET", "https://tmdb.example.test/3/search/movie",
        params={"api_key": SECRET, "query": "Inception"},
    )
    response = httpx.Response(401, request=request)
    with pytest.raises(httpx.HTTPStatusError) as info:
        response.raise_for_status()
    exc = info.value

    assert SECRET in str(exc)  # httpx puts the full URL in the message
    redacted = tmdb_service.redact_api_key(str(exc))
    assert SECRET not in redacted
    assert "api_key=[REDACTED]" in redacted
    assert "query=Inception" in redacted


def test_tmdb_route_502_detail_does_not_echo_key(client, tmdb_key):
    real_client = httpx.AsyncClient

    def factory(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(lambda req: httpx.Response(401))
        return real_client(*args, **kwargs)

    with patch("services.tmdb_service.httpx.AsyncClient", factory):
        resp = client.get("/tmdb/search", params={"query": "Inception"})

    assert resp.status_code == 502
    assert SECRET not in resp.text
    assert "api_key=[REDACTED]" in resp.json()["detail"]
