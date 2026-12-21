"""Tests for bounded pre-connect retries in store.Record.call() (B-117)."""
import io
import json
import socket
import urllib.error
import urllib.request

import pytest

from approvals import store


class _FakeResp:
    def __init__(self, status=200, payload=None):
        self.status = status
        self._body = json.dumps(payload or {"ok": True}).encode()

    def read(self):
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def test_record_call_retries_preconnect_dns_and_refused_then_succeeds(monkeypatch):
    rec = store.Record("http://web.process.example.internal:8477", "tok")
    attempts = []
    slept = []
    outcomes = [
        urllib.error.URLError(socket.gaierror(-5, "No address associated with hostname")),
        urllib.error.URLError(ConnectionRefusedError(111, "Connection refused")),
        _FakeResp(200, {"record": {"id": "CJ-1588"}}),
    ]

    def fake_urlopen(req, timeout=None):
        attempts.append((req.get_method(), req.full_url))
        item = outcomes.pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    monkeypatch.setattr(store.time, "sleep", slept.append)

    status, body = rec.call("POST", "/api/pod/cards/CJ-1588", {"x": 1})
    assert status == 200
    assert body == {"record": {"id": "CJ-1588"}}
    assert len(attempts) == 3
    assert slept == [store.RECORD_CONNECT_DELAYS[0], store.RECORD_CONNECT_DELAYS[1]]


def test_record_call_does_not_retry_non_preconnect_or_http_errors(monkeypatch):
    rec = store.Record("http://web.process.example.internal:8477", "tok")
    slept = []
    monkeypatch.setattr(store.time, "sleep", slept.append)

    calls = 0

    def fake_reset(req, timeout=None):
        nonlocal calls
        calls += 1
        raise urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer"))

    monkeypatch.setattr(urllib.request, "urlopen", fake_reset)
    with pytest.raises(store.StoreError, match="isn't answering"):
        rec.call("POST", "/api/pod/cards/CJ-1588", {"x": 1})
    assert calls == 1
    assert slept == []


def test_record_call_raises_after_exhausting_preconnect_retries(monkeypatch):
    rec = store.Record("http://web.process.example.internal:8477", "tok")
    slept = []
    monkeypatch.setattr(store.time, "sleep", slept.append)
    monkeypatch.setattr(
        urllib.request,
        "urlopen",
        lambda req, timeout=None: (_ for _ in ()).throw(
            urllib.error.URLError(socket.gaierror(-5, "No address associated with hostname"))
        ),
    )

    with pytest.raises(store.StoreError, match="isn't answering"):
        rec.call("GET", "/api/pod/cards")
    assert slept == list(store.RECORD_CONNECT_DELAYS)
    assert sum(store.RECORD_CONNECT_DELAYS) >= 150.0


def test_record_call_retries_reset_timeout_and_gateway_5xx_on_idempotent_press_paths(monkeypatch):
    import http.client

    rec = store.Record("http://web.process.example.internal:8477", "tok")
    slept = []
    monkeypatch.setattr(store.time, "sleep", slept.append)

    def _http_err(code, msg="Bad Gateway"):
        return urllib.error.HTTPError("http://web.process.example.internal:8477/api/pod/cards/CJ-1986", code, msg, {}, io.BytesIO(b"origin down"))

    for method, path, payload in [
        ("GET", "/api/pod/cards/CJ-1986", None),
        ("PUT", "/api/pod/cards/CJ-1986", {"record": {"id": "CJ-1986"}, "rev": 1}),
        ("POST", "/api/pod/cards/answers", {"card": "CJ-1986", "key": "k1", "what": "approve"}),
        ("POST", "/api/pod/cards/read", {"ids": ["CJ-1986"]}),
    ]:
        slept.clear()
        outcomes = [
            urllib.error.URLError(ConnectionResetError(104, "Connection reset by peer")),
            http.client.RemoteDisconnected("Remote end closed connection without response"),
            TimeoutError("timed out"),
            _http_err(502),
            _http_err(530, "Origin Unreachable"),
            _FakeResp(200, {"ok": True}),
        ]

        def fake_urlopen(req, timeout=None):
            item = outcomes.pop(0)
            if isinstance(item, Exception):
                raise item
            return item

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        status, body = rec.call(method, path, payload)
        assert status == 200
        assert body == {"ok": True}
        assert len(slept) == 5


@pytest.mark.parametrize("media", [[], [{"address": "same.png"}]])
def test_revision_put_leaves_ambiguous_outcome_for_readback(monkeypatch, media):
    calls = []

    def unavailable(req, timeout=None):
        calls.append(req)
        raise urllib.error.HTTPError(req.full_url, 503, "busy", {}, io.BytesIO(b"busy"))

    monkeypatch.setattr(urllib.request, "urlopen", unavailable)
    monkeypatch.setattr(store.time, "sleep", lambda _: pytest.fail("unexpected retry"))
    record = store.Record("http://localhost", "unused")
    with pytest.raises(store.StoreError, match="503"):
        record.call("PUT", "/api/pod/cards/TEST-1", {
            "record": {"versions": [{}, {"revision_post": {"key": "test", "done": False}}]},
            "rev": 1, "media": media})
    assert len(calls) == 1
