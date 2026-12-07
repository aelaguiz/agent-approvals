"""Regression test: `approvals pictures` fetches journey & part pictures from v['media']
when v['files'] (Slack thread upload) has not finished yet (AP-5864 deputy wake race)."""
from argparse import Namespace
from pathlib import Path

from approvals import cli, store, slackapi


def test_cmd_pictures_falls_back_to_record_media_before_slack_upload(monkeypatch, tmp_path, capsys):
    rec = {
        "id": "AP-5864",
        "versions": [
            {
                "n": 1,
                "files": {},
                "media": {
                    "part:1": "abc123.png",
                    "journey:0:map": "def456.png",
                    "journey:0:0:today": "ghi789.png",
                    "journey:0:0:after": "jkl012.png",
                    "gallery:0:video": "vid999.mp4",
                },
            }
        ],
    }
    monkeypatch.setattr(store, "load", lambda rid: rec)
    fetched = []

    def fake_get_media(name):
        fetched.append(name)
        return b"PNG:" + name.encode()

    monkeypatch.setattr(store, "get_media", fake_get_media)

    cli.cmd_pictures(Namespace(id="AP-5864", dir=str(tmp_path)))

    out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(out_lines) == 4
    assert fetched == ["abc123.png", "def456.png", "ghi789.png", "jkl012.png"]
    assert (tmp_path / "part-1.png").read_bytes() == b"PNG:abc123.png"
    assert (tmp_path / "journey-0-map.png").read_bytes() == b"PNG:def456.png"
    assert (tmp_path / "journey-0-0-today.png").read_bytes() == b"PNG:ghi789.png"
    assert (tmp_path / "journey-0-0-after.png").read_bytes() == b"PNG:jkl012.png"


def test_cmd_pictures_skips_media_keys_already_in_slack_files(monkeypatch, tmp_path, capsys):
    rec = {
        "id": "AP-5864",
        "versions": [
            {
                "n": 2,
                "files": {
                    "part:1": {"id": "F111"},
                    "journey:0:map": {"id": "F222"},
                },
                "media": {
                    "part:1": "abc123.png",
                    "journey:0:map": "def456.png",
                    "journey:0:0:after": "jkl012.png",
                },
            }
        ],
    }
    monkeypatch.setattr(store, "load", lambda rid: rec)
    monkeypatch.setattr(
        slackapi,
        "download",
        lambda fid, folder, stem: Path(folder) / f"{stem}.png",
    )
    fetched = []
    monkeypatch.setattr(store, "get_media", lambda name: (fetched.append(name), b"PNG")[1])

    cli.cmd_pictures(Namespace(id="AP-5864", dir=str(tmp_path)))

    out_lines = [line.strip() for line in capsys.readouterr().out.splitlines() if line.strip()]
    assert len(out_lines) == 3
    assert fetched == ["jkl012.png"]
    assert (tmp_path / "journey-0-0-after.png").read_bytes() == b"PNG"
