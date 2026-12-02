"""Characterization tests for bodycontrol.push (ssh is mocked) and bodycontrol.ingest (in process)."""

import io
import json
import sqlite3
import subprocess

import pytest

from bodycontrol import ingest, push
from bodycontrol.store import Store


def _seed(db):
    st = Store(db)
    sid = st.start_session("WHOOP", "addr")
    st.add_hr(sid, 1000, 60, True)
    st.add_rr(sid, 1000, 980, True)
    st.add_battery(sid, 1000, 77)
    st.bump_hist_count(sid, 18)
    st.close()
    return sid


class FakeRun:
    def __init__(self, returncode=0, stdout="received 5, inserted 5, db /srv/x.sqlite\n", stderr=""):
        self.calls = []
        self.rc, self.out, self.err = returncode, stdout, stderr

    def __call__(self, cmd, **kw):
        self.calls.append((cmd, kw))
        return subprocess.CompletedProcess(cmd, self.rc, self.out, self.err)


def test_push_builds_ssh_command_and_json_lines(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "l.sqlite")
    _seed(db)
    run = FakeRun()
    monkeypatch.setattr(push.subprocess, "run", run)
    assert push.run_push(db, "me@host", "body-control", "mac") == 0
    (cmd, kw), = run.calls
    assert cmd == ["ssh", "-o", "BatchMode=yes", "me@host", "cd body-control && python3 -m bodycontrol.ingest"]
    assert kw["text"] is True and kw["capture_output"] is True
    assert kw["input"].endswith("\n")
    msgs = [json.loads(line) for line in kw["input"].splitlines()]
    # TABLES order, compact separators, origin on every line, rowid as _rid
    assert [m["table"] for m in msgs] == ["session", "hr_sample", "rr_interval", "battery", "hist_count"]
    assert all(m["origin"] == "mac" for m in msgs)
    assert msgs[1]["row"] == {"_rid": 1, "session_id": 1, "ts_ms": 1000, "hr": 60, "contact": 1}
    assert msgs[0]["row"]["_rid"] == msgs[0]["row"]["id"] == 1
    assert ", " not in kw["input"] and ": " not in kw["input"]
    out = capsys.readouterr().out
    assert out.startswith("pushed 5 rows in ") and out.rstrip().endswith("server: received 5, inserted 5, db /srv/x.sqlite")
    cur = dict(sqlite3.connect(db).execute("SELECT tbl, last_rowid FROM push_cursor"))
    assert cur == {"session": 1, "hr_sample": 1, "rr_interval": 1, "battery": 1}
    assert msgs[-1]["replace"] is True and "replace" not in msgs[0]
    snap = dict(sqlite3.connect(db).execute("SELECT tbl, sha FROM push_snapshot"))
    assert set(snap) == {"hist_count"} and len(snap["hist_count"]) == 64


def test_push_second_run_sends_only_new_rows(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "l.sqlite")
    sid = _seed(db)
    run = FakeRun()
    monkeypatch.setattr(push.subprocess, "run", run)
    push.run_push(db, "h", "d", "o")
    capsys.readouterr()
    assert push.run_push(db, "h", "d", "o") == 0
    assert capsys.readouterr().out == "nothing new to push\n"
    assert len(run.calls) == 1
    st = Store(db)
    st.add_hr(sid, 2000, 61, None)
    st.close()
    push.run_push(db, "h", "d", "o")
    msgs = [json.loads(line) for line in run.calls[-1][1]["input"].splitlines()]
    assert [(m["table"], m["row"]["_rid"], m["row"]["contact"]) for m in msgs] == [("hr_sample", 2, None)]


def test_push_resends_hist_count_when_it_changes_in_place(tmp_path, monkeypatch, capsys):
    # hist_count is updated in place (same rowid). A change must reach the server, and the
    # server must keep the newest n. No change: nothing is sent.
    db = str(tmp_path / "l.sqlite")
    server = str(tmp_path / "server.sqlite")
    sid = _seed(db)
    run = FakeRun()
    monkeypatch.setattr(push.subprocess, "run", run)
    monkeypatch.setattr(ingest, "DB", server)

    def deliver():
        monkeypatch.setattr("sys.stdin", io.StringIO(run.calls[-1][1]["input"]))
        ingest.main()

    push.run_push(db, "h", "d", "o")
    deliver()
    st = Store(db)
    st.bump_hist_count(sid, 18)
    st.close()
    capsys.readouterr()
    push.run_push(db, "h", "d", "o")
    msgs = [json.loads(line) for line in run.calls[-1][1]["input"].splitlines()]
    assert [(m["table"], m["row"]["n"], m["replace"]) for m in msgs] == [("hist_count", 2, True)]
    deliver()
    assert sqlite3.connect(server).execute("SELECT n FROM hist_count").fetchall() == [(2,)]
    capsys.readouterr()
    push.run_push(db, "h", "d", "o")
    assert capsys.readouterr().out == "nothing new to push\n"


def test_push_failure_keeps_cursor_and_prints_stderr_tail(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "l.sqlite")
    _seed(db)
    run = FakeRun(returncode=255, stderr="x" * 600 + "Permission denied\n")
    monkeypatch.setattr(push.subprocess, "run", run)
    assert push.run_push(db, "h", "d", "o") == 1
    out = capsys.readouterr().out
    assert out.startswith("push FAILED: ") and out.endswith("Permission denied\n")
    assert len(out) == len("push FAILED: ") + 500 + 1
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM push_cursor").fetchone() == (0,)


def test_push_on_empty_db_creates_schema(tmp_path, monkeypatch, capsys):
    db = str(tmp_path / "sub" / "new.sqlite")
    monkeypatch.setattr(push.subprocess, "run", FakeRun())
    assert push.run_push(db, "h", "d", "o") == 0
    assert capsys.readouterr().out == "nothing new to push\n"


def test_push_tables_constant():
    assert push.TABLES == ("session", "hr_sample", "rr_interval", "battery", "hist18", "hist_record")
    assert push.SNAPSHOT_TABLES == ("hist_count",)


# ---------------------------------------------------------------- ingest


def _ingest(monkeypatch, db, text):
    monkeypatch.setattr(ingest, "DB", str(db))
    monkeypatch.setattr(ingest.sys, "stdin", io.StringIO(text))
    return ingest.main()


def _line(table, row, origin="mac"):
    return json.dumps({"origin": origin, "table": table, "row": row})


def test_ingest_creates_table_drops_id_and_skips_blank_lines(tmp_path, monkeypatch, capsys):
    db = tmp_path / "srv" / "x.sqlite"
    text = "\n".join(
        [
            _line("session", {"_rid": 1, "id": 1, "started_ms": 5, "device_name": "W", "device_addr": "A"}),
            "   ",
            "",
            _line("hr_sample", {"_rid": 1, "session_id": 1, "ts_ms": 10, "hr": 60, "contact": None}),
        ]
    )
    assert _ingest(monkeypatch, db, text + "\n") == 0
    assert capsys.readouterr().out == f"received 2, inserted 2, db {db}\n"
    conn = sqlite3.connect(db)
    cols = [r[1] for r in conn.execute('PRAGMA table_info("session")')]
    assert cols == ["origin", "local_id", "device_addr", "device_name", "started_ms"]  # sorted, no id
    assert conn.execute("SELECT origin, local_id, hr, contact FROM hr_sample").fetchall() == [("mac", 1, 60, None)]
    assert conn.execute("PRAGMA journal_mode").fetchone() == ("wal",)


def test_ingest_same_local_id_other_origin_is_a_new_row(tmp_path, monkeypatch, capsys):
    db = tmp_path / "x.sqlite"
    row = {"_rid": 1, "session_id": 1, "ts_ms": 10, "hr": 60}
    text = _line("hr_sample", dict(row)) + "\n" + _line("hr_sample", dict(row), origin="pi") + "\n"
    _ingest(monkeypatch, db, text)
    assert "inserted 2" in capsys.readouterr().out
    _ingest(monkeypatch, db, text)
    assert "received 2, inserted 0" in capsys.readouterr().out


def test_ingest_adds_new_columns_to_existing_table(tmp_path, monkeypatch, capsys):
    db = tmp_path / "x.sqlite"
    _ingest(monkeypatch, db, _line("battery", {"_rid": 1, "percent": 50}) + "\n")
    _ingest(monkeypatch, db, _line("battery", {"_rid": 2, "percent": 49, "ts_ms": 7}) + "\n")
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT local_id, percent, ts_ms FROM battery ORDER BY local_id").fetchall() == [(1, 50, None), (2, 49, 7)]


def test_ingest_extra_column_later_in_same_run_fails(tmp_path, monkeypatch):
    # CHARACTERIZATION: current behavior, possibly a bug: columns are checked only for the first
    # row of each table per run (`known` cache, ingest.py:34), so a later row with a new column
    # raises and the whole run is rolled back.
    db = tmp_path / "x.sqlite"
    text = _line("battery", {"_rid": 1, "percent": 50}) + "\n" + _line("battery", {"_rid": 2, "percent": 49, "ts_ms": 7}) + "\n"
    with pytest.raises(sqlite3.OperationalError, match="ts_ms"):
        _ingest(monkeypatch, db, text)
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM battery").fetchone() == (0,)


def test_ingest_rejects_bad_table_name_and_rolls_back(tmp_path, monkeypatch, capsys):
    db = tmp_path / "x.sqlite"
    text = _line("battery", {"_rid": 1, "percent": 50}) + "\n" + _line("x; DROP", {"_rid": 1}) + "\n"
    with pytest.raises(ValueError, match=r"bad table 'x; DROP'"):
        _ingest(monkeypatch, db, text)
    conn = sqlite3.connect(db)
    # CREATE TABLE runs before the implicit BEGIN (autocommit), so the table stays; the rows roll back.
    assert conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall() == [("battery",)]
    assert conn.execute("SELECT COUNT(*) FROM battery").fetchone() == (0,)
    assert capsys.readouterr().out == ""


def test_ingest_missing_rid_raises_keyerror(tmp_path, monkeypatch):
    with pytest.raises(KeyError, match="_rid"):
        _ingest(monkeypatch, tmp_path / "x.sqlite", _line("battery", {"percent": 1}) + "\n")


def test_ingest_row_with_only_rid_is_a_sql_error(tmp_path, monkeypatch):
    # CHARACTERIZATION: a row with no data columns builds "..., , PRIMARY KEY" and fails.
    with pytest.raises(sqlite3.OperationalError):
        _ingest(monkeypatch, tmp_path / "x.sqlite", _line("empty", {"_rid": 1, "id": 1}) + "\n")


def test_ingest_empty_stdin(tmp_path, monkeypatch, capsys):
    db = tmp_path / "x.sqlite"
    assert _ingest(monkeypatch, db, "") == 0
    assert capsys.readouterr().out == f"received 0, inserted 0, db {db}\n"


def test_push_output_feeds_ingest(tmp_path, monkeypatch, capsys):
    """End to end in process: the lines push sends are the lines ingest accepts."""
    src = str(tmp_path / "l.sqlite")
    _seed(src)
    sent = {}

    def fake_run(cmd, input, **kw):
        sent["input"] = input
        return subprocess.CompletedProcess(cmd, 0, "ok", "")

    monkeypatch.setattr(push.subprocess, "run", fake_run)
    push.run_push(src, "h", "d", "mac")
    dst = tmp_path / "srv.sqlite"
    _ingest(monkeypatch, dst, sent["input"])
    assert "received 5, inserted 5" in capsys.readouterr().out
    conn = sqlite3.connect(dst)
    assert conn.execute("SELECT origin, local_id, rr_ms, accepted FROM rr_interval").fetchall() == [("mac", 1, 980, 1)]
    assert conn.execute("SELECT version, n FROM hist_count").fetchall() == [(18, 1)]
