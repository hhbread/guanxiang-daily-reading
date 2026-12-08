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
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

from render_journal import render_readme, render_static_site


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


def is_waf_tolerant_domain(host: str, waf_domains: list[str]) -> bool:
    """判断主机名是否属于配置中开启严格 WAF 防护的知名写作平台（支持子域名后缀匹配）。"""
    host_l = host.lower().strip(".")
    for dom in waf_domains:
        d = dom.lower().strip(".")
        if d and (host_l == d or host_l.endswith(f".{d}")):
            return True
    return False


async def check_single_url(
    client: httpx.AsyncClient,
    semaphore: asyncio.Semaphore,
    item: dict[str, Any],
    hc_cfg: dict[str, Any],
) -> tuple[bool, str, dict[str, Any]]:
    """
    前置 URL 可用性体检：
    1. 协议合法性校验；
    2. 正常要求 HTTP 200，遇到 429 或连接重置时自动退避重试一次；
    3. 对开启严格 WAF 的知名写作平台（waf_tolerant_domains），仅当遇到 403/429/连接重置时宽容放行，
       但对 404/410/5xx、跳转登录页及 noindex 仍严格拦截（不拦截 nofollow）。
    """
    url = str(item.get("url", "")).strip()
    parsed = urlparse(url)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return False, "invalid_url_scheme", item

    login_url_patterns = [p.lower() for p in hc_cfg.get("login_url_patterns", [])]
    login_title_keywords = [k.lower() for k in hc_cfg.get("login_title_keywords", [])]
    waf_domains: list[str] = hc_cfg.get("waf_tolerant_domains", [])
    is_waf_platform = is_waf_tolerant_domain(parsed.hostname or parsed.netloc, waf_domains)

    resp: httpx.Response | None = None
    last_err: str | None = None

    for attempt in range(2):
        async with semaphore:
            try:
                resp = await client.get(url)
                last_err = None
            except httpx.TimeoutException:
                resp = None
                last_err = "request_timeout"
            except httpx.HTTPError as exc:
                resp = None
                last_err = f"http_error:{type(exc).__name__}"

        # 遇到限流或协议重置时稍作退避再试一次，优先获取真实 200 做完整体检
        should_retry = (
            (resp is not None and resp.status_code == 429)
            or (last_err == "http_error:RemoteProtocolError")
        )
        if should_retry and attempt == 0:
            await asyncio.sleep(1.5)
            continue
        break

    if last_err is not None or resp is None:
        if is_waf_platform and last_err == "http_error:RemoteProtocolError":
            cleaned_item = dict(item)
            cleaned_item["url"] = url
            cleaned_item["_check_note"] = f"waf_tolerant:{last_err}"
            return True, cleaned_item["_check_note"], cleaned_item
        return False, last_err or "request_failed", item

    if resp.status_code != 200:
        reason = f"http_status_{resp.status_code}"
        if is_waf_platform and resp.status_code in {403, 429}:
            cleaned_item = dict(item)
            cleaned_item["url"] = url
            cleaned_item["_check_note"] = f"waf_tolerant:{reason}"
            return True, cleaned_item["_check_note"], cleaned_item
        return False, reason, item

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
                note = item.pop("_check_note", "")
                if note:
                    print(f"  [PASS-WAF] {item['url']} | {note}")
                else:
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
    render_static_site(config, state, DIST_DIR)
    render_readme(config, state, README_PATH)
    print(f"[DONE] 静态站点已生成至 {DIST_DIR}，README.md 与 state.json 已同步更新。")

    if args.notify:
        notify_websub(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
