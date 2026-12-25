"""Writing with the Horaco backend (agent/horaco.py, docs/horaco.md). The switch is a small web server that does what the vendors'
firmware did in the rtl51 emulator: the same forms and refusals, a Port Setting page that shows a change late, and a flash that a
restart goes back to. The forms are also checked against the pages of the firmware itself (fixtures/horaco)."""
import copy
from html.parser import HTMLParser
import http.server
import itertools
import os
import tempfile
import threading
import types
import unittest
from unittest import mock
import urllib.parse

import tests.util  # noqa: F401  (puts agent/ on the path)
import horaco
import horaco_more as more
import lifecycle
import portcfg
from tests.test_horaco import LOGIN_FORM, TO_LOGIN, text

INFO = "<table><tr><th>Device Model<td>{}<tr><th>Firmware Version<td>{}<tr><th>Firmware Date<td>Jan 03 2024</table>"
OTHER = "<html><table><tr><td>Welcome</table></html>"
MODELS = {"v1": ("ZX-SWTGW218AS", "V1.9.1"), "v200": ("HC-SWTGW218AS", "V200.1.16"), "hybrid": ("ZX310S-4T2XH", "V200.2.5")}


class Form(HTMLParser):
    """{action: {field: the values it offers, empty for any}} of a page, all forms with one action together."""

    def __init__(self, page):
        super().__init__()
        self.forms, self.form, self.field = {}, None, None
        self.feed(page)

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "form":
            self.form = self.forms.setdefault(a["action"].lstrip("/"), {})
        elif self.form is not None and tag in ("input", "select") and a.get("name"):
            self.field = self.form.setdefault(a["name"], set())
            if a.get("type") in ("radio", "hidden", "submit"):
                self.field.add(a.get("value", ""))
        elif tag == "option" and self.field is not None:
            self.field.add(a.get("value"))


class Switch(http.server.ThreadingHTTPServer):
    """`strike` {number of the form: what happens to it}: "lost" (it never arrives, then nothing answers), "unanswered" (it does
    its work, then nothing answers), "nothing" (answered, not done), "other page", "restart", or a function called after it."""
    daemon_threads = True

    def __init__(self, kind, ports=9, lag=1):
        super().__init__(("127.0.0.1", 0), Handler)
        self.kind, self.ports, self.lag, self.model = kind, ports, lag, MODELS[kind]
        every = range(1, ports + 1)
        self.run = {"names": {1: "", 10: "lab"}, "on": dict.fromkeys(every, True), "speed": dict.fromkeys(every, "Auto"), "flow": dict.fromkeys(every, "Off")}
        self.run.update({"in": {1: {i: "U" for i in every if i != 2}, 10: {2: "U", ports: "T"}}, "pvid": {i: 10 if i == 2 else 1 for i in every},
                         "frames": dict.fromkeys(every, "All")} if kind == "v1" else
                        {"type": {i: ("Access", 1, set(), set()) for i in every} | {2: ("Access", 10, set(), set()), ports: ("Trunk", 1, {1, 10}, set())}})
        self.run.update({"lag": {}, "bundled": set(), "reach": {i: set(every) for i in every}, "mirror": None, "egress": dict.fromkeys(every, 0),
                         "storm": {(k, i): 0 for k in range(4) for i in every}, "igmp": False, "loop": ("0", "2", "10"), "bridge": more.NEW_BRIDGE,
                         "edge": dict.fromkeys(every, more.NEW_EDGE)} if kind == "v1" else {})
        self.flash = copy.deepcopy(self.run)
        self.restarts = self.cleared = 0
        self.static = set()              # the aggregations without LACP
        self.open, self.forms, self.saves, self.strike, self.dead, self.late, self.up = False, [], 0, {}, False, [], {ports}
        self.trunk, self.bare = False, []
        threading.Thread(target=self.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True).start()

    def restart(self):
        self.run, self.open, self.late, self.dead = copy.deepcopy(self.flash), False, [], False

    # --- the forms
    def refuse(self, words):
        return f"<script>window.open('/alert.cgi?alertmsg=Error: {words}','hidden_frame','');</script>" if self.kind == "v1" else \
            f"<div id=\"tipbox\" style=\"display:block\"><p id='tipinfo' style=\"width:238\">{words}</p></div>"

    def act(self, path, form):
        r, v1 = self.run, self.kind == "v1"
        if path == horaco.SAVE:
            self.flash, self.saves = copy.deepcopy(r), self.saves + 1
            return "<p>Save configuration Successfully Saved</p>"
        if path == horaco.VLANS:
            vid = int(form["vid"])
            if vid not in r["names"] and len(r["names"]) == 32:
                return self.refuse("VLAN table is full" if v1 else "Most support 32 VLANs")
            r["names"][vid] = form.get("name", "")
            if v1:
                r["in"][vid] = {i: "UT"[int(v)] for k, v in form.items() if k.startswith("vlanPort_") and v != "2" for i in self.numbered(k[9:])}
                self.split()
        elif v1 and self.more(path, form) is not None:
            return self.more(path, form, True)
        elif path == horaco.DELETE:
            vid = int(next(k for k in form if k.startswith("remove_"))[7:])
            if r["in"][vid] if v1 else any(vid in {n} | t | u for _, n, t, u in r["type"].values()):
                return self.refuse("Port-based VLAN ID is existed" if v1 else "VLAN ID is in used")
            del r["names"][vid]
            if v1:
                del r["in"][vid]
        elif path == horaco.PVIDS and v1:
            for i in self.numbered(form["ports"]):
                r["pvid"][i], r["frames"][i] = int(form["pvid"]), ("All", "Tag-only", "Untag-only")[int(form["vlan_accept_frame_type"])]
        elif path == horaco.PVIDS:
            i = int(next(k for k in form if k.startswith("port"))[4:]) + 1
            native = int(form.get("vlan_access") or form.get("vlan_native" if self.kind == "hybrid" else "vlan_trunk"))
            some = [{int(k[4:].removesuffix(end)) for k in form if k.startswith("VLAN") and k.endswith(end) and k[4:].removesuffix(end).isdigit()}
                    for end in ("", "_tag", "_untag")]
            if form["vlan_type"] == "2":
                plain = some[2] | ({native} - some[1])       # the switch adds the native VLAN by itself
                r["type"][i] = "Hybrid:" + ("All", "Tag Only", "Untag Only")[int(form["accept_type"])], native, some[1], plain
            else:
                r["type"][i] = ("Trunk", native, some[0], set()) if form["vlan_type"] == "1" else ("Access", native, set(), set())
        elif path == "port.cgi":
            for i in self.numbered(form["portid"]) if v1 else [int(next(k for k in form if k.startswith("port"))[4:]) + 1]:
                self.late.append([self.lag, i, form["state"] == "1", self.SPEEDS[form["speed_duplex"]] if v1 else None])    # shown some readings later
        return ""

    SPEEDS = {"0": "Auto", "1": "10 Half", "2": "10 Full", "3": "100 Half", "4": "100 Full", "5": "1000Full", "6": "2.5G Full", "8": "10G Full"}

    def numbered(self, number):
        """The ports of a number in a form: 0 to 8, and 10 and 11 for the aggregations that are bundled."""
        n = int(number)
        name = f"Trunk{n - self.ports}"
        ports = [n + 1] if n < self.ports else sorted(self.run["lag"][name]) if name in self.run["bundled"] else []
        return ports if n >= self.ports or not self.row(n + 1).startswith("Trunk") else []

    def row(self, i):
        """What the pages call a port."""
        return next((n for n in self.run.get("bundled", ()) if i in self.run["lag"][n]), f"Port {i}")

    def split(self):
        """An aggregation whose ports no longer have the same VLANs is gone."""
        for name, ports in list(self.run["lag"].items()):
            if len({frozenset((v, how[i]) for v, how in self.run["in"].items() if i in how) for i in ports}) > 1:
                self.ungroup(name)

    def ungroup(self, name):
        self.run["lag"].pop(name, None)
        self.run["bundled"].discard(name)

    def more(self, path, form, act=False):
        """The forms of horaco_more. None for another one; without `act` nothing is done."""
        r = self.run
        if path not in (more.TRUNK, more.UNTRUNK, more.REACH, more.MIRROR, more.UNMIRROR, more.STORM, more.LIMIT, more.SNOOP, more.LOOP,
                        more.BRIDGE, more.EDGE, horaco.STATS, horaco.RESTART):
            return None
        if not act:
            return ""

        def named(names):
            return {i for i in range(1, self.ports + 1) if self.row(i) in names}
        if path == more.TRUNK:
            name, ports = f"Trunk{form['id']}", {int(n) + 1 for n in form.all("ports")}
            if any(ports & p for n, p in r["lag"].items() if n != name):
                return self.refuse("Port already used by another trunk")
            self.ungroup(name)                                # a refusal below has already deleted it
            for wrong, words in ((not 2 <= len(ports) <= 4, "The number of selected ports exceeds limit"),
                                 (any(r["egress"][i] for i in ports), "Port with ingress/egress rate limiting cannot be a trunk member port"),
                                 (r["mirror"] and r["mirror"][1] in ports, "Mirroring port cannot be a trunk member port")):
                if wrong:
                    return self.refuse(words)
            r["lag"][name] = ports
            self.split()
            if name not in r["lag"]:
                return self.refuse("Joined VLAN of trunk member ports should be the same")
        elif path == more.UNTRUNK:
            self.ungroup(f"Trunk{int(next(k for k in form if k.startswith('remove_'))[7:]) + 1}")
        elif path == more.REACH:
            for i in named(form.all("port")):
                r["reach"][i] = named(form.all("isolationlist"))
        elif path == more.MIRROR:
            r["mirror"] = {"1": "Rx", "2": "Tx", "3": "BOTH"}[form["mirror_direction"]], int(form["mirroring_port"]) + 1, named(form.all("mirrored_port"))
        elif path == more.UNMIRROR:
            r["mirror"] = None
        elif path == more.STORM:
            for i in named([form["portid"]]):
                rate = int(form.get("rate", 0)) if form["action"] == "1" else 0
                r["storm"][int(form["storm_filter"]), i] = rate if rate < (10 ** 7 if i == 9 else 2500000) else 0
        elif path == more.LIMIT:
            for i in self.numbered(form["portid"]):
                r["egress"][i] = int(form["rate"]) // 16 * 16 if form["state"] == "1" else 0
        elif path == more.SNOOP:
            r["igmp"] = "enable_igmp" in form
        elif path == more.LOOP:
            if "3" in (r["loop"][0], form["func_type"]) and r["loop"][0] != form["func_type"]:
                r["bridge"], r["edge"] = more.NEW_BRIDGE, dict.fromkeys(r["edge"], more.NEW_EDGE)
            r["loop"] = form["func_type"], form["interval_time"], form["recover_time"]
        elif path == more.BRIDGE:
            r["bridge"] = tuple(int(form[f]) for f in ("version", "priority", "maxage", "hello", "delay"))
        elif path == more.EDGE:
            for i in self.numbered(form["portid"]):
                r["edge"][i] = int(form["cost"]), int(form["priority"]), form["p2p"], form["edge"] == "true"
        elif path == horaco.STATS:
            self.cleared += 1
        else:
            self.restarts += 1
        return ""

    def after(self):
        """Ports without their untagged VLAN: there must never be one."""
        if self.kind == "v1":
            self.bare += [i for i, v in self.run["pvid"].items() if self.run["frames"][i] == "All" and self.run["in"].get(v, {}).get(i) is None]
        else:
            self.bare += [i for i, t in self.run["type"].items() if t[1] not in self.run["names"]]

    # --- the pages
    def page(self, path):
        r, every = self.run, range(1, self.ports + 1)

        def table(*rows):
            return "<table>" + "".join("<tr>" + "".join(f"<td>{c}" for c in row) for row in rows) + "</table>"

        def ids(numbers):
            return ",".join(map(str, sorted(numbers))) or "-"
        if path == "info.cgi":
            return INFO.format(*self.model)
        lines = [i for i in every if self.row(i) == f"Port {i}" or i == min(self.run["lag"][self.row(i)])]     # an aggregation is one line

        def listed(ports):
            """1,3,Trunk1"""
            return ",".join(dict.fromkeys(self.row(i).removeprefix("Port ") for i in sorted(ports, key=lambda i: (self.row(i)[0] == "T", i)))) or "-"
        if path == horaco.STATS:
            return table(["Port", "State", "Link Status"], *([self.row(i), "Enable", "Link Up" if i in self.up else "Link Down"] for i in lines))
        if self.kind == "v1" and not self.trunk and path == horaco.TRUNKS:
            return table(*([n, "static" if n in self.static else "LACP", ids(p), ids(p) if n in r["bundled"] else "", ""] for n, p in sorted(r["lag"].items())))
        if self.kind == "v1" and path in (more.REACH, more.MIRROR, more.STORM, more.EGRESS, more.IGMP, more.LOOP, more.BRIDGE, more.EDGE):
            if path == more.REACH:
                return table(*([self.row(i), listed(r["reach"][i])] for i in lines))
            if path == more.MIRROR:
                return table([r["mirror"][0], r["mirror"][1], listed(r["mirror"][2])] if r["mirror"] else ["Disable", "-", "-"])
            if path == more.STORM:
                return table(*([self.row(i), *(r["storm"][k, i] or "Off" for k in (3, 2, 0, 1))] for i in lines))
            if path == more.EGRESS:
                return table(*([self.row(i), "Unlimited", r["egress"][i] or "Unlimited"] for i in lines))
            if path == more.IGMP:
                return f'<input type="checkbox" name="enable_igmp"{" checked" * r["igmp"]}>'
            if path == more.LOOP:
                return '<select name="func_type">' + "".join(f'<option value="{v}"{" selected" * (v == r["loop"][0])} >x' for v in "013") + \
                    f'</select><input type="text" name="interval_time" value="{r["loop"][1]}"><input type="text" name="recover_time" value="{r["loop"][2]}">'
            on = r["loop"][0] == "3"
            if path == more.BRIDGE:
                version, priority, *rest = r["bridge"]
                return table(["Spanning Tree Status", "Enable" if on else "Disable"], ["Root MAC Address", "02:00:00:00:00:AA"], ["Root Port", "9"]) + \
                    "".join(f'<select name="{n}"><option value="{v}" selected>x</select>' for n, v in (("version", version), ("priority", priority))) + \
                    "".join(f'<input type="text" name="{n}" value="{v}">' for n, v in zip(("maxage", "hello", "delay"), rest))
            return table(*([self.row(i), "Forwarding" if i in self.up else "Disabled", ("Root" if i in self.up else "-") if on else "Disabled", c or "Auto",
                            "2000" if i in self.up else "-", p, "False" if p2p == "false" else "True", "-", str(edge), "-"]
                           for i in lines for c, p, p2p, edge in [r["edge"][i]]))
        if path == horaco.TRUNKS:
            return table(["", "Trunk1", "static", "3-4", "3-4"]) if self.trunk else table()
        if path == horaco.MACS:
            return table(["No.", "MAC Address", "VLAN ID", "Type", "Port"])
        if path == "port.cgi":
            for x in list(self.late):
                x[0] -= 1
                if x[0] < 0:
                    r["on"][x[1]] = x[2]
                    if x[3]:
                        r["speed"][x[1]] = x[3]
                    self.late.remove(x)
            state = {i: "Enable" if r["on"][i] else "Disable" for i in every}
            return table([f"Port {self.ports}", "Enable Disable", "Auto 100M/Full 1000M/Full 2500M/Full 10G/Full", "Off On"] if self.kind == "v1" else [""],
                         *([self.row(i), state[i], r["speed"][i], "Link Down", r["flow"][i], "Off"] if self.kind == "v1" else
                           [f"Port {i}", state[i], "Auto", "Half Duplex", r["speed"][i], "10M", r["flow"][i], "Off"] for i in lines))
        if path == horaco.VLANS and self.kind == "v1":
            return table(["VLAN", "VLAN Name", "Member Ports", "Tagged Ports", "Untagged Ports", "Delete"],
                         *([v, n, listed(r["in"][v]), *(listed(i for i, how in r["in"][v].items() if how == h) for h in "TU"), ""] for v, n in sorted(r["names"].items())))
        if path == horaco.VLANS:
            return '<input name="enable_vlan" type="checkbox" checked>' + table(
                ["Select", "No.", "VLAN ID", "VLAN Name"], *(["", n, v, name] for n, (v, name) in enumerate(sorted(r["names"].items()), 1)))
        if path == horaco.PVIDS and self.kind == "v1":
            return table(["Port", "PVID", "Accepted Frame Type"], *([self.row(i), r["pvid"][i], r["frames"][i]] for i in lines))
        if path == horaco.PVIDS:
            def row(i):
                kind, native, tagged, plain = r["type"][i]
                return [f"Port {i}", kind, native if kind == "Access" else "-", "-" if kind == "Access" else native,
                        "-" if kind == "Access" else ids(tagged) if kind == "Trunk" else
                        f"Tagged VLAN: {ids(tagged).strip('-')} Untagged VLAN: {ids(plain).strip('-')}"]
            field = "vlan_native" if self.kind == "hybrid" else "vlan_trunk"
            return f'<select name="{field}"></select>' + table(["Port", "Port vlan type", "Access VLAN", "Native VLAN", "Trunk vlan"], *map(row, every))
        return None


class Fields(dict):
    """A form; all() has every value of a field that is there more than once."""

    def __init__(self, pairs):
        super().__init__(pairs)
        self.pairs = pairs

    def all(self, name):
        return [v for k, v in self.pairs if k == name]


class Handler(http.server.BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def answer(self, body, status=200):
        self.send_response(status)
        self.end_headers()
        self.wfile.write(body.encode())

    def do_GET(self):
        s = self.server
        if s.dead:
            return None
        if not s.open:
            return self.answer(TO_LOGIN)
        body = s.page(self.path[1:])
        return self.answer(body or "", 200 if body is not None else 404)

    def do_POST(self):
        s, path = self.server, self.path[1:]
        form = Fields(urllib.parse.parse_qsl(self.rfile.read(int(self.headers["Content-Length"])).decode(), keep_blank_values=True))
        if s.dead:
            return None
        if path == "login.cgi":
            s.open = form["password"] == "admin"
            return self.answer("" if s.open else LOGIN_FORM)
        if not s.open:
            return self.answer(TO_LOGIN)
        s.forms.append((path, form))
        how = s.strike.pop(len(s.forms), None)
        if how == "lost":
            s.dead = True
            return None
        body = "" if how in ("nothing", "other page") else s.act(path, form)
        s.after()
        if how == "unanswered":
            s.dead = True
            return None
        if how == "restart":
            s.restart()
            return None
        if callable(how):
            how(s)
        return self.answer(OTHER if how == "other page" else body)


def cfg(count, ports, vlans=()):
    """A system_cfg: `ports` {idx: (untagged VLAN, tagged VLANs) or (..., "off")}, every other port in VLAN 1 alone."""
    nets, out = [1, *vlans], []
    for n, v in enumerate(nets):
        out += [f"switch.vlan.{n}.id={v}", f"switch.vlan.{n}.mode=exclude", f"switch.vlan.{n}.status=enabled"]
    for i in range(1, count + 1):
        native, tagged, *off = ports.get(i, (1, ()))
        out += [f"switch.vlan.{n}.port.{i}.mode={'untagged' if v == native else 'tagged' if v in tagged else 'exclude'}" for n, v in enumerate(nets)]
        out += [f"switch.port.{i}.status=disabled"] * len(off)
    return "\n".join(out)


class Case(unittest.TestCase):
    def start(self, kind="v1", **env):
        s = Switch(kind, 6 if kind == "hybrid" else 9)
        self.addCleanup(s.server_close)
        self.addCleanup(s.shutdown)
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = {"HORACO_HOST": "127.0.0.1", "HORACO_PORT": str(s.server_port), "HORACO_USER": "admin", "HORACO_PW": "admin",
               "HORACO_UPLINK": str(s.ports), "HORACO_APPLY": "1", "FIRST_PUSH": "apply", **env}
        now = itertools.count()                 # a second for each look at the clock, so that no wait depends on the machine
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(horaco, "CONFIRM", 4), mock.patch.object(horaco, "CONFIRM_TREE", 4),
                  mock.patch.object(horaco, "time", types.SimpleNamespace(sleep=lambda _: None, monotonic=lambda: next(now)))):
            p.start()
            self.addCleanup(p.stop)
        self.s, self.b = s, horaco.HoracoBackend(tmp.name)
        return s, self.b

    def same(self, **change):
        """The config the switch already runs, with `change` {"p3": ...}."""
        n = self.s.ports
        return {2: (10, ()), n: (1, (10,)), **{int(k[1:]): v for k, v in change.items()}}

    def apply(self, ports, vlans=(10,)):
        with self.assertLogs("dragoman", "INFO") as logs:
            result = self.b.apply(cfg(self.s.ports, ports, vlans))
        self.log = "\n".join(logs.output)
        return result

    def check(self):
        with self.assertLogs("dragoman", "INFO") as logs:
            result = self.b._reconcile()
        self.log = "\n".join(logs.output)
        return result


KINDS = ("v1", "v200", "hybrid")


class Forms(unittest.TestCase):
    """Every form the agent sends has only the fields of the firmware's own page, with values it offers."""

    def test_against_the_pages(self):
        every = (True, False)
        state = {("vlan", 1): "", ("vlan", 20): "x", ("in", 20, 1): "U", ("in", 20, 2): "T", ("on", 1): False, ("speed", 1): ("10G Full", "On")}
        none = frozenset()
        cases = [("v1-plain", "vlans", horaco.vlan_form(state, 20, more.Ports(9))),
                 *(("v200", "pvids", horaco.type_form(t, 1, False)) for t in (("access", 1, none, none), ("trunk", 1, frozenset({1, 10}), none))),
                 *(("hybrid", "pvids", horaco.type_form(t, 1, True)) for t in (
                     ("access", 1, none, none), ("trunk", 1, frozenset({1, 10}), none), ("hybrid:all", 1, frozenset({10}), frozenset({1})),
                     ("hybrid:tag-only", 10, frozenset({10}), none), ("hybrid:untag-only", 1, none, frozenset({1})))),
                 *(("v1", "port", horaco.state_form({("on", 1): on, ("speed", 1): (w, f)}, 1, more.Ports(9))) for on, w, f in itertools.product(
                     every, ("Auto", "100 Full", "1000Full", "2.5G Full"), horaco.FLOW)),
                 *(("v200", "port", horaco.state_form({("on", 1): on, ("speed", 1): (d, w, f)}, 1, more.Ports(9))) for on, d, w, f in itertools.product(
                     every, horaco.DUPLEX, ("Auto", "10M", "100M", "1000M", "2500M", "10G"), horaco.FLOW))]
        for kind, page, (action, form) in cases:
            with self.subTest(kind=kind, form=form):
                offered = Form(text(f"{kind}-{page}")).forms[action]
                self.assertLessEqual(set(form), set(offered))
                for field, value in form.items():
                    if offered[field] and str(value) not in offered[field]:
                        self.fail(f"{field}={value!r}: the page offers {sorted(offered[field])}")

    def test_refusals_as_the_firmware_words_them(self):
        for name, words in (("v1-refused", "Error: Port-based VLAN ID is existed"), ("v200-refused", "VLAN ID is in used")):
            self.assertEqual(horaco.said(text(name)), words)
        for name in ("v1-vlans", "v1-pvids", "v200-vlans", "v200-pvids", "hybrid-pvids", "v1-port", "v200-port", "v1-saved", "v200-saved"):
            self.assertEqual(horaco.said(text(name)), "", name)
        for name in ("v1-saved", "v200-saved"):
            self.assertIn("Successfully Saved", text(name))

    def test_cells_of_the_pages(self):
        v1 = horaco.cells(*(horaco.Page(text(f"v1-{p}")) for p in ("port", "vlans", "pvids")))
        self.assertEqual((v1["pvid", 2], v1["in", 10, 2], v1["in", 20, 1], v1["on", 3], v1["speed", 1]), ((10, "All"), "U", "T", False, ("Auto", "Off")))
        new = horaco.cells(*(horaco.Page(text(f"v200-{p}")) for p in ("port", "vlans", "pvids")))
        self.assertEqual((new["type", 2], new["type", 9]), (("access", 10, frozenset(), frozenset()), ("trunk", 1, frozenset({1, 10, 20}), frozenset())))


class Writing(Case):
    def test_vlans_are_made_moved_and_deleted(self):
        for kind in KINDS:
            with self.subTest(kind):
                s, b = self.start(kind)
                before = copy.deepcopy(s.run)
                self.assertIs(self.apply(self.same(p2=(20, (30,)), p3=(30, (1, 20)), **{f"p{s.ports}": (1, (20, 30))}), (20, 30)), True)
                c = b.read_config()
                self.assertEqual([(c.ports[i].native, set(c.ports[i].tagged), c.ports[i].odd) for i in (1, 2, 3, s.ports)],
                                 [(1, set(), ""), (20, {30}, ""), (30, {1, 20}, ""), (1, {20, 30}, "")])
                self.assertEqual((c.vlans, s.bare, s.saves, s.flash), ({1, 20, 30}, [], 1, s.run))   # VLAN 10 lost its last port
                s.run["names"][20] = "kept"
                self.assertIs(self.apply(self.same()), True)
                self.assertEqual(s.run, before | {"names": {1: "", 10: "VLAN10"}})
                self.assertEqual((s.bare, s.saves), ([], 2))

    def test_the_order_on_v1(self):
        s, _ = self.start()
        self.apply(self.same(p2=(20, ())), (10, 20))
        row = {f"vlanPort_{i}": "2" for i in range(9)}
        self.assertEqual(s.forms, [
            (horaco.VLANS, {"vid": "20", "name": "VLAN20", **row, "vlanPort_1": "0"}),
            (horaco.PVIDS, {"ports": "1", "pvid": "20", "vlan_accept_frame_type": "0"}),
            (horaco.VLANS, {"vid": "10", "name": "lab", **row, "vlanPort_8": "1"}), (horaco.SAVE, {"cmd": "save"})])

    def test_the_order_on_v200(self):
        s, _ = self.start("v200")
        self.apply({2: (20, ())}, (20,))
        self.assertEqual(s.forms, [
            (horaco.VLANS, {"vid": "20", "name": "VLAN20"}), (horaco.PVIDS, {"port1": "on", "vlan_type": "0", "vlan_access": "20"}),
            (horaco.PVIDS, {"port8": "on", "vlan_type": "0", "vlan_access": "1"}), (horaco.DELETE, {"remove_10": "on"}),
            (horaco.SAVE, {"cmd": "save"})])

    def test_a_port_off_and_on_keeps_its_speed(self):
        for kind, speed in (("v1", "1000Full"), ("v200", "1000M")):
            with self.subTest(kind):
                s, _ = self.start(kind)
                if kind == "v1":
                    s.model = ("RTL8373", "V1.9.1")         # one whose speeds are not the controller's to set
                s.run["speed"][3], s.run["flow"][3] = speed, "On"
                self.assertIs(self.apply(self.same(p3=(1, (), "off"))), True)
                self.assertEqual((s.run["on"][3], s.flash["on"][3], len(s.forms)), (False, False, 2))
                self.assertEqual(s.forms[0][1], {"portid": "2", "state": "0", "speed_duplex": "5", "flow": "1", "submit": "   Apply   ", "cmd": "port"}
                                 if kind == "v1" else {"port2": "on", "state": "0", "duplex": "2", "speed": "2", "flowctrl": "1", "cmd": "port"})
                self.assertIs(self.apply(self.same()), True)
                self.assertTrue(s.flash["on"][3])

    def test_a_port_goes_off_first_and_on_last(self):
        for kind in KINDS:
            s, _ = self.start(kind)
            self.apply(self.same(p3=(1, (10, 20), "off")), (10, 20))        # UniFi gives a disabled port every VLAN
            self.assertEqual(s.forms[0][0], "port.cgi")
            s.forms.clear()
            self.apply(self.same())
            self.assertEqual([p for p, _ in s.forms][-2:], ["port.cgi", horaco.SAVE])

    def test_a_port_with_tagged_vlans_only(self):
        for kind in ("v1", "hybrid"):
            with self.subTest(kind):
                s, b = self.start(kind)
                self.assertIs(self.apply(self.same(p3=(None, (10,)))), True)
                self.assertEqual(b.read_config().ports[3][2:4], (None, {10}))
                self.assertIs(self.apply(self.same()), True)

    def test_what_nobody_asked_for_stays(self):
        s, _ = self.start()
        s.run["names"][50], s.run["in"][50] = "empty", {}
        s.run["frames"][5] = "Untag-only"
        s.flash = copy.deepcopy(s.run)
        self.assertIs(self.apply(self.same(p3=(10, ()), p5=(10, ()))), True)
        self.assertEqual((s.run["names"][50], s.run["frames"][5]), ("empty", "Untag-only"))

    def test_nothing_to_change_sends_nothing(self):
        for kind in KINDS:
            s, _ = self.start(kind)
            self.assertIs(self.apply(self.same()), True)
            self.assertEqual(s.forms, [])


class Refusing(Case):
    def refused(self, words, ports, vlans=(10,), result=False):
        self.assertIs(self.apply(ports, vlans), result)
        self.assertIn("NOT SENT", self.log)
        self.assertIn(words, self.log)
        self.assertEqual(self.s.forms, [])

    def test_the_uplink(self):
        for kind in KINDS:
            s, _ = self.start(kind)
            up = f"p{s.ports}"
            self.refused("is the uplink and would be disabled", self.same(**{up: (1, (10,), "off")}))
            self.refused("untagged VLAN would change from 1 to 10", self.same(**{up: (10, (1,))}))
            self.refused("untagged VLAN would change from 1 to None", self.same(**{up: (None, (10,))}))

    def test_an_uplink_that_is_not_sure(self):
        self.start(HORACO_UPLINK="0")
        self.refused("HORACO_UPLINK is not set", self.same(p3=(10, ())))
        self.start(HORACO_UPLINK="4")
        self.refused("port 4 (HORACO_UPLINK) has no link", self.same(p3=(10, ())))

    def test_a_protected_port_refuses_the_whole_config(self):
        self.start(HORACO_PROTECT="4-5")
        self.refused("port 4 is in HORACO_PROTECT and would change", self.same(p3=(10, ()), p4=(10, ())))
        self.refused("port 5 is in HORACO_PROTECT", self.same(p5=(1, (), "off")))
        self.assertIs(self.apply(self.same(p3=(10, ()))), True)
        self.start(HORACO_PROTECT="10")
        with self.assertRaisesRegex(ValueError, "HORACO_PROTECT=10: the switch has 9 ports"):
            self.b.read_state()

    def test_what_the_switch_cannot_do(self):
        s, _ = self.start("v200")
        self.refused("no port without an untagged VLAN", self.same(p3=(None, (10,))))
        self.refused("ports [3] would have no VLAN at all", self.same(p3=(None, ())))
        self.refused("more than 32 VLANs", self.same(**{f"p{s.ports}": (1, tuple(range(10, 42)))}), tuple(range(10, 42)))
        text = cfg(9, self.same(p3=(10, ()))) + "".join(f"\nswitch.port.{i}.opmode=aggregate\nswitch.port.{i}.lag=1" for i in (4, 5))
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertIs(self.b.apply(text), False)
        self.assertIn("ports [4, 5] would be in a link aggregation", "\n".join(logs.output))
        self.assertEqual(s.forms, [])

    def test_a_switch_with_an_aggregation(self):
        s, b = self.start()
        b.read_config()
        b._groups = {"Trunk1": {3, 4}}
        live = b.read_config()
        b._groups = {"Trunk1": {3, 4}}
        b._cfg = cfg(9, self.same())
        self.assertIn("ports [3, 4] are in a link aggregation", "; ".join(b.refused(live, live)))

    def test_a_speed_it_does_not_know(self):
        s, _ = self.start()
        s.run["speed"][3] = "5G Full"
        self.refused("ports [3]: their speed setting is not one the agent knows", self.same(p3=(1, (), "off")))
        self.assertIs(self.apply(self.same(p3=(10, ()))), True)     # its VLANs are another form

    def test_a_vlan_name_it_cannot_read(self):
        s, _ = self.start()
        s.run["names"][10] = "\ufffd\ufffd"
        self.refused("the names of VLANs [10] are not UTF-8", self.same(p3=(10, ())))

    def test_an_untested_switch_is_only_read(self):
        for model in (("ZX-AFGW-SWTG218ANS", "V1.9"), ("ZX-SWTGW218AS", "V1.9.2")):
            s, b = self.start()
            s.model = model
            self.assertIs(self.apply(self.same(p3=(10, ()))), True)
            self.assertIn(f"READ-ONLY in spite of HORACO_APPLY=1: writing is not tested on a {model[0]} with firmware {model[1]} and 9 ports", self.log)
            self.assertEqual((s.forms, b.features, b.apply_enabled, b.read_only), ([], {"device-ssh"}, False, True))

    def test_firmware_updated_under_the_agent(self):
        s, b = self.start()
        b.tick()
        s.model = ("ZX-SWTGW218AS", "V9")
        self.assertIs(self.apply(self.same(p3=(10, ()))), True)
        self.assertEqual((s.forms, b.read_only), ([], True))

    def test_dry_run_hold_and_read_only(self):
        for env, result in (({"HORACO_APPLY": "0"}, True), ({"FIRST_PUSH": "hold"}, lifecycle.HELD), ({"HORACO_READ_ONLY": "1"}, True)):
            for kind in KINDS:
                with self.subTest(kind=kind, **env):
                    s, b = self.start(kind, **env)
                    self.assertIs(self.apply(self.same(p3=(10, ()))), result)
                    self.assertEqual((s.forms, s.saves), ([], 0))
                    self.assertEqual("vlan-access" in b.features, "HORACO_READ_ONLY" not in env)
                    self.assertEqual("dry run: would send vlan.cgi" in self.log, "HORACO_APPLY" in env, self.log)
                    self.assertNotIn("REFUSED", self.log)

    def test_a_dry_run_says_what_would_be_refused(self):
        self.start(HORACO_APPLY="0", HORACO_UPLINK="0")
        self.assertIs(self.apply(self.same(p3=(10, ()))), True)
        self.assertIn("this config would be REFUSED: HORACO_UPLINK is not set", self.log)
        self.assertNotIn("would send", self.log)


class Breaking(Case):
    """Something goes wrong at each form of a change in turn."""

    def each(self, how):
        for kind in KINDS:
            for n in itertools.count(1):
                s, b = self.start(kind)
                before = copy.deepcopy(s.run)
                s.strike = {n: how}
                result = self.apply(self.same(p2=(20, ()), p3=(1, (10,)), p4=(1, (), "off")), (10, 20))
                if s.strike:                                # there is no form n
                    self.assertGreater(n, 5)
                    break
                yield s, before, result, s.forms[n - 1][0] == horaco.SAVE
                self.assertEqual(s.bare, [])

    def test_the_connection_ends(self):
        for how in ("lost", "unanswered"):
            for s, before, result, saving in self.each(how):
                self.assertIsNone(result)
                self.assertIn("saving on" if saving else "turning the switch off and on brings them back", self.log)
                if not saving:
                    self.assertEqual((s.saves, s.flash), (0, before))
                s.dead = False                              # the switch is there again, with half the change
                for _ in range(s.lag + 1):                  # the next check is up to a minute later
                    s.page("port.cgi")
                if how == "lost" and len(s.forms) == 1:     # or with none of it, which looks like a restart
                    self.assertIs(self.check(), False)
                    continue
                self.assertIs(self.check(), True)
                self.assertEqual((s.run["on"][4], s.flash), (False, s.run))

    def test_turned_off_and_on_after_a_lockout(self):
        for s, before, _, saving in self.each("unanswered"):
            if saving:
                continue
            s.restart()
            self.assertEqual(s.run, before)
            sent = len(s.forms)
            self.assertIs(self.check(), False)
            self.assertIn("the agent lost the switch while it wrote this config", self.log)
            self.assertIs(self.check(), False)
            self.assertEqual((len(s.forms), s.run), (sent, before))
            self.assertIs(self.apply(self.same(p3=(1, (10,)))), True)       # another config goes through

    def test_a_form_that_does_nothing(self):
        for how in ("nothing", "other page"):
            for s, before, result, saving in self.each(how):
                self.assertIs(result, None if saving else False)
                self.assertEqual((s.saves, s.flash), (0, before))
                if not saving:
                    self.assertEqual(s.run, before)
                    self.assertIn("runs its settings from before the change again", self.log)

    def test_the_switch_restarts(self):
        for s, before, result, saving in self.each("restart"):
            if not saving:
                self.assertIs(result, False)
                self.assertEqual((s.run, s.flash, s.saves), (before, before, 0))

    def test_somebody_else_changes_something(self):
        def theirs(s):
            s.run["names"][77] = "theirs"
            if s.kind == "v1":
                s.run["in"][77] = {5: "T"}
            else:
                s.run["type"][5] = ("Access", 77, set(), set())
        for s, before, result, saving in self.each(theirs):
            if saving:
                continue
            self.assertIsNone(result)
            theirs_too = copy.deepcopy(before)
            s.run, now = theirs_too, s.run
            theirs(s)
            self.assertEqual((now, s.saves), (theirs_too, 0))               # the agent's own changes are undone, theirs are not

    def test_a_change_between_reading_and_writing(self):
        s, b = self.start()
        b.read_config()
        read = b.read_config

        def then():
            out = read()
            s.run["pvid"][5] = 10
            return out
        with mock.patch.object(b, "read_config", then):
            self.assertIsNone(self.apply(self.same(p3=(10, ()))))
        self.assertIn("changed since it was compared", self.log)
        self.assertEqual(s.forms, [])

    def test_a_port_that_never_shows_its_change(self):
        s, _ = self.start()
        s.lag = 10 ** 9
        self.assertIs(self.apply(self.same(p3=(1, (), "off"))), False)
        self.assertEqual([f["state"] for p, f in s.forms if p == "port.cgi"][:2], ["0", "1"])   # switched back although it read "on"
        self.assertEqual(s.saves, 0)


if __name__ == "__main__":
    unittest.main()
