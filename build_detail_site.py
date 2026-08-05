#!/usr/bin/env python3
"""把 fetch_details.py 抓下来的详情数据打包成独立的浏览页面（重点是 SNS 链接）.

    python build_detail_site.py

输出 detail_site/index.html，单文件、数据内联，双击即可打开。
只用于 out/{event}/details/ 里已经抓到详情的那批社团（目前是"仅双摊+热门摊位"
的 447 个），跟主列表页面（site/）是两套独立数据、互不影响。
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
HANDLE_RE = re.compile(r"(?:twitter|x)\.com/([A-Za-z0-9_]+)")

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def load_details(details_dir: Path) -> list[dict]:
    files = sorted(details_dir.glob("*.json"))
    if not files:
        sys.exit(f"{details_dir} 里没有详情文件，先跑 fetch_details.py。")
    records = []
    for f in files:
        try:
            records.append(json.loads(f.read_text(encoding="utf-8")))
        except ValueError:
            print(f"跳过损坏的文件 {f.name}", file=sys.stderr)
    print(f"读入 {len(records)} 个社团详情")
    return records


def parse_location(loc: str) -> tuple[str, str]:
    import re
    m = re.match(r"^(.)-(.)", loc or "")
    return (m.group(1), m.group(2)) if m else ("", "")


def load_followers(path: Path) -> dict:
    """读 fetch_twitter_followers.py 落的缓存：{handle: {followers, status, ...}}。"""
    if not path.exists():
        print(f"没找到 {path}，跳过粉丝数（先跑 fetch_twitter_followers.py 可补上）。", file=sys.stderr)
        return {}
    try:
        cache = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        print(f"{path} 内容损坏，跳过粉丝数", file=sys.stderr)
        return {}
    return {h: v["followers"] for h, v in cache.items() if v.get("followers") is not None}


def pack_images(items) -> list:
    out = []
    for it in items or []:
        u = it.get("image_url", "")
        if u:
            out.append(u[len(IMG_PREFIX):] if u.startswith(IMG_PREFIX) else u)
    return out


def build(records: list[dict], followers: dict) -> dict:
    area_rank = {"東": 0, "西": 1, "南": 2}
    records = sorted(records, key=lambda r: (
        r.get("day", ""), area_rank.get(parse_location(r.get("location", ""))[1], 9),
        r.get("hallNumber", ""), r.get("block", ""), r.get("space", "")))

    rows = []
    for r in records:
        weekday, area = parse_location(r.get("location", ""))
        row = {
            "i": r["wcid"], "m": r.get("circlemsId"),
            "n": r.get("name", ""), "nk": r.get("nameKana", ""),
            "w": r.get("writer", ""),
            "d": r.get("day", ""), "a": area, "h": r.get("hallNumber", ""),
            "b": r.get("block", ""), "s": r.get("space", ""), "l": r.get("location", ""),
            "g": r.get("genreName") or r.get("genre", ""),
            "t": 1 if r.get("is2SP") else 0,
        }
        if r.get("description"):
            row["desc"] = r["description"]
        if r.get("tags"):
            # 数据里有重复项，去重但保持顺序
            row["tags"] = list(dict.fromkeys(r["tags"]))
        if r.get("circleWebPage"):
            row["web"] = r["circleWebPage"]
        if r.get("publicEmail"):
            row["mail"] = r["publicEmail"]
        if r.get("snsExternalSites"):
            row["sns"] = []
            for s in r["snsExternalSites"]:
                if not s.get("url"):
                    continue
                entry = {"svc": s.get("storeName", ""), "url": s.get("url", ""),
                         "name": s.get("displayName", "")}
                if entry["svc"].lower() == "twitter":
                    m = HANDLE_RE.search(entry["url"])
                    n = followers.get(m.group(1)) if m else None
                    if n is not None:
                        entry["followers"] = n
                        row.setdefault("twf", n)  # 卡片/排序用第一个有粉丝数的推特账号
                row["sns"].append(entry)
        if r.get("bookStoreExternalSites"):
            row["shop"] = [
                {"svc": s.get("storeName", ""), "url": s.get("url", ""),
                 "name": s.get("displayName", "")}
                for s in r["bookStoreExternalSites"] if s.get("url")
            ]
        if ci := pack_images(r.get("circleImages")):
            row["ci"] = ci
        if wi := pack_images(r.get("webCircleImages")):
            row["wi"] = wi
        rows.append(row)
    return {"origin": SITE_ORIGIN, "imgPrefix": IMG_PREFIX, "circles": rows}


def main() -> None:
    p = argparse.ArgumentParser(description="把社团详情（含 SNS 链接）打包成独立页面")
    p.add_argument("--event-id", type=int, default=230)
    p.add_argument("--out", default=str(ROOT / "out"))
    p.add_argument("--site", default=str(ROOT / "detail_site"))
    p.add_argument("--followers-cache", default=str(ROOT / "out" / "twitter_followers_cache.json"))
    args = p.parse_args()

    details_dir = Path(args.out) / f"event{args.event_id}" / "details"
    records = load_details(details_dir)
    followers = load_followers(Path(args.followers_cache))
    payload = build(records, followers)

    site = Path(args.site)
    site.mkdir(parents=True, exist_ok=True)
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    template = (ROOT / "detail_viewer.html").read_text(encoding="utf-8")
    html = template.replace("/*__DATA__*/", f"window.CIRCLE_DETAILS={blob};")
    out_file = site / "index.html"
    out_file.write_text(html, encoding="utf-8")

    n_sns = sum(1 for r in payload["circles"] if r.get("sns"))
    n_twf = sum(1 for r in payload["circles"] if r.get("twf") is not None)
    print(f"{len(payload['circles'])} 个社团，其中 {n_sns} 个有 SNS 链接，{n_twf} 个有 Twitter 粉丝数")
    print(f"页面（{out_file.stat().st_size / 1024:.0f} KB，数据已内联）：{out_file}")


if __name__ == "__main__":
    main()
