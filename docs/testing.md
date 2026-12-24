# Testing

## Unit tests

    python3 -m unittest discover -s tests -t .      # from the repository root, with requirements-dev.txt

No switch or controller needed: the translators are pure functions, IOS and the agent's SSH side run against fake
servers on 127.0.0.1, and fixtures hold captured configs and RESTCONF answers.

`tests/test_settings.py` keeps the settings honest: every variable the code reads is in `agent/settings.py`, the
table in `docs/deploy.md` is the one `tools/env-table.py` generates, every setting a doc names exists, and the
example settings in `examples/` pass the check.

## The image

CI (`.github/workflows/ci.yml`) builds the amd64 image, runs it once with a wrong setting (it must exit 78 and name
it), imports every module in it, checks it runs as uid 1000 and scans its operating-system packages with trivy (a
HIGH or CRITICAL advisory that has a fix fails the job), then builds amd64 and arm64 together. The Python packages are
checked with pip-audit in the test job. Both also run weekly. By hand:

    docker build -t dragoman:test agent/
    docker run --rm --read-only -e DEVICE_BACKEND=cisco -e CISCO_APPLY=yes dragoman:test; echo $?
    docker volume create t && docker run -d --name t --read-only --cap-drop ALL --network none -v t:/state \
        -e DEVICE_SSH_PORT=2222 dragoman:test
    docker inspect -f '{{.State.Health.Status}}' t     # healthy after the first check (30 s), with no controller

Checked that way on Docker 26.1 (amd64): 141 MB; the wrong settings each named on one line, exit 78; a read-only
root with no volume refused (`STATE_DIR` not writable); with a volume, read-only and no capabilities, healthy with
no controller reachable, and stopped in 0.3 s with exit 0. arm64 is built only by CI.

## Replay tests

`tests/replay.py` runs the agent's real inform loop (`dragoman.main()`, unchanged) against recorded controller
replies: a fake controller answers each inform from a sequence in `tests/fixtures/replay/`, decrypts every inform
with the key a controller would expect at that point (default, then the set-adopt key, then default again after a
setdefault), and a recording simulated switch stands in for the backend. The format is in the module docstring.
Sequences, recorded from the lab controller (Network 10.6.109):

| Sequence | What it checks |
|---|---|
| `adoption.jsonl` | pending informs on the default key, SSH set-adopt, the first `setparam` and the next config: the key switch, each config applied once, the cfgversion reported after it, the site login replacing the factory one |
| `config-change.jsonl` | an adopted agent restarting (saved config applied at start), a port name change, locate on and off |
| `forget.jsonl` | `setdefault`: back to the default key, cfgversion `?` and the factory login |

The agent logs every non-noop reply (`messages.jsonl`, secrets redacted) and each `system_cfg` (`cfg/`) in its
state directory; `tools/sanitize-replies.py` scrubs those into fixtures (MACs, addresses, ids, secrets, names). The
404 and noop answers are not logged, so the sequences use their documented forms, and the set-adopt key is made up
(the agent never logs it). Read a scrubbed file before committing it.

## Lab controller

A throwaway UniFi Network controller (the self-hosted `linuxserver/unifi-network-application` image with its
MongoDB) in the same Docker stack as the agents keeps every experiment away from a production controller: informs
and the adoption SSH stay on the stack's own network, and only the controller's web page is published.

`tools/lab-tests.py` (environment in its docstring):

| Command | What it does |
|---|---|
| `models` | adopts the simulated switch as each model in `MODELS` and records what the controller makes of it |
| `actions`, `actions2` | sends each switch setting and command through the controller's API and records what reached the switch (its message log and `system_cfg` diffs) |
| `resilience` | stops the simulated switch for 150 s, then restarts the controller, and records the states |
| `adopt <model>` | leaves the simulated switch adopted as that model |

`tools/lab-shots.js` screenshots the device list, the switch's panel, its port strip and Port Manager.

## Stack test

`tools/lab-stack.py` asks one question: does a controller adopt the simulated two-unit stack (`docs/protocol.md`,
"Stacking"), show both units, and send per-unit port settings back? It needs no lab: the workflow `lab-stack` runs it
on a GitHub-hosted runner with a controller and MongoDB that live only as long as the job.

Start it from the repository's Actions page (`lab-stack`, "Run workflow"), or with
`gh workflow run lab-stack.yml --ref main`. Its one input, `scenario`, is `stack` by default (this test) or
`stack-48` ("Stack settings" below), and it takes no secrets.

It adopts the simulated switch as a USW Enterprise Campus 24S PoE (`USWF004`, sysid 61444: the controller's device
database gives it the stacking capability), first as one unit, the control, then as two. In each run it gives a port
a name, a VLAN and PoE off through the controller's API (port 2 of unit 1; with two units also port 3 of unit 2, the
override carrying `unit_id`). If the controller refuses the settings, they are sent once more with an empty
`oob_port_config`: the model has an out-of-band port that the simulated switch does not claim.

The result is in the run's summary and in its artifact `lab-stack` (`report.md`, the device records and
`system_cfg` before and after, all through `tools/sanitize-replies.py`). The last line is the verdict:

| Verdict | Meaning |
|---|---|
| `works` | adopted, both units stored as a stack, and the changed ports of both came back in `system_cfg` |
| `works in part: …` | adopted; what is listed did not happen |
| `refused: …` | the control worked but the stack was not adopted, with what the controller answered |
| `no verdict: …` | the control failed, so nothing can be said about the stack; the job fails |

A green job means the test ran, not that the stack works.

## Stack settings

`gh workflow run lab-stack.yml --ref main -f scenario=stack-48` (or `tools/lab-stack.py --scenario stack-48`) asks
what the controller sends a stack of 48-port units. It adopts two simulated units as a USW Enterprise Campus 48S PoE
(`USWF006`, sysid 61446), 52 ports each (48 copper, 4 SFP+), or, if no stack forms, 54 (every port the model has).
Against the formed stack it then tries, one at a time: port overrides with and without `unit_id`, different networks
on ports of the two units, aggregation through the stack's `lag_groups` and through a port override, port mirroring
within unit 2 and from unit 1 to unit 2, and a power-cycle of a powered port of unit 2.

It then asks whether two aggregation groups can get one `lag` number, after removing every override left by the steps
before: two override groups at once (one write, then two); an override group beside a `lag_groups` entry across the
units, in both orders; two entries across the units; two entries each within one unit; and a native and a tagged
network on a group's ports. Each case is undone before the next. For these steps `report.md` also gives every
`system_cfg` line about aggregation, the whole switch stack and the aggregation fields of the device records.

There is no control and no verdict. `report.md` has a section per question with each request, the controller's answer,
the stored overrides and switch stack, and the `system_cfg` lines the step added and removed; a refused step does not
stop the others. The artifact also holds every config from adoption until the stack settled and the config after each
step. The job fails only when no stack forms.

## Scratch devices

Lifecycle experiments (adoption, Forget, failed pushes; `docs/protocol.md`, "Lifecycle") ran without touching the
lab's own agents: the branch's `agent/` copied into the simulated switch's container under `/tmp`, started there as
a second process with its own `STATE_DIR`, a made-up `DEVICE_MAC` (`02:…`) and `DEVICE_IP` set to an address nobody
answers on (a documentation address such as `192.0.2.80`). Its SSH server is left off, since port 22 belongs to the
container's agent. Because the reported address is not the one its informs come from, the controller adopts it over
inform, with no SSH step; the scratch device is then forgotten in the controller and the process stopped and
deleted. A small wrapper made `apply()` fail while a flag file existed, to watch a push that does not go through.
The PoE experiments (`docs/protocol.md`, "PoE") ran the same way with `DEVICE_POE_CAPS=47`, so the controller would
offer passive 24 V and passthrough, and the per-port locate one with a wrapper that added the Etherlighting claims
to the inform; neither change is in the agent.
A scratch device with other claims (`DEVICE_FEATURES`, e.g. `igmp-snooping-advanced`, `igmp-flood-known-protocols`)
shows which keys the controller withholds from a device without them (`docs/protocol.md`, "Multicast").

A backend change was proven on the 3850-12XS the same way: the branch's `agent/` copied into the 12XS agent's
container under `/tmp`, a script driving its `CiscoBackend` (render, compare with the running config, push, drift
check) with its own `STATE_DIR`, only the test's ports in `CISCO_PORTS`, and the global lines outside the feature
filtered out of what it renders, so nothing else on the switch changes; the running config compared before and
after.

802.1X was checked end to end the same way: a scratch copy of the agent in the 3850-12XS's container pushed the
rendered RADIUS lines, and a throwaway PAP responder (a few lines of Python on the lab VM, the secret taken from the
controller's config into a 0600 file, stopped and deleted after) answered the switch's `test aaa` requests.

## Which model to present as

Tested on Network 10.6.109 with 24 copper ports reported as 2.5G plus SFP+ cages. Every model adopted and drew
every copper port as 2.5 GbE; the model mostly decides the drawing. All of these label their ports PoE++.

| Model (inform `model`) | Drawing |
|---|---|
| USW Pro Max 24 PoE (`USPM24P`, sysid 60763) | 24 ports in a row, then 2 SFP cages |
| USW Pro XG 24 PoE (`USWPXG24P`, sysid 60740) | the same; the real one has 25G cages |
| USW Pro HD 24 PoE (`USPH24P`, sysid 60786) | its own faceplate with cages stacked two high; with 28 ports reported, two stay empty |

For gigabit Catalysts: USW Pro 24 (`US24PRO2`, sysid 60215) for 24 copper + 2 SFP+, USW Pro Aggregation
(`USAGGPRO`, sysid 60199) for SFP+ switches. Model shortnames, port layouts and system IDs are in the controller's
own device database, `/usr/lib/unifi/dl/uidb/uidb.json`.

## Traps

- On Network 10.6.109, `cmd/system add-default-admin` answers ok and creates nothing, and `set-installed` then
  locks the setup page; an admin can be inserted into MongoDB instead (`admin` with a SHA-512 crypt `x_shadow`,
  plus `privilege` rows on the `super` and `default` sites).
- The linuxserver controller logs its MongoDB URI, password included, in `server.log` at every start, and keeps it
  in `data/system.properties` (escaped colons), which it does not rewrite from the environment.
- asyncssh logs each command in full at INFO, which would print the set-adopt key; the agent sets its logger to
  WARNING.
- Pressing Adopt while the agent restarts fails the SSH step (ADOPT_FAILED); `lab-tests.py` stops the old
  container, waits for the agent's SSH server, then adopts.
- UniFi sends an aggregation as `opmode=aggregate` + `lag=<id>` on each member and a mirror as `opmode=mirror` +
  `mirror_port=<source>` on the destination port (docs/cisco.md, "Aggregation and mirroring").
- Link aggregation needs `aggregate_members` in the port override on 10.6 (`aggregate_num_ports` is refused with
  `InvalidAggregateMember`); jumbo frames are refused per device and set on the site's `global_switch` setting.
- A second agent run from a scratch copy in the same container as a deployed one shares its address and port 22,
  where the controller's SSH adoption would reach the deployed agent, which refuses the factory login, and the
  device ends ADOPT_FAILED (delete it with `cmd/sitemgr delete-device`). Give the scratch agent its own `DEVICE_MAC`,
  `STATE_DIR` and `DEVICE_SSH_PORT`, and a `DEVICE_IP` that is not the container's address: the controller then logs
  "discovered via L3 inform, skip SSH adoption" and adopts it over the inform alone, which needs an `INFORM_URL`
  with the controller's IP address, not its name ("invalid inform_ip <name>" otherwise). Stop the scratch process
  before deleting its device, or it comes straight back.
- The self-hosted controller now advertises UniFi OS Server, which may be the way to test against Network 11.x
  without a console.
