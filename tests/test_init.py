"""Integration tests inside Home Assistant, with the real TCP server and a fake converter."""

from __future__ import annotations

import asyncio
import contextlib
import struct
from unittest.mock import patch

import pytest
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.rehau_neasmart2 import dpt9
from custom_components.rehau_neasmart2.const import (
    CONF_CONVERTER_HOST,
    CONF_LISTEN_PORT,
    CONF_MIXED_GROUPS,
    CONF_NAME,
    CONF_PUMPS,
    CONF_ZONES,
    DOMAIN,
    MIGRATION_LISTEN_PORT,
)

from .helpers import FakeConverter, load_capture, read_holding, write_multiple

ZONES = "1.1:Basement,1.5:Living room,1.6:Kitchen,1.9:Suite,1.10:Room A,1.11:Room B"


def _entry(port: int, **extra) -> MockConfigEntry:
    return MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=2,
        unique_id="rehau",
        title="rehau Climate Control System",
        data={
            CONF_NAME: "rehau",
            CONF_LISTEN_PORT: port,
            CONF_ZONES: ZONES,
            CONF_MIXED_GROUPS: 1,
            CONF_PUMPS: "1",
            CONF_CONVERTER_HOST: "127.0.0.1",
            **extra,
        },
    )


async def _settle(hass: HomeAssistant) -> None:
    await asyncio.sleep(0.6)  # entity notification debounce
    await hass.async_block_till_done()


async def _setup_with_capture(hass: HomeAssistant, port: int) -> tuple[MockConfigEntry, FakeConverter]:
    entry = _entry(port)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    conv = FakeConverter()
    await conv.connect(port)
    await conv.replay(load_capture())
    await _settle(hass)
    return entry, conv


def _entity_id(hass: HomeAssistant, platform: str, unique_id: str) -> str:
    entity_id = er.async_get(hass).async_get_entity_id(platform, DOMAIN, unique_id)
    assert entity_id, unique_id
    return entity_id


async def test_entities_from_real_capture(hass: HomeAssistant, free_port: int) -> None:
    entry, conv = await _setup_with_capture(hass, free_port)
    try:
        climate = hass.states.get(_entity_id(hass, "climate", "rehau_1_1_thermostat"))
        assert climate.state == "auto"
        assert climate.attributes["preset_mode"] == "Normal"
        assert climate.attributes["temperature"] == 23.0
        assert 20 < climate.attributes["current_temperature"] < 26
        assert climate.attributes["current_humidity"] > 0

        outside = hass.states.get(_entity_id(hass, "sensor", "rehau_outside_temperature"))
        assert 15 < float(outside.state) < 20
        assert hass.states.get(_entity_id(hass, "sensor", "rehau_errors_presence")).state == "Not Present"
        assert hass.states.get(_entity_id(hass, "sensor", "rehau_1_mixedgroup_pump_state")).state == "On"
        assert hass.states.get(_entity_id(hass, "sensor", "rehau_1_extra_pump_state")).state == "On"
        assert hass.states.get(_entity_id(hass, "binary_sensor", "rehau_sysbus_connection")).state == "on"
        # global mode is never broadcast by the base: unknown until written
        mode = hass.states.get(_entity_id(hass, "select", "rehau_global_climate_mode"))
        assert mode.state == "unknown"
    finally:
        await conv.close()
        assert await hass.config_entries.async_unload(entry.entry_id)


async def _base_reads(conv: FakeConverter, addr: int, count: int, times: int = 20) -> bytes:
    """Emulate the base polling a command register."""
    response = b""
    for _ in range(times):
        await asyncio.sleep(0.05)
        response = await conv.request(240, read_holding(addr, count))
    return response


async def test_commands_are_confirmed_by_base_read(hass: HomeAssistant, free_port: int) -> None:
    entry, conv = await _setup_with_capture(hass, free_port)
    climate_id = _entity_id(hass, "climate", "rehau_1_1_thermostat")
    mode_id = _entity_id(hass, "select", "rehau_global_climate_mode")
    try:
        poll = asyncio.create_task(_base_reads(conv, 100, 2))
        await hass.services.async_call(  # automations may send any value: rounded to 0.5
            "climate", "set_temperature", {"entity_id": climate_id, "temperature": 22.3}, blocking=True
        )
        response = await poll
        assert response[2:] == bytes.fromhex("0001") + dpt9.pack(22.5).to_bytes(2, "big")
        await _settle(hass)
        assert hass.states.get(climate_id).attributes["temperature"] == 22.5

        poll = asyncio.create_task(_base_reads(conv, 100, 1))
        await hass.services.async_call(
            "climate", "set_preset_mode", {"entity_id": climate_id, "preset_mode": "Standby"}, blocking=True
        )
        await poll
        # the base answers with the standby sentinel for the setpoint
        await conv.send(0, write_multiple(101, [0x8116]))
        await _settle(hass)
        state = hass.states.get(climate_id)
        assert state.attributes["preset_mode"] == "Standby"
        assert state.attributes["temperature"] is None

        poll = asyncio.create_task(_base_reads(conv, 1, 2))
        await hass.services.async_call(
            "select", "select_option", {"entity_id": mode_id, "option": "Forced Heating"}, blocking=True
        )
        assert (await poll)[2:4] == bytes.fromhex("0004")
        await _settle(hass)
        assert hass.states.get(mode_id).state == "Forced Heating"
    finally:
        await conv.close()
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_global_state_zero_is_mixed(hass: HomeAssistant, free_port: int) -> None:
    """Observed 2026-12-01: one zone changed in the REHAU app -> the base writes 0 to reg 2."""
    entry, conv = await _setup_with_capture(hass, free_port)
    state_id = _entity_id(hass, "select", "rehau_global_climate_state")
    try:
        await conv.send(0, write_multiple(2, [3]))
        await _settle(hass)
        assert hass.states.get(state_id).state == "Standby"

        await conv.send(0, write_multiple(2, [0]))
        await _settle(hass)
        state = hass.states.get(state_id)
        assert state.state == "Mixed"
        assert "Mixed" in state.attributes["options"]

        with pytest.raises(HomeAssistantError):
            await hass.services.async_call(
                "select", "select_option", {"entity_id": state_id, "option": "Mixed"}, blocking=True
            )
        assert entry.runtime_data.bank.pending() == {}
    finally:
        await conv.close()
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_command_fails_without_converter(hass: HomeAssistant, free_port: int) -> None:
    entry = _entry(free_port)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    mode_id = _entity_id(hass, "select", "rehau_global_climate_mode")
    assert hass.states.get(mode_id).state == STATE_UNAVAILABLE
    with pytest.raises(HomeAssistantError):
        await entry.runtime_data.async_command(1, 4, "test")
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_command_times_out_when_base_does_not_read(hass: HomeAssistant, free_port: int) -> None:
    entry, conv = await _setup_with_capture(hass, free_port)
    try:
        with (
            patch("custom_components.rehau_neasmart2.hub.COMMAND_CONFIRM_TIMEOUT", 0.3),
            pytest.raises(HomeAssistantError, match="did not read"),
        ):
            await entry.runtime_data.async_command(1, 4, "mode")
        assert entry.runtime_data.bank.pending() == {}
    finally:
        await conv.close()
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_values_survive_restart(hass: HomeAssistant, free_port: int) -> None:
    entry, conv = await _setup_with_capture(hass, free_port)
    # zone 1.1 changed on the thermostat during the capture, so the base broadcast it
    climate_id = _entity_id(hass, "climate", "rehau_1_1_thermostat")
    await conv.close()
    assert await hass.config_entries.async_unload(entry.entry_id)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    try:
        state = hass.states.get(climate_id)  # restored from storage, still fresh
        assert state.attributes["temperature"] == 23.0
        assert state.attributes["preset_mode"] == "Normal"
        # but the zone command registers are not served to the base
        assert entry.runtime_data.bank.bus_read(100, 2) == [0, 0]
    finally:
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_stale_read_is_not_answered(hass: HomeAssistant, free_port: int) -> None:
    """A late FC3 answer would be taken by the base for its next read (another zone).

    Phantom setpoints, 2026-12: when later bus traffic is already queued behind a read
    request, the base has moved on, so the request is dropped instead of answered late.
    """
    entry, conv = await _setup_with_capture(hass, free_port)
    hub = entry.runtime_data
    try:
        hub.bank.command(101, dpt9.pack(21.5))
        hub.bank.command(501, dpt9.pack(23.0))
        # Event loop stalled: the read of zone 1.1 and the next read (zone 1.5) arrive together.
        frames = b""
        for tid, addr in ((1, 100), (2, 500)):
            payload = read_holding(addr, 2)
            frames += struct.pack(">HHHB", tid, 0, len(payload) + 1, 240) + payload
        conv.writer.write(frames)
        await conv.writer.drain()
        header = await asyncio.wait_for(conv.reader.readexactly(7), 2)
        tid, _, length, _ = struct.unpack(">HHHB", header)
        body = await asyncio.wait_for(conv.reader.readexactly(length - 1), 2)
        assert tid == 2  # only the last request is answered, with its own zone
        assert body[2:] == bytes.fromhex("0000") + dpt9.pack(23.0).to_bytes(2, "big")
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(conv.reader.readexactly(1), 0.3)
        assert hub.server.counters["stale_reads"] == 1
        assert hub.diagnostics()["stale_reads"][0]["register"] == 100

        # A pending Home Assistant command is not confirmed by a dropped read.
        assert 101 in hub.bank.pending()  # its read was the dropped one
        future = hub.bank.command(101, dpt9.pack(22.0))
        conv.writer.write(frames)
        await conv.writer.drain()
        await asyncio.wait_for(conv.reader.readexactly(7 + 6), 2)  # answer to the last read
        assert not future.done()
        await conv.request(240, read_holding(100, 2))
        assert future.result() is True
    finally:
        await conv.close()
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_other_peers_are_refused(hass: HomeAssistant, free_port: int) -> None:
    """Only the configured converter may write to the bank (HACS review, 2026-12-11)."""
    entry = _entry(free_port, **{CONF_CONVERTER_HOST: "192.0.2.50"})
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hub = entry.runtime_data
    conv = FakeConverter()
    await conv.connect(free_port)
    try:
        await conv.send(0, write_multiple(101, [dpt9.pack(30.0)]))
        with contextlib.suppress(ConnectionResetError):  # closed by the server: EOF or reset
            assert await asyncio.wait_for(conv.reader.read(), 2) == b""
        await _settle(hass)
        assert hub.raw(101) is None
        assert not hub.server.connected
        assert hub.server.counters["rejected"] == 1
        assert hub.diagnostics()["rejected_peers"] == ["127.0.0.1"]
    finally:
        with contextlib.suppress(ConnectionResetError):
            await conv.close()
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_converter_address_learned_for_old_entries(hass: HomeAssistant, free_port: int) -> None:
    """Entries from before 1.1.0 have no address: learn it from the first broadcast."""
    data = {k: v for k, v in _entry(free_port).data.items() if k != CONF_CONVERTER_HOST}
    entry = MockConfigEntry(domain=DOMAIN, version=1, minor_version=2, unique_id="rehau", data=data)
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    hub = entry.runtime_data
    assert hub.server.allowed is None
    conv = FakeConverter()
    await conv.connect(free_port)
    try:
        with patch("custom_components.rehau_neasmart2.hub.persistent_notification.async_create") as notify:
            await conv.replay(load_capture())
            await _settle(hass)
        assert entry.data[CONF_CONVERTER_HOST] == "127.0.0.1"
        assert entry.runtime_data is hub  # stored without reloading
        assert hub.server.allowed == "127.0.0.1" and hub.server.connected
        assert "127.0.0.1" in notify.call_args.args[1]
    finally:
        await conv.close()
        assert await hass.config_entries.async_unload(entry.entry_id)


async def test_migration_from_rest_addon(hass: HomeAssistant) -> None:
    entry = MockConfigEntry(
        domain=DOMAIN,
        version=1,
        minor_version=1,
        title="rehau Climate Control System",
        data={
            CONF_NAME: "rehau",
            "neasmart_gw_server_host": "192.0.2.10",
            "neasmart_gw_server_port": 5000,
            CONF_ZONES: "1.1:Basement",
            CONF_MIXED_GROUPS: 1,
        },
    )
    entry.add_to_hass(hass)
    with patch("custom_components.rehau_neasmart2.hub.SysbusServer.start"):
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
    assert entry.state is ConfigEntryState.LOADED
    assert entry.version == 1 and entry.minor_version == 2
    assert entry.data[CONF_LISTEN_PORT] == MIGRATION_LISTEN_PORT
    assert entry.data["neasmart_gw_server_host"] == "192.0.2.10"  # kept for rollback
    assert await hass.config_entries.async_unload(entry.entry_id)


async def test_port_in_use_retries(hass: HomeAssistant, free_port: int) -> None:
    blocker = await asyncio.start_server(lambda r, w: None, "0.0.0.0", free_port)
    try:
        entry = _entry(free_port)
        entry.add_to_hass(hass)
        await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert entry.state is ConfigEntryState.SETUP_RETRY
    finally:
        blocker.close()
        await blocker.wait_closed()
