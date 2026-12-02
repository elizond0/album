#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
相册媒体体检 · 判据与自测
=====================================================================
为什么要有这个：入口站监测的 11 项全是端点级状态码检查，`/api/health`、`/index.json`
都在 Caddy 门禁**外**；一项都没 GET 过 `/img/*`、`/video/*`，也没有一项能验票。
结果就是「11/11 全绿，打开页面一张图不显示」——2026-12-02 实例：监测还报着早已失效的
旧隧道域名，判 ✓。

本模块做两件事，都写成纯函数（给定输入 → 确定输出版式），可脱离网络单测：
  1. pick_targets / judge_*：从 media-check 的检查清单里判定「媒体层是否有效」
  2. selftest_gate：用假验票函数覆盖「票有效 / 票无效 / 没请求」三条路径

判据层级（全部通过才算 media == True）：
  ① 元数据：`GET /media-check` 200 + 合法 JSON + 至少 1 项检查 + 每项字段齐全
  ② 门禁：无票 `GET` 目标媒体 → 必须 401（挡不住 = 门禁失效，照片在裸奔）
  ③ 带票取图：`GET ?k=<体检票>` 一张缩略图 → 200 + `content-type: image/*` + 体积 ≥ 512 B
  ④ 源图同名：清单里另一张图（不是同一张）也能带票取到 200
  ⑤ 视频封面：若清单里有视频，其封面必须带票 200 且是图片
"""
import json
import re

IMAGE_MIME = ("image/jpeg", "image/png", "image/webp", "image/gif", "image/avif")
MEDIA_EXTS = (".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp4", ".mov", ".m4v", ".webm")
SKIP_DIRS = ("t/", "poster/")        # 缩略图与封面的父目录，不当作「源图」候选


# ---------- ① 元数据 ----------
def parse_check(body, ctype=""):
    """校验 /media-check 返回体。返回 (ok, 说明, 清单 dict)。"""
    if "json" not in (ctype or "").lower():
        return False, "content-type 不是 JSON（%s）" % (ctype or "空"), {}
    try:
        d = json.loads(body.decode("utf-8", "ignore"))
    except Exception as e:
        return False, "返回不是合法 JSON：%s" % e, {}
    if not isinstance(d, dict):
        return False, "顶层不是对象", {}
    checks = d.get("checks") or []
    if not isinstance(checks, list) or not checks:
        return False, "检查清单为空", {}
    for c in checks:
        if not isinstance(c, dict) or not c.get("path") or not c.get("kind"):
            return False, "清单项缺少 path/kind：%r" % (c,), {}
        if c["kind"] not in ("photo", "thumb", "poster"):
            return False, "未知 kind：%r" % (c["kind"],), {}
    return True, "清单 %d 项" % len(checks), d


def pick_targets(checks):
    """从清单挑出三类目标：缩略图 / 源图 / 视频封面。缺哪类就留空。"""
    thumb = next((c["path"] for c in checks if c["kind"] == "thumb"), "")
    photo = next((c["path"] for c in checks if c["kind"] == "photo"), "")
    poster = next((c["path"] for c in checks if c["kind"] == "poster"), "")
    return {"thumb": thumb, "photo": photo, "poster": poster}


def extra_photo(checks, exclude=""):
    """除 exclude 之外再挑一张源图（验证「不止那一张能取」）。"""
    for c in checks:
        if c.get("kind") == "photo" and c.get("path") and c["path"] != exclude:
            return c["path"]
    return ""


def is_media_path(p):
    p = str(p or "").split("?")[0].lower()
    return p.startswith(("img/", "video/")) and p.endswith(MEDIA_EXTS)


# ---------- ②③④⑤ 单次请求的判定 ----------
def judge_image(status, headers, nbytes, label):
    """带票取图的判据。headers 为小写键。"""
    if status != 200:
        return False, "%s HTTP %s（期望 200）" % (label, status)
    ct = str(headers.get("content-type") or "").split(";")[0].strip().lower()
    if ct not in IMAGE_MIME:
        return False, "%s content-type=%s（期望图片）" % (label, ct or "空")
    if nbytes < 512:
        return False, "%s 只有 %d 字节（期望 ≥512）" % (label, nbytes)
    return True, "%s 200 %s %dB" % (label, ct, nbytes)


def judge_denied(status, headers, nbytes, label="无票" + "取图"):
    """无票取图必须 401。200 / 204 = 门禁没挡住。"""
    if status == 401:
        return True, "%s HTTP 401（门禁生效）" % label
    if status in (200, 204, 206):
        return False, "%s HTTP %s —— 无票也能取，门禁失效" % (label, status)
    return False, "%s HTTP %s（期望 401）" % (label, status)


def judge_gate_lookup(ok_flag, status):
    """验票端点：204 认票、401 不认。"""
    if ok_flag and status == 204:
        return True, "验票 204（认票）"
    if (not ok_flag) and status == 401:
        return True, "验票 401（拒票）"
    return False, "验票 HTTP %s（期望 %s）" % (status, 204 if ok_flag else 401)


# ---------- 汇总成一条监测结果 ----------
def summarize(details):
    """details: [(ok, text)] → (all_ok, 'A；B；C')。信息量足够做日志，又不会爆长。"""
    ok = all(x[0] for x in details) and bool(details)
    return ok, "；".join(x[1] for x in details)


# ---------- 自测：假验票函数，脱离网络覆盖三条路径 ----------
def selftest_gate(gate_fn, media_urls, http_fn):
    """gate_fn(ticket) -> bool 验票；http_fn(url, headers) -> (status, headers, bytes, err)。

    返回 (ok, 说明)。用于 CI / 本机：把「票有效取图 200」「票无效 401」「没请求」三态各跑一遍。
    """
    lines = []

    def one(label, ticket, want):
        got = gate_fn(ticket or "")
        lines.append("%s gate=%s" % (label, "认" if got else "拒"))
        return got == want

    bad = 0
    if not one("体检票", "GOOD-TICKET", True):
        bad += 1
    if not one("乱写票", "JUNK", False):
        bad += 1
    if not one("不带 k", "", False):
        bad += 1
    for u in media_urls:
        st, hd, b, err = http_fn(u, {})
        if st != 401:
            bad += 1
            lines.append("%s 无票 HTTP %s（期望 401）%s" % (u, st, (" " + err) if err else ""))
    return bad == 0, "；".join(lines)


def guess_kind(path):
    """按路径猜类型：video/poster/ = poster，img/t/ = thumb，其余 = photo。只给自测用。"""
    p = str(path or "")
    if p.startswith("video/poster/"):
        return "poster"
    if p.startswith("img/t/"):
        return "thumb"
    return "photo"


def selftest_self():
    """本模块自身的形状自测（不联网）。"""
    cases = []

    # pick_targets
    t = pick_targets([
        {"path": "img/t/a.jpg", "kind": "thumb"},
        {"path": "img/a.jpg", "kind": "photo"},
        {"path": "img/b.jpg", "kind": "photo"},
        {"path": "video/poster/c.jpg", "kind": "poster"},
    ])
    cases.append(("pick_targets", t == {"thumb": "img/t/a.jpg", "photo": "img/a.jpg",
                                        "poster": "video/poster/c.jpg"}))
    cases.append(("extra_photo", extra_photo([
        {"path": "img/a.jpg", "kind": "photo"},
        {"path": "img/b.jpg", "kind": "photo"}], "img/a.jpg") == "img/b.jpg"))

    # parse_check
    ok, _, d = parse_check(b'{"checks":[{"path":"img/a.jpg","kind":"photo"}]}', "application/json")
    cases.append(("parse_check ok", ok and len(d["checks"]) == 1))
    ok2, _, _ = parse_check(b'<html>404</html>', "text/html")
    cases.append(("parse_check html 拒", not ok2))
    ok3, _, _ = parse_check(b'{"checks":[]}', "application/json")
    cases.append(("parse_check 空清单拒", not ok3))

    # judge_image
    cases.append(("judge_image 好", judge_image(200, {"content-type": "image/jpeg"}, 4096, "x")[0]))
    cases.append(("judge_image 401", not judge_image(401, {}, 0, "x")[0]))
    cases.append(("judge_image 空图", not judge_image(200, {"content-type": "image/jpeg"}, 10, "x")[0]))
    cases.append(("judge_image json", not judge_image(200, {"content-type": "application/json"}, 9000, "x")[0]))

    # judge_denied
    cases.append(("judge_denied 401", judge_denied(401, {}, 0)[0]))
    cases.append(("judge_denied 200 命中门禁失效", not judge_denied(200, {}, 100)[0]))

    # judge_gate_lookup
    cases.append(("lookup 204", judge_gate_lookup(True, 204)[0]))
    cases.append(("lookup 401", judge_gate_lookup(False, 401)[0]))
    cases.append(("lookup 错配", not judge_gate_lookup(True, 401)[0]))

    # is_media_path
    cases.append(("is_media_path img", is_media_path("img/a.jpg")))
    cases.append(("is_media_path video", is_media_path("video/a.mp4")))
    cases.append(("is_media_path deny", not is_media_path("api/health")))

    # summarize
    cases.append(("summarize 有失败", not summarize([(True, "a"), (False, "b")])[0]))
    cases.append(("summarize 全过", summarize([(True, "a")])[0]))

    bad = [n for n, ok in cases if not ok]
    return (not bad), "自测 %d 项，失败：%s" % (len(cases), bad or "无")


if __name__ == "__main__":
    import sys
    ok, msg = selftest_self()
    print(("✅ " if ok else "❌ ") + msg)
    sys.exit(0 if ok else 1)
