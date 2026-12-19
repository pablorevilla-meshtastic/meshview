"""/health and /api/config are public: they must not reveal server paths or infrastructure."""

import json

import pytest

from meshview.web_api import api


def write_status(path, data):
    path.write_text(json.dumps(data), encoding="utf-8")


def health_sections(monkeypatch, tmp_path):
    monkeypatch.setattr(
        api,
        "CONFIG",
        {
            "logging": {"db_cleanup_logfile": str(tmp_path / "dbcleanup.log")},
            "cleanup": {"enabled": "True", "backup_enabled": "True", "backup_dir": "/srv/x"},
        },
    )
    return api._get_cleanup_health(), api._get_backup_health()


def test_health_reports_status_without_paths(monkeypatch, tmp_path):
    write_status(tmp_path / "dbcleanup.status.json", {"status": "ok", "rows_deleted": {}})
    write_status(
        tmp_path / "dbbackup.status.json",
        {
            "status": "ok",
            "backup_dir": "/srv/x",
            "database_path": "/srv/meshview/packets.db",
            "backup_file": "/srv/x/packets_backup_20260604_090000.db.gz",
            "error": None,
        },
    )
    cleanup, backup = health_sections(monkeypatch, tmp_path)

    assert cleanup["status"] == "ok" and backup["status"] == "ok"
    assert backup["last_run"]["backup_file"] == "packets_backup_20260604_090000.db.gz"
    text = json.dumps([cleanup, backup])
    assert str(tmp_path) not in text and "/srv/" not in text


def test_health_errors_do_not_quote_paths(monkeypatch, tmp_path):
    (tmp_path / "dbcleanup.status.json").write_text("{not json", encoding="utf-8")
    write_status(
        tmp_path / "dbbackup.status.json",
        {"status": "error", "error": "No such file: /srv/meshview/packets.db"},
    )
    cleanup, backup = health_sections(monkeypatch, tmp_path)

    assert cleanup["status"] == "error" and backup["status"] == "error"
    text = json.dumps([cleanup, backup])
    assert str(tmp_path) not in text and "/srv/" not in text


@pytest.mark.asyncio
async def test_config_publishes_only_the_site(monkeypatch):
    monkeypatch.setattr(
        api,
        "CONFIG",
        {
            "site": {"title": "Mesh"},
            "mqtt": {"server": "broker.internal", "topics": '["msh/#"]', "password": "x"},
            "cleanup": {"enabled": "True"},
        },
    )
    response = await api.api_config(None)
    body = json.loads(response.text)

    assert list(body) == ["site"]
    assert "broker.internal" not in response.text
