"""Minimal Modbus TCP slave for the REHAU SYSBUS, reached through an RS485-to-TCP converter.

Only MBAP framing and FC3/FC6/FC16. Answers units 240/241, accepts broadcast writes
(unit 0) and silently ignores everything else (proprietary traffic between bases,
"unit 128" frames, ...). No dependencies, so no clash with the pymodbus version that
Home Assistant core pins.

Only the RS485 converter may connect: whatever is written here reaches the REHAU base,
which applies the command registers. Connections from any other address are closed.
Without a configured address (entries created before 1.1.0) the address of the first
peer that broadcasts base traffic is learned and reported through `on_learn`.
"""

from __future__ import annotations

import asyncio
import contextlib
import ipaddress
import logging
import struct
from collections import Counter
from collections.abc import Callable

from .bank import RegisterBank
from .const import BROADCAST_UNIT, GATEWAY_UNITS

_LOGGER = logging.getLogger(__name__)

MAX_PDU = 253
EXC_ILLEGAL_FUNCTION = 1
EXC_ILLEGAL_VALUE = 3


def normalize_ip(address: str) -> str:
    """Canonical text of an IP address; IPv4-mapped IPv6 (::ffff:a.b.c.d) becomes IPv4."""
    ip = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    return str(ip)


class SysbusServer:
    """asyncio TCP server; the converter connects to it as a TCP client.

    `allowed`: the converter's IP address; other peers are disconnected. None accepts
    every peer: during discovery (`on_learn` None) or, with `on_learn`, until the first
    peer that broadcasts base traffic is learned as the converter.
    """

    def __init__(
        self,
        bank: RegisterBank,
        host: str,
        port: int,
        allowed: str | None = None,
        on_learn: Callable[[str], None] | None = None,
    ) -> None:
        self.bank = bank
        self.host = host
        self.port = port
        self.allowed = normalize_ip(allowed) if allowed else None
        self._on_learn = on_learn
        self._server: asyncio.base_events.Server | None = None
        self._clients: dict[asyncio.StreamWriter, str] = {}
        self.counters: Counter[str] = Counter()
        self.peers: list[str] = []
        self.rejected: set[str] = set()
        self.first_broadcaster: str | None = None  # IP of the first peer seen broadcasting

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._client, self.host, self.port, reuse_address=True)
        _LOGGER.info("SYSBUS: listening on %s:%s", self.host, self.port)

    async def stop(self) -> None:
        if self._server is not None:
            self._server.close()
        for writer in list(self._clients):
            writer.close()
        if self._server is not None:
            with contextlib.suppress(Exception):
                await self._server.wait_closed()
        self._server = None

    @property
    def connected(self) -> bool:
        return bool(self._clients)

    async def _client(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        peer = writer.get_extra_info("peername")
        peer_s = f"{peer[0]}:{peer[1]}" if peer else "?"
        try:
            ip = normalize_ip(peer[0]) if peer else ""
        except ValueError:
            ip = ""
        if self.allowed is not None and ip != self.allowed:
            self._reject(writer, ip or peer_s)
            return
        self._clients[writer] = ip
        self.peers = [*self.peers[-4:], peer_s]
        self.counters["connections"] += 1
        _LOGGER.info("SYSBUS: converter connected (%s)", peer_s)
        try:
            while True:
                header = await reader.readexactly(7)
                tid, pid, length, unit = struct.unpack(">HHHB", header)
                # Waveshare converters forward proprietary frames with a non-zero
                # protocol id: only the length is used to stay in sync.
                if not 2 <= length <= MAX_PDU + 1:
                    self.counters["bad_header"] += 1
                    _LOGGER.debug("SYSBUS: invalid MBAP header %s", header.hex())
                    break  # framing lost: close, the converter reconnects
                pdu = await reader.readexactly(length - 1)
                if unit == BROADCAST_UNIT and pdu[:1] == b"\x10" and self.first_broadcaster is None:
                    self.first_broadcaster = ip
                    if ip and self.allowed is None and self._on_learn is not None:
                        self._learn(ip)
                if writer not in self._clients:
                    break  # disconnected by _learn
                response = self.handle(unit, pdu)
                if response is not None:
                    writer.write(struct.pack(">HHHB", tid, pid, len(response) + 1, unit) + response)
                    await writer.drain()
        except (asyncio.IncompleteReadError, ConnectionError, OSError) as err:
            _LOGGER.debug("SYSBUS: connection %s ended: %s", peer_s, err)
        finally:
            self._clients.pop(writer, None)
            writer.close()
            _LOGGER.info("SYSBUS: converter disconnected (%s)", peer_s)

    def _reject(self, writer: asyncio.StreamWriter, who: str) -> None:
        self.counters["rejected"] += 1
        if who not in self.rejected:
            self.rejected.add(who)
            _LOGGER.warning(
                "SYSBUS: refused a connection from %s; only the RS485 converter (%s) may connect. "
                "If the converter changed address, update it in the integration options",
                who,
                self.allowed,
            )
        writer.close()

    def _learn(self, ip: str) -> None:
        """Trust `ip` from now on and drop every other peer."""
        self.allowed = ip
        _LOGGER.warning("SYSBUS: learned the RS485 converter address %s; other peers are refused", ip)
        for other, other_ip in list(self._clients.items()):
            if other_ip != ip:
                self._clients.pop(other, None)
                self._reject(other, other_ip)
        if self._on_learn is not None:
            self._on_learn(ip)

    def handle(self, unit: int, pdu: bytes) -> bytes | None:
        """Process one PDU and return the response PDU, or None for no response."""
        ours = unit in GATEWAY_UNITS
        if not ours and unit != BROADCAST_UNIT:
            self.counters["other_unit"] += 1
            return None
        fc = pdu[0]
        self.counters[f"fc{fc}"] += 1
        try:
            if fc == 3:
                addr, count = struct.unpack(">HH", pdu[1:5])
                if not ours:
                    return None
                if not 1 <= count <= 125:
                    return bytes([fc | 0x80, EXC_ILLEGAL_VALUE])
                values = self.bank.bus_read(addr, count)
                return bytes([3, 2 * count]) + struct.pack(f">{count}H", *values)
            if fc == 6:
                addr, value = struct.unpack(">HH", pdu[1:5])
                self.bank.bus_write(addr, [value])
                return pdu[:5] if ours else None
            if fc == 16:
                addr, count, nbytes = struct.unpack(">HHB", pdu[1:6])
                if nbytes != 2 * count or len(pdu) < 6 + nbytes:
                    self.counters["malformed"] += 1
                    return bytes([fc | 0x80, EXC_ILLEGAL_VALUE]) if ours else None
                values = struct.unpack(f">{count}H", pdu[6 : 6 + nbytes])
                self.bank.bus_write(addr, values)
                return pdu[:5] if ours else None
        except struct.error:
            self.counters["malformed"] += 1
            return bytes([fc | 0x80, EXC_ILLEGAL_VALUE]) if ours else None
        self.counters["unsupported_fc"] += 1
        return bytes([fc | 0x80, EXC_ILLEGAL_FUNCTION]) if ours else None
