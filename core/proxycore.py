"""把 mihomo 内核当本地代理用：订阅 → 节点列表 → 切换 → 给 X 请求走代理。

不碰 FlClash 的私有协议（它 1053 端口是自有格式），直接内置一个标准 mihomo：
- 订阅用 proxy-providers 让内核自己去拉（UA 设成 clash.meta，拿 YAML）
- 节点/切换/测速走标准 Clash API（external-controller）
- 导出 mixed-port，供本项目所有请求使用
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import time
from pathlib import Path
from urllib import error as urlerror
from urllib import parse as urlparse
from urllib import request as urlrequest

BASE_DIR = Path(__file__).resolve().parent.parent
CORE_EXE = BASE_DIR / "core" / "bin" / "mihomo.exe"
PROXY_DIR = BASE_DIR / "proxy"
CONFIG_FILE = PROXY_DIR / "config.yaml"
SUB_FILE = PROXY_DIR / "sub.txt"
RUNTIME_FILE = PROXY_DIR / "runtime.json"

MIXED_PORT = 7899
API_PORT = 9099
GROUP = "X-PROXY"

# 机场配置里常夹着这种「信息占位」条目，不是真节点，列表里剔掉
_JUNK = ("剩余流量", "套餐到期", "到期时间", "官网", "订阅", "客服", "网址", "流量重置", "过期")
UA_CLASH = "clash.meta/1.19.33"

_ssl_ctx = ssl._create_unverified_context()


# ---------------------------------------------------------------- 工具

def _free_port(prefer: int) -> int:
    """优先用固定端口（方便用户记住），占用就随机。"""
    for p in (prefer, 0):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", p))
            return s.getsockname()[1]
        except OSError:
            continue
        finally:
            s.close()
    return prefer


def _http(method: str, url: str, body: dict | None = None, headers: dict | None = None,
          timeout: int = 15, proxy: str = "") -> tuple[int, bytes]:
    hdr = {"User-Agent": UA_CLASH, "Accept": "*/*"}
    hdr.update(headers or {})
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        hdr["Content-Type"] = "application/json"
    handlers = [urlrequest.HTTPSHandler(context=_ssl_ctx)]
    handlers.append(urlrequest.ProxyHandler({"http": proxy, "https": proxy} if proxy else {}))
    op = urlrequest.build_opener(*handlers)
    req = urlrequest.Request(url, data=data, headers=hdr, method=method)
    try:
        with op.open(req, timeout=timeout) as r:
            return r.status, r.read()
    except urlerror.HTTPError as exc:
        return exc.code, exc.read() or b""
    except Exception as exc:  # noqa: BLE001
        raise RuntimeError(str(exc)[:120]) from exc


# ---------------------------------------------------------------- 订阅解析（非 clash 格式的兜底）

def _b64fix(s: str) -> bytes:
    s = re.sub(r"\s+", "", s or "")
    s += "=" * (-len(s) % 4)
    return base64.b64decode(s)


def _link_to_proxy(link: str) -> dict | None:
    """把常见分享链接转成 mihomo 的 proxy 结构（只覆盖最常用的几种）。"""
    try:
        if link.startswith("vmess://"):
            raw = json.loads(_b64fix(link[8:]).decode("utf-8", "ignore"))
            return {
                "name": raw.get("ps") or f"vmess-{raw.get('id','')[:6]}",
                "type": "vmess", "server": raw.get("add"), "port": int(raw.get("port") or 443),
                "uuid": raw.get("id"), "alterId": int(raw.get("aid") or 0),
                "cipher": raw.get("scy") or "auto",
                "tls": str(raw.get("tls") or "") == "tls",
                "servername": raw.get("sni") or raw.get("host") or "",
                "network": raw.get("net") or "tcp",
                "ws-opts": ({"path": raw.get("path") or "/",
                             "headers": {"Host": raw.get("host") or ""}} if (raw.get("net") == "ws") else {}),
                "skip-cert-verify": True,
            }
        if link.startswith(("vless://", "trojan://")):
            u = urlparse.urlparse(link)
            q = dict(urlparse.parse_qsl(u.query))
            kind = "vless" if link.startswith("vless://") else "trojan"
            name = urlparse.unquote(u.fragment) or f"{kind}-{u.hostname}"
            p = {"name": name, "type": kind, "server": u.hostname,
                 "port": int(u.port or 443), "udp": True, "skip-cert-verify": True}
            if kind == "vless":
                p["uuid"] = urlparse.unquote(u.username or "")
                p["flow"] = q.get("flow", "")
            else:
                p["password"] = urlparse.unquote(u.username or "")
            net = q.get("type") or q.get("network") or "tcp"
            if net == "ws":
                p["network"] = "ws"
                p["ws-opts"] = {"path": q.get("path", "/"), "headers": {"Host": q.get("host", "")}}
            elif net == "grpc":
                p["network"] = "grpc"
                p["grpc-opts"] = {"grpc-service-name": q.get("serviceName", "")}
            if q.get("security") in ("tls", "reality") or kind == "trojan":
                p["tls"] = True
                p["servername"] = q.get("sni") or q.get("host") or ""
                if q.get("security") == "reality":
                    p["reality-opts"] = {"public-key": q.get("pbk", ""), "short-id": q.get("sid", "")}
                    p["client-fingerprint"] = q.get("fp", "chrome")
            return p
        if link.startswith("ss://"):
            rest = link[5:]
            name = ""
            if "#" in rest:
                rest, frag = rest.split("#", 1)
                name = urlparse.unquote(frag)
            rest = rest.split("?", 1)[0]
            if "@" in rest:
                head, hostport = rest.rsplit("@", 1)
                head = urlparse.unquote(head)
                if ":" in head:
                    method, pwd = head.split(":", 1)
                else:
                    dec = _b64fix(head).decode("utf-8", "ignore")
                    method, pwd = dec.split(":", 1)
                host, port = hostport.rsplit(":", 1)
            else:
                dec = _b64fix(rest).decode("utf-8", "ignore")
                cred, hostport = dec.rsplit("@", 1)
                method, pwd = cred.split(":", 1)
                host, port = hostport.rsplit(":", 1)
            return {"name": name or f"ss-{host}", "type": "ss", "server": host,
                    "port": int(port), "cipher": method, "password": pwd, "udp": True}
        if link.startswith(("hysteria2://", "hy2://")):
            u = urlparse.urlparse(link)
            q = dict(urlparse.parse_qsl(u.query))
            name = urlparse.unquote(u.fragment) or f"hy2-{u.hostname}"
            return {"name": name, "type": "hysteria2", "server": u.hostname,
                    "port": int(u.port or 443), "password": urlparse.unquote(u.username or ""),
                    "sni": q.get("sni") or "", "skip-cert-verify": True,
                    "obfs": q.get("obfs", ""), "obfs-password": q.get("obfs-password", "")}
        if link.startswith("tuic://"):
            u = urlparse.urlparse(link)
            q = dict(urlparse.parse_qsl(u.query))
            return {"name": urlparse.unquote(u.fragment) or f"tuic-{u.hostname}", "type": "tuic",
                    "server": u.hostname, "port": int(u.port or 443),
                    "uuid": urlparse.unquote(u.username or ""), "password": urlparse.unquote(u.password or ""),
                    "sni": q.get("sni") or "", "skip-cert-verify": True}
    except Exception:  # noqa: BLE001
        return None
    return None


def parse_share_links(text: str) -> list[dict]:
    """订阅是 base64 分享链接列表时，转成 proxies 数组。"""
    raw = text.strip()
    if "proxies:" not in raw and "://" not in raw:
        try:
            raw = _b64fix(raw).decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            return []
    out = []
    for line in raw.splitlines():
        line = line.strip()
        if "://" in line:
            p = _link_to_proxy(line)
            if p and p.get("server"):
                out.append(p)
    return out


# ---------------------------------------------------------------- 内核管理

class ProxyCore:
    def __init__(self) -> None:
        self.proc: subprocess.Popen | None = None
        self.api_port = API_PORT
        self.mixed_port = MIXED_PORT
        self.secret = ""
        self.sub_url = ""
        self._delay_cache: dict = {}      # {name: ms}
        self._delay_at = 0.0
        self.last_err = ""
        PROXY_DIR.mkdir(parents=True, exist_ok=True)
        self._ensure_geoip()
        self._load_runtime()
        if SUB_FILE.exists():
            try:
                self.sub_url = SUB_FILE.read_text(encoding="utf-8").strip()
            except OSError:
                self.sub_url = ""

    def _secret_from_config(self) -> str:
        try:
            for line in CONFIG_FILE.read_text(encoding="utf-8").splitlines():
                if line.startswith("secret:"):
                    return line.split(":", 1)[1].strip().strip('"')
        except OSError:
            pass
        return ""

    def _ensure_geoip(self) -> None:
        """内核缺 MMDB 会在启动时现下载（20 秒+）。本机有现成的就复制一份过去。"""
        dst = PROXY_DIR / "Country.mmdb"
        if dst.exists() and dst.stat().st_size > 1024:
            return
        for src in (BASE_DIR / "core" / "bin" / "Country.mmdb",
                    Path(r"D:/VMSSR/resources/libs/win32/Country.mmdb")):
            try:
                if src.is_file() and src.stat().st_size > 1024:
                    dst.write_bytes(src.read_bytes())
                    return
            except OSError:
                continue

    # ---- 运行态（让服务重启后还能接管已经在跑的内核）
    def _load_runtime(self) -> None:
        try:
            d = json.loads(RUNTIME_FILE.read_text(encoding="utf-8"))
            self.api_port = int(d.get("api_port") or API_PORT)
            self.mixed_port = int(d.get("mixed_port") or MIXED_PORT)
            self.secret = d.get("secret") or ""
            self.pid = int(d.get("pid") or 0)
        except Exception:  # noqa: BLE001
            self.pid = 0

    def _save_runtime(self) -> None:
        try:
            RUNTIME_FILE.write_text(json.dumps({
                "api_port": self.api_port, "mixed_port": self.mixed_port,
                "secret": self.secret,
                "pid": (self.proc.pid if self.proc else getattr(self, "pid", 0)),
            }), encoding="utf-8")
        except OSError:
            pass

    def _pid_alive(self, pid: int) -> bool:
        if not pid:
            return False
        try:
            import ctypes
            h = ctypes.windll.kernel32.OpenProcess(0x1000, False, pid)  # QUERY_LIMITED_INFORMATION
            if not h:
                return False
            code = ctypes.c_ulong()
            ctypes.windll.kernel32.GetExitCodeProcess(h, ctypes.byref(code))
            ctypes.windll.kernel32.CloseHandle(h)
            return code.value == 259  # STILL_ACTIVE
        except Exception:  # noqa: BLE001
            return False

    # ---- 状态
    def running(self) -> bool:
        if self.proc and self.proc.poll() is None:
            return True
        # 可能是上一个服务进程留下的内核：进程还在 + 接口能通就算活着
        if self._pid_alive(getattr(self, "pid", 0)) and self.secret:
            now = time.time()
            if now - getattr(self, "_probe_at", 0) < 2.0:
                return getattr(self, "_probe_ok", False)
            try:
                self.api("/version", timeout=2)
                self._probe_ok = True
            except Exception:  # noqa: BLE001
                self._probe_ok = False
            self._probe_at = now
            return self._probe_ok
        return False

    def api(self, path: str, method: str = "GET", body: dict | None = None, timeout: int = 15):
        if not self.secret:
            return None
        code, raw = _http(method, f"http://127.0.0.1:{self.api_port}{path}",
                          body=body, headers={"Authorization": f"Bearer {self.secret}"},
                          timeout=timeout, proxy="")
        if code >= 400:
            raise RuntimeError(f"内核接口 {code}: {raw[:120].decode('utf-8', 'ignore')}")
        return json.loads(raw.decode("utf-8", "ignore") or "{}")

    # ---- 配置
    def _write_config(self, extra_proxies: list[dict] | None = None,
                      provider: str = "http") -> None:
        lines = [
            f"mixed-port: {self.mixed_port}",
            "allow-lan: false",
            "mode: rule",
            "log-level: warning",
            "unified-delay: true",
            "tcp-concurrent: true",
            "find-process-mode: off",
            "ipv6: false",
            f"external-controller: 127.0.0.1:{self.api_port}",
            f'secret: "{self.secret}"',
            "dns:",
            "  enable: true",
            "  enhanced-mode: fake-ip",
            "  fake-ip-range: 198.18.0.1/16",
            "  use-hosts: false",
            # 明文 DNS 在国内会被污染（节点域名解析到假 IP → 全部超时），必须走 DoH
            "  nameserver:",
            "    - https://dns.alidns.com/dns-query",
            "    - https://doh.pub/dns-query",
            "  proxy-server-nameserver:",
            "    - https://dns.alidns.com/dns-query",
            "    - https://doh.pub/dns-query",
            "  fallback:",
            "    - https://doh.pub/dns-query",
            "  fallback-filter:",
            "    geoip: true",
            "    ipcidr:",
            "      - 240.0.0.0/4",
            "  default-nameserver:",
            "    - 223.5.5.5",
            "    - 119.29.29.29",
        ]
        if extra_proxies:
            lines.append("proxies:")
            for p in extra_proxies:
                lines.append(f"  - {json.dumps(p, ensure_ascii=False)}")
            lines.append("proxy-groups:")
            lines.append(f"  - name: {GROUP}")
            lines.append("    type: select")
            lines.append("    proxies:")
            for p in extra_proxies:
                lines.append(f'      - {json.dumps(p["name"], ensure_ascii=False)}')
        else:
            lines += ["proxy-providers:", "  sub:"]
            if provider == "file":
                lines += ["    type: file", "    path: ./sub.yaml"]
            else:
                lines += [
                    "    type: http",
                    f"    url: {self.sub_url}",
                    "    interval: 3600",
                    "    path: ./sub.yaml",
                    "    header:",
                    f"      User-Agent: [{UA_CLASH}]",
                ]
            lines += [
                "proxy-groups:",
                f"  - name: {GROUP}",
                "    type: select",
                "    use:",
                "      - sub",
            ]
        lines.append("rules:")
        lines.append(f"  - MATCH,{GROUP}")
        CONFIG_FILE.write_text("\n".join(lines) + "\n", encoding="utf-8")

    # ---- 启动/停止
    def start(self, write: bool = True) -> dict:
        if not CORE_EXE.is_file():
            raise RuntimeError(f"找不到内核：{CORE_EXE}")
        if self.running():
            return self.status()
        if getattr(self, "pid", 0):        # 记录里有个僵着的进程，先收掉
            try:
                import subprocess as sp
                sp.run(["taskkill", "/PID", str(self.pid), "/F"], capture_output=True, timeout=6)
            except Exception:  # noqa: BLE001
                pass
            self.pid = 0
        self.api_port = _free_port(API_PORT)
        self.mixed_port = _free_port(MIXED_PORT)
        if write or not CONFIG_FILE.exists():
            self.secret = secrets.token_hex(8)      # secret 必须和配置里写的一致
            self._write_config()
        elif not self.secret:
            self.secret = self._secret_from_config()
        log = PROXY_DIR / "core.log"
        self.proc = subprocess.Popen(
            [str(CORE_EXE), "-d", str(PROXY_DIR), "-f", str(CONFIG_FILE)],
            cwd=str(BASE_DIR), stdout=open(log, "ab"), stderr=subprocess.STDOUT,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        self.pid = self.proc.pid
        for _ in range(40):
            time.sleep(0.25)
            try:
                self.api("/version", timeout=2)
                self.last_err = ""
                self._save_runtime()
                return self.status()
            except Exception as exc:  # noqa: BLE001
                self.last_err = str(exc)[:120]
                if self.proc.poll() is not None:
                    break
        tail = ""
        try:
            tail = (PROXY_DIR / "core.log").read_text(encoding="utf-8", errors="ignore")[-400:]
        except OSError:
            pass
        self.stop()
        raise RuntimeError(f"内核启动失败：{self.last_err or tail or '未知原因'}")

    def restart(self) -> dict:
        """整个内核重启一遍。

        混合端口不响应（连接被瞬间重置 / SSL 握手直接失败）但 API 还活着时，
        换节点没用，只能把进程重启 —— 这是最后一道救命手段。
        """
        name = ""
        try:
            name = (self.nodes().get("selected") or "")
        except Exception:  # noqa: BLE001
            pass
        try:
            self.stop()
        except Exception:  # noqa: BLE001
            pass
        try:
            if getattr(self, "pid", 0):
                import subprocess as sp
                sp.run(["taskkill", "/PID", str(self.pid), "/F"],
                       capture_output=True, timeout=6)
        except Exception:  # noqa: BLE001
            pass
        self.proc = None
        self.pid = 0
        time.sleep(0.8)
        out = self.start()
        if name:
            try:
                self.select(name)
            except Exception:  # noqa: BLE001
                pass
        return out

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:  # noqa: BLE001
                try:
                    self.proc.kill()
                except Exception:  # noqa: BLE001
                    pass
        self.proc = None
        self.pid = 0
        try:
            RUNTIME_FILE.unlink()
        except OSError:
            pass

    # ---- 订阅
    def apply_sub(self, url: str) -> dict:
        url = (url or "").strip()
        if not url.startswith(("http://", "https://")):
            raise RuntimeError("订阅地址要以 http:// 或 https:// 开头")
        self.sub_url = url
        try:
            SUB_FILE.write_text(url, encoding="utf-8")
        except OSError:
            pass
        self.stop()

        # 先自己拉一次：能拉通才值得起内核，也顺便判断是不是 clash 格式
        try:
            code, raw = _http("GET", url, headers={"User-Agent": UA_CLASH}, timeout=25)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"订阅拉取失败：{exc}") from exc
        if code >= 400:
            raise RuntimeError(f"订阅拉取失败：HTTP {code}")
        text = raw.decode("utf-8", "ignore")
        body = raw
        try:
            import gzip
            if raw[:2] == b"\x1f\x8b":
                body = gzip.decompress(raw)
                text = body.decode("utf-8", "ignore")
        except Exception:  # noqa: BLE001
            pass

        clash_format = "proxies:" in text
        proxies = [] if clash_format else parse_share_links(text)
        if not clash_format and not proxies:
            raise RuntimeError("订阅内容既不是 Clash 配置，也解析不出常见分享链接（vmess/vless/trojan/ss/hysteria2）")

        self.secret = secrets.token_hex(8)
        if clash_format:
            # 已经是 Clash 配置：直接落盘，用 file provider 读它（不必让内核再拉一次）
            (PROXY_DIR / "sub.yaml").write_text(text, encoding="utf-8")
            self._write_config(provider="file")
        else:
            self._write_config(extra_proxies=proxies)

        self.api_port = _free_port(API_PORT)
        self.mixed_port = _free_port(MIXED_PORT)
        self.start(write=False)          # 配置刚写完，别让 start 再覆盖一次
        return self.status()

    def import_from_flclash(self) -> dict:
        """直接吃本机 FlClash 的节点配置（用户已经在用 FlClash，省得再找订阅链接）。"""
        import glob

        base = Path(os.environ.get("APPDATA") or "") / "com.follow" / "clash"
        cands = sorted(glob.glob(str(base / "profiles" / "*.yaml")), key=os.path.getmtime, reverse=True)
        if not cands:
            raise RuntimeError(f"没找到 FlClash 配置文件：{base / 'profiles'}")
        text = Path(cands[0]).read_text(encoding="utf-8", errors="ignore")
        if "proxies:" not in text:
            raise RuntimeError("这个 FlClash 配置里没有 proxies 段，导入不了")
        (PROXY_DIR / "sub.yaml").write_text(text, encoding="utf-8")
        self.sub_url = "flclash://local"
        try:
            SUB_FILE.write_text(self.sub_url, encoding="utf-8")   # 记住来源，重启后才知道是导入的
        except OSError:
            pass
        self.secret = secrets.token_hex(8)
        self.stop()
        self._write_config(provider="file")
        self.api_port = _free_port(API_PORT)
        self.mixed_port = _free_port(MIXED_PORT)
        self.start(write=False)
        return self.status()

    def refresh_sub(self) -> dict:
        if not self.sub_url:
            raise RuntimeError("还没有订阅地址")
        return self.apply_sub(self.sub_url)

    # ---- 节点
    def nodes(self) -> dict:
        if not self.running():
            return {"running": False, "nodes": [], "selected": "", "port": self.mixed_port}
        data = self.api("/proxies") or {}
        proxies = data.get("proxies") or {}
        grp = proxies.get(GROUP) or {}
        now = grp.get("now") or ""
        all_names = grp.get("all") or []
        # provider 里的节点在 /proxies 里可能只有名字，类型要从 /providers/proxies 补
        types: dict[str, str] = {}
        try:
            pv = self.api("/providers/proxies") or {}
            for prov in (pv.get("providers") or {}).values():
                for one in prov.get("proxies") or []:
                    if one.get("name"):
                        types[one["name"]] = one.get("type") or ""
        except Exception:  # noqa: BLE001
            pass

        out = []
        for name in all_names:
            info = proxies.get(name) or {}
            out.append({"name": name,
                        "type": info.get("type") or types.get(name) or "",
                        "now": name == now})
        if not out:  # 没有分组（比如配置里节点直接平铺）
            for name, info in proxies.items():
                if info.get("type") in ("Selector", "URLTest", "Fallback", "LoadBalance", "Relay", "Direct", "Reject"):
                    continue
                out.append({"name": name, "type": info.get("type") or "", "now": name == now})
        return {"running": True, "nodes": out, "selected": now,
                "port": self.mixed_port, "api": self.api_port}

    def select(self, name: str) -> dict:
        if not self.running():
            raise RuntimeError("内核没在运行，先加载订阅")
        self.api(f"/proxies/{GROUP}", method="PUT", body={"name": name})
        return self.nodes()

    def delay(self, name: str = "", url: str = "https://www.gstatic.com/generate_204",
              timeout: int = 5000) -> dict:
        """测延迟。

        provider 里的节点不在 /proxies 里（只有分组和内置项），所以单节点接口会 404；
        批量用 /group/{GROUP}/delay 一次拿全，单个就从批量结果里取。
        """
        if not self.running():
            return {}
        q = f"?url={urlparse.quote(url, safe='')}&timeout={timeout}"
        if not name:
            # 一次请求测全组（内核内部并发），测不到的补 -1，别让界面留空白
            try:
                res = self.api(f"/group/{GROUP}/delay{q}", timeout=timeout / 1000 + 25) or {}
                got = {k: (v if isinstance(v, int) else -1) for k, v in res.items()}
            except Exception:  # noqa: BLE001
                got = {}
            try:
                for n in self.nodes().get("nodes") or []:
                    got.setdefault(n["name"], -1)
            except Exception:  # noqa: BLE001
                pass
            self._delay_cache = dict(got)
            self._delay_at = time.time()
            return got
        try:
            d = self.api(f"/proxies/{urlparse.quote(name, safe='')}/delay{q}",
                         timeout=timeout / 1000 + 3)
            return {name: (d or {}).get("delay") or -1}
        except Exception:  # noqa: BLE001
            return {name: (self.delay("", url, timeout) or {}).get(name, -1)}

    def best_node(self) -> dict:
        """测一遍，自动切到最快的可用节点（X 首页几十个请求，慢节点会转圈到天荒地老）。"""
        if not self.running():
            raise RuntimeError("内核没在运行，先加载订阅")
        res = self.delay("") or {}
        ok = [(k, v) for k, v in res.items() if isinstance(v, int) and v > 0]
        if not ok:
            raise RuntimeError("没有可用节点：可能节点全挂了，或者当前网络受限")
        name, ms = min(ok, key=lambda x: x[1])
        self.select(name)
        return {"name": name, "delay": ms, "count": len(ok), "total": len(res)}

    def selected_delay(self, timeout: int = 4000) -> int:
        """当前节点的延迟；2 分钟内的测速结果直接复用，避免每次登录都重测。"""
        try:
            cur = self.nodes().get("selected") or ""
            if not cur:
                return -1
            if self._delay_cache and time.time() - self._delay_at < 120 and cur in self._delay_cache:
                return int(self._delay_cache.get(cur) or -1)
            d = self.delay(cur, timeout=timeout)
            return int(d.get(cur) or -1)
        except Exception:  # noqa: BLE001
            return -1

    def autostart(self) -> None:
        """上次用过的节点配置，服务起来时自动接上（不用每次手动点导入）。"""
        if self.running():
            return
        if not SUB_FILE.exists() and not (PROXY_DIR / "sub.yaml").exists():
            return
        try:
            if self.sub_url == "flclash://local":
                self.import_from_flclash()
            elif self.sub_url:
                self.start()                 # 直接复用上次写好的 config.yaml
        except Exception:  # noqa: BLE001
            pass

    def status(self) -> dict:
        return {"running": self.running(), "port": self.mixed_port, "api": self.api_port,
                "sub": self.sub_url, "err": self.last_err}


CORE = ProxyCore()


def kill_orphan_cores() -> int:
    """结束上次残留的 mihomo 进程（只动本目录启动的那些）。

    服务被强杀后内核会变成孤儿，下次启动又拉一个新的 ——
    两个内核抢同一份配置，表现为「端口通但全超时」「接口莫名 404」。
    """
    import os as _os
    import subprocess

    if _os.name != "nt":
        return 0
    try:
        ps = ("Get-CimInstance Win32_Process -Filter \"Name='mihomo.exe'\" | "
              f"Where-Object {{ $_.CommandLine -like '*{BASE_DIR.name}*' }} | "
              "ForEach-Object { $_.ProcessId }")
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
    if n:
        try:
            RUNTIME_FILE.unlink()
        except OSError:
            pass
    return n


def proxy_url() -> str:
    """给其它请求用的代理地址；没在跑就返回空串。"""
    return f"http://127.0.0.1:{CORE.mixed_port}" if CORE.running() else ""
