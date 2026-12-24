# Changelog

## 1.1.4

- A preset command for a zone in standby no longer hands the base its own "setpoint not
  applicable" value (`0x8116`) back as a setpoint. The zone's last real setpoint is served with
  the command instead, or nothing if none is known. Precaution: one zone came out of standby
  with a 26 °C setpoint nobody had set, during a burst of preset commands.

## 1.1.3

- Fixes setpoint and preset changes from Home Assistant being undone a second later (regression
  in 1.1.2). A command is now served to the base together with the zone's other register, and
  kept for up to 12 s until the base announces the new value; older values the base announces
  in the meantime no longer cancel it.

## 1.1.2

Fixes zones taking the setpoint of another zone ("phantom" changes, a few per day). An FC3
answer does not say which register it carries, so one that reaches the base late is applied
to the zone the base is reading by then.

- Zone state and setpoint registers are now served as `0` ("no data") unless Home Assistant has
  a command for them; the base's own values are no longer echoed back. A command is served
  until the base announces the register again.
- A read request with later bus traffic already queued behind it is dropped instead of answered
  late. Diagnostics list these (`stale_reads`) and the commands being served (`asserted`).

## 1.1.1

- Setpoints are rounded to the thermostats' 0.5 °C step before they are sent (22.3 → 22.5,
  22.2 → 22.0). The UI already moved in 0.5 steps, but service calls from automations, scripts
  or the API sent any value to the base.

## 1.1.0

- **Security**: the SYSBUS server accepts connections only from the RS485 converter. Its IP
  address is detected during setup (confirm it in the topology step) and can be changed in the
  options. Other peers are disconnected, logged once and listed in the diagnostics.
- Existing entries learn the converter address from the first connection carrying base traffic
  after the update, store it and show a notification.

## 1.0.1

- Global climate state shows **Mixed** instead of *unknown* when the base writes `0` to register 2
  (zones no longer share one state, e.g. one zone changed in the REHAU app). It cannot be selected.
- Docs: a global state change made in the REHAU app *is* broadcast by the base (tested on a real
  installation for issue #1); note about automations that put presets back, which look like the
  integration undoing app changes.

## 1.0.0

First release of the direct-SYSBUS version. Replaces the REST add-on + integration v0.3.

- Built-in Modbus TCP slave (units 240/241 + broadcast); no add-on, no REST, no SQLite.
- Push updates; commands confirmed by the base's read (or an error after 15 s).
- Zone command registers never replayed after a restart; optional re-send of global mode/state.
- Pending-command protection against older broadcasts.
- Setup flow listens on the bus and pre-fills zones, mixed circuits, pumps and dehumidifiers.
- Options flow (port, topology, staleness, global restore) showing what is seen on the bus.
- Error/warning/hint flags read from registers 3/4/5 (the base never writes 6).
- New: SYSBUS connection binary sensor, extra pumps, dehumidifiers, diagnostic register N+3, diagnostics download.
- Climate entity supports the `native_*` API of Home Assistant 2026.11 and the older one.
- Translations: English, Portuguese, Italian.
- Automatic migration of v0.3 config entries (same unique IDs and entity IDs; listens on 5020 until the add-on is removed).
