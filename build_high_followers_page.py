#!/usr/bin/env python3
"""从 circle_details_344_with_followers.csv 筛选出：
    ジャンル != コスプレ  且  Twitter粉丝数 > 200000
生成一个独立的 HTML 页面（表格 + 一键跳转 Twitter）。

    python build_high_followers_page.py
"""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
SRC_CSV = ROOT / "circle_details_344_with_followers.csv"
OUT_HTML = ROOT / "high_followers_circles.html"

EXCLUDE_GENRE = "コスプレ"
MIN_FOLLOWERS = 200_000

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def parse_twitter(field: str) -> tuple[str, str]:
    """'handle: https://twitter.com/handle' -> ('handle', url)"""
    field = (field or "").strip()
    if not field:
        return "", ""
    if ":" in field:
        handle, _, url = field.partition(":")
        return handle.strip(), url.strip()
    return field, ""


def main() -> None:
    with SRC_CSV.open(encoding="utf-8-sig", newline="") as f:
        rows = list(csv.DictReader(f))

    filtered = []
    for row in rows:
        genre = (row.get("ジャンル") or "").strip()
        if genre == EXCLUDE_GENRE:
            continue
        followers_raw = (row.get("Twitter粉丝数") or "").strip()
        try:
            followers = int(followers_raw)
        except ValueError:
            continue
        if followers <= MIN_FOLLOWERS:
            continue
        handle, url = parse_twitter(row.get("Twitter", ""))
        if not url:
            continue
        filtered.append({
            "name": row.get("社团名", ""),
            "writer": row.get("作者名", ""),
            "genre": genre,
            "day": row.get("日", ""),
            "location": row.get("位置", ""),
            "desc": row.get("简介", ""),
            "tags": row.get("标签", ""),
            "followers": followers,
            "handle": handle,
            "twitter": url,
            "detail": row.get("详情页", ""),
        })

    filtered.sort(key=lambda r: r["followers"], reverse=True)
    print(f"共 {len(rows)} 条，筛选后 {len(filtered)} 条（ジャンル≠{EXCLUDE_GENRE}，粉丝数>{MIN_FOLLOWERS}）")

    data_json = json.dumps(filtered, ensure_ascii=False, separators=(",", ":"))
    html = HTML_TEMPLATE.replace("__DATA__", data_json).replace(
        "__COUNT__", str(len(filtered)))
    OUT_HTML.write_text(html, encoding="utf-8")
    print(f"已生成：{OUT_HTML}")


HTML_TEMPLATE = r"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>高粉丝社团一览（非コスプレ・Twitter&gt;20万）</title>
<style>
:root{
  --bg:#f6f7f9; --panel:#fff; --line:#e2e5ea; --fg:#1a1d21; --muted:#697180;
  --accent:#1d9bf0; --accent-soft:#e8f5fe; --chip:#eef0f4;
}
@media (prefers-color-scheme:dark){
  :root{
    --bg:#15171a; --panel:#1d2024; --line:#2e3339; --fg:#e6e8ea; --muted:#98a0ad;
    --accent:#4db8ff; --accent-soft:#132733; --chip:#282d33;
  }
}
*{box-sizing:border-box}
html,body{height:100%;margin:0}
body{
  font:14px/1.5 "Hiragino Sans","Yu Gothic UI","Microsoft YaHei",system-ui,sans-serif;
  background:var(--bg); color:var(--fg);
  display:flex; flex-direction:column; height:100vh; overflow:hidden;
}
header{
  flex:0 0 auto;
  padding:14px 20px; background:var(--panel); border-bottom:1px solid var(--line);
  display:flex; align-items:center; gap:14px; flex-wrap:wrap;
}
h1{font-size:16px;margin:0;font-weight:600;white-space:nowrap}
h1 small{font-weight:400;color:var(--muted);margin-left:8px}
.grow{flex:1}
.search{position:relative;min-width:220px}
.search input{
  width:100%; padding:8px 12px; border:1px solid var(--line);
  border-radius:8px; background:var(--bg); color:var(--fg);
}
.search input:focus{outline:2px solid var(--accent);outline-offset:-1px;border-color:transparent}
.status{color:var(--muted);font-size:12px;white-space:nowrap}
main{flex:1 1 auto; overflow:auto; padding:16px 20px}
.tablewrap{background:var(--panel);border:1px solid var(--line);border-radius:10px;overflow:hidden}
table{width:100%;border-collapse:collapse}
thead th{
  position:sticky; top:0; background:var(--panel); z-index:4;
  text-align:left; padding:10px 12px; font-size:12px; color:var(--muted);
  border-bottom:1px solid var(--line); cursor:pointer; white-space:nowrap; user-select:none;
}
thead th:hover{color:var(--accent)}
thead th.sorted::after{content:" \25BC"; font-size:9px}
thead th.sorted.asc::after{content:" \25B2"; font-size:9px}
tbody td{padding:10px 12px; border-bottom:1px solid var(--line); vertical-align:middle}
tbody tr:last-child td{border-bottom:0}
tbody tr:hover{background:var(--chip)}
.name{font-weight:600}
.muted{color:var(--muted)}
.genre-chip{
  display:inline-block; padding:2px 8px; border-radius:999px; background:var(--chip);
  font-size:12px; color:var(--muted); white-space:nowrap;
}
.followers{font-variant-numeric:tabular-nums; font-weight:600}
.tw-btn{
  display:inline-flex; align-items:center; gap:6px; padding:6px 12px; border-radius:999px;
  background:var(--accent-soft); color:var(--accent); text-decoration:none; font-weight:600;
  border:1px solid transparent; white-space:nowrap;
}
.tw-btn:hover{border-color:var(--accent)}
.tw-btn svg{width:14px;height:14px;fill:currentColor}
.detail-link{color:var(--muted); text-decoration:none; font-size:12px}
.detail-link:hover{color:var(--accent); text-decoration:underline}
.empty{padding:40px;text-align:center;color:var(--muted)}
.clip{
  display:block; max-width:260px; overflow:hidden; text-overflow:ellipsis;
  white-space:nowrap; cursor:default;
}
.clip.tags{max-width:220px}
</style>
</head>
<body>
<header>
  <h1>高粉丝社团一览<small>ジャンル≠コスプレ・Twitter粉丝数&gt;20万・共 __COUNT__ 组</small></h1>
  <div class="grow"></div>
  <div class="search">
    <input id="q" type="text" placeholder="搜索 社团名 / 作者名 / ジャンル ...">
  </div>
  <div class="status" id="status"></div>
</header>
<main>
  <div class="tablewrap">
    <table>
      <thead>
        <tr>
          <th data-key="name">社团名</th>
          <th data-key="writer">作者名</th>
          <th data-key="genre">ジャンル</th>
          <th data-key="location">日 / 位置</th>
          <th>简介</th>
          <th>标签</th>
          <th data-key="followers" class="sorted">Twitter 粉丝数</th>
          <th>Twitter</th>
          <th>详情</th>
        </tr>
      </thead>
      <tbody id="tbody"></tbody>
    </table>
    <div class="empty" id="empty" style="display:none">没有匹配的社团</div>
  </div>
</main>
<script>
const DATA = __DATA__;
let sortKey = "followers", sortAsc = false;

const tbody = document.getElementById("tbody");
const statusEl = document.getElementById("status");
const emptyEl = document.getElementById("empty");
const qInput = document.getElementById("q");

const TW_ICON = '<svg viewBox="0 0 24 24"><path d="M18.9 1.7h3.3l-7.2 8.2 8.5 11.2h-6.6l-5.2-6.8-6 6.8H1.4l7.7-8.8L1 1.7h6.8l4.7 6.2zM17.7 19.1h1.8L7.4 3.5H5.5z"/></svg>';

function fmt(n){ return n.toLocaleString("en-US"); }

function escapeHtml(s){
  return String(s ?? "").replace(/[&<>"']/g, c => ({
    "&":"&amp;","<":"&lt;",">":"&gt;","\"":"&quot;","'":"&#39;"
  }[c]));
}

function render(){
  const q = qInput.value.trim().toLowerCase();
  let rows = DATA.filter(r =>
    !q ||
    r.name.toLowerCase().includes(q) ||
    r.writer.toLowerCase().includes(q) ||
    r.genre.toLowerCase().includes(q) ||
    (r.handle || "").toLowerCase().includes(q) ||
    (r.desc || "").toLowerCase().includes(q) ||
    (r.tags || "").toLowerCase().includes(q)
  );
  rows = rows.slice().sort((a, b) => {
    let av = a[sortKey], bv = b[sortKey];
    if (typeof av === "string") { av = av.toLowerCase(); bv = bv.toLowerCase(); }
    if (av < bv) return sortAsc ? -1 : 1;
    if (av > bv) return sortAsc ? 1 : -1;
    return 0;
  });

  statusEl.textContent = `显示 ${rows.length} / ${DATA.length} 条`;
  emptyEl.style.display = rows.length ? "none" : "block";

  tbody.innerHTML = rows.map(r => `
    <tr>
      <td class="name">${escapeHtml(r.name)}</td>
      <td>${escapeHtml(r.writer)}</td>
      <td><span class="genre-chip">${escapeHtml(r.genre)}</span></td>
      <td class="muted">${escapeHtml(r.day)} / ${escapeHtml(r.location)}</td>
      <td><span class="clip" title="${escapeHtml(r.desc)}">${escapeHtml(r.desc)}</span></td>
      <td><span class="clip tags" title="${escapeHtml(r.tags)}">${escapeHtml(r.tags)}</span></td>
      <td class="followers">${fmt(r.followers)}</td>
      <td><a class="tw-btn" href="${escapeHtml(r.twitter)}" target="_blank" rel="noopener">${TW_ICON}@${escapeHtml(r.handle)}</a></td>
      <td>${r.detail ? `<a class="detail-link" href="${escapeHtml(r.detail)}" target="_blank" rel="noopener">详情页 &#8599;</a>` : ""}</td>
    </tr>
  `).join("");
}

document.querySelectorAll("thead th[data-key]").forEach(th => {
  th.addEventListener("click", () => {
    const key = th.dataset.key;
    if (sortKey === key) { sortAsc = !sortAsc; }
    else { sortKey = key; sortAsc = false; }
    document.querySelectorAll("thead th").forEach(x => x.classList.remove("sorted", "asc"));
    th.classList.add("sorted");
    if (sortAsc) th.classList.add("asc");
    render();
  });
});

qInput.addEventListener("input", render);
render();
</script>
</body>
</html>
"""

if __name__ == "__main__":
    main()
