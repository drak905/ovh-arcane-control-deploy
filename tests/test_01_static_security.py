"""Tier 1: static checks on the repo. No VPS needed, except the real-value leak scan."""
import ipaddress
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

import pytest
import yaml

from conftest import ROOT, git_files

COMPOSE = ROOT / "docker" / "compose.yaml"
SERVE = ROOT / "docker" / "ts-config" / "ts-serve.json"
SCRIPTS = ROOT / "scripts"
SECRET_FILE = "initial-admin" + "-password"


@pytest.fixture(scope="module")
def compose():
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


def _svc(compose):
    return compose["services"]["arcane"], compose["services"]["ts-arcane"]


def test_compose_name_and_services(compose):
    assert compose["name"] == "arcane"
    assert set(compose["services"]) == {"arcane", "ts-arcane"}


def test_images_pinned_exact(compose):
    arc, ts = _svc(compose)
    assert re.fullmatch(r"(ghcr\.io|docker\.io)/getarcaneapp/manager:v\d+\.\d+\.\d+", arc["image"])
    assert arc["image"].endswith(":v3.1.1")
    assert re.fullmatch(r"tailscale/tailscale:v\d+\.\d+\.\d+", ts["image"])
    text = COMPOSE.read_text(encoding="utf-8")
    assert not re.search(r":(latest|stable|next|v\d+|v\d+\.\d+)\s*$", text, re.M)
    assert "getarcaneapp/arcane" not in text


def test_no_published_ports(compose):
    for name, s in compose["services"].items():
        assert "ports" not in s, f"{name} publishes ports"


def test_network_design_a_bridge_with_fixed_safe_subnet(compose):
    arc, ts = _svc(compose)
    assert "network_mode" not in arc and "network_mode" not in ts
    assert "arcane-net" in (arc["networks"] if isinstance(arc["networks"], list) else arc["networks"].keys())
    assert "arcane-net" in (ts["networks"] if isinstance(ts["networks"], list) else ts["networks"].keys())
    net = compose["networks"]["arcane-net"]
    assert net.get("driver", "bridge") == "bridge"
    subnet = ipaddress.ip_network(net["ipam"]["config"][0]["subnet"])
    for used in ("172.17.0.0/16", "172.18.0.0/16", "172.19.0.0/16", "100." + "64.0.0/10", "10.88.0.0/16"):
        assert not subnet.overlaps(ipaddress.ip_network(used)), used
    assert subnet.is_private and subnet.prefixlen >= 16


def test_sidecar_has_no_hostname_that_shadows_the_arcane_service(compose):
    _, ts = _svc(compose)
    assert "hostname" not in ts
    assert ts["environment"]["TS_HOSTNAME"].startswith("${TS_HOSTNAME:-arcane")


def test_trusted_proxies_is_the_network_subnet(compose):
    arc, _ = _svc(compose)
    subnet = compose["networks"]["arcane-net"]["ipam"]["config"][0]["subnet"]
    assert arc["environment"]["ARCANE_TRUSTED_PROXIES"] == subnet


def test_ordering_and_healthchecks(compose):
    arc, ts = _svc(compose)
    assert arc["depends_on"]["ts-arcane"]["condition"] == "service_healthy"
    assert arc["healthcheck"]["test"] == ["CMD", "./arcane", "health", "--timeout", "2s"]
    assert arc["healthcheck"]["start_period"] == "15s"
    assert "9002/healthz" in " ".join(ts["healthcheck"]["test"])
    assert ts["environment"]["TS_ENABLE_HEALTH_CHECK"] in (True, "true")
    assert ts["environment"]["TS_LOCAL_ADDR_PORT"] == "127.0.0.1:9002"


def test_least_privilege(compose):
    text = COMPOSE.read_text(encoding="utf-8")
    assert "SYS_MODULE" not in text
    for name, s in compose["services"].items():
        assert not s.get("privileged"), name
        assert s.get("network_mode") != "host", name
        assert s.get("pid") != "host", name
    arc, ts = _svc(compose)
    assert ts["cap_add"] == ["NET_ADMIN"]
    assert "cap_add" not in arc
    assert ts["devices"] == ["/dev/net/tun:/dev/net/tun"]
    assert arc.get("cgroup") == "host"


def test_docker_socket_only_on_arcane(compose):
    arc, ts = _svc(compose)
    assert "/var/run/docker.sock:/var/run/docker.sock" in arc["volumes"]
    assert "docker.sock" not in json.dumps(ts)


def test_arcane_mounts_and_paths(compose):
    arc, _ = _svc(compose)
    assert "/opt/arcane/data:/app/data" in arc["volumes"]
    assert "/opt/stacks:/opt/stacks" in arc["volumes"]
    assert arc["environment"]["ARCANE_PROJECTS_DIRECTORY"] == "/opt/stacks"


def test_arcane_environment(compose):
    arc, ts = _svc(compose)
    e = arc["environment"]
    assert str(e["ARCANE_ANALYTICS_ENABLED"]).lower() == "false"
    assert e["ARCANE_ENCRYPTION_KEY"].startswith("${ARCANE_ENCRYPTION_KEY")
    assert e["ARCANE_APP_URL"].startswith("${ARCANE_APP_URL")
    assert "JWT_SECRET" not in e
    for bad in ("ARCANE_VULNERABILITY_SCAN_ENABLED", "ARCANE_AUTO_UPDATE", "ARCANE_ALLOW_CLI_PASSWORD_RESET",
                "ARCANE_ALLOW_CLI_MFA_RESET"):
        assert str(e.get(bad, "false")).lower() == "false", bad
    # Design A: Serve must resolve `arcane` through Docker DNS. Tailscale DNS would replace resolv.conf and break that.\n    assert str(ts["environment"]["TS_ACCEPT_DNS"]).lower() == "false"
    assert str(ts["environment"]["TS_USERSPACE"]).lower() == "false"
    assert ts["environment"]["TS_HOSTNAME"].startswith("${TS_HOSTNAME:-arcane")


def test_updater_labels_on_both(compose):
    for s in _svc(compose):
        labels = s["labels"]
        labels = dict(x.split("=", 1) for x in labels) if isinstance(labels, list) else labels
        assert str(labels["com.getarcaneapp.arcane.updater"]).lower() == "false"
        assert str(labels["com.getarcaneapp.arcane.update-check"]).lower() == "false"


def test_resource_and_log_limits(compose):
    arc, ts = _svc(compose)
    assert arc["mem_limit"] == "512m"
    assert ts["mem_limit"] == "256m"
    for s in (arc, ts):
        assert s["restart"] == "unless-stopped"
        assert s["logging"]["options"]["max-size"] == "10m"
        assert str(s["logging"]["options"]["max-file"]) == "5"


def test_serve_config_directory_mount(compose):
    _, ts = _svc(compose)
    assert "./ts-config:/config:ro" in ts["volumes"]
    assert not any(v.endswith("ts-serve.json:/config/ts-serve.json:ro") for v in ts["volumes"])
    assert ts["environment"]["TS_SERVE_CONFIG"] == "/config/ts-serve.json"


def test_serve_json_proxies_to_arcane_service_and_never_funnel():
    cfg = json.loads(SERVE.read_text(encoding="utf-8"))
    assert cfg["TCP"]["443"]["HTTPS"] is True
    handlers = next(iter(cfg["Web"].values()))["Handlers"]
    assert handlers["/"]["Proxy"] == "http://arcane:3552"

    def walk(o):
        if isinstance(o, dict):
            for k, v in o.items():
                if k == "AllowFunnel":
                    vals = list(v.values()) if isinstance(v, dict) else [v]
                    assert all(x is False for x in vals), "AllowFunnel must never be true"
                walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(cfg)
    assert "AllowFunnel" in cfg


def test_gitignore_blocks_secrets_and_state():
    probes = [".env", ".env.local", "a.key", "a.pem", "arcane.db", "arcane.db-wal", "ts-state/x", "backups/x",
              "data/x", "reports/x", "x.tar.gz", "tailscale-state/x", SECRET_FILE, "data/" + SECRET_FILE]
    for p in probes:
        r = subprocess.run(["git", "check-ignore", "-q", p], cwd=ROOT)
        assert r.returncode == 0, f"{p} is not ignored"
    r = subprocess.run(["git", "check-ignore", "-q", ".env.example"], cwd=ROOT)
    assert r.returncode == 1, ".env.example must stay tracked"


def test_env_never_tracked():
    assert ".env" not in {p.name for p in git_files()}


def test_line_endings_lf_and_gitattributes():
    attrs = (ROOT / ".gitattributes").read_text(encoding="utf-8")
    assert "eol=lf" in attrs
    cfg = subprocess.run(["git", "config", "--local", "core.autocrlf"], cwd=ROOT, capture_output=True, text=True).stdout.strip()
    assert cfg == "false"
    bad = []
    for p in list(ROOT.glob("docker/**/*")) + list(ROOT.glob("scripts/*")) + list(ROOT.glob("tests/*.py")) + list(ROOT.glob("*.toml")) + [ROOT / "README.md"]:
        if p.is_file() and p.suffix in {".sh", ".yaml", ".json", ".cron", ".py", ".toml", ".md"}:
            if b"\r" in p.read_bytes():
                bad.append(p.name)
    assert not bad, f"CR found in {bad}"


def test_backup_script_hardening():
    sh = SCRIPTS / "backup_arcane.sh"
    text = sh.read_text(encoding="utf-8")
    assert text.startswith("#!/usr/bin/env bash")
    for needle in ("umask 077", "mktemp -d", "trap ", "integrity_check", "flock", "-mtime", ".backup", "chmod 600",
                   f"--exclude={SECRET_FILE}", "arcane-*.tar.gz"):
        assert needle in text, needle
    assert "ARCANE_ENCRYPTION_KEY" not in text and ".env" not in text, "the key must never go into a backup"
    bash = shutil.which("bash")
    if bash:
        assert subprocess.run([bash, "-n", str(sh)], capture_output=True).returncode == 0


def test_cron_file():
    c = (SCRIPTS / "arcane-backup.cron").read_text(encoding="utf-8")
    assert re.search(r"^30 3 \* \* \* root /opt/arcane/scripts/backup_arcane\.sh", c, re.M)
    assert c.endswith("\n") and "\r" not in c


def test_scripts_never_read_the_admin_password_file():
    for p in SCRIPTS.glob("*"):
        for n, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
            if SECRET_FILE in line:
                assert "--exclude" in line or line.lstrip().startswith("#"), f"{p.name}:{n}"


def test_scripts_stay_in_scope():
    """No package manager, firewall, daemon.json, prune, `compose config`, or other stacks' compose projects."""
    forbidden = [r"apt(-get)?\s+(install|upgrade|update)", r"\bufw\b", r"daemon\.json", r"\bprune\b",
                 r"docker\s+system", r"unattended", r"winget", r"paramiko", r"docker\s+compose\b[^\n]*\sconfig(\s|$)",
                 r"kuma\.db", r"gh\s+repo\s+create", r"git\s+push"]
    for p in SCRIPTS.glob("*"):
        text = p.read_text(encoding="utf-8")
        for pat in forbidden:
            assert not re.search(pat, text), f"{p.name} matches {pat}"
        for line in text.splitlines():
            if re.search(r"compose", line):
                assert not re.search(r"uptime-kuma|vn-stock-scanner", line), f"{p.name}: compose touches another stack"


def test_no_custom_domain_leftovers():
    for p in ROOT.rglob("*"):
        if ".git" in p.parts or ".venv" in p.parts:
            continue
        assert "caddy" not in p.name.lower(), p.name


def test_env_example_has_no_values():
    for line in (ROOT / ".env.example").read_text(encoding="utf-8").splitlines():
        if line.startswith(("TS_AUTHKEY=", "ARCANE_ENCRYPTION_KEY=")):
            assert line.endswith("="), "example must hold no value"


def _gitleaks(*args):
    exe = shutil.which("gitleaks")
    if not exe:
        pytest.skip("gitleaks not installed")
    return subprocess.run([exe, *args, "--no-banner", "--redact", "-c", str(ROOT / ".gitleaks.toml")],
                          cwd=ROOT, capture_output=True, text=True)


def test_gitleaks_working_tree_clean():
    assert _gitleaks("dir", ".").returncode == 0, "gitleaks found something in the working tree"


def test_gitleaks_history_clean():
    if subprocess.run(["git", "rev-parse", "HEAD"], cwd=ROOT, capture_output=True).returncode != 0:
        pytest.skip("no commits yet")
    assert _gitleaks("git", ".").returncode == 0, "gitleaks found something in history"


def _scan_text(text):
    exe = shutil.which("gitleaks")
    if not exe:
        pytest.skip("gitleaks not installed")
    with tempfile.TemporaryDirectory() as d:
        (Path(d) / "x.txt").write_text(text + "\n", encoding="utf-8")
        return subprocess.run([exe, "dir", d, "--no-banner", "--redact", "-c", str(ROOT / ".gitleaks.toml")],
                              capture_output=True, text=True).returncode


def test_gitleaks_rules_catch_sample_leaks():
    """Positive control: strings are built at run time so this file itself stays clean."""
    samples = [
        "tskey-" + "auth-" + "kABCDEF1234567-" + "abcdefghijklmnopqrstuvwxyz",
        "host: tail" + "1234.ts" + ".net",
        "ip: 100." + "101.12.34",
        "ip6: fd7a:" + "115c:a1e0:ab12::1",
        "ARCANE_ENCRYPTION" + "_KEY=" + "0123456789abcdef" * 4,
        "ARCANE_ENCRYPTION" + "_KEY: 'hex:" + "0123456789abcdef" * 4 + "'",
    ]
    for s in samples:
        assert _scan_text(s) == 1, "a rule did not fire for a sample"


def test_gitleaks_allows_placeholders():
    ok = ("https://arcane.<tailnet>.ts" + ".net and https://example.ts" + ".net and 100.100.100.100\n"
          "ARCANE_ENCRYPTION" + "_KEY: ${ARCANE_ENCRYPTION" + "_KEY:?missing}\n"
          "ARCANE_ENCRYPTION" + "_KEY=${ARCANE_ENCRYPTION" + "_KEY}\n")
    assert _scan_text(ok) == 0


def test_real_values_absent_from_tracked_files(env, vps):
    """Real VPS IP, tailnet suffix, account name, auth key and encryption key must not appear in tracked files."""
    needles = {"vps_ip": env.get("OVH_VPS_IP", ""), "enc_key": env.get("ARCANE_ENCRYPTION_KEY", ""),
               "authkey": env.get("TS_AUTHKEY", "")}
    try:
        st = json.loads(vps.run("tailscale status --json", timeout=40))
        needles["tailnet_suffix"] = (st.get("MagicDNSSuffix") or "").strip()
        needles["tailnet_name"] = ((st.get("CurrentTailnet") or {}).get("Name") or "").strip()
        uid = str((st.get("Self") or {}).get("UserID", ""))
        needles["account"] = (((st.get("User") or {}).get(uid) or {}).get("LoginName") or "").strip()
        needles["host_ip"] = next(iter((st.get("Self") or {}).get("TailscaleIPs") or []), "")
    except Exception:
        pytest.skip("VPS not reachable, could only check the IP")
    needles = {k: v for k, v in needles.items() if len(v) >= 4}
    assert needles.get("vps_ip"), "no VPS IP to check"
    hits = []
    for p in git_files():
        if not p.is_file():
            continue
        data = p.read_text(encoding="utf-8", errors="ignore").lower()
        for k, v in needles.items():
            if v.lower() in data:
                hits.append(f"{p.name}:{k}")
    assert not hits, f"real values found: {hits}"
