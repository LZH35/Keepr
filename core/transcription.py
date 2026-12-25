"""语音转文字：把音轨交给常驻的识别进程，返回文字 + 分段 + SRT。

设计要点：
  - 识别跑在 core/asr_worker.py 这个独立常驻进程里 —— 模型只加载一次，
    第二次转写不用再等 2~4 秒；它崩了也不会带走 web 服务。
  - 优先用项目内自带模型 `.transcription-models/whisper-*`，没有才联网下载。
  - 音频解码在 worker 里用 PyAV 自己解（faster-whisper 自带的 decode_audio
    和 PyAV 19 不兼容，会 TypeError）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from pathlib import Path
from queue import Empty, Queue

PROJECT_ROOT = Path(__file__).resolve().parents[1]
WORKER = Path(__file__).resolve().parent / "asr_worker.py"

LOCK = threading.Lock()          # 同一时刻只跑一条，模型是单实例
_WORKER: subprocess.Popen | None = None
_EVENTS: Queue = Queue()
_READER: threading.Thread | None = None
_MODEL_READY = False             # 是否已经有过一次成功转写（用来提示“首次较慢”）

MODES = {"smart", "fast", "balanced", "accurate"}
MODELS = {"small", "medium", "large-v3-turbo"}
LANGUAGES = {"auto", "zh", "en"}


class TranscriptionError(Exception):
    """可以直接展示给用户的错误。"""


def _python() -> str:
    """优先用专门装识别依赖的 .venv-transcribe，其次当前解释器。"""
    venv = PROJECT_ROOT / ".venv-transcribe" / (
        "Scripts/python.exe" if os.name == "nt" else "bin/python")
    return str(venv) if venv.is_file() else sys.executable


def _read_loop(proc: subprocess.Popen, events: Queue) -> None:
    assert proc.stdout is not None
    try:
        for line in proc.stdout:
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if isinstance(event, dict):
                events.put(event)
    finally:
        events.put({"type": "dead"})


def _start_worker() -> subprocess.Popen:
    global _WORKER, _READER, _EVENTS
    if _WORKER and _WORKER.poll() is None:
        return _WORKER
    env = dict(os.environ)
    # 国内直连 huggingface 经常 502，没设镜像时默认走 hf-mirror
    env.setdefault("HF_ENDPOINT", "https://hf-mirror.com")
    env.setdefault("TOKENIZERS_PARALLELISM", "false")
    # Apple GPU 上 ctranslate2 遇到不支持算子会回退到 CPU；放开回退并固定线程数，
    # 否则同一条音频会出现「一会 4 秒、一会 20 秒」的抖动（实测 274s 音频 21.4s / 43.2s）。
    env.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    env.setdefault("OMP_NUM_THREADS", str(max(4, (os.cpu_count() or 4) // 2)))
    try:
        proc = subprocess.Popen(
            [_python(), "-u", "-B", "-X", "utf8", str(WORKER)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL, encoding="utf-8", bufsize=1, env=env,
        )
    except OSError as exc:
        raise TranscriptionError("无法启动本机识别组件，请检查项目的 Python 环境。") from exc
    # 退出事件只属于产生它的进程。重启后的请求从新队列读取。
    events: Queue = Queue()
    _WORKER, _EVENTS = proc, events
    _READER = threading.Thread(target=_read_loop, args=(proc, events), daemon=True)
    _READER.start()
    return proc


def stop_worker() -> None:
    proc, globals()["_WORKER"] = _WORKER, None
    if proc and proc.poll() is None:
        try:
            proc.stdin.write(json.dumps({"cmd": "exit"}) + "\n")
            proc.stdin.flush()
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            proc.kill()


def model_ready() -> bool:
    return _MODEL_READY


def transcribe(video: Path, model: str = "large-v3-turbo", language: str = "auto",
               mode: str = "smart", on_event=None, request_id: str = "job") -> dict:
    """把 media 文件转成文字。on_event(dict) 会收到 progress / phase 事件。

    返回 {"text", "segments", "srt", "duration", "elapsed"}。
    """
    global _MODEL_READY
    model = model if model in MODELS else "large-v3-turbo"
    language = language if language in LANGUAGES else "auto"
    mode = mode if mode in MODES else "smart"

    with LOCK:
        proc = _start_worker()
        events = _EVENTS
        payload = {"id": request_id, "path": str(video), "model": model,
                   "language": language, "mode": mode}
        try:
            assert proc.stdin is not None
            proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            proc.stdin.flush()
        except (BrokenPipeError, OSError):
            stop_worker()
            raise TranscriptionError("本机识别组件已退出，请重试。") from None

        while True:
            try:
                event = events.get(timeout=600)
            except Empty:
                stop_worker()
                raise TranscriptionError("本机识别超时，请重试。") from None
            kind = event.get("type")
            if kind == "dead":
                stop_worker()
                raise TranscriptionError("本机识别组件异常退出，请重试。")
            if event.get("id") != request_id:
                continue                     # 上一个请求的残留事件
            if kind in ("phase", "progress"):
                if on_event:
                    on_event(event)
                continue
            if kind == "error":
                raise TranscriptionError(event.get("message") or "识别失败，请重试。")
            if kind == "done":
                _MODEL_READY = True
                return event


if __name__ == "__main__" and len(sys.argv) == 2:
    # 仍在运行的旧版服务会以单文件参数调用本模块，且只读一条 JSON 结果。
    try:
        response = {"text": transcribe(Path(sys.argv[1]))["text"]}
    except TranscriptionError as exc:
        response = {"error": str(exc)}
    finally:
        stop_worker()
    print(json.dumps(response, ensure_ascii=False))
