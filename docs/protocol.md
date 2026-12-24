# The UniFi device protocol, as observed

Observed in December 2026 between UniFi Network 10.6.109 (self-hosted) / 11.2.51 (UDM Pro) and real USW switches
(USW-Pro-24-PoE on firmware 8.0.8, USW Flex 2.5G 5 on 7.4.12), then reproduced by the agent. The packet layout
matches the reverse-engineered notes in jk-5/unifi-inform-protocol and the unofficial UniFi guide.

## Packets

A device POSTs one packet to `http://<controller>:8080/inform` (`Content-Type: application/x-binary`,
`User-Agent: AirControl Agent v1.0`) and gets one back in the same format (`agent/inform.py`):

    0   4  magic "TNBU"           16 16  IV
    4   4  packet version (0)     32  4  payload version (1)
    8   6  device MAC             36  4  payload length
    14  2  flags                  40  .  payload

Flags: `0x01` encrypted, `0x02` zlib, `0x04` snappy, `0x08` AES-GCM. The key is the device's authkey (16 bytes as
32 hex characters). GCM uses the 40-byte header as associated data, with the tag at the end of the payload;
compression is applied before encryption. Observed: the USW-Pro-24-PoE sends GCM + snappy (`0x0d`), the Flex 2.5G
GCM + zlib (`0x0b`), the controller answers GCM uncompressed (`0x09`). The agent sends GCM + zlib.

Packet version: the real switches we captured send 0 and so does the agent. The lab controller answers a device
that sends 1 just as well, and answers it with 1 (it echoes the device's version). The agent refuses an answer
over 2 MB or one that would decompress to more than 8 MB (`agent/inform.py`), and never follows an HTTP redirect:
a 30x is logged like any other error and the inform URL stays.

`tools/decode-pcap.py` decodes a capture of this traffic taken on the controller (the pcap holds only ciphertext;
the script fetches authkeys from the controller's API into memory and writes every message with secrets redacted).

## Informs

A switch informs about every 28 s; the normal answer is `{"_type": "noop", "interval": 28}`. A 26-port switch's
inform is about 10 KB of JSON: identity (`mac`, `serial`, `model`, `model_display`, `version`, `sysid`),
`port_table` (per port: `up`, `speed`, `media`, `speed_caps`, PoE, STP, counters, its MAC table, `is_uplink`),
`lldp_table`, `if_table`, `sys_stats`, `system-stats`, `switch_caps` and the other capability bitmasks (Capabilities, below).

What the controller uses from them, as far as tested:
- The model decides the drawing (faceplate, port rows); port types and speeds come from the report itself.
  A 2.5G copper port is `media: "2P5GE"`, `speed_caps: 1048687`; gigabit `GE`/`1048623`; SFP+ `SFP+`/`1048928`.
  `speed_caps` is a bitmap (unifi-emu's catalog): 1 and 2 are 10 half and full, 4 and 8 100, 16 and 32 1000, 64 2.5G, 128 5G, 256
  10G, 1048576 autonegotiation.
- The uplink speed shown in the device list is the speed of the port flagged `is_uplink`.
- Clients are placed on the deepest switch whose port MAC table holds their MAC.
- Topology links come from `lldp_table`: an entry whose `chassis_id` is a known device's MAC places this device
  under that one, on `port_id`.
- Missing three informs (about 45 s) shows the device as disconnected; it is Connected again on the next inform.

### MAC table times

Each `mac_table` entry of a real switch carries `age` (seconds since the last frame from that address) and
`uptime` (seconds since it was learned on that port); in disunified's captures `uptime >= age` always, and `uptime`
is near the switch's own. The controller takes a wired client's `assoc_time` (connected since) from the inform:
the inform's time minus that entry's `uptime`. In the lab three simulated clients (`DEVICE_CLIENTS=3`) showed
`assoc_time` equal to the agent's first sight of them, to the second, and `latest_assoc_time` did not move over
seven minutes and two agent restarts. disunified found that an `uptime` of 0 moves `latest_assoc_time` on every
inform and makes each controller restart look like every client reconnecting.

The agent keeps a learn time per (MAC, VLAN, port) for backends that have none (`agent/mactimes.py`): first
sight, kept in `STATE_DIR/mac-learned.json` (mode 0600, rewritten only when the set of addresses changes) so a
restart continues the times; an address that leaves the table, or moves port, starts again. `age` is 0 unless the
backend knows better, and never above `uptime`.

### Port rates

Some real switch firmware sends `rx_bytes-r`, `tx_bytes-r` and `bytes-r` (bytes per second, floats) on every port
(the USW-XG-16 and ECS Aggregation captures from 10.6.106; not the 10.6.109 or 11.0.99 ones). The agent sends them,
worked out from the counters between two informs (`agent/rates.py`; 0.0 on the first and after a counter reset).
The lab controller ignores them: it showed its own figures when the device sent a fixed 12345, and it works them
out for a device that sends none. Its figures are the change in `rx_bytes` and `tx_bytes` between two informs, so an
inform that repeats a reading shows 0 on every port and the next one too much: with a steady 100 kB/s, informs every
15 to 19 s and a reading every 30 s it showed 0 and about 200 kB/s in turn. Leaving the counters out of the repeat, or
sending the old reading's `time` with it, did not help; a reading for every inform did. No captured switch sends
`rx_rate` / `tx_rate`, so the agent does not.

## Hardware identity

Both agents report the same (`agent/identity.py`; the on-switch agent's copy is written by `tools/identity-json.py`).
`bootrom_version`, `board_rev`, `manufacturer_id`, `required_version`, `architecture` and `kernel_version` follow
`DEVICE_MODEL` (`agent/identity.py`, 67 model codes). What each comes from:

- **Bootloader, kernel, CPU:** Ubiquiti's switch firmware (7.6.11, one family 7.3.109), December 2026. One image serves a family of models,
  and the U-Boot in it names itself (`U-Boot usw-USHR3_v1.0.14.66-g3d8dea0d`). A real USW-XG-16 reports exactly the
  string in its image. A real USW-Pro-24 on 4.0.64 reported an older build of the same name
  (`usw-USHR3_v1.0.11.60-ga2f339b1`), so the build a unit reports depends on the firmware it has run. No 8.x image was
  public to read.
- **Board revision, manufacturer, required version:** one real unit each, from informs and `stat/device` answers
  (public captures, and a USW-Pro-24-PoE of our own), for 12 models. They differ between units of one model: USW Flex
  Minis report board 12 and 13 and makers 2, 61 and 86. For the other models the board revision and manufacturer are
  **guesses**: those of the closest relative that was read (`_GUESSED` in `agent/identity.py`), e.g. a USW-Lite-8-PoE
  reports a USW-Aggregation's 14 and 86. The required version is not guessed but left out. A reading from a real switch
  is welcome: `mca-dump | grep -E "board_rev|manufacturer_id"`.
- **A model not in the list** reports the bootloader `unknown`, as a real ECS Aggregation does, and none of the others. A
  USW-Pro-XG-24-PoE reports `unknown` too (its firmware does not show the name), with a guessed board and manufacturer.

What every captured switch sends whatever its model is sent too: `anon_id` and `hash_id` (made from the MAC), `boot.id`,
`guest_token`, `service_mac` (the MAC plus one), `uptime_str`, `timestamp` (local time), `gateway_ip`, `gateway_mac` and `ipv6`
(read from the kernel; the container leaves them out with `DEVICE_IP`), and a few constants. `connect_request_port`
names a port, but nothing listens on it. Not sent, because no captured switch does: `x_authkey`, `_default_key`,
`ethernet_table`, `required_versions` and a top-level `mac_table`. Readings and capability claims stay the switch's own: a
counter, a temperature or a limit that is not known is left out.

## Adoption

An unadopted device informs with the default key `ba86f2bbe107c7c57eb5f2690775c712`; the controller answers HTTP
404 and lists it as pending (`state` 2 in its device API). What happens on Adopt depends on whether the controller
thinks it can reach the device directly. In the lab (Network 10.6.109), a device whose reported `ip` is the address
its informs come from was adopted over SSH; three devices that reported another address (one outside the
controller's networks, one unused address on its own subnet) were adopted over inform alone, the controller logging
"discovered via L3 inform, skip SSH adoption". Both paths work with the agent, on 10.6 and on a UDM Pro on Network 11.2.51 (which lists such a device as
`discovered_via: inform` while it is pending, and adopted a scratch device and then a Catalyst agent that way).

Over SSH:

1. On Adopt, the controller logs in over SSH with `ubnt` / `ubnt` and runs
   `/usr/bin/syswrapper.sh set-adopt <inform-url> <authkey>`. Its SSH client offers no ed25519 host keys (the
   agent's server has RSA and ECDSA keys) and needs older key exchanges. If this step fails the device is marked
   ADOPT_FAILED and its default-key informs are rejected until the device is deleted in the controller, which then
   answers the next inform with `setdefault`.
2. The next inform, under the new key, gets `setparam` with `mgmt_cfg` (cfgversion, STUN and management URLs) and
   `system_cfg`. The device reports the cfgversion it has applied; from then on it is Connected (`state` 1 in the
   device API). In the agents' message logs the first `setparam` from the lab's 10.6.109 carried no `authkey` in
   `mgmt_cfg` (the key came only over SSH), the UDM's 11.2.51 sent one with `authkey` and no `system_cfg`, and
   neither carried an inform URL. `tests/fixtures/replay/` holds the lab's adoption, a config change and a
   forget, scrubbed (docs/testing.md).

Over inform (no SSH step at all):

1. The next default-key inform after Adopt gets `setparam` with only `mgmt_cfg`, encrypted with the default key;
   it carries `authkey=<new key>` and a cfgversion. The agent takes the key (only while it holds the default key,
   below) and reports that cfgversion.
2. The next inform, under the new key, gets `setparam` with `system_cfg`; once its cfgversion is reported the
   device is Connected (`state` 1), two seconds after the first answer.

The payload needs nothing extra for this: adoption over inform worked with and without unifi-emu's `x_authkey`,
`_default_key` and `default` fields. It does need an IP-literal host in the reported `inform_url`: with
`http://controller:8080/inform` the controller logged `invalid inform_ip controller` and answered HTTP 400 (empty
body) until the device reported an address; the agent always reports the URL with its host resolved
(`agent/lifecycle.py`). While it applies (`CISCO_APPLY=1`, `ROUTEROS_APPLY=1` and so on) the agent refuses an adoption over inform, as it refuses the
factory login over SSH (below), unless its first push is held (`FIRST_PUSH=hold`, `docs/seed.md`) and it stays on
the controller in `INFORM_URL`: a new adoption brings the controller's default port settings.

The `state` the device itself reports in its inform once adopted (not the device API's): every real inform we have
says 2 (USW-XG-16, ECS Aggregation and USP-PDU-Pro on 10.6.106 and 10.6.109, USW Aggregation on 11.0.99;
disunified's captures); unifi-emu sends 4. A device in the lab sending 4 stayed Connected with nothing in the
controller's log, so the value is not checked; the agent sends 2 (1 while pending).

The controller accepted locally administered MACs (`02:…`) in these tests; Protect has started refusing
non-Ubiquiti MACs, so use a Ubiquiti OUI.

## Lifecycle

What keeps a device adopted and its config honest (`agent/lifecycle.py`), each watched in the lab on Network
10.6.109 with scratch devices (made-up `02:` MACs, the branch's agent run as a separate process next to the
simulated switch, adopted over inform):

- **cfgversion only after apply.** The agent reports a pushed config's cfgversion once the backend has applied it.
  Until then it reports the old one plus `commit_errors` (a short text). The controller then shows the device as
  Provisioning (state 5, uptime shown as 0 or 1) and answers every inform with the same `setparam` again. The agent
  does not push it again on every answer: it retries after 30 s, 60, 120, ... up to 10 minutes, and keeps or logs
  the repeats only when it retries. Seen: a config that failed twice and was applied on the third try (120 s
  later) brought the device back to Connected with its real uptime; an agent restarted while a config was owed
  applied it at start and reported it at once. `commit_errors` changes nothing for a switch: the controller reads
  it only from gateways (its inform handler checks the gateway feature first), so the only signal is
  Provisioning. A new config (a new cfgversion) is applied at once, whatever is owed. Seen again on the
  3850-12XS with the merged agent: a port name pushed onto a port made routed by hand (`no switchport`) was
  refused by IOS, the device showed Provisioning, the retries came 30 and 60 s apart, and once `switchport` was
  typed back the next retry applied it and the device was Connected.
- **authkey gate.** `mgmt_cfg.authkey` is taken only while the device still holds the default key. An adopted
  device ignores another one: taking a stray or replayed key is unifi-emu's "stuck-adopt" bug. The controller
  sent no authkey in `mgmt_cfg` to an adopted device in any test, and it can only answer an inform it could
  decrypt, so an adopted device it answers already holds the key it knows. A key that is not 32 hex digits is
  refused, from `mgmt_cfg` or `set-adopt`.
- **Before adoption only an adoption counts.** The default key is public, so an answer on it proves nothing about its
  sender. The agents act on a noop and on a `setparam` whose `mgmt_cfg` gives a new key, the only answers a controller
  sends then; everything else (a config, an inform URL, blocked clients, a command, a restart) is ignored and logged.
  This does not prove who adopts: someone who can answer in the controller's place at that moment can still give the
  device a key, as with a real UniFi device. Adopt over a network you trust.
- **Answers are read with the key the inform was sent with.** The controller seals its answer with the key of the
  inform it answers, so the agent tries no other: the default key only while it still holds it. Once adopted, an
  answer sealed with the public default key (anyone on the path between the agent and the controller can make one)
  is ignored as unreadable, whatever it asks (`setdefault`, a config, a reboot). So is one whose flags do not say
  encrypted with AES-GCM: the flags are the sender's word, and an answer that calls itself unencrypted needs no key
  at all. An answer to the default key that arrives after an adoption over SSH is ignored too.
- **No answer twice.** Every answer but a noop carries the controller's clock, `server_time_in_utc` in milliseconds
  (all 240 the lab agents logged on 10.6.109 and 11.2.51). On an adopted key the agent takes only one newer than the
  last, so a recorded config or `setdefault` cannot be played back. The mark is kept in `state.json`, never more than
  five minutes ahead of the agent's own clock, and starts again with each adoption. A controller whose clock is set
  back is ignored (logged) until it passes the mark.
- **An answer has 30 seconds**, however slowly it arrives, and one that is not HTTP is logged like a failed inform.
- **Forget.** Forgetting an adopted device in the controller, four trials: in three the next inform got `setdefault`
  once, and a device told to ignore it got HTTP 400 with an empty body on every later inform; in the first (the
  device's process restarted seconds before the Forget) no setdefault came at all, only the 400s, 51 of them over 8
  minutes until stopped. Back on the default key the device got 404 (pending) at once. So a device that misses the one
  setdefault, or never gets it, stays refused for good. With `DEVICE_FORGET_ON_REJECT=1` the agent treats three or
  more empty-body 400s on its adopted key over at least two minutes as that setdefault (disunified's rule); seen: 13
  informs over 120 s, then the default key, 404, and a new adoption worked. The default, `0`, only logs a warning:
  nothing proves who sent a 400, so with `1` anyone on the path can make the agent drop its key and then adopt it.
  Without it, a device whose Forget was missed is adopted again after deleting `state.json` and restarting the agent.
  A 400 with a body, a refused connection or a 503 (a controller starting) do not count. The other empty-body 400
  seen, `invalid inform_ip`, cannot reach an adopted key while the reported `inform_url` carries an IP literal. A
  device adopted over SSH (the 3850-12XS agent, twice) got its `setdefault` on the first inform after the Forget, 4 to
  7 s later.
  Network 11.2.51 (a UDM Pro) does the same, checked with a scratch device adopted over inform: a Forget sent one
  `setdefault` on the next inform (25 and 33 s later, at the device's inform interval); with that setdefault
  ignored, every later inform got HTTP 400 with an empty body, and the rule above took 13 of them over 120 s as the
  Forget, after which the device was pending (404) again. A Catalyst agent forgotten there got its setdefault 30 s
  later. The answer to `cmd/sitemgr delete-device` (Forget) carries the whole device record, `x_authkey` included:
  keep it out of logs.
- **URLs from the controller.** An inform URL in `mgmt_cfg` (`mgmt.servers.1.url`) or `set-adopt` is taken only if
  it is `http` or `https` with an IP-literal host, a valid port, no credentials, query or fragment and at most 2048
  characters; otherwise it is logged and the current URL kept. `INFORM_URL` itself may name a host; the agent
  resolves it for the `inform_url` it reports.

## What arrives for each change

Settings arrive as a whole new `system_cfg` in `setparam`. Lines that changed, per action in the controller:

| Change | Lines in `system_cfg` |
|---|---|
| Rename the device | `resolv.host.1.name=<name>`; the controller drops spaces, dots, underscores and non-ASCII from the name first |
| A new VLAN network on the site | `switch.vlan.N.id=30`, `.mode=tagged`, `.status=enabled` |
| Port native VLAN 30, nothing tagged | `switch.port.4.pvid=30`, `switch.vlan.1.port.4.mode=exclude`, `switch.vlan.2.port.4.mode=untagged` |
| PoE off | `switch.port.5.poe=shutdown` (was `auto`); passive 24 V and passthrough under PoE, below |
| Forced 2.5G full duplex | `switch.port.7.speed=2500`, `.autoneg=disabled`, `.duplex=enabled`, `.ld_mode=disabled` |
| Port name | `switch.port.8.name=Office AP` |
| Link aggregation, ports 9-10 | `switch.port.{9,10}.opmode=aggregate`, `.lag=1` |
| Mirror port 12 to 11 | `switch.port.11.opmode=mirror`, `.mirror_port=12` |
| Broadcast storm control, isolation | `switch.port.13.stormctrl.status=enabled`, `.type=rate`, `.bcast=100`, `.isolation=enabled` |
| Storm control, multicast and unknown unicast, percent | `switch.port.14.stormctrl.status=enabled`, `.type=level` (or `rate`, packets per second), `.mcast=50`, `.ucast=20`; a key exists only for each kind that is set |
| Port security, two MACs | `switch.port.16.port-security=enabled`, `.port-security.mac.1=aa:bb:cc:00:00:01`, `.mac.2=...` |
| STP priority | `switch.stp.priority=4096` |
| Port STP edge on / off / auto | `switch.port.2.stp.edge=enabled` / `disabled` / `auto` (override `stp_edge_state`) |
| Port BPDU guard | `switch.port.6.stp.bpdu_guard=enabled` (override `stp_bpdu_guard_enabled: true`) |
| Port STP off | `switch.port.1.stp.port_mode=disabled`, and its `stp.edge` and `stp.bpdu_guard` lines disappear (override `stp_port_mode: false`) |
| Jumbo frames (site setting) | `switch.jumboframes=enabled` |
| Voice VLAN (override `voice_networkconf_id`) | `switch.vlan.<slot>.port.5.voice=enabled`, beside that VLAN tagged on the port; absent when off |
| LLDP-MED off / topology notification on (`lldpmed_enabled`, `lldpmed_notify_enabled`) | `switch.port.6.lldpmed.opmode=disabled` (its `topology_notify` line disappears) / `switch.port.7.lldpmed.topology_notify=enabled`; default `opmode=enabled`, `topology_notify=disabled` |
| Egress rate limit (`egress_rate_limit_kbps_enabled`, `egress_rate_limit_kbps`) | `switch.port.7.egress_rate_limit_kbps=100000` (kbit/s); absent when off |
| Loop protection (`port_keepalive_enabled`) | `switch.port.8.keepalive=enabled`; default `disabled` |

The last four (lab, 10.6.109, 2026-12-21, with a scratch simulated switch claiming `LLDP_MED`, `EGRESS_RATE_LIMIT`
and `KEEPALIVE_LOOP_PROTECTION`): with those claims every port carries `lldpmed.opmode`, `lldpmed.topology_notify`
and `keepalive`. The voice VLAN is sent without the LLDP-MED claim too (the simulated switch without it got the
line), but to a device with the claim only while the port's LLDP-MED is on, and the API clears the voice network
of a port whose tagged VLANs are blocked. Removing a voice network from an override (the key left out, or set to
`""`) sent no new config at all until a force-provision. The API takes an egress limit of 64 to 9,999,999 kbit/s
(`api.err.InvalidPayload` with the pattern otherwise).

VLAN membership: each `switch.vlan.N` has a default `mode` for every port (VLAN 1 `untagged`, other networks
`tagged`, i.e. "allow all"); `switch.vlan.N.port.P.mode` overrides it per port (`untagged`, `tagged`, `exclude`)
and `switch.port.P.pvid` sets the native VLAN.

One-off actions arrive as their own messages: PoE power-cycle `{"_type":"cmd","cmd":"power-cycle","port":6}`
(only for a port that reports PoE; otherwise the API refuses it with `api.err.InvalidTargetPort`),
locate `{"_type":"cmd","cmd":"set-locate"}` / `unset-locate`, restart `{"_type":"reboot","reboot_type":"soft"}`,
firmware upgrade `{"_type":"upgrade","version":"7.6.11.17272","md5sum":…,"url":…}`. Force-provision sends nothing
when the config is unchanged.

Spanning tree on 10.6.109: a device-level `stp_version` change is refused (`api.err.SpanningTreeChangeNotAllowed`),
and the override fields `stp_root_guard` and `stp_loopback_detection` (present in the web app) are dropped on save
for a USW Pro Aggregation, so nothing reaches the device. In the port table the web app knows three `stp_state`
values, `forwarding`, `discarding` (drawn as Blocked) and `disabled`.

## Disabling a port

On Network 10.6 a port override with `forward: disabled` is stored as `forward: all`, and a port profile with
`forward: disabled` as well; neither reaches the device. The web UI's "Port: Disabled" radio does something else
(read from its bundle): it sends the override

    {"port_idx": 19, "native_networkconf_id": "", "tagged_vlan_mgmt": "block_all", "port_security_enabled": true}

i.e. no native network, no tagged networks, and port security on. `ethernet_overrides` (`disabled: true` per
`ifname`) is the same switch for gateway/AP interfaces and is refused for a switch port
(`InvalidEthernetOverride`). What the device receives, tried one field at a time:

| Override | `system_cfg` |
|---|---|
| native `""` + `block_all` | `switch.port.19.status=disabled` |
| `port_security_enabled: true`, no MAC list | `switch.port.19.status=disabled` and `switch.port.19.port-security=enabled` |
| `port_security_enabled: true` with `port_security_mac_address` | `port-security=enabled` and `port-security.mac.1=...`; no `status` line: a MAC filter, not a disabled port |
| `forward: disabled` alone | nothing |

An enabled port has no `status` line at all. The reliable signal for "switched off" is therefore
`switch.port.N.status=disabled`.

## Site settings

Keys the site-wide settings produce, tried through the controller's API one at a time (lab, Network 10.6.109,
the setting is `global_switch` unless a network is named):

| Setting | Field | `system_cfg` |
|---|---|---|
| Flow control | `global_switch.flowctrl_enabled`, or a device's `flowctrl_enabled` once `global_switch.switch_exclusions` holds its MAC (otherwise `api.err.FlowControlChangeNotAllowed`) | `switch.port.N.flowctrl=enabled` on every port; the lines are gone when it is off. No capability asked for (10.6.109, 2026-12-23) |
| Jumbo frames | `global_switch.jumboframe_enabled` | `switch.jumboframes=enabled` (`switch.mtu=9216` is constant) |
| DHCP snooping | `global_switch.dhcp_snoop` | `switch.dhcp_snoop.status=enabled` (the default; it was on in the production capture too) |
| DHCP guarding | network `dhcpguard_enabled` + `dhcpd_ip_1..3` | `switch.dhcp_guard.N.server=<ip>`, `.vlan=<VLAN id>`, `.status=enabled`; the network's own gateway address is added as one more server |
| IGMP snooping | the `igmp_snooping` setting (not the network's own `igmp_*` fields) | see "Multicast" below |
| 802.1X | `global_switch.dot1x_portctrl_enabled` (needs `radiusprofile_id`, else `MissingRadiusProfileId`); `dot1x_fallback_networkconf_id`; per port `dot1x_ctrl`, `dot1x_idle_timeout` | `switch.dot1x.status=enabled`, `switch.dot1x.dynvlan=disabled`, `switch.radius.auth.N.ip/.port/.secret` (one per auth server of the profile), `switch.dot1x.guest_vlan=<VLAN id>`, and on every port `switch.port.N.dot1x.mode=force_authorized` (or `auto`, `multi_host`, `mac_based` with `.idle_timeout=<s>`, `force_unauthorized`). Off: `switch.dot1x.status=disabled` alone (also what a device claiming 802.1X gets while it was never on). Details below |

802.1X, checked again on 10.6.109 with a scratch simulated switch claiming it (ports 1-4, a RADIUS profile made for
the test and deleted after): `dot1x_ctrl` `auto`, `multi_host`, `mac_based` (with `dot1x_idle_timeout` 600) and
`force_unauthorized` arrive as those words; the profile's `vlan_enabled` is `switch.dot1x.dynvlan=enabled`, and each
of its `auth_servers` is one `switch.radius.auth.N` in order; its `acct_servers` send nothing. Clearing the fallback
network removes the `guest_vlan` line. A change to the RADIUS profile itself (servers, `vlan_enabled`) reached the
device only at its next provision (a force-provision here); the site and port settings went out at once.

## Multicast

IGMP snooping is a site setting of its own on 10.6.109, `igmp_snooping` (`get/setting/igmp_snooping`, changed
with `set/setting/igmp_snooping/<_id>`): `enabled`, `network_ids` (the snooping networks), `subscription_mode`
`ALL` or `CUSTOM` with `switches` (MACs), `fastleave_for_network_ids`, `querier_mode` (`PRIMARY_AND_FAILOVER`,
`CUSTOM`, `OFF`), `primary_querier` / `failover_querier` / `querier_switches`, `querier_addresses` (per network
and switch: `querier_address`, `query_interval`), `auto_unknown_traffic_handling`,
`flood_unknown_multicast_for_network_ids`, `forward_unknown_mcast_router_ports`, `flood_known_protocols`. A
network's own `igmp_snooping` and `igmp_flood_unknown_multicast` fields change nothing that reaches a switch.
Multicast router ports are port overrides: `multicast_router_mode` `ALL`, `CUSTOM` (with
`multicast_router_networkconf_ids`) or `NONE`.

The controller sends these keys only to a device that claims them (read from the Network application's config
generator and checked with a scratch agent on 10.6.109, December 2026):

| Claim | Keys |
|---|---|
| `feature_caps` IGMP_SNOOPING (256) | per snooping VLAN: `igmp_snooping=true`, `igmp_maxresponse`, `igmp_mcrtrexpiretime`, `igmp_groupmembership`, `igmp_supression`, `igmp_querier_status`; `igmp_fastleave` is always `false` and `igmp_querier` always empty; `switch.multicast.forward_unk_mcast_router_ports` |
| plus IGMP_SNOOPING_ADVANCED (67108864) | `igmp_fastleave` and `igmp_querier` as set, `forward_unknown_multicast`, `igmp_mroute_port.K=<port>` and `igmp_mroute_lag.K=<lag id>` |
| plus `igmp_snoop_caps` FLD_RSV_MCAST (2) | `switch.multicast.flood_known_protocols` |

Each per-VLAN key is `switch.vlan.N.<key>`, `N` the controller's VLAN index as in `switch.vlan.N.id`. As the lab
sent them with snooping on VLAN 30, this switch its querier at 192.0.2.30, and router ports 9 (Custom, VLAN 30),
10 (All) and aggregation 1 (`tests/fixtures/system_cfg_multicast_lab.txt`):

    switch.vlan.2.igmp_snooping=true            switch.vlan.2.igmp_querier_status=true
    switch.vlan.2.igmp_fastleave=true           switch.vlan.2.igmp_querier=192.0.2.30
    switch.vlan.2.igmp_maxresponse=10           switch.vlan.2.forward_unknown_multicast=false
    switch.vlan.2.igmp_mcrtrexpiretime=180      switch.vlan.2.igmp_mroute_port.1=9
    switch.vlan.2.igmp_groupmembership=260      switch.vlan.2.igmp_mroute_port.2=10
    switch.vlan.2.igmp_supression=false         switch.vlan.2.igmp_mroute_lag.1=1
    switch.multicast.forward_unk_mcast_router_ports=false
    switch.multicast.flood_known_protocols=true

- **A VLAN without snooping gets no keys at all**, not `igmp_snooping=false`; with `network_ids` emptied the
  controller turned the setting off and sent no IGMP key and no `switch.multicast.*` line. So no keys means
  snooping off. A UDM Pro on Network 11.2.51 sends the same shapes (`tests/fixtures/system_cfg_us24pro2_udm.txt`:
  VLAN 1 only).
- The querier: a switch picked as querier (in `PRIMARY_AND_FAILOVER` mode the controller picks one by itself) gets
  `igmp_querier_status=true`, and `igmp_querier` the address set for it on that network, or empty.
- Router ports: listed only for a port that carries the network (native, tagged, or Allow All) and only on a
  snooping VLAN. The config generator reads that from the override's `native_networkconf_id`,
  `tagged_networkconf_ids` and `tagged_vlan_mgmt` (Allow All is `auto`): an override that says Allow All only with
  the older `forward: all` lists no router port (seen on the lab controller, December 2026), and a changed override reached the
  device only with a force-provision; the `K` run from 1 in port order; an aggregation is listed once, by its lag id, and its members
  not at all.
- `forward_unknown_multicast` was `true` with `auto_unknown_traffic_handling` on, and `false` with it off whether
  or not the network was in `flood_unknown_multicast_for_network_ids` (not understood; it is logged by the agent
  either way).
- No key carries a querier version, the query interval (`querier_addresses.query_interval`) or per-port fast
  leave; `igmp_snoop_caps` QUERY_INTERVAL and FST_LV_PER_PRT change nothing in `system_cfg`.

## Blocked clients

UniFi's client Block is no `system_cfg` key. Every `setparam` carries `blocked_sta` beside `system_cfg`: the MACs
of every blocked client of the site, lowercase with colons, joined by a newline (`""` for none; also on
10.6.109). A Block or Unblock also sends `{"_type": "cmd", "cmd": "block-sta" | "unblock-sta", "mac": ...}` to
every switch at its next inform. Seen in the lab (two made-up `02:` clients blocked through `cmd/stamgr`, then
unblocked and forgotten): the Block's `setparam` (with a new cfgversion) and command came within seconds; after an
Unblock only the command came within a minute, so the command is the timely signal. disunified found the same on
Network 11.0.99 (NOTICE). What the agent does with them: `docs/cisco.md`, "Multicast and blocked clients".

## Port table: SFP fields

A cage reports `sfp_found`. A port with a module adds `sfp_vendor`, `sfp_part`, `sfp_serial`, `sfp_rev` and
`sfp_compliance` (a string such as `10GBASE-CX1`), and, when the module has diagnostics, `sfp_temperature`,
`sfp_txpower`, `sfp_rxpower` and `sfp_current`. These are the names UniFi's own API shows for a switch port; the
inform captures decoded so far (no module with diagnostics among them) only show `sfp_found`, so the other names
are from the API and unconfirmed in an inform. Top level: `has_temperature`, `general_temperature` (whole degrees C),
`overheating`, `has_fan`, `fan_level`; a switch without a fan or sensor omits them.

## One-off messages

What the agent does with them (`agent/oneoff.py`; `agent/backend.py` hands each `cmd` to the backend's hook, the
backend does the hardware part, `docs/cisco.md`):

- Locate: the inform reports `locating: true` from `set-locate` until `unset-locate` or a restart (the lab
  controller's device record follows: `locating` true after `set-locate`, false after `unset-locate`).
- Reset stats: the UI's per-port and whole-switch Reset Stats (`cmd/devmgr clear-switch-port-counters` with
  `port_idx`, `clear-switch-counters`) reach the device as `{"cmd": "clear-counters", "port": N}` and
  `{"cmd": "clear-all-counters"}`. A `cmd/devmgr` with `clear-counters` itself answers ok and sends nothing. The
  Catalyst backend clears the switch's counters; the simulated backend ignores both.
- Re-enable: `{"cmd": "port-recovery", "port": N}` (the UI posts `port_idx`), only under the conditions in "Port
  alerts" below. The Catalyst backend bounces the port if IOS holds it err-disabled.
- PoE power cycle: `{"cmd": "power-cycle", "port": N}`, only for a port that reports PoE and is powering a device
  (`poe_enable`); any other port, a port with PoE off included, gets `api.err.InvalidTargetPort` (PoE, below).
- Per-port locate: only for a device that claims Etherlighting with per-port locate (`feature_caps` ETHERLIGHTING,
  `switch_caps.etherlight_caps` PORT_LOCATE). With both claimed, a scratch device on 10.6.109 received `cmd/devmgr`
  `set-port-locate` with `port_idx_list: [5]` (also posted to `cmd/devmgr/port-locate`) as
  `{"cmd": "set-port-locate", "ports": [{"0515FF": [5]}]}`, a colour and its ports, and `unset-port-locate` as
  `{"cmd": "unset-port-locate"}` with no port; `set-port-locate` with a single `port_idx` arrived as that unset.
  Without the claims nothing reaches the device. No backend claims Etherlighting (it would offer LED settings that
  do nothing), so per-port locate is not offered.
- Cable test: no UniFi controller we have offers one. Network 10.6.109's device manager has no such command (its
  switch commands, read from the application: `clear-switch-port-counters`, `clear-switch-counters`,
  `clear-all-switch-counters`, `port-recovery`, `power-cycle`, `rps-port-recovery`, `set-port-locate`,
  `unset-port-locate`), its web app has no cable test, and the 11.2.51 application on a UDM Pro has the same
  command names and no cable test either. `cmd/devmgr` with `cable-test` (or `run-cable-test`) and a port answers
ok and sends nothing (checked again on 11.2 in December 2026 against a Catalyst agent's message log; `cmd/swmgr`
answers `api.err.NotFound`).
  disunified lists `cable-test` (TDR) as not applicable for its switches as well.
- Restart: the simulated backend resets its uptime; the Catalyst backend reloads only when allowed.
- Upgrade: ignored by default, so the controller keeps offering the update. A scheduled one (the site's nightly
  auto-upgrade, `mgmt.auto_upgrade`) is worse: 10.6.109 sent `upgrade` again on every inform, showed the device as
  upgrading (state 4), sent it no config, and refused its device commands with `api.err.DeviceOffline`, until
  auto-upgrade was turned off. Keep auto-upgrade off on a controller that runs these agents. With `DEVICE_ACCEPT_UPGRADE=1` the agent
  acts like a device that installed it: no informs for `DEVICE_UPGRADE_SILENCE` seconds (default 90; three missed
  informs show it as disconnected, as during a real upgrade), then an uptime that starts again and the requested
  version. Nothing is downloaded. The version is kept in `state.json` while `DEVICE_VERSION` stays the same.
  Not yet watched against a controller: whether it clears the pending update without anything else.

`cmd/devmgr` answers ok for a command name it does not know, so an ok proves nothing; only the device's message log
does. Commands a switch never receives, or receives only for a capability no backend claims, are listed in
`backend.NOT_OFFERED` with the reason and logged as not supported if one ever arrives: `cable-test`,
`set-port-locate` / `unset-port-locate`, `rps-port-recovery` (redundant power supply port, `hw_caps` RPS),
`speed-test` and `ping-test` (gateway commands, `usg2_caps`), the debug terminal's `build-ssh-session`,
`get-sdp-offer`, `ssh-sdp-answer` and `close-ssh-session` (`fw_caps` UTERM), `show-lcm-tracker` /
`hide-lcm-tracker` (touch screen, `hw_caps` LCM), `set-etherlight-mode`, and `send-crashlog`, `send-trace`,
`send-recovery` (artifact uploads; the agent keeps none). Any other unknown `cmd` is logged the same way.

## PoE

What the controller sends and reads for a PoE port, tried on 10.6.109 with a scratch simulated switch whose
copper ports claimed `poe_caps` 47 (802.3af, at, bt type 3, passive 24 V and passthrough), and with the lab's
simulated switch (`poe_caps` 35):

| Port override `poe_mode` | `system_cfg` |
|---|---|
| `auto` (and no override) | `switch.port.N.poe=auto` |
| `off` | `switch.port.N.poe=shutdown` |
| `pasv24` | `switch.port.N.poe=passive24v`; nothing at all for a port without the `poe_caps` PASV24 bit (4): the API answers ok and the line stays as it was |
| `passthrough` | `switch.port.N.poe=passthrough`; likewise only with the PASSTHROUGH bit (8) |

A port the device reports without PoE (`port_poe: false`, as the SFP+ cages and every Catalyst port) gets no `poe`
line. The controller shows the PoE budget from the inform's `total_max_power` (watts) and the power used from the ports'
`poe_power`. Its device record's port `poe_mode` follows its own setting, not the device's report: a device that
refused `passive24v` (an earlier build) still showed `pasv24` there.

Power cycle: `api.err.InvalidTargetPort` for a port that is not powering a device, a port with PoE off included;
for a powered port the device receives `{"cmd": "power-cycle", "port": N}` on its next inform. The simulated
backend then reports the port with no power and its link down for `DEVICE_POE_CYCLE` seconds, and the controller
showed it powered again once that was over.

The poe_caps bits (unifi-emu's catalog, NOTICE): 1 802.3af, 2 802.3at, 4 passive 24 V, 8 passthrough, 16 fixed
passthrough, 32 802.3bt type 3, 64 802.3bt type 4.

## Backends

`agent/backend.py` is the contract between the agent and a switch: an abstract class with docstrings, which the
simulated switch (`dragoman.Ports`), the Catalyst backend (`cisco.CiscoBackend`) and the base the other backends share
(`polled.PolledBackend`, `docs/backends.md`) subclass. A backend
implements `tick()`, `table()` and `apply(system_cfg)`, and overrides what its hardware can do of the rest:

| Method | What |
|---|---|
| `tick()` | housekeeping between informs (drift checks, retries) |
| `table()` | the port table: link, speed, counters, MAC table, STP state per port (PoE fields are added by the agent) |
| `system()`, `lldp()`, `environment()` | uptime, CPU and memory; LLDP neighbours; temperature, fan and other top-level fields |
| `apply(system_cfg)` | configure the switch; True, False (refused lines) or None (broke off); the cfgversion is reported only after True. A PoE backend applies the `poe` lines with `apply_poe()` |
| `adopted()`, `adopt_guard(login, url)`, `reboot(reply)`, `shell` | a new adoption; refusing one; the controller's Restart (None: nothing to restart, the agent restarts its uptime); the SSH console |
| `features`, `limits`, `capabilities()` | the claims: the inform's capability fields are computed from these alone |
| `optional`, `withhold(names)` | the features an operator may withhold (`DEVICE_FEATURES_OFF`; None: any) and withholding them: not claimed, and the backend leaves the switch's own setting for them alone |
| `command(reply)` | a controller `cmd`, dispatched to `locate(on)`, `power_cycle(port)`, `port_recovery(port)`, `clear_counters(port or None)`, `block_client(mac, on)`; the rest is logged as not supported |
| `blocked_sta(text, apply)` | the controller's blocked clients from every setparam ("Blocked clients"); the default ignores them |
| `poe_ports()`, `poe_budget()`, `poe_status()`, `set_poe_mode(port, mode)` | which ports have PoE and their `poe_caps`, the budget in watts, per-port readings (mode, power on, class, W, V, mA), and setting a mode (`auto`, `off`, `pasv24`, `passthrough`) |

A port not in `poe_ports()` reports `port_poe: false` and `poe_caps: 0`, so the controller offers no PoE controls
and no power cycle for it; `total_max_power` is `poe_budget()` (0 without PoE). Only the RouterOS backend has PoE on a switch, with `ROUTEROS_POE` set (`docs/routeros.md`).
The simulated one has PoE on its copper ports (`DEVICE_POE_PORTS`, `DEVICE_POE_CAPS`, `DEVICE_POE_BUDGET`): made-up
powered devices on half its connected ports, a steady draw each, power given to the lowest port numbers first
while the budget lasts, and a port whose device has no power (PoE off, a power cycle, over budget) reports its
link down.

## Stacking (an experiment with the simulated switch)

`DEVICE_STACK_UNITS=2` to `4` makes the simulated switch report a stack of that many units. No other backend does, and
with the default, 1, the inform is that of an ordinary switch. The format comes from a static reading of UniFi switch
firmware 7.4.119, which shows what a switch can send or accept, not what a controller does with it. "Observed" below
means that reading found it; "assumed" means the agent chose it; "controller test" means the stack test showed it
(`docs/testing.md`, "Stack test").

Seen in that test, on UniFi Network 10.6.109, with a simulated switch of two units and no hardware: the controller
adopted it, made one switch stack of it with both units as members, sent `stack.2.switch.port.P.*` for a changed port
of unit 2, and took `unit_id` in a port override. It did so only when unit 1's `stack_table` MAC was the device's own
`mac`. With another MAC it adopted the device but made no stack, and the setting for unit 2 port 3 arrived as plain
`switch.port.3.*`, without a prefix, and so landed on unit 1: do not rely on per-unit settings until the controller
shows a stack.

One inform covers the whole stack:

| Field | What the agent sends | Basis |
|---|---|---|
| `switch_caps.feature_caps` bit 134217728 | set | bit observed |
| `switch_caps.stack_caps` | 139042888 | value observed and copied; what its bits mean is **not understood** |
| `switch_caps.max_stack_unit` | 4 | value observed |
| where in the inform those two sit | `switch_caps` | assumed |
| `switch_caps.max_aggregate_sessions` | half a unit's ports times the units, at most 32 | observed |
| `stack_unit` | 1, the `unit_id` of the unit that informs | name observed; meaning and value assumed |
| `stack_table` | one row per unit | observed |
| `stack_table[].unit_id` | 1 upwards | name observed; numbering assumed |
| `stack_table[].role` | `controller` (unit 1), `backup` (unit 2), `member` | values observed; which unit gets which assumed |
| `stack_table[].mac` | unit 1: the device's `mac`; units 2 up: made up, locally administered | name observed; unit 1's value controller test (it must equal `mac`), the others assumed |
| `stack_table[].serial`, `.version`, `.total_max_power`, `.poe_power_used` | the unit's own (unit 1's `serial` is the device's); `poe_power_used` left out when 0 | observed as per-unit values |
| `stack_neighbor_table` | empty | name observed; its rows are not known, so none are sent |
| top-level `total_max_power`, `poe_power_used` | the sum over the units | assumed |
| `port_table[].unit_id` | on every row | observed |
| `port_table[].port_idx` | from 1 on each unit | assumed (inferred from the firmware) |
| `port_table[].is_uplink` | unit 1's last port only | assumed |
| `port_table[].aggregated_by` | the master's `port_idx`, without its unit | assumed |

The firmware also has a per-unit `psu_table` and marks stack ports `is_stack_link`. The agent sends neither: the rows of
the first are not known, and no port of the simulated switch is a stack link.

What it takes from the controller:

| Input | What the agent does | Basis |
|---|---|---|
| `system_cfg` `stack.N.<key>` | unit N's `<key>`; its port and stacking settings are logged, PoE and aggregation applied | prefix observed; `stack.2.switch.port.P.*` controller test |
| `system_cfg` keys without `stack.` | unit 1's, overridden by `stack.1.` | assumed |
| `cmd` with `unit_id` | the port of that unit; a unit or port the stack lacks is ignored | `unit_id` observed for `power-cycle`; assumed for other port commands |
| `cmd` without `unit_id` | the simulated switch takes it as unit 1's | assumed |
| restart, locate | the whole stack, whatever `unit_id` says | observed default `all`; a single unit is not imitated |

### What a stack of 48-port units is sent (controller test)

Seen on UniFi Network 10.6.109 with two simulated units claiming to be a USW Enterprise Campus 48S PoE (`USWF006`),
52 ports each (48 copper, 4 SFP+), and no hardware (`docs/testing.md`, "Stack settings"). One run; "not tested" means
just that.

- **Forming the stack.** The controller formed it with 52 ports a unit, although the model has 54 and an out-of-band
  port. From adoption until the stack had settled one config arrived. It already held `stack.status=enabled`, and no
  `switch.` line without a `stack.N.` prefix.
- **Aggregation across units** is the switch stack's own setting, not a port override:

      PUT /v2/api/site/default/stacking/<stack id>
      {"_id": "<stack id>", "lag_groups": [{"lag_idx": 1, "unit_lags": [
          {"unit_index": 1, "ports": [5]}, {"unit_index": 2, "ports": [5]}]}]}

  The controller keeps `lag_groups` on the stack object, and each unit is sent the same `lag` number:

      stack.1.switch.port.5.opmode=aggregate
      stack.1.switch.port.5.lag=1
      stack.2.switch.port.5.opmode=aggregate
      stack.2.switch.port.5.lag=1

  `"lag_groups": []` removes it (`opmode=switch`, no `lag` line).
- **Aggregation within one unit** takes either call. A `lag_groups` entry with one `unit_lags` item (unit 2, ports 13
  and 14) and a port override (`{"unit_id": 2, "port_idx": 7, "op_mode": "aggregate", "aggregate_members": [7, 8]}`,
  stored with `lag_idx` 1) both give `stack.2.switch.port.P.opmode=aggregate` and `.lag=1` on each member.
- **The `lag` number does not identify a group.** The controller numbered two override groups on different units 1
  and 2. It took a `lag_groups` entry's `lag_idx` as sent, and did not compare it with the override groups. With an
  override group (ports 7 and 8 of unit 2, `lag_idx` 1) and a `lag_groups` entry across the units with `lag_idx` 1,
  made in either order, both were accepted and the units were sent one number for the two groups:

      stack.1.switch.port.5.lag=1
      stack.2.switch.port.5.lag=1
      stack.2.switch.port.7.lag=1
      stack.2.switch.port.8.lag=1

  With `lag_idx` 2 on the entry, ports 5 got `lag=2`. Two `lag_groups` entries with `lag_idx` 1 and 2 kept those
  numbers, whether both spanned the units or each lay within one. Two entries with the same `lag_idx` were not tried.
- **Telling two groups with one number apart.** Nothing in `system_cfg` does: ports 5, 7 and 8 of unit 2 carry the
  same aggregation lines. The controller's API does: `port_overrides` holds the override group (`unit_id`, `port_idx`,
  `aggregate_members`, `lag_idx`) and the switch stack's `lag_groups` the units and ports of the other. The device
  record's `link_aggregation_groups` lists entries by `unit_id` and `lag_idx`, with `type` `lag` for an override group
  and `stacking` for a `lag_groups` entry, but while both kinds were set it listed the override group only. The
  simulated switch, which groups by number alone, reported port 5 of unit 1 as the first of a group of 4.
- **Settings of a group** reach the units as VLAN lines (`pvid` and `switch.vlan.<index>.port.P.mode`) on every member
  port. Native and tagged networks in the override that makes a group (ports 7 and 8 of unit 2) gave them to both
  ports. For a `lag_groups` entry (port 5 of each unit) they are a port override: on unit 1's port 5 it gave the lines
  to port 5 of both units; on unit 2's port 5 alone it gave none to either; on both it did the same as on unit 1's.
  Groups with more than one port on a unit of an entry across units, or with other port numbers on unit 1, were not
  tried.
- **A port without a `poe=` line.** In those two groups the second port of unit 2 (8 and 14) lost its `poe=auto`
  line, and so did a mirror's destination port. The ports of the group across units kept theirs.
- **Mirroring** is a port override with `op_mode` `mirror` and `mirror_port_idx`:

      stack.2.switch.port.10.opmode=mirror
      stack.2.switch.port.10.mirror_port=9

  The source has no unit. A unit 2 destination with a unit 1 port as the intended source, plus a made-up
  `mirror_unit_id`, was accepted, but the field was not stored and the line was a bare `mirror_port=15` under
  `stack.2.`. No way to mirror across units was found.
- **VLAN indexes** were the same on both units (1 → VLAN 1, 2 → 30, 3 → 40, 4 → 50) with different networks allowed on
  their ports: each unit lists every network, and only `stack.N.switch.vlan.<index>.port.P.mode` differs. That they
  always match is not proven, so match VLANs by id.
- **Port overrides** are told apart by `unit_id` and `port_idx`: port 3 of unit 1 and port 3 of unit 2 are both kept.
  An entry without `unit_id` was accepted and stored without one, but changed no `system_cfg` line on either unit,
  whether or not the units' own entries for that port existed. The model has an out-of-band port that the simulated
  switch does not claim, so the first write was refused (`api.err.OobPortNotSupported`) until sent with
  `"oob_port_config": []`.
- **Power-cycle.** `POST /api/s/default/cmd/devmgr` with `{"cmd": "power-cycle", "mac": ..., "port_idx": 7,
  "unit_id": 2}` reaches the device as `{"_type": "cmd", "cmd": "power-cycle", "port": 7, "unit_id": 2, ...}`.

## Device SSH

A real device takes the factory login `ubnt` / `ubnt` until it is adopted. The site's device credentials then
arrive in `system_cfg` and replace it:

    users.status=enabled
    users.1.name=<site user>
    users.1.password=$6$...        (SHA-512 crypt)
    users.1.status=enabled
    users.2.name=nobody
    users.2.password=x
    users.2.shell=/bin/false
    sshd.auth.passwd=enabled

The agent does the same (`agent/devauth.py`): once a `system_cfg` with a `users.` section has arrived, only its
enabled accounts with a real crypt hash and a login shell are accepted (the hash is verified with passlib), and
`sshd.auth.passwd=disabled` refuses passwords. `setdefault` brings the factory login back. A `system_cfg` with no
`users.` lines leaves the factory login in place.

Commands are parsed for `set-adopt` / `set-inform` and answered with exit 0; their URL is taken only if it passes
the checks under "Lifecycle" (the key is taken either way, if it is 32 hex digits). An adopted device takes them
only from a login with the site's credentials: the factory login, which stays valid until a `system_cfg` with a
`users.` section arrives, cannot move it to another controller or key (a controller that forgot the device without
telling it gets it back as described under "Lifecycle"). Commands over 4096 characters are refused;
a refused password is answered after 2 s and a client has 30 s to log in. Every backend that can change its switch also refuses an
adoption made with the factory login while it applies (`CISCO_APPLY=1` and so on; exit 1, logged), since before adoption, or after a Forget, that
login is public and whoever adopts the agent would run the switch. It lets one through only when the first push is
held and the new inform URL reaches the controller in `INFORM_URL` (`docs/seed.md`); otherwise adopt with applying
paused, then turn it on. With `DEVICE_CONSOLE=1`, an interactive session (an admin's `ssh`) gets the backend's
console, and only after a login with the site's credentials; the factory login gets a one-line refusal. It is off
by default: the controller's debug console does not use SSH (the UI's terminal is a WebRTC session the controller
asks the device to build, `cmd build-ssh-session`), the agent does not offer that, and it does not claim the
terminal (`fw_caps` UTERM). The simulated backend has no console.

## Capabilities

The inform's `fw_caps`, `hw_caps`, `fw2_caps`, `fw3_caps`, `sys_error_caps` and `switch_caps` (`feature_caps`,
`feature_caps2`, `stp_caps`, `storm_control_caps`, `vlan_caps`, `igmp_snoop_caps` and the limits
`max_aggregate_sessions`, `max_mirror_sessions`, `max_vlan_count`, `max_l3_intf`, `max_static_routes`,
`max_custom_ip_acls`, `max_custom_mac_acls`, `max_qos_profiles`, `max_class_maps`) are computed by
`agent/capabilities.py` from the backend's `features`: only what it honours, a limit only with its feature
(`capabilities.LIMITS`). Bit names are unifi-emu's (NOTICE). Before this the agent sent the
values of a real USW-Pro-24-PoE (`feature_caps` 79211519, `fw_caps` 2806578725, `hw_caps` 24, ...), which claim a
touch screen, a redundant power port, 802.1X, LLDP-MED, loop protection, SNMP, firmware updates, remote syslog and
the debug terminal.

Checked on the lab controller (Network 10.6.109) with scratch agents (a simulated switch and one on the 3850-12XS):

- **The claims are stored and used without `udapi_version`.** A pending device has no caps in its record; once
  adopted the record holds exactly what the inform claims, and a later inform with other claims replaces them. Sending
  `udapi_version` + `udapi_caps` changed nothing, and `udapi_caps` alone (without `udapi_version`) did not drop the
  claims, unlike unifi-emu's notes. The agent sends neither: it runs no UDAPI config plane.
- **The controller writes `system_cfg` for the claims.** Compared with the old claims, the honest ones dropped
  `lcm.*` (touch screen), `rps.*` (power port), `switch.dot1x.status`, every port's `keepalive` (loop protection),
  `link_debounce`, `lldpmed.*`, `switch.trusted_port.status`, `switch.qos.status`, `switch.poe.delay.msec`, and the
  remote `syslog.*`, `netconsole.*` and `pathmon.*` blocks. With fewer claims on the same device: no `stp.edge`
  without `stp_caps` AUTO_EDGE, no `isolation` line although the override asked for it without PORT_ISOLATION, no
  `port-security` lines without PORT_SECURITY, storm control sent as `type=rate` (a percentage set in the override
  ignored) without `storm_control_caps` IN_PERCENTAGE, an aggregation refused by the API
  (`api.err.TooManyAggregate`, `max_aggregate: 0`) without LACP, and IGMP fast leave, the querier's address and
  multicast router ports withheld without IGMP_SNOOPING_ADVANCED ("Multicast", above).
- `vlan_caps` 6 (access and tagging, no VLAN QoS) is what a real USW Flex 2.5G claims; the controller assumes 7 for a
  device that sends none.
- A firmware update is still offered (`upgradable: true`) without `fw_caps` FWUPDATE.

What the other backends claim is `features` in each one's class, and their docs say what stands behind it. The Catalyst
backend claims `fw_caps` 1025 (SSH with SHA-512 passwords: the site's device login, `devauth.py`),
`feature_caps` 68690943 (L3 routing, STP, 802.1X, storm control, isolation, port security, LACP, jumbo frames,
DHCP snooping, IGMP snooping, advanced IGMP snooping, LLDP-MED, egress rate limit, keepalive loop protection),
`stp_caps` 3 (BPDU guard, auto edge), `storm_control_caps` 1, `vlan_caps` 6, `sys_error_caps` 2 (its `overheating`
comes from the switch's sensors), one mirror session, channels up to half its mapped ports, 64 routed networks and
256 routes (`max_l3_intf`, `max_static_routes`, what a USW Pro Aggregation claims) and 64 IPv4 ACL rules
(`max_custom_ip_acls`). Partly honoured, noted in `docs/cisco.md`: unknown-unicast storm control is logged, port
security with no MAC leaves the port open, advanced IGMP snooping's flood-unknown-multicast is logged, a voice VLAN
is advertised only on a port that tags nothing else, and LLDP-MED topology notification (SNMP) is logged. Not
claimed and not honoured: MAC ACL rules, QoS profiles, OSPF, BGP, routed ports, VRRP, FEC, flooding known multicast
protocols, per-port STP cost, SNMP, syslog, the touch screen and power port. The simulated switch claims the
Catalyst's set without `overheating` (its temperature is made up), or `DEVICE_FEATURES` (a comma list of
`capabilities.FEATURES` names; `acl-mac` and `qos-profile` exist for captures like the ones below).

## Layer 3, ACL rules and QoS

Captured on the lab controller (Network 10.6.109) with a scratch simulated switch presented as a USW Pro Max 24 PoE,
adopted over inform, that claimed `feature_caps` L3_ROUTING (1) with `max_l3_intf` 64 and `max_static_routes` 256,
`max_custom_ip_acls` and `max_custom_mac_acls` 64, and PROAV_QOS (8388608) with `max_qos_profiles` 8 and
`max_class_maps` 64. Every setting was made through the controller's API with the bodies below and removed again;
the pushes are `tests/fixtures/system_cfg_l3_*.txt` (switch lines only, the transit's subnet rewritten).

**Claims.** With L3 routing claimed, every push carries `switch.routing_enabled=false` and a `# switch ACL` header
even while nothing is routed or ruled. The controller stores only the switch_caps keys it knows:
`max_qos_polies_per_profile` and `max_custom_qos_polies` (names in its code) were dropped, and a QoS profile was
refused (`api.err.MaxQosPoliciesExceeded`, `max_qos_polies: 0`) until the device claimed `max_class_maps`.

**Inter-VLAN routing on the switch** (`rest/networkconf`: a `corporate` network with `gateway_type: switch`,
`gateway_device: <mac>`, `vlan`, `ip_subnet`). The controller then made a network of its own, "Inter-VLAN routing"
(VLAN 4040, `10.255.253.1/24`, routed by the gateway), and pushed:

    switch.routing_enabled=true
    switch.routing_interface.1.{id=1,name=Inter-VLAN routing,vlan=4040,opmode=manual,ip=<.2>,mask,default_route=<.1>}
    switch.routing_interface.2.{id=2,name=<network>,type=vlan,opmode=manual,ip=<gateway>,mask,default_route,purpose=corporate,vlan}
    switch.routing_interface.1.route.1.{prefix=0.0.0.0,mask=0.0.0.0,gateway=<.1>}      (the switch's default route)
    switch.routing_interface.guest_network=false
    switch.netconf.public.N.{id,ip,mask}

and both VLANs in `switch.vlan.*` with the default membership (`tagged`: every port of the default profile carries
them). The transit has no `type`. `switch.netconf.public.*` (the routed network's address, and a mask alone) is not
used by the agent. The network's DHCP settings: `dhcpd_enabled` with `dhcpd_start`/`dhcpd_stop`/`dhcpd_leasetime`/
`dhcpd_dns_1` gives `opmode=dhcp_server`, `dhcp_server.{ipstart,ipend,gateway,leasetime,dns.1}` and
`switch.dhcp_server=true`; `dhcp_relay_enabled` with `dhcp_relay_servers` gives `opmode=dhcp_relay`,
`dhcp_relay.K.{id,ip}` and `switch.dhcp_relay=true`; `purpose: guest` (Isolate Network) gives `purpose=guest` and
`guest_network=true`. Deleting the network removed the transit too and left `switch.routing_enabled=false` alone.

**Switch static routes** (`rest/routing`: `type: static-route`, `gateway_type: switch`, `gateway_device: <mac>`,
`static-route_type` `nexthop-route` / `blackhole` / `interface-route`, `static-route_network`,
`static-route_nexthop` or `static-route_interface: <networkconf id>`) arrive filed under the routed network:
`switch.routing_interface.2.route.K.{id,name,prefix,mask}` plus `gateway=<ip>`, or `gateway=Null0` and
`interface=0`, or `interface=<routing_interface id>` alone. `static-route_distance` is not pushed.

**ACL rules** (v2 `acl-rules`: `type` `IPV4` or `MAC`, `action` `ALLOW` / `BLOCK`, `specific_enforcers: [<mac>]`,
`ip_acl_protocol` `ALL` / `TCP` / `UDP` / `TCP_AND_UDP`, `traffic_source` / `traffic_destination` as `{type:
IP_OR_SUBNET, ips_or_subnets, ports}` or `{type: NETWORK, network_ids, ports}` (empty lists = any), a MAC rule
`mac_acl_network_id` and `{type: CLIENT_MAC, specific_mac_addresses, mac_mask}`; removal `acl-rules/batch-delete`
with the ids) arrive as disunified recorded them (NOTICE), MAC groups then IPv4 groups, each numbered from 1:

    switch.acl.ip.N.{name=<rule>-<k>,action=permit|deny,type=ip|tcp|udp,src.ip,dst.ip}   any, or a CIDR
    switch.acl.ip.N.{src,dst}.port=<n> or .port_range=1-65535 (a tcp/udp side without a port)
    switch.acl.mac.N.{name,action,vlan=<VLAN id>,src.mac,src.mask,dst.mac=any,dst.mask=00:00:00:00:00:00}

A rule expands to one group per protocol, address and port: TCP/UDP with two sources and two destination ports was
eight groups. A network side is the network's gateway address with its prefix length (`198.18.13.1/24`), a single
address a /32. The Default network's VLAN is `vlan=1`. `ICMP` is not a protocol the API takes.

**QoS profiles** (port override `qos_profile: {qos_profile_mode, qos_policies: [{qos_matching: {dscp_code |
cos_code | ip_precedence_code, protocol, src_port, dst_port}, qos_marking: {dscp_code | cos_code |
ip_precedence_code, queue}}]}`; every policy needs a queue, `api.err.MissingQoSQueueDefinition` otherwise; modes
`custom`, `unifi_play`, `aes67_audio`, `crestron_audio_video`, `dante_audio`, `ndi_aes67_audio`, ...):

    switch.qos.status=true
    switch.qos.<id>.{id,mode}                     custom profiles from 65 up, presets below (dante_audio = 1)
    switch.qos.<id>.policy.K.match.{dscp|cos|precedence,protocol=<IP protocol number>,srcl4port,dstl4port}
    switch.qos.<id>.policy.K.mark.{dscp|cos|precedence,queue}
    switch.port.N.qos=<id>                        ports with the same profile share one id

The `dante_audio` preset is twelve policies that only choose a queue (DSCP 56 to queue 7, 46 to 6, UDP 5353 and
8700-8708 to 4).

## Port alerts

What the port table reports about trouble, and what the lab controller (10.6.109) does with it:

- `anomalies`: what the switch itself detected (1 broadcast, 2 multicast, 4 unknown-unicast storm, 32 DHCP rate,
  64 rogue DHCP, 128 802.1X failure, 256 MAC locking, 512 loop protection, 1024 DoS, 2048 PHY, 4096 PoE; disunified's
  reading of the controller, NOTICE). Each bit raises its alert, so a bit is set only for a detection the backend
  really makes; the simulated switch always sends 0. The controller keeps its own `custom_anomalies` (computed,
  not sent).
- `error_disabled` + `error_disabled_reason`: 2 raised `BPDU_GUARD_TRIGGERED` ("Loop Protection Disabled a Port",
  `custom_anomalies` 2048), 1 raised `NETWORK_LOOP_DETECTED_BY_KEEPALIVE` ("Loop Protection Triggered", 512), and
  `error_disabled` with no reason raised the loop-protection alert too, so it is never sent without one. The alert
  went to `STALED` once the port stopped reporting `error_disabled`. Network 11.2.51 the same: reason 2 gave
  `custom_anomalies` 2048 and a HIGH `BPDU_GUARD_TRIGGERED` system-log alert ("UniFi disabled ... because it detected
  a network loop"), STALED once the port stopped reporting it.
- Re-enable: the UI's action on those alerts is `cmd/devmgr port-recovery` with `port_idx`. The controller answers
  `api.err.NotSupported` unless the device claims `KEEPALIVE_LOOP_PROTECTION` in `feature_caps` (the Catalyst
  backend does), and
  `api.err.InvalidTargetPort` for a port without `error_disabled`; otherwise the device receives
  `{"cmd": "port-recovery", "port": N}`. Network 11.2.51 the same (NotSupported without the loop-protection claim;
  with it, the command reached the device on its next inform).
- `satisfaction`, `satisfaction_reason`: 100, less 10 (bit 1) once the port has dropped packets, less 15 (bit 2)
  once it has counted errors, for every port, up or down. disunified's rule; confirmed on a USW-Pro-24-PoE (8.0.8) on
  Network 11.2.51: 9 down ports 100/0, a down port with drops 90/1, up ports 100/0, 90/1 (drops) and 75/3 (drops
  and errors). The agent used to send 0 for a down port.
