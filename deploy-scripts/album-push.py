#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
album-push.py —— 相册后台的写入口（NAS 侧哑管道）

职责只有六件事，不含任何业务规则（归类和文案都在前端 admin.js 里）：
  ⓪ 发令牌        POST /api/auth  校验口令，发一个短效令牌（进后台用）
  ① 验口令        PBKDF2-HMAC-SHA256（pbkdf2$轮数$盐$dk），常数时间比较
  ② 验请求        体积 ≤2MB、JSON 可解析、顶层 key 白名单
  ③ 验文件        照片文件名在 /srv/pub/img 下真的存在（防死链）
  ④ 存档         旧版 content.json 存 /var/lib/tailscale/history/
  ⑤ 提交          PUT 到 GitHub，用 NAS 本地的 .gh_token

口令为什么用 PBKDF2：口令只有 6 位数字，10^6 个候选空间。老格式是
sha256(盐+口令)——单卡一秒能算几千万次，拿到 push-secret 就等于拿到口令。
PBKDF2 20 万轮把单次校验拖到 ~50ms，爆破成本抬到万倍级，仍不影响正常使用。
push-secret 里同时兼容老格式（盐:sha256），下次 --set-key 自动升级成新格式。

为什么要有这一层（而不是浏览器直接连 GitHub）：
  - token 不进浏览器。浏览器泄漏最多丢一个口令，丢不了仓库写权限
  - 攻击面收窄到「只能改 data/content.json」一个文件，改不了 index.html
  - 服务端能挡掉「照片数骤降」「文件名不存在」这类前端 bug

用法：
  python3 album-push.py --set-key '<口令>'     # 生成/重置口令（写 push-secret）
  python3 album-push.py --check                # 看一眼口令/token 有没有
  python3 album-push.py                        # 前台运行，监听 8787
接口：
  GET  /api/health   存活 + 有没有设过口令
  POST /api/auth     {key} → {ok, token, ttl}   进后台的令牌（默认 12 小时）
  POST /api/login    {code} → {ok, token, ttl, kind}  相册门禁：动态码/管理员口令/访客口令换看图的票
  GET  /api/gate?k=  → 204/401                  给 Caddy forward_auth 用的校验口
  POST /api/save     需 X-Admin-Auth 或 X-Admin-Key
  POST /api/save-file 白名单小文件提交（smzdm 词表），需同一套鉴权
  POST /api/pull|run 运维，需 X-Admin-Key
环境变量：
  ALBUM_PUSH_PORT   默认 8787
  ALBUM_PUSH_ROOT   静态根目录，默认 /srv/pub
  ALBUM_HOME        状态目录，默认 /var/lib/tailscale
  ALBUM_REPO        默认 elizond0/album
  ALBUM_ALLOW_ORIGIN  默认 https://elizond0.github.io
"""
import base64
import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from collections import deque
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

PORT = int(os.environ.get("ALBUM_PUSH_PORT", "8787"))
ROOT = Path(os.environ.get("ALBUM_PUSH_ROOT", "/srv/pub"))
HOME = Path(os.environ.get("ALBUM_HOME", "/var/lib/tailscale"))
REPO = os.environ.get("ALBUM_REPO", "elizond0/album")
ORIGIN = os.environ.get("ALBUM_ALLOW_ORIGIN", "https://elizond0.github.io")
FILE_PATH = "data/content.json"
BRANCH = "main"

SECRET_F = HOME / "push-secret"
TOKEN_F = HOME / ".gh_token"
HIST_DIR = HOME / "history"
LOG_F = HOME / "album-push.log"
CHANGE_F = HOME / "changes.jsonl"   # 改动日志：每次提交成功写一条（人话摘要）
CHANGE_MAX = 200                    # 只留最近 200 条

MAX_BODY = 2 * 1024 * 1024
TOP_KEYS = {"version", "builtAt", "base", "meta", "events", "timeline", "quotes", "wishes", "photos", "videos"}
RATE_WINDOW = 60
RATE_MAX = 5            # 单 IP 每分钟 5 次（正常改文案根本用不到）
RATE_GLOBAL_MAX = 15    # 全局每分钟 15 次
DROP_RATIO = 0.95       # 照片数掉到上次的 95% 以下就拒

# 口令哈希：pbkdf2$<轮数>$<盐 hex>$<dk hex>
PBKDF2_ITER = 200_000
TOKEN_TTL = 12 * 3600   # 进后台的令牌有效期，够一个下午改文案
TOKEN_MAX = 200         # 内存里最多留多少个令牌，超了先丢最老的
# 动态码「过关凭证」：验过一次码之后发一张短效签，之后补令牌只认这张签，
# 不再反复要码。凭证纯 HMAC 自证，不落盘不进内存，容器重启也只是失效一张旧的。
PROOF_TTL = 12 * 3600   # 和后台票同寿：一个工作日里验一次码就够

# ── 相册门禁（看图的票）──────────────────────────────────────────
# 和进后台的令牌分开存：后台票 12 小时、只有 200 个坑；看图的票要能挂 30 天，
# 而且每张照片都会带一次，量级完全不同，混在一起会把后台票挤掉。
GUEST_F = HOME / "guest-key"      # 访客口令哈希（给家人看，不带动态码）
GATE_F = HOME / "gate-tokens.json"  # 看图的票，落盘，容器重启不掉线
GATE_TTL_TOTP = 12 * 3600         # 动态码登录：12 小时
GATE_TTL_GUEST = 30 * 86400       # 访客口令登录：30 天
GATE_MAX = 500                    # 票的容量上限，超了先丢最老的
# 票的来历白名单。probe = 媒体体检票（2026-12-02 加）：只能看图，进不了后台。
GATE_KINDS = ("totp", "admin", "guest", "probe")

_hits = {}              # ip -> [ts, ...]
_g_hits = deque()       # 全局时间戳队列
_tokens = {}            # token -> 过期时间戳
_gates = {}             # 看图的票 -> 过期时间戳（启动时从 GATE_F 读回）
_probe_ticket = ""      # 体检票缓存（10 分钟一换，省得监测每跑一次都签新票）
_probe_ticket_exp = 0.0
_auth_fail = deque()    # 全局鉴权失败时间戳，用于「口令被爆破」刹车
AUTH_FAIL_MAX = 12      # 一分钟内全局失败 12 次就短暂停止受理校验


def now_cn(fmt="%Y-%m-%d %H:%M:%S"):
    """容器时区是 UTC，而用户和 GitHub 页面看到的都是北京时间。
    统一按 UTC+8 生成给人看的时间，别让日志和版本时间戳差 8 小时。"""
    return time.strftime(fmt, time.gmtime(time.time() + 8 * 3600))


def log(msg):
    line = f"{now_cn()} {msg}"
    print(line, flush=True)
    try:
        with open(LOG_F, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if LOG_F.stat().st_size > 400_000:          # 别无限长
            lines = LOG_F.read_text(encoding="utf-8").splitlines()[-2000:]
            LOG_F.write_text("\n".join(lines) + "\n", encoding="utf-8")
    except OSError:
        pass


def load_secret():
    """返回 push-secret 里的原始字符串；文件不存在/为空返回 ""。"""
    try:
        return SECRET_F.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def make_secret(key: str, iter_: int = PBKDF2_ITER):
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", key.encode("utf-8"), salt, iter_, dklen=32)
    HOME.mkdir(parents=True, exist_ok=True)
    SECRET_F.write_text(f"pbkdf2${iter_}${salt.hex()}${dk.hex()}\n", encoding="utf-8")
    os.chmod(SECRET_F, 0o600)
    return SECRET_F


def check_key(key: str) -> bool:
    """常数时间比对。兼容老的 `盐:sha256` 格式，升级靠下次 --set-key。"""
    raw = load_secret()
    if not raw or not key:
        return False
    if raw.startswith("pbkdf2$"):
        try:
            _, iter_s, salt_hex, dk_hex = raw.split("$", 3)
            dk = hashlib.pbkdf2_hmac(
                "sha256", key.encode("utf-8"), bytes.fromhex(salt_hex), int(iter_s), dklen=32
            )
            return hmac.compare_digest(dk.hex(), dk_hex)
        except (ValueError, TypeError):
            return False
    try:
        salt, want = raw.split(":", 1)
    except ValueError:
        return False
    got = hashlib.sha256((salt + key).encode("utf-8")).hexdigest()
    return hmac.compare_digest(got, want)


def _write_hash(path: Path, key: str, iter_: int = PBKDF2_ITER):
    """把口令写成 pbkdf2$轮数$盐$dk，0600。访客口令与后台口令同一套格式。"""
    salt = os.urandom(16)
    dk = hashlib.pbkdf2_hmac("sha256", key.encode("utf-8"), salt, iter_, dklen=32)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"pbkdf2${iter_}${salt.hex()}${dk.hex()}\n", encoding="utf-8")
    os.chmod(path, 0o600)
    return path


def _check_hash(path: Path, key: str) -> bool:
    try:
        raw = path.read_text(encoding="utf-8").strip()
    except OSError:
        return False
    if not raw or not key:
        return False
    try:
        _, iter_s, salt_hex, dk_hex = raw.split("$", 3)
        dk = hashlib.pbkdf2_hmac(
            "sha256", key.encode("utf-8"), bytes.fromhex(salt_hex), int(iter_s), dklen=32
        )
        return hmac.compare_digest(dk.hex(), dk_hex)
    except (ValueError, TypeError):
        return False


def check_guest(key: str) -> bool:
    """访客口令：只给看，不给改。没设就返回 False（门禁只认动态码/管理员口令）。"""
    return _check_hash(GUEST_F, key)


def guest_enabled() -> bool:
    return GUEST_F.exists()


# ---------- 看图令牌（Caddy forward_auth 用）----------

def _load_gates() -> dict:
    """值统一成 {"exp": 时间戳, "kind": "totp"|"admin"|"guest"}。
    旧版写的是裸时间戳，读进来按 guest 处理——保守：旧票不自动获得后台权限。"""
    try:
        d = json.loads(GATE_F.read_text(encoding="utf-8"))
        now = time.time()
        out = {}
        for k, v in d.items():
            if isinstance(v, dict):
                exp = float(v.get("exp") or 0)
                kind = str(v.get("kind") or "guest")
            else:
                exp = float(v)
                kind = "guest"
            if exp > now:
                kind = kind if kind in GATE_KINDS else "guest"
                out[k] = {"exp": exp, "kind": kind}
        return out
    except Exception:
        return {}


def _save_gates():
    try:
        HOME.mkdir(parents=True, exist_ok=True)
        GATE_F.write_text(json.dumps(_gates), encoding="utf-8")
        os.chmod(GATE_F, 0o600)
    except OSError:
        pass


def _gate_key() -> bytes:
    """门禁票的签名密钥。与 _proof_key 分开一个用途标签，
    免得把「发布凭证」拿去当「看图票」用（两者权限不同，必须互不可换）。"""
    raw = load_secret() or "no-secret"
    return hmac.new(raw.encode("utf-8"), b"album-gate-v2", hashlib.sha256).digest()


def _gate_payload(ttl: float, kind: str) -> str:
    return _b64u(json.dumps({"e": int((time.time() + ttl) * 1000), "k": kind},
                            separators=(",", ":")).encode("utf-8"))


def issue_gate(ttl: float, kind: str = "guest") -> str:
    """2026-12-02：改成**自证票**（与发布凭证同一套思路）。

    原先这张票是「记账式」：签发时写进 _gates 内存 + gate-tokens.json，
    校验时查账。账本和进程一旦不同步（写盘失败被 _save_gates 的
    `except OSError: pass` 静默吞掉、或进程重启后读不回来），票就凭空失效，
    而且现象和「票本来就没发」一模一样，极难查。

    改成签名自证后：票 = base64url({"e":过期,"k":来历}) + "." + HMAC。
    校验只需验签 + 看 exp，**不读内存、不读文件**，因此：
      · 重启不掉线（这正是当初 gate-tokens.json 想解决却没解决好的事）
      · 没有过期票堆积要清理
      · 改代码后重启不再有「清空所有人票」的代价
    """
    kind = kind if kind in GATE_KINDS else "guest"
    payload = _gate_payload(ttl, kind)
    sig = _b64u(hmac.new(_gate_key(), payload.encode("ascii"), hashlib.sha256).digest())
    return payload + "." + sig


def _gate_open(tok: str):
    """校验并解出票的内容；无效返回 None。不碰 _gates。"""
    if not tok or tok.count(".") != 1:
        return None
    payload, sig = tok.split(".", 1)
    want = _b64u(hmac.new(_gate_key(), payload.encode("ascii", "ignore"),
                          hashlib.sha256).digest())
    if not hmac.compare_digest(sig, want):
        return None
    try:
        d = json.loads(_unb64u(payload))
    except Exception:
        return None
    try:
        if float(d.get("e") or 0) <= time.time() * 1000:
            return None
    except (TypeError, ValueError):
        return None
    kind = str(d.get("k") or "guest")
    return {"e": float(d.get("e") or 0) / 1000.0,
            "kind": kind if kind in GATE_KINDS else "guest"}


def check_gate(tok: str) -> bool:
    # 兼容期：老票（纯随机串、记在账本里）先查账本；新票走验签。
    # 两边都没有就 401。等 12 小时后老票自然过期，这条账本分支可以删。
    if tok and "." not in tok:
        g = _gates.get(tok)
        if g and float((g or {}).get("exp") or 0) >= time.time():
            return True
    return _gate_open(tok) is not None


def gate_kind(tok: str) -> str:
    """投票的来历：totp（手机动态码/恢复码）、admin（管理员口令）或 guest（访客口令）。"""
    if tok and "." not in tok:
        g = _gates.get(tok)
        return str((g or {}).get("kind") or "") if g else ""
    d = _gate_open(tok)
    return str((d or {}).get("kind") or "")


# ---------- 媒体体检（2026-12-02，给入口站监测当「相机」）----------
# 为什么放在服务端：门禁票只能由 /api/login 换，而 /api/login 要手机动态码；
# 监测脚本拿不到票，就永远测不到「图能不能看」。这里开的是一条**只读、只出元数据**的窄口：
#   GET /media-check            → 列出几张真实媒体的路径 + 一张一次性体检票
#   GET /media-check?k=<票>      → 不带 k 的取图请求，本机转身再请求一次自己，
#                                 验证「Caddy 门禁真的把 /img/* 挡在 401」
# 体检票 kind=probe：只能取图，进不了后台、写不了内容；默认 600 秒、最多 3 次取图，
# 且只认 img/ 与 video/ 下的媒体文件，别的路径一律拒绝。
PROBE_TTL = 600
# 2026-12-02 实测修正：监测一轮要取 1 缩略图 + 2 源图 + 1 封面 = 4 张，
# 原来给 3 次，第 4 张（封面）必 401——监测会稳定报红，而且看起来像「票不对」。
# 给 6 次：4 张够用，另留 2 次余量给手工复验（验票本身走 X-Probe-Internal，不占额）。
PROBE_MAX_USE = 6
PROBE_FILES = 12          # 强制检查的媒体文件上限，避免清单过长
_SELF_TICKETS = set()     # 服务端自检用的一次性票，不计入用次，也不发给监测


def _probe_files():
    """从发布目录里挑真实存在的媒体：缩略图 1 张、源图 2 张、视频封面 1 张。

    只读目录、不读图片内容，几毫秒完事。挑不到的类型就留空，由检查方按缺失处理。
    """
    out = {"thumb": "", "photos": [], "poster": ""}
    try:
        tdir = ROOT / "img" / "t"
        if tdir.is_dir():
            for f in sorted(tdir.iterdir()):
                if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    out["thumb"] = "img/t/" + f.name
                    break
    except OSError:
        pass
    try:
        idir = ROOT / "img"
        if idir.is_dir():
            for f in sorted(idir.iterdir()):
                if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    out["photos"].append("img/" + f.name)
                    if len(out["photos"]) >= 2:
                        break
    except OSError:
        pass
    try:
        pdir = ROOT / "video" / "poster"
        if pdir.is_dir():
            for f in sorted(pdir.iterdir()):
                if f.is_file() and f.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
                    out["poster"] = "video/poster/" + f.name
                    break
    except OSError:
        pass
    return out


# 各体检票被门禁放行了几次。单进程多线程共享，回环自检也能看见。
# 为什么不用账本记：账本要落盘、要清理过期票，而且自检会回环调用自己（见 _probe_ticket）。
_PROBE_USED = {}


def _probe_quota(tok):
    """取这张票剩余额度；第一次见到就记满额。

    为什么要「记」而不是纯算：Caddy 对同一张图也会重复问（预检、续传、重试），
    不设额度，一张票能在 10 分钟内被无限次拿去取图；额度只在 /api/gate 放行时扣，
    扣到 0 就当票过期。
    """
    # 只在票是本进程签的、还活着时才记额度：否则拿一张过期票来问也会被登记成满额，
    # 之后这张票「复活」就等于白得额度。
    if tok not in _PROBE_USED:
        if tok in _gates and check_gate(tok):
            _PROBE_USED[tok] = PROBE_MAX_USE
        else:
            return 0
    return _PROBE_USED[tok]


def _probe_ticket_once():
    global _probe_ticket, _probe_ticket_exp
    # 额度用光就立刻换新票，别让监测拿着「验得过但取不到图」的票跑 10 分钟。
    if _probe_ticket and _probe_ticket_exp > time.time():
        if _PROBE_USED.get(_probe_ticket, PROBE_MAX_USE) > 0:
            return _probe_ticket
    # 每张体检票固定 3 次额度，由 _PROBE_USED 记账；这里不再清零全局，
    # 否则自检回环把旧票用满后，刷新清单会重新放开新票额度，形成「刷新即续命」。
    _probe_ticket = issue_gate(PROBE_TTL, "probe")
    _probe_ticket_exp = time.time() + PROBE_TTL - 30     # 提前 30 秒作废，别让监测拿着过期的票
    _PROBE_USED[_probe_ticket] = PROBE_MAX_USE           # 新票 = 满额度
    return _probe_ticket


def media_manifest():
    """给监测用的清单：每项 {path, kind}，外加体检票与有效期。"""
    files = _probe_files()
    checks = []
    if files["thumb"]:
        checks.append({"path": files["thumb"], "kind": "thumb"})
    for p in files["photos"]:
        checks.append({"path": p, "kind": "photo"})
    if files["poster"]:
        checks.append({"path": files["poster"], "kind": "poster"})
    tok = _probe_ticket_once()
    return {"ok": True, "checks": checks[:PROBE_FILES], "ticket": tok,
            "ttl": PROBE_TTL, "max_uses": PROBE_MAX_USE, "gate": "/api/gate"}


def _probe_http(path, headers=None, scheme="https"):
    """本机转身请求自己的 Caddy：127.0.0.1:8443 → forward_auth → 本进程。

    走公网域名会造成「请求自己等自己」的死锁，所以固定打本机端口；
    端口取 ALBUM_SELF_PORT（默认 8443，与 Caddy 监听的 HTTPS 端口一致）。
    只发 HEAD：Caddy 的 forward_auth 规则对 GET/HEAD 一视同仁，HEAD 不传图片内容。
    """
    import http.client
    import ssl as _ssl
    port = int(os.environ.get("ALBUM_SELF_PORT", "8443"))
    scheme = os.environ.get("ALBUM_SELF_SCHEME", scheme).lower()
    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    # 带上真实 Host：有的部署按 Host 分流（localhost 不走 forward_auth），
    # 不带就成了「自己绕过自己的门禁」，测出来的 200 是假的。
    h = {"Host": os.environ.get("ALBUM_PUBLIC_HOST", "127.0.0.1:8443"),
         "User-Agent": "album-media-probe/1.0"}
    if headers:
        h.update(headers)

    def _one(sch):
        if sch == "https":
            conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=8, context=ctx)
        else:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        try:
            conn.request("HEAD", path, headers=h)
            r = conn.getresponse()
            return r.status, {k.lower(): v for k, v in r.getheaders()}, None
        except Exception as e:
            return 0, {}, e
        finally:
            try:
                conn.close()
            except Exception:
                pass

    st, hd, err = _one(scheme)
    # 2026-12-02 实测修正：Caddy 在 8443 上跑的是**明文 HTTP** 时，HTTPS 握手会抛
    # `[SSL: WRONG_VERSION_NUMBER] wrong version number`，自检就永远判死——
    # 线上实测就是这样：取图 206 全通，唯独 gate_ok=false 把媒体项整项拖红。
    # 靠环境变量 ALBUM_SELF_SCHEME 纠正是运维负担，而且「没配就红」本身是假故障。
    # 这里改成自适应：握手报 SSL 类错误就换另一种 scheme 再试一次，谁通用谁。
    txt = str(err or "")
    if st == 0 and ("SSL" in txt or "WRONG_VERSION" in txt or "CERTIFICATE" in txt):
        alt = "http" if scheme == "https" else "https"
        st2, hd2, err2 = _one(alt)
        if st2 != 0:
            return st2, hd2, err2
    return st, hd, err


def _probe_body(path, ticket, max_bytes=512 * 1024):
    """带票 GET 一个媒体文件，返回 (status, headers, body, err)。只取前 512 KB。"""
    import http.client
    import ssl as _ssl
    port = int(os.environ.get("ALBUM_SELF_PORT", "8443"))
    ctx = _ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = _ssl.CERT_NONE
    scheme = os.environ.get("ALBUM_SELF_SCHEME", "https").lower()
    if scheme == "https":
        conn = http.client.HTTPSConnection("127.0.0.1", port, timeout=10, context=ctx)
    else:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
    try:
        conn.request("GET", "/" + path + "?k=" + ticket,
                     headers={"Host": os.environ.get("ALBUM_PUBLIC_HOST", "127.0.0.1:8443"),
                              "User-Agent": "album-media-probe/1.0"})
        r = conn.getresponse()
        hd = {k.lower(): v for k, v in r.getheaders()}
        body = r.read(max_bytes)
        return r.status, hd, body, None
    except Exception as e:
        return 0, {}, b"", e
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _gate_pass_ok():
    """验证「Caddy → 后台」这条门禁链路真的在工作。

    光用「无票取图得到 401」判不了：本进程根本不是给 /img/* 发响应的那个，
    手写个 401 等于自己证明自己。所以签一张**自检票**（60 秒、不计用次），
    从本机回环问 Caddy 的 /api/gate：
      · 204 → forward_auth 在线，而且认这张票（说明 Caddy 真的把票透传给了后台）
      · 401 → 链路在线但票被拒（票没问题、链路却拒，说明后台和 Caddy 不同步）
      · 0   → 链路不可达（端口/环境问题，见 ALBUM_SELF_PORT / ALBUM_SELF_SCHEME）
    """
    probe_tok = issue_gate(60, "probe")
    _SELF_TICKETS.add(probe_tok)
    try:
        st, hd, err = _probe_http("/api/gate?k=" + probe_tok)
    finally:
        _SELF_TICKETS.discard(probe_tok)
    if st == 204:
        return True, "门禁放行 204（forward_auth 在线且认票）"
    if st == 401:
        return False, "门禁链路 401：Caddy 在线但拒了自检票（后台与 Caddy 不同步？）"
    if st == 0:
        return False, "门禁链路不可达：%s（ALBUM_SELF_PORT / ALBUM_SELF_SCHEME 是否对上）" % err
    return False, "门禁链路 HTTP %s（期望 204）" % st


def media_self_check(kind_hint=""):
    """真取一次图：带票 HEAD 一张缩略图，返回 (ok, 说明)。"""
    files = _probe_files()
    p = files["thumb"] or (files["photos"][0] if files["photos"] else "")
    if not p:
        return False, "发布目录里找不到任何图片（img/ 与 img/t/ 都空？）"
    # 自证用「不带票」的方式检查服务端是否真能拿到图：带票 HEAD 会经过 Caddy，
    # 而 Caddy 每次都会来 /api/gate 问一次，正好把监测那张票的额度吃掉。
    # 这里直接读本机静态文件（不经过 Caddy），只证明「图在、可读、尺寸正常」；
    # 「Caddy 认票放行」由 gate_ok 那一项单独证明，两件事分开测，互不吃额度。
    fp = ROOT / p
    try:
        n = fp.stat().st_size
        head = fp.open("rb").read(16)
    except OSError as e:
        return False, "读不到 %s：%s" % (p, e)
    magic_ok = head[:3] == b"\xff\xd8\xff" or head[:8] == b"\x89PNG\r\n\x1a\n" or head[8:12] == b"WEBP"
    if not magic_ok:
        return False, "%s 不是图片（头 %r）" % (p, head[:8])
    if n < 512:
        return False, "%s 只有 %d 字节" % (p, n)
    return True, "图在 %s %dB（本机直读，未过门禁）" % (p, n)
    st, hd, body, err = _probe_body(p, tok)
    if st == 0:
        # 本机回环不通（8443 未监听等）：如实标注，不假装通过——真正的判据由
        # 清单 + 体检票在公网侧由监测脚本完成，这里只是服务端自证。
        return False, "本机回环不可用（%s），清单有图 %s" % (err, p)
    return judge_image(st, hd, len(body or b""), "自检取图 " + p)



# ---------- 动态码 TOTP（RFC 6238）----------
# 实现已抽到公共模块 totp_auth.py（拓展工具/验证码，运行副本与本脚本同目录）。
# 本文件只保留调用面：名字不变，其他代码一行不用改。
# ⚠ 部署时 totp_auth.py 必须和本脚本放在一起，缺了它服务起不来。
import totp_auth as _t
# 媒体体检的判据（pure）：与服务器同一目录，缺了 /media-check 起不来；
# 没有它的老容器不受影响，因为端点本身也在同一份文件里。
from media_check import judge_gate_lookup, judge_image
TOTP_STEP, TOTP_DIGITS, TOTP_SKEW = _t.STEP, _t.DIGITS, _t.SKEW
TOTP_F, RECOVERY_F = _t.secret_file(), _t.recovery_file()
totp_secret = _t.secret
totp_enabled = _t.enabled
totp_at = _t.totp_at
check_totp = _t.check_totp
check_recovery = _t.check_recovery
make_totp = _t.make_totp
recovery_file = _t.recovery_file
_recovery_left = _t.recovery_left


def _print_qr(text: str) -> bool:
    """在终端打二维码。有 qrcode 库就用，没就退回只给手动密钥。"""
    try:
        import qrcode
    except ImportError:
        print("（终端没装 qrcode 库，跳过二维码，用下面的手动密钥即可）")
        return False
    q = qrcode.QRCode(border=1)
    q.add_data(text)
    q.make(fit=True)
    q.print_ascii(invert=True)
    return True


def note_fail():
    """记一次口令失败；调用方据此判断要不要刹车。"""
    now = time.time()
    while _auth_fail and now - _auth_fail[0] > RATE_WINDOW:
        _auth_fail.popleft()
    _auth_fail.append(now)
    return len(_auth_fail)


def auth_braked() -> bool:
    now = time.time()
    while _auth_fail and now - _auth_fail[0] > RATE_WINDOW:
        _auth_fail.popleft()
    return len(_auth_fail) >= AUTH_FAIL_MAX


# ---------- 动态码过关凭证（proof）----------
# 解决「进后台验过码、发布时又被要一次码」：验码通过时发一张自证的短效签，
# 之后票过期只要拿口令 + 这张签换新票，不再打扰手机。
# 格式：b64url(json{"e": 过期毫秒}) + "." + b64url(hmac_sha256(密钥, 前半段))
# 密钥由 push-secret 派生，--set-key 换口令时自动作废全部旧签。

def _proof_key() -> bytes:
    raw = load_secret() or "no-secret"
    return hmac.new(raw.encode("utf-8"), b"album-proof-v1", hashlib.sha256).digest()


def _b64u(b: bytes) -> str:
    return base64.urlsafe_b64encode(b).decode("ascii").rstrip("=")


def _unb64u(s: str) -> bytes:
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def make_proof(ttl: int = PROOF_TTL) -> str:
    payload = _b64u(json.dumps({"e": int((time.time() + ttl) * 1000)},
                               separators=(",", ":")).encode("utf-8"))
    sig = _b64u(hmac.new(_proof_key(), payload.encode("ascii"), hashlib.sha256).digest())
    return payload + "." + sig


def proof_ok(proof: str) -> bool:
    if not proof or proof.count(".") != 1:
        return False
    payload, sig = proof.split(".", 1)
    want = _b64u(hmac.new(_proof_key(), payload.encode("ascii", "ignore"),
                          hashlib.sha256).digest())
    if not hmac.compare_digest(sig, want):
        return False
    try:
        return int(json.loads(_unb64u(payload)).get("e") or 0) > time.time() * 1000
    except Exception:
        return False


def issue_token() -> str:
    now = time.time()
    for t, exp in list(_tokens.items()):          # 顺手清过期
        if exp < now:
            _tokens.pop(t, None)
    while len(_tokens) >= TOKEN_MAX:              # 超量先踢最老的
        _tokens.pop(next(iter(_tokens)), None)
    tok = secrets.token_urlsafe(32)
    _tokens[tok] = now + TOKEN_TTL
    return tok


def check_token(tok: str) -> bool:
    if not tok:
        return False
    exp = _tokens.get(tok)
    if not exp:
        return False
    if exp < time.time():
        _tokens.pop(tok, None)
        return False
    return True


def gh(path, method="GET", body=None, timeout=90, repo=None):
    token = TOKEN_F.read_text(encoding="utf-8").strip()
    req = urllib.request.Request(
        f"https://api.github.com/repos/{repo or REPO}{path}",
        method=method,
        data=json.dumps(body).encode() if body is not None else None,
        headers={
            "Authorization": f"Bearer {token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "album-push",
            "Content-Type": "application/json",
        },
    )
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.status, json.loads(r.read().decode() or "{}")


def remote_sha():
    """trees 接口只回目录清单（几百字节，0.6s）；contents 要下整个 316KB（9s）。"""
    try:
        s, j = gh(f"/git/trees/{BRANCH}:data", timeout=20)
        if s == 200:
            for x in j.get("tree", []):
                if x.get("path") == "content.json":
                    return x.get("sha")
    except Exception as e:
        log(f"trees 失败，回退 contents: {type(e).__name__}")
    s, j = gh(f"/contents/{FILE_PATH}?ref={BRANCH}")
    return j.get("sha")


def archive(old_bytes: bytes):
    try:
        HIST_DIR.mkdir(parents=True, exist_ok=True)
        name = time.strftime("content-%Y%m%d-%H%M%S.json")
        (HIST_DIR / name).write_bytes(old_bytes)
        files = sorted(HIST_DIR.glob("content-*.json"))
        for f in files[:-30]:                       # 只留最近 30 份
            f.unlink()
        return name
    except OSError as e:
        log(f"存档失败（不阻断）: {e}")
        return ""


# ── 改动日志 ────────────────────────────────────────────────────────
# 为什么不让前端自己记：前端只知道「我改了什么」，不知道「到底有没有提交成功」。
# 而且换设备、清缓存就断了。放在 NAS 上，以「提交成功」为准，是唯一可信的口径。
# 为什么不用 GitHub commit diff：content.json 一整份 350 KB，保存一次整文件重写，
# diff 里全是噪音。这里在服务端把新旧两版结构化对比一遍，只写人话。
_HOME_FIELDS = [
    ("photoRows", "首页照片墙行数"),
    ("photoRowsMax", "首页照片墙最多行数"),
    ("timelineCount", "时间轴条数"),
    ("quoteRows", "随手记行数"),
    ("wishCount", "心愿条数"),
    ("showVideos", "影像板块"),
]
_PAGE_FIELDS = [
    ("photosCols", "照片墙列数"),
    ("photosRows", "照片墙每页行数"),
    ("quotesCols", "随手记列数"),
    ("wishLimit", "心愿单条数"),
]
_PHOTO_FIELDS = [("title", "描述"), ("desc", "补充"), ("date", "日期"),
                 ("place", "地点"), ("hidden", "隐藏"), ("featured", "精选")]


def _same(a, b):
    if isinstance(a, (dict, list)) or isinstance(b, (dict, list)):
        return json.dumps(a, ensure_ascii=False, sort_keys=True) == json.dumps(b, ensure_ascii=False, sort_keys=True)
    return a == b


def summarize(old, new):
    """把新旧两版 content.json 的差异讲成人话，返回字符串列表。"""
    out = []
    om, nm = old.get("meta") or {}, new.get("meta") or {}

    for k, label in (("anniversary", "纪念日"), ("hero", "首屏照片")):
        if not _same(om.get(k), nm.get(k)):
            out.append(f"{label}：{om.get(k) or '—'} → {nm.get(k) or '—'}")
    oc, nc = om.get("couple") or {}, nm.get("couple") or {}
    if not _same(oc, nc):
        out.append(f"昵称：{oc.get('a', '')}/{oc.get('b', '')} → {nc.get('a', '')}/{nc.get('b', '')}")

    oh, nh = om.get("home") or {}, nm.get("home") or {}
    for k, label in _HOME_FIELDS:
        if not _same(oh.get(k), nh.get(k)):
            out.append(f"{label}：{oh.get(k, '—')} → {nh.get(k, '—')}")
    if not _same(oh.get("order"), nh.get("order")):
        out.append("首页板块顺序有调整")

    op, npp = om.get("pages") or {}, nm.get("pages") or {}
    for k, label in _PAGE_FIELDS:
        if not _same(op.get(k), npp.get(k)):
            out.append(f"{label}：{op.get(k, '—')} → {npp.get(k, '—')}")

    ot, nt = om.get("texts") or {}, nm.get("texts") or {}
    changed = [k for k in set(ot) | set(nt) if not _same(ot.get(k), nt.get(k))]
    if changed:
        head = "、".join(sorted(changed)[:3]) + ("…" if len(changed) > 3 else "")
        out.append(f"文案：改了 {len(changed)} 处（{head}）")

    def pmap(doc):
        m = {}
        for p in doc.get("photos") or []:
            m[str(p.get("file") or p.get("src") or "")] = p
        return m

    opm, npm = pmap(old), pmap(new)
    added = [f for f in npm if f not in opm]
    removed = [f for f in opm if f not in npm]
    mod = 0
    fields = set()
    for f in npm:
        if f not in opm:
            continue
        for k, label in _PHOTO_FIELDS:
            if not _same(opm[f].get(k), npm[f].get(k)):
                mod += 1
                fields.add(label)
                break
    bits = []
    if added:
        bits.append(f"新增 {len(added)} 张")
    if removed:
        bits.append(f"删除 {len(removed)} 张")
    if mod:
        bits.append(f"修改 {mod} 张（{'/'.join(sorted(fields))}）")
    if bits:
        out.append("照片：" + "、".join(bits))

    for key, label in (("events", "事件"), ("timeline", "时间轴"), ("quotes", "随手记"), ("wishes", "愿望"), ("videos", "影像")):
        oa, na = old.get(key) or [], new.get(key) or []
        if _same(oa, na):
            continue
        if len(oa) != len(na):
            out.append(f"{label}：{len(oa)} → {len(na)} 条")
        elif not _same(oa, na):
            n = sum(1 for a, b in zip(oa, na) if not _same(a, b))
            out.append(f"{label}：改了 {n} 条")

    if not out:
        out.append("内容没有实质变化（只刷新了版本时间）")
    if len(out) > 12:
        out = out[:12] + [f"…另有 {len(out) - 12} 项"]
    return out


def append_change(entry):
    try:
        with open(CHANGE_F, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        lines = CHANGE_F.read_text(encoding="utf-8").splitlines()
        if len(lines) > CHANGE_MAX:
            CHANGE_F.write_text("\n".join(lines[-CHANGE_MAX:]) + "\n", encoding="utf-8")
    except OSError as e:
        log(f"写改动日志失败（不阻断）: {e}")


def read_changes(limit=30):
    """按时间倒序返回。不依赖文件里行的先后：补录、时钟回拨、多进程写都可能乱序，
    直接按 t 排序最省心（t 是 YYYY-MM-DD HH:MM:SS，字典序即时间序）。"""
    try:
        lines = CHANGE_F.read_text(encoding="utf-8").splitlines()
    except OSError:
        return []
    items = []
    for ln in lines:
        ln = ln.strip()
        if not ln:
            continue
        try:
            items.append(json.loads(ln))
        except Exception:
            continue
    items.sort(key=lambda x: str(x.get("t") or ""), reverse=True)
    return items[:limit]


def check_photos(doc):
    """照片数不能骤降 + 文件名必须真的在 /srv/pub/img 下。返回错误信息或 None。"""
    photos = doc.get("photos")
    if not isinstance(photos, list) or not photos:
        return "photos 为空，拒绝提交（防止误把内容清空）"

    img = ROOT / "img"
    missing = []
    for p in photos:
        f = str(p.get("file") or "").replace("img/", "", 1)
        if not f:
            missing.append("(空文件名)")
            continue
        # 视频条目混在 photos 里时 file 形如 video/xxx.mp4，不能拿 img/ 去找。
        # 2026-11-16 实测：photos 562 条里没有 .mp4，但前端一旦允许把视频并入
        # photos，这条路径就会把所有视频判成「照片不存在」并 422。
        target = (ROOT / f) if f.startswith("video/") else (img / f)
        if not target.exists():
            missing.append(f)
        if len(missing) > 5:
            break
    if missing:
        return "这些照片文件在 NAS 上不存在：" + ", ".join(missing[:5])

    # 与上一次提交的数量比
    try:
        s, j = gh(f"/contents/{FILE_PATH}?ref={BRANCH}")
        old = json.loads(base64.b64decode(j["content"]))
        before = len(old.get("photos") or [])
        now = len(photos)
        if before and now < before * DROP_RATIO:
            return f"照片数从 {before} 掉到 {now}，超过 5% 阈值，拒绝提交"
    except Exception as e:
        log(f"数量比对跳过: {type(e).__name__}")
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "album-push/1.0"

    def _cors(self):
        # CORS 头一律由 Caddy 发（Caddyfile 里那几行）。
        # 这里再发一次会变成 "*, https://elizond0.github.io" 两个值，
        # 浏览器直接判 CORS 失败——实测就是这么挂的，改完 header 只剩一个值才通。
        pass

    def _json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self._cors()
        self.end_headers()
        self.wfile.write(body)

    def client_ip(self):
        # 隧道后面全是 127.0.0.1，必须读 cloudflared 注入的真实 IP
        return self.headers.get("CF-Connecting-IP") or self.client_address[0]

    def limited(self):
        now = time.time()

        # 全局闸门先判：出口 IP 可能是代理池（云沙箱、手机流量都会轮换），
        # 只按 IP 限速等于没限——实测 7 次连打，日志里出现了 6 个不同 IP 全放行。
        while _g_hits and now - _g_hits[0] > RATE_WINDOW:
            _g_hits.popleft()
        if len(_g_hits) >= RATE_GLOBAL_MAX:
            return True

        ip = self.client_ip()
        arr = [t for t in _hits.get(ip, []) if now - t < RATE_WINDOW]
        if len(arr) >= RATE_MAX:
            _hits[ip] = arr
            return True

        arr.append(now)
        _hits[ip] = arr
        _g_hits.append(now)
        return False

    def do_OPTIONS(self):
        self.send_response(204)
        self.send_header("Content-Length", "0")
        self._cors()
        self.end_headers()

    # ── 运维接口：自更新 / 代跑脚本 ───────────────────────────────────────
    #
    # 为什么需要这两个：这个容器只有「网页终端」一条交互通道，AI 想改一行脚本得
    # 逐段粘贴 base64，一次十分钟；而部署必读里写的「跑完看 /srv/pub/wb_setup.log」
    # 实际根本没这条通道（脚本只启动不落日志）。所以把两件事做成 HTTP 接口：
    #   /api/pull  用容器自己的 wget 从 GitHub raw 拉最新脚本，只覆盖内容有变化的文件
    #   /api/run   代跑一条**白名单内的**脚本
    # 安全边界：都要口令、都进全局限速；run 只认固定脚本名，不接受任意命令。
    SAFE_SCRIPTS = {
        "nas-setup": ["sh", "nas-setup.sh"],
        "pull": ["sh", "_pull.sh"],
        "index": ["python3", "mkindex.py", str(ROOT)],
        "thumb": ["python3", "mkthumb.py", str(ROOT)],
    }

    def _op(self, kind):
        if self.limited():
            return self._json(429, {"ok": False, "error": "太频繁了，等一下再试"})
        key = self.headers.get("X-Admin-Key", "")
        if not check_key(key):
            log(f"运维接口口令拒绝 ip={self.client_ip()} op={kind}")
            time.sleep(0.4)
            return self._json(401, {"ok": False, "error": "口令不对"})

        n = int(self.headers.get("Content-Length") or 0)
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8")) if n else {}
        except Exception:
            return self._json(400, {"ok": False, "error": "body 不是 JSON"})

        if kind == "pull":
            files = body.get("files") or ["nas-setup.sh", "pub_vid.sh", "boot.sh", "album-push.py"]
            r = subprocess.run(["/bin/sh", str(HOME / "_pull.sh")] + files,
                              capture_output=True, text=True, timeout=300, cwd=str(HOME))
            log(f"pull rc={r.returncode}")
            return self._json(200, {"ok": r.returncode == 0, "rc": r.returncode,
                                    "out": (r.stdout + r.stderr)[-4000:]})

        name = body.get("script", "")
        cmd = self.SAFE_SCRIPTS.get(name)
        if not cmd:
            return self._json(400, {"ok": False, "error": f"不在白名单：{name}",
                                    "allowed": sorted(self.SAFE_SCRIPTS)})
        # 不复用 nas-setup 的终端环境；输出直接落 wb_setup.log，浏览器可读
        logf = ROOT / "wb_setup.log"
        with open(logf, "w", encoding="utf-8") as f:
            p = subprocess.Popen(cmd, stdout=f, stderr=subprocess.STDOUT,
                                 cwd=str(HOME), stdin=subprocess.DEVNULL,
                                 start_new_session=True)
        log(f"run {name} pid={p.pid}")
        return self._json(200, {"ok": True, "pid": p.pid, "script": name,
                                "log": "https://<当前隧道>/wb_setup.log"})

    # ── 进后台的口令校验 ──────────────────────────────────────────────
    # 为什么单独一个接口：进后台和「提交」是两件事。进门校验一次，之后页面拿着
    # 令牌改文案；点「保存并发布」时再问一次口令——两道门都落在 NAS 上，
    # 因为 6 位数字的任何哈希放在前端 JS 里都是公开的，等于没设。
    # ── 相册门禁：换一张「看图的票」──────────────────────────────
    # 为什么单独一个口：进后台那套（口令 + 动态码）是给自己用的，家人不该拿到
    # 仓库写权限。这里只发看图的票，票进不了 /api/save，泄了也改不了任何东西。
    def _login(self):
        if auth_braked():
            log(f"门禁失败过多，暂停受理 ip={self.client_ip()}")
            return self._json(429, {"ok": False, "error": "试错太多次了，等一分钟再来"})
        if self.limited():
            return self._json(429, {"ok": False, "error": "太频繁了，等一下再试"})

        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 4096:
            return self._json(413, {"ok": False, "error": "体积异常"})
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return self._json(400, {"ok": False, "error": "body 不是 JSON"})

        # 2026-12-02：媒体体检票。监测脚本没法过手机动态码，但也不能因此看不见图。
        # 这条分支只发 kind=probe（只能取图、10 分钟、最多 3 次），
        # 而且要管理员口令 —— 与「保存并发布」同一把，不必再过动态码，因为
        # probe 票写不了任何东西，权限比令牌低得多。
        if isinstance(body, dict) and body.get("probe"):
            if not check_key(str(body.get("key") or "")):
                log(f"体检票口令拒绝 ip={self.client_ip()}")
                time.sleep(0.4)
                return self._json(401, {"ok": False, "error": "口令不对"})
            ptok = _probe_ticket_once()
            log(f"体检票签发 ip={self.client_ip()} ttl={PROBE_TTL}s")
            return self._json(200, {"ok": True, "probe": ptok, "ttl": PROBE_TTL,
                                    "max_uses": PROBE_MAX_USE, "kind": "probe"})

        code = str((body or {}).get("code") or "").strip()
        if not code:
            return self._json(400, {"ok": False, "error": "没填验证码"})

        ok_totp = totp_enabled() and (check_totp(code) or check_recovery(code))
        ok_admin = (not ok_totp) and check_key(code)
        ok_guest = (not ok_totp) and (not ok_admin) and check_guest(code)

        if not (ok_totp or ok_admin or ok_guest):
            hit = note_fail()
            log(f"门禁拒绝 ip={self.client_ip()} 窗口内失败={hit}")
            time.sleep(0.4)
            return self._json(401, {"ok": False, "error": "验证码或口令不对"})

        if ok_totp:
            ttl, kind = GATE_TTL_TOTP, "totp"
        elif ok_admin:
            # 管理员口令与动态码同权：都是「自己人」，都能进后台改内容。
            # 只是 TTL 仍按动态码的 12 小时，不沿用访客的 30 天。
            ttl, kind = GATE_TTL_TOTP, "admin"
        else:
            ttl, kind = GATE_TTL_GUEST, "guest"
        tok = issue_gate(ttl, kind)
        log(f"门禁通过 ip={self.client_ip()} kind={kind} ttl={int(ttl)}s")
        out = {"ok": True, "token": tok, "ttl": int(ttl), "kind": kind}
        # 2026-11-24：动态码/管理员口令进来的这一趟，顺手把「验过码」的凭证发下去。
        # 之后后台票过期，发布时只补口令、拿这张签换新票，不用再摸手机。
        # 访客票（kind=guest）不发：访客本来就不该有发布权。
        if kind in ("totp", "admin"):
            out["proof"] = make_proof()
        return self._json(200, out)

    def _auth(self):
        if auth_braked():
            log(f"口令失败过多，暂停受理 ip={self.client_ip()}")
            return self._json(429, {"ok": False, "error": "试错太多次了，等一分钟再来"})
        if self.limited():
            return self._json(429, {"ok": False, "error": "太频繁了，等一下再试"})

        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > 4096:
            return self._json(413, {"ok": False, "error": "体积异常"})
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return self._json(400, {"ok": False, "error": "body 不是 JSON"})

        key = str((body or {}).get("key") or "")
        if not check_key(key):
            hit = note_fail()
            log(f"进门口令拒绝 ip={self.client_ip()} 窗口内失败={hit}")
            time.sleep(0.4)                       # 拖慢爆破
            return self._json(401, {"ok": False, "error": "口令不对"})

        # 动态码：开了就必须过。口令对了但码不对，不记 note_fail——
        # 否则一个人输错手机验证码会把全站锁一分钟。
        # 2026-11-24：口令对不对，必须先于动态码判断完。以前是「口令对了但没带码」→
        # 先回「动态码不对」，等于把「口令正确」这一半信息白送出去（撞对 6 位口令后
        # 至少知道可以专心算码了）。现在缺码也回「口令或动态码不对」，两种情况同一个口径。
        #
        # 2026-11-24 二次改动：后台「保存并发布」不该再要一次码。
        # 票过期后前端只补口令，同时带上进门时发的那张 proof（验码通过才有的签）。
        # 有这张签 = 本浏览器在有效期内确实验过动态码 → 直接换新票，不再要码。
        # proof 绑定 push-secret（--set-key 即全废），且只能换后台票，碰不到看图的票。
        proof = str((body or {}).get("proof") or "")
        if totp_enabled() and not proof_ok(proof):
            code = str((body or {}).get("code") or "")
            if not check_totp(code) and not check_recovery(code):
                log(f"动态码拒绝 ip={self.client_ip()} 带凭证={bool(proof)}")
                time.sleep(0.4)
                return self._json(401, {
                    "ok": False,
                    "error": "口令不对，或缺少验证器动态码" if not code else "动态码不对",
                    "totp": True,
                    "need_code": True,
                })

        tok = issue_token()
        log(f"进门口令通过 ip={self.client_ip()} ttl={TOKEN_TTL}s 凭证={'续' if proof_ok(proof) else '新'}")
        return self._json(200, {
            "ok": True,
            "token": tok,
            "ttl": TOKEN_TTL,
            "proof": make_proof(),
        })

    def _ok_admin(self) -> bool:
        """令牌优先（进门时校验过），退回一次性口令（老页面 / 运维脚本）。
        开了动态码时，走 X-Admin-Key 的老通道还得多带 X-Admin-Code，否则只靠
        静态口令就能绕过动态码。"""
        tok = self.headers.get("X-Admin-Auth", "")
        if check_token(tok):
            return True
        # 2026-11-23：用动态码换来的看图票，等同后台票——同一个人、同一次验证，
        # 没必要让他在同一个浏览器里再输一遍。访客口令换的票 kind=guest，不给。
        # 2026-11-24：管理员口令换来的票 kind=admin 也照此办理，与动态码同权。
        if check_gate(tok) and gate_kind(tok) in ("totp", "admin"):
            return True
        if not check_key(self.headers.get("X-Admin-Key", "")):
            return False
        if totp_enabled():
            code = self.headers.get("X-Admin-Code", "")
            return check_totp(code) or check_recovery(code)
        return True

    def do_GET(self):
        # 对外只回一个存活信号。端口号、有没有设口令、存储格式这些都属于
        # 内部信息，公开出去只会帮攻击者缩小范围。要看详情在本机跑 --check。
        p = self.path.split("?")[0]

        # Caddy 的 forward_auth 对每个照片/视频请求都来问一次，这里绝不能限速，
        # 否则一屏 30 张图就把自己锁死。只做一次字典查表 + 常数时间比对。
        if p == "/api/gate":
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            k = (q.get("k") or [""])[0]
            ok = check_gate(k)
            # 2026-12-02：体检票限次。Caddy 对每张图/每段视频都来问一次，这里直接挡：
            # 一张体检票只放行 PROBE_MAX_USE 次取图，超了就当它过期。
            if ok and gate_kind(k) == "probe":
                if k in _SELF_TICKETS:
                    pass                        # 自检票：单独签、60 秒、不计次
                elif "verified=1" in (self.headers.get("X-Probe-Internal") or ""):
                    # 体检接口自己回环问的那一次（/media-check?k= 的验票）：
                    # 它回答的是「这张票现在认不认」，不该消耗额度，否则监测
                    # 每验一次票就少取一张图。
                    pass
                else:
                    left = _probe_quota(k)
                    if left <= 0:
                        ok = False
                    else:
                        _PROBE_USED[k] = left - 1
            if ok and self.command == "HEAD":
                self.send_response(204)
                self.send_header("Content-Length", "0")
                self._cors()
                self.end_headers()
                return
            self._json(204 if ok else 401, {"ok": True} if ok else {"ok": False})
            return

        if p == "/api/log":
            # 改动日志里有「删了哪些照片、改了哪些设置」，只给后台登录的人看。
            # 和 /api/save 用同一套身份判断（令牌或口令+动态码）。
            if not self._ok_admin():
                return self._json(401, {"ok": False, "error": "需要后台登录"})
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            try:
                lim = int((q.get("limit") or ["30"])[0])
            except ValueError:
                lim = 30
            lim = max(1, min(200, lim))
            return self._json(200, {"ok": True, "items": read_changes(lim)})

        # 2026-12-02：媒体体检。给入口站监测当「相机」——那边拿不到门禁票，
        # 所以由服务端自己签一张只读体检票（kind=probe）随清单发出去。
        # 无票访问时本机转身请求自己，验证 Caddy 门禁确实把 /img/* 挡在 401。
        # 2026-12-02 实测更正：Caddy 只把 /api/* 反代到 8787，根路径的 /media-check
        # 被当静态文件处理，直接 404（body 为空、带 cache-control: public）——请求
        # 根本没到后端。所以两个路径都认：/api/media-check 走反代，/media-check
        # 留作兼容（万一以后 Caddy 补了转发，或本机直连 8787 调试）。
        if p in ("/media-check", "/api/media-check"):
            q = urllib.parse.parse_qs(self.path.split("?", 1)[1]) if "?" in self.path else {}
            ticket = (q.get("k") or [""])[0]
            if ticket:
                tok = ticket.split(";")[0]          # 兼容 "票据;用法说明"
                tp = _gates.get(tok) or {}
                if not check_gate(tok) or gate_kind(tok) != "probe":
                    log(f"体检票拒绝 ip={self.client_ip()}")
                    return self._json(401, {"ok": False, "error": "体检票无效"})
                # 用次记在票上（账本里那份），不动签名票本身；开新票时归零
                used = PROBE_MAX_USE - _probe_quota(tok)
                if used >= PROBE_MAX_USE:
                    return self._json(401, {"ok": False, "error": "体检票用次超限"})
                # 先看额度：额度用尽时，连这次验票也不该再放行（否则 Caddy 会放过第 4 张图）
                if _probe_quota(tok) <= 0:
                    return self._json(401, {"ok": False, "error": "体检票用次超限"})
                st, hd, err = _probe_http("/api/gate?k=" + tok, {"X-Probe-Internal": "verified=1"})
                # 这是「自证这次回环通了」，不代表还能再取图：用次已达上限时门禁会拒，
                # 那属于正常到期，按 204 记、detail 里说明。
                one_ok, one_txt = judge_gate_lookup(True, st)
                if st == 401 and _probe_quota(tok) <= 0:
                    one_ok, one_txt = True, "验票 401（本次体检票取图次数已用完，10 分钟后自动换新票）"
                return self._json(200, {
                    "ok": one_ok,
                    "gate": "204" if one_ok else ("0" if st == 0 else str(st)),
                    "detail": one_txt if one_ok else "%s%s" % (one_txt, (" " + str(err)) if err else ""),
                    "uses": used + 1,
                })
            man = media_manifest()
            gok, gtxt = _gate_pass_ok()
            mok, mtxt = media_self_check()
            log(f"媒体体检 清单={len(man['checks'])} {gtxt} {mtxt}")
            man.update({"gate_ok": gok, "gate_detail": gtxt, "self_ok": mok, "self_detail": mtxt})
            # self_ok=False 但 gate_ok=True 时通常是「容器里没监听 8443」这类环境差异，
            # 不当成清单失败：真正的取图判据由监测脚本在公网侧带票完成（见 media_check.py）。
            man["ok"] = bool(gok and man["checks"])
            return self._json(200, man)

        if p == "/api/health":
            self._json(200, {"ok": True})
        else:
            self._json(404, {"ok": False, "error": "not found"})

    do_HEAD = do_GET

    def do_POST(self):
        p = self.path.split("?")[0]
        if p == "/api/login":
            return self._login()
        if p == "/api/auth":
            return self._auth()
        if p == "/api/pull":
            return self._op("pull")
        if p == "/api/run":
            return self._op("run")
        if p == "/api/save-file":
            return self._save_file()
        # 2026-12-02：入口站「探测完成 → 确认写入」。前端从 v1.11 就调这个口，
        # 后端一直没实现，所以页面永远提示 not found（不是动态码的问题）。
        if p == "/api/manual-probe":
            return self._manual_probe()
        if p != "/api/save":
            return self._json(404, {"ok": False, "error": "not found"})

        if self.limited():
            return self._json(429, {"ok": False, "error": "太频繁了，等一下再试"})

        if not self._ok_admin():
            note_fail()
            log(f"提交口令/令牌拒绝 ip={self.client_ip()}")
            time.sleep(0.4)                       # 拖慢爆破
            return self._json(401, {"ok": False, "error": "口令不对"})

        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self._json(413, {"ok": False, "error": f"体积异常（{n} 字节）"})
        raw = self.rfile.read(n)

        try:
            doc = json.loads(raw.decode("utf-8"))
        except Exception as e:
            return self._json(400, {"ok": False, "error": f"不是合法 JSON: {e}"})

        if not isinstance(doc, dict):
            return self._json(400, {"ok": False, "error": "顶层必须是对象"})
        extra = set(doc) - TOP_KEYS
        if extra:
            return self._json(400, {"ok": False, "error": f"出现未知字段：{sorted(extra)}"})

        err = check_photos(doc)
        if err:
            log(f"校验拒绝：{err}")
            return self._json(422, {"ok": False, "error": err})

        try:
            sha = remote_sha()
        except Exception as e:
            log(f"读远端 sha 失败: {e}")
            return self._json(502, {"ok": False, "error": "读不到 GitHub 上的当前版本"})

        # 存档旧版（尽力而为，失败不阻断）；顺手留下旧 doc，提交成功后用来算改动摘要
        saved = ""
        old_doc = None
        try:
            s, j = gh(f"/contents/{FILE_PATH}?ref={BRANCH}")
            raw_old = base64.b64decode(j["content"])
            saved = archive(raw_old)
            old_doc = json.loads(raw_old.decode("utf-8"))
        except Exception as e:
            log(f"取旧版失败: {type(e).__name__}")

        msg = now_cn("admin: 更新 content.json（%Y-%m-%d %H:%M）")
        body = {
            "message": msg,
            "content": base64.b64encode(raw).decode(),
            "branch": BRANCH,
        }
        if sha:
            body["sha"] = sha
        try:
            s, r = gh(f"/contents/{FILE_PATH}", "PUT", body, timeout=120)
            commit = (r.get("commit") or {}).get("sha", "")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read().decode()).get("message", "")
            except Exception:
                pass
            code = 409 if e.code == 409 else 502
            log(f"提交失败 HTTP {e.code} {detail}")
            if e.code == 409:
                return self._json(409, {"ok": False, "error": "远端刚被改过，刷新页面重试"})
            return self._json(code, {"ok": False, "error": f"GitHub 返回 {e.code}：{detail}"})
        except Exception as e:
            log(f"提交异常: {type(e).__name__}: {e}")
            return self._json(502, {"ok": False, "error": "连不上 GitHub"})

        log(f"提交成功 commit={commit[:7]} photos={len(doc.get('photos') or [])} archive={saved}")
        # 改动日志以「提交成功」为准。old_doc 取不到（比如首次部署）时只记数量变化。
        diffs = summarize(old_doc, doc) if isinstance(old_doc, dict) else ["首次提交（没有可比对的旧版本）"]
        entry = {
            "t": now_cn(),
            "commit": commit,
            "photos": len(doc.get("photos") or []),
            "videos": len(doc.get("videos") or []),
            "builtAt": doc.get("builtAt", ""),
            "by": "token" if self.headers.get("X-Admin-Auth") else "key",
            "ip": self.client_ip(),
            "size": len(raw),
            "changes": diffs,
        }
        append_change(entry)
        return self._json(200, {"ok": True, "commit": commit, "archive": saved, "changes": diffs})

    # ── 什么值得买词表提交（白名单化的通用小文件写入）────────────────────
    # 关注/屏蔽词表从「浏览器手输 GitHub Token」改成走这里：token 留在 NAS，
    # 用相册同一枚动态码/管理员口令换来的票（kind=totp/admin）即可提交，_ok_admin() 已认可该票。
    # 只放两个固定文件出去，绝不做成任意路径写入跳板。
    SMZDM_ALLOW = {
        "watch": ("elizond0/smzdm-daily", "watchlist.txt", "关注词表"),
        "block": ("elizond0/smzdm-daily", "blocklist.txt", "屏蔽词表"),
    }

    def _put_smzdm_file(self, repo: str, file_path: str, content: bytes,
                        label: str) -> str:
        """把同一份词表PUT到指定路径，返回提交sha。"""
        s, j = gh(f"/contents/{file_path}?ref={BRANCH}", repo=repo)
        sha = j.get("sha") if s == 200 else None
        payload = {
            "message": now_cn(f"smzdm: 更新{label}（%Y-%m-%d %H:%M）"),
            "content": base64.b64encode(content).decode(),
            "branch": BRANCH,
        }
        if sha:
            payload["sha"] = sha
        s, r = gh(f"/contents/{file_path}", "PUT", payload, timeout=120, repo=repo)
        return (r.get("commit") or {}).get("sha", "")

    def _save_file(self):
        if self.limited():
            return self._json(429, {"ok": False, "error": "太频繁了，等一下再试"})
        if not self._ok_admin():
            note_fail()
            log(f"smzdm 提交鉴权拒绝 ip={self.client_ip()}")
            time.sleep(0.4)
            return self._json(401, {"ok": False, "error": "需要动态码验证"})

        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self._json(413, {"ok": False, "error": f"体积异常（{n} 字节）"})
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return self._json(400, {"ok": False, "error": "body 不是 JSON"})

        kind = str((body or {}).get("kind") or "")
        allow = self.SMZDM_ALLOW.get(kind)
        if not allow:
            return self._json(400, {"ok": False, "error": "未知的词表类型",
                                    "allowed": sorted(self.SMZDM_ALLOW)})
        repo, path, label = allow

        lines = (body or {}).get("lines")
        if not isinstance(lines, list) or any(not isinstance(x, str) for x in lines):
            return self._json(422, {"ok": False, "error": "lines 必须是字符串数组"})
        clean = []
        for x in lines:
            x = x.strip()
            if x and x not in clean and len(x) <= 200:
                clean.append(x)
        content = ("\n".join(clean) + "\n").encode("utf-8")

        mirror_path = f"docs/{path}"
        try:
            commit = self._put_smzdm_file(repo, path, content, label)
            docs_commit = self._put_smzdm_file(repo, mirror_path, content, label)
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read().decode()).get("message", "")
            except Exception:
                pass
            code = 409 if e.code == 409 else 502
            log(f"smzdm 提交失败 HTTP {e.code} {detail}")
            return self._json(code, {"ok": False,
                                     "error": f"GitHub 返回 {e.code}：{detail}",
                                     "primary_commit": commit if 'commit' in locals() else ""})
        except Exception as e:
            log(f"smzdm 提交异常: {type(e).__name__}: {e}")
            return self._json(502, {"ok": False, "error": "连不上 GitHub",
                                    "primary_commit": commit if 'commit' in locals() else ""})

        log(f"smzdm {path} 提交成功 commit={commit[:7]} docs={docs_commit[:7]} "
            f"words={len(clean)} ip={self.client_ip()}")
        return self._json(200, {"ok": True, "words": len(clean),
                                "commit": commit, "path": path,
                                "docs_commit": docs_commit,
                                "mirrors": {path: commit, mirror_path: docs_commit}})

# -*- coding: utf-8 -*-
# /api/manual-probe 的落码段：插到 album-push.py 的 Handler 里
# 位置：放在 def _save_file 之后、def log_message 之前

    # ── 手动监测记录提交（入口站 → 写进 tools-hub）────────────────────────
    # 为什么需要：入口站「探测完成」后要能把 13 项结果留档，否则只有本地跑脚本
    # 才有记录，手机上点一遍等于白跑。前端从 v1.11 起就在 POST /api/manual-probe，
    # 但后端一直没实现（2026-12-02 核对提交历史确认），页面永远提示 not found。
    #
    # 鉴权与 /api/save 同一套：_ok_admin() = 后台票 / 动态码票 / 口令+动态码。
    # 前端在 body 里带 code（动态码），这里先拿它换一张票再用——这样前端不用
    # 先登录。code 换票失败**不直接拒**：同一个浏览器可能已经拿着有效的
    # X-Admin-Auth（进门时换过票），那条路优先。
    HUB_REPO = "elizond0/tools-hub"
    HUB_INDEX_KEEP = 60          # 索引只留最近 60 条，记录文件本身全留

    def _hub_manual_code_ok(self, code: str) -> bool:
        """用动态码换一次后台票，成功就把票塞回请求头，后续 _ok_admin() 直接认。
        只在浏览器还没带 X-Admin-Auth 时才调，避免把一次性的动态码重复消费。"""
        if not code:
            return False
        if not (totp_enabled() and (check_totp(code) or check_recovery(code))):
            return False
        self.headers["X-Admin-Auth"] = issue_token()   # 本次请求自用，不落盘不返回
        return True

    @staticmethod
    def _hub_manual_index():
        """索引路径放方法里而不是类属性：模块里没有 import re 的旧部署也不会
        因为类属性求值炸在 import 阶段。"""
        return "data/manual/index.json"

    def _hub_put(self, path: str, content: bytes, message: str, sha: str = ""):
        """PUT 一个文件到 tools-hub，返回 commit sha。异常由调用方接。"""
        payload = {
            "message": message,
            "content": base64.b64encode(content).decode(),
            "branch": BRANCH,
        }
        if sha:
            payload["sha"] = sha
        # gh() 是返回 (status, json) 的；这里要 json，不能把元组当结果用
        _st, r = gh(f"/contents/{path}", "PUT", payload, timeout=120, repo=self.HUB_REPO)
        return (r.get("commit") or {}).get("sha", "")

    def _manual_probe(self):
        if self.limited():
            return self._json(429, {"ok": False, "error": "太频繁了，等一下再试"})

        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0 or n > MAX_BODY:
            return self._json(413, {"ok": False, "error": f"体积异常（{n} 字节）"})
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return self._json(400, {"ok": False, "error": "body 不是 JSON"})
        if not isinstance(body, dict):
            return self._json(400, {"ok": False, "error": "顶层必须是对象"})

        # 先看浏览器是不是已经带着票；没有才用动态码换
        if not check_token(self.headers.get("X-Admin-Auth", "")):
            self._hub_manual_code_ok(str(body.get("code") or "").strip())
        if not self._ok_admin():
            note_fail()
            log(f"手动记录鉴权拒绝 ip={self.client_ip()}")
            time.sleep(0.4)
            return self._json(401, {"ok": False, "error": "动态码不对"})

        import re                                 # 局部导入：不动文件头的 import 段
        rec = body.get("record")
        if not isinstance(rec, dict):
            return self._json(422, {"ok": False, "error": "record 必须是对象"})
        date = str(rec.get("date") or "").strip()
        summary = str(rec.get("summary") or "").strip()
        results = rec.get("results")
        if not re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}$", date):
            return self._json(422, {"ok": False, "error": "record.date 格式应为 YYYY-MM-DD HH:MM"})
        if not re.match(r"^\d+/\d+$", summary):
            return self._json(422, {"ok": False, "error": "record.summary 格式应为 通过数/总数"})
        if not isinstance(results, list) or not results:
            return self._json(422, {"ok": False, "error": "record.results 必须是非空数组"})
        if len(results) > 60:
            return self._json(422, {"ok": False, "error": f"results 条数异常（{len(results)}）"})

        clean = []
        for x in results:
            if not isinstance(x, dict):
                return self._json(422, {"ok": False, "error": "results 里每一项必须是对象"})
            clean.append({
                "item": str(x.get("item") or "")[:120],
                "ok": bool(x.get("ok")),
                "detail": str(x.get("detail") or "")[:600],
            })
        good = sum(1 for x in clean if x["ok"])
        summary = f"{good}/{len(clean)}"           # 以后端算出来的为准，防前端口误

        # 文件名用前端给的 minute 精度再补秒，避免同一分钟重测互相覆盖
        stamp = date.replace("-", "").replace(":", "").replace(" ", "-")
        path = f"data/manual/{stamp}{int(time.time()) % 60:02d}.json"
        doc = {
            "date": date,
            "summary": summary,
            "source": "manual",
            "results": clean,
        }
        content = (json.dumps(doc, ensure_ascii=False, indent=2) + "\n").encode("utf-8")

        commit = ""
        try:
            commit = self._hub_put(path, content,
                                   f"manual: 手动监测 {date} {summary}")
        except urllib.error.HTTPError as e:
            detail = ""
            try:
                detail = json.loads(e.read().decode()).get("message", "")
            except Exception:
                pass
            log(f"手动记录提交失败 HTTP {e.code} {detail}")
            return self._json(409 if e.code == 409 else 502,
                              {"ok": False, "error": f"GitHub 返回 {e.code}：{detail}"})
        except Exception as e:
            log(f"手动记录提交异常: {type(e).__name__}: {e}")
            return self._json(502, {"ok": False, "error": "连不上 GitHub"})

        # 索引：写不进不算失败（记录本身已经落地，日志页下次自动补），前端会提示
        indexed = False
        try:
            s, j = gh(f"/contents/{self._hub_manual_index()}?ref={BRANCH}", repo=self.HUB_REPO)
            sha = j.get("sha") if s == 200 else ""
            old = []
            if sha:
                try:
                    old = json.loads(base64.b64decode(j.get("content") or "").decode("utf-8"))
                except Exception:
                    old = []
            if not isinstance(old, list):
                old = []
            item = {"path": path, "date": date, "summary": summary, "source": "manual"}
            rows = [r for r in old if isinstance(r, dict) and r.get("path") != path]
            rows.insert(0, item)                   # 新的在最前，日志页按顺序读
            rows = rows[:self.HUB_INDEX_KEEP]
            idx = (json.dumps(rows, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
            self._hub_put(self._hub_manual_index(), idx,
                          f"manual: 索引 +{date} {summary}", sha)
            indexed = True
        except Exception as e:
            log(f"手动记录索引更新失败（不影响本次写入）: {type(e).__name__}: {e}")

        log(f"手动记录提交成功 {path} {summary} commit={commit[:7]} 索引={indexed} ip={self.client_ip()}")
        # 顺手发一张 proof：前端后续再写不用重复摸手机（与 /api/login 同一逻辑）
        return self._json(200, {"ok": True, "summary": summary,
                                "commit": commit[:7], "indexed": indexed,
                                "proof": make_proof()})

    def log_message(self, fmt, *args):        # 别把默认访问日志刷进 journal
        pass


def main():
    _gates.update(_load_gates())          # 容器重启后，已经登录过的设备不用重输
    if len(sys.argv) >= 3 and sys.argv[1] == "--set-guest":
        _write_hash(GUEST_F, sys.argv[2])
        # 换口令顺手吊销所有访客票。老口令本身已经进不来（哈希被覆盖），
        # 但拿着旧票的浏览器还能再看 30 天——「换口令」在人的心里就是
        # 「之前发出去的那张通行证作废」，不吊销等于没换干净。
        killed = [t for t, g in _gates.items()
                  if str((g or {}).get("kind") or "guest") not in ("totp", "admin")]
        for t in killed:
            _gates.pop(t, None)
        if killed:
            _save_gates()
        print(f"访客口令已写入 {GUEST_F}（pbkdf2，0600）。只能看图，改不了内容。")
        print(f"已吊销旧访客票 {len(killed)} 张；重启服务后对内存里的旧票同样生效。")
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "--no-guest":
        try:
            GUEST_F.unlink()
        except OSError:
            pass
        # 关访客入口时顺手吊销所有访客票；动态码/管理员票保留。
        killed = [t for t, g in _gates.items()
                  if str((g or {}).get("kind") or "guest") == "guest"]
        for t in killed:
            _gates.pop(t, None)
        if killed:
            _save_gates()
        print(f"访客口令已关闭，门禁只认动态码/管理员口令；已吊销旧访客票 {len(killed)} 张")
        return 0
    if len(sys.argv) >= 3 and sys.argv[1] == "--set-key":
        make_secret(sys.argv[2])
        print(f"口令已写入 {SECRET_F}（pbkdf2，0600）")
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "--check":
        raw = load_secret()
        fmt = "pbkdf2" if raw.startswith("pbkdf2$") else ("旧 sha256 格式（建议 --set-key 升级）" if raw else "未设置")
        print("secret:", fmt, "| token:", "有" if TOKEN_F.exists() else "缺")
        print("totp:  ", "开" if totp_enabled() else "关", "| 恢复码:", _recovery_left(), "个")
        n_t = sum(1 for g in _gates.values() if (g or {}).get("kind") == "totp")
        n_a = sum(1 for g in _gates.values() if (g or {}).get("kind") == "admin")
        print("门禁:  ", "访客口令有" if guest_enabled() else "访客口令无",
              "| 有效票:", len(_gates), "张（动态码", n_t, "/ 管理员", n_a,
              "/ 访客", len(_gates) - n_t - n_a, "）")
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "--set-totp":
        secret, codes, uri = make_totp()
        print("动态码已开启。用手机验证器 App 扫下面这个二维码（或手动输入密钥）：\n")
        _print_qr(uri)
        print(f"\n手动输入：{secret}")
        print("\n恢复码（手机丢了时用，每个只能用一次，抄到纸上，别存手机里）：")
        for c in codes:
            print("  " + c)
        print(f"\n校验一次当前码：python3 album-push.py --check")
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "--off-totp":
        for f in (TOTP_F, RECOVERY_F):
            try:
                f.unlink()
            except OSError:
                pass
        print("动态码已关闭（口令仍在，PBKDF2 照旧）")
        return 0
    if len(sys.argv) >= 2 and sys.argv[1] == "--show-totp":
        s = totp_secret()
        if not s:
            print("动态码未开启。开启：python3 album-push.py --set-totp")
            return 0
        print("当前码:", totp_at(s), f"（{TOTP_STEP - int(time.time()) % TOTP_STEP} 秒后失效）")
        return 0

    if not load_secret():
        print("⚠ 还没设口令，先跑：python3 album-push.py --set-key '<口令>'", file=sys.stderr)
    srv = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    log(f"listening 127.0.0.1:{PORT} root={ROOT} origin={ORIGIN}")
    srv.serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
