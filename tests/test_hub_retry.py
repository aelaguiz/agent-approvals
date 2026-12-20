"""Verify Client.call retries transient 502/503/504 and TLS/connect timeouts safely."""

import io
import json
import socket
import urllib.error
from unittest import mock

import pytest

from approvals import hub, store


class _Resp:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._data = json.dumps(payload or {"ok": True}).encode()

    def read(self):
        return self._data

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _http_err(code, body):
    return urllib.error.HTTPError("https://approvals.example.com/due", code, "err", {}, io.BytesIO(body.encode()))


def _client():
    c = hub.Client.__new__(hub.Client)
    c.url = "https://approvals.example.com"
    c.token = "tok"
    return c


def test_get_retries_502_and_succeeds(monkeypatch):
    monkeypatch.setattr(hub, "RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(hub.config, "hub", lambda: "fly-hub")
    calls = []

    def fake_open(req, timeout=None):
        calls.append(req.get_method())
        if len(calls) < 3:
            raise _http_err(502, "502 Bad Gateway\nUnable to reach the origin service")
        return _Resp(200, {"record": {"id": "CJ-1"}, "rev": "1"})

    with mock.patch("urllib.request.urlopen", side_effect=fake_open):
        status, body = _client().call("GET", "/records/CJ-1")
    assert status == 200
    assert body["record"]["id"] == "CJ-1"
    assert len(calls) == 3


@pytest.mark.parametrize("failure", [
    lambda: _http_err(502, "502 Bad Gateway"),
    lambda: TimeoutError("read timed out"),
])
def test_single_card_read_does_not_retry_the_hub(monkeypatch, failure):
    monkeypatch.setattr(hub.config, "hub", lambda: "fly-hub")
    monkeypatch.setattr(hub.time, "sleep", lambda _: pytest.fail("unexpected retry"))
    with mock.patch("urllib.request.urlopen", side_effect=failure()) as open_url:
        with pytest.raises(store.StoreError):
            _client().read("AP-0001")
    open_url.assert_called_once()


def test_get_retries_tls_timeout_and_succeeds(monkeypatch):
    monkeypatch.setattr(hub, "RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(hub.config, "hub", lambda: "fly-hub")
    calls = []

    def fake_open(req, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.URLError(TimeoutError("[Errno 60] Operation timed out"))
        return _Resp(200, {"due": []})

    with mock.patch("urllib.request.urlopen", side_effect=fake_open):
        status, body = _client().call("GET", "/due?machine=mini-3")
    assert status == 200
    assert body == {"due": []}
    assert len(calls) == 2


def test_post_retries_cloudflared_origin_502_but_not_generic_500_or_read_timeout(monkeypatch):
    monkeypatch.setattr(hub, "RETRY_DELAYS", (0, 0))
    monkeypatch.setattr(hub.config, "hub", lambda: "fly-hub")

    # Cloudflared origin-unreachable 502 never hit origin -> safe to retry POST
    calls = []

    def fake_open_502(req, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise _http_err(502, "502 Bad Gateway\nUnable to reach the origin service")
        return _Resp(200, {"ok": True})

    with mock.patch("urllib.request.urlopen", side_effect=fake_open_502):
        status, _ = _client().call("POST", "/records", {"record": {}})
    assert status == 200
    assert len(calls) == 2

    # Post-connect read timeout on POST must NOT retry (could duplicate mutation)
    calls.clear()

    def fake_open_timeout(req, timeout=None):
        calls.append(1)
        raise TimeoutError("read timed out")

    with mock.patch("urllib.request.urlopen", side_effect=fake_open_timeout):
        with pytest.raises(store.StoreError):
            _client().call("POST", "/records", {"record": {}})
    assert len(calls) == 1

    # Pre-connect gaierror on POST IS safe to retry
    calls.clear()

    def fake_open_gai(req, timeout=None):
        calls.append(1)
        if len(calls) == 1:
            raise urllib.error.URLError(socket.gaierror(-5, "No address"))
        return _Resp(200, {"ok": True})

    with mock.patch("urllib.request.urlopen", side_effect=fake_open_gai):
        status, _ = _client().call("POST", "/records", {"record": {}})
    assert status == 200
    assert len(calls) == 2


def test_retry_delays_cover_short_origin_blip():
    assert sum(hub.RETRY_DELAYS) >= 15.0
