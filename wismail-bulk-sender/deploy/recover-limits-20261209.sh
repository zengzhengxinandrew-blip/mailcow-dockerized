#!/usr/bin/env bash
# One-time recovery after the guarded limits migration stopped on a missing
# WISMAIL_HOURLY_LIMIT in the private env file. Run as root on Tencent server 2.
set -Eeuo pipefail

BASE=/opt/mailcow-dockerized
BACKUP_ROOT=/var/backups/mailcow-private
BACKUP=$BACKUP_ROOT/wismail-20261209-223409-lqQbrW
OLD_REV=e3e5408f6f1687007fc913067ab928ab12360361
FAILED_REV=dfd7523180827231571ebe64a5be3944ddcc2bd2
BRANCH=feature/wismail-bulk-sender-v2
restore_started=0

on_exit() {
  local status=$?
  trap - EXIT
  if [[ "$status" -ne 0 && "$restore_started" -eq 1 ]]; then
    cp -a "$BACKUP/source/." "$BASE/wismail-bulk-sender/" || true
    docker compose build wismail-bulk-sender &&
      docker compose up -d --force-recreate wismail-bulk-sender ||
      echo "自动恢复容器失败，请从备份人工核对：$BACKUP" >&2
    printf '%s\n' "$OLD_REV" > /opt/wismail-deploy-state.txt.next
    mv /opt/wismail-deploy-state.txt.next /opt/wismail-deploy-state.txt
    echo "恢复流程未完成；已尝试恢复原源码和容器。备份：$BACKUP" >&2
  fi
  exit "$status"
}
trap on_exit EXIT

if [[ "$(id -u)" -ne 0 ]]; then
  echo "必须以 root 运行" >&2
  exit 1
fi
cd "$BASE"
if [[ "$(git branch --show-current)" != "master" || "$(cat /opt/wismail-deploy-state.txt)" != "$OLD_REV" ]]; then
  echo "服务器分支或已部署版本与预期不符，停止恢复" >&2
  exit 1
fi
if [[ ! -f "$BACKUP/source/.env" || ! -f "$BASE/wismail-bulk-sender/.env" ]]; then
  echo "私有配置或恢复备份缺失，停止恢复" >&2
  exit 1
fi
if ! git diff --cached --quiet; then
  echo "服务器存在暂存的源码改动，停止恢复" >&2
  exit 1
fi

verify_managed_files() {
  local revision=$1 path
  while IFS= read -r -d '' path; do
    case "$path" in
      wismail-bulk-sender/*|docker-compose.override.yml|data/conf/nginx/site.bulk.custom|data/web/inc/vars.local.inc.php) ;;
      *) echo "存在非 Wismail 文件改动：$path" >&2; return 1 ;;
    esac
    if ! git cat-file -e "$revision:$path" 2>/dev/null ||
       ! cmp -s "$path" <(git show "$revision:$path"); then
      echo "服务器文件与预期版本不符：$path" >&2
      return 1
    fi
  done < <(git diff --name-only -z)
}
verify_managed_files "$FAILED_REV"

# The saved source must be the last successful deployment, not an arbitrary copy.
while IFS= read -r path; do
  relative=${path#wismail-bulk-sender/}
  if ! cmp -s "$BACKUP/source/$relative" <(git show "$OLD_REV:$path"); then
    echo "备份源码与上次成功部署版本不符：$path" >&2
    exit 1
  fi
done < <(git ls-tree -r --name-only "$OLD_REV" -- wismail-bulk-sender)

git fetch origin "$BRANCH"
target_rev=$(git rev-parse FETCH_HEAD)
if [[ "$target_rev" == "$FAILED_REV" || "$target_rev" == "$OLD_REV" ]]; then
  echo "修复版本尚未推送到 GitHub，停止恢复" >&2
  exit 1
fi
for expected in WISMAIL_DAILY_LIMIT=2000 WISMAIL_HOURLY_LIMIT=180 WISMAIL_MIN_INTERVAL_SECONDS=20; do
  if ! git show "FETCH_HEAD:wismail-bulk-sender/.env.example" | grep -qx "$expected"; then
    echo "目标版本缺少预期的发信限额：$expected" >&2
    exit 1
  fi
done

recovery_backup=$(mktemp -d "$BACKUP_ROOT/wismail-recovery-$(date +%Y%m%d-%H%M%S)-XXXXXX")
chmod 700 "$recovery_backup"
cp -a "$BASE/wismail-bulk-sender" "$recovery_backup/failed-source"
echo "已备份失败部署留下的源码：$recovery_backup"

restore_started=1
cp -a "$BACKUP/source/." "$BASE/wismail-bulk-sender/"
verify_managed_files "$OLD_REV"
/usr/local/sbin/wismail-deploy
if [[ "$(cat /opt/wismail-deploy-state.txt)" != "$target_rev" ]]; then
  echo "部署记录与目标版本不符" >&2
  exit 1
fi
restore_started=0
echo "Wismail 发信限额恢复及部署完成：$target_rev"
