"""Tier 5: backup, retention, restore test, cron entry, and a probe from inside Kuma (read-only)."""
import json

from conftest import REMOTE


def test_backup_script_installed_root_owned(vps):
    assert vps.run(f"stat -c '%U %a' {REMOTE}/scripts/backup_arcane.sh") in {"root 755", "root 750", "root 700"}
    vps.run(f"bash -n {REMOTE}/scripts/backup_arcane.sh")


def _backup(vps):
    return vps.run(f"sudo {REMOTE}/scripts/backup_arcane.sh", timeout=180).splitlines()[-1]


def test_backup_runs_and_archive_is_valid(vps):
    path = _backup(vps)
    assert path.startswith(f"{REMOTE}/backups/arcane-") and path.endswith(".tar.gz")
    assert vps.run(f"sudo stat -c %a {path}") == "600"
    names = vps.run(f"sudo tar -tzf {path}").splitlines()
    assert any(n.endswith("arcane.db") for n in names)


def test_archive_excludes_secrets(vps):
    path = _backup(vps)
    names = " ".join(vps.run(f"sudo tar -tzf {path}").splitlines())
    assert "initial-admin" + "-password" not in names
    assert not any(n.rstrip("/").endswith("/.env") or n == ".env" for n in names.split())
    assert "-wal" not in names and "-shm" not in names


def test_restore_test_unpacks_and_database_is_intact(vps):
    """Unpack the newest archive into a temp folder and check the copy, never the live data."""
    path = _backup(vps)
    out = vps.run(f"d=$(mktemp -d) && sudo tar -xzf {path} -C $d && "
                  f"for db in $(sudo find $d -name '*.db'); do echo $(basename $db) $(sudo sqlite3 -readonly $db 'PRAGMA integrity_check;') "
                  f"$(sudo sqlite3 -readonly $db 'select count(*) from sqlite_master;'); done; sudo rm -rf $d")
    rows = [l.split() for l in out.splitlines()]
    assert rows and any(r[0] == "arcane.db" for r in rows)
    for name, check, tables in rows:
        assert check == "ok", name
        assert int(tables) > 0, name


def test_retention_removes_only_old_arcane_archives(vps):
    b = f"{REMOTE}/backups"
    vps.run(f"sudo touch -d '40 days ago' {b}/arcane-19990101-000000.tar.gz {b}/other-old.txt")
    _backup(vps)
    assert vps.run(f"sudo test -e {b}/arcane-19990101-000000.tar.gz && echo yes || echo no") == "no"
    assert vps.run(f"sudo test -e {b}/other-old.txt && echo yes || echo no") == "yes"
    vps.run(f"sudo rm -f {b}/other-old.txt")


def test_backup_dir_private_and_no_temp_leftovers(vps):
    assert vps.run(f"sudo stat -c %a {REMOTE}/backups") in {"700", "750"}
    assert vps.run(f"sudo ls {REMOTE}/backups | grep -c partial ; true").splitlines()[-1] == "0"


def test_backup_lock_prevents_overlap(vps):
    rc = vps.run(f"sudo bash -c 'exec 9>{REMOTE}/backups/.backup.lock; flock -n 9 && {REMOTE}/scripts/backup_arcane.sh >/dev/null 2>&1; echo $?' ; true")
    assert rc.splitlines()[-1] == "1"


def test_cron_entry_installed(vps):
    assert vps.run("stat -c '%U %a' /etc/cron.d/arcane-backup") == "root 644"
    body = vps.run("cat /etc/cron.d/arcane-backup")
    assert "\r" not in body
    assert "30 3 * * * root /opt/arcane/scripts/backup_arcane.sh" in body


def node_fetch(vps, url):
    js = f"fetch('{url}',{{signal:AbortSignal.timeout(20000)}}).then(r=>console.log(r.status)).catch(e=>console.log('ERR '+(e.cause&&e.cause.code||e.message)))"
    return vps.run(f"docker exec uptime-kuma node -e \"{js}\"", timeout=60)


def test_tailnet_name_resolves_from_kuma(vps):
    """Read-only probe inside the Kuma container: this is the path a Kuma HTTPS monitor would use."""
    host = json.loads(vps.run("docker exec ts-arcane tailscale status --json"))["Self"]["DNSName"].rstrip(".")
    js = f"require('dns').lookup('{host}',(e,a)=>console.log(e?'ERR '+e.code:a))"
    assert vps.run(f"docker exec uptime-kuma node -e \"{js}\"").startswith("100.")


def test_arcane_health_probe_from_kuma(vps):
    host = json.loads(vps.run("docker exec ts-arcane tailscale status --json"))["Self"]["DNSName"].rstrip(".")
    assert node_fetch(vps, f"https://{host}/api/health") == "200"
