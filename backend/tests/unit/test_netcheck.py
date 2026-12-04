"""The sandbox network-isolation rule, checked on recorded and made-up probes."""
from __future__ import annotations

import copy

import pytest

from tests.integration.netcheck import isolation_problems

DOWN = {"up": False, "ipv4": None, "ipv6": []}
# Recorded on Docker Desktop (Apple Silicon), 2026-12-04: placeholder tunnels, all down.
ISOLATED = {
    "interfaces": {"lo": {"up": True, "ipv4": "127.0.0.1", "ipv6": ["0" * 31 + "1"]},
                   **{n: dict(DOWN) for n in ("tunl0", "gre0", "gretap0", "sit0", "ip6tnl0")}},
    "default_routes": [],
    "dns": "failed: [Errno -3] Temporary failure in name resolution",
    "tcp": "failed: [Errno 101] Network is unreachable",
}


def test_down_placeholder_interfaces_are_isolated():
    assert isolation_problems(ISOLATED) == []


@pytest.mark.parametrize(("change", "problem"), [
    (lambda p: p["interfaces"].update(eth0={"up": True, "ipv4": "172.17.0.2", "ipv6": []}), "eth0 is up"),
    (lambda p: p["interfaces"]["tunl0"].update(up=True), "tunl0 is up"),
    (lambda p: p["interfaces"]["gre0"].update(ipv4="10.0.0.5"), "gre0 has an address"),
    (lambda p: p["interfaces"]["sit0"]["ipv6"].append("fe80" + "0" * 28), "sit0 has an address"),
    (lambda p: p["default_routes"].append("eth0"), "default route via eth0"),
    (lambda p: p.update(dns="ok"), "dns succeeded"),
    (lambda p: p.update(tcp="ok"), "tcp succeeded"),
])
def test_any_way_out_is_reported(change, problem):
    probe = copy.deepcopy(ISOLATED)
    change(probe)
    assert problem in isolation_problems(probe)
