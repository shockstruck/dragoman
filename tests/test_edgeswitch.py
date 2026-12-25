"""Reading with the EdgeSwitch backend (agent/edgeswitch.py, docs/edgeswitch.md; test_edgeswitch_write.py has the rest). The fixtures keep the layout of output
recorded on EdgeSwitches with firmware 1.7, 1.8 and 1.12 and on a Broadcom ICOS switch, whose command line it shares, and of
Ubiquiti's command reference (docs/edgeswitch.md, "Proven, and not"), with made-up values. The switch is a small SSH server."""
import asyncio
import os
import tempfile
import threading
import unittest
from unittest import mock

import tests.util  # noqa: F401  (puts agent/ on the path)
import asyncssh

import edgeswitch
import portcfg
from tests.test_portcfg import cfg

HERE = os.path.join(os.path.dirname(__file__), "fixtures", "edgeswitch")
PORTS = [f"0/{n}" for n in range(1, 17)]
ANSWERS = {"show port all": "port", "show interfaces description": "description", "show interfaces status all": "status",
           "show port-channel all": "lag", "show interfaces switchport": "switchport", "show interface counters": "counters",
           "show mac-addr-table": "mac", "show spanning-tree mst port summary 0 all": "stp",
           "show lldp remote-device all": "lldp", "show sysinfo": "sysinfo", "show version": "version",
           "show vlan brief": "vlan", "show spanning-tree": "spanning", "show environment": "environment",
           "show fiber-ports optics-info all": "optics_info", "show fiber-ports optics all": "optics", "show process cpu": "cpu"}


def text(name):
    with open(os.path.join(HERE, f"{name}.txt")) as fh:
        return edgeswitch.clean(fh.read())


class Parsing(unittest.TestCase):
    def test_ports(self):
        got = edgeswitch.ports(text("port"))
        self.assertEqual(list(got), PORTS)      # no aggregation
        self.assertEqual(got["0/1"], {"enabled": True, "up": True, "speed": 10000, "full": True, "type": ""})
        self.assertEqual((got["0/14"]["speed"], got["0/14"]["full"], got["0/3"]["type"]), (100, False, "PC Mbr"))
        self.assertEqual((got["0/12"]["enabled"], got["0/12"]["up"], got["0/12"]["speed"]), (False, False, 0))
        for bad in ("nothing here", text("port").replace("Admin", "Adxxx")):
            with self.assertRaises(edgeswitch.CliError):
                edgeswitch.ports(bad)

    def test_a_name_longer_than_the_status_table_shows(self):
        got = edgeswitch.names(text("description"), text("status"))
        self.assertEqual((got["0/1"], got["0/2"], got["0/14"]),
                         ("nas", "", "printer in the hall with a very long description"))
        self.assertEqual(edgeswitch.names("", text("status"))["0/14"], "printer in the hall with a v")

    def test_cages(self):
        self.assertEqual(edgeswitch.cages(PORTS, text("version"), ""), set(PORTS[:12]))
        many = [f"0/{n}" for n in range(1, 53)]
        for model, copper, count in (("ES-16-150W", 16, 18), ("ES-24-250W", 24, 26), ("ES-24-Lite", 24, 26),
                                     ("ES-48-500W", 48, 52), ("ES-8-150W", 8, 10), ("EP-S16", 16, 18)):
            with self.subTest(model):
                got = edgeswitch.cages(many[:count], f"Machine Model........ {model}", "")
                self.assertEqual(got, set(many[copper:count]))
        self.assertEqual(edgeswitch.cages(PORTS, "", text("status")), set(PORTS[:12]))   # by the module instead

    def test_counters(self):
        got = edgeswitch.counters(text("counters"))
        self.assertEqual(got["0/1"], {
            "rx_bytes": 765022677409544, "rx_multicast": 859758, "rx_broadcast": 2859, "rx_packets": 1062556590925,
            "tx_bytes": 722190810166867, "tx_multicast": 325147, "tx_broadcast": 888988, "tx_packets": 1011813436436})
        self.assertEqual(set(got), set(PORTS))

    def test_clients(self):
        got = edgeswitch.macs(text("mac"), {"3/1": "0/3"})
        self.assertEqual({p: [(m["mac"], m["vlan"], m["static"]) for m in ms] for p, ms in got.items()},
                         {"0/1": [("02:00:00:00:0a:01", 1, False)], "0/14": [("02:00:00:00:0a:04", 20, True)],
                          "0/3": [("02:00:00:00:0a:02", 10, False), ("02:00:00:00:0a:03", 20, False)]})

    def test_spanning_tree_neighbours_aggregations_uptime(self):
        got = edgeswitch.spanning(text("stp"), text("spanning"))
        self.assertEqual((got["0/1"], got["0/2"], got["0/13"], got["0/16"]),
                         ((True, "designated", "forwarding"), (True, "alternate", "discarding"), (False, None, None),
                          (True, "root", "forwarding")))
        self.assertEqual([(n["chassis_id"], n["local_port_idx"], n["port_id"]) for n in edgeswitch.neighbours(text("lldp"), PORTS)],
                         [("02:00:00:00:0C:00", 3, "Gi0/1"), ("02:00:00:00:0B:00", 16, "02:00:00:00:0B:31")])
        narrow = """Local
Interface RemID    Chassis ID                            Port ID                          System Name
------- -------    --------------------                  ------------------               ------------------
0/6
0/7        2       02:00:00:00:0D:00                     02:00:00:00:0D:11
"""     # as the command reference prints it: a heading wider than its dashes
        self.assertEqual([(n["local_port_idx"], n["port_id"]) for n in edgeswitch.neighbours(narrow, PORTS)],
                         [(7, "02:00:00:00:0D:11")])
        self.assertEqual(edgeswitch.lags(text("lag")), {"3/1": ["0/3", "0/4"]})
        self.assertEqual(edgeswitch.uptime(text("sysinfo")), 174 * 86400 + 19 * 3600 + 51)
        self.assertIsNone(edgeswitch.uptime(""))

    def test_spanning_tree_of_a_switch_without_the_port_summary(self):
        got = edgeswitch.spanning("", text("spanning"))
        self.assertEqual(got, {"0/1": (True, "designated", "forwarding"), "0/2": (True, "alternate", "discarding"),
                               "0/3": (True, "designated", "forwarding"), "0/4": (True, "designated", "forwarding"),
                               "0/14": (True, "designated", "forwarding"), "0/16": (True, "root", "forwarding")})
        second = text("spanning") + text("spanning").replace("MST0", "MST1").replace("Discarding", "Forwarding")
        self.assertEqual(edgeswitch.spanning("", second), got)      # instance 0 counts

    def test_temperature_and_fans(self):
        self.assertEqual(edgeswitch.environment(text("environment")),
                         {"has_temperature": True, "general_temperature": 42, "has_fan": True, "fan_level": 48})
        self.assertEqual(edgeswitch.environment(text("environment").partition("Fan Duty")[0]),
                         {"has_temperature": True, "general_temperature": 42})
        self.assertEqual(edgeswitch.environment(""), {})

    def test_optics(self):
        got = edgeswitch.optics(text("optics_info"), text("optics"))
        self.assertEqual(list(got), ["0/1", "0/3", "0/5", "0/7", "0/10", "0/11"])
        self.assertEqual(got["0/11"], {
            "sfp_found": True, "sfp_vendor": "AVAGO", "sfp_part": "AFBR-709ASMZ-E2", "sfp_serial": "SN0011", "sfp_rev": "G4.2",
            "sfp_compliance": "10GBASE-SR", "sfp_temperature": 36.1, "sfp_voltage": 3.292, "sfp_current": 5.3, "sfp_txpower": -2.289,
            "sfp_rxpower": -2.369})
        self.assertEqual(got["0/10"], {"sfp_found": True, "sfp_vendor": "FINISAR CORP.", "sfp_part": "FCBG110SD1C05", "sfp_serial": "SN0010",
                                       "sfp_rev": "A", "sfp_compliance": "DAC"})
        self.assertEqual((got["0/5"]["sfp_txpower"], "sfp_rxpower" in got["0/5"]), (-3.004, False))
        self.assertEqual(edgeswitch.optics("", text("optics")), {})

    def test_vlans_of_every_mode(self):
        got = edgeswitch.switchport(text("switchport"))
        self.assertEqual(got["0/1"], (1, {10, 20}, ""))
        self.assertEqual(got["0/2"], (None, {10}, ""))               # general, untagged in nothing
        self.assertEqual(got["0/5"], (10, set(), ""))                # access
        self.assertEqual(got["0/6"], (10, {1, 20, 21}, ""))          # trunk
        self.assertEqual(got["0/7"], (1, portcfg.ALL, ""))
        self.assertIn("sent tagged", got["0/8"][2])
        self.assertIn("VLANs 10 untagged", got["0/9"][2])
        self.assertEqual(got["0/10"], (None, {20}, "sends VLANs 1 untagged, but takes no untagged frames"))
        self.assertEqual(edgeswitch.vlans(text("vlan")), {1, 10, 20})
        self.assertIsNone(edgeswitch.vlans(""))
        wrapped = text("switchport").replace("General Mode Tagged VLANs: 10,20\n", "General Mode Tagged VLANs: 10,\n20\n", 1)
        self.assertEqual(edgeswitch.switchport(wrapped)["0/1"], got["0/1"])
        for bad in ("nothing here", text("switchport").replace("Mode: Access", "Mode: Private")):
            with self.assertRaises(edgeswitch.CliError):
                edgeswitch.switchport(bad)

    def test_config(self):
        got = edgeswitch.config(PORTS + ["0/99"], edgeswitch.ports(text("port")),
                                edgeswitch.names(text("description"), text("status")), edgeswitch.lags(text("lag")),
                                edgeswitch.spanning(text("stp"), ""), edgeswitch.switchport(text("switchport")), None)
        p = got.ports
        self.assertEqual((p[1].name, p[1].native, p[1].tagged, p[1].stp, p[1].odd), ("nas", 1, {10, 20}, True, ""))
        self.assertEqual((p[12].enabled, p[13].stp, p[3].odd, p[17].odd),
                         (False, False, "in link aggregation 3/1", "not found on the switch"))

    def test_port_lists(self):
        self.assertEqual(edgeswitch.expand("0/1-3,0/9"), ["0/1", "0/2", "0/3", "0/9"])
        for bad in ("", "1-3", "3/1", "0/3-1", "1/0/1", "0/1,0/1"):
            with self.subTest(bad), self.assertRaises(ValueError):
                edgeswitch.expand(bad)

    def test_pager_leaves_nothing_behind(self):
        self.assertEqual(edgeswitch.clean("one\r\n--More-- or (q)uit\r                  \rtwo\r\n"), "one\ntwo\n")


class Switch:
    """An SSH server that answers as an EdgeSwitch does, in a thread with an event loop of its own."""

    def __init__(self, enable=None, pages=False, refuse=(), again=False):
        self.enable, self.pages, self.refuse, self.again, self.typed, self.asked = enable, pages, refuse, again, [], 0
        self.loop, ready = asyncio.new_event_loop(), threading.Event()

        async def serve():
            class Server(asyncssh.SSHServer):
                def begin_auth(self, username):
                    return True

                def password_auth_supported(self):
                    return True

                def validate_password(self, username, password):
                    return (username, password) == ("reader", "secret")
            self.server = await asyncssh.create_server(
                Server, "127.0.0.1", 0, server_host_keys=[asyncssh.generate_private_key("ssh-rsa", key_size=2048)],
                process_factory=self._shell, line_editor=False)
            self.port = self.server.sockets[0].getsockname()[1]
            ready.set()
        self.loop.create_task(serve())
        threading.Thread(target=self.loop.run_forever, daemon=True).start()
        ready.wait(10)

    async def _shell(self, p):
        sign, asking, held, line = ">", False, [], ""

        def prompt():
            p.stdout.write(f"\r\n(UBNT EdgeSwitch) {sign}")
        prompt()
        try:
            while (ch := await p.stdin.read(1)):
                if held:
                    p.stdout.write("\r" + " " * 20 + "\r" + held.pop(0))
                    if held:
                        p.stdout.write("--More-- or (q)uit")
                    else:
                        prompt()
                    continue
                if ch != "\n":
                    line += ch
                    continue
                cmd, line = line, ""
                if asking:
                    self.asked += 1
                    if cmd == self.enable:
                        asking, sign = False, "#"
                    elif self.again:
                        p.stdout.write("\r\nPassword:")
                        continue
                    else:
                        asking = False
                    prompt()
                    continue
                self.typed.append(cmd)
                p.stdout.write(cmd + "\r\n")
                if cmd == "enable":
                    if self.enable:
                        asking = True
                        p.stdout.write("Password:")
                        continue
                    sign = "#"
                elif cmd in self.refuse or cmd not in ANSWERS and cmd != "terminal length 0":
                    p.stdout.write("                 ^\r\n% Invalid input detected at '^' marker.\r\n")
                elif cmd in ANSWERS:
                    with open(os.path.join(HERE, f"{ANSWERS[cmd]}.txt")) as fh:
                        out = fh.read().replace("\n", "\r\n")
                    if self.pages:
                        lines = out.splitlines(True)
                        held = ["".join(lines[i:i + 20]) for i in range(0, len(lines), 20)]
                        p.stdout.write(held.pop(0))
                        if held:
                            p.stdout.write("--More-- or (q)uit")
                            continue
                    else:
                        p.stdout.write(out)
                prompt()
        except (asyncssh.Error, OSError):
            pass
        p.exit(0)

    def close(self):
        self.loop.call_soon_threadsafe(self.server.close)


class Reading(unittest.TestCase):
    def backend(self, switch, **env):
        self.addCleanup(switch.close)
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        env = {"EDGESWITCH_HOST": "127.0.0.1", "EDGESWITCH_PORT": str(switch.port), "EDGESWITCH_USER": "reader",
               "EDGESWITCH_PW": "secret", **env}
        with mock.patch.dict(os.environ, env):
            return edgeswitch.EdgeSwitchBackend(d.name)

    def test_what_the_controller_gets(self):
        b = self.backend(Switch())
        rows, system, lldp, env = b.read_state()
        self.assertEqual(b.ports, PORTS)
        self.assertEqual([(rows[i]["up"], rows[i]["speed"], rows[i]["enable"], rows[i]["media"], rows[i]["stp_state"])
                          for i in (0, 1, 11, 12, 13, 15)],
                         [(True, 10000, True, "SFP+", "forwarding"), (True, 10000, True, "SFP+", "discarding"),
                          (False, 0, False, "SFP+", "disabled"), (True, 1000, True, "10GE", "disabled"),
                          (True, 100, True, "10GE", "forwarding"), (True, 10000, True, "10GE", "forwarding")])
        self.assertEqual([r["mac_table_count"] for r in rows[:5]], [1, 0, 2, 0, 0])   # the aggregation's on its first port
        self.assertEqual((rows[0]["name"], rows[1]["name"], rows[0]["rx_bytes"]), ("nas", "0/2", 765022677409544))
        self.assertNotIn("rx_errors", rows[0])
        # A module without a link, an empty cage, a link the module list does not have, a copper port
        self.assertEqual([rows[i].get("sfp_found") for i in (4, 5, 1, 13)], [True, False, True, None])
        self.assertEqual((rows[2]["sfp_vendor"], rows[2]["sfp_temperature"]), ("FINISAR CORP.", 26.1))
        self.assertEqual((len(lldp), system["uptime"], env["general_temperature"]), (2, 15102051, 42))

    def test_firmware_that_refuses_the_spanning_tree_summary(self):
        b = self.backend(Switch(refuse=("show spanning-tree mst port summary 0 all",)))
        rows = b.read_state()[0]
        self.assertEqual([(rows[i]["stp_role"], rows[i]["stp_state"]) for i in (0, 1, 11, 15)],
                         [("designated", "forwarding"), ("alternate", "discarding"), ("disabled", "disabled"),
                          ("root", "forwarding")])

    def test_an_aggregation_is_shown_on_a_port_that_is_up(self):
        b = self.backend(Switch())
        answers = {c: text(f) for c, f in ANSWERS.items()}
        answers["show port all"] = answers["show port all"].replace("10G Full   Up", "           Down")
        answers["show port all"] = answers["show port all"].replace("0/4       PC Mbr Enable    Auto D                Down",
                                                                    "0/4       PC Mbr Enable    Auto D     10G Full   Up  ")
        with mock.patch.object(b, "_get", return_value=answers):
            self.assertEqual([r["mac_table_count"] for r in b.read_state()[0][2:4]], [0, 2])

    def test_enable_with_a_password_and_a_pager(self):
        s = Switch(enable="topsecret", pages=True, refuse=("terminal length 0",))
        b = self.backend(s, EDGESWITCH_ENABLE_PW="topsecret")
        self.assertEqual(len(b.read_state()[0]), 16)
        self.assertEqual(b.read_config().ports[1].tagged, {10, 20})
        for word, env in (("enable refused", {"EDGESWITCH_ENABLE_PW": "wrong"}), ("EDGESWITCH_ENABLE_PW", {})):
            with self.subTest(word), self.assertRaisesRegex(ValueError, word):
                self.backend(s, **env).read_state()

    def test_a_wrong_enable_password_is_sent_once(self):
        s = Switch(enable="topsecret", again=True)
        with self.assertRaisesRegex(ValueError, "enable refused"):
            self.backend(s, EDGESWITCH_ENABLE_PW="wrong").read_state()
        self.assertEqual(s.asked, 1)

    def test_commands_the_switch_does_not_have(self):
        s = Switch(refuse=set(ANSWERS) - {"show port all", "show interfaces switchport"})
        b = self.backend(s)
        with self.assertLogs("dragoman", "INFO") as logs:
            rows, system, lldp, _ = b.read_state()
        self.assertIn("show version: % Invalid input detected", "\n".join(logs.output))
        self.assertEqual((rows[0]["up"], rows[0]["speed"], rows[0]["name"], system, lldp), (True, 10000, "0/1", {}, []))
        self.assertNotIn("rx_bytes", rows[0])
        self.assertNotIn("sfp_vendor", rows[0])
        self.assertIsNone(b.read_config().vlans)
        with self.assertRaisesRegex(ValueError, "show port all: % Invalid input"):
            self.backend(Switch(refuse=("show port all",))).read_state()

    def test_nothing_but_reading_is_ever_sent(self):
        s = Switch()
        b = self.backend(s, EDGESWITCH_READ_ONLY="1")
        with self.assertLogs("dragoman", "INFO") as logs:
            self.assertTrue(b.apply(cfg({1: {"status": "disabled", "name": "changed"}})))
        said = "\n".join(logs.output)
        self.assertIn("NOT SENDING (read-only)", said)
        self.assertIn("port 1: name nas, wanted changed", said)
        self.assertNotIn("guard", said)          # not read, so not compared
        self.assertTrue(s.typed)
        for typed in s.typed:
            self.assertRegex(typed, r"^(show .*|enable|terminal length 0)$")
        for bad in ("configure", "show version\nreload", "reload", "show port all | begin x", "write memory",
                    "terminal length 24", "clear counters"):
            with self.subTest(bad), self.assertRaises(edgeswitch.CliError):
                edgeswitch.Cli(mock.Mock())._send(bad)
