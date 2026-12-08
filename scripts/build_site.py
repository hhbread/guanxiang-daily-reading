#!/usr/bin/env python3
"""
配置驱动的静态阅读精选站构建器（观象日读 · 东方书卷风中文阅读精选版）。

核心流程：
1. 读取 config.json 与历史状态 data/state.json；
2. 扫描 data/inbox/YYYY-MM-DD.json，对新增候选文章执行前置 HTTP 可用性体检；
3. 按配置比例将通过体检的文章与高权威典籍参考池混编，生成 95-145 字独立编者按；
4. 依据 7 天归档重温规则自动抽取历史佳作（单条最多重温 2 次，重跑完全幂等）；
5. 渲染东方宣纸书卷风静态站点 dist/（含 JSON-LD、Canonical、OG、RSS 2.0 + WebSub Hub、Sitemap、robots.txt）；
6. 同步更新仓库根目录 README.md（按日期倒序展示近 30 期每日书单）；
7. 支持在部署完成后向 WebSub Hub 发送订阅更新通知。
"""

from __future__ import annotations

import argparse
import asyncio
import datetime as dt
import hashlib
import html
import json
import re
import sys
from email.utils import format_datetime
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx


ROOT_DIR = Path(__file__).resolve().parent.parent
CONFIG_PATH = ROOT_DIR / "config.json"
INBOX_DIR = ROOT_DIR / "data" / "inbox"
STATE_PATH = ROOT_DIR / "data" / "state.json"
DIST_DIR = ROOT_DIR / "dist"
README_PATH = ROOT_DIR / "README.md"

DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
WHITESPACE_RE = re.compile(r"\s+")
CJK_RE = re.compile(r"[\u4e00-\u9fff]")


class HeadMetaParser(HTMLParser):
    """轻量 HTML 解析器：仅提取 <title> 与 <meta name='robots'|'googlebot'> 内容。"""

    def __init__(self) -> None:
        super().__init__()
        self.in_title = False
        self.title_parts: list[str] = []
        self.robots_contents: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_lower = tag.lower()
        if tag_lower == "title":
            self.in_title = True
        elif tag_lower == "meta":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            name = attr_map.get("name", "").strip().lower()
            if name in {"robots", "googlebot"}:
                content = attr_map.get("content", "").strip().lower()
                if content:
                    self.robots_contents.append(content)

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title":
            self.in_title = False

    def handle_data(self, data: str) -> None:
        if self.in_title:
            self.title_parts.append(data)

    @property
    def title(self) -> str:
        return WHITESPACE_RE.sub(" ", "".join(self.title_parts)).strip()


def load_json(path: Path, default: Any) -> Any:
    """读取 JSON 文件；若文件不存在则返回默认值。"""
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json(path: Path, payload: Any) -> None:
    """以格式化 UTF-8 写入 JSON 文件，自动创建父目录。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def normalize_url(raw_url: str) -> str:
    """规范化 URL 用于去重：移除常见追踪参数与 fragment，统一小写协议与域名。"""
    raw_url = raw_url.strip()
    parsed = urlparse(raw_url)
    scheme = (parsed.scheme or "https").lower()
    netloc = parsed.netloc.lower()
    path = parsed.path or "/"
    ignored_params = {"utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "ref", "fbclid", "gclid"}
    filtered_q = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=False) if k.lower() not in ignored_params]
    query = urlencode(filtered_q)
    return urlunparse((scheme, netloc, path, "", query, ""))


def extract_domain(url: str) -> str:
    """提取易读的来源域名（去掉 www. 前缀）。"""
    host = urlparse(url).netloc.lower()
    return host[4:] if host.startswith("www.") else host


def count_text_units(text: str, language: str = "zh-CN") -> int:
    """统计文本长度：中文按有效字符数计算，英文按词数计算。"""
    cleaned = WHITESPACE_RE.sub(" ", text).strip()
    if not cleaned:
        return 0
    if language.lower().startswith("zh") or len(CJK_RE.findall(cleaned)) > len(cleaned) * 0.3:
        return len(re.sub(r"\s+", "", cleaned))
    return len(cleaned.split())


def craft_editors_note(
    raw_summary: str,
    title: str,
    topic: str,
    url: str,
    digest_cfg: dict[str, Any],
    language: str,
) -> str:
    """
    生成符合配置字数区间（中文默认 95-145 字）的独立编者按。
    - 保留原文摘要的核心信息；
    - 偏短时基于 URL 哈希确定性选取配置模板自然补全，保证每次构建结果一致；
    - 偏长时优先在句末标点处平滑截断。
    """
    min_units = int(digest_cfg.get("editors_note_min_words", 95))
    max_units = int(digest_cfg.get("editors_note_max_words", 145))
    templates: list[str] = digest_cfg.get("note_enrichment_templates", [])
    is_zh = language.lower().startswith("zh")

    text = WHITESPACE_RE.sub(" ", (raw_summary or "")).strip()
    if not text:
        text = (
            f"本文围绕《{title}》展开，从「{topic}」的脉络切入，条理分明地梳理了相关典籍源流与实践观察。"
            if is_zh
            else f"An illuminating essay on {title}, exploring {topic.lower()} with clear context."
        )
    if text and text[-1] not in ".!?。！？":
        text += "。" if is_zh else "."

    if templates and count_text_units(text, language) < min_units:
        digest_idx = int(hashlib.sha256(url.encode("utf-8")).hexdigest()[:8], 16)
        used = 0
        while count_text_units(text, language) < min_units and used < len(templates):
            tpl = templates[(digest_idx + used) % len(templates)]
            addition = tpl.format(topic=topic or "传统文化", title=title)
            sep = "" if is_zh else " "
            text = f"{text}{sep}{addition}".strip()
            used += 1

    if count_text_units(text, language) > max_units:
        if is_zh:
            candidate = text[:max_units]
            last_end = max(candidate.rfind("。"), candidate.rfind("！"), candidate.rfind("？"))
            if last_end != -1 and count_text_units(candidate[: last_end + 1], language) >= min_units:
                return candidate[: last_end + 1]
            clipped = candidate.rstrip("，、；：,: ")
            if clipped and clipped[-1] not in "。！？":
                clipped += "。"
            return clipped
        words = text.split()
        candidate = " ".join(words[:max_units])
        last_end = max(candidate.rfind("."), candidate.rfind("!"), candidate.rfind("?"))
        if last_end != -1 and count_text_units(candidate[: last_end + 1], language) >= min_units:
            return candidate[: last_end + 1]
        return candidate.rstrip(",;:- ") + "."

    return text


async def check_single_url(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    item: dict[str, Any],
    hc_cfg: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """
    前置 URL 可用性体检：
    1. 协议合法性校验；
    2. HTTP 响应必须严格为 200；
    3. 最终落地地址不得跳转至登录/授权页；
    4. 响应头 X-Robots-Tag 及 HTML meta robots/googlebot 不得含 noindex（不拦截 nofollow）；
    5. 页面标题不得命中登录墙关键词。
    """
    url = str(item.get("url", "")).strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False, "invalid_url_scheme", item

    login_url_patterns = [p.lower() for p in hc_cfg.get("login_url_patterns", [])]
    login_title_keywords = [k.lower() for k in hc_cfg.get("login_title_keywords", [])]

    async with semaphore:
        try:
            resp = await client.get(url)
        except httpx.TimeoutException:
            return False, "request_timeout", item
        except httpx.HTTPError as exc:
            return False, f"http_error:{type(exc).__name__}", item

    if resp.status_code != 200:
        return False, f"http_status_{resp.status_code}", item

    final_url = str(resp.url)
    final_parsed = urlparse(final_url)
    path_and_query = f"{final_parsed.path}?{final_parsed.query}".lower()
    for pat in login_url_patterns:
        if pat in path_and_query:
            return False, f"redirected_to_login({pat})", item

    x_robots = resp.headers.get("x-robots-tag", "").lower()
    if "noindex" in x_robots:
        return False, "header_x_robots_noindex", item

    content_type = resp.headers.get("content-type", "").lower()
    if "html" in content_type or not content_type:
        head_snippet = resp.text[:65536]
        parser = HeadMetaParser()
        try:
            parser.feed(head_snippet)
        except Exception:
            pass

        for meta_val in parser.robots_contents:
            if "noindex" in meta_val:
                return False, "meta_robots_noindex", item

        page_title_lower = parser.title.lower()
        for kw in login_title_keywords:
            if kw in page_title_lower:
                return False, f"login_page_title({kw})", item

    cleaned_item = dict(item)
    cleaned_item["url"] = url
    return True, "ok", cleaned_item


async def filter_healthy_items(
    candidates: list[dict[str, Any]],
    hc_cfg: dict[str, Any],
    skip_check: bool = False,
) -> tuple[list[dict[str, Any]], list[tuple[str, str]]]:
    """批量并发执行候选文章 URL 体检，返回通过列表与剔除日志明细。"""
    if not candidates:
        return [], []
    if skip_check or not hc_cfg.get("enabled", True):
        return candidates, []

    timeout = float(hc_cfg.get("timeout_seconds", 12))
    max_concurrency = max(1, int(hc_cfg.get("max_concurrency", 8)))
    headers = {
        "User-Agent": hc_cfg.get("user_agent", "Mozilla/5.0 (compatible; GuanxiangDailyReading/1.0)"),
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.5",
    }

    semaphore = asyncio.Semaphore(max_concurrency)
    passed: list[dict[str, Any]] = []
    dropped: list[tuple[str, str]] = []

    async with httpx.AsyncClient(
        timeout=httpx.Timeout(timeout),
        follow_redirects=True,
        headers=headers,
    ) as client:
        tasks = [check_single_url(client, semaphore, item, hc_cfg) for item in candidates]
        results = await asyncio.gather(*tasks)

    for ok, reason, item in results:
        if ok:
            passed.append(item)
        else:
            dropped.append((str(item.get("url", "")), reason))
    return passed, dropped


def parse_inbox_file(path: Path) -> list[dict[str, Any]]:
    """解析单个 data/inbox/YYYY-MM-DD.json 文件，兼容数组或对象包装格式。"""
    raw = load_json(path, [])
    if isinstance(raw, dict):
        items = raw.get("items", [])
    elif isinstance(raw, list):
        items = raw
    else:
        items = []

    normalized: list[dict[str, Any]] = []
    seen: set[str] = set()
    for entry in items:
        if not isinstance(entry, dict):
            continue
        url = str(entry.get("url", "")).strip()
        title = str(entry.get("title", "")).strip()
        if not url or not title:
            continue
        norm = normalize_url(url)
        if norm in seen:
            continue
        seen.add(norm)
        normalized.append(
            {
                "url": url,
                "normalized_url": norm,
                "title": title,
                "summary": str(entry.get("summary", "")).strip(),
                "topic": str(entry.get("topic", "易学文化")).strip() or "易学文化",
            }
        )
    return normalized


def select_authority_picks(
    authority_pool: list[dict[str, Any]],
    issue_date: str,
    count: int,
    exclude_norm_urls: set[str],
) -> list[dict[str, Any]]:
    """基于期号日期确定性轮换选取权威参考文献，确保每天编排均衡且可复现。"""
    available = [
        item for item in authority_pool
        if normalize_url(item["url"]) not in exclude_norm_urls
    ]
    if not available or count <= 0:
        return []

    day_seed = int(hashlib.sha256(issue_date.encode("utf-8")).hexdigest()[:8], 16)
    start = day_seed % len(available)
    selected: list[dict[str, Any]] = []
    for offset in range(min(count, len(available))):
        pick = available[(start + offset) % len(available)]
        selected.append(
            {
                "url": pick["url"],
                "normalized_url": normalize_url(pick["url"]),
                "title": pick["title"],
                "summary": pick["summary"],
                "topic": pick.get("topic", "典籍参考"),
                "source_type": "authority",
            }
        )
    return selected


def interleave_items(primary: list[dict[str, Any]], secondary: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """将主文章列表与权威参考列表自然穿插编排，形成疏朗有致的阅读节奏。"""
    if not secondary:
        return list(primary)
    if not primary:
        return list(secondary)

    merged: list[dict[str, Any]] = []
    step = max(2, len(primary) // (len(secondary) + 1) + 1)
    sec_idx = 0
    for idx, item in enumerate(primary, start=1):
        merged.append(item)
        if idx % step == 0 and sec_idx < len(secondary):
            merged.append(secondary[sec_idx])
            sec_idx += 1
    while sec_idx < len(secondary):
        merged.append(secondary[sec_idx])
        sec_idx += 1
    return merged


def build_editions_and_update_state(
    config: dict[str, Any],
    state: dict[str, Any],
    skip_health_check: bool = False,
    recheck_all: bool = False,
) -> dict[str, Any]:
    """核心构建流水线：体检、权威混编、7 天归档重温与幂等状态更新。"""
    site_cfg = config["site"]
    digest_cfg = config["digest"]
    revisit_cfg = config["revisit"]
    hc_cfg = config["health_check"]
    authority_pool = config.get("authority_pool", [])
    language = site_cfg.get("language", "zh-CN")

    url_ledger: dict[str, dict[str, Any]] = state.setdefault("url_ledger", {})
    existing_issues: dict[str, dict[str, Any]] = state.setdefault("issues", {})
    verified_cache: dict[str, str] = state.setdefault("verified_cache", {})

    inbox_files = sorted(
        [p for p in INBOX_DIR.glob("*.json") if DATE_RE.match(p.stem)],
        key=lambda p: p.stem,
    )
    if not inbox_files:
        print("[WARN] data/inbox/ 目录下暂无 YYYY-MM-DD.json 文件。")
        return state

    min_items = int(digest_cfg.get("min_items", 10))
    max_items = int(digest_cfg.get("max_items", 16))
    inbox_min = int(digest_cfg.get("inbox_min", 9))
    inbox_max = int(digest_cfg.get("inbox_max", 12))
    auth_min = int(digest_cfg.get("authority_min", 3))
    auth_max = int(digest_cfg.get("authority_max", 4))

    revisit_enabled = bool(revisit_cfg.get("enabled", True))
    revisit_after_days = int(revisit_cfg.get("after_days", 7))
    revisit_max_items = int(revisit_cfg.get("max_items", 3))
    revisit_max_per_url = int(revisit_cfg.get("max_revisits_per_url", 2))

    for record in url_ledger.values():
        record.setdefault("featured_dates", [])
        record.setdefault("revisit_dates", [])

    total_passed = 0
    total_dropped = 0

    for inbox_path in inbox_files:
        issue_date = inbox_path.stem
        raw_candidates = parse_inbox_file(inbox_path)
        print(f"\n[ISSUE {issue_date}] 读取候选文章 {len(raw_candidates)} 篇 ({inbox_path.name})")

        to_check: list[dict[str, Any]] = []
        cached_ok: list[dict[str, Any]] = []
        for item in raw_candidates:
            norm = item["normalized_url"]
            if not recheck_all and verified_cache.get(norm) == "ok":
                cached_ok.append(item)
            else:
                to_check.append(item)

        if to_check:
            checked_ok, dropped = asyncio.run(
                filter_healthy_items(to_check, hc_cfg, skip_check=skip_health_check)
            )
            for item in checked_ok:
                verified_cache[item["normalized_url"]] = "ok"
                print(f"  [PASS] {item['url']}")
            for bad_url, reason in dropped:
                verified_cache[normalize_url(bad_url)] = f"dropped:{reason}"
                print(f"  [DROP] {bad_url} | reason={reason}")
            total_passed += len(checked_ok)
            total_dropped += len(dropped)
        else:
            checked_ok = []
            print(f"  [CACHE] 全部 {len(cached_ok)} 篇候选文章已通过历史可用性校验，直接复用。")

        ok_norm_set = {i["normalized_url"] for i in cached_ok} | {i["normalized_url"] for i in checked_ok}
        healthy_inbox = [i for i in raw_candidates if i["normalized_url"] in ok_norm_set]

        selected_inbox = healthy_inbox[:inbox_max]
        for item in selected_inbox:
            item["source_type"] = "inbox"

        if len(selected_inbox) >= inbox_min:
            auth_target = auth_max if len(selected_inbox) <= inbox_min + 1 else auth_min
            auth_target = min(auth_target, max_items - len(selected_inbox))
        else:
            auth_target = max(auth_min, min_items - len(selected_inbox))
            auth_target = min(auth_target, max_items - len(selected_inbox))

        exclude_norms = {i["normalized_url"] for i in selected_inbox}
        selected_auth = select_authority_picks(authority_pool, issue_date, auth_target, exclude_norms)
        combined = interleave_items(selected_inbox, selected_auth)

        rendered_items: list[dict[str, Any]] = []
        for idx, item in enumerate(combined, start=1):
            note = craft_editors_note(
                raw_summary=item.get("summary", ""),
                title=item["title"],
                topic=item.get("topic", "易学文化"),
                url=item["url"],
                digest_cfg=digest_cfg,
                language=language,
            )
            rendered_items.append(
                {
                    "position": idx,
                    "url": item["url"],
                    "normalized_url": item["normalized_url"],
                    "title": item["title"],
                    "topic": item.get("topic", "易学文化"),
                    "source_domain": extract_domain(item["url"]),
                    "source_type": item["source_type"],
                    "editors_note": note,
                    "word_count": count_text_units(note, language),
                }
            )

        for item in rendered_items:
            if item["source_type"] != "inbox":
                continue
            norm = item["normalized_url"]
            rec = url_ledger.get(norm)
            if not rec:
                rec = {
                    "url": item["url"],
                    "title": item["title"],
                    "topic": item["topic"],
                    "source_domain": item["source_domain"],
                    "editors_note": item["editors_note"],
                    "source_type": "inbox",
                    "first_seen": issue_date,
                    "featured_dates": [],
                    "revisit_dates": [],
                    "impressions": 0,
                    "revisit_count": 0,
                    "last_revisit": None,
                }
                url_ledger[norm] = rec
            else:
                if issue_date < rec["first_seen"]:
                    rec["first_seen"] = issue_date
                rec["title"] = item["title"]
                rec["editors_note"] = item["editors_note"]
                rec["topic"] = item["topic"]

            if issue_date not in rec["featured_dates"]:
                rec["featured_dates"].append(issue_date)
                rec["featured_dates"].sort()

        revisit_items: list[dict[str, Any]] = []
        if revisit_enabled:
            current_dt = dt.date.fromisoformat(issue_date)
            in_today_main = {item["normalized_url"] for item in rendered_items}
            eligible: list[tuple[int, str, str, dict[str, Any]]] = []

            for norm, rec in url_ledger.items():
                if rec.get("source_type") != "inbox":
                    continue
                if norm in in_today_main:
                    continue
                first_dt = dt.date.fromisoformat(rec["first_seen"])
                if (current_dt - first_dt).days < revisit_after_days:
                    continue
                prior_revisits = [d for d in rec.get("revisit_dates", []) if d < issue_date]
                if len(prior_revisits) >= revisit_max_per_url:
                    continue
                eligible.append((len(prior_revisits), rec["first_seen"], norm, rec))

            eligible.sort(key=lambda x: (x[0], x[1], x[2]))
            for _, _, norm, rec in eligible[:revisit_max_items]:
                if issue_date not in rec["revisit_dates"]:
                    rec["revisit_dates"].append(issue_date)
                    rec["revisit_dates"].sort()
                revisit_items.append(
                    {
                        "url": rec["url"],
                        "normalized_url": norm,
                        "title": rec["title"],
                        "topic": rec.get("topic", "往期精选"),
                        "source_domain": rec.get("source_domain") or extract_domain(rec["url"]),
                        "editors_note": rec["editors_note"],
                        "first_seen": rec["first_seen"],
                    }
                )

        topics_unique: list[str] = []
        for it in rendered_items:
            if it["topic"] not in topics_unique:
                topics_unique.append(it["topic"])
        sep = "、" if language.lower().startswith("zh") else ", "
        topics_summary = sep.join(topics_unique[:4]) if topics_unique else "易学与传统历法"
        intro = digest_cfg["editorial_intro_template"].format(
            date=issue_date,
            site_name=site_cfg["name"],
            total_count=len(rendered_items),
            topics_summary=topics_summary,
        )

        total_units = count_text_units(intro, language) + sum(
            count_text_units(f"{i['title']} {i['editors_note']}", language) for i in rendered_items
        ) + sum(
            count_text_units(f"{i['title']} {i['editors_note']}", language) for i in revisit_items
        )

        now_iso = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
        prev_issue = existing_issues.get(issue_date, {})
        fingerprint_payload = json.dumps(
            {"items": rendered_items, "revisit_items": revisit_items},
            ensure_ascii=False,
            sort_keys=True,
        )
        content_hash = hashlib.sha256(fingerprint_payload.encode("utf-8")).hexdigest()[:16]
        updated_at = prev_issue.get("updated_at", now_iso) if prev_issue.get("content_hash") == content_hash else now_iso

        existing_issues[issue_date] = {
            "date": issue_date,
            "lead_title": f"{site_cfg['name']} · {issue_date}",
            "intro": intro,
            "topics": topics_unique[:5],
            "items": rendered_items,
            "revisit_items": revisit_items,
            "total_words": total_units,
            "content_hash": content_hash,
            "updated_at": updated_at,
        }
        print(
            f"  [BUILT] 主精选 {len(rendered_items)} 条"
            f"（投稿 {sum(1 for x in rendered_items if x['source_type'] == 'inbox')} + "
            f"权威参考 {sum(1 for x in rendered_items if x['source_type'] == 'authority')}），"
            f"往期重温 {len(revisit_items)} 条，约 {total_units} 字。"
        )

    for rec in url_ledger.values():
        revisit_dates = sorted(set(rec.get("revisit_dates", [])))
        featured_dates = sorted(set(rec.get("featured_dates", [])))
        rec["featured_dates"] = featured_dates
        rec["revisit_dates"] = revisit_dates
        rec["revisit_count"] = len(revisit_dates)
        rec["impressions"] = len(featured_dates) + len(revisit_dates)
        rec["last_revisit"] = revisit_dates[-1] if revisit_dates else None

    state["last_build_utc"] = dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    print(f"\n[SUMMARY] 本次实时体检通过 {total_passed} 篇，剔除 {total_dropped} 篇；累计已发布期数：{len(existing_issues)}。")
    return state


def render_stylesheet() -> str:
    """东方宣纸书卷风样式表（素宣纸底 + 黛墨正文 + 朱砂印红点缀，视觉风格独立）。"""
    return """/* 观象日读 — 东方宣纸书卷风样式表 */
:root {
  --paper: #f6f2ea;
  --card: #fffdf9;
  --paper-deep: #ece5d8;
  --ink: #24211d;
  --ink-soft: #5c564d;
  --cinnabar: #9e3228;
  --cinnabar-bg: #f6e7e4;
  --jade: #3c5a52;
  --line: #ddd4c4;
  --max-w: 880px;
  --serif: "Noto Serif SC", "Source Han Serif SC", "Songti SC", "STSong", "SimSun", Georgia, serif;
  --sans: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", -apple-system, BlinkMacSystemFont, sans-serif;
}

* { box-sizing: border-box; }

html, body {
  margin: 0;
  padding: 0;
  background: var(--paper);
  color: var(--ink);
  font-family: var(--sans);
  line-height: 1.85;
  -webkit-font-smoothing: antialiased;
}

a {
  color: var(--ink);
  text-decoration: none;
  border-bottom: 1px solid rgba(158, 50, 40, 0.35);
  transition: color 0.15s ease, border-color 0.15s ease;
}

a:hover {
  color: var(--cinnabar);
  border-bottom-color: var(--cinnabar);
}

.wrap {
  width: 100%;
  max-width: var(--max-w);
  margin: 0 auto;
  padding: 0 24px;
}

.masthead {
  border-top: 4px solid var(--cinnabar);
  border-bottom: 1px solid var(--line);
  background: rgba(246, 242, 234, 0.96);
}

.masthead-inner {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  justify-content: space-between;
  gap: 16px;
  padding: 22px 0;
}

.seal-brand {
  display: inline-flex;
  align-items: center;
  gap: 12px;
  border: none;
}

.seal-mark {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 36px;
  height: 36px;
  border: 2px solid var(--cinnabar);
  border-radius: 6px;
  color: var(--cinnabar);
  font-family: var(--serif);
  font-weight: 700;
  font-size: 1.05rem;
  background: var(--card);
}

.brand-name {
  font-family: var(--serif);
  font-size: 1.42rem;
  font-weight: 700;
  letter-spacing: 0.08em;
  display: block;
}

.brand-tagline {
  font-size: 0.8rem;
  color: var(--ink-soft);
  display: block;
}

.nav-links {
  display: flex;
  flex-wrap: wrap;
  gap: 20px;
  font-size: 0.94rem;
}

.nav-links a {
  border-bottom: 2px solid transparent;
  padding-bottom: 3px;
  color: var(--ink-soft);
}

.nav-links a:hover,
.nav-links a.active {
  color: var(--cinnabar);
  border-bottom-color: var(--cinnabar);
}

.intro-panel {
  padding: 40px 0 28px;
  border-bottom: 1px dashed var(--line);
}

.kicker {
  display: inline-block;
  font-size: 0.8rem;
  letter-spacing: 0.14em;
  color: var(--cinnabar);
  margin-bottom: 8px;
  font-weight: 600;
}

h1, h2, h3 {
  font-family: var(--serif);
  margin-top: 0;
  line-height: 1.4;
  color: var(--ink);
}

h1 {
  font-size: clamp(1.75rem, 3.2vw, 2.35rem);
  margin-bottom: 12px;
  letter-spacing: 0.03em;
}

.lead-copy {
  margin: 0;
  color: var(--ink-soft);
  font-size: 1rem;
}

.latest-scroll {
  margin-top: 24px;
  background: var(--card);
  border: 1px solid var(--line);
  border-right: 4px solid var(--cinnabar);
  border-radius: 8px;
  padding: 24px 26px;
}

.meta-line {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
  font-size: 0.84rem;
  color: var(--ink-soft);
  margin-bottom: 8px;
}

.tag {
  display: inline-block;
  font-size: 0.76rem;
  padding: 2px 9px;
  border-radius: 4px;
  background: var(--cinnabar-bg);
  color: var(--cinnabar);
  font-weight: 600;
}

.tag-ref {
  background: #e5edea;
  color: var(--jade);
}

.cta-btn {
  display: inline-block;
  margin-top: 14px;
  padding: 8px 18px;
  background: var(--cinnabar);
  color: #fffdf9;
  border: none;
  border-radius: 6px;
  font-size: 0.9rem;
}

.cta-btn:hover {
  background: #7c241c;
  color: #fffdf9;
  border: none;
}

.block {
  padding: 32px 0;
}

.block-heading {
  font-size: 1.32rem;
  margin-bottom: 18px;
  padding-left: 12px;
  border-left: 3px solid var(--cinnabar);
}

.issue-list {
  display: grid;
  grid-template-columns: repeat(auto-fill, minmax(260px, 1fr));
  gap: 16px;
}

.issue-tile {
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 18px 20px;
  display: flex;
  flex-direction: column;
  justify-content: space-between;
}

.issue-tile h3 {
  font-size: 1.08rem;
  margin-bottom: 8px;
}

.issue-tile p {
  font-size: 0.9rem;
  color: var(--ink-soft);
  margin: 0 0 12px;
}

.entries {
  list-style: none;
  padding: 0;
  margin: 0;
  display: flex;
  flex-direction: column;
  gap: 18px;
}

.entry-card {
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 22px 24px;
}

.entry-num {
  font-family: var(--serif);
  font-weight: 700;
  color: var(--cinnabar);
}

.entry-card h2 {
  font-size: 1.24rem;
  margin: 4px 0 10px;
}

.entry-card h2 a {
  border-bottom: none;
}

.note-body {
  margin: 0 0 12px;
  color: #34302b;
  font-size: 0.97rem;
  text-align: justify;
}

.note-label {
  color: var(--cinnabar);
  font-weight: 600;
  margin-right: 6px;
}

.read-link {
  font-size: 0.88rem;
  color: var(--jade);
  font-weight: 600;
  border-bottom: 1px solid rgba(60, 90, 82, 0.35);
}

.revisit-panel {
  margin-top: 38px;
  background: var(--paper-deep);
  border: 1px solid var(--line);
  border-radius: 8px;
  padding: 24px 26px;
}

.revisit-card {
  background: var(--card);
  border: 1px solid var(--line);
  border-radius: 6px;
  padding: 16px 18px;
  margin-top: 12px;
}

.pager {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 12px;
  margin-top: 32px;
  padding-top: 20px;
  border-top: 1px dashed var(--line);
  font-size: 0.92rem;
}

.archive-ul {
  list-style: none;
  padding: 0;
  margin: 0;
  border-top: 1px solid var(--line);
}

.archive-ul li {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 8px;
  padding: 12px 2px;
  border-bottom: 1px solid var(--line);
}

.foot {
  margin-top: 48px;
  border-top: 1px solid var(--line);
  padding: 24px 0 38px;
  color: var(--ink-soft);
  font-size: 0.85rem;
}

.foot-inner {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 12px;
}

@media (max-width: 640px) {
  .entry-card, .latest-scroll, .revisit-panel { padding: 18px; }
}
"""


def render_page_shell(
    config: dict[str, Any],
    *,
    title: str,
    description: str,
    canonical_path: str,
    active_nav: str,
    body_html: str,
    og_type: str = "website",
    json_ld: dict[str, Any] | None = None,
) -> str:
    """生成带 Canonical、OG 与可选 JSON-LD 的 HTML5 页面骨架。"""
    site = config["site"]
    labels = config["ui_labels"]
    domain = site["domain"].rstrip("/")
    canonical_url = f"{domain}{canonical_path}"
    lang = html.escape(site.get("language", "zh-CN"))
    site_name = html.escape(site["name"])
    tagline = html.escape(site["tagline"])
    seal_char = html.escape(site["name"][0] if site["name"] else "观")

    ld_block = ""
    if json_ld:
        ld_json = json.dumps(json_ld, ensure_ascii=False, indent=2)
        ld_block = f'\n  <script type="application/ld+json">\n{ld_json}\n  </script>'

    def nav_cls(key: str) -> str:
        return ' class="active"' if active_nav == key else ""

    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{html.escape(title)}</title>
  <meta name="description" content="{html.escape(description)}">
  <link rel="canonical" href="{html.escape(canonical_url)}">
  <link rel="alternate" type="application/rss+xml" title="{site_name} RSS" href="{html.escape(domain)}/rss.xml">
  <meta property="og:type" content="{html.escape(og_type)}">
  <meta property="og:site_name" content="{site_name}">
  <meta property="og:title" content="{html.escape(title)}">
  <meta property="og:description" content="{html.escape(description)}">
  <meta property="og:url" content="{html.escape(canonical_url)}">
  <meta property="og:locale" content="{html.escape(site.get('locale', 'zh_CN'))}">
  <meta name="twitter:card" content="summary">
  <meta name="twitter:title" content="{html.escape(title)}">
  <meta name="twitter:description" content="{html.escape(description)}">
  <link rel="stylesheet" href="/assets/style.css">{ld_block}
</head>
<body>
  <header class="masthead">
    <div class="wrap masthead-inner">
      <a class="seal-brand" href="/">
        <span class="seal-mark">{seal_char}</span>
        <span>
          <span class="brand-name">{site_name}</span>
          <span class="brand-tagline">{tagline}</span>
        </span>
      </a>
      <nav class="nav-links" aria-label="主导航">
        <a href="/"{nav_cls("home")}>{html.escape(labels["nav_home"])}</a>
        <a href="/archive/"{nav_cls("archive")}>{html.escape(labels["nav_archive"])}</a>
        <a href="/about/"{nav_cls("about")}>{html.escape(labels["nav_about"])}</a>
        <a href="/rss.xml">{html.escape(labels["nav_rss"])}</a>
      </nav>
    </div>
  </header>

  <main class="wrap">
{body_html}
  </main>

  <footer class="foot">
    <div class="wrap foot-inner">
      <div>&copy; {dt.date.today().year} {site_name} &middot; {html.escape(site.get("contact_note", ""))}</div>
      <div><a href="/archive/">{html.escape(labels["nav_archive"])}</a> &middot; <a href="/about/">{html.escape(labels["nav_about"])}</a> &middot; <a href="/rss.xml">RSS</a> &middot; <a href="/sitemap.xml">Sitemap</a></div>
    </div>
  </footer>
</body>
</html>
"""


def render_static_site(config: dict[str, Any], state: dict[str, Any]) -> None:
    """渲染全套静态站点 dist/、Sitemap、RSS 2.0（含 WebSub Hub）与 robots.txt。"""
    site = config["site"]
    labels = config["ui_labels"]
    digest_cfg = config["digest"]
    domain = site["domain"].rstrip("/")
    issues_map: dict[str, dict[str, Any]] = state.get("issues", {})
    sorted_dates = sorted(issues_map.keys(), reverse=True)

    DIST_DIR.mkdir(parents=True, exist_ok=True)
    (DIST_DIR / "assets").mkdir(parents=True, exist_ok=True)
    (DIST_DIR / "assets" / "style.css").write_text(render_stylesheet(), encoding="utf-8")

    # 1. 每日精选页 dist/digest/YYYY-MM-DD/index.html
    for idx, date_str in enumerate(sorted_dates):
        issue = issues_map[date_str]
        newer_date = sorted_dates[idx - 1] if idx > 0 else None
        older_date = sorted_dates[idx + 1] if idx + 1 < len(sorted_dates) else None

        cards_html: list[str] = []
        ld_elements: list[dict[str, Any]] = []

        for item in issue["items"]:
            is_auth = item.get("source_type") == "authority"
            badge_text = labels["reference_badge"] if is_auth else labels["curated_badge"]
            badge_cls = "tag tag-ref" if is_auth else "tag"
            cards_html.append(
                f"""      <li class="entry-card">
        <div class="meta-line">
          <span class="entry-num">第 {item['position']:02d} 篇</span>
          <span class="{badge_cls}">{html.escape(badge_text)}</span>
          <span>{html.escape(item['topic'])}</span>
          <span>&middot;</span>
          <span>{html.escape(item['source_domain'])}</span>
        </div>
        <h2><a href="{html.escape(item['url'])}" target="_blank" rel="noopener">{html.escape(item['title'])}</a></h2>
        <p class="note-body"><span class="note-label">【{html.escape(labels['editors_note_label'])}】</span>{html.escape(item['editors_note'])}</p>
        <a class="read-link" href="{html.escape(item['url'])}" target="_blank" rel="noopener">{html.escape(labels['read_source_cta'])} &rarr;</a>
      </li>"""
            )
            ld_elements.append(
                {
                    "@type": "ListItem",
                    "position": item["position"],
                    "name": item["title"],
                    "url": item["url"],
                    "description": item["editors_note"],
                }
            )

        revisit_section = ""
        revisit_items = issue.get("revisit_items", [])
        if revisit_items:
            revisit_cards: list[str] = []
            for r_idx, r_item in enumerate(revisit_items, start=len(ld_elements) + 1):
                revisit_cards.append(
                    f"""      <article class="revisit-card">
        <div class="meta-line">
          <span class="tag tag-ref">{html.escape(r_item['topic'])}</span>
          <span>{html.escape(labels['first_featured_label'])}：{html.escape(r_item['first_seen'])}</span>
          <span>&middot;</span>
          <span>{html.escape(r_item['source_domain'])}</span>
        </div>
        <h3><a href="{html.escape(r_item['url'])}" target="_blank" rel="noopener">{html.escape(r_item['title'])}</a></h3>
        <p class="note-body"><span class="note-label">【{html.escape(labels['editors_note_label'])}】</span>{html.escape(r_item['editors_note'])}</p>
        <a class="read-link" href="{html.escape(r_item['url'])}" target="_blank" rel="noopener">{html.escape(labels['read_source_cta'])} &rarr;</a>
      </article>"""
                )
                ld_elements.append(
                    {
                        "@type": "ListItem",
                        "position": r_idx,
                        "name": r_item["title"],
                        "url": r_item["url"],
                        "description": r_item["editors_note"],
                    }
                )
            revisit_section = f"""
    <section class="revisit-panel" aria-labelledby="revisit-title">
      <h2 id="revisit-title">{html.escape(labels['revisit_heading'])}</h2>
      <p class="lead-copy">{html.escape(labels['revisit_subtitle'])}</p>
{chr(10).join(revisit_cards)}
    </section>"""

        prev_link = (
            f'<a href="/digest/{older_date}/">&larr; {html.escape(labels["prev_edition"])}：{older_date}</a>'
            if older_date
            else "<span></span>"
        )
        next_link = (
            f'<a href="/digest/{newer_date}/">{html.escape(labels["next_edition"])}：{newer_date} &rarr;</a>'
            if newer_date
            else "<span></span>"
        )

        body_html = f"""    <section class="intro-panel">
      <span class="kicker">{html.escape(labels['hero_eyebrow'])} &middot; {date_str}</span>
      <h1>{html.escape(issue['lead_title'])}</h1>
      <p class="lead-copy">{html.escape(issue['intro'])}</p>
    </section>

    <section class="block">
      <ol class="entries">
{chr(10).join(cards_html)}
      </ol>{revisit_section}
      <nav class="pager" aria-label="期次翻页">
        {prev_link}
        {next_link}
      </nav>
    </section>"""

        page_url = f"{domain}/digest/{date_str}/"
        json_ld = {
            "@context": "https://schema.org",
            "@type": "CollectionPage",
            "name": issue["lead_title"],
            "description": issue["intro"],
            "url": page_url,
            "datePublished": f"{date_str}T00:00:00Z",
            "dateModified": issue["updated_at"],
            "inLanguage": site.get("language", "zh-CN"),
            "isPartOf": {"@type": "WebSite", "name": site["name"], "url": f"{domain}/"},
            "mainEntity": {
                "@type": "ItemList",
                "name": f"{date_str} 精选书单",
                "numberOfItems": len(ld_elements),
                "itemListOrder": "https://schema.org/ItemListOrderAscending",
                "itemListElement": ld_elements,
            },
        }

        digest_dir = DIST_DIR / "digest" / date_str
        digest_dir.mkdir(parents=True, exist_ok=True)
        (digest_dir / "index.html").write_text(
            render_page_shell(
                config,
                title=f"{issue['lead_title']} | {site['name']}",
                description=issue["intro"],
                canonical_path=f"/digest/{date_str}/",
                active_nav="home",
                body_html=body_html,
                og_type="article",
                json_ld=json_ld,
            ),
            encoding="utf-8",
        )

    # 2. 首页 dist/index.html（展示最近 30 期入口）
    homepage_limit = int(digest_cfg.get("homepage_limit", 30))
    recent_dates = sorted_dates[:homepage_limit]
    featured_block = ""
    if recent_dates:
        latest = issues_map[recent_dates[0]]
        preview_li = "".join(
            f'<li><a href="/digest/{latest["date"]}/">{html.escape(it["title"])}</a> <span style="color:var(--ink-soft);font-size:0.84rem;">（{html.escape(it["topic"])}）</span></li>'
            for it in latest["items"][:4]
        )
        featured_block = f"""      <div class="latest-scroll">
        <div class="meta-line">
          <span class="tag">{html.escape(labels['latest_edition_badge'])}</span>
          <span>{latest['date']}</span>
          <span>&middot;</span>
          <span>共 {len(latest['items'])} {html.escape(labels['items_count_suffix'])}</span>
        </div>
        <h2><a href="/digest/{latest['date']}/">{html.escape(latest['lead_title'])}</a></h2>
        <p class="lead-copy">{html.escape(latest['intro'])}</p>
        <ul style="margin:14px 0 4px;padding-left:20px;font-size:0.94rem;">{preview_li}</ul>
        <a class="cta-btn" href="/digest/{latest['date']}/">{html.escape(labels['read_edition_cta'])} &rarr;</a>
      </div>"""

    grid_cards: list[str] = []
    for d in recent_dates:
        iss = issues_map[d]
        topics_text = " · ".join(iss.get("topics", [])[:3])
        grid_cards.append(
            f"""        <article class="issue-tile">
          <div>
            <div class="meta-line">
              <span>{d}</span>
              <span>&middot;</span>
              <span>{len(iss['items'])} {html.escape(labels['items_count_suffix'])}</span>
            </div>
            <h3><a href="/digest/{d}/">{html.escape(iss['lead_title'])}</a></h3>
            <p>{html.escape(iss['intro'][:90])}{"……" if len(iss['intro']) > 90 else ""}</p>
          </div>
          <div style="font-size:0.82rem;color:var(--cinnabar);font-weight:600;">{html.escape(topics_text)}</div>
        </article>"""
        )

    home_body = f"""    <section class="intro-panel">
      <span class="kicker">{html.escape(labels['hero_eyebrow'])}</span>
      <h1>{html.escape(site['name'])}</h1>
      <p class="lead-copy">{html.escape(site['description'])}</p>
{featured_block}
    </section>

    <section class="block">
      <h2 class="block-heading">{html.escape(labels['recent_editions_heading'])}</h2>
      <div class="issue-list">
{chr(10).join(grid_cards)}
      </div>
    </section>"""

    home_ld = {
        "@context": "https://schema.org",
        "@type": "WebSite",
        "name": site["name"],
        "url": f"{domain}/",
        "description": site["description"],
        "inLanguage": site.get("language", "zh-CN"),
    }
    (DIST_DIR / "index.html").write_text(
        render_page_shell(
            config,
            title=f"{site['name']} — {site['tagline']}",
            description=site["description"],
            canonical_path="/",
            active_nav="home",
            body_html=home_body,
            json_ld=home_ld,
        ),
        encoding="utf-8",
    )

    # 3. 归档页 dist/archive/index.html
    grouped: dict[str, list[dict[str, Any]]] = {}
    for d in sorted_dates:
        grouped.setdefault(d[:7], []).append(issues_map[d])

    month_blocks: list[str] = []
    for ym, month_issues in grouped.items():
        li_rows = "\n".join(
            f'        <li><a href="/digest/{iss["date"]}/"><strong>{iss["date"]}</strong> &mdash; {html.escape(iss["lead_title"])}</a><span style="color:var(--ink-soft);font-size:0.88rem;">{len(iss["items"])} {html.escape(labels["items_count_suffix"])}</span></li>'
            for iss in month_issues
        )
        month_blocks.append(
            f"""      <div style="margin-bottom:26px;">
        <h2 class="block-heading">{ym}</h2>
        <ul class="archive-ul">
{li_rows}
        </ul>
      </div>"""
        )

    archive_body = f"""    <section class="intro-panel">
      <span class="kicker">{html.escape(labels['nav_archive'])}</span>
      <h1>{html.escape(labels['archive_heading'])}</h1>
      <p class="lead-copy">{html.escape(labels['archive_subtitle'])}</p>
    </section>
    <section class="block">
{chr(10).join(month_blocks)}
    </section>"""

    (DIST_DIR / "archive").mkdir(parents=True, exist_ok=True)
    (DIST_DIR / "archive" / "index.html").write_text(
        render_page_shell(
            config,
            title=f"{labels['archive_heading']} | {site['name']}",
            description=labels["archive_subtitle"],
            canonical_path="/archive/",
            active_nav="archive",
            body_html=archive_body,
        ),
        encoding="utf-8",
    )

    # 4. 关于页 dist/about/index.html
    about_paras = "\n".join(f"      <p>{html.escape(p)}</p>" for p in site.get("about_paragraphs", []))
    about_body = f"""    <section class="intro-panel">
      <span class="kicker">{html.escape(labels['nav_about'])}</span>
      <h1>{html.escape(labels['about_heading'])}</h1>
      <p class="lead-copy">{html.escape(site['tagline'])}</p>
    </section>
    <section class="block" style="max-width:68ch;">
{about_paras}
      <p><a href="/rss.xml">{html.escape(labels['nav_rss'])}</a> &middot; <a href="/archive/">{html.escape(labels['nav_archive'])}</a></p>
    </section>"""

    (DIST_DIR / "about").mkdir(parents=True, exist_ok=True)
    (DIST_DIR / "about" / "index.html").write_text(
        render_page_shell(
            config,
            title=f"{labels['about_heading']} | {site['name']}",
            description=site["description"],
            canonical_path="/about/",
            active_nav="about",
            body_html=about_body,
        ),
        encoding="utf-8",
    )

    # 5. dist/sitemap.xml
    latest_mod = (
        issues_map[sorted_dates[0]]["updated_at"]
        if sorted_dates
        else dt.datetime.now(dt.timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    )
    sitemap_entries = [
        (f"{domain}/", latest_mod, "daily", "1.0"),
        (f"{domain}/archive/", latest_mod, "daily", "0.8"),
        (f"{domain}/about/", latest_mod, "monthly", "0.5"),
    ]
    for d in sorted_dates:
        sitemap_entries.append((f"{domain}/digest/{d}/", issues_map[d]["updated_at"], "weekly", "0.9"))

    url_xml_rows = "\n".join(
        f"""  <url>
    <loc>{html.escape(loc)}</loc>
    <lastmod>{html.escape(lastmod)}</lastmod>
    <changefreq>{freq}</changefreq>
    <priority>{prio}</priority>
  </url>"""
        for loc, lastmod, freq, prio in sitemap_entries
    )
    (DIST_DIR / "sitemap.xml").write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{url_xml_rows}\n</urlset>\n',
        encoding="utf-8",
    )

    # 6. dist/rss.xml（标准 RSS 2.0 + WebSub Hub）
    hub_url = config.get("websub", {}).get("hub_url", "https://pubsubhubbub.appspot.com/")
    rss_limit = int(digest_cfg.get("rss_limit", 30))
    rss_items_xml: list[str] = []
    for d in sorted_dates[:rss_limit]:
        iss = issues_map[d]
        link = f"{domain}/digest/{d}/"
        pub_dt = dt.datetime.fromisoformat(iss["updated_at"].replace("Z", "+00:00"))
        pub_rfc822 = format_datetime(pub_dt)
        bullet_html = "".join(
            f'<li><a href="{html.escape(it["url"])}">{html.escape(it["title"])}</a> — {html.escape(it["editors_note"])}</li>'
            for it in iss["items"]
        )
        desc_html = f"<p>{html.escape(iss['intro'])}</p><ul>{bullet_html}</ul>"
        rss_items_xml.append(
            f"""    <item>
      <title>{html.escape(iss['lead_title'])}</title>
      <link>{html.escape(link)}</link>
      <guid isPermaLink="true">{html.escape(link)}</guid>
      <pubDate>{pub_rfc822}</pubDate>
      <description><![CDATA[{desc_html}]]></description>
    </item>"""
        )

    last_build_rfc822 = format_datetime(dt.datetime.now(dt.timezone.utc))
    rss_xml = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{html.escape(site['name'])}</title>
    <link>{html.escape(domain)}/</link>
    <description>{html.escape(site['description'])}</description>
    <language>{html.escape(site.get('language', 'zh-CN'))}</language>
    <lastBuildDate>{last_build_rfc822}</lastBuildDate>
    <atom:link rel="self" href="{html.escape(domain)}/rss.xml" type="application/rss+xml"/>
    <atom:link rel="hub" href="{html.escape(hub_url)}"/>
{chr(10).join(rss_items_xml)}
  </channel>
</rss>
"""
    (DIST_DIR / "rss.xml").write_text(rss_xml, encoding="utf-8")

    # 7. dist/robots.txt
    (DIST_DIR / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\n\nSitemap: {domain}/sitemap.xml\n",
        encoding="utf-8",
    )


def render_readme(config: dict[str, Any], state: dict[str, Any]) -> None:
    """将最近 30 期精选好文按日期倒序优雅渲染到仓库根目录 README.md。"""
    site = config["site"]
    labels = config["ui_labels"]
    digest_cfg = config["digest"]
    domain = site["domain"].rstrip("/")
    readme_limit = int(digest_cfg.get("readme_limit", 30))
    issues_map: dict[str, dict[str, Any]] = state.get("issues", {})
    sorted_dates = sorted(issues_map.keys(), reverse=True)[:readme_limit]

    lines: list[str] = [
        f"# {site['name']}",
        "",
        f"> {site['tagline']}",
        "",
        site["description"],
        "",
        f"- **{labels.get('readme_web_label', 'Web Edition')}：** [{domain}]({domain}/)",
        f"- **{labels.get('readme_rss_label', 'RSS Feed')}：** [{domain}/rss.xml]({domain}/rss.xml)",
        f"- **{labels.get('readme_archive_label', 'Archive')}：** [{domain}/archive/]({domain}/archive/)",
        "",
        "---",
        "",
        f"## {labels.get('readme_recent_heading', 'Recent Editions').format(limit=readme_limit)}",
        "",
    ]

    for d in sorted_dates:
        iss = issues_map[d]
        edition_url = f"{domain}/digest/{d}/"
        lines.append(f"### [{d} — {iss['lead_title']}]({edition_url})")
        lines.append("")
        lines.append(iss["intro"])
        lines.append("")
        for item in iss["items"]:
            lines.append(
                f"- **[{item['title']}]({item['url']})**（`{item['topic']}` · {item['source_domain']}）  "
            )
            lines.append(f"  {item['editors_note']}")
        revisit_items = iss.get("revisit_items", [])
        if revisit_items:
            lines.append("")
            lines.append(f"**{labels['revisit_heading']}：**")
            for r_item in revisit_items:
                lines.append(
                    f"- [{r_item['title']}]({r_item['url']}) *（{labels['first_featured_label']}：{r_item['first_seen']} · {r_item['source_domain']}）*"
                )
        lines.append("")

    lines.extend(
        [
            "---",
            "",
            f"## {labels.get('readme_about_heading', 'About')}",
            "",
            labels.get("readme_about_body", site["description"]),
            "",
        ]
    )

    README_PATH.write_text("\n".join(lines), encoding="utf-8")


def notify_websub(config: dict[str, Any]) -> bool:
    """向 WebSub Hub 发送订阅源更新广播。"""
    websub_cfg = config.get("websub", {})
    hub_url = str(websub_cfg.get("hub_url", "")).strip()
    feed_urls: list[str] = websub_cfg.get("feed_urls", [])
    if not hub_url or not feed_urls:
        print("[WEBSUB] 未配置 hub_url 或 feed_urls，跳过通知。")
        return True

    all_ok = True
    with httpx.Client(timeout=15) as client:
        for feed_url in feed_urls:
            try:
                resp = client.post(
                    hub_url,
                    data={"hub.mode": "publish", "hub.url": feed_url},
                    headers={"Content-Type": "application/x-www-form-urlencoded"},
                )
                ok = resp.status_code in {200, 202, 204}
                print(f"[WEBSUB] hub={hub_url} | url={feed_url} | status={resp.status_code} | ok={ok}")
                if not ok:
                    all_ok = False
            except httpx.HTTPError as exc:
                print(f"[WEBSUB] 通知异常: {exc}")
                all_ok = False
    return all_ok


def main() -> int:
    parser = argparse.ArgumentParser(description="Build static reading digest site and sync README.")
    parser.add_argument("--skip-health-check", action="store_true", help="跳过实时 HTTP 链接体检")
    parser.add_argument("--recheck-all", action="store_true", help="忽略历史体检缓存重新校验全部链接")
    parser.add_argument("--notify", action="store_true", help="构建完成后立即发送 WebSub 更新通知")
    parser.add_argument("--notify-only", action="store_true", help="仅发送 WebSub 更新通知")
    args = parser.parse_args()

    config = load_json(CONFIG_PATH, None)
    if not config:
        print(f"[ERROR] 找不到配置文件: {CONFIG_PATH}", file=sys.stderr)
        return 1

    if args.notify_only:
        return 0 if notify_websub(config) else 1

    state = load_json(STATE_PATH, {"url_ledger": {}, "issues": {}, "verified_cache": {}})
    state = build_editions_and_update_state(
        config,
        state,
        skip_health_check=args.skip_health_check,
        recheck_all=args.recheck_all,
    )
    save_json(STATE_PATH, state)
    render_static_site(config, state)
    render_readme(config, state)
    print(f"[DONE] 静态站点已生成至 {DIST_DIR}，README.md 与 state.json 已同步更新。")

    if args.notify:
        notify_websub(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
