#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""把我抖音「关注」的人全量导出，并生成一个可离线打开的页面。

为什么不用 /api/following 的 offset 翻页：
    抖音 user/following/list/ 的 offset 实际被忽略（offset=0 和 offset=20 返回同一批人），
    真正管用的是 max_time 游标；而它每页只给 20 条、max_time 又只比上页末端早一点点，
    照它老老实实翻等于「一页挪一条」（176 人要翻几百次）。
    所以这里沿用 server.follow_live 里那套「跳步探测」：一页新人不够多就按
    1h → 4h → 16h … 往回跳，凑够 total 就停。

用法：
    python tools/export_following.py              # 抓取 + 生成页面
    python tools/export_following.py --render     # 只用已有 json 重新生成页面

产物（都在项目根目录）：
    following.json      原始数据（含 ts，方便下次对比谁新关注了）
    关注的人.html        可直接双击打开的页面
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

JSON_PATH = ROOT / "following.json"
HTML_PATH = ROOT / "关注的人.html"

# 卡片上要展示的字段：只挑用得上的，省得 json 太胖
KEEP = ("uid", "sec_uid", "nickname", "unique_id", "signature", "follower_count",
        "aweme_count", "total_favorited", "live_status", "room_id_str", "custom_verify",
        "enterprise_verify_reason", "following_count")


def _avatar(u: dict) -> str:
    for k in ("avatar_larger", "avatar_thumb", "avatar_medium"):
        v = u.get(k)
        url = ""
        if isinstance(v, dict):
            lst = v.get("url_list") or []
            url = lst[0] if lst else ""
        elif isinstance(v, str):
            url = v
        if url:
            return url.replace("/100x100/", "/300x300/")   # 页面用大一点的头像
    return ""


def fetch() -> dict:
    import server as S  # 复用它的签名客户端 / Cookie / 接口常量

    S._load_cookie()
    me = S._web_get_json(f"user/profile/self/?{S.WEB_COMMON}").get("user") or {}
    sec = me.get("sec_uid") or ""
    if not sec:
        raise SystemExit("读不到当前账号：Cookie 可能失效了，先去页面里重新扫码登录")

    total = int(me.get("following_count") or 0)
    print(f"账号：{me.get('nickname')}　关注 {total} 人")

    base = f"user/following/list/?{S.WEB_COMMON}&sec_user_id={sec}&offset=0&count=20"
    users: dict[str, dict] = {}
    cursor, step, pages = 0, 3600, 0
    while pages < 240:
        pages += 1
        try:
            d = S._web_get_json(f"{base}&max_time={cursor}")
        except Exception as exc:  # noqa: BLE001
            if pages == 1:
                raise SystemExit(f"读关注列表失败：{exc}") from exc
            print(f"  第 {pages} 页出错，停：{str(exc)[:70]}")
            break
        rows = d.get("followings") or []
        if not rows:
            break

        fresh = 0
        for u in rows:
            uid = str(u.get("uid") or u.get("sec_uid") or "")
            if not uid or uid in users:
                continue
            fresh += 1
            users[uid] = {
                "uid": uid,
                "sec_uid": u.get("sec_uid") or "",
                "nickname": u.get("nickname") or "",
                "unique_id": u.get("unique_id") or u.get("short_id") or "",
                "signature": (u.get("signature") or "").strip(),
                "follower_count": int(u.get("follower_count") or 0),
                "aweme_count": int(u.get("aweme_count") or 0),
                "total_favorited": int(u.get("total_favorited") or 0),
                "following_count": int(u.get("following_count") or 0),
                "live_status": 1 if u.get("live_status") == 1 else 0,
                "room_id": str(u.get("room_id_str") or u.get("room_id") or ""),
                "custom_verify": u.get("custom_verify") or "",
                "enterprise_verify_reason": u.get("enterprise_verify_reason") or "",
                "avatar": _avatar(u),
            }

        print(f"  第 {pages:>2} 页：+{fresh:<2} 累计 {len(users)}/{total}")

        mt = int(d.get("max_time") or 0)
        if not d.get("has_more") or not mt:
            break
        if total and len(users) >= total:
            break
        if fresh >= 8:                       # 这页吃到新人，正常往前挪
            step = 3600
            cursor = max(0, mt - 1)
        else:                                # 全是熟脸 → 往回跳大步
            step = min(max(step * 4, 3600), 7 * 86400)
            cursor = max(0, mt - step)
        time.sleep(0.25)

    items = sorted(users.values(), key=lambda x: -x["follower_count"])
    data = {
        "me": me.get("nickname") or "",
        "me_sec_uid": sec,
        "total": total,
        "fetched": len(items),
        "pages": pages,
        "ts": int(time.time()),
        "users": items,
    }
    JSON_PATH.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"已保存 {JSON_PATH.name}：{len(items)} 人 / 声称关注 {total}")
    return data


def render(data: dict) -> None:
    HTML_PATH.write_text(build_html(data), encoding="utf-8")
    print(f"已生成 {HTML_PATH.name}")


# ---------------------------------------------------------------- 页面

def build_html(data: dict) -> str:
    payload = json.dumps({
        "me": data.get("me", ""),
        "total": data.get("total", 0),
        "ts": data.get("ts", 0),
        "users": [{
            "n": u["nickname"],
            "s": u["sec_uid"],
            "id": u["unique_id"],
            "sg": u["signature"],
            "f": u["follower_count"],
            "w": u["aweme_count"],
            "lv": u["live_status"],
            "rm": u["room_id"],
            "av": u["avatar"],
            "vf": u["custom_verify"] or u["enterprise_verify_reason"],
        } for u in data.get("users", [])],
    }, ensure_ascii=False, separators=(",", ":"))

    fetched = data.get("fetched", len(data.get("users", [])))
    stamp = time.strftime("%Y-%m-%d %H:%M", time.localtime(data.get("ts") or time.time()))

    return """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<title>我的抖音关注</title>
<style>
  :root{
    --bg:#0b0b0e; --panel:#141419; --panel-2:#1a1a21; --line:#26262f;
    --text:#f2f2f5; --muted:#8b8b98; --accent:#fe2c55; --cyan:#25f4ee;
    --live:#fe2c55;
  }
  *{box-sizing:border-box}
  html,body{margin:0;padding:0}
  body{
    background:radial-gradient(1200px 600px at 20% -10%, #1b1230 0%, transparent 60%),
               radial-gradient(900px 500px at 90% 0%, #0d2a2b 0%, transparent 55%),
               var(--bg);
    color:var(--text);
    font-family:-apple-system,BlinkMacSystemFont,"PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;
    -webkit-font-smoothing:antialiased;
    min-height:100vh;
  }
  a{color:inherit;text-decoration:none}
  .wrap{max-width:1180px;margin:0 auto;padding:34px 22px 70px}

  header{display:flex;align-items:flex-end;justify-content:space-between;gap:20px;flex-wrap:wrap;margin-bottom:26px}
  .title{font-size:30px;font-weight:800;letter-spacing:-.5px;line-height:1.15;margin:0}
  .title b{background:linear-gradient(92deg,var(--cyan),#7cc7ff 45%,var(--accent));-webkit-background-clip:text;background-clip:text;color:transparent}
  .sub{margin-top:8px;color:var(--muted);font-size:13px;display:flex;align-items:center;gap:10px;flex-wrap:wrap}
  .sub .dot{width:4px;height:4px;border-radius:50%;background:#3a3a45}
  .me{color:#d8d8e0;font-weight:600}

  .stats{display:flex;gap:10px;flex-wrap:wrap;margin:0 0 22px}
  .stat{background:var(--panel);border:1px solid var(--line);border-radius:14px;padding:12px 16px;min-width:104px}
  .stat .v{font-size:20px;font-weight:750;letter-spacing:-.3px}
  .stat .k{font-size:11px;color:var(--muted);margin-top:3px;letter-spacing:.4px}
  .stat.hot .v{color:var(--live)}

  .bar{position:sticky;top:0;z-index:20;display:flex;gap:10px;align-items:center;flex-wrap:wrap;
       padding:12px 0 14px;margin-bottom:14px;
       background:linear-gradient(180deg,rgba(11,11,14,.96) 60%,rgba(11,11,14,.72));
       backdrop-filter:blur(10px);border-bottom:1px solid rgba(38,38,47,.9)}
  .search{flex:1 1 240px;position:relative}
  .search input{width:100%;background:var(--panel);border:1px solid var(--line);border-radius:11px;
    color:var(--text);font-size:14px;padding:11px 14px 11px 38px;outline:none;transition:.15s}
  .search input:focus{border-color:#3a3a48;background:var(--panel-2)}
  .search svg{position:absolute;left:12px;top:50%;transform:translateY(-50%);opacity:.5}
  .seg{display:flex;background:var(--panel);border:1px solid var(--line);border-radius:11px;padding:3px;gap:2px}
  .seg button{background:none;border:0;color:var(--muted);font-size:13px;padding:8px 13px;border-radius:9px;cursor:pointer;font-weight:600}
  .seg button.on{background:#26262f;color:#fff}
  .sel{background:var(--panel);border:1px solid var(--line);color:var(--text);border-radius:11px;
       font-size:13px;padding:10px 12px;outline:none;cursor:pointer}
  .count{color:var(--muted);font-size:12.5px;margin:2px 2px 16px}

  .grid{display:grid;grid-template-columns:repeat(auto-fill,minmax(268px,1fr));gap:14px}
  .card{position:relative;display:flex;gap:12px;background:var(--panel);border:1px solid var(--line);
        border-radius:16px;padding:14px;transition:transform .16s ease,border-color .16s,background .16s}
  .card:hover{transform:translateY(-2px);border-color:#3b3b4a;background:var(--panel-2)}
  .card.live{border-color:rgba(254,44,85,.55);box-shadow:0 0 0 1px rgba(254,44,85,.12) inset,0 8px 30px -18px rgba(254,44,85,.8)}
  .ava{position:relative;flex:0 0 58px;width:58px;height:58px;border-radius:50%;overflow:hidden;background:#22222a}
  /* z-index 必须给：占位字母在 img 之后，不给层级会盖在照片上 */
  .ava img{position:relative;z-index:1;width:100%;height:100%;object-fit:cover;display:block}
  .ava .ph{position:absolute;inset:0;display:flex;align-items:center;justify-content:center;
           font-size:20px;font-weight:700;color:#5a5a68}
  .ring{position:absolute;inset:-3px;border-radius:50%;border:2px solid var(--live);opacity:.9;
        animation:pulse 1.8s ease-out infinite}
  @keyframes pulse{0%{opacity:.85;transform:scale(1)}70%{opacity:0;transform:scale(1.12)}100%{opacity:0}}
  .body{min-width:0;flex:1}
  .name{display:flex;align-items:center;gap:6px;font-size:14.5px;font-weight:700;line-height:1.3;
        white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
  .card.live .name{padding-right:66px}   /* 给右上角的「直播中」让位，别压住昵称 */
  .name .vf{flex:0 0 auto;font-size:10px;font-weight:600;color:#7fd4ff;background:rgba(37,244,238,.1);
            border:1px solid rgba(37,244,238,.28);border-radius:5px;padding:1px 4px}
  .uid{color:var(--muted);font-size:11.5px;margin-top:3px;font-variant-numeric:tabular-nums}
  .sig{color:#a9a9b6;font-size:12px;line-height:1.5;margin-top:6px;
       display:-webkit-box;-webkit-line-clamp:2;-webkit-box-orient:vertical;overflow:hidden;min-height:18px}
  .foot{display:flex;align-items:center;gap:12px;margin-top:9px;color:var(--muted);font-size:11.5px;
        font-variant-numeric:tabular-nums}
  .foot i{font-style:normal;color:#cfcfd8;font-weight:650}
  .badge{position:absolute;top:11px;right:11px;z-index:2;display:inline-flex;align-items:center;gap:5px;font-size:11px;font-weight:700;
         color:#fff;background:var(--live);border-radius:999px;padding:3px 9px}
  .badge .p{width:5px;height:5px;border-radius:50%;background:#fff;animation:blink 1.2s infinite}
  @keyframes blink{50%{opacity:.25}}
  .empty{text-align:center;color:var(--muted);padding:70px 0;font-size:14px}
  footer{margin-top:42px;color:#5c5c68;font-size:11.5px;text-align:center;line-height:1.9}
  footer b{color:#8b8b98;font-weight:600}
  @media (max-width:560px){
    .wrap{padding:22px 14px 60px}
    .title{font-size:24px}
    .stats{display:grid;grid-template-columns:1fr 1fr;gap:10px}
    /* minmax(0,1fr)：默认 1fr 的最小宽度是内容宽度，昵称一长就把网格撑出屏幕 */
    .grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}
    .card{flex-direction:column;gap:9px;padding:11px;align-items:flex-start}
    .card.live .name{padding-right:0}
    .ava{width:50px;height:50px;flex:0 0 50px}
    .sig{display:none}
    .badge{position:absolute;top:10px;right:10px;padding:2px 7px;font-size:10px}
  }
</style>
</head>
<body>
<div class="wrap">
  <header>
    <div>
      <h1 class="title">我的抖音<b>关注</b></h1>
      <div class="sub">
        <span class="me">__ME__</span><span class="dot"></span>
        <span>共 __TOTAL__ 人</span><span class="dot"></span>
        <span>抓取于 __STAMP__</span>
      </div>
    </div>
  </header>

  <div class="stats" id="stats"></div>

  <div class="bar">
    <div class="search">
      <svg width="15" height="15" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2">
        <circle cx="11" cy="11" r="7"/><path d="M20 20l-3.6-3.6"/></svg>
      <input id="q" type="search" placeholder="搜昵称 / 抖音号 / 简介　（按 / 聚焦）" autocomplete="off" />
    </div>
    <div class="seg" id="seg">
      <button data-f="all" class="on">全部</button>
      <button data-f="live">直播中</button>
      <button data-f="big">万粉以上</button>
    </div>
    <select class="sel" id="sort">
      <option value="fans">按粉丝数</option>
      <option value="works">按作品数</option>
      <option value="name">按昵称</option>
    </select>
  </div>

  <div class="count" id="count"></div>
  <div class="grid" id="grid"></div>
  <div class="empty" id="empty" style="display:none">没有匹配的人</div>

  <footer>
    数据来自本机抖音登录态，只存在本地，没有上传。<br />
    点卡片打开对方主页 · 直播中的会直接跳到直播间。<b>抓取于 __STAMP__</b>
  </footer>
</div>

<script>
const DATA = __DATA__;
const users = DATA.users;
const $ = (id) => document.getElementById(id);
const fmt = (n) => n >= 10000 ? (n / 10000).toFixed(n >= 100000 ? 0 : 1).replace(/\\.0$/, "") + "万" : String(n);
let filter = "all", sortBy = "fans", kw = "";

function stats() {
  const live = users.filter(u => u.lv === 1).length;
  const big = users.filter(u => u.f >= 10000).length;
  const works = users.reduce((s, u) => s + (u.w || 0), 0);
  $("stats").innerHTML = [
    ["关注总数", users.length, ""],
    ["正在直播", live, live ? "hot" : ""],
    ["万粉以上", big, ""],
    ["作品合计", fmt(works), ""],
  ].map(([k, v, cls]) => `<div class="stat ${cls}"><div class="v">${v}</div><div class="k">${k}</div></div>`).join("");
}

function match(u) {
  if (filter === "live" && u.lv !== 1) return false;
  if (filter === "big" && u.f < 10000) return false;
  if (!kw) return true;
  const k = kw.toLowerCase();
  return (u.n || "").toLowerCase().includes(k) || (u.id || "").toLowerCase().includes(k) || (u.sg || "").toLowerCase().includes(k);
}

function card(u) {
  const initial = (u.n || "?").trim().slice(0, 1).toUpperCase();
  const href = u.lv === 1 && u.rm ? `https://live.douyin.com/${u.rm}` : (u.s ? `https://www.douyin.com/user/${u.s}` : "#");
  const vf = u.vf ? `<span class="vf">${u.vf.slice(0, 6)}</span>` : "";
  const live = u.lv === 1 ? `<span class="badge"><span class="p"></span>直播中</span>` : "";
  const sig = u.sg ? u.sg.replace(/[<>&]/g, c => ({ "<": "&lt;", ">": "&gt;", "&": "&amp;" }[c])) : "—";
  const id = u.id ? "抖音号 " + u.id : "";
  return `<a class="card ${u.lv === 1 ? "live" : ""}" href="${href}" target="_blank" rel="noreferrer">
    <div class="ava">${u.av ? `<img src="${u.av}" alt="" loading="lazy" referrerpolicy="no-referrer" onerror="this.remove()">` : ""}
      <div class="ph">${initial}</div>${u.lv === 1 ? `<div class="ring"></div>` : ""}</div>
    <div class="body">
      <div class="name">${(u.n || "未知").replace(/[<>&]/g, "")}${vf}</div>
      <div class="uid">${id}</div>
      <div class="sig">${sig}</div>
      <div class="foot"><span><i>${fmt(u.f)}</i> 粉丝</span><span><i>${u.w}</i> 作品</span></div>
    </div>${live}
  </a>`;
}

function draw() {
  let list = users.filter(match);
  if (sortBy === "fans") list.sort((a, b) => b.f - a.f);
  else if (sortBy === "works") list.sort((a, b) => b.w - a.w);
  else list.sort((a, b) => (a.n || "").localeCompare(b.n || "", "zh-Hans-CN"));
  $("grid").innerHTML = list.map(card).join("");
  $("empty").style.display = list.length ? "none" : "block";
  $("count").textContent = list.length === users.length
    ? `全部 ${users.length} 人`
    : `筛出 ${list.length} 人 / 共 ${users.length} 人`;
}

$("q").addEventListener("input", (e) => { kw = e.target.value.trim(); draw(); });
$("seg").addEventListener("click", (e) => {
  const b = e.target.closest("button"); if (!b) return;
  [...$("seg").children].forEach(x => x.classList.toggle("on", x === b));
  filter = b.dataset.f; draw();
});
$("sort").addEventListener("change", (e) => { sortBy = e.target.value; draw(); });
document.addEventListener("keydown", (e) => {
  if (e.key === "/" && document.activeElement !== $("q")) { e.preventDefault(); $("q").focus(); }
});
stats(); draw();
</script>
</body>
</html>
""".replace("__DATA__", payload).replace("__ME__", data.get("me") or "")\
   .replace("__TOTAL__", str(data.get("total") or fetched)).replace("__STAMP__", stamp)


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--render", action="store_true", help="不联网，只用 following.json 重新生成页面")
    args = ap.parse_args()

    if args.render:
        if not JSON_PATH.exists():
            raise SystemExit("还没有 following.json，先不带 --render 跑一次")
        data = json.loads(JSON_PATH.read_text(encoding="utf-8"))
    else:
        data = fetch()
    render(data)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
