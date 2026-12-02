"""Characterization tests for bodycontrol.sync (history offload) with a fake strap."""

import asyncio
import re
import sqlite3

from bodycontrol import frame as fr
from bodycontrol import sync, uuids
from bodycontrol.deep import ENABLE_SEQUENCE, flag_frame
from tests.fakes import bad_crc, client_factory, console_frame, device, meta_frame, seal, write_cmd
from tests.test_records import make_v18

TOKEN = bytes(range(10, 18))
N3, N4 = uuids.WHOOP5_NOTIFY[0], uuids.WHOOP5_NOTIFY[1]


def v18_frame(record_index=4242, hr=58):
    return seal(make_v18(record_index=record_index, hr=hr))


def other_hist(version):
    raw = bytearray(40)
    raw[8], raw[9] = fr.PacketType.HISTORICAL_DATA, version
    return seal(raw)


def strap(chunks=1, complete=True):
    """on_write hook: answer SEND_HISTORICAL_DATA and each ack like a strap with `chunks` chunks."""
    state = {"sent": 0}

    def on_write(c, uuid, data):
        cmd = write_cmd(data)
        if cmd == fr.Command.SEND_HISTORICAL_DATA or cmd == fr.Command.HISTORICAL_DATA_RESULT:
            if state["sent"] < chunks:
                i = state["sent"]
                state["sent"] += 1
                if i == 0:
                    c.notify(N3, v18_frame(), chunk=20)  # split across notifications
                    c.notify(N3, other_hist(26) + other_hist(26))  # two frames in one notification
                    c.notify(N4, bad_crc(v18_frame(record_index=1)))
                    c.notify(N4, console_frame("\x01batt ok\x7f"))
                    c.notify(N4, console_frame("\x01\x02"))  # nothing printable: no line
                    c.notify(N4, meta_frame(fr.MetaType.HISTORY_START))
                c.notify(N3, meta_frame(fr.MetaType.HISTORY_END, TOKEN, type_=fr.PacketType.PUFFIN_METADATA))
            elif complete:
                c.notify(N3, meta_frame(fr.MetaType.HISTORY_COMPLETE))

    return on_write


def _run(monkeypatch, db, *, dev=device("WHOOP 4C0", "AA"), **kw):
    sync_kw = {k: kw.pop(k) for k in ("idle_s", "max_min", "deep") if k in kw}
    make, created = client_factory(**kw)
    monkeypatch.setattr(sync, "BleakClient", make)
    calls = []

    async def fake_find(timeout, address):
        calls.append((timeout, address))
        return dev

    monkeypatch.setattr(sync, "find_whoop", fake_find)
    rc = asyncio.run(sync.run_sync(db, "ADDR", **sync_kw))
    return rc, created, calls


def test_sync_full_drain(tmp_path, monkeypatch, capsys, fast_asyncio):
    db = str(tmp_path / "s.sqlite")
    rc, (c,), calls = _run(monkeypatch, db, on_write=strap())
    assert rc == 0 and calls == [(12.0, "ADDR")]
    w = c.cmd_writes
    # HELLO (bond), HELLO again, 16 flags with seq 100.., SEND_HISTORICAL_DATA seq 10, ack seq 11
    assert w[0] == w[1] == fr.CLIENT_HELLO
    assert w[2:18] == [flag_frame(n, v, 100 + i) for i, (n, v) in enumerate(ENABLE_SEQUENCE)]
    assert w[18] == fr.build_command(fr.Command.SEND_HISTORICAL_DATA, seq=10, payload=b"\x00")
    assert w[19] == fr.build_history_ack(TOKEN, seq=11)
    assert len(w) == 20
    assert all(resp for _, _, resp in c.writes)
    assert list(c.handlers) == list(uuids.WHOOP5_NOTIFY)

    conn = sqlite3.connect(db)
    assert conn.execute("SELECT device_name, device_addr FROM session").fetchall() == [("WHOOP 4C0", "AA")]
    assert conn.execute("SELECT record_index, hr FROM hist18").fetchall() == [(4242, 58)]
    assert sorted(conn.execute("SELECT version, n FROM hist_count")) == [(18, 1), (26, 2)]
    # every parsed frame is stored, the bad-CRC one too; char = the 4 hex digits of the notify UUID
    rows = conn.execute("SELECT char, type, crc_ok FROM frame ORDER BY id").fetchall()
    assert rows == [(3, 47, 1), (3, 47, 1), (3, 47, 1), (4, 47, 0), (4, 50, 1), (4, 50, 1), (4, 49, 1), (3, 56, 1), (3, 49, 1)]

    out = capsys.readouterr().out
    assert "   strap: batt ok\n" in out
    assert out.count("strap:") == 1
    assert re.search(r"\] connected to 'WHOOP 4C0'; session 1\n", out)
    assert "] wrote 16 deep-stream flags\n" in out
    assert "] history requested\n" in out
    assert out.rstrip().endswith(
        "done. frames 9 (bad crc 1), history records 3, decoded v18 1, chunks acked 1, versions {18: 1, 26: 2}"
    )


def test_sync_no_deep_skips_flags(tmp_path, monkeypatch, capsys, fast_asyncio):
    rc, (c,), _ = _run(monkeypatch, str(tmp_path / "s.sqlite"), on_write=strap(), deep=False)
    assert rc == 0
    assert [write_cmd(w) for w in c.cmd_writes] == [145, 145, 22, 23]
    assert "deep-stream flags" not in capsys.readouterr().out


def test_sync_progress_line_every_10_chunks_and_ack_seq_counts_up(tmp_path, monkeypatch, capsys, fast_asyncio):
    rc, (c,), _ = _run(monkeypatch, str(tmp_path / "s.sqlite"), on_write=strap(chunks=12), deep=False)
    acks = [fr.parse_frame(w) for w in c.cmd_writes if write_cmd(w) == 23]
    assert [a.seq for a in acks] == list(range(11, 23))
    out = capsys.readouterr().out
    assert re.search(r"\] chunks 10  records 3  decoded 1\n", out)
    assert "chunks acked 12" in out


def test_sync_not_found(tmp_path, monkeypatch, capsys):
    db = tmp_path / "s.sqlite"
    rc, created, _ = _run(monkeypatch, str(db), dev=None)
    assert rc == 1 and created == []
    assert capsys.readouterr().out.rstrip().endswith("] strap not found")
    assert db.exists()  # the Store is opened before the scan


def test_sync_idle_stop(tmp_path, monkeypatch, capsys, fast_asyncio):
    rc, (c,), _ = _run(monkeypatch, str(tmp_path / "s.sqlite"), on_write=lambda *a: None, idle_s=-1.0, deep=False)
    assert rc == 0
    out = capsys.readouterr().out
    assert "] idle -1s, stopping\n" in out
    assert "frames 0 (bad crc 0)" in out


def test_sync_time_limit_stop(tmp_path, monkeypatch, capsys, fast_asyncio):
    rc, _, _ = _run(monkeypatch, str(tmp_path / "s.sqlite"), on_write=lambda *a: None, idle_s=1e9, max_min=-1.0, deep=False)
    assert rc == 0
    assert "] time limit reached, stopping\n" in capsys.readouterr().out


def test_sync_commits_before_each_ack(tmp_path, monkeypatch, fast_asyncio):
    """The hist18 row is on disk when the ack is written."""
    db = str(tmp_path / "s.sqlite")
    seen = {}
    inner = strap()

    def on_write(c, uuid, data):
        if write_cmd(data) == fr.Command.HISTORICAL_DATA_RESULT:
            seen["rows"] = sqlite3.connect(db).execute("SELECT COUNT(*) FROM hist18").fetchone()[0]
        inner(c, uuid, data)

    _run(monkeypatch, db, on_write=on_write, deep=False)
    assert seen["rows"] == 1
