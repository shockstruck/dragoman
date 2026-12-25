# Ubiquiti EdgeSwitch backend

> **A starting point.** On a real switch, an ES-16-XG on firmware 1.12.2 (issue #83), it has shown the switch and set VLANs. **The other
> changes have run only on a simulated switch**, with commands from Ubiquiti's command reference and forum. Read "Trying it safely"
> first, and use a switch whose loss would not hurt.

`DEVICE_BACKEND=edgeswitch` logs in to an EdgeSwitch over SSH, reads it with `show` commands, and shows it in the UniFi
controller. With `EDGESWITCH_APPLY=1` it also sets VLANs, port names, ports on or off, spanning tree, link
aggregation and, if asked, PoE. The switch keeps its EdgeSwitch firmware. It is meant for the models with the full command line: ES-8-150W,
ES-12F, ES-16-150W, ES-16-XG, and the ES-24 and ES-48 families. The EdgeSwitch X models (ES-5XP, ES-8XP, ES-10XP) run other
software and are not supported.

## Setting up the switch

SSH must be on (`ip ssh server enable`, or the web page). Make a login of its own for the agent if you can. If the switch asks
for a password after `enable`, give it to the agent as `EDGESWITCH_ENABLE_PW`: log in with an SSH client and type `enable` to
see. The agent sends it once per login and does not try again when it is refused.

The agent also accepts the SSH algorithms of old firmware (SHA-1 key exchange, CBC ciphers), after the current ones. Keep the
switch's management on a network you trust.

## Running it

    DEVICE_BACKEND=edgeswitch
    DEVICE_MODEL=USXG
    DEVICE_MODEL_DISPLAY=US-16-XG
    EDGESWITCH_HOST=192.0.2.10
    EDGESWITCH_USER=dragoman
    EDGESWITCH_UPLINK=16

`EDGESWITCH_PW` and `EDGESWITCH_ENABLE_PW` go in the secrets file (`examples/edgeswitch.env`). The other settings are in
`docs/deploy.md`. The controller draws the ports of the model in `DEVICE_MODEL`, and these UniFi switches have the same ones:

| EdgeSwitch | `DEVICE_MODEL` | `DEVICE_MODEL_DISPLAY` |
|---|---|---|
| ES-16-XG | `USXG` | US-16-XG |
| ES-8-150W | `US8P150` | US-8-150W |
| ES-16-150W | `US16P150` | US-16-150W |
| ES-24-250W | `US24P250` | US-24-250W |
| ES-24-500W | `US24P500` | US-24-500W |
| ES-48-500W | `US48P500` | US-48-500W |
| ES-48-750W | `US48P750` | US-48-750W |

With the container on a Docker bridge network, the controller shows the container's own address (172.18.0.2, say). That is
harmless: adoption works without it. To show an address the controller can reach, set `DEVICE_IP` (`docs/deploy.md`).

The agent logs its port map, every port from `0/1` up:

    edgeswitch: UniFi ports 1 to 16 are 0/1, 0/2, ... 0/16

To choose them yourself, set `EDGESWITCH_PORTS`, for example `0/1-8,0/16`. Set `EDGESWITCH_UPLINK` to the UniFi number of the
port that leads to your router. Without it the agent takes the port with the most clients, which may be one with an access
point: the controller then draws the switch behind that.

## What it shows

| In the controller | From |
|---|---|
| ports: link, speed, duplex, disabled | `show port all` |
| port names, only with `CONTROLLER_URL` set | `show interfaces description`, else `show interfaces status all` (cut at 28 characters) |
| which ports are SFP cages | the model in `show version`; for an unknown model, the module in `show interfaces status all` |
| traffic | `show interface counters` |
| clients per port and VLAN | `show mac-addr-table` |
| spanning tree: role, forwarding or blocked | `show spanning-tree mst port summary 0 all`; where the firmware refuses it (1.12.2 does), `show spanning-tree`, which lists only the active ports |
| neighbours in the topology | `show lldp remote-device all` |
| uptime | `show sysinfo` |
| CPU and memory | `show process cpu` |
| temperature (the hottest sensor's) and fan level | `show environment` |
| the module in an SFP cage, its temperature and light levels | `show fiber-ports optics-info all`, `show fiber-ports optics all` |

The clients of a link aggregation (`show port-channel all`) are shown on its first port with a link. A command the switch
refuses leaves its part empty and is logged once; only `show port all` is required. Errors and drops
are not read, and an SFP cage is shown as SFP+ even if it only does 1 Gbit/s. The agent reads
the switch before every inform, about every 15 to 35 seconds as the controller asks, over a new login each time.

## Where the agent may run

> **After a lockout, only turning the switch off and on brings it back.** By itself the agent protects **only the uplink**: its
> link, its untagged VLAN and the VLAN the switch is managed in. Every other port is the controller's to change.

So the machine that runs the agent, the UniFi controller, and everything between them and the switch must reach the switch through
the uplink (`EDGESWITCH_UPLINK`), in a VLAN that stays on it. If one of them has to be on another port, name that port in
`EDGESWITCH_PROTECT`, e.g. `EDGESWITCH_PROTECT=3,5-7`. A config that would change anything on it (VLANs, name, off or on) is then
refused whole, with the reason in the log. A new network in UniFi is a change too: it is tagged on every port that allows all VLANs.

## Trying it safely

1. Run it with `EDGESWITCH_READ_ONLY=1` and compare what it shows with the switch.
2. Take a backup of the switch's configuration, save it on the switch (`write memory`), and make sure that you can get to the
   switch to turn it off and on: that brings back what was saved last.
3. Take `EDGESWITCH_READ_ONLY` out: a dry run. The log must say `nothing to change`, or `the controller's config matches`. If it
   says `HOLDING`, set the ports it names in UniFi as they are on the switch. On a switch that was just reset and has nothing to
   keep, set `FIRST_PUSH=apply` instead: with more networks in UniFi, which it tags on every port, the two would never match.
   Leave the uplink's native VLAN in UniFi as it is on the switch (VLAN 1 after a reset); its other VLANs can be tagged.
4. In UniFi, change the VLAN of **a port that does not matter, with nothing plugged in**. Read the `would send` lines in the log.
5. Set `EDGESWITCH_APPLY=1` and `EDGESWITCH_SAVE=0`. Every change is then gone after the switch is turned off and on.
6. After the change compare `show interfaces switchport` with UniFi. When you trust it, take `EDGESWITCH_SAVE` out.

## What it sets

| UniFi | On the switch |
|---|---|
| native and tagged VLANs | in the mode the port is in, if that can do it (below) |
| a new network | `vlan <id>` in `vlan database`, up to 255 of them, 2 to 4093 |
| port name | `description`, up to 64 characters, without `'`, `!` and `|`. A port with UniFi's default name keeps the switch's |
| port disabled | `shutdown` |
| spanning tree on a port, edge port | `spanning-tree port mode`, `spanning-tree edgeport`, `spanning-tree auto-edge` |
| STP priority | `spanning-tree mst priority 0`. Spanning tree is switched on when it is off; it is never switched off |
| port isolation | `switchport protected 0`: isolated ports reach every port but each other |
| storm control | `storm-control broadcast`, `multicast` or `unicast`, as a `level` in percent or a `rate` in packets per second |
| link speed | `speed 10G full-duplex` and the like, or `auto-negotiate` ("Forced speed", below) |
| egress rate limit | `traffic-shape`, in whole percents of the line rate (below) |
| IGMP snooping of a network | `set igmp <id>` in `vlan database`, and `set igmp` for the switch. Not the querier |
| Reset Stats | `clear counters`, of a port or of all |
| Restart, only with `EDGESWITCH_ALLOW_REBOOT=1` | `reload`. What was not saved is gone, with `EDGESWITCH_SAVE=0` every change of the agent |
| link aggregation | `addport` and `deleteport` with one of the switch's port-channels, with LACP |
| PoE, only with `EDGESWITCH_POE=1` | `poe opmode auto` or `shutdown` ("PoE", below) |

**VLANs by port mode.** The commands for access and trunk mode came with firmware 1.3:

| Mode | Kept for | Commands |
|---|---|---|
| general, the factory setting | everything | `vlan pvid`, `vlan participation`, `vlan tagging`; `vlan acceptframe vlanonly` for a port without an untagged VLAN |
| access | one untagged VLAN and no tagged ones | `switchport access vlan` |
| trunk | an untagged VLAN and any tagged ones | `switchport trunk native vlan`, `switchport trunk allowed vlan`. A trunk that carries all VLANs stays so while UniFi wants all |

A port whose mode cannot do what UniFi asks is put in general mode, except the uplink, which is refused.

**Forced speed.** **A speed that the module, the cable or the other end cannot do takes the link down**, and UniFi does not warn of it. The agent
writes a `WARNING` with every port it holds to a speed. It **never changes the speed of the uplink**, nor of a port in an aggregation with it,
whatever UniFi says: set that on the switch. Name other ports you need in `EDGESWITCH_PROTECT`. The switch has 10, 100, 1000, 10000 and 40000
Mbit/s, not all of them on every port; one that a port refuses is taken back like any other change.

**Rate limits.** The switch has whole percents of the line rate only, so the least on a 10 Gbit/s link is 100 Mbit/s. The agent takes the
nearest one and logs what it became; from 99.5% on there is no limit. When the link comes up at another speed the share is worked out again,
which can take up to 10 minutes. Without a link the agent reckons with 1 Gbit/s.

**Link aggregation.** The agent takes the port-channel that already has the ports, or else the first empty one (3/1 to 3/6), and sets the
VLANs and spanning tree on it. LACP is switched on for its ports. A static port-channel stays static, and gets no new ports. A port that
comes out of an aggregation gets all its own settings again. Set up the other end first: until it speaks LACP, the ports carry nothing.

Not translated, and not offered to the controller: BPDU guard (the switch has it for all ports at once only), jumbo
frames and port mirroring. VLANs that UniFi does not have stay on the switch. The controller still shows some of these settings, and shows them as applied.
A port whose `show spanning-tree interface detailed` the agent cannot read keeps its spanning tree as it is. When it can read none, or not
the switch's own, UniFi is not offered spanning tree and shows every port as Non-Participant; the log names the command. Storm control, rate
limits and IGMP snooping are not offered either when the switch does not say how they are set; everything else goes on working. IGMP snooping is read
for up to 64 VLANs; `DEVICE_FEATURES_OFF=igmp-snooping` leaves it to the switch.

A config is refused whole, with the reason in the log, when

- the agent does not know the uplink for sure: `EDGESWITCH_UPLINK` is not set, or that port has no link;
- it would switch the uplink off, change its untagged VLAN, take the management VLAN (`show network`) from it, or change its
  spanning tree, its mode or its link aggregation, or change a port in `EDGESWITCH_PROTECT`;
- an aggregation would get more than eight ports, a static one more ports, or there is no empty port-channel left;
- it would change a port-channel that also has ports which are not mapped;
- a mapped port is a mirror port (map the others with `EDGESWITCH_PORTS`);
- a port would have no VLAN at all, or there would be a VLAN the switch cannot have;
- the same config failed on the switch before.

## PoE

Off unless `EDGESWITCH_POE=1`, and written from the command reference alone: nobody has run it on a switch with PoE. The controller then
shows the power per port and offers PoE Off and Power Cycle, which switches a port off for 5 seconds. It is not done on the uplink or on a
port in `EDGESWITCH_PROTECT`.

**Passive 24 V is never switched on by the agent**, as it can damage a device that does not expect it. A port that has it keeps it while
UniFi says Auto. Switched off in UniFi and on again, it comes back as Auto (802.3af/at): set passive 24 V on the switch.

## After an upgrade

A version that offers UniFi more than the one before it (0.18.0 had no forced speeds, rate limits, isolation, storm control or IGMP snooping; `EDGESWITCH_POE` counts too)
asks the controller for a new config, and holds it like the first one after an adoption: nothing is sent until it matches the switch. So
UniFi's defaults cannot replace settings that were made on the switch. The log names the ports that differ.

## Applying

- Before the first command the settings are read again. If they are not the ones that were compared, nothing is sent.
- VLANs are made first. A port joins its new untagged VLAN before it leaves the old one; one that is disabled goes off first.
- After the last command everything is read back over a new login. Only when it is right is it saved (`write memory confirm`),
  unless `EDGESWITCH_SAVE=0`. Saving stores everything the switch runs, including changes made by hand and not saved.
- When it is not right, or the switch refused a command, the ports are put back as they were, the VLANs just made are deleted, and
  nothing is saved. Only a port name stays, and a setting that the switch does not let go. The same config is not sent again until it is changed in UniFi.
- When the switch cannot be reached, nothing is saved and the log says that turning it off and on brings its saved settings back. The
  agent remembers the change, also when it is restarted, and finishes or undoes it before anything else.
- Every minute the settings are compared again. What was changed by hand is set back to UniFi's, at most every 10 minutes.

In a dry run, and with `EDGESWITCH_READ_ONLY=1`, the code sends no command but `show ...`, `enable` and `terminal length 0`. The
read-only mode offers the controller no VLANs, compares its config with the switch (spanning tree too) and logs the differences.
With `CONTROLLER_URL` set the agent writes the switch's own settings into the controller (`docs/seed.md`).

## Proven, and not

On a real ES-16-XG with firmware 1.12.2, adopted by a UniFi OS console as a `USXG` (issue #83, Network 11.1.65):

- **shown**: the ports, the links and speeds of SFP+ and copper ports, a client, traffic, uptime, temperature and fan level;
- **changed**: the networks of UniFi made as VLANs, and the VLANs of a port in general mode: untagged only, tagged only, both, and back.
  A client with tagged and untagged interfaces reached them. The commands the agent sent and the running config after them agree.

The parsers read whole recordings correctly:

- from that ES-16-XG on 1.12.2: `show interfaces switchport` (every port in general mode, VLAN 1 only), `show interface
  counters`, `show mac-addr-table`, `show lldp remote-device all`, `show spanning-tree interface detailed` of two ports with a link,
  and the two `show fiber-ports optics` commands;
- from an ES-16-XG on 1.7.4, published by the Ansible project (`NOTICE`): `show interfaces status all`, `show interfaces
  description`, `show version`, `show sysinfo`, and `show interfaces switchport` with ports in general mode;
- from a Broadcom ICOS switch, which has the same command line, published by ntc-templates (`NOTICE`): the MAC table and the
  LLDP neighbours.

The layouts of `show port all` and `show port-channel all` are from switches on 1.8.0 and 1.7.1 in Ubiquiti's forum; that of
the spanning tree port summary is from the command reference alone. The SSH login, `enable`, the pager and refused
commands ran against a small SSH server (`tests/test_edgeswitch.py`).

That stand-in, posing as an ES-16-XG with moving counters, was also adopted by a self-hosted controller (Network 10.6.109) as
a `USXG`: it drew the twelve SFP+ and four copper ports, and showed the links, speeds, clients, neighbours, a blocked port and
steady traffic rates as the stand-in had them.

The rest of the changes has run only on a simulated ES-16-XG (`tests/edgeswitch_sim.py`), whose commands do what Ubiquiti's reference and forum say.
Network 11.1.65 (UniFi OS Server) adopted it, and these were applied, read back and set back again: a new network, a port in it with a
name, a disabled port, an aggregation of two ports, spanning tree off and an edge port, the STP priority, PoE off, isolation, storm control,
IGMP snooping, a forced speed and a rate limit. It was also
upgraded in place from 0.17.1 and from 0.18.0-rc.1; the upgrade itself changed nothing on the switch.

Not proven on a real switch: names, ports on or off, spanning tree (also showing it in UniFi), isolation, storm control, IGMP snooping, forced
speeds and going back to automatic, rate limits, the buttons for Reset Stats and Restart, CPU and memory, saving, taking a change back, any other
model, a port-channel with members, ports in access and trunk mode, PoE, seeding with
`CONTROLLER_URL`, and the drawing of the other models above.
