"""Write the WHOOP 5.0 "R22" feature flags.

The official app writes these 16 persistent feature flags on every connect.
The flags alone do NOT give the deep records v20 (raw PPG) and v21 (IMU): the strap
writes those only while the raw-data stream of imu.py is on. With the flags set and no
stream, the history holds v18 and v26. Whether v26 needs the flags is not known: the
flags were set before the first v26 arrived and the strap keeps them. Each flag is one
SET_FF_VALUE (cmd 0x78) command: payload 0x01 + flag name NUL-padded to 32 bytes
+ one ASCII value byte + 7 zero bytes. Write with response, about 80 ms apart,
with the strap on the wrist. Sequence from NOOP Whoop5Config.swift, validated
against judes.club and real HCI captures of the official app.
"""

from __future__ import annotations

import asyncio
import time

from bleak import BleakClient

from . import frame as fr
from . import uuids
from .ble import find_whoop

SET_FF_VALUE = 0x78

ENABLE_SEQUENCE: tuple[tuple[str, int], ...] = (
    ("enable_r22_packets", 0x32),
    ("enable_r22_v2_packets", 0x32),
    ("enable_r22_v3_packets", 0x32),
    ("enable_r22_v4_packets", 0x31),
    ("enable_r22_v5_packets", 0x32),
    ("enable_r22_v6_packets", 0x32),
    ("enable_r22_v8_packets", 0x32),
    ("make_hrfm_visible", 0x32),
    ("disable_pip_r26_packets", 0x32),
    ("wear_detect_bias", 0x32),
    ("hr_ch_switching", 0x32),
    ("ir_hw_switching", 0x32),
    ("enable_passive_strap_fit_gen5", 0x31),
    ("enable_sig11_during_sleep", 0x32),
    ("dorset_inhibit_wpt", 0x32),
    # Two night captures of the official app write '2' (wearable5.0; NOOP #103); one capture during a
    # workout writes '1' (NOOP #423). Effect unknown.
    ("enable_sig12", 0x32),
)


def flag_body(name: str, value: int) -> bytes:
    p = bytearray(40)
    b = name.encode("ascii")[:32]
    p[: len(b)] = b
    p[32] = value
    return bytes(p)


def flag_frame(name: str, value: int, seq: int) -> bytes:
    return fr.build_command(SET_FF_VALUE, seq=seq, payload=b"\x01" + flag_body(name, value))


# Seconds to wait for the reply to one flag before going to the next.
REPLY_TIMEOUT_S = 5.0


def _log(msg: str) -> None:
    print(f"[{time.strftime('%H:%M:%S')}] {msg}", flush=True)


async def run_enable(address: str | None) -> int:
    dev = await find_whoop(timeout=12.0, address=address)
    if dev is None:
        _log("strap not found")
        return 1
    results: dict[int, int] = {}
    seen: list[tuple[int, int, int]] = []
    # Index of the flag whose reply we wait for; None between flags.
    # The reply carries the strap's own counter, not our seq, so it cannot be matched by seq.
    # We write one flag at a time and give each reply to the flag in flight. A reply that
    # comes when no flag is in flight (late, after its timeout) is dropped, not given to the next flag.
    current: list[int | None] = [None]
    stray = [0]
    names = {0: "FAILURE", 1: "SUCCESS", 2: "PENDING", 3: "UNSUPPORTED"}
    reasm: dict[str, fr.Reassembler] = {}

    def on_notify(sender, data: bytearray) -> None:
        key = str(getattr(sender, "uuid", sender)).lower()
        for raw in reasm.setdefault(key, fr.Reassembler()).feed(bytes(data)):
            f = fr.parse_frame(raw)
            if f and f.crc_ok and f.type in (fr.PacketType.COMMAND_RESPONSE, fr.PacketType.PUFFIN_COMMAND_RESPONSE):
                if len(raw) > 12:
                    seen.append((raw[9], raw[10], raw[12]))
                if raw[10] == SET_FF_VALUE and len(raw) > 12:
                    i = current[0]
                    if i is not None and i not in results:
                        results[i] = raw[12]
                    else:
                        stray[0] += 1

    async with BleakClient(dev, timeout=20.0) as client:
        _log(f"connected to {dev.name!r}")
        await asyncio.wait_for(client.write_gatt_char(uuids.WHOOP5_CMD_WRITE, fr.CLIENT_HELLO, response=True), 120)
        for u in uuids.WHOOP5_NOTIFY:
            await client.start_notify(u, on_notify)
        await client.write_gatt_char(uuids.WHOOP5_CMD_WRITE, fr.CLIENT_HELLO, response=True)
        await asyncio.sleep(1.0)
        first_seq = 40
        for i, (name, value) in enumerate(ENABLE_SEQUENCE):
            current[0] = i
            await client.write_gatt_char(uuids.WHOOP5_CMD_WRITE, flag_frame(name, value, first_seq + i), response=True)
            deadline = time.time() + REPLY_TIMEOUT_S
            while i not in results and time.time() < deadline:
                await asyncio.sleep(0.25)
            current[0] = None
        _log(f"{len(seen)} command responses seen" + (f", {stray[0]} late or extra flag replies dropped" if stray[0] else ""))

    ok = 0
    for i, (name, value) in enumerate(ENABLE_SEQUENCE):
        r = results.get(i)
        ok += r == 1
        text = "no reply" if r is None else names.get(r, f"code {r}")
        _log(f"{name:32s} = '{chr(value)}'  -> {text}")
    _log(f"{ok}/{len(ENABLE_SEQUENCE)} flags acknowledged SUCCESS")
    return 0 if ok == len(ENABLE_SEQUENCE) else 2
