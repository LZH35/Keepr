"""常驻语音识别进程（被 core/transcription.py 拉起，不要直接调用）。

为什么单独一个进程：
  - 模型加载一次就留在内存里，第二次转写不必再等几秒；
  - ctranslate2 / PyAV 万一崩了，也不会把 web 服务一起带走。

协议：stdin 每行一个 JSON 请求，stdout 每行一个 JSON 事件。
  请求：{"id":"..","path":"/abs/media.mp4","model":"medium","language":"zh","mode":"balanced"}
  事件：{"id","type":"phase"|"progress"|"done"|"error", ...}

识别模型放在项目的 .transcription-models/ 下，中文长视频可使用本机 X-ASR。
"""

from __future__ import annotations

import json
import os
import platform
import sys
import time
from pathlib import Path

if __package__:
    from . import asr_fast
else:
    import asr_fast

PROJECT_ROOT = Path(__file__).resolve().parents[1]
MODEL_ROOT = PROJECT_ROOT / ".transcription-models"
LOCAL_MODELS = {"small": "whisper-small", "medium": "whisper-medium", "large-v3-turbo": "whisper-large-v3-turbo"}

# 提示词：让 Whisper 统一输出简体 + 标点。
# 实测不加时会时不时冒繁体（small 尤其明显），加了之后干净很多。
PROMPT_ZH = "以下是普通话内容，请全部使用简体中文，并加上标点。"
BEAMS = {"fast": 1, "balanced": 1, "accurate": 5}
DEFAULT_MODEL = "large-v3-turbo"   # 实测比 medium 又快又准（17s 音频 2.9s）

_models: dict[str, object] = {}


class WorkerError(Exception):
    pass


def emit(payload: dict) -> None:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()


def _require_deps() -> None:
    """缺依赖时给一句人话，别把 ModuleNotFoundError 甩给用户。"""
    missing = []
    for name, pkg in (("av", "av"), ("faster_whisper", "faster-whisper")):
        try:
            __import__(name)
        except ImportError:
            missing.append(pkg)
    if missing:
        raise WorkerError(
            "这台电脑还没装语音识别组件（缺 " + "、".join(missing)
            + "）。请在项目目录执行：pip install -r requirements-asr.txt")


def load_audio(path: str, sr: int = 16000):
    """用 PyAV 解成 16k 单声道 float32。

    不用 faster-whisper 自带的 decode_audio：它调 `av.open(..., metadata_errors=..)`，
    而 PyAV 19 删掉了这个参数，直接 TypeError（实测 av 19.0.2）。
    自己解既能跨 av 版本，也顺手拿到时长。
    """
    import av
    import numpy as np

    with av.open(path) as container:
        stream = next((s for s in container.streams if s.type == "audio"), None)
        if stream is None:
            raise WorkerError("这个视频没有音轨。")
        resampler = av.AudioResampler(format="s16", layout="mono", rate=sr)
        samples = bytearray()
        for frame in container.decode(stream):
            for out in resampler.resample(frame):
                samples.extend(out.to_ndarray().tobytes())
        for out in resampler.resample(None):
            samples.extend(out.to_ndarray().tobytes())
    if not samples:
        raise WorkerError("这个视频没有可识别的语音。")
    audio = np.frombuffer(samples, dtype="int16").astype("float32")
    audio /= 32768.0
    return audio


def _candidates() -> list[tuple[str, str]]:
    """优先 Apple GPU（M4 上实测比 CPU 快 3~5 倍），失败退 CPU。"""
    out = []
    if sys.platform == "darwin" and platform.machine() == "arm64":
        out.append(("mps", "float16"))
    out.append(("cpu", "int8"))
    return out


def get_model(size: str, cpu_only: bool = False):
    size = size if size in LOCAL_MODELS else DEFAULT_MODEL
    if cpu_only and _models_device.get(size, "").startswith("mps"):
        _models.pop(size, None)
        _models_device.pop(size, None)
    if size in _models:
        return _models[size]
    from faster_whisper import WhisperModel

    local = MODEL_ROOT / LOCAL_MODELS.get(size, f"whisper-{size}")
    target = str(local) if (local / "model.bin").is_file() else size
    last = None
    for device, compute in _candidates():
        if cpu_only and device != "cpu":
            continue
        try:
            model = WhisperModel(target, device=device, compute_type=compute,
                                 cpu_threads=max(4, (os.cpu_count() or 4)), download_root=str(MODEL_ROOT))
        except Exception as exc:  # noqa: BLE001
            last = exc
            continue
        _models[size] = model
        _models_device[size] = f"{device}/{compute}"
        return model
    raise WorkerError(f"无法加载语音识别模型（{size}）：{last}")


_models_device: dict = {}


def _fmt_ts(seconds: float) -> str:
    ms = int(max(0.0, seconds) * 1000)
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    return f"{h:02d}:{m:02d}:{s:02d},{ms:03d}"


def to_srt(segments: list[dict]) -> str:
    lines = []
    for i, seg in enumerate(segments, 1):
        lines += [str(i), f"{_fmt_ts(seg['start'])} --> {_fmt_ts(seg['end'])}", seg["text"], ""]
    return "\n".join(lines)


def _whisper(audio, model, language, mode):
    options = dict(vad_filter=True, condition_on_previous_text=False, beam_size=BEAMS.get(mode, 1))
    if language != "auto":
        options["language"] = language
    if language == "zh":
        options["initial_prompt"] = PROMPT_ZH
    for segment in model.transcribe(audio, **options)[0]:
        text = (segment.text or "").strip()
        if text:
            yield [{"start": round(segment.start, 2), "end": round(segment.end, 2), "text": text}]


def run(req: dict) -> None:
    started = time.monotonic()
    job_id = req.get("id") or ""
    size = req.get("model") or DEFAULT_MODEL
    mode = req.get("mode") or "smart"
    language = req.get("language") or "auto"

    def phase(name, message):
        emit({"id": job_id, "type": "phase", "phase": name, "message": message})

    phase("loading", "正在读取音轨…")
    _require_deps()
    audio = load_audio(req["path"])
    duration = len(audio) / asr_fast.RATE

    def collect(batches):
        output = []
        previous = 0.0
        sent = 0
        for batch in batches:
            output.extend(batch)
            now = time.monotonic()
            if batch and now - previous >= 0.45:
                previous = now
                emit({"id": job_id, "type": "progress",
                      "pct": round(min(0.999, batch[-1]["end"] / duration) * 100, 1),
                      "delta": " ".join(row["text"] for row in output[sent:])})
                sent = len(output)
        return output

    def retry_clip(start, end):
        nonlocal repaired
        repaired = True
        phase("repairing", "正在用 Turbo 补识别个别片段…")
        rows = []
        for batch in _whisper(audio[start:end], get_model(size), "zh", "balanced"):
            for row in batch:
                begin = round(row["start"] + start / asr_fast.RATE, 2)
                finish = round(min(row["end"] + start / asr_fast.RATE, end / asr_fast.RATE), 2)
                if finish <= begin:
                    raise ValueError("补识别时间轴无效")
                rows.append({"start": begin, "end": finish, "text": row["text"]})
        phase("transcribing", "正在分段识别中文长视频 · X-ASR")
        return rows

    long_audio = duration >= asr_fast.MIN_DURATION
    use_fast = mode == "smart" and size == DEFAULT_MODEL and long_audio and language in ("auto", "zh")
    engine = size
    repaired = False
    segments = []
    if use_fast and asr_fast.available():
        try:
            phase("detecting", "正在定位语音片段…")
            ranges = asr_fast.speech_ranges(audio)
            if not ranges:
                raise WorkerError("这个视频没有识别出清晰的语音。")
            if language == "auto":
                phase("detecting", "正在检测语种…")
                offset = ranges[0][0]
                detected, confidence, _ = get_model(size).detect_language(
                    audio=audio[offset:offset + 30 * asr_fast.RATE])
                if confidence >= 0.65:
                    language = detected
            if language == "zh":
                phase("transcribing", "正在分段识别中文长视频 · X-ASR")
                segments = collect(asr_fast.recognize(audio, ranges, retry_clip))
                if segments:
                    engine = "X-ASR + Turbo" if repaired else "X-ASR"
        except WorkerError:
            raise
        except Exception:
            phase("fallback", "长视频加速不可用，正在切换到 Turbo…")

    if not segments:
        phase("loading", "正在加载识别模型…")
        model = get_model(size)
        phase("transcribing", f"正在识别语音 · {size}")
        try:
            segments = collect(_whisper(audio, model, language, mode))
        except Exception:
            if not _models_device.get(size, "").startswith("mps"):
                raise
            phase("fallback", "图形加速不可用，正在切换到 CPU…")
            model = get_model(size, cpu_only=True)
            segments = collect(_whisper(audio, model, language, mode))

    text = " ".join(row["text"] for row in segments)
    if not text:
        raise WorkerError("这个视频没有识别出清晰的语音。")
    emit({"id": job_id, "type": "done", "text": text, "segments": segments,
          "srt": to_srt(segments), "duration": round(duration, 1),
          "elapsed": round(time.monotonic() - started, 1), "model": engine,
          "device": "cpu/int8" if engine.startswith("X-ASR") else _models_device.get(size, "")})


def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except ValueError:
            continue
        if req.get("cmd") == "exit":
            return
        try:
            run(req)
        except WorkerError as exc:
            emit({"id": req.get("id"), "type": "error", "message": str(exc)})
        except Exception as exc:  # noqa: BLE001
            emit({"id": req.get("id"), "type": "error",
                  "message": f"识别失败（{type(exc).__name__}），请换一条视频重试。"})


if __name__ == "__main__":
    main()
