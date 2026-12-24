"""Capability bitmaps in the inform, computed from what the backend really does (docs/protocol.md, "Capabilities").

The controller stores the device's own fw_caps, hw_caps and switch_caps and offers a feature only to a device that
claims it; a claim the backend cannot honour shows a control that silently does nothing. Every bit here is claimed
only for a feature in the backend's `features` set (see FEATURES), and a bit with no feature behind it is never
sent. Never claimed: fw_caps UTERM (the UI's debug console is a WebRTC session the controller asks the device to
build, cmd build-ssh-session, not the device's SSH server), firmware updates (nothing is installed), SNMP. Some
claims are counts, not bits (switch ACL rules, layer 3 interfaces and routes): LIMITS names the feature each count
belongs to, and a count is sent only while its feature is claimed.

Bit names and values are from unifi-emu's catalog/capability_bits.json (MIT; NOTICE), which reads them
out of the Network application (10.4.57 and 10.6.106). Only the families a switch uses are carried over.
"""

# fw_caps (top level)
FW_SSH = 1                     # the device's SSH login takes the site's credentials (users.N.*)
FW_STA_STAT = 2
FW_UTERM = 4                   # the UI's debug terminal: never claimed
FW_FWUPDATE = 32
FW_LAG = 128
FW_SHA512_PASSWORD = 1024      # users.N.password may be a SHA-512 crypt hash
FW_HTTPS_UPGRADE = 2048
FW_SNMP = 8192
FW_SNMPV3 = 16384
FW_FIRMWARE_VERIFICATION_SHA256_SUM = 67108864
FW_LLDP = 1073741824

# switch_caps.feature_caps
SW_L3_ROUTING = 1
SW_DOT1X = 2
SW_PORT_ISOLATION = 4
SW_STORM_CONTROL = 8
SW_LLDP_MED = 16
SW_EGRESS_RATE_LIMIT = 32
SW_STP = 64
SW_DHCP_SNOOPING = 128
SW_IGMP_SNOOPING = 256
SW_PORT_SECURITY = 512
SW_LACP = 8192
SW_FORWARD_ERROR_CORRECTION = 65536
SW_JUMBO = 524288
SW_KEEPALIVE_LOOP_PROTECTION = 1048576
SW_PROAV_QOS = 8388608         # the port editor's QoS profiles (Pro AV)
SW_IGMP_SNOOPING_ADVANCED = 67108864

# Stacking (experiment, docs/protocol.md "Stacking"): claimed only by the simulated switch with DEVICE_STACK_UNITS
# above 1, through stack_claim(), so no backend's `features` can name it.
SW_STACKING = 134217728        # switch_caps.feature_caps
STACK_CAPS = 139042888         # switch_caps.stack_caps: copied from firmware, not understood
MAX_STACK_UNIT = 4             # switch_caps.max_stack_unit
STACK_MAX_AGGREGATES = 32      # a stack's max_aggregate_sessions is capped here

# switch_caps.feature_caps2
SW2_LINK_DEBOUNCE = 1

# switch_caps.stp_caps
STP_BPDU_GUARD = 1
STP_AUTO_EDGE = 2
STP_PORT_COST = 8

# switch_caps.storm_control_caps
STORM_IN_PERCENTAGE = 1

# switch_caps.vlan_caps (the controller assumes 7 for a device that sends none)
VLAN_QOS = 1
VLAN_ACCESS = 2
VLAN_TAGGING = 4

# switch_caps.igmp_snoop_caps
IGMP_UNK_MROUTER = 1
IGMP_FLD_RSV_MCAST = 2
IGMP_QUERY_INTERVAL = 4
IGMP_FST_LV_PER_PRT = 8

# hw_caps
HW_LCM = 8                     # the front touch screen of a USW Pro
HW_RPS = 16                    # redundant power supply port

# sys_error_caps
SYSERR_OVERHEATING = 2
SYSERR_FAN_ISSUE = 4
SYSERR_PSU_ISSUE = 8

# What a backend can name in its `features`, and the bits each one earns.
FEATURES = {
    "device-ssh": ("fw_caps", FW_SSH | FW_SHA512_PASSWORD),   # devauth.py: users.N.* with SHA-512/256/MD5 crypt
    "stp": ("feature_caps", SW_STP),
    "stp-bpdu-guard": ("stp_caps", STP_BPDU_GUARD),
    "stp-auto-edge": ("stp_caps", STP_AUTO_EDGE),
    "storm-control": ("feature_caps", SW_STORM_CONTROL),
    "storm-control-percent": ("storm_control_caps", STORM_IN_PERCENTAGE),
    "isolation": ("feature_caps", SW_PORT_ISOLATION),
    "port-security": ("feature_caps", SW_PORT_SECURITY),
    "lacp": ("feature_caps", SW_LACP),
    "jumbo": ("feature_caps", SW_JUMBO),
    "dhcp-snooping": ("feature_caps", SW_DHCP_SNOOPING),
    "dot1x": ("feature_caps", SW_DOT1X),                     # cisco_dot1x.py: RADIUS servers, per-port control
    "igmp-snooping": ("feature_caps", SW_IGMP_SNOOPING),
    # Per-VLAN fast leave, the querier's address, flood-unknown and multicast router ports: without this bit the
    # controller sends igmp_fastleave=false and an empty igmp_querier whatever is set, and no igmp_mroute_port.
    "igmp-snooping-advanced": ("feature_caps", SW_IGMP_SNOOPING_ADVANCED),
    # switch.multicast.flood_known_protocols; the Catalyst backend does not claim it (docs/cisco.md, "Multicast").
    "igmp-flood-known-protocols": ("igmp_snoop_caps", IGMP_FLD_RSV_MCAST),
    "vlan-access": ("vlan_caps", VLAN_ACCESS),
    "vlan-tagging": ("vlan_caps", VLAN_TAGGING),
    "overheating": ("sys_error_caps", SYSERR_OVERHEATING),   # the inform's `overheating` comes from real sensors
    "lldp-med": ("feature_caps", SW_LLDP_MED),               # switch.port.N.lldpmed.*, and the Voice VLAN with it
    "egress-rate-limit": ("feature_caps", SW_EGRESS_RATE_LIMIT),   # switch.port.N.egress_rate_limit_kbps
    "loop-protection": ("feature_caps", SW_KEEPALIVE_LOOP_PROTECTION),   # switch.port.N.keepalive; Re-enable
    # Layer 3: networks routed on the switch and its static routes (switch.routing_interface.N.*), with the counts
    # max_l3_intf and max_static_routes (a real USW Pro Aggregation claims 64 and 256 beside this bit).
    "l3-routing": ("feature_caps", SW_L3_ROUTING),
    # Switch ACL rules (Policy Table, switch.acl.ip.N.* / switch.acl.mac.N.*) have no bit: the counts
    # max_custom_ip_acls and max_custom_mac_acls are the claim, and a count of 0 keeps that kind of rule away.
    "acl-ip": (None, 0),
    # Offered to every switch, so without a bit: a backend names them to have them translated (portcfg.limit()).
    "port-speed": (None, 0),
    "mirror": (None, 0),
    "acl-mac": (None, 0),
    # The port editor's QoS profiles (per-port DSCP/CoS matching, remarking and queues), with the counts
    # max_qos_profiles and max_class_maps. The Catalyst cannot honour them (docs/cisco.md, "QoS"); the simulated
    # switch can claim them for captures.
    "qos-profile": ("feature_caps", SW_PROAV_QOS),
}

# Counts in switch_caps and the feature each belongs to: sent only while it is claimed and above 0.
LIMITS = {
    "max_aggregate_sessions": "lacp",
    "max_mirror_sessions": None,
    "max_vlan_count": None,
    "max_l3_intf": "l3-routing",
    "max_static_routes": "l3-routing",
    "max_custom_ip_acls": "acl-ip",
    "max_custom_mac_acls": "acl-mac",
    "max_qos_profiles": "qos-profile",
    "max_class_maps": "qos-profile",
}

SWITCH_FIELDS = ("feature_caps", "feature_caps2", "stp_caps", "storm_control_caps", "vlan_caps", "igmp_snoop_caps")


def bits(features):
    """{field: OR of the bits the features earn} for every field FEATURES can fill (0 when none)."""
    unknown = set(features) - set(FEATURES)
    if unknown:
        raise ValueError(f"unknown features {sorted(unknown)}")
    out = dict.fromkeys(set(f for f, _ in FEATURES.values() if f) | set(SWITCH_FIELDS), 0)
    for name in features:
        field, value = FEATURES[name]
        if field:
            out[field] |= value
    return out


def inform_fields(features, **limits):
    """The inform's top-level capability fields for a backend with these features and limits (LIMITS names the
    keys). A limit of 0, or one whose feature is not claimed, leaves its key out of switch_caps."""
    b = bits(features)
    unknown = set(limits) - set(LIMITS)
    if unknown:
        raise ValueError(f"unknown limits {sorted(unknown)}")
    switch = {k: b[k] for k in SWITCH_FIELDS}
    for key, feature in LIMITS.items():
        value = limits.get(key, 0)
        if value and (feature is None or feature in features):
            switch[key] = value
    return {"fw_caps": b["fw_caps"], "fw2_caps": 0, "fw3_caps": 0, "hw_caps": 0, "sys_error_caps": b["sys_error_caps"],
            "switch_caps": switch}


def stack_claim(fields):
    """inform_fields()'s result with the stacking claim added."""
    switch = fields["switch_caps"]
    switch["feature_caps"] |= SW_STACKING
    switch.update(stack_caps=STACK_CAPS, max_stack_unit=MAX_STACK_UNIT)
    return fields


def names(field, value):
    """The FEATURES names whose bits are all set in value (for logs and tests)."""
    return sorted(n for n, (f, v) in FEATURES.items() if f == field and value & v == v)
