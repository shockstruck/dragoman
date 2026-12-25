# Catalyst backend

`agent/cisco.py` (`DEVICE_BACKEND=cisco`) puts a Cisco Catalyst behind the agent. Tested on a 3850-24T and a
3850-12XS on IOS-XE 16.12.07. The Catalyst keeps its own OS; the agent talks to its management port.

## Read

On every inform, over RESTCONF (`Cisco-IOS-XE-interfaces-oper`, see Telemetry below): link, speed, duplex, flow
control, MTU and every counter of each mapped port. Also `Cisco-IOS-XE-matm-oper` (dynamic MAC entries; it names ports short, `Gi1/0/11`, the interface list
long, `GigabitEthernet1/0/11`), and once a minute `Cisco-IOS-XE-lldp-oper` (neighbours from
`lldp-intf-details`, which has the neighbour's chassis MAC; `lldp-entry` does not), `device-hardware-oper` (uptime, as
`current-time` minus `boot-time`: both are on the switch's clock, which is often wrong), `process-cpu-oper`,
`memory-oper`. Spanning-tree state per port, err-disabled ports, storm-control and port-security state and the
port-channels, once a minute in one SSH session (below).

A MAC entry carries no learn time on a Catalyst: it is reported with `age` 0 and the agent's tracker adds
`uptime`, the time since it first saw the address on that port (`docs/protocol.md`, "MAC table times"). A failed
MAC table read reports the last one read, so the clients do not look gone and then reconnected.

The uplink is `CISCO_UPLINK`, or else the up port with the most learned MACs.

## Telemetry

`agent/cisco_telemetry.py` fills the inform with what the switch reports. Every path was read on a 3850-24T (DAC in
`Te1/1/3`, live links) and a 3850-12XS (no links, no modules) on IOS-XE 16.12.07.

| Inform field | Source (RESTCONF, `/restconf/data/`) | Notes |
|---|---|---|
| port `up`, `enable`, `speed`, `full_duplex`, `flowctrl_rx/tx`, `jumbo` | `Cisco-IOS-XE-interfaces-oper:interfaces/interface?fields=name;admin-status;oper-status;last-change;speed;mtu;statistics;ether-state` | Up is `oper-status: if-oper-state-ready`. Speed is `ether-state/negotiated-port-speed` (`speed-1gb`); the `speed` leaf is a nominal 1.024 Gbit/s on a gigabit port. Jumbo = MTU above 1500. One read, 1.9 s on the 24T (the ietf-interfaces read it replaces took 6 s); it is the only read made on every inform |
| port counters | same, `statistics` | In/out octets, packet kinds, discards, errors |
| `link_down_count` | same, `last-change` and `statistics/num-flaps` | `num-flaps` stayed 0 on every port seen, including one whose link had changed, and an admin shutdown of a never-linked port did not move it. The agent therefore also counts, across informs, an up-to-down change or a moved `last-change` on a port that stays up; the larger number is reported, from zero at agent start. `last-change` carries a different sub-second part on every read, so only whole seconds are compared. A link cycled between two informs that left no trace in `last-change` would be missed; `num-flaps` was never seen to count a real flap, so this is unproven on a switch with a link to pull |
| port `media`, `speed_caps`, `autoneg` | the interface's name and `CISCO_MGIG_PORTS` | `GigabitEthernet`: `GE`/1048623. `TenGigabitEthernet`: `SFP+`/1048928, `autoneg` false; one named in `CISCO_MGIG_PORTS`: `10GE`/1049064, `autoneg` true (Multigigabit ports, below) |
| `sfp_found`, `sfp_vendor`, `sfp_part`, `sfp_serial`, `sfp_rev`, `sfp_compliance` | `Cisco-IOS-XE-transceiver-oper:transceiver-oper-data` (cached 60 s) | Only modules with `present: true`; the DAC reads vendor `OEM`, part `SFP-H10GB-CU3M`, compliance `SFP-10GBase-CX1` shown as `10GBASE-CX1`. An empty cage reports `sfp_found: false`. A switch with no modules answers 204 with an empty body |
| `sfp_temperature`, `sfp_txpower`, `sfp_rxpower`, `sfp_current` | same, `internal-temp`, `output-power/instant`, `input-power/instant`, `laser-bias-current/instant` | Left out when all four read 0.0, which is what the DAC reports (`show interfaces transceiver detail`: "Diagnostic Monitoring is not implemented"). **Not proven:** no optic with DOM was at hand, so the units (dBm, mA) are the CLI's, and the model has no supply voltage (`sfp_voltage` is never sent) |
| `general_temperature`, `has_temperature`, `overheating` | `Cisco-IOS-XE-environment-oper:environment-sensors` (cached 30 s) | The hotter of the inlet and outlet air sensors (32 C against 22 C inlet and 39 C ASIC hotspot on the 24T). `overheating` is any temperature sensor RED. The hotspot has its own limits (yellow 105 C) and is not shown as the temperature |
| `has_fan` | same, sensors named `FAN - ...` | Present on both. `fan_level` is not sent: the 3850 reports no fan speed (environment-oper has state `Normal` only; platform-oper's fan `speed` property reads `0C` and so does every power-supply property), so no number is invented. Fan state changes are not forwarded: UniFi's inform has no field for a failed fan |
| `total_max_power` | with `CISCO_POE_PORTS`, `show power inline` (SSH) | `backend.poe_budget()` (PoE, below); without the setting 0: a supply rating is not a PoE budget |

### Multigigabit ports

A `TenGigabitEthernet` port can be an SFP+ cage (3850-12XS) or multigigabit copper (WS-C3850-12X48U, 24XU), and the
name does not say which. `CISCO_MGIG_PORTS` names the copper ones, in the same form as `CISCO_PORTS`:

    CISCO_PORTS=Gi1/0/1-36,Te1/0/37-48,Te1/1/1-4
    CISCO_MGIG_PORTS=Te1/0/37-48

A named port is reported as `media: "10GE"`, `speed_caps` 1049064 (100M, 1G, 2.5G, 5G and 10G full duplex and
autonegotiation; no 10M, as Cisco's data sheet lists these ports as 100M to 10G), `autoneg` true and no `sfp_*`
field. Every port named must be a `TenGigabitEthernet` port in `CISCO_PORTS`, or the agent does not start. Unset,
every `TenGigabitEthernet` port is reported as SFP+. A speed forced in UniFi on any `TenGigabitEthernet` port is
logged and not sent, because the values IOS takes above 2.5G are not confirmed.

The IOS XE 16.12.15 model has no negotiated-speed value for 2.5G or 5G, so the interface's `speed` is used instead
for those rates. Whether a 3850 puts the real link rate there is **not proven on hardware**.

**Not proven on hardware:** no multigigabit Catalyst has run this, and no controller has been shown these ports.

### Network module ports

A 3850's uplink ports depend on its network module. Map the names Cisco's hardware installation guide gives for it
(switch 1 shown; the second switch of a stack is `2/1/x`), and leave them out of `CISCO_MGIG_PORTS`:

| Module | In `CISCO_PORTS` |
|---|---|
| C3850-NM-4-1G | `Gi1/1/1-4` (reported as gigabit copper, `GE`, though they are SFP slots) |
| C3850-NM-2-10G | `Gi1/1/1-2,Te1/1/3-4` |
| C3850-NM-4-10G | `Te1/1/1-4` |
| C3850-NM-8-10G | `Te1/1/1-8` |
| C3850-NM-2-40G | with 4x10G breakout cables `Te1/1/1-8`; its 40G ports (`FortyGigabitEthernet`) cannot be mapped |

Only the C3850-NM-2-10G's 10G slots have been run (on a 3850-24T). The other rows are from Cisco's guide and are
**not proven on hardware**.

Power supplies (`Power Supply A/B`: `Normal`, or `Shutdown` with no input) have no place in a UniFi inform that we
know of; a supply changing state is logged by the agent. On both tested switches supply A is `Shutdown`: one supply
fitted.

Still not read, so still made up: `autoneg` (the oper
`auto-negotiate` leaf says `false` for a gigabit port that `show interfaces status` shows as `a-full a-1000`, so it
is not trusted). `dot1x_mode` and `dot1x_status` come from the controller's config and `show authentication
sessions` (802.1X, below). `satisfaction` is computed from the counters, `anomalies` and `error_disabled` come from
the CLI (Alerts and aggregation state, below), and the capability masks from what the translator honours
(`docs/protocol.md`, "Capabilities": the Catalyst claims `fw_caps` 1025, `feature_caps` 68690943, `stp_caps` 3,
`storm_control_caps` 1, `vlan_caps` 6, `sys_error_caps` 2 for its sensor-backed `overheating`, channels up to half
its mapped ports and at most 32 (the limit is **not proven on hardware**), 64 routed networks, 256 routes and 64
IPv4 ACL rules).

Found while checking counters, not fixed here: on IOS-XE 16.12 the oper model's `in-unicast-pkts` is the total of
packets received (it equals the CLI's "packets input"), and `in-broadcast-pkts` includes the multicasts (CLI:
"Received 1291 broadcasts (639 multicasts)"); the same holds for output. The agent adds the three, so `rx_packets`
and `tx_packets` are too high by the broadcasts and multicasts, and `rx_broadcast` / `tx_broadcast` include the
multicasts. Seen on both switches.

The inform is built from reads that are cached or run in about two seconds, so a slow or failed read costs one
poll's data, not the inform: a failed interface read re-sends the previous table, and a failed environment or
module read keeps its last good answer and is not retried until its cache expires.

## Write

Numbers and addresses from the controller are checked before they reach a command (`cisco_num.py`): a whole number
is ASCII digits only and in its range (a VLAN id 1-4094, a lag, a mirror source, a RADIUS port, an idle timeout, a
lease time), an address is an IPv4 address. A bad value skips that one setting or VLAN with a note in the log; the
rest of the config is still translated.

Each `system_cfg` is translated (`render()`), compared with the switch's running config, and only the blocks
the switch does not run are sent as IOS commands over SSH (`cisco_session.py`, below). The record of the last push
(`cisco-applied.json` in the state directory) adds what the running config cannot say: which VLANs, port-channels
and SPAN sessions the agent made, so it removes those when the controller drops them (`docs/seed.md`,
"Reconciling against the running config"). A block with an IOS error keeps the switch's lines as its record, so it
is sent again with the next config or drift check; the blocks that went through are recorded. A push that breaks
off records nothing; the next drift check finds what is missing or left over (removals included, see Drift).
`CISCO_APPLY=0` logs the commands instead.

The first config after an adoption is held until it matches the switch, and the agent writes the switch's own
port settings into the controller to get there (`docs/seed.md`).

The agent reports a config's cfgversion to the controller only when the push went through whole (`apply()`
returns True; `CISCO_APPLY=0` counts as that). After refused lines (False) or a broken-off push (None) it keeps
reporting the previous one, the controller shows the switch as Provisioning and offers the config again, and the
agent pushes it again after 30 s, then 60, 120, ... up to 10 minutes (`docs/protocol.md`, "Lifecycle").

| UniFi | IOS |
|---|---|
| VLAN networks | `vlan N` (removed again with `no vlan N` when they go) |
| Port with nothing tagged | `switchport mode access`, `switchport access vlan <native>`, trunk lines cleared |
| Port with tagged VLANs | `switchport mode trunk`, `switchport trunk native vlan <native>`, `switchport trunk allowed vlan <native,tagged>`, access VLAN cleared |
| Port name | `description`, printable ASCII only and without `?` (typed on a vty, `?` calls up IOS's help and the line's echo never comes back), 200 characters at most; UniFi's defaults "Port N" / "SFP+ N" become `no description` |
| Port with no untagged VLAN (native "None") | not translated: IOS has no trunk without a native VLAN, so the port's VLAN and spanning-tree lines stay as they are; logged |
| Forced speed and duplex (gigabit ports) | `speed 10/100/1000`, `duplex full/half`; anything else logged, port left on auto |
| Forced speed (`TenGigabitEthernet` ports) | not translated: logged, and the port's speed stays as the switch has it (**not proven on hardware**) |
| Spanning tree | global mode and priority, per-port portfast, BPDU guard and filter (below) |
| Device name (`resolv.host.1.name`) | `hostname` (see Port policy) |
| Storm control, isolation, port security | see Port policy |
| Aggregation (`opmode=aggregate`, `lag=<id>`) | `interface Port-channel<id>` carrying the master's VLAN and spanning-tree lines; each member gets the same VLAN lines plus `channel-group <id> mode active` (below) |
| Mirror (`opmode=mirror`, `mirror_port=<src>` on the destination) | `monitor session <dst port number> source interface <src> both` and `destination interface <dst>` |
| Port disabled (`switch.port.N.status=disabled`) | `shutdown`; every other port gets `no shutdown` |
| Jumbo frames | `system mtu 9198`, off: `system mtu 1500` |
| DHCP snooping | `no ip dhcp snooping vlan 1-4094`, `ip dhcp snooping vlan <carried VLANs>`, `no ip dhcp snooping information option`, `ip dhcp snooping`, `ip dhcp snooping trust` on the uplink (an aggregated uplink: its port-channel and every member); off, or with no valid `CISCO_UPLINK`: `no ip dhcp snooping`, `no ip dhcp snooping vlan 1-4094` |
| IGMP snooping per VLAN | `ip igmp snooping vlan N`, `immediate-leave`, the querier with its address and timers, multicast router ports, each also undone (Multicast and blocked clients, below) |
| Blocked clients (`blocked_sta`, `block-sta` / `unblock-sta`) | `mac address-table static <mac> vlan N drop` in every VLAN of the config (below) |
| Voice VLAN, LLDP-MED, egress rate limit, loop protection | `switchport voice vlan`, `lldp med-tlv-select`, a shaping policy per port, `keepalive` (see Edge ports) |
| 802.1X and its RADIUS servers | `radius server unifi-N`, `aaa group server radius unifi`, `aaa authentication dot1x default group unifi`, `dot1x system-auth-control`, per port `authentication ...`, `mab`, `dot1x pae authenticator` (see 802.1X) |
| Networks routed on the switch, switch static routes, DHCP server and relay, Isolate Network | `ip routing`, an SVI per network, `ip route`, `ip dhcp pool`, `ip helper-address`, an isolation access list (Layer 3, below) |
| Switch ACL rules (IPv4) | the access list `UNIFI-ACL` on every mapped port and port-channel, inbound (Switch ACL rules, below) |
| (always) | `lldp run`; `switchport nonegotiate` on every port (no DTP toward UniFi switches) |

PoE lines (`poe=…`) are translated only for the ports of `CISCO_POE_PORTS` (PoE, below); without the setting they
are ignored and no `power inline` line is written. Logged, not translated yet: DHCP guard server addresses (IOS trusts ports, not servers;
snooping with the uplink trusted is the nearest match), MAC ACL rules and QoS profiles (neither is claimed; below)
and the IGMP settings listed under Multicast.

### PoE

**Not proven on hardware:** neither tested Catalyst has PoE. The commands and the `show power inline` layout are
from Cisco's Catalyst 3850 command reference (IOS-XE 16.12) and have only run against a fake IOS.

`CISCO_POE_PORTS` names the ports that supply PoE, in the same form as `CISCO_PORTS`, each of them in it:

    CISCO_PORTS=Gi1/0/1-36,Te1/0/37-48,Te1/1/1-4
    CISCO_POE_PORTS=Gi1/0/1-36,Te1/0/37-48

Unset (the default) the backend reports no PoE and writes no `power inline` line. Name only ports that have PoE:
the controller offers its PoE settings on every port named. To UniFi each is an 802.3af/at port (`poe_caps` 3).
Cisco's UPOE (60 W) is not 802.3bt, so no bt bit is claimed.

**Read** once a minute, in the SSH session that reads spanning tree, and again after a push:

| Inform field | From `show power inline` |
|---|---|
| `poe_mode` | Admin `off` is off; `auto` and `static` are auto |
| `poe_enable`, `poe_good` | Oper `on` (not `off`, `faulty` or `power-deny`) |
| `poe_class` | Class; `Unknown` for `n/a` |
| `poe_power`, `poe_power_used` | Power, while Oper is `on`: the watts IOS **allocates** to the device, not a measured draw |
| `total_max_power` | Available, added up over the stack members that hold a port of `CISCO_POE_PORTS` |

The command gives no voltage or current, so `poe_voltage` and `poe_current` are not sent. A read that fails or that
IOS refuses keeps the last answer.

**Write**, in the port's own block, so dry run, retries and drift checks apply as to other port settings:

| UniFi PoE mode | IOS |
|---|---|
| Off | `power inline never` |
| PoE+ (auto) | `power inline auto` |
| Passive 24 V, passthrough | refused and logged; the port is left as it was |

- A hand-made `power inline static` line, or `auto` with a limit (`max`), already is UniFi's auto and is not
  rewritten. Off replaces it, and auto after that writes plain `power inline auto`.
- IOS leaves the default out of the running config: a port with no line is auto.
- A port the switch has at `never` while the controller says auto holds the first push after an adoption, and `off`
  is seeded into the controller (`docs/seed.md`).
- After that first push too: a port at `never` that the agent never wrote a PoE line for (PoE ports added to an
  agent that was already applying) stays off, with a note in the log. Set it to Off in UniFi, or turn it on at the
  switch. A hand change on a port the agent has set is put back.
- Removing a port from `CISCO_POE_PORTS` leaves its line as it is.

**Power-cycle** of a port of `CISCO_POE_PORTS`: the agent reads the port's line, sends `power inline never`, waits
`CISCO_POWERCYCLE_PAUSE` seconds and puts back exactly that line (`power inline auto` when there was none), off and
on each in its own session. Refused on the uplink, on a port whose PoE is off, before the port table and PoE state
have been read, and with `CISCO_APPLY=0`. The line is written to `cisco-powercycle.json` in the state directory
before the power goes off. If it cannot be put back (three attempts), the agent logs `PORT MAY BE WITHOUT POWER`
and tries again every minute, after a restart too, and the next push or drift check restores the same line. Turning
the port Off in UniFi ends the retries.

### Withheld features

`DEVICE_FEATURES_OFF` takes features the operator does not want the agent to manage on this switch, e.g. 802.1X on a
switch whose ports must never close, or loop protection where IOS's own keepalive should stay as it is. The agent
does not claim them, so the controller does not offer them for this device and sends nothing for them, and
`render()` skips their translators: nothing is written for them and nothing removed, including lines typed by hand
and objects the agent made while it still claimed them. Withholding a feature that was in use leaves it running as
it is: routing keeps its SVIs, routes, pools and the VLANs under its SVIs; the ACL keeps its access groups; the
egress limits keep their policies and attachments; IGMP snooping keeps every per-VLAN line. The applied record keeps
that feature's blocks as they were, so the agent still knows what it made once the feature is claimed again. The
Catalyst can withhold `lldp-med` (with the voice VLAN, which the controller sends even without that claim),
`egress-rate-limit`, `loop-protection`, `dot1x`, `l3-routing`, `acl-ip` and `igmp-snooping` (which takes
`igmp-snooping-advanced` with it: no IGMP line, querier or multicast router port is written, and the switch keeps
its own snooping, IOS's default being on in every VLAN). The older features cannot be withheld: their translators
write the IOS default when the controller sends nothing (a port with no storm control gets none), so withholding
them would not leave the switch alone. The settings check refuses any other name before the agent starts.

Two claims also go by themselves: 802.1X without `CISCO_UPLINK` (802.1X), routing on a switch not managed out of
band (Management, above).

Not saved by default: saving is the operator's decision. With `CISCO_SAVE=1` the agent runs `write memory` after
every push IOS took without an error, never after a partial one. Unsaved, a reboot returns the switch to its
startup config; the agent notices and pushes everything again (Drift, below).

On a switch whose uplink is a UniFi switch, turn off `lldp transmit` and `cdp enable` on the uplink: otherwise the
UniFi switch lists the Catalyst's chassis MAC as an unknown neighbour. The agent still reads the UniFi switch from
LLDP (receive stays on). One port MAC remains visible to the controller as a client without an IP: the source of
the Catalyst's spanning-tree frames on the uplink.

Under rapid-PVST the Catalyst agrees with UniFi's RSTP only on VLAN 1 and is its own root for every other VLAN;
harmless on a single link, wrong with two. Use `CISCO_STP_MODE=mst` on a Catalyst with more than one path to UniFi
switches.

## Management

`agent/cisco_mgmt.py`. What the agent may write depends on how it reaches the switch, so it reads that from the
running config before its first push and again with every later read (logged once as `management: ...`):

- **Out of band** (`CISCO_HOST` is the address of an interface in a VRF: GigabitEthernet0/0 in Mgmt-vrf, as
  `cisco/base-config.txt` sets it). Gi0/0 is never in the port map, and nothing the agent writes (front ports,
  VLANs, SVIs, the global routing table, port ACLs) is on that path. This is the setup to use: every feature is
  claimed.
- **In band** (`CISCO_HOST` is an address in the global routing table, an SVI or a routed port), or **unknown**
  (the address is on no interface: NAT, or a name that does not resolve). Then:
  - layer 3 routing is neither claimed nor translated (it is treated as withheld, below): `ip routing` makes IOS
    ignore `ip default-gateway`, often the switch's only way back to an agent on another subnet, and the transit's
    default route only works once the operator carries VLAN 4040 on the uplink. The claim goes when the agent
    finds this, with a warning, and the controller stops offering routing for the device;
  - `UNIFI-ACL` starts with `permit tcp any host <address> eq 22` and `eq 443` for the management address (unknown:
    every global-table address of the switch), so no UniFi ACL rule can cut the agent off from SSH and RESTCONF.
- **Whatever the setup**, an SVI the switch has and the applied record does not say the agent made (a management
  SVI, anything typed by hand) is never rewritten or removed: a network UniFi routes on that VLAN is logged and not
  routed by the agent. The same for `ip routing` set before the agent wanted it: the agent never writes or removes
  it. Delete such an SVI by hand to let UniFi route its VLAN. A state directory that starts empty (a new volume)
  therefore treats the agent's own earlier SVIs as hand-made.

Until the running config has been read once (the switch did not answer at start), the agent renders as if in
band and unknown: no routing, the ACL keeping `CISCO_HOST` open; nothing is pushed until it can read the switch
anyway.

Read at start on both test Catalysts (December 2026): `management: ... is managed out of band
(GigabitEthernet0/0, vrf Mgmt-vrf)`.

## Aggregation and mirroring

`agent/cisco_lagmirror.py`. Proved on the 3850-12XS (IOS-XE 16.12.07), two ports in a channel with no links up.

- The port-channel number is UniFi's lag id (IOS allows 1-128). The lowest member is the master: its VLAN settings
  go on the channel and on every member, so the members match the channel when they join. Spanning tree runs on
  the channel, so the master's edge and BPDU settings go on the channel too.
- Order of the commands: SPAN sessions that changed are removed, port-channels are built, member ports are written
  (`channel-group` last), then port-channels that are gone are deleted, then SPAN sessions are added.
- Joining: `channel-group N mode active` creates `Port-channelN` by itself if it is missing, and the new bundle
  shows `Po1(SD)` with the members `(D)` while no link is up. A change typed on the channel (the allowed VLAN list)
  reaches the members; one typed on a member does not, and IOS accepts a mismatch without an error (what a mismatched
  member does once its link is up was not tested), which is why the agent writes the same lines to both.
- Leaving: `no interface Port-channelN` alone leaves every member in `shutdown`. The agent therefore sends
  `no channel-group` on each member first, which leaves them up and keeping their own VLAN lines, then removes the
  channel. A member that moves to another lag is released first, because IOS keeps the old group until told.
  Since every config is compared with the running config (`docs/seed.md`), a `channel-group` on a port the
  controller does not aggregate counts as a difference of that port, so the member is written, led by
  `no channel-group`, before the channel goes. Without that, an early lab run sent
  `no interface Port-channel1` alone (the members' blocks looked unchanged) and IOS shut both members. A channel
  made by hand on mapped ports is therefore undone by the drift check: its members leave it, the channel stays.
- SPAN: `source interface X both` is the default direction and `show running-config` prints it as
  `source interface X`. A second `source` line adds a source, it does not replace one, so a changed session is
  removed (`no monitor session N`) and built again. The session number is the destination's UniFi port number,
  which keeps it stable while others come and go. The mirror's destination keeps its normal VLAN lines.
- Not done: LACP timers and load-balance method, mirror direction (the config has no field for it, so `both`), a
  mirror whose source is not a mapped port (logged), and more sessions than the switch allows (IOS refuses; the
  agent retries).

Reporting: from `show etherchannel summary` and `show lacp neighbor`, once a minute (below); until the first read,
from the last applied config. Every member carries `lag_member` and `lag_idx`, each member but the lowest
`aggregated_by` (the lowest member's port number), and the lowest member `aggregate_num_ports`, `lacp_state` (per
member: `member_port`, `speed`, `active` = IOS bundled it, flag `P`) and `partner_system_id` when a partner answered.
A channel made by hand on the switch is reported until the drift check undoes it: it is what the switch does. Link state is each port's own.
Seen on the lab controller (Network 10.6.109) with a scratch agent on the 3850-12XS and a channel on two ports
without links (`Po7(SD)`, members `(D)`): it stored `lag_member`, `aggregate_num_ports` 2 and both `lacp_state`
rows (`active: false`, speed 0), and replaced `aggregated_by` with `false`: the controller computes that field from
its own port overrides, so it only shows an aggregation that UniFi configured. No LACP partner was available, so
`partner_system_id` and an `active: true` row are tested against the documented `show lacp neighbor` layout only.
The simulated switch reports the config-side fields, without `lacp_state`.

## Edge ports

`agent/cisco_edgeport.py`: voice VLAN, LLDP-MED, egress rate limit and loop protection. The keys were read from the
lab controller (10.6.109) with a scratch simulated switch claiming `LLDP_MED`, `EGRESS_RATE_LIMIT` and
`KEEPALIVE_LOOP_PROTECTION` (`tests/fixtures/system_cfg_edgeport_lab.txt`, `docs/protocol.md`).

| UniFi `system_cfg` | IOS |
|---|---|
| `switch.vlan.<slot>.port.N.voice=enabled` on a port whose only tagged VLAN is the voice VLAN | access port: `switchport mode access`, `switchport access vlan <native>`, `switchport voice vlan <voice>` |
| the same on a port that tags other VLANs too, is aggregated or has a MAC filter | the usual trunk, which carries the voice VLAN; not advertised, logged |
| no voice VLAN | `no switchport voice vlan` |
| `switch.port.N.lldpmed.opmode=enabled` / `disabled` | `lldp med-tlv-select network-policy`, `... location`, `... inventory-management` / their `no` forms |
| `switch.port.N.lldpmed.topology_notify=enabled` | logged: an SNMP notification, and the agent runs no SNMP |
| `switch.port.N.egress_rate_limit_kbps=<kbps>` | global `policy-map unifi-egress-port<N>` / `class class-default` / `shape average <kbps x 1000>`, and `service-policy output unifi-egress-port<N>` on the port |
| no egress key (the controller's off form) | `no policy-map unifi-egress-port<N>` for every mapped port without a limit (the `@egress` block) |
| `switch.port.N.keepalive=enabled` / `disabled` | `keepalive 10` / `no keepalive`; globally `errdisable recovery cause loopback` while any port has it, otherwise its `no` form |

A key the controller does not send (a device that claims none of these) leaves the switch's setting alone; with the
claims, it sends `lldpmed.*` and `keepalive` for every port.

Decisions and what IOS does, proven on the 3850-12XS (16.12.07) with the agent's render and push on four ports
(below):

- **Voice VLAN only on an access port.** The controller sends a voice VLAN only beside the same VLAN tagged on the
  port (setting the port's tagged VLANs to none clears its voice network). IOS refuses an LLDP-MED network policy
  on a trunk (`network-policy <n>`: "Command rejected: Network Policy is not supported on a trunk port") and takes
  `switchport voice vlan` on a trunk without using it (Cisco's guide: configuration allowed, not supported). On an
  access port the voice VLAN goes into the port's LLDP-MED network policy (and CDP), and the port passes the same
  frames UniFi's would: native untagged, voice tagged. So a port whose tagged set is exactly its voice VLAN is
  written that way; a port that tags more keeps its trunk and the voice VLAN is not advertised (UniFi's default
  "Allow All" tags every network, so set the port to tag only the voice network for a phone to learn it). A MAC
  filter keeps the trunk too: a secure MAC on an access port binds to one VLAN, which would drop the phone's voice
  frames.
- **Portfast.** `switchport voice vlan` adds `spanning-tree portfast` to a port without it; the spanning-tree lines
  come after it in the block and state UniFi's edge setting outright (`no spanning-tree portfast` takes it off
  again, and `no switchport voice vlan` leaves portfast as it is). With edge `auto` an access port is an edge, as
  with any access port (Spanning tree, above).
- **LLDP-MED** is on by default in IOS (sent once an LLDP-MED endpoint is heard); the running config shows only the
  `no` forms. There is no per-port MED switch other than its TLVs, so off is all three TLVs off (power management is
  not offered on these switches). The controller drops a port's voice VLAN while its LLDP-MED is off.
- **Egress shaping.** One policy per port, named after its UniFi port number, so a change of rate edits the policy
  in place: IOS takes a new `shape average` on a policy attached to a port and the port's target rate follows at
  once (`show policy-map interface`), while attaching a second output policy is refused with "Policy map ... is
  already attached" (no `%`: the push's error check matches it). `no policy-map` of an attached policy detaches it
  without a word, and `no service-policy output` after that is refused ("% policy map ... not configured"), so a
  limit that goes is detached in the policy-undo step that runs before the global blocks, and its policy removed
  in `@egress`. IOS takes `no policy-map` for a policy that does not exist silently, so the block states every
  port's policy outright and needs no record. `shape average` takes 15000 bit/s to 100 Gbit/s; the controller
  allows 64 to 9,999,999 kbit/s. A shaper queues the excess rather than dropping it at once. Only policies named
  `unifi-egress-port<N>` are the agent's: another output policy on a port is left alone, and the agent's attach then
  fails (refused block, retried) until the operator removes theirs. Not measured: the shaped rate under traffic
  (no links on the 12XS).
- **Loop protection is IOS keepalive.** A port with keepalive sends a loopback frame every 10 s; if it comes back,
  IOS err-disables the port with cause `loopback` (`errdisable detect cause loopback` is on by default), which the
  agent reports as UniFi's loop protection (`error_disabled_reason` 1, Alerts below). Recovery: the controller's
  Re-enable, or IOS after 300 s (`errdisable recovery cause loopback`, on while any port has keepalive). It sees a
  loop that brings a port's own frames back to it, as UniFi's keepalive does; a loop between two ports is spanning
  tree's (not tested: the 12XS has no links).
- **Keepalive defaults differ per port.** On a 3850-24T the built-in copper ports Gi1/0/1-24 run keepalive by
  default (`show interfaces`: "Keepalive set (10 sec)", nothing in the running config); the uplink module's
  Gi1/1/x and Te1/1/x, and every port of a 3850-12XS, do not ("Keepalive not set"), and `keepalive` typed there
  shows as `keepalive 10`. The running config cannot tell "default on" from "off", so the agent reads `show
  interfaces | include line protocol|Keepalive` with every running config and writes the implied `keepalive <n>`
  into each port that runs one by default before comparing (`annotate_running`). UniFi's default is loop protection
  off, so a newly adopted 3850-24T's copper ports differ from the controller's defaults; that is a blocking
  difference for the held first push and is seeded into the controller (`port_keepalive_enabled: true`), and the
  recovery line that follows is harmless. An agent that is already applying turns keepalive off on those ports
  once the controller sends `keepalive=disabled` (no traffic is affected; IOS no longer detects a looped port).

Drift: `switchport voice vlan` and `keepalive` are value families (default none, the keepalive read against the
annotated config); the MED lines are on by default, so a missing `no` form is drift as well as a `no` form where
on is wanted. A rule in the comparison came with this: for any line that IOS shows only in its `no` form, a wanted
`no` form the switch does not show is drift. Before, `no ip igmp snooping vlan N` and `no ip dhcp snooping
information option` were never found missing; the first push now counts turning off DHCP option 82 under snooping
as harmless (a plain DHCP server rejects requests that carry it). Unwanted policies of the agent's names are found
in `@egress`, unwanted attachments by the policy undo (as for port security).

Proven on the 3850-12XS (16.12.07), the agent's render, compare and push from a scratch process (its own state
directory, `CISCO_PORTS` limited to Te2/0/5-8 as UniFi ports 1-4, the lab controller's keys): voice VLAN 30 on an
access port, LLDP-MED off on a trunk, a 100 Mbit/s and a 64 kbit/s shaper, keepalive with its recovery line (83
lines; `show policy-map interface` target rate 100000000, `show interfaces` "Keepalive set (10 sec)", `show
errdisable recovery` loopback Enabled); the same config again sent nothing and a drift check found the switch
clean. Then a new rate of 2.5 Gbit/s, one limit and the voice VLAN removed (45 lines, the attachment removed before
its policy). Then hand changes (a MED TLV off, a MED TLV on where off was wanted, an attachment removed, `no
keepalive`, a hand-made `unifi-egress-port1` attached to a port, the recovery line removed): the drift check named
all seven and one push put them back; the next check found it clean. Then everything off (62 lines): the four ports
read exactly as before the test, with no policy and no recovery line left. Not proven, for want of links: a phone
learning its VLAN, a looped port tripping keepalive, the shaped rate under load.

Live on a 3850-24T carrying a server, through a UDM Pro (Network 11.2), on spare ports only (December 2026): a voice
VLAN with a 100 Mbit/s egress limit on one port (`switchport voice vlan 30` on an access port, `show policy-map` cir
100000000), and loop protection claimed with every other copper port set to on in the UDM, so that only the test
port changed (`no keepalive`, "Keepalive not set"; back on: "Keepalive set (10 sec)") and the server's port was not
touched. The UDM 11.2 API drops `voice_networkconf_id` from an override that tags nothing: the voice network has to
be among the port's tagged networks (`tagged_vlan_mgmt: custom`).

## Port disable and site settings

`agent/cisco_site.py` holds the port-disable and site-setting translation. Port disable, MTU and DHCP snooping
render in both their on and off form, so a change back needs no bookkeeping. DHCP snooping needs
`CISCO_UPLINK` naming a mapped port: without a trusted port it would drop every DHCP offer, so the agent logs a
note and renders snooping off instead. On an aggregated uplink the trust goes on the port-channel (IOS keeps a
channel's trust state there) and on every member. The snooping lines (the "late" block) go after the interface
blocks and only if the trusted port's block went through in the same push; a refused trust line holds them back
until the next push. They are sent whole whenever one changes, starting with `no ip dhcp snooping vlan 1-4094`,
because `ip dhcp snooping vlan <list>` adds to IOS's list instead of replacing it. UniFi sends `dhcp_snoop` enabled by default, and
every port but the uplink gets `no ip dhcp snooping trust`, so a trust made by hand is undone: on a switch with a
DHCP server behind any other port, turn DHCP snooping off in UniFi before turning applying on.

Proven on the 3850-12XS (IOS-XE 16.12.07), each command and its undo: `shutdown` / `no shutdown` (status
`disabled`, then `notconnect`), `system mtu 9198` / `1500` (`show system mtu` follows at once, no reload),
`ip dhcp snooping` with a VLAN list that includes VLANs the switch does not have, `no ip dhcp snooping information
option`, `ip dhcp snooping trust`, `no ip dhcp snooping vlan 1-4094`.


## Multicast and blocked clients

`agent/cisco_multicast.py` (IGMP snooping, multicast router ports, the blocked clients' drop entries) and
`agent/blocklist.py` (the controller's list of blocked clients). What the controller sends is in
`docs/protocol.md` ("Multicast", "Blocked clients"); the backend claims `IGMP_SNOOPING_ADVANCED`, without which
the controller sends neither fast leave, nor a querier address, nor router ports.

| UniFi (`switch.vlan.N.*` unless named) | IOS-XE 16.12 |
|---|---|
| `igmp_snooping=true` | `ip igmp snooping vlan V` |
| no IGMP keys for the VLAN, or `false` | `no ip igmp snooping vlan V`, with `immediate-leave`, the querier address and both querier timers negated (IOS keeps them while snooping is off, and after `no vlan V`) |
| `igmp_fastleave` | `ip igmp snooping vlan V immediate-leave` / `no ...` |
| `igmp_querier_status=true` on any VLAN | `ip igmp snooping querier` (global), and `no ip igmp snooping vlan V querier` on every other VLAN of the config; none on any VLAN: `no ip igmp snooping querier` |
| `igmp_querier=<ip>` | `ip igmp snooping vlan V querier address <ip>`; empty: `no ... querier address` and a note (IOS then queries from the VLAN's interface address, and not at all on a VLAN without one) |
| `igmp_maxresponse` | `ip igmp snooping vlan V querier max-response-time <s>` (querier VLANs; 1-25 on both sides) |
| `igmp_groupmembership` | `ip igmp snooping vlan V querier query-interval <(membership - response) / 2>`: UniFi sends the RFC 3376 group membership interval (robustness 2), so its 260 and 10 give 125 s, the RFC default |
| `igmp_mroute_port.K=<port>` | `ip igmp snooping vlan V mrouter interface <Te2/0/9>`; a port in an aggregation: its port-channel |
| `igmp_mroute_lag.K=<lag>` | `ip igmp snooping vlan V mrouter interface Po<lag>` |
| `blocked_sta`, `block-sta`, `unblock-sta` | `mac address-table static <aabb.ccdd.eeff> vlan V drop` for each VLAN of the config, VLAN 1 included |

A VLAN the controller drops altogether gets its IGMP lines put back to the IOS defaults on the next push, since IOS
keeps them after `no vlan V` (the last push says which VLANs the agent set).

Logged, not translated: `forward_unknown_multicast` (flood unknown multicast in the VLAN or not; IOS-XE has no
per-VLAN setting for it, only `switchport block multicast` per port across all its VLANs, and what the 3850 does
with unknown multicast under snooping was not measured: the 12XS has no links), `igmp_supression=false` (IOS's
report suppression is one global setting, on by default), `igmp_mcrtrexpiretime` other than 180 (no IOS setting),
`switch.multicast.forward_unk_mcast_router_ports=false` (IOS always sends multicast to its router ports). Not
claimed, so not sent: `switch.multicast.flood_known_protocols` (`igmp_snoop_caps` FLD_RSV_MCAST; it would need a
static group per protocol, VLAN and port), the query interval and per-port fast leave (`igmp_snoop_caps`
QUERY_INTERVAL and FST_LV_PER_PRT; the 10.6.109 config generator writes no key for either). There is no querier
version key; IOS's snooping querier sends IGMPv2 queries (it takes version 1 or 2 only).

IOS's querier, as found on the 12XS:

- A VLAN's querier runs only while the global `ip igmp snooping querier` is on ("Command did not take effect due
  to reason: IGMP switch querier is globally disabled"); then every VLAN inherits it ("Enabled (state
  inherited)"), and `ip igmp snooping vlan V querier` is that inherited state, not shown in the running config.
  So with any UniFi querier the global querier is on, and the agent writes `no ... vlan V querier` for each VLAN
  of the config that does not query. VLANs the switch has outside the config inherit the querier too; a VLAN
  without an interface address and without a querier address does not query ("IGMP Querier function cannot be
  operationally enabled on some VLANs").
- `ip igmp snooping vlan V querier` is refused while the VLAN has no forwarding port ("vlan is not forwarding"),
  and the VLAN's `no ... querier` stays. `no ip igmp snooping querier` clears every VLAN's `no ... querier`. So a
  VLAN's querier is turned back on with the global querier off and on, followed by the `no` line of each VLAN
  that does not query (`querier_sequence()`); found when the first drift repair left the line in place.
- The running config pads the querier address with spaces, and shows per-VLAN querier timers even at IOS's own
  defaults (`query-interval 60`, `max-response-time 10`).

Multicast router ports and drop entries are set blocks (`mrouter`, `blocked` in the applied record): compared line
by line with the switch's lines in the block's scope, so a line the controller drops is removed (`no <line>`)
and one typed by hand in that scope goes too. The scope is the mapped ports and the agent's port-channels for
router ports, the VLANs of the config for drop entries; the last push adds a channel or VLAN the agent made and
the controller dropped, because IOS keeps `mrouter interface Po1` after `no interface Port-channel1`. Removals go
first, before a VLAN or channel they name is deleted; additions after the VLANs and channels are made. IOS
writes both as typed: the short interface name (`Te2/0/9`, `Po1`), the MAC in dotted form.

Blocked clients: every `setparam` carries the whole list (`blocked_sta`), and a Block or Unblock also arrives as a
`block-sta` / `unblock-sta` command at the next inform, often long before the next `setparam`. The agent takes
both, keeps the list in `blocked-sta.json` in the state directory, and pushes a change at once against the last
config. Until a `setparam` has said what the list is, the switch's drop entries are left as they are. A drop entry
discards frames from and to the address in its VLAN on every port (the source MAC is unicast; IOS refuses a
multicast address with "Only unicast addresses can be configured to be dropped", so the agent refuses those
itself), which is what UniFi's own switches do (a MAC ACL drop with no VLAN, per disunified's reading of an ECS).
The switch's own addresses (`show interfaces | include address is`, read once when a client is first blocked)
are never dropped: a note says so. A drop entry for a VLAN the switch does not have is accepted. A first push held
after an adoption does not wait for drop entries (`docs/seed.md`).

Proven on the 3850-12XS (IOS-XE 16.12.07) with the branch's backend run from a scratch copy in the 12XS agent's
container (its own state directory, ports Te2/0/9-12 mapped, global lines other than VLANs and IGMP filtered out),
fed the keys the lab controller sent (`tests/fixtures/system_cfg_multicast_lab.txt`) with ports 1-2 as router
ports and ports 3-4 an aggregation that is one too, and client `02:00:00:00:b1:01` blocked: 48 lines, no IOS
error; `show ip igmp snooping querier` gave VLAN 30 "Enabled (state inherited)" from 192.0.2.30 and VLAN 1
"Disabled (state configured)", `show ip igmp snooping mrouter` `Te2/0/9(static), Te2/0/10(static), Po1(static)`,
`show mac address-table static` the entry as `STATIC Drop`; a second apply sent nothing. Hand changes (a router
port removed, a drop entry for another address added in VLAN 30, VLAN 30's querier and VLAN 1's snooping turned
back on) were found by the drift check and repaired in 6 lines, after which it found nothing. `block-sta` for a
second address and `unblock-sta` for the first each pushed two lines at once. The config with the IGMP keys,
router ports and aggregation gone and no client blocked removed every line, the router port on `Po1` before the
channel, and left `no ip igmp snooping vlan 1` / `vlan 30`. Ports Te2/0/9-12 and the IGMP lines read the same
before and after the test.

## Port policy

`agent/cisco_portpolicy.py`. What the controller sends was read from a lab controller (10.6): storm control as
`switch.port.N.stormctrl.status=enabled`, `.type=rate|level` and one key per kind that is set (`.bcast`, `.mcast`,
`.ucast`); `rate` is packets per second (0-1488095), `level` a percentage (0-100). Port security as
`switch.port.N.port-security=enabled` plus `port-security.mac.1..n`; the controller sends the key as `disabled` when off.

| UniFi | IOS |
|---|---|
| storm control `rate` | `storm-control {broadcast,multicast} level pps <n>` |
| storm control `level` | `storm-control {broadcast,multicast} level <percent>` |
| storm control unknown unicast (`ucast`) | logged, not translated (below) |
| isolation | `switchport protected` (protected ports reach only unprotected ones, as long as the uplink is not isolated) |
| port security, MAC list | `switchport port-security maximum <n>`, `violation restrict`, one `mac-address` per MAC, then `switchport port-security` |
| device name | `hostname` |

Proved on the 3850-12XS (IOS-XE 16.12.07), and the traps behind the shape of the code:

- The storm-control action stays the default (filter): UniFi drops the excess, it does not shut the port. `no
  storm-control action` alone is "Incomplete command"; the translator never sets an action. With one threshold IOS
  shows rising and falling equal.
- UniFi's `ucast` is unknown-unicast storm control; IOS's `storm-control unicast` counts all unicast, so a UniFi
  limit of 25 pps would throttle a server or uplink port to 25 pps. The agent logs the key and sends nothing
  (an earlier applied `storm-control unicast` line is removed like any other policy line).
- Port security uses `violation restrict` (drop and log). The default, shutdown, would err-disable the port,
  which UniFi never does.
- IOS refuses a `maximum` below the number of secure MACs held, with the message "Maximum is less than number of
  currently secured mac-addresses." - no leading `%`. "Configuration rejected." (a MAC bound to a VLAN the port
  does not carry) is the same. The agent's error check therefore matches those lines as well, or a failed push
  would be recorded as applied.
- So the order is: stale MACs removed, `maximum`, new MACs, and `switchport port-security` last. Removal runs
  before everything else in the push, while the VLANs the MACs name still exist on the port.
- `no switchport port-security` alone leaves `maximum`, `violation` and the MAC lines in the config. Turning a
  feature off therefore sends the negation of each policy line that the switch shows for the port and is no
  longer wanted (`undo()`); on the 12XS a push that turned everything on, changed it and turned it off left no policy line behind
  (the trunk mode of the test ports was put back by hand). The drift check runs the same comparison against the
  lines the switch shows for a port, so policy lines that are on the switch but not wanted (left by a push that
  broke off, or typed by hand, secure MACs included) are reported and removed too.
- On an access port a secure MAC binds to the access VLAN. On a trunk it binds to one VLAN only, so each MAC is
  written once per VLAN the port carries and `maximum` is MACs x VLANs (over 128 lines: native VLAN only, logged).
- Port security on with no valid MAC: IOS has no "allow nobody" (the lowest maximum is 1), so nothing is sent
  and the port stays open; logged. This fails open.
- A UniFi device name is applied as the IOS `hostname`: letters, digits and hyphens, starting with a letter, 63
  characters at most (the controller already strips spaces, dots, underscores and accents, "Core Switch_1.lab é"
  arrives as `CoreSwitch1lab`). The hostname is the CLI prompt: the session (below) takes the new name as the prompt after a
  `hostname` line, and a sanitised name always matches its prompt pattern. Verified live: a push that renamed the
  12XS in the middle of its own command list read every prompt, and a second push renamed it back. Clearing the
  name in UniFi sends the model's default name, which is applied like any other; a name that sanitises to nothing
  leaves the hostname alone.

## 802.1X

`agent/cisco_dot1x.py`. What the controller sends was read from the lab controller (Network 10.6.109) with a scratch
simulated switch claiming 802.1X (`docs/protocol.md`, "Site settings"). The global lines are one block (`@dot1x` in
the applied record), sent whole when any of them changes, because the servers and the group are sub-modes.

| UniFi `system_cfg` | IOS |
|---|---|
| `switch.dot1x.status=enabled` | `aaa authentication dot1x default group unifi`, `dot1x system-auth-control` |
| `switch.radius.auth.N.ip`, `.port`, `.secret` | `radius server unifi-N` with `address ipv4 <ip> auth-port <port> acct-port <port+1>` and `key 0 <secret>`; every server in `aaa group server radius unifi`, in the controller's order |
| `switch.dot1x.dynvlan=enabled` (the RADIUS profile's "RADIUS assigned VLAN") | `aaa authorization network default group unifi` (IOS applies a VLAN from the Access-Accept only with it) |
| `switch.dot1x.guest_vlan=<id>` (the site's Fallback / Unauthorized VLAN) | on access ports that authenticate: `authentication event fail action authorize vlan <id>` and `... no-response ...`. On a trunk: logged, not set (IOS places hosts in VLANs on access ports only). A VLAN the site does not have: logged, not set |
| port `dot1x.mode=force_authorized` (802.1X on, the port not controlled) | nothing: a port with no authentication lines is open |
| `auto` (Credentials: one host authenticating opens the port to every host) | `authentication host-mode multi-host`, `authentication port-control auto` |
| `multi_host` (Multiple Credentials: each host authenticates, only those pass) | `authentication host-mode multi-auth`, `authentication port-control auto` |
| `mac_based` (MAC Address: each host by 802.1X or by its MAC) | multi-auth, `port-control auto`, `mab`, `authentication timer inactivity <idle_timeout>`, and globally `mab request format attribute 1 groupsize 12 separator - uppercase` |
| `force_unauthorized` (Always Unauthorized) | `authentication port-control force-unauthorized` |
| `switch.dot1x.status=disabled` | `no dot1x system-auth-control`, `no aaa authentication dot1x default`; the agent's servers, group, authorization line and MAB format removed; no port keeps an authentication line |

Every controlled port also gets `dot1x pae authenticator`, and the three authenticating modes `authentication
periodic` with `authentication timer reauthenticate server` (re-authentication only when the server sends a
Session-Timeout; UniFi has no setting for it). The modes follow UniFi's help article (help.ui.com
115004589707), whose wording disunified also settled on (NOTICE): Credentials opens the port once one host
authenticates, Multiple Credentials admits each host that does. UniFi's `multi_host` is therefore IOS's
`multi-auth`, and UniFi's `auto` IOS's `multi-host`. UniFi documents the MAB user name as twelve upper-case hex
digits; IOS sends lower case unless told otherwise. IOS needs a `separator` in that line even for one group.

Decisions:
- **Removal.** render writes only the lines that turn something on. A port line that went away is removed by
  name, before anything else in the push (`no authentication port-control`, `host-mode`, `periodic`, `timer
  reauthenticate`, `timer inactivity`, `event fail`, `event no-response`, `no mab`, `no dot1x pae`); the drift check
  removes the same lines when the switch has them and the controller does not, and a hand-made `authentication
  open` (fail open) with them. The agent's servers and group carry its own names (`unifi`, `unifi-N`), so a
  server the controller drops is taken out of the group (`no server name unifi-N`) and deleted, and turning 802.1X
  off deletes the group and every `unifi-N`. Servers and groups with other names are never touched.
- **Ports that do not authenticate:** a link-aggregation member and a mirror destination (IOS does not support
  802.1X on either; not tried), the uplink named by `CISCO_UPLINK` or its aggregation (the switch above runs no
  supplicant, so closing it cuts off every port), and a port whose VLANs are left as they are (native None). Their
  mode is logged and the port stays open.
- **No `CISCO_UPLINK`, no 802.1X.** The agent's own guess at the uplink (the up port with the most MACs) can change
  from one read to the next, and a wrong guess would close the real uplink. So without `CISCO_UPLINK` the agent does
  not claim 802.1X (the settings check warns at start), and `render()` writes 802.1X on no port.
- **No usable server** (a secret the agent will not type: empty, over 128 characters, with a space, a `?`, which
  calls up IOS's help on a vty, or a character outside printable ASCII; or a bad address or port): that server is logged and left out.
  With none left the group is empty and controlled ports admit nobody: fail closed, as a UniFi switch whose RADIUS
  server does not answer.
- **Reaching the server.** A Catalyst managed through Gi0/0 sends RADIUS from its global routing table unless told:
  `CISCO_RADIUS_VRF` (e.g. `Mgmt-vrf`) adds `ip vrf forwarding <vrf>` to the group and `CISCO_RADIUS_SOURCE` adds
  `ip radius source-interface <if>`. Unset, the requests leave by the global table.
- **IOS's accounting port** defaults to 1646 when only `auth-port` is given (seen on 16.12). The controller sends no
  accounting server, so the agent writes `acct-port` as the next port (1813 for 1812). Accounting itself is not
  configured.
- **The secret** is typed as `key 0 <secret>` and is in no log line: every line the agent's loggers write passes a
  filter that hides each secret seen in a config and any `key ...` command, whatever form IOS shows it in. The applied
  record (`cisco-applied.json`, mode 0600) holds the key like `system_cfg.txt` next to it. Without `service
  password-encryption` IOS shows the key in clear (`key <secret>`); with it, as `key 7 ...`, which drift decodes to
  compare (type 7 is a fixed XOR). A type 6 (AES) key cannot be compared, so drift reports it once after a re-push
  and leaves it (Drift, "No loops").
- `aaa new-model` must already be on (the base config sets it): the agent never changes it, since it changes how
  every login is checked.
- **Hold.** A newly adopted switch with 802.1X typed by hand differs from the controller's defaults, so its first
  push is held until 802.1X is set in UniFi or removed from the switch. 802.1X is a site setting with a RADIUS
  profile and is not seeded (`docs/seed.md`).

Read: `dot1x_mode` and `dot1x_status` in the port table, in the words disunified read from UniFi's switches
(NOTICE): 802.1X off `unknown` / `disabled`; `force_authorized` `force_auth` / `authorized`;
`force_unauthorized` `force_unauth` / `unauthorized`; Credentials and Multiple Credentials `auto`, MAC Address
`mac_based`, each `authorized` while `show authentication sessions` (in the once-a-minute session, below) lists an
authorized host on the port, otherwise `unauthorized`. A port whose mode was not translated reports `force_auth`
/ `authorized`: it is open. The session table's layout is IOS's documented one; no port had a link to show a real
session. Not reported: authentication failures as `anomalies` 128 (IOS's counters for them were not read).

Proven on the 3850-12XS (IOS-XE 16.12.07), by hand and then with the agent's own render, push and drift code run
from a scratch copy against the lab controller's real `system_cfg` (two servers, RADIUS-assigned VLAN, Fallback
VLAN, ports in mac_based and force_unauthorized), with `CISCO_RADIUS_VRF=Mgmt-vrf`:
- every line above, on an access port and on a trunk (IOS 16.12 takes `authentication port-control auto` and
  `dot1x pae authenticator` on a trunk; `show dot1x interface` lists the trunk as an authenticator), each mode, the
  change from one mode to another (the new line replaces the old one), and each `no` form, which IOS takes
  silently when nothing is set. `force-authorized` and `single-host` are IOS defaults and not shown;
- the running config afterwards was drift-clean; a server dropped from the controller's config was found as drift
  and removed (`no server name unifi-2`, `no radius server unifi-2`), leaving the check clean;
- RADIUS end to end: a throwaway responder on the lab VM, given the secret from the controller's config, answered
  `test aaa group unifi <user> <password> new-code` through Mgmt-vrf with Access-Accept for the right password
  ("User successfully authenticated") and Access-Reject for a wrong one;
- turning 802.1X off the agent's way (31 lines) left no authentication line on either port and the global
  configuration exactly as before (`aaa new-model`, the login and exec lists, `aaa session-id common`).
Not proven: a supplicant or a MAB host on a port, the Fallback VLAN and a RADIUS-assigned VLAN at work, 802.1X on a
trunk with traffic. The 12XS has no link to test them on.

Live on a 3850-24T carrying a server, through a UDM Pro (Network 11.2), config only (December 2026): a throwaway
RADIUS profile with one server no switch can reach, 802.1X Control turned on for that one switch, Credentials and
MAC Address on two spare ports. The UDM turns 802.1X on per switch only for a switch outside its global switch
settings (`global_switch.switch_exclusions` holds its MAC; otherwise `api.err.Dot1xControlChangeNotAllowed`), and
only for a switch that claims 802.1X; excluding the 3850 changed nothing else in its config (checked in a dry run).
The agent wrote the server, group, MAB format, `dot1x system-auth-control` and the two ports' lines (62 lines, the
key shown in no log line), the UDM showed the ports as `auto` / `mac_based`, unauthorized; turning it off (61
lines) left the four original aaa lines and nothing else.

## Layer 3

`agent/cisco_l3.py`, the keys in `docs/protocol.md` ("Layer 3, ACL rules and QoS"). The agent claims L3 routing, so
the controller offers the Catalyst as a network's router (Inter-VLAN routing on the switch) and as the device of a
switch static route. Nothing is rendered while `switch.routing_enabled` is false.

| UniFi | IOS |
|---|---|
| `switch.routing_enabled=true` | `ip routing` |
| each `switch.routing_interface.N` (the routed networks and the controller's transit, VLAN 4040) | `vlan <id>` (even if no port carries it), `interface Vlan<id>` with `description <name>`, `ip address <ip> <mask>`, `no shutdown` |
| `opmode=dhcp_relay`, `dhcp_relay.K.ip` | `ip helper-address <ip>` per server on the SVI |
| `opmode=dhcp_server`, `dhcp_server.*` | `ip dhcp pool UNIFI-<vlan>` with `network`, `default-router`, `dns-server`, `lease <d> [<h> [<m>]]` (none for one day, IOS's default; a gateway that is not an IPv4 address becomes the SVI's own address, and a lease time that is not whole seconds up to a year leaves the default, each logged); `ip dhcp excluded-address` for the rest of the subnet (IOS leases from all of it otherwise) and for the SVI's own address if it lies in the range |
| `purpose=guest` (Isolate Network) | `ip access-list extended UNIFI-ISOLATE-<vlan>`: `deny` to and from each other network routed on the switch, then `permit ip any any`; applied `in` and `out` on the network's SVI |
| `route.K` with `gateway=<ip>` / `gateway=Null0` / `interface=<id>` | `ip route <prefix> <mask> <ip>` / `... Null0` / `... Vlan<id of that network>`; the transit's route 1 is the switch's default route |

Decisions:
- **Only what the agent made is removed.** `ip routing`, routes, excluded addresses, pools, SVIs and access lists
  that the applied record holds and the controller no longer wants are removed (`no ...`); the same lines made by
  hand are not. An SVI or `ip routing` the switch already had is not taken over in the first place (Management,
  above), and routing is translated only on a switch managed out of band. The order: access lists exist before an interface names them; routes and pools follow the SVIs;
  removed routes go before their SVI, `no ip routing` after the last SVI, a removed access list after the
  interfaces stopped naming it (`cisco_objects.py`, `commands()`).
- **VLAN 1 is never routed by the agent**: its SVI is the Catalyst's own in-band address in the base config, and
  UniFi keeps its default network on the gateway. VLANs 1002-1005 are IOS's.
- **The default route** via the transit goes into the global table. The agent's own management is in Mgmt-vrf on
  Gi0/0 and is not affected (on any other setup the agent does not route; Management, above). IOS installs the route only while `Vlan4040` is up, i.e. while a port carrying VLAN
  4040 has a link: until the operator allows VLAN 4040 on the uplink (UniFi leaves that to them), the switch routes
  between its networks and has no way out, as a real UniFi switch in that state.
- **Isolate Network** keeps the network from the other networks this switch routes, both ways (the outbound list
  catches traffic routed into the network). The transit is left open: the gateway is the network's way out and,
  for networks the gateway routes, decides itself (disunified's reading, NOTICE). DHCP relay answers come from the
  switch itself and are not filtered by the outbound list.
- **Not done:** route distances (the controller does not push them), OSPF, BGP, routed ports and VRRP (not claimed:
  OSPF and BGP need their own bits and a routing daemon config the agent would have to translate, routed ports
  `no switchport` on a mapped port, VRRP a second switch), `switch.netconf.public.*` (unused).

Lab deploy (lab controller, 12XS applying through the controller, December 2026): a routed network with a DHCP
server, a next-hop route and a TCP ACL rule went out as SVI, pool with excluded addresses, `ip route` and
`UNIFI-ACL` on every port, and deleting them in UniFi removed every line again. One artefact stays: IOS adds each
VLAN that ever had a per-VLAN setting (the agent's `no ip igmp snooping vlan N` is one) to an empty
`vlan configuration <list>` line and keeps it after the VLAN is deleted. It holds nothing; `no vlan configuration
<id>` tidies it.

IOS behaviour this relies on, proven on the 3850-12XS (16.12.07), each with its removal: `ip routing`; an SVI with
`ip address`, two `ip helper-address`, a description, `ip access-group <name> in` and `out` (a new SVI is up without
`no shutdown`; IOS shows neither); `ip route` via a next hop, to `Null0` and out of `Vlan<id>` (shown as typed; the
next-hop route is installed only once the next hop is reachable); `ip dhcp excluded-address` (shown as typed) and
`ip dhcp pool` (`default-router` and `dns-server` shown with a trailing space, trailing zero fields of `lease` left out, `lease 0 1 0` as `lease 0 1` and `lease 2 0` as `lease 2`, and one day,
the default, not shown at all: the first version wrote `lease 1 0` for UniFi's default of 86400 s, and every drift
check found it missing, seen on the lab deploy);
`no ip helper-address <ip>` removes that one server; `no interface Vlan<id>`, `no ip dhcp pool`, `no ip routing`.
The agent's own render and push, through the controller's three captured configs on two spare interfaces of the 12XS
(`Te2/1/1-2`, no module fitted, not in `CISCO_PORTS`): routed network with DHCP server, then relay with isolation
and ACL rules, an ACL change, a reorder, hand changes found by the drift check and put back, and the removal of all
of it; after each step the drift check found nothing, and nothing was left behind.

## Switch ACL rules

`agent/cisco_acl.py`. A UniFi switch applies its ACL rules to every port, inbound. The IPv4 rules become one extended
access list, `UNIFI-ACL`, in the controller's order, ending in `permit ip any any` (UniFi's rules allow what they do
not match; an IOS list denies it), applied as a port ACL (`ip access-group UNIFI-ACL in`) on every mapped port and
port-channel (and its members, which IOS accepts). Routed traffic is filtered as it enters the switch on a port. On
a switch managed in band the list starts with permits for SSH and HTTPS to the management address (Management,
above).

| `switch.acl.ip.N` | ACL entry |
|---|---|
| `action=permit` / `deny` | `permit` / `deny` |
| `type=ip` / `tcp` / `udp` | `ip` / `tcp` / `udp` |
| `src.ip` / `dst.ip`: `any`, an address /32, a CIDR | `any`, `host <ip>`, `<network> <wildcard>` (host bits dropped: a network side arrives as its gateway's address) |
| `.port=<n>`; `.port_range=a-b` (`1-65535` = any) | `eq <n>`; `range a b`; nothing |

- **IOS drops an entry equal to one the list holds, without a word** (16.12; seen when a first version rewrote a
  changed list by sequence number: every entry that moved up was lost, and the push reported no error). So the
  list is written without sequence numbers, compared by the order of its entries, and changed in place: renumbered
  with spacing 1000 (`ip access-list resequence UNIFI-ACL 1000 1000`), the longest run of entries old and new share
  stays, each new entry goes in right after the kept entry before it (so it applies before the entry it replaces is
  deleted), the rest is deleted, and the list is renumbered 10, 20, ... An entry that only moves is deleted before it
  is written again, the one moment an entry is missing. The list is never deleted while it applies, which would let
  everything through. A rule that repeats an earlier one is written once.
- IOS shows well-known ports by name (`eq domain`, `eq www`) and pads `deny`; the drift check compares numbers
  (`cisco_objects.PORT_NAMES`, read from the 12XS for every named port).
- **Limits.** The agent claims 64 rules (`max_custom_ip_acls`), the number the UI lets a user assign. The controller
  expands a rule into one entry per protocol, address and port, so more than 512 entries (or a rule that cannot be
  translated) are logged on every config and **no** list is applied: a list cut short would let through what a
  later deny should stop. A 3850 has 3072 security ACEs (`show sdm prefer`, advanced template).
- **MAC rules are not claimed** (`max_custom_mac_acls` is not sent, so the UI greys the switch out for them): a
  3850 matches a MAC access list against non-IP frames only, so a rule that blocks a device would let its IP traffic
  through. A MAC rule that arrives anyway is logged.
- Proven on the 12XS: the list, its entries in every form above, `resequence`, `no <seq>`, the port ACL on an
  interface, a port-channel and a channel member, and the drift check against what IOS shows. No traffic was run
  through it (the 12XS has no links).

## QoS

UniFi's QoS profiles (the port editor's Pro AV QoS, `docs/protocol.md`) are not claimed, so the controller does not
offer them for the Catalyst. A profile is a list of policies, each matching DSCP, CoS or IP precedence (with
protocol and ports) and choosing an egress queue, optionally remarking too; every policy must name a queue, and the
presets only choose queues. On a 3850 that needs two things IOS cannot do the way UniFi means it:
- **Remark and queue in one class**: a 3850 policy-map class keeps one `set` action. Typed `set dscp 46` then `set
  qos-group 6` (the qos-group an egress policy would queue by), IOS kept the first and dropped the second without
  a word; `set qos-group 5` then `set cos 4` the same (16.12).
- **Queues**: a 3850 without an egress queuing policy puts all data traffic in one queue. Honouring UniFi's eight
  queues means an egress policy on every port, which changes how the 3850 shares its port buffers (Buffers on a 3850
  with a 10G uplink, below), a site-wide change UniFi has no setting for.
So the agent leaves QoS to the switch: a 3850 trusts DSCP and CoS by default, and `CISCO_QOS_SOFTMAX` sets the buffer
policy. QoS lines that arrive anyway are logged. Proven on the 12XS: class maps matching an access list (protocol,
port and DSCP), CoS and precedence, a policy-map with `set dscp`, `set cos` and `set precedence`, attached as
`service-policy input`, and removed again.

## Spanning tree

`agent/cisco_stp.py`. The global lines are one block (`@stp` in the applied record), sent whole when any of them
changes, because the MST region is a sub-mode whose lines cannot be sent on their own.

| UniFi `system_cfg` | IOS |
|---|---|
| `switch.stp.status=enabled`, `CISCO_STP_MODE=rapid-pvst` (default) | `spanning-tree mode rapid-pvst`, `spanning-tree vlan 1-4094 priority <n>` |
| the same with `CISCO_STP_MODE=mst` | `spanning-tree mst configuration` / `name unifi` / `revision 1`, `spanning-tree mode mst`, `spanning-tree mst 0 priority <n>` |
| `switch.stp.status=disabled` | nothing: spanning tree stays on (turning it off on a switch with two links loops it) |
| `stp.edge=enabled` | `spanning-tree portfast` (access port) or `spanning-tree portfast trunk` (trunk) |
| `stp.edge=auto` | `spanning-tree portfast` on an access port; `no spanning-tree portfast` on a trunk |
| `stp.edge=disabled` | `no spanning-tree portfast` (clears `portfast trunk` too) |
| `stp.bpdu_guard=enabled` | `spanning-tree bpduguard enable`, and globally `errdisable recovery cause bpduguard` |
| `stp.port_mode=disabled` | `spanning-tree bpdufilter enable` plus portfast, `no spanning-tree bpduguard` |

Decisions:
- **auto.** IOS has no RSTP auto-edge. An access port that hears a BPDU loses its edge status at once, so
  portfast there costs at most a hello interval of exposure; a trunk is likely another switch, so auto never
  makes a trunk an edge. UniFi's default port profile allows all VLANs, which the translator renders as a trunk:
  such a port still waits about 30 s after link-up (listening, learning) unless the port is set to edge or its
  tagged VLANs are blocked.
- **BPDU guard recovery.** A guarded port that hears a BPDU goes err-disabled. The controller shows that as an
  alert with a Re-enable action, which it lets through only for a switch that claims loop protection; the agent
  does (Edge ports), so Re-enable bounces the port at once (Alerts and aggregation state, below).
  Otherwise IOS re-enables it after its recovery interval (300 s by default), and the guard trips again if the
  BPDUs persist. The recovery line is on while any port has the guard and off otherwise.
- **STP off on a port** becomes BPDU filter: the port neither sends nor listens to BPDUs and forwards at once.
  Caveat: a loop through such a port is never detected, exactly as on a UniFi switch with STP off on the port.
- **Priority** is sent only if IOS takes it (multiples of 4096 up to 61440); anything else is logged.
- **MST** puts every VLAN in instance 0 (no instance lines), so the Catalyst and UniFi's RSTP switches form one
  common tree, and IOS computes MST path costs with the long method that UniFi uses (2000 for 10G, 20000 for 1G;
  seen live: a 10G uplink to a UniFi switch costs 2000 at both ends). Rapid-PVST talks to RSTP only on VLAN 1 and keeps the
  short method (2 and 4, as read from a 3850-24T). Changing the mode reconverges every port. The mode
  switch leaves the other mode's priority line cleared and the region config in place (inactive under rapid-PVST).

Live on a 3850-24T (16.12.07) carrying a server, uplinked by one 10G link to a USW-Pro-24-PoE that is the RSTP
root of a UDM Pro's site: moving the agent from rapid-PVST to MST pushed the `@stp` block (8 lines, saved) and cost no
ping at 2 s intervals. Afterwards the Catalyst runs one MST0 for VLANs 1-4094 with the UniFi switch as root of every
VLAN (under rapid-PVST it had called itself root of every VLAN but 1), its uplink root port `Bound(RSTP)` at cost
2000, the server port a forwarding edge, and the controller shows the same path cost at both ends of the link.

Proven on the 3850-12XS (16.12.07), commands rendered by the agent and pushed: both modes, the move between them,
portfast and portfast trunk, BPDU guard with its recovery, BPDU filter, and their removal. IOS answers portfast
with two notices that start with `%` (`%Warning: portfast should only be enabled ...` and `%Portfast has been
configured on <if> but will only have effect when the interface is in a non-trunking mode`, the second also on a
down access port); the push does not count those two as errors. A priority that is not a multiple of 4096 is
refused (`% Bridge Priority must be in increments of 4096`).

Read: `role`, `state`, path cost and edge status of each port go into the port table (`stp_role`, `stp_state`,
`stp_pathcost`, `stp_edge_port`). The agent asks `Cisco-IOS-XE-spanning-tree-oper:stp-details` first, but a 3850
on 16.12 leaves it empty (`stp-detail` answers 204 with no body, `stp-global` 404, with STP running on several
VLANs), and `openconfig-spanning-tree:stp` holds only the global config. So on a 3850 the values come from
`show spanning-tree` over SSH (one login a minute), whose table also marks edge ports (`P2p Edge`); the oper
model, where a switch fills it in, has no edge leaf, and the configured portfast stands in. IOS states map to
UniFi's: FWD forwarding, LRN learning, BLK/LIS/BKN discarding (the only state UniFi draws as blocked). Under
rapid-PVST a port has one entry per VLAN; the port table shows the one that forwards least, then the lowest
VLAN. A down port is `disabled`.

## One-off commands

`agent/cisco_cmd.py`, proven on the 3850-12XS (16.12.07) with the agent's own code. Its `command()` runs
`backend.dispatch()`, which calls its `locate`, `power_cycle`, `port_recovery` and `clear_counters`; every other
command is logged as not supported, with the reason for those no switch is sent (`docs/protocol.md`, "One-off
messages"):

| Controller | Catalyst |
|---|---|
| Locate on / off | `hw-module beacon on switch N` / `... off switch N` in config mode, for each stack member that holds a mapped port. Not part of the running config, so nothing to undo. `show beacon all` reads the state; the 3850-24T answers `NOT SUPPORTED` (no beacon LED), and the agent then only logs |
| PoE power-cycle | a port of `CISCO_POE_PORTS` has its power cycled (PoE, above). For any other port: the port is a whole number from 1 to the number of mapped ports, as an integer or ASCII digits (0, negatives, booleans, fractions and other digits are refused and logged, like an unmapped port); the controller sends it only for a port that reports PoE: presented as a USW Pro Aggregation, the lab controller refuses it with `api.err.InvalidTargetPort` and nothing reaches the agent. If it arrives: no PoE on that port, logged. With `CISCO_POWERCYCLE_BOUNCE=1` the link is bounced instead: `shutdown`, `CISCO_POWERCYCLE_PAUSE` seconds (default 5), `no shutdown`, each in its own session so a dropped session cannot leave the port down. Never on the uplink (`CISCO_UPLINK`, or the detected one; a channel's MACs count for its lowest member), a port that is already shut down, or before the first port table read, when the uplink is not known yet |
| Restart | logged. With `CISCO_ALLOW_RELOAD=1`: `reload`, answering `no` to "System configuration has been modified. Save?" and Enter to `[confirm]`; once RESTCONF answers, the agent compares the controller's config with what the switch runs and pushes the difference |
| Re-enable an err-disabled port (`port-recovery`, `port`) | only if `show interfaces status err-disabled` lists the port at that moment: `shutdown`, `no shutdown`, then the list is read again and the result logged; the port's state is read again at the next inform. Runs whatever `CISCO_APPLY` says, like locate. The controller sends it only in the case described under Alerts |
| Reset stats (`clear-counters` with `port`, `clear-all-counters`) | `clear counters <port>` / `clear counters`, answering `[confirm]` with Enter. The RESTCONF counters follow at once (in-octets 0 on the next read) |
| Cable test | none: no UniFi controller sends one (`docs/protocol.md`, "One-off messages"), so the 3850's TDR is not wired up. For a later controller: `test cable-diagnostics tdr interface <port>` starts it and `show cable-diagnostics tdr interface <port>` reads the result (per pair: length, status), on copper ports only. On the 12XS (SFP+ only) the show answers `% TDR test was never run on Te2/0/1`; the test itself was not run, and never on the 24T, which carries live traffic |
| PoE modes, budget, readings | with `CISCO_POE_PORTS`, PoE above (**not proven on hardware**). Without it the backend names no PoE port (`backend.poe_ports()` is empty), so every port reports `port_poe: false` and `total_max_power` is 0, the controller sends no `switch.port.N.poe` line and offers no PoE mode or power cycle |
| SSH console (`DEVICE_CONSOLE=1` only) | the Catalyst's CLI through the agent, behind a banner that says what it is, with the agent's Catalyst account. Not the controller's debug console, which is a WebRTC session (`build-ssh-session`) the agent does not offer: off by default |

On the 3850 `hw-module beacon` exists only in config mode (exec-mode `hw-module` has no `beacon`), and takes
`on|off` before `switch N`.

The reload dialog on a 3850-24T (16.12.07): `reload` asks `System configuration has been modified. Save?
[yes/no]:` only when the running config differs from the saved one, then `Reload command is being issued on Active
unit, this will reload the whole stack` / `Proceed with reload? [confirm]`. `[confirm]` reads one keystroke (`n`
cancels at once, no Enter needed). The agent answers Enter as CR and then waits up to 15 s: a dropped session is a
reload, a prompt means IOS did not take it, and the agent says so instead of reporting a reload. A first version
sent LF and closed the session at once; the switch kept running while the agent reported a reload. Allow reloads
only on a switch whose startup config brings its management address back, or the agent cannot reach it afterwards.

The console passes keystrokes through raw, so `?` help, completion and line editing are IOS's own. IOS ignores
window-size changes; the size the session started with stays. The account is the agent's, at full privilege: the
console is offered only to a login with the site's device credentials (`docs/protocol.md`, "Device SSH").

## Alerts and aggregation state

`agent/cisco_portstate.py`. The once-a-minute SSH session that reads `show spanning-tree` (Spanning tree, above)
also runs `show interfaces status err-disabled`, `show storm-control`, `show port-security`, `show etherchannel
summary`, `show lacp neighbor` and `show authentication sessions` (802.1X, above). A command IOS refuses keeps the last reading of its part; before the first read
nothing is reported.

| Port table | Source | Rule |
|---|---|---|
| `error_disabled`, `error_disabled_reason` | `show interfaces status err-disabled` | Only for cause `bpduguard` (2) and `loopback` (1, IOS's keepalive loop detection). Any other cause (storm-control, psecure-violation, link-flap, ...) is logged and not sent |
| `anomalies` 1, 2 (4) | `show storm-control` | While the Filter State of the port's broadcast (B) or multicast (M) row reads `Blocking`, i.e. IOS is filtering a storm right now. 4 for an unknown-unicast (UU) row, which the agent never configures; IOS's `U` (all unicast) is not mapped |
| `anomalies` 256 | `show port-security` | When the port's SecurityViolation count grew since the last read (`violation restrict` drops and counts). A first read or a count that went down sets nothing |
| `satisfaction`, `satisfaction_reason` | counters | 100, less 10 (bit 1) once the port has dropped packets, less 15 (bit 2) once it has counted errors, up or down; as a USW-Pro-24-PoE scores its ports (`docs/protocol.md`) |
| aggregation fields | `show etherchannel summary`, `show lacp neighbor` | Aggregation and mirroring, above |

Why only two causes: the lab controller (10.6.109) turns `error_disabled` into an alert by `error_disabled_reason`:
2 raised "BPDU_GUARD_TRIGGERED" (`custom_anomalies` 2048), 1 raised "Loop Protection Triggered" (512), and a port
with `error_disabled` and no reason also raised "Loop Protection Triggered". A storm-control err-disable reported
that way would be a false loop alert. When the port is no longer err-disabled the alert goes to `STALED` by itself.

Re-enable (`port-recovery`): on 10.6.109 the controller answers the UI's Re-enable (`cmd/devmgr port-recovery`
with `port_idx`) with `api.err.NotSupported` unless the device claims `KEEPALIVE_LOOP_PROTECTION` in
`feature_caps`, and with `api.err.InvalidTargetPort` for a port that does not report `error_disabled`. The agent
claims loop protection since it translates `switch.port.N.keepalive` (Edge ports), so the Re-enable button reaches
it for a port held by BPDU guard or by a detected loop; IOS's errdisable recovery brings such a port back as well,
after 300 s. Proven end to end on the lab controller with a scratch agent on the 3850-12XS that claimed the loop-protection
bit and reported the 12XS's one err-disabled port (Te2/0/1, err-disabled by storm-control from an earlier link) as
BPDU guard, both only in that scratch copy. Re-enable arrived as `{"cmd": "port-recovery", "port": 1}`, the agent
found the port in the err-disabled list, sent `shutdown` / `no shutdown`, and the port read `notconnect` with its
running config unchanged; on the next read the controller dropped `error_disabled` and the alert went to `STALED`.
On a UDM Pro (Network 11.2.51) the controller side behaved the same with a scratch simulated switch reporting a
BPDU-guard err-disable (docs/protocol.md, "Port alerts"). No port on the 12XS could be err-disabled again for a
BPDU-guard capture (no links), nor on the live 24T (no spare port with a link), so the BPDU-guard and
loopback mappings are tested against IOS's documented cause names only.

Reset stats: the UI's per-port and whole-switch Reset Stats are `cmd/devmgr clear-switch-port-counters`
(`port_idx`) and `clear-switch-counters`; the device receives `{"cmd": "clear-counters", "port": N}` and
`{"cmd": "clear-all-counters"}` (captured on 10.6.109). Proven on the 12XS through the lab controller: Te2/0/1's
counters (111255 octets in) read 0 on RESTCONF and in the controller's port table after the first, and "Last
clearing of show interface counters" moved on every port after the second.

## Stacks

**Not proven on hardware:** no stacked Catalyst has run this. The `show switch` layout is Cisco's documented one, and
the config shape comes from a controller test with simulated units (`docs/protocol.md`, "What a stack of 48-port
units is sent").

`CISCO_STACK=1` presents a stacked Catalyst as a UniFi switch stack: one device that informs, with one unit per stack
member, each with its own port settings in the controller. The default, `0`, presents an ordinary switch.

The units come from the member numbers in `CISCO_PORTS` (`Gi<member>/...`, `Te<member>/...`): the members run from 1
without a gap, 2 to 4 of them, and each member's ports are listed together, member 1 first. Anything else stops the
agent at start. A unit's port 1 is the member's first port in the list.

For two WS-C3850-12X48U (48 copper ports and 4 SFP+ each; the controller formed a stack of simulated units of this
model with 52 ports a unit):

    DEVICE_MODEL=USWF006
    DEVICE_MODEL_DISPLAY=Switch Enterprise Campus 48S PoE
    DEVICE_SYSID=61446
    CISCO_STACK=1
    CISCO_PORTS=Gi1/0/1-36,Te1/0/37-48,Te1/1/1-4,Gi2/0/1-36,Te2/0/37-48,Te2/1/1-4
    CISCO_MGIG_PORTS=Te1/0/37-48,Te2/0/37-48
    CISCO_POE_PORTS=Gi1/0/1-36,Te1/0/37-48,Gi2/0/1-36,Te2/0/37-48

`CISCO_UPLINK` and the port numbers in the agent's log count through the whole stack, in `CISCO_PORTS` order: above,
unit 2's port 1 is 53.

**Identity.** Unit 1 is the device itself (`DEVICE_MAC`); every other unit reports its member's MAC from
`show switch`, kept in `cisco-stack.json`. Until `show switch` has been read and has listed every member once, the
agent does not inform. PoE budget and use are reported per unit.

**Applying.** A config is applied only when it says `stack.status=enabled` and has port and VLAN settings for every
unit. Otherwise the agent acknowledges it, logs why and sends the switch nothing: without a formed switch stack the
controller sends a setting of unit 2 as unit 1's. So adopt the device, check that the controller shows one stack with
every unit, and only then expect changes to reach the switch.

- VLANs are matched across units by VLAN id.
- Device-wide settings (spanning tree, DHCP snooping, jumbo frames and the rest) and a VLAN's own settings are taken
  from unit 1; a unit that differs is logged.
- Mirroring stays inside a unit: the source is a port of the destination's unit. IOS numbers SPAN sessions 1-66. A
  mirror's number is its destination's port number through the stack. A destination above port 66, or one whose number
  belongs to a session the agent is leaving alone, takes the highest number that no other destination and no such
  session has; if none is left, the mirror is refused and logged.
- The agent leaves a SPAN session alone while its destination is a left-alone port (below), or it names a port of a
  missing member: no mirror takes its number. One the agent made stays in the applied record, and is removed at a
  later apply once it is no longer left alone and no mirror wants it. One made by hand is not recorded.
- A port for which the controller sends no `poe` line keeps its PoE as it is.

**Aggregation is not translated yet**, within a unit or across units, and the stack does not claim `lacp`. A port
the controller shows as aggregated, and a port the switch itself has in a port-channel, are left exactly as the switch
has them, with a log line: no `channel-group`, no port-channel, no line on the port. If the uplink is one of them,
DHCP snooping is left as the switch has it too. Port-channel state is not reported.

**Port commands** (power-cycle, re-enabling a port, clearing its counters) need a `unit_id`. One without it is
ignored and logged: it is not taken as unit 1's, which could cut the power of the wrong device.

**A missing member** (not `Ready` in `show switch`, read once a minute and before each push) keeps its rows, reported
down, and nothing is written for its ports until it returns; commands for them are ignored. A first push that is
still held stays held while a member is missing.

## Sessions

`cisco_session.py` drives the CLI one line at a time: it writes a line, waits for that line's echo, then for the
prompt after the echo; the text in between is that line's output. The login prompt arrives before anything is
typed, so a reader that stops at the first prompt it sees runs one command behind from then on and reads each
error with the next command. Behaviour proven on the 3850-12XS (16.12.07):

- A line holding a character outside printable ASCII (a control character, a tab, a newline) or a `?` is refused
  before anything is written (`SessionError`): the first would end the line early or leave configuration mode, the
  second calls up IOS's help. The translators already keep both out of what they build.
- Refusals come as `% Invalid input detected at '^' marker.` (after a caret line), and some without a `%`:
  `vlan 4095` answers `Command rejected: Bad VLAN list ...`. Both count as errors.
- A line wider than the terminal is echoed scrolled: backspaces, rewrites and a `$` for the cut-off start. The
  session renders the echo as a terminal would and matches the end of the line. It asks for a 511-column
  terminal, so this is rare.
- IOS keeps the first 252 typed characters of a line and silently drops the rest: a long `switchport trunk
  allowed vlan` list lost its end, and the cut `194` became VLAN 19. Lines over 240 characters are therefore
  split (`allowed vlan <first part>`, then `allowed vlan add ...`, as IOS writes long lists itself; 133 VLANs
  went in as three lines and IOS held exactly that set); any other over-long line is not sent and its block
  counts as failed.
- `interface TenGigabitEthernet2/0/13` (no such port) leaves the prompt at `(config)`; the block's lines would
  then run as global commands, so they are not sent. The same applies to any line that should open a sub-mode.
- In configuration mode IOS shows only the first 20 characters of the hostname (`a-hostname-of-twenty(config)#`
  for a longer name; the exec prompt shows it whole). The session takes a 20-character prompt name as the hostname
  it starts with; before this, a UniFi name longer than 20 characters stalled every push at its `hostname` line
  (found on a 3850-24T).
- A prompt that leaves configuration mode, no answer within 15 s, or a closed session stops the push. Nothing is
  recorded and the next config or drift check sends it again.

## Identity pinning

`agent/pin.py`. The agent sends the Catalyst's admin password over RESTCONF (basic auth) and SSH, so it pins the
switch's identity on first use, in `pins.json` in the state directory:

- RESTCONF: the SHA-256 of the TLS certificate (the Catalyst's is self-signed, so no CA check), compared right
  after the handshake and before the request with its password is written.
- SSH: the host key. With a pin, asyncssh checks it during the key exchange, so a different key ends the
  connection before authentication. The console and the one-off command sessions use the same pin.
- A mismatch refuses the connection and logs an error naming both fingerprints (repeated at most every 5 minutes
  per identity); reads keep their last data, pushes count as broken off and are retried, and the image's health
  check fails, naming the refused identity, until a connection presents the pinned one again (docs/deploy.md,
  "Health"). Kept data has a limit: after `CISCO_STALE_MAX` seconds (default 600) of failed RESTCONF reads, for any
  reason, the agent stops informing until a read works, so the controller shows the switch as disconnected (and
  raises its own alert) instead of its ports and clients as they were when it was last seen; the health check fails
  meanwhile and a warning names how long reads have failed. Before that limit the last table is reported, with its
  rates repeated, so a short outage does not empty the controller's graphs. An unplugged uplink (`CISCO_UPLINK`'s
  port down, or no port up without it) stops the informs too, at once and without failing the health check: the
  switch is fine, it just has no path to the controller (docs/deploy.md, "Health"). After replacing or
  resetting a switch, or giving it a new key or certificate, restart the agent once with `CISCO_REPIN=1`: the
  first connection of each kind takes the new identity (logged as a warning), later ones are checked. An
  unreadable `pins.json` stops the agent instead of trusting anything.
- First use trusts whatever answers: start the agent on a management network you trust.
- Save the switch's config once after it made its self-signed certificate and SSH key (`show startup-config`
  lists the `TP-self-signed-...` trustpoint): an unsaved switch is expected to make new ones after a reload (not
  tried here), and the agent then refuses it until it is re-pinned.

Proven on the 3850-12XS with the agent's code from a scratch process: the first run pinned both, and the values
matched `openssl s_client` (certificate SHA-256) and `ssh-keyscan` (RSA key) run separately; the second run was
checked and passed; with other identities in `pins.json` both connections were refused (asyncssh disconnected
before authentication: "Host key is not trusted"); `CISCO_REPIN=1` re-pinned both to the switch's real ones.

## Drift

`cisco_drift.py` keeps the record honest:

- **Reboot.** The switch's uptime gives its boot moment on the agent's clock, kept in `cisco-boot.json`. A boot
  moment more than 120 s later than the stored one, seen while running or after an agent restart, means the
  switch runs its startup config: at the next tick the controller's config is compared with it and the difference
  pushed, retried while the session fails. The record is kept (it says which VLANs the agent made). The one
  exception is a reload the agent ran itself (Restart with `CISCO_ALLOW_RELOAD=1`), which does the same once the
  switch answers.
- **Verification.** Every `CISCO_VERIFY_MIN` minutes (default 10; the first check runs once the agent has a
  config) the agent reads `show running-config`, `show vlan brief` and the keepalive lines of `show interfaces`
  (Edge ports). It compares them with the rendered config,
  block by block. Only blocks that differ are pushed again: a whole port block, or only the missing global lines.
  A repaired port block is compared with what the switch shows for it, so port-policy lines the switch has and
  the controller does not want (storm control, `switchport protected`, port security and its MACs) are removed
  first; render() writes only their "on" form, so they are also checked for separately (`unwanted: ...`). If the
  repair fails, the switch's lines stay in the record, and the next push removes them as well.
  Router ports and drop entries are compared as sets in their scope (Multicast and blocked clients): a missing
  line is added, one the controller does not want is removed.
  Each difference is logged (`drift on <block>: ...`). With `CISCO_APPLY=0` the check only logs.
- **Normalising.** IOS 16.12 leaves defaults out of the running config: `speed auto`, `duplex auto`,
  `switchport access vlan 1`, `switchport trunk native vlan 1`, an allowed list of all VLANs, `spanning-tree
  vlan ... priority 32768` and `spanning-tree mst 0 priority 32768`, `system mtu 1500`, IGMP snooping on a VLAN
  and a VLAN's querier under the global one (only their `no` form is shown, so a wanted `no` form must be shown),
  `ip dhcp snooping information option` (likewise), `switchport port-security
  maximum 1`, a removed description. It writes VLAN lists as ranges (`1,20-22,30`, the DHCP snooping list too) and long
  lists over several `allowed vlan add` lines. `spanning-tree mode` is always shown, even after `no spanning-tree
  mode`. It rewrites some lines the agent types: a SPAN line gets the short interface name and loses the default
  `both`, a storm-control percentage reads `10.00`, a round pps rate is shortened (`pps 2000` reads `pps 2k`, `1500`
`1.5k`, `1200000` `1.2m`, while `1250` stays; the agent compares the numbers), and a secure MAC reads `0200.0000.0007` without `vlan N` for
  the port's native VLAN. In an access list it shows well-known ports by name and pads `deny`, in a DHCP pool it
  adds trailing spaces and drops zero lease minutes (Layer 3 and Switch ACL rules, above).
  In VTP server mode (the default) VLANs are not in the running config at all, so VLANs are checked against
  `show vlan brief`. Lines are compared per setting (one value per family, such as the mode or the native VLAN),
  so order and IOS's own spelling do not matter. A line the agent never writes (`no cdp enable` on an uplink) is
  not drift; a hand-made `shutdown` is, since the agent writes `no shutdown` on every port UniFi has enabled.
- **No loops.** If a block shows the same difference again right after a clean re-push, IOS writes that line
  differently from the agent, or keeps refusing it. The block is logged once and left alone until its desired
  lines change.

Proven on the 3850-12XS with the agent code run from a scratch copy against the switch and its controller
config: with no drift, a check took 0.9 s. A hand change (one port made an access port in VLAN 30 with a
description, and `no lldp run`) was reported as three differences on that port plus `missing: lldp run`. The
repair was nine lines (`lldp run` and that port's block), and the next check found the switch clean. The same
read-only check against a 3850-24T carrying production traffic (26 ports, 8 VLANs, a non-default native VLAN,
descriptions, hand-made `no cdp enable` / `no lldp transmit` on the uplink) found no drift, in 2.3 s.
`write memory` (`CISCO_SAVE=1`) was proven on a 3850-24T: after a push the saved config matched the running one
(`show archive config differences`, certificate encoding aside).

## Bootstrapping a Catalyst

`cisco/setup-switch.sh` sends `cisco/base-config.txt` over the console (via `cisco/console.py` on whatever machine
the console cable is plugged into): hostname, management address on Gi0/0 (Mgmt-vrf), Vlan1 address, a local
admin, SSH v2, HTTPS, NETCONF and RESTCONF. NETCONF answers within seconds; RESTCONF returns 502 for about two
minutes after `restconf`. The 3850-12XS may come up as stack member 2 (ports `Te2/0/x`). On the 3850-24T's
C3850-NM-2-10G uplink module only slots 3 and 4 are 10G (`Te1/1/3`, `Te1/1/4`); slots 1 and 2 are 1G.

## Results

- First push to a fresh 3850-24T: 207 lines in 8.5 s, no IOS errors. A change in the controller (port name, an
  access VLAN, STP priority) reached the switch 1.4 s after the controller sent it.
- Against a UDM Pro on Network 11.2.51: adopted like a USW Pro 24, the site's 7 networks translated (266 lines), a
  server on a trunk port with a non-default native VLAN, uplinked at 10G to a USW-Pro-24-PoE. The controller
  showed its real ports, traffic, uplink, the server as a client on the right port, and the switch in the
  topology. Moving the server's cable cost about 40 s, mostly spanning tree (see Spanning tree).
- Go-live on the same 3850-24T, a server on one port and a 10G uplink to the UDM's core switch, every change
  made in the UDM: port name and disable, storm control (unknown unicast logged), isolation, port security with a
  secure MAC per carried VLAN, their removal, LACP channel and SPAN session and their removal, hostname both ways,
  portfast trunk with BPDU guard on the server port, DHCP snooping with the uplink trusted (the server's lease
  renewal passed, binding on its port, nothing dropped), locate (no LED on the 24T, logged; the controller shows
  it), and a drift check that removed storm control, isolation and a description typed by hand. A Restart reloaded
  the switch: the server was off for 5 minutes and came back on the saved config before RESTCONF answered; the
  agent then pushed and saved the controller's config once (its own reload, no second push). The controller showed
  the real STP state (server port forwarding as edge, uplink as root port), temperature and the uplink's module.
  Found there and fixed: the 20-character prompt cut, the reload confirmation, and storm-control pps forms.
- Re-adopting under a new `DEVICE_MAC` with applying paused: the new device's default config was blocked, the
  port settings were restored in the controller, and the next config translated to "nothing to change". The
  agent now does this itself, with applying on (`docs/seed.md`).
- MAC learn times and port rates on the live 3850-24T, read-only (the backend's port table read twice, 32 s apart,
  by a separate process): 41 MAC entries reported with `uptime` 0 and then 32, `age` 0; the uplink's `bytes-r`
  about 4 MB/s on the second read, 0.0 on the first.

## Buffers on a 3850 with a 10G uplink

With a 10G uplink feeding 1G access ports, the 3850's default per-port buffer share drops packets in microbursts
even at low average load: one access port measured 228 output drops per second at about 16 Mbit/s and 2,300
packets/s (about 10% of the packets). `qos queue-softmax-multiplier 1200` (global; lets a port borrow more of the
shared buffer) took it to 0 per second at the same load, with no interruption. The agent manages it with
`CISCO_QOS_SOFTMAX`: a multiplier (100-1200) sets the line, `default` sets IOS's default 100 (IOS refuses a bare `no qos queue-softmax-multiplier`, and leaves 100 out of the
running config), unset leaves
the switch's own setting alone. Drift checks it against IOS's default, and a first push held after an adoption treats
a difference in it as harmless: it is the operator's buffer policy, not a controller setting. The base config
(`cisco/base-config.txt`) sets 1200 for a new switch.
