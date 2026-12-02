"""Characterization tests for bodycontrol.deep.run_enable (R22 feature flags) with a fake strap."""

import asyncio

from bodycontrol import deep
from bodycontrol import frame as fr
from bodycontrol import uuids
from tests.fakes import FakeClock, bad_crc, client_factory, device, response_frame, write_cmd

N3 = uuids.WHOOP5_NOTIFY[0]


def test_flag_body_truncates_long_names():
    b = deep.flag_body("x" * 40, 0x31)
    assert len(b) == 40 and b[:32] == b"x" * 32 and b[32] == 0x31 and b[33:] == bytes(7)


def test_enable_sequence_values():
    assert deep.SET_FF_VALUE == 0x78
    assert [n for n, _ in deep.ENABLE_SEQUENCE][:2] == ["enable_r22_packets", "enable_r22_v2_packets"]
    ones = [n for n, v in deep.ENABLE_SEQUENCE if v == 0x31]
    assert ones == ["enable_r22_v4_packets", "enable_passive_strap_fit_gen5"]
    assert all(v in (0x31, 0x32) for _, v in deep.ENABLE_SEQUENCE)


def _run(monkeypatch, results, *, dev=device("WHOOP", "A"), extra=None):
    """results: per flag write, the result byte the strap answers, or None for no answer."""
    it = iter(results)

    def on_write(c, uuid, data):
        if write_cmd(data) == deep.SET_FF_VALUE:
            r = next(it)
            if extra:
                extra(c)
            if r is not None:
                c.notify(N3, response_frame(deep.SET_FF_VALUE, r, counter=200))

    make, created = client_factory(on_write=on_write)
    monkeypatch.setattr(deep, "BleakClient", make)
    monkeypatch.setattr(deep, "time", FakeClock(step=1.0))

    async def fake_find(timeout, address):
        return dev

    monkeypatch.setattr(deep, "find_whoop", fake_find)
    return asyncio.run(deep.run_enable("A")), created


def test_enable_all_success(monkeypatch, capsys, fast_asyncio):
    rc, (c,) = _run(monkeypatch, [1] * 16)
    assert rc == 0
    w = c.cmd_writes
    assert w[:2] == [fr.CLIENT_HELLO, fr.CLIENT_HELLO]
    assert w[2:] == [deep.flag_frame(n, v, 40 + i) for i, (n, v) in enumerate(deep.ENABLE_SEQUENCE)]
    out = capsys.readouterr().out
    assert "] connected to 'WHOOP'\n" in out
    assert "] 16 command responses seen\n" in out
    assert "] enable_r22_packets               = '2'  -> SUCCESS\n" in out
    assert "] enable_r22_v4_packets            = '1'  -> SUCCESS\n" in out
    assert out.rstrip().endswith("16/16 flags acknowledged SUCCESS")


def test_enable_partial_failure_and_unknown_code(monkeypatch, capsys, fast_asyncio):
    # Each flag gets its own reply: one missing reply does not shift the later flags,
    # and a code outside 0..3 is shown as that code, not as "no reply".
    res = [1] * 16
    res[0], res[1], res[2] = 0, 7, None
    rc, _ = _run(monkeypatch, res)
    assert rc == 2
    out = capsys.readouterr().out
    assert "] 15 command responses seen\n" in out
    assert "] enable_r22_packets               = '2'  -> FAILURE\n" in out
    assert "] enable_r22_v2_packets            = '2'  -> code 7\n" in out
    assert "] enable_r22_v3_packets            = '2'  -> no reply\n" in out
    assert "] enable_sig12                     = '2'  -> SUCCESS\n" in out
    assert "13/16 flags acknowledged SUCCESS" in out


def test_enable_extra_reply_is_dropped_not_given_to_the_next_flag(monkeypatch, capsys, fast_asyncio):
    # Flag 0 gets SUCCESS and then a second reply (FAILURE). The second one must be dropped;
    # flag 1 waits for its own reply. With matching by position, flag 1 would show FAILURE.
    sent = [0]

    def on_write(c, uuid, data):
        if write_cmd(data) == deep.SET_FF_VALUE:
            c.notify(N3, response_frame(deep.SET_FF_VALUE, 1, counter=200))
            if sent[0] == 0:
                c.notify(N3, response_frame(deep.SET_FF_VALUE, 0, counter=201))
            sent[0] += 1

    make, _ = client_factory(on_write=on_write)
    monkeypatch.setattr(deep, "BleakClient", make)
    monkeypatch.setattr(deep, "time", FakeClock(step=1.0))

    async def fake_find(timeout, address):
        return device("WHOOP", "A")

    monkeypatch.setattr(deep, "find_whoop", fake_find)
    assert asyncio.run(deep.run_enable("A")) == 0
    out = capsys.readouterr().out
    assert "1 late or extra flag replies dropped" in out
    assert "16/16 flags acknowledged SUCCESS" in out


def test_enable_ignores_other_responses_and_bad_crc(monkeypatch, capsys, fast_asyncio):
    def extra(c):
        c.notify(N3, response_frame(26, 1))  # other command: counted in "seen", not a flag result
        c.notify(N3, bad_crc(response_frame(deep.SET_FF_VALUE, 1)))  # bad CRC: ignored

    rc, _ = _run(monkeypatch, [1] * 16, extra=extra)
    assert rc == 0
    assert "] 32 command responses seen\n" in capsys.readouterr().out


def test_enable_no_replies_waits_for_deadline(monkeypatch, capsys, fast_asyncio):
    rc, _ = _run(monkeypatch, [None] * 16)
    assert rc == 2
    out = capsys.readouterr().out
    assert "] 0 command responses seen\n" in out
    assert out.count("-> no reply") == 16
    assert "0/16 flags acknowledged SUCCESS" in out


def test_enable_not_found(monkeypatch, capsys):
    rc, created = _run(monkeypatch, [], dev=None)
    assert rc == 1 and created == []
    assert capsys.readouterr().out.rstrip().endswith("] strap not found")
