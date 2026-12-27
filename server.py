#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抖音视频/图集下载器 — 本地 Web 服务（零第三方依赖）。

复用 core/ 下经过实测的签名与下载链路：
- 作品详情 /aweme/v1/web/aweme/detail/       无登录可用
- 作者作品列表 /aweme/v1/web/aweme/post/     参数 sec_user_id，无登录可用
- 作者资料 /aweme/v1/web/user/profile/other/ 无登录可用

启动：python server.py  →  http://127.0.0.1:8766
"""

from __future__ import annotations

# ---- 让启动输出「立刻」出现在黑窗口里 ----
# 双击 bat / 被快捷方式拉起时，stdout 有时会被当成管道或重定向（不是 tty），
# Python 就切成块缓冲：print 全攒在缓冲区里，窗口一直是空的 ——
# 用户以为没启动、其实程序在跑（或正卡在某一步），完全没有反馈。
# 这几行强制走行缓冲，并把异常写进 crash.log，保证「窗口里一定有字」。
try:
    sys.stdout.reconfigure(line_buffering=True, write_through=True)
    sys.stderr.reconfigure(line_buffering=True, write_through=True)
except Exception:  # noqa: BLE001  (老版本 Python / 被替换的 stdout 不支持就算了)
    pass


def _boot(msg: str) -> None:
    """启动阶段的进度输出：一定要立刻刷出来。"""
    try:
        print(msg, flush=True)
    except Exception:  # noqa: BLE001
        pass


import atexit
import base64
import gzip
import hashlib
import http.client as httpclient
import http.cookiejar as httpcookiejar
import json
import mimetypes
import os
import queue
import re
import shutil
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

sys.path.insert(0, str(Path(__file__).resolve().parent / "core"))

import douyin as dy  # noqa: E402
import platforms as pf  # noqa: E402  小红书 / X 的解析与下载
import proxycore as pxc  # noqa: E402  内置 mihomo 内核（X 的节点加速）
import transcription  # noqa: E402
import transcript_article
import xclient as xc  # noqa: E402  X 登录 / 关注列表 / 时间线

PORT = int(os.environ.get("DYDL_PORT") or 8766)   # 环境变量可改端口，方便同时跑一个测试实例
_BOOT_TS = time.time()                             # 进程启动时间（/api/ping 给蓝绿切换探活用）
HOST = "127.0.0.1"
BASE_DIR = Path(__file__).resolve().parent
APP_TAG = "dydl-downloader"      # 认领端口用：/api/ping 里带上它，启动器据此判断是不是自己
IMG_CACHE = BASE_DIR / "img_cache"


def _guess_img_type(data: bytes) -> str:
    if data[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if data[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if data[:4] == b"RIFF":
        return "image/webp"
    if data[:3] == b"GIF":
        return "image/gif"
    return "image/jpeg"


def _img_cache_path(url: str) -> Path:
    return IMG_CACHE / (hashlib.md5(url.encode("utf-8")).hexdigest() + ".img")


# ---- 缩略图 ----
# 列表里的封面实际只显示 40~120 px，以前却把 1080×1080 的原图（平均 175 KB）
# 整张传给浏览器，100 个封面就是 17 MB + 100 次大图解码，滚动当然卡。
# 这里在服务端缩成 WebP（同样画面只要 6~15 KB），并单独缓存，
# 第二次访问直接命中，连解码都省了。
THUMB_DIR = IMG_CACHE / "thumb"
THUMB_W = 320          # 不给 w 参数时的默认宽度（列表够用，2 倍屏也清晰）
THUMB_MAX_W = 720      # 再大就不值得缩了，直接用原图


def _thumb_path(url: str, w: int) -> Path:
    return THUMB_DIR / f"{hashlib.md5(url.encode('utf-8')).hexdigest()}_{w}.img"


def _make_thumb(data: bytes, w: int) -> tuple[bytes, str]:
    """缩到宽 w 的 WebP。没有 PIL / 解码失败就原样返回，不影响出图。"""
    try:
        from PIL import Image
    except Exception:  # noqa: BLE001
        return data, _guess_img_type(data)
    try:
        import io
        im = Image.open(io.BytesIO(data))
        # draft 让 JPEG 在 DCT 域就先降一次采样，大图能省掉大半解码时间
        try:
            im.draft("RGB", (w * 2, w * 2))
        except Exception:  # noqa: BLE001
            pass
        if im.mode not in ("RGB", "L"):
            im = im.convert("RGB")
        if im.width > w:
            h = max(1, round(im.height * w / im.width))
            im = im.resize((w, h), Image.BILINEAR)
        out = io.BytesIO()
        im.save(out, "WEBP", quality=80, method=2)
        tiny = out.getvalue()
        if len(tiny) >= len(data):          # 原图本来就小，别反而变大
            return data, _guess_img_type(data)
        return tiny, "image/webp"
    except Exception:  # noqa: BLE001
        return data, _guess_img_type(data)


def prefetch_images(urls: list[str]) -> int:
    """后台把封面图抓进本地缓存，并顺手把缩略图也生成好，前端滚动时秒出。

    以前是一张张串行 + 每张 sleep 0.15s，100 个封面光等就 15 秒；
    现在 6 路并发、抓完立刻缩图（PIL 解码比重新抓一遍便宜得多）。
    """
    todo = [u for u in urls if u]
    if not todo:
        return 0

    def work():
        from concurrent.futures import ThreadPoolExecutor
        cookie = ""
        try:
            cookie = get_client().cookie_header()
        except Exception:  # noqa: BLE001
            pass

        def one(u: str) -> None:
            raw = _img_cache_path(u)
            data = None
            if raw.is_file():
                try:
                    data = raw.read_bytes()
                except OSError:
                    data = None
            if data is None:
                try:
                    req = urlrequest.Request(u, headers={
                        "User-Agent": dy.UA, "Referer": dy.DOMAIN, "Cookie": cookie})
                    with urlrequest.urlopen(req, timeout=20) as r:
                        data = r.read()
                    raw.write_bytes(data)
                except Exception:  # noqa: BLE001
                    return
            tp = _thumb_path(u, THUMB_W)
            if tp.is_file():
                return
            tiny, _t = _make_thumb(data, THUMB_W)
            try:
                THUMB_DIR.mkdir(parents=True, exist_ok=True)
                tp.write_bytes(tiny)
            except OSError:
                pass

        with ThreadPoolExecutor(max_workers=6) as pool:
            list(pool.map(one, todo))

    threading.Thread(target=work, daemon=True).start()
    return len(todo)

POST_API = dy.DOMAIN + "aweme/v1/web/aweme/post/"
PROFILE_API = dy.DOMAIN + "aweme/v1/web/user/profile/other/"

SEC_RE = re.compile(r"/user/([A-Za-z0-9_~%=-]+)")
MEDIA_EXTS = {".mp4", ".jpg", ".jpeg", ".png", ".webp", ".gif", ".mp3"}
PROXY_HOSTS = (
    "douyinpic.com", "douyinvod.com", "douyin.com", "douyinstatic.com",
    "byteimg.com", "zjcdn.com", "ixigua.com", "douyin.com", "iesdouyin.com",
    # 小红书（发现页/主页的封面图）
    "xhscdn.com", "xiaohongshu.com", "xhslink.com",
    # X
    "twimg.com", "twitter.com", "x.com",
)

# ---------------------------------------------------------------- 客户端

_client: dy.Client | None = None
_client_lock = threading.Lock()
COOKIE_FILE = Path(__file__).resolve().parent / "cookie.txt"
_cookie: str = ""
_nickname: str = ""


def _load_cookie() -> str:
    global _cookie
    try:
        if COOKIE_FILE.is_file():
            _cookie = COOKIE_FILE.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        _cookie = ""
    return _cookie


def get_client() -> dy.Client:
    global _client
    with _client_lock:
        if _client is None:
            if not _cookie:
                _load_cookie()
            _client = dy.Client(cookie=_cookie, timeout=30.0, proxy=_base_proxy() or None)
            _client.on_block = _on_dy_block      # 被风控时自动换出口
            _client.bootstrap()
        elif DY_EXIT["on"] and not DY_EXIT["locked"] and time.time() >= DY_EXIT["until"]:
            # 节点用满一段时间了：先悄悄切回直连，下次再被拦会重新切过去
            # （手动锁定的节点不参与这个回退，否则用户刚切过去又被拉回来）
            _client.set_proxy(_base_proxy())
            DY_EXIT.update(on=False, node="", until=0.0, fails=0,
                           note="节点已用满 15 分钟，已自动试回直连")
        return _client


# ---------------------------------------------------------------- 抖音出口（风控自动切代理）
# 用户实测：抖音 444 风控时换个出口 IP 就通了。所以被拦时自动借用 X 页选中的节点，
# 用一个「节点实例」的本地 mixed-port 作为抖音的出口；一段时间后自己试回直连。

DY_EXIT = {
    "on": False,            # 当前是否走节点
    "until": 0.0,           # 什么时候试回直连
    "node": "",
    "note": "",
    "switches": 0,
    "fails": 0,
    "cooldown_until": 0.0,
    "locked": False,        # 手动锁定节点：不再被 15 分钟 TTL 自动拉回直连
    # 被风控时不是「切一个节点就算完」—— 订阅里有二十多个节点，一个被抖音封了
    # 还有别的能试。tried 记本轮已经试过的出口，逐个轮换，全试完才认栽。
    "tried": [],
    "direct_tried": False,
}
DY_EXIT_TTL = 900          # 切到节点后维持 15 分钟，再试回直连
DY_EXIT_COOLDOWN = 180     # 节点也不管用时，3 分钟内不再自动切（以前 10 分钟，久到用户以为卡死了）
DY_EXIT_MAX_SWITCH = 28    # 一轮最多轮换多少个出口（订阅里的真节点数上限，防死循环）
DY_EXIT_TRY_PER_CALL = 8   # 单次请求最多换几个节点重试（再多就卡了；跨请求会接着往下试）
# 「刚判过没出口可用」的短期记忆：Client.get_json 每次失败都会回调 _on_dy_block，
# 外层 fetch_works 又在重试，不记一下就会几十次重复判定 + 满屏日志。
_NO_EXIT = {"until": 0.0}
_HEALTHY_CACHE: dict = {"cache_ok": [], "ts_ok": 0.0,
                        "cache_x_ok": [], "ts_x_ok": 0.0}

# 订阅里的「假节点」：显示流量、到期时间、过滤提示的那几条，切过去等于没切
NODE_JUNK_PREFIX = ("剩余流量", "套餐到期", "过滤", "官网", "过期", "到期", "流量重置", "邀请")


def _base_proxy() -> str:
    """设置页里手填的代理（用户自己配的那条），自动切节点的「直连」基准。"""
    return (load_settings().get("proxy") or "").strip()


def _dy_node_url() -> str:
    try:
        return pxc.proxy_url() or ""
    except Exception:  # noqa: BLE001
        return ""


def _dy_node_name() -> str:
    try:
        return pxc.CORE.nodes().get("selected") or ""
    except Exception:  # noqa: BLE001
        return ""


def _dy_exit_apply(url: str, node: str = "") -> None:
    """真正把客户端出口切过去（调用方负责状态字段）。"""
    with _client_lock:
        if _client is not None:
            _client.set_proxy(url or _base_proxy())


def _set_dy_exit(use_node: bool, note: str = "", cooldown: bool = False,
                 lock: bool = False) -> bool:
    """切到节点 / 切回直连。返回是否真的切了。

    lock=True 表示这是用户手动指定的出口，不再按 15 分钟 TTL 自动回退直连
    （自动切换走的都是 lock=False，行为跟以前一样）。
    """
    if use_node and not _dy_node_url():
        DY_EXIT["note"] = "X 页还没有选中节点，没法切代理"
        return False
    url = _dy_node_url() if use_node else ""
    node = _dy_node_name() if use_node else ""
    _dy_exit_apply(url, node)
    DY_EXIT["on"] = bool(use_node)
    DY_EXIT["node"] = node
    DY_EXIT["until"] = time.time() + DY_EXIT_TTL if use_node else 0.0
    DY_EXIT["fails"] = 0
    DY_EXIT["note"] = note
    DY_EXIT["locked"] = bool(lock) if use_node else False
    if use_node:
        DY_EXIT["switches"] += 1
    if cooldown:
        DY_EXIT["cooldown_until"] = time.time() + DY_EXIT_COOLDOWN
    print(f"[抖音出口] {note}{'（' + node + '）' if node else ''}", flush=True)
    return True


def _dy_node_list() -> list[str]:
    """订阅里的真节点名（按订阅顺序），剔掉「剩余流量 / 套餐到期」那些假节点。"""
    try:
        ns = pxc.CORE.nodes().get("nodes") or []
    except Exception:  # noqa: BLE001
        return []
    out = []
    for n in ns:
        name = (n.get("name") or "").strip()
        if not name or name.startswith(NODE_JUNK_PREFIX):
            continue
        out.append(name)
    return out


# ---------------------------------------------------------------- 节点健康档案
# 为什么会需要这个：之前「被风控就挨个换节点」有个致命假设 —— 节点是好的。
# 实测你那套订阅 27 个节点**全部不可用**（延迟全 -1，TCP 都不通），于是程序
# 一切到节点就等于自己断网：请求报 SSL EOF → 被当成「还是被风控」→ 换下一个 →
# 还是断 → 27 个全试一遍。用户看到的就是「总是被拦截」，而**直连一直是好的**。
# 现在给每个节点记健康度：只有确认能连抖音的才拿来切；一个都没有就不切。

NODE_HEALTH_FILE = BASE_DIR / "node_health.json"
NODE_HEALTH: dict[str, dict] = {}
NODE_HEALTH_LOCK = threading.Lock()
NODE_PROBE_URL = dy.DOMAIN            # 只要首页 HTML，不需要签名，节点通不通一看就知
X_PROBE_URL = "https://x.com/"
# 体检结果的有效期。机场节点是活的，两小时前的「全挂」不能一直生效 ——
# 用户就是这样被坑的：22:52 机场抽风存了「27 个全死」，00:57 节点早恢复了，
# 但档案还写着全死，于是抖音一直「没有可用节点就不切」，X 也一直报连不上。
NODE_HEALTH_TTL = 1800                # 30 分钟
_CHECK_RUNNING = {"on": False, "ts": 0.0}


def _load_node_health() -> None:
    try:
        d = json.loads(NODE_HEALTH_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            with NODE_HEALTH_LOCK:
                NODE_HEALTH.update({k: v for k, v in d.items() if isinstance(v, dict)})
    except (OSError, ValueError):
        pass


def _save_node_health() -> None:
    try:
        with NODE_HEALTH_LOCK:
            blob = json.dumps(NODE_HEALTH, ensure_ascii=False)
        tmp = NODE_HEALTH_FILE.with_suffix(".tmp")
        tmp.write_text(blob, encoding="utf-8")
        tmp.replace(NODE_HEALTH_FILE)
    except OSError:
        pass


def _node_mark(name: str, ok: bool | None = None, ms: int = 0, why: str = "",
               x_ok: bool | None = None, x_ms: int = 0, x_why: str = "") -> None:
    """记一条体检结果。**只更新这次真测过的那个站**。

    抖音和 X 是分开评的：只测 X 的时候不能把「抖音能不能用」写成 false ——
    那样等于把之前测好的抖音结论一次擦掉（第一版就是这么写的，X 体检跑完
    抖音 24 个可用全变成了 0）。
      ok=None   → 这次没验抖音，抖音字段原样保留
      x_ok=None → 这次没验 X，X 字段原样保留
    """
    now = int(time.time())
    with NODE_HEALTH_LOCK:
        rec = dict(NODE_HEALTH.get(name) or {})
        if ok is not None:
            fails = 0 if ok else int(rec.get("fails") or 0) + 1
            rec.update({"ok": bool(ok), "ms": int(ms), "fails": fails,
                        "ts": now, "why": why[:60]})
        if x_ok is not None:
            rec.update({"x_ok": bool(x_ok), "x_ms": int(x_ms), "x_ts": now,
                        "x_why": "" if x_ok else (x_why or why or "打不开 x.com")[:60]})
        # 抖音和 X 只要有一个能用，就不算「全死」，解除「没出口」的短期记忆
        if rec.get("ok") or rec.get("x_ok"):
            _NO_EXIT["until"] = 0.0
        NODE_HEALTH[name] = rec
    _HEALTHY_CACHE["ts_ok"] = 0.0          # 健康度变了，下次重新算
    _HEALTHY_CACHE["ts_x_ok"] = 0.0
    _save_node_health()


def node_health_view() -> dict:
    """给界面看的健康表：哪些节点能用、上次什么时候测的、过期没有。

    过期（超过 NODE_HEALTH_TTL）的记录一律当「不知道」，不能当「不能用」——
    机场节点是活的，中午抽风存下的「全死」不能一直生效到晚上。
    """
    with NODE_HEALTH_LOCK:
        snap = {k: dict(v) for k, v in NODE_HEALTH.items()}
    nodes = _dy_node_list()
    now = time.time()
    rows = []
    for n in nodes:
        h = snap.get(n) or {}
        ts = int(h.get("ts") or 0)
        age = int(now - ts) if ts else -1
        fresh = bool(ts) and age <= NODE_HEALTH_TTL
        x_ts = int(h.get("x_ts") or 0)
        x_fresh = bool(x_ts) and (now - x_ts) <= NODE_HEALTH_TTL
        rows.append({"name": n,
                     "ok": bool(h.get("ok")) and fresh,
                     "ms": int(h.get("ms") or 0),
                     "fails": int(h.get("fails") or 0),
                     "ts": ts, "age": age, "stale": bool(ts) and not fresh,
                     "why": h.get("why") or "",
                     "checked": bool(ts),
                     "x_ok": bool(h.get("x_ok")) and x_fresh,
                     "x_ms": int(h.get("x_ms") or 0),
                     "x_ts": x_ts, "x_stale": bool(x_ts) and not x_fresh,
                     "x_checked": bool(x_ts),
                     "x_why": h.get("x_why") or ""})
    oldest = min([r["age"] for r in rows if r["age"] >= 0], default=-1)
    return {"nodes": rows, "total": len(nodes),
            "ok": sum(1 for r in rows if r["ok"]),
            "x_ok": sum(1 for r in rows if r["x_ok"]),
            "checked": sum(1 for r in rows if r["checked"]),
            "unchecked": sum(1 for r in rows if not r["checked"]),
            "stale": sum(1 for r in rows if r["stale"]),
            "age_min": round(oldest / 60) if oldest >= 0 else -1,
            "ttl_min": round(NODE_HEALTH_TTL / 60),
            "busy": bool(_CHECK_RUNNING["on"])}


def _probe_x_via(proxy_url: str, timeout: int = 8) -> tuple[bool, int, str]:
    """用一个代理出口访问 x.com，看能不能拿到页面。返回 (ok, 毫秒, 原因)。

    只查 x.com 首页：它 302/200 都算通；返回 403/空响应说明这个出口被 X 拦了。
    """
    import urllib.request as ur
    opener = ur.build_opener(ur.ProxyHandler({"http": proxy_url, "https": proxy_url}
                                             if proxy_url else {}))
    req = ur.Request(X_PROBE_URL, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
    })
    t0 = time.time()
    try:
        with opener.open(req, timeout=timeout) as r:
            body = r.read(1024)
            ms = int((time.time() - t0) * 1000)
            if r.status in (200, 301, 302) and body:
                return True, ms, ""
            return False, ms, f"HTTP {r.status} 空响应"
    except Exception as exc:  # noqa: BLE001
        return False, int((time.time() - t0) * 1000), str(exc)[:60]


def _probe_douyin_via(proxy_url: str, timeout: int = 6) -> tuple[bool, int, str]:
    """用一个代理出口打抖音首页，看能不能拿到 HTML。返回 (ok, 毫秒, 原因)。"""
    import urllib.request as ur
    opener = None
    if proxy_url:
        opener = ur.build_opener(ur.ProxyHandler({"http": proxy_url, "https": proxy_url}))
    else:
        opener = ur.build_opener(ur.ProxyHandler({}))     # 显式空代理 = 真直连
    req = ur.Request(NODE_PROBE_URL, headers={
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml",
    })
    t0 = time.time()
    try:
        with opener.open(req, timeout=timeout) as r:
            body = r.read(2048)
            ms = int((time.time() - t0) * 1000)
            if r.status == 200 and body:
                return True, ms, ""
            return False, ms, f"HTTP {r.status} 空响应"
    except Exception as exc:  # noqa: BLE001
        return False, int((time.time() - t0) * 1000), str(exc)[:60]


def sub_provider_state() -> dict:
    """订阅本身的状态：最后一次成功拉到节点是什么时候。

    为什么这个很重要：节点全不通时，有两种完全不同的原因 ——
      a) 机场的中转挂了/被封（本次就是：27 个节点全指向同一台
         lg6v7.linuxlh.xin:16622，那台 i/o timeout）
      b) 本机网络/内核坏了
    两种情况都得去更新订阅或换机场，但用户只看「连不上抖音」根本猜不到。
    订阅超过 6 小时没更新成功 = 拉订阅也失败了，直接说清楚。
    """
    out = {"ok": False, "updated_at": 0, "age_h": 0.0, "nodes": 0, "err": ""}
    try:
        pv = pxc.CORE.api("/providers/proxies") or {}
        prov = ((pv.get("providers") or {}).get("sub")) or {}
        ts = str(prov.get("updatedAt") or "")
        if ts and not ts.startswith("0001"):
            # 2026-11-14T00:27:48.4290286+08:00
            import datetime as _dt
            base = ts.split(".")[0]
            try:
                t = _dt.datetime.strptime(base[:19], "%Y-%m-%dT%H:%M:%S")
                out["updated_at"] = int(t.timestamp())
                out["age_h"] = round((time.time() - t.timestamp()) / 3600, 1)
            except ValueError:
                pass
        out["nodes"] = len(prov.get("proxies") or [])
        out["ok"] = bool(out["updated_at"]) and out["age_h"] < 6
    except Exception as exc:  # noqa: BLE001
        out["err"] = str(exc)[:60]
    return out


def node_check_all(verify_douyin: bool = True, timeout: int = 6,
                   verify_x: bool = False, only: list[str] | None = None) -> dict:
    """体检节点：先让内核并发测线路，再对通的节点逐个验抖音 / X 首页。

    为什么分三步：
      1. `/group/<组>/delay` 一次并发测完（6 秒出全部结果），但它测的是 gstatic，
         只能说明「线路活」；
      2. 抖音首页 —— 有些节点连 Google 飞快，打抖音却被 RST；
      3. X 首页 —— X 和抖音的封锁不是一回事，能连抖音的节点不一定能打开 x.com。
    只测线路时 27 个 ~7 秒；加抖音 ~10 秒；再加 X 每个约 1 秒。
    """
    nodes = _dy_node_list()
    if only:
        want = set(only)
        nodes = [n for n in nodes if n in want]
    if not nodes:
        return {"total": 0, "ok": 0, "nodes": [], "msg": "订阅里没有可用节点"}
    if _CHECK_RUNNING["on"]:
        v = node_health_view()
        v["busy"] = True
        return v
    _CHECK_RUNNING.update(on=True, ts=time.time())
    base = None
    try:
        base = pxc.CORE.nodes().get("selected") or ""
    except Exception:  # noqa: BLE001
        pass
    try:
        alive: list[str] = []
        try:
            res = pxc.CORE.delay("", url="https://www.gstatic.com/generate_204", timeout=6000) or {}
            alive = [n for n in nodes if isinstance(res.get(n), int) and res[n] > 0]
        except Exception:  # noqa: BLE001
            alive = list(nodes)      # 测速本身失败就全部验一遍，宁可慢也别漏
        # 线路都不通的，直接判死（省掉 27 次探测的等待）
        for n in nodes:
            if n not in alive:
                _node_mark(n, False if verify_douyin else None, 0,
                           "线路不通（连不上中转）",
                           x_ok=False if verify_x else None,
                           x_why="线路不通（连不上中转）")
        checked = 0
        for n in alive:
            try:
                pxc.CORE.select(n)
            except Exception as exc:  # noqa: BLE001
                _node_mark(n, False if verify_douyin else None, 0,
                           f"切换失败 {str(exc)[:30]}",
                           x_ok=False if verify_x else None,
                           x_why=f"切换失败 {str(exc)[:24]}")
                continue
            ok, ms, why = (False, 0, "")
            if verify_douyin:
                ok, ms, why = _probe_douyin_via(_dy_node_url(), timeout=timeout)
            x_ok = x_ms = None
            x_why = ""
            if verify_x:
                x_ok, x_ms, x_why = _probe_x_via(_dy_node_url(), timeout=max(timeout, 8))
            _node_mark(n, (ok if verify_douyin else None), ms,
                       "" if ok else why,
                       x_ok=x_ok, x_ms=x_ms or 0, x_why=x_why)
            checked += 1
        # 恢复原节点
        if base:
            try:
                pxc.CORE.select(base)
            except Exception:  # noqa: BLE001
                pass
        v = node_health_view()
        v["alive"] = len(alive)
        v["probed"] = checked
        v["sub"] = sub_provider_state()
        return v
    finally:
        _CHECK_RUNNING["on"] = False


def _node_invalidate(names: list[str]) -> int:
    """把节点的体检结论作废（ts 清零）。

    机场的中转会在几分钟内时通时断 —— 本次实测同一批节点，一分钟前 25 个可用，
    一分钟后全部 `context deadline exceeded`。所以「试过失败」之后不能继续信
    那份体检结果，否则接下来半小时都会往死节点上撞。作废掉，下次自动重新体检。
    """
    n = 0
    now_ts = 0
    with NODE_HEALTH_LOCK:
        for nm in names or []:
            rec = NODE_HEALTH.get(nm)
            if not rec:
                continue
            rec = dict(rec)
            rec["ts"] = now_ts
            rec.pop("x_ts", None)
            NODE_HEALTH[nm] = rec
            n += 1
    if n:
        _HEALTHY_CACHE["ts_ok"] = 0.0
        _HEALTHY_CACHE["ts_x_ok"] = 0.0
        _save_node_health()
        print(f"[节点] {n} 个节点的体检结论已作废（试过不通），下次会重新体检", flush=True)
    return n


def node_fresh(h: dict, key: str = "ok", max_age: int = 0) -> bool:
    """这条体检记录还算不算数（没过期）。"""
    if not h:
        return False
    age = time.time() - float(h.get("ts") or 0)
    return age <= (max_age or NODE_HEALTH_TTL)


def best_x_node(auto_select: bool = True) -> dict:
    """挑一个能打开 x.com 的节点，并（默认）切过去。

    X 和抖音的封锁是两回事：同一个节点可能抖音通、x.com 被 RST（实测香港几个）。
    所以 X 这里单独看 `x_ok`，不共用抖音的结论。

    优先用没过期的体检结果；没有就现场体检一次（要 10~30 秒，X 节点体检按钮走这条）。
    """
    nodes = _dy_node_list()
    if not nodes:
        return {"ok": False, "msg": "订阅里没有可用节点", "node": "", "tried": 0}
    good = _healthy_nodes(key="x_ok")
    v = node_health_view()
    need_check = not good and not v.get("busy")
    if need_check:
        node_check_all(verify_douyin=False, verify_x=True)
        good = _healthy_nodes(key="x_ok")
    if not good:
        # 一个都没有：说清是「全过期」还是「真的都不行」
        v2 = node_health_view()
        if v2.get("x_ok") == 0 and v2.get("checked"):
            msg = ("所有节点都打不开 x.com（已体检 {} 个）。"
                   "换一套订阅，或检查本机能不能直连 X".format(v2.get("checked")))
        else:
            msg = "还没体检出能开 x.com 的节点，点「X 节点体检」再试"
        return {"ok": False, "msg": msg, "node": "", "tried": v2.get("checked", 0)}
    # 按 X 延迟排序，挑最快的
    with NODE_HEALTH_LOCK:
        def xms(n: str) -> int:
            h = NODE_HEALTH.get(n) or {}
            return int(h.get("x_ms") or 99999)
        good.sort(key=xms)
    pick = good[0]
    out = {"ok": True, "node": pick, "x_ms": xms(pick), "candidates": good[:8],
           "msg": f"挑到「{pick}」（{xms(pick)}ms）"}
    if auto_select:
        try:
            pxc.CORE.select(pick)
            DY_EXIT.update(on=True, node=pick, until=time.time() + DY_EXIT_TTL,
                           fails=0, note=f"为 X 挑的出口：「{pick}」（{xms(pick)}ms）")
            DY_EXIT.setdefault("tried", []).append(pick)
            _dy_exit_apply(_dy_node_url(), pick)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "msg": f"切到「{pick}」失败：{str(exc)[:50]}",
                    "node": "", "tried": 0}
    return out


def _healthy_nodes(exclude: set[str] | None = None, key: str = "ok") -> list[str]:
    """能用且**体检结果没过期**的节点。带 10 秒缓存（被拦时会高频调用）。

    key="ok" 按抖音验，"x_ok" 按 X 验 —— 两个站点被墙/被 RST 的情况不一样，
    能连抖音的节点不一定能开 x.com（实测香港几个就只挂一边）。
    """
    exclude = exclude or set()
    now = time.time()
    ck = "cache_" + key
    if now - _HEALTHY_CACHE.get("ts_" + key, 0) > 10:
        with NODE_HEALTH_LOCK:
            _HEALTHY_CACHE[ck] = [n for n, h in NODE_HEALTH.items()
                                  if h.get(key) and node_fresh(h)]
        _HEALTHY_CACHE["ts_" + key] = now
    good = set(_HEALTHY_CACHE.get(ck) or [])
    order = _dy_node_list()
    return [n for n in order if n in good and n not in exclude]


def _dy_pick_node() -> str:
    """挑下一个还没试过的节点 —— 只从「确认能连抖音」的那些里挑。

    没有健康记录时返回空：宁可回直连，也别把请求扔进一个可能全死掉的代理
    （那样每个请求都要等 5 秒超时，用户看到的就是「一直被拦截」）。
    """
    tried = set(DY_EXIT.get("tried") or [])
    good = _healthy_nodes(exclude=tried)
    if not good:
        # 可能是「体检数据过期」而不是「节点真死」：后台补一次体检，下次调用就能用上。
        # 只在真有过期数据、且没在体检时才触发，避免空转。
        v = node_health_view()
        if not v.get("busy") and (v.get("stale") or v.get("unchecked")):
            threading.Thread(target=node_check_all,
                             kwargs={"verify_douyin": True, "verify_x": False},
                             daemon=True).start()
            DY_EXIT["note"] = ("节点体检数据过期了，正在后台重新体检（约 10 秒）。"
                               "这次先用直连，稍后再触发就会自动切过去")
        return ""
    cur = DY_EXIT.get("node") or ""
    start = 0
    nodes = _dy_node_list()
    if cur in nodes:
        start = nodes.index(cur) + 1
    ordered = [n for n in nodes[start:] + nodes[:start] if n in good]
    return ordered[0] if ordered else good[0]


def _rotate_dy_node(reason: str = "") -> bool:
    """被风控时换到下一个「确认能连抖音」的节点。换成了返回 True，没有可换的返回 False。"""
    name = _dy_pick_node()
    if not name:
        # 没有健康节点：别硬切，也别把请求扔进死代理
        with NODE_HEALTH_LOCK:
            n_ok = sum(1 for h in NODE_HEALTH.values() if h.get("ok"))
            n_all = len(NODE_HEALTH)
        if n_all and not n_ok:
            DY_EXIT["note"] = ("订阅里没有任何节点能连抖音（体检过了），先走直连。"
                               "去「节点加速」里换一套订阅，再点「节点体检」")
        else:
            DY_EXIT["note"] = "还没体检过可用节点 —— 点「节点体检」挑出能连抖音的再换"
        return False
    try:
        pxc.CORE.select(name)                  # mixed-port 不变，内核内部换出口
    except Exception as exc:  # noqa: BLE001
        print(f"[抖音出口] 切「{name}」失败：{exc}", flush=True)
        _node_mark(name, False, 0, f"切换失败 {str(exc)[:30]}")
        DY_EXIT.setdefault("tried", []).append(name)
        return _rotate_dy_node(reason) if len(DY_EXIT["tried"]) < DY_EXIT_MAX_SWITCH else False
    tried = DY_EXIT.setdefault("tried", [])
    tried.append(name)
    _dy_exit_apply(_dy_node_url(), name)
    DY_EXIT["on"] = True
    DY_EXIT["node"] = name
    DY_EXIT["until"] = time.time() + DY_EXIT_TTL
    DY_EXIT["fails"] = 0
    DY_EXIT["switches"] += 1
    good = _healthy_nodes()
    DY_EXIT["note"] = (f"{reason or '检测到抖音风控'} → 换到「{name}」"
                       f"（可用出口 {len(good)}/{len(_dy_node_list())}）")
    print(f"[抖音出口] {DY_EXIT['note']}", flush=True)
    return True


def dy_exit_reset() -> None:
    """开始新一轮时清空「试过哪些出口」，让轮换从头来。"""
    DY_EXIT["tried"] = []
    DY_EXIT["direct_tried"] = False


def _on_dy_block(reason: str) -> bool:
    """抖音请求被风控时的兜底：换到下一个**确认能连抖音**的节点。

    三条前提（都是踩出来的）：
      1. 只有体检过、确认能连抖音的节点才用。订阅全挂时切过去等于自己断网，
         请求全变成 SSL EOF，看着就像「一直被拦截」。
      2. 直连本身是好的话，先记一笔 direct_tried，等节点都用完了再回直连。
      3. 一个能用的节点都没有时**不切**，立刻返回 —— 不再设冷却、不再重复打印。

    第 3 条以前不是这样：没节点可换时还会设 180 秒冷却并打印一行，
    而 `Client.get_json` 内部每次失败都会回调这里，外层 `fetch_works` 又在重试，
    于是一次失败能被放大成十几秒的空转 + 满屏重复日志（实测 7 次「进入冷却」）。
    现在用 _NO_EXIT 记一下「已经判过了」，60 秒内再问直接静默返回。
    """
    if _client is None:
        get_client()          # 正常路径一定已经有客户端，这里只是兜底
    now = time.time()
    if not _healthy_nodes() and now < _NO_EXIT["until"]:
        return False          # 刚判过「没出口可用」，别再重复判定/打印
    if not DY_EXIT["on"]:
        DY_EXIT["direct_tried"] = True
    if len(DY_EXIT.get("tried") or []) + (1 if DY_EXIT["direct_tried"] else 0) >= DY_EXIT_MAX_SWITCH:
        DY_EXIT["note"] = "这轮已经把所有出口试遍了，都被抖音拦着，歇几分钟再试"
        _NO_EXIT["until"] = now + 60
        return False
    if _rotate_dy_node(reason or "检测到抖音风控"):
        return True
    # 没有可用节点：退回直连（如果本来就在直连，那就真的没招了）
    if DY_EXIT["on"]:
        _set_dy_exit(False, note=f"{DY_EXIT['note']}（已切回直连）", cooldown=False)
        DY_EXIT["direct_tried"] = True
        _NO_EXIT["until"] = now + 60
        return True
    # 试过的节点都判死/没得试了：把结论作废，下次重新体检（机场会自己恢复）
    tried = list(DY_EXIT.get("tried") or [])
    if tried:
        _node_invalidate(tried)
    DY_EXIT["cooldown_until"] = now + DY_EXIT_COOLDOWN
    _NO_EXIT["until"] = now + 60
    print("[抖音出口] 没有可用出口（节点全不可用），继续用直连", flush=True)
    return False


def dy_exit_state() -> dict:
    if DY_EXIT["on"] and not DY_EXIT["locked"] and time.time() >= DY_EXIT["until"]:
        _set_dy_exit(False, note="节点已用满 15 分钟，已自动试回直连")
    nodes = _dy_node_list()
    with NODE_HEALTH_LOCK:
        ok_nodes = [n for n, h in NODE_HEALTH.items()
                    if h.get("ok") and node_fresh(h) and n in nodes]
        x_nodes = [n for n, h in NODE_HEALTH.items()
                   if h.get("x_ok") and node_fresh(h, "x_ok", NODE_HEALTH_TTL)
                   and n in nodes]
        checked = len([n for n in NODE_HEALTH if n in nodes])
    return {
        "on": bool(DY_EXIT["on"]),
        "node": DY_EXIT["node"],
        "note": DY_EXIT["note"],
        "switches": DY_EXIT["switches"],
        "locked": bool(DY_EXIT["locked"]),
        "left": (max(0, round(DY_EXIT["until"] - time.time()))
                 if DY_EXIT["on"] and not DY_EXIT["locked"] else 0),
        "node_ready": bool(_dy_node_url()),
        "cooldown": max(0, round(DY_EXIT["cooldown_until"] - time.time())),
        # 轮换进度：试过几个 / 一共几个节点。界面上给「换个节点」按钮和「已换 3/27」用
        "tried": len([t for t in (DY_EXIT.get("tried") or []) if t in nodes]),
        "total": len(nodes),
        # 能连抖音的节点数（体检过才有值）。0 是个重要信号：
        # 说明订阅废了，换节点只会把出口搞坏，该去更新订阅。
        "ok_nodes": len(ok_nodes),
        "x_ok_nodes": len(x_nodes),
        "checked_nodes": checked,
        "nodes": nodes,
    }


def dy_active_proxy() -> str:
    """当前抖音请求该走的代理（给浏览器兜底之类需要显式代理的地方用）。"""
    return _dy_node_url() if DY_EXIT["on"] else ""


def probe_dy_exit() -> dict:
    """切完出口立刻打一枪抖音，直接告诉用户这个出口到底通不通。

    实测：香港节点经常被抖音直接 RST（Remote end closed），用户切过去只看到一句
    读不懂的报错，还以为程序坏了。这里同步读一个作者资料，通不通当场就有结论。
    """
    sec = ""
    try:
        with LIB_AVATARS_LOCK:
            for v in LIB_AVATARS.values():
                if isinstance(v, dict) and v.get("sec"):
                    sec = v["sec"]
                    break
    except Exception:  # noqa: BLE001
        pass
    if not sec:
        return {"ok": False, "msg": "没有可用来试跑的作者，跳过验证"}
    try:
        p = author_profile(sec)
        return {"ok": True, "msg": f"出口可用（试读「{p.get('name') or '作者'}」成功）"}
    except Exception as exc:  # noqa: BLE001
        return {"ok": False, "msg": f"这个出口连不上抖音：{str(exc)[:70]}"}


def _looks_like_cookie(v: str) -> bool:
    """粗判一段文本是不是 Cookie。

    踩过一次坑：有段代码把探活用的 URL 当成 Cookie 写进了 cookie_xhs.txt，
    结果登录态被覆盖成 35 个字符的网址，界面一直显示「Cookie 过期」。
    这里挡一道：必须带 = 号、长度够、不能是 http(s) 开头。
    """
    v = (v or "").strip()
    if len(v) < 12 or "=" not in v:
        return False
    low = v.lower()
    if low.startswith(("http://", "https://")):
        return False
    return True


def set_cookie(cookie: str, clear: bool = False, validate: bool = True) -> dict:
    """设置登录 Cookie 并重建客户端；扫码登录可稍后异步校验账号资料。"""
    global _client, _cookie, _nickname
    cookie = (cookie or "").strip().replace("\n", " ").replace("\r", " ")
    if cookie and not clear and not _looks_like_cookie(cookie):
        raise dy.DouyinError("这段内容不像 Cookie（没有 k=v 结构），没有保存")
    with _client_lock:
        _cookie = cookie
        _client = None
        _nickname = ""
        try:
            if cookie:
                COOKIE_FILE.write_text(cookie, encoding="utf-8")
            elif COOKIE_FILE.is_file():
                COOKIE_FILE.unlink()
        except OSError:
            pass
    if not cookie:
        start_qr_login(prewarm=True)
        return {"logged_in": False, "valid": False, "message": "已清除登录", "nickname": ""}
    if not validate:
        return {"logged_in": True, "valid": True, "message": "Cookie 已保存", "nickname": ""}
    # 立即重建并自检登录态（服务端会话可能有一两秒延迟，重试 3 次）
    nickname = ""
    ok = False
    msg = ""
    for attempt in range(4):
        client = get_client()
        ok, msg, nickname = check_login(client)
        if ok:
            break
        time.sleep(0.8)
    return {"logged_in": True, "valid": ok, "message": msg, "nickname": nickname}


def check_login(client: dy.Client) -> tuple[bool, str, str]:
    """用「我的资料」接口验证登录态。返回 (有效?, 消息, 昵称)。"""
    if not _cookie:
        return False, "未设置 Cookie", ""
    try:
        data = client.get_json(
            dy.DOMAIN + "aweme/v1/web/user/profile/self/",
            {},
            referer=dy.DOMAIN,
        )
        user = data.get("user") or {}
        if data.get("status_code") == 0 and (user.get("uid") or user.get("unique_id")):
            return True, "Cookie 有效", (user.get("nickname") or "").strip()
        if data.get("status_code") == 8:
            return False, "接口判定未登录（Cookie 可能已失效）", ""
        return False, f"接口返回 status_code={data.get('status_code')}，Cookie 可能已失效", ""
    except Exception as exc:  # noqa: BLE001
        s = str(exc)
        if "403" in s or "401" in s:
            return False, f"被风控拒绝：{s[:120]}", ""
        # 接口偶发异常不算失效
        return True, f"已保存（登录校验接口异常：{s[:80]}）", ""


def cookie_status() -> dict:
    global _nickname
    if not _cookie:
        _load_cookie()
    if not _cookie:
        return {"logged_in": False, "preview": "", "nickname": ""}
    if not _nickname:
        # 服务重启后补一次昵称识别（失败不影响登录态显示）
        try:
            ok, _, nick = check_login(get_client())
            if ok:
                _nickname = nick
        except Exception:  # noqa: BLE001
            pass
    return {"logged_in": True, "preview": _nickname or _cookie[:24] + "…", "nickname": _nickname}


# ---------------------------------------------------------------- 扫码登录

_qr: dict = {"status": "idle", "message": ""}
_qr_lock = threading.RLock()
_qr_browser = None
_qr_page = None  # 当前扫码页面，重复点击时置顶用
_qr_raise = threading.Event()  # 用户重复点击 → 轮询线程把窗口置顶
_qr_generation = 0
_qr_cancel = threading.Event()
_qr_refresh = threading.Event()

LOGIN_URL = "https://sso.douyin.com/get_qrcode/?service=https%3A%2F%2Fwww.douyin.com%2F&aid=6383&realm=0&language=zh&hideLogo=true"
LOGIN_TIMEOUT = 1800  # 秒（二维码过期会自动点刷新，不再依赖 4 分钟后重来）


def _douyin_login_profile() -> str:
    home = Path.home()
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or home / "AppData" / "Local")
    elif sys.platform == "darwin":
        base = home / "Library" / "Application Support"
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or home / ".local" / "share")
    return str(base / "Keepr" / "douyin-login-profile")


def _qr_set(**kw):
    with _qr_lock:
        _qr.update(kw)


def qr_status() -> dict:
    with _qr_lock:
        return dict(_qr)






_qr_frame = b""
_qr_frame_at = 0.0
_qr_frame_lock = threading.Lock()
_qr_inputs = queue.Queue()


def qr_browser_frame(since: float = 0.0) -> tuple[bytes, float]:
    with _qr_frame_lock:
        if since and since == _qr_frame_at:
            return b"", _qr_frame_at
        return _qr_frame, _qr_frame_at


def qr_browser_input(body: dict) -> dict:
    action = str(body.get("action") or "")
    if action not in ("click", "key", "text", "wheel"):
        return {"ok": False, "error": "不支持的浏览器操作"}
    with _qr_lock:
        if _qr.get("status") not in ("opening", "scanning", "scanned", "confirming"):
            return {"ok": False, "error": "登录浏览器尚未打开"}
        generation = _qr_generation
    _qr_inputs.put({"action": action, "generation": generation,
                    "x": max(0, min(2000, float(body.get("x") or 0))),
                    "y": max(0, min(2000, float(body.get("y") or 0))),
                    "key": str(body.get("key") or "")[:40],
                    "text": str(body.get("text") or "")[:500],
                    "delta_y": max(-2000, min(2000, float(body.get("delta_y") or 0)))})
    return {"ok": True}


def _clear_qr_browser() -> None:
    global _qr_frame, _qr_frame_at
    with _qr_frame_lock:
        _qr_frame = b""
        _qr_frame_at = 0.0
    while True:
        try:
            _qr_inputs.get_nowait()
        except queue.Empty:
            break


def run_qr_login(visible: bool = False, generation: int = 0,
                 cancel_event: threading.Event | None = None, embedded: bool = False) -> None:
    """打开抖音官方登录页，用户确认后读取同一浏览器上下文的 Cookie。"""
    global _qr_browser, _qr_page, _nickname
    cancel_event = cancel_event or threading.Event()

    def _qr_set(**kw):
        with _qr_lock:
            if generation == _qr_generation:
                _qr.update(kw)

    _qr_set(status="opening", mode=("embedded" if embedded else ("browser" if visible else "qrcode")),
            message=("正在右侧加载抖音官方登录页…" if embedded else
                     ("正在打开抖音登录窗口…" if visible else "正在获取登录二维码…")))
    cookie_str = ""
    active_qr_token = ""

    def alive(vb) -> bool:
        try:
            return bool(vb.browser.is_connected())
        except Exception:  # noqa: BLE001
            return False

    def clear_account_cookies(vb) -> None:
        for name in ("sessionid", "sessionid_ss"):
            try:
                vb.ctx.clear_cookies(name=name)
            except Exception:  # noqa: BLE001
                pass

    def qr_src(vb) -> str:
        try:
            return vb.page.evaluate(
                "() => { const i = document.querySelector('#douyin_login_comp_scan_code_qrcode img');"
                " return i && i.src ? i.src : ''; }"
            ) or ""
        except Exception:  # noqa: BLE001
            return ""

    def qr_state(vb) -> str:
        """抖音扫码组件的中间状态：已扫码待确认 / 二维码失效。"""
        try:
            return vb.page.evaluate("""() => {
              const vis = e => { if (!e) return false; const r = e.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };
              const root = document.querySelector('#douyin_login_comp_scan_code_login_content');
              if (!root) return '';
              if (vis(document.querySelector('#douyin_login_comp_scan_code_qrcode_expired'))) return 'expired';
              const av = document.querySelector('#douyin_login_comp_scan_code_avatar');
              const desc = document.querySelector('#douyin_login_comp_scan_code_avatar_desc_id');
              const t = (root.innerText || '') + '\n' + ((desc && desc.innerText) || '');
              if (vis(av) || /已扫码|扫码成功|确认登录|手机上确认|上进行确认|正在登录/.test(t)) return 'scanned';
              if (/失效|过期/.test(t)) return 'expired';
              return '';
            }""") or ""
        except Exception:  # noqa: BLE001
            return ""

    def qr_page_debug(vb) -> dict:
        try:
            return vb.page.evaluate("""() => {
              const root = document.querySelector('#douyin_login_comp_scan_code_login_content');
              return {url: location.href, text: ((root && root.innerText) || document.body.innerText || '').slice(0, 600)};
            }""") or {}
        except Exception as exc:  # noqa: BLE001
            return {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}

    def qr_click_refresh(vb) -> bool:
        """二维码过期时点官方组件里的「刷新」，避免从头重载整个登录页。"""
        try:
            return bool(vb.page.evaluate("""() => {
              const vis = e => { if (!e) return false; const r = e.getBoundingClientRect();
                return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };
              const root = document.querySelector('#douyin_login_comp_scan_code_login_content');
              if (!root) return false;
              const expired = document.querySelector('#douyin_login_comp_scan_code_qrcode_expired');
              const scopes = [expired, root].filter(Boolean);
              for (const scope of scopes) {
                const el = [...scope.querySelectorAll('*')].find(e => (e.children.length === 0)
                  && /刷新|重新获取/.test(e.textContent || '') && vis(e));
                if (el) { el.click(); return true; }
              }
              return false;
            }"""))
        except Exception:  # noqa: BLE001
            return False

    def check_qr_poll(vb, pr) -> dict:
        """复用官方页面刚发出的 check_qrconnect 请求，主动快轮询结果。"""
        try:
            return vb.page.evaluate("""async (p) => {
              try {
                const r = await fetch(p.url, {method: 'POST', credentials: 'include',
                  headers: {'Content-Type': p.ct || 'application/x-www-form-urlencoded'}, body: p.post || ''});
                const t = await r.text();
                let j;
                try { j = JSON.parse(t); }
                catch (e) { return {_debug: {http: r.status, parse_error: String(e), prefix: t.slice(0, 120)}}; }
                const d = (j && j.data) || {};
                return {status: String(d.status || d.status_code || '').toLowerCase(),
                        redirect: String(d.redirect_url || ''),
                        token: String(d.token || ''),
                        qrcode: String(d.qrcode || d.qrcode_index_url || ''),
                        _debug: {http: r.status, message: (j && j.message) || '',
                                 error_code: d.error_code ?? '', description: d.description || d.desc || '',
                                 keys: Object.keys(d)}};
              } catch (e) { return {_debug: {error: String(e)}}; }
            }""", pr) or {}
        except Exception as exc:  # noqa: BLE001
            return {"_debug": {"error": f"{type(exc).__name__}: {str(exc)[:160]}"}}

    try:
        browser_ctx = (pf.headless_browser(size=(1280, 900), profile_dir=_douyin_login_profile()) if embedded else
                       (pf.visible_browser(prefer_quark=False, size=(1080, 820))
                        if visible else pf.headless_browser(size=(460, 830))))
        with browser_ctx as vb:
            with _qr_lock:
                if generation == _qr_generation:
                    _qr_browser, _qr_page = vb, vb.page
            _qr_set(page_at=time.time())
            try:
                frame_cdp = vb.page.context.new_cdp_session(vb.page) if embedded else None
            except Exception:  # noqa: BLE001
                frame_cdp = None

            def capture_qr_frame() -> None:
                global _qr_frame, _qr_frame_at
                if not embedded:
                    return
                try:
                    if frame_cdp is not None:
                        shot = frame_cdp.send("Page.captureScreenshot", {
                            "format": "jpeg", "quality": 78, "fromSurface": True,
                        })
                        frame = base64.b64decode(shot["data"])
                    else:
                        frame = vb.page.screenshot(type="jpeg", quality=78, timeout=6000)
                except Exception:  # noqa: BLE001
                    try:
                        frame = vb.page.screenshot(type="jpeg", quality=78, timeout=6000)
                    except Exception:  # noqa: BLE001
                        return
                with _qr_frame_lock:
                    if generation == _qr_generation:
                        _qr_frame = frame
                        _qr_frame_at = time.time()

            def process_qr_inputs() -> None:
                if not embedded:
                    return
                handled = False
                while True:
                    try:
                        item = _qr_inputs.get_nowait()
                    except queue.Empty:
                        break
                    if item["generation"] != generation:
                        continue
                    try:
                        action = item["action"]
                        if action == "click":
                            vb.page.mouse.click(item["x"], item["y"])
                        elif action == "wheel":
                            vb.page.mouse.move(item["x"], item["y"])
                            vb.page.mouse.wheel(0, item["delta_y"])
                        elif action == "key" and item["key"]:
                            vb.page.keyboard.press(item["key"])
                        elif action == "text" and item["text"]:
                            vb.page.keyboard.type(item["text"], delay=20)
                        handled = True
                    except Exception:  # noqa: BLE001
                        pass
                if handled:
                    capture_qr_frame()

            poll_req = {}
            qr_response = {}
            qr_request = {}
            allow_extra_fetch = False    # confirmed 后临时放行 redirect_url 的 fetch

            def _use_qr_token(token) -> None:
                nonlocal active_qr_token
                token = str(token or "")
                if not token:
                    return
                active_qr_token = token
                if poll_req:
                    pairs = urlparse.parse_qsl(poll_req.get("post", ""), keep_blank_values=True)
                    pairs = [(k, v) for k, v in pairs if k != "token"]
                    pairs.insert(0, ("token", token))
                    poll_req["post"] = urlparse.urlencode(pairs)
                _qr_set(active_token_debug=hashlib.sha256(token.encode()).hexdigest()[:10],
                        qr_response_at=time.time())

            def _remember_qr_response(resp) -> None:
                nonlocal active_qr_token
                try:
                    if "get_qrcode" not in resp.url:
                        return
                    req = resp.request
                    qr_request.update(url=resp.url, method=req.method,
                                      post=req.post_data or "",
                                      ct=req.headers.get("content-type") or "")
                    data = (resp.json() or {}).get("data") or {}
                    token = str(data.get("token") or "")
                    _use_qr_token(token)
                    src = data.get("qrcode") or data.get("qrcode_index_url") or ""
                    if src.startswith("iVBORw0KGgo"):
                        src = "data:image/png;base64," + src
                    elif src.startswith("//"):
                        src = "https:" + src
                    if src.startswith(("data:image/", "http://", "https://")):
                        qr_response["src"] = src
                        if _qr.get("status") in ("opening", "scanning"):
                            _qr_set(status="scanning", qrimg=src, qr_at=time.time(),
                                    message="请用抖音 App 扫一扫二维码登录")
                except Exception:  # noqa: BLE001
                    pass

            def _remember_poll(req) -> None:
                try:
                    if "check_qrconnect" not in req.url:
                        return
                    post = req.post_data or ""
                    token = dict(urlparse.parse_qsl(post, keep_blank_values=True)).get("token", "")
                    if active_qr_token and token != active_qr_token:
                        return
                    poll_req["url"] = req.url
                    poll_req["post"] = post
                    poll_req["ct"] = req.headers.get("content-type") or "application/x-www-form-urlencoded"
                except Exception:  # noqa: BLE001
                    pass

            try:
                vb.page.on("request", _remember_poll)
                vb.page.on("response", _remember_qr_response)
            except Exception:  # noqa: BLE001
                pass
            if embedded:
                try:
                    vb.page.add_init_script("""() => {
                      document.addEventListener('DOMContentLoaded', () => {
                        const style = document.createElement('style');
                        style.textContent = 'img,image{visibility:hidden}' +
                          '#douyin_login_comp_scan_code_qrcode img,#douyin_login_comp_scan_code_qrcode image,' +
                          '#douyin_login_comp_scan_code_avatar img,#douyin_login_comp_scan_code_avatar image{visibility:visible}';
                        document.head.appendChild(style);
                      }, {once: true});
                      document.addEventListener('error', e => {
                        if (e.target instanceof HTMLImageElement) e.target.style.visibility = 'hidden';
                      }, true);
                    }""")
                except Exception:  # noqa: BLE001
                    pass
            # 内嵌登录只保留 passport 请求和二维码图片，拦截无关的信息流、媒体与字体。
            try:
                def _only_passport(route):
                    req = route.request
                    auth_request = any(part in req.url for part in
                                       ("/passport/", "/get_qrcode", "/check_qrconnect"))
                    passport_xhr = (req.resource_type in ("xhr", "fetch") and not auth_request)
                    login_image = (req.resource_type == "image"
                                   and not auth_request and "qrcode" not in req.url.lower())
                    if (not allow_extra_fetch
                            and ((embedded and (passport_xhr or login_image
                                                or req.resource_type in ("media", "font")))
                                 or (not visible and passport_xhr))):
                        route.abort()
                    else:
                        route.continue_()
                vb.page.route("**/*", _only_passport)
            except Exception:  # noqa: BLE001
                pass
            try:
                vb.page.goto(LOGIN_URL,
                             wait_until=("domcontentloaded" if embedded else "commit"), timeout=30000)
            except Exception:  # noqa: BLE001
                pass
            _qr_set(nav_at=time.time())

            def click_official_login() -> None:
                vb.page.evaluate("""() => {
                  const visible = e => { const r = e.getBoundingClientRect();
                    return r.width > 0 && r.height > 0 && getComputedStyle(e).visibility !== 'hidden'; };
                  const modal = document.querySelector('#douyin_login_comp_scan_code_login_content');
                  if (modal && visible(modal)) return;
                  const candidates = document.querySelectorAll('button,a,[role="button"],div,span');
                  const el = [...candidates].find(e => e.children.length === 0
                    && (e.innerText || '').trim() === '登录' && visible(e));
                  if (el) el.click();
                }""")

            modal_ready = False
            modal_error = ""
            for _ in range(6):
                try:
                    vb.page.wait_for_selector('#douyin_login_comp_scan_code_login_content',
                                              state='visible', timeout=5000)
                    modal_ready = True
                    break
                except Exception as exc:  # noqa: BLE001
                    modal_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                try:
                    click_official_login()
                except Exception as exc:  # noqa: BLE001
                    modal_error = f"{type(exc).__name__}: {str(exc)[:180]}"
                try:
                    vb.page.wait_for_timeout(500)
                except Exception:  # noqa: BLE001
                    break
            if modal_ready:
                _qr_set(status="scanning", modal_at=time.time(), modal_error="",
                        message="请用抖音 App 扫描右侧二维码登录")
            capture_qr_frame()
            if not modal_ready:
                _qr_set(status="failed", modal_error=modal_error,
                        page_debug=qr_page_debug(vb),
                        message="官方登录页没有显示二维码，请点击关闭后重新打开")
                return

            def qr_fetch_new(vb) -> bool:
                nonlocal qr_seen, refresh_guard, active_qr_token
                if not qr_request:
                    _qr_set(refresh_error="尚未捕获二维码请求")
                    return False
                try:
                    data = vb.page.evaluate("""async (p) => {
                      const opts = {method: p.method, credentials: 'include',
                        headers: {'Accept': 'application/json, text/plain, */*'}};
                      if (p.method !== 'GET' && p.method !== 'HEAD') {
                        opts.body = p.post || '';
                        if (p.ct) opts.headers['Content-Type'] = p.ct;
                      }
                      const r = await fetch(p.url, opts);
                      const j = await r.json();
                      return (j && j.data) || {};
                    }""", qr_request) or {}
                    src = data.get("qrcode") or data.get("qrcode_index_url") or ""
                    token = str(data.get("token") or "")
                    if src.startswith("iVBORw0KGgo"):
                        src = "data:image/png;base64," + src
                    elif src.startswith("//"):
                        src = "https:" + src
                    if not src.startswith(("data:image/", "http://", "https://")) or not token:
                        _qr_set(refresh_error=("返回字段：" + ",".join(sorted(data.keys())) +
                                             f"；图片={bool(src)}；token={bool(token)}；method={qr_request.get('method')}"
                                             f"；src={str(src)[:100]}"))
                        return False
                    _use_qr_token(token)
                    pairs = (urlparse.parse_qsl(poll_req.get("post", ""), keep_blank_values=True)
                             if poll_req else
                             urlparse.parse_qsl(urlparse.urlsplit(qr_request["url"]).query,
                                                keep_blank_values=True))
                    pairs = [(k, v) for k, v in pairs if k != "token"]
                    pairs.insert(0, ("token", token))
                    poll_req.update(
                        url=(poll_req.get("url") or
                             qr_request["url"].replace("get_qrcode", "check_qrconnect")),
                        post=urlparse.urlencode(pairs),
                        ct=poll_req.get("ct") or "application/x-www-form-urlencoded",
                    )
                    qr_response["src"] = src
                    qr_seen = src
                    refresh_guard = time.time() + 2
                    _qr_set(status="scanning", qrimg=src, qr_at=time.time(),
                            message="请用抖音 App 扫一扫二维码登录", refresh_error="")
                    return True
                except Exception as exc:  # noqa: BLE001
                    _qr_set(refresh_error=f"{type(exc).__name__}: {str(exc)[:180]}")
                    return False

            deadline = time.time() + LOGIN_TIMEOUT
            qr_seen = _qr.get("qrimg") or ""
            confirmed_nav = False
            refresh_guard = 0.0
            next_poll_at = 0.0
            next_frame_at = 0.0
            while time.time() < deadline:
                if cancel_event.is_set():
                    return
                if _qr_raise.is_set():
                    _qr_raise.clear()
                    if visible:
                        try:
                            vb.page.bring_to_front()
                        except Exception:  # noqa: BLE001
                            pass
                if not alive(vb):
                    _qr_set(status="closed", message="扫码会话已结束，请重试")
                    return
                if _qr_refresh.is_set():
                    _qr_refresh.clear()
                    if qr_fetch_new(vb):
                        continue
                    if qr_click_refresh(vb):
                        refresh_guard = time.time() + 4
                        qr_seen = ""
                        qr_response.clear()
                        _qr_set(status="opening", message="正在刷新二维码…", qrimg="", qr_at=None)
                        time.sleep(0.3)
                        continue
                    _qr_set(status="failed", message="二维码刷新失败，请点击刷新二维码重试")
                    return
                cookies = vb.cookies("https://www.douyin.com")
                names = {c["name"]: c["value"] for c in cookies}
                if names.get("sessionid") or names.get("sessionid_ss"):
                    cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                    _qr_set(cookie_at=time.time())
                    if embedded:
                        set_cookie(cookie_str, validate=False)
                        clear_account_cookies(vb)
                        _qr_set(status="success", message="扫码登录成功", nickname="", success_at=time.time())
                        return
                    break
                try:
                    url = vb.page.url or ""
                except Exception:  # noqa: BLE001
                    url = ""
                if "douyin.com" in url and "sso.douyin.com" not in url and "/video/" not in url:
                    cookies = vb.cookies("https://www.douyin.com")
                    cookie_str = "; ".join(f"{c['name']}={c['value']}" for c in cookies)
                    if "sessionid" in cookie_str:
                        _qr_set(cookie_at=time.time())
                        if embedded:
                            set_cookie(cookie_str, validate=False)
                            clear_account_cookies(vb)
                            _qr_set(status="success", message="扫码登录成功", nickname="", success_at=time.time())
                            return
                        break
                src = qr_response.get("src") or qr_src(vb)
                if src and src != qr_seen:
                    qr_seen = src
                    _qr_set(status="scanning", qrimg=src, qr_at=time.time(),
                            message=("请用抖音 App 扫描右侧二维码登录；如有安全验证，请在右侧官方页面完成"
                                     if embedded else
                                     ("请用抖音 App 扫一扫二维码登录；如有安全验证，请在打开的登录窗口里完成"
                                      if visible else "请用抖音 App 扫一扫二维码登录")))
                if poll_req and not visible and time.time() >= next_poll_at:
                    got = check_qr_poll(vb, poll_req)
                    pst = str(got.get("status") or "").lower()
                    debug = dict(got.get("_debug") or {})
                    poll_token = dict(urlparse.parse_qsl(
                        poll_req.get("post", ""), keep_blank_values=True)).get("token", "")
                    debug["active_token"] = (hashlib.sha256(active_qr_token.encode()).hexdigest()[:10]
                                             if active_qr_token else "")
                    debug["poll_token"] = (hashlib.sha256(poll_token.encode()).hexdigest()[:10]
                                           if poll_token else "")
                    _qr_set(poll_status=pst, poll_at=time.time(), poll_debug=debug)
                    error_code = str(debug.get("error_code") or "")
                    http_status = int(debug.get("http") or 0)
                    retry_after = 10 if error_code == "7" or http_status == 429 else (4 if http_status >= 500 else 2)
                    next_poll_at = time.time() + retry_after
                    new_token = str(got.get("token") or "")
                    new_src = str(got.get("qrcode") or "")
                    if new_src.startswith("iVBORw0KGgo"):
                        new_src = "data:image/png;base64," + new_src
                    elif new_src.startswith("//"):
                        new_src = "https:" + new_src
                    if (pst == "expired" and new_token and
                            new_src.startswith(("data:image/", "http://", "https://"))):
                        _use_qr_token(new_token)
                        qr_response["src"] = new_src
                        qr_seen = new_src
                        refresh_guard = time.time() + 2
                        _qr_set(status="scanning", qrimg=new_src, qr_at=time.time(),
                                poll_status="", message="请用抖音 App 扫一扫二维码登录")
                        next_poll_at = 0.0
                        continue
                    cur = _qr.get("status")
                    if pst in ("scanned", "2") and cur == "scanning":
                        _qr_set(status="scanned", message="已扫码，请在手机上确认登录", scanned_at=time.time())
                    elif pst in ("confirmed", "confirm", "success", "3"):
                        _qr_set(status="confirming", message="已确认，正在完成登录…", confirmed_at=time.time())
                        if not confirmed_nav:
                            confirmed_nav = True
                            red = got.get("redirect") or ""
                            if red:
                                # 不能同步等 redirect_url 的完整响应，否则轮询会被它卡住 8 秒。
                                # 发起不等待的页面内 fetch，让浏览器自己把 Set-Cookie 写进上下文；
                                # 主循环下一圈立刻就能读到 sessionid。
                                allow_extra_fetch = True
                                try:
                                    vb.page.evaluate("""(u) => {
                                      try { fetch(u, {credentials: 'include', mode: 'no-cors'}).catch(() => {}); }
                                      catch (e) {}
                                    }""", red)
                                    _qr_set(redirected_at=time.time())
                                except Exception:  # noqa: BLE001
                                    pass
                live = qr_state(vb)
                if live == "scanned" and _qr.get("status") == "scanning":
                    _qr_set(status="scanned", message="已扫码，请在手机上确认登录")
                elif live == "expired" and time.time() > refresh_guard:
                    if qr_click_refresh(vb):
                        refresh_guard = time.time() + 4
                        qr_seen = ""
                        qr_response.clear()
                        _qr_set(status="opening", message="二维码已过期，正在自动刷新…", qrimg="")
                        time.sleep(0.5)
                        continue
                    _qr_set(status="expired", message="二维码已失效，请重新获取")
                    return
                if (_qr.get("status") in ("scanned", "confirming")
                        and time.time() - (_qr.get("page_debug_at") or 0) > 1):
                    _qr_set(page_debug=qr_page_debug(vb), page_debug_at=time.time())
                if embedded:
                    process_qr_inputs()
                    if time.time() >= next_frame_at:
                        capture_qr_frame()
                        next_frame_at = time.time() + 0.65
                    time.sleep(0.12)
                elif _qr.get("status") in ("scanned", "confirming"):
                    time.sleep(0.15)
                else:
                    time.sleep(0.2 if poll_req else 0.5)
    except Exception as exc:  # noqa: BLE001
        _qr_set(status="failed", message=f"扫码流程异常：{str(exc)[:150]}")
        return
    finally:
        with _qr_lock:
            if generation == _qr_generation:
                _qr_browser = None
                _qr_page = None

    if not cookie_str or "sessionid" not in cookie_str:
        _qr_set(status="timeout", message="登录超时未完成，请重试")
        return
    _qr_set(status="confirming", message="已确认，正在完成登录…", confirming_at=time.time())
    set_cookie(cookie_str, validate=False)
    _qr_set(status="success", message="扫码登录成功", nickname="", success_at=time.time())
    # 先让界面完成登录，再在后台补齐昵称和 Cookie 校验结果。
    ok, msg, nickname = check_login(get_client())
    if ok and _cookie == cookie_str:
        _nickname = nickname
    _qr_set(
        message=("扫码登录成功" + (f"，账号：{nickname}" if nickname else "")
                 if ok else f"已保存 Cookie，但校验提示：{msg}"),
        nickname=nickname,
    )


def start_qr_login(prewarm: bool = False, refresh: bool = False) -> dict:
    # 官方页面在后台 Chromium 中运行，画面和操作都留在 Keepr 右侧内容区。
    global _qr_generation, _qr_cancel
    with _qr_lock:
        if _qr.get("status") in ("opening", "scanning", "scanned", "confirming"):
            if refresh:
                _qr_refresh.set()
            else:
                _qr_raise.set()
            return {"started": False, "status": _qr["status"], "raised": not refresh,
                    "refreshed": refresh}
        _qr_refresh.clear()
        _qr_generation += 1
        generation = _qr_generation
        previous_cancel = _qr_cancel
        _qr_cancel = threading.Event()
        cancel_event = _qr_cancel
    previous_cancel.set()
    _clear_qr_browser()
    _qr_set(status="opening", mode="embedded", message="正在右侧加载抖音官方登录页…",
            started_at=time.time(), page_at=None, nav_at=None, modal_at=None, modal_error="",
            simplified_at=None, qrimg="", qr_at=None, poll_status="", poll_at=None, poll_debug={},
            active_token_debug="", qr_response_at=None,
            page_debug={}, page_debug_at=None,
            scanned_at=None, confirmed_at=None, confirming_at=None, redirected_at=None,
            cookie_at=None, success_at=None, nickname="", refresh_error="")
    threading.Thread(target=run_qr_login,
                     kwargs={"visible": True, "generation": generation,
                             "cancel_event": cancel_event, "embedded": True}, daemon=True).start()
    return {"started": True, "status": "opening", "refreshed": refresh, "prewarm": prewarm}


def cancel_qr_login() -> dict:
    global _qr_generation
    with _qr_lock:
        _qr_generation += 1
        _qr_cancel.set()
        _qr_refresh.clear()
        _qr_raise.clear()
        _qr.update(status="idle", mode="", message="", qrimg="", qr_at=None,
                   poll_status="", poll_at=None, poll_debug={})
    _clear_qr_browser()
    return {"ok": True}


# ---------------------------------------------------------------- 收藏 / 喜欢
#
# 抖音网页版的收藏接口必须用签名客户端（client.get_json）才不会被 403；
# 全部收藏用 listcollection（POST 表单）；具体某个收藏夹用独立的 collects/video/list（GET，
# collects_id + cursor/count，cursor 是数字偏移，不是时间戳）。「喜欢」列表的接口已下线（404）。

# 「收藏」用 listcollection（POST 表单），「喜欢」才是 favorite。
# 以前把 favorite 当收藏用，结果把一个 3.9 万条喜欢列表当成 545 条收藏在翻。
FAV_API = "https://www.douyin.com/aweme/v1/web/aweme/listcollection/"
FAV_LIKE_API = "https://www.douyin.com/aweme/v1/web/aweme/favorite/"
COLLECTS_API = "https://www.douyin.com/aweme/v1/web/collects/list/"
FAV_COLLECT_API = "https://www.douyin.com/aweme/v1/web/collects/video/list/"
FAV_REFERER = "https://www.douyin.com/user/self"


def _self_sec_uid() -> str:
    me = _web_get_json(f"user/profile/self/?{WEB_COMMON}").get("user") or {}
    sec = me.get("sec_uid") or ""
    if not sec:
        raise dy.DouyinError("抖音还没登录：先去「链接任务」里扫码登录")
    return sec



def me_info() -> dict:
    """侧栏「账号信息」用：当前登录账号的头像 / 昵称 / 抖音号。

    没登录不报错，返回 logged_in=False，前端据此显示「未登录」。
    """
    if not _cookie:
        return {"logged_in": False}
    from urllib.parse import quote
    try:
        me = _web_get_json(f"user/profile/self/?{WEB_COMMON}").get("user") or {}
    except Exception:  # noqa: BLE001  没登录时接口会 401
        return {"logged_in": False}
    sec = me.get("sec_uid") or ""
    if not sec:
        return {"logged_in": False}
    avatar = _avatar_300(me.get("avatar_larger") or me.get("avatar_medium") or me.get("avatar_thumb"))
    return {
        "logged_in": True,
        "sec_uid": sec,
        "nickname": (me.get("nickname") or "").strip(),
        "unique_id": me.get("unique_id") or me.get("short_id") or "",
        "avatar": avatar,
        # 走本地 /proxy 缩图，抖音的 CDN 有 referer 限制，直连容易挂
        "avatar_small": (f"/proxy?url={quote(avatar, safe='')}&w=96" if avatar else ""),
        "follower_count": int(me.get("follower_count") or 0),
        "aweme_count": int(me.get("aweme_count") or 0),
    }

def _aweme_cover(a: dict) -> str:
    for src in ((a.get("video") or {}).get("cover"), a.get("cover"),
                ((a.get("images") or [{}])[0] if a.get("images") else None)):
        url = _first_url(src) if src else ""
        if url:
            return url
    return ""


def favs_page(cursor: int = 0, count: int = 20, collect_id: str = "") -> dict:
    """我的收藏（视频）一页。

    不传 collect_id：全部收藏，接口是 ``aweme/listcollection``（POST 表单，游标是微秒时间戳）。
    传 collect_id：某个收藏夹的作品，接口是 ``collects/video/list``（GET，cursor 是数字偏移）。
    两条接口返回的 aweme_list 结构一样，后面统一解析。
    """
    count = max(10, min(50, count))
    if collect_id:
        d = get_client().get_json(
            FAV_COLLECT_API,
            {"collects_id": collect_id,
             "cursor": str(max(0, int(cursor or 0))),
             "count": str(count)},
            referer=FAV_REFERER,
        )
    else:
        d = get_client().post_form_json(
            FAV_API,
            {},
            {"count": str(count), "cursor": str(max(0, int(cursor or 0)))},
            referer=FAV_REFERER,
        )
    items = []
    for a in d.get("aweme_list") or []:
        au = a.get("author") or {}
        items.append({
            "id": str(a.get("aweme_id") or ""),
            "desc": (a.get("desc") or "").strip(),
            "cover": _aweme_cover(a),
            "kind": "images" if a.get("images") else "video",
            "create_time": int(a.get("create_time") or 0),
            "author": au.get("nickname") or "",
            "author_sec": au.get("sec_uid") or "",
            "duration": int((a.get("video") or {}).get("duration") or 0),
        })
    return {
        "items": items,
        # listcollection 的游标字段叫 cursor；老接口叫 max_cursor，两个都认
        "cursor": int(d.get("cursor") or d.get("max_cursor") or 0),
        "has_more": bool(d.get("has_more")),
        # 平台会把「已删除/私密」的作品从列表里摘掉，但单独报一个数量：
        # 有效 475 + 失效 70 = App 上显示的 545，拿它对账用
        "invalid": int(d.get("invalid_item_count") or 0),
        "total": int(d.get("total_number") or 0),
    }


def collects_list() -> dict:
    """我的收藏夹（合集）：名字 + 作品数。"""
    d = get_client().get_json(COLLECTS_API, {"count": "50", "cursor": "0"}, referer=FAV_REFERER)
    items = []
    for x in d.get("collects_list") or []:
        items.append({
            "id": str(x.get("collects_id") or x.get("id") or ""),
            "name": x.get("collects_name") or x.get("name") or "未命名收藏夹",
            "count": int(x.get("total_number") or x.get("count") or 0),
            "cover": _first_url(x.get("cover_url") or x.get("cover")),
        })
    return {"items": items, "total": int(d.get("total_number") or len(items))}


# ---------------------------------------------------------------- 合集（mix）
# 作者主页的「合集」：先列合集，再拉合集里的作品，供「提交任务 → 处理模式=合集」使用。

MIX_LIST_API = dy.DOMAIN + "aweme/v1/web/mix/list/"
MIX_AWEME_API = dy.DOMAIN + "aweme/v1/web/mix/aweme/"


def _aweme_brief(a: dict) -> dict:
    """作品 → 前端要的窄字段（和 works_all 的 items 对齐）。"""
    au = a.get("author") or {}
    return {
        "id": str(a.get("aweme_id") or ""),
        "desc": (a.get("desc") or "").strip(),
        "kind": "images" if a.get("images") else "video",
        "cover": _aweme_cover(a),
        "create_time": int(a.get("create_time") or 0),
        "author": au.get("nickname") or "",
        "author_sec": au.get("sec_uid") or "",
    }


def mix_list_of(sec_uid: str) -> dict:
    """列某个博主的合集。"""
    sec_uid = (sec_uid or "").strip()
    if not sec_uid:
        raise dy.DouyinError("缺少 sec_uid")
    d = get_client().get_json(
        MIX_LIST_API,
        {"sec_user_id": sec_uid, "count": "50", "cursor": "0"},
        referer=f"{dy.DOMAIN}user/{sec_uid}",
    )
    items = []
    for m in d.get("mix_infos") or []:
        st = m.get("statis") or {}
        items.append({
            "id": str(m.get("mix_id") or ""),
            "name": m.get("mix_name") or "未命名合集",
            "desc": (m.get("desc") or "").strip(),
            "count": int(st.get("current_episode") or st.get("total") or 0),
            "cover": _first_url(m.get("cover_url")),
            "update_time": int(m.get("update_time") or 0),
        })
    return {"items": items, "total": len(items)}


def mix_works(mix_id: str, cursor: int = 0) -> dict:
    """拉某个合集里的一页作品。"""
    mix_id = (mix_id or "").strip()
    if not mix_id:
        raise dy.DouyinError("缺少 mix_id")
    d = get_client().get_json(
        MIX_AWEME_API,
        {"mix_id": mix_id, "count": "20", "cursor": str(max(0, int(cursor)))},
        referer=dy.DOMAIN,
    )
    return {
        "items": [_aweme_brief(a) for a in (d.get("aweme_list") or [])],
        "cursor": int(d.get("cursor") or 0),
        "has_more": bool(d.get("has_more")),
    }


# ---------------------------------------------------------------- 订阅（追更新）

SUBS_FILE = BASE_DIR / "subs.json"
SUBS_LOCK = threading.Lock()
SUBS_INTERVAL = 2 * 3600      # 每 2 小时自动检查一次
SUBS: dict = {"last_check": 0, "items": [], "busy": False, "err": ""}


def _subs_load() -> None:
    try:
        d = json.loads(SUBS_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    if not isinstance(d, dict):
        return
    if isinstance(d.get("items"), list):
        SUBS["items"] = d["items"]
    SUBS["last_check"] = int(d.get("last_check") or 0)


def _subs_save() -> None:
    try:
        SUBS_FILE.write_text(
            json.dumps({"last_check": SUBS.get("last_check") or 0, "items": SUBS["items"]},
                       ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def subs_view() -> dict:
    items = SUBS.get("items") or []
    last = int(SUBS.get("last_check") or 0)
    return {
        "last_check": last,
        "next_check": (last + SUBS_INTERVAL) if last else 0,
        "interval": SUBS_INTERVAL,
        "items": items,
        "total": len(items),
        "enabled": sum(1 for s in items if s.get("enabled", True)),
        "busy": bool(SUBS.get("busy")),
        "err": SUBS.get("err") or "",
    }


def join_root(drive: str, subdir: str) -> str:
    """把「磁盘 + 子目录」拼成真正的根路径。

    POSIX 的根目录就是 ``/``，去掉斜杠会变成空串 —— 以前 `drive.rstrip("/")` 在 Mac 上
    直接返回 ""，于是「订阅 / 雷达自动下载」「检查更新」都静默地不下东西。
    历史数据里子目录可能自带整条绝对路径，这里顺手把重复的盘/根前缀去掉。
    """
    drive = (drive or "").strip().replace("\\", "/")
    sub = (subdir or "").strip().replace("\\", "/").strip("/")
    if not drive:
        return sub
    base = drive.rstrip("/") or "/"
    if not sub:
        return base
    # 「磁盘=媒体盘/子目录=媒体盘/douyin」这种重复前缀，按段比对（盘符的冒号不算）
    def parts(p: str) -> list[str]:
        return [x.rstrip(":").lower() for x in p.split("/") if x]

    bp = parts(base)
    sp = sub.split("/")
    if bp and parts("/".join(sp[:len(bp)])) == bp:
        sub = "/".join(sp[len(bp):])
    if not sub:
        return base
    return (base if base.endswith("/") else base + "/") + sub


def _download_root() -> str:
    """自动下载落到哪儿：跟下载页那个「保存目录」保持一致。"""
    st = load_settings()
    return join_root(st.get("drive") or "", st.get("subdir") or "")


def sub_add(text: str) -> dict:
    info = identify_author(text)
    sec = info.get("sec_uid") or ""
    if not sec:
        raise dy.DouyinError("没认出作者，换个链接试试")
    with SUBS_LOCK:
        for s in SUBS["items"]:
            if s.get("sec") == sec:
                return {"ok": True, "exists": True, "item": s}
        item = {
            "sec": sec,
            "name": info.get("nickname") or "",
            "unique_id": info.get("unique_id") or "",
            "avatar": info.get("avatar") or "",
            "signature": info.get("signature") or "",
            "fans": int(info.get("follower_count") or 0),
            "works": int(info.get("aweme_count") or 0),
            "enabled": True,
            "auto_dl": True,          # 默认把新作品自动排进下载队列
            "created": int(time.time()),
            "last_check": 0,
            "new_count": 0,
            "auto_count": 0,
            "last_ids": [],           # 第一次检查只建基线，不把历史作品当新作品
        }
        SUBS["items"].insert(0, item)
        _subs_save()
    return {"ok": True, "item": item}


def sub_edit(sec: str, enabled=None, auto_dl=None, remove: bool = False) -> dict:
    with SUBS_LOCK:
        hit = next((s for s in SUBS["items"] if s.get("sec") == sec), None)
        if not hit:
            raise dy.DouyinError("没找到这条订阅")
        if remove:
            SUBS["items"].remove(hit)
        else:
            if enabled is not None:
                hit["enabled"] = bool(enabled)
            if auto_dl is not None:
                hit["auto_dl"] = bool(auto_dl)
        _subs_save()
    return {"ok": True}


def _sub_check_one(s: dict) -> None:
    d = fetch_works(s["sec"], 0)          # 只取第一页，够判断有没有更新
    items = d.get("items") or []
    ids = [str(it.get("id")) for it in items if it.get("id")]
    if not ids:
        raise dy.DouyinError("没取到作品（可能被限流）")

    # 判新作品只看发布时间（同 _radar_new_works：置顶会让老作品空降第一页）
    fresh_items = [it for it in items if it.get("id")]
    ids = [str(it.get("id")) for it in fresh_items]
    newest = max([int(it.get("create_time") or 0) for it in fresh_items] or [0])
    last_ct = int(s.get("last_ct") or 0)
    known = {str(i) for i in (s.get("last_ids") or [])}
    s["last_ct"] = newest
    if not known or not last_ct:
        s["last_ids"] = ids[:300]
        s["new_count"] = 0
    else:
        fresh = [str(it.get("id")) for it in fresh_items
                 if str(it.get("id")) not in known
                 and (it.get("top") or int(it.get("create_time") or 0) > last_ct)]
        s["new_count"] = len(fresh)
        s["last_ids"] = (fresh + [i for i in ids if i in known])[:300]
        if fresh and s.get("auto_dl", True):
            root = _download_root()
            if root and Path(root).is_dir():
                try:
                    job = start_batch_download(
                        [{"id": i, "sec": s["sec"], "author": s.get("name") or ""} for i in fresh[:50]],
                        root, auto=True, source="subs")
                    if job:
                        s["auto_count"] = int(s.get("auto_count") or 0) + len(fresh[:50])
                except Exception:  # noqa: BLE001  下载失败不影响计数
                    pass
    s["last_check"] = int(time.time())
    s["works"] = max(int(s.get("works") or 0), len(ids))


def subs_check() -> dict:
    """手动/定时检查所有启用的订阅。"""
    if SUBS.get("busy"):
        return {"ok": False, "busy": True}
    SUBS["busy"] = True
    errs = []
    try:
        for s in list(SUBS["items"]):
            if not s.get("enabled", True):
                continue
            try:
                _sub_check_one(s)
            except Exception as exc:  # noqa: BLE001
                errs.append(f"{s.get('name') or s.get('sec')}: {str(exc)[:40]}")
            time.sleep(0.5)
        SUBS["last_check"] = int(time.time())
        SUBS["err"] = "；".join(errs[:3])
        _subs_save()
    finally:
        SUBS["busy"] = False
    return subs_view()


def _subs_loop() -> None:
    """后台每小时瞄一眼，超过 2 小时没检查就跑一次（服务开着就自动追更）。"""
    while True:
        time.sleep(600)
        try:
            items = SUBS.get("items") or []
            if not items or SUBS.get("busy"):
                continue
            if not any(s.get("enabled", True) for s in items):
                continue
            if time.time() - int(SUBS.get("last_check") or 0) >= SUBS_INTERVAL:
                subs_check()
        except Exception:  # noqa: BLE001
            pass


# ---------------------------------------------------------------- 雷达（博主变动监控）
#
# 和「订阅」的分工：订阅只关心有没有新作品、要不要自动下载（1 个也下）；
# 雷达只报「值得看的大事」—— 改名、开播/下播、涨掉粉超过阈值、成批删作品、账号异常。
# 小幅涨跌粉是常态噪音，一律不记（见下面的 RADAR_FANS_MIN 等阈值）。

RADAR_FILE = BASE_DIR / "radar.json"
RADAR_LOCK = threading.Lock()
RADAR_INTERVAL = 6 * 3600        # 默认每 6 小时，可在页面上改（存 radar.json）
# 页面上的胶囊给 15 分钟 / 30 分钟 / 1 小时 / 2 小时，更长的（3/6/12/24 小时）仍算合法值，
# 老数据里存着 21600 之类不会被判成「不支持的间隔」。
RADAR_INTERVALS = (900, 1800, 3600, 7200, 10800, 21600, 43200, 86400)
RADAR_MAX_PER = 10               # 每位博主每轮最多下几个（页面可选 10/20/50）
RADAR_MAX_PERS = (10, 20, 50)
RADAR_MAX_EVENTS = 400           # 变更日志最多留这么多条
# 只记「值得看」的变化，否则 5 万粉的博主涨 1 个粉也占一行，日志全是噪音：
# 涨/掉粉要超过 max(1000 人, 1%) 才记；新作品要到 3 个才算「一波」（1~2 个交给「订阅」去下载）。
RADAR_FANS_MIN = 1000
RADAR_FANS_MIN_RATIO = 0.01
RADAR_WORKS_MIN = 3
RADAR_GONE_FAILS = 2             # 连续几次读不到主页才算「账号异常」，避免被偶发限流误伤
RADAR: dict = {"last_check": 0, "items": [], "events": [], "busy": False, "err": "",
               "interval": RADAR_INTERVAL, "max_per": RADAR_MAX_PER, "paused": False,
               "round": {}}


def _radar_load() -> None:
    try:
        d = json.loads(RADAR_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    if not isinstance(d, dict):
        return
    if isinstance(d.get("items"), list):
        RADAR["items"] = d["items"]
        # 老数据没有这几个字段，补上默认值：自动下载默认开、基线为空、计数从 0 起
        for it in RADAR["items"]:
            if "auto_dl" not in it:
                it["auto_dl"] = True
            if not isinstance(it.get("last_ids"), list):
                it["last_ids"] = []
            if "dl_count" not in it:
                it["dl_count"] = 0
    if isinstance(d.get("events"), list):
        RADAR["events"] = d["events"]
    iv = int(d.get("interval") or 0)
    if iv in RADAR_INTERVALS:
        RADAR["interval"] = iv
    mp = int(d.get("max_per") or 0)
    if mp in RADAR_MAX_PERS:
        RADAR["max_per"] = mp
    RADAR["paused"] = bool(d.get("paused"))
    RADAR["last_check"] = int(d.get("last_check") or 0)


def _radar_save() -> None:
    try:
        RADAR_FILE.write_text(json.dumps({
            "last_check": int(RADAR.get("last_check") or 0),
            "items": RADAR["items"],
            "events": RADAR["events"][:RADAR_MAX_EVENTS],
            "interval": int(RADAR.get("interval") or RADAR_INTERVAL),
            "max_per": int(RADAR.get("max_per") or RADAR_MAX_PER),
            "paused": bool(RADAR.get("paused")),
        }, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def _radar_snapshot(sec: str) -> dict:
    """取一次博主资料快照（粉丝数 / 作品数 / 昵称 / 是否在直播）。"""
    client = get_client()
    prof: dict = {}
    for attempt in range(2):
        try:
            prof = client.get_json(
                PROFILE_API,
                {"sec_user_id": sec, "publish_video_strategy_type": "2"},
                referer=f"{dy.DOMAIN}user/{sec}",
            )
            break
        except Exception as exc:  # noqa: BLE001
            if attempt == 0 and _is_risk_block(exc):
                time.sleep(1.5)
                continue
            raise
    user = prof.get("user") or {}
    if not user:
        raise dy.DouyinError("没取到博主资料（可能被限流或链接失效）")
    avatar = ((user.get("avatar_larger") or user.get("avatar_medium") or {}).get("url_list") or [""])[0]
    return {
        "name": (user.get("nickname") or "").strip(),
        "unique_id": user.get("unique_id") or user.get("short_id") or "",
        "avatar": avatar,
        "fans": int(user.get("follower_count") or 0),
        "works": int(user.get("aweme_count") or 0),
        "live": 1 if user.get("live_status") == 1 else 0,
        "room_id": str(user.get("room_id_str") or user.get("room_id") or ""),
    }


def _radar_snapshot_from_following(sec: str) -> dict | None:
    """用「我的关注」的缓存拼一份快照：从关注里批量加雷达时不用逐个请求主页。"""
    data = FOLLOW_ALL.get("data") or {}
    for u in data.get("users") or []:
        if u.get("sec_uid") != sec:
            continue
        return {
            "name": (u.get("nickname") or "").strip(),
            "unique_id": u.get("unique_id") or "",
            "avatar": u.get("avatar") or "",
            "fans": int(u.get("follower_count") or 0),
            "works": int(u.get("aweme_count") or 0),
            "live": 1 if int(u.get("live_status") or 0) == 1 else 0,
            "room_id": str(u.get("room_id") or ""),
        }
    return None


def _radar_event(item: dict, kind: str, text: str, delta: int = 0) -> dict:
    return {
        "ts": int(time.time()),
        "sec": item.get("sec") or "",
        "name": item.get("name") or "",
        "kind": kind,          # fans / works / name / live / gone
        "delta": int(delta),
        "text": text,
    }


def _radar_diff(item: dict, snap: dict) -> list:
    """拿新快照和上次比对，产出变更条目（第一次只建基线，不产生事件）。

    阈值过滤是这里的关键：粉丝涨跌要过 max(RADAR_FANS_MIN, 1%) 才记，
    新作品要攒到 RADAR_WORKS_MIN 个才算一波（零星的交给「订阅」下载，雷达别重复报）。
    """
    evs = []
    old = item.get("snap") or {}
    if not old:
        return evs
    of, nf = int(old.get("fans") or 0), int(snap.get("fans") or 0)
    ow, nw = int(old.get("works") or 0), int(snap.get("works") or 0)
    if nf != of and of:
        d = nf - of
        th = max(RADAR_FANS_MIN, int(of * RADAR_FANS_MIN_RATIO))
        if abs(d) >= th:
            a, b = _fmt_pair(of, nf)
            evs.append(_radar_event(item, "fans",
                                    f"粉丝 {'+' if d > 0 else '−'}{_fmt_num(abs(d))}（{a} → {b}）", d))
    if nw != ow and ow:
        d = nw - ow
        if d >= RADAR_WORKS_MIN:
            evs.append(_radar_event(item, "works", f"连着发了 {d} 个新作品（共 {_fmt_num(nw)}）", d))
        elif d < 0:
            evs.append(_radar_event(item, "works", f"少了 {abs(d)} 个作品（共 {_fmt_num(nw)}，可能删了或转私密）", d))
    if (old.get("name") or "") and snap.get("name") and old["name"] != snap["name"]:
        evs.append(_radar_event(item, "name", f"改名为「{snap['name']}」（原名 {old['name']}）"))
    if old.get("live") != snap.get("live"):
        if snap.get("live") == 1:
            evs.append(_radar_event(item, "live", "开播了"))
        else:
            evs.append(_radar_event(item, "live", "下播了"))
    return evs


def _fmt_pair(a: int, b: int) -> tuple[str, str]:
    """两个数分别格式化。取整后看起来一样（5.1万 → 5.1万）就退回精确数字，别让人看不出差多少。"""
    x, y = _fmt_num(a), _fmt_num(b)
    return (x, y) if x != y else (f"{a:,}", f"{b:,}")


def _fmt_num(n: int) -> str:
    n = int(n or 0)
    if n >= 100000000:
        return f"{n / 100000000:.1f}".rstrip("0").rstrip(".") + "亿"
    if n >= 10000:
        return f"{n / 10000:.1f}".rstrip("0").rstrip(".") + "万"
    return str(n)


def radar_view() -> dict:
    items = RADAR.get("items") or []
    last = int(RADAR.get("last_check") or 0)
    iv = int(RADAR.get("interval") or RADAR_INTERVAL)
    # last_ids 只是比对基线（几十个作品 ID），别往页面传，徒增体积
    thin = [{k: v for k, v in it.items() if k != "last_ids"} for it in items]
    return {
        "last_check": last,
        "next_check": (last + iv) if last else 0,
        "interval": iv,
        "intervals": list(RADAR_INTERVALS),
        "items": thin,
        "events": (RADAR.get("events") or [])[:120],
        "total": len(items),
        "enabled": sum(1 for s in items if s.get("enabled", True)),
        "auto_dl": sum(1 for s in items if s.get("auto_dl", True)),
        "max_per": int(RADAR.get("max_per") or RADAR_MAX_PER),
        "max_pers": list(RADAR_MAX_PERS),
        "paused": bool(RADAR.get("paused")),
        "round": RADAR.get("round") or {},
        "busy": bool(RADAR.get("busy")),
        "err": RADAR.get("err") or "",
    }


def radar_add(text: str = "", sec: str = "") -> dict:
    """加一条监控。传 sec 时跳过链接识别（「从关注里挑」就走这条路，省一次请求）。"""
    info: dict = {}
    if not sec:
        info = identify_author(text)
        sec = info.get("sec_uid") or ""
    if not sec:
        raise dy.DouyinError("没认出博主，换个主页链接试试")
    with RADAR_LOCK:
        for s in RADAR["items"]:
            if s.get("sec") == sec:
                return {"ok": True, "exists": True, "item": s}
    # 「从我的关注里挑」时关注列表里已经有昵称/粉丝数/作品数，直接用，省掉每个主播一次主页请求
    snap = _radar_snapshot_from_following(sec)
    if snap is None:
        snap = _radar_snapshot(sec)
    item = {
        "sec": sec,
        "name": snap["name"] or info.get("nickname") or "",
        "unique_id": snap["unique_id"] or info.get("unique_id") or "",
        "avatar": snap["avatar"] or info.get("avatar") or "",
        "enabled": True,
        "auto_dl": True,          # 默认：一有新作品就自动下载
        "created": int(time.time()),
        "last_check": int(time.time()),
        "snap": {k: snap[k] for k in ("name", "fans", "works", "live")},
        "changes": 0,
        "last_ids": [],           # 作品基线：第一次扫描只记基线，不把历史作品当新的
        "dl_count": 0,            # 累计自动下载成功多少个作品
    }
    with RADAR_LOCK:
        for s in RADAR["items"]:
            if s.get("sec") == sec:
                return {"ok": True, "exists": True, "item": s}
        RADAR["items"].insert(0, item)
        _radar_save()
    return {"ok": True, "item": item}


def radar_set_interval(seconds) -> dict:
    """设置自动扫描间隔（只接受预设值，避免被设成 0 导致疯狂轮询）。"""
    iv = int(seconds or 0)
    if iv not in RADAR_INTERVALS:
        raise dy.DouyinError("不支持的扫描间隔")
    RADAR["interval"] = iv
    _radar_save()
    return radar_view()


def radar_set_max(per) -> dict:
    """每位博主每轮最多下几个（只接受预设值，防止一口气把号刷爆）。"""
    n = int(per or 0)
    if n not in RADAR_MAX_PERS:
        raise dy.DouyinError("不支持的每位上限")
    RADAR["max_per"] = n
    _radar_save()
    return radar_view()


def radar_set_paused(on) -> dict:
    """关掉整块自动检查（手动「立即检查」不受影响）。"""
    RADAR["paused"] = bool(on)
    _radar_save()
    return radar_view()


def radar_edit(sec: str, enabled=None, remove: bool = False, auto_dl=None) -> dict:
    with RADAR_LOCK:
        hit = next((s for s in RADAR["items"] if s.get("sec") == sec), None)
        if not hit:
            raise dy.DouyinError("没找到这条监控")
        if remove:
            RADAR["items"].remove(hit)
            RADAR["events"] = [e for e in RADAR.get("events") or [] if e.get("sec") != sec]
        else:
            if enabled is not None:
                hit["enabled"] = bool(enabled)
            if auto_dl is not None:
                hit["auto_dl"] = bool(auto_dl)
        _radar_save()
    return {"ok": True}


def _radar_new_works(item: dict) -> list[dict]:
    """看第一页作品，挑出「上次扫描之后才发布」的。第一次调用只落基线，返回空。

    规则：
      - **新发布的**（发布时间晚于上一轮见到的最新发布时间）→ 下载；
      - **新出现在第一页的置顶作品** → 也下载（作者刚置顶的，往往是他想让人看的那条，
        用户明确表示这类照常下）；代价是置顶老作品会带着几个月前的发布时间进来；
      - 其余「ID 没见过但发布时间很旧」的（列表顺序抖动、合集重排）→ 跳过，
        否则同一批老内容会被反复当成新作品。
    """
    d = fetch_works(item["sec"], 0)
    items = d.get("items") or []
    if not items:
        return []
    ids = [str(it.get("id")) for it in items if it.get("id")]
    if not ids:
        return []
    known = {str(i) for i in (item.get("last_ids") or [])}
    newest = max(int(it.get("create_time") or 0) for it in items)
    last_ct = int(item.get("last_ct") or 0)
    item["last_ids"] = ids[:60]
    item["last_ct"] = newest
    if not known:
        return []                      # 首轮只建基线，别把历史作品全下一遍
    if not last_ct:
        return []                      # 老数据没有 last_ct：这一轮先补基线，不猜
    return [it for it in items
            if str(it.get("id")) not in known
            and (it.get("top") or int(it.get("create_time") or 0) > last_ct)]


def _radar_download(item: dict, fresh: list[dict]) -> None:
    """把新作品排进下载队列，并往日志写一条「下载」记录（跑完再更新成结果）。"""
    root = _download_root()
    if not root:
        return
    try:
        Path(root).mkdir(parents=True, exist_ok=True)
    except OSError:
        return
    cap = max(1, int(RADAR.get("max_per") or RADAR_MAX_PER))
    tasks = [{"id": str(it.get("id")), "sec": item["sec"], "author": item.get("name") or ""}
             for it in fresh[:cap]]
    try:
        job = start_batch_download(tasks, root, auto=True, source="radar")
    except Exception as exc:  # noqa: BLE001  已经在下载 / 没选中，都只记一笔，别中断整轮扫描
        RADAR["events"] = ([_radar_event(item, "download",
                                         f"发现 {len(tasks)} 个新作品，但没排进队列：{str(exc)[:40]}")
                            ] + (RADAR.get("events") or []))[:RADAR_MAX_EVENTS]
        return
    ev = _radar_event(item, "download",
                      f"发现 {len(tasks)} 个新作品，已自动下载（任务 {job.id[:6]}）", len(tasks))
    ev["job"] = job.id
    ev["pending"] = True
    RADAR["events"] = ([ev] + (RADAR.get("events") or []))[:RADAR_MAX_EVENTS]
    threading.Thread(target=_radar_watch_job, args=(item["sec"], ev, job), daemon=True).start()


def _radar_watch_job(sec: str, ev: dict, job) -> None:
    """等下载任务收尾，把这条日志从「已排进队列」改成真实结果。"""
    while job.status in ("listing", "running", "cooling"):
        time.sleep(3)
    ok = sum(1 for v in job.items.values() if v == "done")
    sk = sum(1 for v in job.items.values() if v == "skipped")
    bad = sum(1 for v in job.items.values() if v == "error")
    parts = [f"{ok} 个存好了"]
    if sk:
        parts.append(f"{sk} 个本来就有")
    if bad:
        parts.append(f"{bad} 个失败")
    with RADAR_LOCK:
        ev["text"] = "自动下载完成：" + "，".join(parts)
        ev["pending"] = False
        ev["ok"] = ok
        ev["fail"] = bad
        for it in RADAR.get("items") or []:
            if it.get("sec") == sec:
                it["dl_count"] = int(it.get("dl_count") or 0) + ok
        _radar_save()


def radar_check() -> dict:
    """扫一遍所有启用的监控，比对快照，写变更日志。"""
    if RADAR.get("busy"):
        return {"ok": False, "busy": True}
    RADAR["busy"] = True
    errs = []
    round_updated = round_saved = 0
    try:
        for item in list(RADAR["items"]):
            if not item.get("enabled", True):
                continue
            try:
                snap = _radar_snapshot(item["sec"])
                evs = _radar_diff(item, snap)
                if evs:
                    item["changes"] = int(item.get("changes") or 0) + len(evs)
                    RADAR["events"] = (evs + (RADAR.get("events") or []))[:RADAR_MAX_EVENTS]
                item["snap"] = {k: snap[k] for k in ("name", "fans", "works", "live")}
                item["name"] = snap["name"] or item.get("name") or ""
                item["unique_id"] = snap["unique_id"] or item.get("unique_id") or ""
                item["avatar"] = snap["avatar"] or item.get("avatar") or ""
                item["live"] = snap["live"]
                item["room_id"] = snap["room_id"]
                item["last_check"] = int(time.time())
                item["fails"] = 0
                # 之前报过「账号异常」，这次又能读到了 → 补一条恢复，别让人以为它还挂着
                if item.pop("gone", False):
                    RADAR["events"] = ([_radar_event(item, "back", "恢复正常，主页又能读到了")]
                                       + (RADAR.get("events") or []))[:RADAR_MAX_EVENTS]
                # 新作品：这是雷达真正干活的地方 —— 发现就排进下载队列。
                # 取作品失败不该让这一位整条算「异常」，单独记进 err 就行。
                try:
                    fresh = _radar_new_works(item)
                except Exception as exc:  # noqa: BLE001
                    errs.append(f"{item.get('name') or item.get('sec')}: 取作品失败 {str(exc)[:30]}")
                    fresh = []
                item["last_new"] = len(fresh)
                if fresh:
                    round_updated += 1
                if fresh and item.get("auto_dl", True):
                    round_saved += len(fresh)
                    _radar_download(item, fresh)
            except Exception as exc:  # noqa: BLE001
                errs.append(f"{item.get('name') or item.get('sec')}: {str(exc)[:40]}")
                # 限流常常只是偶发一次，连续 RADAR_GONE_FAILS 次都读不到才当「异常」记一笔，
                # 免得好端端的博主隔三差五被报「注销」。
                item["fails"] = int(item.get("fails") or 0) + 1
                if item["fails"] >= RADAR_GONE_FAILS and not item.get("gone"):
                    item["gone"] = True
                    item["changes"] = int(item.get("changes") or 0) + 1
                    RADAR["events"] = (
                        [_radar_event(item, "gone",
                                      f"账号异常：连续 {item['fails']} 次读不到主页（可能注销、转私密或被限流）")]
                        + (RADAR.get("events") or []))[:RADAR_MAX_EVENTS]
            time.sleep(0.4)
        RADAR["last_check"] = int(time.time())
        RADAR["err"] = "；".join(errs[:3])
        RADAR["round"] = {"ts": int(time.time()), "updated": round_updated,
                          "saved": round_saved, "items": len(RADAR["items"])}
        _radar_save()
    finally:
        RADAR["busy"] = False
    return radar_view()


def _radar_loop() -> None:
    """后台每 10 分钟看一眼，超过 6 小时没扫就跑一次。"""
    while True:
        time.sleep(600)
        try:
            items = RADAR.get("items") or []
            if RADAR.get("paused"):
                continue
            if not items or RADAR.get("busy"):
                continue
            if not any(s.get("enabled", True) for s in items):
                continue
            iv = int(RADAR.get("interval") or RADAR_INTERVAL)
            if time.time() - int(RADAR.get("last_check") or 0) >= iv:
                radar_check()
        except Exception:  # noqa: BLE001
            pass


def radar_recent(limit: int = 6) -> dict:
    """最近自动保存的作品（跨所有监控作者，按落盘时间倒序）。

    页面右上那栏「最近自动保存」用它：每行一张封面 + 文案 + 作者 · 时间。
    只认能在浏览器里直接放的格式，.flv 之类跳过。
    """
    root = _download_root()
    if not root:
        return {"items": [], "total": 0}
    out = []
    for it in RADAR.get("items") or []:
        adir = resolve_author_dir(root, it.get("name") or "")
        if not adir.is_dir():
            continue
        entries = []
        try:
            with os.scandir(adir) as dh:
                for e in dh:
                    if e.name.startswith("."):
                        continue
                    try:
                        if e.is_file(follow_symlinks=False):
                            if os.path.splitext(e.name)[1].lower() not in MEDIA_PLAY_EXTS:
                                continue
                            if e.name.lower().endswith("_live.mp4"):
                                continue      # 实况动图属于图集，不当作一个视频作品
                            entries.append((e.stat().st_mtime, e.path, "video", 1,
                                            os.path.splitext(e.name)[0]))
                            continue
                        if not e.is_dir(follow_symlinks=False):
                            continue
                        vids, imgs = [], []
                        with os.scandir(e.path) as dh2:
                            for q in dh2:
                                qext = os.path.splitext(q.name)[1].lower()
                                low = q.name.lower()
                                if qext in MEDIA_PLAY_EXTS:
                                    if low.endswith("_live.mp4"):
                                        continue
                                    vids.append(q.path)
                                elif qext in IMG_PLAY_EXTS and not low.endswith(("_cover.jpg", "_封面.jpg")):
                                    imgs.append(q.path)
                        if vids:
                            entries.append((e.stat().st_mtime, vids[0], "video", len(vids), e.name))
                        elif imgs:
                            entries.append((e.stat().st_mtime, imgs[0], "images", len(imgs), e.name))
                    except OSError:
                        continue
        except OSError:
            continue
        entries.sort(key=lambda x: x[0], reverse=True)
        for mtime, path, kind, cnt, name in entries[:2]:
            out.append({
                "sec": it.get("sec") or "",
                "author": it.get("name") or "",
                "name": name,
                "kind": kind,
                "path": path,
                "count": cnt,
                "mtime": mtime,
            })
    out.sort(key=lambda x: x["mtime"], reverse=True)
    return {"items": out[:limit], "total": len(out)}


# 能在页面里直接播/看的扩展名（.flv 浏览器放不了，故意不列）
MEDIA_PLAY_EXTS = {".mp4", ".mov", ".m4v", ".webm"}
IMG_PLAY_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".gif"}


def radar_files(sec: str, limit: int = 80) -> dict:
    """列某个雷达博主「已经下载好」的作品，给页面在线播放/翻图用。

    两种落法都要认：视频平铺（<作者>/文案_时间.mp4），
    以及批量下载的一作品一文件夹（<作者>/文案_时间/{视频 或 01.jpeg…}）。
    """
    item = next((s for s in RADAR.get("items") or [] if s.get("sec") == sec), None)
    if not item:
        raise dy.DouyinError("没找到这条监控")
    name = item.get("name") or ""
    root = _download_root()
    if not root:
        return {"exists": False, "items": [], "root": "", "name": name}
    adir = resolve_author_dir(root, name)
    if not adir.is_dir():
        return {"exists": False, "items": [], "root": str(adir), "name": name}

    def one(p: str) -> dict:
        try:
            st = os.stat(p)
        except OSError:
            return {}
        return {"path": p, "size": st.st_size, "mtime": st.st_mtime}

    entries = []
    try:
        with os.scandir(adir) as it:
            for e in it:
                if e.name.startswith("."):
                    continue
                try:
                    if e.is_file(follow_symlinks=False):
                        ext = os.path.splitext(e.name)[1].lower()
                        if ext not in MEDIA_PLAY_EXTS:
                            continue
                        if e.name.lower().endswith("_live.mp4"):
                            continue        # 实况动图是图集的附属文件，不单独列
                        f = one(e.path)
                        if not f:
                            continue
                        entries.append({"name": os.path.splitext(e.name)[0], "kind": "video",
                                        "path": f["path"], "files": [f["path"]], "count": 1,
                                        "size": f["size"], "mtime": f["mtime"]})
                        continue
                    if not e.is_dir(follow_symlinks=False):
                        continue
                    # 作品文件夹：里面可能是 1 个视频，也可能是十几张图
                    vids, imgs, lives, size = [], [], {}, 0
                    with os.scandir(e.path) as it2:
                        for q in it2:
                            qext = os.path.splitext(q.name)[1].lower()
                            low = q.name.lower()
                            if qext in MEDIA_PLAY_EXTS:
                                if low.endswith("_live.mp4"):
                                    # 实况图的动态轨，是附属文件：不能算成「一个视频作品」，
                                    # 否则含实况的图集会整组变成视频、静帧全被藏起来。
                                    lives[os.path.splitext(q.name)[0][:-5] or ""] = q.path
                                else:
                                    vids.append(q.path)
                            elif qext in IMG_PLAY_EXTS and not low.endswith(("_cover.jpg", "_封面.jpg")):
                                imgs.append(q.path)
                            else:
                                continue
                            try:
                                size += q.stat().st_size
                            except OSError:
                                pass
                    # os.scandir 的顺序是文件系统给的，图集要按 01/02/10 排序，
                    # 否则翻页顺序会乱跳（实测过 10.jpeg 排在最前面）
                    vids.sort()
                    imgs.sort()
                    if vids:
                        entries.append({"name": e.name, "kind": "video", "path": vids[0],
                                        "files": vids, "count": len(vids), "size": size,
                                        "mtime": e.stat().st_mtime, "lives": lives})
                    elif imgs:
                        entries.append({"name": e.name, "kind": "images", "path": imgs[0],
                                        "files": imgs, "count": len(imgs), "size": size,
                                        "mtime": e.stat().st_mtime,
                                        # 图片文件名（不含扩展名）→ 动态轨路径，
                                        # 前端据此在查看器里播「实况」
                                        "lives": lives})
                except OSError:
                    continue
    except OSError:
        return {"exists": True, "items": [], "root": str(adir), "name": name}
    entries.sort(key=lambda x: x["mtime"], reverse=True)
    return {"exists": True, "items": entries[:limit], "total": len(entries),
            "root": str(adir), "name": name,
            "dl_count": int(item.get("dl_count") or 0)}


# ---------------------------------------------------------------- 博客（勾选博主的作品自动转文字）
# 用户在「博客」页勾选关注的博主 → 后台按间隔查新作品 → 新作品下载 → 本地识别文字
# → 按 Typora 里的 md 样式写到 桌面/others/Typora/douyin/<标题>.md
BLOG_FILE = BASE_DIR / "blog_watch.json"
BLOG_LOCK = threading.RLock()
BLOG_INTERVAL = 1800
BLOG_DIR_DEFAULT = Path.home() / "Desktop" / "others" / "Typora" / "douyin"
BLOG_MODES = {"smart", "balanced", "accurate"}
BLOG = {"items": [], "interval": BLOG_INTERVAL, "last_check": 0, "enabled": True, "mode": "smart",
        "md_dir": str(BLOG_DIR_DEFAULT), "err": ""}
BLOG_SCANS = queue.Queue()
BLOG_TASKS = queue.Queue()
BLOG_ACTIVE = {"pending", "downloading", "transcribing"}


def _blog_write(path: Path, text: str) -> None:
    stream = tempfile.NamedTemporaryFile(dir=path.parent, mode="w", encoding="utf-8", delete=False)
    temp = Path(stream.name)
    try:
        with stream:
            stream.write(text)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _blog_save() -> None:
    with BLOG_LOCK:
        if BLOG.get("load_error"):
            raise dy.DouyinError(BLOG["err"])
        data = {key: BLOG[key] for key in ("items", "interval", "last_check", "md_dir", "enabled", "mode")}
        data["version"] = 2
        try:
            _blog_write(BLOG_FILE, json.dumps(data, ensure_ascii=False, indent=2))
            BLOG["err"] = ""
        except OSError as exc:
            BLOG["err"] = f"无法保存博客进度，请检查磁盘空间和写入权限。{exc}"


def _blog_load() -> None:
    if not BLOG_FILE.is_file():
        return
    data = json.loads(BLOG_FILE.read_text(encoding="utf-8"))
    BLOG.update(items=data.get("items") or [], interval=int(data.get("interval") or BLOG_INTERVAL),
                mode=data.get("mode") if data.get("mode") in BLOG_MODES else "smart",
                last_check=data.get("last_check") or 0, enabled=data.get("enabled", True),
                md_dir=data.get("md_dir") or str(BLOG_DIR_DEFAULT))
    legacy = data.get("version", 1) < 2
    for item in BLOG["items"]:
        item["uid"] = str(item.get("uid") or item["sec"])
        item.setdefault("enabled", True)
        item["running"] = False
        item["backfilling"] = False
        if legacy:
            item["last_error"] = ""
        for work in item.setdefault("works", []):
            work["id"] = str(work["id"])
            work.setdefault("status", "done" if work.get("md") else "pending")
            if work.get("status") in BLOG_ACTIVE:
                if legacy:
                    work.update(status="error", err="上次提取中断，请重试。", pct=0)
                else:
                    work.update(status="pending", pct=0)
                    BLOG_TASKS.put((item, work))
        if "scan_limit" in item and not item.get("removed"):
            _blog_schedule(item, item["scan_limit"])


def blog_view() -> dict:
    with BLOG_LOCK:
        if BLOG.get("load_error"):
            raise dy.DouyinError(BLOG["err"])
        items = []
        for item in BLOG["items"]:
            works = [dict(work) for work in item.get("works", [])]
            info = {key: value for key, value in item.items() if key not in ("works", "last_ids", "deleted")}
            info.update(works=works, baseline=bool(item.get("last_check")),
                        done=sum(bool(work.get("md")) for work in works),
                        enabled=item.get("enabled", True))
            items.append(info)
        return {"items": items, "interval": BLOG["interval"], "last_check": BLOG["last_check"],
                "busy": any(item.get("running") for item in items), "enabled": BLOG["enabled"],
                "err": BLOG["err"], "md_dir": BLOG["md_dir"], "mode": BLOG["mode"]}


def blog_mode(mode: str) -> dict:
    if mode not in BLOG_MODES:
        raise dy.DouyinError("请选择有效的识别模式。")
    with BLOG_LOCK:
        BLOG["mode"] = mode
        _blog_save()
        return {"ok": True, "view": blog_view()}


def blog_dir() -> Path:
    d = Path(BLOG.get("md_dir") or BLOG_DIR_DEFAULT)
    d.mkdir(parents=True, exist_ok=True)
    return d


def _blog_sec_of(uid_or_sec: str) -> dict:
    """按 uid 或 sec 在关注缓存里找博主（拿 sec_uid / 昵称）。"""
    key = (uid_or_sec or "").strip()
    d = _following_all_cached()
    for u in (d.get("users") or []):
        if key and (str(u.get("uid")) == key or str(u.get("sec_uid")) == key
                    or str(u.get("unique_id")) == key):
            return u
    return {}


def _following_all_cached() -> dict:
    """读关注列表缓存（只读，不触发扫描）。数据在内存 FOLLOW_ALL["data"]。"""
    try:
        d = FOLLOW_ALL.get("data")
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _blog_author(target: str) -> dict | None:
    return next((item for item in BLOG["items"]
                 if target and target in (item["uid"], item["sec"])), None)


def _blog_identity(target: str) -> dict:
    item = _blog_author(target)
    if item:
        return item
    user = _blog_sec_of(target)
    if not user.get("sec_uid"):
        raise dy.DouyinError("找不到该博主，请先在「关注」页同步关注列表。")
    return {"uid": str(user.get("uid") or user["sec_uid"]), "sec": user["sec_uid"],
            "name": user.get("nickname") or "", "avatar": user.get("avatar") or "",
            "last_ids": [], "last_ct": 0, "last_check": 0, "enabled": True, "works": [], "deleted": []}


def _blog_title(row: dict) -> str:
    title = row.get("desc_full") or row.get("title") or row.get("desc") or ""
    return title.strip() or f"作品_{row['id']}"


def _blog_page(sec: str, cursor: int) -> tuple[list, int]:
    page = fetch_works(sec, cursor)
    rows = [dict(row, blog_cursor=cursor) for row in page.get("items", []) if row.get("id")]
    next_cursor = int(page.get("next_cursor") or 0) if page.get("has_more") else 0
    if page.get("has_more") and (not rows or next_cursor <= 0 or next_cursor == cursor):
        raise dy.DouyinError("作品列表翻页中断，请稍后重试。")
    if rows:
        with BLOG_LOCK:
            cache = WORKS_CACHE.get(sec) or {}
            previous = cache.get("items") or []
            fetched = {str(row["id"]): row for row in rows}
            if cursor:
                merged = {str(row["id"]): row for row in previous}
                merged.update(fetched)
                combined = list(merged.values())
            else:
                combined = rows + [row for row in previous if str(row["id"]) not in fetched]
            complete = bool(cache and not cache.get("partial")) or (not cursor and not next_cursor)
            WORKS_CACHE[sec] = {"items": combined, "v": WORKS_VER, "ts": time.time(), "partial": not complete}
    return rows, next_cursor


def blog_candidates(target: str, cursor: int = 0) -> dict:
    with BLOG_LOCK:
        item = _blog_identity(target)
    rows, next_cursor = _blog_page(item["sec"], cursor)
    with BLOG_LOCK:
        known = {work["id"]: work["status"] for work in item["works"]}
        videos = [{"id": str(row["id"]), "title": _blog_title(row), "cover": row.get("cover") or "",
                   "create_time": row.get("create_time") or 0, "duration_ms": row.get("duration_ms") or 0,
                   "status": known.get(str(row["id"]), "")}
                  for row in rows if (row.get("kind") or "video") == "video"]
    return {"items": videos, "next_cursor": str(next_cursor) if next_cursor else ""}


def _blog_queue(item: dict, rows: list, selected: bool = False) -> int:
    known = {work["id"] for work in item["works"]}
    deleted = set(item.get("deleted", []))
    added = 0
    for row in rows:
        wid = str(row["id"])
        if wid in known or (wid in deleted and not selected) or (row.get("kind") or "video") != "video":
            continue
        known.add(wid)
        deleted.discard(wid)
        work = {"id": wid, "title": _blog_title(row), "status": "pending", "md": "",
                "cursor": row.get("blog_cursor", 0),
                "create_time": row.get("create_time") or 0, "err": "", "pct": 0, "ts": time.time()}
        item["works"].append(work)
        BLOG_TASKS.put((item, work))
        added += 1
    item["deleted"] = sorted(deleted)
    return added


def _blog_schedule(item: dict, limit: int | None) -> None:
    if limit is None:
        item["running"] = True
    else:
        item.update(backfilling=True, scan_limit=limit, scan_error="", backfill_total=0)
    BLOG_SCANS.put((item, limit))


def _blog_baseline(item: dict, rows: list) -> None:
    item["last_ids"] = [str(row["id"]) for row in rows[:80]]
    newest = max((int(row.get("create_time") or 0) for row in rows), default=0)
    item["last_ct"] = max(newest, int(item.get("last_ct") or 0)) or int(time.time())
    item["last_check"] = time.time()


def blog_add(target: str, ids: list | None = None, limit: int = 0, *, existing: bool = False) -> dict:
    with BLOG_LOCK:
        if BLOG.get("load_error"):
            raise dy.DouyinError(BLOG["err"])
        item = _blog_author(target)
        if existing and (not item or item.get("removed")):
            raise dy.DouyinError("未找到已添加的博主。")
        if not existing and item and not item.get("removed"):
            return {"ok": True, "already": True, "view": blog_view()}
        if not item:
            item = _blog_identity(target)
        if item.get("backfilling") and ids is None:
            raise dy.DouyinError("正在读取该博主的作品，请稍后再试。")
        if ids is not None:
            if not isinstance(ids, list) or not ids:
                raise dy.DouyinError("请至少选择一条视频。")
            rows = WORKS_CACHE.get(item["sec"], {}).get("items", [])
            by_id = {str(row["id"]): row for row in rows if (row.get("kind") or "video") == "video"}
            if any(str(wid) not in by_id for wid in ids):
                raise dy.DouyinError("作品列表已变化，请重新选择视频。")
            if not existing:
                _blog_baseline(item, rows)
            queued = _blog_queue(item, [by_id[str(wid)] for wid in ids], selected=True)
            save_works_cache(item["sec"])
        else:
            queued = 0
            _blog_schedule(item, max(0, limit))
        if not existing:
            item.update(removed=False, enabled=True)
            if not _blog_author(target):
                BLOG["items"].append(item)
        _blog_save()
        return {"ok": True, "queued": queued, "view": blog_view()}


def blog_backfill_all(target: str = "", limit: int = 0) -> dict:
    with BLOG_LOCK:
        if target:
            return blog_add(target, limit=limit, existing=True)
        for item in BLOG["items"]:
            if not item.get("removed") and not item.get("backfilling"):
                _blog_schedule(item, max(0, limit))
        _blog_save()
        return {"ok": True, "view": blog_view()}


def blog_remove(target: str) -> dict:
    with BLOG_LOCK:
        item = _blog_author(target)
        if not item:
            raise dy.DouyinError("找不到这位博主。")
        item.update(removed=True, enabled=False, last_error="", scan_error="")
        item.pop("scan_limit", None)
        item["works"] = [work for work in item["works"] if work["status"] != "pending" or work.get("md")]
        for work in item["works"]:
            if work["status"] == "pending":
                work.update(status="done", pct=100)
        _blog_save()
        return {"ok": True, "view": blog_view()}


def blog_toggle(target: str, enabled: bool) -> dict:
    if not isinstance(enabled, bool):
        raise dy.DouyinError("请指定监控开关状态。")
    with BLOG_LOCK:
        item = _blog_author(target) if target else BLOG
        if not item or item.get("removed"):
            raise dy.DouyinError("找不到这位博主。")
        item["enabled"] = enabled
        if enabled:
            BLOG["last_check"] = 0
        _blog_save()
        return {"ok": True, "view": blog_view()}


def _blog_safe_name(name: str) -> str:
    cleaned = re.sub(r'[\\/:*?"<>|\x00-\x1f]+', " ", name)
    cleaned = " ".join(cleaned.split()).strip(". ")
    return cleaned.encode("utf-8")[:215].decode("utf-8", "ignore").rstrip(". ")


def _blog_new_md(folder: Path, title: str, text: str) -> Path:
    folder.mkdir(parents=True, exist_ok=True)
    base = _blog_safe_name(title) or "未命名作品"
    path = folder / (base + ".md")
    number = 1
    while True:
        try:
            path.touch(exist_ok=False)
            break
        except FileExistsError:
            number += 1
            path = folder / f"{base} ({number}).md"
    try:
        _blog_write(path, text)
    except OSError:
        path.unlink(missing_ok=True)
        raise
    return path


def _blog_find(uid: str, wid: str) -> tuple[dict, dict]:
    item = _blog_author(uid)
    work = next((row for row in (item or {}).get("works", []) if row["id"] == wid), None)
    if not work:
        raise dy.DouyinError("找不到这条作品，请刷新列表。")
    return item, work


def _blog_path(work: dict, *, required: bool = True) -> Path:
    path = Path(work.get("md") or "")
    if not work.get("md"):
        raise dy.DouyinError("这条作品还没有文案。")
    if path.is_symlink() or path.suffix.lower() != ".md" or path.parent.resolve() != blog_dir().resolve():
        raise dy.DouyinError("文件不在博客保存目录内。")
    if required and not path.is_file():
        raise dy.DouyinError("本地文案已移动或删除，可以重新提取。")
    return path


def _blog_shared(work: dict) -> bool:
    return any(other is not work and other.get("md") == work["md"]
               for item in BLOG["items"] for other in item.get("works", []))


def blog_work_delete(uid: str, wid: str) -> dict:
    with BLOG_LOCK:
        item, work = _blog_find(uid, wid)
        if work["status"] in BLOG_ACTIVE:
            raise dy.DouyinError("正在提取，请在完成后删除。")
        if work.get("md") and not _blog_shared(work):
            _blog_path(work, required=False).unlink(missing_ok=True)
        item["works"].remove(work)
        item.setdefault("deleted", []).append(wid)
        _blog_save()
        return {"ok": True, "view": blog_view()}


def blog_work_retry(uid: str, wid: str) -> dict:
    with BLOG_LOCK:
        item, work = _blog_find(uid, wid)
        if work["status"] in BLOG_ACTIVE:
            raise dy.DouyinError("该视频已在提取队列中。")
        if wid.startswith("old-"):
            raise dy.DouyinError("旧文案缺少视频编号，请从博主作品中重新选择。")
        work.update(status="pending", err="", pct=0, ts=time.time())
        BLOG_TASKS.put((item, work))
        _blog_save()
        return {"ok": True, "view": blog_view()}


def blog_work_edit(uid: str, wid: str, text: str, revision: str = "") -> dict:
    with BLOG_LOCK:
        _, work = _blog_find(uid, wid)
        if work["status"] in BLOG_ACTIVE:
            raise dy.DouyinError("正在重新提取，请稍后再编辑。")
        path = _blog_path(work)
        if revision and revision != str(path.stat().st_mtime_ns):
            raise dy.DouyinError("文件已在别处修改，请先复制你的修改，再重新打开文案。")
        if _blog_shared(work):
            work["md"] = str(_blog_new_md(blog_dir(), work["title"], text))
        else:
            _blog_write(path, text)
        work["ts"] = time.time()
        _blog_save()
        return {"ok": True, "view": blog_view()}


def blog_work_read(uid: str, wid: str) -> dict:
    with BLOG_LOCK:
        _, work = _blog_find(uid, wid)
        path = _blog_path(work)
        return {"ok": True, "text": path.read_text(encoding="utf-8"), "md": str(path),
                "revision": str(path.stat().st_mtime_ns)}


def blog_work_export(uid: str, wid: str) -> dict:
    doc = blog_work_read(uid, wid)
    path = _blog_new_md(Path.home() / "Downloads", Path(doc["md"]).stem, doc["text"])
    return {"ok": True, "path": str(path)}


def blog_work_open(uid: str, wid: str) -> dict:
    with BLOG_LOCK:
        _, work = _blog_find(uid, wid)
        path = str(_blog_path(work))
    if os.name == "nt":
        os.startfile(path)
    else:
        opener = "open" if sys.platform == "darwin" else "xdg-open"
        result = subprocess.run([opener, path], capture_output=True, timeout=15)
        if result.returncode:
            raise dy.DouyinError("无法打开文案，请先设置 Markdown 文件的默认应用。")
    return {"ok": True, "path": path}


def _blog_video(item: dict, work: dict) -> Path:
    wid = work["id"]
    root = _download_root() or str(Path.home() / "Downloads" / "douyin")
    waited = time.monotonic()
    while wid in busy_work_ids():
        if time.monotonic() - waited > 300:
            raise dy.DouyinError("其他任务仍在下载这条视频，完成后请重试。")
        time.sleep(1)
    relative = load_saved_index(root).get(wid)
    if relative:
        local = Path(root) / relative
        if local.suffix.lower() in (".mp4", ".mov", ".m4v") and local.is_file() and local.stat().st_size:
            return local
    cached = WORKS_CACHE.get(item["sec"], {}).get("items", [])
    if work.get("cursor") and not any(row.get("id") == wid for row in cached):
        _blog_page(item["sec"], work["cursor"])
    job = start_batch_download([{"id": wid, "sec": item["sec"], "author": item["name"]}],
                               root, auto=True, source="blog")
    while job.status in ("listing", "running", "cooling"):
        if getattr(job, "worker", None):
            job.worker.join(timeout=1)
            if not job.worker.is_alive() and job.status in ("listing", "running", "cooling"):
                job.status = "done_with_errors"
                job.errors.append("下载任务中断，请重试。")
        else:
            time.sleep(1)
    for name in job.saved_files:
        video = Path(name)
        if video.suffix.lower() in (".mp4", ".mov", ".m4v") and video.is_file() and video.stat().st_size:
            return video
    raise dy.DouyinError(job.errors[-1] if job.errors else "没有找到下载好的视频，请重试。")


def _blog_make_md(item: dict, work: dict) -> None:
    video = _blog_video(item, work)
    with BLOG_LOCK:
        work.update(status="transcribing", pct=0)
        mode = BLOG["mode"]
        _blog_save()

    def progress(event: dict) -> None:
        if event.get("type") == "progress" and event.get("pct") is not None:
            with BLOG_LOCK:
                work["pct"] = round(float(event["pct"]), 1)

    result = transcription.transcribe(video, model="large-v3-turbo", language="auto", mode=mode,
                                      request_id="blog-" + work["id"], on_event=progress)
    content = _transcript_article(work["title"], result)["markdown"]
    with BLOG_LOCK:
        if work.get("md") and not _blog_shared(work):
            path = _blog_path(work, required=False)
            _blog_write(path, content)
        else:
            path = _blog_new_md(blog_dir(), work["title"], content)
        work.update(status="done", md=str(path), err="", pct=100, ts=time.time(),
                    model=result.get("model"), elapsed=result.get("elapsed"), duration=result.get("duration"))
        _blog_save()


def _blog_worker() -> None:
    while True:
        item, work = BLOG_TASKS.get()
        try:
            with BLOG_LOCK:
                if work["status"] != "pending" or not any(row is work for row in item["works"]):
                    continue
                work.update(status="downloading", ts=time.time())
                _blog_save()
            _blog_make_md(item, work)
        except Exception as exc:
            with BLOG_LOCK:
                work.update(status="error", err=(str(exc) or type(exc).__name__)[:240], ts=time.time())
                _blog_save()
        finally:
            BLOG_TASKS.task_done()


def _transcript_article(title: str, result: dict) -> dict:
    segments = result.get("segments") or []
    text = (result.get("text") or "").strip()
    pieces = " ".join(segment.get("text") or "" for segment in segments).strip()
    if not text and not pieces:
        raise dy.DouyinError("没有识别出清晰的语音，请检查视频后重试。")
    if len("".join(pieces.split())) > len("".join(text.split())):
        text = pieces
    return transcript_article.format_article(title, text, segments)


def blog_work_layout(uid: str, wid: str, revision: str, apply: bool = False) -> dict:
    doc = blog_work_read(uid, wid)
    if doc["revision"] != revision:
        raise dy.DouyinError("原稿已在别处修改，请重新打开文案。")
    formatted = transcript_article.reformat_legacy(doc["text"])
    if not formatted:
        raise dy.DouyinError("没有找到旧版转写正文。")
    if not apply:
        return {"ok": True, "text": formatted}
    with BLOG_LOCK:
        _, work = _blog_find(uid, wid)
        if work["status"] in BLOG_ACTIVE or blog_work_read(uid, wid)["revision"] != revision:
            raise dy.DouyinError("原稿已更新或正在提取，请稍后重新打开文案。")
        backup = _blog_new_md(blog_dir(), "原稿 - " + Path(doc["md"]).stem, doc["text"])
        result = blog_work_edit(uid, wid, formatted, revision)
        return {**result, "backup": str(backup)}


def blog_relayout(uid: str = "") -> dict:
    done = 0
    for item in BLOG["items"]:
        if uid and uid not in (item["uid"], item.get("sec"), item.get("name")):
            continue
        for work in item["works"]:
            if not work.get("md") or work["status"] in BLOG_ACTIVE:
                continue
            try:
                doc = blog_work_read(item["uid"], work["id"])
                body = doc["text"].partition("## 纯文本")[2]
                if body and not re.search(r"^#{2,3} ", body, re.MULTILINE):
                    blog_work_layout(item["uid"], work["id"], doc["revision"], apply=True)
                    done += 1
            except (OSError, dy.DouyinError):
                continue
    return {"ok": True, "done": done, "view": blog_view()}


def blog_fix_titles(uid: str = "") -> dict:
    fixed = total = 0
    for item in BLOG["items"]:
        if uid and uid not in (item["uid"], item.get("sec"), item.get("name")):
            continue
        try:
            page = fetch_works(item["sec"], 0)
        except Exception:
            continue
        titles = {str(row.get("id")): row.get("desc_full") for row in page.get("items", [])}
        for work in item["works"]:
            title = titles.get(work["id"])
            if not title or not work.get("md") or work["status"] in BLOG_ACTIVE:
                continue
            total += 1
            with BLOG_LOCK:
                try:
                    path = _blog_path(work)
                    original = path.read_text(encoding="utf-8")
                    if not original.startswith("# "):
                        continue
                    body = original.partition("\n")[2]
                    header = transcript_article.header(title).splitlines()[0]
                    content = header + "\n" + body
                    if path.stem == _blog_safe_name(title) and not _blog_shared(work):
                        _blog_write(path, content)
                    else:
                        replacement = _blog_new_md(blog_dir(), title, content)
                        if not _blog_shared(work):
                            path.unlink(missing_ok=True)
                        work["md"] = str(replacement)
                    work["title"] = title
                    fixed += 1
                    _blog_save()
                except (OSError, dy.DouyinError):
                    continue
    return {"ok": True, "fixed": fixed, "total": total, "view": blog_view()}


def _blog_monitoring(item: dict) -> bool:
    return BLOG["enabled"] and item.get("enabled", True) and not item.get("removed")


def blog_check(force: bool = False) -> dict:
    with BLOG_LOCK:
        if BLOG["enabled"] and (force or time.time() - BLOG["last_check"] >= BLOG["interval"]):
            for item in BLOG["items"]:
                if _blog_monitoring(item) and not item.get("running") and not item.get("backfilling"):
                    _blog_schedule(item, None)
            BLOG["last_check"] = time.time()
            _blog_save()
        return blog_view()


def _blog_scan(item: dict, limit: int | None) -> None:
    checking = limit is None
    known = set(item.get("last_ids", []))
    previous = int(item.get("last_ct") or 0)
    visited = set()
    cursor = 0
    first = []
    added = 0
    video_ids = set()
    while True:
        with BLOG_LOCK:
            if item.get("removed") or (checking and not _blog_monitoring(item)):
                return
        if cursor in visited:
            raise dy.DouyinError("作品列表重复返回同一页，请稍后重试。")
        visited.add(cursor)
        rows, next_cursor = _blog_page(item["sec"], cursor)
        with BLOG_LOCK:
            if item.get("removed") or (checking and not _blog_monitoring(item)):
                return
            if not cursor:
                first = rows
            if not rows and (cursor or known):
                raise dy.DouyinError("暂时读不到作品，请检查抖音登录状态后重试。")
            if checking:
                fresh = []
                reached_history = not previous and not known
                for row in rows:
                    posted = int(row.get("create_time") or 0)
                    seen = str(row["id"]) in known
                    if not row.get("top") and (seen or (posted and posted < previous)):
                        reached_history = True
                    if not seen and ((posted and previous and posted >= previous)
                                     or (not (posted and previous) and known and not reached_history and not row.get("top"))):
                        fresh.append(row)
                added += _blog_queue(item, fresh)
                if reached_history:
                    next_cursor = 0
            else:
                videos = []
                for row in rows:
                    if (row.get("kind") or "video") != "video" or row["id"] in video_ids:
                        continue
                    video_ids.add(row["id"])
                    videos.append(row)
                    if limit and len(video_ids) >= limit:
                        break
                added += _blog_queue(item, videos)
                item["backfill_total"] = added
                if limit and len(video_ids) >= limit:
                    next_cursor = 0
            if not next_cursor:
                if checking or not item.get("last_check"):
                    _blog_baseline(item, first)
                if not checking and not limit and item["sec"] in WORKS_CACHE:
                    WORKS_CACHE[item["sec"]]["partial"] = False
                item["last_error" if checking else "scan_error"] = ""
                if not checking:
                    item.pop("scan_limit", None)
                _blog_save()
                break
            _blog_save()
        cursor = next_cursor
        time.sleep(0.5)
    if added or not checking:
        save_works_cache(item["sec"])


def _blog_scan_worker() -> None:
    while True:
        item, limit = BLOG_SCANS.get()
        try:
            _blog_scan(item, limit)
        except Exception as exc:
            with BLOG_LOCK:
                message = (str(exc) or type(exc).__name__)[:200]
                if limit is None:
                    item["last_error"] = message
                else:
                    item.update(scan_error=message, retry_limit=limit)
                    item.pop("scan_limit", None)
        finally:
            with BLOG_LOCK:
                item["running" if limit is None else "backfilling"] = False
                _blog_save()
            BLOG_SCANS.task_done()


def _blog_tick() -> None:
    while True:
        time.sleep(60)
        try:
            if BLOG["items"] and time.time() - BLOG["last_check"] >= BLOG["interval"]:
                blog_check()
        except Exception as exc:
            with BLOG_LOCK:
                BLOG["err"] = f"自动检查失败，{exc}"


def _blog_backfill() -> None:
    """老监控博主（升级前转的）没有 works 记录：从下载目录 + md 目录回填已完成的作品。"""
    try:
        md_dir = blog_dir()
        root = Path(_download_root() or (Path.home() / "Downloads" / "douyin"))
        index = {str(root / rel): wid for wid, rel in load_saved_index(str(root)).items() if isinstance(rel, str)}
        for item in BLOG["items"]:
            if item.get("works") or item.get("deleted"):
                continue
            name = item.get("name") or ""
            adir = root / name
            if not name or not adir.is_dir():
                continue
            for f in sorted(adir.glob("*.mp4"), key=lambda x: x.stat().st_mtime, reverse=True)[:5]:
                # 文件名形如「标题_2026-12-13 17.00.mp4」，去掉日期尾
                stem = f.stem
                m = re.search(r"_\d{4}-\d{2}-\d{2} \d{2}\.\d{2}", stem)
                title = stem[:m.start()] if m else stem
                safe = _blog_safe_name(title)[:60]
                cand = next((x for x in md_dir.glob("*.md") if x.stem.startswith(safe[:20])), None)
                if cand is None:
                    # 表情/符号被清掉后前缀对不上：用更短的公共前缀再试一次
                    key = re.sub(r"[^\w\u4e00-\u9fa5]+", "", title)[:10]
                    if len(key) >= 6:
                        cand = next((x for x in md_dir.glob("*.md")
                                     if key in re.sub(r"[^\w\u4e00-\u9fa5]+", "", x.stem)), None)
                if cand and not any(str(w.get("md")) == str(cand) for w in (item.get("works") or [])):
                    wid = index.get(str(f)) or "old-" + f.stem[:24]
                    item["works"].append({"id": wid, "title": title, "status": "done",
                                          "md": str(cand), "ts": cand.stat().st_mtime, "pct": 100})
            _blog_save()
    except Exception:  # noqa: BLE001
        pass


def _blog_start() -> None:
    try:
        _blog_load()
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as exc:
        BLOG.update(items=[], enabled=False, load_error=True, err=f"无法读取 blog_watch.json，已保留原文件。{exc}")
        return
    if any("deleted" not in item and not item.get("works") and not item.get("backfilling")
           for item in BLOG["items"]):
        _blog_backfill()
    for worker in (_blog_worker, _blog_scan_worker, _blog_tick):
        threading.Thread(target=worker, daemon=True).start()


# ---------------------------------------------------------------- 磁盘

def list_drives() -> list[dict]:
    drives: list[dict] = []
    if os.name == "nt":
        import ctypes

        mask = ctypes.windll.kernel32.GetLogicalDrives()
        for i in range(26):
            if (mask >> i) & 1:
                letter = chr(65 + i)
                root = f"{letter}:\\"
                label = ""
                try:
                    buf = ctypes.create_unicode_buffer(261)
                    serial = ctypes.c_ulong(0)
                    if ctypes.windll.kernel32.GetVolumeInformationW(
                            ctypes.c_wchar_p(root), buf, 261,
                            ctypes.byref(serial), None, None, None, 0):
                        label = buf.value
                except Exception:  # noqa: BLE001
                    pass
                try:
                    du = shutil.disk_usage(root)
                    drives.append({"root": f"{letter}:/", "label": label,
                                   "free": du.free, "total": du.total})
                except Exception:
                    drives.append({"root": f"{letter}:/", "label": label,
                                   "free": None, "total": None})
    else:
        du = shutil.disk_usage("/")
        drives.append({"root": "/", "free": du.free, "total": du.total})
    return drives


# ---------------------------------------------------------------- 业务

_VID_SEC_RE = re.compile(r'secUid\\{0,2}"\s*:\s*\\{0,2}"(MS4wLj[A-Za-z0-9_\-]+)')
_VID_SEC_Q_RE = re.compile(r"sec_uid=(MS4wLj[A-Za-z0-9_\-]+)")


def sec_from_video_page(aweme_id: str) -> str:
    """作品详情接口被风控时，从作品页 HTML 里抠作者的 sec_uid。

    实测作品页里这个字段只会出现一条，就是当前作品的作者，不会串到推荐流。
    """
    if not aweme_id:
        return ""
    client = get_client()
    url = f"{dy.DOMAIN}video/{aweme_id}"
    for _ in range(2):
        try:
            req = urlrequest.Request(url, headers=client.headers(url))
            with client.opener.open(req, timeout=20) as resp:
                html = resp.read().decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            time.sleep(1.2)
            continue
        m = _VID_SEC_RE.search(html) or _VID_SEC_Q_RE.search(html)
        return m.group(1) if m else ""
    return ""


def identify_author(text: str) -> dict:
    """从作者主页链接 / 作品链接 / 分享口令中识别作者，返回资料卡。"""
    client = get_client()
    text = (text or "").strip()
    if not text:
        raise dy.DouyinError("请输入作者主页链接、作品链接或分享口令")

    sec = None
    m = SEC_RE.search(text)
    if m:
        sec = m.group(1).rstrip("/")
    if not sec:
        for url in dy.URL_RE.findall(text):
            if dy.DOUYIN_URL_RE.match(url):
                final = client.expand(url)
                m2 = SEC_RE.search(final)
                if m2:
                    sec = m2.group(1).rstrip("/")
                    break
    if not sec:
        ids = dy.extract_ids(text, client, expand=True)
        if ids:
            try:
                media = dy.fetch_media(client, ids[0])
                sec = (media.raw.get("author") or {}).get("sec_uid")
            except Exception:  # noqa: BLE001
                sec = None
            if not sec:
                # 详情接口对我们长期 444/空响应，改从作品页 HTML 里抠作者 ID
                sec = sec_from_video_page(ids[0])
    if not sec:
        raise dy.DouyinError("未识别到作者，请检查链接是否完整")

    prof: dict = {}
    for attempt in range(2):
        try:
            prof = client.get_json(
                PROFILE_API,
                {"sec_user_id": sec, "publish_video_strategy_type": "2"},
                referer=f"{dy.DOMAIN}user/{sec}",
            )
            break
        except Exception as exc:  # noqa: BLE001
            if attempt == 0 and _is_risk_block(exc):
                time.sleep(1.5)                     # 444 多半是瞬时限流，等一下就过
                continue
            if _is_risk_block(exc):
                raise dy.DouyinError(
                    "抖音这会儿在限流（444），等 1~2 分钟再点「识别」；"
                    "如果一直失败，去「抖音」页确认登录状态") from exc
            raise
    user = prof.get("user") or {}
    if not user:
        raise dy.DouyinError("未取到作者资料（链接可能已失效或触发风控）")
    avatar = ((user.get("avatar_larger") or user.get("avatar_medium") or {}).get("url_list") or [""])[0]
    result = {
        "sec_uid": sec,
        "nickname": (user.get("nickname") or "").strip(),
        "avatar": avatar,
        "aweme_count": int(user.get("aweme_count") or 0),
        "signature": (user.get("signature") or "").strip(),
        "unique_id": user.get("unique_id") or user.get("short_id") or "",
        "follower_count": int(user.get("follower_count") or 0),
    }
    add_author(result)
    return result


def _is_risk_block(exc: Exception) -> bool:
    """是不是被抖音风控挡住了（444 / Access Denied / status_code 非 0 / 连接被掐断）。"""
    t = str(exc)
    return ("444" in t) or ("Access Denied" in t) or ("风控" in t) or ("status_code" in t) \
        or dy.is_conn_drop(exc) or ("Remote end closed" in t)


def _is_risk_block_message(msg: str) -> bool:
    """同 _is_risk_block，但吃的是已经转成字符串的错误原因（循环里存的是 str）。"""
    t = str(msg)
    return ("444" in t) or ("Access Denied" in t) or ("风控" in t) or ("status_code" in t) \
        or ("连接直接断开" in t) or ("Remote end closed" in t) or ("出口被拦截" in t)


def fetch_works(sec_uid: str, cursor: int = 0, on_tick=None, *, transcription_video_id: str = "") -> dict:
    """取作者作品列表的一页（按发布倒序，游标翻页）。

    自己算的签名（a_bogus）经常被抖音判 444，这时先把出口换一次（切代理节点），
    还不行再改用浏览器兜底：打开作者主页让浏览器自己发请求，能一次拿回整份列表。
    """
    client = get_client()
    params = {
        "sec_user_id": sec_uid,
        "count": "20",
        "max_cursor": str(int(cursor)),
        "publish_video_strategy_type": "2",
        "cookie_enabled": "true",
        "source_from": "channel_pc_web",
    }
    referer = f"{dy.DOMAIN}user/{sec_uid}"

    def call() -> dict:
        return client.get_json(POST_API, params, referer=referer)

    def via_browser() -> dict:
        items = pf.dy_works_via_browser(sec_uid, _dy_cookie_now(), on_tick=on_tick,
                                        proxy=dy_active_proxy())
        return {"items": items, "has_more": False, "next_cursor": -1, "via": "browser"}

    def attempt() -> dict:
        data = call()
        code = data.get("status_code")
        if code not in (0, None):
            # 业务错误码 = 风控软封（HTTP 还是 200）
            raise dy.BlockedError(f"接口返回 status_code={code}")
        return data

    data = None
    last: Exception | None = None
    # 重试策略，从便宜到贵：
    #   第 1 次失败 → 原地等 1.5 秒再打一遍。本机网络偶发的 TLS 抖动（
    #                UNEXPECTED_EOF / WinError 10054）一大半是被这个挡掉的，
    #                以前这种抖动直接触发「换节点」，等于用大炮打蚊子。
    #   第 2 次起   → 才换出口（只换体检过、确认能连抖音的节点）。
    # 单次请求最多换 8 个（再多就太卡了），但「试过哪些」跨请求记着。
    # 内层 Client.get_json 自己已经重试 3 次了，外层再来 8 轮会变成几十秒空转。
    # 这里只补两次：一次原地重试（挡抖动）、一次换出口。
    for i in range(min(3, DY_EXIT_TRY_PER_CALL)):
        try:
            data = attempt()
            break
        except Exception as exc:  # noqa: BLE001
            last = exc
            if not _is_risk_block(exc):
                raise
            if i == 0:
                # 第一次：先当瞬时抖动，原地重试一次
                print(f"[抖音] 首次失败（{str(exc)[:36]}），原地重试…", flush=True)
                time.sleep(1.5)
                continue
            # 真的连不上/被拒了，才换出口
            if _on_dy_block(str(exc)[:40]):
                continue
            break
    if data is None:
        if last is not None and not _is_risk_block(last):
            raise last
        return via_browser()
    raw_list = data.get("aweme_list") or []
    # 账号失效（注销/被封/改名换了 sec）时，接口**不会报错**，而是回退成「本机登录账号自己」的作品。
    # 实测：某失效 sec 请求 aweme/post，会返回登录账号自己的 12 条作品 —— 不拦就会把
    # 账号自己的作品当成这个博主的新作品下下来，还挂到错误的作者目录里。
    owners = {(a.get("author") or {}).get("sec_uid") for a in raw_list}
    owners.discard(None)
    owners.discard("")
    if raw_list and owners and sec_uid not in owners:
        # 先看一眼这个人还在不在：不在了就是 sec 失效；还在（只是没有公开作品）就当成空列表，
        # 不能报错 —— 只有「日常」没有「作品」的号很常见，报错会让雷达每轮都记一条异常。
        alive = False
        try:
            prof = client.get_json(
                "https://www.douyin.com/aweme/v1/web/user/profile/other/",
                {"sec_user_id": sec_uid, "publish_video_strategy_type": "2"},
                referer=referer)
            alive = prof.get("status_code") == 0 and bool((prof.get("user") or {}).get("nickname"))
        except Exception:  # noqa: BLE001
            alive = False
        if not alive:
            raise dy.DouyinError(
                "这个账号的 sec_uid 已失效：接口返回的是别人的作品（账号可能已注销 / 改名 / 被封）。"
                "请到主页重新复制链接，用「添加监控」重新识别一次")
        raw_list = []
    items = []
    for a in raw_list:
        pm = dy.parse_media(a, _video_quality())
        cover = pm.cover_url or (pm.image_urls[0] if pm.image_urls else "")
        items.append({
            "id": pm.aweme_id,
            "kind": pm.kind,
            "desc": (pm.desc or "")[:80],
            "desc_full": (pm.desc or ""),
            "cover": cover,
            "create_time": pm.create_time,
            # 置顶作品：作者一改置顶，几个月前的老作品就会「空降」到第一页最前面，
            # 被雷达当成新作品下下来。标记出来，判定新作品时排除。
            "top": 1 if a.get("is_top") else 0,
            "img_count": len(pm.image_urls),
            "duration_ms": pm.duration_ms,
            "size": int(getattr(pm, "data_size", 0) or 0),   # 视频这一档的字节数，图集为 0
            # 列表接口就带完整媒体直链，下载时无需再请求「详情接口」（该接口风控最严）
            "v": pm.video_urls,
            "i": pm.image_urls,
            # 实况图的动态轨（与 i 一一对应，没有实况的那张是空列表）。
            # 下载走的是这份列表缓存，不带上的话批量/雷达/订阅下来的图集只有静帧。
            "li": pm.image_lives if any(pm.image_lives) else [],
            "q": pm.quality,
            "h": pm.height,
            # 完整档位表（宽/高/码率/大小/是否HEVC）——下载时按当前「最高画质」规则
            # 重新选档，不再锁定写入缓存时选的那一个（旧缓存没有这个字段）
            "gears": _gears_brief(a.get("video") or {}),
            # 原声直链（music.play_url）；不少作品平台不下发，为空就跳过
            "mu": next((u for u in (((a.get("music") or {}).get("play_url") or {})
                                    .get("url_list") or []) if u), ""),
        })
        if transcription_video_id and pm.aweme_id == transcription_video_id:
            items[-1]["transcription_urls"] = _transcription_urls(pm)
    return {
        "items": items,
        "next_cursor": int(data.get("max_cursor") or 0),
        "has_more": bool(data.get("has_more")),
    }


def _gears_brief(video: dict) -> list:
    """把 video.bit_rate 里的档位压成精简结构存缓存（只留选档要用的字段）。"""
    out = []
    for g in (video.get("bit_rate") or []):
        pa = g.get("play_addr") or {}
        urls = [u for u in (pa.get("url_list") or []) if u]
        if not urls:
            continue
        out.append({
            "gear_name": g.get("gear_name") or "",
            "w": int(pa.get("width") or 0),
            "h": int(pa.get("height") or 0),
            "br": int(g.get("bit_rate") or 0),
            "sz": int(pa.get("data_size") or 0),
            "h265": bool(g.get("is_h265") or g.get("is_bytevc1")),
            "u": urls[:3],          # 留着该档的多个 CDN 地址当下载兜底
        })
    return out


def _pick_gear_from_cache(item: dict, quality: str = "") -> dict | None:
    """按当前选档规则从缓存里的完整档位表选一个档；没有 gears 就返回 None。"""
    gears = item.get("gears") or []
    if not gears:
        return None
    video = {"bit_rate": [{"gear_name": g.get("gear_name") or "",
                           "bit_rate": g.get("br") or 0,
                           "is_h265": bool(g.get("h265")),
                           "play_addr": {"width": g.get("w") or 0,
                                         "height": g.get("h") or 0,
                                         "data_size": g.get("sz") or 0,
                                         "url_list": list(g.get("u") or [])}}
                          for g in gears]}
    urls, info = dy.choose_video(video, quality or _video_quality())
    if not urls:
        return None
    return info


def media_from_cache(item: dict, author: str = "") -> dy.Media | None:
    """用作品列表里自带的直链构造下载计划，省掉一次「详情接口」请求（该接口风控最严）。

    有完整档位表（item["gears"]）时按当前「最高画质」规则重新选档，
    不信任缓存里写死的 q/v（那是抓列表那一刻选出来的）。
    """
    if not item or not (item.get("v") or item.get("i")):
        return None
    v_urls = list(item.get("v") or [])
    q = item.get("q") or ""
    h = int(item.get("h") or 0)
    chosen = _pick_gear_from_cache(item)
    if chosen and chosen.get("gear_name"):
        # 用重新选出来的档位
        video = {"bit_rate": [{"gear_name": g.get("gear_name") or "",
                               "bit_rate": g.get("br") or 0,
                               "is_h265": bool(g.get("h265")),
                               "play_addr": {"width": g.get("w") or 0,
                                             "height": g.get("h") or 0,
                                             "data_size": g.get("sz") or 0,
                                             "url_list": list(g.get("u") or [])}}
                              for g in (item.get("gears") or [])]}
        urls, info = dy.choose_video(video, _video_quality())
        if urls:
            v_urls = urls
            q = info.get("gear_name", q)
            h = info.get("height", h) or h
    return dy.Media(
        aweme_id=item.get("id", ""),
        kind=item.get("kind") or "video",
        desc=item.get("desc") or "",
        author=author or item.get("author") or "",
        duration_ms=int(item.get("duration_ms") or 0),
        create_time=int(item.get("create_time") or 0),
        video_urls=v_urls,
        image_urls=list(item.get("i") or []),
        image_lives=[list(x) for x in (item.get("li") or [])],
        quality=q,
        height=h,
        cover_url=item.get("cover") or "",
        music_url=item.get("mu") or "",
    )


def fetch_all_ids(sec_uid: str, limit: int = 5000) -> list[str]:
    ids: list[str] = []
    cursor = 0
    while True:
        page = fetch_works(sec_uid, cursor)
        ids.extend(i["id"] for i in page["items"])
        if not page["has_more"] or not page["items"] or len(ids) >= limit:
            break
        cursor = page["next_cursor"]
        time.sleep(0.6)
    return ids


# ---------------------------------------------------------------- 作品列表缓存
# 持久化到 works_cache/*.json，重启不丢；再次加载只翻「新作品」，整页都认识即停

WORKS_CACHE: dict[str, dict] = {}
WORKS_TTL = 600
WORKS_VER = 4          # 4 起 item 带 gears（完整档位表）→ 下载时能按最高画质重选
WORKS_DIR = Path(__file__).resolve().parent / "works_cache"


def load_works_cache() -> None:
    """启动时从磁盘恢复作品列表缓存（跨重启秒开）。"""
    try:
        if not WORKS_DIR.is_dir():
            return
        for f in WORKS_DIR.glob("*.json"):
            try:
                d = json.loads(f.read_text(encoding="utf-8"))
                ver = int(d.get("v") or 1)
                if d.get("items") and ver >= WORKS_VER:
                    WORKS_CACHE[f.stem] = {"ts": float(d.get("ts") or 0),
                                           "items": d["items"], "v": ver,
                                           "partial": bool(d.get("partial", True))}
                elif ver < WORKS_VER:
                    # 旧版本缓存没有完整档位表（选不到最高画质）→ 直接删掉，下次抓取会自动重建
                    try:
                        f.unlink()
                    except OSError:
                        pass
            except (OSError, ValueError):
                continue
    except OSError:
        pass


def save_works_cache(sec_uid: str) -> None:
    try:
        WORKS_DIR.mkdir(parents=True, exist_ok=True)
        c = WORKS_CACHE.get(sec_uid)
        if c:
            (WORKS_DIR / f"{sec_uid}.json").write_text(
                json.dumps({"ts": c["ts"], "items": c["items"], "v": c.get("v", 1),
                            "partial": bool(c.get("partial"))},
                           ensure_ascii=False),
                encoding="utf-8")
    except OSError:
        pass


def fetch_incremental(sec_uid: str, force: bool = False,
                      job: dict | None = None, stop_check=None,
                      max_items: int = 0) -> tuple[list, int, bool]:
    """增量拉取作品列表：新→旧翻页，整页都是缓存里已有的作品即提前停止。

    返回 (全部作品, 新增数量, 是否命中旧缓存)。
    force 只影响调用方是否直接吃缓存返回；增量对比始终使用旧缓存的 ID 集合。
    """
    c = WORKS_CACHE.get(sec_uid)
    if c and (c.get("v", 1) < WORKS_VER or c.get("partial")):
        c = None  # v<4 没有完整档位表（下载选不到最高画质）；partial=批量识别时没翻完 —— 都重拉一次补齐
    known: set[str] = {i["id"] for i in c["items"]} if c else set()
    new_items: list[dict] = []
    cursor = 0
    empty_retry = 0
    tried_browser = False
    # 只要最新 N 条时不必翻完：够数就停，并标记 partial（下次要全量会重拉）
    early = False
    have = len(c["items"]) if c else 0

    def _tick(n: int) -> None:
        if job is not None:
            job["count"] = len(known) + n          # 浏览器兜底是一条一条增的，实时反馈
            job["new"] = len(new_items)

    while True:
        if stop_check and stop_check():
            break
        page = fetch_works(sec_uid, cursor, on_tick=_tick)
        if not page["items"]:
            # 抖音限流时会返回「空页」而不是报错，光重试也没用 —— 去走浏览器兜底
            if not tried_browser:
                tried_browser = True
                try:
                    if job is not None:
                        job["via"] = "browser"          # 告诉界面：这轮是浏览器抓的
                    items = pf.dy_works_via_browser(sec_uid, _dy_cookie_now(), on_tick=_tick,
                                                proxy=dy_active_proxy())
                    page = {"items": items, "has_more": False,
                            "next_cursor": -1, "via": "browser"}
                except Exception:  # noqa: BLE001
                    page = {"items": [], "has_more": False, "next_cursor": -1}
            elif empty_retry < 2:
                empty_retry += 1  # 偶发空页，重试而不是直接断
                time.sleep(1.2)
                continue
        empty_retry = 0
        fresh = [i for i in page["items"] if i["id"] not in known]
        known.update(i["id"] for i in fresh)
        new_items.extend(fresh)
        if job is not None:
            job["count"] = len(known)
            job["new"] = len(new_items)
        if max_items and have + len(new_items) >= max_items:
            early = True
            break
        if not page["has_more"] or not page["items"]:
            break
        if not fresh:
            break  # 列表按新→旧排，整页都认识说明后面也全认识
        cursor = page["next_cursor"]
        time.sleep(0.5)
    merged = (new_items + c["items"]) if c else new_items
    if not merged:
        raise dy.DouyinError(
            "没读到任何作品：抖音这会儿可能在限流（接口返回空页），等 1~2 分钟再点「加载全部」；"
            "若一直如此，去「抖音」页确认登录状态是否还有效")
    WORKS_CACHE[sec_uid] = {"ts": time.time(), "items": merged, "v": WORKS_VER,
                            "partial": early}
    save_works_cache(sec_uid)
    return merged, len(new_items), bool(c)


LOADJOBS: dict[str, dict] = {}


def run_loadall(sec_uid: str, job: dict) -> None:
    try:
        fetch_incremental(sec_uid, force=bool(job.get("force")), job=job)
        job["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        job["error"] = str(exc)
        job["status"] = "error"


def start_loadall(sec_uid: str, force: bool = False) -> dict:
    job = LOADJOBS.get(sec_uid)
    if job and job.get("status") == "running":
        return job  # 已有进行中的拉取任务，直接复用
    job = {"status": "running", "count": 0, "new": 0, "force": force}
    LOADJOBS[sec_uid] = job
    threading.Thread(target=run_loadall, args=(sec_uid, job), daemon=True).start()
    return job


def works_all(sec_uid: str, force: bool = False, limit: int = 0) -> dict:
    """作者的作品列表。

    ``limit`` > 0 时只保证拿到**最新 limit 条**（够数就停止翻页）——「提交任务」
    选「最近 20 条」时没必要把 1500 个作品全翻一遍（实测 75 页 136 秒）。
    这种提前停止会把缓存标成 partial，之后要全量（作品档案/检查更新）会重拉。
    """
    c = WORKS_CACHE.get(sec_uid)
    if c and c.get("v", 1) >= 3 and not force and time.time() - c["ts"] < WORKS_TTL:
        items = c["items"]
        # 只要最新 N 条时，partial 缓存里够数就直接用（上次提交已经抓过前 40 条）；
        # 要「全部」则必须不是 partial，否则会把 40 条当成全集。
        if (limit and len(items) >= limit) or (not limit and not c.get("partial")):
            return {"items": items[:limit] if limit else items,
                    "cached": True, "fetched_at": c["ts"], "new": 0}
    items, new, _had = fetch_incremental(sec_uid, force=force, max_items=limit)
    return {"items": items[:limit] if limit else items,
            "cached": False, "fetched_at": time.time(), "new": new}


# ---------------------------------------------------------------- 下载任务

# 落盘命名里的时间格式：文案_2026-11-17 01.01
# 分钟分隔用的是 `.` 而不是 `:` —— `:` 在 Windows 是非法文件名字符（会被静默吞掉或落盘失败），
# 在 macOS 的 Finder 里也会被显示成 `/`；`safe_filename()` 同样会把 `:` 删掉。
# 所以统一用 `.`，跨平台一致、按文件名排序天然就是时间顺序。
NAME_TIME_FMT = "%Y-%m-%d %H.%M"


def glob_escape(name: str) -> str:
    """转义文件名里的 glob 元字符。

    文案里出现 `[`、`*`、`?` 时，`adir.glob(f"{name}.*")` 会被当成通配符，
    结果「明明下过了却认不出来」，只好再下一遍。
    """
    return "".join("[" + c + "]" if c in "*?[]" else c for c in name)


def unique_stem(adir: Path, base: str, lay: str) -> str:
    """同名（同文案 + 同一分钟）时依次加 _2、_3，别互相覆盖。"""
    name = base
    for i in range(2, 60):
        if lay == "dir":
            hit = (adir / dy.stem_name(name)).exists()
        else:
            hit = any(adir.glob(f"{glob_escape(dy.stem_name(name))}.*"))
        if not hit:
            return name
        name = f"{base}_{i}"
    return f"{base}_{int(time.time())}"


def _video_in_saved(adir: Path, stem: str, aweme_id: str) -> str:
    """已下好的作品，找它的视频文件路径（给博客自动转写用）。"""
    def _vid(f: Path) -> bool:
        return (f.is_file() and f.suffix.lower() in (".mp4", ".mov", ".m4v")
                and f.stat().st_size > 0)
    try:
        box = adir / dy.stem_name(stem)
        if box.is_dir():
            for f in box.iterdir():
                if _vid(f):
                    return str(f)
        for pat in (f"{glob_escape(dy.stem_name(stem))}*", f"{aweme_id}_*"):
            for p in adir.glob(pat):
                if _vid(p):
                    return str(p)
    except OSError:
        pass
    return ""


def work_already_saved(adir: Path, stem: str, aweme_id: str) -> bool:
    """这个作品是否已经落过盘。

    兼容三种落法：新的「一作品一文件夹」（adir/stem/）、老的平铺文件（adir/stem_01.jpg）、
    以及更早的 ID 前缀命名（adir/<作品ID>_标题.mp4）。
    只认真正写完的文件：``.part`` 是下了一半的残片（上次失败留下的），不能算已下载，
    否则那个作品这辈子都补不回来了。
    """
    def _real(f: Path) -> bool:
        return f.is_file() and f.suffix.lower() != ".part" and f.stat().st_size > 0

    box = adir / dy.stem_name(stem)
    try:
        if box.is_dir() and any(_real(f) for f in box.iterdir()):
            return True
        for pat in (f"{glob_escape(dy.stem_name(stem))}*", f"{aweme_id}_*"):
            for p in adir.glob(pat):
                if _real(p):
                    return True
    except OSError:
        return False
    return False


class Job:
    def __init__(self, ids: list[str], root: str, author: str, list_sec: str = "",
                 authors: dict | None = None, layout: str = "flat",
                 with_cover: bool = False, with_music: bool = False,
                 source: str = "manual"):
        self.id = uuid.uuid4().hex[:12]
        ids = list(dict.fromkeys(i for i in ids if i))  # 去重，保证 done 不会超过 total
        self.ids = ids
        self.root = root
        self.author = author
        self.list_sec = list_sec  # 非空表示需先拉取全部作品 ID
        # 批量下载：作品 id → {author, sec}，让同一个任务里的作品各回各的作者目录
        self.authors: dict[str, dict] = authors or {}
        # flat = 所有作品平铺在作者目录；dir = 一个作品一个文件夹（批量下载用）
        self.layout = layout
        # 额外保存：封面图（_封面.jpg）/ 原声（_原声.mp3）
        self.with_cover = bool(with_cover)
        self.with_music = bool(with_music)
        # radar / subs / lib / follow / fav / link / manual —— 作品档案按它筛来源
        self.source = (source or "manual").strip() or "manual"
        self.total = len(ids) if not list_sec else 0
        self.done = 0
        self.skipped = 0
        self.bytes = 0
        self.errors: list[str] = []
        self.status = "listing" if list_sec else "running"
        self.current = ""
        self.started = time.time()
        self.finished = 0.0
        self.stop_flag = False
        self.items: dict[str, str] = {i: "pending" for i in ids}
        self.saved_files: list[str] = []      # 下载成功的文件路径（博客自动转写用）
        # 已下过的作品 ID（来自文件名扫描 + 索引），worker 里用来跳过
        self.existing_ids: set[str] = set()
        self.lock = threading.Lock()

    def snapshot(self) -> dict:
        with self.lock:
            th = getattr(self, "throttle", None) or {}
            cd = max(0, round(th.get("until", 0) - time.time())) if th else 0
            # 进度按每个作品的最终状态现算：失败重试的轮次不会把 done/skipped 重复累加
            done = sum(1 for v in self.items.values() if v in ("done", "skipped", "error"))
            skipped = sum(1 for v in self.items.values() if v == "skipped")
            total = self.total or len(self.items)
            now = time.time()
            if self.status not in ("listing", "running", "cooling", "stopping") and not self.finished:
                self.finished = now
            end = now if self.status in ("listing", "running", "cooling", "stopping") else self.finished
            return {
                "id": self.id,
                "total": total,
                "done": min(done, total) if total else done,
                "skipped": skipped,
                "bytes": self.bytes,
                "errors": self.errors[-20:],
                "status": self.status,
                "current": self.current,
                "elapsed": round(max(0, end - self.started), 1),
                "items": dict(self.items),
                "cooldown": cd,
                "risk_hits": th.get("hits", 0) if th else 0,
            }


JOBS: dict[str, Job] = {}
JOBS_FILE = Path(__file__).resolve().parent / "download_jobs.json"
JOBS_SAVE_LIMIT = 60
_JOBS_FILE_LOCK = threading.Lock()
_JOBS_LAST_SAVE = ""
_RESTORED_WORK_META: dict[str, dict] = {}


def _download_job_record(job: Job) -> dict:
    snap = job.snapshot()
    meta = _work_meta_map()
    media = {}
    for wid in job.items:
        it = meta.get(wid) or {}
        media[wid] = {k: it.get(k) for k in ("id", "kind", "desc", "cover", "v", "i")
                      if it.get(k)}
    return {
        "id": job.id, "root": job.root, "author": job.author,
        "list_sec": job.list_sec, "authors": job.authors,
        "layout": job.layout, "with_cover": job.with_cover,
        "with_music": job.with_music, "source": job.source,
        "total": snap["total"], "items": snap["items"],
        "bytes": snap["bytes"], "errors": snap["errors"],
        "status": snap["status"], "current": snap["current"],
        "started": job.started, "finished": job.finished,
        "auto": bool(getattr(job, "auto", False)),
        "dropped": int(getattr(job, "dropped", 0) or 0),
        "media": media,
    }


def save_download_jobs(force: bool = False) -> None:
    """原子保存下载历史；内容没变时不重复写盘。"""
    global _JOBS_LAST_SAVE
    rows = sorted(JOBS.values(), key=lambda j: getattr(j, "started", 0), reverse=True)
    data = {"v": 1, "jobs": [_download_job_record(j) for j in rows[:JOBS_SAVE_LIMIT]]}
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
    with _JOBS_FILE_LOCK:
        if not force and payload == _JOBS_LAST_SAVE:
            return
        try:
            tmp = JOBS_FILE.with_suffix(".json.tmp")
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, JOBS_FILE)
            _JOBS_LAST_SAVE = payload
        except OSError:
            pass


def load_download_jobs() -> int:
    """恢复下载历史；重启前未完成的任务只保留现场，不伪装成仍在运行。"""
    global _JOBS_LAST_SAVE
    try:
        data = json.loads(JOBS_FILE.read_text(encoding="utf-8"))
        records = data.get("jobs") if isinstance(data, dict) else []
    except (OSError, ValueError, TypeError):
        return 0
    restored = 0
    for d in records or []:
        if not isinstance(d, dict) or not d.get("id"):
            continue
        try:
            items = d.get("items") if isinstance(d.get("items"), dict) else {}
            job = Job(list(items), str(d.get("root") or ""), str(d.get("author") or ""),
                      str(d.get("list_sec") or ""),
                      authors=d.get("authors") if isinstance(d.get("authors"), dict) else {},
                      layout=str(d.get("layout") or "flat"),
                      with_cover=bool(d.get("with_cover")), with_music=bool(d.get("with_music")),
                      source=str(d.get("source") or "manual"))
            job.id = str(d["id"])
            if job.id in JOBS:
                continue
            job.total = int(d.get("total") or len(items))
            job.items = {str(k): str(v) for k, v in items.items()}
            job.bytes = int(d.get("bytes") or 0)
            job.errors = [str(x) for x in (d.get("errors") or [])]
            job.status = str(d.get("status") or "done_with_errors")
            job.current = str(d.get("current") or "")
            job.started = float(d.get("started") or time.time())
            job.finished = float(d.get("finished") or 0)
            job.auto = bool(d.get("auto"))
            job.dropped = int(d.get("dropped") or 0)
            if job.status in ("listing", "running", "cooling", "stopping"):
                job.status = "done_with_errors"
                job.current = "服务重启，下载已中断；已保存的文件不受影响"
                job.errors.append("服务重启导致任务中断，可重新提交下载。")
                job.finished = job.finished or time.time()
                job.stop_flag = True
            media = d.get("media") if isinstance(d.get("media"), dict) else {}
            for wid, item in media.items():
                if isinstance(item, dict):
                    _RESTORED_WORK_META.setdefault(str(wid), item)
            JOBS[job.id] = job
            restored += 1
        except (TypeError, ValueError, OSError):
            continue
    _JOBS_LAST_SAVE = ""
    return restored


def _download_jobs_save_loop() -> None:
    while True:
        save_download_jobs()
        time.sleep(2)


def _work_meta_map() -> dict[str, dict]:
    """作品 id → 作品信息，合并实时缓存与下载历史里的持久副本。"""
    m: dict[str, dict] = dict(_RESTORED_WORK_META)
    for c in list(WORKS_CACHE.values()):
        for it in c.get("items") or []:
            wid = it.get("id")
            if wid and wid not in m:
                m[wid] = it
    return m


def jobs_list(limit: int = 60) -> dict:
    """任务页：按开始时间倒序列出下载任务，历史记录由后台线程持久保存。"""
    meta = _work_meta_map()
    # 任务里只存了作者的 sec/昵称；头像从关注缓存 / 头像缓存补出来，
    # 这样任务中心显示主播的真实头像，而不是用昵称首字占位。
    follow_users = ((FOLLOW_ALL.get("data") or {}).get("users") or [])
    follow_avatars = {str(u.get("sec_uid") or ""): (u.get("avatar") or "") for u in follow_users}
    follow_name_avatars = {str(u.get("nickname") or ""): (u.get("avatar") or "") for u in follow_users}
    try:
        with LIB_AVATARS_LOCK:
            lib_avatars = {str(k): str((v or {}).get("avatar") or "") for k, v in LIB_AVATARS.items()}
    except Exception:  # noqa: BLE001
        lib_avatars = {}
    try:
        with _DOUYIN_PROFILE_CARD_LOCK:
            profile_avatars = {str(k): str((v[1] or {}).get("avatar") or "")
                               for k, v in _DOUYIN_PROFILE_CARD_CACHE.items() if v and len(v) > 1}
    except Exception:  # noqa: BLE001
        profile_avatars = {}

    def job_avatar(sec: str, author: str) -> str:
        sec = str(sec or "").strip()
        author = str(author or "").strip()
        return (follow_avatars.get(sec) or profile_avatars.get(sec)
                or follow_name_avatars.get(author) or lib_avatars.get(author) or "")

    rows = []
    for job in list(JOBS.values()):
        snap = job.snapshot()
        items = snap.get("items") or {}
        skipped = sum(1 for v in items.values() if v == "skipped")
        failed = sum(1 for v in items.values() if v == "error")
        total = snap.get("total") or len(items) or 0
        done = snap.get("done") or 0
        success = max(0, done - skipped - failed)

        # 一个任务里可能有多个作者（关注页批量提交），按作者汇总条目数
        authors: dict[str, dict] = {}
        for wid, m in (job.authors or {}).items():
            key = m.get("sec") or m.get("author") or ""
            a = authors.setdefault(key, {"sec": m.get("sec") or "",
                                         "author": m.get("author") or "", "count": 0})
            a["count"] += 1
        if not authors:
            authors["_"] = {"sec": job.list_sec or "", "author": job.author or "",
                            "count": total}
        for a in authors.values():
            av = job_avatar(a.get("sec") or "", a.get("author") or "")
            if av:
                a["avatar"] = av

        # 逐条明细：状态 + 标题 + 封面（没缓存到就只给 id）
        detail = []
        for wid, st in items.items():
            it = meta.get(wid) or {}
            detail.append({
                "id": wid,
                "status": st,
                "title": (it.get("desc") or "").strip()[:90],
                "cover": it.get("cover") or "",
                "kind": it.get("kind") or "",
            })

        rows.append({
            "id": snap["id"],
            "status": snap["status"],
            "total": total,
            "done": done,
            "success": success,
            "skipped": skipped,
            "failed": failed,
            "bytes": snap.get("bytes") or 0,
            "elapsed": snap.get("elapsed") or 0,
            "started": int(getattr(job, "started", 0) or 0),
            "root": job.root,
            "author": job.author or "",
            "auto": bool(getattr(job, "auto", False)),
            "authors": sorted(authors.values(), key=lambda x: -x["count"])[:8],
            "items": detail[:400],
            "errors": (job.errors or [])[-3:],
            "cooldown": snap.get("cooldown") or 0,
            "current": snap.get("current") or "",
            "platform": "douyin",
        })
    # 小红书的批量下载走 MEDIA_JOBS，原来在任务中心里完全看不到；
    # 这里并进来，按同一套字段渲染（platform=xhs，前端据此换链接）。
    for mj in list(MEDIA_JOBS.values()):
        ts = int(mj.get("ts") or 0)
        if not ts or time.time() - ts > 7 * 86400:
            continue
        root = str(mj.get("root") or "")
        total = int(mj.get("total") or 0)
        done = int(mj.get("done") or 0)
        skipped = int(mj.get("skipped") or 0)
        errs = list(mj.get("errors") or [])
        author = Path(root).name if root else ""
        # 真实作者在「第一个文件所在目录」里：root 是平台目录（…/小红书），不是作者目录
        files = [f for f in (mj.get("files") or []) if f]
        if files:
            try:
                author = Path(str(files[0])).parent.name or author
            except Exception:  # noqa: BLE001
                pass
        rows.append({
            "id": mj.get("id"),
            "status": mj.get("status") or "done",
            "total": total, "done": done,
            "success": max(0, done - skipped - len(errs)),
            "skipped": skipped, "failed": len(errs),
            "bytes": int(mj.get("bytes") or 0),
            "elapsed": max(0, int(time.time() - ts)) if mj.get("status") == "running" else 0,
            "started": ts, "root": root, "author": author,
            "auto": False,
            "authors": [{"sec": "", "author": author, "count": total}],
            "items": [], "errors": errs[-3:],
            "cooldown": 0, "current": "",
            "platform": "xhs",
        })
    rows.sort(key=lambda r: -r["started"])
    active = ("listing", "running", "cooling", "stopping")
    return {
        "jobs": rows[:limit],
        "running": sum(1 for r in rows if r["status"] in active),
    }


def job_work_media(job_id: str, work_id: str) -> dict:
    job = JOBS.get((job_id or "").strip())
    if not job:
        raise dy.DouyinError("任务已不存在，请刷新任务中心")
    work_id = (work_id or "").strip()
    if work_id not in job.items:
        raise dy.DouyinError("这个作品不在当前任务里")
    item = _work_meta_map().get(work_id) or {}
    kind = item.get("kind") or "video"
    video = ""
    images = []
    lives = []
    rel = load_saved_index(job.root).get(work_id) or ""
    try:
        root = Path(job.root).resolve()
        target = None
        if rel:
            candidate = (root / rel).resolve()
            if candidate == root or root in candidate.parents:
                target = candidate
        if target is None:
            # 旧版文件没有进 .dydl-index（文件名是「文案_作品ID」），
            # 但任务照样会把它标成 skipped。按作品 ID 回找磁盘上的那个文件。
            for candidate in root.rglob(f"*{work_id}*"):
                if candidate.is_file() and aweme_id_of(candidate.name) == work_id:
                    target = candidate.resolve()
                    break
        if target is not None:
            files = sorted(target.iterdir()) if target.is_dir() else [target]
            image_exts = {".jpg", ".jpeg", ".png", ".webp"}
            video_exts = {".mp4", ".mov", ".m4v"}
            local_images = [str(p) for p in files if p.is_file() and p.suffix.lower() in image_exts]
            local_videos = [str(p) for p in files if p.is_file() and p.suffix.lower() in video_exts]
            if local_images:
                images = local_images
                # 实况图的动态轨与静帧同序号：01.jpeg → 01_live.mp4。
                for im in local_images:
                    lp = Path(im).with_name(Path(im).stem + "_live.mp4")
                    lives.append(str(lp) if lp.is_file() else "")
            if local_videos:
                video = local_videos[0]
    except OSError:
        pass
    if not video:
        video = next(iter(item.get("v") or []), "")
    if not images:
        images = list(item.get("i") or [])
    return {"id": work_id, "kind": kind, "video": video,
            "images": images[:40], "lives": lives[:40], "cover": item.get("cover") or ""}


def job_delete(job_id: str) -> dict:
    """从任务列表里删掉一条（只删记录，不动已下载的文件）。跑着的任务要先取消。"""
    jid = (job_id or "").strip()
    job = JOBS.get(jid)
    if not job:
        if jid in MEDIA_JOBS and MEDIA_JOBS[jid].get("status") != "running":
            MEDIA_JOBS.pop(jid, None)
            return {"ok": True, "id": jid}
        return {"ok": False, "error": "任务不存在（可能已经删过）"}
    if job.status in ("listing", "running", "cooling", "stopping"):
        raise dy.DouyinError("这个任务还在下载，先点「取消」再删除")
    JOBS.pop(job.id, None)
    save_download_jobs(force=True)
    return {"ok": True, "id": job.id}


def open_in_file_manager(path: str) -> dict:
    """在访达/资源管理器里打开目录（三平台各自的可执行文件，带兜底）。"""
    p = Path(str(path or "").strip()).expanduser()
    if not p.exists():
        raise dy.DouyinError(f"目录不存在：{p}")
    target = p if p.is_dir() else p.parent

    if os.name == "nt":
        os.startfile(str(target))  # noqa: S606  (Windows 专用，没有等价的安全替代)
        return {"ok": True, "path": str(target)}

    # macOS 用 open，Linux 优先 xdg-open，再退 gio / kde-open
    cmds = [["open", str(target)]] if sys.platform == "darwin" else [
        ["xdg-open", str(target)], ["gio", "open", str(target)], ["kde-open", str(target)]
    ]
    for cmd in cmds:
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "path": str(target)}
        except (FileNotFoundError, OSError):
            continue
    raise dy.DouyinError(f"打不开目录：系统里没找到可用的文件管理器命令（{cmds[0][0]}）")


def open_saved_file(path: str) -> dict:
    """用系统默认程序打开一个已下载的作品文件（不是原作品网页）。"""
    p = Path(str(path or "").strip()).expanduser()
    if not p.exists():
        raise dy.DouyinError(f"文件不存在：{p}")
    if p.is_dir():
        return open_in_file_manager(str(p))
    if os.name == "nt":
        os.startfile(str(p))  # noqa: S606 (Windows 专用)
        return {"ok": True, "path": str(p)}
    cmds = [["open", str(p)]] if sys.platform == "darwin" else [
        ["xdg-open", str(p)], ["gio", "open", str(p)], ["kde-open", str(p)]
    ]
    for cmd in cmds:
        try:
            subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            return {"ok": True, "path": str(p)}
        except (FileNotFoundError, OSError):
            continue
    raise dy.DouyinError(f"打不开文件：系统里没找到默认打开程序（{cmds[0][0]}）")


def run_job(job: Job) -> None:
    client = get_client()
    # 作品列表里缓存的作品数据（含媒体直链），下载时优先用，避免打「详情接口」
    item_map: dict[str, dict] = {}
    id2sec: dict[str, str] = {}  # 作品 id → 所属作者的 sec_uid，直链过期时知道该翻谁的列表

    def refresh_item_map() -> None:
        for sec, c in list(WORKS_CACHE.items()):
            for it in c.get("items", []):
                if it.get("id"):
                    if it["id"] not in item_map:
                        item_map[it["id"]] = it
                        id2sec[it["id"]] = sec
    refresh_item_map()
    # 已下过的作品：文件名扫描 + .dydl-index.json（新命名不带作品 ID，只能靠索引）
    try:
        job.existing_ids.update(scanned_ids(str(job.root)))
    except Exception:  # noqa: BLE001
        pass
    # 「下载全部」模式：先后台翻完整个作品列表，再逐个下载
    if job.list_sec:
        try:
            cached = WORKS_CACHE.get(job.list_sec)
            if cached and cached.get("v", 1) >= 2 and not cached.get("partial") \
                    and time.time() - cached["ts"] < WORKS_TTL:
                ids = list(dict.fromkeys(i["id"] for i in cached["items"]))  # 去重，避免进度超过总数
                with job.lock:
                    job.total = len(ids)
                    for i in ids:
                        job.items.setdefault(i, "pending")
            else:
                # 增量拉取：整页都认识即停，重启后/再次「下载全部」时大幅提速
                items, _new, _had = fetch_incremental(job.list_sec,
                                                      stop_check=lambda: job.stop_flag)
                ids = list(dict.fromkeys(i["id"] for i in items))
                with job.lock:
                    job.total = len(ids)
                    for i in ids:
                        job.items.setdefault(i, "pending")
            job.ids = ids
            with job.lock:
                job.status = "running"
        except Exception as exc:  # noqa: BLE001
            job.errors.append(f"拉取作品列表失败: {exc}")
            job.status = "done_with_errors"
            return

    from concurrent.futures import ThreadPoolExecutor

    refresh_item_map()  # 列表拉完之后再收一次，确保刚拉到的直链可用

    # ---- 缺直链兜底：重新翻该作者的作品列表换新地址，而不是去打「详情接口」----
    link_lock = threading.Lock()
    full_scanned: set[str] = set()  # 已翻完全列表还没找到的作者，不再重复翻

    # ---- 直链预取 ----
    # 批量任务里每个作品各自去翻页找地址太慢（一个作品要翻十几页、每页 0.35s），
    # 这正是「单个文件 20 MB/s、整体却只有 1.4 MB/s」的原因。
    # 这里**按这批作品真正需要的那几个作者，一直翻到把它们的 id 全找齐**（原来只翻
    # 第一页就收工，于是任务里第 21 个往后的作品全都没直链，下载时逐个去
    # refresh_links 翻页 —— 越往后要翻的页越多，表现就是「越下越慢」）。
    try:
        need_secs = {(job.authors.get(i) or {}).get("sec", "") for i in job.ids}
        need_secs.discard("")
        budget = 80                        # 最多预取这么多个作者，别把风控惹毛
        for sec in list(need_secs):
            if budget <= 0 or job.stop_flag:
                break
            budget -= 1
            missing = {i for i in job.ids
                       if (job.authors.get(i) or {}).get("sec", "") == sec
                       and i not in item_map}
            cursor, pages = 0, 0
            while missing and pages < 15 and not job.stop_flag:
                try:
                    page = fetch_works(sec, cursor)
                except Exception:  # noqa: BLE001
                    break
                batch = page.get("items") or []
                if not batch:
                    break
                for it in batch:
                    iid = it.get("id")
                    if iid:
                        if iid not in item_map:
                            item_map[iid] = it
                            id2sec[iid] = sec
                        missing.discard(iid)
                try:
                    c = WORKS_CACHE.get(sec)
                    if c:
                        known = {i.get("id") for i in (c.get("items") or [])}
                        add = [it for it in batch if it.get("id") not in known]
                        if add:
                            c["items"] = add + list(c.get("items") or [])
                            c["ts"] = time.time()
                            save_works_cache(sec)
                    else:
                        WORKS_CACHE[sec] = {"ts": time.time(), "items": list(batch), "v": WORKS_VER,
                                            "partial": bool(page.get("has_more"))}
                        save_works_cache(sec)
                except Exception:  # noqa: BLE001
                    pass
                pages += 1
                nxt = int(page.get("next_cursor") or 0)
                if not page.get("has_more") or not nxt or nxt == cursor:
                    break
                cursor = nxt
                time.sleep(0.25)
    except Exception:  # noqa: BLE001
        pass
    permanent: set[str] = set()  # 确定性失败（作品已删除/私密），不再浪费一轮重试

    def secs_of(target: set[str]) -> set[str]:
        secs = {id2sec[i] for i in target if i in id2sec}
        if not secs and job.list_sec:
            secs = {job.list_sec}
        if not secs and job.authors:            # 批量下载：按任务里带的 sec_uid 翻
            secs = {(job.authors.get(i) or {}).get("sec", "") for i in target}
            secs.discard("")
        if not secs and job.author:
            for a in load_authors():
                if a.get("nickname") == job.author and a.get("sec_uid"):
                    secs = {a["sec_uid"]}
                    break
        return secs

    def refresh_links(target: set[str], max_pages: int = 60, deep: bool = True) -> tuple[int, bool]:
        """把这些作品的最新直链从列表接口重新取回。

        翻页直到找齐 / 翻完 / 达到页数上限。返回 (找到个数, 列表接口是否顺畅)。
        ``deep`` 仅用于语义区分，向上限传参即可。
        """
        found, fetch_ok = 0, True
        with link_lock:
            for sec in secs_of(target):
                miss = {i for i in target if id2sec.get(i, sec) == sec}
                if not miss:
                    continue
                if sec in full_scanned:  # 之前已翻完过，直接跳过
                    continue
                cursor, pages, exhausted = 0, 0, False
                if job.source == "blog" and len(miss) == 1:
                    cursor = int(item_map.get(next(iter(miss)), {}).get("blog_cursor") or 0)
                while miss and pages < max_pages and not job.stop_flag:
                    try:
                        page = fetch_works(sec, cursor)
                    except Exception:  # noqa: BLE001
                        fetch_ok = False
                        break
                    page_items = page.get("items") or []
                    if not page_items:
                        # 空页不能一律当成「翻到底」：风控时接口会返回空壳，
                        # 一旦标了 full_scanned，这个作者后面的作品全被跳过，
                        # 逐个都报「不在该作者的可下载列表里」—— 看着像作品没了，
                        # 其实是列表没拉到。只有 has_more 明确为 False 才算真到底。
                        if page.get("has_more"):
                            fetch_ok = False
                        else:
                            exhausted = True
                        break
                    for it in page_items:
                        if it["id"] in miss:
                            item_map[it["id"]] = it
                            id2sec[it["id"]] = sec
                            miss.discard(it["id"])
                            found += 1
                    # 顺手塞进作品缓存：下载时能直接用列表里的直链，
                    # 不用每个作品再翻一次列表（那才是风控的主要来源）
                    try:
                        c = WORKS_CACHE.get(sec)
                        if c:
                            known = {i.get("id") for i in (c.get("items") or [])}
                            add = [it for it in page_items if it.get("id") not in known]
                            if add:
                                c["items"] = add + list(c.get("items") or [])
                                c["ts"] = time.time()
                                save_works_cache(sec)
                        else:
                            WORKS_CACHE[sec] = {"ts": time.time(),
                                                "items": list(page_items), "v": WORKS_VER,
                                                "partial": bool(page.get("has_more"))}
                            save_works_cache(sec)
                    except Exception:  # noqa: BLE001
                        pass
                    if not page.get("has_more"):
                        exhausted = True
                        break
                    cursor = page.get("next_cursor") or 0
                    pages += 1
                    time.sleep(0.35)
                if exhausted:
                    full_scanned.add(sec)
                if found:
                    c = WORKS_CACHE.get(sec)
                    if c:  # 顺带把缓存里的旧直链替换掉，并把新找到的追加进去
                        known = {i.get("id") for i in c.get("items", [])}
                        items = [item_map.get(i.get("id"), i) for i in c.get("items", [])]
                        for wid in target:
                            if wid not in known and wid in item_map and id2sec.get(wid) == sec:
                                items.append(item_map[wid])
                        c["items"] = items
                        save_works_cache(sec)
        return found, fetch_ok

    def author_hint(aweme_id: str) -> str:
        """这个作品该落哪个作者目录：批量任务带的作者名优先。"""
        return ((job.authors.get(aweme_id) or {}).get("author") or job.author or "").strip()

    def plan_for(aweme_id: str) -> tuple[dy.Media | None, bool]:
        """组装下载计划：列表直链 →（没有就补翻列表）→ 报错跳过。返回 (media, 是否来自列表)。

        不再回退「详情接口」：该接口对我们的请求长期静默 444/空响应，
        打它只会把「平台限流」误判进队列、触发无谓的长时间冷却。
        """
        media = media_from_cache(item_map.get(aweme_id, {}), author_hint(aweme_id))
        if media is not None:
            # 老的列表缓存没有 "li"（实况动图）这个键：图集补翻一次列表，
            # 否则早先缓存的作品下下来只有静帧。视频不受影响，不会多打请求。
            if media.kind == "images" and "li" not in (item_map.get(aweme_id) or {}):
                try:
                    refresh_links({aweme_id}, max_pages=6)
                    again = media_from_cache(item_map.get(aweme_id, {}),
                                             author_hint(aweme_id))
                    if again is not None:
                        return again, True
                except Exception:  # noqa: BLE001 - 补不到就按静帧下，不能因此失败
                    pass
            return media, True
        _found, fetch_ok = refresh_links({aweme_id}, max_pages=12)
        media = media_from_cache(item_map.get(aweme_id, {}), author_hint(aweme_id))
        if media is not None:
            return media, True
        if not fetch_ok:
            raise dy.DouyinError("拉取作品列表失败（平台风控或网络异常），稍后自动重试")
        raise dy.DouyinError("作品不在该作者的可下载列表里（可能已删除、仅自己可见或需要登录），已跳过")

    # 自适应限速：触发风控后所有线程统一冷却，多次触发则冷却时间递增
    throttle = {"until": 0.0, "hits": 0}
    job.throttle = throttle  # 供 /api/job 展示冷却剩余时间

    def is_risk_err(exc: Exception) -> bool:
        s = str(exc)
        return any(k in s for k in ("风控", "响应体为空", "静默", "444", "Access Denied",
                                    "Remote end closed", "Connection reset",
                                    "RemoteDisconnected"))

    def cool_down(reason: str) -> None:
        """触发风控：整体暂停，且每次重犯冷却更久（30s → 60s → 120s，最多 180s）。"""
        throttle["hits"] += 1
        secs = min(30 * (2 ** (throttle["hits"] - 1)), 180)
        throttle["until"] = max(throttle["until"], time.time() + secs)
        with job.lock:
            job.errors.append(f"触发平台限流（{reason[:40]}），全队暂停 {secs} 秒后继续…")

    switch_lock = threading.Lock()
    last_switch_try = {"t": 0.0}

    def maybe_switch_exit(reason: str) -> None:
        """下载被风控时顺手换一次出口。

        以前只有拉作品列表那条路会调 `_on_dy_block`，下载线程遇风控只 `cool_down`
        原地重试，所以表现成「一直卡在直连、怎么都不切节点」。这里补上：
        30 秒内只试一次，避免 3 个并发线程来回抖；已经在节点上就不再折腾。
        """
        if DY_EXIT["on"] or time.time() < DY_EXIT["cooldown_until"]:
            return
        now = time.time()
        with switch_lock:
            if now - last_switch_try["t"] < 30:
                return
            last_switch_try["t"] = now
        try:
            if _set_dy_exit(True, note="下载时被抖音风控，已自动切到代理节点"):
                print("[抖音出口] 下载遇到风控，已切到节点", flush=True)
        except Exception:  # noqa: BLE001
            pass

    def worker(aweme_id: str, slow: bool = False) -> None:
        if job.stop_flag:
            return
        # 冷却期内所有线程统一等待
        while True:
            wait = throttle["until"] - time.time()
            if wait <= 0:
                break
            if job.stop_flag:
                return
            time.sleep(min(wait, 2.0))
        with job.lock:
            job.items[aweme_id] = "downloading"
        try:
            # 优先用列表缓存里的直链下载（不碰风控最严的详情接口）
            media, from_cache = plan_for(aweme_id)
            # 列表接口不下发原声地址（music.play_url.url_list 是空的），
            # 只有勾了「音乐」时，才为这一条补一次详情请求把地址补上。
            if job.with_music and media is not None and not media.music_url:
                try:
                    det = dy.fetch_media(client, aweme_id)
                    if det and det.music_url:
                        media.music_url = det.music_url
                except Exception:  # noqa: BLE001  取不到就算了，作品照下
                    pass
            # 落点必须复用「已经存在的那个作者目录」。以前是直接拿 safe_filename(昵称) 拼，
            # 昵称里连写空格/全角空格被压成一个，就凭空造出第二个目录 ——
            # 旧目录里的作品认不出来，检查更新又把它们全当新的（下完再来一遍）。
            adir = resolve_author_dir(str(job.root), author_hint(aweme_id) or media.author or "未知作者")
            adir.mkdir(parents=True, exist_ok=True)
            # 命名：文案_YYYY-MM-DD HH.MM（例：秋天的第一杯奶茶_2026-11-17 01.01）
            # 视频 → 直接一个 mp4；图文 / live 图 → 建同名文件夹，图片放里面
            label = dy.safe_filename(media.desc, 60) or "无文案"
            when = time.strftime(NAME_TIME_FMT,
                                 time.localtime(media.create_time or time.time()))
            base = f"{label}_{when}"
            lay = "dir" if media.kind == "images" else "flat"
            stem = unique_stem(adir, base, lay)

            def mark_saved(files):
                """记进索引：文件名里已经没有作品 ID，下次靠这张表认「下过没」。"""
                rel = ""
                try:
                    if lay == "dir":
                        # 图集的作品单位是**文件夹**：来源也要记在文件夹上。
                        # 以前用 files[0]（01.jpeg），结果只有第一张算「雷达下载」，
                        # 作品档案里这条就退化成「1 张图、实况 1」。
                        rel = str((adir / stem).relative_to(job.root))
                    elif files:
                        rel = str(Path(files[0]["path"]).relative_to(job.root))
                    else:
                        rel = str((adir / stem).relative_to(job.root))
                except Exception:  # noqa: BLE001
                    rel = ""
                if rel:
                    saved_index_put(str(job.root), aweme_id, rel)
                    set_src(str(job.root), rel, getattr(job, "source", "") or "manual")
                try:
                    for f in (files or []):
                        fp = str(f.get("path") or "")
                        if fp and fp not in job.saved_files:
                            job.saved_files.append(fp)
                except Exception:  # noqa: BLE001
                    pass
                job.existing_ids.add(aweme_id)

            # 认重：先看索引（新命名），再兼容旧命名的「标题_ID」
            if aweme_id in job.existing_ids:
                with job.lock:
                    job.items[aweme_id] = "skipped"
                    job.skipped += 1
                    job.done += 1
                vp = _video_in_saved(adir, base, aweme_id)
                if vp and vp not in job.saved_files:
                    job.saved_files.append(vp)
                return
            if work_already_saved(adir, base, aweme_id):
                job.existing_ids.add(aweme_id)
                saved_index_put(str(job.root), aweme_id,
                                str((adir / base).relative_to(job.root))
                                if lay == "dir" else str((adir).relative_to(job.root)))
                with job.lock:
                    job.items[aweme_id] = "skipped"
                    job.skipped += 1
                    job.done += 1
                vp = _video_in_saved(adir, base, aweme_id)
                if vp and vp not in job.saved_files:
                    job.saved_files.append(vp)
                return
            res = dy.save_media(client, media, adir, with_cover=job.with_cover,
                                with_music=job.with_music, stem_override=stem,
                                layout=lay)
            # 封面失败不算作品失败：重试一次，仍失败只记警告
            cover_errs = [e for e in res["errors"] if "封面" in e]
            real_errs = [e for e in res["errors"] if "封面" not in e]
            # 直链带时效，过期后 CDN 会拒绝：重新翻列表换新地址再下一次（不碰详情接口）
            if real_errs and from_cache:
                try:
                    found, _ok = refresh_links({aweme_id}, max_pages=20)
                    if found:
                        m2 = media_from_cache(item_map.get(aweme_id, {}), author_hint(aweme_id))
                        if m2 is not None:
                            # 同一条作品换新直链重下，落点必须还是原来那个名字
                            res = dy.save_media(client, m2, adir, with_cover=job.with_cover,
                                                with_music=job.with_music,
                                                stem_override=stem, layout=lay)
                            media = m2
                            cover_errs = [e for e in res["errors"] if "封面" in e]
                            real_errs = [e for e in res["errors"] if "封面" not in e]
                except Exception:  # noqa: BLE001
                    pass  # 刷新也失败就保留原错误
            if cover_errs and not real_errs:
                try:
                    res2 = dy.save_media(client, media, adir, with_cover=True,
                                         with_music=False, stem_override=stem, layout=lay)
                    cover_errs = [e for e in res2["errors"] if "封面" in e]
                    got = sum(f["bytes"] for f in res2["files"])
                except Exception:  # noqa: BLE001
                    got = sum(f["bytes"] for f in res["files"])
                with job.lock:
                    job.bytes += got
                    job.items[aweme_id] = "done"
                    job.done += 1
                    if cover_errs:
                        job.errors.append(f"{aweme_id}: 封面下载失败（作品已存）")
                mark_saved(res2.get("files"))
            elif real_errs:
                with job.lock:
                    job.items[aweme_id] = "error"
                    job.errors.extend(f"{aweme_id}: {e}" for e in real_errs)
            else:
                with job.lock:
                    job.bytes += sum(f["bytes"] for f in res["files"])
                    job.items[aweme_id] = "done"
                    job.done += 1
                mark_saved(res["files"])
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            with job.lock:
                job.items[aweme_id] = "error"
                job.errors.append(f"{aweme_id}: {exc}")
            if ("不在该作者的可下载列表" in msg
                    or any(k in msg for k in ("Permission denied", "WinError 5", "Read-only file system"))):
                permanent.add(aweme_id)  # 作品不可下载或本地目录不可写，重试也不会改变结果
            elif is_risk_err(exc):
                cool_down(msg)
                maybe_switch_exit(msg)     # 顺手换个出口，别一直卡在直连上重试
        # 这个间隔以前是 0.35s，12 个作品光等待就吃掉 4 秒多。实测降到 0.1s
        # 吞吐从 4.7 → 7.7 MB/s（+64%），而且下载走的是 CDN 静态文件、
        # 不碰需要签名的接口，本来就不在风控视野里。
        # slow 模式是「已经被风控过」的降级档，仍然慢下来。
        time.sleep(1.2 if slow else 0.1)

    def run_round(slow: bool = False) -> None:
        """滑动窗口并发。

        以前是一次性把所有 pending 全 submit 给线程池，`with` 退出时 shutdown(wait=True)
        会把整批等完 —— 用户点「停止」之后进度条还一路走到 100%，看起来像按钮坏了。
        现在最多只让 width 个在跑，停止时最多等这几个当场下完。
        """
        pending = [i for i in job.ids if job.items.get(i) == "pending"]
        if not pending:
            return
        # 并发 3 → 5：作品普遍只有 1~4 MB，单个文件的耗时大头是「请求往返 +
        # TLS 握手」而不是带宽，多开几个同时跑才能把延迟藏起来。
        # 实测同一批 17 个作品：并发 3 = 7.7 MB/s，并发 5 = 11.1 MB/s。
        # 翻列表那条路（refresh_links）本来就有 link_lock 串行，并发高了也不会打爆接口。
        width = 1 if slow else 5
        it = iter(pending)
        pool = ThreadPoolExecutor(max_workers=width)
        running = []
        try:
            for _ in range(width):
                try:
                    running.append(pool.submit(worker, next(it), slow))
                except StopIteration:
                    break
            while running:
                if job.stop_flag:
                    break
                f = running.pop(0)
                try:
                    f.result()
                except Exception:  # noqa: BLE001
                    pass
                if job.stop_flag:
                    break
                try:
                    running.append(pool.submit(worker, next(it), slow))
                except StopIteration:
                    pass
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    run_round()
    # 失败项自动慢速重试两轮（风控通常是暂时的，降并发+拉长间隔）
    for _ in range(2):
        if job.stop_flag:
            break
        failed = [i for i in job.ids if job.items.get(i) == "error" and i not in permanent]
        if not failed:
            break
        with job.lock:
            job.errors.append(f"风控/失败项自动重试（{len(failed)} 个，冷却 25 秒后慢速续传）…")
            job.status = "cooling"
        time.sleep(25)
        # 直链会过期：列表缓存里存的是当时那份 CDN 地址，隔几天下就是 404
        # （实测 11-27 缓存的作品今天下，两个源全 404）。重试前先按列表接口
        # 换一批新地址，否则重试只是把同一个 404 再打一遍。
        try:
            refresh_links(set(failed), max_pages=6)
        except Exception:  # noqa: BLE001 - 换不到就按原地址重试
            pass
        with job.lock:
            job.status = "running"
            for i in failed:
                job.items[i] = "pending"
        run_round(slow=True)
    if job.stop_flag:
        job.status = "stopped"
    elif job.status in ("running", "cooling"):
        still_failed = any(v == "error" for v in job.items.values())
        job.status = "done_with_errors" if still_failed else "done"
        if not still_failed:
            job.errors.clear()  # 重试全部成功，清掉风控期间的临时报错
    # 任务收尾时服务端自己把下好的作品从「谁更新了」缓存里剔掉。
    # 以前全靠前端 `libTrackTick` 轮询发现「over」再调接口剔，中途刷新页面/切走标签
    # 跟踪就断了，缓存永远挂着那批「待下载」（用户说的「下完刷新还是会有」）。
    try:
        done_ids = [i for i, v in job.items.items() if v in ("done", "skipped")]
        if done_ids:
            r = drop_lib_updates(done_ids)
            if r.get("dropped"):
                print(f"[下载] 剔掉「谁更新了」缓存里 {r['dropped']} 个已下好的作品", flush=True)
    except Exception:  # noqa: BLE001
        pass
    save_download_jobs(force=True)


def start_job(ids: list[str], root: str, author: str, list_sec: str = "") -> Job:
    job = Job(ids, root, author, list_sec)
    JOBS[job.id] = job
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return job


# ---------------------------------------------------------------- 批量识别（多个主页）
# 一次贴多条主页链接 → 统一识别作者 → 分作者列出作品 → 勾选后下载。
# 一条链接出问题不影响其他链接；重复的链接/同一个作者的多个链接自动合并。

BATCH_MAX_LINKS = 30            # 一次最多 30 条，防止手滑贴几百条把接口打爆
BATCH_WORKS_CAP = 3000          # 单个作者最多载入多少作品（超大号翻不完就先到这儿）
BATCH_JOBS: dict[str, dict] = {}
BATCH_LAST_FILE = Path(__file__).resolve().parent / "batch_last.json"
_SEC_RAW_RE = re.compile(r"(MS4wLj[A-Za-z0-9_\-]{10,})")


def _batch_reason(msg: str) -> str:
    """把后端异常翻译成一眼能懂的原因（给界面展示）。"""
    t = (msg or "").strip()
    low = t.lower()
    if not t:
        return "未知错误"
    if "限流" in t or "444" in t:
        return "抖音限流，稍后单独重试这一条"
    if "未识别到作者" in t or "没解析出作者" in t:
        return "链接里找不到作者（搜索页/合集页不是主页链接）"
    if "未取到作者资料" in t:
        return "作者不存在，或主页已失效/注销"
    if "超时" in t or "timed out" in low or "timeout" in low:
        return "网络超时，检查网络或稍后重试"
    if "getaddrinfo" in low or "connection" in low or "ssl" in low:
        return "网络连不上抖音，检查网络/代理"
    return t[:80]


def _batch_key(url: str) -> str:
    """去重用的归一化 key：忽略协议、查询串、末尾斜杠。"""
    p = urlparse.urlparse((url or "").strip())
    return f"{(p.netloc or '').lower()}{(p.path or '').rstrip('/')}"


def batch_split(text: str) -> list[dict]:
    """把用户贴的一整段拆成「一条一个链接」的条目。

    - 一行里有多个链接就拆成多条
    - 行里没有链接但看着像 sec_uid（MS4wLj 开头）也认
    - 其余行标记为无效，单独列出来，不影响别的链接
    """
    out: list[dict] = []
    seen: dict[str, int] = {}
    lines = [ln.strip() for ln in (text or "").replace("\r", "\n").split("\n")]

    def push(raw: str, url: str) -> None:
        key = _batch_key(url)
        if key and key in seen:
            out.append({"raw": raw, "url": url, "status": "dup",
                        "reason": f"和第 {seen[key]} 条是同一个链接，已跳过",
                        "line": len(out) + 1})
        else:
            if key:
                seen[key] = len(out) + 1
            out.append({"raw": raw, "url": url, "status": "pending", "reason": "",
                        "line": len(out) + 1})

    for ln in lines:
        if not ln:
            continue
        urls = [u for u in dy.URL_RE.findall(ln) if "douyin.com" in u]
        if urls:
            for u in urls:
                push(u, u)
            continue
        m = _SEC_RAW_RE.search(ln)
        if m:
            push(ln, f"{dy.DOMAIN}user/{m.group(1)}")
            continue
        others = dy.URL_RE.findall(ln)
        if others:
            reason = "不是抖音链接（本功能只处理抖音）"
        else:
            reason = "这一行里没有链接，也不是抖音号 ID"
        out.append({"raw": ln[:120], "url": "", "status": "invalid",
                    "reason": reason, "line": len(out) + 1})

    if len(out) > BATCH_MAX_LINKS:
        for e in out[BATCH_MAX_LINKS:]:
            e["status"] = "invalid"
            e["reason"] = f"超过单次上限 {BATCH_MAX_LINKS} 条，这次先不处理"
        out = out[:BATCH_MAX_LINKS]
    return out


def _batch_slim(w: dict) -> dict:
    """给浏览器的瘦身版作品（不带媒体直链，几百个也不卡）。"""
    return {
        "id": w.get("id", ""),
        "kind": w.get("kind") or "video",
        "desc": (w.get("desc") or "")[:80],
        "cover": w.get("cover") or "",
        "create_time": int(w.get("create_time") or 0),
        "img_count": int(w.get("img_count") or 0),
        "duration_ms": int(w.get("duration_ms") or 0),
        "size": int(w.get("size") or 0),
    }


def _cache_batch_group(g: dict) -> None:
    """把已抓到的作品写进作品列表缓存，下载时直接有直链可用。

    标 partial 的缓存是「还没翻完」的，单作者页会当成没有缓存重新拉全，
    不会被半截列表骗过去。
    """
    try:
        WORKS_CACHE[g["sec"]] = {
            "ts": time.time(),
            "items": list(g["works"]),
            "v": WORKS_VER,
            "partial": bool(g.get("_more")),
        }
        save_works_cache(g["sec"])
    except Exception:  # noqa: BLE001
        pass


def run_batch_identify(job: dict, seed: dict | None = None) -> None:
    """逐条识别 → 按作者分组 → 补全作品。

    seed 是「已经识别好的作者」，重试失败链接时传进来：这样重试命中的如果还是老作者，
    会正常合并进原有分组，不会冒出一个重复的作者卡。
    """
    seen_sec: dict[str, dict] = dict(seed or {})
    risk_streak = 0
    entries = job["entries"]
    try:
        # ---- 第一阶段：逐条识别作者 + 先拿第一页作品，让结果尽快出现 ----
        for i, ent in enumerate(entries):
            if job.get("stop"):
                job["status"] = "stopped"
                job["msg"] = "已停止识别，已经识别出来的作者都保留着"
                return
            job["checked"] = i + 1
            if ent["status"] != "pending":
                continue
            job["current"] = ent["raw"][:80]
            job["msg"] = f"正在识别第 {i + 1}/{len(entries)} 条…"
            try:
                info = identify_author(ent["url"])
            except Exception as exc:  # noqa: BLE001
                s = str(exc)
                ent["status"] = "invalid"
                ent["reason"] = _batch_reason(s)
                if "v.douyin.com" in (ent.get("url") or "") and "未识别到作者" in s:
                    ent["reason"] = "短链打不开或已失效（把完整分享文案粘进来再试）"
                if _is_risk_block(exc) or "限流" in s:
                    risk_streak += 1
                    if risk_streak >= 3:
                        job["status"] = "error"
                        job["msg"] = "抖音连续限流 3 次，先停一下；已经识别出来的作者都还在下面"
                        return
                    time.sleep(3.0)
                else:
                    risk_streak = 0
                continue
            risk_streak = 0
            sec = (info.get("sec_uid") or "").strip()
            if not sec:
                ent["status"] = "invalid"
                ent["reason"] = "没解析出作者 ID"
                continue
            ent["sec"] = sec
            g = seen_sec.get(sec)
            if g:                                  # 同一个作者的另一个链接 → 合并
                ent["status"] = "merged"
                ent["reason"] = f"和「{g['name']}」是同一个作者，已合并"
                g["links"].append(ent["raw"])
                job["merged"] += 1
                continue
            g = {
                "sec": sec,
                "name": info.get("nickname") or "未知作者",
                "avatar": info.get("avatar") or "",
                "signature": info.get("signature") or "",
                "aweme_count": int(info.get("aweme_count") or 0),
                "links": [ent["raw"]],
                "works": [],
                "loaded": 0,
                "status": "loading",
                "err": "",
                "_cursor": 0,
                "_more": True,
            }
            seen_sec[sec] = g
            job["groups"].append(g)
            ent["status"] = "ok"
            job["rev"] += 1
            try:
                page = fetch_works(sec, 0)
                g["works"].extend(page["items"])
                g["loaded"] = len(g["works"])
                g["_cursor"] = page.get("next_cursor") or 0
                g["_more"] = bool(page.get("has_more"))
                _cache_batch_group(g)
            except Exception as exc:  # noqa: BLE001
                g["err"] = _batch_reason(str(exc))
            job["rev"] += 1
            time.sleep(0.3)

        if not job["groups"]:
            job["status"] = "error"
            job["msg"] = "一条都没识别成功，看看下面的失败原因"
            return

        # ---- 第二阶段：把每个作者没翻完的作品补齐（边翻边追加）----
        job["status"] = "loading"
        for g in job["groups"]:
            if job.get("stop"):
                job["status"] = "stopped"
                job["msg"] = "已停止，已载入的作品都保留着"
                return
            while g.get("_more") and len(g["works"]) < BATCH_WORKS_CAP:
                job["msg"] = f"正在载入「{g['name']}」的作品… 已有 {len(g['works'])} 个"
                if job.get("stop"):
                    break
                try:
                    page = fetch_works(g["sec"], g.get("_cursor") or 0)
                except Exception as exc:  # noqa: BLE001
                    g["err"] = _batch_reason(str(exc))
                    break
                items = page.get("items") or []
                if not items:
                    g["_more"] = False
                    break
                g["works"].extend(items)
                g["loaded"] = len(g["works"])
                job["rev"] += 1
                g["_more"] = bool(page.get("has_more"))
                g["_cursor"] = page.get("next_cursor") or 0
                if not g["_more"]:
                    break
                time.sleep(0.35)
            g["status"] = "error" if g["err"] else "ok"
            if g.get("_more") and not g["err"]:
                g["status"] = "capped"
                g["err"] = f"作品太多，这次先载入 {len(g['works'])} 个"
            g.pop("_cursor", None)
            _cache_batch_group(g)
            g.pop("_more", None)
            g["loaded"] = len(g["works"])
            job["rev"] += 1

        ok = sum(1 for g in job["groups"] if g["status"] in ("ok", "capped"))
        bad = [e for e in entries if e["status"] in ("invalid", "dup")]
        job["status"] = "done"
        job["msg"] = f"识别完成：{len(job['groups'])} 个作者 / 共 {sum(len(g['works']) for g in job['groups'])} 个作品"
        if bad:
            job["msg"] += f"；另有 {len(bad)} 条链接没识别成功 —— 原因在下面红框里，多半是风控/超时，点「重试」再来一次就行"
        elif ok < len(job["groups"]):
            job["msg"] += f"（{len(job['groups']) - ok} 个作者的作品没载全，见其提示）"
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["msg"] = f"批量识别中断：{exc}"
    finally:
        job["current"] = ""
        job["finished"] = time.time()
        try:
            _save_batch_last(job)
        except Exception:  # noqa: BLE001
            pass


def _save_batch_last(job: dict) -> None:
    """把这次批量识别结果存一份，重启/刷新后还能看（作品直链在 works_cache 里）。"""
    total = sum(len(g["works"]) for g in job["groups"])
    if not job["groups"] or total > 8000:
        return
    data = {
        "ts": time.time(),
        "merged": job["merged"],
        "entries": [{k: e.get(k, "") for k in ("raw", "status", "reason", "line")}
                    for e in job["entries"]],
        "groups": [{
            "sec": g["sec"], "name": g["name"], "avatar": g["avatar"],
            "signature": g["signature"], "aweme_count": g["aweme_count"],
            "status": g["status"], "err": g["err"], "links": len(g["links"]),
            "works": [_batch_slim(w) for w in g["works"]],
        } for g in job["groups"]],
    }
    BATCH_LAST_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def batch_last() -> dict:
    """上次的批量识别结果（6 小时内有效）。"""
    try:
        if not BATCH_LAST_FILE.is_file():
            return {}
        d = json.loads(BATCH_LAST_FILE.read_text(encoding="utf-8"))
        if time.time() - float(d.get("ts") or 0) > 6 * 3600:
            return {}
        return d
    except Exception:  # noqa: BLE001
        return {}


def start_batch_identify(text: str) -> dict:
    entries = batch_split(text)
    if not entries:
        raise dy.DouyinError("没有从输入里找到抖音链接")
    # 同一时间只跑一个批量识别：新的一次会先把上一次停掉，免得两边同时打接口
    for old in BATCH_JOBS.values():
        if old.get("status") in ("identifying", "loading"):
            old["stop"] = True
    job = {
        "id": uuid.uuid4().hex[:12],
        "status": "identifying",
        "msg": "开始识别…",
        "entries": entries,
        "groups": [],
        "merged": 0,
        "checked": 0,
        "rev": 0,
        "stop": False,
        "started": time.time(),
        "finished": 0,
        "current": "",
        "lock": threading.Lock(),
    }
    BATCH_JOBS[job["id"]] = job
    threading.Thread(target=run_batch_identify, args=(job,), daemon=True).start()
    # 顺手清掉太老的批量任务，避免常驻内存越攒越多
    for k, v in list(BATCH_JOBS.items()):
        if time.time() - v.get("started", 0) > 7200 and v["status"] in ("done", "error", "stopped"):
            BATCH_JOBS.pop(k, None)
    return {"id": job["id"], "total": len(entries)}


def batch_status(job_id: str) -> dict:
    job = BATCH_JOBS.get(job_id)
    if not job:
        return {"error": "这个批量任务已经不在了（服务可能重启过），重新识别一次即可"}
    groups = []
    for g in job["groups"]:
        groups.append({
            "sec": g["sec"], "name": g["name"], "avatar": g["avatar"],
            "signature": g["signature"], "aweme_count": g["aweme_count"],
            "loaded": len(g["works"]), "status": g["status"], "err": g["err"],
            "links": len(g["links"]),
        })
    return {
        "id": job_id,
        "status": job["status"],
        "msg": job["msg"],
        "elapsed": round(time.time() - job["started"], 1),
        "checked": job["checked"],
        "total": len(job["entries"]),
        "merged": job["merged"],
        "current": job.get("current") or "",
        "groups": groups,
        "entries": [{"raw": e["raw"], "status": e["status"], "reason": e["reason"],
                     "line": e.get("line"),
                     "retryable": e["status"] == "invalid" and bool(e.get("url"))}
                    for e in job["entries"]],
    }


def retry_batch_failed(job_id: str) -> dict:
    """只重跑上次没成功的链接。

    批量识别失败基本都是临时的（风控 444、短链超时），重跑一次往往就过了，
    没必要让用户把整段文案重新粘一遍、已经识别好的作者再识别一遍。
    """
    job = BATCH_JOBS.get(job_id)
    if not job:
        raise dy.DouyinError("这批识别结果已经过期了（服务重启过？），重新贴链接识别一次")
    if job.get("status") in ("identifying", "loading"):
        raise dy.DouyinError("这批还在跑，等它跑完再点「重试」")
    todo = [e for e in job["entries"] if e["status"] == "invalid" and e.get("url")]
    if not todo:
        raise dy.DouyinError("没有可以重试的链接了（失败的都不是链接，或者已经都成功了）")
    for e in todo:
        e["status"] = "pending"
        e["reason"] = ""
    job["status"] = "identifying"
    job["msg"] = f"正在重试 {len(todo)} 条失败的链接…"
    job["checked"] = 0
    job["stop"] = False
    threading.Thread(target=run_batch_identify,
                     args=(job, {g["sec"]: g for g in job["groups"]}),
                     daemon=True).start()
    return {"id": job_id, "retry": len(todo)}


def batch_works(job_id: str, sec: str, since: int = 0) -> dict:
    job = BATCH_JOBS.get(job_id)
    if not job:
        return {"error": "任务已失效，请重新识别"}
    g = next((x for x in job["groups"] if x["sec"] == sec), None)
    if not g:
        return {"error": "找不到这个作者"}
    items = [_batch_slim(w) for w in g["works"][max(0, int(since)):]]
    return {"sec": sec, "total": len(g["works"]), "status": g["status"],
            "err": g["err"], "items": items}


def batch_stop(job_id: str) -> dict:
    job = BATCH_JOBS.get(job_id)
    if job:
        job["stop"] = True
    return {"ok": True}


def busy_work_ids() -> set[str]:
    """正在下载中的作品 id。两个任务并行下同一批作品会抢同一个 .part 文件（WinError 32）。"""
    busy: set[str] = set()
    for j in list(JOBS.values()):
        try:
            if j.status in ("running", "listing", "cooling"):
                busy.update(j.ids)
        except Exception:  # noqa: BLE001
            continue
    return busy


def start_batch_download(tasks: list[dict], root: str, auto: bool = False,
                         with_cover: bool = False, with_music: bool = False,
                         source: str = "manual") -> Job:
    """批量下载：一个作品一个文件夹，放在 <保存目录>/<作者>/<标题_作品ID>/ 下。"""
    clean: list[dict] = []
    seen: set[str] = set()
    for t in tasks or []:
        i = str(t.get("id") or "").strip()
        if not i or i in seen:
            continue
        seen.add(i)
        clean.append({"id": i,
                      "sec": str(t.get("sec") or "").strip(),
                      "author": str(t.get("author") or "").strip()})
    if not clean:
        raise dy.DouyinError("没有选中任何作品")
    root = (root or "").strip()
    if not root:
        raise dy.DouyinError("请先选择下载目录")
    try:
        root_path = Path(root).expanduser()
        root_path.mkdir(parents=True, exist_ok=True)
        if not root_path.is_dir() or not os.access(root_path, os.W_OK):
            raise OSError("目录没有写入权限")
    except OSError as exc:
        raise dy.DouyinError(f"下载目录不可用：{root}（{exc}）。请重新选择保存位置") from exc
    root = str(root_path)
    # 同一批作品已经在下载了就别再开一个任务，否则两边会互相抢文件
    busy = busy_work_ids()
    fresh = [t for t in clean if t["id"] not in busy]
    dropped = len(clean) - len(fresh)
    if not fresh:
        raise dy.DouyinError(
            f"这 {len(clean)} 个作品正在下载中，等这一批跑完再点（同时开两个任务会抢同一个文件）")
    job = Job([t["id"] for t in fresh], root, "",
              authors={t["id"]: t for t in fresh}, layout="dir",
              with_cover=with_cover, with_music=with_music, source=source)
    job.dropped = dropped
    job.auto = bool(auto)          # 关注页「提交任务」来的，列表里标「自动」
    JOBS[job.id] = job
    job.worker = threading.Thread(target=run_job, args=(job,), daemon=True)
    job.worker.start()
    return job


def _prepare_follow_download(job: Job, users: list[dict], limit: int,
                             want_video: bool, want_image: bool, skip: bool) -> None:
    try:
        existing = scanned_ids(job.root) if skip else set()
        need = 0 if limit >= 100000 else min(limit * 2 + 20, 300)
        lists: list[list[dict]] = [[] for _ in users]
        from concurrent.futures import ThreadPoolExecutor

        def load_one(index: int) -> None:
            u = users[index]
            lists[index] = works_all(u["sec"], limit=need).get("items") or []

        with ThreadPoolExecutor(max_workers=min(3, len(users))) as pool:
            futures = [pool.submit(load_one, i) for i in range(len(users))]
            for i, future in enumerate(futures):
                if job.stop_flag:
                    job.status = "stopped"
                    return
                future.result()
                job.current = f"正在读取作品列表 {i + 1}/{len(users)}"

        tasks = []
        for i, u in enumerate(users):
            picked = sorted(lists[i], key=lambda it: it.get("create_time") or 0,
                            reverse=True)[:limit]
            for item in picked:
                is_image = item.get("kind") in ("images", "image")
                if is_image and not want_image:
                    continue
                if not is_image and not want_video:
                    continue
                wid = str(item.get("id") or "")
                if not wid or wid in existing:
                    continue
                tasks.append({"id": wid, "sec": u["sec"], "author": u.get("author") or ""})

        busy = busy_work_ids()
        fresh = [t for t in tasks if t["id"] not in busy]
        job.dropped = len(tasks) - len(fresh)
        job.existing_count = sum(
            1 for items in lists for item in items if str(item.get("id") or "") in existing)
        if not fresh:
            job.total = 0
            job.items = {}
            job.status = "done"
            job.current = "没有需要下载的新作品" if skip else "没有匹配的作品"
            return

        job.ids = [t["id"] for t in fresh]
        job.items = {t["id"]: "pending" for t in fresh}
        job.total = len(fresh)
        job.authors = {t["id"]: t for t in fresh}
        job.current = ""
        job.status = "running"
        for u in users:
            if u.get("uid"):
                try:
                    following_edit(u["uid"], submitted=True)
                except Exception:  # noqa: BLE001
                    pass
        run_job(job)
    except Exception as exc:  # noqa: BLE001
        job.errors.append(f"准备下载任务失败：{exc}")
        job.current = ""
        job.status = "done_with_errors"


def start_follow_download(users: list[dict], root: str, limit: int,
                          want_video: bool, want_image: bool, skip: bool,
                          with_cover: bool = False, with_music: bool = False) -> Job:
    clean = []
    seen = set()
    for u in users or []:
        sec = str(u.get("sec") or "").strip()
        if not sec or sec in seen:
            continue
        seen.add(sec)
        clean.append({"uid": str(u.get("uid") or "").strip(), "sec": sec,
                      "author": str(u.get("author") or "").strip()})
    if not clean:
        raise dy.DouyinError("没有找到可提交的作者")
    if not want_video and not want_image:
        raise dy.DouyinError("至少选一种内容类型")
    root = (root or "").strip()
    if not root:
        raise dy.DouyinError("请先选择下载目录")
    try:
        root_path = Path(root).expanduser()
        root_path.mkdir(parents=True, exist_ok=True)
        if not root_path.is_dir() or not os.access(root_path, os.W_OK):
            raise OSError("目录没有写入权限")
    except OSError as exc:
        raise dy.DouyinError(f"下载目录不可用：{root}（{exc}）。请重新选择保存位置") from exc

    job = Job([], str(root_path), "", authors={}, layout="dir",
              with_cover=with_cover, with_music=with_music, source="follow")
    job.status = "listing"
    job.total = 0
    job.auto = True
    job.current = "正在准备作品列表…"
    job.dropped = 0
    job.existing_count = 0
    JOBS[job.id] = job
    job.worker = threading.Thread(
        target=_prepare_follow_download,
        args=(job, clean, max(1, min(100000, int(limit))), want_video, want_image, skip),
        daemon=True)
    job.worker.start()
    return job


# ---------------------------------------------------------------- 作者历史

AUTHORS_FILE = Path(__file__).resolve().parent / "authors.json"


def load_authors() -> list[dict]:
    try:
        if AUTHORS_FILE.is_file():
            data = json.loads(AUTHORS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, list):
                return data
    except Exception:  # noqa: BLE001
        pass
    return []


def save_authors(authors: list[dict]) -> None:
    try:
        AUTHORS_FILE.write_text(
            json.dumps(authors, ensure_ascii=False, indent=1), encoding="utf-8")
    except OSError:
        pass


def add_author(info: dict) -> None:
    """识别成功后记入历史（按 sec_uid 去重，最新在前，最多 30 个）。"""
    authors = load_authors()
    authors = [a for a in authors if a.get("sec_uid") != info.get("sec_uid")]
    authors.insert(0, {
        "sec_uid": info["sec_uid"],
        "nickname": info.get("nickname", ""),
        "avatar": info.get("avatar", ""),
        "aweme_count": info.get("aweme_count", 0),
        "added_at": int(time.time()),
    })
    save_authors(authors[:30])


def del_author(sec_uid: str) -> None:
    authors = [a for a in load_authors() if a.get("sec_uid") != sec_uid]
    save_authors(authors)


# ---------------------------------------------------------------- 设置（记住上次下载位置）

SETTINGS_FILE = Path(__file__).resolve().parent / "settings.json"


def load_settings() -> dict:
    try:
        if SETTINGS_FILE.is_file():
            s = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
            if isinstance(s, dict):
                return s
    except Exception:  # noqa: BLE001
        pass
    # 第一次运行（没有 settings.json）：存到当前用户的「视频」目录下。
    # 以前默认 C:/ + douyin —— 普通用户对 C: 根目录没写权限，下载直接失败，
    # 而且谁也不想把几百 GB 视频堆在系统盘根目录。
    base = None
    for cand in (Path.home() / "Videos", Path.home() / "Downloads", Path.home()):
        if cand.is_dir():
            base = cand
            break
    if base is None:
        return {"drive": "C:/", "subdir": "douyin", "proxy": ""}
    drive = base.drive.replace("\\", "/") + "/" if base.drive else str(base).replace("\\", "/")
    sub = base.relative_to(base.anchor).as_posix() if base.anchor else ""
    sub = (sub + "/douyin").strip("/") if sub else "douyin"
    return {"drive": drive, "subdir": sub, "proxy": ""}


# 下载画质：前端下拉的值 → choose_video 的 spec
VIDEO_QUALITIES = {
    "best": "最高画质（自动）",
    "1080": "1080p",
    "720": "720p",
    "480": "480p",
    "best-h264": "最高画质 · H.264 兼容",
}


def _video_quality() -> str:
    q = str(load_settings().get("video_quality") or "best").strip()
    return q if q in VIDEO_QUALITIES else "best"


def set_video_quality(q: str) -> dict:
    """切换下载画质。已缓存的作品直链是按旧画质选的，所以要一并清掉。"""
    q = (q or "best").strip()
    if q not in VIDEO_QUALITIES:
        raise dy.DouyinError("不支持的画质选项")
    cur = load_settings()
    cur["video_quality"] = q
    try:
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        raise dy.DouyinError(f"保存设置失败：{exc}") from exc
    # 清空作品列表缓存（含磁盘），下次取列表就按新画质重新解析
    try:
        WORKS_CACHE.clear()
        for f in WORKS_DIR.glob("*.json"):
            f.unlink(missing_ok=True)
    except OSError:
        pass
    return {"ok": True, "quality": q, "label": VIDEO_QUALITIES[q]}


def dedupe_subdir(drive: str, subdir: str) -> str:
    """子目录和磁盘重复时才折叠。

    「磁盘=/、子目录=Users/me/Downloads/douyin」是**合法**写法，拼出来正好是绝对路径；
    但「磁盘=/Users/me/Downloads、子目录=Users/me/Downloads/douyin」会拼成
    /Users/me/Downloads/Users/me/Downloads/douyin —— 这种才需要把子目录收成最后一段。
    """
    s = (subdir or "").strip().replace("\\", "/").strip("/")
    if not s:
        return ""
    d_parts = [x for x in (drive or "").replace("\\", "/").split("/") if x]
    s_parts = [x for x in s.split("/") if x]
    if not d_parts:
        return "/".join(s_parts)
    # 子目录以磁盘路径开头 = 重复
    if s_parts[:len(d_parts)] == d_parts:
        return s_parts[-1]
    # 子目录包含磁盘的末两段也算重复（大小写不敏感）
    tail = [x.lower() for x in d_parts[-2:]] if len(d_parts) >= 2 else []
    if tail and [x.lower() for x in s_parts[:len(tail)]] == tail:
        return s_parts[-1]
    return "/".join(s_parts)


def normalize_settings() -> None:
    """启动时纠正「磁盘+子目录」真正重复的历史设置，并写回。"""
    try:
        cur = load_settings()
        drive = str(cur.get("drive") or "")
        raw = str(cur.get("subdir") or "")
        fixed = dedupe_subdir(drive, raw)
        if raw != fixed:
            cur["subdir"] = fixed
            SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def save_settings(drive: str, subdir: str, proxy: str | None = None) -> None:
    subdir = dedupe_subdir(drive, subdir)
    try:
        cur = load_settings()
        cur.update({"drive": drive, "subdir": subdir})
        if proxy is not None:
            cur["proxy"] = (proxy or "").strip()
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def mkdirs(path: str) -> dict:
    """按输入的路径新建文件夹（「新建」按钮用）。只允许写盘符下的路径，防止手滑写到奇怪的地方。"""
    p = (path or "").strip().replace("\\", "/").rstrip("/")
    if not re.match(r"^[A-Za-z]:/", p):
        raise dy.DouyinError("路径要以盘符开头，例如 I:/douyin/直播")
    try:
        Path(p).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise dy.DouyinError(f"建不了这个目录：{exc}") from exc
    return {"ok": True, "path": p}


def save_live_root(path: str) -> None:
    """单独记住「直播录制存到哪」（和下载目录互不干扰）。"""
    try:
        cur = load_settings()
        cur["live_root"] = (path or "").strip()
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


# 让「浏览…」按钮弹系统自带的选目录窗口。单独起一个解释器去弹：
# 一是避免 Tk 在服务线程里出问题拖垮服务，二是精简版 Python（没装 tkinter）也能用系统那个。
_PICK_CODE = (
    "import sys, tkinter as tk\n"
    "from tkinter import filedialog\n"
    "init = sys.argv[1] if len(sys.argv) > 1 and sys.argv[1] else None\n"
    "root = tk.Tk(); root.withdraw(); root.attributes('-topmost', True)\n"
    "p = filedialog.askdirectory(parent=root, title='选择保存到哪个文件夹',\n"
    "                            initialdir=init, mustexist=False)\n"
    "root.destroy()\n"
    "sys.stdout.write(p.replace('\\\\', '/'))\n"
)
_PICK_LOCK = threading.Lock()
_TK_PY: str | None = None


def _tk_python() -> str:
    """找一个自带 tkinter 的解释器。"""
    global _TK_PY
    if _TK_PY is not None:
        return _TK_PY
    for exe in (sys.executable, "py", "python"):
        try:
            args = ([exe, "-3"] if exe == "py" else [exe]) + ["-c", "import tkinter; print(tkinter.TkVersion)"]
            r = subprocess.run(args, capture_output=True, timeout=25,
                               creationflags=0x08000000 if os.name == "nt" else 0)
            if r.returncode == 0:
                _TK_PY = exe
                break
        except Exception:  # noqa: BLE001
            continue
    else:
        _TK_PY = ""
    return _TK_PY


def pick_folder(initial: str = "") -> dict:
    """弹一个系统「选择文件夹」窗口，返回用户选中的绝对路径（记成 / 分隔）。"""
    exe = _tk_python()
    if not exe:
        raise dy.DouyinError("这台电脑上的 Python 没带 tkinter，弹不出选择窗口 —— 直接把路径打在输入框里就行（例如 I:/douyin/直播）")
    if not _PICK_LOCK.acquire(timeout=0.2):
        raise dy.DouyinError("已经有一个选择窗口开着了，先把它关掉")
    try:
        args = [exe, "-3"] if exe == "py" else [exe]
        # 窗口要等用户操作，给足时间；-c 后面跟初始目录
        r = subprocess.run(args + ["-c", _PICK_CODE, initial or ""],
                           capture_output=True, timeout=180,
                           creationflags=0x08000000 if os.name == "nt" else 0)
        path = (r.stdout or b"").decode("utf-8", "ignore").strip()
        return {"path": path, "cancel": not path}
    except Exception as exc:  # noqa: BLE001
        raise dy.DouyinError(f"打开选择窗口失败：{exc}") from exc
    finally:
        _PICK_LOCK.release()


def browse_dir(path: str = "") -> dict:
    """列一个目录下的子文件夹（给前端的「选择目录」弹窗用，不依赖系统文件对话框）。"""
    path = (path or "").strip()
    if not path:
        roots = [d["root"] for d in list_drives()]
        return {"path": "", "parent": "", "dirs": [], "roots": roots}
    p = Path(path).expanduser()
    try:
        p = p.resolve()
    except OSError:
        pass
    if not p.is_dir():
        # 目录不存在：退回上一级
        p = p.parent if p.parent != p else Path("/")
    dirs = []
    try:
        with os.scandir(p) as it:
            for e in it:
                try:
                    if not e.is_dir():
                        continue
                except OSError:
                    continue
                nm = e.name
                if nm.startswith(".") or nm in ("node_modules", "__pycache__"):
                    continue
                dirs.append({"name": nm, "path": str(Path(e.path))})
    except OSError as exc:
        raise dy.DouyinError(f"读不了这个目录：{exc}") from exc
    dirs.sort(key=lambda x: x["name"].lower())
    parent = str(p.parent) if p.parent != p else ""
    return {"path": str(p), "parent": parent, "dirs": dirs[:500], "total": len(dirs)}


def set_proxy(proxy: str) -> dict:
    """切换下载器出口代理（例如 http://127.0.0.1:58012），改完重建客户端。"""
    global _client
    proxy = (proxy or "").strip()
    cur = load_settings()
    cur["proxy"] = proxy
    try:
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass
    with _client_lock:
        _client = None
    DY_EXIT.update(on=False, node="", until=0.0, fails=0, note="")
    get_client()  # 重建客户端（带上新代理）
    ok, msg = True, "已切换为直连" if not proxy else f"已走代理 {proxy}"
    # 用「作品列表接口」实测：下载走的就是这条路（详情接口已被平台长期拦截，拿它测没意义）
    try:
        got, detail = _probe_list()
        ok = got
        msg += f"，测试{'成功' if got else '失败'}（{detail}）"
    except Exception as exc:  # noqa: BLE001
        ok = False
        msg += f"，但测试失败：{str(exc)[:80]}"
    return {"ok": ok, "proxy": proxy, "message": msg}


def _probe_aweme_id() -> str:
    for c in WORKS_CACHE.values():
        if c.get("items"):
            return c["items"][0]["id"]
    return ""


def _probe_sec() -> str:
    """挑一个作者用来实测接口（优先作者历史，其次作品缓存）。"""
    for a in load_authors():
        if a.get("sec_uid"):
            return a["sec_uid"]
    for sec in WORKS_CACHE:
        return sec
    return ""


def _probe_list() -> tuple[bool, str]:
    """实测作品列表接口 + 直链是否齐全（这才是真正的下载通路）。"""
    sec = _probe_sec()
    if not sec:
        return False, "还没有添加过作者，无法实测，请先添加一个作者主页"
    t0 = time.time()
    page = fetch_works(sec, 0)
    items = page.get("items") or []
    if not items:
        return False, "接口通了但返回 0 条作品（可能被限流或有隐私限制）"
    link_ok = any(it.get("v") or it.get("i") for it in items)
    return True, f"{len(items)} 条 / {time.time()-t0:.1f}s / 直链{'完整' if link_ok else '缺失'}"


# 常见本地代理端口（Clash/V2Ray/FlClash 等）
PROXY_PORTS = (7890, 7891, 7897, 10808, 10809, 1080, 47890, 8889, 2080, 20171)


def scan_proxies() -> dict:
    """探测本机正在工作的代理端口，返回可用列表（含出口 IP）。"""
    import socket

    found: list[dict] = []

    def check(port: int) -> None:
        s = socket.socket()
        s.settimeout(0.4)
        try:
            s.connect(("127.0.0.1", port))
        except OSError:
            return
        finally:
            s.close()
        url = f"http://127.0.0.1:{port}"
        try:
            opener = urlrequest.build_opener(
                urlrequest.ProxyHandler({"http": url, "https": url}))
            with opener.open("http://myip.ipip.net", timeout=5) as r:
                info = r.read().decode("utf-8", "ignore").strip().replace("\n", " ")
            found.append({"port": port, "proxy": url, "info": info[:90], "ok": True})
        except Exception as exc:  # noqa: BLE001
            found.append({"port": port, "proxy": url, "ok": False,
                          "info": f"端口开着但不通：{str(exc)[:50]}"})

    threads = [threading.Thread(target=check, args=(p,)) for p in PROXY_PORTS]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=8)
    found.sort(key=lambda d: (not d["ok"], d["port"]))
    return {"ports": found}


def diagnose(root: str = "") -> dict:
    """一键自检：客户端、作品列表接口、登录态、目标目录可写性、当前任务。"""
    out: list[dict] = []

    def add(name: str, ok: bool, msg: str) -> None:
        out.append({"name": name, "ok": ok, "msg": msg})

    # 1) 客户端与代理
    st = load_settings()
    proxy = (st.get("proxy") or "").strip()
    add("客户端", True, f"代理={proxy or '直连'}")
    client = get_client()  # 触发 Cookie 载入，后面的登录态判断才准
    # 2) 作品列表接口实测（下载走的就是这条路：列表里直接带最高画质直链）
    try:
        got, detail = _probe_list()
        add("作品列表接口", got, detail)
    except Exception as exc:  # noqa: BLE001
        add("作品列表接口", False, f"{str(exc)[:100]}")
    # 3) 登录态
    has_cookie = bool((_cookie or "").strip())
    add("登录 Cookie", has_cookie,
        f"已保存（{_nickname or '未校验昵称'}）" if has_cookie else "未登录（游客模式，部分接口受限）")
    # 4) 目标目录可写
    if root:
        try:
            p = Path(root)
            p.mkdir(parents=True, exist_ok=True)
            t = p / ".write_test"
            t.write_text("ok", encoding="utf-8")
            t.unlink()
            add("下载目录", True, f"可写：{root}")
        except Exception as exc:  # noqa: BLE001
            add("下载目录", False, f"{root} 不可写：{str(exc)[:70]}")
    # 5) 当前任务
    live = [j for j in JOBS.values() if j.status in ("running", "listing", "cooling")]
    if live:
        j = live[-1]
        add("下载任务", True, f"进行中 {j.done}/{j.total}，失败 {sum(1 for v in j.items.values() if v=='error')} 个")
    else:
        add("下载任务", True, "当前没有进行中的任务")
    # 6) 磁盘剩余
    try:
        if root:
            du = shutil.disk_usage(Path(root).anchor or "/")
            add("磁盘空间", du.free > 500 * 1024 * 1024, f"剩余 {du.free/1073741824:.1f} GB")
    except Exception:  # noqa: BLE001
        pass
    return {"items": out, "ok": all(i["ok"] for i in out)}


# ---------------------------------------------------------------- 重命名旧文件

def rename_to_titles(root: str, author: str) -> dict:
    """把作者文件夹里以作品 ID 命名的文件改成「作品标题_ID」。

    标题来自作品列表缓存（无需联网）；缓存没有的作品跳过。
    """
    # 收集所有缓存里的 id -> desc（desc 可为空串，用于区分「缓存里有这个作品」）
    id2desc: dict[str, str] = {}
    for c in WORKS_CACHE.values():
        for it in c.get("items", []):
            if it.get("id"):
                id2desc[it["id"]] = it.get("desc") or ""
    adir = Path(root) / author
    if not adir.is_dir():
        return {"renamed": 0, "skipped": 0, "error": f"目录不存在：{adir}"}
    renamed = skipped = 0
    for f in list(adir.iterdir()):
        if not f.is_file():
            continue
        name = f.name
        base = name[: -len(".part")] if name.endswith(".part") else name
        ext = ".part" if name.endswith(".part") else ""
        stem = Path(base).stem
        suffix = Path(base).suffix  # 图片 _01 之类没有扩展名时为空
        m = re.match(r"^(\d{17,20})(?:_(.*))?$", stem)
        m2 = None if m else re.match(r"^(.*)_(\d{17,20})$", stem)
        if m:
            aweme_id, old_label = m.group(1), m.group(2) or ""
        elif m2:
            aweme_id, old_label = m2.group(2), m2.group(1)
        else:
            continue
        desc = id2desc.get(aweme_id)
        if desc is None:
            skipped += 1  # 缓存里没有这个作品，不动
            continue
        label = dy.safe_filename(desc, 60) or "无文案"
        if old_label == label:
            continue
        new_stem = f"{label}_{aweme_id}"
        try:
            target = adir / f"{new_stem}{suffix}{ext}"
            if target.exists():
                skipped += 1
                continue
            f.rename(target)
            renamed += 1
        except OSError:
            skipped += 1
    return {"renamed": renamed, "skipped": skipped}


# ---------------------------------------------------------------- 已下载检测

SAVED_INDEX_NAME = ".dydl-index.json"
SAVED_INDEX_LOCK = threading.Lock()


def _saved_index_path(root: str) -> Path:
    return Path(root) / SAVED_INDEX_NAME


def load_saved_index(root: str) -> dict:
    """作品 ID → 相对路径。文件名改成「文案_时间」后，靠这张表认「下过没」。"""
    try:
        d = json.loads(_saved_index_path(root).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def saved_index_put(root: str, aweme_id: str, rel: str) -> None:
    if not root or not aweme_id or not rel:
        return
    with SAVED_INDEX_LOCK:
        d = load_saved_index(root)
        d[str(aweme_id)] = rel
        try:
            _saved_index_path(root).write_text(json.dumps(d, ensure_ascii=False),
                                               encoding="utf-8")
        except OSError:
            pass


# ---------------------------------------------------------------- 下载来源
# 记录「这条作品是谁下回来的」：雷达自动下 / 订阅自动下 / 手动提交 / 检查更新。
# 单独放一个旁路文件，不动 .dydl-index.json 的格式（那是去重用的，改坏了会重复下载）。
SRC_FILE_NAME = ".dydl-src.json"
SRC_LOCK = threading.Lock()


def _src_path(root: str) -> Path:
    return Path(root) / SRC_FILE_NAME


def load_src(root: str) -> dict:
    try:
        d = json.loads(_src_path(root).read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def set_src(root: str, rel: str, src: str) -> None:
    """把某个相对路径（作品文件夹或文件）标上来源。rel 为空或 src 为空就跳过。"""
    if not root or not rel or not src:
        return
    rel = str(rel).replace(os.sep, "/").strip("/")
    with SRC_LOCK:
        d = load_src(root)
        d[rel] = {"src": src, "ts": int(time.time())}
        try:
            _src_path(root).write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
        except OSError:
            pass


ID_PREFIX_RE = re.compile(r"^(\d{17,20})(?!\d)")
ID_SUFFIX_RE = re.compile(r"_(\d{17,20})(?:_\d+)?\.[A-Za-z0-9]+$")


def scanned_ids(root: str) -> list[str]:
    """递归扫描下载根目录（任意深度），返回已下载作品 ID 集合。

    兼容多种历史命名：`ID#标题`、`ID_标题`、`标题_ID.ext`，
    以及无扩展名的旧图片文件。
    """
    ids: set[str] = set()
    try:
        for dirpath, _dirs, files in os.walk(root):
            for name in files:
                m = ID_PREFIX_RE.match(name) or ID_SUFFIX_RE.search(name)
                if m:
                    ids.add(m.group(1))
    except OSError:
        pass
    # 新命名（文案_时间）文件名里没有作品 ID，只能靠索引；顺带剔除已不存在的路径
    try:
        for i, rel in load_saved_index(root).items():
            if (Path(root) / str(rel)).exists():
                ids.add(str(i))
    except OSError:
        pass
    return sorted(ids)


# ---------------------------------------------------------------- 图库

def author_dir_candidates(root: str, name: str) -> list[str]:
    """root 下所有「算同一位作者」的目录（绝对路径，文件多的排前面）。

    为什么会有好几个：抖音昵称里常有连写的空格、全角空格、emoji 变体，
    而落盘时走的是 `safe_filename`（会把连续空格压成一个）。于是同一个作者
    会裂成两个目录 —— 实测：
        '阿倩会一字马...  🩶早八点直播'（两个空格，105 个文件）
        '阿倩会一字马... 🩶早八点直播' （一个空格，83 个文件）
    图库里认的是旧那个，检查更新只扫旧目录 → 新下的一律算「没下过」，
    于是下完再查又冒出来，永远清不干净。所以按归一化后的名字一起认。

    返回值第一个是「主目录」（文件最多的），下载也应该落在那儿。
    """
    root = (root or "").strip()
    name = (name or "").strip()
    if not root or not name or not os.path.isdir(root):
        return []
    try:
        want = dy.safe_filename(name, 60)
    except Exception:  # noqa: BLE001
        want = name
    out: list[tuple[int, str]] = []
    try:
        with os.scandir(root) as it:
            for e in it:
                if not e.is_dir(follow_symlinks=False) or e.name.startswith("."):
                    continue
                try:
                    same = e.name == name or dy.safe_filename(e.name, 60) == want
                except Exception:  # noqa: BLE001
                    same = e.name == name
                if not same:
                    continue
                n = 0
                try:
                    with os.scandir(e.path) as it2:
                        n = sum(1 for _ in it2)
                except OSError:
                    pass
                # 名字完全一致的同分时优先，其次文件多的
                out.append((n + (100000 if e.name == name else 0), e.path))
    except OSError:
        return []
    out.sort(reverse=True)
    return [p for _n, p in out]


def resolve_author_dir(root: str, name: str) -> Path:
    """下载该往哪个目录落：优先用已存在的那个（别再造一个新目录出来）。"""
    cands = author_dir_candidates(root, name)
    if cands:
        return Path(cands[0])
    return Path(root) / dy.safe_filename(name or "未知作者", 60)


def walk_author_entries(folder: str) -> list:
    """作者目录下所有作品文件：直属的 + 一层子文件夹里的。

    「检查更新→全部下载」走的是 layout="dir"，作品会落成
    `<作者>/<作品ID_标题>/<文件>` 这样的子文件夹。只扫直属文件的话，
    这批文件永远算「没下载过」—— 下完再查，同样的作品又全被列成新的，
    能一直下到天荒地老（用户看到的「又冒出来 6000 多个」就是这个）。
    """
    out: list = []
    try:
        with os.scandir(folder) as it:
            top = list(it)
    except OSError:
        return out
    for e in top:
        try:
            if e.is_dir(follow_symlinks=False):
                if e.name.startswith("."):     # .trash 之类不算
                    continue
                with os.scandir(e.path) as it2:
                    out.extend(list(it2))
            else:
                out.append(e)
        except OSError:
            continue
    return out


def _src_lookup(rel: str, srcmap: dict) -> str:
    rel = str(rel or "").replace(os.sep, "/").strip("/")
    while rel:
        hit = srcmap.get(rel)
        if isinstance(hit, dict):
            return str(hit.get("src") or "")
        if isinstance(hit, str):
            return hit
        if "/" not in rel:
            break
        rel = rel.rsplit("/", 1)[0]
    return ""


def scan_library(root: str) -> dict:
    # 私密账号名单可能被别的进程（或用户在界面里复核）更新过，扫之前重读一次。
    # 只读一个小 JSON，比让标记一直不生效强。
    try:
        _load_private()
    except Exception:  # noqa: BLE001
        pass
    p = Path(root)
    if not p.is_dir():
        return {"root": str(p), "exists": False, "authors": []}
    srcmap = load_src(str(p))
    authors = []
    # 用 os.scandir 而不是 Path.iterdir + stat：Windows 上目录项自带的
    # 文件大小/时间就够用，能省掉每个文件一次额外 syscall。
    # 39523 个文件的话，光这一项就从 3.8 秒降到 1 秒出头。
    try:
        with os.scandir(p) as it:
            dirs = sorted((e for e in it
                           if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")),
                          key=lambda e: e.name)
    except OSError:
        return {"root": str(p), "exists": True, "authors": []}
    # 目录名归一化后同名的合并成一位作者。
    # 昵称里连写的空格会被 safe_filename 压成一个，于是同一作者裂成两个目录
    # （实测「阿倩会一字马...  🩶早八点直播」105 个 + 「阿倩会一字马... 🩶早八点直播」83 个）。
    # 不合并的话图库里会出现两张几乎同名的卡，检查更新还会各自算「没下过」。
    groups: dict[str, list] = {}
    for de in dirs:
        try:
            key = dy.safe_filename(de.name, 60)
        except Exception:  # noqa: BLE001
            key = de.name
        groups.setdefault(key or de.name, []).append(de)
    for _key, des in groups.items():
        files = []
        lives_map: dict[str, dict[str, str]] = {}
        names: set[str] = set()
        per_dir: dict[str, set[str]] = {}
        for de in des:
            entries = walk_author_entries(de.path)
            names |= {e.name for e in entries}
            per_dir[de.path] = {e.name for e in entries}
        for de in des:
            entries = walk_author_entries(de.path)
            local_names = names                 # 封面可能和作品不在同一个目录，用全集查
            for e in sorted(entries, key=lambda x: x.name):
                nm = e.name
                stem, ext = os.path.splitext(nm)
                # 视频封面只是附属文件，图库里不单独展示（视频卡自带首帧预览）
                if stem.endswith("_cover") or ext.lower() not in MEDIA_EXTS:
                    continue
                try:
                    if not e.is_file(follow_symlinks=False):
                        continue
                    st = e.stat()
                except OSError:
                    continue
                if stem.lower().endswith("_live"):
                    # 实况图的动态轨：是附属文件，不能单独算一个作品，
                    # 否则带实况的图集会在图库里分裂成「N 张图 + N 个视频」
                    lives_map.setdefault(os.path.dirname(e.path), {})[stem[:-5]] = e.path
                    continue
                aid = aweme_id_of(nm)
                # 旁挂封面：<原名>_cover.jpg（从服务器夸克上传带下来的）。
                # 目录项里已经有文件名集合，查一次 set 就知道有没有，不用再 stat。
                side = stem + "_cover.jpg"
                has_side = side in local_names
                files.append({
                    "name": nm,
                    "path": e.path,
                    "size": st.st_size,
                    "mtime": int(st.st_mtime),
                    "id": aid,
                    # 谁下回来的：radar / subs / lib / follow / fav / link / manual（老文件为空）
                    "src": _src_lookup(os.path.relpath(e.path, p), srcmap),
                    # 作品发布时间：短视频 ID 高 32 位就是发布时的时间戳（误差 0~5 秒，排序足够）
                    "ctime": (int(aid) >> 32) if aid.isdigit() else 0,
                    "cover": os.path.join(os.path.dirname(e.path), side) if has_side else "",
                })
        if not files:
            continue
        # 主目录 = 文件最多的那个（下载也往那儿落，见 resolve_author_dir）
        primary = max(des, key=lambda d: len(per_dir.get(d.path) or ()))
        name = primary.name
        with LIB_AVATARS_LOCK:
            rec = dict(LIB_AVATARS.get(name) or {})
        if not rec.get("sec") or not rec.get("avatar"):
            # 服务器传过来的作者目录里带 `_author.json`（昵称/主页 sec_uid/头像），
            # 本机没这个号的记录时直接认它 —— 从夸克下载回来就能显示头像、
            # 也能拿 sec_uid 去查更新，不用再联网认一遍人。
            for d in [primary] + [x for x in des if x is not primary]:
                m = _read_author_meta(Path(d.path))
                if m:
                    rec.setdefault("sec", str(m.get("sec_uid") or ""))
                    if not rec.get("avatar"):
                        rec["avatar"] = str(m.get("avatar") or "")
                if rec.get("sec") and rec.get("avatar"):
                    break
        authors.append({"name": name, "count": len(files),
                        # 作者目录的绝对路径。以前前端是拿 files[0].path 去掉文件名来推的，
                        # 一旦第一个文件在「一作品一文件夹」里，推出来的就是子目录 ——
                        # 检查更新只扫那个子目录，等于整份库都「没下载过」，又会冒出几千个「新作品」。
                        "dir": primary.path,
                        # 归一化后同名的其它目录（分裂出来的），前端和检查更新都要一起认
                        "dirs": [d.path for d in [primary] + [x for x in des if x is not primary]],
                        "avatar": rec.get("avatar") or "",
                        "sec": rec.get("sec") or "",
                        # 私密账号：主页设了「需关注通过才能看」，我们查不到作品。
                        # 前端要打标，不然用户会一直以为「这号怎么不更新」。
                        "private": is_private_sec(rec.get("sec") or ""),
                        # 实况图的动态轨：{作品文件夹: {"01": "/…/01_live.mp4"}}
                        "lives": lives_map,
                        "files": files})
    authors.sort(key=lambda a: a["name"])
    return {"root": str(p), "exists": True, "authors": authors}


# 图库扫描结果缓存：15 MB 的 JSON 序列化 + gzip 也要小半秒，
# 来回切页/刷新时没必要每次都重扫磁盘。TTL 内直接发上次压好的字节。
_LIB_CACHE = {"root": None, "ts": 0.0, "raw": b"", "gz": b""}
_LIB_CACHE_TTL = 20.0
_LIB_LOCK = threading.Lock()


def library_payload(root: str, force: bool = False) -> tuple[bytes, bytes]:
    """返回 (未压缩的 JSON 字节, gzip 后的字节)，带 20 秒缓存。"""
    now = time.time()
    with _LIB_LOCK:
        c = _LIB_CACHE
        if not force and c["root"] == root and c["raw"] and now - c["ts"] < _LIB_CACHE_TTL:
            return c["raw"], c["gz"]
    data = scan_library(root)
    try:
        raw = json.dumps(data, ensure_ascii=False).encode("utf-8")
    except UnicodeEncodeError:
        raw = json.dumps(data, ensure_ascii=True).encode("utf-8")
    gz = gzip.compress(raw, 5)
    with _LIB_LOCK:
        _LIB_CACHE.update(root=root, ts=time.time(), raw=raw, gz=gz)
    return raw, gz


# ---------------------------------------------------------------- 直播录像库

# 录制出来的文件名：直播_<标题>_<房间号>_20261107_132224[_p2].mp4
LIVE_FILE_RE = re.compile(
    r"^直播_(?P<title>.*)_(?P<rid>\d{5,})_(?P<day>\d{8})_(?P<hm>\d{6})(?:_p(?P<part>\d+))?$")
LIVE_VIDEO_EXTS = {".mp4", ".flv", ".ts", ".mkv", ".m4v"}
LIVE_THUMB_DIR = IMG_CACHE / "live"
LIVE_THUMB_SLOTS = threading.Semaphore(2)   # 同时最多两个 ffmpeg 抽帧，别把机器打满
_LIVE_ROOT_HINT = {"root": ""}              # 最近一次扫描用的目录，供缩略图接口校验


def parse_live_name(stem: str) -> dict:
    """从录制文件名里抠出 标题 / 房间号 / 开录时间 / 分段号。认不出返回空 dict。"""
    m = LIVE_FILE_RE.match(stem)
    if not m:
        return {}
    try:
        ts = int(time.mktime(time.strptime(m.group("day") + m.group("hm"), "%Y%m%d%H%M%S")))
    except ValueError:
        ts = 0
    return {"title": m.group("title"), "room": m.group("rid"),
            "ts": ts, "part": int(m.group("part") or 0)}


def _live_thumb_file(video: str) -> Path:
    return LIVE_THUMB_DIR / (hashlib.md5(video.encode("utf-8")).hexdigest() + ".jpg")


def _live_thumb_url(video: str) -> str:
    return "/api/live_thumb?path=" + urlparse.quote(video)


def scan_live_library(root: str) -> dict:
    """直播录像：一个主播一个目录，和抖音图库是同一套结构。"""
    p = Path(root)
    if not p.is_dir():
        return {"root": str(p), "exists": False, "authors": [], "total": 0, "size": 0}
    _LIVE_ROOT_HINT["root"] = str(p)   # 缩略图接口照这个放行（用户可能改了路径还没保存）
    # 顺手清掉转码中断留下的 .part.mp4（限制 15 分钟以上没动过的，别误删正在写的）
    try:
        clean_orphan_parts(str(p))
    except Exception:  # noqa: BLE001
        pass
    try:
        with os.scandir(p) as it:
            dirs = [(e.name, e.path) for e in it
                    if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")]
    except OSError:
        return {"root": str(p), "exists": True, "authors": [], "total": 0, "size": 0}
    authors: list[dict] = []
    total, total_size = 0, 0
    # 正在录的文件（还是 .flv）：前端要标出来，不然点开只会看到「格式不支持」
    recording: set[str] = set()
    try:
        with LIVES_LOCK:
            for rec in LIVES.values():
                if getattr(rec, "status", "") == "running":
                    for f in getattr(rec, "files", []) or []:
                        recording.add(str(f).lower())
    except Exception:  # noqa: BLE001
        pass
    with TRANSCODE["lock"]:
        trmap = {k: v.get("status", "") for k, v in TRANSCODE["jobs"].items()}

    def room_key(items: list[dict]) -> str:
        """这个目录属于哪个主播：取最近一条录像的房间号。

        房间号（web_rid）是主播的固定标识，改昵称不会变；目录名会变。
        老录像可能解析不出房间号，那就退回目录名当 key（单独成组，不会误并）。
        """
        for f in items:                      # items 已按时间倒序
            if f.get("room"):
                return "room:" + f["room"]
        return "dir:" + (items[0]["path"].rsplit(os.sep, 2)[-2] if items else "")

    by_room: dict[str, list[dict]] = {}
    for name, dpath in dirs:
        try:
            with os.scandir(dpath) as it2:
                entries = list(it2)
        except OSError:
            continue
        files: list[dict] = []
        for e in entries:
            if os.path.splitext(e.name)[1].lower() not in LIVE_VIDEO_EXTS:
                continue
            # 转码临时文件（`xxx.part.mp4`）不算录像：它正在写，转完会改名。
            # 不过滤的话会冒出一条「刚录的」假录像，点开还打不开。
            if ".part." in e.name.lower():
                continue
            try:
                if not e.is_file(follow_symlinks=False):
                    continue
                st = e.stat()
            except OSError:
                continue
            meta = parse_live_name(os.path.splitext(e.name)[0])
            files.append({
                "name": e.name,
                "path": e.path,
                "size": st.st_size,
                "ts": meta.get("ts") or int(st.st_mtime),
                "room": meta.get("room") or "",
                "part": meta.get("part") or 0,
                # 缩略图是按需生成的（第一次会慢一两秒），前端 <img> 直接指过去
                "cover": _live_thumb_url(e.path),
                "recording": e.path.lower() in recording,
                # 转码状态：'' / queued / running / done / error
                "tr": trmap.get(e.path, ""),
                # 坏的（转码残片，缺 moov）：播放器打不开、缩略图也抽不出，
                # 前端要标出来并且给「修复」入口，别让用户以为是没封面而已
                "broken": (os.path.splitext(e.name)[1].lower() in (".mp4", ".m4v", ".mov")
                           and not mp4_has_moov(e.path)),
            })
        if not files:
            continue
        files.sort(key=lambda x: (-x["ts"], x["part"]))
        by_room.setdefault(room_key(files), []).append(
            {"name": name, "dir": dpath, "files": files})

    # ---- 同一个主播被拆成多个目录的，合并成一份 ----
    # 主播改个名（甚至只是加个后缀），原来按昵称建目录就会另开一个，
    # 一个主播变成两行。房间号 rid 是主播的固定标识，用它归并才稳。
    for key, groups in by_room.items():
        if len(groups) == 1:
            g = groups[0]
            files = g["files"]
            sz = sum(f["size"] for f in files)
            authors.append({"name": g["name"], "rid": key, "count": len(files), "size": sz,
                            "latest": files[0]["ts"], "files": files,
                            "dir": g["dir"], "dirs": [g["dir"]], "aliases": []})
            continue
        # 主名字取「最近有录制」的那个目录（用户最可能认得的名字），
        # 其次取文件多的 —— 这样合并后的名字不会突然变成老名字
        primary = max(groups, key=lambda g: (g["files"][0]["ts"], len(g["files"])))
        files = [f for g in groups for f in g["files"]]
        files.sort(key=lambda x: (-x["ts"], x["part"]))
        sz = sum(f["size"] for f in files)
        aliases = sorted({g["name"] for g in groups if g["name"] != primary["name"]})
        authors.append({"name": primary["name"], "rid": key, "count": len(files), "size": sz,
                        "latest": files[0]["ts"], "files": files,
                        "dir": primary["dir"], "dirs": [g["dir"] for g in groups],
                        "aliases": aliases, "merged": True})
    # 统计放在合并之后算：一个主播跨两个目录时，只按合并后的列表算一次，
    # 否则「录像数/总大小」会把同一批文件重复计数（或者漏算单个目录分支）。
    total = sum(a["count"] for a in authors)
    total_size = sum(a["size"] for a in authors)
    authors.sort(key=lambda a: -a["latest"])
    # 主播头像：录像目录名就是主播昵称，可以从关注缓存里按昵称补真实头像/sec。
    try:
        with FOLLOW_ALL_LOCK:
            _fu = list((FOLLOW_ALL.get("data") or {}).get("users") or [])
        _by_name = {str(u.get("nickname") or "").strip(): u for u in _fu if u.get("nickname")}
        for a in authors:
            for nm in [a.get("name")] + list(a.get("aliases") or []):
                u = _by_name.get(str(nm or "").strip())
                if u:
                    if u.get("avatar"):
                        a["avatar"] = u.get("avatar") or ""
                    if u.get("sec_uid"):
                        a["sec"] = u.get("sec_uid") or ""
                    break
    except Exception:  # noqa: BLE001
        pass
    # 还要补转码的：.flv 且当前没在录
    pending = [f["path"] for a in authors for f in a["files"]
               if f["path"].lower().endswith(".flv") and not f["recording"]]
    broken = [f for a in authors for f in a["files"] if f.get("broken")]
    return {"root": str(p), "exists": True, "authors": authors,
            "total": total, "size": total_size, "untranscoded": pending,
            "broken": [f["path"] for f in broken], "broken_count": len(broken)}


# ---------------------------------------------------------------- 录像转码（FLV → MP4）
# 浏览器放不了 FLV。录制时先写 FLV（断流能续），录完才转 MP4；要是那次转换失败了
# （断电、进程被杀、ffmpeg 报错），文件就一直躺在那儿没法看。
# 这里给历史遗留的 FLV 补一条转码通道：-c copy 不重新编码，1 GB 大概十几秒。
TRANSCODE: dict = {"jobs": {}, "lock": threading.Lock()}


def mp4_has_moov(path: str) -> bool:
    """扫 MP4 顶层 box，看 moov 在不在。

    为什么必须查这个：ffmpeg「转码中途被杀」时，文件会留下 `ftyp + free + mdat`
    三件套 —— **大小正常、看着像转好了，但 moov（索引）没写完**，任何播放器都
    打不开，ffmpeg 也只报 `moov atom not found`。以前只比大小（>原文件一半就算成功），
    拦不住这种残片，于是转一次坏一次，还顺手把能救的 FLV 删了。
    扫 box 只要几毫秒，比 ffprobe 快得多（GB 级文件也是毫秒级，只读文件头）。
    """
    try:
        size = os.path.getsize(path)
        import struct as _st
        with open(path, "rb") as f:
            pos = 0
            for _ in range(40):              # 顶层 box 通常就 3~5 个，40 够防御
                if pos >= size - 8:
                    break
                f.seek(pos)
                head = f.read(8)
                if len(head) < 8:
                    break
                n = _st.unpack(">I", head[:4])[0]
                typ = head[4:8]
                if typ == b"moov":
                    return True
                if n == 1:                   # 64 位长度
                    ext = f.read(8)
                    if len(ext) < 8:
                        break
                    n = _st.unpack(">Q", ext)[0]
                elif n == 0:                 # 0 = 一直到文件尾
                    break
                if n < 8:
                    break
                pos += n
    except OSError:
        return False
    return False


def _transcode_one(flv: str, replace_broken: bool = False) -> dict:
    """FLV/TS → MP4（`-c copy` 不重编码）。

    三个关键点，都是踩出来的：
      1. **写到临时文件**（`<name>.part.mp4`），校验通过才改名成正式文件。
         以前直接写目标名，ffmpeg 被杀就留下一个「大小正常但没有 moov」的残片，
         播放器打不开、缩略图也抽不出来（就是库里那 11 个坏文件）。
      2. **校验 moov**（`mp4_has_moov`），不只是比大小。残片的大小常常有原文件
         六七成，以前的「小于一半算失败」根本拦不住。
      3. 校验不过就删残片、**保留 FLV** —— FLV 是完好原件，下次还能重转。
    """
    src = Path(flv)
    dst = src.with_suffix(".mp4")
    tmp = src.with_suffix(".part.mp4")
    ff = _ffmpeg_exe()
    if not ff:
        return {"ok": False, "msg": "缺 ffmpeg"}
    if not src.is_file():
        return {"ok": False, "msg": "文件已经不在了"}
    if dst.exists() and dst.stat().st_size > 0:
        if not replace_broken:
            return {"ok": False, "msg": "同名的 MP4 已经存在"}
        if mp4_has_moov(str(dst)):
            return {"ok": False, "msg": "同名 MP4 是好的，不用修"}
        # 坏的：留着它就没法写同名文件，先挪到 .trash 免得手滑丢东西
        try:
            dst.unlink()
        except OSError as exc:
            return {"ok": False, "msg": f"坏 MP4 删不掉：{exc}"}
    flags = 0x08000000 if os.name == "nt" else 0
    t0 = time.time()
    try:
        tmp.unlink(missing_ok=True)
    except OSError:
        pass
    try:
        subprocess.run([ff, "-y", "-loglevel", "error", "-i", str(src),
                        "-c", "copy", "-movflags", "+faststart", str(tmp)],
                       check=True, timeout=7200, creationflags=flags,
                       stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    except subprocess.CalledProcessError as exc:
        detail = (exc.stderr or b"").decode("utf-8", "replace").strip()[:120]
        tmp.unlink(missing_ok=True) if tmp.exists() else None
        return {"ok": False, "msg": detail or "ffmpeg 报错"}
    except Exception as exc:  # noqa: BLE001
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        return {"ok": False, "msg": str(exc)[:120]}
    try:
        n_dst = tmp.stat().st_size
    except OSError:
        return {"ok": False, "msg": "转完读不到临时文件"}
    if n_dst <= 0:
        try: tmp.unlink(missing_ok=True)
        except OSError: pass
        return {"ok": False, "msg": "转出来的 MP4 是空的"}
    # ① 必须有 moov（否则播放器/缩略图都读不了）
    if not mp4_has_moov(str(tmp)):
        try: tmp.unlink(missing_ok=True)
        except OSError: pass
        return {"ok": False, "msg": "转出来的 MP4 缺索引（moov），已丢弃残片、保留 FLV"}
    # ② 大小别差太多
    try:
        if n_dst < src.stat().st_size * 0.5:
            try: tmp.unlink(missing_ok=True)
            except OSError: pass
            return {"ok": False, "msg": f"MP4（{n_dst/1048576:.0f}MB）比原文件小太多，已保留 FLV"}
    except OSError:
        pass
    try:
        tmp.replace(dst)                 # 原子改名：这一步之前失败都不会污染正式文件
    except OSError as exc:
        try: tmp.unlink(missing_ok=True)
        except OSError: pass
        return {"ok": False, "msg": f"改名失败：{exc}"}
    try:
        src.unlink(missing_ok=True)      # 转成功就把 FLV 删掉，不然磁盘翻倍
    except OSError:
        pass                              # 删不掉也能播，别当失败
    return {"ok": True, "mp4": str(dst), "seconds": round(time.time() - t0, 1)}


def _transcode_worker(paths: list[str]) -> None:
    for p in paths:
        with TRANSCODE["lock"]:
            j = TRANSCODE["jobs"].get(p)
            if not j or j.get("status") != "queued":
                continue
            j["status"] = "running"
            j["started"] = time.time()
        with TRANSCODE["lock"]:
            j0 = TRANSCODE["jobs"].get(p) or {}
            repl = bool(j0.get("replace"))
        r = _transcode_one(p, replace_broken=repl)
        with TRANSCODE["lock"]:
            j = TRANSCODE["jobs"].setdefault(p, {})
            j["status"] = "done" if r.get("ok") else "error"
            j["msg"] = r.get("msg", "")
            j["seconds"] = r.get("seconds", 0)
            j["mp4"] = r.get("mp4", "")
            j["ended"] = time.time()


def start_transcode(paths: list[str], replace_broken: bool = False) -> dict:
    """把这些 FLV 排进转码队列（串行跑，一次一个，别把 CPU 打满）。

    replace_broken=True 时允许覆盖同名坏 MP4（修复流程用），正常转码不会覆盖。
    """
    queued: list[str] = []
    with TRANSCODE["lock"]:
        for raw in paths or []:
            p = str(raw)
            if not p:
                continue
            j = TRANSCODE["jobs"].get(p)
            if j and j.get("status") in ("queued", "running"):
                continue
            TRANSCODE["jobs"][p] = {"status": "queued", "ts": time.time(), "msg": "",
                                    "replace": bool(replace_broken)}
            queued.append(p)
        # 队列别无限长，只留最近 300 条状态
        if len(TRANSCODE["jobs"]) > 300:
            old = sorted(TRANSCODE["jobs"].items(), key=lambda kv: kv[1].get("ts", 0))
            for k, _v in old[:len(TRANSCODE["jobs"]) - 300]:
                TRANSCODE["jobs"].pop(k, None)
    if queued:
        threading.Thread(target=_transcode_worker, args=(queued,), daemon=True).start()
    return {"queued": len(queued), "total": len(TRANSCODE["jobs"])}


def scan_broken_live(root: str, limit: int = 0) -> dict:
    """扫出「缺 moov 的坏 MP4」，并看能不能救（有同名 FLV/TS 就能重转）。

    这就是用户看到的「有的直播没缩略图」的真相：抽帧时 ffmpeg 报
    `moov atom not found` —— 文件是转码中断留下的残片，根本不是有效的 MP4。
    """
    root = (root or "").strip()
    if not root or not os.path.isdir(root):
        return {"broken": [], "fixable": 0, "hopeless": 0}
    broken = []
    for dp, dns, fns in os.walk(root):
        if ".trash" in dp:
            dns[:] = []
            continue
        for f in fns:
            low = f.lower()
            if not low.endswith((".mp4", ".m4v", ".mov")):
                continue
            p = os.path.join(dp, f)
            try:
                if os.path.getsize(p) < 1024:
                    continue
            except OSError:
                continue
            if mp4_has_moov(p):
                continue
            base = p.rsplit(".", 1)[0]
            src = ""
            for ext in (".flv", ".ts", ".mkv"):
                if os.path.isfile(base + ext):
                    src = base + ext
                    break
            broken.append({"mp4": p, "name": f, "src": src,
                           "size": os.path.getsize(p),
                           "author": os.path.basename(os.path.dirname(p))})
            if limit and len(broken) >= limit:
                break
    fixable = sum(1 for b in broken if b["src"])
    return {"root": root, "broken": broken, "total": len(broken),
            "fixable": fixable, "hopeless": len(broken) - fixable}


def repair_broken_live(root: str) -> dict:
    """修复：有原件的排进转码队列（会覆盖坏 MP4），没原件的只能报出来。"""
    info = scan_broken_live(root)
    todo = [b["src"] for b in info["broken"] if b["src"]]
    out = {"total": info["total"], "fixable": info["fixable"],
           "hopeless": [b["name"] for b in info["broken"] if not b["src"]][:20]}
    if todo:
        r = start_transcode(todo, replace_broken=True)
        out["queued"] = r.get("queued", 0)
        # 清掉这些坏文件对应的缩略图缓存，修好之后要重新抽帧
        for b in info["broken"]:
            if not b["src"]:
                continue
            try:
                f = _live_thumb_file(b["mp4"])
                f.unlink(missing_ok=True)
            except OSError:
                pass
    return out


def merge_live_authors(root: str, rid: str = "", dry: bool = False) -> dict:
    """把「同一房间号散在多个目录」的录像搬到一个目录里，合并成一份。

    显示层已经按房间号合并了，但磁盘上还是散的 —— 用户点「打开目录」只能看到一半，
    所以给一个真正归位的动作：文件搬进主目录（时间最新的那个目录），
    空出来的目录连同 `_author.json` 一起进回收站。
    """
    base = Path(root or "")
    if not base.is_dir():
        return {"ok": False, "msg": "目录不存在", "moved": 0}
    groups: dict[str, list[Path]] = {}
    try:
        with os.scandir(base) as it:
            dirs = [Path(e.path) for e in it
                    if e.is_dir(follow_symlinks=False) and not e.name.startswith(".")]
    except OSError as exc:
        return {"ok": False, "msg": str(exc)[:80], "moved": 0}
    for d in dirs:
        rids = set()
        newest = 0.0
        try:
            with os.scandir(d) as it2:
                for f in it2:
                    m = LIVE_FILE_RE.match(os.path.splitext(f.name)[0])
                    if m:
                        rids.add(m.group("rid"))
                        try:
                            newest = max(newest, f.stat().st_mtime)
                        except OSError:
                            pass
        except OSError:
            continue
        if len(rids) == 1:
            groups.setdefault(rids.pop(), []).append((d, newest))
    todo = {k: v for k, v in groups.items() if len(v) > 1 and (not rid or k == rid)}
    plan, moved, freed = [], 0, 0
    stamp = time.strftime("%Y%m%d-%H%M%S")
    trash = base / TRASH_NAME / ("merge-" + stamp)
    for k, items in todo.items():
        items.sort(key=lambda x: -x[1])
        keep = items[0][0]
        for d, _t in items[1:]:
            plan.append({"rid": k, "keep": keep.name, "from": d.name,
                         "files": len([1 for f in d.iterdir() if f.is_file()])})
            if dry:
                continue
            try:
                with os.scandir(d) as it3:
                    entries = list(it3)
            except OSError:
                continue
            for e in entries:
                if not e.is_file(follow_symlinks=False):
                    continue
                dst = keep / e.name
                if dst.exists():
                    continue               # 同名已经有了，跳过（不覆盖）
                try:
                    sz = e.stat().st_size
                    shutil.move(e.path, str(dst))
                    moved += 1
                    freed += sz
                except OSError:
                    pass
            # 搬空了的目录（只剩空目录/无文件）挪进回收站，别留一堆空壳
            try:
                rest = [x for x in d.iterdir()]
                if not rest:
                    dest = trash / d.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(d), str(dest))
                elif not any(x.is_file() for x in rest):
                    dest = trash / d.name
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(str(d), str(dest))
            except OSError:
                pass
    return {"ok": True, "dry": dry, "groups": len(todo), "moved": moved,
            "freed": freed, "plan": plan[:40],
            "trash": str(trash) if (moved and not dry) else ""}


def clean_orphan_parts(root: str, older_than: int = 900) -> int:
    """清掉孤儿 `.part.mp4`（转码中断留下的半成品）。

    判断标准：没有对应 FLV 在队列里、也没正在转，且超过 15 分钟没被写过。
    正在写的临时文件不能删 —— ffmpeg 还开着句柄。
    """
    root = (root or "").strip()
    if not root or not os.path.isdir(root):
        return 0
    with TRANSCODE["lock"]:
        busy = {k for k, v in TRANSCODE["jobs"].items()
                if v.get("status") in ("queued", "running")}
    busy_bases = {os.path.splitext(os.path.splitext(k)[0])[0].lower() for k in busy}
    n = 0
    now = time.time()
    for dp, dns, fns in os.walk(root):
        if ".trash" in dp:
            dns[:] = []
            continue
        for f in fns:
            low = f.lower()
            if not low.endswith(".part.mp4"):
                continue
            p = os.path.join(dp, f)
            base = os.path.splitext(os.path.splitext(p)[0])[0]
            if os.path.splitext(base)[0].lower() in busy_bases:
                continue                       # 正在转，别碰
            try:
                if now - os.path.getmtime(p) < older_than:
                    continue                   # 还在写
                os.unlink(p)
                n += 1
            except OSError:
                pass
    if n:
        print(f"[转码] 清掉 {n} 个中断留下的半成品 .part.mp4", flush=True)
    return n


def transcode_status() -> dict:
    with TRANSCODE["lock"]:
        return {"jobs": {k: dict(v) for k, v in TRANSCODE["jobs"].items()}}


def _thumb_via_av(src: Path, at: float = 1.0, w: int = 360) -> bytes:
    """用 PyAV（av）从视频抽一帧当封面，返回 JPEG 字节；失败返回 b""。不依赖 ffmpeg 二进制。"""
    try:
        import av  # noqa: WPS433
        import io
    except Exception:  # noqa: BLE001
        return b""
    try:
        c = av.open(str(src))
    except Exception:  # noqa: BLE001
        return b""
    try:
        v = c.streams.video[0]
        # 跳到 at 秒（用 container.seek），再解第一帧
        try:
            c.seek(int(at * 1_000_000), any_frame=False, backward=True)
        except Exception:  # noqa: BLE001
            pass
        for frame in c.decode(v):
            try:
                h = max(1, int(frame.height * w / max(1, frame.width)))
                img = frame.to_image().resize((w, h))
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=78)
                return buf.getvalue()
            except Exception:  # noqa: BLE001
                continue
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass
    return b""


def make_live_thumb(video: str) -> bytes:
    """给一个直播录像抽一帧当封面。抽过就缓存，之后直接读盘。"""
    dest = _live_thumb_file(video)
    if dest.is_file():
        try:
            return dest.read_bytes()
        except OSError:
            pass
    src = Path(video)
    if not src.is_file():
        return b""
    ff = _ffmpeg_exe()
    if not ff:
        # 没有 ffmpeg 二进制（比如只有 .venv 的 Python）：用 PyAV 抽帧兜底
        out = _thumb_via_av(src)
        if out:
            try:
                LIVE_THUMB_DIR.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(out)
            except OSError:
                pass
        return out
    with LIVE_THUMB_SLOTS:
        if dest.is_file():            # 排队期间别人可能已经做好了
            try:
                return dest.read_bytes()
            except OSError:
                pass
        flags = 0x08000000 if os.name == "nt" else 0
        # -ss 放在 -i 前面是「输入 seek」，直接跳到关键帧，3 GB 的文件也只要几百毫秒；
        # 从第 5 秒取（避开刚开播的黑场），抽不出来再往前退。
        for ss in ("5", "1", "0"):
            cmd = [ff, "-loglevel", "error", "-nostdin", "-ss", ss, "-i", str(src),
                   "-frames:v", "1", "-vf", "scale=360:-2", "-q:v", "4",
                   "-f", "mjpeg", "-"]
            try:
                out = subprocess.run(cmd, capture_output=True, timeout=25,
                                     creationflags=flags).stdout
            except Exception:  # noqa: BLE001
                out = b""
            if out:
                try:
                    LIVE_THUMB_DIR.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(out)
                except OSError:
                    pass
                return out
    return b""



AUTHOR_META = "_author.json"


def _read_author_meta(d: Path) -> dict:
    """读作者目录里的 `_author.json`（昵称/主页 sec_uid/头像）。读不到返回空。"""
    f = d / AUTHOR_META
    if not f.is_file():
        return {}
    try:
        d2 = json.loads(f.read_text(encoding="utf-8"))
        return d2 if isinstance(d2, dict) else {}
    except (OSError, ValueError):
        return {}


# 连续数字串。老文件名是「ID + 标题」中间不隔字符，标题又以数字开头，
# 所以这里不能只认 17~20 位 —— 会从数字串中间错开一位（21 位串从第 2 位开始匹配），
# 一律按「一条连续数字」抓下来，再按 19 位截。
LIB_ID_RE = re.compile(r"\d{15,24}")

# 抖音雪花 ID 高 32 位是发布时刻（秒）。留足余量，只用来挡掉「明显不是 ID」的数字串。
AWEME_TS_MIN = 1420070400                      # 2015-01-01
AWEME_TS_MAX = int(time.time()) + 86400 * 30    # 现在 + 30 天（容忍时钟偏差）


def tidy_id(run: str) -> str:
    """从一条连续数字里取 ID：抖音/X 的雪花号现在是 19 位，粘在后面的标题数字要砍掉。

    不砍的话 `id >> 32` 会算成 2521 年 —— 图库里的发布日期、检查更新的时间基准线
    全跟着错（原来就是这个毛病：「本地最新 2521-11-23」）。
    """
    return run[:19] if len(run) > 19 else run


def aweme_id_of(name: str) -> str:
    """从文件名里取抖音作品 ID（兼容「标题_ID.mp4」和旧格式「ID_标题」）。

    逐个数字串试 19 / 18 / 17 位截断，谁的「高位算出的发布时间」落在 2015 年之后
    就认谁 —— 这样 20~21 位的「ID+标题数字」也能还原成真 ID，
    文件名里那些分辨率、日期之类的短数字串则一概不认。
    """
    for m in LIB_ID_RE.finditer(name):
        run = m.group(0)
        for L in (19, 18, 17):
            if len(run) >= L:
                aid = run[:L]
                ts = int(aid) >> 32
                if AWEME_TS_MIN <= ts <= AWEME_TS_MAX:
                    return aid
    return ""


def raw_id_of(name: str) -> str:
    """只要 ID 不看时间合理性（X 的推文 ID 也是雪花号，但时间位移是 >>22，
    不能拿抖音的规则去验）。给去重集合用。"""
    for m in LIB_ID_RE.finditer(name):
        run = m.group(0)
        if len(run) >= 17:
            return tidy_id(run)
    return ""


# ---------------------------------------------------------------- 图库：作者头像
# 图库按目录名分组，目录名就是作者昵称；头像从 lib_avatars.json 里按名字对。
# 自己的作者有头像（authors.json 带回来过），江湖那边搬过来的只有 sec_uid，
# 需要时按 sec_uid 调一次 profile 接口补上，补到就写回文件，下次不用再请求。

LIB_AVATARS_FILE = BASE_DIR / "lib_avatars.json"
# 私密账号名单（sec_uid）。抖音的「私密账号」设了「需关注通过才能看」，
# 我们未关注、未登录就查不到作品 —— 列表空 + 主页 0 个，和封号长得一模一样。
# 查出来一次就记下来，图库里直接打「私密」标，用户不会再以为「这号怎么不更新」。
PRIVATE_FILE = BASE_DIR / "lib_private.json"
_PRIVATE: set[str] = set()
_PRIVATE_LOCK = threading.Lock()


def _load_private() -> None:
    try:
        d = json.loads(PRIVATE_FILE.read_text(encoding="utf-8"))
        if isinstance(d, list):
            with _PRIVATE_LOCK:
                _PRIVATE.update(str(x) for x in d if x)
    except (OSError, ValueError):
        pass


def _save_private() -> None:
    try:
        with _PRIVATE_LOCK:
            blob = json.dumps(sorted(_PRIVATE), ensure_ascii=False)
        tmp = PRIVATE_FILE.with_suffix(".tmp")
        tmp.write_text(blob, encoding="utf-8")
        tmp.replace(PRIVATE_FILE)
    except OSError:
        pass


def is_private_sec(sec: str) -> bool:
    with _PRIVATE_LOCK:
        return (sec or "").strip() in _PRIVATE


def mark_private(sec: str, on: bool) -> None:
    sec = (sec or "").strip()
    if not sec:
        return
    with _PRIVATE_LOCK:
        changed = (sec not in _PRIVATE) if on else (sec in _PRIVATE)
        if on:
            _PRIVATE.add(sec)
        else:
            _PRIVATE.discard(sec)
    if changed:
        _save_private()
LIB_AVATARS: dict[str, dict] = {}
LIB_AVATARS_LOCK = threading.Lock()


def _load_lib_avatars() -> None:
    try:
        d = json.loads(LIB_AVATARS_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict):
            with LIB_AVATARS_LOCK:
                LIB_AVATARS.update(d)
    except Exception:  # noqa: BLE001
        pass


def _save_lib_avatars() -> None:
    try:
        with LIB_AVATARS_LOCK:
            data = json.loads(json.dumps(LIB_AVATARS, ensure_ascii=False))
        tmp = LIB_AVATARS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(LIB_AVATARS_FILE)
    except Exception:  # noqa: BLE001
        pass


_DOUYIN_PROFILE_CARD_CACHE: dict[str, tuple[float, dict]] = {}
_DOUYIN_PROFILE_CARD_LOCK = threading.Lock()


def douyin_profile_card(sec_uid: str) -> dict:
    """头像悬停卡用的精简主播资料：关注/粉丝/获赞/抖音号/IP/性别/城市/签名。"""
    sec = (sec_uid or "").strip()
    if not sec:
        raise dy.DouyinError("缺少主播 sec_uid")
    now = time.time()
    with _DOUYIN_PROFILE_CARD_LOCK:
        hit = _DOUYIN_PROFILE_CARD_CACHE.get(sec)
        if hit and now - hit[0] < 300:
            return dict(hit[1])
    prof = get_client().get_json(PROFILE_API, {"sec_user_id": sec,
                                               "publish_video_strategy_type": "2"},
                                 referer=f"{dy.DOMAIN}user/{sec}")
    user = prof.get("user") or {}
    if not user:
        raise dy.DouyinError("没取到主播资料，可能被限流，稍后再试")
    out = {
        "sec_uid": sec,
        "nickname": (user.get("nickname") or "").strip(),
        "unique_id": user.get("unique_id") or user.get("short_id") or "",
        "signature": (user.get("signature") or "").strip()[:300],
        "avatar": ((user.get("avatar_larger") or user.get("avatar_medium") or {}).get("url_list") or [""])[0],
        "following_count": int(user.get("following_count") or 0),
        "follower_count": int(user.get("follower_count") or 0),
        "total_favorited": int(user.get("total_favorited") or 0),
        "aweme_count": int(user.get("aweme_count") or 0),
        "ip_location": user.get("ip_location") or "",
        "gender": int(user.get("gender") or 0),
        "province": user.get("province") or "",
        "city": user.get("city") or "",
        "live_status": int(user.get("live_status") or 0),
    }
    with _DOUYIN_PROFILE_CARD_LOCK:
        _DOUYIN_PROFILE_CARD_CACHE[sec] = (now, out)
    return dict(out)


def author_profile(sec: str) -> dict:
    """按 sec_uid 读作者资料（昵称 / 头像 / 作品数 / 是否封禁 / 是否私密）。不需要登录。

    `is_ban` 和 `secret` 是判断「账号没了」的**关键字段**，以前被丢掉了，
    结果只能靠 aweme_count==0 猜 —— 而私密账号的 aweme_count 也是 0，
    于是被误判成「账号被封」。实测 26 个被判绝版的号里，10 个真封了，
    5 个是私密账号（还在更新，只是查不到），11 个只是接口这次没给准数。
    """
    client = get_client()
    prof = client.get_json(PROFILE_API, {"sec_user_id": sec,
                                         "publish_video_strategy_type": "2"},
                           referer=f"{dy.DOMAIN}user/{sec}")
    user = prof.get("user") or {}
    avatar = ((user.get("avatar_larger") or user.get("avatar_medium") or {}).get("url_list") or [""])[0]
    return {"sec": sec, "name": (user.get("nickname") or "").strip(),
            "avatar": avatar, "aweme_count": int(user.get("aweme_count") or 0),
            "is_ban": bool(user.get("is_ban")),
            "secret": int(user.get("secret") or 0),
            "has_user": bool(user)}


def author_works_count(sec: str) -> dict:
    """问主页「你还有多少个作品」+ 昵称。用来区分「账号真的没了」和「列表接口被限流」。

    列表接口被限流时返回的是空数组（HTTP 200 + status_code 0 + aweme_list []），
    和「账号被封/作品全删」完全一样，光看列表分不出来。主页接口的 aweme_count
    是另一套数据，被限流时仍然准确 —— count=0 才是真没了。

    name 一起带回来是给「置顶」核对身份用的：sec_uid 可能张冠李戴（补头像那一步
    按昵称匹配，遇到同名号就会对到别人身上），这时候 count=0 毫无意义，
    必须拿昵称跟目录名对一下，对不上就不敢下结论。

    返回 {"count": int | None, "name": str, "err": str}；count=None 表示没问出来。
    """
    sec = (sec or "").strip()
    if not sec:
        return {"count": None, "name": "", "err": "没有 sec_uid", "state": "unknown"}
    try:
        p = author_profile(sec)
        name = (p.get("name") or "").strip()
        count = int(p.get("aweme_count") or 0)
        # state 是给上层做判断用的，别让它再去猜：
        #   ban     → is_ban=True，真封禁（昵称常被打回数字 ID）
        #   private → secret=1，私密账号（要关注通过才能看），**作品还在，只是查不到**
        #   empty   → 未封、非私密、作品数 0（多半全部设为私密）
        #   ok      → 主页还有作品
        #   unknown → 接口没给 user 或没给昵称，这次的数据不可信，别下结论
        if not p.get("has_user"):
            state = "unknown"
        elif p.get("is_ban"):
            state = "ban"
        elif int(p.get("secret") or 0):
            state = "private"
        elif count > 0:
            state = "ok"
        else:
            state = "empty"
        if not name and state in ("ok", "empty"):
            state = "unknown"          # 昵称都拿不到，说明这次响应是降级的
        # 记住「这是私密账号」/「已经不是私密了」，图库据此打标
        try:
            if state in ("private", "ban", "empty", "ok"):
                mark_private(sec, state == "private")
        except Exception:  # noqa: BLE001
            pass
        return {"count": count, "name": name, "err": "", "state": state,
                "is_ban": bool(p.get("is_ban")), "secret": int(p.get("secret") or 0)}
    except Exception as exc:  # noqa: BLE001
        return {"count": None, "name": "", "err": str(exc)[:60], "state": "unknown"}


def _norm_name(s: str) -> str:
    """昵称比对：去掉空白和常见装饰符，避免「麻吉吉是我 」这种差一个空格的误判。"""
    s = (s or "").strip()
    for ch in " \u3000\u00a0·.，,、-_~":
        s = s.replace(ch, "")
    return s.lower()


def author_meta_sec(folder: str) -> str:
    """作者目录里 `_author.json` 记的 sec_uid —— 下载那一刻的出厂记录，最可靠。"""
    if not folder:
        return ""
    try:
        d = json.loads((Path(folder) / AUTHOR_META).read_text(encoding="utf-8"))
        return str(d.get("sec_uid") or "").strip() if isinstance(d, dict) else ""
    except (OSError, ValueError):
        return ""


def author_identity(name: str, sec: str, folder: str = "",
                    local_ids: set | None = None,
                    online_ids: set | None = None,
                    prof_name: str = "") -> dict:
    """判断 sec 到底是不是这位作者本人。返回 {ok, how, note}。

    判断顺序，越靠前越硬：

      1. **出厂记录**：作者目录里的 `_author.json` 是下载那一刻写下的，
         它记的 sec_uid 和现在用的一致 → 肯定是本人。昵称改了、封号后昵称
         被打回纯数字 ID（实测「麻吉吉是我」→「82199488ss」、
         「麻辣猫头」→「余额背着我偷偷做0」），都改变不了这个事实。
      2. 出厂记录存在但**不一致** → 真的串号了，这时候「0 个作品」不算数。
      3. 没有出厂记录时看**内容**：线上列表里出现本地存过的作品 ID → 同一个号。
      4. 以上都没有，才退回昵称比对（弱证据，只能用来兜底）。
    """
    sec = (sec or "").strip()
    if not sec:
        return {"ok": False, "how": "none", "note": "没有 sec_uid"}
    meta = author_meta_sec(folder)
    if meta:
        if meta == sec:
            return {"ok": True, "how": "meta", "note": "出厂记录一致"}
        return {"ok": False, "how": "meta", "note": "出厂记录的 sec_uid 与当前不一致"}
    if local_ids and online_ids:
        inter = set(local_ids) & set(online_ids)
        if inter:
            return {"ok": True, "how": "content",
                    "note": f"线上列表里有 {len(inter)} 个本地已有的作品"}
    if prof_name and not pin_identity_ok(name, prof_name):
        return {"ok": False, "how": "name", "note": f"昵称对不上「{prof_name}」"}
    return {"ok": True, "how": "name", "note": "没有出厂记录，按昵称放行"}


def pin_identity_ok(folder_name: str, prof_name: str) -> bool:
    """昵称层面的弱比对（只在前两级证据都拿不到时才用）。

    主页昵称为空 = 封号/注销，算符合；完全不沾才判为不同。
    """
    a, b = _norm_name(folder_name), _norm_name(prof_name)
    if not b or not a:
        return True
    if a == b or a in b or b in a:
        return True
    return len(a) >= 2 and a[:2] == b[:2]


def rename_tip(name: str, prof_name: str) -> str:
    """账号改过名就说一句（内容/出厂记录对得上时才有意义）。

    抖音作者改昵称很常见；封号后昵称还会被打回一串数字 ID。用户在图库里看到
    「主页查到的是另一个号」会以为被换号了，其实多半只是改了名。
    """
    prof_name = (prof_name or "").strip()
    if not prof_name:
        return ""
    if _norm_name(name) == _norm_name(prof_name):
        return ""
    return f"，该账号现在叫「{prof_name}」"


def verify_pins(drop_alive: bool = True, scan_missing: bool = False) -> dict:
    """用主页数据复核置顶名单。

    规则（用户明确要求：「只置顶账号被封的或者对比本地没作品的」）：
      - 主页作品数 = 0 **且** sec_uid 确认是本人 → 置顶
      - 主页还有作品 → 撤（那是限流误判或是「变少」，不算绝版）
      - sec_uid 对不上本人（出厂记录不一致）→ 撤，那个 0 不算数

    scan_missing=True 时顺便把「本地有作品、线上 0 个、却还没置顶」的作者也补进来
    （之前因为昵称比对误判被撤掉的那批，靠这个一次性恢复）。

    返回 {"checked", "dropped", "added", "kept", "unknown"}
    """
    res = {"checked": 0, "dropped": [], "added": [], "kept": [], "unknown": []}
    root = lib_root_now()
    with LIB_PINS_LOCK:
        names = list(LIB_PINS.keys())
    # name → {sec, dir, count}
    targets: dict[str, dict] = {}
    for name in names:
        with LIB_PINS_LOCK:
            if (LIB_PINS.get(name) or {}).get("off"):
                continue            # 用户手动取消过的，不再自动挂回去
        with LIB_AVATARS_LOCK:
            sec = str((LIB_AVATARS.get(name) or {}).get("sec") or "")
        targets[name] = {"sec": sec, "dir": os.path.join(root, name), "count": 0,
                         "exists": True}
    if scan_missing:
        try:
            for a in scan_library(root)["authors"]:
                if a["name"] in targets or not a.get("sec"):
                    continue
                with LIB_PINS_LOCK:
                    if (LIB_PINS.get(a["name"]) or {}).get("off"):
                        continue
                targets[a["name"]] = {"sec": a["sec"], "dir": a.get("dir") or "",
                                      "count": a.get("count", 0), "exists": False}
        except Exception:  # noqa: BLE001
            pass

    for name, t in targets.items():
        sec = t["sec"]
        if not sec:
            if t["exists"]:
                res["unknown"].append(f"{name}（没有 sec_uid）")
            continue
        res["checked"] += 1
        prof = author_works_count(sec)
        if prof["count"] is None:
            res["unknown"].append(f"{name}（{prof['err']}）")
            time.sleep(0.35)
            continue
        ident = author_identity(name, sec, t["dir"], prof_name=prof["name"])
        state = prof.get("state") or "unknown"
        if prof["count"] > 0:
            reason = f"主页还有 {prof['count']} 个作品"
        elif state == "private":
            # 私密账号：作品还在，只是要关注通过才能看。这种**不该占绝版位**。
            reason = "私密账号（需关注通过才能看），作品还在"
        elif state == "unknown":
            # 接口没给准数，撤不撤都不该拍板 → 留着，但记进 unknown
            res["unknown"].append(f"{name}（主页没返回可靠资料，暂不判定）")
            time.sleep(0.35)
            continue
        elif not ident["ok"]:
            reason = "sec_uid 对的是另一个号（" + ident["note"] + "）"
        else:
            reason = ""
        if reason:
            if t["exists"] and drop_alive:
                with LIB_PINS_LOCK:
                    LIB_PINS.pop(name, None)
                res["dropped"].append(f"{name}（{reason}）")
            elif t["exists"]:
                res["kept"].append(name)
        else:
            if t["exists"]:
                res["kept"].append(name)
            elif drop_alive:
                # 本地有作品、线上 0 个、身份确认 → 补回来
                pin_mark(name, 0, t["count"] or 0)
                res["added"].append(f"{name}（线上 0 个）")
        time.sleep(0.35)
    if res["dropped"] or res["added"]:
        save_lib_pins()
    res["left"] = len(pins_view())
    return res


def fill_lib_avatars(names: list[str], limit: int = 30, dirs: dict | None = None) -> dict:
    """给缺头像的作者补头像。一次最多 limit 个，撞限流就停手，下一批再来。

    dirs: {作者名: 目录}，给那些连 sec_uid 都没有的老作者用 —— 拿目录里最新的作品 ID
    去作品页抠一次 sec_uid，然后再查资料。
    """
    dirs = dirs or {}
    todo: list[tuple[str, str]] = []
    with LIB_AVATARS_LOCK:
        for n in names[:limit]:
            rec = LIB_AVATARS.get(n) or {}
            if not rec.get("avatar") and rec.get("sec"):
                todo.append((n, rec["sec"]))
    got: dict[str, str] = {}
    errs: list[str] = []
    hit_risk = False
    for n, sec in todo:
        try:
            p = author_profile(sec)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{n}：{str(exc)[:40]}")
            if _is_risk_block(exc):
                hit_risk = True
                break
            continue
        with LIB_AVATARS_LOCK:
            LIB_AVATARS.setdefault(n, {}).update(
                {"sec": sec, "avatar": p["avatar"] or "",
                 "count": p["aweme_count"]})
        if p["avatar"]:
            got[n] = p["avatar"]
        time.sleep(0.2)
    if got:
        _save_lib_avatars()
    return {"avatars": got, "asked": len(todo), "risk": hit_risk, "errors": errs[:3]}


def resolve_missing_sec(names: list[str], dirs: dict, limit: int = 3) -> dict:
    """给「连 sec_uid 都没有」的老作者找回身份：翻出目录里最新的作品 ID，去作品页抠 sec_uid。"""
    done: dict[str, str] = {}
    errs: list[str] = []
    for n in names:
        if len(done) >= limit:
            break
        with LIB_AVATARS_LOCK:
            if (LIB_AVATARS.get(n) or {}).get("sec"):
                done[n] = LIB_AVATARS[n]["sec"]
                continue
        folder = Path(dirs.get(n) or "")
        if not folder.is_dir():
            continue
        newest, newest_ts = "", 0.0
        try:
            for f in folder.iterdir():
                if not f.is_file() or f.suffix.lower() not in MEDIA_EXTS:
                    continue
                aid = aweme_id_of(f.name)
                if not aid:
                    continue
                ts = f.stat().st_mtime
                if ts > newest_ts:
                    newest, newest_ts = aid, ts
        except OSError:
            continue
        if not newest:
            continue
        try:
            sec = sec_from_video_page(newest)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{n}：{str(exc)[:40]}")
            if _is_risk_block(exc):
                break
            continue
        if not sec:
            continue
        # 必须核对昵称：作品页偶尔会给出推荐流的作者，不核对就会张冠李戴
        try:
            p = author_profile(sec)
        except Exception as exc:  # noqa: BLE001
            errs.append(f"{n}：{str(exc)[:40]}")
            if _is_risk_block(exc):
                break
            continue
        if (p.get("name") or "").strip() != n.strip():
            errs.append(f"{n}：作品页给的作者是「{p.get('name') or '未知'}」，对不上，跳过")
            continue
        with LIB_AVATARS_LOCK:
            LIB_AVATARS.setdefault(n, {}).update(
                {"sec": sec, "avatar": p.get("avatar") or "", "count": p.get("aweme_count") or 0})
        done[n] = sec
        time.sleep(0.3)
    if done:
        _save_lib_avatars()
    return {"secs": done, "errors": errs[:3]}


# ---------------------------------------------------------------- 图库：谁更新了
LIB_UPDATE_JOBS: dict[str, dict] = {}
LIB_UPDATE_LOCK = threading.Lock()

# 限流冷却：一旦这轮检查被判定成「被限流」，记下时间和原因，
# 之后再点「检查更新」先挡 8 分钟，别一路硬撞把出口撞死。
LIB_THROTTLE = {"until": 0.0, "why": ""}
LIB_THROTTLE_SECS = 480


def lib_local_state(folder: str) -> tuple[set[str], int]:
    """作者目录下已下载的作品 ID，以及这些作品里**最晚的发布时间**（秒，0=未知）。

    时间直接从作品 ID 推（抖音雪花 ID 高 32 位就是发布时刻），不用额外读文件属性。
    这个「本地最新时间」是判断「哪些才算更新」的基准线 —— 没有它的话，
    一个只挑了老作品下载的作者，会被把所有没下过的老作品都当成「新作品」列出来，
    越老的作者列表越长，看起来就像检查更新坏了。
    """
    out: set[str] = set()
    latest = 0
    # 直属文件 + 一层子文件夹（layout="dir" 的作品），见 walk_author_entries 的说明
    for e in walk_author_entries(folder):
        stem, ext = os.path.splitext(e.name)
        if ext.lower() not in MEDIA_EXTS:
            continue
        # 旁挂封面 <原名>_cover.jpg 不是独立作品，跳过（和 /api/library 保持一致）
        if stem.endswith("_cover"):
            continue
        aid = aweme_id_of(e.name)
        if aid:
            out.add(aid)
            if aid.isdigit():
                ts = int(aid) >> 32
                if ts > latest:
                    latest = ts
    return out, latest


def lib_local_ids(folder: str) -> set[str]:
    """作者目录下已经下载过的作品 ID（图集和视频都算）。"""
    return lib_local_state(folder)[0]


def lib_state_all(author: dict) -> tuple[set[str], int]:
    """一位作者在磁盘上全部作品的 (ID 集合, 最晚发布时间)。

    同一位作者可能因为昵称空格被压而裂成几个目录（见 author_dir_candidates），
    只看 `dir` 那一个的话，另一个目录里的作品永远算「没下过」，
    检查更新就会把已经下好的又列出来 —— 用户看到的「下完刷新还是会有」。
    """
    dirs: list[str] = []
    for d in (author.get("dirs") or []):
        if d and d not in dirs:
            dirs.append(d)
    if author.get("dir") and author["dir"] not in dirs:
        dirs.insert(0, author["dir"])
    # 兜底：不管前端有没有传 dirs，都把「归一化后同名」的兄弟目录并进来。
    # 少扫一个目录的后果就是把已经下好的作品又列成新的（反复下、永远清不掉）。
    if author.get("name"):
        for p in author_dir_candidates(lib_root_now(), author["name"]):
            if p not in dirs:
                dirs.append(p)
    ids: set[str] = set()
    latest = 0
    for d in dirs:
        i2, l2 = lib_local_state(d)
        ids |= i2
        if l2 > latest:
            latest = l2
    return ids, latest


# ---------------------------------------------------------------- 图库：绝版作者置顶
# 「检查更新」时发现某位作者线上作品拿不到了、或者明显变少 —— 那就是绝版了，
# 以后再也下不到，作者卡片置顶。用户可以在卡片上手动取消，取消后不再自动挂上。

LIB_PINS_FILE = BASE_DIR / "lib_pins.json"
LIB_PINS: dict[str, dict] = {}
LIB_PINS_LOCK = threading.Lock()


def load_lib_pins() -> None:
    try:
        if LIB_PINS_FILE.is_file():
            data = json.loads(LIB_PINS_FILE.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                clean = {}
                for k, v in data.items():
                    if not isinstance(v, dict):
                        continue
                    # 只认「线上一个作品都没有」才算绝版。以前把「只剩几条 / 变少」也放过进来，
                    # 用户明确说那些不算 —— 读到旧记录就顺手清掉。
                    if int(v.get("online") or 0) == 0 or v.get("off"):
                        clean[k] = v
                with LIB_PINS_LOCK:
                    LIB_PINS.clear()
                    LIB_PINS.update(clean)
                if len(clean) != len(data):
                    save_lib_pins()
    except (OSError, ValueError):
        pass


def save_lib_pins() -> None:
    with LIB_PINS_LOCK:
        blob = json.dumps(LIB_PINS, ensure_ascii=False, indent=1)
    try:
        tmp = LIB_PINS_FILE.with_suffix(".tmp")
        tmp.write_text(blob, encoding="utf-8")
        tmp.replace(LIB_PINS_FILE)
    except OSError:
        pass


def pins_view() -> dict:
    """给前端的置顶表：只回传「真的会置顶」所需的字段。"""
    with LIB_PINS_LOCK:
        return {k: {"auto": bool(v.get("auto")), "off": bool(v.get("off")),
                    "online": int(v.get("online") or 0), "local": int(v.get("local") or 0),
                    "ts": int(v.get("ts") or 0)}
                for k, v in LIB_PINS.items()}


def pin_mark(name: str, online: int, local: int) -> None:
    """标记某作者绝版（线上作品数 < 本地）。off=True 的（用户手动取消过）保持取消。"""
    if not name:
        return
    with LIB_PINS_LOCK:
        rec = dict(LIB_PINS.get(name) or {})
        rec.update({"auto": True, "online": int(online), "local": int(local),
                    "ts": int(time.time())})
        rec.setdefault("off", False)
        changed = LIB_PINS.get(name) != rec
        LIB_PINS[name] = rec
    if changed:
        save_lib_pins()


def pin_clear(name: str) -> bool:
    """作者又「活」了（线上作品数恢复正常）→ 撤掉自动置顶，但不动用户手动取消的记录。"""
    if not name:
        return False
    with LIB_PINS_LOCK:
        rec = LIB_PINS.get(name)
        if not rec or not rec.get("auto"):
            return False
        if rec.get("off"):
            # 用户手动取消过：保留 off，只把 auto 摘掉，卡片本来也不置顶了
            rec["auto"] = False
        else:
            LIB_PINS.pop(name, None)
    save_lib_pins()
    return True


def pin_set(name: str, off: bool) -> dict:
    """手动置顶/取消置顶。取消之后不再自动挂上（除非用户再点回来）。"""
    if not name:
        return pins_view()
    with LIB_PINS_LOCK:
        rec = dict(LIB_PINS.get(name) or {})
        rec["off"] = bool(off)
        rec.setdefault("auto", True)
        LIB_PINS[name] = rec
    save_lib_pins()
    return pins_view()


def run_lib_updates(job: dict) -> None:
    """挨个作者往回翻作品，和本地已有的 ID 比，挑出没下载过的。

    以前只拉第一页（20 条），作者一次更新十几条、或者你隔了几天没看，后面几页就全漏了。
    现在按游标翻页，**连续碰到几个本地已有的就认为翻进「已下载区」了，立刻停** ——
    没更新的作者仍然只花一次请求，只有真更新的才会多翻几页。
    """
    groups: list[dict] = []
    MAX_PAGES = 10          # 每个作者最多翻几页
    MAX_ITEMS = 250         # 每个作者最多收集多少条新作品（10 页 × 20 条，留点余量）
    HIT_STOP = 4            # 连续碰到几个本地已有，就认为后面都是旧的
    ignored_ids = load_ignored()   # 用户在图库里删过的作品，读一次盘整个任务共用
    try:
        for i, a in enumerate(job["authors"]):
            if job.get("stop"):
                job["status"] = "stopped"
                break
            job["checked"] = i + 1
            job["current"] = a.get("name", "")
            sec = (a.get("sec") or "").strip()
            if not sec:
                continue
            local, local_latest = lib_state_all(a)
            new_items: list[dict] = []
            cursor, pages, hit = 0, 0, 0
            stop = False
            err = ""
            first_page_newest = 0      # 线上第一页里最新的发布时间
            first_page_count = 0       # 线上第一页给了几条（用来区分「限流」和「作品被删」）
            first_page_more = True     # 线上第一页还有没有下一页（没有 = 整份列表就这些）
            on_ids: set[str] = set()   # 线上这次见到的作品 ID（用来跟本地比内容、认是不是同一个号）
            skipped_old = 0            # 因为比本地还老而跳过的条数
            skipped_ignored = 0        # 因为用户删过而跳过的条数
            truncated = False
            while pages < MAX_PAGES and len(new_items) < MAX_ITEMS and not stop:
                # 点「停止」后最多等当前这一次 fetch_works 回来，别再翻下一页
                if job.get("stop"):
                    break
                try:
                    page = fetch_works(sec, cursor)
                except Exception as exc:  # noqa: BLE001
                    err = _batch_reason(str(exc))
                    break
                if job.get("stop"):        # 拿完这一页正好点了停止，直接收工
                    break
                batch = page.get("items") or []
                if not batch:
                    break
                if pages == 0:
                    first_page_count = len(batch)
                    first_page_more = bool(page.get("has_more"))
                for w in batch:
                    wid = str(w.get("id") or "")
                    if wid:
                        on_ids.add(wid)
                    ct = int(w.get("create_time") or 0)
                    if pages == 0 and ct > first_page_newest:
                        first_page_newest = ct
                    if wid in local:
                        hit += 1
                        if hit >= HIT_STOP:
                            stop = True
                            break
                        continue
                    # 用户在图库里主动删掉过的作品：哪怕它比本地最新还新，也别再列出来，
                    # 否则删了下次又冒出来，永远删不干净。
                    if wid in ignored_ids:
                        skipped_ignored += 1
                        hit += 1
                        if hit >= HIT_STOP:
                            stop = True
                            break
                        continue
                    # 本地没有，但比「本地最新」还老 —— 那是以前没挑着下，不算更新。
                    # 不挡掉的话，挑着下过的作者会把几百个老作品全列成「新作品」。
                    if local_latest and ct and ct <= local_latest:
                        skipped_old += 1
                        hit += 1
                        if hit >= HIT_STOP:
                            stop = True
                            break
                        continue
                    hit = 0
                    new_items.append({
                        "id": wid, "sec": sec,
                        "author": a.get("name", ""),
                        "desc": (w.get("desc") or "")[:80],
                        "cover": w.get("cover") or "",
                        "kind": w.get("kind") or "video",
                        "img_count": int(w.get("img_count") or 0),
                        "create_time": ct,
                    })
                    if len(new_items) >= MAX_ITEMS:
                        truncated = True
                        stop = True
                        break
                pages += 1
                # 把这次检查拉到的作品（含直链）存进作品缓存：一会儿点「全部下载」时
                # 直接命中，不用每个作品再翻一遍列表 —— 那才是触发风控的大头。
                try:
                    c = WORKS_CACHE.get(sec)
                    if c:
                        known = {i.get("id") for i in (c.get("items") or [])}
                        add = [it for it in batch if it.get("id") not in known]
                        if add:
                            c["items"] = add + list(c.get("items") or [])
                            c["ts"] = time.time()
                            save_works_cache(sec)
                    else:
                        WORKS_CACHE[sec] = {"ts": time.time(), "items": list(batch), "v": WORKS_VER,
                                            "partial": bool(page.get("has_more"))}
                        save_works_cache(sec)
                except Exception:  # noqa: BLE001
                    pass
                nxt = int(page.get("next_cursor") or 0)
                if not page.get("has_more") or nxt in (0, -1) or nxt == cursor:
                    break
                cursor = nxt
                if not stop:
                    time.sleep(job.get("delay") or 0.35)     # 翻页之间也留间隔，别把接口打急了
            if err:
                job["errors"].append(f"{a.get('name','?')}：{err}")
                # 被风控就慢下来：间隔翻倍（最多 2 秒），别一边被拦一边加速硬撞
                if _is_risk_block_message(err):
                    job["delay"] = min(2.0, float(job.get("delay") or 0.35) * 2)
                if len(job["errors"]) >= 5:
                    job["msg"] = "连续失败，先停下来（多半是限流），过几分钟再来"
                    LIB_THROTTLE.update(until=time.time() + LIB_THROTTLE_SECS,
                                        why="连着 5 位作者请求失败")
                    break
                continue
            # 线上一条都没给。**不能直接当绝版** —— 限流时列表接口就是回空数组
            # （HTTP 200、status_code 0、aweme_list []），和「账号被封/作品全删」
            # 长得一模一样。必须去问一次主页接口：它还返回 aweme_count，是真没了还是
            # 接口被降级，一问就清楚。宁可不置顶，也不能把好账号标成绝版。
            if not first_page_count and local:
                prof = author_works_count(sec)
                state = prof.get("state") or "unknown"
                # ① 私密账号：作品还在，只是设了「需关注通过才能看」。查不到 ≠ 没更新。
                #    以前把它和「封号」混为一谈，用户看到「账号被封」当然不服气 ——
                #    实测 26 个被判绝版的号里有 5 个就是这种。
                if state == "private":
                    pin_clear(a.get("name", ""))
                    job["notes"].append(
                        f"{a.get('name','?')}：这是私密账号（需关注通过才能看），"
                        f"作品还在，是我们查不到，不是没更新 —— 已取消绝版置顶")
                    job["scanned"] = i + 1
                    time.sleep(job.get("delay") or 0.35)
                    continue
                # ② 接口这次没给准数（没返回 user / 没给昵称）：什么都不能断言
                if state == "unknown":
                    job["notes"].append(
                        f"{a.get('name','?')}：线上列表空的，主页这次也没返回资料"
                        f"（{prof['err'] or '响应被降级'}），分不清是封号还是限流，先不置顶")
                    job["scanned"] = i + 1
                    time.sleep(job.get("delay") or 0.35)
                    continue
                if prof["count"] is None:
                    job["notes"].append(
                        f"{a.get('name','?')}：线上列表空的，但主页也查不到"
                        f"（{prof['err']}），分不清是封号还是限流，先不置顶")
                elif prof["count"] > 0:
                    # 列表空、主页有货 = 列表接口被限流降级了，不是绝版
                    job["throttled"] = job.get("throttled", 0) + 1
                    job["notes"].append(
                        f"{a.get('name','?')}：列表返回空，但主页显示还有 {prof['count']} 个作品"
                        f"（本地 {len(local)} 个）—— 这是限流，不是封号，没置顶")
                elif not author_identity(a.get("name", ""), sec, a.get("dir") or "",
                                         prof_name=prof["name"])["ok"]:
                    # 主页 0 个作品，但那个号确认不是这位作者（出厂记录不一致）——
                    # 这个 0 毫无意义，不许置顶。
                    job["notes"].append(
                        f"{a.get('name','?')}：列表空的，但 sec_uid 确认不是这位作者"
                        f"（现在指向「{prof['name']}」），没法确认是否绝版，没置顶")
                elif state == "ban":
                    # is_ban=True：抖音自己标了封禁，这个 0 才可信
                    pin_mark(a.get("name", ""), 0, len(local))
                    job["notes"].append(
                        f"{a.get('name','?')}：账号已被封禁（抖音标记 is_ban，"
                        f"本地有 {len(local)} 个）{rename_tip(a.get('name',''), prof['name'])} · 已置顶")
                elif state == "empty":
                    # 未封、非私密、作品数 0。**别急着下结论**：aweme_count 本身就
                    # 不可靠（实测某号 count=1、实际列表 8 条），所以 count=0 也可能
                    # 只是接口降级。隔 2 秒再拉一次列表，两次都空才算真没作品。
                    again = 0
                    try:
                        time.sleep(2.0)
                        again = len((fetch_works(sec, 0).get("items") or []))
                    except Exception:  # noqa: BLE001
                        again = -1
                    if again > 0:
                        job["throttled"] = job.get("throttled", 0) + 1
                        job["notes"].append(
                            f"{a.get('name','?')}：第一次列表是空的、主页也报 0 个，"
                            f"但隔两秒重拉拿到 {again} 个 —— 刚才那次是接口降级，不算没更新")
                        job["scanned"] = i + 1
                        time.sleep(job.get("delay") or 0.35)
                        continue
                    if again < 0:
                        job["notes"].append(
                            f"{a.get('name','?')}：列表空、主页 0 个，但重试也失败，"
                            f"这次不下结论（可能是限流）")
                        job["scanned"] = i + 1
                        time.sleep(job.get("delay") or 0.35)
                        continue
                    # 两次都空：多半是作者把作品全设成私密了。还有可能恢复，文案说准。
                    pin_mark(a.get("name", ""), 0, len(local))
                    job["notes"].append(
                        f"{a.get('name','?')}：主页显示 0 个公开作品（本地有 {len(local)} 个），"
                        f"未封禁、也不是私密账号 —— 多半把作品全设成私密了"
                        f"{rename_tip(a.get('name',''), prof['name'])} · 已置顶")
                else:
                    pin_mark(a.get("name", ""), 0, len(local))
                    job["notes"].append(
                        f"{a.get('name','?')}：主页作品数也是 0（本地有 {len(local)} 个），"
                        f"账号被封或作品全删了{rename_tip(a.get('name',''), prof['name'])} · 已置顶")
                # 连着好几位「列表空」，基本可以断定是出口被限流了，别再往下打
                if job.get("throttled", 0) >= 2:
                    job["status"] = "stopped"
                    job["msg"] = (f"连着 {job['throttled']} 位作者列表都返回空、主页却有作品，"
                                  f"这是被限流了，先停下。等几分钟再点一次")
                    LIB_THROTTLE.update(until=time.time() + LIB_THROTTLE_SECS,
                                        why="列表接口连着返回空，主页却有作品")
                    break
                job["scanned"] = i + 1
                time.sleep(job.get("delay") or 0.35)
                continue
            # 走到这里说明线上还有作品 —— 不算绝版。之前要是被标过（那次真的一条都没有），
            # 现在恢复了就撤掉置顶；用户手动取消过的（off=True）pin_clear 自己会保留。
            if pin_clear(a.get("name", "")):
                job["notes"].append(
                    f"{a.get('name','?')}：线上作品又有了（{first_page_count} 个），已取消置顶")
            # 拉到的「线上最新」比本地还旧 —— 这不是限流，是**本地那几条线上已经没了**。
            # 真限流的特征是「列表返回空数组」（上面那个分支已经处理了），只要列表
            # 给了内容，说明接口是通的。作者删了/设私密了自己的作品，线上最新自然
            # 比本地存过的还旧。以前这里一律报「多半被限流了」，纯属吓人，现在改成
            # 灰字说明事实，不计入失败、不拦后续。
            if local_latest and first_page_newest and first_page_newest + 60 < local_latest:
                local_n = len(local)
                # 只在「看着不对」的时候才去问主页（185 位作者全问一遍太贵）：
                # 顺便核一下 sec_uid 是不是这位作者本人。注意**不能用昵称判**——
                # 作者改名很常见（「麻辣猫头」→「余额背着我偷偷做0」），
                # 内容对得上就说明是同一个号。author_identity 先看出厂记录、再看内容。
                prof = author_works_count(sec)
                ident = author_identity(a.get("name", ""), sec, a.get("dir") or "",
                                        local_ids=local, online_ids=on_ids, prof_name=prof["name"])
                if not ident["ok"]:
                    job["notes"].append(
                        f"{a.get('name','?')}：sec_uid 确认不是这位作者（{ident['note']}），"
                        f"这次跳过，不算新作品")
                    job["scanned"] = i + 1
                    time.sleep(job.get("delay") or 0.35)
                    continue
                gone = local_n - first_page_count if not first_page_more else 0
                tip = (f"本地有 {gone} 个作品线上已经没有了（作者删了或设成私密）"
                       if gone > 0 else "本地存的比线上最新还新（作者删过作品）")
                job["notes"].append(
                    f"{a.get('name','?')}：线上最新 "
                    f"{time.strftime('%Y-%m-%d', time.localtime(first_page_newest))}"
                    f"，本地最新 {time.strftime('%Y-%m-%d', time.localtime(local_latest))}"
                    f" —— {tip}，没有新作品")
                job["scanned"] = i + 1
                time.sleep(job.get("delay") or 0.35)
                continue
            # 还有一种「变少」：线上整份列表都已经翻到底了，条数还是比本地少
            # （最新那条可能仍比本地新，所以上面那条判断抓不到）。
            # 少几个不算绝版，只提一句，别占着置顶位；但先确认这个 sec 是不是本人，
            # 否则「变少」其实是查到别人身上了。
            if (not first_page_more) and first_page_count and first_page_count < len(local):
                prof = author_works_count(sec)
                ident = author_identity(a.get("name", ""), sec, a.get("dir") or "",
                                        local_ids=local, online_ids=on_ids, prof_name=prof["name"])
                if not ident["ok"]:
                    job["notes"].append(
                        f"{a.get('name','?')}：sec_uid 确认不是这位作者（{ident['note']}），"
                        f"这次跳过，不算新作品")
                else:
                    job["notes"].append(
                        f"{a.get('name','?')}：线上只剩 {first_page_count} 个作品（本地有 {len(local)} 个），"
                        f"作品变少了，多半删过{rename_tip(a.get('name',''), prof['name'])}")
            job["throttled"] = 0        # 这位正常拿到了列表，「连着空」的计数归零
            if new_items:
                groups.append({"name": a.get("name", ""), "sec": sec,
                               "avatar": (LIB_AVATARS.get(a.get("name", "")) or {}).get("avatar", ""),
                               "local": len(local), "pages": pages,
                               "local_latest": local_latest,
                               "skipped_old": skipped_old,
                               "skipped_ignored": skipped_ignored,
                               "truncated": truncated,
                               "items": new_items})
                job["found"] += len(new_items)
            job["scanned"] = i + 1
            time.sleep(job.get("delay") or 0.35)
        # 只查了一部分作者（图库里勾了几位）：把结果**合并**进旧缓存。
        # 以前不管范围都整份覆盖 —— 勾 2 位作者查一遍，就把上次查出来的
        # 64 个待下载全冲掉了，用户以为「检查完什么都没有」。
        if job.get("scoped"):
            try:
                old_groups = load_lib_updates_cache().get("groups") or []
            except Exception:  # noqa: BLE001
                old_groups = []
            checked_keys = {("s:" + (a.get("sec") or "").strip()) for a in job["authors"]}
            checked_keys |= {("n:" + (a.get("name") or "")) for a in job["authors"]}
            keep = [g for g in old_groups
                    if ("s:" + (g.get("sec") or "")) not in checked_keys
                    and ("n:" + (g.get("name") or "")) not in checked_keys]
            groups = keep + groups
        job["groups"] = groups
        if groups:
            save_lib_updates_cache(groups)   # 存盘：下次打开图库直接显示，不用再等十分钟
        if job["status"] == "running":
            job["status"] = "done"
            n = job["found"]
            bad = len(job["errors"])
            tail = (f"，其中 {bad} 位没查成（多半被限流，过几分钟再点一次）"
                    if bad else "")
            job["msg"] = (f"扫了 {job['scanned']} 位作者，发现 {n} 个新作品{tail}"
                          if n else f"扫了 {job['scanned']} 位作者，没有新作品{tail}")
        elif job["status"] == "stopped":
            n = job["found"]
            done = job["scanned"]
            doing = job["checked"] > done
            where = (f"查完 {done}/{job['total']} 位，正在查第 {job['checked']} 位时停下"
                     if doing else f"查完 {done}/{job['total']} 位")
            # 因限流主动停的，msg 已经写好了原因（那里更准确），别再盖掉
            if job["msg"].startswith(("连着", "连续失败")):
                pass
            else:
                job["msg"] = (f"已停止（{where}），已经找到的 {n} 个新作品都留在下面了"
                              if n else f"已停止（{where}），没发现新作品")
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["msg"] = f"检查中断：{exc}"
    finally:
        job["current"] = ""
        job["finished"] = time.time()


def _lib_author_total() -> int:
    """图库里一共有多少位「能查更新」的作者（有 sec 的）。

    只用来判断这次是不是「局部检查」，够用就行：读缓存里记的数，
    读不到就现场扫一遍（扫盘 0.02 秒，无伤）。
    """
    try:
        n = int(load_lib_updates_cache().get("authors") or 0)
        if n > 0:
            return n
    except Exception:  # noqa: BLE001
        pass
    try:
        lib = scan_library(lib_root_now())
        return max(1, sum(1 for a in lib.get("authors") or [] if a.get("sec")))
    except Exception:  # noqa: BLE001
        return 1


def start_lib_updates(authors: list[dict]) -> dict:
    authors = [a for a in (authors or []) if (a.get("sec") or "").strip()]
    if not authors:
        raise dy.DouyinError("这些作者都还没有 sec_uid，先补头像/资料再来查更新")
    # 刚被限流过就别立刻再开一轮：十几分钟里连查几遍 185 位作者，抖音会直接把连接掐掉，
    # 越急越查不出来。留个冷却门槛，用户硬要查就等一会儿再来。
    # 已经有任务在跑就直接复用，别再开一个。
    # 以前不拦：用户点两下就有两个任务同时翻 210 位作者，抖音立刻限流，
    # 之后十几分钟都「检查不了」—— 用户完全不知道是自己点出来的。
    with LIB_UPDATE_LOCK:
        for jid, j in LIB_UPDATE_JOBS.items():
            if j.get("status") == "running" and not j.get("stop"):
                j.setdefault("reused", 0)
                j["reused"] += 1
                return {"id": jid, "total": j["total"], "reused": True,
                        "checked": j["checked"]}
    left = int(LIB_THROTTLE["until"] - time.time())
    if left > 0:
        raise dy.DouyinError(
            f"刚被限流过，先歇 {left // 60} 分 {left % 60} 秒再查"
            f"（{LIB_THROTTLE['why']}）。想立刻继续就点「换节点」换个出口再试")
    dy_exit_reset()      # 新一轮从「所有出口都没试过」开始，节点轮换才会从头挑
    try:
        _cached = len(load_lib_updates_cache().get("groups") or [])
    except Exception:  # noqa: BLE001
        _cached = 0
    job = {"id": uuid.uuid4().hex[:12], "status": "running", "checked": 0, "scanned": 0,
           # 查的不是「全部作者」时，结果要合并进旧缓存而不是覆盖
           "scoped": len(authors) < max(1, _lib_author_total()),
           "total": len(authors), "found": 0, "current": "", "msg": "正在逐个作者看最新作品…",
           "groups": [], "errors": [], "notes": [], "authors": authors, "started": time.time(),
           "delay": 0.35}          # 每位作者之间的间隔，撞限流后自动放大
    with LIB_UPDATE_LOCK:
        LIB_UPDATE_JOBS[job["id"]] = job
    threading.Thread(target=run_lib_updates, args=(job,), daemon=True).start()
    return {"id": job["id"], "total": job["total"]}


def lib_updates_status(job_id: str) -> dict:
    job = LIB_UPDATE_JOBS.get(job_id)
    if not job:
        return {"error": "这次检查的结果已经不在了，重新点一次"}
    return {"id": job_id, "status": job["status"], "checked": job["checked"],
            "total": job["total"], "found": job["found"], "current": job["current"],
            "msg": job["msg"], "errors": job["errors"][-5:],
            "notes": (job.get("notes") or [])[-6:], "groups": job["groups"],
            # 绝版作者会在这轮被置顶，前端拿到就能立刻重排，不用等下次扫描
            "pins": pins_view(),
            # 顺带把出口状态带上：被限流时界面能立刻看到「已切到节点」，
            # 也能就地换出口，不用跑去「下载」页找按钮
            "exit": {k: dy_exit_state()[k] for k in
                     ("on", "node", "note", "locked", "cooldown", "tried", "total", "ok_nodes")},
            "elapsed": round(time.time() - job["started"], 1)}


def lib_updates_stop(job_id: str) -> dict:
    job = LIB_UPDATE_JOBS.get(job_id)
    if job:
        job["stop"] = True
    return {"ok": bool(job)}


def lib_fill_author(name: str, sec: str, folder: str, root: str, limit: int = 3000) -> dict:
    """补齐某位作者的全部作品：把线上列表翻到底，本地没有的全下。

    和「检查更新」的区别：那个只收比「本地最新」还新的（否则挑着下过的作者会冒出几百个老作品），
    这里是要整份收藏，所以老的也要，只是跳过本地已有和你主动删过的。
    翻完直接从缓存里过滤（列表项自带直链），不需要为每个作品再请求一次详情。
    """
    sec = (sec or "").strip()
    if not sec:
        raise dy.DouyinError("这位作者还没有 sec_uid，补不了（先在「下载」页加载一次他的主页）")
    root = (root or "").strip()
    if not root:
        raise dy.DouyinError("请先在「图库」页选好保存目录")
    folder = (folder or "").strip() or os.path.join(root, dy.safe_filename(name, 60))
    # 同一位作者可能裂成几个目录，一起算「本地已有」
    dirs = author_dir_candidates(root, name) or [folder]
    local, _ = lib_state_all({"name": name, "dir": folder, "dirs": dirs})
    ign = load_ignored()
    data = works_all(sec)          # 有缓存直接吃，没有就一路翻到最后一页
    items = data.get("items") or []
    tasks: list[dict] = []
    skip_local = skip_ign = 0
    for it in items:
        wid = str(it.get("id") or "")
        if not wid:
            continue
        if wid in local:
            skip_local += 1
            continue
        if wid in ign:
            skip_ign += 1
            continue
        tasks.append({"id": wid, "sec": sec, "author": name})
        if len(tasks) >= limit:
            break
    out = {"online": len(items), "local": len(local), "skipped_local": skip_local,
           "skipped_ignored": skip_ign, "ids": [t["id"] for t in tasks],
           "total": len(tasks), "truncated": len(tasks) >= limit}
    if tasks:
        out["job_id"] = start_batch_download(tasks, root, source="lib").id
        out["total"] = len(tasks)
    return out


# ---- 检查结果缓存：跑一次要十分钟，没必要每次打开图库都重查一遍 ----
LIB_UPD_CACHE = BASE_DIR / "lib_updates_cache.json"


def save_lib_updates_cache(groups: list[dict], ts: int | None = None) -> None:
    try:
        data = {"ts": int(ts or time.time()), "groups": groups}
        tmp = LIB_UPD_CACHE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        tmp.replace(LIB_UPD_CACHE)
    except Exception:  # noqa: BLE001
        pass


def load_lib_updates_cache() -> dict:
    try:
        d = json.loads(LIB_UPD_CACHE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and isinstance(d.get("groups"), list):
            return {"ts": int(d.get("ts") or 0), "groups": d["groups"]}
    except Exception:  # noqa: BLE001
        pass
    return {"ts": 0, "groups": []}


def lib_root_now() -> str:
    """当前下载根目录（图库/检查更新都按这个走）。"""
    st = load_settings()
    return join_root(st.get("drive") or "", st.get("subdir") or "")


def _author_local_ids(name: str, root: str = "") -> set[str]:
    """某位作者本地已有的作品 ID（直属 + 一层子文件夹）。

    目录可能裂成好几个（昵称空格被 safe_filename 压掉就会），所以用
    author_dir_candidates 把「算是同一位作者」的目录全扫一遍 ——
    只看一个目录的话，另一个目录里的作品永远算「没下过」。
    """
    base = root or lib_root_now()
    if not base or not name:
        return set()
    out: set[str] = set()
    for folder in author_dir_candidates(base, name):
        out |= lib_local_state(folder)[0]
    return out


# 缓存视图的磁盘核对带 8 秒缓存：前端轮询/来回切页时不至于每次都扫一遍盘
_UPD_PRUNE = {"ts": 0.0, "key": "", "out": None}


def lib_updates_cache_view(root: str = "") -> dict:
    """返回「谁更新了」的缓存，并顺手把**已经下到本地**的作品剔掉。

    这一步以前只靠前端（`libUpdDropDone`）做，只要中途刷新页面、切走标签、
    或者服务重启过，下载任务的跟踪就断了，缓存里那批「待下载」永远挂着 ——
    用户看到的就是「下完刷新还是会有」。

    现在改成以磁盘为准：不管是谁下的、下到哪、前端有没有剔，只要文件在本地，
    就不该再显示成「待下载」。剔掉的结果会落盘，下次打开也不会再冒出来。
    """
    cache = load_lib_updates_cache()
    groups = cache["groups"]
    if not groups:
        return {"ts": cache["ts"], "groups": [], "authors": 0, "found": 0, "pruned": 0}
    base = root or lib_root_now()
    total = sum(len(g.get("items") or []) for g in groups)
    key = f"{base}|{cache['ts']}|{total}"
    now = time.time()
    if _UPD_PRUNE["key"] == key and now - _UPD_PRUNE["ts"] < 8 and _UPD_PRUNE["out"]:
        return dict(_UPD_PRUNE["out"])
    ign = load_ignored()
    pruned = 0
    keep = []
    for g in groups:
        items = g.get("items") or []
        if not items:
            keep.append(g)
            continue
        have = _author_local_ids(g.get("name", ""), base)
        left = [it for it in items
                if str(it.get("id")) not in have and str(it.get("id")) not in ign]
        if len(left) != len(items):
            pruned += len(items) - len(left)
            if not left:
                continue                    # 整组下完了，直接从列表里去掉
            g = dict(g)
            g["items"] = left
        keep.append(g)
    if pruned:
        save_lib_updates_cache(keep, ts=cache["ts"])
        print(f"[谁更新了] 磁盘核对：剔掉 {pruned} 个已经在本地的作品", flush=True)
    out = {"ts": cache["ts"], "groups": keep, "authors": len(keep),
           "found": sum(len(g.get("items") or []) for g in keep), "pruned": pruned}
    _UPD_PRUNE.update(ts=now, key=key, out=out)
    return dict(out)


def drop_lib_updates(ids: list[str]) -> dict:
    """下载完成后把这些作品从缓存里剔掉，免得下次打开还挂着「待下载」。"""
    cache = load_lib_updates_cache()
    drop = {str(i) for i in (ids or []) if i}
    if not drop or not cache["groups"]:
        return {"dropped": 0, "left": 0}
    n = 0
    keep = []
    for g in cache["groups"]:
        items = [it for it in (g.get("items") or []) if str(it.get("id")) not in drop]
        n += len(g.get("items") or []) - len(items)
        if items:
            g = dict(g)
            g["items"] = items
            keep.append(g)
    if n:
        save_lib_updates_cache(keep, ts=cache["ts"])
    return {"dropped": n, "left": sum(len(g["items"]) for g in keep)}


_load_lib_avatars()
load_lib_pins()      # 「绝版作者置顶」记录，重启不丢
_load_node_health()  # 节点健康档案：哪些代理确认能连抖音
_load_private()      # 私密账号名单：图库里给它们打标，别再误判成「不更新」


# ---------------------------------------------------------------- 上报「已下载」到服务器
# 服务器（120.48.66.60 那台 dydl）维护一份「别的电脑已经下过哪些作品」的清单：
# 补更时跳过这些 ID，也据此决定还要不要把文件传夸克。
# 以前是桌面上跑 scan_dylib.ps1 扫一遍生成 dylib_manifest.json 再手动导入；
# 现在收进图库 —— 点一下按钮就扫本地库并 POST 到服务器的 /api/ext_import。

REPORT_DEFAULT_URL = "https://120.48.66.60:8765/dyziye2026"
REPORT_STATE_FILE = BASE_DIR / "report_state.json"
REPORT_LOCK = threading.Lock()


def report_url() -> str:
    """服务器地址：settings.json 里的 report_url，没配就用默认那台。"""
    u = str(load_settings().get("report_url") or "").strip()
    return (u or REPORT_DEFAULT_URL).rstrip("/")


def save_report_url(url: str) -> str:
    cur = load_settings()
    cur["report_url"] = (url or "").strip().rstrip("/") or REPORT_DEFAULT_URL
    try:
        tmp = SETTINGS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
        tmp.replace(SETTINGS_FILE)
    except OSError:
        pass
    return report_url()


def report_manifest(root: str = "", names: list[str] | None = None) -> dict:
    """把本地图库扫成服务器要的清单。

    服务器认的格式：``{"authors": [{"name": 作者, "list": [作品ID...], "files": 文件数, "sec": 主页ID}]}``
      - ``list`` 只放 17~19 位数字作品 ID，封面 / _author.json 都不算；
      - ``sec`` 有就带上，服务器「检查更新」靠它去拉这个号的最新作品；
      - 同一个作者裂成两个目录的，ID 会合并去重（scan_library 已经做了合并）。
    """
    root = (root or "").strip() or lib_root_now()
    data = scan_library(root)
    want = {str(n).strip() for n in (names or []) if str(n).strip()}
    rows, total_ids = [], 0
    for a in data.get("authors") or []:
        name = a.get("name") or ""
        if want and name not in want:
            continue
        ids: list[str] = []
        seen: set[str] = set()
        for f in a.get("files") or []:
            aid = str(f.get("id") or "")
            if len(aid) < 15 or not aid.isdigit() or aid in seen:
                continue
            seen.add(aid)
            ids.append(aid)
        if not ids:
            continue
        rows.append({"name": name, "list": ids, "files": int(a.get("count") or len(ids)),
                     "sec": a.get("sec") or ""})
        total_ids += len(ids)
    return {"root": data.get("root") or root, "authors": rows,
            "author_count": len(rows), "id_count": total_ids}


def report_to_server(root: str = "", names: list[str] | None = None,
                     url: str = "", timeout: int = 120) -> dict:
    """扫本地库 → 推到服务器。返回服务器回执 + 本地统计。

    证书是自签的 IP 证书（SAN 只有 IP），标准校验过不去，这里显式不校验 ——
    目标地址是用户自己在设置里填的那台机器，走的是内网/固定 IP，不存在中间人风险。
    """
    target = (url or report_url()).rstrip("/")
    man = report_manifest(root, names)
    if not man["authors"]:
        raise dy.DouyinError("本地没有可上报的作品（先在「图库」里扫描一下）")
    body = json.dumps({"authors": man["authors"], "merge": True}, ensure_ascii=False).encode("utf-8")
    req = urlrequest.Request(target + "/api/ext_import", data=body, method="POST",
                             headers={"Content-Type": "application/json",
                                      "User-Agent": "dydl-local/1.0"})
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    t0 = time.time()
    try:
        with urlrequest.urlopen(req, timeout=timeout, context=ctx) as resp:
            raw = resp.read().decode("utf-8", "ignore")
    except urlerror.HTTPError as exc:
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "ignore")[:200]
        except Exception:  # noqa: BLE001
            pass
        raise dy.DouyinError(f"服务器返回 {exc.code}：{detail or exc.reason}") from exc
    except Exception as exc:  # noqa: BLE001
        raise dy.DouyinError(f"连不上服务器（{target}）：{str(exc)[:80]}") from exc
    try:
        got = json.loads(raw or "{}")
    except ValueError:
        got = {"raw": raw[:200]}
    if got.get("ok") is False:
        raise dy.DouyinError(str(got.get("error") or "服务器拒绝了这份清单")[:120])
    out = {"url": target, "ms": int((time.time() - t0) * 1000),
           "authors": man["author_count"], "ids": man["id_count"],
           "added": int(got.get("added") or 0),
           "total_ids": int(got.get("total_ids") or 0),
           "server_authors": int(got.get("authors") or 0),
           "names": [r["name"] for r in man["authors"]][:200]}
    with REPORT_LOCK:
        try:
            tmp = REPORT_STATE_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps({**out, "ts": int(time.time())}, ensure_ascii=False),
                           encoding="utf-8")
            tmp.replace(REPORT_STATE_FILE)
        except OSError:
            pass
    return out


def report_state() -> dict:
    """上次上报的结果（界面打开时贴出来，不用重跑）。"""
    try:
        d = json.loads(REPORT_STATE_FILE.read_text(encoding="utf-8"))
        d = d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        d = {}
    return {"url": report_url(), "default_url": REPORT_DEFAULT_URL, "last": d}


# ---------------------------------------------------------------- 回收站

TRASH_NAME = ".trash"

# ---- 「删掉的别再给我下回来」名单 ----
# 用户在图库里主动删掉的作品，记下作品 ID；「检查更新」时直接跳过，
# 否则下次一查它又冒出来，删了也白删。
IGNORED_FILE = BASE_DIR / "ignored_ids.json"
_IGNORED_LOCK = threading.Lock()


def load_ignored() -> dict:
    try:
        d = json.loads(IGNORED_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except (OSError, ValueError):
        return {}


def save_ignored(d: dict) -> None:
    tmp = IGNORED_FILE.with_suffix(".tmp")
    tmp.write_text(json.dumps(d, ensure_ascii=False), encoding="utf-8")
    tmp.replace(IGNORED_FILE)


def ignored_view() -> dict:
    d = load_ignored()
    return {"count": len(d), "items": list(d.items())[:200]}


def ignored_clear(ids: list[str] | None = None) -> dict:
    """ids 为空 = 整个清空（用户想让某批作品重新参与检查更新）。"""
    with _IGNORED_LOCK:
        d = load_ignored()
        if not ids:
            n = len(d)
            save_ignored({})
            return {"removed": n, "left": 0}
        n = 0
        for i in ids:
            if d.pop(str(i), None) is not None:
                n += 1
        save_ignored(d)
        return {"removed": n, "left": len(d)}


def _mark_ignored(files: list[tuple[Path, str]]) -> int:
    """把刚删掉的文件对应的作品 ID 记进名单。files = [(path, 作者目录名), ...]"""
    if not files:
        return 0
    with _IGNORED_LOCK:
        d = load_ignored()
        added = 0
        now = int(time.time())
        for p, author in files:
            aid = aweme_id_of(p.name)
            if not aid:
                continue
            rec = d.get(aid)
            if rec is None:
                d[aid] = {"author": author, "file": p.name[:120], "ts": now}
                added += 1
            else:
                rec["ts"] = now
        if added or files:
            save_ignored(d)
        return added


def _under(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def delete_files(root: str, paths: list[str], mark_ignored: bool = True) -> dict:
    """把文件移入 <root>/.trash/时间戳/ 而不是永久删除，误删可手工还原。

    ``mark_ignored`` 只对抖音图库有意义（记进「不再下回来」名单）；
    直播录像要传 False —— 它的文件名里是房间号，不该混进那个名单。
    """
    r = Path(root).resolve()
    if not r.is_dir():
        raise dy.DouyinError(f"目录不存在：{r}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    trash = r / TRASH_NAME / stamp
    moved, freed, skipped = 0, 0, []
    removed_files: list[tuple[Path, str]] = []
    for raw in (paths or [])[:5000]:
        try:
            p = Path(raw).resolve()
        except OSError:
            skipped.append(f"{raw}（路径无效）")
            continue
        if p == r or not _under(p, r) or TRASH_NAME in p.parts:
            skipped.append(f"{p.name}（不在下载目录内，已忽略）")
            continue
        if not p.is_file():
            skipped.append(f"{p.name}（文件已不存在）")
            continue
        if p.suffix.lower() not in MEDIA_EXTS:
            skipped.append(f"{p.name}（不是音视频/图片）")
            continue
        try:
            size = p.stat().st_size
            dest = trash / p.parent.name / p.name
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.move(str(p), str(dest))
            moved += 1
            freed += size
            removed_files.append((p, p.parent.name))
        except OSError as exc:  # noqa: BLE001
            skipped.append(f"{p.name}（{exc}）")
    ignored = _mark_ignored(removed_files) if mark_ignored else 0
    return {"moved": moved, "freed": freed, "skipped": skipped[:20],
            "ignored": ignored,
            "trash": str(trash) if moved else ""}


def scan_empty_authors(root: str) -> dict:
    """找出「图库里看不见、但磁盘上还在」的废目录。

    `scan_library` 只显示有媒体的目录，所以这些目录会变成「删除按钮都点不到」的幽灵：
      - 完全空的（删文件时目录没删干净）
      - 只剩 `_author.json` / `_cover.jpg` 的（作品被删光了）
    用户认为「这个作者删不掉」，指的就是这类。
    """
    r = Path(root or "")
    if not r.is_dir():
        return {"dirs": [], "total": 0, "size": 0}
    out = []
    for e in os.scandir(r):
        try:
            if not e.is_dir(follow_symlinks=False) or e.name.startswith("."):
                continue
        except OSError:
            continue
        media, total, size = 0, 0, 0
        for dp, dns, fns in os.walk(e.path):
            dns[:] = [d for d in dns if not d.startswith(".")]
            for f in fns:
                total += 1
                try:
                    size += os.path.getsize(os.path.join(dp, f))
                except OSError:
                    pass
                stem, ext = os.path.splitext(f)
                # 「不是空目录」的判定要放宽到所有能播的东西 —— 图库只认 MEDIA_EXTS，
                # 但这里要是也只用 MEDIA_EXTS，就会把「直播录像放错目录」当成空目录清掉
                # （实测 douyin 根下有 6 个目录装着 .flv 直播录像，共 2.4 GB）。
                if ext.lower() in (MEDIA_EXTS | LIVE_VIDEO_EXTS) and not stem.endswith("_cover"):
                    media += 1
        if media == 0:
            out.append({"name": e.name, "path": e.path, "files": total, "size": size})
    out.sort(key=lambda x: -x["size"])
    return {"dirs": out, "total": len(out), "size": sum(x["size"] for x in out)}


def purge_empty_authors(root: str, names: list[str] | None = None) -> dict:
    """把废目录整搬进回收站。names 为空 = 全清。"""
    r = Path(root or "")
    info = scan_empty_authors(root)
    want = {n for n in (names or []) if n}
    todo = [d for d in info["dirs"] if not want or d["name"] in want]
    if not todo:
        return {"moved": 0, "freed": 0, "left": 0}
    res = delete_authors(root, [d["name"] for d in todo], mark_ignored=False)
    left = scan_empty_authors(root)["total"]
    return {"moved": res["moved"], "freed": res["freed"], "left": left,
            "skipped": res["skipped"]}


def delete_authors(root: str, names: list[str], mark_ignored: bool = True) -> dict:
    """按作者整删：把该作者的**整个文件夹**移进回收站（连子文件夹、封面、_author.json）。

    为什么不是逐个文件删：
      - 「一作品一文件夹」的作品，光删里面的文件会留下一堆空目录；
      - `_author.json`、`<原名>_cover.jpg` 不是音视频，`delete_files` 会跳过它们，
        但作者删干净之后这些残留就没意义了；
      - 同一作者可能因为昵称空格被压而裂成两个目录（见 author_dir_candidates），
        只删主目录会剩半个。
    所以整目录搬走最干净，还原时也只要把目录搬回来。

    删除前先把里面的作品 ID 记进「不再下回来」名单，否则下次检查更新又全列出来。
    """
    r = Path(root).resolve()
    if not r.is_dir():
        raise dy.DouyinError(f"目录不存在：{r}")
    stamp = time.strftime("%Y%m%d-%H%M%S")
    trash = r / TRASH_NAME / stamp
    moved_dirs, freed, skipped = 0, 0, []
    ignored_files: list[tuple[Path, str]] = []
    done: list[str] = []
    for name in (names or [])[:200]:
        name = (name or "").strip()
        if not name:
            continue
        cands = author_dir_candidates(str(r), name)
        if not cands:
            skipped.append(f"{name}（目录不存在）")
            continue
        ok_any = False
        for raw in cands:
            try:
                p = Path(raw).resolve()
            except OSError:
                skipped.append(f"{name}（路径无效）")
                continue
            if p == r or not _under(p, r) or TRASH_NAME in p.parts:
                skipped.append(f"{name}（不在下载目录内）")
                continue
            if not p.is_dir():
                continue
            # 先登记里面的作品 ID（搬走之后就扫不到了）
            try:
                for e in walk_author_entries(str(p)):
                    stem, ext = os.path.splitext(e.name)
                    if ext.lower() not in MEDIA_EXTS or stem.endswith("_cover"):
                        continue          # 旁挂封面不是独立作品，别记进名单
                    ignored_files.append((Path(e.path), p.name))
            except OSError:
                pass
            size = 0
            for dp, _dn, fn in os.walk(p):
                for f in fn:
                    try:
                        size += os.path.getsize(os.path.join(dp, f))
                    except OSError:
                        pass
            try:
                dest = trash / p.name
                n = 1
                while dest.exists():          # 同名撞了（裂目录）就加后缀，别覆盖
                    dest = trash / f"{p.name}~{n}"
                    n += 1
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(dest))
                moved_dirs += 1
                freed += size
                ok_any = True
            except OSError as exc:  # noqa: BLE001
                skipped.append(f"{p.name}（{exc}）")
        if ok_any:
            done.append(name)
            # 置顶记录一起清掉：作者都删了，留个空置顶没意义。
            # 注意 save_lib_pins() 自己会再取一次锁，不能在持锁时调（会死锁）。
            with LIB_PINS_LOCK:
                dropped_pin = LIB_PINS.pop(name, None) is not None
            if dropped_pin:
                save_lib_pins()
    ignored = _mark_ignored(ignored_files) if mark_ignored else 0
    return {"authors": done, "moved": moved_dirs, "freed": freed,
            "skipped": skipped[:20], "ignored": ignored,
            "trash": str(trash) if moved_dirs else ""}


def trash_info(root: str) -> dict:
    """回收站占用情况（文件数与总大小）。"""
    t = Path(root) / TRASH_NAME
    count, size = 0, 0
    if t.is_dir():
        for dirpath, _dirs, files in os.walk(t):
            for fn in files:
                try:
                    size += os.path.getsize(os.path.join(dirpath, fn))
                    count += 1
                except OSError:
                    pass
    return {"exists": t.is_dir(), "count": count, "size": size, "path": str(t)}


def empty_trash(root: str) -> dict:
    """永久清空回收站（只动 <root>/.trash 内部）。"""
    r = Path(root).resolve()
    t = (r / TRASH_NAME).resolve()
    if not t.is_dir() or not _under(t, r) or t == r:
        return {"removed": 0, "size": 0}
    info = trash_info(root)
    shutil.rmtree(t, ignore_errors=True)
    return {"removed": info["count"], "size": info["size"]}


# ---------------------------------------------------------------- 直播录屏
#
# 直播接口 /webcast/room/web/enter/ 对脚本请求一律 444（WAF 比视频接口更严），
# 但真实浏览器能正常拿到 flv/m3u8 直链 → 用 Chromium 打开直播间把流地址「截」下来，
# 再用纯 HTTP 把 FLV 字节流落盘（不依赖 ffmpeg，断流自动续段）。

LIVE_RID_RE = re.compile(r"live\.douyin\.com/(\d{5,})")
# 除了 live.douyin.com/<房间号>，这几种写法也常从分享里带出来
LIVE_RID_RES = (
    LIVE_RID_RE,
    re.compile(r"[?&#]web_rid=(\d{5,})"),
    re.compile(r"/share/live/(\d{5,})"),
    re.compile(r"/follow/live/(\d{5,})"),
)
LIVE_NICK_RE = re.compile(r"[【\[]([^】\]]{1,20})[】\]]")


def _parse_live(text: str) -> tuple[str, str]:
    """从输入里取直播间号；取不到时给出「该怎么改」的提示。返回 (房间号, 提示)。

    注意：分享短链（v.douyin.com/xxx）用普通 HTTP 请求打开一律被 302 到抖音首页，
    换手机 UA 也没用 —— 只有真浏览器打开才会跳到 live.douyin.com/<房间号>。
    所以「有链接但没房间号」时这里返回空提示，交给 resolve_live 用浏览器还原。"""
    t = (text or "").strip()
    if not t:
        return "", "输入是空的，把直播间链接粘进来"
    for rx in LIVE_RID_RES:
        m = rx.search(t)
        if m:
            return m.group(1), ""
    if re.fullmatch(r"\d{5,}", t):          # 直接填房间号
        return t, ""
    if _douyin_urls(t):                     # 分享短链 → 让浏览器去打开
        return "", ""
    return "", "这段文字里没有抖音链接，也没看到房间号（房间号是 5 位以上的一串数字）"


def _douyin_urls(text: str) -> list[str]:
    """文案里的抖音链接（排除已经是直播间直链的）。"""
    out = []
    for u in dy.URL_RE.findall(text or ""):
        if "douyin.com" not in u or LIVE_RID_RE.search(u):
            continue
        out.append(u)
    return out


def extract_live_inputs(text: str) -> list[str]:
    """从一大段文字里挑出所有可录的直播目标：短链 / 房间号直链 / 独立成行的数字房间号。

    一次粘多条（每行一个）就能同时开多路录制；重复的自动去掉。
    """
    t = (text or "").strip()
    if not t:
        return []
    out: list[str] = []
    seen: set[str] = set()

    def add(item: str, key: str) -> None:
        if key and key not in seen:
            seen.add(key)
            out.append(item)

    for u in dy.URL_RE.findall(t):
        if "douyin.com" not in u:
            continue
        m = LIVE_RID_RE.search(u)
        add(u, m.group(1) if m else u)

    # 独立成行的纯数字也算（和链接混着贴也认；重复的按房间号去重）
    for line in t.splitlines():
        s = line.strip().strip(",，;；")
        if re.fullmatch(r"\d{5,}", s):
            add(s, s)
    if not out and re.fullmatch(r"\d{5,}", t):
        add(t, t)
    return out


# ---------------------------------------------------------------- 关注的主播
# 「我关注的主播里谁在播」可以直接从网页版关注列表接口读出来：
# /aweme/v1/web/user/following/list/ 每条带 live_status，直播中的还带 room_data，
# 里面有 web_rid（房间号）和 flv_pull_url（原画/高清/标清直链）——
# 比开浏览器截流快得多，只有地址过期时才需要回退到浏览器那条路。

FOLLOW_API = "https://www.douyin.com/aweme/v1/web"
WEB_COMMON = (
    "device_platform=webapp&aid=6383&channel=channel_pc_web&pc_client_type=1"
    "&version_code=170400&version_name=17.4.0&cookie_enabled=true&platform=PC"
    "&browser_language=zh-CN&browser_platform=Win32&browser_name=Chrome&browser_version=120.0.0.0"
)
BEST_QUALITY_ORDER = ("FULL_HD1", "HD1", "SD1", "SD2")
QUALITY_LABEL = {"FULL_HD1": "原画", "HD1": "高清", "SD1": "标清", "SD2": "流畅"}
FOLLOW_CACHE: dict = {"ts": 0.0, "data": None}
FOLLOW_CACHE_FILE = BASE_DIR / "live_follow_cache.json"


def _follow_cache_load() -> None:
    """启动时载入上次「关注直播」扫描结果（重启后不用重扫一遍）。"""
    try:
        if not FOLLOW_CACHE_FILE.is_file():
            return
        d = json.loads(FOLLOW_CACHE_FILE.read_text(encoding="utf-8"))
        if isinstance(d, dict) and d.get("data"):
            FOLLOW_CACHE["data"] = d["data"]
            FOLLOW_CACHE["ts"] = float(d.get("ts") or 0)
    except (OSError, ValueError):
        pass


def _follow_cache_save() -> None:
    try:
        FOLLOW_CACHE_FILE.write_text(
            json.dumps({"ts": FOLLOW_CACHE.get("ts") or 0,
                        "data": FOLLOW_CACHE.get("data")}, ensure_ascii=False),
            encoding="utf-8")
    except OSError:
        pass
FOLLOW_LOCK = threading.Lock()


def _first_url(obj) -> str:
    """头像/封面这类字段有的是字符串，有的是 {url_list:[...]}。"""
    if isinstance(obj, str):
        return obj
    if isinstance(obj, dict):
        for k in ("url_list", "urlList"):
            vals = obj.get(k) or []
            if vals:
                return vals[0]
        return obj.get("uri") or ""
    return ""


def _web_get_json(path: str) -> dict:
    """调关注列表类的 web 接口。

    抖音这个接口经常「软限流」：HTTP 200 但 body 是空的 {}（十次里有六七次）。
    以前一次就信 → follow_live 翻页时碰到空响应直接当「没有更多」提前结束，
    在播的主播只扫到一部分（实测 6 个在播只找到 2 个）。所以这里空响应/异常重试几次。
    """
    client = get_client()
    last = {}
    delays = (0.0, 0.12, 0.2, 0.35, 0.5, 0.8)     # 第一次立刻请求，后面短退避（以前 0.4/0.8/1.2/1.6 太慢）
    for attempt, delay in enumerate(delays):
        if delay:
            time.sleep(delay)
        try:
            req = urlrequest.Request(f"{FOLLOW_API}/{path}",
                                     headers=client.headers("https://www.douyin.com/"))
            with client.opener.open(req, timeout=8) as resp:   # 8 秒超时（原来 25 太长，限流时一页卡很久）
                raw = resp.read() or b"{}"
            d = json.loads(raw) or {}
        except Exception:  # noqa: BLE001
            d = {}
        if isinstance(d, dict) and (d.get("followings") is not None or d.get("status_code") == 0 or d.get("extra")):
            return d
        last = d if isinstance(d, dict) else {}
    return last


# 直播清晰度排名：origin(原画) 最高，往下依次超清/高清/标清/流畅
_LIVE_Q_RANK = {
    "origin": 100, "uhd": 95,
    "full_hd1": 90, "full_hd": 90, "fullhd": 90,
    "hd1": 70, "hd": 70, "high": 70,
    "sd1": 50, "sd2": 50, "sd": 50, "md": 50,
    "ld": 30,
}
_LIVE_Q_NAME = {
    "origin": "原画", "uhd": "超清",
    "full_hd1": "原画", "full_hd": "原画",
    "hd1": "高清", "hd": "高清", "high": "高清",
    "sd1": "标清", "sd2": "标清", "sd": "标清", "md": "标清",
    "ld": "流畅",
}


def _live_candidates(stream_url: dict) -> list[tuple[str, str]]:
    """从 stream_url 里收集所有可用的直播流：(质量键, flv地址)。

    两个来源都要看：
      - ``flv_pull_url``（关注列表接口给的，档位少，常只有 FULL_HD1/SD1）
      - ``live_core_sdk_data.pull_data.stream_data`` 里的 ``data``（JSON 字符串，
        常含 origin 原画档）—— 只认 flv；hls 不用于录制
    """
    out: list[tuple[str, str]] = []
    flvs = stream_url.get("flv_pull_url") or {}
    if isinstance(flvs, dict):
        for k, v in flvs.items():
            if isinstance(v, str) and v:
                out.append((str(k).lower(), v))
    sdk = stream_url.get("live_core_sdk_data") or {}
    pull = (sdk.get("pull_data") or {}) if isinstance(sdk, dict) else {}
    raw = pull.get("stream_data") if isinstance(pull, dict) else None
    if isinstance(raw, str) and raw.strip().startswith("{"):
        try:
            data = (json.loads(raw) or {}).get("data") or {}
        except (ValueError, TypeError):
            data = {}
        if isinstance(data, dict):
            for q, v in data.items():
                main = (v or {}).get("main") if isinstance(v, dict) else None
                if isinstance(main, dict):
                    u = main.get("flv")
                    if isinstance(u, str) and u:
                        out.append((str(q).lower(), u))
    return out


def _best_live_stream(stream_url: dict) -> tuple[str, str]:
    """挑质量最高的直播流，返回 (质量键, 地址)；没有可用流返回 ("", "")。"""
    cands = _live_candidates(stream_url)
    if not cands:
        return "", ""
    key, url = max(cands, key=lambda kv: (_LIVE_Q_RANK.get(kv[0], 0), 1 if kv[1].startswith("https") else 0))
    return key, url


# ---- 直播档位解析：对齐 biliLive-tools 的 DouYinRecorder.getRoomInfo()/getStream() ----
# 直播流的完整档位在 stream_url.live_core_sdk_data.pull_data.stream_data（JSON 字符串）里；
# 如果直播间开了双屏，stream_url.pull_datas 里是拼接流，优先取它（doubleScreen 默认开）。
# 档位顺序：origin(原画) → uhd(蓝光) → hd(超清) → sd(高清) → ld(标清) → ao(音频) → real_origin(真原画)。
_LIVE_QUALITY_ORDER = ("origin", "uhd", "hd", "sd", "ld", "ao", "real_origin")
_LIVE_QUALITY_LABEL = {
    "origin": "原画", "uhd": "蓝光", "hd": "超清", "sd": "高清",
    "ld": "标清", "ao": "音频流", "real_origin": "真原画",
}
_LIVE_QUALITY_ALIAS = {
    "full_hd1": "origin", "full_hd": "origin", "fullhd": "origin",
    "hd1": "hd", "high": "hd", "sd1": "sd", "sd2": "sd", "md": "sd",
}


def _live_quality_label(key: str) -> str:
    k = (key or "").strip().lower()
    return _LIVE_QUALITY_LABEL.get(k) or _LIVE_Q_NAME.get(k) or k or "未知"


def _live_codec_label(codec: object) -> str:
    c = str(codec or "").strip().lower().replace(".", "")
    if c in ("264", "avc", "h264"):
        return "H.264"
    if c in ("265", "hevc", "h265", "bytevc1"):
        return "H.265"
    return str(codec or "").strip()


def _live_double_screen() -> bool:
    """双屏流开关（默认开，和 biliLive-tools 的 recorder.douyin.doubleScreen=true 一致）。"""
    v = load_settings().get("live_double_screen")
    if v is None:
        return True
    return str(v).strip().lower() not in ("0", "false", "no", "off")


def _live_parse_sdk_params(raw: object) -> dict:
    """取每档流自己的分辨率/编码/码率（stream_data.*.main.sdk_params）。"""
    d = raw
    if isinstance(raw, str):
        try:
            d = json.loads(raw)
        except (ValueError, TypeError):
            d = {}
    if not isinstance(d, dict):
        d = {}
    try:
        vbr = int(d.get("vbitrate") or d.get("v_bit_rate") or 0)
    except (TypeError, ValueError):
        vbr = 0
    return {
        "resolution": str(d.get("resolution") or ""),
        "codec": str(d.get("VCodec") or d.get("v_codec") or d.get("vcodec") or ""),
        "vbitrate": vbr,
    }


def _live_parse_stream_data(raw) -> dict[str, dict]:
    """把 stream_data（JSON 字符串或 dict）转成 {档位: {flv, hls, resolution, codec, vbitrate}}。"""
    data = raw
    if isinstance(raw, str):
        try:
            data = (json.loads(raw) or {}).get("data") or {}
        except (ValueError, TypeError):
            data = {}
    if isinstance(data, dict) and isinstance(data.get("data"), dict):
        data = data["data"]
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict] = {}
    for q, v in data.items():
        main = (v or {}).get("main") if isinstance(v, dict) else None
        if not isinstance(main, dict):
            continue
        flv = main.get("flv") if isinstance(main.get("flv"), str) else ""
        hls = main.get("hls") if isinstance(main.get("hls"), str) else ""
        if flv or hls:
            key = _LIVE_QUALITY_ALIAS.get(str(q).lower(), str(q).lower())
            slot = out.setdefault(key, {"flv": "", "hls": ""})
            if flv and not slot["flv"]:
                slot["flv"] = flv
            if hls and not slot["hls"]:
                slot["hls"] = hls
            for k, val in _live_parse_sdk_params(main.get("sdk_params")).items():
                if val and not slot.get(k):
                    slot[k] = val
    return out


def _live_stream_catalog(stream_url: dict) -> dict[str, dict]:
    """解析 stream_url 的全部清晰度档位，返回按档位排好序的 {key: {flv, hls}}。

    优先顺序和 biliLive-tools 一致：双屏 pull_datas → live_core_sdk_data.pull_data →
    flv_pull_url / hls_pull_url_map。real_origin 由 ao 流去掉 only_audio=1 得到（不保证可用）。
    """
    su = stream_url if isinstance(stream_url, dict) else {}
    out: dict[str, dict] = {}
    pulls = su.get("pull_datas") or {}
    if _live_double_screen() and isinstance(pulls, dict) and pulls:
        first = next(iter(pulls.values()))
        if isinstance(first, dict):
            out = _live_parse_stream_data(first.get("stream_data"))
    if not out:
        sdk = su.get("live_core_sdk_data") or {}
        pull = (sdk.get("pull_data") or {}) if isinstance(sdk, dict) else {}
        out = _live_parse_stream_data(pull.get("stream_data") if isinstance(pull, dict) else None)
    if not out:
        for mp, fmt in ((su.get("flv_pull_url") or {}, "flv"),
                        (su.get("hls_pull_url_map") or {}, "hls")):
            if not isinstance(mp, dict):
                continue
            for q, u in mp.items():
                if not isinstance(u, str) or not u:
                    continue
                key = _LIVE_QUALITY_ALIAS.get(str(q).lower(), str(q).lower())
                slot = out.setdefault(key, {"flv": "", "hls": ""})
                if not slot.get(fmt):
                    slot[fmt] = u
    ao = out.get("ao")
    if isinstance(ao, dict) and "real_origin" not in out:
        real = {}
        for fmt in ("flv", "hls"):
            u = ao.get(fmt) or ""
            if "only_audio=1" in u:
                u = (u.replace("&only_audio=1", "")
                     .replace("?only_audio=1&", "?")
                     .replace("?only_audio=1", ""))
            real[fmt] = u
        if real["flv"] or real["hls"]:
            out["real_origin"] = real

    def rank(k: str) -> int:
        try:
            return _LIVE_QUALITY_ORDER.index(k)
        except ValueError:
            return len(_LIVE_QUALITY_ORDER)

    return {k: out[k] for k in sorted(out, key=rank)}


def _live_pick_stream(catalog: dict[str, dict], quality: str = "origin"):
    """按 quality 选流；没有这一档就回退到第一个可用流（和 biliLive-tools 一致）。

    返回 (档位key, 档位dict, 最终URL, 格式 "flv"|"hls")；无可用流返回 ("", {}, "", "")。
    """
    want = (quality or "origin").strip().lower()
    if want in catalog and (catalog[want].get("flv") or catalog[want].get("hls")):
        keys = [want]
    else:
        keys = [k for k in catalog if catalog[k].get("flv") or catalog[k].get("hls")]
    for k in keys:
        slot = catalog[k]
        if slot.get("flv"):
            return k, slot, slot["flv"], "flv"
        if slot.get("hls"):
            return k, slot, slot["hls"], "hls"
    return "", {}, "", ""


def _live_preferred_quality() -> str:
    q = str(load_settings().get("live_quality") or "origin").strip().lower()
    return q if q in _LIVE_QUALITY_ORDER else "origin"


def _live_quality_value(quality: str) -> str:
    """把下拉框传来的 value/中文 label 归一成档位 key；不认识返回空串。"""
    s = str(quality or "").strip()
    if s.lower() in _LIVE_QUALITY_ORDER:
        return s.lower()
    for k, label in _LIVE_QUALITY_LABEL.items():
        if s == label:
            return k
    return ""


def set_live_quality(quality: str) -> dict:
    """保存「录制画质」；下一次取流/录制使用。"""
    q = _live_quality_value(quality)
    if not q:
        raise dy.DouyinError("不支持的直播录制画质：" + str(quality))
    cur = load_settings()
    cur["live_quality"] = q
    try:
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        raise dy.DouyinError(f"保存设置失败：{exc}") from exc
    # 关注列表/校验缓存里的直链是按旧画质拿的：清掉让下次 follow_live 快速重查新档位
    try:
        LIVE_VERIFY_CACHE["ts"] = 0.0
        LIVE_VERIFY_CACHE["view"] = None
        FOLLOW_CACHE["ts"] = 0.0
    except Exception:  # noqa: BLE001
        pass
    return {"ok": True, "quality": q, "label": _live_quality_label(q)}


def _room_from_follow(u: dict) -> dict | None:
    """把关注列表里的一条（直播中）解析成能直接开录的直播间信息。"""
    try:
        rd = json.loads(u.get("room_data") or "{}")
    except Exception:  # noqa: BLE001
        return None
    su = rd.get("stream_url") or {}
    catalog = _live_stream_catalog(su)
    key, picked, url, fmt = _live_pick_stream(catalog, _live_preferred_quality())
    if not url:
        return None
    owner = rd.get("owner") or {}
    extra = su.get("extra") or {}
    w, h = extra.get("width"), extra.get("height")
    picked_res = str(picked.get("resolution") or "").replace("x", "×").replace("X", "×")
    # 汇总所有档位（给前端展示用），同一质量只留一个；「ao」是纯音频流，不算清晰度档
    all_q: dict[str, str] = {}
    for k, v in catalog.items():
        if k in ("ao", "audio"):
            continue
        all_q.setdefault(_live_quality_label(k), v.get("flv") or v.get("hls") or "")
    return {
        "rid": str(owner.get("web_rid") or u.get("room_id_str") or u.get("room_id") or ""),
        "room_id": str(u.get("room_id_str") or u.get("room_id") or ""),
        "author": u.get("nickname") or owner.get("nickname") or "",
        "avatar": _first_url(u.get("avatar_thumb") or u.get("avatar_medium")),
        "cover": _first_url(u.get("room_cover")) or _first_url(rd.get("cover")),
        "title": rd.get("title") or "",
        "online": int(rd.get("user_count") or 0),
        "quality": _live_quality_label(key),
        "resolution": picked_res or (f"{w}×{h}" if w and h else ""),
        "codec": _live_codec_label(picked.get("codec")),
        "flv": url,
        "hls": picked.get("hls") or "",
        "format": fmt,
        "qualities": all_q,
        "sec_uid": u.get("sec_uid") or "",
    }


FOLLOW_SEEN: dict[str, int] = {}     # 跨次累积：扫过的关注 uid（刷新几次就能凑全）
ROOMS: dict[str, dict] = {}          # rid -> 直播间信息（关注列表里捞到的，留着给「点头像看直播」用）
ROOMS_LOCK = threading.Lock()


FOLLOW_LIVE_BUSY = {"on": False, "err": "", "last_try": 0.0}
FOLLOW_LIVE_TTL = 60                 # 缓存多少秒内算新鲜（不必重扫）
FOLLOW_LIVE_COOLDOWN = 60            # 扫完（不管完整不完整）后 60 秒内不再重扫（避免限流时死循环）



def _follow_live_scan(max_pages: int = 90) -> dict:
    """真正去翻关注列表的慢函数（几十秒），只在后台线程里跑。"""
    me = {}
    try:
        me = _web_get_json(f"user/profile/self/?{WEB_COMMON}").get("user") or {}
    except Exception as exc:  # noqa: BLE001
        raise dy.DouyinError(f"读不到当前账号信息：{str(exc)[:80]}") from exc
    if not me.get("sec_uid"):
        raise dy.DouyinError("还没登录：先到「下载」页扫码登录，才能读你关注的主播")

    total_follow = int(me.get("following_count") or 0)
    BASE = f"user/following/list/?{WEB_COMMON}&sec_user_id={me['sec_uid']}&offset=0&count=20"
    rooms: dict[str, dict] = {}
    seen_this: set[str] = set()      # 本次扫描里见过的（fresh 判断要用本次，不能用跨次累积）
    cursor, step, pages, scanned = 0, 3600, 0, 0
    empty_retry = 0
    _t_begin = time.time()
    while pages < max_pages:
        if time.time() - _t_begin > 90:          # 总时长预算：限流时别无限重试下去
            break
        pages += 1
        try:
            d = _web_get_json(f"{BASE}&max_time={cursor}")
        except Exception as exc:  # noqa: BLE001
            if pages == 1:
                raise dy.DouyinError(f"读取关注列表失败：{str(exc)[:80]}") from exc
            break
        rows = d.get("followings") or []
        if not rows:
            # 空页多半是软限流（接口 200 但 body 空），不是「真的没有更多」：
            # 重试几次；实在拿不到才停，不要直接 break 把后面在播的漏掉。
            if not d.get("has_more") and empty_retry < 5:
                empty_retry += 1
                time.sleep(min(0.8 * empty_retry, 2.0))
                pages -= 1            # 这次不算页数，换个时间重试同一 cursor
                continue
            break
        empty_retry = 0
        fresh = 0
        for u in rows:
            uid = str(u.get("uid") or u.get("sec_uid") or "")
            if not uid:
                continue
            if uid not in seen_this:
                seen_this.add(uid)
                FOLLOW_SEEN[uid] = 1
                fresh += 1
                scanned += 1
            if u.get("live_status") == 1:
                room = _room_from_follow(u)
                if room:
                    rooms[room.get("rid") or room.get("room_id") or uid] = room
        mt = int(d.get("max_time") or 0)
        if not d.get("has_more") or not mt:
            break
        if fresh >= 8:
            step = 3600                       # 这一页吃到了新人，正常往前挪
            cursor = max(0, mt - 1)
        else:
            step = min(max(step * 4, 3600), 7 * 86400)   # 一页几乎全是熟脸 → 往回跳
            cursor = max(0, mt - step)
        if total_follow and scanned >= total_follow:
            break
        time.sleep(0.15)

    # 扫全了吗？：本次新见到的人数 >= 总关注数 → 完整；被限流中途 break → 不完整
    complete = bool(total_follow) and scanned >= total_follow
    items = sorted(rooms.values(), key=lambda x: -(x.get("online") or 0))
    now_ts = int(time.time())
    with ROOMS_LOCK:
        for r in items:
            k = r.get("rid") or r.get("room_id")
            if k:
                r["ts"] = now_ts
                ROOMS[k] = r
    data = {
        "me": me.get("nickname") or "",
        "following": total_follow,
        "scanned": scanned,
        "scanned_all": len(FOLLOW_SEEN),
        "pages": pages,
        "items": items,
        "ts": now_ts,
    }
    if not complete and FOLLOW_CACHE.get("data"):
        # 这次没扫全（限流中途停了）：不能拿不完整的结果覆盖缓存，
        # 否则「在播 4 个」会被一次半途而废的扫描冲成「1 个」。
        old = dict(FOLLOW_CACHE["data"])
        old["stale"] = True
        old["stale_reason"] = "这轮没扫全（被限流中断），先显示上次的结果"
        old["partial"] = {"scanned": scanned, "pages": pages}
        return old
    if not items and FOLLOW_CACHE.get("data"):
        # 这一轮翻到头也没拿到（限流）：把上次的结果先留着，别显示成「没有人在播」
        old = dict(FOLLOW_CACHE["data"])
        old["stale"] = True
        old["stale_reason"] = "这轮被抖音限流，暂时显示上次的结果"
        return old
    with FOLLOW_LOCK:
        FOLLOW_CACHE["data"] = data
        FOLLOW_CACHE["ts"] = time.time()
    _follow_cache_save()
    return data


def _follow_live_bg(max_pages: int = 90) -> None:
    """后台线程：扫完写缓存；出错记 err。"""
    try:
        _follow_live_scan(max_pages=max_pages)
        FOLLOW_LIVE_BUSY["err"] = ""
    except Exception as exc:  # noqa: BLE001
        FOLLOW_LIVE_BUSY["err"] = str(exc)[:140]
    finally:
        FOLLOW_LIVE_BUSY["on"] = False


def _follow_live_view(data: dict | None, age: float | None, busy: bool) -> dict:
    """给前端的视图：带 refreshing / age，前端拿它决定要不要轮询。"""
    if data is None:
        return {"items": [], "refreshing": bool(busy), "age": int(age or 0),
                "me": "", "following": 0, "pages": 0, "scanned": 0, "scanned_all": 0}
    out = dict(data)
    out["refreshing"] = bool(busy)
    out["age"] = int(max(0, age or 0))
    if FOLLOW_LIVE_BUSY.get("err"):
        out["err"] = FOLLOW_LIVE_BUSY["err"]
    return out


REFLOW_API = "https://webcast.amemv.com/webcast/room/reflow/info/"


def _reflow_probe(room_id: str, sec_uid: str = "") -> dict | None:
    """用内部 room_id 查直播间实时状态（reflow 接口）。

    这个接口不走关注列表（关注列表被限流时它通常还能用），0.3 秒一个。
    返回 {status, live(bool), title, flv, quality, resolution}；查不到返回 None。
    """
    room_id = str(room_id or "").strip()
    if not room_id or room_id == "0":
        return None
    try:
        client = get_client()
        params = {
            "room_id": room_id, "sec_user_id": sec_uid or "", "type_id": "0",
            "live_id": "1", "app_id": "1128", "version_code": "99.99.99",
        }
        r = client.get_json(REFLOW_API, params, referer="https://live.douyin.com/")
    except Exception:  # noqa: BLE001
        return None
    room = ((r or {}).get("data") or {}).get("room") if isinstance(r, dict) else None
    if not isinstance(room, dict):
        return None
    su = room.get("stream_url") or {}
    catalog = _live_stream_catalog(su)
    key, picked, url, fmt = _live_pick_stream(catalog, _live_preferred_quality())
    owner = room.get("owner") or {}
    extra = su.get("extra") or {}
    living = str(room.get("status")) == "2"
    picked_res = str(picked.get("resolution") or "").replace("x", "×").replace("X", "×")
    return {
        "status": str(room.get("status") or ""),
        "live": living,
        "title": room.get("title") or "",
        "flv": url if living else "",
        "hls": (picked.get("hls") or "") if living else "",
        "format": fmt if living else "",
        "quality": _live_quality_label(key) if key else "",
        "resolution": picked_res or (f"{extra.get('width')}×{extra.get('height')}" if extra.get("width") else ""),
        "codec": _live_codec_label(picked.get("codec")),
        "web_rid": str(owner.get("web_rid") or ""),       # 真正的房间号（前端「录制」要用它）
        "author": owner.get("nickname") or "",
        "online": int(room.get("user_count") or 0),
    }


def _verify_cached_live(items: list[dict]) -> list[dict]:
    """对缓存里的在播直播间做一次快速实时校验（并发 reflow，约 0.5 秒）。

    - status=2 → 仍在播，保留（顺带刷新 flv 地址，地址过期也不怕）
    - status≠2 → 已下播，剔除
    - 查不到（网络错）→ 保留原样（宁可多看一眼，别误删）
    """
    if not items:
        return items
    import concurrent.futures as cf
    def one(it: dict) -> dict | None:
        rid = str(it.get("room_id") or "")
        if not rid or rid == "0":
            return it
        pr = _reflow_probe(rid, it.get("sec_uid") or "")
        if pr is None:
            return it
        if not pr["live"]:
            return None
        out = dict(it)
        out["online"] = int((it.get("online") or 0))
        if pr.get("flv"):
            out["flv"] = pr["flv"]
        if pr.get("format"):
            out["format"] = pr["format"]
        if pr.get("quality"):
            out["quality"] = pr["quality"]
        if pr.get("resolution"):
            out["resolution"] = pr["resolution"]
        if pr.get("codec"):
            out["codec"] = pr["codec"]
        return out
    try:
        with cf.ThreadPoolExecutor(8) as ex:
            kept = [x for x in ex.map(one, items) if x]
    except Exception:  # noqa: BLE001
        return items
    return kept


LIVE_VERIFY_CACHE: dict = {"ts": 0.0, "view": None}


def _live_quick_verify(data: dict) -> dict | None:
    """不翻关注列表，用 reflow 接口快速校验「谁在播」（约 0.5 秒，并发 8）。

    候选来源两处：
      1. FOLLOW_CACHE 里的 items（上次在播的）
      2. FOLLOW_ALL（following.json）里 live_status=1 的人（带 room_id + sec_uid）
    每个候选都拿 room_id 调 reflow：status=2 保留并刷新 flv，否则剔除。
    返回新的 view；如果候选全都查不到（接口挂了），返回 None 让调用方退回原缓存。
    """
    # 15 秒内用过同一份候选的校验结果 → 直接复用（轮询的时候别反复打 reflow）
    now_v = time.time()
    if LIVE_VERIFY_CACHE.get("view") and now_v - LIVE_VERIFY_CACHE.get("ts", 0) < 15:
        v = dict(LIVE_VERIFY_CACHE["view"])
        v["refreshing"] = FOLLOW_LIVE_BUSY.get("on", False)
        return v
    cands: dict[str, dict] = {}
    for it in (data.get("items") or []):
        rid = str(it.get("room_id") or "")
        if rid and rid != "0":
            cands[rid] = dict(it)
    # following.json：live_status=1 的人
    try:
        fa = FOLLOW_ALL.get("data") or {}
        for u in (fa.get("users") or []):
            if int(u.get("live_status") or 0) != 1:
                continue
            rid = str(u.get("room_id") or "")
            if not rid or rid == "0" or rid in cands:
                continue
            cands[rid] = {
                "rid": "", "room_id": rid,             # rid(房间号) 由 reflow 返回 owner.web_rid 回填
                "author": u.get("nickname") or "", "avatar": u.get("avatar") or "",
                "title": "", "online": 0, "quality": "", "resolution": "", "flv": "",
                "qualities": {}, "sec_uid": u.get("sec_uid") or "",
            }
    except Exception:  # noqa: BLE001
        pass
    if not cands:
        return None
    listed = list(cands.values())
    import concurrent.futures as cf
    def one(it: dict) -> dict | None:
        pr = _reflow_probe(it.get("room_id") or "", it.get("sec_uid") or "")
        if pr is None:
            return {"_unknown": True, **it}
        if not pr["live"]:
            return None
        out = dict(it)
        if pr.get("flv"):
            out["flv"] = pr["flv"]
        if pr.get("format"):
            out["format"] = pr["format"]
        if pr.get("quality"):
            out["quality"] = pr["quality"]
        if pr.get("resolution"):
            out["resolution"] = pr["resolution"]
        if pr.get("codec"):
            out["codec"] = pr["codec"]
        if pr.get("title") and not out.get("title"):
            out["title"] = pr["title"]
        if pr.get("web_rid"):
            out["rid"] = pr["web_rid"]          # 关键：用真正的房间号（不是 uid）
        if pr.get("author") and not out.get("author"):
            out["author"] = pr["author"]
        if pr.get("online"):
            out["online"] = pr["online"]
        return out
    try:
        with cf.ThreadPoolExecutor(8) as ex:
            got = list(ex.map(one, listed))
    except Exception:  # noqa: BLE001
        return None
    if not got or all(x and x.get("_unknown") for x in got):
        return None                                  # 全查不到 → 接口挂了，退回原缓存
    # 注意：`_unknown`（reflow 超时/失败，问不到状态）的项要保留 —— 不能因为
    # 查不到就把它当「已下播」剔除，那会让「3 位在播」变成「1 位在播」。
    live = []
    for x in got:
        if not x:
            continue
        if x.get("_unknown"):
            x = {k: v for k, v in x.items() if k != "_unknown"}
            live.append(x)
        elif x.get("flv"):
            live.append(x)
    live.sort(key=lambda x: -(x.get("online") or 0))
    # 写回 ROOMS：前端拿这里校验出来的 rid（真实房间号）去点「录制」时，
    # start_live_follow 的 by_rid 要能查到（不然会报「已经不在直播了」）。
    try:
        now_ts = int(time.time())
        with ROOMS_LOCK:
            for r in live:
                k = str(r.get("rid") or r.get("room_id") or "")
                if k:
                    r["ts"] = now_ts
                    ROOMS[k] = r
    except Exception:  # noqa: BLE001
        pass
    out = dict(data)
    out["items"] = live
    out["verified"] = True
    out["refreshing"] = FOLLOW_LIVE_BUSY.get("on", False)
    out["age"] = 0
    LIVE_VERIFY_CACHE["view"] = dict(out)
    LIVE_VERIFY_CACHE["ts"] = now_v
    return out


def follow_live(force: bool = False, max_pages: int = 90, quick: bool = False) -> dict:
    """关注的主播里谁在直播 —— **立刻返回**（有缓存给缓存），慢扫描丢后台。

    以前是同步等扫描（限流时几十秒）→ 页面一直转圈。现在：
      - 缓存新鲜（< FOLLOW_LIVE_TTL）→ 直接给
      - 过期 / force → 先给手上的（可能旧），同时后台线程开始重扫；
        前端看到 refreshing=true 就轮询，几秒后自动更新成新的
      - 完全没有缓存（第一次）→ 同步等这一轮（只能等）
    """
    if not _cookie:
        return {"logged_in": False, "items": [], "refreshing": False,
                "me": "", "following": 0, "pages": 0, "scanned": 0, "scanned_all": 0}
    with FOLLOW_LOCK:
        data = FOLLOW_CACHE.get("data")
        age = (time.time() - FOLLOW_CACHE.get("ts", 0)) if FOLLOW_CACHE.get("ts") else None
        fresh = data is not None and age is not None and age < FOLLOW_LIVE_TTL
    if fresh and not force:
        if quick and data is not None:
            # 页面停留时的轻量校验：不翻关注列表，只用 reflow 接口刷新在线人数/在播状态。
            # _live_quick_verify 自己带 15 秒缓存，前端 30 秒轮询不会把接口打爆。
            try:
                v = _live_quick_verify(data)
                if v is not None:
                    return v
            except Exception:  # noqa: BLE001
                pass
        return _follow_live_view(data, age, FOLLOW_LIVE_BUSY.get("on", False))

    need_scan = (not fresh) or force
    cooling = (time.time() - FOLLOW_LIVE_BUSY.get("last_try", 0.0)) < FOLLOW_LIVE_COOLDOWN
    if need_scan and not FOLLOW_LIVE_BUSY["on"] and not (cooling and not force):
        FOLLOW_LIVE_BUSY["on"] = True
        FOLLOW_LIVE_BUSY["last_try"] = time.time()
        threading.Thread(target=_follow_live_bg, args=(max_pages,), daemon=True).start()

    if data is not None:
        # 有东西先给（哪怕旧）—— 页面立即有内容，不等扫描。
        # 顺手用 reflow 接口把「缓存的在播者 + 全量关注里标了 live_status=1 的人」
        # 实时校验一遍（并发 ~0.5 秒）：能立刻剔掉已下播的、补上刚开播的。
        try:
            view = _live_quick_verify(data)
            if view is not None:
                return view
        except Exception:  # noqa: BLE001
            pass
        return _follow_live_view(data, age, FOLLOW_LIVE_BUSY.get("on", False))

    # 第一次没有任何数据：只能等后台这轮扫完
    deadline = time.time() + 240
    while FOLLOW_LIVE_BUSY["on"] and time.time() < deadline:
        time.sleep(0.25)
    with FOLLOW_LOCK:
        data = FOLLOW_CACHE.get("data")
        age = (time.time() - FOLLOW_CACHE.get("ts", 0)) if FOLLOW_CACHE.get("ts") else None
    if data is None:
        raise dy.DouyinError(FOLLOW_LIVE_BUSY.get("err") or "读取关注列表失败，稍后再试")
    return _follow_live_view(data, age, FOLLOW_LIVE_BUSY.get("on", False))


def parse_live_rid(text: str) -> str:
    """从链接/分享文案里取直播间号（web_rid）。"""
    return _parse_live(text)[0]


def _chromium_exe() -> str:
    """找一个可用的完整 Chromium（playwright 的 headless-shell 可能没装）。

    Playwright 的浏览器缓存目录因系统而异：
      Windows: %LOCALAPPDATA%\\ms-playwright
      macOS:   ~/Library/Caches/ms-playwright
      Linux:   ~/.cache/ms-playwright
    新版在 macOS 上用的是 chrome-mac-arm64/Google Chrome for Testing.app，
    旧逻辑只找 chrome-mac/Chromium.app，Mac 上永远找不到。
    """
    import sys

    home = Path.home()
    if sys.platform == "darwin":
        bases = [home / "Library" / "Caches" / "ms-playwright"]
    elif sys.platform.startswith("win"):
        bases = [Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local")) / "ms-playwright"]
    else:
        bases = [home / ".cache" / "ms-playwright",
                 Path(os.environ.get("LOCALAPPDATA") or (home / "AppData" / "Local")) / "ms-playwright"]
    pats = (
        "chromium-*/chrome-win64/chrome.exe",
        "chromium-*/chrome-win/chrome.exe",
        "chromium-*/chrome-linux/chrome",
        "chromium-*/chrome-linux64/chrome",
        "chromium-*/chrome-mac/Chromium.app/Contents/MacOS/Chromium",
        "chromium-*/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium-*/chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
        "chromium-*/chrome-mac/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
    )
    for base in bases:
        for pat in pats:
            for p in sorted(base.glob(pat), reverse=True):
                if p.is_file():
                    return str(p)
    return ""


def _clean_live_name(title: str) -> str:
    t = re.sub(r"\s*-\s*抖音直播\s*$", "", (title or "").strip())
    t = re.sub(r"^(?:【[^】]*】|\[[^\]]*\])", "", t).strip()
    m = re.match(r"^(.+?)的?(?:抖音)?直播间$", t)
    return (m.group(1) if m else t).strip()


QUALITY_NAMES = {"origin": "原画", "high": "超清", "hd": "高清", "sd": "标清", "ld": "流畅"}


def _stream_meta(url: str) -> dict:
    """从流地址的参数里读出清晰度 / 分辨率 / 编码（抖音会写进 query）。"""
    q = urlparse.parse_qs(urlparse.urlparse(url).query)
    code = (q.get("biz_quality") or [""])[0]
    res = (q.get("biz_resolution") or [""])[0]
    vcodec = (q.get("biz_vcodec") or [""])[0].upper()
    vbr = (q.get("biz_vbitrate") or [""])[0]
    return {
        "quality": QUALITY_NAMES.get(code, code or "未知"),
        "quality_code": code,
        "resolution": res.replace("x", "×") if res else "",
        "codec": {"H265": "H.265", "H264": "H.264"}.get(vcodec, vcodec),
        "vbitrate": int(vbr) if vbr.isdigit() else 0,
    }


LIVE_ENTER_API = "https://live.douyin.com/webcast/room/web/enter/"


def _live_room_via_api(rid: str) -> dict | None:
    """直接调直播 web enter 接口拿房间信息（不用开浏览器）。

    跟 biliLive-tools 的 DouYinRecorder.getRoomInfo(api=web) 一样走 a_bogus 签名请求：
    ``stream_url.live_core_sdk_data.pull_data.stream_data`` 带完整档位（含 origin 原画），
    按 quality 选档、FLV 优先、HLS 回退。返回字典；失败返回 None。
    """
    if not rid:
        return None
    try:
        client = get_client()
        params = {
            "web_rid": rid, "app_name": "douyin_web", "live_id": "1",
            "device_platform": "web", "language": "zh-CN", "enter_source": "",
            "is_need_double_stream": "true" if _live_double_screen() else "false",
            "cookie_enabled": "true",
        }
        r = client.get_json(LIVE_ENTER_API, params,
                            referer=f"https://live.douyin.com/{rid}")
    except Exception:  # noqa: BLE001
        return None
    data = r.get("data") if isinstance(r, dict) else None
    if not isinstance(data, dict):
        return None
    rooms = data.get("data") or []
    room = (rooms[0] if isinstance(rooms, list) and rooms else None) or data.get("room")
    if not isinstance(room, dict):
        return None
    su = room.get("stream_url") or {}
    catalog = _live_stream_catalog(su)
    key, picked, url, fmt = _live_pick_stream(catalog, _live_preferred_quality())
    if not url:
        return None
    owner = room.get("owner") or data.get("user") or {}
    extra = su.get("extra") or {}
    w, h = extra.get("width"), extra.get("height")
    meta = _stream_meta(picked.get("flv") or url)
    picked_res = str(picked.get("resolution") or "").replace("x", "×").replace("X", "×")
    qualities: dict[str, str] = {}
    for qk, qv in catalog.items():
        if qk in ("ao", "audio"):
            continue
        qualities.setdefault(_live_quality_label(qk), qv.get("flv") or qv.get("hls") or "")
    return {
        "rid": rid,
        "author": owner.get("nickname") or "",
        "title": room.get("title") or "",
        "flv": url,
        "hls": picked.get("hls") or "",
        "url": url,
        "format": fmt,
        "quality": _live_quality_label(key),
        "resolution": picked_res or (f"{w}×{h}" if w and h else meta.get("resolution", "")),
        "codec": _live_codec_label(picked.get("codec")) or meta.get("codec", ""),
        "vbitrate": int(picked.get("vbitrate") or 0) or meta.get("vbitrate", 0),
        "qualities": qualities,
        "online": str(room.get("status")) == "2",
    }


def _live_room_gone(rid: str) -> bool:
    """接口查一次房间：确认「有这个房间但没在播」返回 True（省掉开浏览器那 10 多秒）。"""
    try:
        client = get_client()
        r = client.get_json(LIVE_ENTER_API, {
            "web_rid": rid, "app_name": "douyin_web", "live_id": "1",
            "device_platform": "web", "language": "zh-CN", "enter_source": "",
            "is_need_double_stream": "true" if _live_double_screen() else "false",
            "cookie_enabled": "true",
        }, referer=f"https://live.douyin.com/{rid}")
        data = (r or {}).get("data") if isinstance(r, dict) else None
        rooms = (data or {}).get("data") or []
        room = (rooms[0] if isinstance(rooms, list) and rooms else None) or (data or {}).get("room")
        if isinstance(room, dict):
            return str(room.get("status")) != "2"
    except Exception:  # noqa: BLE001
        pass
    return False


def _live_url_rank(u: str) -> tuple:
    """按 URL query 里的 biz_quality / 分辨率 / 码率给直播流地址打分（挑最高用）。"""
    m = _stream_meta(u)
    px = 0
    try:
        w, h = (m["resolution"] or "").replace("×", "x").split("x")
        px = int(w) * int(h)
    except Exception:  # noqa: BLE001
        pass
    return (_LIVE_Q_RANK.get(m["quality_code"], 0), px, m["vbitrate"])


def resolve_live(text: str, quick: bool = False) -> dict:
    """解析直播间 → 主播名、标题、FLV/HLS 直链。

    能吃的输入：live.douyin.com/<房间号>、纯数字房间号、分享短链/分享文案
    （短链交给真浏览器还原，网页 302 只会给抖音首页）。
    quick=True 时少等一会儿 —— 录制中断后「还在播吗」的确认用它，别让用户干等。
    """
    rid, why = _parse_live(text)
    urls = [] if rid else _douyin_urls(text)
    if not rid and not urls:
        raise dy.DouyinError(why)
    # 先走接口（快、而且能拿到 stream_data 里的原画档），启动时少了开浏览器那 5~15 秒。
    if rid:
        api_room = _live_room_via_api(rid)
        if api_room is None and _live_room_gone(rid):
            # 接口能确认这个房间已经下播（status != 2）→ 不用再开浏览器等了
            return {"rid": rid, "author": "", "title": "", "flv": "", "hls": "",
                    "online": False, "quality": "", "resolution": "", "codec": "",
                    "format": "",
                    "message": "没拿到流地址：直播间已下播或没在播"}
        if api_room and api_room.get("flv"):
            tail = " · ".join(x for x in (api_room.get("quality"), api_room.get("resolution"),
                                          api_room.get("codec")) if x)
            msg = "直播中，可以开始录制" + (f"（{tail}）" if tail else "")
            return {
                "rid": rid,
                "author": _clean_live_name(api_room.get("title") or "") or api_room.get("author") or f"直播间{rid}",
                "title": api_room.get("title") or "",
                "flv": api_room.get("flv") or "",
                "hls": api_room.get("hls") or "",
                "format": api_room.get("format") or ("flv" if api_room.get("flv") else ""),
                "online": True,
                "quality": api_room.get("quality") or "",
                "resolution": api_room.get("resolution") or "",
                "codec": api_room.get("codec") or "",
                "message": msg,
            }
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:
        raise dy.DouyinError("缺少 playwright：pip install playwright && playwright install chromium") from exc

    hits: dict[str, list[str]] = {"flv": [], "hls": []}
    title = ""
    landed = ""
    with sync_playwright() as p:
        # --no-proxy-server：直播页必须直连。Windows 系统代理开着但代理软件已经退出时，
        # Chromium 会照系统设置去连一个死掉的端口，报 ERR_PROXY_CONNECTION_FAILED，
        # 于是「断流后重新取地址」这一步永远失败，录制就被判定为拉不到数据而停止。
        kw: dict = {"headless": True,
                    "args": ["--mute-audio", "--disable-blink-features=AutomationControlled",
                             "--no-proxy-server"]}
        exe = _chromium_exe()
        if exe:
            kw["executable_path"] = exe
        browser = p.chromium.launch(**kw)
        try:
            ctx = browser.new_context(viewport={"width": 1280, "height": 800}, user_agent=dy.UA)
            page = ctx.new_page()

            def on_req(r):
                u = r.url
                if ".flv" in u:
                    hits["flv"].append(u)
                elif ".m3u8" in u:
                    hits["hls"].append(u)

            page.on("request", on_req)
            start = f"https://live.douyin.com/{rid}" if rid else urls[0]
            page.goto(start, wait_until="domcontentloaded", timeout=45000)
            # 短链要先跳进直播间，起播后再抓流地址，最多等 15 秒（quick 模式 10 秒）
            for _ in range(20 if quick else 30):
                if not rid:
                    m = LIVE_RID_RE.search(page.url)
                    if m:
                        rid = m.group(1)
                if rid and (hits["flv"] or hits["hls"]):
                    break
                page.wait_for_timeout(500)
            # 标题/主播名比流地址晚一点渲染，再多等两三秒
            for _ in range(4 if quick else 12):
                try:
                    title = page.title() or ""
                except Exception:  # noqa: BLE001
                    title = ""
                if title and "抖音直播" not in title:
                    break
                if title and title.strip() and not title.startswith("抖音"):
                    break
                page.wait_for_timeout(300)
            if not title or title.strip() in ("抖音直播", "抖音"):
                try:  # 兜底：页面正文第一行通常是主播昵称
                    first = (page.inner_text("body") or "").strip().splitlines()
                    first = [x.strip() for x in first if x.strip() and x.strip() != "开启读屏标签"]
                    if first:
                        title = first[0]
                except Exception:  # noqa: BLE001
                    pass
            landed = page.url
        finally:
            browser.close()

    if not rid:
        where = (landed or "").split("?")[0] or "未知页面"
        raise dy.DouyinError(
            f"短链用浏览器打开了，但停在 {where}，没进到直播间 —— 这场直播应该已经结束了。"
            "请在直播间里点右上角「分享 → 复制链接」，拿到 https://live.douyin.com/123456789 "
            "这种地址（或只填那串数字）"
        )

    author = _clean_live_name(title) or f"直播间{rid}"
    online = bool(hits["flv"] or hits["hls"])
    # 页面会同时请求好几个清晰度的流（原画/超清/高清/标清），不能直接拿第一个：
    # 按「清晰度排名 → 分辨率像素数 → 码率」挑最高画质那一条（原画优先）。
    _rank = {"origin": 5, "high": 4, "hd": 3, "sd": 2, "ld": 1}
    def _score(u: str) -> tuple:
        m = _stream_meta(u)
        px = 0
        try:
            w, h = (m["resolution"] or "").replace("×", "x").split("x")
            px = int(w) * int(h)
        except Exception:  # noqa: BLE001
            pass
        return (_rank.get(m["quality_code"], 0), px, m["vbitrate"])
    flv_urls = sorted(hits["flv"], key=_score, reverse=True)
    hls_urls = sorted(hits["hls"], key=_score, reverse=True)
    best_flv = flv_urls[0] if flv_urls else ""
    best_hls = hls_urls[0] if hls_urls else ""
    meta = _stream_meta(best_flv or best_hls)
    msg = "直播中，可以开始录制" if online else "没拿到流地址：可能未开播、需要登录或是录播"
    if online:
        tail = " · ".join(x for x in (meta["quality"], meta["resolution"], meta["codec"]) if x)
        msg += f"（{tail}）" if tail else ""
    return {
        "rid": rid,
        "author": author,
        "title": title,
        "flv": best_flv,
        "hls": best_hls,
        "format": "flv" if best_flv else ("hls" if best_hls else ""),
        "online": online,
        "quality": meta["quality"],
        "resolution": meta["resolution"],
        "codec": meta["codec"],
        "message": msg,
    }


def _ffmpeg_exe() -> str:
    p = shutil.which("ffmpeg")
    if p:
        return p
    local = Path(__file__).resolve().parent / "bin" / ("ffmpeg.exe" if os.name == "nt" else "ffmpeg")
    if not local.is_file():
        return ""
    # 解压/拷贝后 macOS 可能丢了执行位：这里自动补上，避免每段都报
    # [Errno 13] Permission denied，不用再手动 chmod +x。
    if os.name != "nt" and not os.access(local, os.X_OK):
        try:
            local.chmod(local.stat().st_mode | 0o111)
        except OSError:
            pass
    return str(local)


LIVE_SEGMENT_SECONDS_DEFAULT = 1800


def _live_segment_seconds() -> int:
    """定时切段的秒数（默认 1800s = 30 分钟；0 = 只在断流时切，不按时间切）。

    跟 biliLive-tools 的 StreamManager / FFmpegDownloader 分段思路一致：拉流交给
    ffmpeg，每隔一段时间换一个分段文件，某一段写坏了也不会连累整场。
    可在 settings.json 用 live_segment_seconds 改，也可以用 DYDL_LIVE_SEGMENT 临时覆盖。
    """
    raw = os.environ.get("DYDL_LIVE_SEGMENT")
    if raw is None:
        raw = load_settings().get("live_segment_seconds", LIVE_SEGMENT_SECONDS_DEFAULT)
    try:
        n = int(float(raw))
    except (TypeError, ValueError):
        n = LIVE_SEGMENT_SECONDS_DEFAULT
    return max(0, min(n, 24 * 3600))


LIVE_SEGMENT_COUNT_DEFAULT = 1


def _live_segment_count() -> int:
    """分段数量（默认 1 = 不分段；2 及以上 = 录满这么多段后自动停止）。可用 DYDL_LIVE_SEGMENT_COUNT 覆盖。"""
    raw = os.environ.get("DYDL_LIVE_SEGMENT_COUNT")
    if raw is None:
        raw = load_settings().get("live_segment_count", LIVE_SEGMENT_COUNT_DEFAULT)
    try:
        n = int(float(raw))
    except (TypeError, ValueError):
        n = LIVE_SEGMENT_COUNT_DEFAULT
    return max(1, min(n, 9999))


def set_live_segment_settings(seconds, count) -> dict:
    """保存直播分段设置：每段秒数（0 = 不按时间切）与分段数量（1 = 不分段）。"""
    try:
        sec = int(float(str(seconds).strip()))
    except (TypeError, ValueError):
        raise dy.DouyinError("分段时长要填秒数（0 = 不按时间切段）")
    try:
        cnt = int(float(str(count).strip()))
    except (TypeError, ValueError):
        raise dy.DouyinError("分段数量要填整数（1 = 不分段）")
    if sec < 0 or sec > 24 * 3600:
        raise dy.DouyinError("分段时长要在 0–86400 秒之间（0 = 不按时间切段）")
    if 0 < sec < 5:
        raise dy.DouyinError("分段时长最少 5 秒（0 = 不按时间切段）")
    if cnt < 1 or cnt > 9999:
        raise dy.DouyinError("分段数量要在 1–9999 之间（1 = 不分段）")
    cur = load_settings()
    cur["live_segment_seconds"] = sec
    cur["live_segment_count"] = cnt
    try:
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        raise dy.DouyinError(f"保存设置失败：{exc}") from exc
    return {"ok": True, "seconds": sec, "count": cnt}


LIVE_FORMAT_DEFAULT = "mp4"
_LIVE_FORMAT_LABELS = {"mp4": "MP4（默认）", "flv": "FLV", "ts": "TS"}
_LIVE_FORMAT_NAMES = {"mp4": "MP4", "flv": "FLV", "ts": "TS"}


def _live_output_format() -> str:
    v = str(load_settings().get("live_format") or LIVE_FORMAT_DEFAULT).strip().lower()
    return v if v in _LIVE_FORMAT_LABELS else LIVE_FORMAT_DEFAULT


def set_live_format(fmt: str) -> dict:
    """保存录制格式：mp4（FLV 分段后自动合并）/ flv / ts。"""
    v = str(fmt or "").strip().lower()
    if v not in _LIVE_FORMAT_LABELS:
        raise dy.DouyinError("不支持的录制格式：" + str(fmt))
    cur = load_settings()
    cur["live_format"] = v
    try:
        SETTINGS_FILE.write_text(json.dumps(cur, ensure_ascii=False), encoding="utf-8")
    except OSError as exc:
        raise dy.DouyinError(f"保存设置失败：{exc}") from exc
    return {"ok": True, "format": v, "label": _LIVE_FORMAT_NAMES[v]}


_PULL_OPENER: urlrequest.OpenerDirector | None = None
_PULL_LOCK = threading.Lock()


def _pull_opener() -> urlrequest.OpenerDirector:
    """专门用来拉直播流的 opener（不复用下载用的那个）。

    抖音的 FLV 地址会 302 到 `2409_8c04_..._.bytefcdnrd.com` 这种「拿 IP 拼出来的域名」，
    这些边缘节点挂的证书跟主机名不匹配 —— 用默认 SSL 上下文去连，必然
    CERTIFICATE_VERIFY_FAILED，表现到上层就是拉不到数据（有时是 10054 连接被强断）。
    VLC / ffmpeg 这类播放器同样不校验，所以这里给一个不做校验的上下文。
    """
    global _PULL_OPENER
    with _PULL_LOCK:
        if _PULL_OPENER is None:
            proxy = (load_settings().get("proxy") or "").strip()
            handlers = [urlrequest.ProxyHandler({"http": proxy, "https": proxy} if proxy else {})]
            handlers.append(urlrequest.HTTPSHandler(context=ssl._create_unverified_context()))
            _PULL_OPENER = urlrequest.build_opener(*handlers)
        return _PULL_OPENER


def live_dir_for(root: str, rid: str, author: str) -> Path:
    """这次录制该落哪个目录：**优先复用这个房间号已有的目录**。

    以前是 `root/safe_filename(主播名)` 直接拼 —— 主播一改名就凭空多一个目录，
    同一个主播在库里变成两行（实测「鹭」+「直播加载中」、「蹄儿朝西」+
    「蹄儿朝西 体力不支」）。房间号不会变，所以先按房间号找一遍已有目录。
    """
    base = Path(root)
    rid = str(rid or "").strip()
    if rid:
        try:
            with os.scandir(base) as it:
                for e in it:
                    if not e.is_dir(follow_symlinks=False):
                        continue
                    try:
                        with os.scandir(e.path) as it2:
                            for f in it2:
                                m = LIVE_FILE_RE.match(os.path.splitext(f.name)[0])
                                if m and m.group("rid") == rid:
                                    return Path(e.path)
                    except OSError:
                        continue
        except OSError:
            pass
    return base / (dy.safe_filename(author or f"直播间{rid}", 60) or rid or "unknown")


class LiveRec:
    """一路直播录制任务：FFmpeg 子进程拉流写 FLV，断流自动换地址、分段。

    和 biliLive-tools 的 FFmpegDownloader 一样的拉流方式：
      ffmpeg -rw_timeout ... -user_agent ... -headers ... -i <FLV/HLS直链> \
             -c copy -fflags +genpts+igndts -t 90 -f flv <part.flv>
    录完/停止后用 ffmpeg concat 把各段无损合成一个 MP4（由 _post_process 负责）。
    """

    def __init__(self, rid: str, author: str, title: str, flv: str, root: str, meta: dict | None = None):
        self.id = uuid.uuid4().hex[:12]
        self.rid, self.author, self.title, self.flv = rid, author, title, flv
        meta = meta or {}
        self.quality = meta.get("quality", "")
        self.resolution = meta.get("resolution", "")
        self.codec = meta.get("codec", "")
        self.format = meta.get("format") or ("hls" if ".m3u8" in (flv or "").lower() else "flv")
        self.output_format = meta.get("output_format") or _live_output_format()
        self.engine = "FFmpeg"
        self.segment_seconds = _live_segment_seconds()
        self.segment_limit = _live_segment_count()
        if self.segment_limit == 1:     # 数量填 1 = 不分段，一直录到手动停止
            self.segment_seconds = 0
        self.ff_pid = 0                 # 正在跑的 ffmpeg 进程号（蓝绿切换/崩溃恢复时清理用）
        self.root = Path(root)
        self.dir = live_dir_for(str(self.root), rid, author)
        self.stamp = time.strftime("%Y%m%d_%H%M%S")
        self.status = "running"
        self.stop_flag = False
        self.bytes = 0
        self.part_no = 0
        self.files: list[str] = []
        self.errors: list[str] = []
        self.started = time.time()
        self.ended = 0.0
        self.end_reason = ""
        self.finalizing = False
        self.lock = threading.Lock()

    # ---------- 对外快照 ----------
    def snapshot(self) -> dict:
        with self.lock:
            secs = round((self.ended or time.time()) - self.started, 1)
            # 「分段」只算真正落了内容的段：重连失败的空段不该让用户以为录碎了
            real = 0
            for f in self.files:
                try:
                    if Path(f).is_file() and Path(f).stat().st_size > 0:
                        real += 1
                except OSError:
                    pass
            return {
                "id": self.id, "rid": self.rid, "author": self.author, "title": self.title,
                "status": self.status, "bytes": self.bytes, "seconds": secs,
                "speed": int(self.bytes / secs) if secs > 0.5 else 0,
                "files": list(self.files), "errors": self.errors[-4:],
                "dir": str(self.dir), "part": real or self.part_no,
                "quality": self.quality, "resolution": self.resolution, "codec": self.codec,
                "format": self.format, "engine": self.engine,
                "output_format": getattr(self, "output_format", "mp4"),
                "segment_seconds": int(getattr(self, "segment_seconds", 0) or 0),
                "segment_limit": int(getattr(self, "segment_limit", 0) or 0),
                "finalizing": bool(getattr(self, "finalizing", False)),
                "stopping": bool(self.stop_flag and self.status == "running" and not self.finalizing),
                "end_reason": self.end_reason,
            }

    def _part_path(self, n: int) -> Path:
        name = _clean_live_name(self.title) or self.author or self.rid
        safe = dy.safe_filename(name, 40) or self.rid
        ext = ".ts" if getattr(self, "output_format", "mp4") == "ts" else ".flv"
        return self.dir / (f"直播_{safe}_{self.rid}_{self.stamp}" + (ext if n == 1 else f"_p{n}{ext}"))

    @staticmethod
    def _ffmpeg_tail(log_text: str) -> str:
        lines = [x.strip() for x in (log_text or "").splitlines() if x.strip()]
        return " | ".join(lines[-3:])[:240]

    def _ffmpeg_cmd(self, path: Path, seconds: int) -> list[str]:
        """按 biliLive-tools FFmpegDownloader 的参数搭 ffmpeg 命令。"""
        ff = _ffmpeg_exe()
        url = self.flv or ""
        cmd = [ff, "-hide_banner", "-y", "-loglevel", "warning",
               # FFmpegDownloader 的 ffmpegInputOptions
               "-rw_timeout", "10000000", "-timeout", "10000000",
               "-user_agent", dy.UA,
               "-headers", "Origin: https://live.douyin.com\r\nReferer: https://live.douyin.com/\r\n"]
        if getattr(self, "format", "") == "hls" or ".m3u8" in url.lower():
            cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3"]
        proxy = (load_settings().get("proxy") or "").strip()
        if proxy:
            cmd += ["-http_proxy", proxy]
        cmd += ["-i", url]
        if seconds > 0:
            cmd += ["-t", str(seconds)]
        if getattr(self, "output_format", "mp4") == "ts":
            cmd += ["-c", "copy", "-fflags", "+genpts+igndts", "-f", "mpegts", str(path)]
        else:
            cmd += ["-c", "copy", "-fflags", "+genpts+igndts", "-f", "flv", str(path)]
        return cmd

    def _record_once(self, client: dy.Client, path: Path) -> int:
        """跑一个 ffmpeg 子进程：拉流 → 写到 path，最多录 seconds 秒。

        返回这次落盘的字节数。正常结束（到了定时切段点）或被用户停止都返回字节数；
        一个字节都没拿到时抛 DouyinError（交由 run() 走重连/下播判断）。
        """
        if not _ffmpeg_exe():
            raise dy.DouyinError("找不到 ffmpeg：请把 ffmpeg.exe 放到 源码/bin/ 目录")
        seconds = int(getattr(self, "segment_seconds", _live_segment_seconds()) or 0)
        with self.lock:
            if str(path) not in self.files:
                self.files.append(str(path))
        _live_jobs_save()                       # 新分段一开就落盘（切换后能接回）
        logf = tempfile.TemporaryFile()
        try:
            proc = subprocess.Popen(
                self._ffmpeg_cmd(path, seconds),
                stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=logf,
                creationflags=0x08000000 if os.name == "nt" else 0,
            )
        except Exception:
            logf.close()
            with self.lock:
                if str(path) in self.files:
                    self.files.remove(str(path))
            raise

        with self.lock:
            self.ff_pid = proc.pid
        _live_jobs_save()
        started = time.time()
        last_save = started
        last_growth = started
        prev_size = 0
        asked_stop = False
        stop_deadline = 0.0
        rc: int | None = None
        try:
            while True:
                rc = proc.poll()
                try:
                    size = path.stat().st_size
                except OSError:
                    size = 0
                if size > prev_size:
                    with self.lock:
                        self.bytes += size - prev_size
                    prev_size = size
                    last_growth = time.time()
                now = time.time()
                if now - last_save >= 5:        # 录制中定期落盘进度，蓝绿切换后可接回
                    _live_jobs_save()
                    last_save = now
                if rc is not None:
                    break
                if self.stop_flag and not asked_stop:
                    asked_stop = True
                    stop_deadline = now + 2      # ffmpeg 正常吃 q 通常一秒内退出；别干等 12 秒
                    try:
                        if proc.stdin:
                            proc.stdin.write(b"q\n")       # ffmpeg 收到 q 会写完尾部正常退出
                            proc.stdin.flush()
                    except Exception:  # noqa: BLE001
                        pass
                if asked_stop and now > stop_deadline:
                    try:
                        proc.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        proc.wait(timeout=3)
                    except Exception:  # noqa: BLE001
                        try:
                            proc.kill()
                        except Exception:  # noqa: BLE001
                            pass
                    break
                # 兜底：ffmpeg 的 -rw_timeout 没触发、也不再有数据增长
                if not asked_stop and now - last_growth > 60 and now - started > 60:
                    try:
                        proc.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                    break
                # 兜底：-t 没生效时别无限挂着
                if not asked_stop and seconds > 0 and now - started > seconds + 120:
                    try:
                        proc.terminate()
                    except Exception:  # noqa: BLE001
                        pass
                    break
                time.sleep(0.1 if asked_stop else 0.25)

            try:
                size = path.stat().st_size
            except OSError:
                size = 0
            if size > prev_size:
                with self.lock:
                    self.bytes += size - prev_size
                prev_size = size
            if proc.poll() is None:
                try:
                    proc.wait(timeout=5)
                except Exception:  # noqa: BLE001
                    try:
                        proc.kill()
                    except Exception:  # noqa: BLE001
                        pass
            rc = proc.poll()
        finally:
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:  # noqa: BLE001
                pass
            with self.lock:
                self.ff_pid = 0
            try:
                logf.seek(0)
                log_text = logf.read().decode("utf-8", "replace")
            finally:
                logf.close()
            _live_jobs_save()

        got = prev_size
        if got <= 0:
            with self.lock:
                if str(path) in self.files:
                    self.files.remove(str(path))
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
            if asked_stop:
                return 0
            detail = self._ffmpeg_tail(log_text) or f"ffmpeg 退出码 {rc}"
            raise dy.DouyinError(f"FFmpeg 没有拿到数据：{detail}")
        if rc not in (0, None) and not self.stop_flag:
            with self.lock:
                self.errors.append(
                    f"第 {self.part_no} 段异常结束，已自动重连"
                    f"（FFmpeg：{self._ffmpeg_tail(log_text)[:70]}）")
        return got

    def _refresh_url(self) -> bool | None:
        """重进直播间拿一条新的流地址（CDN 换节点、地址过期时用）。
        True=换到新地址，False=直播间已经没了（下播），None=这次刷新没成功（网络/浏览器问题）。"""
        try:
            with LIVE_REFRESH_LOCK:          # 多路同时断流时别一起开一堆无头浏览器
                info = resolve_live(f"https://live.douyin.com/{self.rid}", quick=True)
        except Exception as exc:  # noqa: BLE001
            msg = str(exc).splitlines()[0][:90]
            hint = ""
            if "PROXY" in msg.upper():
                hint = "（系统代理开着但代理软件没在跑？关掉系统代理或把它启动起来）"
            with self.lock:
                self.errors.append(f"刷新流地址失败{hint}：{msg[:60]}")
            return None
        if not info.get("flv"):
            return False
        with self.lock:
            self.flv = info["flv"]
            self.format = info.get("format") or ("hls" if ".m3u8" in self.flv.lower() else "flv")
            self.quality = info.get("quality") or self.quality
            self.resolution = info.get("resolution") or self.resolution
            self.codec = info.get("codec") or self.codec
            self.errors.append("已换用新的流地址")
        return True

    def run(self) -> None:
        try:
            self.dir.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            with self.lock:
                self.status = "error"
                self.errors.append(f"创建目录失败：{exc}")
                self.ended = time.time()
            return
        client = get_client()
        zeros = 0          # 连续几次一个字节都没拉到
        fails = 0          # 「还在播吗」确认失败的次数
        # 90s 定时切段后段数会比较多（8 小时 ≈ 320 段），别用以前的 80 上限
        while self.part_no < 20000 and not self.stop_flag:
            if self.stop_flag:
                break
            # 数量 > 1 时：已经录满这么多有效分段就自动停止（停止后自动合并）；1 = 不分段
            if self.segment_limit > 1:
                _done_parts = 0
                for _f in list(self.files):
                    try:
                        if Path(_f).is_file() and Path(_f).stat().st_size > 0:
                            _done_parts += 1
                    except OSError:
                        pass
                if _done_parts >= self.segment_limit:
                    with self.lock:
                        self.end_reason = f"已录满设置的 {self.segment_limit} 个分段，自动停止录制"
                    break
            _live_jobs_save()               # 段号/文件变了就更新一次落盘
            self.part_no += 1
            path = self._part_path(self.part_no)
            dead_link = False
            try:
                got = self._record_once(client, path)
            except Exception as exc:  # noqa: BLE001
                got = 0
                msg = str(exc)
                # 404/403/410 = 这条播放地址已经失效（签名过期/换 CDN），
                # 拿它再试一百次也没用，直接去重新解析地址
                dead_link = any(k in msg for k in ("404", "403", "410", "Not Found", "Forbidden"))
                with self.lock:
                    self.errors.append(
                        f"第 {self.part_no} 段没接上（{msg[:46]}），重新取流地址…" if dead_link
                        else f"第 {self.part_no} 段中断：{msg[:70]}")
                if path.exists() and path.stat().st_size == 0:
                    path.unlink(missing_ok=True)
            if self.stop_flag:
                break
            if got:
                zeros = 0
                fails = 0
                time.sleep(0.2)        # 定时切段（同一个地址）或断流：稍等就续下一段
                continue
            if dead_link:
                zeros = 0             # 地址死了，跳过「原地址再试一次」
            else:
                zeros += 1
                if zeros == 1:
                    time.sleep(1.5)    # 先拿原地址再试一次，很多断流一秒就好
                    continue
            # 连续两次零字节：问一下直播间还开着没有（这一步会开个无头浏览器，但结论最准）
            alive = self._refresh_url()
            if alive is False:
                with self.lock:
                    self.status = "ended"          # 前端显示「直播已结束（自动停止）」
                    self.end_reason = "直播已结束，已自动停止"
                    self.errors.append("检测到主播已下播，自动停止录制")
                break
            if alive is True:
                zeros = 0
                continue
            fails += 1
            if fails >= 5:
                with self.lock:
                    self.end_reason = f"连续 {fails} 次换不到新流地址，已停止"
                    self.errors.append("连续多次换不到流地址（网络/代理/平台限制），已停止；"
                                       "重新点「录制」就能接着录")
                break
            zeros = 0
            time.sleep(min(5 * fails, 30))     # 5s → 10s → 15s → 20s，别一秒一次硬撞
        else:
            with self.lock:
                if self.status == "running":
                    self.end_reason = "重连次数用尽，已停止"
                self.errors.append("重连次数用尽，已停止")
        # 结束：清理空分段 + 有 ffmpeg 就顺手转 MP4
        with self.lock:
            for f in list(self.files):
                p = Path(f)
                try:
                    if p.stat().st_size == 0:
                        p.unlink(missing_ok=True)
                        self.files.remove(f)
                except OSError:
                    pass
            if self.status == "running":
                self.status = "done"
            self.ended = time.time()
            self.finalizing = True       # 还在合并/转码：前端要继续轮询，别停在旧的分段列表
        _live_jobs_save()
        try:
            self._post_process()
        finally:
            with self.lock:
                self.finalizing = False
            _live_jobs_save()
            try:
                _live_history_add(self.snapshot())
            except Exception:  # noqa: BLE001
                pass

    def _merge_parts(self, ff: str, flvs: list[Path]) -> Path | None:
        """断流重连留下的多段，拼成一个整片 MP4。

        同一次录制、同一路流、编码参数一致，用 concat 分离器 + `-c copy` 直接拼，不重编码，
        几十 GB 也就一两分钟。失败就原样保留分段（各段照常转 MP4），不会丢东西。
        """
        base = self._part_path(1)              # 第一段的名字就是整场的名字
        dst = base.with_suffix(".mp4")
        lst = base.with_name(base.name + ".concat.txt")
        flags = 0x08000000 if os.name == "nt" else 0
        try:
            total = sum(p.stat().st_size for p in flvs)
        except OSError:
            return None
        try:
            lst.write_text("\n".join(f"file '{p.as_posix()}'" for p in flvs) + "\n",
                           encoding="utf-8")
            subprocess.run([ff, "-y", "-loglevel", "error",
                            "-f", "concat", "-safe", "0", "-i", str(lst),
                            "-c", "copy", "-movflags", "+faststart", str(dst)],
                           check=True, timeout=3600, creationflags=flags)
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                self.errors.append(f"多段合并失败，已保留分段：{str(exc)[:50]}")
            dst.unlink(missing_ok=True)
            return None
        finally:
            try:
                lst.unlink(missing_ok=True)
            except OSError:
                pass
        try:
            size = dst.stat().st_size if dst.is_file() else 0
        except OSError:
            size = 0
        if size < total * 0.9:                 # 合出来明显偏小 → 认输，别删原始分段
            with self.lock:
                self.errors.append("多段合并出来的文件偏小，已保留分段")
            dst.unlink(missing_ok=True)
            return None
        for p in flvs:
            if p.name.lower() == dst.name.lower():
                continue                       # 万一输出和某段同名，绝不连输出一起删
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        return dst

    def _relocate(self) -> None:
        """录完把这一场的目录搬到当前设置的保存位置。

        两种情况会用到：录制途中改了保存路径；或者这条是在老路径上开的（比如跨盘换目录后，
        之前开着的任务还在老盘上写）。目标目录里已有同名文件就改名，不覆盖任何东西。
        """
        target_root = (load_settings().get("live_root") or "").strip().replace("\\", "/")
        if not target_root:
            return
        try:
            src = self.dir.resolve()
            dst_root = Path(target_root).resolve()
        except OSError:
            return
        if str(src).lower().startswith(str(dst_root).lower() + os.sep) or src == dst_root:
            return                                  # 已经躺在目标目录里了
        dst_dir = dst_root / src.name
        moved = 0
        for f in list(self.files):
            p = Path(f)
            if not p.is_file():
                continue
            dst = dst_dir / p.name
            try:
                if dst.exists() and dst.stat().st_size != p.stat().st_size:
                    dst = dst.with_name(f"{dst.stem} (2){dst.suffix}")
                dst_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(p), str(dst))
            except OSError as exc:
                with self.lock:
                    self.errors.append(f"搬到 {target_root} 失败（文件还在 {self.dir}）：{str(exc)[:50]}")
                return
            with self.lock:
                if f in self.files:
                    self.files[self.files.index(f)] = str(dst)
            moved += 1
        if moved:
            with self.lock:
                self.dir = dst_dir
                self.errors.append(f"已归档到 {target_root}/{src.name}/")
            try:
                src.rmdir()                         # 空了才删得掉
            except OSError:
                pass

    def _merge_parts_av(self, flvs: list[Path]) -> Path | None:
        """没有 ffmpeg 时：用 PyAV 把多段 FLV 无损合并成整片 MP4（不重编码，只换容器）。"""
        try:
            import av
        except Exception:  # noqa: BLE001
            return None
        base = self._part_path(1)
        dst = base.with_suffix(".mp4")
        tmp = dst.with_suffix(".pending.mp4")
        try:
            out = av.open(str(tmp), "w")
            try:
                for i, src in enumerate(flvs):
                    inp = av.open(str(src))
                    try:
                        if i == 0:
                            for st in inp.streams:
                                out.add_stream_from_template(st)
                        for pkt in inp.demux():
                            if pkt.dts is None:
                                continue
                            try:
                                out.mux(pkt)
                            except Exception:  # noqa: BLE001
                                continue
                    finally:
                        inp.close()
            finally:
                out.close()
            tmp.replace(dst)
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                self.errors.append(f"多段合并失败，已保留分段：{str(exc)[:50]}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return None
        for p in flvs:
            if p.name.lower() == dst.name.lower():
                continue
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass
        return dst

    def _remux_av(self, src: Path) -> Path | None:
        """没有 ffmpeg 时：单段 FLV → MP4（PyAV 无损 remux）。"""
        try:
            import av
        except Exception:  # noqa: BLE001
            return None
        dst = src.with_suffix(".mp4")
        tmp = dst.with_suffix(".pending.mp4")
        try:
            inp = av.open(str(src))
            out = av.open(str(tmp), "w")
            try:
                for st in inp.streams:
                    out.add_stream_from_template(st)
                for pkt in inp.demux():
                    if pkt.dts is None:
                        continue
                    try:
                        out.mux(pkt)
                    except Exception:  # noqa: BLE001
                        continue
            finally:
                out.close()
                inp.close()
            tmp.replace(dst)
            try:
                src.unlink(missing_ok=True)
            except OSError:
                pass
            return dst
        except Exception as exc:  # noqa: BLE001
            with self.lock:
                self.errors.append(f"转 MP4 失败（保留 FLV）：{str(exc)[:60]}")
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            return None

    def _post_process(self) -> None:
        # 选了 FLV / TS 就保留原格式的分段，不自动转成 MP4。
        if getattr(self, "output_format", "mp4") != "mp4":
            self._relocate()
            return
        ff = _ffmpeg_exe()
        flvs: list[Path] = []
        for f in list(self.files):
            src = Path(f)
            try:
                if src.suffix.lower() == ".flv" and src.is_file() and src.stat().st_size > 0:
                    flvs.append(src)
            except OSError:
                continue
        if not flvs:
            return
        if not ff:
            # 没有 ffmpeg 二进制 → 用 PyAV 无损 remux / 合并（本机就是这种情况：只装到 .venv）
            if len(flvs) > 1:
                merged = self._merge_parts_av(flvs)
                if merged:
                    with self.lock:
                        self.files = [str(merged)]
                        self.errors.append(f"已把 {len(flvs)} 段合并成一个 MP4")
                    self._relocate()
                    return
            ok_files = []
            for src in flvs:
                dst = self._remux_av(src)
                ok_files.append(str(dst) if dst else str(src))
            with self.lock:
                self.files = ok_files
            self._relocate()
            return
        # 定时切段 / 断流重连留下的各段，先拼成一整片：用户要的是「一场直播一个文件」。
        # 注意：flvs 只在这里构建一次。以前这里又 append 了一遍，会把每段拼两次。
        if len(flvs) > 1:
            merged = self._merge_parts(ff, flvs)
            if merged:
                with self.lock:
                    self.files = [str(merged)]
                    self.errors.append(f"已把 {len(flvs)} 段合并成一个 MP4")
                self._relocate()
                return
        for src in flvs:
            f = str(src)
            dst = src.with_suffix(".mp4")
            try:
                subprocess.run([ff, "-y", "-loglevel", "error", "-i", f, "-c", "copy", str(dst)],
                               check=True, timeout=1800,
                               creationflags=0x08000000 if os.name == "nt" else 0)
                if dst.is_file() and dst.stat().st_size > 0:
                    src.unlink(missing_ok=True)
                    with self.lock:
                        if f in self.files:
                            self.files[self.files.index(f)] = str(dst)
            except Exception as exc:  # noqa: BLE001
                with self.lock:
                    self.errors.append(f"转 MP4 失败（保留 FLV）：{str(exc)[:60]}")
        self._relocate()


LIVES: dict[str, LiveRec] = {}
LIVES_LOCK = threading.Lock()
LIVE_JOBS: dict[str, dict] = {}
LIVE_REFRESH_LOCK = threading.Semaphore(2)   # 同时最多两个无头浏览器在刷新流地址
LIVE_JOBS_FILE = BASE_DIR / "live_jobs.json"   # 正在录的任务落盘（服务重启/蓝绿切换后自动续录）
LIVE_JOBS_LOCK = threading.Lock()
LIVE_HISTORY_FILE = BASE_DIR / "live_history.json"   # 已结束的录制记录（重启后“历史录制”还在）
LIVE_HISTORY: dict[str, dict] = {}
LIVE_HISTORY_LOCK = threading.Lock()
LIVE_HISTORY_MAX = 300


def _proc_alive(pid) -> bool:
    """进程是否还在（只用查询接口，不会误杀）。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return False
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, pid)     # PROCESS_QUERY_LIMITED_INFORMATION
            if not h:
                return False
            try:
                code = wintypes.DWORD()
                if not k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return False
                return code.value == 259                 # STILL_ACTIVE
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _proc_image(pid: int) -> str:
    """进程的可执行文件名（用来确认要清理的确实是 ffmpeg，避免 PID 复用误杀）。"""
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(0x1000, False, int(pid))
            if not h:
                return ""
            try:
                buf = ctypes.create_unicode_buffer(1024)
                size = wintypes.DWORD(1024)
                if not k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(size)):
                    return ""
                return buf.value.replace("\\", "/").rsplit("/", 1)[-1].lower()
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return ""
    try:
        return os.readlink(f"/proc/{int(pid)}/exe").rsplit("/", 1)[-1].lower()
    except OSError:
        return ""


def _kill_leftover_ffmpeg(pid) -> None:
    """上次后端被杀时留下的 ffmpeg（它还会写同一个文件），新后端接手前先清掉。"""
    try:
        pid = int(pid)
    except (TypeError, ValueError):
        return
    if pid <= 0 or pid == os.getpid() or not _proc_alive(pid):
        return
    if _proc_image(pid) not in ("ffmpeg.exe", "ffmpeg"):
        return
    if os.name == "nt":
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x0001, False, pid)     # PROCESS_TERMINATE
            if h:
                try:
                    ctypes.windll.kernel32.TerminateProcess(h, 1)
                finally:
                    ctypes.windll.kernel32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            pass
    else:
        try:
            os.kill(pid, 15)
        except OSError:
            pass


def _live_jobs_save() -> None:
    """把「正在录」的任务写盘 —— 蓝绿切换/重启后能把它们接回来（以前 LIVES 是纯内存，一切换就没了）。"""
    with LIVE_JOBS_LOCK:
        try:
            rows = []
            with LIVES_LOCK:
                recs = list(LIVES.values())
            for r in recs:
                if r.status != "running" or getattr(r, "finalizing", False):
                    continue
                rows.append({
                    "id": r.id, "rid": r.rid, "author": r.author, "title": r.title,
                    "root": str(r.root), "quality": r.quality, "resolution": r.resolution,
                    "codec": r.codec, "stamp": r.stamp, "part_no": r.part_no,
                    "files": list(r.files), "bytes": r.bytes, "started": r.started,
                    "format": getattr(r, "format", ""),
                    "engine": getattr(r, "engine", "FFmpeg"),
                    "output_format": getattr(r, "output_format", "mp4"),
                    "owner": os.getpid(),
                    "ff_pid": int(getattr(r, "ff_pid", 0) or 0),
                    "segment_seconds": int(getattr(r, "segment_seconds", 0) or 0),
                    "segment_limit": int(getattr(r, "segment_limit", 0) or 0),
                })
            LIVE_JOBS_FILE.write_text(json.dumps({"ts": time.time(), "jobs": rows}, ensure_ascii=False),
                                      encoding="utf-8")
        except OSError:
            pass


def _restore_live_jobs() -> None:
    """服务启动时把上次还在录的任务接回来（蓝绿切换/重启不丢录制）。"""
    try:
        d = json.loads(LIVE_JOBS_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    jobs = d.get("jobs") or []
    if not jobs:
        return
    # 蓝绿切换时 launcher 会先起新后端、探活通过后才杀老后端。此刻 jobs 文件里的
    # owner 还是老后端，先等它退出再接手 —— 否则两边会同时给同一路直播开 ffmpeg。
    mine = os.getpid()
    other_owners = set()
    for j in jobs:
        try:
            ow = int(j.get("owner") or 0)
        except (TypeError, ValueError):
            ow = 0
        if ow and ow != mine and _proc_alive(ow):
            other_owners.add(ow)
    if other_owners:
        def _waiter() -> None:
            for _ in range(600):                 # 最多等 5 分钟（正常切换 1~2 秒）
                time.sleep(0.5)
                if not any(_proc_alive(x) for x in other_owners):
                    break
            else:
                return
            try:
                _restore_live_jobs()
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=_waiter, daemon=True).start()
        return
    # 老后端的 ffmpeg 可能还活着（后端被 TerminateProcess 不会带走子进程）：先清掉
    for j in jobs:
        try:
            _kill_leftover_ffmpeg(j.get("ff_pid") or 0)
        except Exception:  # noqa: BLE001
            pass
    for j in jobs:
        try:
            rid = str(j.get("rid") or "")
            if not rid:
                continue
            # 重新拿一条流地址（旧地址可能已过期）；拿不到就跳过（下播了）
            flv = ""
            try:
                info = resolve_live(f"https://live.douyin.com/{rid}", quick=True)
                flv = info.get("flv") or ""
            except Exception:  # noqa: BLE001
                flv = ""
            if not flv:
                continue
            info = {"rid": rid, "author": j.get("author") or "", "title": j.get("title") or "",
                    "flv": flv, "quality": j.get("quality") or "", "resolution": j.get("resolution") or "",
                    "codec": j.get("codec") or "", "format": info.get("format") or j.get("format") or "",
                    "online": True, "message": "续录"}
            rec = LiveRec(rid, info["author"], info["title"], flv, j.get("root") or "", meta=info)
            # 接回原来的 id/stamp/part_no/files：在原来的分段文件上继续写、继续编号
            rec.id = j.get("id") or rec.id
            rec.stamp = j.get("stamp") or rec.stamp
            rec.part_no = int(j.get("part_no") or 0)
            rec.files = list(j.get("files") or [])
            rec.bytes = int(j.get("bytes") or 0)
            rec.engine = j.get("engine") or "FFmpeg"
            if rec.engine == "ffmpeg":
                rec.engine = "FFmpeg"
            rec.format = j.get("format") or rec.format
            rec.output_format = j.get("output_format") or _live_output_format()
            if "segment_seconds" in j:
                rec.segment_seconds = int(j.get("segment_seconds") or 0)
            if "segment_limit" in j:
                rec.segment_limit = int(j.get("segment_limit") or 0)
            if rec.segment_limit == 1:
                rec.segment_seconds = 0
            rec.started = float(j.get("started") or time.time())
            with LIVES_LOCK:
                LIVES[rec.id] = rec
            threading.Thread(target=rec.run, daemon=True).start()
        except Exception:  # noqa: BLE001
            continue


def _live_jobs_drop(rec_id: str) -> None:
    """从落盘文件里移除一个任务（用户点了「停止」/ 关闭卡片）。"""
    with LIVE_JOBS_LOCK:
        try:
            d = json.loads(LIVE_JOBS_FILE.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            return
        jobs = [j for j in (d.get("jobs") or []) if j.get("id") != rec_id]
        try:
            LIVE_JOBS_FILE.write_text(json.dumps({"ts": time.time(), "jobs": jobs}, ensure_ascii=False),
                                      encoding="utf-8")
        except OSError:
            pass


def _live_history_save() -> None:
    with LIVE_HISTORY_LOCK:
        rows = list(LIVE_HISTORY.values())
    try:
        tmp = LIVE_HISTORY_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps({"ts": time.time(), "items": rows}, ensure_ascii=False), encoding="utf-8")
        tmp.replace(LIVE_HISTORY_FILE)
    except OSError:
        pass


def _live_history_add(snap: dict) -> None:
    """录完一场就往历史里写一份快照 —— 服务重载后 /api/live_list 还能看到它。"""
    i = str((snap or {}).get("id") or "")
    if not i:
        return
    with LIVE_HISTORY_LOCK:
        LIVE_HISTORY.pop(i, None)
        LIVE_HISTORY[i] = dict(snap)
        while len(LIVE_HISTORY) > LIVE_HISTORY_MAX:
            LIVE_HISTORY.pop(next(iter(LIVE_HISTORY)))
    _live_history_save()


def _live_history_load() -> None:
    try:
        d = json.loads(LIVE_HISTORY_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    rows = d.get("items") if isinstance(d, dict) else d
    if not isinstance(rows, list):
        return
    with LIVE_HISTORY_LOCK:
        for it in rows:
            if isinstance(it, dict) and it.get("id"):
                LIVE_HISTORY[str(it["id"])] = it


def dismiss_live(rec_id: str = "", all_ended: bool = False) -> dict:
    """把已经结束的任务从「正在录制」列表里去掉（只是从列表拿掉，磁盘上的文件一个不删）。

    还在录的不让删：先点「停止」，等它把 FLV 转好 MP4 再关卡片。
    """
    removed_ids: set[str] = set()
    blocked = 0
    with LIVES_LOCK:
        for k, rec in list(LIVES.items()):
            if rec.status == "running":
                blocked += 1 if (all_ended or k == rec_id) else 0
                continue
            if all_ended or k == rec_id:
                LIVES.pop(k, None)
                removed_ids.add(k)
    with LIVE_HISTORY_LOCK:
        for k in list(LIVE_HISTORY):
            if all_ended or k == rec_id:
                LIVE_HISTORY.pop(k, None)
                removed_ids.add(k)
        hist_changed = bool(removed_ids)
    if hist_changed:
        _live_history_save()
    for k in list(LIVE_PREVIEW):
        if k not in LIVES:
            LIVE_PREVIEW.pop(k, None)
    removed = len(removed_ids)
    if not removed:
        if blocked:
            raise dy.DouyinError("这一场还在录，先点「停止」，等它转好 MP4 再关掉卡片")
        raise dy.DouyinError("没找到这条任务（可能已经被关掉了）")
    return {"ok": True, "removed": removed}


# 录制中的实时预览：从正在写的分段里抽最后一帧，2 秒缓存
LIVE_PREVIEW: dict[str, tuple[float, bytes]] = {}
LIVE_PREVIEW_BUSY: set[str] = set()
LIVE_PREVIEW_LOCK = threading.Lock()


def _grab_stream_frame(ff: str, url: str, referer: str = "https://live.douyin.com/",
                       scale: int = 540) -> bytes:
    """从直播流地址抽一帧（半秒到一秒）。抽不到返回 b""。"""
    flags = 0x08000000 if os.name == "nt" else 0
    cmd = [ff, "-loglevel", "error", "-nostdin",
           "-user_agent", dy.UA, "-headers", f"Referer: {referer}\r\n",
           "-i", url, "-frames:v", "1", "-vf", f"scale=-2:{scale}", "-f", "mjpeg", "-"]
    try:
        return subprocess.run(cmd, capture_output=True, timeout=20,
                              creationflags=flags).stdout
    except Exception:  # noqa: BLE001
        return b""


def _grab_stream_frame_av(url: str, referer: str = "https://live.douyin.com/",
                         scale: int = 540) -> bytes:
    """用 PyAV 从直播流地址抓一帧（没有 ffmpeg 二进制时的兜底）。失败返回 b""。"""
    from urllib.parse import urlsplit
    if urlsplit(url).scheme not in ("http", "https"):
        return b""
    try:
        import av
        import io
    except Exception:  # noqa: BLE001
        return b""
    opts = {
        "user_agent": dy.UA,
        "headers": f"Referer: {referer}\r\n",
        "timeout": "8000000",          # 微秒，8 秒；拉不到就放弃
        "fflags": "nobuffer",
        "flags": "low_delay",
    }
    try:
        c = av.open(url, options=opts, timeout=8)
    except Exception:  # noqa: BLE001
        return b""
    try:
        for frame in c.decode(video=0):
            try:
                img = frame.to_image()
                w = max(1, int(scale))
                h = max(1, int(img.height * w / max(1, img.width)))
                img = img.resize((w, h))
                buf = io.BytesIO()
                img.save(buf, format="JPEG", quality=72)
                return buf.getvalue()
            except Exception:  # noqa: BLE001
                continue
    finally:
        try:
            c.close()
        except Exception:  # noqa: BLE001
            pass
    return b""


def _live_mjpeg_cmd(url: str, fmt: str = "", fps: int = 20, width: int = 360) -> list[str]:
    """把直播流解码成持续 MJPEG 的 ffmpeg 命令（给悬停浮层 / 看直播用）。"""
    fps = max(1, min(int(fps), 30))
    width = max(120, min(int(width), 720))
    cmd = [_ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-nostdin",
           "-rw_timeout", "10000000", "-timeout", "10000000",
           "-user_agent", dy.UA,
           "-headers", "Origin: https://live.douyin.com\r\nReferer: https://live.douyin.com/\r\n"]
    if fmt == "hls" or ".m3u8" in url.lower():
        cmd += ["-reconnect", "1", "-reconnect_streamed", "1", "-reconnect_delay_max", "3"]
    proxy = (load_settings().get("proxy") or "").strip()
    if proxy:
        cmd += ["-http_proxy", proxy]
    cmd += ["-i", url, "-an", "-vf", f"fps={fps},scale={width}:-2",
            "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "5", "pipe:1"]
    return cmd


def live_stream(rec_id: str, fps: int = 20, width: int = 360):
    """把某一路录制的直播流做成 MJPEG 实时流（multipart/x-mixed-replace）。

    机器上没有 PyAV（av）时旧实现会一个字节都吐不出来，悬停浮层就是黑框。
    这里改用项目自带的 FFmpeg 持续解码直播地址（默认 20fps / 宽 360px 的 JPEG 帧），
    浏览器 <img src="/api/live_stream?id=..."> 直接显示成动态画面。
    生成器；调用方逐帧写 multipart。
    """
    rec = LIVES.get(rec_id)
    if not rec or getattr(rec, "status", "") != "running":
        return
    if not _ffmpeg_exe():
        return
    with rec.lock:
        url = rec.flv
        fmt = getattr(rec, "format", "") or ""
    if not url:
        return
    flags = 0x08000000 if os.name == "nt" else 0
    try:
        proc = subprocess.Popen(_live_mjpeg_cmd(url, fmt, fps, width), stdin=subprocess.DEVNULL,
                                stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                bufsize=0, creationflags=flags)
    except Exception:  # noqa: BLE001
        return
    buf = b""
    try:
        while True:
            chunk = proc.stdout.read(16384)        # bufsize=0 → 有多少读多少，不等攒满
            if not chunk:
                break
            buf += chunk
            while True:
                a = buf.find(b"\xff\xd8")
                if a < 0:
                    buf = buf[-1:]
                    break
                if a:
                    buf = buf[a:]
                b = buf.find(b"\xff\xd9", 2)
                if b < 0:
                    break
                yield buf[:b + 2]                  # 一帧完整 JPEG
                buf = buf[b + 2:]
    except Exception:  # noqa: BLE001
        pass
    finally:
        try:
            proc.terminate()
            try:
                proc.wait(timeout=3)
            except Exception:  # noqa: BLE001
                proc.kill()
        except Exception:  # noqa: BLE001
            pass
        try:
            proc.stdout.close()
        except Exception:  # noqa: BLE001
            pass


def live_preview(rec_id: str, fast: bool = False) -> bytes | None:
    """录制卡里的实时画面：**从直播源地址抽帧**，不是从文件里抽。

    为什么要改：以前是对「正在追写的 FLV」用 `-sseof -2` 取尾帧，但追写中的 FLV 没有
    完整时长索引，ffmpeg 的 seek 会静默地退到文件开头 —— 于是预览永远停在第一帧不动
    （长录制尤其明显）。改成直接吃直播流地址，每帧都是当下的画面（0.5~1 秒），
    代价是多拉一次流；地址过期时录制线程已经把 rec.flv 换新，这里读到的就是新的。
    """
    rec = LIVES.get(rec_id)
    if not rec:
        return None
    ff = _ffmpeg_exe()                     # 没有 ffmpeg 二进制 → 走 PyAV 兜底（见下）
    now = time.time()
    cached = LIVE_PREVIEW.get(rec_id)
    if cached and now - cached[0] < (0.8 if fast else 2.5):
        return cached[1]
    with LIVE_PREVIEW_LOCK:
        if rec_id in LIVE_PREVIEW_BUSY:          # 上一次还在解码，先把旧帧给出去
            return cached[1] if cached else None
        LIVE_PREVIEW_BUSY.add(rec_id)
    try:
        with rec.lock:
            url = rec.flv
        if not url:
            return cached[1] if cached else None
        jpg = _grab_stream_frame(ff, url) if ff else _grab_stream_frame_av(url)
        if jpg:
            LIVE_PREVIEW[rec_id] = (now, jpg)
            return jpg
        return cached[1] if cached else None
    finally:
        with LIVE_PREVIEW_LOCK:
            LIVE_PREVIEW_BUSY.discard(rec_id)


# ---------------------------------------------------------------- 点头像看直播
# 关注列表接口里已经带了 flv_pull_url（原画直链），所以不必再开浏览器：
# ffmpeg 直接吃这个地址，一帧抽成 JPEG（1 秒级），或者 `-c copy` 转成 fMP4 用 <video> 播。
# 前者当缩略图/兜底，后者是「真的能看到直播画面」。

ROOM_FRAME: dict[str, tuple[float, bytes]] = {}
ROOM_FRAME_BUSY: set[str] = set()
ROOM_FRAME_LOCK = threading.Lock()


def room_info(rid: str) -> dict | None:
    rid = (rid or "").strip()
    if not rid:
        return None
    with ROOMS_LOCK:
        return ROOMS.get(rid)


def _ff_headers(room: dict) -> list[str]:
    """ffmpeg 拉抖音流要带的头：UA + Referer（缺了会 403）。"""
    return ["-user_agent", dy.UA,
            "-headers", "Referer: https://live.douyin.com/\r\n"]


def room_frame(rid: str) -> bytes | None:
    """从在播房间的 flv 直链抽一帧。1.2 秒内复用，同一房间不并发抽。"""
    room = room_info(rid)
    if not room:
        raise dy.DouyinError("这个直播间不在列表里了，点「刷新」重新读一次关注列表")
    flv = room.get("flv") or ""
    if not flv:
        raise dy.DouyinError("这个直播间没给到可用的流地址（可能刚开播/刚下播）")
    ff = _ffmpeg_exe()
    if not ff:
        raise dy.DouyinError("缺 ffmpeg，没法生成直播预览")
    now = time.time()
    cached = ROOM_FRAME.get(rid)
    if cached and now - cached[0] < 1.2:
        return cached[1]
    with ROOM_FRAME_LOCK:
        if rid in ROOM_FRAME_BUSY:            # 上一次还在解码，先把旧帧给出去
            return cached[1] if cached else None
        ROOM_FRAME_BUSY.add(rid)
    try:
        jpg = _grab_stream_frame(ff, flv)
        if jpg:
            ROOM_FRAME[rid] = (now, jpg)
            return jpg
        return cached[1] if cached else None
    finally:
        with ROOM_FRAME_LOCK:
            ROOM_FRAME_BUSY.discard(rid)


def room_play_cmd(rid: str) -> list[str]:
    """把在播直播流转成浏览器能吃的 fMP4（边收边吐，不用落盘）。"""
    room = room_info(rid) or {}
    ff = _ffmpeg_exe()
    return [ff, "-loglevel", "error", "-nostdin"] + _ff_headers(room) + [
        "-i", room.get("flv") or "",
        "-c", "copy",
        "-movflags", "+frag_keyframe+empty_moov+default_base_moof",
        "-frag_duration", "500000",
        "-f", "mp4", "pipe:1",
    ]


def _resolve_root(root: str) -> str:
    """校验/补全保存位置（空则用设置里存的下载盘+子目录）。"""
    root = (root or "").strip()
    if not root:
        st = load_settings()
        drive = (st.get("drive") or "").strip()
        sub = (st.get("subdir") or "").strip().strip("/\\")
        if drive:
            root = drive.rstrip("/") + ("/" + sub if sub else "")
    if not root:
        raise dy.DouyinError("请先选好保存位置（磁盘 + 目录），再开始录制")
    anchor = Path(root).anchor          # 'I:\' 这种盘根；目录本身还不存在也行，录制时会自动建
    if not anchor or not Path(anchor).exists():
        raise dy.DouyinError(f"盘 {anchor or root} 打不开，换一个保存位置")
    return root


def _find_running(rid: str) -> LiveRec | None:
    with LIVES_LOCK:
        for r in LIVES.values():
            if r.rid == rid and r.status == "running":
                return r
    return None


def _spawn_live(info: dict, root: str) -> LiveRec:
    rec = LiveRec(info["rid"], info["author"], info["title"], info["flv"], root, meta=info)
    with LIVES_LOCK:
        LIVES[rec.id] = rec
    _live_jobs_save()                       # 落盘：蓝绿切换/重启后能续录
    threading.Thread(target=rec.run, daemon=True).start()
    return rec


def start_live_rec(text: str, root: str) -> dict:
    """开始录制单个直播间。root 为空时用设置里保存的下载盘/子目录。"""
    root = _resolve_root(root)
    info = resolve_live(text)
    if not info["flv"]:
        raise dy.DouyinError(info["message"])
    rec = _spawn_live(info, root)
    save_live_root(root)
    return {"ok": True, "id": rec.id, "info": info, "root": root}


def start_live_many(text: str, root: str) -> dict:
    """一次开多路：把这段文字里识别到的每个直播间都录起来。

    取流地址要开无头浏览器，几路同时开浏览器会互相抢资源，所以排队一个个取；
    但每一路一旦拿到地址就立刻开录，不用等前一个。进度看 /api/live_job。
    """
    root = _resolve_root(root)
    targets = extract_live_inputs(text)
    if not targets:
        raise dy.DouyinError("没从这段文字里找到直播间，把链接或房间号粘进来吧")
    job: dict = {
        "id": uuid.uuid4().hex[:12], "total": len(targets), "done": 0, "ok": 0,
        "items": [], "status": "running", "root": root, "ts": time.time(),
    }
    LIVE_JOBS[job["id"]] = job

    def worker() -> None:
        for t in targets:
            try:
                info = resolve_live(t)
                if not info["flv"]:
                    raise dy.DouyinError(info["message"])
                dup = _find_running(info["rid"])
                if dup:
                    job["items"].append({"input": t, "ok": True, "author": info["author"],
                                         "msg": f"已经在录了，跳过", "id": dup.id})
                else:
                    rec = _spawn_live(info, root)
                    tag = " · ".join(x for x in (info.get("quality"), info.get("resolution")) if x)
                    job["items"].append({"input": t, "ok": True, "author": info["author"],
                                         "msg": tag or "已开始", "id": rec.id})
                    job["ok"] += 1
            except Exception as exc:  # noqa: BLE001
                job["items"].append({"input": t, "ok": False, "msg": str(exc)[:140]})
            finally:
                job["done"] += 1
        job["status"] = "done"
        job["ended"] = time.time()

    threading.Thread(target=worker, daemon=True).start()
    save_live_root(root)
    return {"ok": True, "job": job["id"], "count": len(targets), "root": root}


# ---------------------------------------------------------------- 开播监控（自动录制）
# 用户在「关注的主播正在直播」卡片上点「监控」→ 写入 live_monitors.json。
# 后台线程轮询 follow_live；某位受监控主播被看到开播且没在录制 → 自动开录。
# armed 防止同一场直播被重复开录：开过、或已在录 → 置 False；下播后再置回 True。
LIVE_MONITORS_FILE = BASE_DIR / "live_monitors.json"
LIVE_MONITORS_LOCK = threading.Lock()
LIVE_MONITORS: dict = {"items": []}
LIVE_MONITOR_RETRY: dict[str, float] = {}


def _live_monitor_clean(items) -> list[dict]:
    out: list[dict] = []
    seen: set[str] = set()
    for x in items or []:
        if not isinstance(x, dict):
            continue
        sec = str(x.get("sec_uid") or "").strip()
        if not sec or sec in seen:
            continue
        seen.add(sec)
        out.append({
            "sec_uid": sec,
            "author": str(x.get("author") or ""),
            "avatar": str(x.get("avatar") or ""),
            "ts": int(x.get("ts") or 0),
            "armed": bool(x.get("armed", True)),
            "last_auto_ts": int(x.get("last_auto_ts") or 0),
        })
    return out


def _live_monitors_load() -> None:
    try:
        d = json.loads(LIVE_MONITORS_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    items = d.get("items") if isinstance(d, dict) else d
    with LIVE_MONITORS_LOCK:
        LIVE_MONITORS["items"] = _live_monitor_clean(items)


def _live_monitors_save() -> None:
    with LIVE_MONITORS_LOCK:
        payload = {"items": [dict(x) for x in LIVE_MONITORS["items"]], "ts": int(time.time())}
    try:
        tmp = LIVE_MONITORS_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=1), encoding="utf-8")
        tmp.replace(LIVE_MONITORS_FILE)
    except OSError:
        pass


def live_monitor_view() -> dict:
    with LIVE_MONITORS_LOCK:
        items = [dict(x) for x in LIVE_MONITORS["items"]]
    return {"items": items, "count": len(items)}


def live_monitor_toggle(sec_uid: str, author: str = "", avatar: str = "", on: bool = True) -> dict:
    sec = (sec_uid or "").strip()
    if not sec:
        raise dy.DouyinError("缺少主播标识，不能开启监控")
    now = int(time.time())
    with LIVE_MONITORS_LOCK:
        items = [dict(x) for x in LIVE_MONITORS["items"]]
        hit = next((x for x in items if x.get("sec_uid") == sec), None)
        if on:
            if hit is None:
                items.append({"sec_uid": sec, "author": (author or "").strip(),
                              "avatar": (avatar or "").strip(), "ts": now,
                              "armed": True, "last_auto_ts": 0})
            else:
                if author: hit["author"] = author.strip()
                if avatar: hit["avatar"] = avatar.strip()
                hit["armed"] = True
        else:
            items = [x for x in items if x.get("sec_uid") != sec]
        LIVE_MONITORS["items"] = items
    _live_monitors_save()
    return live_monitor_view()


def _live_monitor_loop() -> None:
    """开播监控：每 25 秒看一次 follow_live，对已监控主播自动开录。"""
    time.sleep(8)
    while True:
        try:
            with LIVE_MONITORS_LOCK:
                items = [dict(x) for x in LIVE_MONITORS["items"]]
            if items:
                d = follow_live()
                by_sec = {str(x.get("sec_uid") or ""): x for x in (d.get("items") or [])}
                root = (load_settings().get("live_root") or "").strip()
                changed = False
                for m in items:
                    sec = m.get("sec_uid") or ""
                    it = by_sec.get(sec)
                    if not it:
                        # 下播了 → 为下一次开播重新上膛（接口报错时不重置，避免误重录）
                        if m.get("armed") is False and not d.get("err"):
                            with LIVE_MONITORS_LOCK:
                                for z in LIVE_MONITORS["items"]:
                                    if z.get("sec_uid") == sec:
                                        z["armed"] = True
                            changed = True
                        continue
                    if m.get("armed") is False:
                        continue
                    rid = str(it.get("rid") or "")
                    if not rid:
                        continue
                    if _find_running(rid):
                        with LIVE_MONITORS_LOCK:
                            for z in LIVE_MONITORS["items"]:
                                if z.get("sec_uid") == sec:
                                    z["armed"] = False
                        changed = True
                        continue
                    now = time.time()
                    if now < LIVE_MONITOR_RETRY.get(sec, 0):
                        continue
                    try:
                        r = start_live_follow([rid], root)
                        if r.get("started") or r.get("skipped"):
                            with LIVE_MONITORS_LOCK:
                                for z in LIVE_MONITORS["items"]:
                                    if z.get("sec_uid") == sec:
                                        z["armed"] = False
                                        z["last_auto_ts"] = int(now)
                            changed = True
                        else:
                            LIVE_MONITOR_RETRY[sec] = now + 120
                    except Exception:  # noqa: BLE001
                        LIVE_MONITOR_RETRY[sec] = now + 120
                if changed:
                    _live_monitors_save()
        except Exception:  # noqa: BLE001
            pass
        time.sleep(25)


def start_live_follow(rids: list[str], root: str) -> dict:
    """从「关注的主播正在直播」列表里直接开录（地址已经在列表里，不用再开浏览器）。"""
    root = _resolve_root(root)
    rids = [str(r).strip() for r in (rids or []) if str(r).strip()]
    if not rids:
        raise dy.DouyinError("没选中直播间")
    # 直接用内存里已有的直播间信息（ROOMS / 关注缓存），不为点一个「录制」去重扫关注列表
    # （follow_live 缓存过期后会全量扫描 10~90 秒 → 点了像没反应，还有限流风险）。
    by_rid: dict[str, dict] = {}
    with ROOMS_LOCK:
        for k, r in ROOMS.items():
            rid_k = str(r.get("rid") or k)
            if rid_k:
                by_rid[rid_k] = r
    cached = FOLLOW_CACHE.get("data") or {}
    for it in (cached.get("items") or []):
        by_rid.setdefault(str(it.get("rid") or ""), it)
    # 不在这里重扫关注列表：限流时会卡几十秒（用户以为点了没反应）。
    # 页面上的列表来自 /api/follow_live，其数据就在 FOLLOW_CACHE / ROOMS 里，命中即秒回。
    # 没命中 = 直播间已下播或列表过期，如实提示用户点「刷新」。

    started: list[str] = []
    skipped: list[str] = []
    errors: list[str] = []
    want_quality = _live_quality_label(_live_preferred_quality())
    for rid in rids:
        it = by_rid.get(rid)
        if not it:
            errors.append(f"房间 {rid} 已经不在直播了，点「刷新」再看看")
            continue
        if _find_running(rid):
            skipped.append(it["author"])
            continue
        info = {
            "rid": it["rid"], "author": it["author"],
            "title": it.get("title") or f"{it['author']}的直播间",
            "flv": it["flv"], "hls": "", "online": True,
            "format": it.get("format") or ("hls" if ".m3u8" in (it.get("flv") or "").lower() else "flv"),
            "quality": it.get("quality") or "", "resolution": it.get("resolution") or "",
            "codec": it.get("codec") or "", "message": "直播中",
        }
        # 刚在页面上换过画质时，关注列表里缓存的直链还是上一档的：
        # 用当前录制画质重新取一次（走签名接口，约 1 秒），别把旧档位当成新画质录了。
        if (it.get("quality") or "") != want_quality or not info.get("flv"):
            try:
                fresh = resolve_live(f"https://live.douyin.com/{rid}", quick=True)
                if fresh.get("flv"):
                    info.update({
                        "flv": fresh.get("flv") or "",
                        "hls": fresh.get("hls") or "",
                        "format": fresh.get("format") or info.get("format") or "",
                        "quality": fresh.get("quality") or info.get("quality") or "",
                        "resolution": fresh.get("resolution") or info.get("resolution") or "",
                        "codec": fresh.get("codec") or "",
                        "title": fresh.get("title") or info.get("title") or "",
                    })
            except Exception:  # noqa: BLE001
                pass
        if not info.get("flv"):
            errors.append(f"房间 {rid} 没拿到可用的直播流，点「刷新」再试")
            continue
        _spawn_live(info, root)
        started.append(it["author"])
    save_live_root(root)
    return {"ok": True, "started": started, "skipped": skipped, "errors": errors}


# ================================================================
# 功能X：登录态 → 关注列表 → 用户主页内容 → 与本地下载记录比对
# 三段刻意分开：accounts_state / following_users / user_works / downloaded_ids
# 互相不调用对方的内部状态，方便单独测试和替换。
# ================================================================

# ---------------------------------------------------------------- 保持登录
# 思路：Cookie 存在本地文件里（重启有效），后台每小时带着它去平台「报到」一次，
# 平台下发的 Set-Cookie 合并后写回文件 —— 相当于把会话续期，扫一次就能长期用。

KEEPALIVE_LOCK = threading.Lock()
KEEPALIVE: dict = {
    "enabled": True, "interval": 3600,
    "last": 0.0, "last_douyin": 0.0, "last_xhs": 0.0,
    "runs": 0, "msg": "", "douyin": "", "xhs": "",
}
_KEEP_THREAD: dict = {"started": False}


def _parse_cookie(text: str) -> dict:
    out = {}
    for part in (text or "").split(";"):
        part = part.strip()
        if "=" in part:
            k, v = part.split("=", 1)
            if k.strip():
                out[k.strip()] = v.strip()
    return out


def _merge_cookie(old: str, fresh: dict) -> str:
    d = _parse_cookie(old)
    d.update({k: v for k, v in (fresh or {}).items() if v})
    return "; ".join(f"{k}={v}" for k, v in d.items())


def _probe_with_cookie(url: str, cookie: str, ua: str, proxy: str = "") -> tuple[dict, int]:
    """带 Cookie 访问一次，返回（服务端新下发的 Cookie, 状态码）。"""
    jar = httpcookiejar.CookieJar()
    handlers = [urlrequest.HTTPCookieProcessor(jar),
                urlrequest.HTTPSHandler(context=ssl._create_unverified_context())]
    handlers.append(urlrequest.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
    opener = urlrequest.build_opener(*handlers)
    req = urlrequest.Request(url, headers={
        "User-Agent": ua,
        "Cookie": cookie,
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    })
    try:
        with opener.open(req, timeout=20) as resp:
            resp.read(2048)
            code = resp.status
    except urlerror.HTTPError as exc:
        code = exc.code
    fresh = {c.name: c.value for c in jar}
    return fresh, code


def _dy_cookie_now() -> str:
    """拿到当前抖音 Cookie；进程刚起来还没建客户端时，先从 cookie.txt 读进来。"""
    global _cookie
    if not _cookie:
        _load_cookie()
    return _cookie or ""


def refresh_login(platform: str) -> dict:
    """用已存 Cookie 续期并写回。返回 ok/msg/changed。"""
    proxy = (load_settings().get("proxy") or "").strip()
    if platform == "douyin":
        old = _dy_cookie_now()
        if not old:
            return {"ok": False, "msg": "抖音还没登录"}
        try:
            fresh, code = _probe_with_cookie("https://www.douyin.com/", old, dy.UA, proxy)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "msg": f"抖音续期失败：{type(exc).__name__}"}
        merged = _merge_cookie(old, fresh)
        changed = sum(1 for k, v in fresh.items() if _parse_cookie(old).get(k) != v)
        if merged != old:
            set_cookie(merged)                      # 会重建客户端 + 重新校验昵称
            try:
                ok2, _, _ = check_login(get_client())
            except Exception:  # noqa: BLE001
                ok2 = False
            if not ok2 and old:                     # 越续越坏 → 回滚成原来的
                set_cookie(old)
        KEEPALIVE["last_douyin"] = time.time()
        # 光看「Cookie 还在」不算数：必须能读出账号，才算真的还能用
        nick, valid = "", False
        try:
            ok, _, nick = check_login(get_client())
            valid = bool(ok and nick)
        except Exception:  # noqa: BLE001
            valid = False
        if not valid:
            return {"ok": False, "valid": False, "changed": changed, "http": code,
                    "msg": "抖音登录已失效，请重新扫码登录"}
        base = f"抖音已续期（{changed} 个 Cookie 更新）" if changed else "抖音 Cookie 仍有效"
        return {"ok": True, "valid": True, "changed": changed, "http": code, "nickname": nick,
                "msg": f"{base}，账号：{nick}" if nick else base}

    if platform == "xhs":
        old = xhs_cookie()
        if not old:
            return {"ok": False, "msg": "小红书还没登录"}
        try:
            fresh, code = _probe_with_cookie("https://www.xiaohongshu.com/explore", old, pf.UA, proxy)
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "msg": f"小红书续期失败：{type(exc).__name__}"}
        merged = _merge_cookie(old, fresh)
        changed = sum(1 for k, v in fresh.items() if _parse_cookie(old).get(k) != v)
        # 关键：游客会话也会下发 web_session。先验证「合并后还能读出账号」，
        # 验证不过就一个字都别写 —— 否则一次续期就能把好好的登录态冲掉。
        _XHS_ME.update(cookie_len=-1, name="")
        try:
            nick = _xhs_self_name(merged)
        except Exception:  # noqa: BLE001
            nick = ""
        if nick and merged != old:
            set_xhs_cookie(merged)
            _XHS_ME.update(cookie_len=-1, name="")
        elif not nick:
            # 合并后的反而登不上了：保留原 Cookie，只报失效
            try:
                nick = _xhs_self_name(old)
            except Exception:  # noqa: BLE001
                nick = ""
        KEEPALIVE["last_xhs"] = time.time()
        if not nick:
            return {"ok": False, "valid": False, "changed": changed, "http": code,
                    "msg": "小红书登录已失效，请重新扫码登录"}
        base = f"小红书已续期（{changed} 个 Cookie 更新）" if changed else "小红书 Cookie 仍有效"
        return {"ok": True, "valid": True, "changed": changed, "http": code, "nickname": nick,
                "msg": f"{base}，账号：{nick}"}
    raise dy.DouyinError(f"不支持的平台：{platform}")


def keepalive_once() -> dict:
    """两个平台各续期一次，结果写进 KEEPALIVE 供界面显示。"""
    if not KEEPALIVE_LOCK.acquire(timeout=1):
        return {"ok": False, "msg": "上一次续期还没结束"}
    try:
        msgs = []
        for plat in ("douyin", "xhs"):
            try:
                r = refresh_login(plat)
            except Exception as exc:  # noqa: BLE001
                r = {"ok": False, "msg": f"{plat} 续期异常：{exc}"}
            msgs.append(r.get("msg") or "")
            KEEPALIVE[plat] = ("✔ " if r.get("ok") else "✘ ") + (r.get("msg") or "")
        KEEPALIVE["runs"] += 1
        KEEPALIVE["last"] = time.time()
        KEEPALIVE["msg"] = "；".join(m for m in msgs if m)
        return {"ok": True, "msg": KEEPALIVE["msg"]}
    finally:
        KEEPALIVE_LOCK.release()


def start_keepalive() -> None:
    """后台每小时续期一次；服务开着就一直续，不用再扫码。"""
    if _KEEP_THREAD["started"]:
        return
    _KEEP_THREAD["started"] = True

    def loop() -> None:
        time.sleep(45)                       # 启动后先等一会儿，别和首屏请求抢
        while True:
            try:
                if KEEPALIVE.get("enabled") and (_cookie or xhs_cookie()):
                    keepalive_once()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(max(600, int(KEEPALIVE.get("interval") or 3600)))

    threading.Thread(target=loop, daemon=True).start()


def keepalive_state() -> dict:
    return {
        "enabled": KEEPALIVE.get("enabled", True),
        "interval": KEEPALIVE.get("interval", 3600),
        "last": KEEPALIVE.get("last", 0),
        "last_douyin": KEEPALIVE.get("last_douyin", 0),
        "last_xhs": KEEPALIVE.get("last_xhs", 0),
        "runs": KEEPALIVE.get("runs", 0),
        "msg": KEEPALIVE.get("msg", ""),
        "douyin": KEEPALIVE.get("douyin", ""),
        "xhs": KEEPALIVE.get("xhs", ""),
        "persisted": {"douyin": COOKIE_FILE.is_file(), "xhs": XHS_COOKIE_FILE.is_file()},
    }


XHS_ID_RE = re.compile(r"([0-9a-f]{24})(?![0-9a-z])")
DL_INDEX: dict = {"key": "", "ts": 0.0, "ids": set()}


XHS_FOLLOW: dict = {"ts": 0.0, "data": None}
XHS_FOLLOW_FILE = BASE_DIR / "following_xhs.json"


def _xhs_follow_disk_load() -> None:
    try:
        d = json.loads(XHS_FOLLOW_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    if d.get("data") and d.get("users"):
        XHS_FOLLOW.update(ts=float(d.get("ts") or 0),
                          data={"platform": "xhs", "me": d.get("me") or "",
                                "total": len(d["users"]), "offset": 0,
                                "has_more": False, "users": d["users"]})


def _xhs_follow_disk_save() -> None:
    d = XHS_FOLLOW.get("data") or {}
    try:
        XHS_FOLLOW_FILE.write_text(json.dumps({
            "ts": XHS_FOLLOW.get("ts") or 0, "me": d.get("me") or "",
            "users": d.get("users") or [],
        }, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


_xhs_follow_disk_load()
_BROWSER_LOCK = threading.RLock()      # playwright 只能在一个线程里用，统一串行


def accounts_state() -> dict:
    """① 登录态：两个平台各查各的，返回统一结构。"""
    dy_st = {"logged_in": False, "nickname": "", "avatar": ""}
    try:
        st = cookie_status()
        nick = st.get("nickname") or ""
        dy_st = {"logged_in": bool(nick), "nickname": nick, "avatar": st.get("avatar") or ""}
    except Exception:  # noqa: BLE001
        pass
    ck = xhs_cookie()
    xhs_st = {"logged_in": False, "nickname": "", "cookie_len": len(ck)}
    if ck:
        # 游客也会被种 Cookie，所以「有 Cookie」不等于「登录了」——必须能读出账号昵称才算。
        # 但这里不能每次都去开浏览器：它在侧栏 60 秒轮询一次，而浏览器线程是单线程排队的，
        # 手机发一次就会把「关注」「雷达」这些请求卡在后面（实测强制刷新被拖到 15 秒）。
        cached = _xhs_self(ck, cached_only=True)
        if not cached.get("name") and not _XHS_ME.get("probing"):
            # 没有缓存：后台补一次，本次先按「有 Cookie 就算登录」返回，别让界面卡住
            _XHS_ME["probing"] = True

            def probe() -> None:
                try:
                    _xhs_self(ck)
                except Exception:  # noqa: BLE001
                    pass
                finally:
                    _XHS_ME["probing"] = False

            threading.Thread(target=probe, daemon=True).start()
        name, avatar, red_id = "", "", ""
        try:
            me = _xhs_self(ck, cached_only=True)
            name = me.get("name") or ""
            avatar = me.get("avatar") or ""
            red_id = me.get("red_id") or ""
            if not name and me.get("cookie_len", -1) < 0:
                # 只在「真的验过又验不出」时才算失效；如果上次是超时/异常，
                # 别把用户判成未登录（页面会显示「登录已失效」，吓人）
                name = _XHS_ME.get("name") or ""
        except Exception:  # noqa: BLE001
            name = _XHS_ME.get("name") or ""
        xhs_st["nickname"] = name
        xhs_st["avatar"] = avatar
        xhs_st["red_id"] = red_id
        xhs_st["logged_in"] = bool(name)
        if not name:
            xhs_st["hint"] = "Cookie 已失效或只是游客身份，请重新扫码登录"
    return {"douyin": dy_st, "xhs": xhs_st}


_XHS_ME: dict = {"cookie_len": -1, "name": "", "avatar": "", "uid": "", "red_id": ""}


def _xhs_self(cookie: str, cached_only: bool = False) -> dict:
    """当前小红书账号（昵称 / 头像 / 小红书号）。按 Cookie 长度缓存，不重复开浏览器。

    cached_only=True 时只读缓存，绝不排队等浏览器（侧栏轮询用，避免堵住别的请求）。
    """
    if _XHS_ME["cookie_len"] == len(cookie):
        return dict(_XHS_ME)
    if cached_only:
        return {"name": "", "cookie_len": -1}
    try:
        # 注意：不能套 _run_with_timeout（它在新线程里跑）。playwright 的 sync API
        # 一旦在线程里启动就会连带后续调用一起报 "inside the asyncio loop"，
        # 结果被当成「Cookie 失效」缓存下来 —— 明明登录着，侧栏却显示已失效。
        me = pf.xhs_me(cookie)
    except Exception:  # noqa: BLE001
        return dict(_XHS_ME)                 # 出错了就别缓存，下次再试
    if me.get("logged_in"):
        _XHS_ME.update(cookie_len=len(cookie), name=me.get("nickname") or "",
                       avatar=me.get("avatar") or "", uid=me.get("uid") or "",
                       red_id=me.get("red_id") or "")
    else:
        _XHS_ME.update(cookie_len=len(cookie), name="", avatar="", uid="", red_id="")
    return dict(_XHS_ME)


def _xhs_self_name(cookie: str = "") -> str:
    """确认当前 Cookie 是谁。

    explore 页的 __INITIAL_STATE__.user.userInfo 里读不到昵称（空对象），
    靠它判断会误判成未登录 —— 必须听页面自己请求的 /api/sns/web/v2/user/me。
    结果按 Cookie 长度缓存，不重复开浏览器。
    """
    return _xhs_self(cookie).get("name") or ""


def dy_follow_feed(authors: int = 12, each: int = 3) -> dict:
    """「我关注的人」最近发的内容。

    抖音网页版没有 App 里那个「猜你想看」（那是 App 搜索页的推荐位），
    网页推荐池是按网页行为算的，跟手机上的口味对不上。
    想要贴近自己口味，最实在的是直接看关注的人最近发了什么。
    """
    authors = max(1, min(30, int(authors or 12)))
    each = max(1, min(6, int(each or 3)))
    fu = following_users("douyin", 0, max(10, authors))
    users = [u for u in (fu.get("users") or []) if u.get("sec_uid")][:authors]
    if not users:
        raise dy.DouyinError("没读到关注列表：先去「关注」页确认登录状态")

    out: list[dict] = []
    lock = threading.Lock()

    def grab(u: dict) -> None:
        try:
            d = fetch_works(u["sec_uid"], 0)
        except Exception:  # noqa: BLE001
            return
        rows = []
        for w in (d.get("items") or [])[:each]:
            rows.append({
                "id": w.get("id"),
                "title": (w.get("desc") or "").strip()[:80],
                "cover": w.get("cover") or "",
                "kind": "video" if w.get("kind") == "video" else "image",
                "count": w.get("img_count") or 1,
                "author": u.get("nickname") or "",
                "uid": u.get("uid") or "",
                "sec_uid": u.get("sec_uid") or "",
                "avatar": u.get("avatar") or "",
                "liked": "",
                "create_time": w.get("create_time") or 0,
                "url": f"https://www.douyin.com/video/{w.get('id')}",
            })
        with lock:
            out.extend(rows)

    threads = [threading.Thread(target=grab, args=(u,), daemon=True) for u in users]
    for t in threads:
        t.start()
    for t in threads:
        t.join(15)
    out = [x for x in out if x.get("id")]
    out.sort(key=lambda x: x.get("create_time") or 0, reverse=True)
    return {"items": out, "total": len(out), "authors": len(users)}


def following_users(platform: str, offset: int = 0, count: int = 50,
                    force: bool = False) -> dict:
    """② 关注列表：抖音走网页接口翻页；小红书走真浏览器读关注页的接口响应。"""
    if platform == "douyin":
        me = {}
        try:
            me = _web_get_json(f"user/profile/self/?{WEB_COMMON}").get("user") or {}
        except Exception as exc:  # noqa: BLE001
            raise dy.DouyinError(f"读不到抖音账号信息：{str(exc)[:80]}") from exc
        sec = me.get("sec_uid") or ""
        if not sec:
            raise dy.DouyinError("抖音还没登录：先去「下载」页扫码登录")
        try:
            d = _following_page(sec, me.get("uid"), offset=offset, count=count)
        except Exception:  # noqa: BLE001
            d = {}
        seen, users = set(), []
        for u in d.get("followings") or []:
            uid = str(u.get("uid") or u.get("sec_uid") or "")
            if not uid or uid in seen:
                continue
            seen.add(uid)
            users.append({
                "uid": uid,
                "sec_uid": u.get("sec_uid") or "",
                "nickname": u.get("nickname") or "",
                "avatar": _first_url(u.get("avatar_thumb") or u.get("avatar_medium")),
                "fans": u.get("follower_count") or 0,
                "aweme_count": u.get("aweme_count") or 0,
                "live": u.get("live_status") == 1,
                "room_id": str(u.get("room_id_str") or u.get("room_id") or ""),
                "signature": (u.get("signature") or "").replace("\n", " ")[:40],
            })
        if not users:
            # 抖音网页 following/list 偶尔会返回空（限流/风控）；「关注人」页已经有一份
            # FOLLOW_ALL 全量缓存，头像墙直接回退到它，别让页面变成 0 人的空白。
            try:
                with FOLLOW_ALL_LOCK:
                    fd = dict(FOLLOW_ALL.get("data") or {})
                cached = fd.get("users") or []
                if cached:
                    lo = max(0, int(offset))
                    hi = lo + max(10, min(100, int(count)))
                    part = cached[lo:hi]
                    users = [{
                        "uid": str(u.get("uid") or ""), "sec_uid": u.get("sec_uid") or "",
                        "nickname": u.get("nickname") or "", "avatar": u.get("avatar") or "",
                        "fans": u.get("follower_count") or 0, "aweme_count": u.get("aweme_count") or 0,
                        "live": int(u.get("live_status") or 0) == 1,
                        "room_id": str(u.get("room_id") or ""),
                        "signature": (u.get("signature") or "").replace("\n", " ")[:40],
                    } for u in part]
                    total_cached = int(fd.get("total") or len(cached))
                    return {"platform": "douyin", "me": fd.get("me") or me.get("nickname") or "",
                            "total": total_cached, "offset": lo,
                            "has_more": hi < total_cached, "users": users}
            except Exception:  # noqa: BLE001
                pass
        return {"platform": "douyin", "me": me.get("nickname") or "", "total": d.get("total") or 0,
                "offset": offset, "has_more": bool(d.get("has_more")), "users": users}

    if platform == "xhs":
        ck = xhs_cookie()
        if not ck:
            raise dy.DouyinError("小红书还没登录：点「扫码登录」扫一下再来")
        # 读一次 2 秒左右（要开浏览器点「关注」）。分三档：
        #   有缓存且不到 5 分钟 → 直接给（切页/重开浏览器都是秒开）
        #   有缓存但过期了、这次不是强制刷新 → 先把旧的给你，后台悄悄更新
        #   强制刷新（点了「刷新」）→ 老老实实重读
        now = time.time()
        cached = XHS_FOLLOW.get("data")
        fresh = cached and now - XHS_FOLLOW.get("ts", 0) < 300
        if cached and fresh and not force:
            return cached
        if cached and not force:
            if not XHS_FOLLOW.get("busy"):
                XHS_FOLLOW["busy"] = True

                def bg() -> None:
                    try:
                        d = pf.xhs_following(ck, pages=3)
                        users = d.get("users") or []
                        if users:
                            XHS_FOLLOW.update(ts=time.time(), data={
                                "platform": "xhs", "me": d.get("me") or "",
                                "total": len(users), "offset": 0,
                                "has_more": False, "users": users})
                            _xhs_follow_disk_save()
                    except Exception:  # noqa: BLE001
                        pass
                    finally:
                        XHS_FOLLOW["busy"] = False

                threading.Thread(target=bg, daemon=True).start()
            return cached
        data = pf.xhs_following(ck, pages=3)
        users = data.get("users") or []
        out = {"platform": "xhs", "me": data.get("me") or "", "total": len(users),
               "offset": 0, "has_more": False, "users": users}
        if users:
            XHS_FOLLOW.update(data=out, ts=now)
            _xhs_follow_disk_save()
        return out
    raise dy.DouyinError(f"不支持的平台：{platform}")


# ---------------------------------------------------------------- 关注的人（全量 + 自动刷新）
#
# 和 follow_live 的区别：那个只挑「正在直播」的，这个要「全部关注的人」。
# 翻页同样不能用 offset（抖音直接忽略它，offset=0 与 offset=20 返回同一批人），
# 只能靠 max_time 游标 + 跳步探测，细节见 follow_live 的注释。

FOLLOW_ALL_FILE = BASE_DIR / "following.json"
FOLLOW_ALL_TTL = 1800        # 30 分钟：过期后一打开页面就在后台自动重扫
FOLLOW_ALL_MIN = 120         # 手动刷新最小间隔，防止狂点把接口打爆

FOLLOW_ALL: dict = {"ts": 0.0, "data": None, "busy": False, "err": "", "done": None}
FOLLOW_ALL_LOCK = threading.Lock()
FOLLOW_ALL_FILE_LOCK = threading.Lock()


def _follow_all_write(snapshot: str) -> None:
    try:
        with FOLLOW_ALL_FILE_LOCK:
            tmp = FOLLOW_ALL_FILE.with_suffix(".json.tmp")
            tmp.write_text(snapshot, encoding="utf-8")
            os.replace(tmp, FOLLOW_ALL_FILE)
    except OSError:
        pass


def _avatar_300(obj) -> str:
    """头像要 300×300 的：卡片上 58px、2 倍屏也够清楚，比原图小得多。"""
    url = _first_url(obj)
    return url.replace("/100x100/", "/300x300/") if url else ""


def _load_follow_all() -> None:
    """启动时把上次的结果读回来 —— 页面立刻有内容，不用干等第一次全量扫描。"""
    try:
        d = json.loads(FOLLOW_ALL_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    if not isinstance(d, dict) or not d.get("users"):
        return
    FOLLOW_ALL["data"] = d
    FOLLOW_ALL["ts"] = float(d.get("ts") or 0)


def _following_page(sec_uid: str, user_id="", offset: int = 0, count: int = 20,
                    max_time: int = 0) -> dict:
    params = dict(dy.BASE_PARAMS)
    params.update({
        "user_id": str(user_id or ""),
        "sec_user_id": sec_uid,
        "offset": str(max(0, int(offset))),
        "min_time": "0",
        "max_time": str(max(0, int(max_time))),
        "count": str(max(10, min(100, int(count)))),
        "source_type": "4",
        "gps_access": "0",
        "address_book_access": "0",
        "is_top": "1",
    })
    referer = f"https://www.douyin.com/user/{sec_uid}"
    return get_client().get_json(f"{FOLLOW_API}/user/following/list/", params, referer=referer)


def _follow_all_fetch() -> dict:
    me = _web_get_json(f"user/profile/self/?{WEB_COMMON}").get("user") or {}
    sec = me.get("sec_uid") or ""
    if not sec:
        raise dy.DouyinError("抖音还没登录：先去「下载」页扫码登录，才能读关注列表")

    total = int(me.get("following_count") or 0)
    now = int(time.time())

    # 上次的数据拿来对照：谁是新关注的、谁掉粉涨粉、备注和任务记录要留着
    prev: dict[str, dict] = {}
    old = FOLLOW_ALL.get("data") or {}
    for u in old.get("users") or []:
        if u.get("uid"):
            prev[u["uid"]] = u
    baseline = int(old.get("baseline") or 0) or now   # 第一次跑 = 建立基线，不给所有人打「新」

    users: dict[str, dict] = {}

    def take_rows(rows: list[dict]) -> int:
        fresh = 0
        for u in rows:
            uid = str(u.get("uid") or u.get("sec_uid") or "")
            if not uid or uid in users:
                continue
            fresh += 1
            p = prev.get(uid) or {}
            aweme = int(u.get("aweme_count") or 0)
            prev_aweme = int(p.get("aweme_count") or 0)
            # 涨了几个作品 = 新作品。上次没有记录（第一次抓）就不算，免得全员 +N
            new_works = max(0, aweme - prev_aweme) if prev_aweme else 0
            users[uid] = {
                "uid": uid,
                "sec_uid": u.get("sec_uid") or "",
                "nickname": u.get("nickname") or "",
                "unique_id": u.get("unique_id") or u.get("short_id") or "",
                "signature": (u.get("signature") or "").strip()[:200],
                "follower_count": int(u.get("follower_count") or 0),
                "aweme_count": aweme,
                "aweme_prev": prev_aweme,
                "new_works": new_works,
                "total_favorited": int(u.get("total_favorited") or 0),
                "following_count": int(u.get("following_count") or 0),
                "live_status": 1 if u.get("live_status") == 1 else 0,
                "room_id": str(u.get("room_id_str") or u.get("room_id") or ""),
                "custom_verify": u.get("custom_verify") or "",
                "enterprise_verify_reason": u.get("enterprise_verify_reason") or "",
                "avatar": _avatar_300(u.get("avatar_larger") or u.get("avatar_thumb")),
                "first_seen": int(p.get("first_seen") or 0) or now,
                "mutual": 1 if int(u.get("follower_status") or 0) == 1 else 0,
                # 下面三个是本地状态，刷新时从上次的记录里原样带过来
                "remark": p.get("remark") or "",
                "submitted_ts": int(p.get("submitted_ts") or 0),
                "submit_count": int(p.get("submit_count") or 0),
            }
        return fresh

    cursor, step, pages = 0, 3600, 0
    while pages < 240:
        pages += 1
        try:
            d = _following_page(sec, me.get("uid"), count=20, max_time=cursor)
        except Exception:  # noqa: BLE001
            break
        rows = d.get("followings") or []
        if not rows:
            break
        fresh = take_rows(rows)
        mt = int(d.get("max_time") or 0)
        if not d.get("has_more") or not mt:
            break
        if total and len(users) >= total:
            break
        if fresh >= 8:                       # 这页吃到新人，正常往前挪
            step = 3600
            cursor = max(0, mt - 1)
        else:                                # 全是熟脸 → 往回跳大步
            step = min(max(step * 4, 3600), 7 * 86400)
            cursor = max(0, mt - step)
        time.sleep(0.25)

    if not users and total:
        try:
            rows = pf.dy_following_via_browser(sec, _dy_cookie_now(), total=total,
                                              proxy=dy_active_proxy())
            take_rows(rows)
            pages = max(pages, (len(rows) + 19) // 20)
        except Exception as exc:  # noqa: BLE001
            raise dy.DouyinError("抖音网页暂时未返回关注人，账号登录状态仍有效，请稍后重试") from exc

    items = sorted(users.values(), key=lambda x: -x["follower_count"])

    # 已取消关注：上次有、这次没有的人。留 300 条够翻很久了
    old_gone = {g.get("uid"): g for g in (old.get("gone") or []) if g.get("uid")}
    gone = []
    for uid, p in prev.items():
        if uid in users:
            continue
        g = old_gone.get(uid) or {}
        gone.append({
            "uid": uid,
            "nickname": p.get("nickname") or "",
            "sec_uid": p.get("sec_uid") or "",
            "unique_id": p.get("unique_id") or "",
            "avatar": p.get("avatar") or "",
            "signature": p.get("signature") or "",
            "follower_count": int(p.get("follower_count") or 0),
            "aweme_count": int(p.get("aweme_count") or 0),
            "remark": p.get("remark") or "",
            "gone_ts": int(g.get("gone_ts") or now),
        })
    gone.sort(key=lambda x: -x["gone_ts"])

    return {
        "me": me.get("nickname") or "",
        "me_sec_uid": sec,
        "total": total,
        "fetched": len(items),
        "pages": pages,
        "ts": now,
        "baseline": baseline,
        "users": items,
        "gone": gone[:300],
    }


def _follow_all_refresh() -> None:
    try:
        prev_n = len(((FOLLOW_ALL.get("data") or {}).get("users")) or [])
        data = _follow_all_fetch()
        got_n = len(data.get("users") or [])
        total_n = int(data.get("total") or 0)
        # 抖音接口偶尔会返回空的第一页（限流/风控）：不能把 188 人直接判成 188 人取关。
        if got_n == 0 or (total_n and got_n < total_n * 0.5) or (prev_n and got_n < prev_n * 0.5):
            raise dy.DouyinError(
                f"本次只读到 {got_n}/{total_n or '?'} 人，疑似返回不完整，已保留上次的 {prev_n} 人"
            )
        with FOLLOW_ALL_LOCK:
            FOLLOW_ALL["data"] = data
            FOLLOW_ALL["ts"] = float(data["ts"])
            FOLLOW_ALL["err"] = ""
        try:
            FOLLOW_ALL_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=1),
                                       encoding="utf-8")
        except OSError:
            pass
    except Exception as exc:  # noqa: BLE001
        with FOLLOW_ALL_LOCK:
            FOLLOW_ALL["err"] = str(exc)[:140]
    finally:
        with FOLLOW_ALL_LOCK:
            FOLLOW_ALL["busy"] = False
            ev = FOLLOW_ALL.get("done")
        if ev is not None:
            ev.set()


def _follow_all_view(data: dict, age: float, refreshing: bool, err: str) -> dict:
    out = dict(data)
    out["logged_in"] = True
    out["age"] = int(max(0, age))
    out["refreshing"] = bool(refreshing)
    out["stale"] = age >= FOLLOW_ALL_TTL
    out["err"] = err
    return out


def following_all(force: bool = False, wait: bool = True) -> dict:
    """全量关注列表。有缓存就先给缓存，同时在后台重扫 —— 页面不卡。

    force：用户点了「刷新」；距离上次不足 FOLLOW_ALL_MIN 秒就忽略，避免连点打爆接口。
    """
    if not _dy_cookie_now():
        return {"logged_in": False, "users": [], "gone": [], "ts": 0,
                "refreshing": False, "age": 0, "stale": False, "err": ""}
    with FOLLOW_ALL_LOCK:
        data = FOLLOW_ALL["data"]
        age = time.time() - FOLLOW_ALL["ts"] if FOLLOW_ALL["ts"] else 1e9
        busy = FOLLOW_ALL["busy"]
        err = FOLLOW_ALL["err"]
        if force and data is not None and age < FOLLOW_ALL_MIN:
            force = False
        need = bool(force) or data is None or age >= FOLLOW_ALL_TTL
        ev = None
        if need and not busy:
            ev = threading.Event()
            FOLLOW_ALL["done"] = ev
            FOLLOW_ALL["busy"] = True
            threading.Thread(target=_follow_all_refresh, daemon=True).start()

    if data is not None:
        # 先把手上的给他（可能是旧的），刷新完成后前端下次轮询就拿到新的
        return _follow_all_view(data, age, busy or need, err)

    if ev is not None and wait:
        ev.wait(timeout=240)             # 第一次打开时没有任何数据，只能等这一轮扫完
    with FOLLOW_ALL_LOCK:
        data = FOLLOW_ALL["data"]
        err = FOLLOW_ALL["err"]
        busy = FOLLOW_ALL["busy"]
        age = time.time() - FOLLOW_ALL["ts"] if FOLLOW_ALL["ts"] else 0.0
    if data is None:
        data = {"users": [], "gone": [], "total": 0, "fetched": 0, "pages": 0, "ts": 0}
    return _follow_all_view(data, age, busy, err)


def following_edit(uid: str, remark=None, submitted: bool = False,
                   clear_submit: bool = False) -> dict:
    """改「关注人」的本地状态：备注、提交任务时间。

    这些都只存在本机 following.json，刷新关注列表时会原样带过去，不会被覆盖。
    """
    uid = (uid or "").strip()
    if not uid:
        raise dy.DouyinError("缺少 uid")
    with FOLLOW_ALL_LOCK:
        data = FOLLOW_ALL.get("data") or {}
        hit = None
        for u in data.get("users") or []:
            if u.get("uid") == uid:
                hit = u
                break
        if hit is None:
            raise dy.DouyinError("没找到这个人（可能已经取关），刷新一下再试")
        if remark is not None:
            hit["remark"] = str(remark).strip()[:60]
        if submitted:
            hit["submitted_ts"] = int(time.time())
            hit["submit_count"] = int(hit.get("submit_count") or 0) + 1
        if clear_submit:
            hit["submitted_ts"] = 0
        snapshot = json.dumps(data, ensure_ascii=False, indent=1)
        out = {"ok": True, "uid": uid,
               "remark": hit.get("remark") or "",
               "submitted_ts": int(hit.get("submitted_ts") or 0),
               "submit_count": int(hit.get("submit_count") or 0)}
    try:
        FOLLOW_ALL_FILE.write_text(snapshot, encoding="utf-8")
    except OSError:
        pass
    return out


def user_works(platform: str, uid: str = "", sec_uid: str = "", url: str = "", token: str = "") -> dict:
    """③ 主页内容识别：抖音用缓存/接口翻全部作品；小红书用真浏览器读作品列表。"""
    if platform == "douyin":
        if not sec_uid:
            raise dy.DouyinError("缺少作者 sec_uid")
        d = _run_with_timeout(lambda: works_all(sec_uid), 240)
        items = [{
            "id": it.get("id") or "",
            "title": (it.get("desc") or "").strip(),
            "cover": it.get("cover") or "",
            "kind": it.get("kind") or "video",
            "count": it.get("img_count") or 1,
            "create_time": it.get("create_time") or 0,
        } for it in (d.get("items") or []) if it.get("id")]
        return {"platform": "douyin", "uid": uid, "sec_uid": sec_uid,
                "total": len(items), "items": items, "cached": bool(d.get("cached"))}

    if platform == "xhs":
        ck = xhs_cookie()
        if not ck:
            raise dy.DouyinError("小红书还没登录：点「扫码登录」扫一下再来")
        if not uid:
            raise dy.DouyinError("缺少作者 uid（从「发现」里点作者进来会自动带上）")
        # token 用「该作者任意一条笔记的 xsec_token」，主页没有它会渲染成空壳
        prof = _run_with_timeout(lambda: pf.xhs_user_notes(uid, cookie=ck, token=token, steps=8), 240)
        items = [{
            "id": n.get("id") or "",
            "title": n.get("title") or "",
            "cover": n.get("cover") or "",
            "kind": n.get("kind") or "image",
            "count": 1,
            "liked": n.get("liked") or "",
            "xsec_token": n.get("xsec_token") or token,
        } for n in (prof.get("items") or []) if n.get("id")]
        return {"platform": "xhs", "uid": prof.get("uid") or uid, "author": prof.get("author") or "",
                "avatar": prof.get("avatar") or "", "fans": prof.get("fans") or "",
                "total": len(items), "items": items}
    raise dy.DouyinError(f"不支持的平台：{platform}")


def downloaded_ids(platform: str, root: str, ids: list[str] | None = None, force: bool = False) -> dict:
    """④ 下载记录比对：只扫本地磁盘文件名里的内容 ID，不碰任何网络。

    抖音文件形如「标题_19位作品ID.mp4」；小红书形如「标题_24位笔记ID_1.jpg」。
    """
    base = Path(root or "")
    if platform == "xhs" and base.name != "小红书":
        base = base / "小红书"
    if platform == "x" and base.name != PLATFORM_DIRS["x"]:
        base = base / PLATFORM_DIRS["x"]          # X 的作品存在 <保存目录>/X/<作者>/
    if not str(base):
        raise dy.DouyinError("缺少保存目录")
    key = f"{platform}|{base}"
    if force or DL_INDEX["key"] != key or time.time() - DL_INDEX["ts"] > 30:
        # 抖音和 X 的 ID 都是 17~20 位数字；小红书是 24 位十六进制
        pattern = XHS_ID_RE if platform == "xhs" else LIB_ID_RE
        found: set[str] = set()
        if base.is_dir():
            for p in base.rglob("*"):
                if not p.is_file() or p.suffix.lower() not in MEDIA_EXTS:
                    continue
                if ".trash" in p.parts:
                    continue
                if platform != "xhs":
                    got = raw_id_of(p.name)      # 粘了标题数字的 20 位要砍回 19 位，否则去重对不上
                    if got:
                        found.add(got)
                    continue
                m = pattern.search(p.name)
                if m:
                    found.add(m.group(1))
        DL_INDEX.update(key=key, ts=time.time(), ids=found)
    have = DL_INDEX["ids"]
    want = [str(i) for i in (ids or []) if i]
    return {
        "platform": platform,
        "root": str(base),
        "exists": base.is_dir(),
        "scanned": len(have),
        "downloaded": [i for i in want if i in have],
    }


# ---------------------------------------------------------------- 小红书 / X

XHS_COOKIE_FILE = BASE_DIR / "cookie_xhs.txt"
PLATFORM_DIRS = {"xhs": "小红书", "x": "X"}
MEDIA_JOBS: dict[str, dict] = {}
MEDIA_LOCK = threading.Lock()


def xhs_cookie() -> str:
    try:
        raw = XHS_COOKIE_FILE.read_text(encoding="utf-8", errors="ignore").strip()
    except OSError:
        return ""
    if raw and not _looks_like_cookie(raw):
        # 文件被写坏了（比如误存成一个网址）→ 直接当没登录，顺手清掉，别一直报「Cookie 过期」
        try:
            XHS_COOKIE_FILE.unlink()
        except OSError:
            pass
        return ""
    return raw


def set_xhs_cookie(cookie: str) -> dict:
    cookie = (cookie or "").strip().replace("\n", " ").replace("\r", " ")
    if cookie and not _looks_like_cookie(cookie):
        raise dy.DouyinError("这段内容不像 Cookie（没有 k=v 结构），没有保存")
    try:
        XHS_COOKIE_FILE.write_text(cookie, encoding="utf-8")
    except OSError as exc:
        raise dy.DouyinError(f"保存 Cookie 失败：{exc}") from exc
    return {"ok": True, "length": len(cookie)}


def platform_links(text: str, platform: str) -> list[str]:
    """从一大段文字里挑出该平台的帖子链接；重复的去掉。"""
    rx = pf.X_STATUS_RE if platform == "x" else pf.XHS_NOTE_RE
    short_rx = None if platform == "x" else pf.XHS_SHORT_RE
    out: list[str] = []
    seen: set[str] = set()
    for u in dy.URL_RE.findall(text or ""):
        if platform == "x":
            if "twitter.com" not in u and "x.com" not in u:
                continue
        elif not any(d in u for d in ("xiaohongshu.com", "xhslink.com", "rednote.com")):
            continue
        key = u
        m = rx.search(u) or (short_rx.search(u) if short_rx else None)
        if m:
            key = m.group(1)
        if key not in seen:
            seen.add(key)
            out.append(u)
    return out


def _run_with_timeout(fn, secs: float):
    """保留旧名字兼容调用方。真正的「单线程」约束在 platforms._pw_call 里：
    playwright 只能在它启动的那条线程里用，所以浏览器操作已经从平台层统一排队，
    这里再套线程反而会误伤（曾导致关注页一直转圈）。直接同步执行即可。
    """
    return fn()



def media_resolve(platform: str, text: str) -> dict:
    links = platform_links(text, platform)
    if not links:
        raise dy.DouyinError("没从这段文字里找到链接，把帖子链接整段粘进来就行")
    cookie = xhs_cookie() if platform == "xhs" else ""
    proxy = _platform_proxy(platform)
    posts: list[dict] = []
    errors: list[str] = []
    for u in links[:20]:
        try:
            posts.append(_run_with_timeout(
                lambda u=u: pf.resolve(platform, u, cookie=cookie, proxy=proxy), 30))
        except pf.PlatformError as exc:
            msg = str(exc)
            if "超时" in msg and platform == "x":
                msg += "。X 在国内通常要挂代理：到「下载」页的设置里填好代理（例如 http://127.0.0.1:7890）再来"
            errors.append(f"{u[:60]}：{msg}")
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{u[:60]}：{type(exc).__name__} {exc}")
    if not posts and errors:
        raise dy.DouyinError(errors[0])
    return {"posts": posts, "errors": errors, "links": len(links)}


XHS_LOGIN: dict = {"status": "idle", "msg": "", "ts": 0.0}


def start_xhs_login() -> dict:
    """弹一个真浏览器窗口让用户扫码，扫完自动把 Cookie 存下来。"""
    if XHS_LOGIN.get("status") == "running":
        return {"status": "running", "msg": XHS_LOGIN.get("msg", "")}
    XHS_LOGIN.update(status="running", msg="正在打开浏览器窗口…", ts=time.time())

    def tick(left: int) -> None:
        XHS_LOGIN["msg"] = f"浏览器窗口已打开，用小红书 App 扫码；还剩 {left} 秒"
        XHS_LOGIN["left"] = left

    def worker() -> None:
        try:
            cookie = pf.xhs_login_wait(240, on_tick=tick)
        except Exception as exc:  # noqa: BLE001
            XHS_LOGIN.update(status="fail", msg=f"扫码登录失败：{str(exc)[:120]}", ts=time.time())
            return
        if cookie:
            set_xhs_cookie(cookie)
            _XHS_ME.update(cookie_len=-1, name="")
            # 存完还要真验一次：能读出账号才算真的登上了，别让界面「假成功」
            name = ""
            try:
                me = _run_with_timeout(lambda: pf.xhs_me(cookie), 90) or {}
                name = (me.get("nickname") or "") if me.get("logged_in") else ""
            except Exception:  # noqa: BLE001
                name = ""
            if name:
                _XHS_ME.update(cookie_len=len(cookie), name=name)
                XHS_LOGIN.update(status="ok", msg=f"登录成功，账号：{name}", ts=time.time())
            else:
                XHS_LOGIN.update(
                    status="fail",
                    msg="扫码流程走完了，但 Cookie 校验没通过（可能扫的是游客码/网络问题）。请再点一次扫码登录",
                    ts=time.time())
        else:
            XHS_LOGIN.update(status="fail", msg="4 分钟没等到登录，窗口已关闭；可以再点一次", ts=time.time())

    threading.Thread(target=worker, daemon=True).start()
    return {"status": "running", "msg": XHS_LOGIN["msg"]}


def _x_user_of(url: str) -> str:
    u = (url or "").strip()
    u = re.sub(r"^https?://", "", u)
    for d in ("x.com/", "twitter.com/"):
        if u.startswith(d):
            u = u[len(d):]
            break
    return u.split("/")[0].split("?")[0].lstrip("@")


def x_check() -> dict:
    """用当前代理试一下 X 通不通，并给出「为什么不通」的线索。

    只报「不通」没用 —— 用户需要知道是「节点全挂」「体检过期」还是「这台机器
    压根连不上 X」。所以顺带把体检表的结论一起带上。
    """
    proxy = pxc.proxy_url() or (load_settings().get("proxy") or "").strip()
    out: dict = {"proxy": proxy or "直连", "x": False, "cdn": False, "ms": 0}
    try:
        v = node_health_view()
        out["nodes_total"] = v.get("total", 0)
        out["nodes_x_ok"] = v.get("x_ok", 0)
        out["nodes_checked"] = v.get("checked", 0)
        out["nodes_stale"] = v.get("stale", 0)
        out["health_age_min"] = v.get("age_min", -1)
        out["node"] = dy_exit_state().get("node") or ""
    except Exception:  # noqa: BLE001
        pass
    t0 = time.time()
    try:
        code, _ = pxc._http("GET", "https://x.com/", timeout=12, proxy=proxy)
        out["x"] = code in (200, 301, 302, 399)
    except Exception:  # noqa: BLE001
        out["x"] = False
    try:
        code2, _ = pxc._http("GET", "https://cdn.syndication.twimg.com/tweet-result?id=1",
                             timeout=12, proxy=proxy)
        out["cdn"] = code2 in (200, 404)
    except Exception:  # noqa: BLE001
        out["cdn"] = False
    out["ms"] = round((time.time() - t0) * 1000)
    if not out["x"]:
        if out.get("node"):
            hint = (f"当前走节点「{out['node']}」，但它打不开 X —— "
                    f"点「X 节点体检」让它自己挑一个能开的")
        elif not out.get("nodes_checked"):
            hint = "还没体检过节点 —— 点「X 节点体检」，它会挑出能打开 x.com 的那个"
        elif out.get("nodes_stale"):
            hint = (f"体检数据是 {out.get('health_age_min')} 分钟前的，可能早失效了 —— "
                    f"重新点「X 节点体检」")
        elif out.get("nodes_x_ok"):
            hint = f"体检里有 {out['nodes_x_ok']} 个节点能开 X，切过去试试（点「X 节点体检」自动切）"
        else:
            hint = "所有节点都打不开 x.com —— 换一套订阅，或检查本机网络"
        out["hint"] = hint
    return out


_SELF_BUSY = {"on": False}


# ---- X「某人最近作品」缓存：抓一次要十几秒，同一作者 10 分钟内直接复用 ----
_XLATEST: dict = {}
_XLATEST_TTL = 600
_X_FETCH_LOCK = threading.Lock()       # 同时只抓一个作者，避免多个浏览器互相拖慢


def _xlatest_get(key: str) -> dict | None:
    hit = _XLATEST.get(key)
    if hit and (time.time() - hit["ts"]) < _XLATEST_TTL:
        d = dict(hit["d"])
        d["cached"] = True
        d["age"] = int(time.time() - hit["ts"])
        return d
    return None


_X_ALL: dict = {}          # 「抓全部作品」的任务表，前端轮询增量


def x_all_start(screen_name: str) -> dict:
    """开一个「抓全部作品」的后台任务。

    抓全部要一直往下滚，可能几十秒到几分钟，所以做成任务：
    抓的过程中把已有结果挂到 job 上，前端轮询就能边抓边显示。
    """
    name = (screen_name or "").strip()
    if not name:
        raise dy.DouyinError("缺 screen_name")
    key = name.lower() + "#all"
    jid = f"xa{int(time.time() * 1000)}"
    job = {"id": jid, "name": name, "status": "running", "items": [],
           "err": "", "ts": time.time(), "cached": False, "cancel": False,
           "complete": False, "reason": ""}
    hit = _xlatest_get(key)
    if hit:
        job.update(status="done", items=hit["items"], cached=True, complete=True)
        _X_ALL[jid] = job
        return {"id": jid, "cached": True, "n": len(hit["items"])}

    def tick(n: int, items: list) -> None:
        job["items"] = items            # 边滚边挂，前端就能看到条数往上走

    def worker() -> None:
        try:
            d = xc.user_timeline(name, 20, all_items=True, on_tick=tick,
                                 should_stop=lambda: job["cancel"])
            items = d.get("items") or []
            job["items"] = items
            job["err"] = d.get("note") or ""
            job["complete"] = bool(d.get("complete"))
            job["reason"] = d.get("reason") or ""
            job["status"] = "done"
            if items and job["complete"]:      # 半截的（超时/取消）不进缓存
                if len(_XLATEST) > 200:
                    _XLATEST.clear()
                _XLATEST[key] = {"ts": time.time(), "d": {
                    "items": items, "author": name, "via": d.get("via"),
                    "all": True, "complete": True}}
        except Exception as exc:  # noqa: BLE001
            job["status"] = "fail"
            job["err"] = str(exc)[:120]

    threading.Thread(target=worker, daemon=True).start()
    _X_ALL[jid] = job
    if len(_X_ALL) > 12:                 # 只留最近几个任务，别撑爆内存
        for k in list(_X_ALL)[:-12]:
            _X_ALL.pop(k, None)
    return {"id": jid}


def x_latest(screen_name: str, count: int = 20, refresh: bool = False) -> dict:
    key = (screen_name or "").lower()
    if not key:
        raise dy.DouyinError("缺 screen_name")
    if not refresh:
        d = _xlatest_get(key)
        if d:
            return d
    with _X_FETCH_LOCK:
        if not refresh:                # 排队期间可能已经有人抓好，别再抓一遍
            d = _xlatest_get(key)
            if d:
                return d
        d = xc.user_timeline(screen_name, count)
        if d.get("items"):
            if len(_XLATEST) > 200:
                _XLATEST.clear()
            _XLATEST[key] = {"ts": time.time(), "d": d}
        return d


def x_warm(names: list) -> dict:
    """后台预热：把第一个人的作品先抓进缓存，点他的卡片就是秒开。"""
    names = [n for n in (names or []) if n][:1]
    for n in names:
        try:
            x_latest(n, 20)
        except Exception:  # noqa: BLE001
            pass
    return {"ok": True, "warmed": names}


def _probe_x(timeout: int = 8) -> bool:
    """用当前节点真发一个 X 请求，验证「能连上」而不只是「ping 得通」。

    实测「新加坡-优化2-GPT」测速 124ms 很好看，但真拉推特 TLS 直接断，
    所以选节点必须以真实请求为准。
    """
    proxy = pxc.proxy_url()
    if not proxy:
        return False
    try:
        import urllib.request as _ur
        req = _ur.Request("https://pbs.twimg.com/media/HV7N2kKaIAA-RnU.jpg?name=small",
                          headers={"User-Agent": pf.UA})
        with pf._opener(proxy).open(req, timeout=timeout) as r:
            return r.status == 200
    except Exception:  # noqa: BLE001
        return False


def best_node_for_x(limit: int = 4) -> dict:
    """测速排序后，逐个用真实 X 请求验证，选中第一个真的通的节点。"""
    res = pxc.CORE.delay("") or {}
    ok = sorted([(k, v) for k, v in res.items() if isinstance(v, int) and v > 0],
                key=lambda x: x[1])
    if not ok:
        raise dy.DouyinError("没有可用节点：可能节点全挂了，或者当前网络受限")
    tried: list[str] = []
    for name, ms in ok[:max(1, limit)]:
        try:
            pxc.CORE.select(name)
        except Exception:  # noqa: BLE001
            continue
        for _ in range(2):
            if _probe_x():
                return {"name": name, "delay": ms, "verified": True,
                        "count": len(ok), "total": len(res)}
            time.sleep(0.4)
        tried.append(name)
    raise dy.DouyinError(f"试了 {len(tried)} 个最快的节点都连不上 X，建议更新订阅或换机场"
                         f"（{'、'.join(tried)}）")


def _x_cleanup() -> None:
    """启动时清理上次残留的浏览器进程 / 配置锁 / 加速内核。

    内核必须只留一个：两个 mihomo 同时跑会抢同一份配置，
    表现就是「端口通了但全量超时」「接口莫名 404」。
    """
    try:
        n = xc.kill_orphan_browsers()
        if n:
            print(f"  已清理 {n} 个残留的浏览器进程")
    except Exception:  # noqa: BLE001
        pass
    try:
        n2 = pxc.kill_orphan_cores()
        if n2:
            print(f"  已清理 {n2} 个残留的加速内核")
    except Exception:  # noqa: BLE001
        pass
    try:
        xc._clear_profile_lock()
    except Exception:  # noqa: BLE001
        pass


def _kick_self_profile() -> None:
    """后台补抓自己的 X 资料（昵称/头像）。只在缓存缺失时跑一次，约 15 秒。"""
    if _SELF_BUSY["on"]:
        return
    _SELF_BUSY["on"] = True

    def worker() -> None:
        try:
            xc.self_profile(proxy=pxc.proxy_url() or "")
        except Exception:  # noqa: BLE001
            pass
        finally:
            _SELF_BUSY["on"] = False

    threading.Thread(target=worker, daemon=True).start()


# ---------------------------------------------------------------- 小红书订阅
# 抖音的「订阅」靠 sec_uid + 作品列表接口，小红书没有等价接口：
# 主页必须带 xsec_token 才会渲染，所以订阅时把 token 一起存下来，
# 每次查新用同一个 token 重开作者主页（一个浏览器会话，5~10 秒）。
XHS_SUB_FILE = BASE_DIR / "subs_xhs.json"
XHS_SUBS: dict = {"items": [], "last_check": 0, "busy": False, "err": "",
                  "events": [], "enabled": False, "interval": 2 * 3600}
XHS_SUB_LOCK = threading.Lock()


def _xhs_subs_load() -> None:
    try:
        d = json.loads(XHS_SUB_FILE.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return
    XHS_SUBS["items"] = d.get("items") or []
    XHS_SUBS["last_check"] = int(d.get("last_check") or 0)
    XHS_SUBS["events"] = (d.get("events") or [])[:200]
    XHS_SUBS["enabled"] = bool(d.get("enabled"))
    XHS_SUBS["interval"] = int(d.get("interval") or 2 * 3600)


def _xhs_subs_save() -> None:
    try:
        XHS_SUB_FILE.write_text(json.dumps(
            {"items": XHS_SUBS["items"], "last_check": XHS_SUBS["last_check"],
             "events": XHS_SUBS["events"][:200], "enabled": XHS_SUBS["enabled"],
             "interval": XHS_SUBS["interval"]},
            ensure_ascii=False, indent=2), encoding="utf-8")
    except OSError:
        pass


_xhs_subs_load()          # 模块加载完这一段就能读文件了（函数已定义在上面）




def xhs_subs_view() -> dict:
    items = []
    for it in XHS_SUBS["items"]:
        items.append({k: it.get(k) for k in
                      ("uid", "author", "avatar", "auto", "new_count", "last_check",
                       "added", "total", "token")})
        items[-1]["token"] = bool(it.get("token"))
    return {"items": items, "last_check": XHS_SUBS.get("last_check") or 0,
            "busy": bool(XHS_SUBS.get("busy")), "err": XHS_SUBS.get("err") or ""}


def xhs_radar_view() -> dict:
    nxt = 0
    if XHS_SUBS.get("enabled") and XHS_SUBS.get("last_check"):
        nxt = int(XHS_SUBS["last_check"] + XHS_SUBS["interval"])
    return {"enabled": bool(XHS_SUBS.get("enabled")),
            "interval": int(XHS_SUBS.get("interval") or 7200),
            "last_check": int(XHS_SUBS.get("last_check") or 0),
            "next": nxt,
            "events": (XHS_SUBS.get("events") or [])[:60],
            "count": len(XHS_SUBS["items"]),
            "busy": bool(XHS_SUBS.get("busy"))}


def xhs_radar_set(enabled=None, interval=None) -> dict:
    if enabled is not None:
        XHS_SUBS["enabled"] = bool(enabled)
    if interval:
        XHS_SUBS["interval"] = max(600, int(interval))     # 最快 10 分钟，别更密
    _xhs_subs_save()
    return xhs_radar_view()


def _xhs_radar_tick() -> None:
    """后台循环：到点就按订阅列表扫一轮，把发现写进事件流。"""
    while True:
        try:
            time.sleep(60)
            if not XHS_SUBS.get("enabled") or XHS_SUBS.get("busy"):
                continue
            last = int(XHS_SUBS.get("last_check") or 0)
            if time.time() - last < int(XHS_SUBS.get("interval") or 7200):
                continue
            if not XHS_SUBS["items"]:
                continue
            before = {it.get("uid"): it.get("new_count") or 0 for it in XHS_SUBS["items"]}
            xhs_subs_check("")
            for it in XHS_SUBS["items"]:
                got = int(it.get("new_count") or 0)
                if got and got != before.get(it.get("uid")):
                    XHS_SUBS["events"].insert(0, {
                        "ts": time.time(), "author": it.get("author") or it.get("uid"),
                        "count": got, "auto": bool(it.get("auto")),
                        "downloaded": bool(it.get("auto") and it.get("last_download")
                                           and time.time() - it["last_download"] < 600),
                    })
            XHS_SUBS["events"] = XHS_SUBS["events"][:200]
            _xhs_subs_save()
        except Exception:  # noqa: BLE001
            time.sleep(300)
        finally:
            # 顺带回收常驻浏览器：8 分钟没人用就关掉，别一直占内存。
            # 注意要投递到浏览器线程执行（playwright 对象不能跨线程碰）
            try:
                pf._pw_call(pf._keep_browser_close, timeout=30)
            except Exception:  # noqa: BLE001
                pass


def _xhs_uid_token(url: str) -> tuple[str, str]:
    m = re.search(r"/user/profile/([0-9a-fA-F]{24})", url or "")
    if not m:
        raise pf.PlatformError("请粘贴小红书作者主页链接（形如 /user/profile/…）")
    q = urlparse.parse_qs(urlparse.urlsplit(url or "").query)
    token = (q.get("xsec_token") or [""])[0]
    return m.group(1), token


def xhs_sub_add(url: str, auto: bool = True, uid: str = "", author: str = "") -> dict:
    """添加监控。

    两种来源：
      - 粘主页链接（可带 xsec_token，也可以不带 —— 实测不带 token 也能读到作品列表，
        列表里首篇笔记自带 token，后续查新就用它）；
      - 从「关注」列表点选（只传 uid / nickname）。
    """
    link_uid, token = (_xhs_uid_token(url) if url else ("", ""))
    uid = (uid or link_uid or "").strip()
    if not uid:
        raise pf.PlatformError("缺少作者 uid：粘主页链接，或从「关注」里选一位")
    ck = xhs_cookie()
    if not ck:
        raise pf.PlatformError("小红书还没登录：先在「账号」页扫码")
    if any(it.get("uid") == uid for it in XHS_SUBS["items"]):
        raise pf.PlatformError("这位作者已经在监控里了")
    d = _run_with_timeout(lambda: pf.xhs_user_notes(uid, cookie=ck, token=token, steps=2), 180)
    items = d.get("items") or []
    ids = [n.get("id") for n in items if n.get("id")]
    # token 存「列表里首篇的 token」：查新时用它重开主页最稳
    token = token or next((n.get("xsec_token") for n in items if n.get("xsec_token")), "")
    item = {"uid": uid, "author": d.get("author") or author or uid,
            "avatar": d.get("avatar") or "",
            "token": token, "auto": bool(auto), "last_ids": ids, "new_count": 0,
            "total": len(ids), "added": time.time(), "last_check": time.time()}
    XHS_SUBS["items"].insert(0, item)
    _xhs_subs_save()
    return {"ok": True, "item": item, "view": xhs_subs_view()}


def xhs_sub_add_batch(uids: list[dict], auto: bool = True) -> dict:
    """从「关注」里一次勾多位批量加。单个失败不影响其它，最后汇总。"""
    ok, fail = 0, []
    for u in uids or []:
        uid = str(u.get("uid") or "").strip()
        if not uid:
            continue
        if any(it.get("uid") == uid for it in XHS_SUBS["items"]):
            continue
        try:
            xhs_sub_add("", auto=auto, uid=uid, author=str(u.get("nickname") or ""))
            ok += 1
        except Exception as exc:  # noqa: BLE001
            fail.append(f"{u.get('nickname') or uid}：{str(exc)[:40]}")
    return {"ok": ok, "fail": fail, "view": xhs_subs_view()}


def xhs_sub_del(uid: str) -> dict:
    before = len(XHS_SUBS["items"])
    XHS_SUBS["items"] = [it for it in XHS_SUBS["items"] if it.get("uid") != uid]
    _xhs_subs_save()
    return {"ok": len(XHS_SUBS["items"]) < before, "view": xhs_subs_view()}


def xhs_sub_auto(uid: str, auto: bool) -> dict:
    for it in XHS_SUBS["items"]:
        if it.get("uid") == uid:
            it["auto"] = bool(auto)
    _xhs_subs_save()
    return {"ok": True, "view": xhs_subs_view()}


def xhs_subs_check(uid: str = "") -> dict:
    """查新：逐个重开作者主页，比对笔记 id；自动下载开关打开时顺手把新的下下来。"""
    ck = xhs_cookie()
    if not ck:
        raise pf.PlatformError("小红书还没登录：先在「账号」页扫码")
    targets = [it for it in XHS_SUBS["items"] if not uid or it.get("uid") == uid]
    if not targets:
        raise pf.PlatformError("订阅列表是空的：先粘一个作者主页链接进来")
    if not XHS_SUB_LOCK.acquire(blocking=False):
        raise pf.PlatformError("正在查新（手动或雷达），等这一轮结束再试")
    XHS_SUBS["busy"] = True
    XHS_SUBS["err"] = ""
    root = (load_settings().get("drive") or "").strip()
    try:
        for it in targets:
            try:
                d = _run_with_timeout(
                    lambda it=it: pf.xhs_user_notes(it["uid"], cookie=ck,
                                                    token=it.get("token") or "", steps=2), 180)
            except Exception as exc:  # noqa: BLE001
                it["last_check"] = time.time()
                it["err"] = f"{type(exc).__name__}: {str(exc)[:60]}"
                continue
            notes = d.get("items") or []
            ids = [n.get("id") for n in notes if n.get("id")]
            known = set(it.get("last_ids") or [])
            fresh = [n for n in notes if n.get("id") and n.get("id") not in known]
            it["author"] = d.get("author") or it.get("author") or it.get("uid")
            it["avatar"] = d.get("avatar") or it.get("avatar") or ""
            it["total"] = len(ids)
            it["last_check"] = time.time()
            it.pop("err", None)
            if known:
                it["new_count"] = len(fresh)
                it["new_ids"] = [n.get("id") for n in fresh]
            else:
                it["new_count"] = 0
            it["last_ids"] = ids[:120]
            if fresh and it.get("auto") and root:
                try:
                    profile_download("xhs", fresh[:20], root, author=it.get("author") or "",
                                     workers=2)
                    it["last_download"] = time.time()
                except Exception as exc:  # noqa: BLE001
                    it["err"] = f"下载失败：{str(exc)[:60]}"
        XHS_SUBS["last_check"] = time.time()
    finally:
        XHS_SUBS["busy"] = False
        _xhs_subs_save()
        try:
            XHS_SUB_LOCK.release()
        except RuntimeError:
            pass
    return xhs_subs_view()


def xhs_paths() -> dict:
    """小红书的保存位置：默认落在「抖音根目录」的旁边，再进一层 小红书/。

    以前前端拿 settings.drive 当默认（mac 上是 "/"），新下的文件会跑到磁盘根目录，
    作品档案也就找不到。这里统一由后端算一次。
    """
    st = load_settings()
    drive = (st.get("drive") or "").strip()
    sub = (st.get("subdir") or "").strip().strip("/\\")
    douyin_root = Path(drive + sub) if (drive + sub) else Path(drive or ".")
    base = douyin_root.parent if sub else Path(drive or ".")
    root = base / "小红书"
    return {"base": str(base).replace("\\", "/"),
            "root": str(root).replace("\\", "/"),
            "exists": root.is_dir()}


def _platform_proxy(platform: str) -> str:
    """X 走内置内核选中的节点；其它平台仍用设置里的代理（避免把抖音/小红书也绕出去）。"""
    if platform == "x":
        url = pxc.proxy_url()
        if url:
            return url
    return (load_settings().get("proxy") or "").strip()


def profile_list(platform: str, url: str, pages: int = 4) -> dict:
    """读作者主页的作品列表（小红书走真浏览器读接口响应，X 走 embed 时间线）。"""
    cookie = xhs_cookie() if platform == "xhs" else ""
    proxy = _platform_proxy(platform)
    if platform == "xhs":
        return _run_with_timeout(lambda: pf.xhs_profile(url, cookie=cookie, pages=pages), 150)
    if platform == "x":
        return _run_with_timeout(lambda: pf.x_profile(_x_user_of(url), proxy=proxy), 40)
    raise dy.DouyinError(f"不支持的平台：{platform}")


def profile_download(platform: str, items: list[dict], root: str, author: str = "",
                     workers: int = 4) -> dict:
    """把主页里选中的作品逐个解析再下载。

    小红书：一个浏览器会话里连着解析（原来每篇新开一次浏览器，10~29 秒/篇），
    解析出一篇就立刻下载，串行 + 篇间小停顿，快且不容易触发风控。
    """
    root = str(Path(_resolve_root(root)) / PLATFORM_DIRS.get(platform, platform))
    items = items or []
    if not items:
        raise dy.DouyinError("没有选中作品")
    job: dict = {"id": uuid.uuid4().hex[:12], "total": len(items), "done": 0, "bytes": 0,
                 "files": [], "errors": [], "status": "running", "root": root,
                 "ts": time.time(), "skipped": 0}
    MEDIA_JOBS[job["id"]] = job
    cookie = xhs_cookie() if platform == "xhs" else ""
    proxy = _platform_proxy(platform)

    bytes_lock = threading.Lock()
    opener_box: dict = {}

    def add_bytes(n: int) -> None:
        with bytes_lock:
            job["bytes"] += n

    op_lock = threading.Lock()
    vid_sem = threading.Semaphore(2)   # 视频吃带宽，最多 2 路同时下

    def get_opener():
        with op_lock:
            if "op" not in opener_box:
                opener_box["op"] = pf._opener(proxy)  # 整批复用一条连接池
            return opener_box["op"]

    VID_EXTS = (".mp4", ".mov", ".m4v")
    MIN_VID = 100 * 1024          # 小于 100KB 的 mp4 基本是坏的（错页/播放列表）

    def _done(m: dict, path: Path) -> bool:
        """本地这个文件算不算「已经下好」。"""
        if not path.exists():
            return False
        size = path.stat().st_size
        if path.suffix.lower() in VID_EXTS:
            return size >= MIN_VID
        return size > 0

    def save_one(m: dict, path: Path) -> None:
        if _done(m, path):
            job["files"].append(str(path))
            return
        # 视频动辄几十 MB，40 秒的换址门槛太紧，会给到 5 分钟
        if (m.get("kind") or "") == "video":
            with vid_sem:
                pf.download_item(m, path, proxy=proxy, on_bytes=add_bytes,
                                 opener=get_opener(), deadline=300.0)
        else:
            pf.download_item(m, path, proxy=proxy, on_bytes=add_bytes,
                             opener=get_opener(), deadline=40.0)
        job["files"].append(str(path))

    def save_post(post: dict, nid: str, fallback_title: str) -> int:
        """落盘一篇的媒体（图集并发下载），返回写入的文件数。"""
        author = pf.safe_name(post.get("author") or "unknown", 40) or "unknown"
        dest = Path(root) / author
        media = post.get("items") or []
        stem = f"{pf.safe_name(post.get('title') or fallback_title, 50)}_{post.get('id') or nid}"
        jobs = []
        for idx, m in enumerate(media, 1):
            suffix = f"_{idx}" if len(media) > 1 else ""
            jobs.append((m, dest / f"{stem}{suffix}{m.get('ext') or ''}"))

        imgs = [(m, p) for m, p in jobs if (m.get("kind") or "") == "image"]
        others = [(m, p) for m, p in jobs if (m.get("kind") or "") != "image"]
        saved = 0
        for m, p in others:                     # 视频走串行，别自己抢自己的带宽
            save_one(m, p)
            saved += 1
        if len(imgs) > 1:
            # 图集都是小文件、耗时主要在往返，4 路并发即可（浏览器同域也是 6 路）
            with ThreadPoolExecutor(max_workers=min(4, len(imgs))) as ex:
                list(ex.map(lambda mp: save_one(mp[0], mp[1]), imgs))
            saved += len(imgs)
        else:
            for m, p in imgs:
                save_one(m, p)
                saved += 1
        return saved

    def worker() -> None:
        if platform == "xhs":
            entries = [{"id": it.get("id") or "",
                        "xsec_token": it.get("xsec_token") or "",
                        "title": it.get("title") or ""} for it in items]

            def on_result(e, post, err) -> None:
                title = pf.safe_name(e.get("title") or "", 50) or "untitled"
                try:
                    if not post:
                        raise dy.DouyinError(err or "解析失败")
                    save_post(post, e["id"], title)
                except Exception as exc:  # noqa: BLE001
                    job["errors"].append(f"{title}：{str(exc)[:90]}")
                finally:
                    job["done"] += 1
                    job["ts"] = time.time()

            try:
                stat = pf.xhs_stream_notes(entries, cookie=cookie, on_result=on_result)
                if stat.get("aborted"):
                    job["errors"].append(stat["aborted"])
            except Exception as exc:  # noqa: BLE001
                job["errors"].append(f"批量解析中断：{str(exc)[:90]}")
            job["status"] = "done"
            job["ended"] = time.time()
            return

        # X：先扫一遍作者目录，本地已有的作品直接跳过（省掉每条的网络解析）
        have_ids: set[str] = set()
        if platform == "x" and author:
            adir = Path(root) / (pf.safe_name(author, 40) or "unknown")
            if adir.is_dir():
                for f in adir.iterdir():
                    if not f.is_file():
                        continue
                    if f.suffix.lower() in VID_EXTS and f.stat().st_size < MIN_VID:
                        continue          # 坏掉的半截视频不算下过
                    got = raw_id_of(f.name)
                    if got:
                        have_ids.add(got)

        cnt_lock = threading.Lock()

        def do_item(it: dict) -> None:
            title = pf.safe_name(it.get("title") or "", 50) or "untitled"
            nid = it.get("id") or ""
            try:
                if nid and nid in have_ids:      # 本地已经有了，跳过不重复下
                    with cnt_lock:
                        job["skipped"] += 1
                    return
                post = None
                if platform == "x":
                    # 主页时间线里已经带着媒体直链，直接用，别再去求 embed 接口
                    media: list[dict] = []
                    for u in (it.get("images") or []):
                        media.append({"kind": "image", "url": u,
                                      "fallbacks": [u.split("?")[0]], "ext": ".jpg"})
                    if it.get("video"):
                        # 备用地址只留 mp4，m3u8 是播放列表不能当文件存
                        alts = [v for v in (it.get("variants") or [])
                                if ".m3u8" not in v and "/pl/" not in v]
                        media.append({"kind": "video", "url": it["video"],
                                      "fallbacks": [v for v in alts if v != it["video"]],
                                      "ext": ".mp4"})
                    if not media and it.get("cover"):
                        # 兜底：极个别帖子没有 images 字段，用封面图至少下到一张（同样取原图）
                        cover = it["cover"]
                        media.append({"kind": "image", "url": xc._orig_url(cover),
                                      "fallbacks": [cover], "ext": ".jpg"})
                    if media:
                        post = {"id": nid, "title": title,
                                "author": it.get("screen_name") or author or "x_user",
                                "items": media}
                if post is None:
                    url = it.get("url") or f"https://x.com/i/status/{nid}"
                    post = _run_with_timeout(
                        lambda u=url: pf.resolve(platform, u, cookie=cookie, proxy=proxy), 120)
                if not (post.get("items") or []):
                    raise dy.DouyinError("这条里没有可下载的图片或视频")
                save_post(post, nid, title)
            except Exception as exc:  # noqa: BLE001
                with cnt_lock:
                    job["errors"].append(f"{title}：{str(exc)[:90]}")
            finally:
                with cnt_lock:
                    job["done"] += 1
                    job["ts"] = time.time()

        if platform == "x":
            # X 全是 CDN 直链下载，不碰时间线接口，所以并发不影响风控
            with ThreadPoolExecutor(max_workers=max(1, min(8, workers))) as ex:
                list(ex.map(do_item, items))
        else:
            for it in items:
                do_item(it)
        job["status"] = "done"
        job["ended"] = time.time()

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "job": job["id"], "root": root, "total": len(items)}


def media_download(platform: str, posts: list[dict], root: str) -> dict:
    root = str(Path(_resolve_root(root)) / PLATFORM_DIRS.get(platform, platform))
    total = sum(len(p.get("items") or []) for p in posts)
    if not total:
        raise dy.DouyinError("没有可下载的内容")
    job: dict = {
        "id": uuid.uuid4().hex[:12], "total": total, "done": 0, "bytes": 0,
        "files": [], "errors": [], "status": "running", "root": root, "ts": time.time(),
    }
    MEDIA_JOBS[job["id"]] = job
    proxy = (load_settings().get("proxy") or "").strip()

    def bump(n: int) -> None:
        job["bytes"] += n

    def worker() -> None:
        for p in posts:
            author = pf.safe_name(p.get("author") or "", 40) or "unknown"
            title = pf.safe_name(p.get("title") or "", 50) or "untitled"
            pid = p.get("id") or ""
            dest = Path(root) / author
            items = p.get("items") or []
            for idx, item in enumerate(items, 1):
                suffix = f"_{idx}" if len(items) > 1 else ""
                name = f"{title}_{pid}{suffix}{item.get('ext') or ''}"
                path = dest / name
                try:
                    if path.exists() and path.stat().st_size > 0:
                        job["files"].append(str(path))     # 已下过，直接跳过
                        continue
                    pf.download_item(item, path, proxy=proxy, on_bytes=bump)
                    job["files"].append(str(path))
                except pf.PlatformError as exc:
                    job["errors"].append(f"{name}：{exc}")
                except Exception as exc:  # noqa: BLE001
                    job["errors"].append(f"{name}：{type(exc).__name__} {exc}")
                finally:
                    job["done"] += 1
        job["status"] = "done"
        job["ended"] = time.time()

    threading.Thread(target=worker, daemon=True).start()
    return {"ok": True, "job": job["id"], "root": root, "total": total}


# ---------------------------------------------------------------- 语音转文字

TRANSCRIPTION_JOBS: dict[str, dict] = {}
TRANSCRIPTION_LOCK = threading.Lock()
TRANSCRIPTION_ACTIVE = {"resolving", "downloading", "transcribing"}


XHS_LINK_RE = re.compile(r"https?://[^\s]*(?:xiaohongshu\.com|xhslink\.com)[^\s]*")


def _is_xhs_link(url: str) -> bool:
    return bool(XHS_LINK_RE.search(url or ""))


def _xhs_video_item(url: str) -> dict:
    """把小红书笔记链接解析成一条可下载的视频（图集没声音，直接说清楚）。"""
    post = pf.resolve_xhs(url, cookie=xhs_cookie(), proxy=_platform_proxy("xhs"))
    videos = [it for it in (post.get("items") or [])
              if it.get("kind") == "video" and it.get("url")]
    if not videos:
        raise pf.PlatformError("这条小红书笔记没有视频（只有图片），没有声音可以转写。")
    item = dict(videos[0])
    item["title"] = (post.get("title") or "").strip()
    return item


def _transcription_video_id(url: str, client: dy.Client) -> str:
    parsed = urlparse.urlsplit(url)
    if parsed.hostname in {"v.douyin.com", "v.iesdouyin.com"}:
        expanded = client.expand(url)
        if not dy.DOUYIN_URL_RE.match(expanded):
            raise dy.DouyinError("这个短链接没有跳转到抖音视频，请重新复制视频链接。")
        parsed = urlparse.urlsplit(expanded)

    match = re.search(r"/video/(\d{19})(?:/|$)", parsed.path)
    if match:
        return match[1]
    query = urlparse.parse_qs(parsed.query)
    for key in ("modal_id", "aweme_id", "item_id"):
        value = (query.get(key) or [""])[0]
        if dy.ID_RE.fullmatch(value):
            return value
    raise dy.DouyinError("没有找到视频，请粘贴抖音作品的分享链接。")


def _transcription_urls(media: dy.Media) -> list[str]:
    if media.kind != "video":
        return []
    video = media.raw.get("video") or {}
    if not video:
        return media.video_urls

    urls = []
    # DASH 档的画面和原始音轨分别下发。优先取当前视频的完整音轨，减少传输量。
    for track in video.get("bit_rate_audio") or []:
        sources = (track.get("audio_meta") or {}).get("url_list") or {}
        if isinstance(sources, dict):
            urls.extend(sources[key] for key in ("main_url", "backup_url", "fallback_url") if sources.get(key))
        elif isinstance(sources, list):
            urls.extend(sources)

    mp4_gears = [gear for gear in (video.get("bit_rate") or []) if gear.get("format") != "dash"]
    mp4_urls, _ = dy.choose_video({**video, "bit_rate": mp4_gears}, "480")
    urls.extend(mp4_urls)
    for key in ("play_addr_h264", "play_addr", "download_addr"):
        urls.extend((video.get(key) or {}).get("url_list") or [])
    return list(dict.fromkeys(url for url in urls if url))


def _resolve_transcription_media(client: dy.Client, video_id: str) -> tuple[str, list[str]]:
    try:
        media = dy.fetch_media(client, video_id, quality="480")
        return (media.desc or "").strip(), _transcription_urls(media)
    except dy.DouyinError:
        sec_uid = next((sec for sec, cache in list(WORKS_CACHE.items())
                        if any(item.get("id") == video_id for item in cache.get("items", []))), "")
        sec_uid = sec_uid or sec_from_video_page(video_id)
        if sec_uid:
            cursor = 0
            for _ in range(12):
                page = fetch_works(sec_uid, cursor, transcription_video_id=video_id)
                for item in page["items"]:
                    if item["id"] == video_id:
                        return _blog_title(item), item.get("transcription_urls", [])
                next_cursor = page["next_cursor"]
                if not page["has_more"] or not next_cursor or next_cursor == cursor:
                    break
                cursor = next_cursor
        raise


def _tlog(msg: str) -> None:
    """转写流水账：卡住的时候能看出卡在下载还是识别。"""
    try:
        logs_dir = BASE_DIR / "logs"
        if not logs_dir.exists():          # 同 platforms._xhs_log：别用 exist_ok=True
            logs_dir.mkdir(parents=True)
        with open(logs_dir / "transcribe.log", "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def _run_transcription(job: dict, url: str, model: str = "large-v3-turbo",
                       language: str = "auto", mode: str = "smart") -> None:
    def update(status: str, message: str, **result) -> None:
        with TRANSCRIPTION_LOCK:
            job.update(status=status, message=message, touched=time.time(), **result)

    def on_event(event: dict) -> None:
        """worker 推过来的阶段 / 逐句进度：只更新提示语和已识别文字。"""
        if event.get("type") == "phase":
            reset = {"partial": "", "pct": 0} if event.get("phase") == "fallback" else {}
            update("transcribing", event.get("message") or "正在识别语音…", **reset)
        elif event.get("type") == "progress":
            with TRANSCRIPTION_LOCK:
                if "delta" in event:
                    job["partial"] = (job.get("partial", "") + " " + event["delta"]).strip()
                else:
                    job["partial"] = event.get("text") or ""
                job["pct"] = event.get("pct") or 0
                job["touched"] = time.time()

    try:
        platform = "xhs" if _is_xhs_link(url) else "douyin"
        if platform == "xhs":
            update("resolving", "正在解析小红书笔记…")
            item = _xhs_video_item(url)
            title = item.get("title") or ""
        else:
            client = get_client()
            video_id = _transcription_video_id(url, client)
            title, urls = _resolve_transcription_media(client, video_id)
            if not urls:
                raise dy.DouyinError("这个作品没有可转写的视频，请换一条抖音视频链接。")

        update("downloading", "正在获取视频音轨…", title=title, platform=platform)
        with tempfile.TemporaryDirectory(prefix="dydl-transcribe-") as directory:
            video = Path(directory) / "media.mp4"
            started = time.monotonic()
            if platform == "xhs":
                pf.download_item(item, video, proxy=_platform_proxy("xhs"))
            else:
                client.download(urls, video, label="语音转写")
            _tlog(f"{job['id']} 下载 {time.monotonic() - started:.1f}s · {video.stat().st_size / 1048576:.1f}MB")
            update("transcribing", "正在等待本机识别…")
            _tlog(f"{job['id']} 开始识别 {platform} model={model} lang={language} mode={mode}")
            result = transcription.transcribe(video, model=model, language=language, mode=mode,
                                              on_event=on_event, request_id=job["id"])
        engine = result.get("model") or model
        _tlog(f"{job['id']} 识别完成 {result.get('duration')}s → {result.get('elapsed')}s · {engine}")
        update("transcribing", "正在整理标点和段落…", pct=99.9)
        article = _transcript_article(title, result)
        update("done", "转写完成", text=result.get("text", ""), srt=result.get("srt", ""),
               segments=result.get("segments") or [], duration=result.get("duration") or 0,
               elapsed=result.get("elapsed") or 0, pct=100, partial="", model=engine, url=url,
               article=article["markdown"], plain=article["plain"], header=article["header"])
    except (dy.DouyinError, pf.PlatformError, transcription.TranscriptionError) as exc:
        _tlog(f"{job.get('id')} 失败 {type(exc).__name__}: {exc}")
        update("error", str(exc))
    except Exception as exc:  # noqa: BLE001
        print(f"[语音转写] {type(exc).__name__}: {exc}", flush=True)
        update("error", "转写失败，请稍后重试。")


def start_transcription(text: str, model: str = "", language: str = "",
                        mode: str = "") -> dict:
    if not isinstance(text, str) or len(text) > 8000:
        raise dy.DouyinError("请粘贴一条抖音视频链接或分享文案。")
    links = list(dict.fromkeys(url for url in dy.URL_RE.findall(text)
                               if dy.DOUYIN_URL_RE.match(url) or _is_xhs_link(url)))
    if len(links) != 1:
        raise dy.DouyinError("请粘贴一条抖音或小红书的视频链接。")
    model = model if model in transcription.MODELS else "large-v3-turbo"
    language = language if language in transcription.LANGUAGES else "auto"
    mode = mode if mode in transcription.MODES else "smart"

    job_id = uuid.uuid4().hex
    job = {"id": job_id, "status": "resolving", "message": "正在解析视频…",
           "pct": 0, "partial": "", "model": model, "started": time.time()}
    worker = threading.Thread(target=_run_transcription,
                              args=(job, links[0], model, language, mode), daemon=True)
    with TRANSCRIPTION_LOCK:
        busy = [j for j in TRANSCRIPTION_JOBS.values()
                if j.get("status") in TRANSCRIPTION_ACTIVE]
        if busy:
            job["message"] = f"排队中，前面还有 {len(busy)} 条在转写…"
            job["queued"] = len(busy)
        TRANSCRIPTION_JOBS[job_id] = job
        try:
            worker.start()
        except RuntimeError:
            del TRANSCRIPTION_JOBS[job_id]
            raise
        for key, entry in list(TRANSCRIPTION_JOBS.items()):
            if len(TRANSCRIPTION_JOBS) <= 20:
                break
            if entry.get("status") not in TRANSCRIPTION_ACTIVE:
                del TRANSCRIPTION_JOBS[key]
    return {"id": job_id}


def transcription_status(job_id: str) -> dict:
    with TRANSCRIPTION_LOCK:
        job = TRANSCRIPTION_JOBS.get(job_id)
        return dict(job) if job else {"status": "error", "message": "这条转写记录已失效，请重新粘贴链接。"}


# 「存到 Typora」：把一次转写结果写成 md，放到 Typora 的 douyin 笔记目录。
# 文件名用视频标题（没有标题时用转写首句），重名自动加序号。
TYPORA_DOUYIN_DIR = Path.home() / "Desktop" / "others" / "Typora" / "douyin"


def save_transcription_md(payload: dict) -> dict:
    text = str(payload.get("text") or "").strip()
    if not text:
        return {"ok": False, "error": "没有可保存的转写文字。"}
    with TRANSCRIPTION_LOCK:
        job = TRANSCRIPTION_JOBS.get(str(payload.get("jobId") or "")) or {}
    title = str(payload.get("title") or job.get("title") or "").strip()
    if job.get("article") and text == job.get("plain") and title == job.get("title"):
        markdown = job["article"]
    elif isinstance(payload.get("markdown"), str) and payload["markdown"].strip():
        markdown = payload["markdown"].rstrip() + "\n"
    elif job.get("article"):
        markdown = transcript_article.header(title, text) + "\n\n" + text + "\n"
    else:
        markdown = transcript_article.format_article(title, text)["markdown"]
    info = []
    for key, label, unit in (("duration", "音视频", " 秒"), ("elapsed", "识别用时", " 秒"),
                             ("model", "模型", ""), ("platform", "平台", ""), ("url", "链接", "")):
        value = job.get(key) or payload.get(key)
        if value:
            info.append(f"- {label}：{value}{unit}")
    if info:
        markdown += "\n## 转写信息\n\n" + "\n".join(info) + "\n"
    try:
        target = _blog_new_md(TYPORA_DOUYIN_DIR, title or markdown.splitlines()[0][2:], markdown)
        return {"ok": True, "path": str(target), "name": target.name}
    except OSError as exc:
        return {"ok": False, "error": f"写入失败：{exc}"}


# ---------------------------------------------------------------- HTTP

class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    # ---------- 工具 ----------

    def _send(self, code: int, ctype: str, body: bytes, extra: dict | None = None):
        try:
            self._send_raw(code, ctype, body, extra)
        except (ConnectionAbortedError, ConnectionResetError, BrokenPipeError):
            pass          # 浏览器提前关了页面，不算错误

    def _send_raw(self, code: int, ctype: str, body: bytes, extra: dict | None = None):
        extra = dict(extra or {})
        # 文本类响应压一下：/api/library 那个 15 MB 的 JSON 能压到 2 MB（14%），
        # 浏览器自己会解压。图片/视频本身就是压缩格式，压了反而更大，跳过。
        texty = ctype.startswith("text/") or "json" in ctype or "javascript" in ctype
        if (texty and len(body) >= 4096 and "Content-Encoding" not in extra
                and "gzip" in (self.headers.get("Accept-Encoding") or "")):
            body = gzip.compress(body, 5)
            extra["Content-Encoding"] = "gzip"
            extra.setdefault("Vary", "Accept-Encoding")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200):
        try:
            raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        except UnicodeEncodeError:
            # Windows 文件名是 UTF-16，截断的 emoji 会留下孤立代理码位，
            # JSON 编不成 UTF-8，整个接口会 500。退回 \uXXXX 转义保证前端能解析。
            raw = json.dumps(obj, ensure_ascii=True).encode("utf-8")
        self._send(code, "application/json; charset=utf-8", raw)

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            return {}

    def _query(self) -> dict:
        return {k: v[0] for k, v in urlparse.parse_qs(
            urlparse.urlparse(self.path).query).items()}

    # ---------- 路由 ----------

    def do_GET(self):
        q = urlparse.urlparse(self.path)
        try:
            if q.path == "/":
                html = (Path(__file__).parent / "web" / "index.html").read_bytes()
                # 禁止缓存，保证每次更新后刷新就能看到新版界面
                self._send(200, "text/html; charset=utf-8", html,
                           {"Cache-Control": "no-store, no-cache, must-revalidate"})
            elif q.path == "/api/ping":
                # 只用来认领端口：启动器据此判断「已经开着一个实例了吗」
                self._json({"app": APP_TAG, "root": str(BASE_DIR),
                            "port": PORT, "pid": os.getpid(),
                            "started_at": _BOOT_TS})
            elif q.path == "/api/transcription":
                self._json(transcription_status(self._query().get("id", "")))
            elif q.path == "/api/drives":
                self._json({"drives": list_drives()})
            elif q.path == "/api/works":
                qq = self._query()
                self._json(fetch_works(qq.get("sec_uid", ""), int(qq.get("cursor", 0) or 0)))
            elif q.path == "/api/batch_status":
                self._json(batch_status(self._query().get("id", "")))
            elif q.path == "/api/batch_works":
                qq = self._query()
                self._json(batch_works(qq.get("id", ""), qq.get("sec", ""),
                                       int(qq.get("since", 0) or 0)))
            elif q.path == "/api/batch_state":
                self._json(batch_last())
            elif q.path == "/api/dy_exit":
                self._json(dy_exit_state())
            elif q.path == "/api/nodes_health":
                self._json(node_health_view())
            elif q.path == "/api/works_all":
                qq = self._query()
                try:
                    _lim = int(qq.get("limit") or 0)
                except ValueError:
                    _lim = 0
                self._json(works_all(qq.get("sec_uid", ""), force=qq.get("force") == "1",
                                     limit=max(0, _lim)))
            elif q.path == "/api/loadall_status":
                qq = self._query()
                job = LOADJOBS.get(qq.get("sec_uid", ""))
                self._json(job if job else {"status": "idle", "count": 0})
            elif q.path == "/api/cookie":
                self._json(cookie_status())
            elif q.path == "/api/authors":
                # 附带作品缓存信息：前端历史作者可显示「已加载过 N 个」
                authors = []
                for a in load_authors():
                    c = WORKS_CACHE.get(a.get("sec_uid", ""))
                    if c:
                        a["cached_count"] = len(c["items"])
                        a["cached_ts"] = c["ts"]
                    authors.append(a)
                self._json({"authors": authors})
            elif q.path == "/api/settings":
                st = load_settings()
                st["video_quality"] = _video_quality()
                st["video_qualities"] = VIDEO_QUALITIES
                st["live_quality"] = _live_preferred_quality()
                st["live_quality_options"] = {k: _live_quality_label(k) for k in _LIVE_QUALITY_ORDER}
                st["live_segment_seconds"] = _live_segment_seconds()
                st["live_segment_count"] = _live_segment_count()
                st["live_format"] = _live_output_format()
                st["live_format_options"] = {k: _LIVE_FORMAT_LABELS[k] for k in ("mp4", "flv", "ts")}
                st["live_double_screen"] = _live_double_screen()
                self._json(st)
            elif q.path == "/api/scanned":
                self._json({"ids": scanned_ids(self._query().get("root", ""))})
            elif q.path == "/api/scanned_all":
                # 扫描所有磁盘上的下载子目录，汇总已下载作品 ID
                sub = (self._query().get("subdir") or "douyin").strip().strip("/\\")
                # 同时扫描旧工具常用目录名，跨盘识别历史下载
                subs = {sub, "douyin", "主页作品"}
                ids: set[str] = set()
                for d in list_drives():
                    root = d["root"].rstrip("/")
                    for s in subs:
                        ids.update(scanned_ids(root + "/" + s))
                self._json({"ids": sorted(ids)})
            elif q.path == "/api/qrweb/frame":
                try:
                    since = float(self._query().get("at") or 0)
                except ValueError:
                    since = 0.0
                frame, frame_at = qr_browser_frame(since)
                if frame:
                    self._send(200, "image/jpeg", frame,
                               {"Cache-Control": "no-store", "X-Keepr-Frame": str(frame_at)})
                else:
                    self._send(204, "image/jpeg", b"", {"Cache-Control": "no-store"})
            elif q.path == "/api/qrstatus":
                self._json(qr_status())
            elif q.path == "/api/qrcancel":
                result = cancel_qr_login()
                if self._query().get("redirect") == "1":
                    self._send(303, "text/plain; charset=utf-8", b"", {"Location": "/"})
                else:
                    self._json(result)
            elif q.path == "/api/job":
                job = JOBS.get(self._query().get("id", ""))
                self._json(job.snapshot() if job else {"error": "no job"})
            elif q.path == "/api/jobs":
                self._json(jobs_list())
            elif q.path == "/api/job_work_media":
                qq = self._query()
                self._json(job_work_media(qq.get("id", ""), qq.get("work", "")))
            elif q.path == "/api/library":
                qq = self._query()
                raw, gz = library_payload(qq.get("root", ""), force=qq.get("force") == "1")
                if "gzip" in (self.headers.get("Accept-Encoding") or ""):
                    self._send(200, "application/json; charset=utf-8", gz,
                               {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"})
                else:
                    self._send(200, "application/json; charset=utf-8", raw)
            elif q.path == "/api/live_library":
                qq = self._query()
                root = (qq.get("root") or load_settings().get("live_root") or "").strip()
                self._json(scan_live_library(root))
            elif q.path == "/api/live_transcode":
                self._json(transcode_status())
            elif q.path == "/api/live_thumb":
                p = (self._query().get("path") or "").strip()
                bases = [(load_settings().get("live_root") or "").strip(),
                         _LIVE_ROOT_HINT.get("root") or ""]
                ok = False
                if p:
                    try:
                        target = Path(p).resolve()
                        for b in bases:
                            if b:
                                br = Path(b).resolve()
                                if br.is_dir() and _under(target, br):
                                    ok = True
                                    break
                    except OSError:
                        ok = False
                if not ok:
                    self.send_error(403, "path not allowed")
                else:
                    data = make_live_thumb(str(target))
                    if not data:
                        self.send_error(404, "no frame")
                    else:
                        self._send(200, "image/jpeg", data,
                                   {"Cache-Control": "public, max-age=604800"})
            elif q.path == "/api/lib_updates":
                self._json(lib_updates_status(self._query().get("id", "")))
            elif q.path == "/api/lib_pins":
                self._json({"pins": pins_view()})
            elif q.path == "/api/report_conf":
                self._json(report_state())
            elif q.path == "/api/report_preview":
                # 只算不传：让界面先告诉用户「要上报多少」，别一按就发出去
                qq = self._query()
                names = [n for n in (qq.get("names") or "").split("|") if n]
                self._json(report_manifest((qq.get("root") or "").strip(), names or None))
            elif q.path == "/api/lib_pins_verify":
                # 复核置顶：主页还有作品的撤掉；scan=1 时顺便把「本地有作品、线上 0 个」
                # 却还没置顶的补回来（之前昵称误判被撤的那批，一次恢复）
                qq = self._query()
                self._json(verify_pins(drop_alive=qq.get("keep") != "1",
                                       scan_missing=qq.get("scan") == "1"))
            elif q.path == "/api/lib_updates_cache":
                self._json(lib_updates_cache_view((self._query().get("root") or "").strip()))
            elif q.path == "/api/live_stream":
                # MJPEG 实时流（mulitpart/x-mixed-replace）：浏览器 <img> 直接显示成动态画面
                qq = self._query()
                rid = qq.get("id", "")
                try:
                    fps = int(qq.get("fps") or 20)
                    width = int(qq.get("w") or 360)
                except (TypeError, ValueError):
                    fps, width = 20, 360
                gen = live_stream(rid, fps, width)
                if gen is None:
                    self._json({"error": "找不到这个录制任务"}, code=404)
                    return
                self.close_connection = True
                self.send_response(200)
                self.send_header("Content-Type", "multipart/x-mixed-replace; boundary=frame")
                self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
                self.end_headers()
                try:
                    for jpg in gen:
                        self.wfile.write(b"--frame\r\nContent-Type: image/jpeg\r\nContent-Length: %d\r\n\r\n" % len(jpg))
                        self.wfile.write(jpg)
                        self.wfile.write(b"\r\n")
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                    pass
                finally:
                    try:
                        gen.close()
                    except Exception:  # noqa: BLE001
                        pass
            elif q.path == "/api/live_preview":
                rid = self._query().get("id", "")
                try:
                    jpg = live_preview(rid, fast=self._query().get("fast") == "1")
                except Exception as exc:  # noqa: BLE001
                    self._json({"error": str(exc)[:80]}, code=503)
                    return
                if not jpg:
                    self._send(204, "image/jpeg", b"")
                    return
                self._send(200, "image/jpeg", jpg)
            elif q.path == "/api/room_frame":
                rid = self._query().get("id", "")
                try:
                    jpg = room_frame(rid)
                except Exception as exc:  # noqa: BLE001
                    self._json({"error": str(exc)[:80]}, code=503)
                    return
                if not jpg:
                    self._send(204, "image/jpeg", b"")
                    return
                self._send(200, "image/jpeg", jpg, {"Cache-Control": "no-store"})
            elif q.path == "/api/room_play":
                self._stream_room(self._query().get("id", ""))
                return
            elif q.path == "/api/live_list":
                items = [r.snapshot() for r in LIVES.values()]
                if _cookie:
                    seen = {str(x.get("id") or "") for x in items}
                    with LIVE_HISTORY_LOCK:
                        items.extend(dict(v) for k, v in LIVE_HISTORY.items() if k not in seen)
                self._json({"items": items, "logged_in": bool(_cookie)})
            elif q.path == "/api/live_job":
                rec = LIVES.get(self._query().get("id", ""))
                self._json(rec.snapshot() if rec else {"error": "no job"})
            elif q.path == "/api/live_batch":
                job = LIVE_JOBS.get(self._query().get("id", ""))
                self._json(job or {"error": "no job"})
            elif q.path == "/api/follow_live":
                self._json(follow_live(force=self._query().get("force") == "1",
                                         quick=self._query().get("quick") == "1"))
            elif q.path == "/api/live_monitors":
                self._json(live_monitor_view())
            elif q.path == "/api/dy_follow_feed":
                qq = self._query()
                self._json(dy_follow_feed(int(qq.get("authors", 12) or 12),
                                          int(qq.get("each", 3) or 3)))
            elif q.path == "/api/dy_guess":
                pages = int(self._query().get("pages", 2) or 2)
                proxy = (load_settings().get("proxy") or "").strip()
                self._json(_run_with_timeout(
                    lambda: pf.dy_guess(cookie=_dy_cookie_now(), pages=pages, proxy=proxy), 180))
            elif q.path == "/api/xhs_explore":
                ck = xhs_cookie()
                if not ck:
                    raise dy.DouyinError("小红书还没登录：点「扫码登录」扫一下再来")
                pages = int(self._query().get("pages", 2) or 2)
                self._json(_run_with_timeout(lambda: pf.xhs_explore(ck, pages=pages), 180))
            elif q.path == "/api/keepalive":
                self._json(keepalive_state())
            elif q.path == "/api/accounts":
                self._json(accounts_state())
            elif q.path == "/api/following":
                qq = self._query()
                self._json(following_users(qq.get("platform", "douyin"),
                                           int(qq.get("offset", 0) or 0),
                                           int(qq.get("count", 50) or 50),
                                           force=qq.get("force") == "1"))
            elif q.path == "/api/following_all":
                # 「关注人」整页数据：全量 + 30 分钟自动刷新（有缓存就秒回，后台重扫）
                self._json(following_all(force=self._query().get("force") == "1"))
            elif q.path == "/api/douyin_profile":
                self._json(douyin_profile_card(self._query().get("sec_uid", "")))
            elif q.path == "/api/subs":
                self._json(subs_view())
            elif q.path == "/api/radar":
                self._json(radar_view())
            elif q.path == "/api/blog":
                self._json(blog_view())
            elif q.path == "/api/blog_candidates":
                query = self._query()
                self._json(blog_candidates(query.get("uid", ""), int(query.get("cursor") or 0)))
            elif q.path == "/api/radar_files":
                self._json(radar_files(self._query().get("sec", "")))
            elif q.path == "/api/radar_recent":
                try:
                    n = int(self._query().get("limit") or 6)
                except ValueError:
                    n = 6
                self._json(radar_recent(max(1, min(n, 20))))
            elif q.path == "/api/favs":
                qq = self._query()
                self._json(favs_page(int(qq.get("cursor", 0) or 0),
                                     int(qq.get("count", 20) or 20),
                                     (qq.get("collect_id") or "").strip()))
            elif q.path == "/api/collects":
                self._json(collects_list())
            elif q.path == "/api/mixes":
                self._json(mix_list_of(self._query().get("sec_uid", "")))
            elif q.path == "/api/mix_works":
                qq = self._query()
                self._json(mix_works(qq.get("mix_id", ""), int(qq.get("cursor", 0) or 0)))
            elif q.path == "/api/me":
                self._json(me_info())
            elif q.path == "/api/proxy_status":
                st = pxc.CORE.status()
                try:
                    st["selected"] = pxc.CORE.nodes().get("selected", "") if st["running"] else ""
                except Exception:  # noqa: BLE001
                    st["selected"] = ""
                self._json(st)
            elif q.path == "/api/proxy_nodes":
                self._json(pxc.CORE.nodes())
            elif q.path == "/api/x_me":
                if not xc.has_login():
                    self._json({"logged_in": False})
                else:
                    try:
                        u = xc.me()
                        # 老 Cookie 没存过资料 → 后台补抓一次（不拖慢这次请求）
                        if not u.get("screen_name"):
                            _kick_self_profile()
                        self._json({"logged_in": True, **u})
                    except Exception as exc:  # noqa: BLE001
                        self._json({"logged_in": False, "msg": str(exc)[:80]})
            elif q.path == "/api/x_login_state":
                self._json(dict(xc.LOGIN_STATE))
            elif q.path == "/api/x_all_poll":
                qq = self._query()
                job = _X_ALL.get(qq.get("id", ""))
                if not job:
                    self._json({"error": "任务不存在或已过期"}, code=404)
                else:
                    off = max(0, int(qq.get("offset", 0) or 0))
                    items = job["items"]
                    self._json({"status": job["status"], "n": len(items),
                                "items": items[off:], "offset": len(items),
                                "err": job["err"], "cached": job.get("cached", False),
                                "complete": job.get("complete", False),
                                "reason": job.get("reason", "")})
            elif q.path == "/api/x_following":
                qq = self._query()
                self._json(xc.following(int(qq.get("count", 50) or 50), qq.get("cursor", "")))
            elif q.path == "/api/x_user_latest":
                qq = self._query()
                self._json(x_latest(qq.get("screen_name", ""),
                                    int(qq.get("count", 20) or 20),
                                    refresh=qq.get("refresh") == "1"))
            elif q.path == "/api/proxy_check":
                self._json(x_check())
            elif q.path == "/api/xhs_login_state":
                self._json(XHS_LOGIN)
            elif q.path == "/api/xhs_root":
                self._json(xhs_paths())
            elif q.path == "/api/xhs_subs":
                self._json(xhs_subs_view())
            elif q.path == "/api/xhs_radar":
                self._json(xhs_radar_view())
            elif q.path == "/api/xhs_stats":
                # 小红书详情缓存命中率：重复解析同一篇笔记时能省掉一次 HTTP / 浏览器冷启动
                self._json({"cache": pf.xhs_cache_stats(),
                            "logged_in": XHS_COOKIE_FILE.is_file()})
            elif q.path == "/api/media_job":
                self._json(MEDIA_JOBS.get(self._query().get("id", "")) or {"error": "no job"})
            elif q.path == "/api/platform_info":
                st = load_settings()
                self._json({
                    "proxy": (st.get("proxy") or "").strip(),
                    "xhs_cookie": len(xhs_cookie()),
                })
            elif q.path == "/file":
                self._serve_file(self._query().get("path", ""))
            elif q.path == "/proxy":
                qq = self._query()
                try:
                    w = int(qq.get("w") or THUMB_W)
                except (TypeError, ValueError):
                    w = THUMB_W
                self._proxy(qq.get("url", ""), w)
            else:
                self.send_error(404)
        except BrokenPipeError:
            pass
        except (dy.DouyinError, pf.PlatformError) as exc:
            # 这是「可以直接给用户看」的错误（未登录、链接不对等），用 400 而不是 500
            self._json({"error": str(exc)}, code=400)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": str(exc)}, code=500)

    def do_POST(self):
        path = urlparse.urlparse(self.path).path
        body = self._body()
        try:
            if path == "/api/transcription":
                if self.headers.get_content_type() != "application/json":
                    self._json({"error": "需要 JSON 请求。"}, code=415)
                else:
                    self._json(start_transcription(
                        body.get("text") if isinstance(body, dict) else None,
                        body.get("model") if isinstance(body, dict) else "",
                        body.get("language") if isinstance(body, dict) else "",
                        body.get("mode") if isinstance(body, dict) else "",
                    ), code=202)
            elif path == "/api/transcription/save_md":
                self._json(save_transcription_md(body if isinstance(body, dict) else {}))
            elif path == "/api/proxy_best":
                self._json(best_node_for_x())
            elif path == "/api/proxy_restart":
                out = pxc.CORE.restart()
                ok = _probe_x()
                if not ok:                     # 重启后原节点还是不通，就换一个验证过的
                    try:
                        pick = best_node_for_x()
                        out["selected"] = pick.get("name") or out.get("selected")
                        ok = bool(pick.get("verified"))
                    except Exception as exc:  # noqa: BLE001
                        out["err"] = str(exc)[:100]
                out["ok"] = ok
                self._json(out)
            elif path == "/api/x_login":
                self._json(xc.start_login())
            elif path == "/api/x_all_stop":
                jid = (body.get("id") or "").strip()
                job = _X_ALL.get(jid) or {}
                if job:
                    job["cancel"] = True
                self._json({"ok": True, "id": jid})
            elif path == "/api/x_all_start":
                self._json(x_all_start((body.get("name") or "").strip()))
            elif path == "/api/x_warm":
                names = body.get("names") or []
                if isinstance(names, str):
                    names = [x for x in names.split(",") if x]
                threading.Thread(target=x_warm, args=(names,), daemon=True).start()
                self._json({"ok": True, "queued": names[:3]})
            elif path == "/api/x_logout":
                for f in (xc.COOKIE_FILE, xc.USER_FILE):
                    try:
                        f.unlink()
                    except OSError:
                        pass
                xc._USER.clear()
                xc.LOGIN_STATE.update(status="idle", msg="", ts=time.time())
                self._json({"ok": True})
            elif path == "/api/proxy_import":
                self._json(pxc.CORE.import_from_flclash())
            elif path == "/api/proxy_sub":
                self._json(pxc.CORE.apply_sub(body.get("url") or ""))
            elif path == "/api/proxy_refresh":
                pxc.CORE.sub_url = (body.get("url") or pxc.CORE.sub_url)
                self._json(pxc.CORE.refresh_sub())
            elif path == "/api/proxy_select":
                self._json(pxc.CORE.select(body.get("name") or ""))
            elif path == "/api/proxy_delay":
                self._json(pxc.CORE.delay(body.get("name") or ""))
            elif path == "/api/proxy_stop":
                pxc.CORE.stop()
                self._json({"ok": True})
            elif path == "/api/identify":
                self._json(identify_author(body.get("input", "")))
            elif path == "/api/batch_identify":
                self._json(start_batch_identify(body.get("text") or ""))
            elif path == "/api/batch_stop":
                self._json(batch_stop((body.get("id") or "").strip()))
            elif path == "/api/batch_retry":
                self._json(retry_batch_failed((body.get("id") or "").strip()))
            elif path == "/api/x_nodes_check":
                # X 专用体检：逐个节点验 x.com（不看抖音），结果记进 x_ok
                self._json(node_check_all(verify_douyin=False, verify_x=True))
            elif path == "/api/x_node_auto":
                # 挑一个能开 x.com 的节点并切过去
                self._json(best_x_node(auto_select=bool(body.get("select", True))))
            elif path == "/api/nodes_check":
                # 节点体检：并发测线路 + 逐个验抖音首页。27 个约 10~20 秒。
                self._json(node_check_all(verify_douyin=bool(body.get("verify", True))))
            elif path == "/api/dy_exit":
                # 三个动作，一个接口：
                #   {on:true/false}        切节点 / 切回直连（老行为）
                #   {next:true}            立刻换下一个没试过的节点（手动催一轮）
                #   {node:"日本-优化2"}      直接指定某个节点
                #   {reset:true}           清空「试过哪些出口」，轮换从头来
                if body.get("reset"):
                    dy_exit_reset()
                if body.get("next"):
                    ok = _rotate_dy_node("手动换下一个节点")
                    out = dy_exit_state()
                    out["ok"] = ok
                    if not ok:
                        out["note"] = "没有更多没试过的节点了，点「重置轮换」可以从头再来"
                    self._json(out)
                    return
                node = str(body.get("node") or "").strip()
                if node:
                    try:
                        pxc.CORE.select(node)
                        _dy_exit_apply(_dy_node_url(), node)
                        DY_EXIT.update(on=True, node=node, until=time.time() + DY_EXIT_TTL,
                                       fails=0, locked=True,
                                       note=f"手动指定节点「{node}」")
                        DY_EXIT["switches"] += 1
                        (DY_EXIT.setdefault("tried", [])).append(node)
                        out = dy_exit_state()
                        out["ok"] = True
                    except Exception as exc:  # noqa: BLE001
                        out = dy_exit_state()
                        out["ok"] = False
                        out["note"] = f"切到「{node}」失败：{str(exc)[:60]}"
                    self._json(out)
                    return
                want_node = bool(body.get("on"))
                # lock 不传时按「手动选的就锁定」处理：否则刚切到节点，15 分钟 TTL
                # 一到又被悄悄拉回直连，用户会以为按钮没生效。
                lock = body.get("lock")
                lock = True if lock is None else bool(lock)
                note = ("手动切到节点（已锁定，不自动回直连）" if want_node and lock
                        else "手动切到节点" if want_node else "手动切回直连")
                ok = _set_dy_exit(want_node, note=note, lock=lock)
                out = dy_exit_state()
                out["ok"] = ok
                if ok and want_node:
                    # 以前这里是**同步**打一枪抖音验证节点通不通 —— 节点不通时要等
                    # 十几到二十秒，按钮一直显示「切换中…」，看着像卡死。
                    # 改成后台跑，接口立刻返回；结果写进 note，前端轮询就能看到。
                    def _probe_later() -> None:
                        try:
                            probe = probe_dy_exit()
                            if probe.get("ok"):
                                DY_EXIT["note"] = (f"节点「{DY_EXIT['node']}」已切好，"
                                                   f"{probe.get('msg') or '可用'}")
                            else:
                                DY_EXIT["note"] = (f"节点「{DY_EXIT['node']}」连不上抖音 —— "
                                                   f"{probe.get('msg')}")
                        except Exception:  # noqa: BLE001
                            pass
                    threading.Thread(target=_probe_later, daemon=True).start()
                    out["probing"] = True
                self._json(out)
            elif path == "/api/lib_avatar_fetch":
                names = body.get("names") or []
                dirs = body.get("dirs") or {}
                fixed = resolve_missing_sec(names, dirs) if dirs else {"secs": {}}
                out = fill_lib_avatars(names, dirs=dirs)
                out["secs"] = fixed.get("secs") or {}
                self._json(out)
            elif path == "/api/lib_updates":
                self._json(start_lib_updates(body.get("authors") or []))
            elif path == "/api/lib_updates_cache":
                self._json(drop_lib_updates(body.get("ids") or []))
            elif path == "/api/lib_updates_stop":
                self._json(lib_updates_stop((body.get("id") or "").strip()))
            elif path == "/api/follow_download":
                try:
                    limit = int(body.get("limit") or 20)
                except (TypeError, ValueError):
                    limit = 20
                job = start_follow_download(
                    body.get("users") or [], (body.get("root") or "").strip(), limit,
                    bool(body.get("want_video")), bool(body.get("want_image")),
                    bool(body.get("skip")), with_cover=bool(body.get("with_cover")),
                    with_music=bool(body.get("with_music")))
                self._json({"job_id": job.id, "preparing": True})
            elif path == "/api/batch_download":
                root = (body.get("root") or "").strip()
                if not root:
                    raise dy.DouyinError("请先选择下载目录")
                _src = str(body.get("source") or "").strip()
                if not _src:
                    _src = "follow" if body.get("auto") else "manual"
                job = start_batch_download(body.get("tasks") or [], root,
                                           auto=bool(body.get("auto")),
                                           with_cover=bool(body.get("with_cover")),
                                           with_music=bool(body.get("with_music")),
                                           source=_src)
                self._json({"job_id": job.id, "total": job.total,
                            "dropped": getattr(job, "dropped", 0)})
            elif path == "/api/following_edit":
                # 关注人的本地状态：备注 / 提交任务时间（只存本机，刷新不丢）
                self._json(following_edit(
                    str(body.get("uid") or ""),
                    body.get("remark") if "remark" in body else None,
                    bool(body.get("submitted")),
                    bool(body.get("clear_submit")),
                ))
            elif path == "/api/cookie":
                self._json(set_cookie(body.get("cookie", "")))
            elif path == "/api/lib_pins":
                self._json({"pins": pin_set(str(body.get("name") or ""), bool(body.get("off")))})
            elif path == "/api/report":
                # 把本地图库「已下载」清单推给服务器（服务器据此跳过重复下载 / 决定传不传夸克）
                u = str(body.get("url") or "").strip()
                if u and body.get("save_url"):
                    u = save_report_url(u)
                self._json(report_to_server(str(body.get("root") or ""),
                                            body.get("names") or None,
                                            u or "", int(body.get("timeout") or 120)))
            elif path == "/api/report_conf":
                # 只改服务器地址，不上报
                save_report_url(str(body.get("url") or ""))
                self._json(report_state())
            elif path == "/api/lib_fill":
                self._json(lib_fill_author(
                    str(body.get("name") or ""), str(body.get("sec") or ""),
                    str(body.get("dir") or ""), str(body.get("root") or ""),
                    int(body.get("limit") or 3000)))
            elif path == "/api/qrstart":
                self._json(start_qr_login(bool(body.get("prewarm")), bool(body.get("refresh"))))
            elif path == "/api/qrweb/input":
                self._json(qr_browser_input(body))
            elif path == "/api/qrcancel":
                self._json(cancel_qr_login())
            elif path == "/api/loadall":
                sec_uid = (body.get("sec_uid") or "").strip()
                if not sec_uid:
                    raise dy.DouyinError("缺少作者信息")
                c = WORKS_CACHE.get(sec_uid)
                if c and c.get("v", 1) >= 2 and time.time() - c["ts"] < WORKS_TTL and not body.get("force"):
                    self._json({"instant": True})
                else:
                    job = start_loadall(sec_uid, force=bool(body.get("force")))
                    self._json({"instant": False, "status": job.get("status"), "count": job.get("count", 0)})
            elif path == "/api/delauthor":
                del_author(body.get("sec_uid", ""))
                self._json({"ok": True})
            elif path == "/api/prefetch":
                urls = [u for u in (body.get("urls") or []) if u][:200]
                self._json({"queued": prefetch_images(urls)})
            elif path == "/api/save_settings":
                save_settings(body.get("drive", "C:/"), body.get("subdir", "douyin"))
                self._json({"ok": True})
            elif path == "/api/live_root":
                # 单独改「直播保存位置」，不用等下次开始录制才记住。
                root = _resolve_root((body.get("path") or "").strip())
                try:
                    Path(root).mkdir(parents=True, exist_ok=True)
                except OSError as exc:
                    raise dy.DouyinError(f"建不了这个目录：{exc}") from exc
                if not Path(root).is_dir():
                    raise dy.DouyinError(f"这个位置不是文件夹：{root}")
                save_live_root(root)
                self._json({"ok": True, "root": root})
            elif path == "/api/live_quality":
                self._json(set_live_quality(str(body.get("quality") or "")))
            elif path == "/api/live_segment_settings":
                self._json(set_live_segment_settings(body.get("seconds"), body.get("count")))
            elif path == "/api/live_format":
                self._json(set_live_format(str(body.get("format") or "")))
            elif path == "/api/proxy":
                self._json(set_proxy(body.get("proxy", "")))
            elif path == "/api/proxy_scan":
                self._json(scan_proxies())
            elif path == "/api/diag":
                self._json(diagnose((body.get("root") or "").strip()))
            elif path == "/api/rename_old":
                root = (body.get("root") or "").strip()
                author = (body.get("author") or "").strip()
                sec_uid = (body.get("sec_uid") or "").strip()
                if not root or not author:
                    raise dy.DouyinError("缺少目录或作者名")
                if sec_uid:
                    try:
                        works_all(sec_uid)  # 确保缓存里有作品标题可用
                    except Exception:  # noqa: BLE001
                        pass
                self._json(rename_to_titles(root, author))
            elif path == "/api/pick_folder":
                self._json(pick_folder((body.get("initial") or "").strip()))
            elif path == "/api/mkdir":
                self._json(mkdirs(body.get("path") or ""))
            elif path == "/api/browse_dir":
                self._json(browse_dir(str(body.get("path") or "")))
            elif path == "/api/open_folder":
                self._json(open_in_file_manager(str(body.get("path") or "")))
            elif path == "/api/open_file":
                self._json(open_saved_file(str(body.get("path") or "")))
            elif path == "/api/all_ids":
                self._json({"ids": fetch_all_ids(body.get("sec_uid", ""))})
            elif path == "/api/live_resolve":
                self._json(resolve_live(body.get("input", "")))
            elif path == "/api/live_start":
                text = (body.get("input") or "").strip()
                root = (body.get("root") or "").strip()
                targets = extract_live_inputs(text)
                if len(targets) > 1:
                    self._json(start_live_many(text, root))
                else:
                    self._json(start_live_rec(targets[0] if targets else text, root))
            elif path == "/api/live_start_follow":
                self._json(start_live_follow(body.get("rids") or [], (body.get("root") or "").strip()))
            elif path == "/api/media_resolve":
                self._json(media_resolve((body.get("platform") or "").strip(), body.get("text") or ""))
            elif path == "/api/media_download":
                self._json(media_download((body.get("platform") or "").strip(),
                                          body.get("posts") or [], body.get("root") or ""))
            elif path == "/api/xhs_subs_add":
                self._json(xhs_sub_add((body.get("url") or "").strip(),
                                       bool(body.get("auto", True)),
                                       (body.get("uid") or "").strip(),
                                       (body.get("author") or "").strip()))
            elif path == "/api/xhs_subs_add_batch":
                self._json(xhs_sub_add_batch(body.get("users") or [], bool(body.get("auto", True))))
            elif path == "/api/xhs_subs_del":
                self._json(xhs_sub_del((body.get("uid") or "").strip()))
            elif path == "/api/xhs_subs_auto":
                self._json(xhs_sub_auto((body.get("uid") or "").strip(),
                                        bool(body.get("auto"))))
            elif path == "/api/xhs_subs_check":
                self._json(xhs_subs_check((body.get("uid") or "").strip()))
            elif path == "/api/xhs_radar_set":
                self._json(xhs_radar_set(body.get("enabled"), body.get("interval")))
            elif path == "/api/xhs_login":
                self._json(start_xhs_login())
            elif path == "/api/keepalive":
                self._json(keepalive_once())
            elif path == "/api/user_works":
                self._json(user_works((body.get("platform") or "").strip(),
                                      (body.get("uid") or "").strip(),
                                      (body.get("sec_uid") or "").strip(),
                                      (body.get("url") or "").strip(),
                                      (body.get("token") or "").strip()))
            elif path == "/api/downloaded_ids":
                self._json(downloaded_ids((body.get("platform") or "").strip(),
                                          body.get("root") or "",
                                          body.get("ids") or [],
                                          bool(body.get("force"))))
            elif path == "/api/profile_list":
                self._json(profile_list((body.get("platform") or "").strip(),
                                        (body.get("url") or "").strip(),
                                        int(body.get("pages") or 4)))
            elif path == "/api/profile_download":
                self._json(profile_download((body.get("platform") or "").strip(),
                                            body.get("items") or [], body.get("root") or "",
                                            (body.get("author") or "").strip(),
                                            int(body.get("workers") or 4)))
            elif path == "/api/xhs_cookie":
                self._json(set_xhs_cookie(body.get("cookie") or ""))
            elif path == "/api/live_monitor":
                self._json(live_monitor_toggle(
                    (body.get("sec_uid") or "").strip(),
                    (body.get("author") or "").strip(),
                    (body.get("avatar") or "").strip(),
                    bool(body.get("on"))))
            elif path == "/api/live_stop":
                rec = LIVES.get(body.get("id", ""))
                if not rec:
                    raise dy.DouyinError("找不到这个录制任务")
                rec.stop_flag = True
                _live_jobs_drop(rec.id)         # 用户主动停了 → 别再续录
                self._json({"ok": True})
            elif path == "/api/live_transcode":
                paths = body.get("paths") or []
                if not paths:
                    root = (body.get("root") or load_settings().get("live_root") or "").strip()
                    if root:
                        paths = scan_live_library(root).get("untranscoded") or []
                self._json(start_transcode(paths))
            elif path == "/api/live_merge":
                # 同一个主播（房间号相同）散在多个目录的，把文件搬到一个目录里
                root = (body.get("root") or load_settings().get("live_root") or "").strip()
                self._json(merge_live_authors(root, str(body.get("rid") or "").strip(),
                                              dry=bool(body.get("dry"))))
            elif path == "/api/live_broken":
                # 扫「缺 moov 的坏 MP4」：这些就是抽不出缩略图 / 打不开的那些
                root = (body.get("root") or load_settings().get("live_root") or "").strip()
                self._json(scan_broken_live(root))
            elif path == "/api/live_repair":
                # 用 FLV 原件重转修好坏 MP4（会覆盖坏文件、清掉旧缩略图缓存）
                root = (body.get("root") or load_settings().get("live_root") or "").strip()
                self._json(repair_broken_live(root))
            elif path == "/api/live_dismiss":
                self._json(dismiss_live((body.get("id") or "").strip(),
                                        bool(body.get("all"))))
            elif path == "/api/empty_authors":
                # 扫「图库里看不见、磁盘上还在」的废目录（空目录 / 只剩 _author.json）
                self._json(scan_empty_authors((body.get("root") or "").strip()))
            elif path == "/api/purge_empty":
                self._json(purge_empty_authors((body.get("root") or "").strip(),
                                               body.get("names") or None))
            elif path == "/api/delete_authors":
                # 按作者整删：整个作者文件夹搬进回收站（含子文件夹 / 封面 / _author.json）
                root = (body.get("root") or "").strip()
                if not root:
                    raise dy.DouyinError("缺少下载目录")
                names = body.get("names") or []
                if not names:
                    raise dy.DouyinError("没有选中作者")
                self._json(delete_authors(root, names,
                                          mark_ignored=bool(body.get("ignore_ids", True))))
            elif path == "/api/delete":
                root = (body.get("root") or "").strip()
                if not root:
                    raise dy.DouyinError("缺少下载目录")
                self._json(delete_files(root, body.get("paths") or [],
                                        mark_ignored=bool(body.get("ignore_ids", True))))
            elif path == "/api/trash_info":
                self._json(trash_info((body.get("root") or "").strip()))
            elif path == "/api/ignored":
                if body.get("clear"):
                    self._json(ignored_clear(None))
                elif body.get("ids"):
                    self._json(ignored_clear([str(i) for i in body["ids"]]))
                else:
                    self._json(ignored_view())
            elif path == "/api/trash_empty":
                self._json(empty_trash((body.get("root") or "").strip()))
            elif path == "/api/download":
                ids = [i for i in (body.get("ids") or []) if i]
                root = (body.get("root") or "").strip()
                if not ids:
                    raise dy.DouyinError("没有要下载的作品")
                if not root:
                    raise dy.DouyinError("请先选择下载目录")
                job = start_job(ids, root, body.get("author", ""))
                self._json({"job_id": job.id})
            elif path == "/api/download_all":
                sec_uid = (body.get("sec_uid") or "").strip()
                root = (body.get("root") or "").strip()
                if not sec_uid:
                    raise dy.DouyinError("缺少作者信息")
                if not root:
                    raise dy.DouyinError("请先选择下载目录")
                # 后台先翻完整个作品列表再逐个下载，不阻塞请求
                job = start_job([], root, body.get("author", ""), list_sec=sec_uid)
                self._json({"job_id": job.id})
            elif path == "/api/stop":
                job = JOBS.get(body.get("id", ""))
                if job:
                    job.stop_flag = True
                    with job.lock:
                        # 立刻让前端看到「正在停止…」，而不是等循环跑到末尾才变状态
                        if job.status in ("listing", "running", "cooling"):
                            job.status = "stopping"
                self._json({"ok": bool(job),
                            "status": (job.status if job else "not_found")})
            elif path == "/api/open_dir":
                self._json(open_in_file_manager(str(body.get("path") or "")))
            elif path == "/api/job_delete":
                self._json(job_delete(str(body.get("id") or "")))
            elif path == "/api/sub_add":
                self._json(sub_add(str(body.get("text") or "")))
            elif path == "/api/sub_edit":
                self._json(sub_edit(
                    str(body.get("sec") or ""),
                    body.get("enabled") if "enabled" in body else None,
                    body.get("auto_dl") if "auto_dl" in body else None,
                    bool(body.get("remove")),
                ))
            elif path == "/api/subs_check":
                self._json(subs_check())
            elif path == "/api/radar_add":
                self._json(radar_add(str(body.get("text") or ""), str(body.get("sec") or "")))
            elif path in ("/api/blog_add", "/api/blog_backfill"):
                target = str(body.get("target") or body.get("uid") or body.get("sec") or "")
                limit = int(body.get("limit") or 0)
                ids = body.get("ids")
                if body.get("mode") == "selected" and not ids:
                    raise dy.DouyinError("请至少选择一条视频。")
                if path == "/api/blog_backfill" and ids is None:
                    self._json(blog_backfill_all(target, limit))
                else:
                    self._json(blog_add(target, ids, limit, existing=path == "/api/blog_backfill"))
            elif path == "/api/blog_toggle":
                self._json(blog_toggle(str(body.get("uid") or ""), body.get("enabled")))
            elif path == "/api/blog_mode":
                self._json(blog_mode(str(body.get("mode") or "")))
            elif path == "/api/blog_remove":
                self._json(blog_remove(str(body.get("target") or body.get("uid") or body.get("sec") or "")))
            elif path == "/api/blog_check":
                self._json(blog_check(True))
            elif path == "/api/blog_work_delete":
                self._json(blog_work_delete(str(body.get("uid") or ""), str(body.get("wid") or "")))
            elif path == "/api/blog_work_retry":
                self._json(blog_work_retry(str(body.get("uid") or ""), str(body.get("wid") or "")))
            elif path == "/api/blog_work_edit":
                self._json(blog_work_edit(str(body.get("uid") or ""), str(body.get("wid") or ""),
                                          str(body.get("text") or ""), str(body.get("revision") or "")))
            elif path == "/api/blog_work_layout":
                self._json(blog_work_layout(str(body.get("uid") or ""), str(body.get("wid") or ""),
                                            str(body.get("revision") or ""), body.get("apply") is True))
            elif path == "/api/blog_work_open":
                self._json(blog_work_open(str(body.get("uid") or ""), str(body.get("wid") or "")))
            elif path == "/api/blog_work_export":
                self._json(blog_work_export(str(body.get("uid") or ""), str(body.get("wid") or "")))
            elif path == "/api/blog_relayout":
                self._json(blog_relayout(str(body.get("uid") or "")))
            elif path == "/api/blog_fix_titles":
                self._json(blog_fix_titles(str(body.get("uid") or "")))
            elif path == "/api/blog_work_read":
                self._json(blog_work_read(str(body.get("uid") or ""), str(body.get("wid") or "")))
            elif path == "/api/radar_edit":
                self._json(radar_edit(
                    str(body.get("sec") or ""),
                    body.get("enabled") if "enabled" in body else None,
                    bool(body.get("remove")),
                    body.get("auto_dl") if "auto_dl" in body else None,
                ))
            elif path == "/api/radar_check":
                self._json(radar_check())
            elif path == "/api/quality":
                self._json(set_video_quality(str(body.get("quality") or "best")))
            elif path == "/api/radar_interval":
                self._json(radar_set_interval(body.get("interval")))
            elif path == "/api/radar_max":
                self._json(radar_set_max(body.get("max_per")))
            elif path == "/api/radar_paused":
                self._json(radar_set_paused(body.get("paused")))
            else:
                self.send_error(404)
        except (dy.DouyinError, pf.PlatformError) as exc:
            self._json({"error": str(exc)}, code=400)     # 业务错误：前端直接显示这句话
        except Exception as exc:  # noqa: BLE001
            self._json({"error": str(exc)}, code=500)

    # ---------- 文件与代理 ----------

    def _stream_room(self, rid: str):
        """把在播直播流变成 fMP4 一路吐给 <video>：不落盘、不转码（-c copy）。

        浏览器一断开（关面板/关页面）写管道就报 BrokenPipe，顺手把 ffmpeg 杀掉。
        """
        room = room_info(rid)
        if not room or not room.get("flv"):
            self._json({"error": "这个直播间现在没在播（主播可能刚下播），"
                                 "点「刷新」看看新的在播列表"}, code=404)
            return
        cmd = room_play_cmd(rid)
        if not cmd[0]:
            self._json({"error": "缺 ffmpeg，没法看直播画面"}, code=503)
            return
        flags = 0x08000000 if os.name == "nt" else 0
        try:
            proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    stdin=subprocess.DEVNULL, creationflags=flags)
        except Exception as exc:  # noqa: BLE001
            self._json({"error": f"起 ffmpeg 失败：{str(exc)[:60]}"}, code=500)
            return
        self.close_connection = True          # 流结束后收掉连接，免得 keep-alive 卡住
        self.send_response(200)
        self.send_header("Content-Type", "video/mp4")
        self.send_header("Cache-Control", "no-store, no-cache, must-revalidate")
        self.send_header("Transfer-Encoding", "chunked")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        total = 0
        try:
            while True:
                chunk = proc.stdout.read(1 << 15)      # 32KB 一片，够实时又不卡
                if not chunk:
                    break
                self.wfile.write(b"%x\r\n" % len(chunk) + chunk + b"\r\n")
                self.wfile.flush()
                total += len(chunk)
                if total > 8 << 30:                    # 兜底：单连接别无限长
                    break
            self.wfile.write(b"0\r\n\r\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        finally:
            try:
                proc.kill()
            except Exception:  # noqa: BLE001
                pass
            for fh in (proc.stdout, proc.stderr):
                try:
                    if fh:
                        fh.close()
                except Exception:  # noqa: BLE001
                    pass

    def _serve_file(self, path: str):
        p = Path(path)
        if not p.is_file():
            self.send_error(404)
            return
        ctype = mimetypes.guess_type(str(p))[0] or "application/octet-stream"
        size = p.stat().st_size
        start, end = 0, size - 1
        code = 200
        rng = self.headers.get("Range", "")
        if rng.startswith("bytes="):
            s, _, e = rng[6:].partition("-")
            start = int(s) if s.isdigit() else 0
            end = min(int(e) if e.isdigit() else size - 1, size - 1)
            if start > end:
                self.send_error(416)
                return
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        self.end_headers()
        try:
            with p.open("rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(1 << 16, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _proxy(self, url: str, w: int = THUMB_W):
        host = urlparse.urlparse(url).hostname or ""
        if not any(host == h or host.endswith("." + h) for h in PROXY_HOSTS):
            self.send_error(403, "host not allowed")
            return
        # w 参数：>0 返回缩到这么宽的 WebP（列表用），<=0 返回原图（看大图用）
        want_thumb = 0 < w <= THUMB_MAX_W
        tpath = _thumb_path(url, w) if want_thumb else None
        if tpath is not None and tpath.is_file():
            data = tpath.read_bytes()
            self._send(200, _guess_img_type(data), data,
                       {"Cache-Control": "public, max-age=604800"})
            return
        # 本地磁盘缓存：抓过的图直接秒回
        cache = _img_cache_path(url)
        if cache.is_file():
            data = cache.read_bytes()
            if want_thumb:
                tiny, ctype = _make_thumb(data, w)
                try:
                    THUMB_DIR.mkdir(parents=True, exist_ok=True)
                    tpath.write_bytes(tiny)
                except OSError:
                    pass
                self._send(200, ctype, tiny, {"Cache-Control": "public, max-age=604800"})
                return
            self._send(200, _guess_img_type(data), data,
                       {"Cache-Control": "public, max-age=86400"})
            return
        # 按域名挑 Referer / Cookie：各平台的图床都认自己站的来源页
        x_pic = host.endswith("twimg.com") or host.endswith("twitter.com") or host.endswith("x.com")
        if host.endswith("xhscdn.com") or host.endswith("xiaohongshu.com"):
            hdr = {"User-Agent": pf.UA, "Referer": "https://www.xiaohongshu.com/",
                   "Accept": "image/avif,image/webp,image/*,*/*;q=0.8"}
            cookie = xhs_cookie()
            if cookie:
                hdr["Cookie"] = cookie
        elif x_pic:
            hdr = {"User-Agent": pf.UA, "Referer": "https://x.com/", "Accept": "image/*,*/*;q=0.8"}
        else:
            hdr = {"User-Agent": dy.UA, "Referer": dy.DOMAIN,
                   "Cookie": get_client().cookie_header()}
        # X 的图床在国内直连不通，必须走「节点加速」选中的节点
        proxy = (pxc.proxy_url() or "") if x_pic else (load_settings().get("proxy") or "").strip()
        req = urlrequest.Request(url, headers=hdr)
        body = None
        ctype = "image/jpeg"
        # 图片 CDN 偶发瞬断（Remote end closed），重试 3 次
        tries = 2 if x_pic else 3
        for attempt in range(tries):
            try:
                # 图床不需要校验证书，而且小红书的图会 302 到另一个 CDN
                with pf._opener(proxy).open(req, timeout=20 if x_pic else 30) as resp:
                    body = resp.read()
                    ctype = resp.headers.get("Content-Type") or "image/jpeg"
                break
            except Exception as exc:  # noqa: BLE001
                if attempt == tries - 1:
                    self._json({"error": f"代理失败：{exc}"}, code=502)
                    return
                time.sleep(0.6 * (attempt + 1))
        try:
            cache.write_bytes(body)
        except OSError:
            pass
        if want_thumb:
            tiny, tctype = _make_thumb(body, w)
            try:
                THUMB_DIR.mkdir(parents=True, exist_ok=True)
                tpath.write_bytes(tiny)
            except OSError:
                pass
            self._send(200, tctype, tiny, {"Cache-Control": "public, max-age=604800"})
            return
        self._send(200, ctype, body, {"Cache-Control": "public, max-age=86400"})


def _open_browser_later(url: str, delay: float = 1.0) -> None:
    def run() -> None:
        time.sleep(delay)
        try:
            import webbrowser
            webbrowser.open(url)
        except Exception:  # noqa: BLE001
            pass
    threading.Thread(target=run, daemon=True).start()


class AppServer(ThreadingHTTPServer):
    """Windows 的 SO_REUSEADDR 允许同一个端口被重复绑定，
    结果是双击两次就开出两个实例、请求随机落到其中一个（进度和缓存各算各的）。
    这里在 Windows 上关掉「地址复用」，保证第二个实例绑不上，只能复用已开着的那个。"""

    daemon_threads = True
    allow_reuse_address = os.name != "nt"

    def handle_error(self, request, client_address):
        """浏览器刷新/关页面时会直接断开连接，socketserver 默认把整段堆栈打到
        stderr，日志被刷得看不清真正的报错。这类断连是正常现象，静默掉。"""
        exc = sys.exc_info()[1]
        if isinstance(exc, (ConnectionAbortedError, ConnectionResetError, BrokenPipeError)):
            return
        super().handle_error(request, client_address)


def _ping_app(port: int = PORT) -> bool:
    """判断这个端口上跑的是不是本程序（而不是被别的软件占了）。
    直连本机、绕开系统代理 —— 有些环境把 HTTP_PROXY 指向了远端，
    走 urllib 会连 127.0.0.1 都超时。"""
    try:
        conn = httpclient.HTTPConnection(HOST, port, timeout=1.5)
        try:
            conn.request("GET", "/api/ping")
            body = conn.getresponse().read(300)
        finally:
            conn.close()
        return APP_TAG.encode() in body
    except Exception:  # noqa: BLE001
        return False


def _reuse_existing(url: str) -> int:
    _boot("下载器已经在运行了，正在为你打开页面…")
    _boot(f"（浏览器没反应就手动访问 {url}）")
    _open_browser_later(url, 0.1)
    time.sleep(1.5)
    # 以前这里直接返回，窗口 1.5 秒就消失 —— 用户只看到黑窗口闪一下，
    # 以为「启动失败」或「怎么什么都没显示」。留个回车位，让人看清。
    try:
        input("\n这个窗口可以直接关掉（下载器还在后台跑）。按回车关闭…")
    except (EOFError, KeyboardInterrupt):
        pass
    return 0


def main() -> int:
    url = f"http://{HOST}:{PORT}"
    # 蓝绿入口：默认走 launcher.py（8766 是入口代理，后端跑 8767/8768，更新可无感切换）。
    # 三种情况不走：① 自己就是后端（DYDL_BACKEND=1）② 显式关闭（DYDL_NO_LAUNCHER=1）
    #              ③ 显式指定了别的端口（测试实例）/ launcher.py 不存在
    # 注意：Save.app 启动时会设 DYDL_PORT=8766（默认值），这种情况照常走 launcher。
    _port_env = os.environ.get("DYDL_PORT") or ""
    _bg = (os.environ.get("DYDL_BACKEND") == "1"
           or os.environ.get("DYDL_NO_LAUNCHER") == "1"
           or (_port_env and _port_env != "8766")
           or not (BASE_DIR / "launcher.py").is_file())
    if not _bg:
        launcher = BASE_DIR / "launcher.py"
        # 用 execv 换成 launcher（同一个进程），把命令行和 env 都带过去
        _boot(f"  [launcher] 以蓝绿入口启动（{launcher.name}）")
        os.execv(sys.executable, [sys.executable, str(launcher)] + sys.argv[1:])

    # 第一句话必须马上出现：用户双击 bat 后如果盯着空窗口几秒，就会以为坏了
    _boot("=" * 52)
    _boot("  抖音下载器 · 正在启动…")
    _boot("=" * 52)
    try:
        if not IMG_CACHE.is_dir():
            IMG_CACHE.mkdir(parents=True, exist_ok=True)
    except FileExistsError:
        pass                      # 目录已存在（某些沙箱里 exist_ok=True 不生效，会抛 EEXIST）
    THUMB_DIR.mkdir(parents=True, exist_ok=True)
    load_works_cache()
    restored_jobs = load_download_jobs()
    _boot(f"  已载入作品缓存与 {restored_jobs} 条下载历史")
    _load_cookie()                    # 启动即恢复上次的登录态，扫码一次之后就不用再扫
    _load_follow_all()                # 「关注人」页先拿上次的名单垫上，不用干等重扫
    _follow_cache_load()              # 关注直播的扫描结果（重启后点「录制」不用重扫）
    _restore_live_jobs()              # 上次还在录的直播任务 → 接回来续录（蓝绿切换不丢）
    _live_history_load()              # 上次已结束的录制历史 → 重载后仍能显示
    _live_monitors_load()             # 已开启的「开播自动录制」监控
    normalize_settings()              # 纠正历史遗留的「子目录=整条路径」
    _subs_load()                      # 订阅列表
    threading.Thread(target=_subs_loop, daemon=True).start()   # 每 2 小时自动追更
    _radar_load()                     # 雷达（博主变动监控）
    threading.Thread(target=_radar_loop, daemon=True).start()  # 每 6 小时扫一次
    threading.Thread(target=_live_monitor_loop, daemon=True).start()  # 开播监控自动录制
    _boot(f"  登录态：{'已恢复' if _cookie else '还没有（可以在页面里扫码，或直接粘 Cookie）'}")
    # 蓝绿模式下（launcher 起后端）不用做单例检测：入口 8766 是 launcher，这里只负责自己的后端端口；
    # 若去 _ping_app() 会连到 launcher，被误判成「已在运行」直接退出。
    if not os.environ.get("DYDL_BACKEND") and _ping_app():
        return _reuse_existing(url)

    srv, err = None, None
    # 刚按过 Ctrl+C 时端口可能还在 TIME_WAIT，重试几秒再放弃
    for _ in range(20):
        try:
            srv = AppServer((HOST, PORT), Handler)
            break
        except OSError as exc:
            err = exc
            if _ping_app():             # 抢跑：另一个实例刚好起来了
                return _reuse_existing(url)
            time.sleep(0.3)
    if srv is None:
        _boot(f"端口 {PORT} 被别的程序占用了，没法启动（{err}）。")
        _boot("多半是另一个下载器实例没关干净，在任务管理器里结束 python.exe 后重试。")
        try:
            input("按回车关闭…")
        except (EOFError, KeyboardInterrupt):
            pass
        return 1

    threading.Thread(target=_download_jobs_save_loop, daemon=True).start()
    _blog_start()
    start_keepalive()                 # 后台每小时续期一次登录态
    # 仅未保存登录态时提前取码；已登录时不创建多余的后台浏览器。
    if not _cookie:
        threading.Thread(target=lambda: start_qr_login(prewarm=True), daemon=True).start()
    _boot("=" * 52)
    _boot(f"  抖音视频/图集下载器已启动：{url}")
    _boot("  这个黑窗口别关，关掉就等于退出下载器。")
    _boot("  按 Ctrl+C 退出")
    _boot("=" * 52)

    def _boot_proxy() -> None:
        """清理残留 + 恢复加速内核。**必须串行，而且在这个线程里按顺序做**。

        踩过的坑：为了让 banner 早点出现，我把 _x_cleanup 和 autostart 拆成两个
        线程并行跑 —— kill_orphan_cores 会把刚起来的 mihomo 当成「残留内核」杀掉，
        结果每次启动都是「内核崩溃 → 节点加速未连接 → X 全挂」，查了半天。
        原注释里就写着「先清残留，再拉新内核，别并发」，顺序不能动。
        """
        try:
            _x_cleanup()
        except Exception:  # noqa: BLE001
            pass
        try:
            pxc.CORE.autostart()
        except Exception as exc:  # noqa: BLE001
            _boot(f"  [加速内核] 启动失败：{str(exc)[:60]}")

    threading.Thread(target=_boot_proxy, daemon=True).start()
    if "--open" in sys.argv or os.environ.get("DYDL_OPEN") == "1":
        _open_browser_later(url, 0.8)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        save_download_jobs(force=True)
        try:
            pxc.CORE.stop()          # 别把 mihomo 留在后台
        except Exception:  # noqa: BLE001
            pass
    return 0


def _crash_log(exc_type, exc, tb) -> None:
    """未捕获异常时把现场写进 crash.log，并在窗口里说清楚。

    有人双击 bat 后窗口一行字都没有就没了 —— 那种情况根本无从排查。
    这里保证：任何崩溃都留痕（日志 + 屏幕），用户把 crash.log 发来就能定位。
    """
    import traceback
    text = "".join(traceback.format_exception(exc_type, exc, tb))
    try:
        (BASE_DIR / "crash.log").write_text(
            f"时间：{time.strftime('%Y-%m-%d %H:%M:%S')}\n{text}", encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass
    _boot("")
    _boot("=" * 52)
    _boot("  启动失败，程序退出了。原因写在下面，也存进了 crash.log：")
    _boot("=" * 52)
    for line in text.strip().splitlines()[-12:]:
        _boot("  " + line)
    _boot("=" * 52)
    try:
        input("按回车关闭…")
    except (EOFError, KeyboardInterrupt):
        pass


# 小红书雷达：每分钟醒一次，到点才真的开浏览器（间隔/开关存在 subs_xhs.json）
threading.Thread(target=_xhs_radar_tick, daemon=True).start()


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except BaseException:  # noqa: BLE001
        _crash_log(*sys.exc_info())
        raise SystemExit(1)
