"""Tier 2: the deployed stack on the VPS, and the apps that must keep running."""
import json
import re

import pytest

from conftest import REMOTE, inspect


@pytest.mark.parametrize("name", ["ts-arcane", "arcane"])
def test_container_running_healthy(vps, name):
    c = inspect(vps, name)
    assert c["State"]["Status"] == "running"
    assert c["State"]["Health"]["Status"] == "healthy"
    assert c["RestartCount"] <= 1
    assert c["HostConfig"]["Privileged"] is False


def test_images_are_the_pinned_tags(vps):
    assert inspect(vps, "arcane")["Config"]["Image"].endswith("getarcaneapp/manager:v3.2.1")
    assert inspect(vps, "ts-arcane")["Config"]["Image"] == "tailscale/tailscale:v1.104.7"


def test_compose_project_name(vps):
    out = vps.run("docker inspect -f '{{index .Config.Labels \"com.docker.compose.project\"}}' arcane ts-arcane")
    assert set(out.split()) == {"arcane"}


def test_updater_labels_present(vps):
    for n in ("arcane", "ts-arcane"):
        labels = inspect(vps, n)["Config"]["Labels"]
        assert labels["com.getarcaneapp.arcane.updater"] == "false"
        assert labels["com.getarcaneapp.arcane.update-check"] == "false"


def test_memory_limits(vps):
    assert inspect(vps, "arcane")["HostConfig"]["Memory"] == 512 * 1024 * 1024
    assert inspect(vps, "ts-arcane")["HostConfig"]["Memory"] == 256 * 1024 * 1024


def test_data_mount_on_local_disk_and_private(vps):
    m = [x for x in inspect(vps, "arcane")["Mounts"] if x["Destination"] == "/app/data"]
    assert m and m[0]["Source"] == f"{REMOTE}/data"
    assert vps.run(f"stat -f -c %T {REMOTE}/data") not in {"nfs", "nfs4", "cifs", "smb2", "fuseblk"}
    assert vps.run(f"stat -c '%a %u' {REMOTE}/data") == "700 1000"


def test_stacks_mount_same_absolute_path(vps):
    m = [x for x in inspect(vps, "arcane")["Mounts"] if x["Destination"] == "/opt/stacks"]
    assert m and m[0]["Source"] == "/opt/stacks"


def test_docker_socket_mounted_only_in_arcane(vps):
    assert any(x["Destination"] == "/var/run/docker.sock" for x in inspect(vps, "arcane")["Mounts"])
    assert all("docker.sock" not in x["Source"] for x in inspect(vps, "ts-arcane")["Mounts"])


def test_network_subnet_unique_and_outside_used_ranges(vps):
    nets = json.loads(vps.run("docker network inspect $(docker network ls -q)"))
    mine = [n for n in nets if n["Name"] == "arcane_net"]
    assert mine, "arcane_net missing"
    subs = [c["Subnet"] for n in nets for c in (n["IPAM"]["Config"] or [])]
    assert len(subs) == len(set(subs)), "duplicate docker subnet"
    mysub = mine[0]["IPAM"]["Config"][0]["Subnet"]
    assert not re.match(r"172\.(17|18|19)\.", mysub)
    members = {c["Name"] for c in mine[0]["Containers"].values()}
    assert members == {"arcane", "ts-arcane"}


def test_vps_env_file(vps):
    assert vps.run(f"stat -c '%a %U' {REMOTE}/.env") == "600 ubuntu"
    keys = set(vps.run(f"cut -d= -f1 {REMOTE}/.env").split())
    assert {"ARCANE_ENCRYPTION_KEY", "ARCANE_APP_URL", "TS_HOSTNAME"} <= keys
    # length only, never the value
    assert int(vps.run(f"grep '^ARCANE_ENCRYPTION_KEY=' {REMOTE}/.env | cut -d= -f2- | tr -d '\\n' | wc -c")) >= 32
    assert vps.run(f"grep -c '^ARCANE_APP_URL=https://[a-z0-9-]*\\.[a-z0-9-]*\\.ts\\.net$' {REMOTE}/.env; true").splitlines()[-1] == "1"


def test_vps_env_has_unix_line_endings(vps):
    assert vps.run(f"tr -cd '\\r' < {REMOTE}/.env | wc -c") == "0"


def test_app_url_matches_sidecar_name(vps, arcane_fqdn):
    assert vps.run(f"grep -c '^ARCANE_APP_URL=https://{arcane_fqdn}$' {REMOTE}/.env; true").splitlines()[-1] == "1"


def test_sidecar_online_with_expected_name(vps, sidecar_status, env):
    assert sidecar_status.get("BackendState") == "Running"
    me = sidecar_status["Self"]
    assert me["Online"] is True
    assert me["HostName"] == env.get("TS_HOSTNAME", "arcane") == "arcane"
    assert json.loads(vps.run("tailscale status --json"))["Self"]["HostName"] != me["HostName"]


def test_sidecar_serve_maps_https_to_arcane_service(vps):
    cfg = json.loads(vps.run("docker exec ts-arcane tailscale serve status --json"))
    assert cfg["TCP"]["443"]["HTTPS"] is True
    proxies = [h["Proxy"] for w in cfg["Web"].values() for h in w["Handlers"].values()]
    assert proxies == ["http://arcane:3552"]
    assert not cfg.get("AllowFunnel") or not any(cfg["AllowFunnel"].values())


def test_sidecar_reaches_arcane_by_name(vps):
    rc = vps.run("docker exec ts-arcane wget -q -T 8 -O /dev/null http://arcane:3552/ ; echo $?").splitlines()[-1]
    assert rc == "0"


def test_official_health_command(vps):
    assert vps.run("docker exec arcane ./arcane health --timeout 2s >/dev/null 2>&1; echo $?").splitlines()[-1] == "0"


def test_arcane_logs_show_no_permission_errors(vps):
    logs = vps.run("docker logs arcane 2>&1 | tail -n 400", check=False)
    assert logs.strip(), "no logs"
    assert not re.search(r"permission denied|cannot connect to the docker daemon", logs, re.I)


def test_arcane_page_over_tailnet_tls(vps, arcane_fqdn, arcane_ip):
    """Real TLS check from the VPS: the host reaches the sidecar tailnet IP, certificate verified by name."""
    out = vps.run(f"curl -sS --max-time 40 --retry 3 --retry-delay 5 --resolve {arcane_fqdn}:443:{arcane_ip} "
                  f"-o /dev/null -w '%{{http_code}} %{{ssl_verify_result}}' https://{arcane_fqdn}/")
    code, verify = out.split()
    assert code in {"200", "302"}
    assert verify == "0"


def test_arcane_page_content(vps, arcane_fqdn, arcane_ip):
    body = vps.run(f"curl -sSL --max-time 40 --resolve {arcane_fqdn}:443:{arcane_ip} https://{arcane_fqdn}/")
    assert "arcane" in body.lower()


# ---- Isolation: nothing on the host, nothing public ----

def test_nothing_listens_on_3552_on_host(vps):
    assert vps.run("sudo ss -tlnpH | grep -c ':3552 ' ; true").splitlines()[-1] == "0"


def test_no_published_ports(vps):
    assert vps.run("docker port ts-arcane; docker port arcane; true") == ""


def test_3552_closed_on_tailnet_ip(vps, arcane_ip):
    for port in (3552, 80):
        rc = vps.run(f"curl -sS --max-time 5 -o /dev/null http://{arcane_ip}:{port}/ ; echo $?").splitlines()[-1]
        assert rc != "0", f"port {port} answers on the tailnet IP"


def test_3552_closed_on_sidecar_bridge_ip(vps):
    ip = vps.run("docker inspect -f '{{.NetworkSettings.Networks.arcane_net.IPAddress}}' ts-arcane")
    assert re.fullmatch(r"\d+\.\d+\.\d+\.\d+", ip)
    rc = vps.run(f"curl -sS --max-time 5 -o /dev/null http://{ip}:3552/ ; echo $?").splitlines()[-1]
    assert rc != "0"


def test_no_funnel_on_host_or_sidecar(vps):
    host = vps.run("sudo tailscale serve status --json")
    assert '"AllowFunnel":true' not in host.replace(" ", "")


# ---- Coexistence: existing workloads untouched ----

def test_host_serve_unchanged(vps):
    baseline = json.loads(vps.run(f"sudo cat {REMOTE}/baseline/host-serve.json"))
    now = json.loads(vps.run("sudo tailscale serve status --json"))
    assert now == baseline
    assert "443" in now["TCP"] and "3389" in now["TCP"]
    assert "3552" not in now["TCP"]


def test_existing_apps_running(vps):
    names = vps.run("docker ps --format '{{.Names}}'").split()
    for n in ("vn-stock-scanner", "uptime-kuma", "ts-uptime-kuma"):
        assert n in names, n
    for svc in ("hermes-agent", "uosserver", "tailscaled"):
        assert vps.run(f"systemctl is-active {svc}") == "active", svc


def test_vn_stock_scanner_not_restarted(vps):
    base = vps.run(f"sudo cat {REMOTE}/baseline/vn-stock-scanner.started")
    assert vps.run("docker inspect -f '{{.State.StartedAt}}' vn-stock-scanner") == base


def test_docker_daemon_json_still_absent(vps):
    assert vps.run("test -e /etc/docker/daemon.json && echo yes || echo no") == "no"


def test_host_node_name_unchanged(vps):
    base = vps.run(f"sudo cat {REMOTE}/baseline/host-name.txt")
    assert json.loads(vps.run("tailscale status --json"))["Self"]["HostName"] == base


def test_memory_headroom(vps):
    avail = int(vps.run("free -m | awk '/^Mem:/{print $7}'"))
    assert avail >= 1000, "less than 1 GB available"
