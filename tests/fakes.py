"""Test doubles for the BLE layer and the clock. No real Bluetooth, no real database.

FakeBleakClient stands in for bleak.BleakClient: it records every write, keeps the
notify callbacks, and calls an `on_write` hook so a test can answer a command with
notifications, as the strap does.
"""

from __future__ import annotations

import asyncio
import time as _time
from types import SimpleNamespace

import pytest

from bodycontrol import frame as fr
from bodycontrol import uuids

_REAL_SLEEP = asyncio.sleep
_REAL_WAIT = asyncio.wait


def seal(raw: bytes | bytearray) -> bytes:
    """Write a correct header (length, 00 01, CRC16) and CRC32 tail into a full-size frame buffer."""
    b = bytearray(raw)
    decl = len(b) - 8
    b[0], b[1] = fr.SOF, fr.FORMAT
    b[2], b[3] = decl & 0xFF, decl >> 8
    b[4:6] = fr.HEADER
    b[6:8] = fr.crc16_modbus(bytes(b[0:6])).to_bytes(2, "little")
    b[-4:] = fr.crc32(bytes(b[8:-4])).to_bytes(4, "little")
    return bytes(b)


def meta_frame(meta_type: int, token: bytes = bytes(8), type_: int = fr.PacketType.METADATA) -> bytes:
    """METADATA frame: meta type at frame[10], trim token at frame[21:29]."""
    return fr.build_command(meta_type, seq=5, payload=bytes(10) + token + bytes(4), type_=type_)


def response_frame(cmd: int, result: int, counter: int = 0, body: bytes = b"") -> bytes:
    """COMMAND_RESPONSE: frame[9] counter, frame[10] answered cmd, frame[12] result."""
    return fr.build_command(cmd, seq=counter, payload=bytes([0, result]) + body, type_=fr.PacketType.COMMAND_RESPONSE)


def console_frame(text: str) -> bytes:
    return fr.build_command(0, seq=1, payload=text.encode("latin-1"), type_=fr.PacketType.CONSOLE_LOGS)


def bad_crc(frame: bytes) -> bytes:
    b = bytearray(frame)
    b[-1] ^= 0xFF
    return bytes(b)


def write_cmd(data: bytes) -> int | None:
    """Command byte of a written frame (inner[2]), or None for a short write."""
    return data[10] if len(data) > 10 else None


class FakeChar(SimpleNamespace):
    pass


class FakeBleakClient:
    """Async context manager with the BleakClient calls the code uses.

    reads: uuid -> bytes, or an Exception instance to raise.
    on_write(client, uuid, data): hook; may call client.notify(...) or raise.
    """

    instances: list["FakeBleakClient"] = []

    def __init__(self, device=None, disconnected_callback=None, timeout=None, *, reads=None, on_write=None,
                 on_start_notify=None, services=None, enter_error=None):
        self.device = device
        self.disconnected_callback = disconnected_callback
        self.timeout = timeout
        self.reads = dict(reads or {})
        self.on_write = on_write
        self.on_start_notify = on_start_notify
        self.services = services
        self.enter_error = enter_error
        self.writes: list[tuple[str, bytes, bool]] = []
        self.handlers: dict[str, object] = {}
        self.stopped: list[str] = []
        self.entered = False
        self.exited = False

    async def __aenter__(self):
        if self.enter_error is not None:
            raise self.enter_error
        self.entered = True
        return self

    async def __aexit__(self, *exc):
        self.exited = True
        return False

    async def read_gatt_char(self, uuid):
        v = self.reads.get(uuid, KeyError(uuid))
        if isinstance(v, BaseException):
            raise v
        if callable(v):
            v = v(self)
            if isinstance(v, BaseException):
                raise v
        return bytearray(v)

    async def write_gatt_char(self, uuid, data, response=False):
        data = bytes(data)
        self.writes.append((uuid, data, response))
        if self.on_write is not None:
            r = self.on_write(self, uuid, data)
            if asyncio.iscoroutine(r):
                await r
        await _REAL_SLEEP(0)  # let call_soon_threadsafe callbacks from notify() run

    async def start_notify(self, uuid, cb):
        self.handlers[uuid] = cb
        if self.on_start_notify is not None:
            self.on_start_notify(self, uuid, cb)

    async def stop_notify(self, uuid):
        self.stopped.append(uuid)

    def notify(self, uuid, data: bytes, chunk: int | None = None):
        """Deliver `data` to the callback of `uuid`, optionally split in BLE-sized pieces."""
        cb = self.handlers[uuid]
        sender = SimpleNamespace(uuid=uuid)
        if chunk is None:
            cb(sender, bytearray(data))
        else:
            for i in range(0, len(data), chunk):
                cb(sender, bytearray(data[i : i + chunk]))

    def disconnect(self):
        self.disconnected_callback(self)

    @property
    def cmd_writes(self) -> list[bytes]:
        return [d for u, d, _ in self.writes if u == uuids.WHOOP5_CMD_WRITE]


def client_factory(**kw):
    """Return (factory, created): factory(...) builds one FakeBleakClient per call with these options."""
    created: list[FakeBleakClient] = []

    def make(device=None, disconnected_callback=None, timeout=None):
        c = FakeBleakClient(device, disconnected_callback, timeout, **kw)
        created.append(c)
        return c

    return make, created


def device(name="WHOOP 4C0", address="AA-BB"):
    return SimpleNamespace(name=name, address=address)


class FakeClock:
    """Replaces a module's `time` import: time() is controlled, strftime is real."""

    def __init__(self, start: float = 1_000_000.0, step: float = 0.0):
        self.now = start
        self.step = step

    def time(self) -> float:
        t = self.now
        self.now += self.step
        return t

    def strftime(self, fmt, *a):
        return _time.strftime(fmt, *a)


@pytest.fixture
def fast_asyncio(monkeypatch):
    """asyncio.sleep and asyncio.wait never wait for real; the event loop still turns."""

    async def sleep(delay, result=None):
        return await _REAL_SLEEP(0, result)

    async def wait(fs, *, timeout=None, return_when=asyncio.ALL_COMPLETED):
        return await _REAL_WAIT(fs, timeout=None if timeout is None else min(timeout, 0.01), return_when=return_when)

    monkeypatch.setattr(asyncio, "sleep", sleep)
    monkeypatch.setattr(asyncio, "wait", wait)
