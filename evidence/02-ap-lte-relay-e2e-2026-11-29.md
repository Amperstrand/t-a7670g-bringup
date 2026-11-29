# Example 02 end-to-end verification — 2026-11-29

Client: bench Android phone over adb. Firmware: this example, flashed
2026-11-29 (3/3 flash regions hash-verified).

| Step | Result |
|---|---|
| Phone associates with `T-A7670G-AP` | DHCP lease `192.168.4.2/24` |
| `ping 8.8.8.8` through the chain | 3/3 received, ~99 ms avg |
| Carrier resolver (109.247.114.4) reachable | ping 2/2, ~101 ms |
| `curl http://<httpbin-ipv4>/ip -H 'Host: httpbin.org'` | `{"origin": "46.46.245.194"}` |
| `curl http://<ifconfig-ipv4>/ -H 'Host: ifconfig.me'` | `46.46.245.194` |
| Host control (the bench LAN's own egress) | `2001:4641:...` (IPv6 — a different network entirely) |

The phone's traffic exits via the SIM's carrier (Telia CGNAT public IP
`46.46.245.194`), not the local network:
phone → AP (192.168.4.1) → NAPT → PPP → LTE → internet, proven at both
L3 (ICMP) and L7 (HTTP origin identity, two independent services).

Android note: the phone's system resolver refused hostname lookups on
the unvalidated open network (Android validates the network via DNS —
chicken-and-egg); raw-IP traffic worked throughout. See the README
"Client notes" section. This is exactly why the full tollgate firmware
runs a DNS hijack on port 53.

Console-side boot evidence: `02-ap-lte-relay-boot-2026-11-29.log` —
LTE registered, `PPP GOT IP 100.67.204.215`, NAPT enabled, DNS relay
`109.247.114.4`, HTTP self-test through the SIM at 132 Kbps, one stable
boot banner.
