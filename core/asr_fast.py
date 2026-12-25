"""中文长视频的本机分段识别，字幕时间来自模型的字词时间轴。"""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from functools import lru_cache
from pathlib import Path

RATE = 16000
MODEL = Path(__file__).resolve().parents[1] / ".transcription-models" / "x-asr-zh-en"
FILES = ("encoder.onnx", "decoder.onnx", "joiner.onnx", "tokens.txt")
MIN_DURATION = 90
BOUNDARIES = frozenset("，。？！；,!?;")


def available() -> bool:
    return all((MODEL / name).is_file() for name in FILES)


@lru_cache(maxsize=1)
def _recognizer():
    import sherpa_onnx

    return sherpa_onnx.OfflineRecognizer.from_transducer(
        encoder=str(MODEL / FILES[0]), decoder=str(MODEL / FILES[1]),
        joiner=str(MODEL / FILES[2]), tokens=str(MODEL / FILES[3]), num_threads=1)


def speech_ranges(audio) -> list[tuple[int, int]]:
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    options = VadOptions(max_speech_duration_s=24, min_silence_duration_ms=500, speech_pad_ms=250)
    ranges = []
    for clip in get_speech_timestamps(audio, options):
        start, end = clip["start"], clip["end"]
        if ranges and start - ranges[-1][1] < RATE and end - ranges[-1][0] <= 30 * RATE:
            ranges[-1] = (ranges[-1][0], end)
        else:
            ranges.append((start, end))
    return ranges


def _subtitles(result, start: float, end: float) -> list[dict]:
    tokens, times = result.tokens, result.timestamps
    text = result.text.strip()
    if not text:
        raise ValueError("语音片段没有返回文字")
    if not times or len(tokens) != len(times):
        raise ValueError("缺少字词时间轴")
    positions = [match.start() for match in re.finditer(r"\S", text)]
    if "".join("".join(tokens).split()) != "".join(text.split()):
        raise ValueError("字词时间轴与文稿不匹配")
    positions.append(len(text))
    output = []
    offset = 0
    cursor = 0
    first = 0
    for index, token in enumerate(tokens):
        offset += len("".join(token.split()))
        last = index == len(tokens) - 1
        next_time = end if last else min(end, start + times[index + 1])
        gap = next_time - start - times[index]
        if not last and not (token.strip() in BOUNDARIES or gap > 0.6
                            or (times[index] - times[first] >= 5 and tokens[index + 1].startswith(" "))):
            continue
        cut = positions[offset]
        content = text[cursor:cut].strip()
        if not content or (not last and len(content) < 5 and gap < 0.6):
            continue
        begin = round(start + times[first], 2)
        finish = round(min(next_time, start + times[index] + 0.45), 2)
        if finish <= begin or (output and begin < output[-1]["end"]):
            raise ValueError("字词时间轴无效")
        output.append({"start": begin, "end": finish, "text": content})
        first = index + 1
        cursor = cut
    return output


def recognize(audio, ranges, retry):
    model = _recognizer()

    def decode(bounds):
        start, end = bounds
        stream = model.create_stream()
        stream.accept_waveform(RATE, audio[start:end])
        model.decode_stream(stream)
        try:
            return _subtitles(stream.result, start / RATE, end / RATE)
        except ValueError:
            return None

    workers = min(4, max(1, (os.cpu_count() or 2) // 2))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for offset in range(0, len(ranges), workers * 3):
            group = ranges[offset:offset + workers * 3]
            for bounds, subtitles in zip(group, pool.map(decode, group)):
                yield subtitles if subtitles is not None else retry(*bounds)
