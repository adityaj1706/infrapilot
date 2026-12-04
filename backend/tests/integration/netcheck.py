"""What "no network" means inside the sandbox container, as a pure check.

Docker Desktop's VM kernel creates placeholder tunnel interfaces (tunl0, gre0,
sit0, ...) in every network namespace. They are down and have no address, so
they cannot carry traffic. The rule is therefore not "only lo exists" but:
no interface other than lo is up or has an address, and there is no default
route. The DNS and TCP probes check the same thing from the outside.
"""
from __future__ import annotations

from typing import Any

# Runs inside the container (python -c). Reads /sys and /proc only; no tools needed.
NET_PROBE = r"""
import fcntl, json, socket, struct
IFF_UP, SIOCGIFADDR = 0x1, 0x8915
ifs = {}
for _, name in socket.if_nameindex():
    flags = int(open(f"/sys/class/net/{name}/flags").read(), 16)
    ipv4 = None
    s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        packed = fcntl.ioctl(s.fileno(), SIOCGIFADDR, struct.pack("256s", name[:15].encode()))
        ipv4 = socket.inet_ntoa(packed[20:24])
    except OSError:
        pass  # no IPv4 address
    finally:
        s.close()
    ifs[name] = {"up": bool(flags & IFF_UP), "ipv4": ipv4, "ipv6": []}
try:
    for line in open("/proc/net/if_inet6"):
        parts = line.split()
        if parts[-1] in ifs:
            ifs[parts[-1]]["ipv6"].append(parts[0])
except FileNotFoundError:
    pass  # IPv6 disabled
routes = [l.split()[0] for l in open("/proc/net/route").read().splitlines()[1:] if l.split()[1] == "00000000"]
try:
    routes += [l.split()[-1] for l in open("/proc/net/ipv6_route")
               if l.split()[0] == "0" * 32 and l.split()[1] == "00" and l.split()[-1] != "lo"]
except FileNotFoundError:
    pass
out = {"interfaces": ifs, "default_routes": routes}
for label, fn in [
    ("dns", lambda: socket.getaddrinfo("registry.terraform.io", 443)),
    ("tcp", lambda: socket.create_connection(("1.1.1.1", 443), timeout=5)),
]:
    try:
        fn()
        out[label] = "ok"
    except OSError as exc:
        out[label] = f"failed: {exc}"
print(json.dumps(out))
"""


def isolation_problems(probe: dict[str, Any]) -> list[str]:
    """Every reason the probed namespace could reach a network; [] means isolated."""
    problems = []
    for name, state in probe["interfaces"].items():
        if name == "lo":
            continue
        if state["up"]:
            problems.append(f"{name} is up")
        if state["ipv4"] or state["ipv6"]:
            problems.append(f"{name} has an address")
    problems += [f"default route via {dev}" for dev in probe["default_routes"]]
    for label in ("dns", "tcp"):
        if not probe[label].startswith("failed"):
            problems.append(f"{label} succeeded")
    return problems
