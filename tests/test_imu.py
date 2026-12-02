"""Characterization tests for bodycontrol.imu (live IMU capture) with a fake strap."""

import asyncio
import sqlite3
import struct

import pytest

from bodycontrol import frame as fr
from bodycontrol import imu, uuids
from tests.fakes import FakeClock, bad_crc, client_factory, device, seal, write_cmd

N5 = uuids.WHOOP5_NOTIFY[2]


def r21(az=4096, na=100, ng=100, unix=1760000000):
    raw = bytearray(imu.R21_LEN)
    raw[8], raw[9] = fr.PacketType.REALTIME_RAW_DATA, 0
    raw[15:19] = unix.to_bytes(4, "little")
    raw[24:26] = na.to_bytes(2, "little")
    raw[630:632] = ng.to_bytes(2, "little")
    struct.pack_into("<h", raw, 28, 0)
    struct.pack_into("<h", raw, 228, 0)
    struct.pack_into("<h", raw, 428, az)
    return seal(raw)


# ------------------------------------------------------------ decode_r21


def test_decode_r21_edges():
    assert imu.decode_r21(r21(na=0))["g0"] is None
    assert imu.decode_r21(r21(na=101)) is None
    assert imu.decode_r21(r21(ng=101)) is None
    assert imu.decode_r21(r21(na=100, ng=100))["unix"] == 1760000000
    assert imu.decode_r21(r21(az=-8192))["g0"] == 2.0
    # length is the only frame check: CRC and type are not looked at
    assert imu.decode_r21(bytes(imu.R21_LEN)) == {"unix": 0, "acc_n": 0, "gyro_n": 0, "g0": None}


def test_constants():
    assert (imu.START_RAW_DATA, imu.STOP_RAW_DATA, imu.TOGGLE_IMU_MODE, imu.R21_LEN) == (81, 82, 106, 1244)
    assert imu.ACC_SCALE_G == 1 / 4096


# ------------------------------------------------------------ run_imu


def _run(monkeypatch, db, *, dev=device("WHOOP", "A"), minutes=0.5, stop_only=False, on_write=None, clock=None):
    make, created = client_factory(on_write=on_write)
    monkeypatch.setattr(imu, "BleakClient", make)
    monkeypatch.setattr(imu, "time", clock or FakeClock(step=5.0))

    async def fake_find(timeout, address):
        assert timeout == 12.0
        return dev

    monkeypatch.setattr(imu, "find_whoop", fake_find)
    return asyncio.run(imu.run_imu(db, "A", minutes, stop_only=stop_only)), created


def streaming_strap(c, uuid, data):
    if write_cmd(data) == imu.TOGGLE_IMU_MODE and data[12] == 1:
        c.notify(N5, r21(az=4096), chunk=244)
        c.notify(N5, r21(az=8192))
        c.notify(N5, r21(az=4096))
        c.notify(N5, r21(na=0))  # R21 buffer without accelerometer samples
        c.notify(N5, bad_crc(r21()))  # stored, not decoded
        c.notify(N5, fr.build_command(1, seq=1, payload=b"\x00", type_=fr.PacketType.EVENT))


def test_imu_session(tmp_path, monkeypatch, capsys, fast_asyncio):
    db = str(tmp_path / "i.sqlite")
    rc, (c,) = _run(monkeypatch, db, on_write=streaming_strap)
    assert rc == 0
    assert c.cmd_writes == [
        fr.CLIENT_HELLO,
        fr.CLIENT_HELLO,
        fr.build_command(81, seq=60, payload=b"\x01"),
        fr.build_command(106, seq=61, payload=b"\x01\x01"),
        fr.build_command(82, seq=62, payload=b"\x01"),
        fr.build_command(106, seq=63, payload=b"\x01\x00"),
    ]
    conn = sqlite3.connect(db)
    assert conn.execute("SELECT char, type, crc_ok, length(raw) FROM frame ORDER BY id").fetchall() == [
        (5, 43, 1, 1244)] * 4 + [(5, 43, 0, 1244), (5, 48, 1, 16)]
    out = capsys.readouterr().out
    assert "] IMU streaming for 0.5 min. Ctrl-C stops early.\n" in out
    # FakeClock steps 5 s per call: two progress lines in a 30 s session
    assert out.count("] frames 6  R21 buffers 4  6 KB\n") == 2
    assert "] stop commands sent\n" in out
    assert "] done. frames 6, R21 buffers 4, |g| median 1.000 g\n" in out
    assert out.rstrip().endswith("frame (type, length): count  (43, 1244):5  (48, 16):1")


def test_imu_stop_only_sends_only_the_stop(tmp_path, monkeypatch, capsys, fast_asyncio):
    rc, (c,) = _run(monkeypatch, str(tmp_path / "i.sqlite"), stop_only=True)
    assert rc == 0
    assert [write_cmd(w) for w in c.cmd_writes] == [145, 145, 82, 106]
    out = capsys.readouterr().out
    assert "IMU streaming" not in out
    assert "] done. frames 0, R21 buffers 0\n" in out  # no |g| part without samples
    assert out.endswith("frame (type, length): count  \n")


def test_imu_stop_failure_is_logged(tmp_path, monkeypatch, capsys, fast_asyncio):
    def on_write(c, uuid, data):
        if write_cmd(data) == imu.STOP_RAW_DATA:
            raise OSError("link lost")

    rc, (c,) = _run(monkeypatch, str(tmp_path / "i.sqlite"), stop_only=True, on_write=on_write)
    assert rc == 0
    assert [write_cmd(w) for w in c.cmd_writes] == [145, 145, 82]
    assert "] STOP FAILED: OSError: link lost. Run `bodycontrol imu --stop` now.\n" in capsys.readouterr().out


@pytest.mark.parametrize("exc", [KeyboardInterrupt, asyncio.CancelledError])
def test_imu_interrupt_still_sends_stop(tmp_path, monkeypatch, capsys, fast_asyncio, exc):
    # CHARACTERIZATION: current behavior, possibly a bug: CancelledError is caught and run_imu
    # returns 0, so a cancelled task looks like a normal finish (imu.py:109).
    def on_write(c, uuid, data):
        if write_cmd(data) == imu.TOGGLE_IMU_MODE and data[12] == 1:
            raise exc

    rc, (c,) = _run(monkeypatch, str(tmp_path / "i.sqlite"), on_write=on_write)
    assert rc == 0
    assert [write_cmd(w) for w in c.cmd_writes] == [145, 145, 81, 106, 82, 106]
    out = capsys.readouterr().out
    assert "] stopping early\n" in out and "] stop commands sent\n" in out


def test_imu_not_found_creates_no_db(tmp_path, monkeypatch, capsys):
    db = tmp_path / "i.sqlite"
    rc, created = _run(monkeypatch, str(db), dev=None)
    assert rc == 1 and created == []
    assert not db.exists()  # unlike sync, the Store opens after the scan
    assert capsys.readouterr().out.rstrip().endswith("] strap not found")
