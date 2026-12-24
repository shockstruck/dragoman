"""One-off controller commands on a Catalyst, and the device console (docs/cisco.md, "One-off commands").

  set-locate / unset-locate  hw-module beacon on|off switch N (a config-mode command that is not saved), for each
                             stack member in CISCO_PORTS; a member whose "show beacon all" reads NOT SUPPORTED
                             (the older 3850-24T) is only logged.
  power-cycle on a port      on a port of CISCO_POE_PORTS: `power inline never`, CISCO_POWERCYCLE_PAUSE seconds
                             (default 5), then the line the port had. Never on the uplink or a port whose PoE is off.
                             On any other port nothing is powered: with CISCO_POWERCYCLE_BOUNCE=1 the link is bounced
                             instead (shutdown, the same pause, no shutdown), never on the uplink or a port that is
                             already shut down.
  port-recovery on a port    the UI's Re-enable for a port held by BPDU guard or loop protection: shutdown and
                             no shutdown, only if IOS shows the port err-disabled right then (a working port is
                             never bounced). Run whatever CISCO_APPLY says, like locate: it is an operator's action.
  clear-counters on a port,  clear counters <port> / clear counters, answering IOS's [confirm]. The controller's
  clear-all-counters         Reset Stats (cmd/devmgr clear-switch-port-counters / clear-switch-counters).
  reboot                     reload, only with CISCO_ALLOW_RELOAD=1 (default: logged). The running config is not
                             saved first, and the agent pushes the controller's config again once the switch is back.
  an SSH shell on the agent  the Catalyst's own CLI over SSH, after a banner that says so (sshd.py allows it only
                             to the site's device credentials). IOS ignores window-size changes, so the size the
                             session starts with stays.
"""

import asyncio
import json
import logging
import os
import re
import time

import asyncssh

import cisco_poe
import cisco_portstate
from cisco_dot1x import mask
from cisco_num import ascii_int
from backend import dispatch

log = logging.getLogger("dragoman.cisco")

PROMPT = re.compile(r"[\r\n][\w.\-]+(\([\w\-]+\))?[#>] ?$")
SAVE = re.compile(r"Save\? \[yes/no\]: ?$")
CONFIRM = re.compile(r"\[confirm\] ?$")
BOOT_PATH = "Cisco-IOS-XE-device-hardware-oper:device-hardware-data/device-hardware/device-system-data/boot-time"

BANNER = """\r
*** dragoman ***\r
This UniFi device is a Cisco Catalyst ({host}) run by an agent. What follows is the Catalyst's own CLI,\r
logged in with the agent's account (full privileges).\r
 - The controller does not see changes made here; the agent overwrites a port's settings when they next\r
   change in the controller.\r
 - Nothing is saved unless you run "write memory". "exit" ends the session.\r
\r
"""


def ios_errors(text):
    return [l.strip() for l in text.splitlines() if l.lstrip().startswith("%")]


def members(ports):
    """Stack member numbers that hold mapped ports: TenGigabitEthernet2/0/1 -> 2."""
    return sorted({int(m.group(1)) for p in ports if (m := re.search(r"(\d+)/\d+/\d+$", p))})


def parse_beacon(text):
    """'show beacon all' -> {member: status}: '*2        OFF' -> {2: 'OFF'}; 'NOT SUPPORTED' where there is no LED."""
    return {int(m.group(1)): m.group(2).strip().upper()
            for m in re.finditer(r"(?m)^\s*\*?(\d+)\s+([A-Za-z][A-Za-z ]*?)\s*$", text)}


class IOS:
    """One CLI session to the Catalyst over SSH."""

    def __init__(self, host, user, password, pins, port=22):
        self.host, self.user, self.password, self.port, self.pins = host, user, password, port, pins
        self.buf = ""

    async def __aenter__(self):
        self.conn = await self.pins.ssh(self.host, self.port, username=self.user, password=self.password,
                                        client_keys=None)
        self.proc = await self.conn.create_process(term_type="vt100", term_size=(200, 50))
        await self.expect(PROMPT)
        await self.run("terminal length 0")
        return self

    async def __aexit__(self, *exc):
        self.conn.close()
        try:
            await self.conn.wait_closed()
        except (OSError, asyncssh.Error):
            pass

    def send(self, text):
        self.proc.stdin.write(text)

    async def expect(self, *patterns, timeout=20):
        """Read until the output so far ends in one of the patterns: (index, output). The output is consumed."""
        loop = asyncio.get_running_loop()
        end = loop.time() + timeout
        while True:
            for i, p in enumerate(patterns):
                if p.search(self.buf):
                    out, self.buf = self.buf, ""
                    return i, out
            left = end - loop.time()
            if left <= 0:
                raise TimeoutError(f"no answer from {self.host} (last output {mask(self.buf[-80:])!r})")
            chunk = await asyncio.wait_for(self.proc.stdout.read(4096), left)
            if not chunk:
                raise ConnectionError(f"{self.host} closed the session")
            self.buf += chunk

    async def run(self, line, timeout=20):
        self.send(line + "\n")
        return (await self.expect(PROMPT, timeout=timeout))[1]

    async def config(self, lines):
        out = await self.run("configure terminal")
        for line in lines:
            out += await self.run(line)
        return out + await self.run("end")


class Commands:
    """Hooked into CiscoBackend: command(), reboot(), tick() and console(). command() runs backend.dispatch(),
    which calls the hooks below (locate, power_cycle, port_recovery, clear_counters) and logs the rest."""

    def __init__(self, backend, restore_file=None):
        self.b = backend
        self.allow_reload = os.environ.get("CISCO_ALLOW_RELOAD", "0") == "1"
        self.bounce = os.environ.get("CISCO_POWERCYCLE_BOUNCE", "0") == "1"
        self.pause = float(os.environ.get("CISCO_POWERCYCLE_PAUSE", "5"))
        self.last_cfg = None      # the controller's last system_cfg, set by apply()
        self.reapply_at = None    # after our own reload: when to look for the switch again
        self.reloaded_at = None   # when the agent itself last reloaded the switch
        self.ssh_port = 22        # the tests point this at a fake IOS
        # Ports a PoE power-cycle turned off and has not confirmed on again, {name: the line it had}. Kept on disk
        # from before the power goes off, so a restart in between still restores it.
        self.restore_file = restore_file
        self.restoring = self._load_restoring()
        self.restore_at, self.restore_every, self.restore_pause = 0, 60, 5

    def ios(self):
        return IOS(self.b.host, self.b.user, self.b.password, self.b.pins, self.ssh_port)

    # --- controller messages ------------------------------------------------------------------------
    def command(self, reply):
        dispatch(self, reply)

    def locate(self, on):
        asyncio.run(self._locate(on))

    async def _locate(self, on):
        async with self.ios() as ios:
            status = parse_beacon(await ios.run("show beacon all"))
            lines = []
            for m in members(self.b.ports):
                if status.get(m) in ("ON", "OFF"):
                    lines.append(f"hw-module beacon {'on' if on else 'off'} switch {m}")
                else:
                    log.info("locate: switch %d has no beacon LED (show beacon all: %s)", m,
                             status.get(m, "not listed"))
            if not lines:
                return
            errors = ios_errors(await ios.config(lines))
        for e in errors:
            log.info("IOS: %s", e)
        if not errors:
            log.info("locate: %s beacon %s", self.b.host, "on" if on else "off")

    def power_cycle(self, port):
        n = self._port_no(port)
        if n is None:
            log.info("power-cycle: no port %r in the port map", port)
            return
        ifname = self.b.ports[n - 1]
        if ifname in getattr(self.b, "poe", ()):
            self._cycle_poe(port, n, ifname)
            return
        if not self.bounce:
            log.info("power-cycle port %s (%s): no PoE on this switch; CISCO_POWERCYCLE_BOUNCE=1 bounces the link "
                     "instead", port, ifname)
            return
        row = next((r for r in self.b._rows or [] if r["port_idx"] == n), None)
        if row is None:
            log.info("power-cycle port %s (%s): refused, the port table has not been read yet (uplink unknown)",
                     port, ifname)
            return
        if row["is_uplink"] or n == self.b.uplink:
            log.info("power-cycle port %s (%s): refused, it is the uplink", port, ifname)
            return
        if not row["enable"]:
            log.info("power-cycle port %s (%s): left alone, it is shut down", port, ifname)
            return
        asyncio.run(self._bounce(ifname))

    async def _bounce(self, ifname):
        async with self.ios() as ios:
            errors = ios_errors(await ios.config([f"interface {ifname}", "shutdown"]))
        if errors:
            log.info("power-cycle %s: IOS refused shutdown: %s", ifname, "; ".join(errors))
            return
        log.info("power-cycle %s: link down for %g s", ifname, self.pause)
        await asyncio.sleep(self.pause)
        # The port must not stay down: try "no shutdown" again on a new session if the first one fails.
        for attempt in (1, 2, 3):
            try:
                async with self.ios() as ios:
                    errors = ios_errors(await ios.config([f"interface {ifname}", "no shutdown"]))
                if not errors:
                    log.info("power-cycle %s: link up again", ifname)
                    return
                log.info("power-cycle %s: IOS: %s", ifname, "; ".join(errors))
            except (OSError, asyncssh.Error, TimeoutError) as exc:
                log.info("power-cycle %s: no shutdown failed (%s), attempt %d", ifname, exc, attempt)
            await asyncio.sleep(5)
        log.info("power-cycle %s: PORT LEFT SHUT DOWN; run 'no shutdown' on it by hand", ifname)

    def _cycle_poe(self, port, n, ifname):
        row = next((r for r in self.b._rows or [] if r["port_idx"] == n), None)
        status = self.b.poe_status().get(n)
        why = ("CISCO_APPLY=0: the agent changes nothing on the switch" if not self.b.apply_enabled else
               "power from the last power-cycle is still being restored" if ifname in self.restoring else
               "the port table and PoE state have not been read yet" if row is None or status is None else
               "it is the uplink" if row["is_uplink"] or n == self.b.uplink else
               "PoE is off there" if status["poe_mode"] == "off" else None)
        if why:
            log.info("power-cycle port %s (%s): refused, %s", port, ifname, why)
            return
        asyncio.run(self._cycle(ifname))
        self.b._stp_t = 0   # read the port's power again at the next inform

    async def _cycle(self, ifname):
        try:
            async with self.ios() as ios:
                line = cisco_poe.running_line(await ios.run(f"show running-config interface {ifname}"), ifname)
                if line is None or line == cisco_poe.NEVER:
                    log.info("power-cycle %s: refused, %s", ifname,
                             "its running config could not be read" if line is None else "PoE is off there")
                    return
                self._save_restoring({**self.restoring, ifname: line})   # before the power goes off
                errors = ios_errors(await ios.config([f"interface {ifname}", cisco_poe.NEVER]))
                if errors:
                    log.info("power-cycle %s: IOS: %s", ifname, "; ".join(errors))
        except Exception as exc:
            if ifname not in self.restoring:
                raise   # nothing was turned off
            # IOS may have taken the line before the session dropped: restore either way.
            log.info("power-cycle %s: session failed (%s); restoring the port", ifname, exc)
        log.info("power-cycle %s: power off for %g s", ifname, self.pause)
        await asyncio.sleep(self.pause)
        for attempt in (1, 2, 3):
            if await self._restore(ifname):
                return
            if attempt < 3:
                await asyncio.sleep(self.restore_pause)
        self.restore_at = time.time() + self.restore_every
        log.info("power-cycle %s: PORT MAY BE WITHOUT POWER; tried again every %g s. By hand: '%s' on it", ifname,
                 self.restore_every, self.restoring[ifname])

    async def _restore(self, ifname, check=False):
        """Put the port's line back; True once the port has power again. With `check` (a later retry), a port that
        is no longer at `never` is left as it is."""
        line = self.restoring[ifname]
        try:
            async with self.ios() as ios:
                if check:
                    now = cisco_poe.running_line(await ios.run(f"show running-config interface {ifname}"), ifname)
                    if now is None:
                        log.info("power-cycle %s: its running config could not be read", ifname)
                        return False
                    if now != cisco_poe.NEVER:
                        log.info("power-cycle %s: PoE is on again (%s)", ifname, now)
                        self.restored(ifname)
                        return True
                errors = ios_errors(await ios.config([f"interface {ifname}", line]))
        except Exception as exc:
            log.info("power-cycle %s: restoring '%s' failed (%s)", ifname, line, exc)
            return False
        if errors:
            log.info("power-cycle %s: IOS: %s", ifname, "; ".join(errors))
            return False
        log.info("power-cycle %s: power restored ('%s')", ifname, line)
        self.restored(ifname)
        return True

    def restored(self, ifname):
        """The port needs no restoring any more."""
        self._save_restoring({n: l for n, l in self.restoring.items() if n != ifname})

    def _load_restoring(self):
        if not self.restore_file:
            return {}
        try:
            with open(self.restore_file) as fh:
                saved = json.load(fh)
            # These lines are typed on the switch: nothing but a PoE mode line on a port name.
            return {n: l for n, l in saved.items()
                    if re.fullmatch(r"[A-Za-z]+\d+/\d+/\d+", n) and cisco_poe.MODE_RE.fullmatch(l)}
        except FileNotFoundError:
            return {}
        except (OSError, ValueError, AttributeError, TypeError) as exc:
            log.info("%s unreadable (%s): check by hand that no PoE port was left off", self.restore_file, exc)
            return {}

    def _save_restoring(self, restoring):
        if not self.restore_file:
            self.restoring = restoring
            return
        tmp = self.restore_file + ".tmp"
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w") as fh:
            json.dump(restoring, fh)
        os.replace(tmp, self.restore_file)
        self.restoring = restoring

    def _port_no(self, port):
        """The UniFi port number as an int when it is one in the port map, else None."""
        return ascii_int(port, 1, len(self.b.ports))

    def _ifname(self, cmd, port):
        n = self._port_no(port)
        if n is None:
            log.info("%s: no port %r in the port map", cmd, port)
            return None
        return self.b.ports[n - 1]

    def port_recovery(self, port):
        ifname = self._ifname("port-recovery", port)
        if ifname:
            asyncio.run(self._recover(ifname))
            self.b._stp_t = 0   # read the port's state again at the next inform

    async def _recover(self, ifname):
        async with self.ios() as ios:
            held = cisco_portstate.parse_errdisabled(await ios.run(cisco_portstate.ERRDISABLED))
            if ifname not in held:
                log.info("port-recovery %s: IOS does not hold it err-disabled; nothing done", ifname)
                return
            errors = ios_errors(await ios.config([f"interface {ifname}", "shutdown", "no shutdown"]))
            still = cisco_portstate.parse_errdisabled(await ios.run(cisco_portstate.ERRDISABLED))
        if errors:
            log.info("port-recovery %s: IOS: %s", ifname, "; ".join(errors))
        elif ifname in still:
            log.info("port-recovery %s (%s): shutdown / no shutdown sent, IOS still holds it", ifname, held[ifname])
        else:
            log.info("port-recovery %s: re-enabled (was err-disabled by %s)", ifname, held[ifname])

    def clear_counters(self, port):
        """Zero one port's counters (port given) or every port's."""
        ifname = None
        if port is not None:
            ifname = self._ifname("clear-counters", port)
            if not ifname:
                return
        asyncio.run(self._clear(ifname))

    async def _clear(self, ifname):
        async with self.ios() as ios:
            ios.send(f"clear counters {ifname}\n" if ifname else "clear counters\n")
            i, out = await ios.expect(CONFIRM, PROMPT)
            if i == 0:
                ios.send("\r")
                _, out = await ios.expect(PROMPT)
        errors = ios_errors(out)
        if errors:
            log.info("clear counters %s: IOS: %s", ifname or "(all)", "; ".join(errors))
        else:
            log.info("clear counters: %s zeroed", ifname or "every interface's counters")

    def reboot(self, reply):
        """True when the switch is reloading."""
        if not self.allow_reload:
            log.info("restart (%s) requested: not reloading %s; CISCO_ALLOW_RELOAD=1 allows it",
                     reply.get("reboot_type"), self.b.host)
            return False
        try:
            reloading = asyncio.run(self._reload())
        except (OSError, asyncssh.Error, TimeoutError) as exc:
            log.info("restart: reload failed: %s", exc)
            return False
        if reloading:
            # The switch comes back on its startup config: once it answers, the controller's config is compared with
            # that and the difference pushed (the applied record is kept: it says which VLANs the agent made).
            self.reapply_at = time.time() + 120
            self.reloaded_at = time.time()
        return reloading

    async def _reload(self):
        async with self.ios() as ios:
            ios.send("reload\n")
            while True:
                i, out = await ios.expect(SAVE, CONFIRM, PROMPT, timeout=60)
                if i == 0:
                    ios.send("no\n")    # saving is the operator's decision, never the agent's
                elif i == 1:
                    # [confirm] takes one keystroke: Enter as a terminal sends it (CR). Then wait: a reload drops the
                    # session, a prompt means IOS did not take it. Returning at once (and closing the session) left
                    # a 3850-24T running while the agent reported a reload.
                    ios.send("\r")
                    try:
                        _, after = await ios.expect(PROMPT, timeout=15)
                    except (TimeoutError, ConnectionError, OSError, asyncssh.Error):
                        log.info("restart: %s is reloading (running config not saved)", self.b.host)
                        return True
                    log.info("restart: IOS did not reload after the confirmation: %s", after.strip()[-120:])
                    return False
                else:
                    log.info("restart: IOS did not reload: %s", "; ".join(ios_errors(out)) or out.strip()[-120:])
                    return False

    def tick(self):
        if self.restoring and time.time() >= self.restore_at:
            self.restore_at = time.time() + self.restore_every
            missing = getattr(self.b, "missing_names", set)()
            for ifname in list(self.restoring):
                if ifname in missing:
                    continue
                try:
                    asyncio.run(self._restore(ifname, check=True))
                except Exception as exc:   # tick() must not raise
                    log.info("power-cycle %s: restoring failed (%s)", ifname, exc)
        if self.reapply_at is None or time.time() < self.reapply_at:
            return
        try:
            self.b.rc.get(BOOT_PATH)
            if self.last_cfg:
                log.info("restart: %s answers again; pushing the controller's config", self.b.host)
                self.b.apply(self.last_cfg)
            self.reapply_at = None
        except Exception as exc:   # RESTCONF answers 502 for minutes after a boot
            log.info("restart: %s not back yet (%s)", self.b.host, exc)
            self.reapply_at = time.time() + 30

    # --- console ------------------------------------------------------------------------------------
    async def console(self, process):
        """Proxy an interactive SSH session to the Catalyst's CLI."""
        w, h = process.get_terminal_size()[:2]
        process.stdout.write(BANNER.format(host=self.b.host))
        try:
            async with self.b.pins.ssh(self.b.host, self.ssh_port, username=self.b.user, password=self.b.password,
                                       client_keys=None) as conn:
                remote = await conn.create_process(term_type=process.get_terminal_type() or "vt100",
                                                   term_size=(w or 80, h or 24))
                tasks = {asyncio.create_task(_down(remote, process)), asyncio.create_task(_up(process, remote))}
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
                for t in tasks:
                    t.cancel()
                remote.close()
            status = 0
        except (OSError, asyncssh.Error) as exc:
            log.info("console: cannot reach %s: %s", self.b.host, exc)
            process.stdout.write(f"Cannot reach the Catalyst's CLI: {exc}\r\n")
            status = 1
        try:
            process.exit(status)
        except (OSError, asyncssh.Error):
            pass


async def _down(remote, process):
    while data := await remote.stdout.read(4096):
        process.stdout.write(data)


async def _up(process, remote):
    while True:
        try:
            data = await process.stdin.read(1024)
        except asyncssh.TerminalSizeChanged as size:
            remote.change_terminal_size(size.width, size.height)
            continue
        except (OSError, asyncssh.Error):
            return
        if not data:
            return
        remote.stdin.write(data)
