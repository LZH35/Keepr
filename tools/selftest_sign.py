#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""a_bogus 签名自测。

为什么要有这个：
    签名是一个「一旦算错，线上只返回空数据、不报错」的东西。改签名相关代码
    （字母表、字段顺序、时间字段、UA 处理）时，如果只能靠「跑一次看有没有数据」
    来验证，很容易把错误带上线，而且根本不知道是哪一步改坏的。

怎么用：
    python tools/selftest_sign.py           # 跑全部检查，全部通过返回 0
    python tools/selftest_sign.py --update  # 算法「有意」变更后，重刷黄金值
    python tools/selftest_sign.py --live    # 额外用真实接口验一次（需要 cookie.txt）

三层检查：
    1. 黄金值：固定 UA/query/body/时钟/随机种子 → 必须逐字节相同；
    2. 性质：同条件可复现、换 UA 会变、换 query 会变、换 body 会变、秒级时钟要报错；
    3. --live：拿结果去请求抖音详情接口，status_code 必须是 0。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from random import Random

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "core"))

from aBogus import ABogus  # noqa: E402

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
TS = 1767225600000          # 2026-01-01 00:00:00 UTC，固定时钟才能比对
SEED = 1234

# 三个典型请求：GET 作品详情 / GET 列表分页 / POST 表单
CASES = [
    ("GET", "aweme_id=7000000000000000001&aid=6383&device_platform=webapp", ""),
    ("GET", "sec_user_id=MS4wLjABAAAA_test&count=20&max_cursor=0", ""),
    ("POST", "aweme_id=7000000000000000001", "aweme_id=7000000000000000001&aid=6383"),
]

GOLDEN = [
    "df4jk7XEENmfcdKSucGxte1ljenMrBWywsTKWxAP9NKGcXecHSPT/NeGrxu3s0uLpWBzieI7tVMMbEdcszXTZF9kKmpfuYhWw4VIV8fLZqw6Te4/gHm0e0hFKwBF0OiNe/CrEAhR6s0n2nVRnHVZldQG95Fo5cjgWqpVpMSy9EW6fSWki93sO9hkog-f",
    "df4jk7XEENmfcdKSucGxte1ljenMrBWyHsTKbE/P9OFlcXtOHSPT/NeGrxu3s0uLpWBzieI7tVMMbEdcszXTZF9kKmpfuYhWw4VIV8fLZqw6Te4/gHm0e0hFKwBF0OiNe/CrEAhR6s0n2nVRnHVZldQG95Fo5cjgWqpVpMSy9EW6fSWki93sO9hkog4Q",
    "df4jk7XEENmfcdKSucGxte1ljenMrBWytTTKRx2P9xKacXtPHSPT/ilGrxu3s0uLpWBzieI7tV/qbEdasz1G/F9kKmpfuYhWw4VIV8fLZqw6Te4/gHm0e0hFKwBF0OiNe/CrEAhR6s0n2nVRnHVZldQG95Fo5cjgWqpVpMSy9EW6fSWki93sO9hkog-V",
]

ok = True


def check(name: str, cond: bool, detail: str = "") -> None:
    global ok
    ok = ok and cond
    print(f"  {'✓' if cond else '✗'} {name}" + (f"  {detail}" if detail and not cond else ""))


def sign(query: str, body: str = "", ua: str = UA, seed: int = SEED, ts: int = TS) -> str:
    return ABogus(ua, rng=Random(seed)).get_value(query, body=body, now_ms=ts)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--update", action="store_true", help="重刷黄金值（算法有意变更时才用）")
    ap.add_argument("--live", action="store_true", help="额外用真实接口验证一次")
    args = ap.parse_args()

    got = [sign(q, b) for _, q, b in CASES]

    if args.update:
        path = Path(__file__).resolve()
        text = path.read_text(encoding="utf-8")
        start = text.index("GOLDEN = [")
        end = text.index("]", start) + 1
        block = "GOLDEN = [\n" + "".join(f'    "{g}",\n' for g in got) + "]"
        path.write_text(text[:start] + block + text[end:], encoding="utf-8")
        print("已更新 GOLDEN：")
        for g in got:
            print("   ", g)
        return 0

    print("1) 黄金值（固定 UA / query / body / 时钟 / 种子）")
    for i, (method, _, _) in enumerate(CASES, 1):
        check(f"case{i} {method}", got[i - 1] == GOLDEN[i - 1],
              f"期望 {GOLDEN[i-1][:24]}… 实际 {got[i-1][:24]}…")

    print("2) 行为性质")
    check("同种子可复现", sign(CASES[0][1]) == sign(CASES[0][1]))
    check("不同种子会变（噪声字节生效）", sign(CASES[0][1], seed=1) != sign(CASES[0][1], seed=2))
    check("换 UA 必须变（签名与 UA 绑定）",
          sign(CASES[0][1]) != sign(CASES[0][1], ua=UA.replace("Macintosh", "Windows")))
    check("换 query 必须变", sign(CASES[0][1]) != sign(CASES[0][1] + "&x=1"))
    check("换 body 必须变", sign(CASES[2][1], CASES[2][2]) != sign(CASES[2][1], CASES[2][2] + "&y=1"))
    check("长度稳定 188", all(len(g) == 188 for g in got), str([len(g) for g in got]))
    try:
        sign(CASES[0][1], ts=1767225600)     # 秒而不是毫秒
        check("秒级时钟要报错", False, "没有抛 ValueError")
    except ValueError:
        check("秒级时钟要报错", True)

    if args.live:
        print("3) 真实接口（用项目自己的 Client，走完整参数与请求头）")
        cookie_file = ROOT / "cookie.txt"
        if not cookie_file.is_file():
            check("live（缺 cookie.txt，跳过）", False)
        else:
            import json as _json
            import douyin as dy
            cookie = cookie_file.read_text(encoding="utf-8").strip().split("\n")[0]
            # 从作品缓存里挑一个真实 id，避免用编造的 id 把「作品不存在」当成签名失败
            aweme_id = ""
            for f in (ROOT / "works_cache").glob("*.json"):
                try:
                    data = _json.loads(f.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    continue
                for it in data.get("items") or []:
                    if it.get("id"):
                        aweme_id = str(it["id"])
                        break
                if aweme_id:
                    break
            if not aweme_id:
                check("live（works_cache 里没有可用 id，跳过）", False)
            else:
                try:
                    client = dy.Client(cookie=cookie, timeout=25)
                    media = dy.fetch_media(client, aweme_id, quality="480")
                    check(f"签名通过接口校验（{aweme_id}）",
                          bool(media.video_urls or media.image_urls),
                          "既没拿到视频也没拿到图片")
                except Exception as exc:  # noqa: BLE001
                    check("签名通过接口校验", False, f"{type(exc).__name__}: {str(exc)[:100]}")

    print("\n结果：" + ("全部通过" if ok else "有失败项"))
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
