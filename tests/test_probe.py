"""Characterization tests for bodycontrol.probe (bond test) with a fake strap."""

import asyncio
import re
from types import SimpleNamespace

from bodycontrol import frame as fr
from bodycontrol import probe, uuids
from tests.fakes import bad_crc, client_factory, console_frame, device, response_frame, write_cmd

N3 = uuids.WHOOP5_NOTIFY[0]


# ------------------------------------------------------------ describe()


def test_describe_console_log():
    f = fr.parse_frame(console_frame("\x00hello strap\x80\n"))
    assert probe.describe(f) == (
        "CONSOLE_LOGS             seq   1 cmd   0 len   32 crc ok  log: 'hello strap'"
    )


def test_describe_command_response_known_and_unknown_result():
    f = fr.parse_frame(response_frame(26, 1, counter=9, body=b"\x55\x66"))
    assert probe.describe(f) == (
        "COMMAND_RESPONSE         seq   9 cmd  26 len   20 crc ok  answers cmd 26 result SUCCESS  body 556600"
    )
    f = fr.parse_frame(response_frame(26, 9))
    assert "answers cmd 26 result 9  body " in probe.describe(f)
    f = fr.parse_frame(fr.build_command(26, seq=1, payload=bytes([0, 3]), type_=fr.PacketType.PUFFIN_COMMAND_RESPONSE))
    assert "PUFFIN_COMMAND_RESPONSE" in probe.describe(f) and "result UNSUPPORTED" in probe.describe(f)


def test_describe_other_and_bad_crc_and_unknown_type():
    f = fr.parse_frame(bad_crc(fr.build_command(7, seq=2, payload=b"\xab")))
    assert probe.describe(f) == "COMMAND                  seq   2 cmd   7 len   16 crc BAD  payload ab"
    f = fr.parse_frame(fr.build_command(1, seq=0, payload=bytes(40), type_=99))
    d = probe.describe(f)
    assert d.startswith("TYPE_99 ") and d.endswith("payload " + "00" * 32)  # payload hex cut at 64 chars


# ------------------------------------------------------------ run_probe()


def services(present=True):
    chars = [SimpleNamespace(uuid=uuids.WHOOP5_CMD_WRITE, properties=["write"]),
             SimpleNamespace(uuid=N3, properties=["notify", "read"])]
    svc = SimpleNamespace(characteristics=chars)
    return SimpleNamespace(get_service=lambda u: svc if present and u == uuids.WHOOP5_SERVICE else None)


def _run(monkeypatch, *, dev=device("WHOOP", "A"), attempts=3, **kw):
    make, created = client_factory(services=kw.pop("services", services()), **kw)
    monkeypatch.setattr(probe, "BleakClient", make)

    async def fake_find(timeout, address):
        assert timeout == 12.0
        return dev

    monkeypatch.setattr(probe, "find_whoop", fake_find)
    return asyncio.run(probe.run_probe("A", listen_s=0.0, attempts=attempts, retry_s=0.0)), created


def test_probe_success(monkeypatch, capsys, fast_asyncio):
    def on_write(c, uuid, data):
        if write_cmd(data) == fr.Command.GET_BATTERY_LEVEL:
            c.notify(N3, response_frame(26, 1, body=b"\x50"))
            c.notify(N3, bad_crc(response_frame(26, 1)))

    rc, (c,) = _run(monkeypatch, on_write=on_write)
    assert rc == 0
    assert c.cmd_writes == [fr.CLIENT_HELLO, fr.CLIENT_HELLO, fr.build_command(26, seq=2, payload=b"\x00")]
    assert list(c.handlers) == list(uuids.WHOOP5_NOTIFY)
    out = capsys.readouterr().out
    assert "] vendor service found: 0002[write], 0003[notify,read]\n" in out
    assert "] CLIENT_HELLO accepted on attempt 1: link is bonded\n" in out
    assert out.count("] subscribed ") == 4 and "] subscribed 0007\n" in out
    assert re.search(r"   <- 0003 COMMAND_RESPONSE .* crc ok  answers cmd 26 result SUCCESS", out)
    assert "] listening 0s ...\n" in out
    assert "] done. 2 frames, 1 CRC-valid.\n" in out
    assert out.rstrip().endswith("RESULT: bond + vendor session WORK on this Mac.")


def test_probe_not_found(monkeypatch, capsys):
    rc, created = _run(monkeypatch, dev=None)
    assert rc == 1 and created == []
    assert "strap not found. Quit the WHOOP app on the phone. Tap the strap until the LEDs flash blue." in capsys.readouterr().out


def test_probe_no_vendor_service(monkeypatch, capsys):
    rc, (c,) = _run(monkeypatch, services=services(present=False))
    assert rc == 2 and c.writes == []
    assert "vendor service fd4b0001 not present. Not a WHOOP 5.0 / MG?" in capsys.readouterr().out


def test_probe_bond_fails_every_attempt(monkeypatch, capsys, fast_asyncio):
    def on_write(c, uuid, data):
        raise TimeoutError("no answer")

    rc, (c,) = _run(monkeypatch, on_write=on_write, attempts=2)
    assert rc == 3 and len(c.writes) == 2
    out = capsys.readouterr().out
    assert "] attempt 1/2: TimeoutError: no answer\n" in out
    assert "] attempt 2/2: TimeoutError: no answer\n" in out
    assert "bond did not come up. Tap the top of the strap until the LEDs flash blue, then retry." in out


def test_probe_bond_on_second_attempt_subscribe_failure_and_no_frames(monkeypatch, capsys, fast_asyncio):
    n = {"w": 0}

    def on_write(c, uuid, data):
        n["w"] += 1
        if n["w"] == 1:
            raise OSError("pairing")

    def on_sub(c, uuid, cb):
        if uuid == uuids.WHOOP5_NOTIFY[1]:
            raise RuntimeError("denied")

    rc, _ = _run(monkeypatch, on_write=on_write, on_start_notify=on_sub)
    assert rc == 4
    out = capsys.readouterr().out
    assert "] attempt 1/3: OSError: pairing\n" in out
    assert "] CLIENT_HELLO accepted on attempt 2: link is bonded\n" in out
    assert "] subscribe 0004 FAILED: RuntimeError: denied\n" in out
    assert out.count("] subscribed ") == 3
    assert "] done. 0 frames, 0 CRC-valid.\n" in out
    assert "RESULT: no vendor frames. Bond or session did not come up." in out
