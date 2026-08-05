#!/usr/bin/env python3
"""抓取 circle_details_344.csv 里每个社团 Twitter 账号的粉丝数.

    python fetch_twitter_followers.py --limit 5   # 先小规模验证
    python fetch_twitter_followers.py              # 跑全量

抓取路线抄自另一个项目（nitter 镜像 + curl_cffi TLS 指纹伪装 + Anubis PoW 反爬解题），
去掉了那边 Modal 部署 / 容器内代理 / 云端 Dict 落库的基础设施，换成本机跑 + 本地
JSON 文件做断点续抓。

nitter 用户主页顶部的 Followers 计数是公开信息，不需要登录。多个镜像轮换，命中
反爬挑战就地解一次 PoW（纯 CPU、毫秒级）换取 cookie，解出的 cookie 会缓存到本地，
重跑脚本不用重新解题。

输出：在原 CSV 基础上加一列 Twitter粉丝数，存成 circle_details_344_with_followers.csv；
抓取失败的详细原因存在 out/twitter_followers_cache.json 里，方便排查。中途 Ctrl+C
中断后重跑同一条命令，已抓到的账号会跳过，直接续抓剩下的。
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import hashlib
import json
import re
import sys
import time
from pathlib import Path
from urllib.parse import quote, urlsplit

ROOT = Path(__file__).resolve().parent

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

# --------------------------------------------------------------------------- #
# 抓取参数（抄自参考项目 config.py，只留跟单次请求相关的部分）
# --------------------------------------------------------------------------- #
IMPERSONATE = "safari17_2_ios"       # 已实测可过检的 TLS 指纹
MIRRORS = (
    "https://nitter.net",           # 主实例：无挑战、最快
    "https://nitter.catsarch.com",  # Anubis 备用（难度低）
    "https://nitter.tiekoetter.com",
)
REQUEST_TIMEOUT = 8
MAX_ATTEMPTS = 4          # 覆盖 net -> cats -> tiek -> net 一轮
RETRY_DELAY = 1.5         # 同实例一般瞬时错误的退避
RATELIMIT_DELAY = 4.0     # 429/限速需要更长冷却
NOTFOUND_DELAY = 3.0      # 假 404 源于坏 token，退避等实例轮到好 token
SWITCH_DELAY = 0.3        # 换到不同实例只需最小间隔
BATCH_INTERVAL = 2.5      # 顺序抓取时，每个账号之间的间隔

_RETRY_DELAYS = {"ratelimited": RATELIMIT_DELAY, "notfound": NOTFOUND_DELAY}
_DETERMINISTIC_KINDS = ("permanent",)  # 这个状态重试无意义（受保护/被封）


class ScrapeError(Exception):
    def __init__(self, kind: str, detail: str):
        super().__init__(f"[{kind}] {detail}")
        self.kind = kind
        self.detail = detail


# --------------------------------------------------------------------------- #
# Anubis PoW 挑战求解（原样抄自参考项目 anubis.py，纯逻辑不触网）
# --------------------------------------------------------------------------- #
_PASS_PATH = "/.within.website/x/cmd/anubis/api/pass-challenge"
_POW_CAP = 8_000_000  # 算力上限，约覆盖到 difficulty 5；超出说明难度异常


def has_challenge(html: str) -> bool:
    return "anubis_challenge" in html


def parse_challenge(html: str) -> dict:
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "html.parser")
    ch = json.loads(soup.find("script", id="anubis_challenge").get_text())["challenge"]
    prefix_node = soup.find("script", id="anubis_base_prefix")
    base_prefix = json.loads(prefix_node.get_text()) if prefix_node else ""
    return {
        "id": ch["id"],
        "random_data": ch["randomData"],
        "difficulty": int(ch["difficulty"]),
        "base_prefix": base_prefix or "",
    }


def solve_pow(random_data: str, difficulty: int) -> tuple:
    """暴力求 nonce 使 SHA-256(random_data + nonce) 有 difficulty 个前导零 nibble。"""
    target = "0" * difficulty
    for nonce in range(_POW_CAP):
        digest = hashlib.sha256(f"{random_data}{nonce}".encode()).hexdigest()
        if digest.startswith(target):
            return nonce, digest
    raise Exception(f"Anubis PoW 超过 {_POW_CAP} 次未解出 (difficulty={difficulty})")


def build_pass_url(page_url: str, ch: dict, nonce: int, digest: str, elapsed_ms: int) -> str:
    sp = urlsplit(page_url)
    host = f"{sp.scheme}://{sp.netloc}"
    return (
        f"{host}{ch['base_prefix']}{_PASS_PATH}"
        f"?id={ch['id']}&response={digest}&nonce={nonce}"
        f"&redir={quote(page_url, safe='')}&elapsedTime={elapsed_ms}"
    )


def _domain_matches(cookie_domain: str, netloc: str) -> bool:
    d = cookie_domain.lstrip(".")
    return netloc == d or netloc.endswith("." + d)


def dump_cookies(session, base_url: str) -> list:
    netloc = urlsplit(base_url).netloc
    return [
        {"name": c.name, "value": c.value, "domain": c.domain, "path": c.path or "/"}
        for c in session.cookies.jar
        if _domain_matches(c.domain, netloc)
    ]


def restore_cookies(session, records: list) -> None:
    for c in records:
        session.cookies.set(
            c["name"], c["value"], domain=c["domain"], path=c.get("path", "/")
        )


# --------------------------------------------------------------------------- #
# nitter 页面解析（错误分类抄自参考项目 parser.py，粉丝数解析是新写的）
# --------------------------------------------------------------------------- #
_PERMANENT_MARKERS = ("tweets are protected", "been suspended", "account is suspended")
_NOTFOUND_MARKERS = ("not found",)
_RATELIMIT_MARKERS = ("rate limit", "no auth tokens", "try again later", "instance has been")


def _extract_error(html: str) -> str:
    """提取 nitter 页面 error-panel 的文本；没有则回退到正文摘要。"""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    panel = soup.select_one(".error-panel")
    node = panel or soup.body
    text = " ".join(node.get_text(" ", strip=True).split()) if node else ""
    return text[:200] or "(响应无正文)"


def _classify_error(detail: str) -> str:
    low = detail.lower()
    if any(m in low for m in _PERMANENT_MARKERS):
        return "permanent"
    if any(m in low for m in _NOTFOUND_MARKERS):
        return "notfound"
    if any(m in low for m in _RATELIMIT_MARKERS):
        return "ratelimited"
    return "transient"


def _parse_count(text: str) -> int:
    text = text.strip().replace(",", "")
    mult = 1
    if text[-1:].upper() == "K":
        mult, text = 1000, text[:-1]
    elif text[-1:].upper() == "M":
        mult, text = 1_000_000, text[:-1]
    return int(float(text) * mult)


def _parse_followers(html: str) -> int | None:
    """从用户主页解析 Followers 计数：nitter 模板把统计放在
    <li class="followers"><a><span class="profile-stat-header">Followers</span>
    <span class="profile-stat-num">123</span></a></li> 里（实测 nitter.net 页面结构）。"""
    from bs4 import BeautifulSoup

    soup = BeautifulSoup(html, "lxml")
    num = soup.select_one("li.followers .profile-stat-num")
    if num is None:
        return None
    try:
        return _parse_count(num.get_text(strip=True))
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# 抓取循环（结构抄自参考项目 Scraper._scrape_http，去掉 deadline 预算分摊那套）
# --------------------------------------------------------------------------- #
async def _fetch_one(session, username: str) -> int:
    """取一个账号的粉丝数；命中 Anubis 挑战会就地解题换 cookie 再重取。"""
    from curl_cffi import CurlError

    async def _get(url):
        return await session.get(url, impersonate=IMPERSONATE, timeout=REQUEST_TIMEOUT)

    async def _fetch(base):
        url = f"{base}/{username}"
        r = await _get(url)
        if not has_challenge(r.text):
            return r
        ch = parse_challenge(r.text)
        t0 = time.time()
        # PoW 是纯 CPU 循环，丢线程里跑，别阻塞其它并发
        nonce, digest = await asyncio.to_thread(solve_pow, ch["random_data"], ch["difficulty"])
        elapsed_ms = int((time.time() - t0) * 1000)
        await _get(build_pass_url(url, ch, nonce, digest, elapsed_ms))
        print(f"    [anubis] {base} 解题通过 nonce={nonce} diff={ch['difficulty']} {elapsed_ms}ms")
        return await _get(url)

    async def _try_once(base):
        try:
            r = await _fetch(base)
        except CurlError as e:
            return None, ScrapeError("transient", f"传输层错误: {e}")

        if r.status_code != 200:
            detail = _extract_error(r.text)
            return None, ScrapeError(_classify_error(detail), f"HTTP {r.status_code} | {detail}")

        followers = _parse_followers(r.text)
        if followers is not None:
            return followers, None

        # 页面正常返回但没解出粉丝数：可能是挑战没通过，也可能是受保护/被封/不存在
        if has_challenge(r.text):
            return None, ScrapeError("transient", "Anubis 挑战未通过")
        detail = _extract_error(r.text)
        return None, ScrapeError(_classify_error(detail), f"未找到粉丝数 | {detail}")

    last_err = ScrapeError("transient", "未执行")
    prev_base = None
    for attempt in range(MAX_ATTEMPTS):
        base = MIRRORS[attempt % len(MIRRORS)]
        if attempt:
            delay = SWITCH_DELAY if base != prev_base else _RETRY_DELAYS.get(last_err.kind, RETRY_DELAY)
            await asyncio.sleep(delay)
            print(f"    重试 {attempt + 1}/{MAX_ATTEMPTS}({username}) @ {base} | 上次: {last_err}")
        followers, err = await _try_once(base)
        if followers is not None:
            return followers
        last_err = err
        prev_base = base
        if err.kind in _DETERMINISTIC_KINDS:
            break
    raise last_err


# --------------------------------------------------------------------------- #
# 本地缓存：Anubis cookie + 抓取结果（替代参考项目里的 modal.Dict）
# --------------------------------------------------------------------------- #
def load_json(path: Path) -> dict:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            print(f"警告：{path} 内容损坏，忽略", file=sys.stderr)
    return {}


def save_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


# --------------------------------------------------------------------------- #
# 从 CSV 解析 handle
# --------------------------------------------------------------------------- #
HANDLE_RE = re.compile(r"(?:twitter|x)\.com/([A-Za-z0-9_]+)")
TWITTER_COL = "Twitter"


def extract_handle(cell: str) -> str | None:
    m = HANDLE_RE.search(cell)
    return m.group(1) if m else None


def load_rows(csv_path: Path) -> list[dict]:
    with csv_path.open(encoding="utf-8-sig", newline="") as f:
        reader = csv.DictReader(f)
        rows = list(reader)
        fieldnames = reader.fieldnames or []
    if TWITTER_COL not in fieldnames:
        sys.exit(f"{csv_path} 里没有 {TWITTER_COL} 列，检查文件是否对。")
    return rows


# --------------------------------------------------------------------------- #
# 主流程
# --------------------------------------------------------------------------- #
async def run_fetch(handles: list[str], cache: dict, cache_path: Path,
                     cookie_path: Path, force: bool) -> None:
    from curl_cffi.requests import AsyncSession

    cookies = load_json(cookie_path)
    async with AsyncSession() as session:
        for entry in cookies.values():
            restore_cookies(session, entry.get("cookies", []))

        todo = [h for h in handles if force or h not in cache]
        skipped = len(handles) - len(todo)
        if skipped:
            print(f"{skipped} 个已在缓存里，跳过；待抓 {len(todo)} 个。")
        if not todo:
            print("全部已抓完。")
            return

        for i, handle in enumerate(todo, 1):
            try:
                followers = await _fetch_one(session, handle)
                cache[handle] = {
                    "followers": followers, "status": "ok",
                    "detail": "", "fetched_at": time.time(),
                }
                print(f"[{i}/{len(todo)}] {handle}: {followers}")
            except ScrapeError as e:
                cache[handle] = {
                    "followers": None, "status": e.kind,
                    "detail": e.detail, "fetched_at": time.time(),
                }
                print(f"[{i}/{len(todo)}] {handle}: 失败 [{e.kind}] {e.detail}", file=sys.stderr)
            save_json(cache_path, cache)  # 每抓完一个就落盘，支持断点续抓

            for base in MIRRORS:
                records = dump_cookies(session, base)
                if records:
                    cookies[base] = {"cookies": records, "ts": time.time()}
            save_json(cookie_path, cookies)

            if i < len(todo):
                await asyncio.sleep(BATCH_INTERVAL)


def write_output(rows: list[dict], cache: dict, out_path: Path) -> None:
    fieldnames = (list(rows[0].keys()) + ["Twitter粉丝数"]) if rows else ["Twitter粉丝数"]
    for row in rows:
        handle = extract_handle(row.get(TWITTER_COL, "") or "")
        entry = cache.get(handle) if handle else None
        followers = entry.get("followers") if entry else None
        row["Twitter粉丝数"] = followers if followers is not None else ""
    with out_path.open("w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        writer.writerows(rows)
    ok = sum(1 for r in rows if r["Twitter粉丝数"] != "")
    print(f"已写出 {out_path}（{ok}/{len(rows)} 行有粉丝数）")


def main() -> None:
    p = argparse.ArgumentParser(description="抓取社团 Twitter 粉丝数（nitter 镜像）")
    p.add_argument("--csv", default=str(ROOT / "circle_details_344.csv"))
    p.add_argument("--out", default=None, help="默认在输入文件名后加 _with_followers")
    p.add_argument("--cache", default=str(ROOT / "out" / "twitter_followers_cache.json"))
    p.add_argument("--cookie-file", default=str(ROOT / "out" / "anubis_cookies.json"))
    p.add_argument("--limit", type=int, default=None, help="只抓前 N 个，方便先小规模验证")
    p.add_argument("--force", action="store_true", help="忽略缓存，全部重抓")
    args = p.parse_args()

    csv_path = Path(args.csv)
    if not csv_path.exists():
        sys.exit(f"找不到 {csv_path}")
    out_path = Path(args.out) if args.out else csv_path.with_name(
        csv_path.stem + "_with_followers" + csv_path.suffix)
    cache_path = Path(args.cache)

    rows = load_rows(csv_path)
    handles, seen = [], set()
    for row in rows:
        h = extract_handle(row.get(TWITTER_COL, "") or "")
        if h and h not in seen:
            seen.add(h)
            handles.append(h)
    print(f"从 {csv_path} 读到 {len(rows)} 行，{len(handles)} 个不重复的 Twitter 账号。")
    if args.limit:
        handles = handles[:args.limit]
        print(f"--limit {args.limit}：只抓前 {len(handles)} 个。")

    cache = load_json(cache_path)
    try:
        asyncio.run(run_fetch(handles, cache, cache_path, Path(args.cookie_file), args.force))
    except KeyboardInterrupt:
        print("\n已中断，缓存已增量保存，重跑同一条命令可从断点继续。", file=sys.stderr)
    finally:
        write_output(rows, cache, out_path)


if __name__ == "__main__":
    main()
