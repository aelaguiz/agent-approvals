import io
import json
import urllib.error
from types import SimpleNamespace

import pytest

from approvals import cli, hub, reader, store


def test_guide_records_and_ignores_failures(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr(store, "corrections", lambda _: [])
    monkeypatch.setattr(cli.reach, "capture", lambda explicit=None: {"agent": "editor"})
    monkeypatch.setattr(store, "record_prep_run", lambda *args, **kw: calls.append((args, kw)) or True)
    cli.main(["guide", "budget"])
    expected = capsys.readouterr()
    assert calls == [(("guide", "budget", "editor"), {})]

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    for recording in (lambda *args, **kw: False, fail):
        monkeypatch.setattr(store, "record_prep_run", recording)
        cli.main(["guide", "budget"])
        assert capsys.readouterr() == expected
    monkeypatch.setattr(cli.reach, "capture", fail)
    assert cli._prep_seat() == ""


def test_read_records_each_typed_card_and_ignores_failures(tmp_path, monkeypatch, capsys):
    files = []
    for index, card in enumerate(({"type": "budget", "agent": "editor", "id": "AP-0001", "continues": "AP-0002"},
                                  {"type": "budget", "continues": "AP-0003"}, {"title": "Untyped"})):
        path = tmp_path / f"{index}.json"
        path.write_text(json.dumps(card))
        files.append(str(path))
    monkeypatch.setattr(cli.reach, "capture", lambda explicit=None: {"agent": explicit or "reviewer"})
    monkeypatch.setattr(store, "corrections", lambda _: [])
    monkeypatch.setattr(cli, "_found_citations", lambda card: [])
    monkeypatch.setattr(cli, "_suggest_names", lambda *args, **kw: None)
    monkeypatch.setattr(reader, "brief", lambda *args, **kw: "brief")
    monkeypatch.setattr(reader, "run", lambda *args: SimpleNamespace(returncode=0, stdout="read\n"))
    calls = []
    monkeypatch.setattr(store, "record_prep_run", lambda *args, **kw: calls.append((args, kw)) or True)
    cli.main(["read", *files])
    expected = capsys.readouterr()
    assert calls == [(("read", "budget", "editor"), {"card_id": "AP-0001"}),
                     (("read", "budget", "reviewer"), {"card_id": "AP-0003"})]

    def fail(*args, **kwargs):
        raise OSError("unavailable")

    for recording in (lambda *args, **kw: False, fail):
        monkeypatch.setattr(store, "record_prep_run", recording)
        cli.main(["read", *files])
        actual = capsys.readouterr()
        assert actual.out == expected.out
        assert actual.err.count("Hub did not confirm") == 2


@pytest.mark.parametrize("status", [200, 201])
def test_record_posts_with_timeout_and_optional_card_id(monkeypatch, status):
    rec = store.Record("http://example.invalid", "")
    calls = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def read(self):
            return b"{}"

    def request(request, timeout):
        calls.append((request.get_method(), request.full_url, json.loads(request.data), timeout))
        response = Response()
        response.status = status
        return response

    monkeypatch.setattr(store.urllib.request, "urlopen", request)
    assert rec.record_prep_run("read", "budget", "editor", card_id="AP-0001")
    assert rec.record_prep_run("guide", "budget", "editor")
    assert calls == [("POST", "http://example.invalid/api/pod/cards/prep-runs",
                      {"command": "read", "card_type": "budget", "seat": "editor", "card_id": "AP-0001"}, 2),
                     ("POST", "http://example.invalid/api/pod/cards/prep-runs",
                      {"command": "guide", "card_type": "budget", "seat": "editor"}, 2)]


@pytest.mark.parametrize("error", [urllib.error.URLError("down"),
                                   urllib.error.HTTPError("http://example.invalid", 500, "error", {}, io.BytesIO(b"error")),
                                   ValueError("bad response")])
def test_record_swallows_errors(monkeypatch, error):
    rec = store.Record("http://example.invalid", "")
    def fail(*args, **kwargs):
        raise error
    monkeypatch.setattr(store.urllib.request, "urlopen", fail)
    assert rec.record_prep_run("guide", "budget", "editor") is False


def test_routing_validates_and_swallows_errors(monkeypatch):
    calls = []
    target = SimpleNamespace(record_prep_run=lambda *args, **kw: calls.append((args, kw)) or True)
    monkeypatch.setattr(store, "hub_client", lambda: target)
    monkeypatch.setattr(store, "record", lambda: pytest.fail("hub should be used"))
    assert store.record_prep_run("read", "budget", "editor", "AP-0001")
    assert calls == [(("read", "budget", "editor"), {"card_id": "AP-0001"})]
    for args in (("bad", "budget", "editor"), ("read", "", "editor"), ("read", "budget", "")):
        assert store.record_prep_run(*args) is False
    monkeypatch.setattr(store, "hub_client", lambda: None)
    monkeypatch.setattr(store, "record", lambda: target)
    assert store.record_prep_run("guide", "budget", "editor")
    def down():
        raise OSError("unavailable")
    monkeypatch.setattr(store, "hub_client", down)
    assert store.record_prep_run("guide", "budget", "editor") is False


def test_hub_forwards_and_handles_missing_record(monkeypatch):
    srv = hub.serve(port=0)
    try:
        client = hub.Client.__new__(hub.Client)
        client.url, client.token = f"http://127.0.0.1:{srv.server_address[1]}", srv.token
        calls = []
        target = SimpleNamespace(record_prep_run=lambda *args, **kw: calls.append((args, kw)) or True)
        monkeypatch.setattr(store, "record", lambda: target)
        assert client.record_prep_run("read", "budget", "editor", "AP-0001")
        assert calls == [(("read", "budget", "editor"), {"card_id": "AP-0001"})]
        monkeypatch.setattr(store, "record", lambda: None)
        assert client.record_prep_run("guide", "budget", "editor") is False
        client.url = "http://127.0.0.1:9"
        assert client.record_prep_run("guide", "budget", "editor") is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_hub_client_uses_short_timeout(monkeypatch):
    client = hub.Client.__new__(hub.Client)
    calls = []
    monkeypatch.setattr(client, "call", lambda *args, **kw: calls.append((args, kw)) or (200, {"ok": True}))
    assert client.record_prep_run("guide", "budget", "editor")
    assert calls == [(("POST", "/prep-runs", {"command": "guide", "card_type": "budget", "seat": "editor"}),
                      {"answers": (201,), "timeout": 2})]
