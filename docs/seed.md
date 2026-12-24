# The first push after adoption, and seeding the controller

`agent/seed.py` (backend-neutral), `agent/cisco_seed.py` (Catalyst), `agent/controller_api.py` (REST client).

A newly adopted device has nothing in the controller but defaults, so the controller's first config says "every
port at its defaults": every port a trunk of every network, edge auto, names "SFP+ N", no storm control, no
isolation, priority 32768. Applied to a switch that already carries traffic, it would strip its access VLANs,
native VLANs, names, shut-down ports and spanning-tree settings in one push. The first version avoided this by hand (adopt
with `CISCO_APPLY=0`, set the ports in the controller, wait for "nothing to change", turn applying on). Now the
agent does it.

## The hold

After an adoption (over SSH, or over the inform alone), the Catalyst backend does not apply the controller's
config. Each config, and once a minute the last one, is compared with the switch's running config
(`cisco_drift.diff`, the same comparison the drift check uses). It goes through only when every difference is
harmless (`cisco_seed.harmless`):

- `lldp run`, a `vlan N` the switch lacks, `switchport nonegotiate`, `errdisable recovery cause bpduguard` (it acts
  only on a port that is already err-disabled): additions that leave every forwarding port as it is;
- a trunk's allowed list narrowed by VLANs that do not exist on the switch (`show vlan brief`, IOS's 1002-1005
  aside), so nothing on that trunk loses its VLAN. UniFi's Allow All renders as the site's networks, while an IOS
  trunk allows all VLANs by default.

A port of `CISCO_POE_PORTS` that the switch has at `power inline never` while the controller says auto is such a
difference, so the agent does not power up a port switched off by hand: it seeds `off` (**not proven on hardware**).

Anything else holds the config: nothing is sent, and the log says what the push would have changed, block by
block (`first push: HOLDING ...`, once per distinct set of differences, and again as `STILL HOLDING` each hour).
A held config is not reported as applied: the agent keeps the earlier cfgversion with `commit_errors` ("held: ..."),
so the controller shows the device as Provisioning for as long as the hold lasts, and retries it with the usual
pause (docs/protocol.md, "Lifecycle"). Some holds never end by themselves (a hostname the controller renders
differently, different spanning-tree priorities per VLAN, a site-wide setting): Provisioning is where the operator
sees them. While held, the drift check does not run either. A `show vlan brief` that lists no VLAN 1 (cut short, or
output the parser does not know) holds the config too: with no VLANs every trunk narrowing would read as harmless.

Once a config passes, the hold ends for good (`first-push.json` in the state directory) and the harmless lines are
pushed; from then on the controller's configs are applied as always. That push is worked out from the running
config alone, not from the applied record of an earlier adoption: the record names VLANs, port-channels and SPAN
sessions the agent once made, and with it the release would remove those the new controller lacks, lines the hold
check never showed (found in review: `no vlan 50` and `no monitor session 1` from a release that passed with no
differences). After the release the record is the new config, so what the earlier adoption made counts as made by
hand and stays.

| Setting | Meaning |
|---|---|
| `FIRST_PUSH` | `hold` (default) or `apply` (the controller's first config goes through as before) |

A state directory without `first-push.json` counts as held only if it has no applied record either, so an agent
that ran before this existed is not held when it is upgraded. A Forget followed by a new adoption holds again.
An adoption also drops the config kept from the earlier one (`system_cfg.txt` and the backend's copy) and reports
no cfgversion until the new controller's config arrives: the switch usually runs that old config, so the
once-a-minute check would otherwise find it matching and end the hold before the new controller's defaults came
in. Found on the 3850-12XS: the first check ran on the old config a second after `set-adopt`, held it only because
of ports changed by hand, and skipped seeding the device name because the old config had one.

## Seeding

With API access to the controller, the agent writes the switch's own settings for what differs into the device's
record, so the controller's next config describes the switch as it is and passes the hold. Only ports with a
blocking difference are written, each with every field below; other keys of an override (802.1X, and PoE on a port
not in `CISCO_POE_PORTS`) are kept.

For a Catalyst stack (`CISCO_STACK=1`, `docs/cisco.md`, "Stacks"; **not proven on hardware**) every override is
written with its `unit_id`, and another unit's entry for the same port number is not touched. If the controller
refuses the write with `api.err.OobPortNotSupported` (the model has an out-of-band port the agent does not claim), it
is sent once more with `"oob_port_config": []`.

| Setting | Meaning |
|---|---|
| `CONTROLLER_URL` | `https://<controller>[:port]`; unset, nothing is seeded and the operator sets the ports by hand (the hold ends by itself when they match) |
| `CONTROLLER_API_KEY` | a UniFi OS console's API key, sent as `X-API-KEY`; paths go through `/proxy/network` |
| `CONTROLLER_USER`, `CONTROLLER_PASS` | instead of the key: a local admin of a self-hosted controller (cookie login at `/api/login`) |
| `CONTROLLER_SITE` | the site's short name (default `default`, UniFi's name for the first site) |
| `CONTROLLER_CA` / `CONTROLLER_INSECURE` | a PEM file to verify the controller's certificate with / `1` to skip the check (a self-signed lab controller) |
| `CONTROLLER_PIN` | instead of either: the SHA-256 fingerprint of the certificate the controller must present (hex, colons optional, as `openssl x509 -noout -fingerprint -sha256` prints it). No CA or name check; the certificate is compared right after the handshake, before a request carries the key |

A UniFi OS console presents its own self-signed certificate, made for `unifi.local` (no IP address in it, no CA
flag): a CA file cannot verify it, since the name differs from the address the agent uses and Python 3.13's strict
X.509 default refuses a certificate without the CA flag as a trust anchor ("invalid CA certificate"). Pin it with
`CONTROLLER_PIN` rather than turn verification off: the API key is an administrator's. If the console replaces its
certificate, every call fails with "not the pinned" in the log; nothing is seeded and the first push stays held
until the pin is updated.

The agent reads only its own device record (`stat/device`; Network 11 has no GET on `rest/device`) and the site's
networks (`rest/networkconf`), and writes only its own record (`PUT rest/device/<id>`, `port_overrides` sent whole
because the controller replaces it whole). A device record holds the device's authkey: records are never logged.

From the running config to the override (fields as a Network 10.6.109 controller takes them; the edge-port fields
were written and read back there on 2026-12-21 and are stored as sent):

| Switch | Override |
|---|---|
| a port of `CISCO_POE_PORTS` at `power inline never` / not | `poe_mode: off` / `auto` (**not proven on hardware**) |
| `description` | `name` (no description: the key is removed, so the controller's default name applies) |
| access port in VLAN N | `forward: native`, `native_networkconf_id` (the network with VLAN N), `tagged_vlan_mgmt: block_all` |
| trunk allowing all VLANs, or every network | `forward: all` (native VLAN 1) or `customize`, `tagged_vlan_mgmt: auto` |
| trunk allowing some networks | `forward: customize`, `tagged_vlan_mgmt: custom`, `excluded_networkconf_ids` the others |
| `shutdown` | the web UI's disabled combination: `forward: disabled`, `port_security_enabled: true`, empty MAC list, `native_networkconf_id: ""`, `tagged_vlan_mgmt: block_all` (from disunified; docs/protocol.md "Disabling a port") |
| `spanning-tree portfast` (access) / `portfast trunk` (trunk) | `stp_edge_state: enabled`; without: `disabled` |
| `spanning-tree bpduguard enable` | `stp_bpdu_guard_enabled: true` |
| `spanning-tree bpdufilter enable` | `stp_port_mode: false` (STP off on the port) |
| `switchport protected` | `isolation: true` |
| `storm-control broadcast/multicast level pps N` or `level P` | `stormctrl_type: rate` or `level`, `stormctrl_{bcast,mcast}_enabled`, `_rate` or `_level` |
| `switchport port-security` with fixed MACs | `port_security_enabled: true`, `port_security_mac_address` |
| `speed`, `duplex` | `autoneg: false`, `speed`, `full_duplex` |
| `keepalive <n>` (written in for a port that runs one by default, docs/cisco.md "Edge ports") / none | `port_keepalive_enabled: true` / `false` |
| `no lldp med-tlv-select ...` / none | `lldpmed_enabled: false` / `true` |
| `service-policy output unifi-egress-port<N>` (the agent's shaper) | `egress_rate_limit_kbps_enabled: true`, `egress_rate_limit_kbps` from its `shape average`; none: `egress_rate_limit_kbps_enabled: false` |
| access port with `switchport voice vlan V` | VLAN V tagged on the port and `voice_networkconf_id` its network; none: `voice_networkconf_id: ""` |
| `hostname`, when the controller names no device (its config has no `resolv.host.1.name`) or another one | device `name` |
| `spanning-tree vlan ... priority N` (MST: `mst 0 priority`) | device `stp_priority`; not seeded when VLANs run different priorities (UniFi has one per device, and a later push would set it on every VLAN) |

On Network 11.2 (a UDM Pro on 11.2.51, written through its API on a spare port and read back): the disabled
combination is stored as sent, plus `voice_networkconf_id: ""`, and sends `switch.port.N.status=disabled` with
`port-security=enabled` and no MAC (the Catalyst backend shuts the port and adds no port security); a bare
`forward: disabled` there comes back as `all`, as on 10.6. A forced speed (`autoneg: false`, `speed`,
`full_duplex`) is stored as sent and sends `autoneg=disabled`, `speed`, `duplex`, whether or not the override
carries the web UI's `setting_preference` (`auto` on ports the UI saved, `manual` once it sets a speed). The seed
does not own that key and leaves it as it is.

The controller rewrites what it stores: `customize` with `block_all` comes back as `native` (plus
`voice_networkconf_id: ""`), Allow All on the default network as `all`. The seed writes those forms, and it never
writes the same seed of a port twice in a row: a port that still differs after its seed differs in a way the
controller cannot express, and writing it again would only make the controller send another config. The notes for
what cannot be seeded are logged when they change, not on every once-a-minute check.

The controller's blocked clients never hold the push: their drop entries are the site's decision, not a newly
adopted device's defaults (`docs/cisco.md`, "Multicast and blocked clients").

Not seeded, so the push stays held until the operator decides (the notes say why, per port):

- a VLAN that is not a network in the controller (native or tagged): create the network, the next check seeds it;
- site-wide settings: jumbo frames (`system mtu`), DHCP snooping, IGMP snooping, the spanning-tree mode, 802.1X
  and its RADIUS servers (a port's 802.1X lines are held for the same reason: they only work with the site's
  802.1X on). They belong to every switch of the site; one adoption does not get to change them. IGMP snooping
  counts for every VLAN of the config: the controller sends no IGMP keys for a VLAN without snooping, which the agent
  renders as `no ip igmp snooping vlan N`, so a switch at IOS's default (snooping on everywhere) holds the push until
  snooping is set alike on both sides;
- multicast router ports (static `mrouter` lines) the switch has and the controller does not;
- a trunk carrying only its native VLAN (UniFi makes that an access port, and the mode change bounces the port), a
  port in DTP mode (no `switchport mode`), port security without fixed MACs or with another violation mode,
  unicast storm control, storm control mixing pps and percent, an EtherChannel (aggregation is not seeded);
- a voice VLAN typed on a trunk (IOS takes it there but does not support it, and the agent writes none), and a voice
  VLAN on a port with LLDP-MED off (the controller sends a port's voice VLAN only while its LLDP-MED is on).

An output service policy other than the agent's shaper is noted and left alone: it is no difference, but an egress
limit set on that port in UniFi cannot be attached until the operator removes it.

Without `CONTROLLER_URL` the log names every difference and says to set those ports in the controller, or to set
`FIRST_PUSH=apply`.

## Adoption with applying on

The first version refused an adoption with the factory login while `CISCO_APPLY=1`: that login is public, and whoever adopts
the agent runs the switch. It is now let through when both hold: the first push is held (`FIRST_PUSH=hold`), and
the new inform URL reaches the same controller as `INFORM_URL` (same port, host names resolving to a common
address). An adoption into any other controller is still refused. An adoption over the inform alone (below) needs
no SSH at all and comes from the controller the agent informs; it is let through on the same two conditions, so
with `FIRST_PUSH=apply`, or while informing a controller other than `INFORM_URL`, it is refused while applying.

## Proven on the 3850-12XS

IOS-XE 16.12.07, a Network 10.6.109 lab controller, the agent run from a scratch copy beside the deployed one
(own state directory, own locally administered MAC, `CISCO_APPLY=1`, `FIRST_PUSH=hold`, seeding with a local admin).
Hand configuration on six ports before the adoption: an access port in VLAN 30 with a description, portfast and
BPDU guard; a trunk with native VLAN 30 and portfast trunk; a shut-down port with a description; isolation with
broadcast and multicast storm control in pps; BPDU filter with portfast trunk; a trunk allowing only VLAN 1; and
`spanning-tree vlan 1-4094 priority 8192`.

- The controller adopted the scratch agent over the inform alone (below). Its first config was held: 7 blocks
  differed (17 differences). One seed wrote the six ports and priority 8192; the controller's next config, 4 s
  later, differed only on the VLAN-1-only trunk ("UniFi makes that an access port") and was held.
- With that trunk set back to VLAN 1 and 30 by hand, the minute's check seeded it, and the next config passed: the
  push was the `@stp` block (sent whole, by design), which added `errdisable recovery cause bpduguard` (port 2's
  BPDU guard) and repeated lines the switch already had. The next drift check found the switch running the
  controller's config. A diff of the running config before and after the adoption showed that one added line and
  nothing else.
- The controller's overrides afterwards, as it stored them: port 2 `native` with VLAN 30, `block_all`, edge
  enabled, BPDU guard; port 3 `customize` native 30 `auto`, edge enabled; port 4 the disabled combination; port 5
  `all`, isolation, `stormctrl_type: rate`, broadcast 2000, multicast 3000; port 6 `stp_port_mode: false`; device
  name the switch's hostname, `stp_priority` 8192 (`tests/fixtures/seed_controller_overrides.json`).
- Wrong turns found there: the first version compared its seed with the stored override literally and rewrote the
  VLAN-1-only trunk on every check, each time making the controller send a new config (the controller had stored
  `native` for the `customize` it was sent); the fix is the stored forms plus "never the same seed twice". And
  `errdisable recovery cause bpduguard` first counted as a change that holds the push.

Not proven live: a trunk with some networks excluded (the lab has two networks), storm control in percent,
forced speed and duplex on a linked port (the forms only, above), secure MACs.

## Proven on a UDM Pro (Network 11.2.51), with production traffic

The 3850-24T, adopted by a UDM Pro, carrying a server on port 11 (a trunk with native VLAN 20, every network
tagged, portfast trunk and BPDU guard, a description) and its 10G uplink on port 25, with port 2 shut down;
`CISCO_APPLY=1`, `CISCO_SAVE=1`, `FIRST_PUSH=hold`, seeding with the console's API key and `CONTROLLER_PIN`.
Forgotten in the UDM: `setdefault` 30 s later, pending on the next inform. Adopt: the UDM adopted it over the inform
alone (the agent reports another address than its informs come from), key 3 s after the click. The default config
(264 lines) was held 7 s later: it would have changed port 11's native VLAN, description, portfast and BPDU guard,
port 2's shutdown and the BPDU-guard recovery line. In the same second the seed wrote ports 2 and 11 and the device
name; the next config, 13 s later, matched the switch with no difference at all, was released and sent nothing. The
running config was identical before and after, and the server lost no ping (2 s intervals). The UDM stored port 2
as the seed's disabled combination plus `voice_networkconf_id`, port 11 as `customize` with native VLAN 20, `auto`,
edge enabled, BPDU guard, its name. Renaming the device afterwards to a name that renders to the same hostname made
the UDM settle on the same cfgversion without sending anything.

The SSH adoption path with applying on was run after the merge, on the deployed 12XS agent (`CISCO_APPLY=1`,
`FIRST_PUSH=hold`, seeding the lab controller): the device forgotten in the controller, ports 3-5 changed by hand
(an access port in VLAN 30 with a description, portfast and BPDU guard; a shut-down port with a description;
isolation with storm control in pps), Adopt. The factory-login `set-adopt` named the agent's own controller and was
let through; the first config was held (3 ports, 10 differences), one seed wrote the three ports, and the next
config passed with only the `@stp` block pushed (it adds `errdisable recovery cause bpduguard`). A second run,
after the fix above, with one description typed by hand: held, seeded the port and the device name, released with
nothing to change.

### Adoption over the inform alone (Network 10.6.109)

When the address a device reports differs from the one its informs come from, the controller logs `discovered via
L3 inform, skip SSH adoption` and adopts it without SSH: the reply to a default-key inform carries `mgmt_cfg` with
the authkey. It then requires the inform URL's host to be an IP literal: with a host name it logs `invalid
inform_ip <name>` and answers every inform with HTTP 400. The agent tells its backend about an adoption either
way (dragoman.py).

## Reconciling against the running config

The first version turned a new config into commands by comparing it with the applied record (`cisco-applied.json`), what
the agent last pushed; the running config was read only by the drift check every `CISCO_VERIFY_MIN` minutes, and a
reboot dropped the record so that everything was pushed again. Now every config is compared with the running
config (`show running-config` and `show vlan brief`, one SSH session, 1-2 s) and only what the switch lacks is
pushed (`cisco_drift.live_base`). A hand change is repaired with the next config instead of the next drift check,
and a block the record wrongly called applied is pushed.

What the record still does:

- it says what the agent made itself, so a controller change that drops a VLAN, a port-channel or a SPAN session
  removes it from the switch, while ones made by hand stay;
- a block IOS refused keeps the switch's lines as its record, so the push after it removes their policy lines too;
- the port table's edge fallback (configured portfast) and aggregation fields are read from it.

A reboot, the agent's own reload included, no longer drops the record: once the switch answers, the controller's
config is compared with what it runs and the difference pushed. If the running config cannot be read, nothing is
pushed (the push would need the same session) and the next drift check or reboot retry tries again; a dry run
(`CISCO_APPLY=0`) then shows what the record says.

Proven on the 3850-12XS after the adoption above: a description typed by hand on port 9, then a port 8 rename in
the controller. The next config's push was 26 lines, ports 8 and 9 only: the rename, and port 9's `no
description`.
