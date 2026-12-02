#!/bin/sh
# guard-setup.sh — 在 album-node 容器内一键部署/更新 base-sync-guard v1.1
# 日志写到 /srv/pub/guard_deploy.log，部署结果可从隧道 URL 直接读取，不依赖终端回显
D=/var/lib/tailscale
LOG=/srv/pub/guard_deploy.log
{
echo "== guard setup start $(date -u +%Y-%m-%dT%H:%M:%SZ)"
curl -sf https://raw.githubusercontent.com/elizond0/album/main/deploy-scripts/base-sync-guard.py -o "$D/base-sync-guard.py" && echo DOWN_OK || echo DOWN_FAIL
md5sum "$D/base-sync-guard.py" 2>/dev/null
chmod 700 "$D/base-sync-guard.py" && echo CHMOD_OK
echo "-- self check --"
python3 "$D/base-sync-guard.py" --check 2>&1
echo "-- boot.sh idempotent hook --"
grep -q base-sync-guard "$D/boot.sh" || sed -i '/base-sync.sh --watch/a nohup python3 /var/lib/tailscale/base-sync-guard.py >/dev/null 2>&1 &' "$D/boot.sh"
sh -n "$D/boot.sh" && echo BOOT_SYNTAX_OK
echo "-- start guard --"
pkill -f 'base-sync-guard.py' 2>/dev/null
sleep 1
nohup python3 "$D/base-sync-guard.py" >/dev/null 2>&1 &
sleep 3
ps | grep -v grep | grep 'base-sync-guard' || echo NO_GUARD_PROC
ps | grep -v grep | grep 'base-sync.sh' || echo NO_BASESYNC_PROC
echo "== done"
} > "$LOG" 2>&1
