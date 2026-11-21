# Arcane v3 on a VPS, reachable only over Tailscale

Arcane is a web control center for Docker: logs, restart, exec into a container, compose stacks. It runs in Docker next to a Tailscale sidecar. The sidecar joins your tailnet and serves Arcane at `https://arcane.<tailnet>.ts.net` with a real certificate. Nothing is published on the host, so there is no public port.

**Arcane equals root on the VPS.** It mounts the Docker socket. Anyone who signs in with exec or deploy rights can start a privileged container that mounts `/`, and from there read every secret on the box and stop services. A socket proxy does not change that. Keep one admin account, turn on passkey MFA, stay tailnet-only, and never add other users.

Uptime Kuma (separate project) is the alerting tool. Arcane is the repair tool. Kuma alerts, you open Arcane, you fix.

## Network design (A)

`ts-arcane` and `arcane` sit on one named bridge network `arcane_net` (fixed subnet `172.20.0.0/24`, outside the ranges Docker already uses here). Tailscale Serve proxies `https://arcane.<tailnet>.ts.net` to `http://arcane:3552`.

- Restarting either container does not strand the other (a shared network namespace would).
- Port 3552 exists only on the bridge. It is not on the host and not on the tailnet IP.
- Two details that matter: the sidecar has `TS_ACCEPT_DNS=false` (otherwise Tailscale rewrites `resolv.conf` and Serve cannot resolve the name `arcane`), and it has no `hostname:` key (otherwise `arcane` resolves to the sidecar itself).

## Layout

| Path | What it is |
| --- | --- |
| `docker/compose.yaml` | `ts-arcane` (Tailscale) and `arcane` (v3.1.1), pinned images, labels that exclude both from auto update |
| `docker/ts-config/ts-serve.json` | Serve: HTTPS 443 to `http://arcane:3552`. Funnel is off |
| `scripts/deploy.py` | From the PC: `init-env`, `audit`, `stage`, `sidecar`, `up`, `drop-key`, `status` |
| `scripts/backup_arcane.sh` | Daily 03:30 backup, run by `/etc/cron.d/arcane-backup` as root |
| `tests/` | Five pytest tiers (below) |

## Setup

1. In the Tailscale admin console, turn on MagicDNS and HTTPS Certificates.
2. `python -m venv .venv`, then `.venv\Scripts\pip install --no-cache-dir -r requirements.txt`.
3. `python scripts/deploy.py init-env` (copies only the `OVH_*` names and `TS_AUTHKEY` from project 055's `.env`).
4. Deploy, in order: `audit`, `stage`, `sidecar`, `up`, `drop-key`.
   - `audit` only reads, saves a baseline, and creates `/opt/arcane` and `/opt/stacks`. The VPS needs no apt, no firewall change, no daemon setting.
   - `stage` copies the files and creates the VPS `.env` (mode 600). The encryption key is generated on the VPS and never printed.
   - `sidecar` starts only the sidecar, waits for the login, reads its DNS name and writes `ARCANE_APP_URL`.
   - `up` starts Arcane. `drop-key` removes `TS_AUTHKEY` from the VPS `.env` (the node state survives, tier 4 proves it).

## First sign-in (the owner, in their own session)

Nothing in this repo reads the first admin password. Run this yourself over SSH or Remote Desktop:

```
sudo cat /opt/arcane/data/initial-admin-password
```

Open the exact URL `https://arcane.<tailnet>.ts.net` (passkeys only work on that origin), sign in as `arcane`, change the password at once, register two passkeys (PC and phone), save the 10 recovery codes, then turn MFA on. If the password file is still there afterwards, delete it.

## What Arcane can and cannot do here

- Existing apps (`uptime-kuma`, `ts-uptime-kuma`, `vn-stock-scanner`): view, logs, restart, stop, exec. It cannot edit their compose files, because those live outside `/opt/stacks`. Do not mount more folders to change that.
- New apps: put them in `/opt/stacks` and manage them from Arcane.
- UniFi OS (Podman) and Hermes (systemd) are not Docker containers. Arcane cannot see them.
- Auto update, scheduled prune and vulnerability scan are off. Keep them off. **Never press Update All or Prune.** Update All would recreate `ts-uptime-kuma` (strands Kuma) and `vn-stock-scanner` (restarts the live alert bot). Prune would delete unused images and build cache. In Arcane, Settings, add `uptime-kuma`, `ts-uptime-kuma` and `vn-stock-scanner` to Excluded Containers.
- Never press Redeploy or Down on the `arcane` project, and do not restart `ts-arcane` to fix Arcane. **SSH is the way back in. Arcane is not the tool to fix Arcane.**

## SSH recovery

```
cd /opt/arcane/docker && docker compose -p arcane --env-file /opt/arcane/.env -f compose.yaml up -d --force-recreate
docker logs arcane --tail 50
docker logs ts-arcane --tail 50
```

Locked out (password or MFA lost): add `ARCANE_ALLOW_CLI_PASSWORD_RESET=true` (or `ARCANE_ALLOW_CLI_MFA_RESET=true`) to the `arcane` environment, recreate, run `docker exec -it arcane ./arcane admin reset-password`, then remove the variable and recreate again.

## Tests

`python -m pytest -p no:cacheprovider tests`

| Tier | Needs | Checks |
| --- | --- | --- |
| 1 | PC only (VPS for the real-value scan) | Compose and Serve config, pinned tags, design A network, least privilege, labels, memory limits, backup script and cron, LF endings, scripts stay in scope, gitleaks rules and positive controls, no real values in tracked files |
| 2 | VPS | Containers healthy, node name, Serve to `arcane:3552`, TLS page answers, nothing on host port 3552 or the tailnet IP, host serve config unchanged, other apps still running and not restarted, memory headroom |
| 3 | PC on the tailnet, no exit node | HTTPS with a valid certificate, `/api/health` 200, 3552 closed on the tailnet name, tailnet IP and public IP. Skips with a reason otherwise |
| 4 | VPS | `.env` has no auth key, restart `ts-arcane` alone, restart `arcane` alone, force-recreate both without the key, node identity and database survive |
| 5 | VPS | Backup, archive contents (no password file, no `.env`, no WAL), restore test on a copy, retention, lock, cron, read-only probe from inside Kuma |

Tests never log in to Arcane and never read the password file. Run tier 3 with the PC exit node off: with it on, a probe to the VPS public IP comes back in through `tailscale0` and proves nothing. Tier 4 restarts containers (about 2 minutes of Arcane downtime).

## Backups and the encryption key

`backup_arcane.sh` copies the data folder (every SQLite file through `.backup`, not the password file, not the WAL files) into `/opt/arcane/backups/arcane-<stamp>.tar.gz`, mode 600, 14 days. **The encryption key is not in the archive.** Without `ARCANE_ENCRYPTION_KEY`, stored registry logins and secrets cannot be read, so a backup alone restores less than it looks. Keep the key in your password manager. Backups sit on the same disk. Copy them off the VPS if you need disaster recovery.

Restore: stop `arcane`, unpack the archive into `/opt/arcane/data` (owner uid 1000, mode 700), start `arcane`.

## Operating notes

- Memory: `arcane` is limited to 512m and `ts-arcane` to 256m. Containers that Arcane itself starts have no limit. Keep vulnerability scan off. If you ever switch it on, set `ARCANE_TRIVY_RESOURCE_LIMITS_ENABLED=true`, `ARCANE_TRIVY_MEMORY_LIMIT_MB=512` and concurrency 1 first.
- Upgrades are a deliberate edit of the image tag over SSH, not a button in the UI.
- Node keys expire (180 days for an auth-key node). Disable key expiry for `arcane` in the admin console, or use a tagged key.
- Arcane and Kuma share one VPS, so neither can report that the VPS is down.
- Never run `tailscale serve reset` on the host. The host serve config is shared with other apps.
- Never run Docker prune commands or compose commands in other projects' folders from this repo.

## Fallback B (not used)

If Serve cannot reach `arcane` on the bridge, share the sidecar's network namespace (`network_mode: service:ts-arcane`). Then also test that `ts-arcane` alone can be restarted without stranding Arcane, test that plain `http://<tailnet ip>:3552` is closed, set `ARCANE_TRUSTED_PROXIES=127.0.0.1/32`, and recreate both containers after any sidecar change.
