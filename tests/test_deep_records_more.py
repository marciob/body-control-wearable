"""More characterization tests for bodycontrol.deep_records (v20, v21/IMU, v26, dispatch)."""

import struct

from bodycontrol import deep_records as dr


def v20(flags=0x00, n=(3, 0, 51, 50, 1)):
    f = bytearray(dr.V20_INNER_LEN + 12)
    inner_off = dr.INNER_OFF
    f[8], f[9], f[10] = 47, 20, flags
    f[11:15] = (77).to_bytes(4, "little")
    f[15:19] = (1760000000).to_bytes(4, "little")
    f[19:21] = (16384).to_bytes(2, "little")
    f[8 + 15 : 8 + 17] = (50).to_bytes(2, "little")
    for b, cnt in enumerate(n):
        s = inner_off + 18 + b * 422
        f[s] = cnt
        meta = s + 1
        f[meta + 1 : meta + 3] = (12).to_bytes(2, "little")  # LED A current, x10 uA
        f[meta + 4 : meta + 6] = (7).to_bytes(2, "little")
        f[meta + 6] = 2
        f[meta + 7 : meta + 11] = (1000).to_bytes(4, "little")
        struct.pack_into("<h", f, meta + 11, -5)
        f[meta + 13] = 4
        f[meta + 14 : meta + 18] = (2000).to_bytes(4, "little")
        struct.pack_into("<h", f, meta + 18, 3)
        a, bb = s + 21, s + 221
        f[a : a + 4] = (0x7FFFF).to_bytes(4, "little")  # max positive 20-bit
        f[a + 4 : a + 8] = (0x80000).to_bytes(4, "little")  # min negative 20-bit
        f[a + 8 : a + 12] = (0xFFF00001).to_bytes(4, "little")  # high bits ignored -> 1
        f[bb : bb + 4] = (0xFFFFF).to_bytes(4, "little")  # -1
    return bytes(f)


def test_v20_decode():
    r = dr.decode_v20(v20())
    assert {k: r[k] for k in ("version", "flags", "record_index", "unix", "subsec", "ppg_hz", "sample_rate_hz")} == {
        "version": 20, "flags": 0, "record_index": 77, "unix": 1760000000, "subsec": 0.5, "ppg_hz": 50, "sample_rate_hz": 50,
    }
    b0 = r["blocks"][0]
    assert b0["channel"] == "green" and b0["n"] == 3
    assert b0["pd_a"] == [524287, -524288, 1]
    assert b0["pd_b"] == [-1, 0, 0]
    assert (b0["led_a_current_ua"], b0["led_b_current_ua"]) == (120, 70)
    assert (b0["pd_a_source"], b0["pd_a_range_ua"], b0["pd_a_offset_na"]) == (2, 1000, -50)
    assert (b0["pd_b_source"], b0["pd_b_range_ua"], b0["pd_b_offset_na"]) == (4, 2000, 30)
    assert [b["channel"] for b in r["blocks"]] == ["green", "red", "fourth", "ir", "ambient"]
    assert [b["n"] for b in r["blocks"]] == [3, 0, 0, 50, 1]  # n > 50 reads as 0
    assert r["blocks"][1]["pd_a"] == [] and len(r["blocks"][3]["pd_a"]) == 50


def test_v20_flags_bit7_is_25hz_and_rejects():
    assert dr.decode_v20(v20(flags=0x80))["ppg_hz"] == 25
    assert dr.decode_v20(v20()[:-1]) is None
    bad = bytearray(v20())
    bad[9] = 21
    assert dr.decode_v20(bytes(bad)) is None
    assert dr.decode_deep(v20())["blocks"][0]["n"] == 3


def test_imu_buffer_rejects():
    assert dr.decode_imu_buffer(bytes(1243)) is None
    f = bytearray(1244)
    f[24] = 101
    assert dr.decode_imu_buffer(bytes(f)) is None
    f[24], f[630] = 0, 101
    assert dr.decode_imu_buffer(bytes(f)) is None
    f[630] = 0
    r = dr.decode_imu_buffer(bytes(f))
    assert r["ax"] == [] and r["gx"] == [] and r["acc_scale_g"] == 1 / 4096 and r["gyro_scale_dps"] == 2000 / 32768


def test_decode_deep_dispatch():
    assert dr.decode_deep(bytes(11)) is None
    f = bytearray(1244)
    f[8], f[9] = 47, 21
    f[11:15] = (5).to_bytes(4, "little")
    assert dr.decode_deep(bytes(f))["record_index"] == 5
    f[9] = 21
    assert dr.decode_deep(bytes(f[:100])) is None  # v21 with the wrong length
    g = bytearray(1244)
    g[8], g[9] = 47, 99
    assert dr.decode_deep(bytes(g)) is None  # type 47 but unknown version, not type 43
    g[8] = 43
    assert dr.decode_deep(bytes(g))["type"] == 43
    h = bytearray(100)
    h[9] = 26
    assert dr.decode_deep(bytes(h)) is None


def v26(deltas, accel=0.5, first=1000):
    f = bytearray(dr.V26_INNER_LEN + 12)
    f[8], f[9] = 47, 26
    struct.pack_into("<i", f, 8 + 15, first)
    struct.pack_into("<24h", f, 8 + 19, *deltas)
    struct.pack_into("<f", f, 8 + 67, accel)
    f[8 + 71 : 8 + 73] = (0x1234).to_bytes(2, "little")
    return bytes(f)


def test_v26_saturation_out_of_range_and_nan():
    d = [0] * 24
    d[2] = 32767
    d[5] = -32768
    r = dr.decode_v26(v26(d, accel=float("nan"), first=524280))
    assert r["trusted"] == 3  # first saturated delta at index 2 -> 3 clean samples
    assert r["accel_delta_g"] is None
    assert r["channel_state_word"] == 0x1234
    assert r["out_of_range"] == [3, 4, 5]  # 524280 + 32767 > 524287, back in range after -32768
    r = dr.decode_v26(v26([1] * 24))
    assert r["trusted"] == 25 and r["out_of_range"] == [] and r["accel_delta_g"] == 0.5
    assert r["samples"] == list(range(1000, 1025))


def test_v26_rejects():
    assert dr.decode_v26(v26([0] * 24)[:-1]) is None
    bad = bytearray(v26([0] * 24))
    bad[9] = 25
    assert dr.decode_v26(bytes(bad)) is None
