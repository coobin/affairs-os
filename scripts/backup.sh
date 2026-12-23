#!/bin/sh
set -eu
umask 077
cd "$(dirname "$0")/.."

backup_root="${BACKUP_DIR:-./backups}"
case "$backup_root" in
  ""|"/"|".")
    echo "BACKUP_DIR 不能指向空路径、根目录或当前目录。" >&2
    exit 1
    ;;
esac

timestamp="$(date +%Y%m%d-%H%M%S)"
target="${backup_root%/}/${timestamp}"
mkdir -p "$backup_root"
[ ! -e "$target" ] || { echo "同名备份已存在，已停止。" >&2; exit 1; }
work="$(mktemp -d "${backup_root%/}/.creating-XXXXXXXX")"
trap 'rm -rf -- "$work"' EXIT
trap 'exit 1' INT TERM HUP

docker compose exec -T db sh -ec 'pg_dump -U "$POSTGRES_USER" -d "$POSTGRES_DB" -Fc' > "$work/database.dump"
docker compose exec -T db pg_restore --file=/dev/null < "$work/database.dump"
docker compose exec -T app tar -czf - media > "$work/media.tar.gz"
tar -tzf "$work/media.tar.gz" > /dev/null
cp compose.yml "$work/compose.yml"

(
  cd "$work"
  sha256sum database.dump media.tar.gz compose.yml > SHA256SUMS
  sha256sum -c SHA256SUMS
)
mv -T "$work" "$target"

echo "备份完成：$target"
