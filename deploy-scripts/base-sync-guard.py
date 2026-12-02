#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
相册隧道地址追平守卫 · base-sync-guard.py（NAS 相册容器版，v1.1 · 2026-12-02）
=====================================================================
背景（2026-12-02 实测）：线上 base.json 的 `updated` 从 12-01 21:07 起停跳 11 小时，
但隧道本身 /api/health 正常。按《相册展示/部署必读》§验收 "地址自愈"，updated 应每 5 分钟
跳动——即 `base-sync.sh --watch 300` 心跳已死而无人发现。风险：base-sync 死掉期间隧道一旦
换域名，无人追平地址文件，相册站全站失效（=《nas工具部署指引》§11.8 记录过的同类事故）。

定位：不重造轮子。现有链路（cloudflared → cf-watchdog.sh 守护 → base-sync.sh --watch 300
追平 base.json）保持不动，本守卫只做一件事：**盯住心跳，死了就自动拉起 base-sync**，
拉起后仍追不平就写告警（留给监测页/人工）。

v1.1 判据修正（部署前自查发现）：GitHub 线上 base.json 只在**地址变化**时提交，长期不变
是稳态而非故障；真正每 5 分钟跳动的是 **NAS 本地** /srv/pub/base.json（部署必读 §验收
「地址自愈」原文）。故 v1.1 改为双判据：① 本地心跳停跳 >30min → base-sync 死亡 → 拉起 +
复查本地；② 本地心跳活但本地 base 域名 ≠ 线上域名 → 推 GitHub 断链（多为 .gh_token 失效）
→ 拉起 + 告警。

自检命令（部署后）：
    tail -f /var/lib/tailscale/base-sync-guard.log     # 每 5 分钟一行 OK/STALE
    python3 /var/lib/tailscale/base-sync-guard.py --check   # 单次检查，不进循环

接入 boot.sh（幂等，只加一行）：
    grep -q base-sync-guard /var/lib/tailscale/boot.sh || \
      sed -i '/base-sync.sh --watch/a nohup python3 /var/lib/tailscale/base-sync-guard.py >/dev/null 2>&1 &' \
      /var/lib/tailscale/boot.sh

设计纪律（对齐《nas工具部署指引》§B 与《凭据》约定）：
  1. 只读探测 + 只拉起既有进程，不改隧道、不碰 Caddyfile、不写 base.json 内容。
  2. 不含任何密钥；token 仍由 base-sync.sh 自己从 /var/lib/tailscale/.gh_token 读（本脚本不读）。
  3. raw.githubusercontent.com 拉取，绕开 Pages 缓存。
  4. 幂等守护：lockfile 防止多实例；对 base-sync 的 kill 用精确 pattern，不误伤 watchdog。
"""
import json, os, subprocess, sys, time, urllib.request, ssl, datetime

# ---- 可调参数 ----
RAW_URL     = 'https://raw.githubusercontent.com/elizond0/album/main/base.json'
LOCAL_BASE  = '/srv/pub/base.json'   # NAS 本地心跳文件（每 5 分钟被 base-sync 更新）
BASE_SYNC   = '/var/lib/tailscale/base-sync.sh'
WATCH_ARG   = '--watch 300'
LOG_PATH    = '/var/lib/tailscale/base-sync-guard.log'
LOG_MAX     = 200 * 1024          # 日志超 200KB 归档一轮转，防无限膨胀
LOCK_FILE   = '/tmp/base-sync-guard.lock'
CHECK_INTERVAL = 300              # 每 5 分钟查一次心跳（与 base-sync 周期对齐）
STALE_SECONDS  = 1800             # updated 停跳超过 30 分钟视为心跳死亡
RECHECK_AFTER  = 330              # 拉起 base-sync 后等 330s（一个多周期）复查
CTX = ssl.create_default_context()
UA = {'User-Agent': 'album-base-sync-guard/1.0'}


def log(msg):
    stamp = datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')
    try:
        if os.path.exists(LOG_PATH) and os.path.getsize(LOG_PATH) > LOG_MAX:
            os.replace(LOG_PATH, LOG_PATH + '.1')   # 简单轮转，只留一代
        with open(LOG_PATH, 'a', encoding='utf-8') as f:
            f.write('[%s] %s\n' % (stamp, msg))
    except Exception:
        pass  # 日志失败绝不影响主流程
    print('[%s] %s' % (stamp, msg))


def fetch_state():
    """
线上 base.json 现状：返回 (updated_str, base_addr) 或抛异常。"""
    req = urllib.request.Request(RAW_URL + '?t=' + str(time.time()), headers=UA)
    with urllib.request.urlopen(req, timeout=20, context=CTX) as r:
        j = json.loads(r.read().decode('utf-8'))
    return j.get('updated', ''), (j.get('base') or '').rstrip('/')


def local_state():
    """NAS 本地 /srv/pub/base.json：返回 (updated_str, base_addr) 或抛异常。"""
    with open(LOCAL_BASE, encoding='utf-8') as f:
        j = json.load(f)
    return j.get('updated', ''), (j.get('base') or '').rstrip('/')


def updated_age_seconds(updated_str):
    """updated 距今秒数；解析失败返回 -1（按未知处理，不误杀）。"""
    try:
        t = datetime.datetime.strptime(updated_str, '%Y-%m-%dT%H:%M:%SZ')
        return (datetime.datetime.utcnow() - t).total_seconds()
    except Exception:
        return -1


def tunnel_alive(base_addr):
    """隧道 /api/health 判活——区分'base-sync 死'与'隧道也死了'两种工况。"""
    if not base_addr:
        return False
    try:
        req = urllib.request.Request(base_addr + '/api/health', headers=UA)
        with urllib.request.urlopen(req, timeout=15, context=CTX) as r:
            return r.status == 200
    except Exception:
        return False


def base_sync_running():
    """是否已有 base-sync --watch 实例在跑（精确匹配，避开 guard 自己）。"""
    try:
        out = subprocess.run(['ps', '-ef'], capture_output=True, text=True, timeout=10).stdout
        return any(('base-sync.sh' in l and '--watch' in l and 'guard' not in l) for l in out.splitlines())
    except Exception:
        return False


def restart_base_sync():
    """拉起 base-sync --watch（先精确清掉旧实例，防双跑互踩提交）。"""
    subprocess.run(['pkill', '-f', 'base-sync.sh --watch'], capture_output=True)
    time.sleep(2)
    subprocess.Popen(['nohup', 'sh', BASE_SYNC] + WATCH_ARG.split(),
                     cwd='/var/lib/tailscale',
                     stdout=open('/var/lib/tailscale/base-sync.log', 'ab'),
                     stderr=subprocess.STDOUT,
                     start_new_session=True)
    log('已拉起 base-sync.sh %s（旧实例已清理）' % WATCH_ARG)


def check_once(autofix=True):
    """单次检查（v1.1 双判据）。state: OK / STALE_FIXED / STALE_UNFIXED / RAW_ERR / LOCAL_ERR / TUNNEL_DOWN
    ① 本地心跳停跳 >30min → base-sync 死 → 拉起，复查**本地** updated；
    ② 本地活但本地域名 != 线上域名 → 推 GitHub 断链（token 失效特征）→ 拉起 + 告警。"""
    # ---- ① 本地心跳（真判据）----
    try:
        lupd, lbase = local_state()
    except Exception as e:
        log('⚠ 本地 %s 读取失败：%s: %s' % (LOCAL_BASE, type(e).__name__, e))
        return 'LOCAL_ERR', 'none'
    lage = updated_age_seconds(lupd)
    if lage < 0 or lage > STALE_SECONDS:
        if not tunnel_alive(lbase):
            log('⚠ 本地心跳停跳（updated=%s）且隧道 /api/health 不通——cf-watchdog 工况，guard 只记录' % lupd)
            return 'TUNNEL_DOWN', 'none'
        log('⚠ 本地心跳停跳：updated=%s（距今 %.0f 分钟 > %d 分钟），隧道存活、base-sync 疑似死亡（ps 存在=%s）'
            % (lupd, (lage if lage >= 0 else -1) / 60, STALE_SECONDS // 60, base_sync_running()))
        if not autofix:
            return 'STALE_UNFIXED', 'dry-run'
        restart_base_sync()
        log('等待 %ds 后复查本地心跳……' % RECHECK_AFTER)
        time.sleep(RECHECK_AFTER)
        try:
            lupd2, _ = local_state()
            lage2 = updated_age_seconds(lupd2)
            if 0 <= lage2 <= STALE_SECONDS:
                log('✅ 自愈成功：本地心跳已恢复（updated=%s）' % lupd2)
                return 'STALE_FIXED', 'restart'
            log('❌ 自愈未生效：本地心跳仍停跳（%s）——需人工核查 %s 与 base-sync.log' % (lupd2, BASE_SYNC))
            return 'STALE_UNFIXED', 'restart'
        except Exception as e:
            log('❌ 复查失败：%s: %s' % (type(e).__name__, e))
            return 'STALE_UNFIXED', 'restart'

    # ---- ② 追平断链（本地活、线上没跟上）----
    try:
        _, rbase = fetch_state()
    except Exception as e:
        log('⚠ 线上 base.json 读取失败（本地心跳正常，单次可忽略）：%s: %s' % (type(e).__name__, e))
        return 'OK', 'none'
    if lbase and rbase and lbase != rbase:
        log('⚠ 追平断链：本地 base=%s != 线上 base=%s（本地心跳活）——base-sync 推 GitHub 失败，多为 .gh_token 失效' % (lbase, rbase))
        if not autofix:
            return 'STALE_UNFIXED', 'dry-run'
        restart_base_sync()
        return 'STALE_UNFIXED', 'restart'
    return 'OK', 'none'


def main():
    if '--check' in sys.argv:            # 单次检查模式：部署自检 / 手动巡检用
        state, action = check_once(autofix=False)
        print('检查结果：%s（动作：%s）' % (state, action))
        return 0 if state in ('OK',) else 1
    # 守护模式：lockfile 防多实例
    if os.path.exists(LOCK_FILE):
        try:
            pid = int(open(LOCK_FILE).read().strip() or 0)
            os.kill(pid, 0)              # 进程还活着 → 已有实例
            log('已有实例（pid %d）在跑，本次退出' % pid)
            return 0
        except (ValueError, ProcessLookupError, PermissionError):
            pass                         # 死锁文件，接管
    open(LOCK_FILE, 'w').write(str(os.getpid()))
    log('守卫启动（pid %d，每 %ds 查一次，停跳阈值 %d 分钟）'
        % (os.getpid(), CHECK_INTERVAL, STALE_SECONDS // 60))
    while True:
        try:
            check_once(autofix=True)
        except Exception as e:
            log('检查循环异常（已隔离）：%s: %s' % (type(e).__name__, e))
        time.sleep(CHECK_INTERVAL)


if __name__ == '__main__':
    sys.exit(main())
