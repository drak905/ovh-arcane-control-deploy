"""Tier 3: from the PC, over Tailscale, plus public-WAN and tailnet-IP negative checks.

Skips with a reason when the PC is not on the tailnet or uses an exit node.
The tests never change the PC's Tailscale settings.
"""
import ipaddress
import socket

import pytest
import requests

from conftest import pc_tailscale


@pytest.fixture(scope="module")
def pc():
    st = pc_tailscale()
    if not st or st.get("BackendState") != "Running":
        pytest.skip("PC Tailscale is not Running; start it and re-run tier 3")
    if st.get("ExitNodeStatus") or any(p.get("ExitNode") for p in (st.get("Peer") or {}).values()):
        pytest.skip("PC uses an exit node; run `tailscale set --exit-node=` and re-run tier 3")
    return st


@pytest.fixture
def fqdn(pc, request):
    """Resolved after `pc`, so a stopped PC Tailscale skips instead of erroring."""
    return request.getfixturevalue("arcane_fqdn_remote")


def _closed(host, port, secs=8):
    s = socket.socket()
    s.settimeout(secs)
    try:
        return s.connect_ex((host, port)) != 0
    finally:
        s.close()


def test_domain_resolves_to_cgnat(pc, fqdn):
    ip = ipaddress.ip_address(socket.gethostbyname(fqdn))
    assert ip in ipaddress.ip_network("100." + "64.0.0/10")


def test_https_valid_certificate(pc, fqdn):
    r = requests.get(f"https://{fqdn}/", timeout=45, verify=True)
    assert r.status_code == 200
    assert "arcane" in r.text.lower()


def test_health_endpoint_over_tailnet(pc, fqdn):
    r = requests.get(f"https://{fqdn}/api/health", timeout=45, verify=True)
    assert r.status_code == 200


def test_plain_http_3552_closed_on_tailnet_name(pc, fqdn):
    assert _closed(fqdn, 3552)


def test_plain_http_3552_closed_on_tailnet_ip(pc, fqdn):
    assert _closed(socket.gethostbyname(fqdn), 3552)


def test_public_ip_3552_closed(pc, env):
    assert _closed(env["OVH_VPS_IP"], 3552)
