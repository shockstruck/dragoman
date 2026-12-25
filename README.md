# dragoman

**Manage the switches you already own from your UniFi Network controller.**

dragoman makes a Cisco, MikroTik, OpenWrt or other switch appear in UniFi as a UniFi switch. You adopt it, see its ports,
traffic and clients, and on [supported switches](#does-it-work-with-my-switch) set VLANs and ports from the same pages as
your UniFi gear.

![UniFi's Port Manager showing a 26-port switch: link speeds, clients, a link aggregation and a mirror port](docs/images/port-manager.png)

*A simulated switch run by dragoman, in a UniFi Network 10.6 test controller.*

> Unofficial community project, not affiliated with or endorsed by Ubiquiti Inc. It contains no Ubiquiti firmware, binaries
> or code ([`NOTICE`](NOTICE)).

[Does it work with my switch?](#does-it-work-with-my-switch) · [Before you run it](#before-you-run-it) ·
[Quick start](#quick-start) · [Features](#features) · [Help wanted](#help-wanted)

## Does it work with my switch?

| Switch | What it can do | What it has run on | Guide |
|---|---|---|---|
| **Cisco Catalyst 3850** | Show and change: **working** | Two real switches, one carrying production traffic | [cisco](docs/cisco.md) |
| **OpenWrt**, Realtek RTL9302D | Show and change: **working** | One real switch, in daily use | [switch](docs/switch.md) |
| **OpenWrt**, other switches | Show and change: starting point | A virtual machine only | [switch](docs/switch.md#using-it-on-another-switch) |
| **MikroTik**, RouterOS 7 | Show and change: starting point | Showing: a real CRS326. Changing: a virtual switch only | [routeros](docs/routeros.md) |
| **MikroTik**, SwOS Lite | Show and change: starting point | One real CSS610; changes on an unused port | [swos](docs/swos.md) |
| **TP-Link** Easy Smart | Show and change: starting point | One real TL-SG108PE; changes on an unused port | [tplink](docs/tplink.md) |
| **Juniper** EX and QFX (ELS) | Show and change: starting point | A virtual switch only | [junos](docs/junos.md) |
| **Brocade, Ruckus** ICX | Show and change: starting point | Showing: a real ICX7250. Changing: a simulated switch only | [fastiron](docs/fastiron.md) |
| **Ubiquiti EdgeSwitch** | Show and change: starting point | One real ES-16-XG: showing, and VLANs on a port | [edgeswitch](docs/edgeswitch.md) |
| **Horaco**, Sodola, keepLINK and similar 2.5G | Show and change: starting point | Showing: a real HC-SWTGW218AS. Changing: the makers' firmware in an emulator only | [horaco](docs/horaco.md) |
| **TP-Link Omada, Netgear**, others with SNMP | Show only: starting point | Other makers' virtual switches; no TP-Link or Netgear | [snmp](docs/snmp.md) |

- **Working** means used on a real network. Each guide says what was proven and what was not.
- **Starting point** means expect rough edges and missing features. Don't put one on a network you need.
- **Show only** means nothing you set in UniFi reaches the switch, even though UniFi shows the setting as applied.

Not listed? See [Help wanted](#help-wanted).

## Before you run it

- **A UniFi update can break it without notice.** Turn off automatic updates of the Network application. If the controller
  stops accepting dragoman, you lose management, not the network: the switch keeps its configuration and keeps forwarding.
  (A Catalyst with `CISCO_SAVE=0` keeps it until its next reload.)
- **It holds the keys to your network**: the switch's login and, if you set one, a controller API key. Run the container on a
  host only you can reach.
- **It starts in dry run.** It logs what it would change and changes nothing until you turn that on.
- **Have another way into the switch**, such as its serial console, before you let it make changes. OpenWrt, RouterOS and
  Juniper undo a change that cuts dragoman off. SwOS Lite, TP-Link Easy Smart, Horaco, EdgeSwitch and ICX can't, so read "Where the agent may run"
  in their guides. Manage a Catalyst through its management port.

It was tested with UniFi Network 10.6 (self-hosted) and 11.2 (UDM Pro); some switches with other versions, as their guides say.

## Quick start

There are two versions. The **container** runs on any Docker host and manages a switch over the network. The **on-switch
agent** runs on an OpenWrt switch itself.

### Container: every switch except OpenWrt

One container manages one switch. **First follow your switch's [guide](#does-it-work-with-my-switch)** to prepare the switch
and take a backup. This example is for MikroTik RouterOS.

1. Get the example files:

   ```sh
   git clone https://github.com/wmcparla/dragoman.git
   cp -r dragoman/examples my-switch && cd my-switch
   cp mikrotik.env switch.env
   ```

   For another switch, copy its file instead: `switch-a.env` (Catalyst), `mikrotik-swos.env`, `tplink.env`, `juniper.env`,
   `icx.env`, `edgeswitch.env`, `horaco.env` or `snmp.env`.

2. Edit the files:
   - `switch.env`: the switch's address, login name, ports and uplink. Change the last three bytes of `DEVICE_MAC`: it must be
     unique on your network, and stay the same afterwards.
   - `secrets/switch.env`: a new file with the password, `ROUTEROS_PW=...`. Your guide names the variable.
   - `one-switch.yaml`: your controller's IP address in `INFORM_URL`.

3. Start it, and read the log:

   ```sh
   chmod 600 secrets/switch.env
   docker compose -f one-switch.yaml up -d
   docker compose -f one-switch.yaml logs -f
   ```

4. Adopt the new switch in UniFi, and set its ports there to match how the switch is configured now.
5. When the log shows only changes you expect, set `ROUTEROS_APPLY=1` in `switch.env` and run the `up -d` command again. The
   show-only switches have no such setting.

[`docs/deploy.md`](docs/deploy.md) has every setting, networking, health checks and upgrades.

### On the switch: OpenWrt

1. Download the binary for your switch's processor from the
   [latest release](https://github.com/wmcparla/dragoman/releases/latest). Every Realtek switch uses
   `dragoman-switch-linux-mips-softfloat`.
2. Copy it to the switch's `/tmp` and look first. This changes nothing:

   ```sh
   chmod +x /tmp/dragoman-switch-linux-mips-softfloat
   /tmp/dragoman-switch-linux-mips-softfloat -probe
   ```

3. Install it with its service and settings file, as [`switch/openwrt/README.md`](switch/openwrt/README.md) describes.
4. Leave `apply '0'`, adopt the switch in UniFi ([how](docs/switch.md#adoption)), and set its ports there to match how the
   switch is configured now.
5. When `logread -e dragoman` shows only changes you expect, set `apply '1'` and restart the service.

On anything but the RTL9302D, read [Using it on another switch](docs/switch.md#using-it-on-another-switch) first.

## Features

What you can set from UniFi. The show-only switches are left out.

| | OpenWrt | Catalyst | RouterOS | SwOS Lite | TP-Link | Horaco | Juniper | EdgeSwitch | ICX |
|---|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|:-:|
| VLANs, tagged and untagged | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Port on or off | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ | ✅ |
| Port names | ✅ | ✅ | ✅ | ✅ | – | – | ✅ | ✅ | ✅ |
| Port speed | ✅ | ✅ | – | – | – | some | – | – | – |
| Spanning tree | ✅ | ✅ | ✅ | ✅ | – | some | ✅ | ✅ | ✅ |
| Edge ports, BPDU guard | ✅ | ✅ | ✅ | – | – | – | ✅ | – | ✅ |
| Loop protection | ✅ | ✅ | ✅ | – | – | – | – | – | ✅ |
| Link aggregation (LACP) | opt-in | ✅ | ✅ | – | – | some | – | ✅ | – |
| IGMP snooping | ✅ | ✅ | ✅ | – | – | some | – | ✅ | ✅ |
| Port isolation | ✅ | ✅ | – | – | – | some | – | ✅ | ✅ |
| Port mirroring | ✅ | ✅ | – | – | – | some | – | – | – |
| Storm control | ✅ | ✅ | – | – | – | some | – | ✅ | – |
| Egress rate limits | ✅ | ✅ | – | – | – | some | – | – | – |
| Jumbo frames | ✅ | ✅ | – | – | – | – | – | – | – |
| DHCP snooping | ✅ | ✅ | – | – | – | – | – | – | – |
| Port security | ✅ | ✅ | – | – | – | – | – | – | – |
| Blocked clients | ✅ | ✅ | – | – | – | – | – | – | – |
| 802.1X with RADIUS | ✅ | ✅ | – | – | – | – | – | – | – |
| Voice VLAN (LLDP-MED) | ✅ | ✅ | – | – | – | – | – | – | – |
| ACL rules by IP address | ✅ | ✅ | – | – | – | – | – | – | – |
| ACL rules by MAC address | ✅ | – | – | – | – | – | – | – | – |
| Routing, static routes, DHCP server | opt-in | ✅ | – | – | – | – | – | – | – |
| QoS profiles | opt-in | – | – | – | – | – | – | – | – |
| PoE | untested | – | untested | – | – | – | – | untested | untested |
| Reset port counters | ✅ | ✅ | ✅ | – | – | some | ✅ | ✅ | ✅ |
| Restart the switch | opt-in | opt-in | opt-in | – | – | some | opt-in | opt-in | – |

✅ built in · **some** on the models and firmwares its guide names · **opt-in** off until you turn it on in the settings · **untested** written, never run on a switch · – not
available

**✅ does not mean proven on real hardware.** Each guide says what was measured and what was not. On OpenWrt, many features
also depend on the switch chip and its driver: dragoman tests them and offers only what the driver accepts, and some need a
patched driver or extra packages ([`docs/switch.md`](docs/switch.md#which-features)).
## Help wanted

**Have a switch? You don't need to write code.** Run dragoman in dry run, or `-probe` on OpenWrt, and send a
[hardware report](https://github.com/wmcparla/dragoman/issues/new?template=hardware-report.md) with what worked and what
didn't. That is how a starting point becomes a working switch. **Most wanted: an EdgeSwitch other than the
ES-16-XG**, the only one that has run that backend, and somebody to try its changes other than VLANs.

**Can code, or work with an AI tool?**

- **Finish a starting point.** Each guide lists what is missing. MikroTik's PoE is written and needs somebody to try it;
  Juniper has neither PoE nor link aggregation; EdgeSwitch's PoE needs somebody to try it; ICX has no link
  aggregation, and its changes need somebody to try them.
- **Add a switch**: Aruba, Arista, Zyxel, Dell, or anything with an API, a command line or SNMP. The UniFi side is
  done, so most of the work is translating ports and VLANs. Start with [`docs/backends.md`](docs/backends.md).

[`CONTRIBUTING.md`](CONTRIBUTING.md) has the setup and what a pull request needs. Report security problems privately, as
[`SECURITY.md`](SECURITY.md) describes, not in an issue.

## How it works

1. dragoman reports the switch to the controller every few seconds, the way a UniFi switch does. The controller lists it, and
   you adopt it.
2. When you change a setting, the controller sends the switch's whole configuration. dragoman translates it, compares it with
   the switch, and applies only the difference.
3. It offers UniFi only the features it can really carry out on that switch.

The protocol was worked out from observed traffic and other open projects: [`docs/protocol.md`](docs/protocol.md).

## How it was made

The code, tests and docs were written by Claude, Anthropic's model, working in Claude Code. The maintainer chose what to build,
reviewed the work and ran the Catalyst and OpenWrt versions on real equipment. The SwOS Lite and TP-Link Easy Smart backends
came from a contributor who ran them on real switches (#43). Others ran the RouterOS (#65) and ICX (#57) backends on theirs.

Treat it as you would any code from a stranger: read what it will send before you let it send it.

## Licence

[GPL-3.0](LICENSE): you may use, change and share it. If you distribute a changed version, you share its source under the same
terms. [`NOTICE`](NOTICE) lists material from other projects and their licences.
