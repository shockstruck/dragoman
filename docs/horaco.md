# Horaco backend (web-managed 2.5G switches with an RTL8372 or RTL8373)

> **Warning: writing has never run on a physical switch.** Showing has run on one, an HC-SWTGW218AS on firmware V1.9.1 (issue #93).
> Reading and writing ran against six of the vendors' own firmwares in an emulator ("Proven, and not"). It changes nothing until you
> set `HORACO_APPLY=1`. Read "Trying it safely" before you do. If you own one of these switches, a dry run on it is what it needs next.

`DEVICE_BACKEND=horaco` puts one of the small web-managed 2.5G switches behind the UniFi controller, through its web pages: most have
no API, SNMP or command line. Horaco, Sodola, keepLINK, Hasivo, AMPCOM and others sell them with much the same pages. There are two
generations, and the agent sees by itself which one it has:

- **firmware V1.x**: the VLAN page lists the member ports of every VLAN;
- **firmware V200.x**: the VLAN page lists every port as Access, Trunk or Hybrid.

A page that looks different is reported in the log and nothing is guessed from it. The switches with a MaxLinear chip and the
open-source RTLPlayground firmware have other pages and do not work.

## Running it

    DEVICE_BACKEND=horaco
    HORACO_HOST=192.0.2.10
    HORACO_USER=admin
    HORACO_UPLINK=9
    HORACO_APPLY=0

`HORACO_PW` goes in the secrets file (`examples/horaco.env` has the rest). `HORACO_UPLINK` is the port that leads to your router;
without it the agent shows the port with the most clients as the uplink, and never writes. The agent logs what it found:

    horaco: 192.0.2.10 is a HC-SWTGW218AS on firmware V200.1.16 with 9 ports, SFP+: [9]

**Pose as a model with at least as many ports as the switch.** The example is a USW Pro 8 PoE, which has ten. With fewer, the
controller does not draw the last port and refuses the settings the agent writes into it (`docs/seed.md`) with "api.err.Invalid".

| Setting | What the agent does |
|---|---|
| `HORACO_READ_ONLY=1` | shows the switch. The controller is offered no VLANs; its config is compared and the differences are logged |
| neither (the default) | a dry run: the controller is offered VLANs, and the log has every form the agent would send |
| `HORACO_APPLY=1` | changes the switch, if it is one of those below |

- **The password crosses the network in clear text** at a login, and the cookie the switch knows a login by is the MD5 of user name
  and password, sent with every page. Use a password that is used nowhere else, and keep the switch on a management network.
- The agent logs in with the language set to English, which it needs to read the pages.
- After a refused login the agent waits ten minutes before it tries again.

## Which switches it writes to

Only what was tested, by the model, firmware and number of ports the switch itself reports. On any other one `HORACO_APPLY=1` turns
into read-only, and the log says so.

| Device Model | Firmware | Ports |
|---|---|---|
| HC-SWTGW218AS, ZX-SWTGW218AS: also what is under "More on V1.9.1" | V1.9.1 | 9 |
| ZX-SWTGW218AS | V1.9 | 9 |
| ZX-SWTG124AS | V1.9 | 6 |
| RTL8373 (what V1.9.1 shows when no model name is stored; also the Hasivo PoE firmware) | V1.9.1 | 9 |
| HC-SWTGW218AS | V200.1.16 | 9 |
| ZX310S-4T2XH, RTL8372 (the same firmware without a stored name) | V200.2.5 | 6 |

## Where the agent may run

> **After a lockout, only turning the switch off and on brings it back.** By itself the agent protects **only the uplink's
> untagged VLAN and link**. Every other port, and every tagged VLAN, is the controller's to change.

So the machine that runs the agent, and everything between it and the switch, must reach the switch through the uplink's
**untagged** VLAN: not on another port of this switch, and not behind a tagged VLAN. The same goes for the UniFi controller, and for
anything else you cannot afford to lose. If one of them has to be on another port, name that port in `HORACO_PROTECT`, e.g.
`HORACO_PROTECT=3,5-7`. A config that would change anything on it (VLANs, off or on) is then refused whole, with the reason in
the log. The uplink can be in the list too, which also keeps its tagged VLANs.

## Trying it safely

1. Run it with `HORACO_READ_ONLY=1` and compare what it shows with the switch's own pages. Send a report ("What to report").
2. Take a backup on the switch's own page (Configuration Backup), and make sure that you can get to the switch to turn it off and on.
3. Save the switch's settings on its own page: turning it off and on brings back what was saved last.
4. Take `HORACO_READ_ONLY` out: a dry run. Change the VLAN of **a port that does not matter, with nothing plugged in**, in UniFi. Read
   the `would send` lines in the log.
5. Set `HORACO_PROTECT` to every port but that one, the uplink included, then `HORACO_APPLY=1`.
6. Look at the switch's own pages after the change. The agent saves only what read back right; until its log says `saved on`, turning
   the switch off and on undoes the change.

## What it sets

| UniFi | V1.x | V200.x |
|---|---|---|
| native VLAN | the port's PVID, and its untagged membership in that VLAN | Access VLAN, or Native VLAN of a Trunk |
| tagged VLANs | tagged membership in the VLANs | the VLANs of a Trunk |
| no native VLAN, only tagged ones | Accepted Frame Type "Tag-only" | Hybrid, "Tag Only"; refused by firmware without Hybrid ports (V200.1.x) |
| port disabled | State on the Port Setting page. Speed and flow control are sent along unchanged | the same |

### More on V1.9.1

On an HC-SWTGW218AS or ZX-SWTGW218AS with firmware V1.9.1 the agent also sets:

| UniFi | On the switch |
|---|---|
| port speed and duplex | Speed/Duplex: 10M to 2.5G on ports 1 to 8, 100M to 10G on the SFP+ port |
| aggregation | a Trunk with LACP: two of them, 2 to 4 ports each. All its ports get the settings of the lowest one |
| port isolation | the port's Port Isolation List: every port but the other isolated ones. One isolated port alone is nothing to set |
| mirroring | one mirror port, both directions |
| storm control, in percent | Storm Control in kbit/s of 2.5G, or 10G on the SFP+ port. Multicast sets the known and the unknown limit. Limits in packets per second are not translated |
| egress rate limit | Egress Rate, rounded down to a multiple of 16 kbit/s. Not in an aggregation: the switch refuses that |
| IGMP snooping, on any network | IGMP Enable. The switch has one setting for all VLANs, and no querier |
| spanning tree, bridge priority, edge ports | with `HORACO_STP=1` only, see "Spanning tree" |
| Reset Stats for all ports | Clear on the Port Statistics page. One port alone is not possible |
| Restart | with `HORACO_ALLOW_REBOOT=1` only. Changes that were not saved are lost |

It passes jumbo frames as shipped (16383 bytes), so the controller is not offered them. `DEVICE_FEATURES_OFF` can take away `lacp`,
`isolation`, `storm-control`, `egress-rate-limit` and `igmp-snooping`: the switch's own setting then stays.

**After an update from 0.18.0 or older** the first config is held until UniFi matches the switch, because UniFi is offered more than before. The
log names what differs.

### Spanning tree

The switch comes with spanning tree off, while UniFi has it on for every switch. So the agent leaves it alone unless you set
`HORACO_STP=1`; if it is on, UniFi shows it either way.

- **Each time it is switched on, or its bridge priority changes, the switch passes nothing on for about half a minute.** The agent
  cannot reach it either, and waits up to 90 seconds before it calls the change failed. Do it when nobody minds.
- Set it once the agent is applying: a new adoption is held until UniFi matches the switch, and with spanning tree off on the switch
  it never would.
- It cannot be switched off for one port, and it has no BPDU guard.
- Loop Detection on the same page ends when spanning tree is switched on.

### VLANs

VLANs are made as `VLAN<id>`; one that exists keeps its name. A VLAN that UniFi does not have is deleted when its last port leaves it.
Not translated on any of these switches: port names, PoE, routing. On those not named under "More on V1.9.1" also link aggregation,
spanning tree, forced speeds, Restart and Reset Stats.

A config is refused whole, with the reason in the log, when

- the agent does not know the uplink for sure: `HORACO_UPLINK` is not set, or that port has no link;
- it would switch the uplink off or change its untagged VLAN, or change a port in `HORACO_PROTECT`;
- a port is in a link aggregation, on the switch or in UniFi. On V1.9.1 (above) only if it is one without LACP, or has more than four ports,
  or is the third;
- it would change the uplink's speed or aggregation, or make it the mirror port; or there would be two mirror ports;
- there would be more than 32 VLANs, with those on the switch and VLAN 1;
- a port would have no VLAN at all, or a kind of port the firmware does not have;
- a VLAN on the switch has a name the agent cannot read, which V1.x would store damaged;
- it would switch a port with a speed setting the agent does not know, which the form would change.

## Applying

A change runs at once, but the switch forgets it at a restart until it is saved. So:

- before the first form, the settings are read again. If they are not the ones that were compared, nothing is sent and they are
  compared again;
- ports go off first. Then VLANs are made and widened, ports move, VLANs are narrowed and deleted, and ports go on. No port
  is without its untagged VLAN on the way. An aggregation that changes is taken apart first and made again after the VLANs, since the
  switch deletes one whose ports differ; spanning tree is last;
- after every form the settings are read back, before the next one is sent. The Port Setting page shows a change late, so
  the agent waits up to 20 seconds;
- when everything reads back right it is saved. Otherwise the old settings are written back, and nothing is saved;
- if somebody else changes a setting meanwhile, the agent stops and undoes its own changes, not theirs. Nothing is saved, and the
  next comparison starts from what the switch then runs. If theirs differ from UniFi, that one changes them, as after any change by hand;
- if the switch cannot be reached, nothing is saved and the log says that turning it off and on brings the old settings back. If
  it comes back by itself, the agent undoes the half-made change before anything else. If it comes back with its old settings, the
  agent does not send the same config again: change it in UniFi, or restart the agent.

Saving stores everything the switch runs, including changes made by hand and not saved. If the agent itself is stopped between a
change and its save, it does not know afterwards that the save is missing: the switch goes back at its next restart, and the agent
applies the change again.

## What it shows

| In the controller | From |
|---|---|
| ports: link, speed, duplex, disabled | Port Setting, Port Statistics |
| traffic: packets, and errors (V1.x) or bytes (V200.x) | Port Statistics |
| clients per port and VLAN | MAC Address Information |
| uptime | System Info (V200.x) |

V1.x counts no bytes, so the controller shows no traffic rates for it. The switch lists a link aggregation in place of its
ports once the other end answers: each port then gets the link of the aggregation, and the lowest one its counters and clients. The agent reads at most ten pages of
the MAC table, which on V200.x is 100 clients. It reads every 30 seconds. PoE, port names and neighbours are not read, and
spanning tree (each port's role, state and cost) only on the V1.9.1 switches above. With `CONTROLLER_URL` set the agent writes the switch's own settings into the controller (`docs/seed.md`).

## Proven, and not

In [rtl51](https://github.com/brennoo/rtl51) (04b7bc6), which runs the vendors' firmware on an emulated RTL8372 or RTL8373 (2026-12-24):

| Firmware | Ports (2.5G, SFP+) | Read | Written |
|---|---|---|---|
| ZX-SWTGW218AS V1.9 | 8 + 1 | yes | yes |
| ZX-SWTGW218AS V1.9.1 | 8 + 1 | yes | yes |
| ZX-SWTG124AS V1.9 | 4 + 2 | yes | yes |
| Hasivo PoE V1.9.1 | 8 + 1 | yes | yes, without PoE |
| HC-SWTGW218AS V200.1.16 | 8 + 1 | yes | yes; it has no port with tagged VLANs only |
| ZX310S-4T2XH V200.2.5 | 4, a 10G copper port, 1 | yes | yes |

What the firmware itself does, on all six:

- a change that was not saved is gone after a restart, both from the web page and by cutting the power. A saved one stays;
- no form but Save writes to the flash memory;
- a VLAN that does not exist is accepted as a port's untagged VLAN without a word, so an answer proves nothing and only reading back does;
- other wrong values get a page with a message: a wrong VLAN id, a 33rd VLAN, deleting a VLAN in use (V1.9.1: one with any port in it).

What the agent did, on all six: VLANs added, changed and removed, tagged and untagged, a port switched off and on, each time saved,
restarted and read again; every other settings page, port speeds and a static MAC address were the same before and after;
each refusal above. At every form of a change in turn, the save included: the connection cut before and after the form arrived, cut for good,
a wrong page as the answer to the form and to everything after it, a restart, and a second login that changed a VLAN.

| What went wrong | The switch right after | At the next check |
|---|---|---|
| a form had no effect | its old settings | applied and saved |
| a wrong answer to a form that worked | the new settings, saved | nothing to do |
| the connection cut, or only wrong pages | half the change, **not saved**, and the warning in the log | undone, then applied and saved |
| the same, and the switch turned off and on | its old settings | the config is refused until it changes |
| the switch restarted | its old settings | applied and saved |
| somebody else changed a VLAN | its old settings and theirs, not saved | applied and saved, as UniFi has it |

When it is the save that fails, the switch already runs all the new settings, and the agent saves them at the next check. When it is
the first form that never arrives, the switch still runs its old settings, which looks like a restart: that config is refused too
until it changes. In all, 400 cases.

On a UniFi Network 10.6.109 lab controller, V1.9.1 and V200.1.16: adopted over inform, the first push held, the switch's settings written into the
controller, then ports moved to other VLANs, tagged and untagged, one disabled and enabled, and a change of the uplink's VLAN refused.

On a physical switch, an HC-SWTGW218AS on V1.9.1 with 8 + 1 ports (issue #93; dragoman 0.16.0, read-only, UniFi Network 10.6.111):
adopted, and the link speeds of all nine ports (100M, 1G and 2.5G, and 10G on the SFP+ port), the uplink and the clients per port and
VLAN were read. Nothing was changed on it.

What is under "More on V1.9.1" ran on the ZX-SWTGW218AS V1.9.1 firmware with HC-SWTGW218AS stored as its model name (2026-12-25): all of it set
at once, read back, saved, the power cut, read again and taken back, after which every settings page was as before. The connection was
broken at every form of such a change (22 and the save, eight ways) and of one with spanning tree (5 and the save, four ways): 208 cases.
Each ended with the new settings saved, or the old ones after a power cut. A UniFi Network 10.6.109 lab controller set and took back
all but IGMP snooping (an aggregation, isolation, a mirror port, storm control, an egress limit, a forced speed), switched spanning tree on
and restarted the switch. Whether a switch sold as HC-SWTGW218AS runs the same file is not known: only the version was compared.

What the pages mean was first read from [terraform-provider-hrui](https://github.com/brennoo/terraform-provider-hrui) (no code taken).

Not proven:

- **any change to a physical switch**: the restart that undoes it, how long each form takes, a page that differs in a detail;
- firmware V200.x on a physical switch, reading included;
- that traffic is separated: the emulator shows the switch's settings, and no frames were sent through its ports to check them;
- a 5G link, a 10G link on a copper port, counters above 32 bits, other controller versions;
- an aggregation whose other end answers with LACP: the emulator has no other end, so the form for bundled ports ran on a static one;
- that any limit, copy, isolation or spanning tree does to traffic what its page says.

## What PoE would need

PoE is not read or set. Of the six firmwares only the Hasivo one has PoE pages, and other vendors' differ. Its `pse_port.cgi` shows per
port on or off, class, watts, volts and milliamps, and its form (`port_id`) restarts the port's power. `pse_system.cgi` sets the
total power (`pse_sys_pwr`) and per port `portid`, `state`, `pse_type` and `watchdog_state`. It would take:

- those pages from each vendor's switch, and which model has which;
- to know whether the form for one port resets the total power or the settings it does not show, and whether an unsaved change is gone
  after a restart as VLANs are;
- a real switch with a powered device: the emulator makes the readings up;
- never cutting the power of the uplink or of a port in `HORACO_PROTECT`.

## What to report

Open a [hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md) with the model, the firmware
version, the agent's log, and screenshots of the port, VLAN and PoE pages. Take out passwords, MAC addresses and serial numbers.
