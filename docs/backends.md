# Adding a backend

A backend is the part of the agent that knows one kind of switch: it reads the switch for the inform and turns the
controller's `system_cfg` into the switch's own configuration. The agent around it (inform, adoption, lifecycle,
capability claims, the heartbeat) is the same for every switch. Five exist: the simulated switch (`Ports` in
`agent/dragoman.py`, `DEVICE_BACKEND=sim`), the Catalyst (`agent/cisco.py`, `DEVICE_BACKEND=cisco`, `docs/cisco.md`),
MikroTik (`agent/routeros.py`, `routeros`, `docs/routeros.md`), Juniper (`agent/junos.py`, `junos`, `docs/junos.md`) and
read-only SNMP (`agent/snmp.py`, `snmp`, `docs/snmp.md`). This page is the checklist for
another.

## The interface

A backend subclasses `Backend` in `agent/backend.py`, whose docstrings are the reference; `docs/protocol.md`,
"Backends", has the table of members. `dragoman.main()` makes one backend object and calls it from the inform
loop. Three methods are abstract:

| Member | Called | Returns |
|---|---|---|
| `tick()` | before every inform | nothing; time to refresh what changes |
| `table()` | every inform | the port table: one dict per UniFi port, fields as `Ports.table()` and `docs/protocol.md` (PoE fields are added by the agent from the PoE hooks) |
| `apply(system_cfg)` | each new config, and the saved one at start | `True` when the switch took it; `False` for refused lines, `None` for a push that broke off, `lifecycle.HELD` for a held first push. Only after `True` is the cfgversion reported |

Everything else has a default that claims nothing and does nothing, and logs that it did nothing: `features` and
`limits` (the claims; `capabilities()` computes the inform's bits from them alone), `optional` and `withhold()`
(what `DEVICE_FEATURES_OFF` may take away: list a feature in `optional` only if the backend leaves the switch alone
when its keys do not arrive), `system()`, `lldp()`,
`environment()`, `adopted()`, `adopt_guard(login, url)`, `reboot(reply)`, `shell`, `table_stale`, the command hooks
`command()` dispatches to (`locate`, `power_cycle`, `port_recovery`, `clear_counters`, `block_client`),
`blocked_sta()`, and the PoE hooks (`poe_ports`, `poe_budget`, `poe_status`, `set_poe_mode`, `apply_poe`).

Raise from `__init__` for a configuration the backend cannot run with; anything `apply()` raises is caught, logged
and reported to the controller as a failed config.

## The shared base

A new backend is shorter on `polled.PolledBackend` (`agent/polled.py`), as the MikroTik and Juniper ones are. `portcfg.parse()` turns
the `system_cfg` into plain port settings (name, on or off, native and tagged VLANs, edge, BPDU guard), and the
backend reads its switch into the same shape. The base then compares the two, holds the first push, seeds the
controller, repairs drift and handles a switch that stops answering. The backend implements three methods:

| Method | Returns |
|---|---|
| `read_state()` | the port table, `system()`, `lldp()` and `environment()`, read now |
| `read_config()` | the switch's configuration as a `portcfg.Config` |
| `push(want, live)` | `True` once the switch runs `want`, read back over a new connection; it must undo a change that cuts the agent off |

A backend that cannot change its switch sets `read_only`: every config is then only compared and logged. `fit(want,
notes)` is for where the switch cannot do everything `portcfg.Port` can say: it returns what the switch gets instead.

## Stacks

A backend that presents a switch stack puts `stack.Stacked` (`agent/stack.py`) ahead of its base class and sets
`stack_units` and `unit_sizes`; with more than one unit it also provides `unit_mac(unit)` and
`unit_poe_budget(unit)`. Inside the backend ports stay numbered through the stack; `unit_id` appears only in the
inform, the controller's `stack.N.` settings, its commands and its port overrides. The simulated switch and the
Catalyst backend (`docs/cisco.md`, "Stacks"; not proven on hardware) do this.

## Checklist

1. A module `agent/<name>.py` with the backend class, and feature modules `agent/<name>_*.py` as `cisco_*.py` are:
   pure translators from parsed `system_cfg` to the switch's commands, tested without hardware.
2. Selection in `dragoman.main()` by `DEVICE_BACKEND`, imported there so the other backends never load it.
3. Its settings in `agent/settings.py`: a `Setting` per variable with `scope` the backend's name, required ones
   marked, secrets marked, the backend's name added to the `DEVICE_BACKEND` choice; then `python3 tools/env-table.py`.
   `tests/test_settings.py` fails for a variable the code reads that is not there.
4. `features`: claim a feature only once the switch does it, removal included (setting it back to default in the
   controller must undo it on the switch). A feature the hardware cannot do in hardware is left out and documented,
   never claimed to make a control appear.
5. Drift: if the switch can be changed behind the agent's back, read its configuration back and re-apply the
   controller's (`cisco_drift.py` is the pattern).
6. Identity: pin whatever the switch presents (TLS certificate, SSH host key) on first use, as `pin.py` does.
7. Tests in `tests/test_<name>*.py`, fixtures from the real switch with addresses and serials replaced.
8. `docs/<name>.md`: what is translated to what, proven on which model and firmware, and what is not supported.
9. The image needs nothing new unless the backend needs a Python package: add it to `agent/requirements.in` and
   regenerate `agent/requirements.txt` with its hashes (the header of `requirements.in` says how).
