"""A switch stack as UniFi models it (docs/protocol.md, "Stacking"), for the backends that present one: the simulated
switch (dragoman.Ports) and the Catalyst (cisco.CiscoBackend).

Inside a backend ports are numbered through the whole stack (unit 2's first port follows unit 1's last). unit_id and
port_idx exist only at the edges: the inform, the controller's `stack.N.` settings, its commands and its port
overrides.
"""

import re

import capabilities


def stack_settings(cfg_kv, units):
    """{unit_id: {key: value}} from a parsed system_cfg: `stack.N.` keys are unit N's, without the prefix. Keys
    without one are taken as unit 1's (assumed), which its `stack.1.` keys override."""
    out = {unit: {} for unit in range(1, units + 1)}
    out[1].update({k: v for k, v in cfg_kv.items() if not k.startswith("stack.")})
    for key, value in cfg_kv.items():
        m = re.fullmatch(r"stack\.(\d+)\.(.+)", key)
        if m and int(m.group(1)) in out:
            out[int(m.group(1))][m.group(2)] = value
    return out


class Stacked:
    """Mixed into a Backend, ahead of it. `unit_sizes` is the number of ports of each unit, unit 1 first; a backend
    with more than one unit also has unit_mac(unit) (units 2 up) and unit_poe_budget(unit)."""

    stack_units = 1
    unit_sizes = ()

    def place(self, port):
        """(unit_id, port_idx) of a port numbered through the stack."""
        for unit, size in enumerate(self.unit_sizes, start=1):
            if port <= size:
                return unit, port
            port -= size
        return len(self.unit_sizes) + 1, port

    def stack_port(self, port, unit_id):
        """A command's port and optional unit_id (absent: unit 1, assumed) as a port number through the stack, or
        None when the stack has no such port. An ordinary switch ignores unit_id."""
        if self.stack_units == 1:
            return port
        try:
            unit = 1 if unit_id is None else int(unit_id)
        except (TypeError, ValueError):
            return None
        if not (1 <= unit <= self.stack_units and 1 <= port <= self.unit_sizes[unit - 1]):
            return None
        return sum(self.unit_sizes[:unit - 1]) + port

    def capabilities(self):
        fields = super().capabilities()
        return capabilities.stack_claim(fields) if self.stack_units > 1 else fields


def stack_inform(body, ports):
    """Turn a stack's inform into UniFi's stack format: one inform, a stack_table row per unit, and every port row's
    unit_id with port_idx from 1 on each unit (docs/protocol.md, "Stacking"). Unit 1 is the device itself, with its
    MAC and serial: Network 10.6.109 made no switch stack of a unit 1 with another MAC."""
    table = []
    for unit in range(1, ports.stack_units + 1):
        used = sum(float(r.get("poe_power") or 0) for r in body["port_table"] if ports.place(r["port_idx"])[0] == unit)
        mac = body["mac"] if unit == 1 else ports.unit_mac(unit)
        entry = {"unit_id": unit, "role": {1: "controller", 2: "backup"}.get(unit, "member"), "mac": mac,
                 "serial": mac.replace(":", "").upper(), "version": body["version"],
                 "total_max_power": ports.unit_poe_budget(unit)}
        if used:
            entry["poe_power_used"] = f"{used:.2f}"
        table.append(entry)
    rows = []
    for row in body["port_table"]:
        row = dict(row)   # a backend may keep its rows, numbered through the stack
        row["unit_id"], row["port_idx"] = ports.place(row["port_idx"])
        if "aggregated_by" in row:
            row["aggregated_by"] = ports.place(row["aggregated_by"])[1]
        rows.append(row)
    body["port_table"] = rows
    if body.get("lldp_table"):
        neighbours = []
        for entry in body["lldp_table"]:
            unit, idx = ports.place(entry["local_port_idx"])
            neighbours.append(dict(entry, unit_id=unit, local_port_idx=idx, local_port_name=f"Port {idx}"))
        body["lldp_table"] = neighbours
    body.update(stack_unit=1, stack_table=table, stack_neighbor_table=[])
    return body
