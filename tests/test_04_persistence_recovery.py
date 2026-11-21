"""Tier 4: restarts, recreate without an auth key, and database integrity."""
import json
import time

from conftest import COMPOSE, REMOTE


def wait_healthy(vps, names, secs):
    end = time.time() + secs
    while time.time() < end:
        out = vps.run("docker inspect -f '{{.State.Health.Status}}' " + " ".join(names), check=False).split()
        if len(out) == len(names) and all(x == "healthy" for x in out):
            return True
        time.sleep(3)
    return False


def https_ok(vps, fqdn, ip, secs=90):
    """Whole path: tailnet IP -> sidecar TLS -> Serve -> http://arcane:3552."""
    end = time.time() + secs
    while time.time() < end:
        out = vps.run(f"curl -sS --max-time 15 --resolve {fqdn}:443:{ip} -o /dev/null -w '%{{http_code}}' https://{fqdn}/", check=False)
        if out.endswith("200") or out.endswith("302"):
            return True
        time.sleep(3)
    return False


def table_count(vps):
    return int(vps.run(f"sudo sqlite3 -readonly {REMOTE}/data/arcane.db 'select count(*) from sqlite_master;'"))


def test_auth_key_removed_after_first_login(vps):
    """Run after the first successful login. `deploy.py drop-key` removes the key from the VPS .env."""
    assert vps.run(f"grep -c '^TS_AUTHKEY=.' {REMOTE}/.env; true").splitlines()[-1] == "0"
    assert vps.run(f"stat -c %a {REMOTE}/.env") == "600"


def test_restart_sidecar_alone_recovers(vps, arcane_fqdn, arcane_ip):
    """Review item 4: restarting ts-arcane (for example from the Arcane UI) must not strand Arcane."""
    vps.run("docker restart ts-arcane", timeout=120)
    assert wait_healthy(vps, ["ts-arcane", "arcane"], 120)
    assert https_ok(vps, arcane_fqdn, arcane_ip)


def test_restart_arcane_alone_recovers(vps, arcane_fqdn, arcane_ip):
    vps.run("docker restart arcane", timeout=120)
    assert wait_healthy(vps, ["arcane"], 120)
    assert https_ok(vps, arcane_fqdn, arcane_ip)


def test_force_recreate_both_without_auth_key(vps, arcane_fqdn, arcane_ip):
    before = table_count(vps)
    vps.run(f"{COMPOSE} up -d --force-recreate", timeout=240)
    assert wait_healthy(vps, ["ts-arcane", "arcane"], 180)
    assert https_ok(vps, arcane_fqdn, arcane_ip, 120)
    assert table_count(vps) == before > 0


def test_node_identity_survives_recreate(vps, env):
    st = json.loads(vps.run("docker exec ts-arcane tailscale status --json"))
    assert st["Self"]["HostName"] == "arcane"
    assert st["BackendState"] == "Running"


def test_sqlite_integrity(vps):
    assert vps.run(f"sudo test -f {REMOTE}/data/arcane.db && echo yes || echo no") == "yes"
    assert vps.run(f"sudo sqlite3 -readonly {REMOTE}/data/arcane.db 'PRAGMA integrity_check;'") == "ok"


def test_ts_state_persisted_and_private(vps):
    assert vps.run(f"sudo stat -c %a {REMOTE}/ts-state") in {"700", "750"}
    assert int(vps.run(f"sudo find {REMOTE}/ts-state -type f | wc -l")) > 0


def test_other_stacks_untouched_by_recreate(vps):
    base = vps.run(f"sudo cat {REMOTE}/baseline/vn-stock-scanner.started")
    assert vps.run("docker inspect -f '{{.State.StartedAt}}' vn-stock-scanner") == base
