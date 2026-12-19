#!/usr/bin/env bash
# Deploy only the Wismail integration from the feature branch.
set -Eeuo pipefail

BRANCH=feature/wismail-bulk-sender-v2
STATE=/opt/wismail-deploy-state.txt
BASE=/opt/mailcow-dockerized
REMOTE=https://github.com/zengzhengxinandrew-blip/mailcow-dockerized.git
BACKUP_ROOT=/var/backups/mailcow-private
ADMIN_URL=https://mail.wiskind.top/admin/
backup_dir=
restore_private_env=0
container_recreated=0

rollback_private_env_on_error() {
  local status=$?
  trap - EXIT
  if [[ "$status" -ne 0 && "$restore_private_env" -eq 1 ]]; then
    if cp -a "$backup_dir/source/." "$BASE/wismail-bulk-sender/"; then
      echo "已从部署备份恢复 Wismail 源码和私有配置：$backup_dir" >&2
      if [[ -d "$backup_dir/php" ]]; then
        cp -a "$backup_dir/php/." "$BASE/data/web/inc/"
      fi
      if [[ -f "$backup_dir/mailbox.twig" ]]; then
        cp -a "$backup_dir/mailbox.twig" "$BASE/data/web/templates/edit/mailbox.twig"
      fi
      if [[ -d "$backup_dir/managed" ]]; then
        cp -a "$backup_dir/managed/." "$BASE/"
      fi
      if [[ "$container_recreated" -eq 1 ]]; then
        docker compose build wismail-bulk-sender &&
          docker compose up -d --force-recreate wismail-bulk-sender ||
          echo "Wismail 容器自动恢复失败，请使用部署备份人工核对" >&2
      fi
      if docker compose config --quiet && docker compose exec -T nginx-mailcow nginx -t </dev/null; then
        docker compose exec -T nginx-mailcow nginx -s reload </dev/null ||
          echo "Nginx 回滚配置已恢复，但热加载失败，请人工重载" >&2
      else
        echo "Nginx/Compose 回滚配置检查失败，请使用部署备份人工核对" >&2
      fi
      docker compose restart php-fpm-mailcow ||
        echo "PHP-FPM 回滚重启失败，请人工重启" >&2
    else
      echo "Wismail 源码和私有配置自动恢复失败，请使用部署备份人工核对：$backup_dir" >&2
    fi
  fi
  exit "$status"
}
trap rollback_private_env_on_error EXIT

cd "$BASE"
if [[ "$(id -u)" -ne 0 ]]; then
  echo "必须以 root 运行" >&2
  exit 1
fi
if [[ "$(git branch --show-current)" != "master" ]]; then
  echo "服务器不在 master 分支，停止部署" >&2
  exit 1
fi

git remote set-url origin "$REMOTE"
if [[ "$(git remote get-url origin)" != "$REMOTE" ]]; then
  echo "Git 远程地址不符，停止部署" >&2
  exit 1
fi
git fetch origin "$BRANCH"
NEW_REV=$(git rev-parse FETCH_HEAD)
OLD_REV=$(cat "$STATE" 2>/dev/null || true)

admin_renders() {
  local body
  body=$(curl -fsS --max-time 10 --resolve mail.wiskind.top:443:127.0.0.1 "$ADMIN_URL") || return 1
  [[ "$body" == *'name="login_user"'* && "$body" == *'name="pass_user"'* ]]
}

if [[ "$NEW_REV" == "$OLD_REV" ]]; then
  if ! admin_renders; then
    docker compose restart php-fpm-mailcow
    admin_renders || { echo "管理页仍无法渲染" >&2; exit 1; }
  fi
  echo "Wismail 已是最新（$NEW_REV），管理页正常"
  exit 0
fi

if [[ ! -f wismail-bulk-sender/.env ]]; then
  echo "缺少 wismail-bulk-sender/.env，停止部署" >&2
  exit 1
fi
if ! git diff --cached --quiet; then
  echo "服务器有暂存的 tracked 文件改动，停止部署" >&2
  exit 1
fi
# Previous Wismail deployments copy only the managed paths into the checked-out
# master tree. Those paths may therefore differ from master, but must exactly
# match the last successfully deployed revision before they can be replaced.
while IFS= read -r -d '' path; do
  case "$path" in
    wismail-bulk-sender/*|docker-compose.override.yml|data/conf/nginx/site.bulk.custom|data/web/inc/vars.local.inc.php|data/web/inc/functions.acl.inc.php|data/web/inc/init_db.inc.php|data/web/templates/edit/mailbox.twig) ;;
    *) echo "服务器存在非 Wismail 文件改动：$path" >&2; exit 1 ;;
  esac
  if [[ -z "$OLD_REV" ]] || ! git cat-file -e "$OLD_REV:$path" 2>/dev/null ||
     ! cmp -s "$path" <(git show "$OLD_REV:$path"); then
    echo "服务器 Wismail 文件与上次部署版本不符：$path" >&2
    exit 1
  fi
done < <(git diff --name-only -z)
if [[ ! -d "$BACKUP_ROOT" ]]; then
  echo "备份目录不存在，停止部署：$BACKUP_ROOT" >&2
  exit 1
fi

# Back up secrets and SQLite through its online backup API before any file update.
backup_dir=$(mktemp -d "$BACKUP_ROOT/wismail-$(date +%Y%m%d-%H%M%S)-XXXXXX")
chmod 700 "$backup_dir"
cp -a wismail-bulk-sender "$backup_dir/source"
install -d -m 700 "$backup_dir/php"
cp -a data/web/inc/functions.acl.inc.php data/web/inc/init_db.inc.php "$backup_dir/php/"
cp -a data/web/templates/edit/mailbox.twig "$backup_dir/mailbox.twig"
install -d -m 700 "$backup_dir/managed/data/conf/nginx" "$backup_dir/managed/data/web/inc"
cp -a docker-compose.override.yml "$backup_dir/managed/"
cp -a data/conf/nginx/site.bulk.custom "$backup_dir/managed/data/conf/nginx/"
cp -a data/web/inc/vars.local.inc.php "$backup_dir/managed/data/web/inc/"
container_id=$(docker compose ps -q wismail-bulk-sender)
if [[ -z "$container_id" ]]; then
  echo "Wismail 容器不存在，停止部署；源码备份：$backup_dir" >&2
  exit 1
fi
# Copy immutable image files on both sides of the online SQLite snapshot. An
# image deleted during backup remains in the first copy; a new upload appears
# in the second. Extra files are harmless, but missing referenced files are not.
if docker compose exec -T wismail-bulk-sender test -d /app/data/images </dev/null; then
  install -d -m 700 "$backup_dir/images"
  docker cp "$container_id:/app/data/images/." "$backup_dir/images/"
fi
docker compose exec -T wismail-bulk-sender rm -f /tmp/wismail-predeploy.sqlite3 </dev/null
docker compose exec -T wismail-bulk-sender python -c '
import sqlite3
source = sqlite3.connect("file:/app/data/wismail.sqlite3?mode=ro", uri=True)
backup = sqlite3.connect("/tmp/wismail-predeploy.sqlite3")
source.backup(backup)
assert backup.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
backup.close()
source.close()
' </dev/null
docker cp "$container_id:/tmp/wismail-predeploy.sqlite3" "$backup_dir/database.sqlite3"
docker compose exec -T wismail-bulk-sender rm -f /tmp/wismail-predeploy.sqlite3 </dev/null
if docker compose exec -T wismail-bulk-sender test -d /app/data/images </dev/null; then
  install -d -m 700 "$backup_dir/images"
  docker cp "$container_id:/app/data/images/." "$backup_dir/images/"
fi
python3 - "$backup_dir/database.sqlite3" "$backup_dir/images" <<'PY'
import sqlite3
import sys
from pathlib import Path
db = sqlite3.connect("file:" + sys.argv[1] + "?mode=ro", uri=True)
assert db.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='template_images'").fetchone():
    suffixes = {'image/jpeg': '.jpg', 'image/png': '.png', 'image/gif': '.gif'}
    for image_id, mime in db.execute("SELECT id,mime FROM template_images"):
        assert mime in suffixes and (Path(sys.argv[2]) / (image_id + suffixes[mime])).is_file(), image_id
PY
echo "Wismail 备份完成：$backup_dir"

# The feature branch updates only the explicitly reviewed Wismail integration
# files below; the two ACL PHP files are included because this branch owns
# their compatibility repair and reloads PHP-FPM after replacing them.
# The mailbox ACL template is deployed with the same reviewed file set.
paths=(
  wismail-bulk-sender
  docker-compose.override.yml
  data/conf/nginx/site.bulk.custom
  data/web/inc/vars.local.inc.php
  data/web/inc/functions.acl.inc.php
  data/web/inc/init_db.inc.php
  data/web/templates/edit/mailbox.twig
)
for path in "${paths[@]}"; do
  git cat-file -e "FETCH_HEAD:$path"
done
restore_private_env=1
git archive --format=tar FETCH_HEAD "${paths[@]}" | tar -xf -
# The private env file is not tracked by Git. Update it only after the complete
# source, database, and image backup above, and restore it if deployment fails.
python3 wismail-bulk-sender/deploy/update_limits.py wismail-bulk-sender/.env
docker compose config --quiet
docker compose build wismail-bulk-sender
container_recreated=1
docker compose up -d --force-recreate wismail-bulk-sender
docker compose exec -T wismail-bulk-sender python -c '
import os
expected = {"WISMAIL_DAILY_LIMIT": "2000", "WISMAIL_HOURLY_LIMIT": "180",
            "WISMAIL_MIN_INTERVAL_SECONDS": "20"}
assert all(os.getenv(key) == value for key, value in expected.items()), "Wismail 发信限额未进入容器"
' </dev/null
docker compose up -d php-fpm-mailcow

docker compose exec -T nginx-mailcow nginx -t </dev/null
docker compose exec -T nginx-mailcow nginx -s reload </dev/null
docker compose restart php-fpm-mailcow
if [[ "$(docker compose exec -T php-fpm-mailcow php -r 'echo ini_get("opcache.validate_timestamps");' </dev/null)" != "1" ]]; then
  echo "PHP 缓存时间戳检查未生效，停止部署" >&2
  exit 1
fi

admin_ok=0
for attempt in $(seq 1 10); do
  if admin_renders; then
    admin_ok=1
    break
  fi
  sleep 2
done
if [[ "$admin_ok" -ne 1 ]]; then
  echo "管理登录页未正常渲染，部署失败；备份：$backup_dir" >&2
  exit 1
fi
if [[ "$(curl -fsS --max-time 10 --resolve mail.wiskind.top:443:127.0.0.1 -o /dev/null -w '%{http_code}' https://mail.wiskind.top/bulk/team/login)" != "200" ]]; then
  echo "Wismail 登录页检查失败；备份：$backup_dir" >&2
  exit 1
fi
docker compose ps wismail-bulk-sender

# Install the reviewed script for the next deployment without changing this run.
install -m 755 wismail-bulk-sender/deploy/wismail-deploy.sh /usr/local/sbin/wismail-deploy.next
mv /usr/local/sbin/wismail-deploy.next /usr/local/sbin/wismail-deploy
printf '%s\n' "$NEW_REV" > "$STATE.next"
mv "$STATE.next" "$STATE"
restore_private_env=0
echo "Wismail 部署完成：$OLD_REV -> $NEW_REV"
