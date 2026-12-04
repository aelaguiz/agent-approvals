"""Cloud hub behavior: env-var bind port, unauthenticated /healthz, and env-var tokens."""
import http.client
import json
import socket

import pytest

from approvals import cli, config, hub


def _free_port():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _write_config(data):
    config.CONFIG.write_text(json.dumps(data))


def _request(port, method, path, headers=None, body=None):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
    try:
        conn.request(method, path, body=body, headers=headers or {})
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, resp.getheader("Content-Type"), json.loads(raw)
    finally:
        conn.close()


def test_listen_port_precedence_and_portless_https_url(monkeypatch):
    _write_config({
        "hub": "cloud-hub",
        "hub_url": "https://approvals.cratejoy.com",
        "record_url": "https://dashboard.cratejoy.com",
    })

    # Portless HTTPS URL falls back to 8790 when no port env var is set.
    assert hub.listen_port() == 8790

    # PORT env var overrides the fallback.
    monkeypatch.setenv("PORT", "9123")
    assert hub.listen_port() == 9123

    # APPROVALS_HUB_PORT takes precedence over PORT.
    monkeypatch.setenv("APPROVALS_HUB_PORT", "9456")
    assert hub.listen_port() == 9456

    # Empty or whitespace values fall through to the next source.
    monkeypatch.setenv("APPROVALS_HUB_PORT", "   ")
    assert hub.listen_port() == 9123
    monkeypatch.setenv("PORT", "")
    assert hub.listen_port() == 8790


def test_listen_port_preserves_explicit_hub_url_port():
    _write_config({
        "hub": "studio",
        "hub_url": "http://100.96.80.106:8790",
    })
    assert hub.listen_port() == 8790

    _write_config({
        "hub": "studio",
        "hub_url": "http://127.0.0.1:9876",
    })
    assert hub.listen_port() == 9876


@pytest.mark.parametrize("mode", ["APPROVALS_HUB_PORT", "PORT", "default"])
def test_serve_binds_portless_https_hub_url(monkeypatch, mode):
    _write_config({
        "hub": "cloud-hub",
        "hub_url": "https://approvals.cratejoy.com",
        "record_url": "https://dashboard.cratejoy.com",
    })
    port = _free_port()
    if mode in ("APPROVALS_HUB_PORT", "PORT"):
        monkeypatch.setenv(mode, str(port))
    else:
        monkeypatch.setattr(hub, "DEFAULT_PORT", port)

    srv = hub.serve()
    try:
        assert srv.server_address[1] == port
        status, content_type, body = _request(port, "GET", "/healthz")
        assert status == 200
        assert content_type == "application/json"
        assert body == {"ok": True}
    finally:
        srv.shutdown()
        srv.server_close()


def test_healthz_is_unauthenticated_while_other_endpoints_require_bearer():
    srv = hub.serve(port=0)
    port = srv.server_address[1]
    try:
        # Unauthenticated GET /healthz succeeds with minimal JSON and zero secrets.
        status, content_type, body = _request(port, "GET", "/healthz")
        assert status == 200
        assert content_type == "application/json"
        assert body == {"ok": True}

        status, _, body = _request(port, "GET", "/healthz?probe=1")
        assert status == 200 and body == {"ok": True}

        # Non-GET /healthz still requires Bearer auth.
        status, _, _ = _request(port, "POST", "/healthz", body=b"{}")
        assert status == 401

        # All other endpoints remain strictly behind Bearer auth.
        protected = [
            ("GET", "/due?machine=laptop"),
            ("GET", "/records"),
            ("GET", "/who"),
            ("GET", "/health"),
            ("GET", "/history"),
            ("GET", "/names"),
            ("GET", "/corrections/money"),
            ("GET", "/reviewer"),
            ("GET", "/deputy"),
            ("GET", "/forks"),
            ("GET", "/inbox?session=s1"),
            ("POST", "/answers"),
        ]
        for method, path in protected:
            status, _, _ = _request(port, method, path)
            assert status == 401, f"{method} {path} should reject missing auth"
            status, _, _ = _request(port, method, path, headers={"Authorization": "Bearer wrong"})
            assert status == 401, f"{method} {path} should reject wrong Bearer token"

        # Valid Bearer auth still works on protected endpoints.
        auth = {"Authorization": f"Bearer {config.hub_token()}"}
        status, _, due = _request(port, "GET", "/due?machine=laptop", headers=auth)
        assert status == 200 and due == {"due": [], "strays": []}
        status, _, health = _request(port, "GET", "/health", headers=auth)
        assert status == 200 and health["id_prefix"] == "AP"
    finally:
        srv.shutdown()
        srv.server_close()


def test_env_var_tokens_satisfy_record_hub_without_token_files(monkeypatch, capsys):
    _write_config({
        "hub": "cloud-hub",
        "hub_url": "https://approvals.cratejoy.com",
        "record_url": "https://dashboard.cratejoy.com",
        "id_prefix": "CJ",
    })
    monkeypatch.setenv("APPROVALS_MACHINE", "cloud-hub")
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-cloud-token")
    monkeypatch.setenv("APPROVALS_RECORD_TOKEN", "rec-env-secret")

    assert config._required_tokens() == []
    assert config.missing() == []
    assert config._tokens()["id_prefix"] == "CJ"
    assert config.bot_token() == "xoxb-cloud-token"
    assert config.record_token() == "rec-env-secret"

    cli.main(["role"])
    assert capsys.readouterr().out.strip() == "hub"


def test_record_token_env_vars_and_file_fallback(tmp_path, monkeypatch):
    tok_file = tmp_path / "record.env"
    tok_file.write_text("APPROVALS_RECORD_TOKEN=rec-from-file\n")
    _write_config({
        "hub": "cloud-hub",
        "record_url": "https://dashboard.cratejoy.com",
        "record_token_file": str(tok_file),
    })

    # File-based loading is unchanged when env vars are unset.
    assert config.record_token() == "rec-from-file"

    # POD_DASHBOARD_HUB_TOKEN works without reading disk.
    monkeypatch.setenv("POD_DASHBOARD_HUB_TOKEN", "pd-hub-env")
    assert config.record_token() == "pd-hub-env"

    # APPROVALS_RECORD_TOKEN takes precedence over POD_DASHBOARD_HUB_TOKEN.
    monkeypatch.setenv("APPROVALS_RECORD_TOKEN", "approvals-rec-env")
    assert config.record_token() == "approvals-rec-env"

    # Whitespace-only env vars fall back to file / config / error.
    monkeypatch.setenv("APPROVALS_RECORD_TOKEN", "  ")
    monkeypatch.setenv("POD_DASHBOARD_HUB_TOKEN", "")
    assert config.record_token() == "rec-from-file"

    # No env vars and no file or raw token raises ConfigError.
    _write_config({"hub": "cloud-hub", "record_url": "https://dashboard.cratejoy.com"})
    with pytest.raises(config.ConfigError):
        config.record_token()


def test_file_based_bot_token_requirement_preserved_when_env_unset(tmp_path, monkeypatch):
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    monkeypatch.setenv("APPROVALS_MACHINE", "cloud-hub")
    _write_config({
        "hub": "cloud-hub",
        "record_url": "https://dashboard.cratejoy.com",
    })

    # Without SLACK_BOT_TOKEN and without bot_token_file, bot_token_file is still required.
    assert config._required_tokens() == ["bot_token_file"]
    assert "bot_token_file" in config.missing()
    with pytest.raises(config.ConfigError, match="bot_token_file"):
        config._tokens()
    with pytest.raises(config.ConfigError, match="bot_token_file"):
        config.bot_token()

    # Whitespace-only SLACK_BOT_TOKEN also does not satisfy bot_token_file.
    monkeypatch.setenv("SLACK_BOT_TOKEN", "   ")
    assert config._required_tokens() == ["bot_token_file"]
    with pytest.raises(config.ConfigError, match="bot_token_file"):
        config.bot_token()

    # Socket Mode hub (no record_url) with SLACK_BOT_TOKEN set still requires app_token_file.
    monkeypatch.setenv("SLACK_BOT_TOKEN", "xoxb-valid")
    _write_config({"hub": "cloud-hub", "channel": "CTEST", "approver": "U1"})
    assert config._required_tokens() == ["app_token_file"]
    assert "app_token_file" in config.missing()

    # With a bot_token_file on disk and env unset, file loading works as before.
    monkeypatch.delenv("SLACK_BOT_TOKEN", raising=False)
    bot_file = tmp_path / "slack.env"
    bot_file.write_text("SLACK_BOT_TOKEN=xoxb-from-disk\n")
    _write_config({
        "hub": "cloud-hub",
        "record_url": "https://dashboard.cratejoy.com",
        "bot_token_file": str(bot_file),
    })
    assert config._required_tokens() == ["bot_token_file"]
    assert config.missing() == []
    assert config.bot_token() == "xoxb-from-disk"
