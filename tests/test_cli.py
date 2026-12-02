"""Characterization tests for bodycontrol.cli. BLE is faked; every database is under tmp_path."""

import argparse
import asyncio
import re
import sqlite3
from types import SimpleNamespace

import bleak
import pytest

from bodycontrol import cli, uuids
from bodycontrol.ble import Found
from tests.fakes import FakeBleakClient, client_factory, device

TS = r"\[\d\d:\d\d:\d\d\] "


# ------------------------------------------------------------ argparse wiring

CMDS = ["scan", "live", "probe", "sync", "push", "archive", "enable", "imu", "daemon", "night", "zones"]


@pytest.fixture
def captured(monkeypatch):
    """Replace every cmd_* handler with a recorder; main() looks them up when it builds the parser."""
    got = {}
    for name in CMDS:
        async def rec(args, _n=name):
            got["cmd"], got["args"] = _n, args
            return 7
        monkeypatch.setattr(cli, f"cmd_{name}", rec)
    monkeypatch.delenv("BODYCONTROL_PUSH_HOST", raising=False)
    monkeypatch.delenv("BODYCONTROL_REMOTE_DIR", raising=False)
    return got


def _ns(got):
    d = vars(got["args"]).copy()
    d.pop("fn")
    return d


@pytest.mark.parametrize(
    "argv, cmd, expected",
    [
        (["scan"], "scan", {"cmd": "scan", "timeout": 10.0, "all": False}),
        (["scan", "--all", "--timeout", "3"], "scan", {"cmd": "scan", "timeout": 3.0, "all": True}),
        (["live"], "live", {"cmd": "live", "address": None, "db": cli.DEFAULT_DB, "minutes": 0, "window": 60.0, "timeout": 10.0}),
        (["probe", "--address", "X", "--listen", "2"], "probe", {"cmd": "probe", "address": "X", "listen": 2.0}),
        (["sync"], "sync", {"cmd": "sync", "address": None, "db": cli.DEFAULT_DB, "idle": 30.0, "max_minutes": 30.0, "no_deep": False}),
        (["sync", "--no-deep", "--max-minutes", "1"], "sync", {"cmd": "sync", "address": None, "db": cli.DEFAULT_DB, "idle": 30.0, "max_minutes": 1.0, "no_deep": True}),
        (["push"], "push", {"cmd": "push", "db": cli.DEFAULT_DB, "host": None, "remote_dir": "body-control", "origin": "mac"}),
        (["archive"], "archive", {"cmd": "archive", "db": cli.DEFAULT_DB, "origin": "mac", "bucket": None, "profile": None, "keep_days": 0.0}),
        (["enable-deep"], "enable", {"cmd": "enable-deep", "address": None}),
        (["imu", "--stop"], "imu", {"cmd": "imu", "address": None, "db": cli.DEFAULT_DB, "minutes": 5.0, "stop": True}),
        (["daemon"], "daemon", {"cmd": "daemon", "address": None, "db": cli.DEFAULT_DB, "drain_every": 15.0, "battery_every": 15.0, "imu": False}),
        (["night"], "night", {"cmd": "night", "db": cli.DEFAULT_DB, "days": 30, "json": False}),
        (["zones", "--max-hr", "190"], "zones", {"cmd": "zones", "max_hr": 190, "db": cli.DEFAULT_DB, "days": 14, "json": False}),
    ],
)
def test_subcommand_maps_to_handler_with_defaults(captured, argv, cmd, expected):
    assert cli.main(argv) == 7
    assert captured["cmd"] == cmd
    assert _ns(captured) == expected


def test_push_host_and_remote_dir_come_from_env(captured, monkeypatch):
    monkeypatch.setenv("BODYCONTROL_PUSH_HOST", "me@srv")
    monkeypatch.setenv("BODYCONTROL_REMOTE_DIR", "/opt/bc")
    cli.main(["push"])
    assert captured["args"].host == "me@srv" and captured["args"].remote_dir == "/opt/bc"


def test_default_db_path():
    assert cli.DEFAULT_DB.endswith("/Library/Application Support/bodycontrol/bodycontrol.sqlite")


@pytest.mark.parametrize("argv", [[], ["zones"], ["nope"], ["scan", "--timeout", "x"]])
def test_usage_errors_exit_2(captured, argv, capsys):
    with pytest.raises(SystemExit) as e:
        cli.main(argv)
    assert e.value.code == 2
    assert "usage: bodycontrol" in capsys.readouterr().err


def test_keyboard_interrupt_returns_130(monkeypatch):
    async def boom(args):
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "cmd_night", boom)
    assert cli.main(["night"]) == 130


# ------------------------------------------------------------ thin handlers


def test_cmd_push_without_host_exits_with_message():
    with pytest.raises(SystemExit) as e:
        asyncio.run(cli.cmd_push(argparse.Namespace(host=None, db="x", remote_dir="d", origin="o")))
    assert e.value.code == "push: give --host user@server or set BODYCONTROL_PUSH_HOST"


def test_cmd_push_calls_run_push(monkeypatch):
    from bodycontrol import push

    calls = []
    monkeypatch.setattr(push, "run_push", lambda *a: calls.append(a) or 0)
    assert asyncio.run(cli.cmd_push(argparse.Namespace(host="h", db="x", remote_dir="d", origin="o"))) == 0
    assert calls == [("x", "h", "d", "o")]


def test_cmd_archive_without_bucket_exits(monkeypatch):
    from bodycontrol import archive

    monkeypatch.setattr(archive, "DEFAULT_BUCKET", None)
    with pytest.raises(SystemExit) as e:
        asyncio.run(cli.cmd_archive(argparse.Namespace(bucket=None, db="x", origin="o", profile=None, keep_days=0)))
    assert e.value.code == "archive: give --bucket or set BODYCONTROL_BUCKET"


def test_cmd_archive_defaults_bucket_and_profile(monkeypatch):
    from bodycontrol import archive

    calls = []
    monkeypatch.setattr(archive, "DEFAULT_BUCKET", "envbucket")
    monkeypatch.setattr(archive, "DEFAULT_PROFILE", "envprof")
    monkeypatch.setattr(archive, "run_archive", lambda *a: calls.append(a) or 0)
    ns = argparse.Namespace(bucket=None, db="x", origin="o", profile=None, keep_days=2.0)
    assert asyncio.run(cli.cmd_archive(ns)) == 0
    ns = argparse.Namespace(bucket="b", db="x", origin="o", profile="p", keep_days=0.0)
    asyncio.run(cli.cmd_archive(ns))
    assert calls == [("x", "o", "envbucket", "envprof", 2.0), ("x", "o", "b", "p", 0.0)]


def test_async_handlers_forward_arguments(monkeypatch):
    from bodycontrol import daemon, deep, imu, night, probe, sync, zones

    calls = []

    def rec(name, ret):
        async def f(*a, **kw):
            calls.append((name, a, kw))
            return ret
        return f

    monkeypatch.setattr(probe, "run_probe", rec("probe", 1))
    monkeypatch.setattr(sync, "run_sync", rec("sync", 2))
    monkeypatch.setattr(deep, "run_enable", rec("enable", 3))
    monkeypatch.setattr(imu, "run_imu", rec("imu", 4))
    monkeypatch.setattr(daemon, "run_daemon", rec("daemon", 5))
    monkeypatch.setattr(night, "run_night", lambda *a: calls.append(("night", a, {})) or 6)
    monkeypatch.setattr(zones, "run_zones", lambda *a: calls.append(("zones", a, {})) or 8)
    N = argparse.Namespace
    r = [
        asyncio.run(cli.cmd_probe(N(address="A", listen=2.0))),
        asyncio.run(cli.cmd_sync(N(db="d", address="A", idle=1.0, max_minutes=2.0, no_deep=True))),
        asyncio.run(cli.cmd_enable(N(address="A"))),
        asyncio.run(cli.cmd_imu(N(db="d", address=None, minutes=1.0, stop=True))),
        asyncio.run(cli.cmd_daemon(N(db="d", address=None, drain_every=1.0, battery_every=2.0, imu=True))),
        asyncio.run(cli.cmd_night(N(db="d", days=3, json=True))),
        asyncio.run(cli.cmd_zones(N(db="d", max_hr=190, days=3, json=False))),
    ]
    assert r == [1, 2, 3, 4, 5, 6, 8]
    assert calls == [
        ("probe", ("A", 2.0), {}),
        ("sync", ("d", "A", 1.0, 2.0), {"deep": False}),
        ("enable", ("A",), {}),
        ("imu", ("d", None, 1.0), {"stop_only": True}),
        ("daemon", ("d", None, 1.0, 2.0), {"imu": True}),
        ("night", ("d", 3, True), {}),
        ("zones", ("d", 190, 3, False), {}),
    ]


# ------------------------------------------------------------ scan


def _adv(svc, rssi, local=None, mfr=None):
    return SimpleNamespace(service_uuids=svc, rssi=rssi, local_name=local, manufacturer_data=mfr or {})


def test_scan_prints_found_straps(monkeypatch, capsys):
    found = [
        Found(device("WHOOP 4C0", "ADDR-1"), _adv([uuids.WHOOP5_SERVICE, uuids.HEART_RATE_SERVICE], -55), "whoop5"),
        Found(device(None, "ADDR-2"), _adv(None, -80, local="whoop"), "name-only"),
    ]

    async def fake_scan(timeout):
        assert timeout == 4.0
        return found

    monkeypatch.setattr(cli, "scan", fake_scan)
    assert asyncio.run(cli.cmd_scan(argparse.Namespace(timeout=4.0, all=False))) == 0
    lines = capsys.readouterr().out.splitlines()
    assert re.fullmatch(TS + "scanning 4s ...", lines[0])
    assert lines[1] == "whoop5    rssi  -55  'WHOOP 4C0'              ADDR-1  services [fd4b0001, 0000180d]"
    assert lines[2] == "name-only rssi  -80  'whoop'                  ADDR-2  services []"


def test_scan_nothing_found_returns_1(monkeypatch, capsys):
    async def fake_scan(timeout):
        return []

    monkeypatch.setattr(cli, "scan", fake_scan)
    assert asyncio.run(cli.cmd_scan(argparse.Namespace(timeout=10.0, all=False))) == 1
    out = capsys.readouterr().out
    assert "no WHOOP seen. Quit the WHOOP app on the phone, keep the strap on the wrist, retry." in out
    assert "use `bodycontrol scan --all` to list every device in range." in out


def test_scan_all_lists_every_device_sorted(monkeypatch, capsys):
    seen = {
        "a": (device("Polar", "P"), _adv([uuids.HEART_RATE_SERVICE], -70, mfr={0x006B: b""})),
        "b": (device(None, "Q"), _adv(None, -40)),
        "c": (device(None, "R"), _adv([], -90, local="tv")),
    }

    async def discover(timeout=5.0, return_adv=False, **kw):
        assert return_adv is True
        return seen

    monkeypatch.setattr(bleak.BleakScanner, "discover", discover)
    assert asyncio.run(cli.cmd_scan(argparse.Namespace(timeout=2.0, all=True))) == 0
    lines = capsys.readouterr().out.splitlines()
    assert lines[1] == "rssi  -40  '?'                          Q  services [] mfr []"
    assert lines[2] == "rssi  -70  'Polar'                      P  services [0000180d] mfr [006b]"
    assert lines[3] == "rssi  -90  'tv'                         R  services [] mfr []"
    assert re.fullmatch(TS + "3 devices", lines[4])


# ------------------------------------------------------------ live


def hr_packet(flags, hr, rr_raw=()):
    b = bytes([flags]) + (hr.to_bytes(2, "little") if flags & 0x01 else bytes([hr]))
    return b + b"".join(r.to_bytes(2, "little") for r in rr_raw)


PACKETS = [
    hr_packet(0x16, 62, (1024, 1004)),  # contact on; RR 1000 ms, 980 ms: both accepted
    hr_packet(0x16, 63, (256, 1536)),  # RR 250 ms (out of range), 1500 ms (jump > 20 %): both rejected
    hr_packet(0x04, 64),  # contact supported, not detected; no RR
    hr_packet(0x00, 65),  # contact not supported
    b"\x16",  # too short: ignored
]

READS = {
    uuids.SERIAL_NUMBER: b"5AG123\x00\x00",
    uuids.HARDWARE_REVISION: b" WG50 ",
    uuids.FIRMWARE_REVISION: RuntimeError("no fw"),
    uuids.BATTERY_LEVEL: b"\x57",
}


def _deliver_then_disconnect(client, uuid, cb):
    assert uuid == uuids.HEART_RATE_MEASUREMENT
    for p in PACKETS:
        client.notify(uuid, p)
    client.disconnect()


def _live_args(db, **kw):
    d = dict(db=db, window=60.0, minutes=0, timeout=10.0, address=None)
    d.update(kw)
    return argparse.Namespace(**d)


def test_live_stores_hr_and_rr_and_prints_lines(tmp_path, monkeypatch, capsys, fast_asyncio):
    db = str(tmp_path / "live.sqlite")
    make, created = client_factory(reads=READS, on_start_notify=_deliver_then_disconnect)
    monkeypatch.setattr(cli, "BleakClient", make)
    finds = []

    async def fake_find(timeout, address):
        finds.append((timeout, address))
        if len(finds) == 1:
            return device(None, "ADDR-9")
        raise KeyboardInterrupt  # Ctrl-C while looking for the strap again

    monkeypatch.setattr(cli, "find_whoop", fake_find)
    ts = iter(range(5000, 6000, 100))
    monkeypatch.setattr(cli, "now_ms", lambda: next(ts))

    assert asyncio.run(cli.cmd_live(_live_args(db, timeout=3.0, address="ADDR-9"))) == 0
    assert finds == [(3.0, "ADDR-9"), (3.0, "ADDR-9")]
    (c,) = created
    assert c.timeout == 20.0 and c.exited
    assert c.stopped == []  # disconnected: stop_notify is skipped

    conn = sqlite3.connect(db)
    # dev.name is None -> the session is named "WHOOP"
    assert conn.execute("SELECT id, device_name, device_addr FROM session").fetchall() == [(1, "WHOOP", "ADDR-9")]
    assert conn.execute("SELECT session_id, ts_ms, percent FROM battery").fetchall() == [(1, 5000, 87)]
    assert conn.execute("SELECT session_id, ts_ms, hr, contact FROM hr_sample ORDER BY rowid").fetchall() == [
        (1, 5100, 62, 1), (1, 5200, 63, 1), (1, 5300, 64, 0), (1, 5400, 65, None),
    ]
    # every R-R of one packet gets the packet's timestamp
    assert conn.execute("SELECT session_id, ts_ms, rr_ms, accepted FROM rr_interval ORDER BY rowid").fetchall() == [
        (1, 5100, 1000, 1), (1, 5100, 980, 1), (1, 5200, 250, 0), (1, 5200, 1500, 0),
    ]

    lines = capsys.readouterr().out.splitlines()
    assert re.fullmatch(TS + "looking for the strap ...", lines[0])
    assert re.fullmatch(TS + r"connected to 'WHOOP' \(ADDR-9\); session 1", lines[1])
    assert re.fullmatch(TS + "serial 5AG123  hw WG50  fw None", lines[2])
    assert re.fullmatch(TS + "battery 87%", lines[3])
    # the fake delivers the packets inside start_notify, so the HR lines come before the subscribe line
    assert re.fullmatch(TS + r"subscribed to Heart Rate Measurement \(0x2A37\)\. Ctrl-C to stop\.", lines[8])
    assert all(re.fullmatch(r"\d\d:\d\d:\d\d", l[:8]) for l in lines[4:8])
    hr_lines = [l[8:] for l in lines[4:8]]
    assert hr_lines == [
        "  HR  62  RR 1000 980     RMSSD(60s)    n=2 on-wrist",
        "  HR  63  RR 250 1500     RMSSD(60s)    n=2 on-wrist",
        "  HR  64  RR -            RMSSD(60s)    n=2 OFF-WRIST",
        "  HR  65  RR -            RMSSD(60s)    n=2",
    ]
    assert re.fullmatch(TS + "strap disconnected", lines[-3])
    assert re.fullmatch(TS + "looking for the strap ...", lines[-2])
    assert re.fullmatch(TS + re.escape(f"saved to {db}. RR accepted 2, rejected 2."), lines[-1])


def test_live_subscribe_log_line(tmp_path, monkeypatch, capsys, fast_asyncio):
    # The subscribe line is printed after start_notify returns, so after the packets above.
    make, _ = client_factory(reads=READS, on_start_notify=_deliver_then_disconnect)
    monkeypatch.setattr(cli, "BleakClient", make)
    n = {"i": 0}

    async def fake_find(timeout, address):
        n["i"] += 1
        if n["i"] == 1:
            return device("WHOOP X", "A")
        raise KeyboardInterrupt

    monkeypatch.setattr(cli, "find_whoop", fake_find)
    asyncio.run(cli.cmd_live(_live_args(str(tmp_path / "x.sqlite"))))
    out = capsys.readouterr().out
    assert "subscribed to Heart Rate Measurement (0x2A37). Ctrl-C to stop." in out
    assert "connected to 'WHOOP X' (A); session 1" in out


def test_live_not_found_then_link_error_then_deadline(tmp_path, monkeypatch, capsys, fast_asyncio):
    db = str(tmp_path / "x.sqlite")
    make, created = client_factory(enter_error=OSError("adapter off"))
    monkeypatch.setattr(cli, "BleakClient", make)
    clock = {"t": 1000.0}
    monkeypatch.setattr(cli.time, "time", lambda: clock["t"])
    seq = iter([None, device("W", "A")])

    async def fake_find(timeout, address):
        d = next(seq)
        if d is not None:
            clock["t"] += 3600  # the deadline passes during the failed connect
        return d

    monkeypatch.setattr(cli, "find_whoop", fake_find)
    assert asyncio.run(cli.cmd_live(_live_args(db, minutes=1))) == 0
    out = capsys.readouterr().out
    assert "not found. Retry in 3s. Quit the WHOOP app on the phone." in out
    assert "link error: OSError: adapter off" in out
    assert out.count("looking for the strap") == 2
    assert f"saved to {db}. RR accepted 0, rejected 0." in out
    assert len(created) == 1


def test_live_deadline_already_passed_does_nothing(tmp_path, monkeypatch, capsys):
    async def fake_find(**kw):
        raise AssertionError("must not scan")

    monkeypatch.setattr(cli, "find_whoop", fake_find)
    monkeypatch.setattr(cli.time, "time", iter([1000.0, 2000.0, 2000.0]).__next__)
    db = str(tmp_path / "x.sqlite")
    assert asyncio.run(cli.cmd_live(_live_args(db, minutes=1))) == 0
    assert capsys.readouterr().out.endswith(f"saved to {db}. RR accepted 0, rejected 0.\n")


def test_stream_once_until_deadline_unsubscribes_and_shows_rmssd(tmp_path, monkeypatch, capsys):
    """No disconnect: the deadline ends the stream and stop_notify is sent. 10 accepted R-R give an RMSSD."""
    from bodycontrol.hrv import RollingHRV
    from bodycontrol.store import Store

    rr = [1024, 1044] * 5  # 1000 ms and 1020 ms alternate: RMSSD 20 ms (rounded values)

    def deliver(client, uuid, cb):
        client.notify(uuid, hr_packet(0x10, 61, rr))

    reads = {uuids.BATTERY_LEVEL: ValueError("x")}  # no DIS reads -> no serial line
    c = FakeBleakClient(device(None, "A"), reads=reads, on_start_notify=deliver)

    async def stop_fail(uuid):
        raise RuntimeError("gone")

    monkeypatch.setattr(cli, "BleakClient", lambda dev, disconnected_callback, timeout: c)
    st = Store(str(tmp_path / "x.sqlite"))
    hrv = RollingHRV(window_s=30)

    async def go():
        await cli._stream_once(device("WHOOP", "A"), st, hrv, asyncio.Event(), deadline=0.0)

    asyncio.run(go())
    assert c.stopped == [uuids.HEART_RATE_MEASUREMENT]
    out = capsys.readouterr().out
    assert "serial" not in out
    assert "battery read failed: ValueError" in out
    line = next(l for l in out.splitlines() if "  HR " in l)
    assert line[8:] == "  HR  61  RR 1000 1020 1000 1020 1000 1020 1000 1020 1000 1020 RMSSD(30s)  20.0 ms"
    assert "strap disconnected" not in out
    # stop_notify errors are swallowed
    c2 = FakeBleakClient(device(None, "A"), reads=reads)
    c2.stop_notify = stop_fail
    monkeypatch.setattr(cli, "BleakClient", lambda dev, disconnected_callback, timeout: c2)
    asyncio.run(go())
    st.close()


def test_read_text_strips_nul_and_spaces_and_hides_errors():
    c = FakeBleakClient(reads={"u": b"\x00 abc\xff \x00", "bad": RuntimeError()})
    assert asyncio.run(cli._read_text(c, "u")) == "abc\ufffd"
    assert asyncio.run(cli._read_text(c, "bad")) is None
    assert asyncio.run(cli._read_text(c, "missing")) is None
