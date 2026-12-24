"""Register bank of the virtual gateway (no Home Assistant imports; testable on its own).

The NEA SMART 2.0 base is the SYSBUS master. It broadcasts measurements (unit 0, FC16)
and polls the command registers (FC3, units 240/241, roughly every 2 s per zone) - and
it APPLIES whatever it reads. Therefore:

* stored command values are never served after a restart: serving 0 ("no data") makes
  the base republish its own values;
* a command from Home Assistant stays pending until the base has read it, and older
  broadcasts for that register are ignored in the meantime;
* zone command registers (state, setpoint) are served as 0 unless Home Assistant has a
  command for them. An FC3 answer does not say which register it carries, so one that
  reaches the base late is applied to the zone it is reading by then: echoing the base's
  own setpoints back made zones swap setpoints. A misplaced answer now carries 0, which
  the base ignores. A command is served, together with the last known value of the zone's
  other register, until the base announces the commanded value or for `ASSERT_SECONDS`;
  other values the base announces for it in that time are older and ignored. (1.1.2 served
  the command alone and dropped it on the first announcement: the base, which announces its
  values whenever it reads 0, announced the old setpoint first and never took the new one.)
  The setpoint that completes a state command is never the "not applicable" value the base
  announces for a zone in standby (0x8116): the zone's last real setpoint is served instead,
  or 0 if none is known.
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Callable, Iterable

from .const import (
    MAX_BASES,
    MAX_ZONES_PER_BASE,
    REG_GLOBAL_MODE,
    REG_GLOBAL_STATE,
    ZONE_SETPOINT,
    ZONE_STATE,
    zone_base_reg,
)
from .dpt9 import INVALID

_LOGGER = logging.getLogger(__name__)

GLOBAL_REGISTERS = frozenset({REG_GLOBAL_MODE, REG_GLOBAL_STATE})


def _command_registers() -> frozenset[int]:
    regs = set(GLOBAL_REGISTERS)
    for base in range(1, MAX_BASES + 1):
        for zone in range(1, MAX_ZONES_PER_BASE + 1):
            n = zone_base_reg(base, zone)
            regs.update({n + ZONE_STATE, n + ZONE_SETPOINT})
    return frozenset(regs)


COMMAND_REGISTERS = _command_registers()
ZONE_COMMAND_REGISTERS = COMMAND_REGISTERS - GLOBAL_REGISTERS
# How long a zone command is served without the base announcing it (it reads each zone
# twice every ~4 s).
ASSERT_SECONDS = 12.0


def _companion(reg: int) -> int:
    """The other command register of the same zone (state <-> setpoint)."""
    return reg + 1 if reg % 100 == ZONE_STATE else reg - 1


class RegisterBank:
    """Registers served to the base, plus a display cache that survives restarts."""

    def __init__(self, on_change: Callable[[set[int]], None] | None = None) -> None:
        self._served: dict[int, int] = {}
        self._cached: dict[int, int] = {}  # known command values that are NOT served
        self._pending: dict[int, tuple[int, float, asyncio.Future[bool]]] = {}
        # Zone commands being served to the base: reg -> (value, time.monotonic()).
        self._asserted: dict[int, tuple[int, float]] = {}
        # Last real setpoint the base announced per setpoint register (not 0, not INVALID).
        self._real_setpoint: dict[int, int] = {}
        self._on_change = on_change
        self.written: set[int] = set()  # registers the base wrote since start
        self.last_bus_write: float | None = None  # time.monotonic()
        self.last_bus_read: float | None = None
        self.ignored_stale_writes = 0

    # ------------------------------------------------------------ persistence
    def load(self, cache: dict[int, int], serve_globals: bool) -> None:
        """Restore stored values.

        Zone command registers are NOT served (they stay 0): if someone changed a
        thermostat while Home Assistant was down, serving the old value would undo it.
        Global mode/state (1/2) are served only if `serve_globals` - the base hardly ever
        republishes them. Either way the stored values are still shown in Home Assistant.
        """
        for reg, value in cache.items():
            if reg in COMMAND_REGISTERS and not (serve_globals and reg in GLOBAL_REGISTERS):
                self._cached[reg] = value
            else:
                self._served[reg] = value

    def dump(self) -> dict[int, int]:
        out = dict(self._cached)
        out.update({r: v for r, v in self._served.items() if v})
        return out

    # ------------------------------------------------------------ HA side: read
    def get(self, reg: int) -> int | None:
        """Value to display: the served one; if it is 0 and a cached one exists, that."""
        value = self._served.get(reg)
        if not value and reg in self._cached:
            return self._cached[reg]
        return value

    def age(self) -> float | None:
        """Seconds since the base last wrote anything."""
        if self.last_bus_write is None:
            return None
        return time.monotonic() - self.last_bus_write

    # ------------------------------------------------------------ bus side
    def bus_write(self, addr: int, values: Iterable[int]) -> None:
        now = time.monotonic()
        changed: set[int] = set()
        for offset, value in enumerate(values):
            reg = addr + offset
            self.written.add(reg)
            pending = self._pending.get(reg)
            if pending is not None and pending[0] != value:
                # An older broadcast arriving before the base has read our command.
                self.ignored_stale_writes += 1
                _LOGGER.debug("Ignored base write %s=%s (pending %s)", reg, value, pending[0])
                continue
            if pending is not None:
                self._resolve(reg, True)
            asserted = self._asserted.get(reg)
            if asserted is not None and asserted[0] != value and now - asserted[1] < ASSERT_SECONDS:
                # The base still announcing its old value while it takes our command.
                self.ignored_stale_writes += 1
                continue
            if self.get(reg) != value:
                changed.add(reg)
            self._served[reg] = value
            self._remember_setpoint(reg, value)
            self._cached.pop(reg, None)
            self._asserted.pop(reg, None)  # the base announced it: stop serving our command
        self.last_bus_write = now
        if changed and self._on_change:
            self._on_change(changed)

    def bus_read(self, addr: int, count: int) -> list[int]:
        self.last_bus_read = time.monotonic()
        for reg in range(addr, addr + count):
            if reg in self._pending:
                self._resolve(reg, True)
        return [self._serve(reg) for reg in range(addr, addr + count)]

    def _serve(self, reg: int) -> int:
        if reg not in ZONE_COMMAND_REGISTERS:
            return self._served.get(reg, 0)
        now = time.monotonic()
        asserted = self._live_assertion(reg, now)
        if asserted is not None:
            return asserted
        if self._live_assertion(_companion(reg), now) is not None:
            # Complete the pair with the base's own value - but never hand it back the
            # "no setpoint" value of a zone in standby as if it were a setpoint.
            value = self._served.get(reg, 0)
            return self._real_setpoint.get(reg, 0) if value in INVALID else value
        return 0

    def _remember_setpoint(self, reg: int, value: int) -> None:
        if reg in ZONE_COMMAND_REGISTERS and reg % 100 == ZONE_SETPOINT and value and value not in INVALID:
            self._real_setpoint[reg] = value

    def _live_assertion(self, reg: int, now: float) -> int | None:
        asserted = self._asserted.get(reg)
        if asserted is None:
            return None
        if now - asserted[1] >= ASSERT_SECONDS:
            del self._asserted[reg]
            return None
        return asserted[0]

    # ------------------------------------------------------------ HA side: commands
    def command(self, reg: int, value: int) -> asyncio.Future[bool]:
        """Write a command register; the future resolves (True) once the base reads it."""
        self.cancel_pending(reg)
        future: asyncio.Future[bool] = asyncio.get_running_loop().create_future()
        self._pending[reg] = (value, time.monotonic(), future)
        changed = self.get(reg) != value
        if reg in ZONE_COMMAND_REGISTERS:
            self._asserted[reg] = (value, time.monotonic())
            # One command per zone at a time: a new state changes what the setpoint means
            # (standby has none), so an earlier command on the other register is over.
            self._asserted.pop(_companion(reg), None)
        self._served[reg] = value
        self._remember_setpoint(reg, value)
        self._cached.pop(reg, None)
        if changed and self._on_change:
            self._on_change({reg})
        return future

    def cancel_pending(self, reg: int) -> None:
        pending = self._pending.pop(reg, None)
        if pending and not pending[2].done():
            pending[2].set_result(False)

    def expire_pending(self, max_age: float) -> list[int]:
        """Drop commands the base has not read within `max_age` seconds."""
        now = time.monotonic()
        expired = [r for r, (_, ts, _) in self._pending.items() if now - ts > max_age]
        for reg in expired:
            self.cancel_pending(reg)
        for reg in [r for r, (_, ts) in self._asserted.items() if now - ts >= ASSERT_SECONDS]:
            del self._asserted[reg]
        return expired

    def asserted(self) -> dict[int, int]:
        return {r: v for r, (v, _) in self._asserted.items()}

    def pending(self) -> dict[int, int]:
        return {r: v for r, (v, _, _) in self._pending.items()}

    def _resolve(self, reg: int, ok: bool) -> None:
        pending = self._pending.pop(reg, None)
        if pending and not pending[2].done():
            pending[2].set_result(ok)
