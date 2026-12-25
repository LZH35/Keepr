#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""抖音无水印视频 / 图文下载器。

零第三方依赖：签名、参数自举、下载全部走 Python 标准库。

设计要点（均经 2026-09-29 实测，见 ../reference/endpoints.md）：

- 详情接口 ``/aweme/v1/web/aweme/detail/`` 受 Argus 保护，缺少 uifid 时
  返回 403 ``Blocked by ArgusSecurityPlugin Uifid Not Found``。
- 本工具因此自举三件套：``ttwid``（注册接口下发）、``msToken``（本地
  随机串）、``uifid``（本地随机 44 位大写 HEX）。平台只校验 uifid 的
  **格式**，不校验其真实性，故无需登录即可通过。
- 详情接口另需 ``a_bogus`` 与 ``x-secsdk-web-signature`` 两个签名，
  由 ``signing`` 模块计算；两个签名都把 UA 绑进摘要，改 UA 即签名失效。
- ``bit_rate[].play_addr`` 与 ``play_addr`` 返回的即是**无水印**源，
  ``download_addr`` 才是带水印版本 —— 本工具不使用后者。

用法示例::

    python douyin.py parse "7.22 复制打开抖音... https://v.douyin.com/xxxx/"
    python douyin.py info 7690016894669065499 --json
    python douyin.py download https://www.douyin.com/video/7690016894669065499 -o ./out
    python douyin.py download -f links.txt -o ./out --jobs 3 --quality 1080
"""

from __future__ import annotations

import argparse
import json
import os
import random
import re
import ssl
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib.parse import urlencode
from urllib import request as urlrequest

sys.path.insert(0, str(Path(__file__).resolve().parent))

from signing import USERAGENT, DouYinParams  # noqa: E402

__version__ = "1.1.0"

# ---------------------------------------------------------------- 常量

DOMAIN = "https://www.douyin.com/"
DETAIL_API = f"{DOMAIN}aweme/v1/web/aweme/detail/"
HOT_LIST_API = f"{DOMAIN}aweme/v1/web/hot/search/list/"
HOT_VIDEO_API = f"{DOMAIN}aweme/v1/web/hot/search/video/list/"
TTWID_API = "https://ttwid.bytedance.com/ttwid/union/register/"
DEFAULT_REFERER = f"{DOMAIN}?recommend=1"

# 与签名绑定的 UA 只有一份，任何请求头都必须用它
UA = USERAGENT

# 抖音网页端的固定业务参数，缺项会被风控识别为异常客户端
BASE_PARAMS: dict[str, str] = {
    "device_platform": "webapp",
    "aid": "6383",
    "channel": "channel_pc_web",
    "update_version_code": "170400",
    "pc_client_type": "1",
    "pc_libra_divert": "Mac",
    "support_h265": "1",
    "support_dash": "1",
    "version_code": "290100",
    "version_name": "29.1.0",
    "cookie_enabled": "true",
    "screen_width": "1536",
    "screen_height": "864",
    "browser_language": "zh-CN",
    "browser_platform": "MacIntel",
    "browser_name": "Chrome",
    "browser_version": "146.0.0.0",
    "browser_online": "true",
    "engine_name": "Blink",
    "engine_version": "146.0.0.0",
    "os_name": "Mac OS",
    "os_version": "10.15.7",
    "cpu_core_num": "16",
    "device_memory": "8",
    "platform": "PC",
    "downlink": "10",
    "effective_type": "4g",
    "round_trip_time": "200",
}

TTWID_BODY = (
    b'{"region":"cn","aid":1768,"needFid":false,"service":"www.ixigua.com",'
    b'"migrate_info":{"ticket":"","source":"node"},'
    b'"cbUrlProtocol":"https","union":true}'
)

URL_RE = re.compile(r"https?://[^\s\"'<>\\^`{|}，。；！？、【】《》]+")
ID_RE = re.compile(r"(?<!\d)(\d{19})(?!\d)")
DOUYIN_URL_RE = re.compile(
    r"https?://(?:[\w-]+\.)*(?:douyin\.com|iesdouyin\.com)(?::\d+)?/", re.I
)
# Windows 与 POSIX 都不接受的字符，另加控制字符
ILLEGAL_NAME_RE = re.compile(r'[\\/:*?"<>|\x00-\x1f]')
_ALNUM = "0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
# 进度条只在交互终端刷帧；被重定向到文件时改印一行汇总
_PROGRESS_ENABLED = sys.stderr.isatty()


class DouyinError(Exception):
    """本工具抛出的所有业务异常"""


class ParseError(DouyinError):
    """输入里找不到可用的作品标识"""


class BlockedError(DouyinError):
    """被风控拦截（403 / Argus）"""


class DownloadError(DouyinError):
    """媒体文件下载失败"""


# ---------------------------------------------------------------- 输入解析


def random_ms_token(size: int = 156) -> str:
    """本地生成 msToken。

    平台只把它当设备指纹的一部分，不校验内容真实性，因此随机串即可用。
    """
    return "".join(random.choice(_ALNUM) for _ in range(size))


def random_uifid(size: int = 44) -> str:
    """本地生成 uifid。

    实测平台校验的是格式：大写 HEX 且长度不少于 38 位。长度 32 会返回
    ``Validate Error``，40/44 位通过，此处取 44 位留余量。
    """
    return "".join(random.choice("0123456789ABCDEF") for _ in range(size))


def safe_filename(text: str, limit: int = 40) -> str:
    """清洗为可跨平台落盘的文件名片段。

    默认上限 40 个字符：中文按 UTF-8 每字 3 字节，60 字加上作品 ID 与前缀
    就逼近 Windows 的 255 字节上限，容易在长路径下静默失败。
    """
    cleaned = ILLEGAL_NAME_RE.sub("", (text or "").replace("\n", " ")).strip()
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" .。，,、")
    if len(cleaned) > limit:
        cleaned = cleaned[:limit].rstrip()
    return cleaned


def clamp_bytes(text: str, limit: int = 200) -> str:
    """按 UTF-8 字节数截断，且不切出半个汉字。

    macOS / Linux 的文件名上限是 255 **字节**（不是字符），一个汉字占 3 字节，
    所以中文名按字符截会远超上限；Windows 是 255 字符，反而更宽松。
    """
    if len(text.encode("utf-8")) <= limit:
        return text
    out, n = [], 0
    for ch in text:
        n += len(ch.encode("utf-8"))
        if n > limit:
            break
        out.append(ch)
    return "".join(out).rstrip(" .")


def stem_name(stem: str, limit: int = 200) -> str:
    """作品名的最终落盘形态：洗掉非法字符，再按字节截断。

    注意别在这里用 safe_filename 的默认 40 字上限 —— 「文案_2026-11-17 01.07」
    的文案本身就可能 60 字，一刀切会把结尾的时间戳整段砍掉。
    """
    return clamp_bytes(safe_filename(stem, 10000), limit)


# ---------------------------------------------------------------- 传输层


@dataclass
class Media:
    """一个作品的下载计划"""

    aweme_id: str
    kind: str = "video"  # video | images | unknown
    desc: str = ""
    author: str = ""
    duration_ms: int = 0
    create_time: int = 0
    video_urls: list[str] = field(default_factory=list)
    quality: str = ""
    width: int = 0
    height: int = 0
    bit_rate: int = 0
    data_size: int = 0          # 该档位文件的字节数（接口带的，估体积用）
    image_urls: list[str] = field(default_factory=list)
    # 实况图（live photo）的动态轨，与 image_urls 一一对应：没有动图的那张是空列表。
    # 每个元素给全候选地址（同一段视频有多个 CDN 域名），下载时逐个兜底。
    image_lives: list[list[str]] = field(default_factory=list)
    music_url: str = ""
    music_title: str = ""
    cover_url: str = ""
    raw: dict = field(default_factory=dict, repr=False)

    def to_dict(self) -> dict:
        # 直链列表只给下载器用，别塞进 CLI 的 JSON 输出（几十条长 URL 很难看）
        out = {k: v for k, v in self.__dict__.items() if k not in ("raw", "image_lives")}
        out["live_count"] = sum(1 for x in self.image_lives if x)
        return out


_CONN_DROP_KEYS = (
    "RemoteDisconnected", "Remote end closed", "ConnectionReset",
    "Connection reset", "Connection aborted", "BrokenPipe",
    "EOF occurred in violation", "Connection refused", "Network is unreachable",
)


def is_conn_drop(exc: BaseException) -> bool:
    """连接被对端直接掐断（RST / 空响应关闭）。

    抖音风控除了返回 444 / 空 body，还经常直接把 TCP 连接断掉，Python 侧看到的是
    ``Remote end closed connection without response``。这种失败以前被当成普通异常，
    不会触发换出口，用户只能看到一句读不懂的报错；按风控同样处理才合理。
    """
    t = f"{type(exc).__name__}: {exc}"
    return any(k in t for k in _CONN_DROP_KEYS)


class Client:
    """带签名与参数自举的抖音 HTTP 客户端"""

    def __init__(
        self,
        *,
        cookie: str = "",
        proxy: str | None = None,
        timeout: float = 20.0,
        retries: int = 3,
        insecure: bool = False,
        ttwid: str = "",
        uifid: str = "",
        ms_token: str = "",
        verbose: bool = False,
    ) -> None:
        self.timeout = timeout
        self.retries = max(1, retries)
        self.verbose = verbose
        self.user_cookie = cookie.strip()
        self.proxy = proxy
        self.signer = DouYinParams()

        self.ttwid = ttwid or ""
        self.uifid = uifid or random_uifid()
        self.ms_token = ms_token or random_ms_token()
        self._user_cookie_has_ttwid = "ttwid=" in self.user_cookie
        self._user_cookie_has_uifid = "uifid=" in self.user_cookie

        if insecure:
            self.ctx: ssl.SSLContext | None = ssl._create_unverified_context()
        else:
            self.ctx = ssl.create_default_context()

        # 外部可以挂一个「被风控」回调：返回 True 表示已经换过出口，值得立刻重试
        self.on_block = None
        self._build_opener()

    def _build_opener(self) -> None:
        handlers: list[urlrequest.BaseHandler] = []
        if self.proxy:
            handlers.append(urlrequest.ProxyHandler({"http": self.proxy, "https": self.proxy}))
        else:
            handlers.append(urlrequest.ProxyHandler({}))
        if self.ctx is not None:
            handlers.append(urlrequest.HTTPSHandler(context=self.ctx))
        self.opener = urlrequest.build_opener(*handlers)

    def set_proxy(self, proxy: str | None) -> None:
        """运行时换出口（空串/None = 直连）：只重建 opener，Cookie、签名、TLS 上下文都不动。"""
        proxy = (proxy or "").strip() or None
        if proxy == self.proxy:
            return
        self.proxy = proxy
        self._build_opener()

    # -------------------------------------------------- 参数自举

    def bootstrap(self) -> None:
        """补齐 ttwid。msToken / uifid 已由构造函数本地生成。"""
        if self.ttwid or self._user_cookie_has_ttwid:
            return
        req = urlrequest.Request(
            TTWID_API,
            data=TTWID_BODY,
            headers={
                "Content-Type": "application/json",
                "User-Agent": UA,
                "Referer": DEFAULT_REFERER,
            },
            method="POST",
        )
        try:
            with self.opener.open(req, timeout=self.timeout) as resp:
                for raw in resp.headers.get_all("Set-Cookie") or []:
                    if "ttwid=" in raw:
                        self.ttwid = raw.split("ttwid=", 1)[1].split(";")[0]
                        break
        except Exception as exc:  # noqa: BLE001 - 拿不到就退化，不阻断主流程
            self._log(f"ttwid 获取失败（不影响多数接口）：{type(exc).__name__}")
            return
        if not self.ttwid:
            self._log("ttwid 响应中未找到 Cookie，已跳过")

    def _log(self, message: str) -> None:
        if self.verbose:
            print(f"[*] {message}", file=sys.stderr)

    def cookie_header(self) -> str:
        """用户 Cookie 优先，缺失的身份参数用本地生成的补齐"""
        parts: list[str] = []
        if self.user_cookie:
            parts.append(self.user_cookie.rstrip("; "))
        if self.ttwid and not self._user_cookie_has_ttwid:
            parts.append(f"ttwid={self.ttwid}")
        if self.uifid and not self._user_cookie_has_uifid:
            parts.append(f"uifid={self.uifid}")
        return "; ".join(parts)

    # -------------------------------------------------- 请求

    def headers(self, referer: str = DEFAULT_REFERER) -> dict[str, str]:
        hdr = {
            "User-Agent": UA,
            "Accept": "*/*",
            "Referer": referer,
            "uifid": self.uifid,
        }
        cookie = self.cookie_header()
        if cookie:
            hdr["Cookie"] = cookie
        return hdr

    def signed_query(self, url: str, params: dict) -> str:
        """拼装并签名 query。

        ``uifid`` 与 ``msToken`` 必须进入被签名的 query：前者是受保护接口
        触发 WebSign 的依据（缺失时平台回 403 ``Uifid Not Found``），
        后者参与 a_bogus 摘要。两者都放在业务参数之前，保持与浏览器
        一致的字段顺序。
        """
        merged = {
            **BASE_PARAMS,
            "uifid": self.uifid,
            "msToken": self.ms_token,
            **params,
        }
        return self.signer.sign_url(url, merged, None, "GET", user_agent=UA)

    def get_json(self, url: str, params: dict, referer: str = DEFAULT_REFERER) -> dict:
        """带重试的签名 JSON 请求。

        签名每次重算：a_bogus 内含时间戳，重放旧签名会被判为异常。
        被风控（403 / ArgusSecurityPlugin / 空响应）时先问一次 ``on_block``
        —— 上层可以借这次机会换出口（例如改走代理节点），换完立刻重试。
        """
        last: Exception | None = None
        blocked = False
        switched = False
        for attempt in range(1, self.retries + 1):
            query = self.signed_query(url, params)
            target = f"{url}?{query}"
            if self.verbose:
                self._log(f"GET {url} (第 {attempt} 次)")
            try:
                req = urlrequest.Request(target, headers=self.headers(referer))
                with self.opener.open(req, timeout=self.timeout) as resp:
                    body = resp.read()
            except urlerror.HTTPError as exc:
                body = exc.read()
                text = body.decode("utf-8", "ignore").strip()
                if exc.code in (403, 444) or "ArgusSecurityPlugin" in text or "Access Denied" in text:
                    blocked = True
                    last = BlockedError(
                        f"被风控拦截（HTTP {exc.code}）：{text[:120]}\n"
                        "建议：加 --cookie 传入浏览器 Cookie，或稍后重试。"
                    )
                else:
                    last = DouyinError(f"HTTP {exc.code}: {text[:120]}")
            except Exception as exc:  # noqa: BLE001
                last = exc
                # 连接被直接断开也算风控：换一次出口往往就通了，不然重试同一出口没意义
                if is_conn_drop(exc):
                    blocked = True
            else:
                if not body:
                    blocked = True
                    last = DouyinError("响应体为空（平台静默拒绝，通常是风控）")
                else:
                    try:
                        return json.loads(body.decode("utf-8"))
                    except json.JSONDecodeError as exc:
                        last = DouyinError(f"响应不是 JSON：{body[:120]!r}")
            # 风控兜底：交给外部换一次出口（比如切到代理节点）后立刻重试，不等 sleep
            if blocked and not switched and self.on_block is not None:
                switched = True
                try:
                    if self.on_block(str(last)):
                        blocked = False
                        continue
                except Exception:  # noqa: BLE001
                    pass
            if attempt < self.retries:
                time.sleep(min(2 ** (attempt - 1), 5))
        if isinstance(last, BlockedError):
            raise last
        if last is not None and is_conn_drop(last):
            raise BlockedError(
                "抖音把连接直接断开了 —— 当前网络出口被拦截。换个出口再试："
                "直连被拦就切到节点，已经在节点上就切回直连、或换一个节点。"
            )
        raise DouyinError(f"请求失败：{last}")

    def post_form_json(self, url: str, params: dict, form: dict,
                       referer: str = DEFAULT_REFERER) -> dict:
        """POST 表单 + 签名。收藏列表（listcollection）只认 POST，GET 会 404。

        a_bogus 要把表单体一起算进去（signer 的 data 参数），所以不能拿 GET 的签名凑。
        """
        last: Exception | None = None
        blocked = False
        switched = False
        body = urlencode(form)
        for attempt in range(1, self.retries + 1):
            merged = {
                **BASE_PARAMS,
                "uifid": self.uifid,
                "msToken": self.ms_token,
                **params,
            }
            query = self.signer.sign_url(url, merged, form, "POST", user_agent=UA,
                                         ms_token=self.ms_token)
            hdr = self.headers(referer)
            hdr["Content-Type"] = "application/x-www-form-urlencoded"
            if self.verbose:
                self._log(f"POST {url} (第 {attempt} 次)")
            try:
                req = urlrequest.Request(f"{url}?{query}", data=body.encode(),
                                         headers=hdr, method="POST")
                with self.opener.open(req, timeout=self.timeout) as resp:
                    raw = resp.read()
            except urlerror.HTTPError as exc:
                raw = exc.read()
                text = raw.decode("utf-8", "ignore").strip()
                if exc.code in (403, 444) or "ArgusSecurityPlugin" in text or "Access Denied" in text:
                    blocked = True
                    last = BlockedError(f"被风控拦截（HTTP {exc.code}）：{text[:120]}")
                else:
                    last = DouyinError(f"HTTP {exc.code}: {text[:120]}")
            except Exception as exc:  # noqa: BLE001
                last = exc
                if is_conn_drop(exc):
                    blocked = True
            else:
                if not raw:
                    blocked = True
                    last = DouyinError("响应体为空（平台静默拒绝，通常是风控）")
                else:
                    try:
                        return json.loads(raw.decode("utf-8", "ignore"))
                    except ValueError:
                        last = DouyinError(f"响应不是 JSON：{raw[:120]!r}")
            if blocked and not switched and self.on_block is not None:
                switched = True
                try:
                    if self.on_block(str(last)):
                        blocked = False
                        continue
                except Exception:  # noqa: BLE001
                    pass
            if attempt < self.retries:
                time.sleep(min(2 ** (attempt - 1), 5))
        if isinstance(last, BlockedError):
            raise last
        raise DouyinError(f"请求失败：{last}")

    # -------------------------------------------------- 短链与 ID

    def expand(self, url: str) -> str:
        """跟随重定向，把 v.douyin.com 短链还原为最终地址"""
        try:
            req = urlrequest.Request(url, headers=self.headers(), method="GET")
            with self.opener.open(req, timeout=self.timeout) as resp:
                return resp.geturl()
        except urlerror.HTTPError as exc:
            # 部分短链直接返回 3xx/4xx，Location 里仍带目标
            location = exc.headers.get("Location") if exc.headers else None
            return location or url
        except Exception as exc:  # noqa: BLE001
            self._log(f"短链展开失败 {url}：{type(exc).__name__}")
            return url

    # -------------------------------------------------- 下载

    def download(
        self,
        urls: list[str],
        dest: Path,
        *,
        resume: bool = True,
        label: str = "",
    ) -> int:
        """流式下载，落 ``.part`` 再改名；支持断点续传与多源兜底。

        Returns:
            实际写盘的字节数。
        """
        urls = [u for u in urls if u]
        if not urls:
            raise DownloadError("没有可用的下载地址")

        part = dest.with_name(dest.name + ".part")
        part.parent.mkdir(parents=True, exist_ok=True)

        last: Exception | None = None
        for url in urls:
            # 同一条地址连断两次才换源：CDN 偶发掐连接（Remote end closed）很常见
            for attempt in range(2):
                offset = part.stat().st_size if resume and part.exists() else 0
                remote = 0
                if offset:
                    # 续传前先对一次远端长度。.part 比远端还大就一定 416；
                    # 正好一样大说明上次已经下完、只是改名那步失败（杀软占住文件）。
                    remote = self._probe_size(url)
                    if remote and offset == remote:
                        self._log(f"发现完整的 .part（{remote} 字节），不用重下，直接收尾")
                        self._replace(part, dest)
                        return remote
                    if remote and offset > remote:
                        self._log(f"本地 .part（{offset} 字节）比远端（{remote} 字节）还大，"
                                  f"多半是换了码率的源，删掉从头下")
                        try:
                            part.unlink()
                        except OSError:
                            pass
                        offset = 0
                try:
                    # 只有视频源需要分段（图片源本来就跑满带宽，多探一次反而多一个请求）
                    if not offset and label == "视频" and self.SEG_MAX > 1:
                        total = remote or self._probe_size(url)
                        if self.SEG_MIN <= total <= self.SEG_MEM_MAX:
                            written = self._stream_multi(url, part, label, total)
                        else:
                            written = self._stream(url, part, 0, label)
                    else:
                        written = self._stream(url, part, offset, label)
                except Exception as exc:  # noqa: BLE001 - 换下一个源 / 下一条连接重试
                    last = exc
                    self._log(f"下载源失败（{type(exc).__name__}）"
                              f"{'，重开连接再试' if attempt == 0 else '，换下一个源'}：{url[:60]}")
                    if attempt == 0:
                        time.sleep(0.6)
                    continue
                self._replace(part, dest)
                return written
        raise DownloadError(f"全部下载源均失败：{last}")

    SEG_MIN = 1500 * 1024   # 小于这个大小不值当拆段
    # 2 段就够了：同一个 12.6 MB 视频实测单连接 5.0 MB/s、2 段 14.2、4 段 14.6、6 段 15.0，
    # 从 2 段往上几乎不再长。而批量下载时是 5 个作品并行，每多一段就多一条并发连接
    # （4 段×5 作品=20 条），连接一多 CDN 反而开始限速。2 段×5 作品=10 条，稳。
    SEG_MAX = 2

    def _probe_size(self, url: str) -> int:
        """用 Range 探一次总大小。返回 0 表示这个源不支持分段。"""
        hdr = self.headers()
        hdr["Accept"] = "*/*"
        hdr["Range"] = "bytes=0-0"
        try:
            with self.opener.open(urlrequest.Request(url, headers=hdr),
                                  timeout=self.timeout) as resp:
                if getattr(resp, "status", 200) != 206:
                    return 0
                cr = resp.headers.get("Content-Range") or ""
                if "/" not in cr:
                    return 0
                try:
                    return int(cr.rsplit("/", 1)[1])
                except ValueError:
                    return 0
        except Exception:  # noqa: BLE001
            return 0

    SEG_MEM_MAX = 48 * 1024 * 1024   # 再大就单连接，别把内存吃满

    def _stream_multi(self, url: str, part: Path, label: str, total: int) -> int:
        """多连接分段下载 —— 各段**先收在内存**，全部到齐再一次性写盘。

        实测抖音视频源对**单连接**限速很死（0.1~0.4 MB/s），而图片源能跑到 3~8 MB/s，
        所以「越下越慢」多半不是网络掉了，而是排在后面的视频源单体限速。拆几段并行
        下载能快好几倍；这些请求只打 CDN 静态文件、不碰需要签名的接口，不会招风控。

        为什么不用 ``.seg`` 临时文件：合并完就要删它们，而删除这一步在某些带文件
        防护的环境（沙箱 / 企业终端管控 / 部分杀软）会被拦下来，整个下载线程就挂死
        在那儿 —— 表现是「下一半突然不动了」。全部收在内存里就没有删除动作，
        顺带还省掉「写两遍盘」（先写 seg，再读出来拼）。占用上限见 ``SEG_MEM_MAX``。
        """
        n = max(2, min(self.SEG_MAX, total // self.SEG_MIN))
        step = -(-total // n)          # 向上取整
        bufs: list[bytearray] = [bytearray() for _ in range(n)]
        started = time.time()

        def fetch(i: int) -> None:
            a = i * step
            b = min(total, a + step)
            if a >= b:
                return
            hdr = self.headers()
            hdr["Accept"] = "*/*"
            hdr["Range"] = f"bytes={a}-{b - 1}"
            buf = bufs[i]
            with self.opener.open(urlrequest.Request(url, headers=hdr),
                                  timeout=max(self.timeout, 45)) as resp:
                if getattr(resp, "status", 200) != 206:
                    raise DownloadError("CDN 不支持分段下载")
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > step + 262144:
                        raise DownloadError("分段返回的字节数超了，CDN 可能忽略了 Range")

        try:
            with ThreadPoolExecutor(max_workers=n) as pool:
                for f in [pool.submit(fetch, i) for i in range(n)]:
                    f.result()
        except Exception as exc:  # noqa: BLE001
            raise DownloadError(f"分段下载失败：{exc}") from exc

        got = sum(len(b) for b in bufs)
        if got != total:
            raise DownloadError(f"分段下载不完整（{got}/{total} 字节）")

        # 按序拼成完整文件（只写一次盘）
        with part.open("wb") as out:
            for buf in bufs:
                out.write(buf)
        del bufs
        if not _PROGRESS_ENABLED:
            el = max(time.time() - started, 1e-6)
            print(f"    {label[:28]:<28} {got / 1048576:.1f} MB "
                  f"{got / 1048576 / el:.1f} MB/s（{n} 段）", file=sys.stderr, flush=True)
        return got

    @staticmethod
    def _replace(part: Path, dest: Path, tries: int = 8) -> None:
        """把 .part 改名成正式文件。

        Windows 上杀毒软件/索引服务会短暂占住刚写完的文件（WinError 32），
        直接 replace 会失败；退避重试几次基本都能过。
        """
        for i in range(tries):
            try:
                part.replace(dest)
                return
            except OSError as exc:
                if i == tries - 1:
                    raise DownloadError(
                        f"文件被占用，改名失败（{exc}）：可能有杀毒软件正在扫描，"
                        f"或另一个下载任务在写同一个文件") from exc
                time.sleep(0.15 * (i + 1))

    def _stream(self, url: str, part: Path, offset: int, label: str) -> int:
        hdr = self.headers()
        hdr["Accept"] = "*/*"
        if offset:
            hdr["Range"] = f"bytes={offset}-"
        req = urlrequest.Request(url, headers=hdr)
        try:
            resp = self.opener.open(req, timeout=self.timeout)
        except urlerror.HTTPError as exc:
            if exc.code != 416 or not offset:
                raise
            # 416 = Range 起点超过文件长度。两种来路：
            #   ① .part 正好是完整文件（上次改名那步失败留下的）→ 一个字节都不用重下
            #   ② .part 比远端还大（换了码率的源）→ 只能删掉从头来
            total = 0
            cr = (exc.headers.get("Content-Range") if exc.headers else "") or ""
            m = re.search(r"/\s*(\d+)\s*$", cr)
            if m:
                total = int(m.group(1))
            if total and offset == total:
                self._log(f"续传位置正好等于文件长度（{total} 字节），.part 已完整，直接收尾")
                return offset
            self._log(f"续传位置（{offset} 字节）超过文件长度（{total or '未知'}），删掉 .part 从头下")
            try:
                part.unlink()
            except OSError:
                pass
            return self._stream(url, part, 0, label)
        with resp:
            status = getattr(resp, "status", 200)
            if status == 200 and offset:
                # 服务端忽略了 Range，只能从头写，否则文件会拼接出错
                offset = 0
            total = 0
            raw_len = resp.headers.get("Content-Length")
            if raw_len and raw_len.isdigit():
                total = int(raw_len) + offset
            mode = "ab" if offset else "wb"
            done = offset
            written = 0
            started = time.time()
            with part.open(mode) as fh:
                while True:
                    chunk = resp.read(262144)
                    if not chunk:
                        break
                    fh.write(chunk)
                    done += len(chunk)
                    written += len(chunk)
                    self._progress(label, done, total, started)
            self._progress(label, done, total, started, final=True)
            if not _PROGRESS_ENABLED:
                speed = written / max(time.time() - started, 1e-6) / 1048576
                print(f"    {label[:28]:<28} {written / 1048576:.1f} MB "
                      f"{speed:.1f} MB/s", file=sys.stderr, flush=True)
        if written == 0 and offset == 0:
            # 0 字节的空 .part 留着只会让下次误判成「已下了一部分」，直接清掉
            try:
                part.unlink()
            except OSError:
                pass
            raise DownloadError("响应为空")
        return written

    @staticmethod
    def _progress(label: str, done: int, total: int, started: float, final: bool = False) -> None:
        # 非 TTY（管道 / 采集日志）下不刷回车帧，只留一行汇总，否则日志被撑爆
        if not _PROGRESS_ENABLED:
            return
        elapsed = max(time.time() - started, 1e-6)
        speed = done / elapsed / 1048576
        if total:
            pct = done / total * 100
            bar = f"{done / 1048576:.1f}/{total / 1048576:.1f} MB ({pct:.1f}%)"
        else:
            bar = f"{done / 1048576:.1f} MB"
        end = "\n" if final else "\r"
        print(f"    {label[:28]:<28} {bar} {speed:.1f} MB/s", end=end, file=sys.stderr, flush=True)


# ---------------------------------------------------------------- 作品解析


def extract_ids(text: str, client: Client | None = None, *, expand: bool = True) -> list[str]:
    """从分享文本里抽出全部作品 ID，保持出现顺序并去重。

    处理两类来源：文本里直接出现的 URL / 纯 ID；以及需要跟随重定向才能
    拿到 ID 的短链。
    """
    found: list[str] = []
    seen: set[str] = set()

    def push(value: str) -> None:
        if value and value not in seen:
            seen.add(value)
            found.append(value)

    pool = text
    if expand and client is not None:
        expanded: list[str] = []
        for url in URL_RE.findall(text):
            if DOUYIN_URL_RE.match(url) and not ID_RE.search(url):
                final = client.expand(url)
                if final != url:
                    expanded.append(final)
        if expanded:
            pool = text + " " + " ".join(expanded)

    for match in ID_RE.finditer(pool):
        push(match.group(1))
    return found


def parse_media(detail: dict, quality: str = "best") -> Media:
    """把 aweme_detail 转成下载计划"""
    aweme_id = str(detail.get("aweme_id") or "")
    author = ((detail.get("author") or {}).get("nickname") or "").strip()
    media = Media(
        aweme_id=aweme_id,
        desc=(detail.get("desc") or "").strip(),
        author=author,
        duration_ms=int((detail.get("video") or {}).get("duration") or 0),
        create_time=int(detail.get("create_time") or 0),
    )
    video = detail.get("video") or {}
    images = detail.get("images") or []

    if images:
        media.kind = "images"
        for item in images:
            # 优先官方「无水印下载」地址；多数图文没有这个字段，退回 url_list 末位。
            # url_list 的 tplv 模板是原尺寸 + q75 压缩，去掉压缩参数会 403，
            # 所以这就是网页端能拿到的最高画质（无水印、原尺寸）。
            best = ""
            for key in ("watermark_free_download_url_list", "url_list"):
                urls = [u for u in (item.get(key) or []) if u]
                if urls:
                    best = urls[-1]
                    break
            # 实况图：每张图可能挂一段 1~3 秒的动态视频（live_photo_type=1 + video）。
            # play_addr 是源档（实测 bit_rate 里只有一档，尺寸与它一致），
            # play_addr_h264 作为兜底地址附加在后面。
            lv = item.get("video") or {}
            live: list[str] = []
            for key in ("play_addr", "play_addr_h264", "play_addr_lowbr"):
                live += [u for u in ((lv.get(key) or {}).get("url_list") or []) if u]
            live = list(dict.fromkeys(live))
            if best:
                media.image_urls.append(best)
                media.image_lives.append(live)
            elif live:
                # 只有动态轨没有静帧的极端情况：把首帧当图，也让它对齐
                media.image_urls.append("")
                media.image_lives.append(live)
    elif video:
        media.kind = "video"
        media.video_urls, info = choose_video(video, quality)
        media.quality = info.get("gear_name", "")
        media.width = info.get("width", 0)
        media.height = info.get("height", 0)
        media.bit_rate = info.get("bit_rate", 0)
        media.data_size = int(info.get("data_size") or 0)

    music = detail.get("music") or {}
    if music:
        music_urls = (music.get("play_url") or {}).get("url_list") or []
        media.music_url = next((u for u in music_urls if u), "")
        media.music_title = (music.get("title") or "").strip()
    cover = (video.get("cover") or {}).get("url_list") or []
    media.cover_url = next((u for u in cover if u), "")
    media.raw = detail
    return media


def _height_of(entry: dict) -> int:
    addr = entry.get("play_addr") or {}
    return int(addr.get("height") or entry.get("height") or 0)


def _width_of(entry: dict) -> int:
    addr = entry.get("play_addr") or {}
    return int(addr.get("width") or entry.get("width") or 0)


_GEAR_LABEL_RE = re.compile(r"(\d{3,4})")


def gear_label(entry: dict) -> int:
    """档位的**标称**短边，抖音自己的口径。

    必须优先读 ``gear_name`` 里的数字，而不是几何尺寸，原因有二：

    1. 两者会打架。竖屏作品的 ``low_540_0`` 实际是 576x1024 —— 按 9:16
       取整后短边是 576，但平台自己叫它 540。用几何值匹配会对不上用户
       输入的 「540」。
    2. 竖屏与横屏的 ``height`` 含义相反。竖屏 1080P 是 1080x1920，
       ``height``=1920；横屏 1080P 是 1920x1080，``height``=1080。
       按 ``height`` 匹配会让同一个 ``--quality 1080`` 在竖屏上落空。

    ``gear_name`` 覆盖 ``normal_1080_0`` / ``low_540_0`` / ``1080_1_1`` /
    ``adapt_low_540_0`` 等全部实测形态；读不到数字才退回几何短边。
    """
    match = _GEAR_LABEL_RE.search(str(entry.get("gear_name") or ""))
    if match:
        return int(match.group(1))
    sides = [v for v in (_width_of(entry), _height_of(entry)) if v]
    return min(sides) if sides else 0


def _by_bitrate(entry: dict) -> tuple[int, int]:
    return int(entry.get("bit_rate") or 0), gear_label(entry)


def _short_side(entry: dict) -> int:
    """档位的短边像素。用真实的 play_addr 宽高，没给再退回档位标称值。"""
    w, h = _width_of(entry), _height_of(entry)
    if w and h:
        return min(w, h)
    return gear_label(entry)


def _by_quality(entry: dict) -> tuple[int, int, int]:
    """画质优先：**码率优先**，码率相同再比分辨率（像素数）。

    实测抖音的档位里有一部分「省流档」：
      - adapt_lowest_1080_1：1080x1920 但只有 0.27~1.2 Mbps（画面糊）
      - normal_720_0：720x1280 却有 0.8~2.1 Mbps（更清晰）
    只按分辨率会选到「分辨率高但码率极低、实际更糊」的档；
    按码率排则能选到同一视频里码率最高的那档（通常也是最清晰的那档）。
    """
    return int(entry.get("bit_rate") or 0), _pixels(entry), gear_label(entry)


def _pixels(entry: dict) -> int:
    """档位的像素总数（宽×高）。没给尺寸时用档位标称短边估算。"""
    w, h = _width_of(entry), _height_of(entry)
    if w and h:
        return w * h
    side = gear_label(entry)
    return side * side * 9 // 16 if side else 0


def choose_video(video: dict, quality: str = "best") -> tuple[list[str], dict]:
    """挑清晰度，返回 (候选地址列表, 所选档位信息)。

    候选地址给全，下载时逐个兜底 —— 同一档位的多个 CDN 域名可用性会波动。
    """
    gears = [
        g for g in (video.get("bit_rate") or [])
        if (g.get("play_addr") or {}).get("url_list")
    ]
    spec = (quality or "best").strip().lower()

    # 「xxx-h264」= 只要 H.264/AVC 档（兼容老播放器和剪辑软件），
    # 这里先把编码不是 H.264 的档剔掉，再按前面的规则挑；剔完为空就退回全部档。
    if spec.endswith("-h264"):
        spec = spec[:-5] or "best"
        avc = [g for g in gears if not g.get("is_h265") and not g.get("is_bytevc1")]
        if avc:
            gears = avc

    if not gears:
        # 没有 bit_rate 列表时退回 play_addr（本身即无水印源）
        urls = [u for u in ((video.get("play_addr") or {}).get("url_list") or []) if u]
        return urls, {
            "gear_name": "play_addr",
            "width": int(video.get("width") or 0),
            "height": int(video.get("height") or 0),
            "bit_rate": 0,
            "data_size": int((video.get("play_addr") or {}).get("data_size") or 0),
        }

    if spec in ("best", "auto", ""):
        chosen = max(gears, key=_by_quality)
    elif spec == "small":
        chosen = min(gears, key=_by_bitrate)
    elif spec == "normal":
        pool = [
            g for g in gears
            if str(g.get("gear_name", "")).startswith("normal_")
        ] or gears
        chosen = max(pool, key=_by_bitrate)
    else:
        target = int(re.sub(r"\D", "", spec) or 0)
        if not target:
            chosen = max(gears, key=_by_quality)
        else:
            exact = [g for g in gears if gear_label(g) == target]
            if exact:
                chosen = max(exact, key=_by_bitrate)
            else:
                lower = [g for g in gears if 0 < gear_label(g) < target]
                if lower:
                    # 没有精确档位就取不超过目标的最大档
                    best = max(gear_label(g) for g in lower)
                    chosen = max((g for g in lower if gear_label(g) == best),
                                 key=_by_bitrate)
                else:
                    # 目标低于全部档位时给最小档，而不是硬塞一个高码率文件
                    smallest = min(gear_label(g) for g in gears if gear_label(g))
                    chosen = min((g for g in gears if gear_label(g) == smallest),
                                 key=_by_bitrate)

    return list((chosen.get("play_addr") or {}).get("url_list") or []), {
        "gear_name": chosen.get("gear_name", ""),
        "width": _width_of(chosen),
        "height": _height_of(chosen),
        "bit_rate": int(chosen.get("bit_rate") or 0),
        "data_size": int((chosen.get("play_addr") or {}).get("data_size") or 0),
    }


# ---------------------------------------------------------------- 任务执行


def fetch_media(client: Client, aweme_id: str, quality: str = "best") -> Media:
    data = client.get_json(
        DETAIL_API,
        {"aweme_id": aweme_id},
        referer=f"{DOMAIN}video/{aweme_id}",
    )
    if data.get("status_code") not in (0, None):
        raise DouyinError(
            f"{aweme_id} 接口返回 status_code={data.get('status_code')} "
            f"{data.get('status_msg') or ''}".strip()
        )
    detail = data.get("aweme_detail")
    if not detail:
        raise DouyinError(
            f"{aweme_id} 未取到作品详情（可能已删除、仅粉丝可见或需要 Cookie）"
        )
    return parse_media(detail, quality)


def fetch_hot_words(
    client: Client,
    count: int = 5,
    skip: Sequence[str] = (),
) -> list[dict]:
    """取热搜榜前若干条，返回 ``[{rank, word, sentence_id, hot_value}]``。

    ``skip`` 里的关键词命中热搜词就整条略过，再往下取，直到凑够 ``count`` 条。
    榜单首位常是置顶要闻，调用方可以用它把不需要的条目排除。
    """
    data = client.get_json(HOT_LIST_API, {}, referer=f"{DOMAIN}hot")
    words = (data.get("data") or {}).get("word_list") or []
    if not words:
        # 接口偶发降级为顶层 word_list
        words = data.get("word_list") or []
    picked: list[dict] = []
    for item in words:
        word = (item.get("word") or "").strip()
        sentence_id = item.get("sentence_id")
        if not word or not sentence_id:
            continue
        if any(key and key in word for key in skip):
            continue
        picked.append(
            {
                "rank": len(picked) + 1,
                "word": word,
                "sentence_id": str(sentence_id),
                "hot_value": int(item.get("hot_value") or 0),
            }
        )
        if len(picked) >= count:
            break
    return picked


def fetch_hot_aweme(client: Client, sentence_id: str, pick: int = 1) -> str:
    """取某条热搜下的第 ``pick`` 个作品 ID（榜单内按默认排序）"""
    pick = max(1, pick)
    data = client.get_json(
        HOT_VIDEO_API,
        {
            "sentence_id": str(sentence_id),
            "count": str(pick + 2),
            "offset": "0",
            "sort_type": "0",
            "hotword": "1",
        },
        referer=f"{DOMAIN}hot",
    )
    items = data.get("aweme_list") or []
    if len(items) < pick:
        raise DouyinError(
            f"该热搜下只有 {len(items)} 个作品，取不到第 {pick} 个"
        )
    aweme_id = items[pick - 1].get("aweme_id")
    if not aweme_id:
        raise DouyinError("热搜视频条目缺少 aweme_id")
    return str(aweme_id)


def save_media(
    client: Client,
    media: Media,
    outdir: Path,
    *,
    layout: str = "flat",
    quality: str = "best",
    with_music: bool = False,
    with_cover: bool = False,
    with_meta: bool = False,
    dry_run: bool = False,
    stem_override: str = "",
) -> dict:
    """落盘一个作品，返回结果摘要"""
    label = safe_filename(media.desc) or media.kind
    stem = stem_override or (f"{media.aweme_id}_{label}" if label and label != media.kind else media.aweme_id)
    target_dir = outdir / stem_name(stem) if layout == "dir" else outdir
    # 一个作品一个文件夹时，文件夹名已经带了文案+时间，里面的文件就不用再重复一遍
    inner = "" if layout == "dir" else stem
    result: dict = {
        "aweme_id": media.aweme_id,
        "kind": media.kind,
        "desc": media.desc,
        "author": media.author,
        "quality": media.quality,
        "height": media.height,
        "duration_ms": media.duration_ms,
        "files": [],
        "errors": [],
        "notes": [],
    }

    jobs: list[tuple[list[str], Path, str]] = []
    if media.kind == "video":
        if not media.video_urls:
            result["errors"].append("没有可用的视频地址")
        else:
            jobs.append((media.video_urls,
                         target_dir / f"{inner or 'video'}.mp4", "视频"))
    elif media.kind == "images":
        for idx, url in enumerate(media.image_urls, 1):
            if not url:
                continue
            ext = _ext_from_url(url, ".jpg")
            fname = f"{inner}_{idx:02d}{ext}" if inner else f"{idx:02d}{ext}"
            jobs.append(([url], target_dir / fname, f"图 {idx}"))
        # 实况图的动态轨：和静帧同序号落盘（01.jpeg + 01_live.mp4），
        # 命名里带 _live 是为了让图库/预览能把它认成「附属」而不是另一个作品。
        for idx, urls in enumerate(media.image_lives, 1):
            if not urls:
                continue
            fname = f"{inner}_{idx:02d}_live.mp4" if inner else f"{idx:02d}_live.mp4"
            jobs.append((urls, target_dir / fname, f"实况 {idx}"))
        result["live_count"] = sum(1 for x in media.image_lives if x)
    else:
        result["errors"].append("作品既没有视频也没有图集")

    if with_music:
        if media.music_url:
            jobs.append(([media.music_url],
                         target_dir / (f"{inner}.mp3" if inner else "原声.mp3"), "音乐"))
        else:
            # 大量作品（尤其带原声标签的）music.play_url.url_list 为空，
            # 这是平台侧不下发，不是本工具的失败
            result["notes"].append("平台未下发原声下载地址，已跳过音乐")
    if with_cover:
        if media.cover_url:
            ext = _ext_from_url(media.cover_url, ".jpg")
            fname = f"{inner}_cover{ext}" if inner else f"cover{ext}"
            jobs.append(([media.cover_url], target_dir / fname, "封面"))
        else:
            result["notes"].append("该作品没有封面图，已跳过")

    if dry_run:
        result["planned"] = [str(p) for _, p, _ in jobs]
        return result

    # 图集一次 2~9 张，以前是一张张串行，9 张就要等 9 个「请求往返 + 传完」。
    # 图片源本来就快（3~8 MB/s），瓶颈全在往返上，并发 3 张能把这部分压掉三分之二。
    # 视频不参与：它内部已经走多段下载，再叠并发会把连接数翻倍。
    def fetch_one(job_item: tuple[list[str], Path, str]):
        urls, dest, kind = job_item
        try:
            return dest, kind, client.download(urls, dest, label=kind), None
        except Exception as exc:  # noqa: BLE001
            return dest, kind, 0, exc

    if media.kind == "images" and len(jobs) > 2:
        with ThreadPoolExecutor(max_workers=min(3, len(jobs))) as pool:
            outs = list(pool.map(fetch_one, jobs))
    else:
        outs = [fetch_one(j) for j in jobs]

    for dest, kind, size, exc in outs:
        if exc is None:
            result["files"].append({"path": str(dest), "bytes": size})
        else:
            result["errors"].append(f"{kind} 下载失败：{exc}")

    if with_meta and not dry_run:
        meta_path = target_dir / f"{stem}.json"
        meta_path.parent.mkdir(parents=True, exist_ok=True)
        meta_path.write_text(
            json.dumps(media.raw, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        result["files"].append({"path": str(meta_path), "bytes": meta_path.stat().st_size})

    return result


def _ext_from_url(url: str, fallback: str) -> str:
    path = urlparse.urlparse(url).path
    _, ext = os.path.splitext(path)
    return ext if ext and len(ext) <= 5 else fallback


# ---------------------------------------------------------------- CLI


def add_common(parser: argparse.ArgumentParser, suffix: str) -> None:
    """给某一级解析器注册通用选项。

    两级解析器各用独立的 dest 后缀，因为 argparse 会用内层的默认值覆盖外层
    已解析出的结果。布尔开关尤其要小心 ``store_true``：它的默认值是 ``False``
    而不是 ``None``，会把「写在子命令前」的 ``--json`` 判定成未开启。因此这里
    统一用 ``store_const`` + ``default=None``，让「没传」与「传了 False」可区分。
    """
    flags = dict(action="store_const", const=True, default=None)
    group = parser.add_argument_group("通用选项")
    group.add_argument("--json", dest=f"json_{suffix}", **flags,
                       help="以 JSON 输出结果")
    group.add_argument("--cookie", dest=f"cookie_{suffix}", metavar="STR",
                       help="浏览器 Cookie 字符串（提高成功率、解锁受限作品）")
    group.add_argument("--cookie-file", dest=f"cookie_file_{suffix}", metavar="PATH",
                       help="从文件读取 Cookie")
    group.add_argument("--proxy", dest=f"proxy_{suffix}", metavar="URL",
                       help="HTTP(S) 代理，如 http://127.0.0.1:7890")
    group.add_argument("--timeout", type=float, dest=f"timeout_{suffix}", metavar="SEC",
                       help="单次请求超时秒数，默认 20")
    group.add_argument("--retries", type=int, dest=f"retries_{suffix}", metavar="N",
                       help="请求重试次数，默认 3")
    group.add_argument("--insecure", dest=f"insecure_{suffix}", **flags,
                       help="跳过 TLS 证书校验")
    group.add_argument("--ttwid", dest=f"ttwid_{suffix}", metavar="STR",
                       help="手动指定 ttwid，默认自动获取")
    group.add_argument("--uifid", dest=f"uifid_{suffix}", metavar="STR",
                       help="手动指定 uifid，默认本地随机生成")
    group.add_argument("-v", "--verbose", dest=f"verbose_{suffix}", **flags,
                       help="打印请求细节")
    group.add_argument("-q", "--quiet", dest=f"quiet_{suffix}", **flags,
                       help="只输出错误")


def opt(args: argparse.Namespace, name: str, default=None):
    """按「子命令优先，其次顶层」的顺序取值"""
    for suffix in ("sub", "top"):
        value = getattr(args, f"{name}_{suffix}", None)
        if value is not None:
            return value
    return default


def want_json(args: argparse.Namespace) -> bool:
    return bool(opt(args, "json", False))


def build_client(args: argparse.Namespace) -> Client:
    cookie = opt(args, "cookie") or ""
    cookie_file = opt(args, "cookie_file")
    if not cookie and cookie_file:
        path = Path(cookie_file).expanduser()
        if not path.is_file():
            raise DouyinError(f"Cookie 文件不存在：{path}")
        cookie = path.read_text(encoding="utf-8", errors="ignore").strip()
    env_cookie = os.environ.get("DOUYIN_COOKIE", "")
    client = Client(
        cookie=cookie or env_cookie,
        proxy=opt(args, "proxy") or None,
        timeout=float(opt(args, "timeout", 20.0) or 20.0),
        retries=int(opt(args, "retries", 3) or 3),
        insecure=bool(opt(args, "insecure", False)),
        ttwid=opt(args, "ttwid") or "",
        uifid=opt(args, "uifid") or "",
        verbose=bool(opt(args, "verbose", False)),
    )
    client.bootstrap()
    return client


def collect_inputs(args: argparse.Namespace, client: Client, *, expand: bool) -> list[str]:
    chunks: list[str] = list(getattr(args, "input", None) or [])
    file_arg = getattr(args, "file", None)
    if file_arg:
        path = Path(file_arg).expanduser()
        if not path.is_file():
            raise DouyinError(f"输入文件不存在：{path}")
        chunks.extend(
            line for line in path.read_text(encoding="utf-8", errors="ignore").splitlines()
        )
    ids: list[str] = []
    seen: set[str] = set()
    for chunk in chunks:
        for aweme_id in extract_ids(chunk, client, expand=expand):
            if aweme_id not in seen:
                seen.add(aweme_id)
                ids.append(aweme_id)
    return ids


def cmd_parse(args: argparse.Namespace) -> int:
    client = build_client(args)
    ids = collect_inputs(args, client, expand=not args.no_expand)
    if want_json(args):
        print(json.dumps({"count": len(ids), "aweme_ids": ids}, ensure_ascii=False))
    else:
        if not ids:
            print("未在输入中找到作品 ID", file=sys.stderr)
        for aweme_id in ids:
            print(aweme_id)
    return 0 if ids else 2


def cmd_info(args: argparse.Namespace) -> int:
    client = build_client(args)
    ids = collect_inputs(args, client, expand=True)
    if not ids:
        raise ParseError("未在输入中找到作品 ID")
    results = []
    for aweme_id in ids:
        media = fetch_media(client, aweme_id, args.quality)
        results.append(media.to_dict())
        if not want_json(args):
            print(f"作品 {media.aweme_id}  [{media.kind}]")
            print(f"  作者    {media.author}")
            print(f"  文案    {media.desc[:60]}")
            if media.kind == "video":
                print(f"  清晰度  {media.quality} {media.width}x{media.height} "
                      f"{media.bit_rate / 1000:.0f} kbps")
                print(f"  时长    {media.duration_ms / 1000:.1f}s")
                print(f"  直链    {media.video_urls[0][:100] if media.video_urls else '（无）'}")
            else:
                print(f"  图集    {len(media.image_urls)} 张")
            print()
    if want_json(args):
        print(json.dumps(results if len(results) > 1 else results[0],
                         ensure_ascii=False, indent=2))
    return 0


def run_download(
    client: Client,
    args: argparse.Namespace,
    ids: list[str],
    *,
    word_of: dict[str, str] | None = None,
) -> int:
    """下载一批作品 ID 并汇总结果。``word_of`` 用于把作品挂回来源热搜词。"""
    word_of = word_of or {}
    outdir = Path(args.out).expanduser()
    if not args.dry_run:
        outdir.mkdir(parents=True, exist_ok=True)

    quiet = bool(opt(args, "quiet", False))
    jobs = max(1, args.jobs)
    results: list[dict] = []

    def work(aweme_id: str) -> dict:
        try:
            media = fetch_media(client, aweme_id, args.quality)
        except Exception as exc:  # noqa: BLE001
            return {"aweme_id": aweme_id, "files": [], "errors": [str(exc)], "notes": []}
        if not quiet and not want_json(args):
            tag = f"[{word_of[aweme_id]}] " if aweme_id in word_of else ""
            print(f"\n→ {aweme_id}  {tag}{media.kind}  {safe_filename(media.desc)[:40]}")
        try:
            return save_media(
                client, media, outdir,
                layout=args.layout,
                quality=args.quality,
                with_music=args.music,
                with_cover=args.cover,
                with_meta=args.meta,
                dry_run=args.dry_run,
            )
        except Exception as exc:  # noqa: BLE001
            return {"aweme_id": aweme_id, "files": [], "errors": [str(exc)], "notes": []}

    if jobs > 1 and len(ids) > 1:
        with ThreadPoolExecutor(max_workers=jobs) as pool:
            futures = {pool.submit(work, i): i for i in ids}
            for future in as_completed(futures):
                results.append(future.result())
    else:
        results = [work(i) for i in ids]

    order = {aweme_id: index for index, aweme_id in enumerate(ids)}
    results.sort(key=lambda r: order.get(r["aweme_id"], 0))
    if word_of:
        for r in results:
            if r["aweme_id"] in word_of:
                r["hot_word"] = word_of[r["aweme_id"]]

    if args.dry_run:
        # 演练不落盘，按「计划是否生成」判定成败，否则全都会被算成失败
        failures = sum(1 for r in results if not r.get("planned"))
        ok = len(results) - failures
        partial = 0
    else:
        ok = sum(1 for r in results if r["files"] and not r["errors"])
        partial = sum(1 for r in results if r["files"] and r["errors"])
        failures = sum(1 for r in results if not r["files"])

    if want_json(args):
        print(json.dumps(
            {"total": len(results), "ok": ok, "partial": partial, "failed": failures,
             "results": results},
            ensure_ascii=False, indent=2,
        ))
    else:
        if args.dry_run:
            print(f"\n[dry-run] {len(results)} 个作品的下载计划：")
            for r in results:
                for path in r.get("planned", []):
                    print(f"  {path}")
            print(f"\n可选 {ok}，无计划 {failures}")
        else:
            total_bytes = sum(f["bytes"] for r in results for f in r["files"])
            print(f"\n完成：成功 {ok}，部分成功 {partial}，失败 {failures}"
                  f"，共落盘 {total_bytes / 1048576:.1f} MB")
        for r in results:
            for note in r.get("notes", []):
                print(f"  - {r['aweme_id']}: {note}")
            for err in r["errors"]:
                print(f"  ! {r['aweme_id']}: {err}", file=sys.stderr)

    if failures and not ok:
        return 2
    return 1 if (failures or partial) else 0


def cmd_download(args: argparse.Namespace) -> int:
    client = build_client(args)
    ids = collect_inputs(args, client, expand=True)
    if not ids:
        raise ParseError("未在输入中找到作品 ID")
    return run_download(client, args, ids)


def cmd_hot(args: argparse.Namespace) -> int:
    client = build_client(args)
    quiet = bool(opt(args, "quiet", False))
    words = fetch_hot_words(client, count=args.count, skip=tuple(args.skip or ()))
    if not words:
        raise DouyinError("热搜榜为空，或全部被 --skip 过滤掉了")

    if args.list_only:
        if want_json(args):
            print(json.dumps({"words": words}, ensure_ascii=False, indent=2))
        else:
            print(f"抖音热搜榜（前 {len(words)} 条）：")
            for w in words:
                print(f"  {w['rank']:>2}. {w['word']}   [热度 {w['hot_value']}]")
        return 0

    if not quiet and not want_json(args):
        print(f"热搜榜前 {len(words)} 条对应视频：")
    ids: list[str] = []
    word_of: dict[str, str] = {}
    for w in words:
        try:
            aweme_id = fetch_hot_aweme(client, w["sentence_id"], args.pick)
        except Exception as exc:  # noqa: BLE001
            print(f"  ! 热搜「{w['word']}」取视频失败：{exc}", file=sys.stderr)
            continue
        ids.append(aweme_id)
        word_of[aweme_id] = w["word"]
        if not quiet and not want_json(args):
            print(f"  {w['rank']:>2}. {w['word']}  ->  {aweme_id}")
    if not ids:
        raise DouyinError("没有从任何热搜取到作品")
    return run_download(client, args, ids, word_of=word_of)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="douyin.py",
        description="抖音无水印视频 / 图文下载器（零第三方依赖）",
        epilog="输入可以是分享口令、分享链接、作品 URL 或 19 位作品 ID，可混合多条。",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    add_common(parser, "top")

    sub = parser.add_subparsers(dest="command", required=True)

    def add(name: str, help_text: str, needs_input: bool = True):
        sp = sub.add_parser(name, help=help_text, description=help_text)
        add_common(sp, "sub")
        if needs_input:
            sp.add_argument("input", nargs="*", help="分享文本 / 链接 / 作品 ID")
            sp.add_argument("-f", "--file", metavar="PATH",
                            help="从文本文件逐行读取输入")
        return sp

    p_parse = add("parse", "只解析出作品 ID，不请求接口")
    p_parse.add_argument("--no-expand", action="store_true",
                         help="不跟随短链重定向（离线解析，可能解析不出 v.douyin.com）")
    p_parse.set_defaults(func=cmd_parse)

    p_info = add("info", "查看作品元信息与直链，不下载")
    p_info.add_argument("--quality", default="best",
                        help="选择清晰度：best / normal / small / 1080 / 720 / 540 / 480")
    p_info.set_defaults(func=cmd_info)

    def add_download_options(sp):
        """download 与 hot 共用的落盘选项"""
        sp.add_argument("-o", "--out", default="./douyin_downloads",
                        help="输出目录，默认 ./douyin_downloads")
        sp.add_argument("--quality", default="best",
                        help="清晰度：best / normal / small / 1080 / 720 / 540 / 480")
        sp.add_argument("--layout", choices=("flat", "dir"), default="flat",
                        help="flat=全部平铺；dir=每个作品一个目录")
        sp.add_argument("--music", action="store_true", help="同时下载原声 MP3")
        sp.add_argument("--cover", action="store_true", help="同时下载封面图")
        sp.add_argument("--meta", action="store_true", help="同时保存作品元数据 JSON")
        sp.add_argument("--jobs", type=int, default=1, help="并发作品数，默认 1")
        sp.add_argument("--dry-run", action="store_true", help="只打印下载计划")
        return sp

    p_dl = add_download_options(add("download", "下载视频 / 图集 / 封面 / 音乐"))
    p_dl.set_defaults(func=cmd_download)

    p_hot = add_download_options(
        add("hot", "取热搜榜，下载每条热搜下的代表视频", needs_input=False)
    )
    p_hot.add_argument("-n", "--count", type=int, default=5,
                       help="取榜单前几条，默认 5")
    p_hot.add_argument("--pick", type=int, default=1,
                       help="每条热搜取第几个作品，默认第 1 个")
    p_hot.add_argument("--skip", action="append", metavar="WORD",
                       help="热搜词命中该关键词就跳过，可重复传")
    p_hot.add_argument("--list-only", action="store_true",
                       help="只打印热搜榜，不下载")
    p_hot.set_defaults(func=cmd_hot)

    return parser


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        return args.func(args)
    except (DouyinError, ParseError) as exc:
        print(f"错误：{exc}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        print("\n已中断", file=sys.stderr)
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
