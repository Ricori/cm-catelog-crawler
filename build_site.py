#!/usr/bin/env python3
"""把抓下来的分页数据打包成可浏览的网页。

    python build_site.py

输出 site/ 目录：index.html + core.js + detail.js，双击 index.html 即可用
（用 <script> 标签加载，不走 fetch，所以 file:// 直接能开，不用起服务器）。

core.js  ~6 MB   筛选和列表要用的字段，先加载，秒出界面
detail.js ~12 MB 图片和外部通贩信息，后台再加载，只有详情面板用得上

数据做了压缩：短键名、block/genre 走字典、URL 走公共前缀字典、
外部通贩条目用数组而不是对象。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
IMG_PREFIX = "/Spa/CachedImage/"
SITE_ORIGIN = "https://webcatalog.circle.ms"

# 外部通贩服务：serviceId -> 显示名（按抓到的 linkUrl 域名核对过）
SERVICE_NAMES = {
    2: "pixiv", 3: "DLsite", 6: "メロンブックス", 7: "とらのあな",
    8: "ニコニコ", 9: "その他", 10: "DMM", 11: "DLsite",
}

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def load_records(pages_dir: Path) -> list[dict]:
    files = sorted(pages_dir.glob("page_*.json"),
                   key=lambda p: int(re.search(r"\d+", p.name).group()))
    if not files:
        sys.exit(f"{pages_dir} 里没有分页文件，先跑 crawler.py。")
    by_id: dict[int, dict] = {}
    for f in files:
        for rec in json.loads(f.read_text(encoding="utf-8")).get("circles", []):
            by_id[rec["wcid"]] = rec       # 跨页重复以后出现的为准
    print(f"读入 {len(files)} 页 → {len(by_id)} 个唯一社团")
    return list(by_id.values())


class Dict1:
    """把重复字符串换成下标。"""

    def __init__(self):
        self.items: list[str] = []
        self._index: dict[str, int] = {}

    def id(self, value: str) -> int:
        if value not in self._index:
            self._index[value] = len(self.items)
            self.items.append(value)
        return self._index[value]


class UrlPacker:
    """URL 存成 [前缀下标, 剩余部分]，同类链接的公共前缀只存一份。"""

    def __init__(self, min_count: int = 20, prefix_len: int = 40):
        self.min_count = min_count
        self.prefix_len = prefix_len
        self.counts: dict[str, int] = {}
        self.table = Dict1()
        self.prefixes: list[str] = []

    def scan(self, url: str) -> None:
        if url:
            key = url[:self.prefix_len]
            self.counts[key] = self.counts.get(key, 0) + 1

    def build(self) -> None:
        self.prefixes = sorted(
            (p for p, c in self.counts.items() if c >= self.min_count),
            key=len, reverse=True,
        )

    def pack(self, url: str):
        if not url:
            return ""
        for p in self.prefixes:
            if url.startswith(p):
                return [self.table.id(p), url[len(p):]]
        return url


def parse_location(loc: str) -> tuple[str, str]:
    """'土-東ア01ab' → ('土', '東')；解析不了就给空串。"""
    m = re.match(r"^(.)-(.)", loc or "")
    return (m.group(1), m.group(2)) if m else ("", "")


def build(records: list[dict]) -> tuple[dict, dict]:
    blocks, genres, areas = Dict1(), Dict1(), Dict1()
    urls = UrlPacker()
    for r in records:
        for x in r.get("externalNewImages", []):
            urls.scan(x.get("imageUrl", ""))
            urls.scan(x.get("linkUrl", ""))
    urls.build()

    def pack_images(items) -> list:
        out = []
        for it in items or []:
            u = it.get("image_url", "")
            if u:
                out.append(u[len(IMG_PREFIX):] if u.startswith(IMG_PREFIX) else u)
        return out

    # 配置顺：日 → 東西南 → ホール → ブロック → スペース
    area_rank = {"東": 0, "西": 1, "南": 2}
    records = sorted(records, key=lambda r: (
        r.get("day", ""),
        area_rank.get(parse_location(r.get("location", ""))[1], 9),
        r.get("hallNumber", ""), r.get("block", ""), r.get("space", "")))

    core_rows, detail_rows = [], []
    for r in records:
        weekday, area = parse_location(r.get("location", ""))
        core_rows.append({
            "i": r["wcid"],
            "m": r.get("circlemsId"),
            "n": r.get("name", ""),
            "w": r.get("writer", ""),
            "d": r.get("day", ""),
            "a": areas.id(area),
            "h": r.get("hallNumber", ""),
            "b": blocks.id(r.get("block", "")),
            "s": r.get("space", ""),
            "l": r.get("location", ""),
            "g": genres.id(str(r.get("genre", ""))),
            "t": 1 if r.get("is2SP") else 0,
            "x": len(r.get("externalNewImages", [])),   # 新刊条目数，列表里显示
        })
        detail = {}
        if ci := pack_images(r.get("circleImages")):
            detail["ci"] = ci
        if wi := pack_images(r.get("webCircleImages")):
            detail["wi"] = wi
        if ext := r.get("externalNewImages"):
            detail["e"] = [
                [x.get("serviceId", 0), x.get("ageLimit", 0), x.get("caption", ""),
                 urls.pack(x.get("imageUrl", "")), urls.pack(x.get("linkUrl", ""))]
                for x in ext
            ]
        if r.get("geoKeys"):
            detail["k"] = r["geoKeys"]
        if r.get("publishingBookInfos"):
            detail["p"] = r["publishingBookInfos"]
        if r.get("movies"):
            detail["v"] = r["movies"]
        if r.get("lastUpdateAt"):
            detail["u"] = r["lastUpdateAt"]
        detail_rows.append(detail or 0)      # 没细节的存 0，省体积

    core = {"blocks": blocks.items, "genres": genres.items, "areas": areas.items,
            "origin": SITE_ORIGIN, "circles": core_rows}
    detail = {"urlPrefixes": urls.table.items, "imgPrefix": IMG_PREFIX,
              "services": SERVICE_NAMES, "rows": detail_rows}
    return core, detail


def main() -> None:
    p = argparse.ArgumentParser(description="把社团数据打包成可浏览的网页")
    p.add_argument("--event-id", type=int, default=230)
    p.add_argument("--out", default=str(ROOT / "out"))
    p.add_argument("--site", default=str(ROOT / "site"), help="页面输出目录")
    args = p.parse_args()

    pages_dir = Path(args.out) / f"event{args.event_id}" / "pages"
    records = load_records(pages_dir)
    core, detail = build(records)

    site = Path(args.site)
    site.mkdir(parents=True, exist_ok=True)
    dump = lambda o: json.dumps(o, ensure_ascii=False, separators=(",", ":"))

    (site / "core.js").write_text(f"window.CATALOG_CORE={dump(core)};", encoding="utf-8")
    (site / "detail.js").write_text(f"window.CATALOG_DETAIL={dump(detail)};", encoding="utf-8")
    (site / "index.html").write_text(
        (ROOT / "viewer.html").read_text(encoding="utf-8"), encoding="utf-8")

    mb = lambda f: (site / f).stat().st_size / 1048576
    raw = sum(f.stat().st_size for f in pages_dir.glob("*.json")) / 1048576
    print(f"原始分页 {raw:.1f} MB → core.js {mb('core.js'):.1f} MB + "
          f"detail.js {mb('detail.js'):.1f} MB")
    print(f"直接双击打开：{site / 'index.html'}")


if __name__ == "__main__":
    main()
