"""The README's tables against the code: every backend is listed, and the feature table says what each one claims."""
import importlib
import os
import re
import unittest

import tests.util
import horaco_more
import settings

COLUMNS = {"Catalyst": "cisco", "RouterOS": "routeros", "SwOS Lite": "swos", "TP-Link": "tplink", "Horaco": "horaco", "Juniper": "junos",
           "EdgeSwitch": "edgeswitch", "ICX": "fastiron"}
# What a backend claims on some of its switches only: "some" in the README.
SOME = {"horaco": horaco_more.FEATURES}
# README row: the capabilities.FEATURES names behind it. Rows without one (port names, mirroring) are not in here.
ROWS = {
    "VLANs, tagged and untagged": {"vlan-access", "vlan-tagging"},
    "Spanning tree": {"stp"},
    "Edge ports, BPDU guard": {"stp-auto-edge", "stp-bpdu-guard"},
    "Loop protection": {"loop-protection"},
    "Link aggregation (LACP)": {"lacp"},
    "IGMP snooping": {"igmp-snooping"},
    "Port isolation": {"isolation"},
    "Storm control": {"storm-control"},
    "Egress rate limits": {"egress-rate-limit"},
    "Jumbo frames": {"jumbo"},
    "DHCP snooping": {"dhcp-snooping"},
    "Port security": {"port-security"},
    "802.1X with RADIUS": {"dot1x"},
    "Voice VLAN (LLDP-MED)": {"lldp-med"},
    "ACL rules by IP address": {"acl-ip"},
    "ACL rules by MAC address": {"acl-mac"},
    "Routing, static routes, DHCP server": {"l3-routing"},
    "QoS profiles": {"qos-profile"},
}


def read(*path):
    with open(os.path.join(tests.util.ROOT, *path)) as fh:
        return fh.read()


def section(text, title):
    return text.split(f"\n## {title}\n", 1)[1].split("\n## ", 1)[0]


def table(text):
    rows = [[c.strip() for c in line.strip("|").split("|")] for line in text.splitlines() if line.startswith("|")]
    return rows[0], rows[2:]


def features(backend):
    """The features set of the backend's class, without making one (that needs a switch's settings)."""
    module = importlib.import_module(backend)
    found = [c.features for c in vars(module).values()
             if isinstance(c, type) and c.__module__ == backend and getattr(c, "features", None)]
    assert len(found) == 1, backend
    return found[0]


class Readme(unittest.TestCase):
    def setUp(self):
        self.readme = read("README.md")

    def test_every_backend_is_in_the_switch_table(self):
        check = settings.BY_NAME["DEVICE_BACKEND"].check
        backends = [f[:-3] for f in os.listdir(os.path.join(tests.util.ROOT, "agent")) if f.endswith(".py")]
        backends = [b for b in backends if self.accepted(check, b)]
        self.assertGreaterEqual(len(backends), 8)
        rows = table(section(self.readme, "Does it work with my switch?"))[1]
        guides = {re.search(r"\(docs/(\w+)\.md", row[-1]).group(1): row[1] for row in rows}
        self.assertEqual(set(guides), set(backends) | {"switch"})
        changes = {b for b in backends if guides[b].startswith("Show and change")}
        self.assertEqual(changes, {b for b in backends if "vlan-access" in features(b)})
        self.assertEqual(changes, set(COLUMNS.values()))

    @staticmethod
    def accepted(check, value):
        try:
            check(value)
        except ValueError:
            return False
        return True

    def test_feature_table_matches_what_the_backends_claim(self):
        head, rows = table(section(self.readme, "Features"))
        self.assertEqual(head[2:], list(COLUMNS))
        rows = {row[0]: row for row in rows}
        self.assertLessEqual(set(ROWS), set(rows))
        for name, needs in ROWS.items():
            for column, backend in COLUMNS.items():
                with self.subTest(row=name, column=column):
                    mark = "–" if not needs <= features(backend) else "some" if needs & SOME.get(backend, set()) else "✅"
                    self.assertEqual(rows[name][head.index(column)], mark)

    def test_links_lead_somewhere(self):
        for target, anchor in re.findall(r"\]\((?!https?:)([^)#]*)(?:#([^)]*))?\)", self.readme):
            with self.subTest(target=target, anchor=anchor):
                path = target or "README.md"
                self.assertTrue(os.path.exists(os.path.join(tests.util.ROOT, path)))
                if anchor:
                    heads = re.findall(r"^#+ (.*)$", read(path), re.M)
                    self.assertIn(anchor, [re.sub(r"[^\w\- ]", "", h.lower()).replace(" ", "-") for h in heads])


if __name__ == "__main__":
    unittest.main()
