#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""小红书 / X 的解析与下载（不依赖第三方库）。

设计原则：
- 只做「给一个帖子链接 → 拿到最高清的可下载地址」这一件事，落盘交给调用方。
- 两个平台都返回统一结构：{platform, id, author, title, desc, cover, items:[...]}
  item = {"kind": "video"|"image", "url": 最高清地址, "fallbacks": [...], "ext": ".mp4"/".jpg"}

小红书：笔记页 HTML 里带 window.__INITIAL_STATE__，里面的 note 结构含
  video.media.stream.h264/h265（多档 masterUrl）与 imageList[].urlDefault（原图）。
  需要登录 Cookie（不登录会被 302 到 /login）。
X：走公开的 embed 接口 cdn.syndication.twimg.com/tweet-result，
  mediaDetails[].video_info.variants 里有不同码率的 mp4，取最高；图片加 ?name=orig 取原图。
  国内网络需要代理，代理从设置里读。
"""

from __future__ import annotations

import json
import math
import re
import ssl
import threading
import time
from collections import OrderedDict
from contextlib import contextmanager
from pathlib import Path
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36")

X_STATUS_RE = re.compile(r"(?:twitter\.com|x\.com)/[^/\s]+/status(?:es)?/(\d{2,})")
XHS_NOTE_RE = re.compile(r"(?:xiaohongshu\.com|rednote\.com)/(?:explore|discovery/item|user/profile/[^/\s?#]+)/([0-9a-zA-Z]{8,})")
XHS_SHORT_RE = re.compile(r"(?:xhslink\.com|xiaohongshu\.com/a)/([0-9a-zA-Z]+)")


class PlatformError(RuntimeError):
    """给用户看的错误（直接显示在他面前）。"""


def _ctx(insecure: bool = True) -> ssl.SSLContext:
    return ssl._create_unverified_context() if insecure else ssl.create_default_context()


def _opener(proxy: str = "") -> urlrequest.OpenerDirector:
    handlers = []
    proxy = (proxy or "").strip()
    handlers.append(urlrequest.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
    handlers.append(urlrequest.HTTPSHandler(context=_ctx()))
    op = urlrequest.build_opener(*handlers)
    return op


def _get(url: str, *, proxy: str = "", referer: str = "", cookie: str = "",
         timeout: int = 25, headers: dict | None = None) -> tuple[bytes, str]:
    hdr = {
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
    }
    if referer:
        hdr["Referer"] = referer
    if cookie:
        hdr["Cookie"] = cookie
    if headers:
        hdr.update(headers)
    req = urlrequest.Request(url, headers=hdr)
    try:
        with _opener(proxy).open(req, timeout=timeout) as resp:
            return resp.read(), resp.geturl()
    except urlerror.HTTPError as exc:
        body = b""
        try:
            body = exc.read()[:200]
        except Exception:  # noqa: BLE001
            pass
        raise PlatformError(f"HTTP {exc.code}：{body.decode('utf-8', 'ignore')[:120]}") from exc
    except Exception as exc:  # noqa: BLE001
        raise PlatformError(f"网络不通（{type(exc).__name__}）：{exc}") from exc


# ---------------------------------------------------------------- X

def _js_base36(num: float) -> str:
    """模拟 JS 的 Number.toString(36)（需要小数部分）。"""
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    n = int(num)
    ip = ""
    while n:
        ip = digits[n % 36] + ip
        n //= 36
    ip = ip or "0"
    frac = num - int(num)
    if frac <= 0:
        return ip
    out = []
    for _ in range(12):
        frac *= 36
        d = int(frac)
        out.append(digits[d])
        frac -= d
        if frac <= 0:
            break
    return ip + "." + "".join(out)


def x_token(tid: str) -> str:
    """X embed 接口的 token：((id/1e15)*π).toString(36) 去掉 0 和小数点。"""
    return re.sub(r"(0+|\.)", "", _js_base36((int(tid) / 1e15) * math.pi))


def _x_fetch(tid: str, proxy: str) -> dict:
    """embed 接口取推文。连不上就立刻失败（别让用户等两分钟），并提示填代理。"""
    last = None
    for token, timeout in ((x_token(tid), 12), ("", 12)):
        url = f"https://cdn.syndication.twimg.com/tweet-result?id={tid}&lang=zh-cn"
        if token:
            url += f"&token={token}"
        try:
            raw, _ = _get(url, proxy=proxy, timeout=timeout,
                          headers={"Accept": "application/json"})
            data = json.loads(raw or b"{}")
            if data.get("id_str") or data.get("mediaDetails"):
                return data
            last = PlatformError("接口返回空数据（推文可能已删除、受保护，或是 NSFW 内容）")
        except PlatformError as exc:
            last = exc
            msg = str(exc)
            if "网络不通" in msg or "timed out" in msg:
                tip = ("当前填的代理连不上" if proxy else "国内网络访问不了 X")
                raise PlatformError(
                    f"{tip}：到「下载」页的设置里填一个可用代理（例如 http://127.0.0.1:7890），"
                    "解析和下载都会走它"
                ) from exc
    raise last or PlatformError("拿不到推文数据")


def resolve_x(url: str, proxy: str = "") -> dict:
    m = X_STATUS_RE.search(url or "")
    if not m:
        raise PlatformError("没认出 X 的帖子链接，需要形如 https://x.com/用户名/status/1234567890 的地址")
    tid = m.group(1)
    data = _x_fetch(tid, proxy)

    items: list[dict] = []
    for media in data.get("mediaDetails") or []:
        kind = (media.get("type") or "").lower()
        if kind == "photo":
            u = media.get("media_url_https") or media.get("media_url") or ""
            if not u:
                continue
            full = u + ("&name=orig" if "?" in u else "?name=orig")
            items.append({"kind": "image", "url": full, "fallbacks": [u], "ext": ".jpg"})
        elif kind in ("video", "animated_gif"):
            variants = ((media.get("video_info") or {}).get("variants") or [])
            mp4 = [v for v in variants if (v.get("content_type") == "video/mp4" and v.get("url"))]
            mp4.sort(key=lambda v: int(v.get("bitrate") or 0), reverse=True)
            if not mp4:
                continue
            best = mp4[0]
            info = media.get("original_info") or {}
            size = f"{info.get('width')}×{info.get('height')}" if info.get("width") else ""
            items.append({
                "kind": "video", "url": best["url"],
                "fallbacks": [v["url"] for v in mp4[1:]],
                "ext": ".mp4",
                "bitrate": int(best.get("bitrate") or 0),
                "size": size,
            })
    if not items:
        raise PlatformError("这条推文里没有可下载的图片或视频")

    user = data.get("user") or {}
    text = re.sub(r"\s+", " ", (data.get("text") or "")).strip()
    return {
        "platform": "x",
        "id": tid,
        "author": user.get("screen_name") or user.get("name") or "x_user",
        "author_name": user.get("name") or "",
        "title": text[:80] or f"推文 {tid}",
        "desc": text,
        "cover": items[0]["url"] if items[0]["kind"] == "image" else "",
        "items": items,
    }


# ---------------------------------------------------------------- 小红书

# ---------------------------------------------------------------- 详情缓存
# 同一篇笔记在批量任务里会被解析多次（用户反复点、检查更新、批量补下），
# 每解析一次要么一次 HTTP 要么开一次浏览器（3~10 秒）。这里按 note_id 记 10 分钟。
# 只缓存「解析成功」的结果：失败不缓存，否则一次临时风控会把这篇笔记锁死 10 分钟。
_NOTE_CACHE: "OrderedDict[str, tuple[float, dict]]" = OrderedDict()
_NOTE_CACHE_TTL = 600
_NOTE_CACHE_MAX = 200
_NOTE_CACHE_LOCK = threading.Lock()
_NOTE_CACHE_STAT = {"hit": 0, "miss": 0}


_XHS_LOG = Path(__file__).resolve().parents[1] / "logs" / "xhs.log"


def _xhs_log(msg: str) -> None:
    """记一行解析流水：命中哪条链路、花了多久。出问题时可回溯。"""
    try:
        # 先判断再建：某些环境（带 sitecustomize FS hook）里
        # mkdir(exist_ok=True) 会抛 EEXIST，日志就会被静默吞掉
        if not _XHS_LOG.parent.exists():
            _XHS_LOG.parent.mkdir(parents=True)
        with open(_XHS_LOG, "a", encoding="utf-8") as fh:
            fh.write(f"{time.strftime('%m-%d %H:%M:%S')} {msg}\n")
    except OSError:
        pass


def xhs_cache_get(note_id: str) -> dict | None:
    if not note_id:
        return None
    now = time.time()
    with _NOTE_CACHE_LOCK:
        item = _NOTE_CACHE.get(note_id)
        if not item:
            _NOTE_CACHE_STAT["miss"] += 1
            return None
        ts, post = item
        if now - ts > _NOTE_CACHE_TTL:
            _NOTE_CACHE.pop(note_id, None)
            _NOTE_CACHE_STAT["miss"] += 1
            return None
        _NOTE_CACHE.move_to_end(note_id)
        _NOTE_CACHE_STAT["hit"] += 1
        return dict(post)          # 浅拷贝：调用方改 items 也不影响缓存


def xhs_cache_put(note_id: str, post: dict) -> None:
    if not note_id or not post:
        return
    with _NOTE_CACHE_LOCK:
        _NOTE_CACHE[note_id] = (time.time(), dict(post))
        _NOTE_CACHE.move_to_end(note_id)
        while len(_NOTE_CACHE) > _NOTE_CACHE_MAX:
            _NOTE_CACHE.popitem(last=False)


def xhs_cache_clear() -> None:
    with _NOTE_CACHE_LOCK:
        _NOTE_CACHE.clear()


def xhs_cache_stats() -> dict:
    with _NOTE_CACHE_LOCK:
        total = _NOTE_CACHE_STAT["hit"] + _NOTE_CACHE_STAT["miss"]
        return {"size": len(_NOTE_CACHE), "hit": _NOTE_CACHE_STAT["hit"],
                "miss": _NOTE_CACHE_STAT["miss"],
                "hit_rate": round(_NOTE_CACHE_STAT["hit"] / total, 3) if total else 0.0}


def _extract_initial_state(html: str) -> dict:
    """从笔记页 HTML 里抠出 window.__INITIAL_STATE__ 这段 JSON。"""
    m = re.search(r"window\.__INITIAL_STATE__\s*=\s*", html)
    if not m:
        return {}
    tail = html[m.end():]
    # 直接从 "{" 开始做括号配对，避免 JSON 后面跟着 JS 语句
    start = tail.find("{")
    if start < 0:
        return {}
    depth, in_str, esc = 0, False, False
    for i in range(start, len(tail)):
        ch = tail[i]
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch == "{":
            depth += 1
        elif ch == "}":
            depth -= 1
            if depth == 0:
                raw = tail[start:i + 1]
                raw = raw.replace("undefined", "null")
                try:
                    return json.loads(raw)
                except Exception:  # noqa: BLE001
                    return {}
    return {}


def _pick_note(state: dict, note_id: str = "") -> dict:
    note_root = (state or {}).get("note") or {}
    detail_map = note_root.get("noteDetailMap") or {}
    if isinstance(detail_map, dict) and detail_map:
        if note_id and note_id in detail_map:
            cand = detail_map[note_id]
            note = cand.get("note") if isinstance(cand, dict) else cand
            if note:
                return note
        for v in detail_map.values():
            note = v.get("note") if isinstance(v, dict) else v
            if isinstance(note, dict) and (note.get("imageList") or note.get("video")):
                return note
    for key in ("noteDetail", "noteInfo"):
        v = note_root.get(key) if isinstance(note_root, dict) else None
        if isinstance(v, dict) and (v.get("imageList") or v.get("video")):
            return v
    return {}


def _xhs_best_stream(note: dict) -> dict | None:
    """挑最高画质的视频流。

    小红书 stream 里的分组键不稳定：早期是 h264/h265/av1，现在线上返回的是
    EF4/EF5/EF6/EF7（EF4 约等于 h264，编号越大越新）。所以不能写死键名，
    必须把所有分组摊平后按「分辨率 x 码率」取最大。
    """
    video = _get_any(note, "video", default={}) or {}
    media = _get_any(video, "media", default={}) or {}
    stream = _get_any(media, "stream", default={}) or {}
    if not isinstance(stream, dict):
        return None
    best = None
    for arr in stream.values():
        if not isinstance(arr, list):
            continue
        for v in arr:
            if not isinstance(v, dict):
                continue
            u = _get_any(v, "masterUrl", "master_url", "url", default="")
            if not u:
                continue
            w = int(_get_any(v, "width", default=0) or 0)
            h = int(_get_any(v, "height", default=0) or 0)
            br = int(_get_any(v, "avgBitrate", "avg_bitrate", "videoBitrate",
                               "video_bitrate", default=0) or 0)
            score = (w * h, br)
            if best is None or score > best[0]:
                best = (score, v, u)
    if not best:
        return None
    v = best[1]
    w = int(_get_any(v, "width", default=0) or 0)
    h = int(_get_any(v, "height", default=0) or 0)
    urls = [best[2]] + [x for x in (_get_any(v, "backupUrls", "backup_urls", default=[]) or []) if x]
    return {"kind": "video", "url": urls[0], "fallbacks": urls[1:], "ext": ".mp4",
            "size": f"{w}×{h}" if w else ""}


def _xhs_video_items(note: dict) -> list[dict]:
    one = _xhs_best_stream(note)
    return [one] if one else []


def _xhs_image_items(note: dict) -> list[dict]:
    items = []
    for img in note.get("imageList") or []:
        candidates = []
        if img.get("urlDefault"):
            candidates.append(img["urlDefault"])
        for info in img.get("infoList") or []:
            u = info.get("url")
            if u:
                candidates.append(u)
        if img.get("urlPre"):
            candidates.append(img["urlPre"])
        seen, uniq = set(), []
        for u in candidates:
            if u and u not in seen:
                seen.add(u)
                uniq.append(u)
        if not uniq:
            continue
        ext = ".jpg"
        if ".png" in uniq[0].lower():
            ext = ".png"
        elif ".webp" in uniq[0].lower():
            ext = ".webp"
        items.append({"kind": "image", "url": uniq[0], "fallbacks": uniq[1:], "ext": ext})
    return items


def _chromium_exe() -> str:
    """找一个可用的完整 Chromium（playwright 的 headless-shell 可能没装）。

    Playwright 的浏览器缓存目录因系统而异：
      Windows: %LOCALAPPDATA%\\ms-playwright
      macOS:   ~/Library/Caches/ms-playwright
      Linux:   ~/.cache/ms-playwright
    新版在 macOS 上用的是 chrome-mac-arm64/Google Chrome for Testing.app，
    旧逻辑只找 chrome-mac/Chromium.app，Mac 上永远找不到。
    """
    import os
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


def _cookie_list(cookie: str, domain: str) -> list[dict]:
    out = []
    for part in (cookie or "").split(";"):
        part = part.strip()
        if "=" not in part:
            continue
        k, v = part.split("=", 1)
        if k.strip():
            out.append({"name": k.strip(), "value": v.strip(), "domain": domain, "path": "/"})
    return out


def _xhs_via_browser(url: str, cookie: str = "") -> dict:
    """网页版是前端渲染的：静态 HTML 里没数据时，用无头浏览器跑一遍 JS 再读 state。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        return {}
    exe = _chromium_exe()
    state: dict = {}
    with _KeptBrowser() as browser:
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900})
            if cookie:
                try:
                    ctx.add_cookies(_cookie_list(cookie, ".xiaohongshu.com"))
                except Exception:  # noqa: BLE001
                    pass
            page = ctx.new_page()
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            for _ in range(16):                      # 最多等 8 秒让笔记渲染出来
                page.wait_for_timeout(500)
                try:
                    st = page.evaluate("() => window.__INITIAL_STATE__ || null")
                except Exception:  # noqa: BLE001
                    st = None
                if st and _pick_note(st):
                    state = st
                    break
                state = state or (st or {})
        except Exception:  # noqa: BLE001
            pass
        finally:
            browser.close()
    return state


def _get_any(d: dict, *names, default=None):
    """同一个字段在不同接口里 camelCase / snake_case 混用，这里统一取。"""
    if not isinstance(d, dict):
        return default
    for n in names:
        if n in d and d[n] not in (None, ""):
            return d[n]
    return default


def _note_to_post(card: dict, note_id: str = "") -> dict | None:
    """把详情接口里的 note 结构转成统一的 post。"""
    if not isinstance(card, dict):
        return None
    items: list[dict] = []

    one = _xhs_best_stream(card)
    if one:
        items.append(one)

    if not items:
        for img in _get_any(card, "imageList", "image_list", default=[]) or []:
            cands = []
            u0 = _get_any(img, "urlDefault", "url_default", default="")
            if u0:
                cands.append(u0)
            for info in _get_any(img, "infoList", "info_list", default=[]) or []:
                u = _get_any(info, "url", default="")
                if u:
                    cands.append(u)
            seen, uniq = set(), []
            for u in cands:
                if u and u not in seen:
                    seen.add(u)
                    uniq.append(u)
            if not uniq:
                continue
            ext = ".png" if ".png" in uniq[0].lower() else (".webp" if ".webp" in uniq[0].lower() else ".jpg")
            items.append({"kind": "image", "url": uniq[0], "fallbacks": uniq[1:], "ext": ext})
    if not items:
        return None

    user = _get_any(card, "user", default={}) or {}
    title = (_get_any(card, "title", default="") or "").strip()
    desc = (_get_any(card, "desc", "description", default="") or "").strip()
    cover = ""
    for img in _get_any(card, "imageList", "image_list", default=[]) or []:
        cover = _get_any(img, "urlDefault", "url_default", default="")
        if cover:
            break
    return {
        "platform": "xhs",
        "id": note_id or str(_get_any(card, "noteId", "note_id", "id", default="")),
        "author": _get_any(user, "nickname", "nick_name", "name", default="") or "xhs_user",
        "author_name": _get_any(user, "nickname", "nick_name", default="") or "",
        "title": title or (desc.splitlines()[0][:60] if desc else ""),
        "desc": desc,
        "cover": cover,
        "items": items,
    }


# ------------------------------------------------------------------ 浏览器线程
# playwright 的 sync API 是「线程绑定」的：sync_playwright() 在哪个线程 start()，
# 它的 greenlet 就只属于那个线程，别的线程一碰就报
#   greenlet.error: Cannot switch to a different thread
# 这个服务里既有主线程的请求，又有保活 / 雷达 / 转写几个后台线程 ——
# 「关注页一直转圈」「读不到账号」就是撞在这里。
# 解法：单独开一条浏览器线程，所有 playwright 调用都丢进去排队执行。
_BOX: dict = {"ready": False, "pw": None, "queue": None, "err": None}


def _browser_loop() -> None:
    from queue import Queue
    q: Queue = Queue()
    _BOX["queue"] = q
    try:
        from playwright.sync_api import sync_playwright
        _BOX["pw"] = sync_playwright().start()
    except Exception as exc:  # noqa: BLE001
        _BOX["err"] = exc
    _BOX["ready"] = True
    while True:
        job = q.get()
        if job is None:
            break
        fn, args, kwargs, slot = job
        try:
            slot["ok"] = fn(*args, **kwargs)
        except BaseException as exc:  # noqa: BLE001
            slot["err"] = exc
        finally:
            slot["done"].set()
    try:
        if _BOX.get("pw"):
            _BOX["pw"].stop()
    except Exception:  # noqa: BLE001
        pass


def _start_browser() -> None:
    if _BOX["ready"]:
        return
    with _START_LOCK:
        if _BOX["ready"]:
            return
        threading.Thread(target=_browser_loop, daemon=True, name="pw-browser").start()
        for _ in range(300):
            if _BOX["ready"]:
                break
            time.sleep(0.1)
        if not _BOX["ready"]:
            raise PlatformError("浏览器线程启动失败（playwright 没能就绪）")
        if _BOX.get("err"):
            exc = _BOX["err"]
            _BOX["ready"] = False
            raise PlatformError(f"playwright 启动失败：{type(exc).__name__}: {str(exc)[:100]}")


_START_LOCK = threading.Lock()


def _pw_call(fn, *args, timeout: float = 240, **kwargs):
    """在浏览器线程里跑 fn，返回结果。所有用到 playwright 的调用都必须走这里。"""
    _start_browser()
    slot: dict = {"done": threading.Event()}
    _BOX["queue"].put((fn, args, kwargs, slot))
    if not slot["done"].wait(timeout):
        raise PlatformError(f"浏览器操作超时（{int(timeout)} 秒）")
    if "err" in slot:
        raise slot["err"]
    return slot.get("ok")


run_in_browser = _pw_call


_KEEP: dict = {"browser": None, "used": 0.0}
_KEEP_IDLE = 8 * 60


class _KeptBrowser:
    """with _KeptBrowser() as browser —— 复用同一个浏览器（只能在本线程用，即浏览器线程）。"""

    def __enter__(self):
        b = _KEEP.get("browser")
        try:
            if b is not None and not b.is_connected():
                b = _KEEP["browser"] = None
        except Exception:  # noqa: BLE001
            b = _KEEP["browser"] = None
        if b is None:
            pw = _BOX.get("pw")
            if pw is None:
                raise PlatformError("浏览器线程还没就绪")
            kw = {"headless": True,
                  "args": ["--mute-audio", "--disable-blink-features=AutomationControlled",
                           "--disable-infobars"]}
            exe = _chromium_exe()
            if exe:
                kw["executable_path"] = exe
            b = pw.chromium.launch(**kw)
            _KEEP["browser"] = b
        _KEEP["used"] = time.time()
        return b

    def __exit__(self, *exc):
        _KEEP["used"] = time.time()
        return False


def _keep_browser_close() -> None:
    """空闲回收（必须在浏览器线程里调用，即放在 _pw_call 里）。"""
    b = _KEEP.get("browser")
    if b is not None and time.time() - float(_KEEP.get("used") or 0) > _KEEP_IDLE:
        try:
            b.close()
        except Exception:  # noqa: BLE001
            pass
        _KEEP["browser"] = None


def xhs_browser_open(*args, **kwargs):
    """浏览器任务：交给浏览器线程执行（playwright 只能单线程用）。"""
    return _pw_call(_xhs_browser_open_inner, *args, **kwargs)
def _xhs_browser_open_inner(url: str, cookie: str = "", wait: int = 5) -> list[dict]:
    """用真浏览器打开笔记页，把详情接口返回的 note 结构收集回来。"""
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover
        return []
    cards: list[dict] = []
    exe = _chromium_exe()

    def _take(card) -> None:
        """只收「真有媒体」的 note —— 接口里常夹着空壳 {}，收进来会盖掉后面的好数据。"""
        if not isinstance(card, dict) or not card:
            return
        if not (_get_any(card, "video", default=None)
                or _get_any(card, "imageList", "image_list", default=None)):
            return
        cards.append(card)

    def sniff(resp) -> None:
        u = resp.url or ""
        if "/api/sns/web" not in u:
            return
        if not any(k in u for k in ("/feed", "/note/", "detail")):
            return
        try:
            d = resp.json()
        except Exception:  # noqa: BLE001
            return
        data = d.get("data") if isinstance(d, dict) else None
        if not isinstance(data, dict):
            return
        for it in data.get("items") or []:
            card = _get_any(it, "note_card", "noteCard", default=None) or it.get("note")
            _take(card)
        for key in ("note", "note_card", "noteCard"):
            _take(data.get(key))

    with _KeptBrowser() as browser:
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900})
            if cookie:
                try:
                    ctx.add_cookies(_cookie_list(cookie, ".xiaohongshu.com"))
                except Exception:  # noqa: BLE001
                    pass
            page = ctx.new_page()
            page.on("response", sniff)
            page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(1800)
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(wait * 1000)
            if not cards:
                # 兜底一：读页面内的 __INITIAL_STATE__.note.noteDetailMap（SSR 已经带了完整数据）
                try:
                    raw = page.evaluate(
                        "() => { const s = window.__INITIAL_STATE__ || {};"
                        " const m = (s.note||{}).noteDetailMap || {};"
                        " return JSON.stringify(Object.keys(m).map(k => (m[k]||{}).note || {})); }")
                    for card in json.loads(raw or "[]"):
                        _take(card)
                except Exception:  # noqa: BLE001
                    pass

            if not cards:
                # 兜底二：页面 meta 里一定带着封面和视频直链（og:video / og:image）
                try:
                    meta = page.evaluate(
                        "() => { const o = {};"
                        " document.querySelectorAll('meta').forEach(m => {"
                        "   const k = m.getAttribute('property') || m.getAttribute('name') || '';"
                        "   if (k.startsWith('og:')) o[k] = m.getAttribute('content') || ''; });"
                        " o.__title = (document.querySelector('#detail-title')||{}).innerText || document.title;"
                        " o.__author = (document.querySelector('.author-container .username')||{}).innerText || '';"
                        " return o; }")
                    if meta.get("og:video"):
                        cards.append({"type": "video", "title": meta.get("__title") or "",
                                      "user": {"nickname": meta.get("__author") or ""},
                                      "video": {"media": {"stream": {"_meta": [{
                                          "masterUrl": meta["og:video"],
                                          "width": 0, "height": 0}]}}}})
                    elif meta.get("og:image"):
                        cards.append({"type": "normal", "title": meta.get("__title") or "",
                                      "user": {"nickname": meta.get("__author") or ""},
                                      "imageList": [{"urlDefault": meta["og:image"]}]})
                except Exception:  # noqa: BLE001
                    pass
        finally:
            browser.close()
    return cards


def resolve_xhs(url: str, cookie: str = "", proxy: str = "", use_cache: bool = True) -> dict:
    src = (url or "").strip()
    note_id = ""
    m = XHS_NOTE_RE.search(src)
    if m:
        note_id = m.group(1)
    elif XHS_SHORT_RE.search(src):
        try:
            raw, final = _get(src, proxy=proxy, referer="https://www.xiaohongshu.com/")
            m2 = XHS_NOTE_RE.search(final)
            if m2:
                note_id = m2.group(1)
                src = final
        except PlatformError as exc:
            raise PlatformError(f"短链打不开：{exc}") from exc
    if not note_id:
        raise PlatformError("没认出小红书笔记链接，需要形如 https://www.xiaohongshu.com/explore/<笔记ID> 的地址")

    started = time.time()

    # 命中缓存就直接返回：批量/重复点击时能省掉一次 HTTP 或一次浏览器冷启动
    if use_cache:
        hit = xhs_cache_get(note_id)
        if hit:
            _xhs_log(f"{note_id} cache 0ms")
            return hit

    raw, final = _get(src, proxy=proxy, referer="https://www.xiaohongshu.com/",
                      cookie=cookie, timeout=30)
    html = raw.decode("utf-8", "ignore")
    if "/login" in final and "noteDetailMap" not in html:
        raise PlatformError("小红书要求登录：请在这一页顶部填一次小红书 Cookie（浏览器 F12 → Network → 任意请求的 Cookie 整条复制）")

    state = _extract_initial_state(html)
    note = _pick_note(state, note_id)
    if not note:
        # 静态 HTML 里没有数据（详情页也是前端渲染）→ 用无头浏览器打开，听详情接口
        for card in xhs_browser_open(src, cookie):
            post = _note_to_post(card, note_id)
            if post:
                if use_cache:
                    xhs_cache_put(note_id, post)
                _xhs_log(f"{note_id} browser {int((time.time() - started) * 1000)}ms")
                return post
    if not note:
        if "登录" in html and "noteDetailMap" not in html:
            raise PlatformError("小红书要求登录：请填写小红书 Cookie 后再试")
        raise PlatformError("没解析到笔记内容（可能已删除、仅粉丝可见，或需要带 xsec_token 的分享链接）")

    post = _post_from_note(note, note_id)
    if not post:
        raise PlatformError("这条笔记里没有可下载的图片或视频")
    if use_cache:
        xhs_cache_put(note_id, post)
    _xhs_log(f"{note_id} ssr {int((time.time() - started) * 1000)}ms")
    return post


def _post_from_note(note: dict, note_id: str = "") -> dict | None:
    """把 note 结构转成统一的 post（视频优先，其次图集）。"""
    if not isinstance(note, dict):
        return None
    # 视频笔记的 imageList 只是封面帧，有视频就不要再下那几张封面
    items = _xhs_video_items(note) or _xhs_image_items(note)
    if not items:
        return None

    user = note.get("user") or {}
    title = (note.get("title") or "").strip()
    desc = (note.get("desc") or "").strip()
    cover = ""
    for img in note.get("imageList") or []:
        cover = img.get("urlDefault") or ""
        if cover:
            break
    return {
        "platform": "xhs",
        "id": note_id or str(_get_any(note, "noteId", "note_id", "id", default="")),
        "author": user.get("nickname") or user.get("nick_name") or "xhs_user",
        "author_name": user.get("nickname") or "",
        "title": title or (desc.splitlines()[0][:60] if desc else f"笔记 {note_id}"),
        "desc": desc,
        "cover": cover,
        "items": items,
    }


# ---------------------------------------------------------------- 统一下载

def _is_transient(exc: Exception) -> bool:
    """节点抖动导致的临时错误：换条新连接重试通常就好了。"""
    m = str(exc).lower()
    return any(k in m for k in ("ssl", "eof", "reset", "timed out", "timeout",
                                "connection aborted", "connection refused",
                                "remote end closed", "broken pipe", "temporarily"))


def download_item(item: dict, dest: Path, proxy: str = "", on_bytes=None,
                  opener=None, deadline: float = 40.0) -> int:
    """把一条媒体写成文件，返回字节数。

    opener 可复用（省掉每文件一次握手）；deadline 是单个地址的容忍时长；
    节点抖动（SSL EOF / reset / 超时）会换条新连接把同一地址重试一次，
    仍失败才换备用地址。
    """
    dest.parent.mkdir(parents=True, exist_ok=True)
    urls = [item.get("url")] + list(item.get("fallbacks") or [])
    # 目标是要 mp4 时，绝不把 m3u8 播放列表当文件写下去（它只有几 KB 文本）
    if dest.suffix.lower() in (".mp4", ".mov", ".m4v"):
        urls = [u for u in urls if u and ".m3u8" not in u and "/pl/" not in u]
    urls = [u for u in urls if u]

    op = opener or _opener(proxy)
    last = None
    for u in urls:
        for attempt in (1, 2):
            t0 = time.time()
            try:
                req = urlrequest.Request(u, headers={"User-Agent": UA, "Accept": "*/*"})
                with op.open(req, timeout=20) as resp, dest.open("wb") as fh:
                    got = 0
                    while True:
                        chunk = resp.read(1 << 16)
                        if not chunk:
                            break
                        fh.write(chunk)
                        got += len(chunk)
                        if on_bytes:
                            on_bytes(len(chunk))
                        if time.time() - t0 > deadline:
                            raise PlatformError(
                                "单个地址超过 %.0f 秒还没下完" % deadline)
                if got > 0:
                    return got
                last = PlatformError("空响应")
            except Exception as exc:  # noqa: BLE001
                last = exc
                try:
                    # 半截文件必须删掉：否则备用地址会覆盖它，而
                    # 「文件已存在且非空」又会让上层误判成已下过
                    if dest.exists():
                        dest.unlink()
                except OSError:
                    pass
                if attempt == 1 and _is_transient(exc):
                    time.sleep(0.7)
                    op = _opener(proxy)      # 换条新连接再来
                    continue
                break
    raise PlatformError(f"下载失败：{last}")


def resolve(platform: str, url: str, *, cookie: str = "", proxy: str = "",
            use_cache: bool = True) -> dict:
    if platform == "x":
        return resolve_x(url, proxy=proxy)
    if platform == "xhs":
        return resolve_xhs(url, cookie=cookie, proxy=proxy, use_cache=use_cache)
    raise PlatformError(f"不支持的平台：{platform}")


def safe_name(text: str, limit: int = 60) -> str:
    """去掉文件名里不能用的字符。"""
    t = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", (text or "")).strip()
    t = re.sub(r"\s{2,}", " ", t).strip(" .")
    return (t[:limit] or "untitled").strip()


# ---------------------------------------------------------------- 扫码登录（小红书）

def _quark_exe() -> str:
    """找本机装的夸克浏览器。用户日常用夸克，登录弹窗就用夸克开，别硬塞 Chromium。"""
    import os

    base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
    cands = [
        base / "Programs" / "Quark" / "quark.exe",
        base / "Quark" / "Application" / "Quark.exe",
        base / "Quark" / "quark.exe",
    ]
    for root in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)")):
        if root:
            cands.append(Path(root) / "Quark" / "Quark.exe")
    for c in cands:
        try:
            if c.is_file():
                return str(c)
        except OSError:
            continue
    for pat in ("Programs/Quark/*/quark.exe", "Quark/*/quark.exe", "Quark/Application/*/Quark.exe"):
        try:
            hits = sorted(base.glob(pat))
        except OSError:
            continue
        if hits:
            return str(hits[-1])
    return ""


def _free_port() -> int:
    import socket

    s = socket.socket()
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _cdp_ready(port: int, secs: float = 25) -> bool:
    """等夸克的调试端口起来。夸克是 Chromium 内核，支持 --remote-debugging-port。"""
    deadline = time.time() + secs
    while time.time() < deadline:
        try:
            with urlrequest.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=1) as r:
                r.read(64)
                return True
        except Exception:  # noqa: BLE001
            time.sleep(0.5)
    return False


def _xhs_login_loop(page, ctx, timeout: int, on_tick=None) -> str:
    """等用户扫码，扫完把整条 Cookie 抄回来。

    判断「登录成功」不能只看 URL 有没有离开 /login —— 夸克里可能另开标签页、
    也可能先跳首页再渲染。这里听页面自己发的 /api/sns/web/v2/user/me 响应：
    读出昵称且 guest 不为 true 才算真登录（游客也会被种 Cookie，光看 Cookie 会误判）。
    注意：这个接口要 x-s 签名，我们自己 fetch 会 500，只能听页面发的。
    """
    state = {"nick": ""}
    hooked: set = set()

    def attach(pg) -> None:
        if id(pg) in hooked:
            return
        try:
            pg.on("response", on_resp)
            hooked.add(id(pg))
        except Exception:  # noqa: BLE001
            pass

    def on_resp(resp) -> None:
        if "/api/sns/web/v2/user/me" not in (resp.url or ""):
            return
        try:
            d = resp.json()
        except Exception:  # noqa: BLE001
            return
        data = (d or {}).get("data") if isinstance(d, dict) else None
        if not isinstance(data, dict):
            return
        nick = data.get("nickname") or data.get("nick_name") or ""
        if nick and data.get("guest") is not True:
            state["nick"] = nick

    def all_pages():
        out = []
        try:
            for pg in ctx.pages:
                try:
                    out.append(pg)
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return out or [page]

    def hook_all() -> None:
        for pg in all_pages():
            attach(pg)

    def dump_cookie() -> str:
        time.sleep(1.5)                          # 等其它 Cookie 也种上
        try:
            cks = {c["name"]: c["value"] for c in ctx.cookies()}
        except Exception:  # noqa: BLE001
            return ""
        return "; ".join(f"{k}={v}" for k, v in cks.items())

    hook_all()

    # ① 这个浏览器（夸克配置会记住上次登录）里已经登录过就不用再扫了
    try:
        page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=30000)
        for _ in range(12):                      # 等页面把 user/me 请求发出去
            page.wait_for_timeout(500)
            if state["nick"]:
                break
        if state["nick"]:
            ck = dump_cookie()
            if ck:
                return ck
    except Exception:  # noqa: BLE001
        pass

    # ② 没登录 → 打开登录页让用户扫码
    try:
        page.goto("https://www.xiaohongshu.com/login", wait_until="domcontentloaded", timeout=45000)
    except Exception:  # noqa: BLE001
        pass

    deadline = time.time() + timeout
    nudged = False
    while time.time() < deadline:
        try:
            page.wait_for_timeout(1000)
        except Exception:  # noqa: BLE001
            break
        hook_all()                               # 用户可能在新标签页里扫码
        if not state["nick"] and not nudged:
            # 扫完码页面常常只是原地跳转、不会重新拉身份 → 主动刷一次让它去拉
            for pg in all_pages():
                try:
                    u = pg.url or ""
                except Exception:  # noqa: BLE001
                    continue
                if "xiaohongshu.com" in u and "/login" not in u:
                    nudged = True
                    try:
                        pg.goto("https://www.xiaohongshu.com/explore",
                                wait_until="domcontentloaded", timeout=20000)
                    except Exception:  # noqa: BLE001
                        pass
                    break
        if state["nick"]:
            ck = dump_cookie()
            if ck:
                return ck
        if on_tick:
            try:
                on_tick(int(deadline - time.time()))
            except Exception:  # noqa: BLE001
                pass
    return ""


class VisibleBrowser:
    """一个用户能看见的浏览器窗口（优先夸克），用来扫码登录。

    夸克走 `--remote-debugging-port` + CDP：窗口是用户日常用的夸克，
    但 Cookie / 页面控制权都在我们手里。用独立配置目录，不碰用户的浏览数据。
    """

    def __init__(self, pw, browser, ctx, page, proc=None):
        self._pw = pw
        self.browser = browser
        self.ctx = ctx
        self.page = page
        self._proc = proc
        self._closed = False

    @property
    def closed(self) -> bool:
        return self._closed

    def bring_to_front(self) -> None:
        try:
            self.page.bring_to_front()
        except Exception:  # noqa: BLE001
            pass

    def cookies(self, url: str = "") -> list[dict]:
        try:
            return self.ctx.cookies(url) if url else self.ctx.cookies()
        except Exception:  # noqa: BLE001
            return []

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.browser.close()
        except Exception:  # noqa: BLE001
            pass
        if self._proc is not None:
            try:
                self._proc.wait(timeout=6)
            except Exception:  # noqa: BLE001
                try:
                    self._proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        try:
            self._pw.stop()
        except Exception:  # noqa: BLE001
            pass


def _open_quark(size: tuple[int, int], start_url: str, proxy: str = ""):
    """起一个夸克窗口并连上 CDP。成功返回 (pw, browser, ctx, page, proc)，失败返回 None。"""
    try:
        import os
        import subprocess

        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover
        return None

    quark = _quark_exe()
    if not quark:
        return None

    proc = None
    pw = None
    try:
        port = _free_port()
        prof = Path(os.environ.get("LOCALAPPDATA") or Path.home()) / "dydl-quark-profile"
        try:
            prof.mkdir(parents=True, exist_ok=True)
        except OSError:
            pass
        w, h = size
        proc = subprocess.Popen(
            [quark, f"--remote-debugging-port={port}", f"--user-data-dir={prof}",
             f"--window-size={int(w)},{int(h)}",
             "--no-first-run", "--no-default-browser-check", "--disable-sync",
             # 上次是被强行结束的，不加这几个会弹「恢复页面吗」把页面挡住
             "--hide-crash-restore-bubble", "--disable-session-crashed-bubble",
             "--noerrdialogs", "--disable-features=SessionRestore",
             *([f"--proxy-server={proxy}"] if proxy else []),
             start_url],
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if not _cdp_ready(port):
            return None
        pw = sync_playwright().start()
        browser = pw.chromium.connect_over_cdp(f"http://127.0.0.1:{port}")
        ctx = browser.contexts[0] if browser.contexts else browser.new_context()
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        try:
            page.set_viewport_size({"width": w, "height": h})
        except Exception:  # noqa: BLE001
            pass
        # 有时拿到的还是 about:blank（被「恢复页面」弹窗挡住），补一次导航
        try:
            if start_url and start_url != "about:blank" and (not page.url or page.url.startswith("about:")):
                page.goto(start_url, wait_until="commit", timeout=20000)
        except Exception:  # noqa: BLE001
            pass
        return pw, browser, ctx, page, proc
    except Exception:  # noqa: BLE001
        if pw is not None:
            try:
                pw.stop()
            except Exception:  # noqa: BLE001
                pass
        if proc is not None:
            try:
                proc.terminate()
                proc.wait(timeout=4)
            except Exception:  # noqa: BLE001
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        return None


def _open_chromium(size: tuple[int, int], start_url: str, proxy: str = "",
                   profile_dir: str = "", headless: bool = False):
    from playwright.sync_api import sync_playwright

    pw = sync_playwright().start()
    try:
        exe = _chromium_exe()
        kw = {"headless": bool(headless), "args": ["--disable-blink-features=AutomationControlled",
                                          "--disable-infobars", "--hide-crash-restore-bubble"]}
        if exe:
            kw["executable_path"] = exe
        if profile_dir:
            # 固定配置目录：每次都是「同一台设备」，登录态也能留下来
            Path(profile_dir).mkdir(parents=True, exist_ok=True)
            kw["user_data_dir"] = str(profile_dir)
            kw["user_agent"] = UA
            kw["viewport"] = {"width": size[0], "height": size[1]}
            if proxy:
                kw["proxy"] = {"server": proxy}
            ctx = pw.chromium.launch_persistent_context(**kw)
            browser = ctx.browser or ctx
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
        else:
            browser = pw.chromium.launch(**kw)
            ctx = browser.new_context(user_agent=UA, viewport={"width": size[0], "height": size[1]},
                                      proxy={"server": proxy} if proxy else None)
            page = ctx.new_page()
        if start_url and start_url != "about:blank":
            try:
                page.goto(start_url, wait_until="domcontentloaded", timeout=45000)
            except Exception:  # noqa: BLE001
                pass
        return pw, browser, ctx, page, None
    except Exception:  # noqa: BLE001
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass
        raise


@contextmanager
def headless_browser(size: tuple[int, int] = (460, 830), start_url: str = "about:blank",
                     proxy: str = "", profile_dir: str = ""):
    """不显示窗口的后台 Chromium：给项目内嵌二维码登录用。"""
    opened = _open_chromium(size, start_url, proxy, profile_dir, headless=True)
    pw, browser, ctx, page, proc = opened
    vb = VisibleBrowser(pw, browser, ctx, page, proc)
    try:
        yield vb
    finally:
        vb.close()


@contextmanager
def visible_browser(prefer_quark: bool = True, size: tuple[int, int] = (1180, 820),
                    start_url: str = "about:blank", proxy: str = "", profile_dir: str = ""):
    """打开一个可见浏览器：优先夸克，拿不到再退回内置 Chromium。

    proxy 非空时整个窗口走这个代理（登录 X 时用，免得依赖系统代理/加速器是否开着）。
    """
    opened = _open_quark(size, start_url, proxy) if prefer_quark else None
    if opened is None:
        opened = _open_chromium(size, start_url, proxy, profile_dir)
    pw, browser, ctx, page, proc = opened
    vb = VisibleBrowser(pw, browser, ctx, page, proc)
    try:
        yield vb
    finally:
        vb.close()


def xhs_login_wait(timeout: int = 180, on_tick=None, prefer_quark: bool = True) -> str:
    """弹一个可见浏览器让用户扫码（优先夸克），扫完把整条 Cookie 抄回来。"""
    with visible_browser(prefer_quark=prefer_quark, size=(1180, 820)) as vb:
        return _xhs_login_loop(vb.page, vb.ctx, timeout, on_tick)


# ---------------------------------------------------------------- 作者主页

def _uid_from_profile(url: str) -> str:
    m = re.search(r"xiaohongshu\.com/user/profile/([0-9a-zA-Z]+)", url or "")
    return m.group(1) if m else ""


def xhs_profile(*args, **kwargs):
    """浏览器任务：交给浏览器线程执行（playwright 只能单线程用）。"""
    return _pw_call(_xhs_profile_inner, *args, **kwargs)
def _xhs_profile_inner(url: str, cookie: str = "", pages: int = 4) -> dict:
    """读小红书作者主页的作品列表。

    主页的接口要 x-s 签名，自己算不划算 —— 让真浏览器去请求，
    我们在旁边「听」它返回的 user_posted 结果（这样拿到的数据最全、最真）。
    """
    uid = _uid_from_profile(url)
    if not uid:
        raise PlatformError("没认出小红书主页链接，需要形如 https://www.xiaohongshu.com/user/profile/<用户ID> 的地址")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise PlatformError("缺少 playwright，装一下：pip install playwright && playwright install chromium") from exc

    notes: dict[str, dict] = {}
    author: dict = {}
    exe = _chromium_exe()

    def grab(payload: dict) -> None:
        data = payload.get("data") or {}
        for n in data.get("notes") or []:
            nid = n.get("note_id") or n.get("id")
            if not nid:
                continue
            cover = ""
            cv = n.get("cover") or {}
            if isinstance(cv, dict):
                cover = cv.get("url_default") or cv.get("url") or _first_url(cv)
            notes[nid] = {
                "id": nid,
                "title": (n.get("display_title") or n.get("title") or "").strip(),
                "cover": cover,
                "xsec_token": n.get("xsec_token") or "",
                "kind": "video" if n.get("type") == "video" else "image",
                "liked": n.get("liked_count") or n.get("interact_info", {}).get("liked_count") or "",
            }

    with _KeptBrowser() as browser:
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900})
            if cookie:
                try:
                    ctx.add_cookies(_cookie_list(cookie, ".xiaohongshu.com"))
                except Exception:  # noqa: BLE001
                    pass
            page = ctx.new_page()

            def on_resp(resp):
                if "/api/sns/web/v1/user_posted" in resp.url:
                    try:
                        grab(resp.json())
                    except Exception:  # noqa: BLE001
                        pass

            page.on("response", on_resp)
            page.goto(f"https://www.xiaohongshu.com/user/profile/{uid}", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(2500)
            if "/login" in page.url:
                raise PlatformError("小红书要求登录：先点「扫码登录」把账号登上，再来读主页")
            try:
                author = page.evaluate("""() => {
                  const s = window.__INITIAL_STATE__ || {};
                  const bi = (((s.user || {}).userPageData || {}).basicInfo) || {};
                  const ud = ((s.user || {}).userPageData || {});
                  const pick = (o) => (o && (o.url_default || o.url || (o.url_list || [])[0])) || '';
                  return {
                    uid: bi.red_id || bi.user_id || '',
                    nickname: bi.nickname || bi.nick_name || '',
                    avatar: pick(bi.images || bi.imageb || bi.avatar) || '',
                    desc: bi.desc || '',
                    fans: ud.interactions && ud.interactions[1] ? ud.interactions[1].count : '',
                    notes: ud.notes || 0,
                  };
                }""") or {}
            except Exception:  # noqa: BLE001
                author = {}
            for _ in range(max(1, pages) * 5):              # 滚动加载更多
                page.mouse.wheel(0, 2400)
                page.wait_for_timeout(700)
            if not author.get("nickname"):
                try:
                    author["nickname"] = (page.inner_text("h1") or "").strip()[:30]
                except Exception:  # noqa: BLE001
                    pass
        finally:
            browser.close()

    if not notes:
        raise PlatformError("没读到作品（可能是私密账号、主页需要登录，或这个主页没有公开笔记）")
    items = list(notes.values())
    return {
        "platform": "xhs",
        "author": author.get("nickname") or uid,
        "author_info": author,
        "uid": uid,
        "items": items,
        "cursor": len(items),
        "more": True if len(items) >= 20 else False,
    }


_ME_CACHE: dict[str, tuple[float, dict]] = {}
_ME_LOCK = threading.Lock()


def _me_cached(cookie: str) -> dict:
    key = str(hash(cookie))
    with _ME_LOCK:
        hit = _ME_CACHE.get(key)
        if hit and time.time() - hit[0] < 1800:
            return dict(hit[1])
    # 注意：_me_cached 本身就是「在浏览器线程里被调用」的（关注/订阅都在里面），
    # 这里再 xhs_me() 会二次 _pw_call → 浏览器线程等自己 → 死锁 240 秒。
    # 所以直接调内部实现。
    info = _xhs_me_inner(cookie)
    if info.get("logged_in"):
        with _ME_LOCK:
            _ME_CACHE[key] = (time.time(), dict(info))
    return info


def xhs_me(*args, **kwargs):
    """浏览器任务：交给浏览器线程执行（playwright 只能单线程用）。"""
    return _pw_call(_xhs_me_inner, *args, **kwargs)
def _xhs_me_inner(cookie: str = "") -> dict:
    """确认当前 Cookie 是谁：听页面自己发的 /api/sns/web/v2/user/me 响应。

    注意：explore 页的 __INITIAL_STATE__.user.userInfo 里拿不到昵称（是空的），
    所以「能读到昵称」这种判断会误判成未登录 —— 必须听接口。
    """
    if not cookie:
        return {"logged_in": False, "nickname": "", "uid": ""}
    try:
        from playwright.sync_api import sync_playwright
    except ImportError:  # pragma: no cover
        return {"logged_in": False, "nickname": "", "uid": ""}

    me = {"logged_in": False, "nickname": "", "uid": "", "avatar": "", "red_id": ""}
    exe = _chromium_exe()

    def on_resp(resp) -> None:
        if "/api/sns/web/v2/user/me" not in (resp.url or ""):
            return
        try:
            d = resp.json()
        except Exception:  # noqa: BLE001
            return
        data = d.get("data") if isinstance(d, dict) else None
        if not isinstance(data, dict):
            return
        nick = data.get("nickname") or data.get("nick_name") or ""
        uid = data.get("user_id") or data.get("userId") or ""
        avatar = data.get("images") or data.get("imageb") or data.get("avatar") or ""
        red_id = data.get("red_id") or data.get("redId") or ""
        guest = data.get("guest")
        if nick or uid:
            me.update(logged_in=(guest is not True), nickname=nick, uid=str(uid),
                      avatar=avatar if isinstance(avatar, str) else "",
                      red_id=str(red_id or ""))

    with _KeptBrowser() as browser:
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1280, "height": 800})
            try:
                ctx.add_cookies(_cookie_list(cookie, ".xiaohongshu.com"))
            except Exception:  # noqa: BLE001
                pass
            page = ctx.new_page()
            page.on("response", on_resp)
            page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=45000)
            for _ in range(14):
                page.wait_for_timeout(500)
                if me["logged_in"]:
                    break
        except Exception:  # noqa: BLE001
            pass
        finally:
            browser.close()
    return me


def xhs_explore(*args, **kwargs):
    """浏览器任务：交给浏览器线程执行（playwright 只能单线程用）。"""
    return _pw_call(_xhs_explore_inner, *args, **kwargs)
def _xhs_explore_inner(cookie: str = "", pages: int = 2) -> dict:
    """发现页（大数据推荐流）：打开 explore，听 /api/sns/web/v1/homefeed，边滚边收集。"""
    if not cookie:
        raise PlatformError("小红书还没登录：先扫码登录")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise PlatformError("缺少 playwright：pip install playwright && playwright install chromium") from exc

    notes: dict[str, dict] = {}
    exe = _chromium_exe()

    def pick_cover(cv) -> str:
        if isinstance(cv, dict):
            return cv.get("url_default") or cv.get("url") or cv.get("url_pre") or _first_url(cv)
        return cv or ""

    def grab(payload: dict) -> None:
        data = payload.get("data") if isinstance(payload, dict) else None
        if not isinstance(data, dict):
            return
        for it in data.get("items") or []:
            if not isinstance(it, dict):
                continue
            nid = it.get("id")
            card = it.get("note_card") or {}
            if not nid or not isinstance(card, dict):
                continue
            user = card.get("user") or {}
            if not (user.get("nickname") or user.get("user_id")):
                continue
            interact = card.get("interact_info") or {}
            notes[nid] = {
                "id": nid,
                "title": (card.get("display_title") or "").strip(),
                "cover": pick_cover(card.get("cover")),
                "kind": "video" if card.get("type") == "video" else "image",
                "xsec_token": it.get("xsec_token") or "",
                "liked": interact.get("liked_count") or "",
                "uid": str(user.get("user_id") or user.get("userId") or ""),
                "author": user.get("nickname") or "",
                "avatar": pick_cover(user.get("avatar") or user.get("image")),
            }

    with _KeptBrowser() as browser:
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900})
            try:
                ctx.add_cookies(_cookie_list(cookie, ".xiaohongshu.com"))
            except Exception:  # noqa: BLE001
                pass
            page = ctx.new_page()
            page.on("response", lambda r: grab(r.json()) if "/api/sns/web/v1/homefeed" in (r.url or "") else None)
            page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(3000)
            if "/login" in page.url:
                raise PlatformError("小红书要求登录：Cookie 过期了，重新扫码一次")
            for _ in range(max(1, pages) * 5):
                page.mouse.wheel(0, 2600)
                page.wait_for_timeout(900)
        finally:
            browser.close()

    items = list(notes.values())
    if not items:
        raise PlatformError("没读到推荐内容（可能登录失效或接口变了）")
    return {"items": items, "total": len(items)}


def xhs_user_notes(*args, **kwargs):
    """浏览器任务：交给浏览器线程执行（playwright 只能单线程用）。"""
    return _pw_call(_xhs_user_notes_inner, *args, **kwargs)
def _xhs_user_notes_inner(uid: str, cookie: str = "", token: str = "", steps: int = 8) -> dict:
    """读某个作者主页的全部作品。

    小红书的坑：
    1) 直接访问 /user/profile/<uid> 是空壳，必须带 ?xsec_token=<该作者任意一条笔记的 token>
       并且先访问过站内页面（否则拿不到站点上下文）；
    2) 作品列表是虚拟滚动，DOM 里同一时刻只有一屏多，得边滚边按 data-note-id 累加。
    """
    if not uid:
        raise PlatformError("缺少作者 uid")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise PlatformError("缺少 playwright：pip install playwright && playwright install chromium") from exc

    notes: dict[str, dict] = {}
    author: dict = {}
    exe = _chromium_exe()
    js_collect = """() => {
      const out = [];
      document.querySelectorAll('.note-item[data-note-id]').forEach(n => {
        const id = n.getAttribute('data-note-id');
        if (!id) return;
        const a = n.querySelector('a.cover[href]');
        const href = a ? a.getAttribute('href') : '';
        const img = n.querySelector('img');
        const t = n.querySelector('.footer .title, .title, [class*=title]');
        const play = n.querySelector('.play-icon, [class*=video], svg[class*=play]');
        out.push({
          id: id,
          title: ((t && t.innerText) || '').trim(),
          cover: img ? (img.getAttribute('src') || '') : '',
          href: href || '',
          video: !!play,
        });
      });
      return JSON.stringify(out);
    }"""

    with _KeptBrowser() as browser:
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900})
            try:
                ctx.add_cookies(_cookie_list(cookie, ".xiaohongshu.com"))
            except Exception:  # noqa: BLE001
                pass
            page = ctx.new_page()
            page.goto("https://www.xiaohongshu.com/explore", wait_until="domcontentloaded", timeout=45000)
            page.wait_for_timeout(900)      # 只要站点上下文，不用等推荐流加载完
            url = f"https://www.xiaohongshu.com/user/profile/{uid}"
            if token:
                url += f"?xsec_token={token}&xsec_source=pc_feed"
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
            # 不再死等 4.5 秒：盯着第一张卡片出现就往下走，出不来再等（最多 12 秒）
            for _ in range(30):
                page.wait_for_timeout(400)
                if page.evaluate(
                        "() => document.querySelectorAll('.note-item[data-note-id]').length"):
                    break

            try:
                author = page.evaluate(r"""() => {
                  const t = document.querySelector('.user-info, .user-page, .info, .user-name');
                  const nameEl = document.querySelector('.user-name, h1');
                  const imgEl = document.querySelector('.avatar img, .user-avatar img, img[class*=avatar]');
                  const txt = (t && t.innerText) || '';
                  const m = txt.match(/([\d.]+万?)\s*粉丝/);
                  return JSON.stringify({
                    name: (nameEl && nameEl.innerText || '').trim(),
                    avatar: imgEl ? (imgEl.getAttribute('src') || '') : '',
                    fans: m ? m[1] : '',
                    raw: txt.slice(0, 120),
                  });
                }""")
                author = json.loads(author or "{}")
            except Exception:  # noqa: BLE001
                author = {}

            stable = 0
            for _ in range(max(1, steps)):
                for row in json.loads(page.evaluate(js_collect) or "[]"):
                    nid = row.get("id")
                    if not nid:
                        continue
                    old = notes.get(nid) or {}
                    tok = ""
                    href = row.get("href") or ""
                    m = re.search(r"xsec_token=([^&]+)", href)
                    if m:
                        tok = m.group(1)
                    notes[nid] = {
                        "id": nid,
                        "title": row.get("title") or old.get("title") or "",
                        "cover": row.get("cover") or old.get("cover") or "",
                        "kind": "video" if row.get("video") else (old.get("kind") or "image"),
                        "xsec_token": tok or old.get("xsec_token") or "",
                        "liked": old.get("liked") or "",
                    }
                before = len(notes)
                page.evaluate("""() => {
                  const el = document.querySelector('.note-scroller, .feeds-page, main') || document.scrollingElement;
                  if (el) el.scrollTop = el.scrollHeight;
                  window.scrollTo(0, document.body.scrollHeight);
                }""")
                page.wait_for_timeout(600)          # 虚拟滚动一屏约 0.5 秒就渲染完
                for row in json.loads(page.evaluate(js_collect) or "[]"):
                    nid = row.get("id")
                    if not nid:
                        continue
                    old_row = notes.get(nid) or {}
                    notes[nid] = {
                        "id": nid,
                        "title": row.get("title") or old_row.get("title") or "",
                        "cover": row.get("cover") or old_row.get("cover") or "",
                        "kind": "video" if row.get("video") else (old_row.get("kind") or "image"),
                        "xsec_token": old_row.get("xsec_token") or "",
                        "liked": old_row.get("liked") or "",
                    }
                if len(notes) == before:                # 滚不动了 = 已经到底，提前收工
                    stable += 1
                    if stable >= 2:
                        break
                else:
                    stable = 0
        finally:
            browser.close()

    items = list(notes.values())
    if not items:
        raise PlatformError(
            "没读到这个作者的作品：小红书主页现在要求带 xsec_token —— "
            "请从「发现」里点那位作者进来看，或者先在 App 里打开 TA 的主页复制链接"
        )
    return {"uid": uid, "author": author.get("name") or "", "avatar": author.get("avatar") or "",
            "fans": author.get("fans") or "", "items": items}


def xhs_stream_notes(*args, **kwargs):
    """浏览器任务：交给浏览器线程执行（playwright 只能单线程用）。"""
    return _pw_call(_xhs_stream_notes_inner, *args, **kwargs)
def _xhs_stream_notes_inner(entries: list[dict], cookie: str = "", on_result=None,
                     pause: tuple[float, float] = (0.35, 0.9), per_note_wait: float = 8.0,
                     log=None) -> dict:
    """一个浏览器会话里逐篇解析小红书笔记，解析出一篇就回调一次。

    原来每篇都 `resolve()` 一次 = 每篇新开一个浏览器（10~29 秒/篇）。
    这里只开一次，后续复用同一个 context：省掉冷启动，也少给站点制造新会话 ——
    串行 + 篇间停顿，比并发更不容易触发风控。

    on_result(item, post, error)：post 为 None 时 error 给原因。
    返回 {"ok": n, "fail": n, "aborted": str}
    """
    import random

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise PlatformError("缺少 playwright：pip install playwright && playwright install chromium") from exc

    entries = [e for e in (entries or []) if e.get("id")]
    stat = {"ok": 0, "fail": 0, "aborted": ""}
    if not entries:
        return stat

    exe = _chromium_exe()
    cards: list[dict] = []
    seen_url = {"v": ""}

    def _take(card) -> None:
        if not isinstance(card, dict) or not card:
            return
        if not (_get_any(card, "video", default=None)
                or _get_any(card, "imageList", "image_list", default=None)):
            return
        cards.append(card)

    def sniff(resp) -> None:
        u = resp.url or ""
        if "/api/sns/web" not in u:
            return
        if not any(k in u for k in ("/feed", "/note/", "detail")):
            return
        try:
            d = resp.json()
        except Exception:  # noqa: BLE001
            return
        data = d.get("data") if isinstance(d, dict) else None
        if not isinstance(data, dict):
            return
        for it in data.get("items") or []:
            card = _get_any(it, "note_card", "noteCard", default=None) or it.get("note")
            _take(card)
        for key in ("note", "note_card", "noteCard"):
            _take(data.get(key))

    def note_url(nid: str, token: str) -> str:
        u = f"https://www.xiaohongshu.com/explore/{nid}"
        if token:
            u += f"?xsec_token={token}&xsec_source=pc_user"
        return u

    with _KeptBrowser() as browser:
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900})
            if cookie:
                try:
                    ctx.add_cookies(_cookie_list(cookie, ".xiaohongshu.com"))
                except Exception:  # noqa: BLE001
                    pass
            page = ctx.new_page()
            page.on("response", sniff)

            # 预热一次，拿到站点上下文（不做这一步详情页常常是空壳）
            try:
                page.goto("https://www.xiaohongshu.com/explore",
                          wait_until="domcontentloaded", timeout=45000)
                page.wait_for_timeout(900)
            except Exception:  # noqa: BLE001
                pass

            consecutive_fail = 0
            for idx, e in enumerate(entries):
                nid = str(e.get("id"))
                url = note_url(nid, e.get("xsec_token") or "")
                cards.clear()
                post = None
                err = ""
                t0 = time.time()
                try:
                    page.goto(url, wait_until="domcontentloaded", timeout=45000)
                except Exception as exc:  # noqa: BLE001
                    err = f"打开笔记失败：{str(exc)[:60]}"

                if not err:
                    # 等详情接口 / 页面 state 出数据
                    deadline = time.time() + per_note_wait
                    while time.time() < deadline:
                        page.wait_for_timeout(300)
                        for card in cards:
                            post = _note_to_post(card, nid)
                            if post:
                                break
                        if post:
                            break
                        # 命中登录墙就立刻停，别继续打
                        try:
                            cur = page.url or ""
                        except Exception:  # noqa: BLE001
                            cur = ""
                        if "/login" in cur and time.time() - t0 > 2.5:
                            err = "小红书要求重新登录（页面跳到了登录页）"
                            break
                        try:
                            raw = page.evaluate(
                                "() => { const s = window.__INITIAL_STATE__ || {};"
                                " const m = (s.note||{}).noteDetailMap || {};"
                                " return JSON.stringify(Object.keys(m).map(k => (m[k]||{}).note || {})); }")
                            for card in json.loads(raw or "[]"):
                                post = _note_to_post(card, nid)
                                if post:
                                    break
                        except Exception:  # noqa: BLE001
                            pass
                        if post:
                            break

                if post:
                    stat["ok"] += 1
                    consecutive_fail = 0
                else:
                    stat["fail"] += 1
                    consecutive_fail += 1
                    err = err or "没解析到笔记内容（可能已删除/仅粉丝可见）"

                if on_result:
                    try:
                        on_result(e, post, err)
                    except Exception as exc:  # noqa: BLE001
                        if log:
                            log(f"回调异常：{exc}")

                # 连续失败通常是登录失效或开始风控 —— 停下来，别硬刷
                if consecutive_fail >= 3:
                    stat["aborted"] = "连续 3 篇解析失败，已停止（可能是登录失效或触发风控）"
                    break

                if idx < len(entries) - 1:
                    time.sleep(random.uniform(*pause))
        finally:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
    return stat

def xhs_following(*args, **kwargs):
    """浏览器任务：交给浏览器线程执行（playwright 只能单线程用）。"""
    return _pw_call(_xhs_following_inner, *args, **kwargs)
def _xhs_following_inner(cookie: str = "", pages: int = 3) -> dict:
    """读「我关注的人」。

    关键结论（实测出来的）：
      - 直接打开 /user/profile/<uid>?tab=follow **不会**发任何关注接口（是空壳）；
        真正触发的是「点一下页面上那个「关注」数字」→ 弹层里发
        `/api/sns/web/v1/user/followings/self`，返回 `user_list` + `has_more` + `cursor`。
      - 那个接口要 x-s 签名，我们不去逆它：让浏览器自己点、自己发，我们只听结果。
      - 原来每次都先单独开一个浏览器问「我是谁」（约 3 秒），真没必要 ——
        这个接口的 user_id 参数就是自己的 uid，页面上下文里也有，先试缓存、没有才去拿。
    """
    if not cookie:
        raise PlatformError("小红书还没登录：先扫码登录")
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise PlatformError("缺少 playwright：pip install playwright && playwright install chromium") from exc

    t0 = time.time()
    users: dict[str, dict] = {}
    info = _me_cached(cookie)
    me = {"uid": str(info.get("uid") or ""), "nickname": info.get("nickname") or ""}
    if not me["uid"]:
        raise PlatformError("读不到当前小红书账号信息：Cookie 可能过期了，重新扫码登录一次")
    exe = _chromium_exe()

    def pick(obj) -> str:
        if isinstance(obj, dict):
            return obj.get("url_default") or obj.get("url") or obj.get("url_pre") or _first_url(obj)
        return obj or ""

    state = {"has_more": None, "total": 0, "pages": 0}

    def on_resp(resp) -> None:
        u = resp.url or ""
        if "/user/followings/self" not in u:
            return
        try:
            d = resp.json()
        except Exception:  # noqa: BLE001
            return
        data = (d.get("data") if isinstance(d, dict) else None) or {}
        state["pages"] += 1
        state["has_more"] = data.get("has_more")
        state["total"] = data.get("total") or state["total"]
        arr = data.get("user_list") or data.get("users") or []
        for x in arr:
            uid = str(x.get("user_id") or x.get("userid") or x.get("id") or "")
            nick = x.get("nickname") or x.get("nick_name") or x.get("name") or ""
            if not uid or not nick:
                continue
            fans = x.get("fan_count")
            users[uid] = {
                "uid": uid,
                "nickname": nick,
                "avatar": pick(x.get("image") or x.get("avatar") or x.get("images")),
                "fans": ("" if fans in (None, 0) else str(fans)),
                "notes": x.get("note_count") or "",
                "desc": (x.get("desc") or "")[:40],
                "live": bool(x.get("live")),
                "url": f"https://www.xiaohongshu.com/user/profile/{uid}",
            }

    with _KeptBrowser() as browser:
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900})
            try:
                ctx.add_cookies(_cookie_list(cookie, ".xiaohongshu.com"))
            except Exception:  # noqa: BLE001
                pass
            page = ctx.new_page()
            page.on("response", on_resp)
            # domcontentloaded 就够了：后面要等的是关注弹层，不是整页图片
            page.goto(f"https://www.xiaohongshu.com/user/profile/{me['uid']}",
                      wait_until="domcontentloaded", timeout=45000)
            if "/login" in page.url:
                raise PlatformError("小红书要求登录：Cookie 过期了，重新扫码登录一次")
            # 点头像旁边那个「关注」数字（站内唯一一个 exact=关注 的文本）
            clicked = False
            for sel in (page.get_by_text("关注", exact=True), page.locator("text=关注")):
                try:
                    if sel.count():
                        sel.first.click(timeout=6000)
                        clicked = True
                        break
                except Exception:  # noqa: BLE001
                    continue
            if not clicked:
                raise PlatformError("没找到页面上的「关注」入口，可能是小红书改版了")

            # 等第一页数据。以前这里是死等 600ms 再滚，实测接口 1.4 秒就回来了，
            # 白白多等 2 秒多。现在每 80ms 探一次，拿到就立刻往下走。
            deadline = time.time() + 12
            while time.time() < deadline and not users:
                page.wait_for_timeout(80)
            first_page_at = time.time()

            # 一次拿全：接口返回里 `total` 就是关注总数，够了就不用滚
            if users and state["total"] and len(users) >= state["total"]:
                state["has_more"] = False

            # 不够才滚：每次滚完等 240ms 看有没有新人，连续两次没增长就收工
            idle = 0
            for _ in range(max(1, pages) * 10):
                if not state["has_more"] and users:
                    break
                before = len(users)
                page.mouse.wheel(0, 3200)
                page.wait_for_timeout(240)
                if len(users) == before:
                    idle += 1
                    if idle >= 2:
                        break
                else:
                    idle = 0
            _xhs_log(f"follow 首屏 {int((first_page_at - t0) * 1000)}ms · "
                     f"共 {len(users)}/{state['total']} 位 · 接口 {state['pages']} 次 · "
                     f"总计 {int((time.time() - t0) * 1000)}ms")
        finally:
            browser.close()

    if not users:
        raise PlatformError("没读到关注列表：可能你还没关注任何人，或小红书改了关注接口")
    return {"me": me.get("nickname") or "", "users": list(users.values())}

def x_profile(user: str, proxy: str = "") -> dict:
    """读 X 作者主页（用官方 embed 时间线，最多最近 ~20 条）。"""
    u = (user or "").strip().lstrip("@")
    if not u:
        raise PlatformError("没认出 X 用户名")
    url = f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{u}?showReplies=false"
    try:
        raw, _ = _get(url, proxy=proxy, timeout=20)
    except PlatformError as exc:
        raise PlatformError(
            "读不到 X 主页：国内网络需要代理（到「下载」页设置里填），并且官方 embed 时间线只给最近约 20 条"
        ) from exc
    html = raw.decode("utf-8", "ignore")
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>', html, re.S)
    if not m:
        raise PlatformError("X 主页数据格式变了（或该账号不存在/受保护）")
    data = json.loads(m.group(1))
    entries = ((((data.get("props") or {}).get("pageProps") or {}).get("timeline") or {}).get("entries")) or []
    items, author = [], {}
    for e in entries:
        t = (e.get("content") or {}).get("tweet")
        if not isinstance(t, dict):
            continue
        tid = t.get("id_str") or (t.get("id") and str(t.get("id")))
        if not tid:
            continue
        if not author:
            author = t.get("user") or {}
        media = t.get("mediaDetails") or t.get("extended_entities", {}).get("media") or []
        items.append({
            "id": tid,
            "title": re.sub(r"\s+", " ", (t.get("full_text") or t.get("text") or "")).strip()[:80],
            "cover": (t.get("media_url_https") or (media[0].get("media_url_https") if media else "") or ""),
            "kind": "video" if any((mm.get("type") in ("video", "animated_gif")) for mm in media) else "image",
            "media": len(media),
            "url": f"https://x.com/{u}/status/{tid}",
        })
    if not items:
        raise PlatformError("这个主页没有解析到推文（可能全部是转推/回复，或账号受限）")
    return {
        "platform": "x",
        "author": author.get("screen_name") or u,
        "author_info": {"nickname": author.get("name") or u, "avatar": author.get("profile_image_url_https") or ""},
        "uid": u,
        "items": items,
        "cursor": len(items),
        "more": False,
    }


def dy_works_via_browser(sec_uid: str, cookie: str = "", want: int = 0,
                         max_scroll: int = 60, on_tick=None, proxy: str = "") -> list[dict]:
    """抖音作品列表的浏览器兜底：接口被 444 风控拦掉时走这条路。

    我们手算的签名（a_bogus/x-bogus）经常被抖音判掉，但浏览器自己发出的请求
    是带完整签名的，所以打开作者主页、听 /aweme/v1/web/aweme/post/ 的响应就行。
    """
    import douyin as dy

    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise PlatformError("缺少 playwright：pip install playwright && playwright install chromium") from exc

    items: dict[str, dict] = {}

    def on_resp(resp) -> None:
        u = resp.url or ""
        if "/aweme/v1/web/aweme/post" not in u:
            return
        try:
            d = resp.json()
        except Exception:  # noqa: BLE001
            return
        for a in (d or {}).get("aweme_list") or []:
            try:
                pm = dy.parse_media(a, "best")
            except Exception:  # noqa: BLE001
                continue
            aid = pm.aweme_id
            if not aid or aid in items:
                continue
            cover = pm.cover_url or (pm.image_urls[0] if pm.image_urls else "")
            items[aid] = {
                "id": aid,
                "kind": pm.kind,
                "desc": (pm.desc or "")[:80],
                "desc_full": pm.desc or "",
                "cover": cover,
                "create_time": pm.create_time,
                "img_count": len(pm.image_urls),
                "duration_ms": pm.duration_ms,
                "size": int(getattr(pm, "data_size", 0) or 0),
                "v": pm.video_urls,
                "i": pm.image_urls,
                "q": pm.quality,
                "h": pm.height,
            }

    exe = _chromium_exe()
    GOTO_TIMEOUT = 15000   # 单次打开上限；节点抽风时别让用户干等 45 秒

    def _scrape(pw, use_proxy: str) -> None:
        """用一个出口把作者主页刷一遍，读到的东西都攒进 items。"""
        args = ["--mute-audio", "--disable-blink-features=AutomationControlled"]
        if not use_proxy:
            # 国内站别走系统代理：Windows 系统代理开着但代理进程已经退出时，
            # Chromium 会去连那个死端口，直接 ERR_PROXY_CONNECTION_FAILED
            args.append("--no-proxy-server")
        kw = {"headless": True, "args": args}
        if exe:
            kw["executable_path"] = exe
        browser = pw.chromium.launch(**kw)
        try:
            ctx_kw = {"user_agent": UA, "viewport": {"width": 1440, "height": 900}}
            if use_proxy:
                ctx_kw["proxy"] = {"server": use_proxy}    # 接口被风控时，浏览器也跟着换出口
            ctx = browser.new_context(**ctx_kw)
            if cookie:
                try:
                    ctx.add_cookies(_cookie_list(cookie, ".douyin.com"))
                except Exception:  # noqa: BLE001
                    pass
            page = ctx.new_page()
            page.on("response", on_resp)
            page.goto(f"https://www.douyin.com/user/{sec_uid}",
                      wait_until="domcontentloaded", timeout=GOTO_TIMEOUT)
            page.wait_for_timeout(2500)
            stable = 0
            for _ in range(max_scroll):
                before = len(items)
                page.evaluate("""() => {
                  const el = document.querySelector('.route-scroll-container, main') || document.scrollingElement;
                  if (el) el.scrollTop = el.scrollHeight;
                  window.scrollTo(0, document.body.scrollHeight);
                }""")
                page.wait_for_timeout(900)
                if on_tick:
                    try:
                        on_tick(len(items))
                    except Exception:  # noqa: BLE001
                        pass
                if len(items) == before:
                    stable += 1
                    if stable >= 3:          # 连续三轮没新增 = 到底了
                        break
                else:
                    stable = 0
                if want and len(items) >= want:
                    break
        finally:
            browser.close()

    # 先按当前出口来；节点卡死/连不上就换另一种再试一次。浏览器自带完整签名，
    # 换回直连往往也能读到 —— 总比让用户盯着超时后的报错强。
    plans = [proxy]
    if proxy:
        plans.append("")
    last_err: Exception | None = None
    with sync_playwright() as pw:
        for i, plan in enumerate(plans):
            try:
                _scrape(pw, plan)
            except Exception as exc:  # noqa: BLE001
                last_err = exc
            if items:
                break
            if i + 1 < len(plans):
                print(f"[浏览器兜底] {'代理节点' if plan else '直连'}没打开，换"
                      f"{'直连' if plan else '代理节点'}再试一次", flush=True)

    if not items:
        if last_err is not None:
            raise PlatformError(f"浏览器兜底没读到作品（{str(last_err)[:80]}）")
        raise PlatformError("浏览器兜底也没读到作品（主页可能要登录，或作者设了隐私）")
    return list(items.values())

def dy_following_via_browser(sec_uid: str, cookie: str = "", total: int = 0,
                             proxy: str = "") -> list[dict]:
    return _pw_call(_dy_following_via_browser_inner, sec_uid, cookie, total, proxy)


def _dy_following_via_browser_inner(sec_uid: str, cookie: str = "", total: int = 0,
                                    proxy: str = "") -> list[dict]:
    users: dict[str, dict] = {}
    responses = [0]

    def on_resp(resp) -> None:
        if "/aweme/v1/web/user/following/list/" not in (resp.url or ""):
            return
        responses[0] += 1
        try:
            data = resp.json()
        except Exception:  # noqa: BLE001
            return
        for user in (data or {}).get("followings") or []:
            if not isinstance(user, dict):
                continue
            uid = str(user.get("uid") or user.get("sec_uid") or "")
            if uid:
                users[uid] = user

    with _KeptBrowser() as browser:
        ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900},
                                  proxy={"server": proxy} if proxy else None)
        try:
            if cookie:
                ctx.add_cookies(_cookie_list(cookie, ".douyin.com"))
            page = ctx.new_page()
            page.on("response", on_resp)
            page.goto(f"https://www.douyin.com/user/{sec_uid}", wait_until="domcontentloaded",
                      timeout=45000)
            target = page.locator(
                "xpath=//*[normalize-space(text())='关注' and not(ancestor::a)]").last
            target.wait_for(state="visible", timeout=15000)
            target.click(timeout=5000)
            for _ in range(40):
                page.wait_for_timeout(250)
                if users or responses[0]:
                    break
            stable = 0
            for _ in range(120):
                if total and len(users) >= total:
                    break
                before = len(users)
                page.mouse.move(720, 520)
                page.mouse.wheel(0, 1100)
                page.wait_for_timeout(700)
                if len(users) == before:
                    stable += 1
                    if stable >= 4:
                        break
                else:
                    stable = 0
        finally:
            ctx.close()

    if not users:
        raise PlatformError("抖音网页接口返回了空关注列表")
    return list(users.values())


def dy_guess(cookie: str = "", pages: int = 3, proxy: str = "") -> dict:
    """抖音「猜你想看」：打开推荐页，听 /aweme/v2/web/module/feed（推荐流）的 aweme_list。

    推荐接口要 a_bogus 签名，我们不去逆它 —— 让浏览器自己发请求，只听结果。
    """
    try:
        from playwright.sync_api import sync_playwright
    except ImportError as exc:  # pragma: no cover
        raise PlatformError("缺少 playwright：pip install playwright && playwright install chromium") from exc

    items: dict[str, dict] = {}
    exe = _chromium_exe()

    def cover_of(v: dict) -> str:
        if not isinstance(v, dict):
            return ""
        for key in ("cover", "origin_cover", "dynamic_cover"):
            ls = (v.get(key) or {}).get("url_list") or []
            if ls:
                return ls[-1]
        return ""

    def take(aweme: dict) -> None:
        aid = aweme.get("aweme_id")
        if not aid:
            return
        au = aweme.get("author") or {}
        video = aweme.get("video") or {}
        images = aweme.get("images") or []
        stat = aweme.get("statistics") or {}
        digg = stat.get("digg_count") or 0
        items[aid] = {
            "id": aid,
            "title": re.sub(r"\s+", " ", (aweme.get("desc") or "")).strip()[:80],
            "cover": cover_of(video) or (cover_of(images[0]) if images else ""),
            "kind": "video" if not images else "image",
            "count": len(images) or 1,
            "author": (au.get("nickname") or "").strip(),
            "uid": au.get("uid") or "",
            "sec_uid": au.get("sec_uid") or "",
            "avatar": (((au.get("avatar_thumb") or {}).get("url_list") or [""])[0]),
            "liked": _fmt_count(digg),
            "url": f"https://www.douyin.com/video/{aid}",
        }

    def on_resp(resp) -> None:
        u = resp.url or ""
        if not (("/web/tab/feed" in u) or ("/web/module/feed" in u)):
            return
        try:
            d = resp.json()
        except Exception:  # noqa: BLE001
            return
        for aw in (d or {}).get("aweme_list") or []:
            if isinstance(aw, dict):
                take(aw)

    with _KeptBrowser() as browser:
        try:
            ctx = browser.new_context(user_agent=UA, viewport={"width": 1440, "height": 900})
            if cookie:
                try:
                    ctx.add_cookies(_cookie_list(cookie, ".douyin.com"))
                except Exception:  # noqa: BLE001
                    pass
            page = ctx.new_page()
            page.on("response", on_resp)
            page.goto("https://www.douyin.com/discover", wait_until="domcontentloaded", timeout=45000)
            for _ in range(24):                       # 等首屏推荐出来
                page.wait_for_timeout(500)
                if items:
                    break
            stable = 0
            for _ in range(max(1, pages) + 4):
                before = len(items)
                page.evaluate("""() => {
                  const el = document.querySelector('#slider, .route-scroll-container, main') || document.scrollingElement;
                  if (el) el.scrollTop = el.scrollHeight;
                  window.scrollTo(0, document.body.scrollHeight);
                }""")
                page.wait_for_timeout(800)
                if len(items) == before:
                    stable += 1
                    if stable >= 2:
                        break
                else:
                    stable = 0
                if len(items) >= pages * 12:
                    break
        finally:
            browser.close()

    if not items:
        raise PlatformError(
            "没读到推荐内容：抖音可能要滑块验证，或者登录态过期了 —— 换网络/稍后再试，或重新扫码登录")
    return {"items": list(items.values()), "total": len(items)}


def _fmt_count(n) -> str:
    try:
        n = int(n or 0)
    except (TypeError, ValueError):
        return ""
    if n >= 100000000:
        return f"{n / 100000000:.1f}亿"
    if n >= 10000:
        return f"{n / 10000:.1f}万"
    return str(n) if n else ""
