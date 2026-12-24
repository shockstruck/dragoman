# Deploying the agent

One container per switch. Each container is one UniFi device to the controller: its own `DEVICE_MAC`, its own state
volume, its own address for the adoption SSH login. The image is built from `agent/`; CI publishes it to the
repository's GitHub container registry for every `v*` tag (`.github/workflows/ci.yml`), for amd64 and arm64:

    docker pull ghcr.io/wmcparla/dragoman:0.19.0      # a release; tags 0.19.0 and 0.19 (the latest 0.19.x)
    docker build -t dragoman agent/                  # or build it yourself

`examples/one-switch.yaml` runs one container for one switch (the README's quick start). `examples/compose.yaml` runs two Catalysts for a controller elsewhere on the network: `switch-a.env` and
`switch-b.env` hold each one's settings, `secrets/` its login (`secrets/switch-a.env.example` shows the form). Copy
the folder, fill in the files, `docker compose up -d`, check the log for the commands the agent would send (it starts
with `CISCO_APPLY=0`), then adopt each device in the controller. For another switch, start from its settings file in the same
folder: `mikrotik.env`, `mikrotik-swos.env`, `tplink.env`, `horaco.env`, `juniper.env`, `icx.env` or `snmp.env`.

## The image

| | |
|---|---|
| Base | `python:3.13-slim` (Debian trixie), pinned by digest; Python packages pinned with hashes (`agent/requirements.txt`), wheels only, pip removed |
| User | uid/gid 1000, never root |
| Filesystem | everything the agent writes is under `STATE_DIR` (default `/state`): the root filesystem can be read-only (`read_only: true`) and the container needs no capabilities (`cap_drop: [ALL]`) |
| Platforms | `linux/amd64`, `linux/arm64` |
| Labels | `org.opencontainers.image.version`, `.revision` and `.source`, from the build arguments `VERSION`, `REVISION` and `SOURCE` (CI sets them from the tag, the commit and the repository) |
| Stop | the agent exits at once on SIGTERM (0.3 s in a test), so `docker stop` does not wait out its timeout; only in the first moments after a start, before Python has set that up, is it killed after the timeout |

## State

`STATE_DIR` holds the device's adoption (its authkey: whoever reads it can talk to the controller as the device), the
controller's current config (`system_cfg.txt`, whole: it holds the device login hash and any RADIUS secret, and the
agent applies it again at start), the record of the last push (`cisco-applied.json`, which holds the RADIUS key
too), the message log, the switch's pinned certificate and host key, the SSH server's host keys and the heartbeat.
Every file is mode 0600 and the agent creates the directory 0700. Back it up as a secret. A `state.json` that
cannot be read stops the agent with a message saying so, rather than starting it unadopted; deleting the file
forgets the adoption. It does not grow: the message log (`messages.jsonl`, secrets
redacted) moves to `messages.jsonl.1` at 4 MB, and past configs are kept only with `DEVICE_CFG_HISTORY=N` (the newest N,
under `cfg/`, secrets redacted; copies beyond N, and whole copies an older agent kept, are deleted or redacted at
start). Mount a volume there that uid 1000 can write. A named volume gets that from the image; a bind
mount needs it set once:

    install -d -o 1000 -g 1000 -m 0700 /srv/dragoman/switch-a

The volume is the device: keep it across upgrades. A new, empty one is a factory-reset device that the controller
must adopt again (and a new `DEVICE_MAC` is a new device even with the old volume).

## Networking

Two connections matter:

| | Direction | What |
|---|---|---|
| Informs | agent → controller, TCP 8080 | `INFORM_URL`. Every few seconds, for as long as the agent runs |
| Adoption SSH | controller → agent, TCP 22 | on Adopt, the controller may log in to the address the device reports and run `set-adopt`. The same login takes the site's device credentials afterwards (`docs/protocol.md`, "Device SSH") |

The address the device reports is `DEVICE_IP` when set, otherwise the container's own source address toward the
controller. When the controller sees informs come from the address the device reports, it adopts over SSH to that
address, port 22; when they come from another address (NAT), it skips SSH and adopts over inform (`docs/protocol.md`,
"Adoption"). Either works; three setups follow from it.

**The controller in the same compose stack** (a self-hosted Network application). Put both on one Docker network and
set `INFORM_URL=http://<controller service>:8080/inform`. The controller reaches the container's own address
directly, so the agent must listen on 22 itself: set the sysctl below. Nothing is published.

**A controller elsewhere, the container on a bridge network** (a UniFi OS console, or another host). Informs leave
through the Docker host's NAT. Set `DEVICE_IP` to an address of the Docker host that the controller can reach, and
publish that address's port 22 to the agent's SSH port. Each switch needs its own port 22, and the host's own sshd
usually holds 22 on its main address, so give the host one extra address per switch:

```yaml
    environment:
      DEVICE_IP: 192.0.2.21
      DEVICE_SSH_PORT: "2222"      # an unprivileged port inside the container: no sysctl needed
    ports:
      - "192.0.2.21:22:2222"
```

Since informs then come from the host's main address, the controller adopts over inform. The published port is still
the device's SSH login.

**A macvlan or ipvlan network.** The container gets its own address on the LAN, like a real switch: no `DEVICE_IP`,
nothing published, the agent listens on 22 with the sysctl.

Wherever the agent listens on 22 itself, the container needs

```yaml
    sysctls:
      net.ipv4.ip_unprivileged_port_start: "0"
```

(a per-container setting). Avoid `network_mode: host`: the sysctl cannot be set per container there, and port 22 is
the host's own.

A real-hardware backend also needs a route to the switch's management address (`CISCO_HOST`: HTTPS for RESTCONF and
SSH for the CLI; `ROUTEROS_HOST`: HTTPS; `SWOS_HOST`, `TPLINK_HOST` and `HORACO_HOST`: HTTP; `JUNOS_HOST`, `FASTIRON_HOST` and `EDGESWITCH_HOST`: SSH;
`SNMP_HOST`: UDP 161) and, with `CONTROLLER_URL`, HTTPS to the controller's API. Manage a Catalyst out of band, through
its management port (GigabitEthernet0/0 in Mgmt-vrf, as `cisco/base-config.txt` sets it): nothing the agent writes is
on that path. Managed in band (through an SVI), the agent does not offer routing on it and keeps SSH and HTTPS to
the management address open in its ACL, so no UniFi setting can cut it off (`docs/cisco.md`, "Management").

## Secrets

Passwords and keys go in an env file of their own, mode 0600 and outside version control, named in `env_file:` next
to the settings file. Never put them in `compose.yaml`, the image or a build argument.

| Setting | What |
|---|---|
| `CISCO_PW`, `ROUTEROS_PW`, `SWOS_PW`, `TPLINK_PW`, `HORACO_PW`, `JUNOS_PW`, `FASTIRON_PW`, `EDGESWITCH_PW` | the switch's login |
| `FASTIRON_ENABLE_PW`, `EDGESWITCH_ENABLE_PW` | an ICX's or an EdgeSwitch's `enable` password, if it asks for one |
| `SNMP_COMMUNITY` | the switch's read-only SNMP community |
| `CONTROLLER_API_KEY` or `CONTROLLER_PASS` | the controller's API key or admin password (only with `CONTROLLER_URL`) |

Anyone who can run `docker inspect` on the host sees a container's environment, so access to the Docker socket is
access to these. The agent never logs them, and the settings check never prints a secret's value, not even a wrong
one.

## Settings

The agent checks every setting before it starts: a wrong value, a missing required one, a variable that looks like a
setting but is not one (a typo such as CISCO_APLY), or a state directory it cannot write. Each problem is one line on stderr and
the container exits with code 78 (`EX_CONFIG`), so `docker compose up` shows them and a restart policy does not hide
a typo as a running container that ignores it:

    settings: error: CISCO_APPLY='yes': must be 0 or 1
    settings: error: CISCO_PORTS: required with DEVICE_BACKEND=cisco
    settings: 2 error(s); the agent did not start (docs/deploy.md, "Settings")

A setting for another backend only draws a warning. Flags are `0` or `1`, nothing else. A variable set to the empty
string is an error, except where the agent reads empty as unset: the settings whose default is unset (`DEVICE_IP=`),
`CONTROLLER_SITE` and `DEVICE_FEATURES` (empty: it claims nothing).

This table is generated from `agent/settings.py` (`python3 tools/env-table.py`); `tests/test_settings.py` fails when
the two differ or when the code reads a variable that is not in it.

<!-- env-table:start -->
| Variable | Default | Backend | Meaning |
|---|---|---|---|
| `INFORM_URL` | `http://controller:8080/inform` | all | The controller's inform URL, `http://<controller>:8080/inform`. |
| `STATE_DIR` | `/state` | all | Where the agent keeps its key, the controller's config texts, its message log, the heartbeat and the switch's pinned identity. Mount a volume here; it must be writable by the container's user (uid 1000). |
| `DEVICE_BACKEND` | `sim` | all | `sim` (a simulated switch with made-up traffic), `cisco` (a Catalyst, `docs/cisco.md`), `routeros` (a MikroTik, `docs/routeros.md`), `swos` (a MikroTik on SwOS Lite, `docs/swos.md`), `tplink` (a TP-Link Easy Smart, `docs/tplink.md`), `horaco` (a Horaco or the same switch under another brand, `docs/horaco.md`), `junos` (a Juniper EX or QFX, `docs/junos.md`), `fastiron` (a Brocade or Ruckus ICX, read-only, `docs/fastiron.md`), `edgeswitch` (a Ubiquiti EdgeSwitch, read-only, `docs/edgeswitch.md`) or `snmp` (TP-Link Omada, Netgear and others, read-only, `docs/snmp.md`). |
| `DEVICE_MAC` | required | all | The device's identity. Use a Ubiquiti OUI (recent Protect releases refuse other prefixes and Network may follow) with the low three bytes derived from something stable, e.g. a hash of the switch's serial. A new MAC is a new device: the controller adopts it again. Two agents with one MAC are one device to the controller, so there is no default. |
| `DEVICE_MODEL` | `US24PRO` | all | The UniFi model code it poses as (`docs/testing.md` has tested choices). It also picks the bootloader, board revision and manufacturer reported (`docs/protocol.md`, "Hardware identity"). |
| `DEVICE_MODEL_DISPLAY` | `USW-Pro-24-PoE` | all | The model's display name. |
| `DEVICE_SYSID` | `0` | all | The catalog's `systemIdHexadecimal` for the model, as a decimal number; `0` leaves it out. |
| `DEVICE_VERSION` | `8.0.8.17876` | all | The firmware version it reports. |
| `DEVICE_HOSTNAME` | `lab-sw01` | all | Initial device name, until the controller names it. |
| `DEVICE_IP` | unset | all | The address to report when the controller cannot reach the container's own (bridge networking); publish the adoption SSH port there (`docs/deploy.md`, "Networking"). |
| `DEVICE_SSH_PORT` | `22` | all | The port of the agent's SSH server, which a controller's SSH adoption reaches on port 22 of `DEVICE_IP`. Below 1024 the container needs `net.ipv4.ip_unprivileged_port_start=0`. |
| `DEVICE_FEATURES_OFF` | unset | all | Features the backend honours but must not claim, a comma list of `capabilities.FEATURES` names: the controller then offers and sends nothing for them, and the switch's own setting is left alone. The Catalyst can withhold `lldp-med`, `egress-rate-limit`, `loop-protection`, `dot1x`, `l3-routing`, `acl-ip` and `igmp-snooping` (with `igmp-snooping-advanced`) (`docs/cisco.md`, "Withheld features"); the MikroTik, ICX and EdgeSwitch `igmp-snooping`, the others nothing. |
| `FIRST_PUSH` | `hold` | all but sim | `hold`: the controller's first config after an adoption is applied only once it matches the switch; `apply`: as it comes (`docs/seed.md`). |
| `DEVICE_FORGET_ON_REJECT` | `0` | all | `0`: a run of empty-body HTTP 400s on the adopted key (a Forget whose setdefault never arrived) is only logged; `1` puts the agent back on the default key, pending. Anyone who can answer the informs can send such 400s and then adopt the agent, so set `1` only on a network you trust (`docs/protocol.md`, "Lifecycle"). |
| `DEVICE_CONSOLE` | `0` | all | `1` turns on the SSH console (the backend's CLI for a login with the site's device credentials). The controller's debug console does not use it (`docs/protocol.md`, "Device SSH"). |
| `DEVICE_ACCEPT_UPGRADE` | `0` | all | `1` makes a firmware upgrade look done: silent for `DEVICE_UPGRADE_SILENCE` seconds, then the new version (`docs/protocol.md`). Nothing is installed. |
| `DEVICE_UPGRADE_SILENCE` | `90` | all | Seconds of silence for an accepted upgrade (the heartbeat goes on meanwhile). |
| `DEVICE_CFG_HISTORY` | `0` | all | How many of the controller's past config texts to keep under `STATE_DIR/cfg/`, secrets redacted, for comparing versions; `0` keeps none (older copies are deleted at start). The current config is always kept, whole, in `system_cfg.txt`. |
| `HEARTBEAT_MAX_AGE` | `300` | health check | The health check fails when the agent's loop has not written its heartbeat for this many seconds. |
| `CONTROLLER_URL` | unset | all but sim | Optional REST access to the controller, to write the switch's own port settings into its device record after an adoption (`docs/seed.md`): `https://<console>` or a self-hosted controller's `https://<host>:8443`. |
| `CONTROLLER_API_KEY` | unset | all but sim | A UniFi OS console's API key; or `CONTROLLER_USER` + `CONTROLLER_PASS`. Keep it in an env file. |
| `CONTROLLER_USER` | unset | all but sim | A self-hosted controller's local admin. |
| `CONTROLLER_PASS` | unset | all but sim | That admin's password. Keep it in an env file. |
| `CONTROLLER_SITE` | `default` | all but sim | The site's short name. |
| `CONTROLLER_CA` | unset | all but sim | A PEM file in the container to verify the controller's certificate with. |
| `CONTROLLER_PIN` | unset | all but sim | Instead of a CA: the SHA-256 fingerprint of the controller's certificate (a UniFi OS console's own self-signed one). |
| `CONTROLLER_INSECURE` | `0` | all but sim | `1` skips the certificate check (a self-signed lab controller). |
| `DEVICE_COPPER_PORTS` | `24` | sim | Copper ports, numbered first. |
| `DEVICE_SFP_PORTS` | `2` | sim | SFP+ cages after them; the last port is the uplink. |
| `DEVICE_COPPER_MEDIA` | `GE` | sim | Copper port media: `GE`, or `2P5GE` for 2.5G. |
| `DEVICE_COPPER_CAPS` | `1048623` | sim | Copper `speed_caps` bitmap (`1048687` for 2.5G, as a USW Flex 2.5G reports). |
| `DEVICE_COPPER_SPEED` | `1000` | sim | Copper link speed in Mbit/s. |
| `DEVICE_CLIENTS` | `0` | sim | This many made-up clients on its connected ports. |
| `DEVICE_FEATURES` | the Catalyst's | sim | What it claims to the controller, a comma list of `capabilities.FEATURES` names (default: what the Catalyst backend honours; empty claims nothing). |
| `DEVICE_POE_PORTS` | all copper ports | sim | PoE on the first this many copper ports (`0` for none). |
| `DEVICE_POE_CAPS` | `35` | sim | Their `poe_caps` bits (35: 802.3af, at and bt type 3; add 4 for passive 24 V, 8 for passthrough). |
| `DEVICE_POE_BUDGET` | `400` | sim | The PoE budget in watts. |
| `DEVICE_POE_CYCLE` | `5` | sim | Seconds a power cycle cuts a port's power. |
| `DEVICE_STACK_UNITS` | `1` | sim | Experimental: `2`-`4` makes it report a stack of that many units, each with the port and PoE settings above (`docs/protocol.md`, "Stacking"; UniFi Network 10.6.109 made a switch stack of two simulated units, no hardware involved). |
| `CISCO_HOST` | required | cisco | The Catalyst's management address. |
| `CISCO_USER` | required | cisco | Its login (privilege 15). |
| `CISCO_PW` | required | cisco | Its password. Keep it in an env file. |
| `CISCO_PORTS` | required | cisco | Port map, UniFi port 1 first, e.g. `Gi1/0/1-24,Te1/1/3-4`. |
| `CISCO_APPLY` | `0` | cisco | `1` applies the translated config; `0` only logs the commands it would send. |
| `CISCO_SAVE` | `0` | cisco | `1` runs `write memory` after every push IOS took without an error; `0` changes the running config only. |
| `CISCO_UPLINK` | unset | cisco | UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs). DHCP snooping trusts only this port (or its port-channel) and stays off without it; 802.1X is not claimed without it (it never closes the uplink). Never power-cycled. |
| `CISCO_REQUIRE_UPLINK` | `1` | cisco | `1` stops the informs while the uplink is down (`CISCO_UPLINK`'s port, or every port without it), so the controller shows the switch disconnected, as a real one with its uplink unplugged; `0` keeps informing (a bench switch managed only out of band). |
| `CISCO_STP_MODE` | `rapid-pvst` | cisco | `mst` runs one tree with UniFi's RSTP switches (`docs/cisco.md`). |
| `CISCO_QOS_SOFTMAX` | unset | cisco | `100`-`1200` sets `qos queue-softmax-multiplier`, `default` resets it, unset leaves it alone; 1200 stops a 3850's microburst drops behind a 10G uplink (`docs/cisco.md`). |
| `CISCO_RADIUS_VRF` | unset | cisco | The VRF the switch sends 802.1X's RADIUS requests from, e.g. `Mgmt-vrf` for a Catalyst managed through Gi0/0 (unset: the global routing table). The servers come from the controller (`docs/cisco.md`, "802.1X"). |
| `CISCO_RADIUS_SOURCE` | unset | cisco | The source interface of those requests, e.g. `GigabitEthernet0/0` (unset: IOS chooses). |
| `CISCO_VERIFY_MIN` | `10` | cisco | Minutes between drift checks of the running config; `0` turns them off. |
| `CISCO_STALE_MAX` | `600` | cisco | Seconds of failed RESTCONF reads after which the agent stops informing (the controller shows the switch disconnected) and the health check fails, until a read works again (`docs/cisco.md`, "Identity pinning"). |
| `CISCO_REPIN` | `0` | cisco | `1` replaces the pinned TLS certificate and SSH host key with what the switch presents next, once per start (after replacing or resetting a switch); unset it afterwards. |
| `CISCO_ALLOW_RELOAD` | `0` | cisco | `1` lets the controller's Restart reload the switch. |
| `CISCO_POWERCYCLE_BOUNCE` | `0` | cisco | `1` turns a PoE power-cycle into a link bounce on a switch without PoE. |
| `CISCO_POWERCYCLE_PAUSE` | `5` | cisco | Seconds the bounced port stays down. |
| `ROUTEROS_HOST` | required | routeros | The switch's management address. |
| `ROUTEROS_PORT` | `443` | routeros | The port of its HTTPS service (`www-ssl`). |
| `ROUTEROS_USER` | required | routeros | Its login (`docs/routeros.md` has the group it needs). |
| `ROUTEROS_PW` | required | routeros | Its password. Keep it in an env file. |
| `ROUTEROS_PORTS` | required | routeros | Port map, UniFi port 1 first, e.g. `ether1-24,sfp-sfpplus1-2`. |
| `ROUTEROS_BRIDGE` | `bridge` | routeros | The bridge those ports are in. |
| `ROUTEROS_APPLY` | `0` | routeros | `1` applies the translated config; `0` only logs what differs. |
| `ROUTEROS_READ_ONLY` | `0` | routeros | `1` only shows the switch: nothing is ever sent that could change it, the controller is offered no switch feature, and its config is ignored (`docs/routeros.md`, "Read-only"). |
| `ROUTEROS_READ_EVERY` | `0` | routeros | Seconds between readings of the switch, for one with a slow CPU; `0` reads it before every inform. |
| `ROUTEROS_UPLINK` | unset | routeros | UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs). |
| `ROUTEROS_ROLLBACK` | `60` | routeros | Seconds after which the switch undoes a change the agent has not confirmed (`docs/routeros.md`, "Applying"). |
| `ROUTEROS_ALLOW_REBOOT` | `0` | routeros | `1` lets the controller's Restart restart the switch (its login needs the `reboot` policy). |
| `ROUTEROS_POE` | `0` | routeros | The switch's PoE budget in watts, which turns PoE on in the controller; `0` leaves PoE alone. Written from MikroTik's manual and never run on a switch (`docs/routeros.md`, "PoE"). |
| `ROUTEROS_REPIN` | `0` | routeros | `1` replaces the pinned TLS certificate with what the switch presents next, once per start; unset it afterwards. |
| `SWOS_HOST` | required | swos | The switch's management address. |
| `SWOS_PORT` | `80` | swos | The port of its web page (HTTP only). |
| `SWOS_USER` | required | swos | Its login, `admin` on SwOS Lite. |
| `SWOS_PW` | required | swos | Its password. Keep it in an env file. |
| `SWOS_SFP` | `2` | swos | How many of its ports, the last ones, are SFP+ cages. |
| `SWOS_APPLY` | `0` | swos | `1` applies the translated config; `0` only logs what differs. |
| `SWOS_UPLINK` | unset | swos | Port number of the uplink, required with `SWOS_APPLY=1`: its untagged VLAN and link are never changed (unset or `0`: the up port with the most learned MACs). |
| `SWOS_PROTECT` | unset | swos | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/swos.md`, "Where the agent may run"). |
| `TPLINK_HOST` | required | tplink | The switch's management address. |
| `TPLINK_PORT` | `80` | tplink | The port of its web page (HTTP only). |
| `TPLINK_USER` | required | tplink | Its login, usually `admin`. |
| `TPLINK_PW` | required | tplink | Its password. It travels in clear text; keep it in an env file. |
| `TPLINK_UPLINK` | required | tplink | Port number of the uplink: its untagged VLAN and link are never changed. |
| `TPLINK_PROTECT` | unset | tplink | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/tplink.md`, "Where the agent may run"). |
| `TPLINK_APPLY` | `0` | tplink | `1` applies the translated config; `0` only logs what differs. |
| `HORACO_HOST` | required | horaco | The switch's management address. |
| `HORACO_PORT` | `80` | horaco | The port of its web page (HTTP only). |
| `HORACO_USER` | required | horaco | Its login, usually `admin`. |
| `HORACO_PW` | required | horaco | Its password. It travels in clear text; keep it in an env file. |
| `HORACO_UPLINK` | unset | horaco | Port number of the uplink: its untagged VLAN and link are never changed. Unset or `0`, the up port with the most learned MACs is shown as the uplink and nothing is ever written. |
| `HORACO_PROTECT` | unset | horaco | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/horaco.md`, "Where the agent may run"). |
| `HORACO_APPLY` | `0` | horaco | `1` applies the translated config, on the switches it was tested on (`docs/horaco.md`); `0` only logs what it would send. |
| `HORACO_READ_ONLY` | `0` | horaco | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `HORACO_STP` | `0` | horaco | `1` lets the controller set spanning tree: on or off, the bridge priority and edge ports. The switch passes nothing on for half a minute when it starts (`docs/horaco.md`, "Spanning tree"). |
| `HORACO_ALLOW_REBOOT` | `0` | horaco | `1` lets the controller's Restart restart the switch. |
| `JUNOS_HOST` | required | junos | The switch's management address. |
| `JUNOS_PORT` | `22` | junos | The SSH port that answers NETCONF (22, or 830). |
| `JUNOS_USER` | required | junos | Its login (`docs/junos.md` has the class it needs). |
| `JUNOS_PW` | required | junos | Its password. Keep it in an env file. |
| `JUNOS_PORTS` | required | junos | Port map, UniFi port 1 first, e.g. `ge-0/0/0-23,xe-0/1/0-1`. |
| `JUNOS_APPLY` | `0` | junos | `1` applies the translated config; `0` only logs what differs. |
| `JUNOS_UPLINK` | unset | junos | UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs). |
| `JUNOS_ROLLBACK` | `2` | junos | Minutes after which Junos undoes a commit the agent has not confirmed (`docs/junos.md`, "Applying"). |
| `JUNOS_ALLOW_REBOOT` | `0` | junos | `1` lets the controller's Restart restart the switch. |
| `JUNOS_REPIN` | `0` | junos | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `FASTIRON_HOST` | required | fastiron | The switch's management address. |
| `FASTIRON_PORT` | `22` | fastiron | Its SSH port. |
| `FASTIRON_USER` | required | fastiron | Its login (`docs/fastiron.md`). |
| `FASTIRON_PW` | required | fastiron | Its password. Keep it in an env file. |
| `FASTIRON_ENABLE_PW` | unset | fastiron | The `enable` password, for a login that starts at the user level (`>`). Keep it in an env file. |
| `FASTIRON_PORTS` | `auto` | fastiron | `auto` (every port but the stacking ones, in the switch's order) or ports, UniFi port 1 first, e.g. `1/1/1-48,1/2/1-4`. The agent logs the map it uses. |
| `FASTIRON_UPLINK` | unset | fastiron | UniFi port number of the uplink, required with `FASTIRON_APPLY=1`: its untagged VLAN and link are never changed. Unset or `0`, the up port with the most learned MACs is shown as the uplink. |
| `FASTIRON_PROTECT` | unset | fastiron | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/fastiron.md`, "Where the agent may run"). |
| `FASTIRON_APPLY` | `0` | fastiron | `1` applies the translated config, on FastIron 08.0.95; `0` only logs what it would send. |
| `FASTIRON_SAVE` | `1` | fastiron | `0` never saves a change on the switch: turning it off and on undoes everything the agent did. |
| `FASTIRON_READ_ONLY` | `0` | fastiron | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `FASTIRON_POE` | `0` | fastiron | `1` shows PoE (`show inline power`). UniFi then also offers PoE Off and Power Cycle, which do nothing without `FASTIRON_APPLY=1` (`docs/fastiron.md`, "PoE"). |
| `FASTIRON_REPIN` | `0` | fastiron | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `EDGESWITCH_HOST` | required | edgeswitch | The switch's management address. |
| `EDGESWITCH_PORT` | `22` | edgeswitch | Its SSH port. |
| `EDGESWITCH_USER` | required | edgeswitch | Its login (`docs/edgeswitch.md`). |
| `EDGESWITCH_PW` | required | edgeswitch | Its password. Keep it in an env file. |
| `EDGESWITCH_ENABLE_PW` | unset | edgeswitch | The `enable` password, if the switch asks for one. Keep it in an env file. |
| `EDGESWITCH_PORTS` | `auto` | edgeswitch | `auto` (every port, in the switch's order) or ports, UniFi port 1 first, e.g. `0/1-16`. The agent logs the map it uses. |
| `EDGESWITCH_UPLINK` | unset | edgeswitch | UniFi port number of the uplink, required with `EDGESWITCH_APPLY=1`: its untagged VLAN and link are never changed. Unset or `0`, the up port with the most learned MACs is shown as the uplink. |
| `EDGESWITCH_PROTECT` | unset | edgeswitch | Ports the agent must never change, e.g. `3,5-7`: a config that would change anything on one is refused whole (`docs/edgeswitch.md`, "Where the agent may run"). |
| `EDGESWITCH_APPLY` | `0` | edgeswitch | `1` applies the translated config; `0` only logs what it would send. |
| `EDGESWITCH_SAVE` | `1` | edgeswitch | `0` never saves a change on the switch: turning it off and on undoes everything the agent did. |
| `EDGESWITCH_POE` | `0` | edgeswitch | `1` shows PoE and lets the controller switch it on and off (`docs/edgeswitch.md`, "PoE"). |
| `EDGESWITCH_ALLOW_REBOOT` | `0` | edgeswitch | `1` lets the controller's Restart restart the switch. It comes back with the settings it saved last. |
| `EDGESWITCH_READ_ONLY` | `0` | edgeswitch | `1` only shows the switch: the controller is offered no VLANs, and its config is compared and logged. |
| `EDGESWITCH_REPIN` | `0` | edgeswitch | `1` replaces the pinned SSH host key with what the switch presents next, once per start; unset it afterwards. |
| `SNMP_HOST` | required | snmp | The switch's management address. |
| `SNMP_PORT` | `161` | snmp | Its SNMP port. |
| `SNMP_COMMUNITY` | required | snmp | Its read-only SNMPv2c community. It travels in clear text; keep it in an env file. |
| `SNMP_PORTS` | `auto` | snmp | `auto` (every Ethernet interface, in the switch's order) or interface numbers (ifIndex), UniFi port 1 first, e.g. `1-24,49-52`. The agent logs the map it uses. |
| `SNMP_UPLINK` | unset | snmp | UniFi port number of the uplink (unset or `0`: the up port with the most learned MACs). |
<!-- env-table:end -->

## Health

The agent writes `STATE_DIR/heartbeat` once per inform cycle (and every 30 s of a longer wait, such as an accepted
upgrade's silence), whatever the controller answers. The image's `HEALTHCHECK` (`agent/healthcheck.py`, every 30 s
after a 120 s start period) fails when

- the file is older than `HEARTBEAT_MAX_AGE` (300 s): the loop is stuck or never started;
- the switch behind the agent is not served: RESTCONF reads have failed for `CISCO_STALE_MAX` (600 s), or the
  switch's pinned TLS certificate or SSH host key was refused (`docs/cisco.md`, "Identity pinning").

A controller that does not answer leaves the container healthy, because restarting the agent would not fix it. The
check's output says how the last inform went, and the problem when there is one:

    $ docker inspect --format '{{(index .State.Health.Log 0).Output}}' switch-a
    loop 4 s ago, last inform HTTP 200, last answered 4 s ago
    loop 9 s ago, last inform not informing: switch unreachable, last answered 912 s ago; PROBLEM: 192.0.2.21 unreachable for 905 s: not informing

A switch out of reach for `CISCO_STALE_MAX` also stops the informs, so the controller shows the device as
disconnected, as it would a real switch that went away, rather than its last ports and clients. Seen on a lab VM with a
scratch agent whose switch refused every connection (`CISCO_STALE_MAX=30`): the warning after 30 s, no inform after
it, and the check printing the problem with exit code 1. Docker only marks
the container unhealthy; it does not restart it. Watch the health status (and the controller's device list) with
whatever monitors the host.

A Catalyst whose uplink is down also stops the informs, although the agent still reaches it out of band: a real switch
with its uplink unplugged would go silent, and the controller would show it disconnected. The uplink is the port
`CISCO_UPLINK` names; without it, the switch counts as cut off only when no port is up. The container stays healthy
(the agent is working), the heartbeat reads `not informing: uplink port 25 (TenGigabitEthernet1/1/3) is down`, and
the log has one line when the informs stop and one when the link comes back. A bench switch managed only out of
band, with nothing cabled, needs `CISCO_REQUIRE_UPLINK=0` to stay in the controller.

## Upgrading

Pull or build the new image and recreate the container with the same volume and settings. Read the release's
changes for new or renamed settings first: the agent refuses to start on a setting it does not know.
