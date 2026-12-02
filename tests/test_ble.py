"""Characterization tests for bodycontrol.ble (scan results, no real Bluetooth)."""

import asyncio
from types import SimpleNamespace

import bleak

from bodycontrol import ble, uuids


def dev(name=None, address="AA"):
    return SimpleNamespace(name=name, address=address)


def adv(service_uuids=None, local_name=None, rssi=-60):
    return SimpleNamespace(service_uuids=service_uuids, local_name=local_name, rssi=rssi)


def test_classify_by_service_prefix_case_insensitive():
    assert ble.classify(dev(), adv([uuids.WHOOP5_SERVICE.upper()])) == "whoop5"
    assert ble.classify(dev(), adv([uuids.WHOOP4_SERVICE])) == "whoop4"
    assert ble.classify(dev(), adv([uuids.WHOOP_1150_SERVICE])) == "whoop-1150"


def test_classify_service_order_whoop5_first():
    both = [uuids.WHOOP_1150_SERVICE, uuids.WHOOP4_SERVICE, uuids.WHOOP5_SERVICE]
    assert ble.classify(dev(), adv(both)) == "whoop5"
    assert ble.classify(dev(), adv(both[:2])) == "whoop4"


def test_classify_by_name():
    assert ble.classify(dev("WHOOP 4C0"), adv([uuids.HEART_RATE_SERVICE])) == "hr-only"
    assert ble.classify(dev("my whoop"), adv(None)) == "name-only"
    # device.name empty -> falls back to adv.local_name
    assert ble.classify(dev(None), adv([], local_name="Whoop")) == "name-only"
    # HR service UUID must be lower case exact; upper case is lowered first
    assert ble.classify(dev("WHOOP"), adv([uuids.HEART_RATE_SERVICE.upper()])) == "hr-only"


def test_classify_device_name_wins_over_local_name():
    assert ble.classify(dev("Polar H10"), adv([], local_name="WHOOP")) is None


def test_classify_unrelated_device():
    assert ble.classify(dev("Polar H10"), adv([uuids.HEART_RATE_SERVICE])) is None
    assert ble.classify(dev(None), adv(None, local_name=None)) is None


def _patch_discover(monkeypatch, seen, calls):
    async def discover(timeout=5.0, return_adv=False, **kw):
        calls.append({"timeout": timeout, "return_adv": return_adv})
        return seen

    monkeypatch.setattr(bleak.BleakScanner, "discover", discover)


def test_scan_filters_and_sorts_by_rssi(monkeypatch):
    seen = {
        "a": (dev("WHOOP A", "A"), adv([uuids.WHOOP5_SERVICE], rssi=-80)),
        "b": (dev("Polar", "B"), adv([uuids.HEART_RATE_SERVICE], rssi=-30)),
        "c": (dev("WHOOP C", "C"), adv([], rssi=-50)),
        "d": (dev(None, "D"), adv([uuids.WHOOP_1150_SERVICE], rssi=None)),
    }
    calls = []
    _patch_discover(monkeypatch, seen, calls)
    out = asyncio.run(ble.scan(timeout=3.0))
    assert calls == [{"timeout": 3.0, "return_adv": True}]
    assert [(f.device.address, f.family) for f in out] == [("C", "name-only"), ("A", "whoop5"), ("D", "whoop-1150")]


def test_scan_rssi_zero_sorts_as_missing(monkeypatch):
    # CHARACTERIZATION: current behavior, possibly a bug: `rssi or -999` treats an RSSI of 0 as missing,
    # so a 0 dBm device sorts after every real reading (ble.py:44).
    seen = {
        "a": (dev("WHOOP A", "A"), adv([], rssi=0)),
        "b": (dev("WHOOP B", "B"), adv([], rssi=-90)),
    }
    _patch_discover(monkeypatch, seen, [])
    out = asyncio.run(ble.scan())
    assert [f.device.address for f in out] == ["B", "A"]


def test_find_whoop_by_address_skips_scan(monkeypatch):
    calls = []

    async def by_addr(address, timeout=10.0, **kw):
        calls.append((address, timeout))
        return "DEV"

    async def boom(**kw):
        raise AssertionError("scan must not run")

    monkeypatch.setattr(bleak.BleakScanner, "find_device_by_address", by_addr)
    monkeypatch.setattr(bleak.BleakScanner, "discover", boom)
    assert asyncio.run(ble.find_whoop(timeout=7.0, address="XX")) == "DEV"
    assert calls == [("XX", 7.0)]


def test_find_whoop_ignores_battery_pack_family(monkeypatch):
    seen = {
        "pack": (dev("WBB5BP", "P"), adv([uuids.WHOOP_1150_SERVICE], rssi=-20)),
        "strap": (dev("WHOOP", "S"), adv([uuids.WHOOP5_SERVICE], rssi=-70)),
    }
    _patch_discover(monkeypatch, seen, [])
    assert asyncio.run(ble.find_whoop()).address == "S"


def test_find_whoop_none_when_only_battery_pack(monkeypatch):
    seen = {"pack": (dev("WBB5BP", "P"), adv([uuids.WHOOP_1150_SERVICE]))}
    _patch_discover(monkeypatch, seen, [])
    assert asyncio.run(ble.find_whoop()) is None
    assert ble.STRAP_FAMILIES == ("whoop5", "whoop4", "hr-only", "name-only")
