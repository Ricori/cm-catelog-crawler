#!/usr/bin/env python3
"""webcatalog.circle.ms 社团列表抓取脚本.

用法:
    python crawler.py fetch            # 下载所有分页 (原始 JSON 存到 out/pages/)
    python crawler.py merge            # 把分页合并成 circles.jsonl / circles.csv
    python crawler.py run              # fetch + merge (默认)

凭据：把浏览器 DevTools 里 "Copy as cURL (bash)" 的整段内容存成 request.curl。
接口需要 Cookie + Authorization: Bearer 两者，都从这个文件里解析。

站点有浏览时长限制（连续访问约 3 分钟后要等约 5 分钟），脚本按
--work / --cooldown 自动排班，并在中途撞上 401 时自动进入冷却后续跑。
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import os
import random
import re
import secrets
import shlex
import sys
import threading
import time
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import requests

BASE_URL = "https://webcatalog.circle.ms/api/v3/Circle/Search"
REFERER = "https://webcatalog.circle.ms/circle/list?pay=0&favoriteMemo=0"
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/150.0.0.0 Safari/537.36"
)
# 每次请求重新生成，不要照抄 curl 里那一次的追踪 ID
PER_REQUEST_HEADERS = {"request-id", "traceparent", "content-length", "host", "cookie", "authorization"}

ROOT = Path(__file__).resolve().parent

# Windows 控制台默认不是 UTF-8，中文/日文输出会炸
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):  # pragma: no cover
        pass


class AuthError(RuntimeError):
    """凭据无效（不是浏览限制）。"""


def fmt_duration(seconds: float) -> str:
    if seconds < 90:
        return f"{seconds:.0f} 秒"
    return f"{seconds / 60:.1f} 分钟"


# --------------------------------------------------------------------------- #
# 凭据：解析 DevTools 复制出来的 curl
# --------------------------------------------------------------------------- #
class Credentials:
    def __init__(self, cookie: str, authorization: str, extra_headers: dict, url: str = ""):
        self.cookie = cookie
        self.authorization = authorization
        self.extra_headers = extra_headers
        self.url = url

    def headers(self) -> dict:
        h = {
            "accept": "*/*",
            "accept-language": "zh-CN,zh;q=0.9",
            "content-type": "application/json",
            "referer": REFERER,
            "user-agent": USER_AGENT,
        }
        h.update(self.extra_headers)
        if self.cookie:
            h["cookie"] = self.cookie
        if self.authorization:
            h["authorization"] = self.authorization
        return h


def parse_curl(text: str) -> Credentials:
    """从 'Copy as cURL (bash)' 的文本里抠出 URL / Cookie / 各种 header。"""
    # 允许文件里带 # 注释行（示例文件就有）
    text = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#")).strip()
    if not text:
        raise ValueError("curl 文件是空的")
    try:
        tokens = shlex.split(text, posix=True)
    except ValueError as exc:
        raise ValueError(f"curl 文本解析失败（引号不配对？）: {exc}") from exc

    url, cookie, headers = "", "", {}
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        if tok in ("-H", "--header") and i + 1 < len(tokens):
            raw = tokens[i + 1]
            if ":" in raw:
                key, val = raw.split(":", 1)
                headers[key.strip().lower()] = val.strip()
            i += 2
        elif tok in ("-b", "--cookie") and i + 1 < len(tokens):
            cookie = tokens[i + 1].strip()
            i += 2
        elif tok.startswith("http"):
            url = url or tok
            i += 1
        else:
            i += 1

    cookie = cookie or headers.pop("cookie", "")
    authorization = headers.pop("authorization", "")
    extra = {k: v for k, v in headers.items() if k not in PER_REQUEST_HEADERS}
    return Credentials(cookie, authorization, extra, url)


def load_credentials(args) -> Credentials:
    """优先读 request.curl；没有则回退到 cookie.txt + 环境变量。"""
    curl_path = Path(args.curl_file)
    if curl_path.exists() and curl_path.stat().st_size > 0:
        creds = parse_curl(curl_path.read_text(encoding="utf-8"))
        if not creds.cookie and not creds.authorization:
            sys.exit(f"{curl_path} 里没解析出 Cookie 或 Authorization，检查粘贴的内容是否完整。")
        if not creds.authorization:
            print("警告：curl 里没有 authorization 头，接口很可能返回 401。", file=sys.stderr)
        return creds

    cookie = os.environ.get("CIRCLEMS_COOKIE", "").strip()
    token = os.environ.get("CIRCLEMS_TOKEN", "").strip()
    cookie_path = Path(args.cookie_file)
    if not cookie and cookie_path.exists():
        cookie = " ".join(
            ln.strip()
            for ln in cookie_path.read_text(encoding="utf-8").splitlines()
            if ln.strip() and not ln.strip().startswith("#")
        )
    if cookie.lower().startswith("cookie:"):
        cookie = cookie.split(":", 1)[1].strip()
    if token and not token.lower().startswith("bearer"):
        token = f"Bearer {token}"
    if not cookie:
        sys.exit(
            f"没有找到凭据。\n"
            f"推荐做法：在浏览器 DevTools 里对 Search 请求点 Copy → Copy as cURL (bash)，"
            f"整段粘贴到 {curl_path}\n"
            f"（也可以用 {cookie_path} + 环境变量 CIRCLEMS_TOKEN，详见 README.md）"
        )
    return Credentials(cookie, token, {})


def params_from_url(url: str) -> dict:
    if not url:
        return {}
    return {k: v[0] for k, v in urllib.parse.parse_qs(urllib.parse.urlparse(url).query).items()}


# --------------------------------------------------------------------------- #
# 节奏控制：请求间隔 + "看 3 分钟歇 5 分钟" 的排班
# --------------------------------------------------------------------------- #
class Pacer:
    """把限速和浏览时长限制放在一起管。所有等待都持锁，等于全局暂停。"""

    def __init__(self, args, stop: threading.Event):
        self.min_interval = args.delay
        self.max_penalty = 30.0
        self.work = args.work
        self.cooldown = args.cooldown
        self.penalty_step = args.penalty
        self.stop = stop
        self._lock = threading.RLock()
        self._next_slot = 0.0
        self._penalty = 0.0
        self._window_start = None
        self._last_cooldown_end = -1e9
        self._escalation = 0
        self.cooldowns = 0

    # -- 可中断的 sleep --------------------------------------------------- #
    def _sleep(self, seconds: float, label: str = "") -> None:
        if seconds <= 0:
            return
        end = time.monotonic() + seconds
        if seconds >= 20:
            print(f"    {label}暂停 {seconds / 60:.1f} 分钟"
                  f"（{time.strftime('%H:%M:%S', time.localtime(time.time() + seconds))} 恢复）", flush=True)
        while not self.stop.is_set():
            left = end - time.monotonic()
            if left <= 0:
                return
            time.sleep(min(left, 1.0))

    # -- 每次请求前调用 --------------------------------------------------- #
    def before_request(self) -> None:
        with self._lock:
            now = time.monotonic()
            if self._window_start is None:
                self._window_start = now
            elif self.work and now - self._window_start >= self.work:
                print(f"  已连续访问 {fmt_duration(self.work)}，主动冷却，避开站点浏览限制。", flush=True)
                self._enter_cooldown()
            gap = self.min_interval + self._penalty
            start = max(time.monotonic(), self._next_slot)
            self._next_slot = start + gap * random.uniform(0.85, 1.15)
            wait = start - time.monotonic()
        self._sleep(wait)

    def _enter_cooldown(self, seconds: float | None = None) -> None:
        """调用前必须持锁：睡满冷却时间，并开一个新的工作窗口。"""
        self.cooldowns += 1
        self._sleep(self.cooldown if seconds is None else seconds, "冷却中，")
        self._last_cooldown_end = time.monotonic()
        self._window_start = self._last_cooldown_end
        self._next_slot = self._last_cooldown_end

    def hit_limit(self, reason: str, first_try: bool) -> bool:
        """撞上浏览限制。返回 False 表示别的线程刚冷却过，直接重试即可。"""
        with self._lock:
            since = time.monotonic() - self._last_cooldown_end
            # 并发下多个线程会同时吃 401，只让第一个真去冷却，其余先重试一次
            if first_try and since < 5:
                return False
            # 冷却完没多久又被拦 → 说明这个冷却时长不够，逐次加长而不是判死刑
            if since < self.cooldown * 3:
                self._escalation = min(self._escalation + 1, 4)
            else:
                self._escalation = 0
            wait = self.cooldown * (1.5 ** self._escalation)
            print(f"  {reason} → 判定为站点浏览限制，冷却 {fmt_duration(wait)}"
                  + ("（上次冷却后又被拦，本次加长）" if self._escalation else "") + "。", flush=True)
            self._enter_cooldown(wait)
            return True

    def penalize(self) -> float:
        with self._lock:
            self._penalty = min(self._penalty + self.penalty_step, self.max_penalty)
            return self._penalty

    def relax(self) -> None:
        with self._lock:
            if self._penalty:
                self._penalty = max(0.0, self._penalty * 0.85 - 0.05)


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
_local = threading.local()


def get_session(creds: Credentials) -> requests.Session:
    """每个线程一个 Session（requests.Session 并发复用不安全）。"""
    sess = getattr(_local, "session", None)
    if sess is None:
        sess = requests.Session()
        sess.headers.update(creds.headers())
        _local.session = sess
    return sess


def trace_headers() -> dict:
    """模仿 Application Insights 的追踪头，每次请求都换新的。"""
    trace, span = secrets.token_hex(16), secrets.token_hex(8)
    return {"traceparent": f"00-{trace}-{span}-01", "request-id": f"|{trace}.{span}"}


def build_params(args, page: int) -> dict:
    params = {
        "area": args.area,
        "genresCsv": args.genres,
        "blocksCsv": args.blocks,
        "canUseElectronicPayment": "true" if args.pay else "false",
        "favoriteMemo": "true" if args.favorite_memo else "false",
        "sort": str(args.sort),
        "page": str(page),
        "isSearchCircleName": "true",
        "isSearchAuthor": "true",
        "isSearchProductInfo": "true",
        "cut": "web",
        "view": "web",
        "event_id": str(args.event_id),
        "isMain": "true",
        "count": str(args.count),
        "t": str(int(time.time() * 1000)),
    }
    if args.keyword:
        params["keyword"] = args.keyword
    return params


def fetch_page(args, creds: Credentials, pacer: Pacer, page: int, had_success: threading.Event) -> dict:
    """取一页，返回原始 payload。失败按退避重试。"""
    last_err = None
    attempt = 0
    limit_retries = 0   # 真正冷却过几次
    saw_limit = 0       # 收到过几次 401/403
    while attempt < args.retries and not pacer.stop.is_set():
        attempt += 1
        pacer.before_request()
        if pacer.stop.is_set():
            raise KeyboardInterrupt
        try:
            resp = get_session(creds).get(
                BASE_URL, params=build_params(args, page),
                headers=trace_headers(), timeout=args.timeout,
            )
        except requests.RequestException as exc:
            last_err = exc
            wait = min(2 ** attempt, 30)
            print(f"  [p{page}] 网络异常 {exc.__class__.__name__}，{wait:.0f}s 后重试 "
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
                    raise AuthError(f"第 {page} 页返回了 HTML 而非 JSON，凭据可能已失效：{snippet}")
                last_err = ValueError(f"JSON 解析失败: {snippet}")
                pacer._sleep(2 ** attempt)
                continue
            status = payload.get("status") if isinstance(payload, dict) else None
            if status is not None and status != 200:
                raise RuntimeError(f"第 {page} 页接口返回 status={status}: {str(payload)[:200]}")
            return payload

        if resp.status_code in (401, 403, 419):
            if not had_success.is_set():
                raise AuthError(
                    f"第一个请求就返回 {resp.status_code}，凭据无效或已过期。"
                    "请重新从浏览器复制一份 curl。"
                )
            # 已经成功过 → 多半是浏览时长限制，而不是凭据坏了
            saw_limit += 1
            if pacer.hit_limit(f"[p{page}] HTTP {resp.status_code}", first_try=saw_limit == 1):
                limit_retries += 1
                if limit_retries > args.limit_retries:
                    raise AuthError(
                        f"冷却 {args.limit_retries} 次（逐次加长）后第 {page} 页仍返回 "
                        f"{resp.status_code}，凭据大概率已过期，请重新复制 curl。"
                    )
            attempt -= 1  # 浏览限制不算进普通重试次数
            continue

        if resp.status_code == 429 or resp.status_code >= 500:
            retry_after = resp.headers.get("Retry-After", "")
            wait = float(retry_after) if retry_after.strip().isdigit() else min(2 ** attempt, 60)
            level = pacer.penalize()
            print(f"  [p{page}] HTTP {resp.status_code}，等待 {wait:.0f}s，"
                  f"全局间隔 +{level:.1f}s ({attempt}/{args.retries})", file=sys.stderr, flush=True)
            pacer._sleep(wait)
            last_err = RuntimeError(f"HTTP {resp.status_code}")
            continue

        raise RuntimeError(f"第 {page} 页返回意外状态 {resp.status_code}: {resp.text[:200]}")

    if pacer.stop.is_set():
        raise KeyboardInterrupt
    raise RuntimeError(f"第 {page} 页重试 {args.retries} 次仍失败: {last_err}")


# --------------------------------------------------------------------------- #
# 响应解析（以实测字段为准，另留自适应兜底）
# --------------------------------------------------------------------------- #
LIST_KEYS = ("circles", "list", "items", "data", "results", "rows")
TOTAL_KEYS = ("maxcount", "maxCount", "total", "totalCount", "allCount", "hitCount")
ID_KEYS = ("wcid", "circlemsId", "id", "circleId")

PREFERRED_ORDER = [
    "wcid", "circlemsId", "name", "writer", "day", "hallNumber", "block", "space",
    "location", "genre", "is2SP", "isMain", "geoKeys", "rankingScore",
    "updateId", "lastUpdateAt",
]


def extract_records(payload) -> list:
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    for key in LIST_KEYS:
        val = payload.get(key)
        if isinstance(val, list):
            return val
        if isinstance(val, dict):
            inner = extract_records(val)
            if inner:
                return inner
    for val in payload.values():  # 兜底：任意 list-of-dict
        if isinstance(val, list) and val and isinstance(val[0], dict):
            return val
    return []


def extract_total(payload) -> int | None:
    if not isinstance(payload, dict):
        return None
    for key in TOTAL_KEYS:
        val = payload.get(key)
        if isinstance(val, int) and val >= 0:
            return val
        if isinstance(val, str) and val.isdigit():
            return int(val)
    return None


# --------------------------------------------------------------------------- #
# fetch
# --------------------------------------------------------------------------- #
def page_file(pages_dir: Path, page: int) -> Path:
    return pages_dir / f"page_{page:04d}.json"


def cmd_fetch(args) -> None:
    creds = load_credentials(args)
    stop = threading.Event()
    had_success = threading.Event()
    pacer = Pacer(args, stop)
    pages_dir = Path(args.out) / f"event{args.event_id}" / "pages"
    pages_dir.mkdir(parents=True, exist_ok=True)

    def already_done(page: int) -> bool:
        f = page_file(pages_dir, page)
        return not args.force and f.exists() and f.stat().st_size > 2

    def read_page(page: int):
        return json.loads(page_file(pages_dir, page).read_text(encoding="utf-8"))

    def save(page: int, payload) -> int:
        page_file(pages_dir, page).write_text(
            json.dumps(payload, ensure_ascii=False), encoding="utf-8"
        )
        return len(extract_records(payload))

    first_page = args.start_page
    if already_done(first_page):
        payload = read_page(first_page)
        print(f"[p{first_page}] 已存在，跳过")
    else:
        payload = fetch_page(args, creds, pacer, first_page, had_success)
        print(f"[p{first_page}] {save(first_page, payload)} 条")

    first_n = len(extract_records(payload))
    if not first_n:
        print("第一页没有数据，检查筛选条件或 event_id。")
        return

    last_page = args.end_page
    if last_page is None:
        total = extract_total(payload)
        if total:
            last_page = math.ceil(total / args.count)
            done = sum(1 for p in range(1, last_page + 1) if already_done(p))
            eta = estimate(args, last_page - done)
            print(f"接口报告总计 {total} 条 → 共 {last_page} 页（每页 {args.count}）"
                  f"，待抓 {last_page - done} 页，预计 {eta}")
        else:
            print("未能识别总数，改为逐批探测直到没有数据为止。")

    lock = threading.Lock()
    stats = {"pages": 1, "records": first_n, "fetched": 0 if already_done(first_page) else 1}
    page_counts = {first_page: first_n}

    def worker(page: int) -> bool:
        if stop.is_set():
            return False
        note = ""
        if already_done(page):
            n = len(extract_records(read_page(page)))
            note = " 已存在，跳过"
        else:
            try:
                data = fetch_page(args, creds, pacer, page, had_success)
            except AuthError:
                stop.set()  # 别让后面排队的页继续拿失效凭据去撞 401
                raise
            n = save(page, data)
            with lock:
                stats["fetched"] += 1
        with lock:
            stats["pages"] += 1
            stats["records"] += n
            page_counts[page] = n
            done = stats["pages"]
        print(f"[p{page}] {n} 条{note}"
              + (f"  ({done}/{last_page})" if last_page else ""), flush=True)
        return n > 0

    def probe_from(pool, start: int) -> None:
        """总页数未知时：一批批往后推，直到整批都没数据。"""
        page = start
        while not stop.is_set():
            batch = list(range(page, page + args.concurrency))
            if not any(list(pool.map(worker, batch))):
                break
            page += args.concurrency

    try:
        with ThreadPoolExecutor(max_workers=args.concurrency) as pool:
            if last_page:
                if last_page > first_page:
                    list(pool.map(worker, range(first_page + 1, last_page + 1)))
                # 末页仍是满的 → 总数可能被低估，继续往后探
                if args.end_page is None and page_counts.get(last_page, 0) >= args.count:
                    print(f"第 {last_page} 页仍是满的，继续往后探测。")
                    probe_from(pool, last_page + 1)
            else:
                probe_from(pool, first_page + 1)
    except KeyboardInterrupt:
        stop.set()
        print("\n已中断。再次运行 fetch 会从未下载的页继续。", file=sys.stderr)
        return

    print(f"\n完成：{stats['pages']} 页 / {stats['records']} 条"
          + (f"，冷却 {pacer.cooldowns} 次" if pacer.cooldowns else "")
          + f"，原始数据在 {pages_dir}")


def estimate(args, pages_left: int) -> str:
    """按限速 + 冷却排班粗估耗时。"""
    if pages_left <= 0:
        return "0 分钟"
    per_req = args.delay / max(1, args.concurrency)
    seconds = pages_left * per_req
    if args.work:
        seconds += (seconds // args.work) * args.cooldown
    return fmt_duration(seconds)


# --------------------------------------------------------------------------- #
# merge
# --------------------------------------------------------------------------- #
def flatten(obj, prefix: str = "") -> dict:
    out = {}
    if isinstance(obj, dict):
        for key, val in obj.items():
            out.update(flatten(val, f"{prefix}.{key}" if prefix else str(key)))
    elif isinstance(obj, list):
        if obj and all(not isinstance(x, (dict, list)) for x in obj):
            out[prefix] = "|".join("" if x is None else str(x) for x in obj)
        elif obj:
            out[prefix] = json.dumps(obj, ensure_ascii=False)
        else:
            out[prefix] = ""
    else:
        out[prefix] = "" if obj is None else obj
    return out


def record_id(rec: dict):
    for key in ID_KEYS:
        if rec.get(key) not in (None, ""):
            return f"{key}:{rec[key]}"
    return None


def cmd_merge(args) -> None:
    base = Path(args.out) / f"event{args.event_id}"
    pages_dir = base / "pages"
    if not pages_dir.exists():
        sys.exit(f"没有找到 {pages_dir}，先运行 fetch。")

    files = sorted(pages_dir.glob("page_*.json"),
                   key=lambda p: int(re.search(r"\d+", p.name).group()))
    if not files:
        sys.exit(f"{pages_dir} 里没有分页文件。")

    records, seen, dupes = [], set(), 0
    for f in files:
        try:
            payload = json.loads(f.read_text(encoding="utf-8"))
        except ValueError:
            print(f"跳过损坏的文件 {f.name}", file=sys.stderr)
            continue
        for rec in extract_records(payload):
            if not isinstance(rec, dict):
                continue
            rid = record_id(rec)
            if rid is not None:
                if rid in seen:
                    dupes += 1
                    continue
                seen.add(rid)
            records.append(rec)

    jsonl_path = base / "circles.jsonl"
    with jsonl_path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")

    flat = [flatten(r) for r in records]
    columns: list[str] = []
    for row in flat:
        for key in row:
            if key not in columns:
                columns.append(key)
    columns.sort(key=lambda c: (
        PREFERRED_ORDER.index(c) if c in PREFERRED_ORDER else len(PREFERRED_ORDER), c))

    csv_path = base / "circles.csv"
    with csv_path.open("w", encoding="utf-8-sig", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=columns, extrasaction="ignore")
        writer.writeheader()
        writer.writerows(flat)

    print(f"合并 {len(files)} 页 → {len(records)} 条" + (f"（去重 {dupes} 条）" if dupes else ""))
    print(f"  {jsonl_path}")
    print(f"  {csv_path}")
    missing = [f.name for f in files if not extract_records(json.loads(f.read_text(encoding='utf-8')))]
    if missing:
        print(f"  注意：{len(missing)} 个分页文件没有记录（可能是探测到的空尾页）")


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="抓取 webcatalog.circle.ms 的社团列表",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("command", nargs="?", default="run", choices=["run", "fetch", "merge"])
    # 查询条件
    p.add_argument("--event-id", type=int, default=230, help="活动 ID")
    p.add_argument("--count", type=int, default=100, help="每页条数")
    p.add_argument("--sort", type=int, default=1, help="排序方式")
    p.add_argument("--area", default="", help="area 参数")
    p.add_argument("--genres", default="", help="genresCsv，逗号分隔")
    p.add_argument("--blocks", default="", help="blocksCsv，逗号分隔")
    p.add_argument("--keyword", default="", help="关键字搜索（可选）")
    p.add_argument("--pay", action="store_true", help="只看支持电子支付的社团")
    p.add_argument("--favorite-memo", action="store_true", help="只看有收藏备注的")
    # 抓取节奏
    p.add_argument("--start-page", type=int, default=1)
    p.add_argument("--end-page", type=int, default=None, help="不指定则按 maxcount 自动判断")
    p.add_argument("--concurrency", type=int, default=2, help="并发数，站点限并发，别调高")
    p.add_argument("--delay", type=float, default=1.0, help="全局最小请求间隔（秒）")
    p.add_argument("--work", type=float, default=150, help="连续访问多少秒后主动冷却，0 表示关闭")
    p.add_argument("--cooldown", type=float, default=300, help="每次冷却多少秒")
    p.add_argument("--limit-retries", type=int, default=3, help="单页最多因浏览限制冷却几次")
    p.add_argument("--penalty", type=float, default=2.0, help="被 429 限流后追加的全局间隔（秒）")
    p.add_argument("--retries", type=int, default=5, help="单页最大普通重试次数")
    p.add_argument("--timeout", type=float, default=30.0)
    p.add_argument("--force", action="store_true", help="忽略已下载的分页，全部重下")
    # 输入输出
    p.add_argument("--curl-file", default=str(ROOT / "request.curl"), help="DevTools 复制出来的 curl")
    p.add_argument("--cookie-file", default=str(ROOT / "cookie.txt"), help="备用：只放 Cookie")
    p.add_argument("--out", default=str(ROOT / "out"))
    return p


def main() -> None:
    args = build_parser().parse_args()
    try:
        if args.command in ("run", "fetch"):
            cmd_fetch(args)
        if args.command in ("run", "merge"):
            cmd_merge(args)
    except AuthError as exc:
        sys.exit(f"\n凭据失效：{exc}\n"
                 f"重新在浏览器里 Copy as cURL (bash) 覆盖 {args.curl_file} 即可，"
                 "已下载的分页会保留，重跑同一条命令继续。")


if __name__ == "__main__":
    main()
