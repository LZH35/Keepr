"""蓝绿入口（Launcher）：常驻 8766，把请求转发给当前活跃的后端（8767 / 8768）。

思路照 K8s 的滚动更新：
  - 用户只访问入口 8766（地址永远不变）
  - 真正的下载器后端跑在 8767 或 8768，一次只让一个「活跃」
  - 更新（/__reload 或检测到 server.py 改动）时：在新端口起一个新版本后端
    → 探活 /api/ping 通过 → 把流量切到新端口 → 老后端优雅退出
  - 整个过程入口不断，用户感觉不到

用法：
    python launcher.py            # 常驻：8766 入口 + 8767/8768 后端
    python launcher.py --status   # 看当前谁在活跃
    python launcher.py --reload   # 要求做一次蓝绿切换（起新版→切流→停旧版）
"""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

BASE = Path(__file__).resolve().parent
# Installed build: Chromium lives next to app/ (stage root). Dev runs keep the normal cache.
_BUNDLED_BROWSERS = BASE.parent / "ms-playwright"
if _BUNDLED_BROWSERS.is_dir():
    os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", str(_BUNDLED_BROWSERS))
    os.environ.setdefault("PYTHONUTF8", "1")
ENTRY_PORT = int(os.environ.get("DYDL_PORT") or 8766)
BACKEND_PORTS = [8767, 8768]          # 蓝 / 绿
PY = sys.executable
SERVER_PY = BASE / "server.py"
STATE_FILE = BASE / ".launcher_state.json"

_lock = threading.Lock()
# state 放内存 + 落盘（--status 的另一个进程也能读）
STATE = {"active": None, "procs": {}, "started_at": 0.0}


def _save_state() -> None:
    """落盘一份可 JSON 序列化的状态（procs 里是 Popen 对象，不能直接 dump）。"""
    try:
        data = {
            "active": STATE.get("active"),
            "started_at": STATE.get("started_at"),
            "pids": {str(p): (proc.pid if proc else None)
                     for p, proc in (STATE.get("procs") or {}).items()},
        }
        STATE_FILE.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    except OSError:
        pass


def _log(msg: str) -> None:
    print(f"[launcher] {msg}", flush=True)


# ---------------------------------------------------------------- 探活 / 启停
def _ping(port: int, timeout: float = 2.0) -> dict | None:
    """探一个后端端口：返回 /api/ping 的 JSON，失败返回 None。"""
    try:
        req = urllib.request.Request(f"http://127.0.0.1:{port}/api/ping")
        with urllib.request.urlopen(req, timeout=timeout) as r:
            if r.status != 200:
                return None
            return json.loads(r.read() or b"{}")
    except Exception:  # noqa: BLE001
        return None


def _backend_alive(port: int) -> bool:
    d = _ping(port)
    return bool(d and d.get("app") == "dydl-downloader")


def _spawn_backend(port: int) -> subprocess.Popen:
    env = dict(os.environ)
    env["DYDL_PORT"] = str(port)
    env["DYDL_BACKEND"] = "1"          # 告诉 server.py 它在蓝绿模式下跑（不抢入口端口）
    env.pop("DYDL_OPEN", None)
    # 输出不吞：写到 logs/ 方便排查
    logdir = BASE / "logs"
    try:
        logdir.mkdir(exist_ok=True)
    except FileExistsError:
        pass
    logf = open(logdir / f"backend_{port}.log", "ab")
    p = subprocess.Popen([PY, str(SERVER_PY)], cwd=str(BASE), env=env,
                         stdout=logf, stderr=subprocess.STDOUT)
    return p


def _wait_ready(port: int, timeout: float = 60.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _backend_alive(port):
            return True
        time.sleep(0.4)
    return False


def _kill(port: int) -> None:
    p = STATE["procs"].pop(port, None)
    if p is not None:
        try:
            p.terminate()
            try:
                p.wait(timeout=8)
            except subprocess.TimeoutExpired:
                p.kill()
        except Exception:  # noqa: BLE001
            pass
    STATE["procs"].pop(port, None)


# ---------------------------------------------------------------- 蓝绿切换
def _start_first_backend() -> int | None:
    """启动时：找一个空的后端端口起第一个后端，等它就绪。"""
    for port in BACKEND_PORTS:
        if _backend_alive(port):
            STATE["active"] = port
            _save_state()
            return port
        p = _spawn_backend(port)
        STATE["procs"][port] = p
        if _wait_ready(port):
            STATE["active"] = port
            STATE["started_at"] = time.time()
            _save_state()
            return port
        _kill(port)
    return None


def _reload() -> dict:
    """蓝绿切换：在另一个端口起新后端 → 探活 → 切流 → 停旧后端。"""
    with _lock:
        cur = STATE.get("active")
        target = next((p for p in BACKEND_PORTS if p != cur), None)
        if target is None:
            return {"ok": False, "error": "没有空闲的后端端口"}
        _log(f"reload: 起新后端 {target}（当前活跃 {cur}）")
        p = _spawn_backend(target)
        STATE["procs"][target] = p
        if not _wait_ready(target, timeout=90.0):
            _log(f"reload: 新后端 {target} 没起来 → 放弃，保持 {cur}")
            _kill(target)
            return {"ok": False, "error": f"新后端 {target} 启动失败，已保持原版本"}
        old = STATE.get("active")
        STATE["active"] = target
        STATE["started_at"] = time.time()
        _save_state()
        _log(f"reload: 流量已切到 {target}，停旧后端 {old}")
        if old:
            _kill(old)
        return {"ok": True, "active": target, "old": old}


def _get_status() -> dict:
    active = STATE.get("active")
    return {
        "entry": ENTRY_PORT,
        "active": active,
        "active_alive": bool(active and _backend_alive(active)),
        "backends": {str(p): {"alive": _backend_alive(p),
                              "pid": (STATE["procs"].get(p).pid if STATE["procs"].get(p) else None)}
                     for p in BACKEND_PORTS},
        "started_at": STATE.get("started_at"),
    }


# ---------------------------------------------------------------- 文件监视
def _watch_forever(stop: threading.Event) -> None:
    """定期看 server.py / web/index.html 的 mtime；变了就触发蓝绿切换。"""
    def mtimes() -> dict[str, float]:
        out = {}
        for f in [SERVER_PY, BASE / "web" / "index.html"]:
            try:
                out[str(f)] = f.stat().st_mtime
            except OSError:
                out[str(f)] = 0.0
        return out

    last = mtimes()
    while not stop.is_set():
        time.sleep(1.0)
        cur = mtimes()
        if cur != last:
            last = cur
            _log("检测到文件变化 → 蓝绿切换")
            try:
                r = _reload()
                _log(f"切换结果：{r}")
            except Exception as exc:  # noqa: BLE001
                _log(f"切换失败：{exc!r}")


# ---------------------------------------------------------------- 入口代理
class ProxyHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音（每个请求一行太吵）
        pass

    def _active(self) -> int | None:
        return STATE.get("active")

    def _proxy(self) -> None:
        port = self._active()
        if not port:
            self._send_json(503, {"ok": False, "error": "后端还没就绪"})
            return
        # 先处理 launcher 自己的控制接口
        path = self.path
        if path.startswith("/__reload"):
            if self.command == "POST":
                self._send_json(200, _reload())
            else:
                self._send_json(200, _get_status())
            return
        if path.startswith("/__status"):
            self._send_json(200, _get_status())
            return

        # 读请求体（POST/PUT 等）
        n = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(n) if n else None

        # 转发
        import http.client
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=300)
        try:
            headers = {k: v for k, v in self.headers.items()
                       if k.lower() not in ("host", "connection", "accept-encoding")}
            headers["Host"] = f"127.0.0.1:{port}"
            conn.request(self.command, path, body=body, headers=headers)
            resp = conn.getresponse()
            ctype = (resp.getheader("Content-Type") or "").lower()
            streaming = ("multipart/x-mixed-replace" in ctype or "text/event-stream" in ctype
                         or "video/mp4" in ctype or (resp.getheader("Transfer-Encoding") or "").lower() == "chunked")
            self.send_response(resp.status, resp.reason)
            for k, v in resp.getheaders():
                if k.lower() in ("transfer-encoding", "connection", "content-length"):
                    continue
                self.send_header(k, v)
            if streaming:
                # 流式响应（MJPEG 直播预览 / 视频流）：边读边写，别等读完（等完就永远卡住）
                self.send_header("Connection", "close")
                self.end_headers()
                try:
                    while True:
                        chunk = resp.read(1 << 14)
                        if not chunk:
                            break
                        self.wfile.write(chunk)
                        self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError, OSError):
                    pass
            else:
                data = resp.read()
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(data)
        except Exception as exc:  # noqa: BLE001
            self._send_json(502, {"ok": False, "error": f"后端转发失败：{exc}"})
        finally:
            conn.close()

    def _send_json(self, code: int, obj: dict) -> None:
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Connection", "close")
        self.end_headers()
        self.wfile.write(raw)

    do_GET = _proxy
    do_POST = _proxy
    do_PUT = _proxy
    do_DELETE = _proxy
    do_PATCH = _proxy
    do_HEAD = _proxy
    do_OPTIONS = _proxy


class EntryServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


# ---------------------------------------------------------------- 入口
def _control(op: str) -> int:
    """--status / --reload：给外部（或用户）用的控制命令，走入口的 /__* 接口。"""
    url = f"http://127.0.0.1:{ENTRY_PORT}" + ("/__status" if op == "status" else "/__reload")
    try:
        req = urllib.request.Request(url, method="GET" if op == "status" else "POST")
        with urllib.request.urlopen(req, timeout=120) as r:
            print(r.read().decode("utf-8"))
        return 0
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        return 1


def _chromium_app_command(url: str) -> list[str] | None:
    if os.name == "nt":
        candidates = sorted(
            _BUNDLED_BROWSERS.glob("chromium-*/chrome-win64/chrome.exe"),
            reverse=True,
        )
    elif sys.platform == "darwin":
        cache = Path.home() / "Library" / "Caches" / "ms-playwright"
        candidates = [Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome")]
        for pattern in (
            "chromium-*/chrome-mac-arm64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
            "chromium-*/chrome-mac-x64/Google Chrome for Testing.app/Contents/MacOS/Google Chrome for Testing",
            "chromium-*/chrome-mac/Chromium.app/Contents/MacOS/Chromium",
        ):
            candidates.extend(sorted(cache.glob(pattern), reverse=True))
            candidates.extend(sorted(_BUNDLED_BROWSERS.glob(pattern), reverse=True))
    else:
        return None
    chrome = next((path for path in candidates if path.is_file()), None)
    if chrome is None:
        return None
    return [
        str(chrome),
        f"--app={url}",
        f"--user-data-dir={BASE / '.chromium-app'}",
        "--remote-debugging-port=0",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-infobars",
        "--disable-session-crashed-bubble",
        "--window-size=1440,960",
    ]


def _open_ui() -> None:
    url = f"http://127.0.0.1:{ENTRY_PORT}/"
    command = _chromium_app_command(url)
    if command:
        try:
            subprocess.Popen(command, cwd=str(BASE.parent))
            return
        except OSError as exc:
            _log(f"独立窗口启动失败，改用默认浏览器：{exc!r}")
    try:
        import webbrowser
        webbrowser.open(url)
    except Exception as exc:  # noqa: BLE001
        _log(f"打开浏览器失败：{exc!r}")


def _open_ui_when_ready() -> None:
    for _ in range(150):
        if _ping(ENTRY_PORT):
            break
        time.sleep(0.2)
    _open_ui()


def main() -> int:
    if "--status" in sys.argv:
        return _control("status")
    if "--reload" in sys.argv:
        return _control("reload")
    want_open = "--open" in sys.argv
    # Desktop shortcut clicked while Keepr is already running: just show the page.
    if want_open and _ping(ENTRY_PORT):
        _open_ui()
        return 0

    _log(f"入口启动：http://127.0.0.1:{ENTRY_PORT}（后端 {'/'.join(map(str, BACKEND_PORTS))}）")
    port = _start_first_backend()
    if port is None:
        _log("没有后端起来了，退出")
        return 1
    _log(f"首个后端 {port} 已就绪")

    stop = threading.Event()
    threading.Thread(target=_watch_forever, args=(stop,), daemon=True).start()

    srv = EntryServer(("127.0.0.1", ENTRY_PORT), ProxyHandler)
    if want_open:
        threading.Thread(target=_open_ui_when_ready, daemon=True).start()

    def _shutdown(*_a):  # noqa: ANN001
        stop.set()
        for p in list(STATE["procs"]):
            _kill(p)
        try:
            srv.shutdown()
        except Exception:  # noqa: BLE001
            pass

    signal.signal(signal.SIGINT, lambda *a: _shutdown())
    signal.signal(signal.SIGTERM, lambda *a: _shutdown())
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
