# Contributing

Bug reports, hardware reports, fixes and pull requests for any other switch are all welcome. The Juniper and
SNMP backends have run on virtual switches only, the MikroTik RouterOS and Horaco ones have only read a real one, and the Brocade and
Ruckus ICX, SwOS Lite and TP-Link Easy Smart ones have run on one switch each: they are starting points for somebody with
the hardware to finish.
This page is what a change needs to be merged.

## Setting up

Python 3.13, from the repository root:

    python3 -m venv .venv && . .venv/bin/activate
    pip install -r requirements-dev.txt
    python -W ignore -m unittest discover -s tests -t .
    python tools/env-table.py --check
    pip-audit -r agent/requirements.txt --require-hashes --no-deps --disable-pip
    pip-audit -r requirements-dev.txt

The on-switch agent (`switch/`, `docs/switch.md`) needs Go 1.27, from `switch/`:

    gofmt -l . && go vet ./... && go test ./...
    ./build.sh dist     # the release binaries: MIPS and ARM

That is what CI runs (the pip-audit steps check the pinned Python packages against published advisories), and it
needs no switch and no controller (`docs/testing.md`). To try the agent against a controller, use a throwaway one in Docker
(`docs/testing.md`, "Lab controller"), never the one that runs your network.

## What a change needs

- **Tests.** Translators are pure functions from `system_cfg` to the switch's commands; test them with fixtures,
  not hardware. A change to the inform loop or adoption needs a replay test (`tests/replay.py`).
- **The docs, in the same change.** The docs describe what is true now: edit the paragraph that is wrong, don't
  add a note below it. A new setting goes in `agent/settings.py` and then `python tools/env-table.py` regenerates
  the table in `docs/deploy.md`.
- **What you ran it on.** For anything that touches a switch or a controller, the pull request says which switch
  and firmware, which controller and version, and what you saw. The backend's doc records it the same way. If you
  could not test something on hardware, say so: it can still be merged, marked as not proven.
- **The README's tables.** A new backend gets a row in "Does it work with my switch?", and one that changes the switch a
  column in "Features". `tests/test_readme.py` compares both with the code.
- **Honest claims.** A backend claims a feature to the controller (`features` in its class) only when the switch
  really does it, including undoing it when the setting goes back to default. Claiming something so that a
  control appears in the UI, when it does nothing on the switch, will not be merged.

Commit subjects follow Conventional Commits, `type(scope): summary`, as the history does: types `feat`, `fix`,
`docs`, `test`; scopes such as `agent`, `cisco`, `openwrt`, `switch`, `image`, `tests`.

## Fixtures and captures

Nothing from your own network goes in the repository. Before you commit a fixture:

- Controller replies and `system_cfg` files: run `tools/sanitize-replies.py`. It maps MACs to `02:00:00:00:00:NN`,
  addresses to `192.0.2.N`, ids to zero-based ones, and replaces secrets, names and the time zone.
- Switch output (running configs, RESTCONF answers): replace addresses, MACs, serial numbers, host names and
  descriptions by hand, using documentation ranges (`192.0.2.0/24`, `198.51.100.0/24`, `203.0.113.0/24`,
  `198.18.0.0/15`) and locally administered MACs.
- Inform traffic: `tools/decode-pcap.py` removes keys and passwords, but not addresses or names.

The tools miss fields they do not know, so read every file before you commit it. Also don't commit firmware,
controller code or anything else copied from Ubiquiti. Field names and how the controller behaves are fine:
they are what the protocol docs record.

## Where things are

| Path | What |
|---|---|
| `agent/` | The container's agent and its image (`Dockerfile`, `requirements.txt`, `healthcheck.py`): `settings.py` (every setting, checked at start), `inform.py` (packet format), `sshd.py` and `devauth.py` (adoption, device SSH), `dragoman.py` (main loop, simulated backend), `backend.py` (what a backend implements: the abstract class every backend subclasses, controller command dispatch, PoE hooks; `docs/protocol.md`, "Backends"), `capabilities.py` (the capability bits claimed for what a backend honours), `lifecycle.py` (cfgversion after apply, authkey gate, missed Forget, URL checks), `mactimes.py` (MAC learn times), `rates.py` (port byte rates), `oneoff.py` (locate, restart, upgrade), `seed.py` and `controller_api.py` (first push after adoption, seeding the controller: `docs/seed.md`), `cisco.py` (Catalyst backend) with its feature modules `cisco_*.py` (`docs/cisco.md`), `routeros.py` (MikroTik, `docs/routeros.md`), `swos.py` (MikroTik SwOS Lite, `docs/swos.md`), `tplink.py` (TP-Link Easy Smart, `docs/tplink.md`), `horaco.py` and `horaco_more.py` (Horaco, `docs/horaco.md`), `junos.py` (Juniper, `docs/junos.md`), `fastiron.py` (Brocade and Ruckus ICX, `docs/fastiron.md`) and `snmp.py` (read-only, `docs/snmp.md`) on `polled.py` and `portcfg.py` (the base all but the Catalyst share: `docs/backends.md`), `clishell.py` and `cliwrite.py` (reading and changing a switch over its command line), `openwrt_*.py` (the OpenWrt translators, not yet a backend: `docs/openwrt.md`), `blocklist.py` (the controller's blocked clients), `pin.py` (the switch's certificate and host key, pinned on first use), `webread.py` (size limit and no redirects for the APIs it asks), `redact.py` |
| `switch/` | The on-switch agent for OpenWrt, in Go (`docs/switch.md`): its translators (a port of `agent/openwrt_*.py`), the inform loop on unifi-emu's `inform.Session`, and `openwrt/` with the init script and an example settings file |
| `cisco/` | Bootstrapping a Catalyst over its console: `base-config.txt`, `console.py`, `setup-switch.sh` |
| `tools/` | `decode-pcap.py` (decode captured inform traffic, secrets removed), `lab-tests.py` and `lab-shots.js` (tests against a lab controller), `sanitize-replies.py` (scrub recorded controller replies into fixtures), `env-table.py` (the settings table in `docs/deploy.md`) |
| `tests/` | unit tests, the replay harness `replay.py` with recorded controller sequences in `fixtures/replay/` (`docs/testing.md`) |
| `docs/` | `deploy.md`, `protocol.md`, `cisco.md`, `routeros.md`, `swos.md`, `tplink.md`, `horaco.md`, `junos.md`, `fastiron.md`, `snmp.md`, `openwrt.md`, `switch.md`, `seed.md`, `testing.md`, `backends.md` (adding a backend) |
| `examples/` | `one-switch.yaml` (the README's quick start), `compose.yaml` (two Catalysts) with their settings files, and a settings file for each other backend |
| `.github/workflows/ci.yml` | unit tests, the image (amd64, arm64) and the on-switch agent's tests and builds (MIPS, ARM) on every push; a `v*.*.*` tag publishes the image and attaches the on-switch binaries to the release |
| `NOTICE` | material taken from other projects, with their licences |
| `CONTRIBUTING.md`, `SECURITY.md` | how to contribute; how to report a vulnerability |

## Adding a backend

`docs/backends.md` is the checklist. The agent around the backend (inform, adoption, capability claims) stays the
same, so a backend is mostly translators plus a way to read the switch's state. **Any other switch is welcome** (Aruba,
Arista, Zyxel, Dell and so on). A backend may start on a virtual switch, or read-only, as long as its doc says so
at the top. These exist and need somebody with the hardware:

- **MikroTik RouterOS 7** exists, and has made changes on a virtual MikroTik only (`docs/routeros.md`): reports from real
  switches, trying its PoE (`ROUTEROS_POE`), and isolation and storm control, are what it needs next.
- **MikroTik SwOS Lite** (`docs/swos.md`) and **TP-Link Easy Smart** (`docs/tplink.md`) have each run on one switch: reports from
  other models are what they need next.
- **Horaco** and the same switches under other brands (`docs/horaco.md`): showing has run on one HC-SWTGW218AS, changing on the
  vendors' firmware in an emulator only. A dry run on a physical one comes first, then writing on a port that does not matter, and
  reports from other models. PoE is missing.
- **Juniper EX and QFX** has run on a virtual Juniper only (`docs/junos.md`): a report of what it reads from a physical switch
  comes first.
- **Brocade and Ruckus ICX** (`docs/fastiron.md`): showing has run on one ICX7250, changing on a simulated switch only. A report of a
  change on a real one, on a port that does not matter, comes first, then link aggregation and port speeds.
- **Ubiquiti EdgeSwitch** (`docs/edgeswitch.md`): one ES-16-XG has been shown and had its VLANs set. Reports of the other changes, on a
  port that does not matter, come first, then reports from other models, then PoE.
- **TP-Link Omada and Netgear** are shown read-only over SNMP (`docs/snmp.md`). Setting VLANs on them needs somebody with
  the switch, to see what each model accepts and what undoes a change that cuts the agent off.
- **OpenWrt switches** (`docs/switch.md`): the on-switch agent reads the ports and features of any switch with a DSA driver,
  and has run on one Realtek RTL9302D only. The output of `dragoman-switch -probe` from any other is the first thing it
  needs; then what each feature really does there. The container's OpenWrt translators (`docs/openwrt.md`) are not in use.

Open an issue before you start a large one, so two people don't build the same thing.

## Code written with AI

This repository was written by Claude (see the README), so AI-assisted contributions are fine. They meet the
same bar as any other: you have read the change, you have run it, and the pull request describes in your own
words what you checked. Say that a tool wrote it. A change nobody has run against a switch, real or
virtual, will be sent back, whoever or whatever wrote it. Say which of the two it was.

## Reporting a bug

Include the controller version and whether it is self-hosted or a UniFi OS console, the backend, the switch model
and firmware, the `DEVICE_MODEL` it poses as, and the agent's log around the problem. The agent removes secrets from
its message log, but its other output holds your addresses and MACs: scrub what you paste.

Security problems go through `SECURITY.md`, not an issue.
