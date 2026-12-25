"""X（推特）登录 + 关注列表 + 时间线。

思路：
- 登录不做表单自动填（X 有验证码/2FA，自动化必挂），而是**打开真浏览器让用户自己登**，
  我们从浏览器里把 auth_token / ct0 抄下来存本地，之后就用这两个 Cookie 调 1.1 接口。
- 关注列表：GET /i/api/1.1/friends/list.json（比 graphql 稳，queryId 不会变）
- 某人最新作品：先用 1.1 statuses/user_timeline；不通就退回 embed 时间线
"""
from __future__ import annotations

import json
import re
import threading
import time
from pathlib import Path
from urllib import parse as urlparse
from urllib import request as urlrequest

import platforms as pf
import ssl as _ssl

_SSL = _ssl._create_unverified_context()      # X 的接口不需要校验证书链

BASE_DIR = Path(__file__).resolve().parent.parent
COOKIE_FILE = BASE_DIR / "cookie_x.txt"
USER_FILE = BASE_DIR / "xuser.json"        # 自己的昵称/头像（1.1 资料接口已下线，只能浏览器抓一次存起来）

# x.com 网页端长期沿用的公开 Bearer（不是密钥，浏览器里也是这个）
BEARER = ("AAAAAAAAAAAAAAAAAAAAANRILgAAAAAAnNwIzUejRCOuH5E6I8xnZz4puTs%3D"
          "1Zv7ttfk8LF81IUq16cHjhLTvJu4FA33AGWWjCpTnA")

API = "https://x.com/i/api/1.1"
LOGIN_STATE: dict = {"status": "idle", "msg": "", "ts": 0.0}
_USER: dict = {}


def _cookies() -> dict:
    try:
        raw = COOKIE_FILE.read_text(encoding="utf-8").strip()
    except OSError:
        return {}
    out = {}
    for part in raw.split(";"):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip()
    return out


def save_cookies(cookie: str) -> None:
    COOKIE_FILE.write_text((cookie or "").strip(), encoding="utf-8")
    _USER.clear()


def _load_user() -> dict:
    try:
        d = json.loads(USER_FILE.read_text(encoding="utf-8"))
        return d if isinstance(d, dict) else {}
    except Exception:  # noqa: BLE001
        return {}


def _save_user(d: dict) -> None:
    try:
        old = _load_user()
        old.update({k: v for k, v in (d or {}).items() if v not in ("", None)})
        if old:
            USER_FILE.write_text(json.dumps(old, ensure_ascii=False), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def has_login() -> bool:
    ck = _cookies()
    return bool(ck.get("auth_token"))


def cookie_str() -> str:
    return COOKIE_FILE.read_text(encoding="utf-8").strip() if COOKIE_FILE.exists() else ""


def _proxy() -> str:
    import proxycore as pxc
    return pxc.proxy_url() or ""


def _headers() -> dict:
    ck = _cookies()
    ct0 = ck.get("ct0", "")
    h = {
        "authorization": f"Bearer {BEARER}",
        "x-csrf-token": ct0,
        "x-twitter-active-user": "yes",
        "x-twitter-auth-type": "OAuth2Session",
        "x-twitter-client-language": "zh-cn",
        "accept": "application/json",
        "referer": "https://x.com/",
        "user-agent": pf.UA,
        "cookie": f"auth_token={ck.get('auth_token','')}; ct0={ct0}",
    }
    return h


def call(path: str, params: dict | None = None, timeout: int = 25) -> dict:
    if not has_login():
        raise RuntimeError("还没登录 X：先点「登录 X」")
    last: Exception | None = None
    for attempt in (1, 2):                 # X 偶尔会把连接直接掐掉，重试一次就好
        try:
            return _call_once(path, params, timeout)
        except RuntimeError:
            raise                          # 401/429 这类是真错误，不重试
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt == 1:
                time.sleep(0.8)
    raise last if last else RuntimeError("X 请求失败")


def _call_once(path: str, params: dict | None = None, timeout: int = 25) -> dict:
    url = f"{API}/{path}"
    if params:
        url += "?" + urlparse.urlencode(params)
    proxy = _proxy()
    handlers = [urlrequest.HTTPSHandler(context=_SSL)]
    handlers.append(urlrequest.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
    op = urlrequest.build_opener(*handlers)
    req = urlrequest.Request(url, headers=_headers())
    try:
        with op.open(req, timeout=timeout) as r:
            return json.loads(r.read().decode("utf-8", "ignore") or "{}")
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        if isinstance(exc, urlrequest.HTTPError):
            body = ""
            try:
                body = exc.read().decode("utf-8", "ignore")[:160]
            except Exception:  # noqa: BLE001
                pass
            if exc.code in (401, 403):
                raise RuntimeError("X 登录已失效，重新登录一次") from exc
            if exc.code == 429:
                raise RuntimeError("X 接口限流了，等几分钟再试") from exc
            raise RuntimeError(f"X 接口 {exc.code}（{path}）：{body or '无返回内容'}") from exc
        if "401" in msg or "403" in msg:
            raise RuntimeError("X 登录已失效，重新登录一次") from exc
        if "429" in msg:
            raise RuntimeError("X 接口限流了，等几分钟再试") from exc
        raise


# ---------------------------------------------------------------- 登录

def login_wait(timeout: int = 240, on_tick=None) -> str:
    """打开可见浏览器让用户登录 X，登录成功后把 Cookie 抄回来。

    窗口走「节点加速」的节点；如果当前节点连 X 打不开，自动换最快的再试一次。
    这里特意不用夸克：夸克自身后台服务会连国内域名，全走代理后启动要 90 秒。
    """
    import proxycore as pxc

    with _BROWSER_LOCK:                     # 登录窗口和抓取共用一份配置目录，只能串行
        _clear_profile_lock()
        for attempt in (1, 2):
            proxy = pxc.proxy_url()
            ck, loaded = _try_login_window(proxy, timeout, on_tick, quick_check=(attempt == 1))
            if ck:
                return ck
            if loaded:
                return ""      # 页面打开了、只是没登录 → 不再重复弹窗
            if attempt == 1:
                try:
                    pxc.CORE.best_node()     # 这个节点连不上 X，换最快的再来一次
                except Exception:  # noqa: BLE001
                    return ""
    return ""


def _try_login_window(proxy: str, timeout: int, on_tick, quick_check: bool = False):
    """开一个窗口等登录。返回 (cookie, 页面是否成功打开)。

    quick_check=True 时，页面连不上就早点返回，好让上层换个节点重试。
    """
    profile = str(BASE_DIR / "xprofile")     # 固定配置：同一设备 + 记住登录态
    with pf.visible_browser(prefer_quark=False, size=(460, 830),
                            start_url="https://x.com/i/flow/login", proxy=proxy,
                            profile_dir=profile) as vb:
        page = vb.page
        vb.bring_to_front()
        deadline = time.time() + timeout
        bad = 0
        while time.time() < deadline:
            try:
                page.wait_for_timeout(1200)
            except Exception:  # noqa: BLE001
                break
            try:
                cur = page.url or ""
            except Exception:  # noqa: BLE001
                cur = ""
            if cur.startswith("chrome-error") or cur in ("", "about:blank"):
                bad += 1
                if bad >= 4 and quick_check:
                    return "", False     # 这节点连不上，换一个
            else:
                bad = 0
            if bad % 3 == 0:                     # 每隔几轮看一眼页面正文
                try:
                    txt = page.evaluate("() => (document.body && document.body.innerText || '').slice(0, 400)")
                except Exception:  # noqa: BLE001
                    txt = ""
                if any(k in (txt or "") for k in ("临时限制", "暂时限制", "temporarily limited",
                                                  "We've limited", "rate limit")):
                    raise RuntimeError(
                        "X 临时限制了这次登录（提示「我们已临时限制你的登录」）。"
                        "这多半是节点 IP 被风控：换一个地区的节点（比如台湾/新加坡/美国）再试，"
                        "或者等 5~10 分钟再登")
            try:
                cks = {c["name"]: c["value"] for c in vb.cookies()}
            except Exception:  # noqa: BLE001
                cks = {}
            if cks.get("auth_token"):
                page.wait_for_timeout(1500)     # 等其它 Cookie 落盘
                try:
                    cks = {c["name"]: c["value"] for c in vb.cookies()}
                except Exception:  # noqa: BLE001
                    pass
                cookie = "; ".join(f"{k}={v}" for k, v in cks.items())
                save_cookies(cookie)
                LOGIN_STATE["msg"] = "登录成功，正在读取账号资料…"
                try:                            # 顺手把头像/昵称也存下来（只此一次）
                    info = _self_from_page(page)
                    if info:
                        _save_user(info)
                except Exception:  # noqa: BLE001
                    pass
                return cookie, True
            if on_tick:
                try:
                    on_tick(int(deadline - time.time()))
                except Exception:  # noqa: BLE001
                    pass
    try:
        loaded = not (page.url or "").startswith("chrome-error")
    except Exception:  # noqa: BLE001
        loaded = False
    return "", loaded


# 同一个 user_data_dir 不能被两个 Chromium 同时打开，否则互相踢掉（表现为 500）
_BROWSER_LOCK = threading.Lock()
PROFILE_DIR = str(BASE_DIR / "xprofile")


def _clear_profile_lock() -> None:
    """清掉配置目录里残留的锁文件。

    Chrome 被强杀（我们的服务被 Ctrl+C / 结束进程）后会留下 lockfile，
    下一次启动直接以 exitCode 21 退出 —— 表现就是「点了头像什么都不出来」。
    Windows 上这个锁不是 SingletonLock，而是配置目录根下的 lockfile。
    """
    prof = Path(PROFILE_DIR)
    for name in ("lockfile", "SingletonLock", "SingletonCookie", "SingletonSocket"):
        f = prof / name
        try:
            if f.exists() or f.is_symlink():
                f.unlink()
        except OSError:
            pass


def kill_orphan_browsers() -> int:
    """结束上次异常退出遗留的、还占着 xprofile 的浏览器进程。"""
    import os as _os
    import subprocess

    if _os.name != "nt":
        return 0
    ps = ("Get-CimInstance Win32_Process -Filter \"Name='chrome.exe'\" | "
          "Where-Object { $_.CommandLine -like '*xprofile*' } | "
          "ForEach-Object { $_.ProcessId }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                           capture_output=True, text=True, timeout=25)
        pids = [x.strip() for x in (r.stdout or "").split() if x.strip().isdigit()]
    except Exception:  # noqa: BLE001
        return 0
    n = 0
    for pid in pids:
        try:
            subprocess.run(["taskkill", "/PID", pid, "/F"], capture_output=True, timeout=10)
            n += 1
        except Exception:  # noqa: BLE001
            pass
    return n


_SIDEBAR_JS = (
    "() => {"
    " const a = document.querySelector('a[data-testid=\"AppTabBar_Profile_Link\"]');"
    " return a ? (a.getAttribute('href') || '') : '';"
    "}"
)


def _self_from_page(page, wait: float = 12.0) -> dict:
    """在已登录的页面里读出自己的资料（昵称 / @ / 头像 / 粉丝数）。

    X 的 1.1 资料接口（verify_credentials / users/show / account/settings）现在全 404，
    所以只能走页面：先到首页从侧边栏「个人资料」按钮拿到自己的 @，
    再打开主页截 UserByScreenName 的 GraphQL 响应。
    """
    info: dict = {}
    try:
        if "x.com/home" not in (page.url or ""):
            page.goto("https://x.com/home", wait_until="domcontentloaded", timeout=25000)
        sn = ""
        end = time.time() + wait
        while time.time() < end and not sn:
            try:
                sn = str(page.evaluate(_SIDEBAR_JS) or "")
            except Exception:  # noqa: BLE001
                sn = ""
            sn = sn.strip().lstrip("/").split("?")[0]
            if not sn:
                try:
                    page.wait_for_timeout(700)
                except Exception:  # noqa: BLE001
                    break
        if not sn:
            return info
        info["screen_name"] = sn

        box: dict = {}

        def on_resp(resp) -> None:
            u = resp.url or ""
            if "/i/api/graphql/" in u and "UserByScreenName" in u:
                try:
                    box.setdefault("d", resp.json())
                except Exception:  # noqa: BLE001
                    pass

        page.on("response", on_resp)
        end = time.time() + max(6.0, wait)
        try:
            page.goto(f"https://x.com/{sn}", wait_until="domcontentloaded", timeout=30000)
        except Exception:  # noqa: BLE001
            pass
        while time.time() < end and "d" not in box:
            try:
                page.wait_for_timeout(400)
            except Exception:  # noqa: BLE001
                break
        d = box.get("d") or {}
        r = (((d.get("data") or {}).get("user") or {}).get("result")) or {}
        lg = r.get("legacy") or {}
        core = r.get("core") or {}
        av = r.get("avatar") or {}
        rc = r.get("relationship_counts") or {}
        name = core.get("name") or lg.get("name") or ""
        avatar = av.get("image_url") or lg.get("profile_image_url_https") or ""
        if name:
            info["name"] = name
        if avatar:
            info["avatar"] = avatar.replace("_normal", "_200x200")
        followers = rc.get("followers") or lg.get("followers_count")
        if followers:
            info["followers"] = followers
        fwing = rc.get("following") or lg.get("friends_count")
        if fwing:
            info["following"] = fwing
    except Exception:  # noqa: BLE001
        pass
    return info


def self_profile(proxy: str = "", wait: float = 12.0) -> dict:
    """单独开一次无头浏览器，抓自己的资料并落盘。只在缺资料时调（约 15 秒）。"""
    from playwright.sync_api import sync_playwright

    info: dict = {}
    exe = pf._chromium_exe()
    with _BROWSER_LOCK, sync_playwright() as pw:
        kw = {"headless": True,
              "args": ["--mute-audio", "--disable-blink-features=AutomationControlled"]}
        if exe:
            kw["executable_path"] = exe
        kw["user_data_dir"] = str(BASE_DIR / "xprofile")
        if proxy:
            kw["proxy"] = {"server": proxy}
        ctx = pw.chromium.launch_persistent_context(**kw)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            info = _self_from_page(page, wait=wait)
        finally:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
    if info:
        _save_user(info)
        _USER.update(info)
    return info


def _my_uid() -> str:
    """从 twid Cookie 里取自己的用户 ID（形如 u=123456）。"""
    try:
        twid = urlparse.unquote(_cookies().get("twid", ""))
        return twid.replace("u=", "").strip()
    except Exception:  # noqa: BLE001
        return ""


def me(force: bool = False, assume_valid: bool = False) -> dict:
    """确认登录态。

    X 已经把 verify_credentials / users/show 下线（404），所以拿「关注列表」当活体检测。
    但 X 本身的 1.1 接口也在陆续上线/下线，404 和 429 经常只是**瞬时抖动**
    （尤其是刚切过节点）——不能因为一次 404 就把用户判定成"未登录"。
    判定顺序：关注列表 → 关注 ID → 本地资料兜底（标 stale）。
    """
    if _USER and not force:
        return _USER
    prof = _load_user()
    users: list[dict] = []
    ids: list[int] = []
    errs: list[str] = []

    try:
        d = call("friends/list.json", {"count": "20", "cursor": "-1", "skip_status": "true"})
        users = d.get("users") or []
    except Exception as exc:  # noqa: BLE001
        errs.append(str(exc))

    if not users:                      # 关注列表拿不到，退一步只用 ID 判活
        try:
            d2 = call("friends/ids.json", {"count": "20"})
            ids = d2.get("ids") or []
        except Exception as exc:  # noqa: BLE001
            errs.append(str(exc))

    if not users and not ids:
        # 只有 401/403 才是真的掉登录；404/429/超时/连不上都是 X 或节点抽风
        dead = any("登录已失效" in e for e in errs)
        if not dead and assume_valid:
            # 刚扫码登录拿到的 Cookie：接口抽风也不能把人判成失败
            _USER.update({
                "uid": _my_uid(), "name": "", "screen_name": "", "following": 0,
                "followers": 0, "avatar": "", "sample": [], "stale": True,
                "msg": "登录态已保存，但 X 接口暂时读不到资料（不影响下载，稍后会自动补）",
            })
            return _USER
        if dead or not (prof.get("screen_name") or prof.get("name")):
            raise RuntimeError("；".join(errs)[:160] or "X 接口异常")
        # 有本地资料 → Cookie 还在，先按已登录显示，界面上标注「接口异常」
        _USER.update({
            "uid": _my_uid(),
            "name": prof.get("name") or "",
            "screen_name": prof.get("screen_name") or "",
            "following": prof.get("following") or 0,
            "followers": prof.get("followers") or 0,
            "avatar": prof.get("avatar") or "",
            "sample": [],
            "stale": True,
            "msg": "X 接口暂时异常（" + (errs[0][:60] if errs else "无返回") + "），登录态按本地资料认定",
        })
        return _USER

    _USER.update({
        "uid": _my_uid(),
        "name": prof.get("name") or "",
        "screen_name": prof.get("screen_name") or "",
        "following": prof.get("following") or (len(users) if users else len(ids)),
        "followers": prof.get("followers") or 0,
        "avatar": prof.get("avatar") or "",
        "sample": [u.get("screen_name") for u in users[:3]],
        "stale": False,
        "msg": "",
    })
    return _USER


def following(count: int = 50, cursor: str = "") -> dict:
    """关注列表（1.1 接口，按关注顺序）。"""
    d = call("friends/list.json", {
        "count": max(20, min(200, count)),
        "cursor": cursor or "-1",
        "skip_status": "true",
        "include_user_entities": "false",
    })
    users = []
    for u in d.get("users") or []:
        sn = u.get("screen_name") or ""
        if not sn:
            continue
        users.append({
            "id": str(u.get("id_str") or u.get("id") or ""),
            "name": u.get("name") or sn,
            "screen_name": sn,
            "avatar": (u.get("profile_image_url_https") or "").replace("_normal", "_200x200"),
            "verified": bool(u.get("verified")),
            "followers": u.get("followers_count") or 0,
            "desc": (u.get("description") or "").replace("\n", " ")[:60],
        })
    # 现在的返回是 next_cursor_str（老的 cursors 字典已去掉）
    nxt = str(d.get("next_cursor_str") or d.get("next_cursor") or "")
    if nxt in ("", "0", "-1"):
        nxt = ""
    total = d.get("total_count") or _load_user().get("following") or len(users)
    return {"users": users, "next": nxt, "total": total}


def _orig_url(u: str) -> str:
    """把 pbs.twimg.com 的图片地址改成「原图」。

    坑：如果原地址已经带了 ?format=jpg&name=small，直接再拼 &name=orig 是没用的，
    X 会取第一个 name 参数，结果下回来还是小图。所以先把 name= 全删掉再设。
    """
    if not u:
        return u
    base, _, query = u.partition("?")
    params = [p for p in query.split("&") if p and not p.startswith("name=")]
    params.append("name=orig")
    return base + "?" + "&".join(params)


def _parse_tweets_from_gql(d: dict) -> list[dict]:
    """从 GraphQL 的 UserTweets 响应里抠出推文（含媒体）。"""
    out: list[dict] = []
    try:
        instructions = (((d.get("data") or {}).get("user") or {}).get("result") or {})
        tl = instructions.get("timeline_v2") or instructions.get("timeline") or {}
        tl = tl.get("timeline") or tl          # X 现在是 data.user.result.timeline.timeline
        for ins in tl.get("instructions") or []:
            for entry in ins.get("entries") or []:
                r = (((entry.get("content") or {}).get("itemContent") or {})
                     .get("tweet_results") or {}).get("result") or {}
                tw = r.get("tweet") or r
                legacy = tw.get("legacy") or {}
                if not legacy:
                    continue
                tid = legacy.get("id_str") or tw.get("rest_id") or ""
                if not tid:
                    continue
                media = ((legacy.get("extended_entities") or {}).get("media")
                         or (legacy.get("entities") or {}).get("media") or [])
                cover, kind, variants = "", "image", []
                images: list[str] = []
                best_video = ""
                vid_res, vw, vh = "", 0, 0
                for m in media:
                    if not isinstance(m, dict):
                        continue
                    mu = m.get("media_url_https") or ""
                    if mu:
                        cover = cover or mu
                    if m.get("type") == "photo":
                        if mu:
                            images.append(_orig_url(mu))
                    elif m.get("type") in ("video", "animated_gif"):
                        kind = "video"
                        vs = [v for v in ((m.get("video_info") or {}).get("variants") or [])
                              if isinstance(v, dict) and v.get("url")]
                        variants = [v["url"] for v in vs]
                        mp4 = [v for v in vs
                               if (v.get("content_type") == "video/mp4"
                                   or ".mp4" in (v.get("url") or ""))]
                        def _score(v):
                            u = v.get("url") or ""
                            mm = re.search(r"/(\d{2,5})x(\d{2,5})/", u)
                            w, h = (int(mm.group(1)), int(mm.group(2))) if mm else (0, 0)
                            return (w * h, int(v.get("bitrate") or 0))

                        mp4.sort(key=_score, reverse=True)
                        if mp4 and not best_video:
                            best_video = mp4[0]["url"]
                            mm = re.search(r"/(\d{2,5})x(\d{2,5})/", best_video)
                            if mm:
                                vw, vh = int(mm.group(1)), int(mm.group(2))
                                short = min(vw, vh)          # 竖屏也按短边叫法
                                vid_res = ("4K" if short >= 2160 else
                                           "2K" if short >= 1440 else
                                           "%dp" % short if short else "")
                if not cover:
                    continue
                text = (legacy.get("full_text") or "").strip()
                out.append({
                    "id": tid,
                    "title": re.sub(r"\s+", " ", text)[:80],
                    "desc": text[:200],
                    "cover": cover,
                    "kind": kind,
                    "variants": variants,
                    "images": images,
                    "video": best_video,
                    "vres": vid_res,
                    "vwidth": vw,
                    "vheight": vh,
                    "media": len(media),
                    "url": f"https://x.com/i/status/{tid}",
                })
    except Exception:  # noqa: BLE001
        return out
    return out


def _scroll_until_end(page, got: list, on_tick, max_items: int, budget: float,
                      should_stop=None) -> str:
    """一直往下滚，直到 X 不再返回新推文。

    返回结束原因：end（真的到底了）/ time（到时间上限）/ cap（到条数上限）/ cancel（用户取消）。
    """
    t_end = time.time() + budget
    last = len(got)
    stall = 0
    rounds = 0
    reason = "end"
    while True:
        if should_stop and should_stop():
            reason = "cancel"
            break
        if time.time() >= t_end:
            reason = "time"
            break
        if len(got) >= max_items:
            reason = "cap"
            break
        # 一条都没抓到时不敢判定结束（大号首屏可能十几秒才回），多给它几轮
        if stall >= (4 if got else 12):
            reason = "end"
            break
        try:
            page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
        except Exception:  # noqa: BLE001
            break
        page.wait_for_timeout(1600)
        rounds += 1
        if len(got) > last:
            last = len(got)
            stall = 0
            if on_tick:
                try:
                    on_tick(len(got), list(got))
                except Exception:  # noqa: BLE001
                    pass
        else:
            stall += 1
        if rounds % 5 == 0:          # 页面自己说没了就提前收工
            try:
                txt = page.evaluate("() => (document.body.innerText || '').slice(-800)")
            except Exception:  # noqa: BLE001
                txt = ""
            if any(k in (txt or "") for k in ("没有更多", "You're all caught up",
                                              "You’re all caught up", "已经没有更多")):
                break
    if on_tick:
        try:
            on_tick(len(got), list(got))
        except Exception:  # noqa: BLE001
            pass
    return reason


def user_media_via_browser(screen_name: str, proxy: str = "", wait: float = 6.0,
                           all_items: bool = False, on_tick=None,
                           max_items: int = 900, budget: float = 300.0,
                           should_stop=None, meta: dict | None = None) -> list[dict]:
    """用已登录的浏览器打开该作者主页，抓它自己发出的 UserTweets 响应。

    时间线接口已被 X 下线、embed 又限流，这是目前最稳的拿法。

    all_items=True 时一直往下滚，直到连续 3 轮都没有新内容（≈到底了），
    中途每滚一轮回调一次 on_tick(条数)，调用方就能边抓边显示。
    """
    from playwright.sync_api import sync_playwright

    got: list[dict] = []
    profile = PROFILE_DIR
    exe = pf._chromium_exe()
    with _BROWSER_LOCK:
        _clear_profile_lock()
    with _BROWSER_LOCK, sync_playwright() as pw:
        kw = {"headless": True, "args": ["--mute-audio", "--disable-blink-features=AutomationControlled"]}
        if exe:
            kw["executable_path"] = exe
        kw["user_data_dir"] = profile
        if proxy:
            kw["proxy"] = {"server": proxy}
        ctx = pw.chromium.launch_persistent_context(**kw)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()

            def on_resp(resp) -> None:
                u = resp.url or ""
                if "/i/api/graphql/" not in u:
                    return
                # X 的操作名会变：UserTweets → UserOriginalsTimeline / UserMedia …
                if not any(k in u for k in ("UserTweets", "UserOriginalsTimeline", "UserMedia")):
                    return
                try:
                    d = resp.json()
                except Exception:  # noqa: BLE001
                    return
                for it in _parse_tweets_from_gql(d or {}):
                    if not any(x["id"] == it["id"] for x in got):
                        got.append(it)

            page.on("response", on_resp)
            page.goto(f"https://x.com/{screen_name}", wait_until="domcontentloaded", timeout=45000)
            end = time.time() + wait
            while time.time() < end and len(got) < 10:
                page.wait_for_timeout(400)

            if all_items:
                reason = _scroll_until_end(page, got, on_tick, max_items, budget, should_stop)
                if not got:            # 偶发空响应（X 抽一下）：重载一次再试，别直接报 0 条
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                        page.wait_for_timeout(5000)
                        reason = _scroll_until_end(page, got, on_tick, max_items,
                                                   max(60.0, budget / 2), should_stop)
                    except Exception:  # noqa: BLE001
                        pass
                if meta is not None:
                    meta["reason"] = reason
            else:
                # 首屏只给 1~2 条时不代表他没内容，多半是还没往下滚 —— 补两次滚动
                for _ in range(2):
                    if len(got) >= 8:
                        break
                    try:
                        page.evaluate("() => window.scrollTo(0, document.body.scrollHeight)")
                    except Exception:  # noqa: BLE001
                        break
                    page.wait_for_timeout(2200)
        finally:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
    return got


def user_timeline(screen_name: str, count: int = 20, proxy: str = "",
                  all_items: bool = False, on_tick=None, should_stop=None) -> dict:
    """某人的作品。

    1.1 statuses/user_timeline 已被 X 下线（空对象），所以主路径是浏览器抓 GraphQL；
    没登录时才退到官方 embed（embed 必须有代理，而且只给最近约 20 条）。
    all_items=True → 一直滚到底，拿全部作品（可能上百条，几十秒到几分钟）。
    """
    px = proxy or _proxy()
    if has_login() and not all_items:
        for extra in ({"include_rts": "true", "exclude_replies": "false"},
                      {"include_rts": "false", "exclude_replies": "true"}):
            try:
                d = call("statuses/user_timeline.json", {
                    "screen_name": screen_name,
                    "count": max(5, min(50, count)),
                    "tweet_mode": "extended",
                    **extra,
                })
                items = _tweets_to_items(d if isinstance(d, list) else [])
                if items:
                    return {"items": items, "author": screen_name, "via": "api"}
            except Exception:  # noqa: BLE001
                continue
    browser_err = ""
    try:
        meta: dict = {}
        items = user_media_via_browser(screen_name, proxy=px, all_items=all_items,
                                       on_tick=on_tick, should_stop=should_stop,
                                       meta=meta)
        if items:
            return {"items": items, "author": screen_name, "via": "browser",
                    "all": bool(all_items), "complete": meta.get("reason") == "end",
                    "reason": meta.get("reason", "")}
    except Exception as exc:  # noqa: BLE001
        browser_err = str(exc)[:100]

    # 抓到 0 条：已登录时基本只剩「X 限流」或「该号只有转推」两种可能，
    # 这种时候再退 embed 只会抛一个误导性的错误，干脆老老实实返回空，让界面提示重试。
    if has_login():
        return {"items": [], "author": screen_name, "via": "browser",
                "note": browser_err or "读到 0 条（X 可能限流，或该账号只有转推）"}
    try:
        prof = pf.x_profile(screen_name, proxy=px)
        return {"items": prof.get("items") or [], "author": prof.get("author") or screen_name,
                "via": "embed"}
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(f"没登录 X，embed 兜底也失败了：{str(exc)[:80]}") from exc


def _tweets_to_items(tweets: list) -> list[dict]:
    items = []
    for t in tweets:
        tid = str(t.get("id_str") or t.get("id") or "")
        if not tid:
            continue
        media = (((t.get("extended_entities") or {}).get("media"))
                 or ((t.get("entities") or {}).get("media")) or [])
        text = (t.get("full_text") or t.get("text") or "").strip()
        user = t.get("user") or {}
        kinds = {m.get("type") for m in media if isinstance(m, dict)}
        cover = ""
        for m in media:
            if isinstance(m, dict):
                cover = m.get("media_url_https") or ""
                if cover:
                    break
        items.append({
            "id": tid,
            "title": re.sub(r"\s+", " ", text)[:80],
            "desc": text[:200],
            "cover": cover,
            "kind": "video" if "video" in kinds or "animated_gif" in kinds else "image",
            "media": len(media),
            "author": user.get("name") or user.get("screen_name") or "",
            "screen_name": user.get("screen_name") or "",
            "create_time": 0,
            "url": f"https://x.com/{user.get('screen_name') or '_'}/status/{tid}",
        })
    return items


def start_login(timeout: int = 240) -> dict:
    import threading

    if LOGIN_STATE.get("status") == "running":
        return {"status": "running", "msg": LOGIN_STATE.get("msg", "")}
    LOGIN_STATE.update(status="running", msg="正在打开浏览器…", ts=time.time())

    def tick(left: int) -> None:
        LOGIN_STATE["msg"] = f"请在弹出的窗口里登录 X（账号密码或已有会话），还剩 {left} 秒"

    def worker() -> None:
        try:
            ck = login_wait(timeout, on_tick=tick)
        except Exception as exc:  # noqa: BLE001
            LOGIN_STATE.update(status="fail", msg=f"登录失败：{str(exc)[:120]}", ts=time.time())
            return
        if not ck:
            LOGIN_STATE.update(status="fail", msg="没等到登录（窗口已关闭或超时）", ts=time.time())
            return
        save_cookies(ck)
        try:
            u = me(force=True, assume_valid=True)
        except Exception as exc:  # noqa: BLE001
            LOGIN_STATE.update(status="fail", msg=f"拿到 Cookie 但校验失败：{str(exc)[:100]}",
                               ts=time.time())
            return
        LOGIN_STATE.update(status="ok", msg=f"已登录 @{u.get('screen_name')}", ts=time.time())

    threading.Thread(target=worker, daemon=True).start()
    return {"status": "running", "msg": LOGIN_STATE["msg"]}
