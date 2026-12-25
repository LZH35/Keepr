"""博客和单条转写共用的正文排版。标点只插入原文字词之间。"""

from __future__ import annotations

import re
from functools import lru_cache
from pathlib import Path

PUNCT_MODEL = Path(__file__).resolve().parents[1] / ".transcription-models" / "punct-ct-zh-en" / "model.int8.onnx"
CJK = r"\u3400-\u9fff"
TOKEN = re.compile(rf"[{CJK}]|[a-zA-Z0-9]+(?:[./'’:-][a-zA-Z0-9]+)*")
PAUSE = re.compile(r"[，。！？、：；,.?!:;…]")
STOP = re.compile(r"""(?:[。！？…]+[”’」』）"']*|(?:[!?]+|(?<!\b[A-Za-z])\.)[”’"']*(?=\s|$))""")
POINT = re.compile(
    r"^(?:(?:那么|然后|所以|那|好|啊|嗯|呃)[，\s]*)*(?:接下来[，\s]*)?"
    r"(?:首先|其次|再次|第[一二三四五六七八九十\d]+(?:点|步|条|部分|个|节|块|(?=呢|就是|，|、))"
    r"|接下来(?:这一个|这一?点)?|最后(?:一个|一点|一步|说|呢)|再就是|总结一下|回到正题|补充一句|插一句)")
LEAD = re.compile(r"^(?:(?:我觉得|我认为|其实|就是说|就是|咱们再说|呢|啊|嗯|呃)[，、：\s]*)+")
TAG = re.compile(r"(?<![A-Za-z0-9])#[\w-]+")


@lru_cache(maxsize=1)
def _punctuator():
    import onnxruntime as ort

    options = ort.SessionOptions()
    options.intra_op_num_threads = 2
    options.inter_op_num_threads = 1
    session = ort.InferenceSession(str(PUNCT_MODEL), sess_options=options, providers=["CPUExecutionProvider"])
    meta = session.get_modelmeta().custom_metadata_map
    vocab = {word: index for index, word in enumerate(meta["tokens"].split("|"))}
    return session, vocab, meta["punctuations"].split("|")


def _restore(text: str) -> str:
    import numpy as np

    session, vocab, marks = _punctuator()
    words = list(TOKEN.finditer(text))
    ids = [vocab.get(word.group().lower(), vocab["<unk>"]) for word in words]
    output = []
    cursor = 0
    for start in range(0, len(words), 160):
        left = max(0, start - 32)
        window = ids[left:start + 192]
        inputs = {"inputs": np.array([window], dtype="int32"), "text_lengths": np.array([len(window)], dtype="int32")}
        logits = session.run(None, inputs)[0][0]
        for index, prediction in enumerate(logits[start - left:start - left + 160].argmax(axis=-1), start):
            if prediction < 2:
                continue
            word = words[index]
            stop = word.end()
            next_start = words[index + 1].start() if index + 1 < len(words) else len(text)
            if text[stop:next_start].strip() or (word.group().isascii() and text[next_start:next_start + 1].isascii()):
                continue
            output.extend((text[cursor:stop], marks[prediction]))
            cursor = stop
    output.append(text[cursor:])
    return "".join(output)


def _fallback(text: str) -> str:
    output = []
    cursor = 0
    for match in re.finditer(r"(?=接下来|首先|其次|最后一点|换句话说|我们再看|我发现|我觉得|举个例子|但是|因为|所以|如果|然后|不过|而且)", text):
        part = text[cursor:match.start()]
        if len(part) >= 12 and not PAUSE.match(part[-1]):
            output.extend((part, "。" if len(part) >= 20 else "，"))
            cursor = match.start()
    return "".join(output) + text[cursor:]


def _clean(text: str) -> str:
    text = " ".join(text.split())
    if not re.search(rf"[{CJK}]", text):
        return text
    text = re.sub(rf"(?<=[{CJK}])([,.?!:;])(?=[\s{CJK}]|$)|,(?=[{CJK}])",
                  lambda match: "，。？！：；"[",.?!:;".index(match.group())], text)
    text = re.sub(rf"(?<=[{CJK}])\s+(?=[{CJK}])", "", text)
    text = re.sub(r"\s*([，。！？、：；])\s*", r"\1", text)
    if re.search(rf"[{CJK}]{{28,}}", text) and (len(PAUSE.findall(text)) * 32 < len(text)
                                             or re.search(rf"[{CJK}]{{85,}}", text)):
        try:
            text = _restore(text) if PUNCT_MODEL.is_file() else _fallback(text)
        except Exception:
            text = _fallback(text)
        text = re.sub(r"\s*([，。！？、：；])\s*", r"\1", text)
    if re.search(rf"[{CJK}]$", text):
        text += "？" if text.endswith(("吗", "呢", "是不是", "对不对")) else "。"
    return text


def _groups(text: str, segments: list):
    joined = "".join(str(row.get("text") or "") for row in segments)
    if not segments or "".join(joined.split()) != "".join(text.split()):
        yield text
        return
    group = []
    previous = None
    for row in segments:
        content = str(row.get("text") or "").strip()
        if not content:
            continue
        if group and previous is not None and float(row.get("start") or 0) - previous >= 1.5:
            yield " ".join(group)
            group = []
        group.append(content)
        previous = float(row.get("end") or 0)
    if group:
        yield " ".join(group)


def _size(text: str) -> int:
    return len(text) - len(re.findall(r"[\x00-\x7f]", text)) * 2 // 3


def _sentences(text: str):
    cursor = 0
    for match in STOP.finditer(text):
        yield text[cursor:match.end()].strip()
        cursor = match.end()
    if text[cursor:].strip():
        yield text[cursor:].strip()


def _paragraphs(text: str, segments: list):
    for group in _groups(text, segments):
        paragraph = ""
        for sentence in _sentences(_clean(group)):
            if not sentence:
                continue
            new_point = POINT.match(sentence) and (_size(paragraph) > 30 or not POINT.match(paragraph))
            if paragraph and (new_point or _size(paragraph) >= 100
                              or _size(paragraph) + _size(sentence) > 155):
                yield paragraph
                paragraph = ""
            if paragraph and paragraph[-1].isascii() and sentence[0].isascii():
                paragraph += " "
            paragraph += sentence
        if paragraph:
            yield paragraph


def _heading(paragraph: str, number: int) -> str:
    intro = POINT.sub("", paragraph).lstrip(" ，、：")
    for sentence in list(_sentences(intro))[:3]:
        sentence = LEAD.sub("", sentence.strip(" ，、：")).strip(" ，、：。；！.")
        clauses = re.split("[，：；]", sentence)
        pairs = ["，".join(clauses[index:index + 2]) for index in range(len(clauses) - 1)
                 if clauses[index].startswith(("别", "不要")) or clauses[index + 1].startswith(("别", "不要", "也要"))]
        for phrase in [sentence, *pairs, *clauses]:
            phrase = LEAD.sub("", phrase.strip())
            if (6 <= _size(phrase) <= 28 and not phrase.endswith(("和", "在", "了一个", "就是", "因为", "然后", "的时候", "啊"))
                    and not phrase.startswith(("比如", "比方", "所以", "对吧", "然后我", "这个时候", "或者说"))):
                return phrase.rstrip("吧呢")
    return f"第 {number} 节"


def _sections(paragraphs: list[str]) -> list[list[str]]:
    sections = []
    current = []
    size = 0
    for index, paragraph in enumerate(paragraphs):
        upcoming = any(POINT.match(row) for row in paragraphs[index + 1:index + 4])
        if current and ((size >= 900 and not upcoming) or (size >= 120 and POINT.match(paragraph))):
            sections.append(current)
            current = []
            size = 0
        current.append(paragraph)
        size += _size(paragraph)
    if sections and size < 100:
        sections[-1].extend(current)
    elif current:
        sections.append(current)
    return sections


def header(title: str, text: str = "") -> str:
    tags = list(dict.fromkeys(TAG.findall(title)))[:5]
    description = TAG.sub("", title).strip()
    first = (description or text.strip() or "语音转写").splitlines()[0].strip()
    limit = 48 if not first.isascii() else 100
    if len(first) > limit:
        breaks = [match.end() for match in re.finditer(r"[。！？!?]|[，,、：:｜|]\s*|\s+", first[:limit])
                  if match.end() >= 8]
        first = first[:breaks[-1]].rstrip(" ，,、：:｜|") if breaks else first[:limit].rstrip() + "…"
    return "# " + first + ("\n\n" + " ".join(tags) if tags else "")


def format_article(title: str, text: str, segments: list | None = None) -> dict:
    paragraphs = list(_paragraphs(text, segments or []))
    plain = "\n\n".join(paragraphs)
    if re.sub(r"\W", "", plain) != re.sub(r"\W", "", text):
        paragraphs = [text.strip()]
        plain = paragraphs[0]
    sections = _sections(paragraphs)
    heading = header(title, plain)
    blocks = [heading]
    for index, section in enumerate(sections):
        if len(sections) > 1 and (index or POINT.match(section[0])):
            blocks.append("## " + _heading(section[0], index + 1))
        blocks.extend(section)
    return {"plain": plain, "header": heading, "markdown": "\n\n".join(blocks).rstrip() + "\n"}


def reformat_legacy(markdown: str) -> str:
    marker = re.search(r"^## 纯文本[ \t]*$", markdown, re.MULTILINE)
    if not marker:
        return ""
    header_text = markdown[:marker.start()].strip().removeprefix("# ")
    content, info, tail = markdown[marker.end():].partition("\n## 转写信息")
    lines = []
    for match in re.finditer(r"^(.+)$", content, re.MULTILINE):
        line = match.group().strip()
        if re.match(r"^#{2,3}\s", line):
            topic = re.sub(r"\W", "", line.split("：")[-1])[:8]
            if topic == "结尾" or topic in re.sub(r"\W", "", content[match.end():match.end() + 120]):
                continue
        if line:
            lines.append(line)
    if not lines:
        return ""
    result = format_article(header_text, " ".join(lines))["markdown"]
    return result + (info + tail if info else "")
