#!/bin/sh
# guard-setup2.sh — 不依赖外网下载：优先用容器内已有 base-sync-guard.py
D=/var/lib/tailscale
LOG=/srv/pub/guard_deploy.log
TARGET=5837e3e91c2d542b029ae384aad8a3df
{
echo "== guard setup2 start $(date -u +%Y-%m-%dT%H:%M:%SZ)"
pkill -f 'guard-setup.sh' 2>/dev/null
cur=$(md5sum "$D/base-sync-guard.py" 2>/dev/null | cut -d' ' -f1)
echo "current md5: $cur"
if [ "$cur" != "$TARGET" ]; then
  echo "-- trying download (max 30s) --"
  if timeout 30 curl -sf --max-time 25 https://raw.githubusercontent.com/elizond0/album/main/deploy-scripts/base-sync-guard.py -o "$D/base-sync-guard.py.new"; then
    n=$(md5sum "$D/base-sync-guard.py.new" | cut -d' ' -f1)
    if [ "$n" = "$TARGET" ]; then mv "$D/base-sync-guard.py.new" "$D/base-sync-guard.py"; echo DOWNLOAD_OK; else echo DOWNLOAD_BAD_MD5; rm -f "$D/base-sync-guard.py.new"; fi
  else
    echo DOWNLOAD_FAIL
    rm -f "$D/base-sync-guard.py.new"
  fi
else
  echo LOCAL_FILE_IS_V11
fi
chmod 700 "$D/base-sync-guard.py" 2>/dev/null && echo CHMOD_OK || echo CHMOD_FAIL
final=$(md5sum "$D/base-sync-guard.py" 2>/dev/null | cut -d' ' -f1)
echo "final md5: $final"
echo "-- self check --"
python3 "$D/base-sync-guard.py" --check 2>&1
echo "-- boot.sh idempotent hook --"
grep -q base-sync-guard "$D/boot.sh" 2>/dev/null && echo BOOT_ALREADY || {
  sed -i '/base-sync.sh --watch/a nohup python3 /var/lib/tailscale/base-sync-guard.py >/dev/null 2>&1 &' "$D/boot.sh" && echo BOOT_HOOKED
}
sh -n "$D/boot.sh" && echo BOOT_SYNTAX_OK
echo "-- start guard --"
pkill -f 'base-sync-guard.py' 2>/dev/null
sleep 1
nohup python3 "$D/base-sync-guard.py" >/dev/null 2>&1 &
sleep 3
ps | grep -v grep | grep 'base-sync-guard' || echo NO_GUARD_PROC
ps | grep -v grep | grep 'base-sync.sh' || echo NO_BASESYNC_PROC
echo "== done $(date -u +%Y-%m-%dT%H:%M:%SZ)"
} > "$LOG" 2>&1
