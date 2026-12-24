"""Protocol core (no Home Assistant): DPT 9, register bank, server, discovery."""

from __future__ import annotations

import asyncio
import struct
import time

import pytest

from custom_components.rehau_neasmart2 import bank as bank_module
from custom_components.rehau_neasmart2 import dpt9
from custom_components.rehau_neasmart2.bank import RegisterBank
from custom_components.rehau_neasmart2.server import SysbusServer
from custom_components.rehau_neasmart2.topology import (
    detect,
    parse_index_list,
    parse_zone_entries,
)

from .helpers import FakeConverter, load_capture, pdu, read_holding, write_multiple


@pytest.mark.parametrize("value", [23.0, 22.5, 19.0, -3.2, 30.4, 17.9, 0.0, -20.0, 45.0])
def test_dpt9_roundtrip(value: float) -> None:
    assert dpt9.unpack(dpt9.pack(value)) == value


def test_dpt9_known_values_and_sentinels() -> None:
    assert dpt9.pack(23.0) == 3198 == 0x0C7E
    assert dpt9.unpack(0x86C0) == -3.2
    assert dpt9.temperature(0x8116) is None  # standby setpoint
    assert dpt9.temperature(0x7FFF) is None  # not initialised
    assert dpt9.temperature(None) is None


def _replay(bank: RegisterBank) -> SysbusServer:
    server = SysbusServer(bank, "127.0.0.1", 0)
    for rec in load_capture():
        server.handle(rec["u"], pdu(rec))
    return server


async def test_replay_real_capture() -> None:
    bank = RegisterBank()
    server = _replay(bank)
    assert server.counters["other_unit"] == 200  # proprietary unit-128 frames ignored
    last: dict[int, int] = {}
    for rec in load_capture():
        if rec["u"] == 0 and rec["fc"] == 16:
            for i, v in enumerate(rec["v"]):
                last[rec["a"] + i] = v
    assert {a: bank.get(a) for a in last} == last
    assert bank.get(100) == 1 and dpt9.temperature(bank.get(101)) == 23.0


async def test_detect_topology_from_capture() -> None:
    bank = RegisterBank()
    _replay(bank)
    found = detect(bank)
    assert found.zones == [(1, 1), (1, 5), (1, 6), (1, 9), (1, 10), (1, 11)]
    assert found.mixed_groups == [1]
    assert found.pumps == [1]
    assert found.dehumidifiers == []
    assert found.zones_config().startswith("1.1:Zone 1.1,1.5:Zone 1.5")


async def test_command_pending_until_read_and_stale_broadcast_ignored() -> None:
    bank = RegisterBank()
    server = SysbusServer(bank, "127.0.0.1", 0)
    bank.bus_write(100, [1, 3198])
    future = bank.command(101, dpt9.pack(22.5))
    # an older broadcast for the same register must not overwrite the command
    server.handle(0, write_multiple(101, [3198]))
    assert bank.get(101) == dpt9.pack(22.5)
    assert bank.ignored_stale_writes == 1
    response = server.handle(240, read_holding(100, 2))
    # served as a complete pair: the zone's state as the base last announced it
    assert struct.unpack(">HH", response[2:]) == (1, dpt9.pack(22.5))
    assert future.result() is True
    # 2026-12-17: the base announces its old setpoint once more before taking the command
    # (it does so whenever it reads 0); that must not cancel the command
    server.handle(0, write_multiple(101, [3198]))
    assert bank.get(101) == dpt9.pack(22.5)
    response = server.handle(241, read_holding(100, 2))
    assert struct.unpack(">HH", response[2:]) == (1, dpt9.pack(22.5))
    # the base announces the commanded value: done, nothing is served any more
    server.handle(0, write_multiple(101, [dpt9.pack(22.5)]))
    assert bank.asserted() == {}
    assert bank.bus_read(100, 2) == [0, 0]
    # and a change made on the thermostat is accepted again
    server.handle(0, write_multiple(101, [3223]))
    assert bank.get(101) == 3223


async def test_zone_values_announced_by_the_base_are_never_served() -> None:
    """Phantom setpoints (2026-12): an answer taken for another zone's read must carry 0."""
    bank = RegisterBank()
    for zone in (100, 500, 600, 900, 1000, 1100):
        bank.bus_write(zone, [1, dpt9.pack(21.0 + zone / 1000)])
        assert bank.get(zone + 1) == dpt9.pack(21.0 + zone / 1000)  # shown in Home Assistant
        assert bank.bus_read(zone, 2) == [0, 0]
    bank.command(1, 4)
    assert bank.bus_read(1, 1) == [4]  # globals keep being served


async def test_unannounced_command_stops_being_served(monkeypatch: pytest.MonkeyPatch) -> None:
    bank = RegisterBank()
    bank.bus_write(500, [1, dpt9.pack(20.0)])
    bank.command(501, dpt9.pack(21.0))
    assert bank.bus_read(500, 2) == [1, dpt9.pack(21.0)]
    assert bank.asserted() == {501: dpt9.pack(21.0)}
    later = time.monotonic() + 13
    monkeypatch.setattr(bank_module.time, "monotonic", lambda: later)
    assert bank.bus_read(500, 2) == [0, 0]
    assert bank.get(501) == dpt9.pack(21.0)  # shown until the base says otherwise...
    bank.bus_write(501, [dpt9.pack(20.0)])
    assert bank.get(501) == dpt9.pack(20.0)  # ...which is accepted again after the window


async def test_standby_sentinel_is_never_served_as_setpoint() -> None:
    """2026-12-24: a preset command must not carry 0x8116 back to the base as a setpoint."""
    bank = RegisterBank()
    bank.bus_write(100, [1, dpt9.pack(22.5)])
    bank.bus_write(100, [3, 0x8116])  # the zone went to standby
    assert bank.get(101) == 0x8116  # still what Home Assistant shows (no setpoint)
    bank.command(100, 1)
    assert bank.bus_read(100, 2) == [1, dpt9.pack(22.5)]  # the last real setpoint instead
    # no real setpoint known (e.g. after a restart during standby): "no data"
    bank = RegisterBank()
    bank.bus_write(500, [3, 0x8116])
    bank.command(500, 1)
    assert bank.bus_read(500, 2) == [1, 0]


async def test_restart_never_serves_zone_commands() -> None:
    bank = RegisterBank()
    bank.bus_write(100, [1, 3198])
    bank.command(1, 4)
    bank.command(2, 1)
    cache = bank.dump()

    restored = RegisterBank()
    restored.load(cache, serve_globals=False)
    assert restored.bus_read(100, 2) == [0, 0]  # base reads "no data" and republishes
    assert restored.bus_read(1, 2) == [0, 0]
    assert (restored.get(100), restored.get(101), restored.get(1)) == (1, 3198, 4)  # shown

    with_globals = RegisterBank()
    with_globals.load(cache, serve_globals=True)
    assert with_globals.bus_read(1, 2) == [4, 1]
    assert with_globals.bus_read(100, 2) == [0, 0]
    with_globals.bus_write(100, [2])  # base republishes: shown, still not served
    assert with_globals.get(100) == 2
    assert with_globals.bus_read(100, 1) == [0]


async def test_expire_pending() -> None:
    bank = RegisterBank()
    future = bank.command(500, 3)
    assert bank.expire_pending(-1) == [500]
    assert future.result() is False


async def test_server_over_tcp(free_port: int) -> None:
    bank = RegisterBank()
    bank.bus_write(1, [4, 1])
    server = SysbusServer(bank, "127.0.0.1", free_port)
    await server.start()
    conv = FakeConverter()
    await conv.connect(free_port)
    try:
        # unit 128 is ignored, unit 241 answered
        await conv.send(128, bytes.fromhex("00802000"))
        assert await conv.request(241, read_holding(1, 2)) == bytes([3, 4]) + struct.pack(">HH", 4, 1)
        # Waveshare forwards proprietary frames with a non-zero protocol id
        await conv.send(128, bytes(29), pid=0x010C)
        assert await conv.request(240, read_holding(1, 1)) == bytes([3, 2]) + struct.pack(">H", 4)
        assert server.connected
        # impossible length: framing lost, server closes the connection
        assert conv.writer is not None and conv.reader is not None
        conv.writer.write(bytes(7))
        await conv.writer.drain()
        assert await asyncio.wait_for(conv.reader.read(16), 2) == b""
    finally:
        await conv.close()
        await server.stop()
    assert server.counters["bad_header"] == 1


def test_parse_config() -> None:
    assert parse_zone_entries("1.1:Living, 2.3:Kitchen") == [(1, 1, "Living"), (2, 3, "Kitchen")]
    assert parse_zone_entries("A,B") == [(1, 1, "A"), (1, 2, "B")]  # legacy positional form
    for bad in ("", "1.13:X", "6.1:X", "1.1:A,1.1:B", "x.1:A", "1.1:"):
        with pytest.raises(ValueError):
            parse_zone_entries(bad)
    assert parse_index_list("1, 3", 5) == [1, 3]
    assert parse_index_list("", 5) == []
    for bad in ("0", "6", "1,1", "a"):
        with pytest.raises(ValueError):
            parse_index_list(bad, 5)


def test_setpoints_rounded_to_thermostat_step() -> None:
    from custom_components.rehau_neasmart2.climate import round_setpoint

    cases = {22.3: 22.5, 22.2: 22.0, 22.25: 22.5, 22.75: 23.0, 21.0: 21.0, 23.74: 23.5, 5: 5.0}
    assert {v: round_setpoint(v) for v in cases} == cases
