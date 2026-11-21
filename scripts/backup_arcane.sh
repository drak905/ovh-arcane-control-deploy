#!/usr/bin/env bash
# Online backup of Arcane's data folder. Runs as root (cron.d) because data/ is owned by the Arcane user, mode 700.
# The SQLite database is copied with .backup (safe while Arcane runs). The first-admin password file and the
# database WAL/SHM files are left out. The encryption key is NOT in the archive: without it the backup cannot
# decrypt stored secrets, so keep the key in your password manager.
# Backups stay on the same disk. Copy them off the VPS if you need disaster recovery.
set -euo pipefail
umask 077

DATA_DIR="${ARCANE_DATA_DIR:-/opt/arcane/data}"
OUT_DIR="${ARCANE_BACKUP_DIR:-/opt/arcane/backups}"
KEEP_DAYS="${ARCANE_KEEP_DAYS:-14}"

mkdir -p "$OUT_DIR"
exec 9>"$OUT_DIR/.backup.lock"
flock -n 9 || { echo "backup already running" >&2; exit 1; }

tmp="$(mktemp -d)"
trap 'rm -rf "$tmp"' EXIT

[ -f "$DATA_DIR/arcane.db" ] || { echo "no arcane.db in $DATA_DIR" >&2; exit 2; }
mkdir "$tmp/data"
tar -C "$DATA_DIR" --exclude=initial-admin-password --exclude='*.db' --exclude='*.db-wal' --exclude='*.db-shm' -cf - . | tar -C "$tmp/data" -xf -
# Every SQLite file (arcane.db and any sibling) is copied with .backup, which is safe while Arcane writes.
for db in "$DATA_DIR"/*.db; do
  name="$(basename "$db")"
  sqlite3 "$db" ".backup '$tmp/data/$name'"
  [ "$(sqlite3 "$tmp/data/$name" 'PRAGMA integrity_check;')" = "ok" ] || { echo "integrity_check failed for $name" >&2; exit 3; }
done

stamp="$(date +%Y%m%d-%H%M%S)"
final="$OUT_DIR/arcane-$stamp.tar.gz"
tar -czf "$final.partial" -C "$tmp/data" .
tar -tzf "$final.partial" > /dev/null
mv "$final.partial" "$final"
chmod 600 "$final"

find "$OUT_DIR" -maxdepth 1 -type f -name 'arcane-*.tar.gz' -mtime +"$KEEP_DAYS" -delete
echo "$final"
