"""Deploy Arcane v3 (Tailscale sidecar, bridge network) to the VPS from the PC. Run from the repo root.

Steps (run in this order):
  python scripts/deploy.py init-env   build the local .env: copies ONLY the OVH_* names and TS_AUTHKEY from project 055
  python scripts/deploy.py audit      read-only checks, saves the host baseline once, creates /opt/arcane and /opt/stacks
  python scripts/deploy.py stage      copy files, write the VPS .env (mode 600, encryption key made on the VPS)
  python scripts/deploy.py sidecar    start ONLY the sidecar, wait for login, write ARCANE_APP_URL from its DNS name
  python scripts/deploy.py up         start Arcane (and the sidecar)
  python scripts/deploy.py drop-key   remove TS_AUTHKEY from the VPS .env
  python scripts/deploy.py status

The VPS is audit-only: no package manager, no firewall, no Docker daemon settings, no host serve changes.
Only `sudo install -d` of /opt/arcane and /opt/stacks plus our own files. Secret values are never printed.
The first admin password file is never read by this project; the owner reads it in their own session.
"""
import json
import re
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "scripts"))
from vps import Vps, load_env  # noqa: E402

SRC_ENV = Path(r"E:\002.Github\055.Unifi_OS\.env")
COPY_KEYS = ["OVH_VPS_IP", "OVH_VPS_USER", "OVH_VPS_SSH_PORT", "OVH_SSH_KEY_PATH", "TS_AUTHKEY"]
R = "/opt/arcane"
COMPOSE = f"docker compose -p arcane --env-file {R}/.env -f {R}/docker/compose.yaml"
STAGE = "/tmp/arcane-stage"
FILES = {
    "docker/compose.yaml": "docker/compose.yaml",
    "docker/ts-config/ts-serve.json": "docker/ts-config/ts-serve.json",
    "scripts/backup_arcane.sh": "scripts/backup_arcane.sh",
    "scripts/arcane-backup.cron": "scripts/arcane-backup.cron",
}


def conn():
    env = load_env(ROOT / ".env")
    return Vps.from_env(env), env


def init_env():
    """Copy only COPY_KEYS from project 055's .env into the local git-ignored .env. Nothing is printed."""
    src = load_env(SRC_ENV)
    dst_path = ROOT / ".env"
    dst = load_env(dst_path)
    added = []
    for k in COPY_KEYS:
        if k not in dst and src.get(k):
            dst[k] = src[k]
            added.append(k)
    dst.setdefault("TS_HOSTNAME", "arcane")
    dst_path.write_text("".join(f"{k}={v}\n" for k, v in dst.items()), encoding="utf-8", newline="\n")
    print("local .env keys:", " ".join(dst), "| added:", " ".join(added) or "none")


def set_env(v, key, value):
    """Set KEY=value in the VPS .env, keeping mode 600. The value travels on stdin, not in the command."""
    v.run(f"umask 077; {{ grep -v '^{key}=' {R}/.env; cat; }} > /tmp/ar.env; "
          f"sudo install -m 600 -o ubuntu -g ubuntu /tmp/ar.env {R}/.env; rm -f /tmp/ar.env", input=f"{key}={value}\n")


def drop_env(v, key):
    v.run(f"umask 077; grep -v '^{key}=' {R}/.env > /tmp/ar.env; "
          f"sudo install -m 600 -o ubuntu -g ubuntu /tmp/ar.env {R}/.env; rm -f /tmp/ar.env")


def audit(v):
    print(v.run("docker ps --format '{{.Names}} {{.Status}}'; systemctl is-active hermes-agent uosserver tailscaled; "
                "free -m | sed -n 2p; df -h / | tail -1; echo '3552 listeners:'; sudo ss -tlnH | grep -c ':3552 '; "
                "echo 'docker subnets:'; docker network inspect $(docker network ls -q) | jq -r '.[].IPAM.Config[]?.Subnet' | tr '\\n' ' '; echo; "
                "echo 'routes:'; ip -4 route | awk '{print $1}' | tr '\\n' ' '; echo; "
                "ls -d /opt/arcane /opt/stacks 2>&1 | tr '\\n' ' '; true"))
    v.run(f"sudo install -d -m 755 -o root -g root {R} && sudo install -d -m 700 -o root -g root {R}/baseline && "
          f"sudo install -d -m 750 -o 1000 -g 1000 /opt/stacks")
    v.run(f"test -f {R}/baseline/host-serve.json || sudo tailscale serve status --json | sudo tee {R}/baseline/host-serve.json >/dev/null; "
          f"test -f {R}/baseline/host-name.txt || tailscale status --json | jq -r .Self.HostName | sudo tee {R}/baseline/host-name.txt >/dev/null; "
          f"test -f {R}/baseline/vn-stock-scanner.started || docker inspect -f '{{{{.State.StartedAt}}}}' vn-stock-scanner | sudo tee {R}/baseline/vn-stock-scanner.started >/dev/null; "
          f"test -f {R}/baseline/free-before.txt || free -m | sudo tee {R}/baseline/free-before.txt >/dev/null; "
          f"test -f {R}/baseline/docker-stats-before.txt || docker stats --no-stream --format '{{{{.Name}}}} {{{{.MemUsage}}}}' | sudo tee {R}/baseline/docker-stats-before.txt >/dev/null")
    print("baseline saved:", v.run(f"sudo ls {R}/baseline").replace("\n", " "))


def stage(v, env):
    v.run(f"rm -rf {STAGE}; mkdir -p {STAGE}/docker/ts-config {STAGE}/scripts")
    for src, dst in FILES.items():
        v.put(str(ROOT / src), f"{STAGE}/{dst}")
    v.run(f"ls {STAGE}/docker/compose.yaml {STAGE}/docker/ts-config/ts-serve.json {STAGE}/scripts/backup_arcane.sh {STAGE}/scripts/arcane-backup.cron >/dev/null")
    # data/ belongs to the Arcane user (PUID 1000), mode 700. ts-state/ and backups/ are root-private.
    v.run(f"sudo install -d -m 755 -o root -g root {R} {R}/docker {R}/docker/ts-config {R}/scripts && "
          f"sudo install -d -m 700 -o 1000 -g 1000 {R}/data && "
          f"sudo install -d -m 700 -o root -g root {R}/ts-state {R}/backups && "
          f"sudo install -d -m 750 -o 1000 -g 1000 /opt/stacks && "
          f"sudo install -m 644 -o root -g root {STAGE}/docker/compose.yaml {R}/docker/compose.yaml && "
          f"sudo install -m 644 -o root -g root {STAGE}/docker/ts-config/ts-serve.json {R}/docker/ts-config/ts-serve.json && "
          f"sudo install -m 755 -o root -g root {STAGE}/scripts/backup_arcane.sh {R}/scripts/backup_arcane.sh && "
          f"sudo install -m 644 -o root -g root {STAGE}/scripts/arcane-backup.cron /etc/cron.d/arcane-backup && "
          f"bash -n {R}/scripts/backup_arcane.sh && rm -rf {STAGE}")
    # VPS .env: created once, with umask 077. The encryption key is generated here and never echoed.
    if v.run(f"test -f {R}/.env && echo yes || echo no") == "no":
        body = f"TS_HOSTNAME={env.get('TS_HOSTNAME', 'arcane')}\nTS_AUTHKEY={env.get('TS_AUTHKEY', '')}\n"
        v.run(f"umask 077; cat > /tmp/ar.env && printf 'ARCANE_ENCRYPTION_KEY=%s\\n' \"$(openssl rand -hex 32)\" >> /tmp/ar.env && "
              f"sudo install -m 600 -o ubuntu -g ubuntu /tmp/ar.env {R}/.env; rm -f /tmp/ar.env", input=body)
    # Convenience copy of the key into the local git-ignored .env, without printing.
    local = ROOT / ".env"
    if "ARCANE_ENCRYPTION_KEY" not in load_env(local):
        line = v.run(f"grep '^ARCANE_ENCRYPTION_KEY=' {R}/.env")
        with open(local, "a", encoding="utf-8", newline="\n") as f:
            f.write(line.strip() + "\n")
    print("stage ok; .env mode", v.run(f"stat -c %a {R}/.env"), "; keys:", v.run(f"cut -d= -f1 {R}/.env | tr '\\n' ' '"))


def sidecar_log(v):
    return v.run("docker logs ts-arcane --tail 60 2>&1 | sed -E 's/tskey-[A-Za-z0-9-]+/tskey-REDACTED/g'", check=False)


def sidecar(v):
    v.run(f"{COMPOSE} pull ts-arcane arcane", timeout=600)
    v.run(f"{COMPOSE} up -d --no-deps ts-arcane", timeout=120)
    st = {}
    for i in range(30):
        out = v.run("docker exec ts-arcane tailscale status --json", check=False)
        try:
            st = json.loads(out)
        except ValueError:
            st = {}
        if st.get("BackendState") == "Running" and (st.get("Self") or {}).get("DNSName"):
            break
        log = sidecar_log(v)
        if i > 6 and re.search(r"invalid key|key.*(expired|revoked|invalid)|unauthorized|requires.*(auth|login)", log, re.I) \
                and st.get("BackendState") in {"NeedsLogin", None, ""}:
            print("AUTH KEY PROBLEM. Log tail:\n" + log[-1500:])
            return False
        time.sleep(4)
    else:
        print("sidecar not Running after 2 min. Log tail:\n" + sidecar_log(v)[-1500:])
        return False
    fqdn = st["Self"]["DNSName"].rstrip(".")
    set_env(v, "ARCANE_APP_URL", f"https://{fqdn}")
    print("sidecar logged in; node:", st["Self"]["HostName"], "; ARCANE_APP_URL written (no port, no slash)")
    return True


def up(v):
    if v.run(f"grep -c '^ARCANE_APP_URL=https://' {R}/.env; true").splitlines()[-1] != "1":
        sys.exit("ARCANE_APP_URL missing: run the sidecar step first")
    v.run(f"{COMPOSE} up -d", timeout=300)
    print(v.run("docker ps --filter name=arcane --format '{{.Names}} {{.Status}}'"))


def drop_key(v):
    drop_env(v, "TS_AUTHKEY")
    print("keys now:", v.run(f"cut -d= -f1 {R}/.env | tr '\\n' ' '"))


def status(v):
    print(v.run(f"{COMPOSE} ps; docker exec ts-arcane tailscale serve status 2>&1 | head -5; true"))


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "status"
    if cmd == "init-env":
        init_env()
        sys.exit(0)
    v, env = conn()
    if cmd == "audit":
        audit(v)
    elif cmd == "stage":
        stage(v, env)
    elif cmd == "sidecar":
        sys.exit(0 if sidecar(v) else 2)
    elif cmd == "up":
        up(v)
    elif cmd == "drop-key":
        drop_key(v)
    elif cmd == "status":
        status(v)
    else:
        sys.exit("unknown command")
