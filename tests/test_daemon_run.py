"""Characterization tests for bodycontrol.daemon.run_daemon and Session I/O, with a fake strap and clock."""

import asyncio
import re
import signal
import sqlite3

from bodycontrol import daemon
from bodycontrol import frame as fr
from bodycontrol import uuids
from bodycontrol.deep import ENABLE_SEQUENCE, flag_frame
from tests.fakes import FakeClock, bad_crc, client_factory, device, meta_frame, seal, write_cmd
from tests.test_records import make_v18

TOKEN = bytes(range(20, 28))
N3 = uuids.WHOOP5_NOTIFY[0]


def imu_frame():
    raw = bytearray(1244)
    raw[8] = fr.PacketType.REALTIME_RAW_DATA
    return seal(raw)


def strap_on_write(extra=None):
    def on_write(c, uuid, data):
        cmd = write_cmd(data)
        if cmd == fr.Command.SEND_HISTORICAL_DATA and data[8] == fr.PacketType.COMMAND:
            c.notify(N3, seal(make_v18()))
            c.notify(N3, imu_frame())
            c.notify(N3, bad_crc(seal(make_v18(record_index=9))))
            c.notify(N3, meta_frame(fr.MetaType.HISTORY_END, TOKEN))
        elif cmd == fr.Command.HISTORICAL_DATA_RESULT:
            c.notify(N3, meta_frame(fr.MetaType.HISTORY_COMPLETE, type_=fr.PacketType.PUFFIN_METADATA))
        if extra:
            extra(c, cmd, data)

    return on_write


def _run(monkeypatch, db, reads, finds, *, on_write=None, clock=None, **kw):
    """finds: list of devices / None for successive find_whoop calls; after the list, stop the daemon."""
    clock = clock or FakeClock(step=0.0)
    monkeypatch.setattr(daemon, "time", clock)
    make, created = client_factory(reads={uuids.BATTERY_LEVEL: reads}, on_write=on_write or strap_on_write())
    monkeypatch.setattr(daemon, "BleakClient", make)
    stops, calls = [], []
    seq = list(finds)

    async def fake_find(timeout, address):
        calls.append((timeout, address))
        if seq:
            return seq.pop(0)
        for s in stops:
            s()
        return None

    monkeypatch.setattr(daemon, "find_whoop", fake_find)

    async def go():
        loop = asyncio.get_running_loop()
        sigs = []

        def cap(sig, cb):
            sigs.append(sig)
            stops.append(cb)

        monkeypatch.setattr(loop, "add_signal_handler", cap)
        rc = await daemon.run_daemon(db, "ADDR", **kw)
        return rc, sigs

    rc, sigs = asyncio.run(go())
    assert sigs == [signal.SIGTERM, signal.SIGINT]
    return rc, created, calls


def battery_reads(clock, values):
    """Successive battery reads; an Exception instance is raised; a (bytes, s) tuple also advances the clock s seconds."""
    it = iter(values)

    def read(c):
        v = next(it)
        if isinstance(v, tuple):
            clock.now += v[1]
            v = v[0]
        return v

    return read


def test_daemon_full_cycle_battery_failures_drop_link(tmp_path, monkeypatch, capsys, fast_asyncio):
    db = str(tmp_path / "d.sqlite")
    clock = FakeClock(step=0.0)
    reads = battery_reads(clock, [b"\x55", (b"\x54", 601), OSError("x"), OSError("y")])
    rc, (c,), calls = _run(monkeypatch, db, reads, [None, device("WHOOP 4C0", "AA")], clock=clock,
                           drain_every_min=0.0, battery_every_min=0.0, imu=True)
    assert rc == 0
    assert calls == [(15.0, "ADDR")] * 3
    assert c.timeout == 20.0 and c.exited
    w = c.cmd_writes
    assert w[0] == w[1] == fr.CLIENT_HELLO
    assert w[2:18] == [flag_frame(n, v, i + 1) for i, (n, v) in enumerate(ENABLE_SEQUENCE)]
    assert w[18] == fr.build_command(fr.Command.SEND_HISTORICAL_DATA, seq=17, payload=b"\x00")
    assert w[19] == fr.build_history_ack(TOKEN, seq=18)
    assert w[20] == fr.build_command(81, seq=19, payload=b"\x01")
    assert w[21] == fr.build_command(106, seq=20, payload=b"\x01\x01")
    # two more drains (flags + send + ack each), then the IMU stop pair
    assert [write_cmd(x) for x in w[22:]] == ([0x78] * 16 + [22, 23]) * 2 + [82, 106]
    assert w[-1] == fr.build_command(106, seq=58, payload=b"\x01\x00")

    conn = sqlite3.connect(db)
    assert conn.execute("SELECT percent FROM battery ORDER BY rowid").fetchall() == [(85,), (84,)]
    assert conn.execute("SELECT record_index FROM hist18").fetchall() == [(4242,)]
    assert conn.execute("SELECT session_id, version, n FROM hist_count").fetchall() == [(1, 18, 3)]
    assert conn.execute("SELECT COUNT(*), SUM(crc_ok) FROM frame").fetchone() == (15, 12)

    out = capsys.readouterr().out
    stamp = r"\[\d{4}-\d\d-\d\d \d\d:\d\d:\d\d\] "
    lines = out.splitlines()
    assert re.fullmatch(stamp + "daemon start: imu=on, drain every 0 min, battery every 0 min", lines[0])
    assert re.fullmatch(stamp + "connected, session 1, battery 85%", lines[1])
    assert re.fullmatch(stamp + "drain: 1 history records, 1 chunks acked, 0s, complete", lines[2])
    assert re.fullmatch(stamp + "IMU stream on", lines[3])
    assert [re.sub(stamp, "", l) for l in lines[4:]] == [
        "battery 84%",
        "drain: 1 history records, 1 chunks acked, 0s, complete",
        "battery None%",
        "drain: 1 history records, 1 chunks acked, 0s, complete",
        "frames 15, IMU buffers 3, history 3",
        "battery None%",
        "IMU stream off",
        "link error: ConnectionError: two battery reads failed; the link is dead",
        "daemon stopped",
    ]


def test_daemon_disconnect_skips_imu_stop_and_reconnects(tmp_path, monkeypatch, capsys, fast_asyncio):
    db = str(tmp_path / "d.sqlite")
    n = {"r": 0}

    def read(c):
        n["r"] += 1
        if n["r"] == 2:
            c.disconnect()
        return b"\x50"

    rc, (c,), calls = _run(monkeypatch, db, read, [device("W", "A")],
                           drain_every_min=60.0, battery_every_min=0.0, imu=True)
    assert rc == 0
    assert [write_cmd(x) for x in c.cmd_writes][-2:] == [81, 106]  # no stop pair after a disconnect
    out = capsys.readouterr().out
    assert "] daemon start: imu=on, drain every 60 min, battery every 0 min\n" in out
    assert "] strap disconnected; reconnecting when in range\n" in out
    assert "IMU stream off" not in out and "link error" not in out
    assert out.rstrip().endswith("] daemon stopped")


def test_daemon_imu_stop_failure_is_logged(tmp_path, monkeypatch, capsys, fast_asyncio):
    def extra(c, cmd, data):
        if cmd == 82:
            raise OSError("write failed")

    rc, _, _ = _run(monkeypatch, str(tmp_path / "d.sqlite"), battery_reads(FakeClock(), [b"\x50", OSError(), OSError()]),
                    [device("W", "A")], on_write=strap_on_write(extra), drain_every_min=60.0, battery_every_min=0.0, imu=True)
    assert rc == 0
    out = capsys.readouterr().out
    assert "] IMU stop failed: OSError: write failed\n" in out
    assert "] link error: ConnectionError: two battery reads failed; the link is dead\n" in out


def test_daemon_without_imu_sends_no_imu_commands(tmp_path, monkeypatch, capsys, fast_asyncio):
    rc, (c,), _ = _run(monkeypatch, str(tmp_path / "d.sqlite"), battery_reads(FakeClock(), [b"\x50", OSError(), OSError()]),
                       [device("W", "A")], drain_every_min=60.0, battery_every_min=0.0)
    cmds = [write_cmd(x) for x in c.cmd_writes]
    assert 81 not in cmds and 82 not in cmds and 106 not in cmds
    out = capsys.readouterr().out
    assert "imu=off, drain every 60 min, battery every 0 min" in out
    assert "IMU stream" not in out


def test_daemon_one_success_resets_battery_failure_count(tmp_path, monkeypatch, capsys, fast_asyncio):
    clock = FakeClock()
    reads = battery_reads(clock, [b"\x50", OSError(), b"\x4f", OSError(), OSError()])
    _run(monkeypatch, str(tmp_path / "d.sqlite"), reads, [device("W", "A")], clock=clock,
         drain_every_min=60.0, battery_every_min=0.0)
    out = capsys.readouterr().out
    assert [m for m in re.findall(r"\] battery (\S+)%", out)] == ["None", "79", "None", "None"]
    assert out.count("link error: ConnectionError") == 1


def test_daemon_session_open_failure_is_a_link_error(tmp_path, monkeypatch, capsys, fast_asyncio):
    def on_write(c, uuid, data):
        raise OSError("not bonded")

    _run(monkeypatch, str(tmp_path / "d.sqlite"), b"\x50", [device("W", "A")], on_write=on_write)
    assert "] link error: OSError: not bonded\n" in capsys.readouterr().out


# ------------------------------------------------------------ Session.on_notify details


class ListStore:
    def __init__(self):
        self.frames, self.hist, self.counts, self.batt, self.commits = [], [], [], [], 0

    def add_frame_blob(self, sid, ts, char, type_, crc_ok, raw):
        self.frames.append((sid, char, type_, crc_ok))

    def add_hist18(self, r):
        self.hist.append(r["record_index"])

    def bump_hist_count(self, sid, v):
        self.counts.append((sid, v))

    def add_battery(self, sid, ts, pct):
        self.batt.append(pct)

    def commit(self):
        self.commits += 1


def test_session_on_notify_counts_and_routes():
    async def go():
        st = ListStore()
        s = daemon.Session(None, st, 7)
        sender = type("S", (), {"uuid": uuids.WHOOP5_NOTIFY[3].upper()})()
        other = bytearray(make_v18())
        other[9] = 20  # history v20: counted, not decoded
        for raw in (seal(make_v18()), seal(other), imu_frame(), bad_crc(imu_frame()),
                    meta_frame(fr.MetaType.HISTORY_END, TOKEN), meta_frame(fr.MetaType.HISTORY_START),
                    meta_frame(fr.MetaType.HISTORY_COMPLETE)):
            s.on_notify(sender, bytearray(raw))
        s.on_notify("not-a-char", bytearray(b"\x00\x01"))  # junk with no frame: ignored
        await asyncio.sleep(0)
        return s, st

    s, st = asyncio.run(go())
    assert s.n == {"frames": 7, "imu": 1, "hist": 2, "decoded": 1, "chunks": 0}
    assert st.hist == [4242] and st.counts == [(7, 18), (7, 20)]
    assert {f[1] for f in st.frames} == {7}  # char from the upper-case UUID, lowered
    assert s.acks.get_nowait() == TOKEN and s.drain_done.is_set()
    assert s.last_hist > 0


def test_session_seq_wraps_at_256_and_battery_success():
    async def go():
        st = ListStore()

        class C:
            async def read_gatt_char(self, uuid):
                assert uuid == uuids.BATTERY_LEVEL
                return bytearray(b"\x64\x01")

        s = daemon.Session(C(), st, 1)
        s.seq = 254
        seqs = [s.next_seq() for _ in range(3)]
        return seqs, await s.battery(), st

    seqs, pct, st = asyncio.run(go())
    assert seqs == [255, 0, 1]
    assert pct == 100 and st.batt == [100] and st.commits == 1
    assert daemon.GATT_TIMEOUT_S == 30.0


def test_daemon_wait_tasks_do_not_pile_up_while_connected(tmp_path, monkeypatch, fast_asyncio):
    # The connected loop reuses one stop/gone waiter pair, so the live task count stays flat.
    counts = []

    def read(c):
        counts.append(len(asyncio.all_tasks()))
        return b"\x50" if len(counts) < 5 else OSError()

    _run(monkeypatch, str(tmp_path / "d.sqlite"), read, [device("W", "A")],
         drain_every_min=60.0, battery_every_min=0.0)
    steps = [b - a for a, b in zip(counts[1:], counts[2:])]
    assert steps == [0, 0, 0, 0]
