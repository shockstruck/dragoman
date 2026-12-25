# Packaging dragoman-switch into an OpenWrt image

What goes on the switch (`docs/switch.md` has what the agent does):

| File on the switch | From |
|---|---|
| `/usr/bin/dragoman-switch` (mode 0755) | the build below |
| `/etc/init.d/dragoman` (mode 0755) | `etc/init.d/dragoman` here: a procd service, restarted 15 s after a crash, its output in the system log |
| `/etc/config/dragoman` | `etc/config/dragoman` here: dry run (`apply '0'`), with placeholders for the controller's address and the MAC |

The binary comes with each release, by the switch's processor (`uname -m`, and `DISTRIB_ARCH` in `/etc/openwrt_release`):

| Release file | For |
|---|---|
| `dragoman-switch-linux-mips-softfloat` | big-endian MIPS: every Realtek switch OpenWrt supports (`mips_24kc`, `mips_4kec`) |
| `dragoman-switch-linux-mipsle-softfloat` | little-endian MIPS (`mipsel_...`) |
| `dragoman-switch-linux-armv7` | 32-bit ARMv7 with an FPU: a `DISTRIB_ARCH` that names one (`arm_cortex-a7_neon-vfpv4`, `arm_cortex-a9_vfpv3-d16`) |
| `dragoman-switch-linux-armv7-softfloat` | 32-bit ARMv7 without one, or whose OpenWrt kernel leaves it off: a bare `arm_cortex-a9` (`bcm53xx`, such as the Meraki MX64 and MX65) |
| `dragoman-switch-linux-arm64` | 64-bit ARM (`aarch64_...`) |

Only the first has run on a switch. To build it, from `switch/` (Go 1.27; `docs/switch.md`, "Building and testing", for the
others):

    CGO_ENABLED=0 GOOS=linux GOARCH=mips GOMIPS=softfloat go build -trimpath -ldflags="-s -w" -o dragoman-switch ./cmd/dragoman-switch

To see what the agent makes of a switch before installing anything, copy the binary to `/tmp` (RAM: gone after a reboot)
and run `/tmp/dragoman-switch -probe`, which changes nothing.

**Room.** The binary takes about 1.5 MB of an image. On a board with 16 MB of flash or less check the image's size, or the
free space `-probe` prints, first.

With the OpenWrt build system or the Image Builder, put the files under the build's `files/` directory, which is
copied onto the image's root as it is:

    files/usr/bin/dragoman-switch
    files/etc/init.d/dragoman
    files/etc/config/dragoman

and replace `CONTROLLER_IP`, `SWITCH_MAC` and `UPLINK_PORT` in `files/etc/config/dragoman` first, or on the switch afterwards. A
file under `files/etc/config/` replaces the image's default; `/etc/config/dragoman` is not one OpenWrt ships, so
nothing is lost. For a sysupgrade to keep the agent's state (`/etc/dragoman/`: losing it forgets the adoption), list
it in `files/etc/sysupgrade.conf`; check that `sysupgrade -l` on the switch lists `/etc/config/dragoman` as well, and
add it there too if not.

For the controller's per-port edge setting, copy `patches/ustp/` here to `package/network/services/ustp/patches/` in the
OpenWrt tree before building; without them the agent does not offer that setting, nor spanning tree off on one port, which
the second patch adds.

For an RTL930x, apply the patches in `patches/realtek/` here in the OpenWrt tree (`patch -p1`), in the order of their numbers, before
building. Without 0001 the switch routes with its processor (`docs/switch.md`, "Routing in the chip"), without 0002 it limits
only broadcast storms, without 0003 it takes no QoS profiles, and without 0004 do not set `option dhcp_guarding '1'`: the DHCP servers you
name would not be heard. Without 0005 it takes no MAC ACL rules. All five ran on an RTL9302D, on OpenWrt main 5706a14 (2026-12-24), which
they are made for.

Add `ustp` to the image's packages too: with it the switch runs RSTP (OpenWrt's ustpd), without it the kernel's
slower STP. Storm control, port mirroring and egress rate limits need tc and its modules in the image: add `tc-tiny kmod-sched-core kmod-sched-flower
kmod-sched-act-police` to the image's packages (`DEVICE_PACKAGES`, or the Image Builder's `PACKAGES`). Without them
the agent logs each rule it could not add and the rest works. ACL rules, blocked clients and DHCP snooping need the
same three; link aggregation (`option lag '1'`) needs `kmod-bonding`, and QoS profiles (`option qos '1'`) `kmod-sched-ets`.

The init system starts a service only once it is enabled, which is two links: `etc/rc.d/S99dragoman` and
`etc/rc.d/K10dragoman`, both to `../init.d/dragoman` (`START` and `STOP` in the script). Add them under `files/` to
have the image start the agent on first boot, or enable it on the switch:

    /etc/init.d/dragoman enable
    /etc/init.d/dragoman start
    logread -e dragoman

On a running switch the same three files can be copied in place (`scp -O`, as the switch runs dropbear without an SFTP
server) and the service enabled the same way.

The binary contains the Go standard library (BSD 3-Clause, https://go.dev/LICENSE), unifi-emu (MIT) and
golang/snappy (BSD 3-Clause), whose notices are in the repository's `NOTICE`.
