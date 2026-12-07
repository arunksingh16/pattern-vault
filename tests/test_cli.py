import asyncio
import json
import socket

import pytest
import uvicorn
from fastapi import HTTPException
from fastapi.testclient import TestClient

from pattern_vault import cli
from pattern_vault.api.routes import mcp_monitor
from pattern_vault.store.db import get_connection, init_db, insert_pattern


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def test_version_flag_prints_package_version(capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(["--version"])

    assert exc.value.code == 0
    assert "0.2.1" in capsys.readouterr().out


def test_export_then_import_round_trips_through_the_cli(monkeypatch, tmp_path, capsys):
    source_db = tmp_path / "source.db"
    target_db = tmp_path / "target.db"
    export_file = tmp_path / "vault.json"

    monkeypatch.setenv("PATTERN_VAULT_DB", str(source_db))
    conn = get_connection(source_db)
    init_db(conn)
    insert_pattern(
        conn,
        name="Retry helper",
        summary="Retries transient failures with exponential backoff.",
        code_text="def retry():\n    pass\n",
        category="resilience",
        language="python",
        tags=["retry"],
    )
    conn.close()

    cli.main(["export", str(export_file)])
    export_out = capsys.readouterr().out
    assert "Exported 1 patterns" in export_out

    data = json.loads(export_file.read_text())
    assert data["format_version"] == 1
    assert data["patterns"][0]["name"] == "Retry helper"

    monkeypatch.setenv("PATTERN_VAULT_DB", str(target_db))
    cli.main(["import", str(export_file)])
    import_out = capsys.readouterr().out
    assert "1 imported" in import_out

    conn = get_connection(target_db)
    init_db(conn)
    row = conn.execute("SELECT name FROM patterns").fetchone()
    conn.close()
    assert row["name"] == "Retry helper"

    # Re-importing the same file is a no-op.
    cli.main(["import", str(export_file)])
    second_out = capsys.readouterr().out
    assert "0 imported, 1 already present" in second_out


def test_import_rejects_unknown_format_version(monkeypatch, tmp_path, capsys):
    db_path = tmp_path / "target.db"
    bad_file = tmp_path / "bad.json"
    bad_file.write_text(json.dumps({"format_version": 999, "patterns": [], "insights": []}))

    monkeypatch.setenv("PATTERN_VAULT_DB", str(db_path))

    with pytest.raises(SystemExit) as exc:
        cli.main(["import", str(bad_file)])

    assert exc.value.code == 1
    assert "format_version" in capsys.readouterr().err


def test_mcp_subcommand_runs_mcp_server(monkeypatch):
    # `serve` now means "start the UI"; the MCP server moved to `mcp`.
    calls = []
    monkeypatch.setattr(cli, "cmd_mcp", calls.append)

    cli.main(["mcp", "--transport", "http"])

    assert calls and calls[0].transport == "http"


def test_serve_exits_cleanly_when_port_busy(capsys):
    # The default port clashes with a running dev backend; the user needs a hint, not a traceback.
    with socket.socket() as busy:
        busy.bind(("127.0.0.1", 0))
        busy.listen()
        port = busy.getsockname()[1]

        with pytest.raises(SystemExit) as exc:
            cli.main(["serve", "--port", str(port)])

    err = capsys.readouterr().err
    assert exc.value.code == 1
    assert "already in use" in err and "--port" in err


def test_port_is_free_again_right_after_a_server_stops():
    # Restarting serve leaves the old connections in TIME_WAIT; uvicorn can bind
    # (SO_REUSEADDR), so the pre-check must not report the port as busy.
    listener = socket.socket()
    # Like uvicorn; on Linux, TIME_WAIT leftovers only allow a rebind if the old server set this too
    listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    listener.bind(("127.0.0.1", 0))
    listener.listen()
    port = listener.getsockname()[1]
    client = socket.create_connection(("127.0.0.1", port))
    accepted, _ = listener.accept()
    accepted.close()  # server closes first, so its side of the connection enters TIME_WAIT
    client.close()
    listener.close()

    assert cli.port_available("127.0.0.1", port)


def test_serve_warns_on_all_interfaces(monkeypatch, capsys):
    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.update(app=app, **kwargs))

    cli.main(["serve", "--host", "0.0.0.0", "--port", str(_free_port())])

    assert "reachable from the network" in capsys.readouterr().out
    client = TestClient(started["app"], base_url="http://localhost")
    assert client.get("/api/health", headers={"Host": "10.0.0.5:8001"}).status_code == 200


def test_serve_prints_url_and_binds_loopback_by_default(monkeypatch, capsys):
    started = {}
    monkeypatch.setattr(uvicorn, "run", lambda app, **kwargs: started.update(app=app, **kwargs))
    port = _free_port()

    cli.main(["serve", "--port", str(port)])

    assert started["host"] == "127.0.0.1" and started["port"] == port
    assert f"http://localhost:{port}" in capsys.readouterr().out


def test_mcp_monitor_spawns_mcp_subcommand(monkeypatch):
    spawned = []

    async def fake_exec(*command, **_kwargs):
        spawned.append(command)
        raise OSError("not really starting")

    monkeypatch.setattr(mcp_monitor.asyncio, "create_subprocess_exec", fake_exec)

    with pytest.raises(HTTPException):
        asyncio.run(mcp_monitor.MCPServerMonitor().start())

    assert "mcp" in spawned[0] and "serve" not in spawned[0]
