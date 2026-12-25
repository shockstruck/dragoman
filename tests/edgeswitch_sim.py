"""An EdgeSwitch that can be changed: an SSH server with the command line, the modes and the VLAN rules of an ES-16-XG on
firmware 1.12.2 (its outputs are in issue #83; the commands' effects are from Ubiquiti's command reference). What the switch
runs and what it has saved are two things, so a restart goes back to the saved one. Run it alone to try the agent on it:

    python -m tests.edgeswitch_sim --listen 0.0.0.0 --port 2022        # reader / secret
"""
import argparse
import asyncio
import copy
import os
import re
import threading
import time

import asyncssh

HERE = os.path.join(os.path.dirname(__file__), "fixtures", "edgeswitch")
SAME = {"show version": "version", "show environment": "environment", "show fiber-ports optics-info all": "optics_info",
        "show fiber-ports optics all": "optics", "show process cpu": "cpu"}     # answered from the fixture
KEY = asyncssh.generate_private_key("ssh-rsa", key_size=2048)
INVALID = "                 ^\n% Invalid input detected at '^' marker.\n"


def interface(**more):
    """A port's `member` is what `vlan participation` set, `tag` what `vlan tagging` did: two settings, so a VLAN can be tagged on a
    port that is not in it. The access and trunk settings are kept in every mode, and count only in their own."""
    return {"on": True, "name": "", "mode": "General", "pvid": 1, "accept": "Admit all", "member": {1: "include"}, "tag": set(),
            "access": 1, "native": 1, "allowed": "All", "stp": True, "edgeport": False, "autoedge": True, "protected": False,
            "storm": {}, **more}


def fresh(poe=()):
    """The settings after a factory reset."""
    return {"vlans": {1: "default"}, "management": 1, "stp": True, "priority": 32768, "igmp": False, "snoop": set(),
            "ports": {n: interface(lag=0, lacp=True, speed="", shape=0, **{"poe": "Auto"} if n in poe else {}) for n in range(1, 17)},
            "lags": {n: interface(static=False) for n in range(1, 7)}}


class EdgeSwitch:
    """`strike` {command: what happens to it}: "refuse", "ignore" (no answer, no effect), "drop" (it takes effect, and then
    nothing can log in until restart()), "cut" (the session ends before it takes effect), or a function called instead."""

    def __init__(self, host="127.0.0.1", port=0, up=(6, 13), poe=()):
        self.run, self.up = fresh(poe), set(up)
        self.flash = copy.deepcopy(self.run)
        self.strike, self.dead, self.typed, self.saves, self.logins, self.t0 = {}, False, [], 0, 0, time.time()
        self.asks, self.enter, self.restarts, self.cleared = True, False, 0, []      # `clear counters` and `reload` ask first
        self.name_limit = 64
        self.leaves = {}            # what leaving a port-channel sets on the port, for a firmware that does
        self.hides = False          # general mode's settings are shown only in general mode
        self.loop, ready = asyncio.new_event_loop(), threading.Event()
        me = self

        class Server(asyncssh.SSHServer):
            def begin_auth(self, username):
                return True

            def password_auth_supported(self):
                return True

            def validate_password(self, username, password):
                return not me.dead and (username, password) == ("reader", "secret")

        async def serve():
            self.server = await asyncssh.create_server(
                Server, host, port, server_host_keys=[KEY],
                process_factory=self._shell, line_editor=False)
            self.port = self.server.sockets[0].getsockname()[1]
            ready.set()
        self.loop.create_task(serve())
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        ready.wait(10)

    def close(self):
        self.loop.call_soon_threadsafe(self.server.close)

    def restart(self):
        self.run, self.dead = copy.deepcopy(self.flash), False

    # --- the command line ----------------------------------------------------------------------------------------
    async def _shell(self, p):
        self.logins += 1
        mode, line = [">"], ""

        def prompt():
            where = {">": ">", "#": "#"}.get(mode[-1]) or f"({mode[-1]})#"
            p.stdout.write(f"\r\n(ES-16-XG) {where}")
        prompt()
        try:
            while (ch := await p.stdin.read(1)):
                if ch != "\n":
                    line += ch
                    continue
                cmd, line = line, ""
                p.stdout.write(cmd + "\r\n")
                if not cmd:
                    prompt()
                    continue
                strike = self.strike.get(cmd)
                if mode[-1] != ">" and not cmd.startswith("show ") and cmd != "terminal length 0":
                    self.typed.append(cmd)
                if strike == "cut":
                    break
                if cmd == "reload" and mode[-1] == "#" and not strike:
                    if (self.run == self.flash or not await self._ask(p, "The system has unsaved changes.\r\nWould you like to save them now?")) \
                            and await self._ask(p, "Are you sure you would like to reset the system?"):
                        self.restarts += 1
                        self.restart()
                        break
                    prompt()
                    continue
                if cmd.startswith("clear counters") and mode[-1] == "#" and not strike:
                    if not self.asks or await self._ask(p, "Are you sure you want to clear the port stats?"):
                        self.cleared.append(cmd[15:])
                    prompt()
                    continue
                if callable(strike):
                    out = strike() or ""
                else:
                    out = "" if strike == "ignore" else INVALID if strike == "refuse" else self._do(cmd, mode)
                if strike == "drop":
                    self.dead = True
                    break
                p.stdout.write(out.replace("\n", "\r\n"))
                prompt()
        except (asyncssh.Error, OSError):
            pass
        p.exit(0)

    async def _ask(self, p, question):
        """One key answers, or with `enter` only a line does."""
        p.stdout.write(f"\r\n{question} (y/n) ")
        key = await p.stdin.read(1)
        while self.enter and (more := await p.stdin.read(1)) != "\n":
            key += more
        p.stdout.write(key + "\r\n")
        return key == "y"

    def _do(self, cmd, mode):
        at = mode[-1]
        if at == ">":
            if cmd == "enable":
                mode[:] = ["#"]
                return ""
            return INVALID
        if cmd.startswith("show ") or cmd == "terminal length 0":
            return self._show(cmd)
        if cmd == "exit":
            if len(mode) > 1:
                mode.pop()
            return ""
        if at == "#":
            if cmd in ("configure", "vlan database"):
                mode.append({"configure": "Config", "vlan database": "Vlan"}[cmd])
                return ""
            if cmd == "write memory confirm":
                self.flash, self.saves = copy.deepcopy(self.run), self.saves + 1
                return "\nConfig file 'startup-config' created successfully .\n\n\nConfiguration Saved!\n"
        elif at == "Config" and (m := re.fullmatch(r"interface 0/(\d+)", cmd)) and int(m[1]) in self.run["ports"]:
            mode.append(f"Interface 0/{m[1]}")
            return ""
        elif at == "Config" and (m := re.fullmatch(r"interface lag (\d+)", cmd)) and int(m[1]) in self.run["lags"]:
            mode.append(f"Interface lag {m[1]}")
            return ""
        elif at == "Config" and cmd in ("spanning-tree", "no spanning-tree"):
            self.run["stp"] = cmd == "spanning-tree"
            return ""
        elif at == "Config" and (m := re.fullmatch(r"spanning-tree mst priority 0 (\d+)", cmd)):
            self.run["priority"] = int(m[1]) // 4096 * 4096
            return ""
        elif at == "Config" and cmd in ("set igmp", "no set igmp"):
            self.run["igmp"] = cmd == "set igmp"
            return ""
        elif at == "Vlan" and (m := re.fullmatch(r"(no )?set igmp (\d+)", cmd)):
            if int(m[2]) not in self.run["vlans"]:
                return "VLAN ID not found.\n"
            (self.run["snoop"].discard if m[1] else self.run["snoop"].add)(int(m[2]))
            return ""
        elif at == "Vlan" and (m := re.fullmatch(r"(no )?vlan (\d+)", cmd)) and 2 <= int(m[2]) <= 4093:
            if m[1]:
                self.run["vlans"].pop(int(m[2]), None)
                self.run["snoop"].discard(int(m[2]))
                for p in (*self.run["ports"].values(), *self.run["lags"].values()):
                    p["member"].pop(int(m[2]), None)
                    p["tag"].discard(int(m[2]))
                    p["pvid"] = 1 if p["pvid"] == int(m[2]) else p["pvid"]
            else:
                self.run["vlans"].setdefault(int(m[2]), f"VLAN{int(m[2]):04}")
            return ""
        elif at.startswith("Interface"):
            kind, n = ("lags", at.split()[-1]) if "lag" in at else ("ports", at.split("/")[1])
            return self._interface(self.run[kind][int(n)], cmd)
        return INVALID

    def _interface(self, p, cmd):
        on = not cmd.startswith("no ")
        if cmd in ("shutdown", "no shutdown"):
            p["on"] = cmd != "shutdown"
        elif m := re.fullmatch(r"switchport mode (general|access|trunk)", cmd):
            p["mode"] = m[1].capitalize()
        elif m := re.fullmatch(r"switchport (access|trunk native) vlan (\d+)", cmd):
            if int(m[2]) not in self.run["vlans"]:
                return "VLAN ID not found.\n"
            p["access" if m[1] == "access" else "native"] = int(m[2])
        elif m := re.fullmatch(r"switchport trunk allowed vlan (all|[\d,]+)", cmd):
            p["allowed"] = "All" if m[1] == "all" else {int(v) for v in m[1].split(",")}
        elif m := re.fullmatch(r"(no )?spanning-tree (port mode|edgeport|auto-edge)", cmd):
            p[{"port mode": "stp", "edgeport": "edgeport", "auto-edge": "autoedge"}[m[2]]] = on
        elif m := re.fullmatch(r"(addport|deleteport) 3/([1-6])", cmd):
            if "lag" not in p or m[1] == "deleteport" and p["lag"] != int(m[2]) or m[1] == "addport" and p["lag"]:
                return "Failed to change the port-channel.\n"
            p["lag"] = int(m[2]) if m[1] == "addport" else 0
            if m[1] == "deleteport":
                p.update(copy.deepcopy(self.leaves))
        elif (m := re.fullmatch(r"speed (100|1000|10G) (full|half)-duplex", cmd)) and "speed" in p:
            p["speed"] = f"{m[1]} {m[2].capitalize()}"
        elif cmd == "auto-negotiate" and "speed" in p:
            p["speed"] = ""
        elif (m := re.fullmatch(r"traffic-shape (\d+)|no traffic-shape", cmd)) and "shape" in p:
            p["shape"] = int(m[1] or 0)
        elif re.fullmatch(r"(no )?switchport protected 0", cmd):
            p["protected"] = on
        elif m := re.fullmatch(r"storm-control (broad|multi|uni)cast (level|rate) (\d+)", cmd):
            p["storm"][m[1]] = (m[2], int(m[3]))
        elif m := re.fullmatch(r"no storm-control (broad|multi|uni)cast (level|rate)", cmd):
            p["storm"].pop(m[1], None)
        elif re.fullmatch(r"(no )?port lacpmode", cmd) and "lacp" in p:
            p["lacp"] = on
        elif re.fullmatch(r"(no )?port-channel static", cmd) and "static" in p:
            p["static"] = on
        elif (m := re.fullmatch(r"poe opmode (auto|shutdown)", cmd)) and "poe" in p:
            p["poe"] = m[1].capitalize()
        elif m := re.fullmatch(r"description '([^']*)'", cmd):
            p["name"] = m[1][:self.name_limit]
        elif m := re.fullmatch(r"vlan participation (include|exclude|auto) (\d+)", cmd):
            if int(m[2]) not in self.run["vlans"]:
                return "VLAN ID not found.\n"
            p["member"][int(m[2])] = m[1]
        elif m := re.fullmatch(r"(no )?vlan tagging (\d+)", cmd):
            (p["tag"].discard if m[1] else p["tag"].add)(int(m[2]))
        elif (m := re.fullmatch(r"vlan pvid (\d+)", cmd)) and int(m[1]) in self.run["vlans"]:
            p["pvid"] = int(m[1])
        elif m := re.fullmatch(r"vlan acceptframe (all|vlanonly|admituntaggedonly)", cmd):
            p["accept"] = {"all": "Admit all", "vlanonly": "VLAN Only", "admituntaggedonly": "Admit Untagged Only"}[m[1]]
        else:
            return INVALID
        return ""

    # --- what it shows -------------------------------------------------------------------------------------------
    def _show(self, cmd):
        ports, lags, busy = self.run["ports"], self.run["lags"], int(time.time() - self.t0) + 1
        link = {n: p["on"] and n in self.up for n, p in ports.items()}
        inside = {n: [i for i, p in ports.items() if p["lag"] == n] for n in lags}
        lag_up = {n: lags[n]["on"] and any(link[i] for i in inside[n]) for n in lags}
        if cmd in SAME:
            with open(os.path.join(HERE, SAME[cmd] + ".txt")) as fh:
                return fh.read()
        if cmd == "show port all":
            head = """
                 Admin     Physical   Physical   Link   Link    LACP   Flow
Intf      Type   Mode      Mode       Status     Status Trap    Mode   Mode
--------- ------ --------- ---------- ---------- ------ ------- ------ -------
"""
            return head + "".join(f"0/{n:<7} {'PC Mbr' if p['lag'] else '':<6} {'Enable' if p['on'] else 'Disable':<9} {p['speed'] or 'Auto D':<10} "
                                  f"{(p['speed'] or ('10G Full' if n < 13 else '1000 Full')) if link[n] else '':<10} "
                                  f"{'Up' if link[n] else 'Down':<6} Enable  {'Enable' if p['lacp'] else 'Disable':<6} Disable\n"
                                  for n, p in ports.items()) + "".join(
                f"3/{n:<14} {'Enable' if p['on'] else 'Disable':<9} {'':<21} {'Up' if lag_up[n] else 'Down':<6} Enable  N/A    N/A\n"
                for n, p in lags.items())
        if cmd == "show interfaces description":
            return "\nInterface  Admin      Link    Description\n---------  ---------  ------  " + "-" * 64 + "\n" + "".join(
                f"0/{n:<7}  {'Enable' if p['on'] else 'Disable':<9}  {'Up' if link[n] else 'Down':<6}  {p['name']}\n"
                for n, p in ports.items())
        if cmd == "show vlan brief":
            return "\nVLAN ID VLAN Name                        VLAN Type\n------- " + "-" * 32 + " " + "-" * 19 + "\n" + "".join(
                f"{v:<7} {name:<32} {'Default' if v == 1 else 'Static'}\n" for v, name in sorted(self.run["vlans"].items()))
        if cmd == "show network":
            return f"\nInterface Status............................... Always Up\nManagement VLAN ID............................. " \
                   f"{self.run['management']}\n"
        if cmd == "show interfaces switchport":
            return "".join(self._switchport(f"0/{n}", p) for n, p in ports.items()) + "".join(
                self._switchport(f"3/{n}", p) for n, p in lags.items())
        if cmd == "show interface counters":
            out = ""
            for way in ("In", "Out"):
                out += f"\nPort            {way}Octets      {way}UcastPkts      {way}McastPkts      {way}BcastPkts\n"
                out += "--------- ---------------- ---------------- ---------------- ----------------\n"
                out += "".join(f"0/{n:<7} {busy * 125000 * link[n]:>16} {busy * 100 * link[n]:>16} {0:>16} {0:>16}\n" for n in ports)
            return out
        if cmd == "show mac-addr-table":
            return ("\nVLAN ID  MAC Address         Interface              IfIndex  Status\n"
                    "-------  ------------------  ---------------------  -------  ------------\n"
                    "1        02:00:00:00:0A:06   0/6                    6        Learned\n"
                    "1        02:00:00:00:0A:13   0/13                   13       Learned\n")
        if cmd == "show sysinfo":
            return f"\nSystem Up Time................................. 0 days 0 hrs {busy // 60} mins {busy % 60} secs\n"
        if cmd == "show spanning-tree":
            return (f"\nSpanning Tree Protocol......................... mstp\n\nMST0\nBridge Priority................................ {self.run['priority']}\n"
                    "Designated Root................................ 80:00:02:00:00:00:0B:00\nInterface   State           Role\n--------- ----------------- ----------\n"
                    + "".join(f"0/{n:<7} Forwarding        {'Root' if n == 13 else 'Designated'}\n" for n in ports
                              if link[n] and not ports[n]["lag"])
                    + "".join(f"3/{n:<7} Forwarding        Designated\n" for n in lags if lag_up[n]))
        if cmd == "show spanning-tree summary":
            return (f"\nSpanning Tree Adminmode........... {'Enabled' if self.run['stp'] else 'Disabled'}\n"
                    "Spanning Tree Version............. IEEE 802.1s\nBPDU Guard Mode................... Disabled\n")
        if m := re.fullmatch(r"show spanning-tree interface detailed (0|3)/(\d+)", cmd):
            return self._tree((ports if m[1] == "0" else lags)[int(m[2])])
        if cmd == "show storm-control all":
            def cells(p):
                return " ".join(f"{'Enable' if k in p['storm'] else 'Disable':<7} "
                                f"{'{1}%'.format(*p['storm'].get(k, ('level', 5))) if p['storm'].get(k, ('level',))[0] == 'level' else p['storm'][k][1]:<8}"
                                for k in ("broad", "multi", "uni"))
            return ("\n        Bcast   Bcast    Mcast   Mcast    Ucast   Ucast\n Intf   Mode    Level    Mode    Level    Mode    Level\n"
                    "------  ------- -------- ------- -------- ------- --------\n" + "".join(f"0/{n:<5} {cells(p)}\n" for n, p in ports.items()))
        if m := re.fullmatch(r"show interfaces cos-queue 0/(\d+)", cmd):
            return (f"\nInterface...................................... 0/{m[1]}\nInterface Shaping Rate......................... {ports[int(m[1])]['shape']}\n"
                    "WRED Decay Exponent............................ 9\n\nQueue Id  Min. Bandwidth  Max. Bandwidth  Scheduler Type\n"
                    "--------  --------------  --------------  --------------\n0         0               0               Weighted\n")
        if cmd == "show igmpsnooping":
            return (f"\nAdmin Mode..................................... {'Enable' if self.run['igmp'] else 'Disable'}\n"
                    "Multicast Control Frame Count.................. 0\nInterfaces Enabled for IGMP Snooping........... None\n")
        if (m := re.fullmatch(r"show igmpsnooping (\d+)", cmd)) and int(m[1]) in self.run["vlans"]:
            return (f"\nVLAN ID........................................ {m[1]}\n"
                    f"IGMP Snooping Admin Mode....................... {'Enabled' if int(m[1]) in self.run['snoop'] else 'Disabled'}\n"
                    "Fast Leave Mode................................ Disabled\n")
        if cmd == "show port-channel all":
            return self._channels(lags, inside, lag_up, link)
        if cmd in ("show poe port all", "show poe status all") and any("poe" in p for p in ports.values()):
            if cmd == "show poe port all":
                return ("\n          OP         HP      HP      Detect  Disconnect Class\nIntf      Mode       Enable  Mode    Enable  Enable     Enable\n"
                        "--------- ---------- ------- ------- ------- ---------- -------\n" + "".join(
                            f"0/{n:<7} {p['poe']:<10} Enable  802.3at Enable  Enable     Enable\n" for n, p in ports.items() if "poe" in p))
            return ("\nIntf      Detection      Class   Consumed(W) Voltage(V) Current(mA) Temperature(C)\n"
                    "--------- -------------- ------- ----------- ---------- ----------- --------------\n" + "".join(
                        f"0/{n:<7} {'Good' if link[n] and p['poe'] != 'Shutdown' else 'Open Circuit':<14} "
                        + ("Class4  12.40       53.10      233.00      41\n" if link[n] and p["poe"] != "Shutdown" else
                           "Unknown 0.00        0.00       0.00        37\n") for n, p in ports.items() if "poe" in p))
        if cmd in ("show interfaces status all", "show lldp remote-device all", "terminal length 0"):
            return ""
        return INVALID          # 1.12.2 has no `show spanning-tree mst port summary`

    @staticmethod
    def _tree(p):
        """As a real ES-16-XG on 1.12.2 prints it (issue #83), shortened."""
        return f"""
Port Mode...................................... {'Enabled' if p['stp'] else 'Disabled'}
BPDU Guard Effect.............................. Disabled
Root Guard..................................... False
Auto Edge...................................... {'TRUE' if p['autoedge'] else 'FALSE'}
MSTP BPDUs Received............................ 0
MST0
Port Identifier................................ 80:06
Port Role...................................... Designated
Edge Port...................................... {p['edgeport']}
Edge Port Status............................... TRUE
"""

    @staticmethod
    def _channels(lags, inside, up, link):
        out = """
Log.    Channel                     Adm.      Mbr    Device/       Port      Port
Intf    Name            Min  Link   Mode Type Ports  Timeout       Speed     Active
------- --------------- ---- ------ ---- ---- ------ ------------- --------- -------
"""
        for n, p in lags.items():
            line = f"3/{n:<5} {'':<15} 1    {'Up' if up[n] else 'Down':<6} {'En.' if p['on'] else 'Dis.':<4} {'Sta.' if p['static'] else 'Dyn.':<4}"
            for i in inside[n]:
                out += f"{line} 0/{i:<4} actor/long    Auto      {link[i]}\n{'':53}partner/long\n"
                line = " " * 45
            out += "" if inside[n] else line + "\n"
        return out

    def _switchport(self, port, p):
        if self.hides and p["mode"] != "General":
            p = {**interface(), **{k: p[k] for k in ("mode", "access", "native", "allowed")}}
        allowed = p["allowed"] if p["allowed"] == "All" else ",".join(map(str, sorted(p["allowed"])))
        ins = sorted(v for v, how in p["member"].items() if how == "include")
        plain, tagged = [str(v) for v in ins if v not in p["tag"]], [str(v) for v in ins if v in p["tag"]]
        never = [str(v) for v, how in sorted(p["member"].items()) if how == "exclude"]
        return f"""Port: {port}
VLAN Membership Mode: {p['mode']}
Access Mode VLAN: {p['access']}{' (default)' if p['access'] == 1 else ''}
General Mode PVID: {p['pvid']}{' (default)' if p['pvid'] == 1 else ''}
General Mode Ingress Filtering: Enabled
General Mode Acceptable Frame Type: {p['accept']}
General Mode Dynamically Added VLANs:
General Mode Untagged VLANs: {','.join(plain)}
General Mode Tagged VLANs: {','.join(tagged)}
General Mode Forbidden VLANs: {','.join(never)}
Trunking Mode Native VLAN: {p['native']}{' (default)' if p['native'] == 1 else ''}
Trunking Mode Native VLAN tagging: Disable
Trunking Mode VLANs Enabled: {allowed}
Protected Port: {p['protected']}

"""


if __name__ == "__main__":
    args = argparse.ArgumentParser()
    args.add_argument("--listen", default="127.0.0.1")
    args.add_argument("--port", type=int, default=2022)
    args.add_argument("--poe", action="store_true", help="PoE on ports 1 to 8")
    args = args.parse_args()
    switch = EdgeSwitch(args.listen, args.port, poe=range(1, 9) if args.poe else ())
    print(f"an ES-16-XG on {args.listen}:{switch.port}", flush=True)
    seen = 0
    while True:
        time.sleep(1)
        for said in switch.typed[seen:]:
            print(said, flush=True)
        seen = len(switch.typed)
