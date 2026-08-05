#!/usr/bin/env python3
"""抓取单个社团的详情接口（Circle/Detail），独立于列表数据保存.

    python fetch_details.py --wcid-file hot_2sp_wcids.txt

详情接口比列表接口多出 snsExternalSites（推特、pixiv 等外部链接）、
genreName（能解析出 ジャンル 的日文名，列表接口只有数字代码）、
description、tags、nameKana、circleWebPage、publicEmail。

凭据同样从 curl 文件解析，默认读 detail.curl（跟 request.curl 分开，
因为 Referer 需要是 /circle/{wcid} 而不是 /circle/list，且这个接口的
token 寿命看起来比列表接口短得多，需要更频繁地重新粘贴）。

输出：out/event{event_id}/details/{wcid}.json，一个文件一个社团，
已下载的会跳过，可以随时中断、随时用同一条命令续抓。
"""

from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import crawler  # 复用凭据解析 / 限速排班 / 错误分类逻辑

ROOT = Path(__file__).resolve().parent
DETAIL_URL_TMPL = "https://webcatalog.circle.ms/api/v3/Circle/Detail/{event_id}/{wcid}"

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def load_wcids(args) -> list[int]:
    if args.wcid_file:
        path = Path(args.wcid_file)
        if not path.is_absolute() and not path.exists():
            path = ROOT / args.wcid_file
        if not path.exists():
            sys.exit(f"找不到 wcid 列表文件：{path}")
        ids = [int(ln.strip()) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
        print(f"从 {path} 读到 {len(ids)} 个 wcid")
        return ids

    # 没给列表就用某个事件已抓的全部 wcid（数量很大，会提示确认）
    pages_dir = Path(args.out) / f"event{args.event_id}" / "pages"
    if not pages_dir.exists():
        sys.exit("既没给 --wcid-file，也没有列表数据可以取全部 wcid，先指定其中一个。")
    seen = {}
    for f in sorted(pages_dir.glob("page_*.json")):
        for rec in json.loads(f.read_text(encoding="utf-8")).get("circles", []):
            seen[rec["wcid"]] = True
    ids = list(seen)
    print(f"未指定 --wcid-file，将抓取 {pages_dir} 里的全部 {len(ids)} 个社团。")
    return ids


def fetch_one(args, creds: crawler.Credentials, pacer: "crawler.Pacer",
              had_success: threading.Event, wcid: int) -> dict:
    """取一个社团的详情。逻辑仿 crawler.fetch_page，但结构更简单（不分页）。"""
    url = DETAIL_URL_TMPL.format(event_id=args.event_id, wcid=wcid)
    referer = f"https://webcatalog.circle.ms/circle/{wcid}"
    last_err = None
    attempt = 0
    limit_retries = 0
    saw_limit = 0
    while attempt < args.retries and not pacer.stop.is_set():
        attempt += 1
        pacer.before_request()
        if pacer.stop.is_set():
            raise KeyboardInterrupt
        headers = dict(crawler.trace_headers())
        headers["referer"] = referer
        try:
            resp = crawler.get_session(creds).get(
                url, params={"t": str(int(time.time() * 1000))},
                headers=headers, timeout=args.timeout,
            )
        except crawler.requests.RequestException as exc:
            last_err = exc
            wait = min(2 ** attempt, 30)
            print(f"  [{wcid}] 网络异常 {exc.__class__.__name__}，{wait:.0f}s 后重试 "
                  f"({attempt}/{args.retries})", file=sys.stderr, flush=True)
            pacer._sleep(wait)
            continue

        if resp.status_code == 200:
            pacer.relax()
            had_success.set()
            try:
                payload = resp.json()
            except ValueError:
                snippet = resp.text[:200].replace("\n", " ")
                if "<html" in resp.text[:200].lower():
                    raise crawler.AuthError(f"[{wcid}] 返回了 HTML 而非 JSON，凭据可能已失效：{snippet}")
                last_err = ValueError(f"JSON 解析失败: {snippet}")
                pacer._sleep(2 ** attempt)
                continue
            if payload.get("status") != 200:
                raise RuntimeError(f"[{wcid}] 接口返回 status={payload.get('status')}: {str(payload)[:200]}")
            circles = payload.get("circles") or []
            if not circles:
                raise RuntimeError(f"[{wcid}] 响应里没有 circles：{str(payload)[:200]}")
            return circles[0]

        if resp.status_code in (401, 403, 419):
            if not had_success.is_set():
                raise crawler.AuthError(
                    f"第一个请求（[{wcid}]）就返回 {resp.status_code}，凭据无效或已过期。"
                    "请重新从浏览器复制一份 curl（记得从某个社团详情页而不是列表页复制）。"
                )
            saw_limit += 1
            if pacer.hit_limit(f"[{wcid}] HTTP {resp.status_code}", first_try=saw_limit == 1):
                limit_retries += 1
                if limit_retries > args.limit_retries:
                    raise crawler.AuthError(
                        f"冷却 {args.limit_retries} 次（逐次加长）后 [{wcid}] 仍返回 "
                        f"{resp.status_code}，凭据大概率已过期，请重新复制 curl。"
                    )
            attempt -= 1
            continue

        if resp.status_code == 429 or resp.status_code >= 500:
            retry_after = resp.headers.get("Retry-After", "")
            wait = float(retry_after) if retry_after.strip().isdigit() else min(2 ** attempt, 60)
            level = pacer.penalize()
            print(f"  [{wcid}] HTTP {resp.status_code}，等待 {wait:.0f}s，"
                  f"全局间隔 +{level:.1f}s ({attempt}/{args.retries})", file=sys.stderr, flush=True)
            pacer._sleep(wait)
            last_err = RuntimeError(f"HTTP {resp.status_code}")
            continue

        raise RuntimeError(f"[{wcid}] 返回意外状态 {resp.status_code}: {resp.text[:200]}")

    if pacer.stop.is_set():
        raise KeyboardInterrupt
    raise RuntimeError(f"[{wcid}] 重试 {args.retries} 次仍失败: {last_err}")


def main() -> None:
    p = argparse.ArgumentParser(description="抓取社团详情接口（含推特等外部链接）")
    p.add_argument("--event-id", type=int, default=230)
    p.add_argument("--wcid-file", default=None, help="要抓的 wcid 列表，一行一个")
    p.add_argument("--concurrency", type=int, default=2)
    p.add_argument("--delay", type=float, default=1.0)
    p.add_argument("--work", type=float, default=150)
    p.add_argument("--cooldown", type=float, default=300)
    p.add_argument("--limit-retries", type=int, default=3)
    p.add_argument("--penalty", type=float, default=2.0)
    p.add_argument("--retries", type=int, default=5)
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--force", action="store_true", help="忽略已下载的，全部重下")
    p.add_argument("--curl-file", default=str(ROOT / "detail.curl"),
                   help="从某个社团详情页复制的 curl（Referer 要带具体 wcid）")
    p.add_argument("--cookie-file", default=str(ROOT / "cookie.txt"), help="备用：只放 Cookie（这个接口通常用不上）")
    p.add_argument("--out", default=str(ROOT / "out"))
    args = p.parse_args()

    creds = crawler.load_credentials(args)
    wcids = load_wcids(args)
    if not wcids:
        sys.exit("wcid 列表是空的。")

    details_dir = Path(args.out) / f"event{args.event_id}" / "details"
    details_dir.mkdir(parents=True, exist_ok=True)

    def out_file(wcid: int) -> Path:
        return details_dir / f"{wcid}.json"

    todo = wcids if args.force else [w for w in wcids if not out_file(w).exists()]
    skipped = len(wcids) - len(todo)
    if skipped:
        print(f"{skipped} 个已存在，跳过；待抓 {len(todo)} 个。")
    if not todo:
        print("全部已抓完。")
        return

    stop = threading.Event()
    had_success = threading.Event()
    pacer = crawler.Pacer(args, stop)
    lock = threading.Lock()
    done = 0

    def worker(wcid: int) -> None:
        nonlocal done
        if stop.is_set():
            return
        try:
            data = fetch_one(args, creds, pacer, had_success, wcid)
        except crawler.AuthError:
            stop.set()
            raise
        out_file(wcid).write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        with lock:
            done += 1
            n = done
        sns = [s.get("storeName") for s in data.get("snsExternalSites", [])]
        print(f"[{n}/{len(todo)}] {wcid} {data.get('name', '')[:20]}"
              + (f"  sns:{','.join(sns)}" if sns else ""), flush=True)

    try:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            list(pool.map(worker, todo))
    except crawler.AuthError as exc:
        sys.exit(f"\n凭据失效：{exc}\n"
                 f"重新复制 curl 覆盖 {args.curl_file} 即可，已下载的详情会保留，"
                 "重跑同一条命令继续。")
    except KeyboardInterrupt:
        stop.set()
        print("\n已中断。再次运行会跳过已下载的，从断点继续。", file=sys.stderr)
        return

    print(f"\n完成：{done}/{len(todo)} 个（另有 {skipped} 个之前就已存在），"
          + (f"冷却 {pacer.cooldowns} 次，" if pacer.cooldowns else "")
          + f"保存在 {details_dir}")


if __name__ == "__main__":
    main()
