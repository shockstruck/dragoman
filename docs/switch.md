# On-switch agent (OpenWrt)

`dragoman-switch` runs on the switch itself, an OpenWrt switch, and presents it to a UniFi Network controller as a
UniFi switch: it informs, is adopted, reports its ports, and turns the controller's `system_cfg` into the switch's
own `/etc/config/network`. It is a separate program from the Python agent (`agent/`), written in Go so that one
static binary fits on the switch, and its source is `switch/`, its own Go module.

Target: a switch on OpenWrt with DSA, first of all the Realtek families RTL838x, RTL839x, RTL930x and RTL931x. **One
switch has run it**: an RTL9302D with 24 x 2.5G copper ports and two SFP+ cages, on OpenWrt main, adopted by a UDM Pro
(UniFi Network 11.2) since 2026-12-23. "Proven on hardware" and "Not proven", below, say what has and has not been
checked there. On any other switch it is a starting point: the agent reads the ports and tests the features by itself, and
what it finds is right on that switch, and has otherwise been checked only on fake switches in the tests and in an OpenWrt
virtual machine.

That switch is a NicGiga S25-2402P. OpenWrt has no image for it yet; its board support is proposed upstream in
[openwrt/openwrt#27841](https://github.com/openwrt/openwrt/pull/27841).

## How it differs from the Python agent

| | Python agent (`agent/`) | On-switch agent (`switch/`) |
|---|---|---|
| Runs | in a container beside the controller | on the switch, started by procd |
| Talks to the switch | over the network, as each backend's switch allows: SSH and RESTCONF (Catalyst), REST, HTTP, NETCONF, SNMP | locally: `uci`, `/proc`, `/sys` |
| Inform protocol | its own (`agent/inform.py`, `lifecycle.py`) | unifi-emu's `inform.Session` (MIT, `NOTICE`) |
| Translators | `agent/openwrt_*.py` | a port of them, `switch/internal/openwrt`, with the same output (both test against `switch/internal/openwrt/testdata/*.batch`), plus port isolation, IGMP snooping and MTU, which the Python ones lack |
| Adoption | over SSH (it runs an SSH server) or over inform | over inform only |
| Features | each backend's doc (`docs/cisco.md` has the most) | VLANs, port enable, forced speed, bridge STP, LLDP, port isolation, IGMP snooping, jumbo frames, broadcast storm control, port mirroring, egress rate limits, blocked clients, DHCP snooping, port security, loop protection, BPDU guard, edge ports (patched ustpd), voice VLAN over LLDP-MED, a backup uplink, port names, Reset Stats, Restart, PoE (untested on hardware) |

## Installing

`switch/openwrt/README.md`: build the binary, add it and the two files in `switch/openwrt/etc/` to an OpenWrt
image (or copy them onto a running switch), fill in `/etc/config/dragoman`, enable the service. It logs to the
system log (`logread -e dragoman`).

## Using it on another switch

What it takes depends on what the switch runs. Only the RTL9302D switch has been done.

| The switch | What it takes |
|---|---|
| Runs OpenWrt, Realtek RTL838x, RTL839x, RTL930x or RTL931x (Zyxel GS1900, Netgear GS108T and GS310TP, D-Link DGS-1210, HPE 1920 and many more) | The released binary and a settings file, then a careful test: the list below. **No such switch but one has run it** |
| Runs OpenWrt on another chip, with a DSA driver | The same, with the release's binary for its processor, and a network config in the form the agent expects |
| Could run OpenWrt, but has no port | Port OpenWrt to the board first (a way into the bootloader, a device tree, the PHYs and SFP cages). This is most of the work, and it has nothing to do with dragoman |
| Another Linux with root access (SONiC, some vendor systems) | New code for reading and changing the switch in place of the `uci` parts: `host.go`, the translators and the plan. The inform, adoption and LLDP code can be reused |
| A closed system (Catalyst IOS XE, most managed switches) | Not possible on the switch. Write a backend for the container instead: `docs/backends.md` |

For a switch that already runs OpenWrt:

1. **Look first.** Copy the binary to the switch's `/tmp` and run `/tmp/dragoman-switch -probe`. It changes nothing and prints
   the board, chip, ports, features and free flash, without MACs, serial numbers or addresses. Check that the ports, their
   kinds and speeds are right; the settings can correct them ("Which ports", below). **Post the output as a
   [hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md) even if you go no
   further.**
2. **Settings.** `model`, `model_display` and `sysid` should name a UniFi model with the same ports, and `uplink` is the port
   toward the controller: it must be right, as it is what the agent protects, and with DHCP snooping (on by default in
   UniFi) the only port DHCP servers are heard on.
3. **Room.** The binary takes about 1.5 MB of an image. Many of these boards have 16 MB of flash in all or less.
4. **Network config.** The agent expects one VLAN-filtering bridge called `switch`, and the switch's own address on an
   interface called `lan` on `switch.<vlan>`. OpenWrt's Realtek images start that way; most other targets use `br-lan`
   and have to be changed first. A section that clashes and is not in the agent's takeover list ("Takeover", below) makes it refuse the config and name the section.
5. **What the driver does in hardware.** The agent claims port isolation, storm control, mirroring, egress limits, DHCP and IGMP
   snooping, loop protection and jumbo frames only where the driver takes them ("Which features", below, with what each Realtek
   family has). **That a driver takes a setting does not prove that the chip acts on it**: measure what you rely on, as
   "Proven on hardware" does, and turn off in the settings what does not work.
6. **PoE.** The agent uses OpenWrt's `realtek-poe` daemon or the kernel's PoE drivers, whichever the switch has
   ("PoE", below). No switch with PoE has run it.
7. **First run.** Dry run, then apply with the rollback on, as in the README's quick start. Keep another way in, such as the serial console. Test the rollback on purpose before you rely on
   it.

A pull request that makes a switch work better is welcome: say what you ran it on and what you saw (`CONTRIBUTING.md`).

## Looking first: -probe

`dragoman-switch -probe` prints what the agent finds: the board, OpenWrt version, switch chip, ports, bridge, features,
temperature, memory and free flash. It changes nothing, needs no settings file, and prints no MAC, serial number, address
or host name, so its output can go into a
[hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md) as it is. What only a test
can show (below) reads `?`; `-probe -test-features` runs those tests too.

## Which ports

Read from the switch at each start and logged as `ports: 26: lan1-lan24 copper 2500, lan25-lan26 sfp 10000`:

- The ports are the network devices of the switch chip's driver (DSA) named `lan...`, the ones OpenWrt's own first-boot
  script puts in the bridge. `lan1`, `lan2`, ... `lan10` are UniFi ports in that order, any other name after them. A gap in the
  numbers closes: UniFi's port numbers are positions.
- A port with an SFP cage in the device tree is a cage, one with a PHY is copper. A PHY that does fibre only makes a cage, and
  a port with neither, on a `1000base-x` or `10gbase-r` link, is a cage whose module cannot be read.
- A copper port's speed is the fastest twisted-pair mode its driver lists. A cage's is the chip's, 10G on RTL93xx and 1G
  on RTL83xx, because the modes a cage lists depend on the module in it (on the RTL9302D an empty SFP+ cage lists 1G only).
- What is assumed and not read is logged: a combo port (one port, a copper and an SFP socket) is taken as copper, an unknown
  speed as 1000.

If something is wrong, say so in the settings (and in a hardware report): `option ports 'lan1 lan2 ...'` for which
netdevs and in what order, and a `list port '<netdev> copper|sfp <Mbit/s>'` line, kind or speed or both, for each port to
correct.

UniFi draws the faceplate of the `model` in the settings, not the ports reported, so choose a UniFi model with the same
ports. The controller is told each port's `media` and `speed_caps`: `GE`/1048623, `2P5GE`/1048687 and `SFP+`/1048928, as real
UniFi switches report them (`docs/protocol.md`), and `SFP`/1048608, `FE`, `5GE` and `10GE` by the same bits, not checked against
a real switch.

## Which features

VLANs, port enable and speed, spanning tree and LLDP with the voice VLAN are always there. The others depend on the chip and the driver, so the
agent claims to the controller, and translates, only what it finds. The start log has a line for each, such as
`feature storm_control: off (refused: ...)`.

| Setting | How it is found out |
|---|---|
| `storm_control`, `storm_multicast`, `storm_unicast`, `egress_limit`, `mirroring`, `blocked_clients`, `dhcp_snooping`, `loop_protection`, `acl`, `mac_acl` | the driver is asked to take a rule of that kind (`skip_sw`: refused unless the driver takes it), which is then removed |
| `port_security`, `dot1x` | the locked flag of a bridge port without a link is set and cleared again. `dot1x` found once stays on after an OpenWrt upgrade that leaves no port to test on: off would open every port it closes |
| `isolation` | a bridge port's isolated flag is set and cleared again. On a kernel before 6.18 it counts as not available: there the bridge may keep the flag without telling the driver |
| `jumbo` | read: the driver's largest MTU on every port is at least 9216 |
| `l3_routing` | not found out: off unless set to `1`, and then only with firewall4 installed and enabled ("Routing") |
| `igmp_snooping` | by age, since the driver gives no sign of it: a Realtek switch on an OpenWrt snapshot from 2026-12-22 (8cf07bd664) or later, or a release from 2027 on |
| `port_stp` | asked: ustpd's `port_config` knows `stp` ("Port security, BPDU guard and edge ports") |
| `lag`, `flow_control`, `igmp_advanced`, `dhcp_guarding` | never on by themselves: only with `1` in the settings file ("Link aggregation", "Flow control", "IGMP snooping", "Blocked clients, DHCP snooping and loop protection") |
| `qos` | off unless set to `1`, and then only if the driver takes the filters and the strict queues of a profile ("QoS profiles") |

- **An accepted rule is not proof that the chip acts on it.** It says that the driver took it. Only a measurement shows the rest,
  and only the RTL9302D has been measured ("Proven on hardware").
- The tests use ports without a link that are not the uplink and have no tc rules or limits on them, for well under a
  second each; ports in use are not touched. With no such port (one for most, two for mirroring) a feature counts as not
  available. The agent itself, at its start, also takes a port whose only tc rules are its own, and sets them again with the
  config; `-test-features` never does, as it may run beside the agent. What a driver accepted is kept in `state_dir/features.json` for that kernel, so a restart with every port in
  use finds the same. A refusal is asked again at the next start.
- **In a dry run nothing is tested**, as a dry run changes nothing: all but `jumbo` and `igmp_snooping` then appear in the
  controller once `apply` is `1`.
- Each setting takes `auto` (the default, as above), `0` (off) or `1` (on, whatever the test says).
- A setting the controller sends for a feature that is off is logged and left out.

What OpenWrt's Realtek driver holds, read from its source (`target/linux/realtek/files-6.18/drivers/net/dsa/rtl_otto` at
7f6df9c, 2026-12-23) and tried on the RTL9302D only:

| | RTL838x | RTL839x | RTL930x | RTL931x |
|---|---|---|---|---|
| Port isolation | yes | yes | yes | yes |
| Port mirroring | yes | yes | yes | yes |
| Egress rate limit | no | no | yes | yes |
| Broadcast storm control (since 2026-12-14) | no | no | yes | no |
| Multicast and unknown-unicast storm control; QoS profiles; MAC ACL rules | no | no | with our patches | no |
| Drop and trap filters (blocked clients, DHCP snooping, loop protection, ACL rules) | yes | yes | yes | no |
| Multicast groups in the chip (IGMP snooping) | yes | yes | since 2026-12-22 | since 2026-12-22 |
| Link aggregation: trunks | 8 | 16 | 16 | 16 |
| Unknown multicast kept off a port | yes | yes | no | no |
| Largest frame | 10000 | 12288 | 12288 | 12288 |

OpenWrt releases up to 25.12 have an older driver that was not read.

## Settings

`/etc/config/dragoman`, section `config dragoman`. The agent checks the file at start and exits with code 78, one line
per problem; `dragoman-switch -check` checks it without starting.

| Option | Default | What |
|---|---|---|
| `inform_url` | required | `http://<controller IP>:8080/inform`. An IP address, not a name: the controller refuses a host name in the inform URL a device reports. Plain `http` only (informs are plain HTTP with an encrypted payload; the binary carries no TLS) |
| `mac` | required | the MAC the switch presents: its identity in the controller. A new MAC is a new device |
| `model`, `model_display` | `US24PRO`, `USW-Pro-24-PoE` | the UniFi model reported; it decides the faceplate the controller draws |
| `sysid` | not sent | the model's system id, decimal or `0x` hex |
| `version` | `8.0.8.17876` | the firmware version reported |
| `hostname` | the switch's host name | |
| `ip` | the switch's own address toward the controller | the address reported (see "Adoption") |
| `uplink` | required | the port toward the controller: reported as the uplink, and checked before every apply. Only a switch with 26 ports may leave it out, for `lan24` |
| `backup_uplink` | none | a second port toward the controller, which spanning tree keeps blocked until `uplink` fails ("Backup uplink", below) |
| `ports` | from the switch | the ports' netdevs in UniFi port order, separated by spaces ("Which ports") |
| `list port` | from the switch | `'<netdev> copper\|sfp <Mbit/s>'`, one line for each port to correct |
| `poe` | `1` | `0` does not look for PoE ("PoE") |
| `poe_budget` | `0` | the PoE budget in watts to report; `0`: what the PoE daemon says |
| `isolation`, `storm_control`, `storm_multicast`, `storm_unicast`, `egress_limit`, `mirroring`, `blocked_clients`, `dhcp_snooping`, `loop_protection`, `acl`, `mac_acl`, `port_security`, `dot1x`, `edge_ports`, `port_stp`, `igmp_snooping`, `jumbo` | `auto` | `0` or `1` to decide it by hand ("Which features") |
| `lag` | `0` | `1`: link aggregation ("Link aggregation") |
| `qos` | `0` | `1`: QoS profiles, if the driver takes them ("QoS profiles") |
| `l3_offload` | `1` | `0` keeps routing out of the switch chip ("Routing in the chip") |
| `igmp_advanced` | `0` | `1`: IGMP fast leave ("IGMP snooping") |
| `dhcp_guarding` | `0` | `1`: a network's DHCP servers by name; an RTL93xx needs a patched driver ("Blocked clients, DHCP snooping and loop protection") |
| `flow_control` | `0` | `1`: pause frames follow UniFi's flow control ("Flow control") |
| `l3_routing` | `0` | `1`: networks are routed on the switch ("Routing") |
| `apply` | `0` | `0`: dry run, log the `uci batch` and change nothing. `1`: apply, with rollback; no adoption is taken ("Adoption") |
| `rollback` | `90` | seconds (30-3600) an applied config has to let the agent reach the controller again |
| `allow_reboot` | `0` | `1` lets the controller's Restart reboot the switch |
| `lldp_transmit` | `1` | `0` stops the switch sending LLDP frames; neighbours are still heard and reported |
| `state_dir` | `/etc/dragoman` | where the state is kept (on flash: see "State") |

## Adoption

Inform only. The switch informs with the default key and the controller answers HTTP 404 and lists it as pending.
On Adopt, the controller's next answer is a `setparam` with the new key in `mgmt_cfg`; the agent takes it (only while
it still holds the default key: unifi-emu's rule, as `docs/protocol.md`, "Lifecycle") and informs with it from then
on. Forget in the controller sends `setdefault`: the agent goes back to the default key and pending, and leaves the
switch's network config as it is.

**Adopt it with `apply '0'`.** While `apply` is `1` and the switch is not adopted, the agent refuses every adoption and logs
`ADOPTION REFUSED`: the default key is public, so whoever answers in the controller's place could otherwise adopt the switch
and change it at once. An adopted switch is not affected, and keeps its adoption over a restart or a change of `apply`. After a
Forget, or if `state.json` is lost: set `apply '0'`, restart the service, adopt, look at the dry run's log, then set `apply '1'`.

The controller adopts over SSH instead when the address a device reports is the one its informs come from
(`docs/protocol.md`, "Adoption"), and this agent has no SSH server to answer it: the switch's own SSH login refuses
the controller's factory login, and the controller marks the device as failed to adopt. Not tried with this agent.
If it happens, set `ip` to an address that is not the switch's (the lab controller adopted devices reporting an
unused address on its own subnet over inform), delete the device in the controller and adopt again. The controller
then shows that address for the switch.

## Config apply

Each `system_cfg` push is rendered by the translators (`docs/openwrt.md` has what is translated to what) into the
full desired state of the agent's sections, all named `unifi_*`, and compared with `uci show network`. The batch
holds only what differs: the sections to take over, the agent's sections the config no longer has, and each changed
section deleted and written whole. A section that is not there yet is not deleted first (`uci batch` would stop at
the error). If nothing differs the config is reported applied at once.

The controller's cfgversion is reported only once a config is applied (unifi-emu's `DeferCfgVersion` and
`MarkApplied`). Until then the controller shows the device as provisioning and sends the config again with every
answer; the agent acts on it once.

**Dry run** (`apply '0'`): each new config's batch is logged once, nothing is changed, and the cfgversion is not
reported, so the controller keeps showing the device as provisioning. If the switch already has the config, it is
reported applied. A config that would be refused with `apply '1'` is logged as such. After a restart the pending
config is logged again (or applied, if `apply` is now `1`).

**Apply** (`apply '1'`), in order:

1. Refuse the config if the management path would not survive it: `network.lan` must sit on `switch.<vid>`, the
   config must have VLAN `<vid>`, the uplink port must be in it (untagged or tagged) and must stay enabled. The agent
   never writes `network.lan` or any section outside its own and the takeover list.
2. Wait while somebody's own changes to the network config are not committed (`uci changes network`): the agent's commit
   would take them along. It looks again before every inform.
3. Copy `/etc/config/network` into `state_dir/rollback.json`, with `firewall` and `dhcp` if routing changes them: they are
   committed, reloaded and rolled back together with it.
4. `uci batch` with the batch on stdin, then `uci commit network`. If either fails: `uci revert network` (and the
   copy written back after a failed commit), and the config is refused.
5. `/etc/init.d/network reload`, run in a session of its own (`setsid`) so it cannot take the agent with it; the agent
   waits for the script up to 60 s. A change of a link aggregation takes two reloads, and in some cases a restart ("Link aggregation").
6. Probation: informs every 5 s. The first inform sent at least 10 s after the reload that the controller answers
   (HTTP 200, empty or with an answer sealed with the device's key, or 404) confirms the config: the copy is deleted
   and the cfgversion reported. If no such answer comes within `rollback` seconds, the copy is written back to
   `/etc/config/network` and the network is reloaded, and the config is logged as rolled back. A config that changes no
   network setting goes on probation too when it puts a new tc rule on an uplink (a rate limit, say).

A refused or rolled-back config is not tried again until the controller sends another one or the agent restarts.
Until then the switch is kept on the applied config: clients can be blocked, and port security, the guards, the port names
and the tc rules are the applied config's, after a restart too.
If the agent stops while a config is on probation (crash, power cut, a reload that killed it), it finds
`rollback.json` at the next start and gives the config a new `rollback` period from there.

**Drift.** Before each inform the agent compares the switch's network config with the config it last applied. If
its sections were changed behind its back, it logs which, and re-applies the config (the same steps, with
rollback), at most once every 10 minutes. Only with `apply '1'`.

### Takeover

On the first real apply the agent deletes the sections that would clash with its own, and only these: what OpenWrt makes on
its first boot, and names a hand-made config may have used.

| Section | Replaced by |
|---|---|
| `network.switch` (the bridge) | `unifi_switch` |
| `network.lan_vlan`, `network.trusted_vlan` (bridge VLANs on `switch`) | `unifi_vlan<id>` |
| `network.port_lan1` and so on, one per port (port devices) | `unifi_lan1` and so on |

A section clashes when it is a `device` with the name of one the agent writes (`switch` or a port) or a
`bridge-vlan` on `switch`. One that clashes and is not in this list (`switch/internal/openwrt/plan.go`, `Takeover`)
makes the apply refuse, naming it; nothing is deleted. Sections that do not clash are never touched.

The `macaddr` of a replaced section is carried into the agent's section, and kept from there on later applies, so the
bridge and ports keep their MAC. `stp` is not carried: the controller's `switch.stp.status` decides it (STP off when
the controller has it off).

## What is reported

Read on every inform from `/proc` and `/sys`, without starting a process (one `uci -q show network` per inform), and
the MAC tables from netlink once a minute:

- per port: link (`carrier`), administratively up (`flags`: netifd takes a port down for `enabled '0'`), speed and
  duplex, the counters from `/proc/net/dev` (the rtl930x driver fills them from the switch's hardware counters:
  on the test switch `lan1` counted 32 MB received while the CPU port saw 44 KB), and the bridge's STP state
  (`brport/state`). `autoneg` is what the network config says for the port (`autoneg '0'` is off), not read back.
- each port's MAC table, from one `RTM_GETNEIGH` dump of family `AF_BRIDGE` (what `bridge fdb show` prints; the
  image has no `bridge` tool, so `dragoman-switch -fdb` prints it). That dump holds the switch chip's own table,
  through the DSA driver, with every address the chip learned, and the bridge's table, with the addresses the CPU
  saw. Each entry has its VLAN; `age` is the time since the last frame from the address when the bridge saw one,
  else 0; `uptime` is since the agent first saw the address on that port and VLAN (since its own start at most). The
  bridge's own addresses are left out. The dump is read once a minute, not on every inform: the realtek driver walks
  the chip's whole table once per port, about 2 s of kernel time on the RTL9302D.
- the LLDP neighbours heard on each port (LLDP, below), as `lldp_table`.
- the temperature of the kernel's first thermal zone (the RTL9302D's own sensor) as `has_temperature` and
  `general_temperature`, and `overheating` from 10 degrees C below that zone's critical trip point (105 on the
  RTL9302D, where the kernel shuts the system down); the agent claims `sys_error_caps` OVERHEATING (2).
- per SFP+ cage `sfp_found`, and for a module its vendor, part number, revision, serial and the first standard its ID
  page claims (`sfp_compliance`, such as `10GBASE-SR`; a direct-attach cable is `DAC`, as a USW Pro reports its
  own) and, if it has diagnostics, `sfp_temperature`, `sfp_current` (mA), `sfp_txpower` and `sfp_rxpower` (dBm; -40 for no light),
  read once a minute through the ethtool module EEPROM ioctl, what `ethtool -m` reads.
  `sfp_rxfault` and `sfp_txfault` are not reported.
- uptime, load, memory and CPU use from `/proc`. `kernel_version` and `architecture` are those of the model it poses as
  (`docs/protocol.md`, "Hardware identity"), not the switch's own.
- per port also the number of link losses, jumbo frames (an MTU above 1500) and the satisfaction score, and for the switch
  its spanning tree priority and the management interface's counters. The spanning tree root and the ports' path costs are
  reported only while the kernel runs spanning tree: with ustpd the kernel does not know them.

PoE, if the switch has it ("PoE"). Not reported, because the switch has none or the agent cannot read them: fans, port names.

## LLDP

The agent runs LLDP itself (`switch/internal/lldp`), with no daemon: one raw socket for EtherType 0x88cc on all
ports. The realtek DSA driver traps LLDP frames to the CPU on every port, so they reach it; the chip does not
forward them between ports.

- Heard: chassis ID, port ID, port description, system name and TTL of each neighbour, kept until its TTL runs out,
  a TTL-0 frame says it left, or the port loses its link; at most 8 per port. Reported as `lldp_table` entries with
  `chassis_id` (upper-case MAC), `local_port_idx`, `local_port_name`, `port_id`, `port_descr` and `is_wired`, the
  fields the Python agent sends; a neighbour whose chassis ID is not a MAC is left out. The controller draws the
  topology from them: an entry whose `chassis_id` is a known device's MAC places this switch under that device.
- Sent (with `lldp_transmit '1'`), every 30 s on each port with a link, TTL 120: what a UniFi switch sends, read from
  one (USW Flex 2.5G 5, 7.4.12): chassis ID (the configured `mac`), port ID and description `Port N`, system name
  (`hostname`), system description `<version>, <model>`, and the bridge capability. The two IEEE 802.3 TLVs a UniFi
  switch adds are not sent. On a clean stop it sends TTL 0 on each port.
- LLDP-MED (`feature_caps` LLDP_MED, 16), on ports with `switch.port.N.lldpmed.opmode=enabled`: once a neighbour on the
  port speaks LLDP-MED (a phone), our frames there carry the MED capabilities and, if the port has a voice VLAN
  (`switch.vlan.V.port.N.voice=enabled`) that it carries tagged, the voice policy: that VLAN, priority 5, DSCP 46. A new
  phone gets the frame at once instead of at the next 30 s round. `topology_notify` is ignored (an SNMP notification).

## What is claimed

Only what the translators do, removal included (`switch/internal/agent/payload.go`), and this switch takes ("Which features"): `switch_caps.feature_caps` STP
and `vlan_caps` access and tagging (6). Port enable/disable and forced speed need no bit. `fw_caps` is unifi-emu's
placeholder bit, which nothing reads; no SSH, no firmware update, no debug terminal. LLDP needs no claim. Port
isolation (`feature_caps` PORT_ISOLATION, 4): `switch.port.N.isolation=enabled` becomes `isolate '1'` on the port's
device section, the bridge's isolated port, which reaches only ports that are not isolated (as UniFi's), enforced
by the realtek driver in the chip. The controller sends the key only for an isolated port; without it nothing is
written, and netifd clears the flag. IPv4 ACL rules are claimed by their count (`max_custom_ip_acls` 64), link aggregation
(LACP, 8192, with `max_aggregate_sessions` 8) only when set. Routing (L3_ROUTING, 1) comes
with its two limits, also only when set. MAC ACL rules are claimed by their count too (`max_custom_mac_acls` 16), if the driver takes them. 802.1X (DOT1X, 2): below.

IGMP snooping (`feature_caps` IGMP_SNOOPING, 256; the basic claim): see IGMP snooping, below. Jumbo frames
(`feature_caps` JUMBO, 524288): see MTU, below. Storm control (`feature_caps` STORM_CONTROL, 8, rates in packets per
second), egress rate limits (EGRESS_RATE_LIMIT, 32) and one mirror session (`max_mirror_sessions` 1): see Storm
control, mirroring and egress rate limits, below. Routing (L3_ROUTING, 1, with `max_l3_intf` 64 and `max_static_routes`
256), only where it is turned on: see Routing, below. QoS profiles (PROAV_QOS, 8388608, with `max_qos_profiles` 8 and
`max_class_maps` 64), also only where turned on: see QoS profiles, below.

## Storm control, mirroring and egress rate limits

Neither is netifd config: the agent puts tc filters on the ports (`openwrt.TCRules`), each `skip_sw`, so a rule
exists only if the switch chip took it. It owns each port's `clsact` qdisc: on the ports whose rules change it deletes
the qdisc (and its filters) and adds the rules again; on its first pass after starting it clears every port. A port with
a rule the chip refused is tried again every 10 minutes. The
rules follow a config when it is applied (also when the network config itself is unchanged), are put back as they
were on a rollback, and are checked with the drift check. The image needs `tc-tiny`, `kmod-sched-core`,
`kmod-sched-flower` and `kmod-sched-act-police`.

- Mirroring: `switch.port.D.opmode=mirror` with `.mirror_port=S` is a `matchall` filter with a `mirred egress mirror
  dev D` action on both of S's hooks, so what S receives and sends is copied to D; D carries no VLAN while it mirrors.
  One session is claimed (the RTL930x has four mirror groups).
- Egress rate limit: `switch.port.N.egress_rate_limit_kbps=K` is a match-all `flower` filter with a `police rate
  Kkbit` action on N's egress hook, the chip's per-port egress bandwidth control (16 kbit/s steps; the burst is not
  used on egress). Claimed as EGRESS_RATE_LIMIT (32). The chip holds back the sender with pause frames as well as
  dropping: a PC sending at line rate through a 50 Mbit/s limit slowed to 49 Mbit/s.
- Storm control: `switch.port.N.stormctrl.status=enabled` with `.bcast=R` is a `flower dst_mac ff:ff:ff:ff:ff:ff`
  filter with a `police pkts_rate R pkts_burst B` action (B = R, at most 60000) on N's ingress, which the driver
  turns into the chip's per-port broadcast limiter. The chip cannot police a port whose received frames it mirrors: the
  mirror wins over all three kinds, with a note.
- `.mcast=R` and `.ucast=R` do the same in the chip's two other limiters, which OpenWrt's driver does not offer: they need
  `switch/openwrt/patches/realtek/0002-*.patch`. Each kind is found out by itself; without the patch broadcast is limited
  as before and the others are noted in the log.
  - Multicast is every group address but broadcast, whether the chip knows the group or not (`dst_mac
    01:00:00:00:00:00/01:00:00:00:00:00`). That filter names broadcast too, which the chip counts apart. So a broadcast
    limit always stands ahead of it, and if none was asked for it is one that no port can reach (16 million a second).
  - Unicast is only what goes to a station the switch does not know (`l2_miss 1`), not all unicast.
- Percentages (`type=level`) are not claimed: the chip counts frames here, and 1 % of a port's speed is another number of
  frames for each frame size.

## Blocked clients, DHCP snooping and loop protection

More `skip_sw` tc filters (`openwrt.GuardRules`), on the ingress of every port but the uplink: a drop there could cut the
switch off its controller. They use the packages named above.

- Blocked clients: a `flower src_mac <MAC>` drop per client and port, from the controller's list (`blocked_sta`, and the
  `block-sta` / `unblock-sta` commands, which arrive with the answer to the next inform, up to half a minute later). No claim is needed. The list is the whole site's, so at most
  32 are taken, with a note: each costs a rule on every port, of the 1024 the driver has room for.
- DHCP snooping (DHCP_SNOOPING, 128; `switch.dhcp_snoop.status=enabled`, UniFi's default): a drop of IPv4 UDP from port 67,
  what a DHCP server sends. Only a server behind the uplink is heard: with one on any other port, turn DHCP
  snooping off in the controller first, or name it in the network's DHCP guarding (below). IPv6 is not covered.
- DHCP guarding (`option dhcp_guarding '1'`; a network's setting; `switch.dhcp_guard.N.server/.vlan/.status`): on every port but the uplinks that carries a guarded
  network, only the servers named for it are heard; a named one may be on any port, also with DHCP snooping on. The chip hands the
  port's DHCP server frames to the processor (`trap`), and an nftables table, `netdev dragoman_dhcp`, lets the named ones through: it knows an untagged
  frame's network from the port's settings, which no tc filter can say. The table is loaded before the traps and taken off after them, looked
  for once a minute, and if it does not load DHCP snooping stays as it was, with a line in the log. What comes in by an uplink is not
  judged here. IPv4 only. `nft list table netdev dragoman_dhcp` counts what was dropped. No claim for it is known.
  **An RTL93xx needs `switch/openwrt/patches/realtek/0004-*.patch`.** OpenWrt's own driver takes the rule but then loses the frames that are let
  through, so the named servers would not be heard either. The agent cannot see that, so the feature is off until you set it.
- Loop protection (KEEPALIVE_LOOP_PROTECTION, 1048576; `switch.port.N.keepalive=enabled`; `switch/internal/loopguard`): a
  probe (EtherType 0x9000, to `cf:00:00:00:00:00`) leaves each such port with a link every 5 s, and a filter traps it to the
  CPU when one comes in. A port that gets back its own probe of this run is shut and reported as `error_disabled` with
  reason 1. It opens again on the controller's Re-enable, after 5 minutes, when loop protection is turned off, and
  when the agent stops. A probe that comes back on another port is a loop through two ports, which spanning tree
  handles. The uplink is never probed (a note), and a dry run probes nothing. The agent reads both guards' frames from one
  socket that takes every protocol, as only such a socket sees a frame on the port it came in by, before the bridge has
  it; a filter in the kernel passes what the guards need and nothing else.

The chip refuses a filter that could match a broadcast on a port whose broadcasts it limits. On a port with storm control
the drops above therefore match only frames to a single station, with a note: broadcast and multicast frames of a blocked
client, and broadcast DHCP answers, still pass there.

## Port security, BPDU guard and edge ports

- Port security (PORT_SECURITY, 512; `switch.port.N.port-security=enabled` with `.port-security.mac.K`): the bridge port is
  locked (`IFLA_BRPORT_LOCKED`), and each listed address is a static entry on it in every VLAN of the port, both set over
  netlink (`switch/internal/bridge`), as netifd has no option for them. A locked port takes in only frames from those
  addresses; the driver has the chip do it. Locking also drops what the port had learned, and turns learning off on it: the
  Linux bridge learns the sender of a frame to a reserved address (LLDP, EAPOL, LACP) on a locked port too, and one such
  frame would let him in (seen on Linux 6.12; every version up to 0.12.0 locks without that). On a port 802.1X controls the
  list says who may authenticate ("802.1X", below). The lock is checked every cycle
  and put back after a network reload, so a port that a reload rebuilds is open for up to about 5 seconds. If an address
  cannot be set the port is locked without it. A port with an empty list takes nothing in. The uplink is never locked.
  The bridge holds an address on one port per VLAN: one listed for several ports counts on the first, with a note.
  Refused frames are not counted or reported.
- BPDU guard (`stp_caps` BPDU_GUARD, 1; `switch.port.N.stp.bpdu_guard=enabled`; `switch/internal/loopguard`): a spanning
  tree frame on such a port shuts it, reported as `error_disabled` with reason 2. It stays shut until Re-enable, until the
  guard is turned off, or until the agent stops. The uplink is never guarded. It works with spanning tree
  off too on a Linux bridge; whether a switch chip then still passes those frames to the CPU is not known.
- Edge ports (`stp_caps` AUTO_EDGE, 2; `switch.port.N.stp.edge=auto|enabled|disabled`): `enabled` lets a port forward as
  soon as it has a link, `disabled` never treats it as an edge, `auto` (ustpd's own way) finds out in about 3 s. OpenWrt's
  ustpd has no setting for it: the claim is made only with the patch in `switch/openwrt/patches`, which adds the ubus
  method `ustp port_config`. The agent sets it on a change, and every 10 minutes in case ustpd was restarted.
- Spanning tree off on a port (`switch.port.N.stp.port_mode=disabled`): it forwards at once, sends no BPDUs and drops those it gets, so **a loop
  through it is not noticed**; loop protection on the port is the thing to have on then. It needs both patches of `patches/ustp`. An uplink keeps
  spanning tree while there is a `backup_uplink`: the two would be a loop.

## 802.1X

`switch/internal/dot1x`, claimed as DOT1X (2). A controlled port is locked, as with port security, and the agent gives a host
an entry on it when a RADIUS server accepts the host. The agent is a pass-through authenticator: it carries EAP between the
host and the server and decides on no credential itself, so the EAP method is the server's and the host's business.

**Why not hostapd.** Its wired driver authenticates hosts by EAPOL, but does nothing to the port or the bridge (it has no
`sta_set_flags`), asks a RADIUS server about an address only for Wi-Fi stations (`hostapd_allowed_address` is called from
`ieee802_11.c` alone), and has no idle timeout or fallback VLAN for a wired port. UniFi's MAC Address mode needs all of
that, and so a RADIUS client in the agent anyway. It would also need the full hostapd package: the basic and mini ones are built without RADIUS. What is left to
write is the EAPOL framing and one kind of RADIUS request; the cryptography of EAP stays in the server. Nothing has to be
installed.

| UniFi `system_cfg` | On the switch |
|---|---|
| `switch.dot1x.status=enabled`, `switch.radius.auth.N.ip/.port/.secret` | the servers, in the controller's order. The next one is asked when one does not answer (three tries of 2 s); a new authentication begins with the one that answered last |
| port `dot1x.mode=force_authorized`, or no mode | the port is not controlled |
| `auto` (Credentials) | one host that authenticates opens the port to every host behind it, until it logs off or the link goes down |
| `multi_host` (Multiple Credentials) | each host authenticates; only those pass |
| `mac_based` (MAC Address) with `.idle_timeout` | as `multi_host`, and a host that does not speak 802.1X is asked about by its address: user name and password both twelve upper-case hex digits, as UniFi documents it |
| `force_unauthorized` | the port takes nothing in |
| any other mode | as `force_unauthorized`, with a note |
| `switch.dot1x.dynvlan=enabled` | the VLAN in the server's answer (Tunnel-Type 13, Tunnel-Medium-Type 6, Tunnel-Private-Group-ID a number) |
| `switch.dot1x.guest_vlan` | the VLAN of hosts the server refuses, and of hosts that do not speak 802.1X |

**It fails closed:**

- An uncontrolled port and a controlled one differ in the network config: the controlled one's device section has `option auth '1'`. Netifd
  then gives the port no VLAN until the agent says so, which it does when the port is locked, and takes them away when
  the link goes down. So after a boot, and with the agent stopped or crashed, a port with a new cable passes nothing.
- No server, no answer, or an answer that does not check out: nobody is let in. A host that is in and starts again (or for whom
  somebody forges an EAPOL-Start) stays in until its session runs out. A session the server wants renewed ends if that fails.
- **When the agent restarts** every session ends: it locks the controlled ports, takes off the addresses of the run before and asks the ports who is
  there. Hosts with a supplicant were back after 2 to 4 s in the test, known addresses with their next frame. After a stop the ports are shut. If the agent is
  killed, hosts that were in stay in until it is started again (procd does, 15 s later) or their link goes down, and nobody else gets in,
  except on a port a host had opened to all (`auto`).
- An answer counts only if its Response Authenticator and exactly one Message-Authenticator are right (Blast-RADIUS,
  CVE-2024-3596); **a server that sends no Message-Authenticator cannot be used**. FreeRADIUS 3.2.7 does.
  Requests carry it first. RADIUS itself is not encrypted: keep the servers on a network its hosts cannot reach.
- An unauthenticated host is not sent broadcasts, multicast or frames for unknown addresses either. The RTL93xx driver cannot
  keep those from a port, so there a port that waits for a password is in no VLAN until somebody is in. **With MAC Address, or a
  fallback VLAN, it stays in its VLANs and an unauthenticated host hears their broadcasts** (it can send nothing): its first frame has to reach the agent.
- What it can make the agent do is bounded: 100 frames read a second and socket, 10 authentications begun at once and one a second after that, 4 waiting
  for a server, 64 hosts remembered and 32 let in, all per port, so it takes them from its own port only.

**Never controlled:** the uplink and the backup uplink, a mirror destination and a port of an aggregation. The port stays
open, with a note.

**VLANs from the server.** A port has one native VLAN, so an assigned (or fallback) VLAN takes the place of all the port's VLANs, set on the
bridge port over netlink and not in the network config, where it is no drift. The port's own come back when the last host in
it is gone. A second host that belongs in another VLAN is refused, and so is one whose VLAN the switch does not have or is
given as a name. Without an assigned VLAN a host may use every VLAN of the port, tagged ones included. A host in the fallback VLAN gives way to one that is let in,
and is asked about by its address again every 5 minutes. A host for whom no server answered is not put there.

**Idle timeout.** The chip forwards a known host's frames without the agent, so who is silent shows only on a port with one
host and nobody else heard, by its counter. Otherwise, half way through the timeout the hosts' entries come off for a moment and the next frame of each, which is lost, puts it
back. 60 s is the shortest used.

**An address in use on another port:** a host that authenticates by 802.1X moves here; one known by its address alone is refused until the
other is gone. With port security on the port, only listed addresses may authenticate, and in `auto` it opens to the list
instead of to everybody. An address port security allows on another port is refused.

Reported per port: `dot1x_mode` (`unknown`, `force_auth`, `force_unauth`, `auto`, `mac_based`) and `dot1x_status`
(`disabled`, `authorized`, `unauthorized`), the words of `docs/cisco.md`. The secret is in `state.json` with the rest of the config (mode 0600) and in no log line.

Known limits: 802.1X without MACsec ties a session to an address, so somebody on the same port (behind the same hub) can use
an authenticated host's address, or log it off with a forged EAPOL-Logoff. No accounting, no change of authorization (RFC 5176), no VLAN names.
A port that is rebuilt by a network reload while a host is in is unlocked until the kernel's message about it has been read,
milliseconds later. A Forget opens the ports; removing the agent for good needs `auth` set to `0` in the device sections by hand. Deleting it is
not enough: netifd keeps the last value until it is restarted, and shuts the port the next time its link goes down. The agent writes the `0` itself.

## Backup uplink

A second cable from the switch toward the controller, over another path, takes over when the first one or a switch on its
way fails. Spanning tree does the switching; `option backup_uplink` names the port, and changes two things:

- It is treated as the uplink is: no DHCP snooping, blocked-client, loop protection, port security or BPDU guard on it, or a
  switch running on it would get no DHCP answers.
- The agent looks once a second whether both ports forward. That is a loop, and means that something between them does not
  pass spanning tree's frames on. After 3 s it shuts the backup port, reports it as `error_disabled` with reason 1, and opens
  it when the main uplink is gone or on Re-enable. It stays shut when the agent stops, and the next start opens it.

**Before plugging it in**, give the port the same networks as the uplink and spanning tree edge off, with spanning tree on in
the controller, and check that the path passes spanning tree's frames. A gateway in it may not take part itself: a UDM Pro
(UniFi OS 6.1) runs no spanning tree and does pass them on. `apply '0'` watches nothing.

## Routing

Networks whose router in UniFi is this switch, the switch's static routes, their DHCP, and Isolate Network. **Off until
`option l3_routing '1'`**, for two reasons:

- **What the chip does not take goes through the switch's processor**, which carries a small part of what the ports do and runs spanning
  tree and the agent too. Nothing in the controller says so; the agent's log does ("Routing in the chip", below).
- It takes over a job the gateway may be doing, and what the switch routes the gateway's firewall and threat detection do not see.

It needs `firewall4`, installed and enabled, as nothing else would keep the networks apart. DHCP needs `dnsmasq`, installed
and enabled; without it the networks are routed and the missing DHCP is logged. **Before enabling dnsmasq** run
`uci set dhcp.lan.ignore=1; uci commit dhcp`: OpenWrt's own config has it serve DHCP on the management network.

| UniFi | OpenWrt |
|---|---|
| each `switch.routing_interface.N` | `network.unifi_l3_<vlan>`, a static interface on `switch.<vlan>`, and `network.unifi_l3dev_<vlan>`, which turns IPv6 off on it |
| `route.K` with `gateway=<ip>` / `Null0` / `interface=<id>` | `network.unifi_route_<N>_<K>`: by the next hop, `type blackhole`, or out of that network |
| the transit's default route | the same, as 0.0.0.0/1 and 128.0.0.0/1 |
| `opmode=dhcp_server` | `dhcp.unifi_dhcp_<vlan>`: range, lease time (at least 2 minutes), gateway and DNS servers |
| `opmode=dhcp_relay` | `dhcp.unifi_relay_<vlan>_<n>`, one per server |
| `purpose=guest` (Isolate Network) | a firewall zone of its own |

- **The firewall**, all in `firewall.unifi_*`: ordinary networks reach each other and the transit, an isolated one only the
  transit, where the gateway decides. Of the switch itself they reach ping, and DHCP where it is served: no SSH. A firewall whose
  defaults forward (`forward ACCEPT`) is refused: nothing is routed.
- **The management network is not routed to or from.** It has its own gateway, and going round that would go round its rules. A
  host there reaches a routed network by way of the gateway. The other way round does not work, since the switch is in the
  management network itself and cannot send such a packet to the gateway: **give the switch a management network without
  clients** before routing on it. The answers go straight from the switch to the host, not back through the gateway; a gateway that drops
  what it saw only half of breaks TCP there. Not tried with a UniFi gateway.
- **The agent's way to the controller.** `network.lan` is never written. The transit's default route would replace one that the
  management interface has (same metric), or be replaced by it, so it is written as two halves, which win without touching it.
  A controller behind a gateway gets a host route by the management interface's gateway (`network.unifi_l3_controller`); if that gateway is
  not known, the default route is left out. Everything else the switch itself asks for (DNS, time) goes by the transit, which works once
  the uplink carries its VLAN (4040). What it answers from its management address, such as an SSH session from another network, goes back
  by the management gateway (table 210, `network.unifi_l3_answers*`): by the transit it would come out somewhere else than it went in.
- **Left out, with a line in the log:** a network on the management VLAN or overlapping its addresses, or on a VLAN or addresses
  that an interface or device made by hand has; a route into the management network, or by a next hop in no routed network.
- **Order.** The firewall is loaded before the network. firewall4 lets nothing through for a device in none of its zones, so a new
  network is closed until its zone is there. If the zones are not in the kernel after the reload, the config is refused and
  put back before the network is touched.
- **While networks are routed**, also after Forget, the agent sees to two things before every inform. Forwarding from the management device is off
  (`net.ipv4.conf.switch.<vid>.forwarding`), which also keeps its frames from being routed in the chip. And if the firewall
  no longer has the zones (stopped, say), forwarding goes off on every routed network until it has. Between a firewall that is stopped and
  the next inform everything is routed, so do not stop it; after a boot the first of the two holds only from the agent's start. A switch that routes for `network.lan` by hand cannot do both.
- With DHCP snooping on, a DHCP server that is relayed to must be behind the uplink.
- Not done: IPv6, route distances (the controller does not send them), OSPF, VRRP.

### Routing in the chip

There is one setting for routing and no choice between chip and processor: what can go in the chip safely does, and the rest goes
through the processor. The log says which (`routing: between hosts in the chip`). `option l3_offload '0'` keeps everything
in the processor, for finding a fault, or if every packet has to pass the firewall.

- The RTL930x can route between two networks of its own, but the driver gives it only routes that have a gateway, and hands what
  is on the switch's own networks to the processor. So the agent gives each host it sees on a routed network a route of its
  own **by way of itself** (`<host>/32 via <host>`, protocol 210), and the driver puts that in the chip's table of hosts. The first packets to a
  host go through the processor, until it has answered and the agent's next round.
- **What the chip routes passes no firewall.** So it gets only what the firewall lets through anyway: hosts of ordinary networks. An isolated
  network's hosts get no route, and its own packets are kept out by `rpfilter strict` on its device, a check of the source that the chip
  cannot make. Management is kept out by its forwarding being off. If the firewall's rules are gone, the host routes go first.
- **That needs a patched driver**, `switch/openwrt/patches/realtek/`. OpenWrt's own takes a frame of any VLAN for routing, and turns its
  routing off while any device has forwarding off, as management has here: with it everything goes through the processor, safely.
- At most 1400 hosts (the chip has room for 1536 routes); more go through the processor. IPv4 only, frames of 1500 bytes. The RTL838x and
  RTL839x take routes in another way and the RTL931x takes none: neither was tried.

## ACL rules

UniFi's IPv4 ACL rules (Policy Table) arrive as an ordered list, `switch.acl.ip.N.*`: the first rule that matches decides, and
what none matches passes. The driver takes filters that drop and none that allow, so the agent works out what the list
blocks: each block rule less every allow rule before it (`openwrt.ACLRules`). That is a set of `flower ... action drop`
filters that needs no order, the same on every port, on what the port takes in.

- An allow rule narrower than a later block rule splits it, one filter per bit of the difference: allowing one address and
  TCP port ahead of a block of a /24 comes to about 30 filters. The driver takes 1024 on all ports together, less what blocked
  clients, the guards and QoS profiles need. Fewer allow rules, or wider ones, need less.
- **A list that cannot be done whole is not done at all**, and the log says `NO ACL RULE IS APPLIED` and why. The controller has
  no way to be told and shows the rules as applied, so look at the log after a change.
- On the uplinks the controller's packets to the switch always pass, whatever the list says. A list that cuts the controller off
  in another way is rolled back as any config is.
- Blocking all protocols after allowing TCP or UDP between the same addresses blocks TCP, UDP, ICMP and IGMP between them; other
  protocols (GRE, ESP) pass there, as the chip cannot match them. The log says so.
- A rule with a port does not see the later fragments of a fragmented packet: they carry no ports.
- On a port with storm control, broadcast and multicast pass the rules (the chip's limit, as for blocked clients).

**MAC rules** (`switch.acl.mac.N.*`, option `mac_acl`) are a list of their own, done in the same way (`openwrt.MACACLRules`): a frame
passes if neither list blocks it. Every MAC rule names a network, and a tc filter sees a frame's tag, not the VLAN the bridge puts it in. So the
filters depend on how the port carries the network:

| The port has the network | Filters for one rule |
|---|---|
| native, and no other | one, without a VLAN: the bridge lets no other network's frames in |
| tagged | one, `vlan_id N` |
| native, beside tagged ones | three: no tag (`num_of_vlans 0`), a priority tag only (`vlan_id 0`), the network's own tag |

- **That needs a patched driver**, `switch/openwrt/patches/realtek/0005-*.patch`: OpenWrt's own takes no filter for frames without a tag. Without it the
  rules are not claimed at all. The chip itself has no such limit: it also knows the VLAN of an untagged frame, but tc has no way to ask for it.
- 16 rules are claimed. The driver has room for a source address in 512 filters on all ports together, shared with the other rules, and a
  rule takes one to three on every port of its network. An address allowed ahead of a block of everybody costs 48 each time.
- A list that does not fit, or cannot be done whole, is not done: `NO MAC ACL RULE IS APPLIED` in the log. So is any list while 802.1X can put a
  port into another network than its own.
- DHCP guarding hands a DHCP server's answers to the processor before this list is asked, so a server you name there is heard even if its
  address is blocked here.
- A list that blocks the gateway's own address cuts the switch off its controller, and is rolled back as any config is.

## QoS profiles

`option qos '1'` takes UniFi's QoS profiles (`switch.qos.*`, `switch.port.N.qos`), the presets included. It is off by default,
because one profile changes how every port serves its queues. It needs an RTL930x, the driver with `switch/openwrt/patches/realtek/0003-*.patch` and `kmod-sched-ets` in the
image; without them the feature stays off, and the log says why.

- **What a profile does here: it chooses the queue.** Each policy becomes `flower` filters on what the port takes in, with `action
  skbedit priority Q`. Queue Q is priority Q on every port the frame leaves by, 7 the first served, 0 the last. The first policy
  that matches decides, as in UniFi: a port's filters stand in one block of the chip's table, in the order of the policies.
- A policy can match one of DSCP, IP precedence (IPv4 only) and 802.1p, with TCP, UDP, ICMP or IGMP and a source or destination port. IPv4 and
  IPv6 are both matched. 802.1p is matched only on a tagged frame.
- **Marks are not written.** How the chip is told to is not known. A policy that marks a frame with what it already matched is fine; the
  others are not possible.
- **A profile that cannot be done whole is not done at all**: the log says `QOS PROFILE ... IS NOT APPLIED` and why. The controller has no
  way to be told and shows it as applied, so look at the log after a change.
- **Queues are strict on every port while any port has a profile**, as what it puts ahead can leave by any port (`tc qdisc show`: `ets
  ... strict 8`). A busy high queue can then hold back the lower ones without end. Nothing else is shared between two profiles but the room
  in the table. Without a profile, all queues are served equally, as OpenWrt has it; taking the last one off puts that back.
- Traffic that no policy matches, and that of ports without a profile, keeps the queue the chip gives it: by its 802.1p priority, else
  its DSCP (the upper three bits), else 0. So a device that marks its own traffic high gets a high queue on a port without a profile too.
- Not on a port with storm control: a frame meets one tc filter, so it would escape the one or the other. The limit stays, with a note.
- Room: 384 filters on all ports, 128 on one. The Dante preset takes 12 a port. If the profiles do not fit, none is applied. They
  take from the ACL's room: 128 for each port with a profile, up to 384.
- Later fragments of a packet carry no ports, so a policy with a port does not see them.

## Flow control

`option flow_control '1'` makes the ports' pause frames follow the controller, which sends `switch.port.N.flowctrl=enabled` where
flow control is on and nothing where it is off. It is not on by itself because left alone OpenWrt already uses pause frames on
every port whose other end offers them: to be true, "off" in UniFi has to take that away. Turning the setting on therefore
renegotiates every link once, a few seconds without it, and from then on a port has pause frames only if UniFi says so.

- Copper with autonegotiation: `pause` on or off, so it is used only if the other end agrees. A cage or a forced speed negotiates
  nothing dependable: there it is `rxpause` and `txpause`, on or off, and both ends must be set alike.
- UniFi refuses the setting for one switch (`api.err.FlowControlChangeNotAllowed`) while that switch follows the site's
  global switch settings; exclude it from them first (`docs/protocol.md`, "Site settings").
- On an RTL9302D the port's link came up as set, and as `off` on the others.

## Link aggregation

`option lag '1'` translates UniFi's aggregations: `switch.port.N.opmode=aggregate` with `.lag=K` on each member becomes an 802.3ad
bonding device `bondK`, which takes the members' place in the bridge and which the realtek driver turns into a trunk of the chip.
The lowest member is the master: its networks, isolation and spanning tree edge are the aggregation's, as in UniFi. It needs
`kmod-bonding` in the image. **It is off by default because it has not run against an LACP partner on a switch chip**; the chip's trunk and the way of LACP
frames to the processor were seen on one ("Proven on hardware").

- LACP frames get to the CPU by a `flower` trap on each member, as the driver sets none.
- Making, changing or removing an aggregation reloads the network, as other changes do, and interrupts only the ports that go into or
  out of it: they lose their link for about two seconds and then wait for LACP or spanning tree. The other ports, and aggregations that do not change, go on forwarding.
- A port goes into an aggregation in two reloads: out of the bridge, then into the bond. With one, netifd (2026.12.23) hands the port to the
  bonding driver while it is still in the bridge, the kernel refuses it, and netifd goes on as if it were in. Between the two the port is
  in neither and forwards nothing. `rollback.json` says that the change is half done, and an agent that finds that at its start (it was
  killed, or the switch lost power) puts the config from before back at once, without waiting for the controller.
- **The network is restarted instead** (`/etc/init.d/network restart`, every port down, up to 30 s for what hangs on a port whose spanning
  tree edge is off) when an uplink goes into an aggregation, because the switch would be without its uplink between the two
  reloads, and when 10 s after a reload a port is not where it belongs. The log says which.
- The uplink may be a member. The switch at the other end has to be changed at about the same time: if the agent cannot reach the
  controller within `rollback` seconds, it goes back. With a `backup_uplink` neither uplink can be a member.
- Loop protection, BPDU guard and port security are not set on a member, with a note. Blocked clients, DHCP snooping, ACL rules,
  storm control and rate limits work on each member as on any port.
- At most 8 aggregations of 8 ports. One that cannot be made leaves its ports as they were, and spanning tree blocks the spare cables.
- Reported as the Python agent does (`docs/cisco.md`, "Aggregation and mirroring"), LACP's state from `/proc/net/bonding`.

## PoE

**No switch with PoE has run this.** It was written from the sources of the two things OpenWrt has for PoE and tried in a
virtual machine with a stand-in for the first; try it with a device you can afford to have switched off.

| | realtek-poe | A kernel PSE driver |
|---|---|---|
| What | OpenWrt's daemon for the PoE microcontroller of Realtek switches (package `realtek-poe`, 1.3.2 read) | `kmod-pse-realtek-mcu-uart`, `kmod-pse-realtek-mcu-i2c`, `kmod-pse-hasivo-hs104` and others, through netifd |
| Boards, by OpenWrt's image recipes (7f6df9c) | HPE 1920 PoE, D-Link DGS-1210 28P and 28MP and 10MP, Zyxel GS1900-24HP and 48HP, Netgear GS110TUP | Zyxel GS1900-8HP, 10HP and 24EP, GS1920-24HP, Netgear GS110TP, GS110TPP and GS310TP, D-Link DGS-1210-10P, Hasivo, UniFi USW Pro Max |
| Found by | `ubus call poe info` | a `pse` table in `ubus call network.device status` |
| Off and on | `ubus call poe manage` | the option `pse` in the port's device section, so with the config's rollback and kept over a restart of the switch |
| Not told | voltage, current, class | voltage, current, budget (`poe_budget` in the settings) |

At the start the agent looks for the daemon, then for the kernel driver, and logs what it found (`PoE: realtek-poe, 8 of the
ports, budget 65 W, 1 delivering power`); `-probe` prints the same. With neither it reports no PoE at all.

- Reported per port: `port_poe`, `poe_caps` (802.3af, at and bt, by the most the port may give), `poe_mode`, `poe_enable` and
  `poe_good` (a device is drawing power), `poe_class`, `poe_power`; in all `total_max_power` and `poe_power_used`.
- `switch.port.N.poe=auto` is on and `shutdown` off. Passive 24 V and passthrough are noted, not translated, and not claimed.
- The ports are compared with the applied config on every round and put right, at the daemon's within a round of the config
  being confirmed. The daemon's settings (`/etc/config/poe`) are not written: after a restart of the switch a port that is
  off in UniFi has power until the agent runs. A port with `enable '0'` there cannot be switched on: the daemon answers
  success and does nothing, which the agent logs.
- Power cycle: off for 5 seconds, then on, also when the agent is stopped in between.
- In a dry run PoE is reported and never switched. `option poe '0'` leaves PoE alone altogether.

## Port names and Reset Stats

A port's name (`switch.port.N.name`, "Port N" when unnamed) becomes its netdev's alias (`ifalias`, shown by
`ip link`): UCI has no place for it. The agent sets the aliases with each applied config.

The controller's Reset Stats arrive as `{"cmd": "clear-counters", "port": N}` and `{"cmd": "clear-all-counters"}`.
Linux cannot clear the chip's counters, so the agent keeps the counters at the reset as a baseline per port
(`state_dir/counters.json`, so a restart of the agent keeps it) and reports the counters less it. A counter below its
baseline means the switch restarted: the baseline is dropped, as it is when the kernel's boot id is another one.

## MTU

UniFi's site setting Jumbo Frames arrives as `switch.jumboframes=enabled` or `disabled`, with `switch.mtu=9216`
either way. Enabled, every port's device section gets `mtu` = `switch.mtu`; disabled, `mtu '1500'`, so turning it
off puts the ports back; without the keys nothing is written. The driver's largest is read at start (12258 on an RTL930x: a
12288-byte frame less the headers and the switch tag); a larger value is cut to that, with a note. The
kernel raises the CPU port's link (`eth0`) to the ports' MTU plus the 4-byte tag, and the bridge follows the ports;
the switch's own address (`switch.<vid>`) keeps 1500, so its own traffic is unchanged.

## IGMP snooping

The bridge snoops, and the realtek driver writes each group it learns into the chip's L2 table, so the chip sends a
known group only to its member ports. That needs a kernel whose driver registers the MDB callbacks for RTL93xx
(OpenWrt main from 8cf07bd664, 2026-12-22). Before it, the driver refused every group and the chip flooded all
multicast whatever the bridge knew; the agent cannot tell the two kernels apart, so check before relying on it:
with snooping on, `cat /sys/kernel/debug/realtek_otto_fdb/fdb` lists `L2_MULTICAST` entries.

From the controller's per-VLAN keys (`switch.vlan.N.igmp_*`, docs/protocol.md "Multicast"):

| Key | OpenWrt |
|---|---|
| any VLAN with `igmp_snooping=true` | the bridge: `igmp_snooping '1'`, `multicast_vlan_snooping '1'` (snooping per VLAN), `multicast_querier '0'`; every VLAN section gets `mcast_snooping` and `mcast_querier` (a VLAN without them would snoop by default) |
| the keys, but no snooping VLAN | `igmp_snooping '0'` |
| no keys (a controller that does not see the claim) | nothing written |
| `igmp_querier_status=true` | that VLAN's `mcast_querier '1'`; the bridge queries from 0.0.0.0 |
| `igmp_maxresponse`, `igmp_groupmembership` | `query_response_interval` and `query_interval` = (membership - response) / 2, robustness 2, in 1/100 s; one set for the bridge, the first snooping VLAN's (a note if another VLAN's differ) |

Noted, not translated: `igmp_supression=true` (the bridge forwards every report to router ports), `igmp_querier`
(sent only with IGMP_SNOOPING_ADVANCED, below), `igmp_mcrtrexpiretime` (the bridge's own
timer), and `switch.multicast.forward_unk_mcast_router_ports=true`: the bridge floods unknown multicast in a
snooping VLAN. The RTL93xx driver cannot keep it off a port at all, and the RTL83xx's switch for it is per port, for every VLAN on
it: it would also take away multicast on networks that do not snoop, where nothing learns who wants it (IPv6 needs it to work). Multicast router ports are not passed to the
driver, so the chip does not send known groups to them.

**`option igmp_advanced '1'`** claims IGMP_SNOOPING_ADVANCED, for fast leave: `igmp_fastleave=true` becomes the bridge port's `multicast_fast_leave`, so a group
stops on a port with the first report that a host leaves it. UniFi has it per network and the bridge per port: a port gets it only if every snooping network it carries has it.
Off by default, as the claim brings more into UniFi than is done: a multicast router port (`igmp_mroute_port`) is set on the bridge
(`multicast_router 2`), but the chip still sends a known group to its members only, and a querier address is not used. Do not turn fast leave on where a
port leads to another switch: the first receiver to leave cuts the group off for the others there. Setting the option rewrites every
port once, and turning fast leave on or off in UniFi each port it changes: such a port loses its link for a moment, and one that is not an edge port then
waits for spanning tree again, 35 to 40 s in all. An uplink among them takes the switch off the controller for that time.

Without a querier on the network, hosts report a group only when they join: the chip then sends that group only to
members that reported since the switch learned it (until 260 s pass without a report), and a member that joined
earlier misses it. Run a querier on each snooping network (UniFi's IGMP setting, querier on this switch or another).

With snooping on, an IGMP or MLD frame is trapped to the CPU before the L2 lookup, so the bridge keeps hearing reports
for groups already in the chip.

## Commands

| From the controller | What happens |
|---|---|
| Restart (`reboot`) | `reboot` if `allow_reboot '1'`; otherwise logged and nothing done |
| Firmware upgrade | unifi-emu's pretended upgrade: nothing is downloaded or installed; the reported version becomes the one asked for (kept in `state.json`) and the reported uptime starts again. Not watched against a controller yet: whether this clears a pending or nightly upgrade |
| Forget (`setdefault`) | back to the default key, pending; the network config is left alone; tc rules (blocked clients too), port locks and the guards are taken off |
| Locate | logged as not supported; `locating` stays false |
| Block, Unblock (`block-sta`, `unblock-sta`) | the client's drop rules are added or removed (Blocked clients) |
| Re-enable (`port-recovery`) | a port shut by loop protection is opened |
| Power cycle | the port's PoE is off for 5 seconds (PoE) |
| Others | logged as not supported |

## State

`state_dir/state.json` (mode 0600) is unifi-emu's `SessionState`: the inform key, the inform URL, the reported
cfgversion, the applied and the pending config, the pretended firmware version. It is written through a temporary
file and a rename, and only when it changes (a key, a new config, an apply), not on every inform. A file that cannot
be read stops the agent rather than starting it unadopted; deleting it forgets the adoption. If `inform_url` in the
settings differs from the URL in the state, the state's wins (the controller may have moved the device) and the start
log says so.

`state_dir/rollback.json` exists only while a config is on probation. `state_dir/answered.json` holds the time of the newest
answer taken and a hash that names its key ("Inform").

## Inform

`POST` to the inform URL with `Content-Type: application/x-binary`, as AES-GCM with zlib (unifi-emu's
`EncodeGCM`), every interval the controller asks for (28 s until it says otherwise, 10 s while pending). A new
connection each time, 10 s to connect and 30 s for the whole exchange, no redirects followed. The payload is the
Session's: identity and lifecycle keys from unifi-emu (its `state` is 4 once adopted where real switches send 2; the
lab controller accepted 4, `docs/protocol.md`, "Adoption"), with the switch's readings over its fixed tables.

Answers are read with the key the inform was sent with and must be AES-GCM (`docs/protocol.md`, "Lifecycle"); an
answer over 2 MB or one that would decompress past 8 MB is refused. On an adopted key, an answer whose
`server_time_in_utc` is not newer than the last one taken is ignored as a replay. The mark is
saved before the answer is acted on, so a recorded Restart does not work again after the restart; a config that comes back
unchanged with every answer is written once. An answer older than a mark that lies in the future (a controller whose clock
was wrong) is taken again only if its own time is right by the switch's clock, and that has been set from a time server.
After an inform that fails, the next waits 10 s, doubling to a minute.

The HTTP exchange is written out in `switch/internal/agent/transport.go` rather than taken from Go's `net/http`,
whose TLS and HTTP/2 code would add about 3 MB to the binary.

## Building and testing

From `switch/`, with Go 1.27:

    go vet ./... && go test ./...
    CGO_ENABLED=0 GOOS=linux GOARCH=mips GOMIPS=softfloat go build -trimpath -ldflags="-s -w" -o dragoman-switch ./cmd/dragoman-switch

For another processor change `GOARCH`: `mips` and `mipsle` with `GOMIPS=softfloat`, `arm` with `GOARM=7`
(`GOARM=7,softfloat` without an FPU), `arm64`. OpenWrt builds
all four Realtek families as big-endian MIPS (`mips`). The stripped binary is 4.5 to 5.4 MB; in an image's compressed
root file system it takes about 1.5 MB, copied onto a running switch about the same of the overlay (JFFS2 compresses less
well: 2 to 2.5 MB). Many boards have 16 MB of flash in all, 7 to 15.5 MB of it for OpenWrt and its settings: `-probe` prints what is free.

CI runs the same (`.github/workflows/ci.yml`, job `switch`). The tests need no
switch: ports and features are found on fake `/sys` trees and a model of the driver, the first switch's inform and
config are compared with what 0.5.0 gave (`testdata/inform-rtl9302d-*.json`, `testdata/rtl9302d-full.txt`), the agent's tests run it against a fake controller (unifi-emu's packet code on the other side) and a model of
`uci` (`switch/internal/ucisim`), the translators' tests are `tests/test_openwrt.py` ported case for case.

## Proven on hardware

On the RTL9302D switch above, OpenWrt main, adopted by a UDM Pro on UniFi Network 11.2, 2026-12-23:

- Detection, at the start: 26 ports, 24 copper at 2500 and two SFP+ cages, one empty and one with a DAC; an
  MTU up to 12258; every feature taken by the driver; no PoE. All as it is.
- Adoption over inform: with `ip` set to an unused address on the management subnet the controller listed the switch
  as discovered via inform and adopted it without SSH. Deleting `ip` afterwards (the real address reported) changed
  nothing. Adopting with the real address was not tried (the controller is expected to try SSH, which fails).
- Dry run with the controller's default config, then the switch's ports set in the controller to match it: the
  batch was the takeover plus the same VLANs under the agent's names. With `apply '1'` the takeover (29 sections)
  went through `uci batch` as written, `network.lan` kept working, and the controller answered 36 s after the
  reload (the kernel STP's listening and learning took most of it), inside the 90 s rollback.
- LLDP, between the switch and the UniFi switch above it: each heard the other within a cycle. The controller then
  listed the upstream switch in this switch's `lldp_table` on its uplink port, gave it the uplink record (upstream
  device and port), and listed this switch in the upstream switch's table under its configured MAC. The TTL-0
  frames went out on stop (seen on the wire), but the UniFi switch kept the entry until the TTL ran out.
- Port isolation, ports 1 (a PC) and 24 (the uplink) isolated in the controller: the PC could not reach its gateway
  while both were isolated, and could again once only port 1 was; the switch's management stayed reachable
  throughout (the CPU port is not isolated). Turning isolation off removed the flag. A change to the uplink port's
  section re-adds it to the bridge, so its spanning tree waits again: about 40 s without management; a change to
  another port's section took about 9 s on that port alone.
- IGMP snooping with the patched driver (8cf07bd664): a group pinned to an empty port by a permanent MDB entry,
  2000 packets sent to it from another port: 2000 went out the uplink before, none after (only background traffic).
  The same group pinned to the uplink carried all 2000. A group a host joined was written to the chip on its port
  (the bridge's entry flagged offloaded), and deleting an entry took it out of the chip. A change to one VLAN's
  `mcast_snooping` took effect on `network reload`.
- MTU 9216 written on every port by hand (as the agent writes it) and reloaded: the ports and the bridge went to
  9216, `eth0` to 9220, the management interface stayed at 1500; removing the option put all back to 1500. Jumbo
  frames through the chip are not tested end to end (no two jumbo-capable hosts on the test switch).
- Blocked clients and DHCP snooping: a drop on UDP from a test port took 50 of 50 packets and none from the next port, and
  a drop on a PC's MAC took its frames. A client blocked in the controller had its rule in hardware on all 25 ports about a
  second after the agent heard of it, and lost it on Unblock; the uplink never had one. With the claims, the controller
  pushed the DHCP snooping and loop protection settings with its next config, applied with no lost management. The drop
  that leaves out broadcasts was taken beside a storm limit, in either order; the plain one was refused. No DHCP server
  was put behind a snooped port.
- Port security, set in the controller: two addresses that no device has, on an empty port, became static entries of that
  port and the port was locked; with a PC's own address listed on its port none of 90 pings was lost. By hand, without the PC's
  address on the list, everything from it was dropped, and it was back as soon as the lock was off. Turning the
  setting off in the controller unlocked the ports.
- Backup uplink: 10G to a switch, and 1G to the UDM Pro that switch hangs on. The 1G port went to blocked and stayed there. With
  the 10G link down for 20 s, devices behind the switch were back within 5 s and a DHCP request over the 1G link was
  answered; with it up again the 1G port was blocked, after a gap of at most 10 s. The loop guard shut a port on a Linux bridge.
- Edge ports, with the patched ustpd: a PC's port passed traffic 2.9 s after its link came up on `auto`, and 0.02 s after it
  with `enabled` set in the controller.
- Restart from the controller (`allow_reboot '1'`): the switch was back after 63 s with its rules in place.
- Temperature and SFP+: the controller showed 49 degrees C, and for a 3 m passive DAC in one cage its vendor, part,
  revision, serial and its compliance, the other cage empty.
- Storm control and mirroring, set in the controller: broadcast limited to 10 a second on a PC's port let 42 of 1000
  broadcasts through to the uplink (1011 without the limit); that port as the mirror destination of the uplink left
  its VLAN and sent about as many frames as the uplink carried (127 against 121 in 10 s); both rules in hardware,
  and gone again when the port was set back.
- Egress rate limit, port names and Reset Stats, through the controller: 50 Mbit/s on the uplink brought it from
  905 to 46 Mbit/s, the ports' aliases followed their names, and Reset Stats of the uplink brought its reported bytes
  from 274 MB to a few hundred kB.
- Drift repair: after an image install left the network config different from the applied config (the agent's MTU
  lines missing, and once IGMP options it no longer writes), the agent re-applied its own and the controller
  confirmed it.
- The rollback: the uplink port set in the controller to the management VLAN tagged and another one native, which
  the management check allows (the uplink is still in the management VLAN) while the upstream switch sends that
  VLAN untagged. The agent applied it, its informs failed, and 98 s after the reload (the 90 s rollback plus the
  5 s probation cadence) it wrote back the network config from before and reloaded; the controller answered 3 s
  later. The management address was unreachable for 98 s in all. Setting the port back in the controller then
  arrived as a new config the switch already had, reported applied without a reload.
- A later change (one port's native VLAN, and back) was applied and confirmed 11 s after the push with no lost
  pings to the management address: netifd changes the bridge VLANs without rebuilding the bridge.
- Spanning tree: with `stp_proto 'rstp'` netifd hands the bridge to ustpd (OpenWrt's RSTP daemon, package `ustp`)
  when it runs, and turns on the kernel's STP when it does not. A network restart took the management address away
  for 48 s under the kernel's STP and 17 s under ustpd (the rest is the bridge coming back and the 2.5G links
  renegotiating). ustpd detects edge ports by itself; its setting for them needs the patch (Port security, BPDU
  guard and edge ports, above).
- MAC tables: the bridge's own table (`brforward`, the first way tried) holds only addresses the CPU saw, so most
  ports looked empty. The netlink dump adds the chip's table and listed every address on the test switch, each with
  its VLAN, matching the driver's debugfs `fdb`. The request must carry a whole `struct ndmsg`: Go's
  `syscall.NetlinkRIB` sends a one-byte header, which the kernel rejects with an error only `NLMSG_DONE` carries.
  The bridge marks its own entries with no flag (not `NTF_MASTER`), and its `ndm_used` is the last time the address
  was a destination: the age is `ndm_updated`.
- A settings change needs `/etc/init.d/dragoman restart`: `reload_config` did not restart the agent.
- At adoption the controller sent request 18, logged as not supported.

On 2026-12-23 (OpenWrt main with the driver patch, a stand-in for the controller on the switch, two made-up networks and a device
that was in both by VLAN on one 1G port):

- **Routing in the chip: 935 Mbit/s** between the two networks, all that port can do, with 20 packets a second through the processor. The same with
  `l3_offload '0'`: 68 Mbit/s, 8300 packets a second, the processor 60 % busy. The chip's tables had the hosts as forwarding, and its router
  MAC entries only the VLANs of the ordinary networks and the transit.
- What may reach what, 11 pairs, the same in the chip and by the processor: ordinary networks each other, a network behind a next hop and the
  transit; an isolated one the transit only; none the management network. Routing turned off left nothing behind.
- With routing on, SSH from behind the management gateway stopped working until the answers were given their own way back ("Routing").
- ACL rules: of two UDP ports from one routed network to the other, the one allowed ahead of the block had 20 of 20 packets through and the other
  none, in the chip. A rule on the 10G uplink dropped what it named, by its counter.
- LACP and EAPOL frames reached the processor, 10 of 10 each. An aggregation of two ports without a link was made as a trunk in the
  chip and undone.
- Changing a link aggregation without a network restart (2026-12-24), on ports without a link, with a stand-in for the controller: made with two ports, a
  third added and taken out, removed, rolled back with the controller silent, and the agent killed with the ports out of the bridge
  and not yet in the bond. The driver logged the trunk's members right each time. No other port lost its link, and no ping of 5 a
  second was lost through the chip from one port in use to another, or to the switch itself. The two reloads took under 2 s.
- Flow control: the port it was turned on for negotiated pause frames both ways, the others none.
- 802.1X by address: a known one let in, a second one on the same port refused by the server and given no answer to pings, also after it
  had sent LLDP, EAPOL and LACP frames; with 802.1X off it got its answers. A port waiting for a password sent its prompts and heard no broadcast.
  Taking 802.1X off a port and pulling its cable left it working, which it did not before the `auth '0'` above.

On 2026-12-24, MAC ACL rules (the driver with patches 0001 to 0005, the same stand-in, lists of an address allowed ahead of its block, 2000 frames a
case into a trunk port, counted by the filters and where they leave on another port):

- **Every block took 2000 of 2000 and every allowed case 0**: the port's native network without a tag, with a priority tag and with its own tag,
  and a tagged network. An address blocked in one network passed in the other, both ways round. The driver took all filters for the chip.
- Beside an IPv4 rule, DHCP snooping, a QoS filter that matches the same frame, and a broadcast limit, each did its own part.
- A list of 812 filters was refused whole, with the line in the log, and the frames in its range passed. Changing lists interrupted no port.
- A rule made in UniFi Network on a UDM Pro, for this switch only, was in the chip within 25 seconds and did the same; deleted there, it was gone
  within 18.
- Not tried: a rule on a port with one untagged network only, whose filter is the kind a blocked client has.

## Checked in a virtual machine

OpenWrt snapshot r39708 (x86/64, kernel 6.18.68) with eight network cards named `lan1`-`lan8` and OpenWrt's own first-boot network
config, against UniFi Network 10.6.109, 2026-12-23. It has no switch chip, so this says nothing about hardware offload:

- Ports: eight found, reported and shown by the controller as eight gigabit ports. `-probe` and `-probe -test-features` left
  the network config and the tc setup as they were.
- Features: none of the hardware ones claimed (`feature_caps` 80: STP and LLDP-MED). Asked by hand, its kernel refused the
  storm control, egress limit and mirroring rules.
- Adoption over inform, the takeover of OpenWrt's first-boot sections, and a port's native VLAN changed in the controller: the
  host behind the port was then learned in the new VLAN.
- Rollback: a native VLAN on the uplink that cut the controller off was undone after 94 s.

- PoE, with a stand-in for the realtek-poe daemon on the ubus (the same object, methods and answers, from its source): its ports
  and budget shown by the controller, a port switched off and on, a power cycle, and the daemon's refusal of a port logged.
  The request that switches a kernel driver's port was read by a real kernel, on a device without PoE.
- Link aggregation (OpenWrt main with kernel 6.18.68, controller 10.6.109): made in UniFi on two ports with a Linux bond at the other
  end, both links were bundled; with either cable out at both ends 40 of 40 pings came through, and it was bundled again 2 s
  after. The trap for LACP frames was refused, as there is no chip, and is not needed there.
- Changing link aggregations (2026-12-24, the same with nine e1000 ports, netifd 2026.12.23), pings every 100 ms for 45 to 50 s. "Before" is
  0.13.1, which restarted the network for each change:

  | Change in UniFi | Ports that lost their link, before | now | Longest silence through a port outside, before | now | Through the aggregation itself, before | now |
  |---|---|---|---|---|---|---|
  | Make one | all 9 | its 2 | 9.8 s | none | 9.8 s | 5.3 s |
  | Make a second | all 9 | its 2 | 10.0 s | none | first: 10.0 s, second: 10.0 s | first: none, second: 5.3 s |
  | Add a member | all 9 | that 1 | 10.0 s | none | 10.0 s | none |
  | Remove a member | all 9 | that 1 | 10.1 s | none | 10.1 s | none |
  | Remove one of two | all 9 | its 2 | 11.0 s | none | the other: 11.0 s | the other: none |

  With one reload instead of two, the control, the kernel said "Device is in use and cannot be enslaved" and the bond had no members.
  - Rolled back with the controller cut off, a new one and a removed one: the config file was the old one byte for byte, no ping through a port outside was lost.
  - The agent killed, and the machine reset, with the ports out of the bridge and not yet in the bond: nothing went through those
    ports, and at its next start the agent put the old config back at once.
  - The uplink made a member with its other end changed at the same time: the network restarted (9.1 s), both links were bundled and the
    controller confirmed it. Taken out again: only the uplink and the other member lost their link.
  - With netifd's reload disabled by hand the ports did not move: after 10 s the network was restarted and the aggregation came up.
  - Two cables to a plain bridge without spanning tree, aggregation removed and made: the two ports, looked at every 5 ms, never forwarded at
    the same time outside the bond.
  - An aggregation added on lower ports got the next free number and left the first one alone.
- Routing, with firewall4 and dnsmasq added, configs from a stand-in for the controller, and hosts in network namespaces on the bridge:
  - reached: two routed networks each other, a network behind a next hop, and what is behind the transit, both ways; a management host a routed
    network by way of the gateway;
  - not reached: an isolated network from or to the others and what is behind them; a routed network from or to the management network through the switch;
    the switch's SSH from a routed network; a black hole; an IPv6 host by way of the switch's MAC;
  - DHCP leases in an ordinary and an isolated network with the gateway and DNS server set, one relayed to a server behind the transit,
    and none for a host asking on the management or transit network;
  - a config cut off from the controller was undone in all three files, also when the agent was killed and the switch rebooted
    meanwhile; a controller behind the management interface's gateway stayed reachable with the transit's default route in place;
  - the firewall stopped: routing went off at the next inform, and came back with it; a zone deleted by hand came back; routing turned
    off left no section behind.
- Spanning tree off on a port (2026-12-24, ustpd with both patches): forwarding as the link came up, and nothing sent in 6 s against 10 frames before; two
  other ports with a cable between them kept one of the two blocked.

The unit tests also pass as big-endian MIPS and as 64-bit ARM under an emulator.

## 802.1X in network namespaces

Linux 6.12 with a real bridge, OpenWrt's own netifd (58202c3d) and ubus, wpa_supplicant 2.10 (wired) and FreeRADIUS 3.2.7,
2026-12-23. No switch chip and no controller: the config was put in the agent's state.

- EAP-TTLS and EAP-MD5 with the right password, a wrong one, a second host behind the same hub, logoff, a cable pulled; the port
  opened to all in `auto`; a known and an unknown address; the assigned VLAN, one that does not exist, its removal; the fallback
  VLAN both ways; the idle timeout with one and two hosts; a session renewed by the server's Session-Timeout; the server away and back.
- The agent stopped, killed and started; netifd started without the agent: controlled ports had no VLAN. A host that was
  not in got no answer to a stream of pings during two network reloads, one of which rebuilt its port.
- Attacks, none of which let anybody in. The reserved-address frames, the borrowed address and the RADIUS answers each had a control that did get in: LLDP, EAPOL and LACP frames from an unauthenticated host (with learning on
  they let it in), 4000 malformed EAPOL frames, forged EAPOL-Start, EAP Success from a host, a flood of
  addresses, another host's address and the switch's own, and RADIUS answers with a wrong secret, without a Message-Authenticator, with a
  wrong one, for another request, and with the code changed.

On the same switch with the four driver patches, OpenWrt main 7f6df9c, 2026-12-24. The agent took its config from a stand-in for the controller, and a host on
a gigabit port sent frames in a VLAN of its own; counted is what left the uplink.

- Storm limits of 10 a second, 2000 frames of a kind sent, all of which passed without a limit. Broadcast alone: 15 passed, the other kinds untouched.
  Multicast alone: 14, with all 2000 broadcasts untouched. Unknown unicast alone: limited, broadcast and multicast untouched. All three together: each limited.
  With the unicast limit on, 2000 of 2000 frames to a known station passed; with the multicast limit on, 29 of 2000 to a group the switch knows.
- QoS, on a port held to 50 Mbit/s with one stream of 13 000 packets against one twice as fast. Without a profile 7421 of the first arrived; with a policy that
  puts it in queue 7, all 13 003. A stream that marks itself CS7 did not get ahead of the policy's. A match on DSCP 46 did the same, and with the match on the other
  stream the result turned round. What an ACL rule drops stayed dropped when a QoS filter matched it too, also
  behind 400 other rules. Without a profile the queues were as before.
- IGMP fast leave: a group was gone from the port 0.1 s after the host left it, and 2.2 s after without fast leave.
- DHCP guarding: 2000 server frames each from a named and another server, tagged and untagged. The named server's reached the uplink, all of the other's were
  dropped. Without driver patch 0004 neither's did.
- Spanning tree off on a port: no BPDU in 4 s, where 4 came with it on, also after the link had been down twice. The port forwarded 0.01 s after its link came up,
  against 21 s with spanning tree on and edge off.

On OpenWrt main 5706a14 with the five patches, the same day, by plain `tc` and `ip` commands without the agent: each patch did as above again, 2000 frames a
case. Between two networks with forwarding off on a third, 174 704 packets were routed, 181 of which reached the processor. Not repeated: the effect of a queue on a
port that is full, and full speed (the sending host was the limit).

## Not proven

- QoS profiles that match on 802.1p, on a switch chip. DSCP and ports were measured, on an RTL9302D only.
- Storm limits, QoS profiles, DHCP guarding, spanning tree off and fast leave set in a real controller's pages: on the switch they came from a
  stand-in that sends the same lines.
- 802.1X with a password on a switch chip: the prompts were seen to come from a locked port and its frames to reach the agent, but no
  host logged in there. Nor against a controller, a UniFi gateway as the RADIUS server, or a Windows or macOS host.
- A multicast router port on a switch.
- PoE on any switch.
- BPDU guard shutting a port of the switch: there it only recognised the BPDUs of the switch above, in a dry run. It shut
  the port on a Linux bridge.
- **Every switch but that one**: other Realtek families and boards, gigabit ports, 1G cages, other processors.
- Loop protection against a real loop on the switch. Up to 0.10.0 it could not work: the agent never saw its probe on a
  port of a bridge. Since then a looped port of a Linux bridge is shut, reported and opened again. On the switch, the trap
  is in the chip and passes frames to the CPU, but no port was looped.
- LLDP-MED with a phone.
- Link aggregation with an LACP partner through a switch chip, and changing one there while it carries traffic. The members had no link.
- An SFP module with diagnostics: the fields are the standard's (SFF-8472), read from made-up pages.
- Routing with a real controller and gateway: only the keys were captured from one (`docs/protocol.md`). In the chip, faster than 1 Gbit/s, and on
  any chip but the RTL9302D. DHCP from the switch on hardware.
- Forced speed through netifd on these ports, the SFP+ cages in particular, and what `autoneg '1'` does on a cage.
- Jumbo frames through the chip end to end (only the ports' MTU was checked).
- What the controller does with the pretended upgrade.
