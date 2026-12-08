"""
《观象日读》专属东方报刊双栏 & 线装书评渲染引擎。

与通用卡片模板完全区分：
- 路由体系：/issue/YYYY-MM-DD/、/catalog/、/colophon/、/feed.xml、/static/journal.css
- 首页布局：左主右辅报刊双栏（左侧编年书单流，右侧卷首小记、主题脉络、按月翻检）
- 详情布局：文首序言 + 本期篇目速览锚点目录 + 线装分隔线书评长文 + 底部双栏往期重温
- 结构化数据：首页 Periodical、书单页 WebPage + ItemList（内嵌 CreativeWork）
"""

from __future__ import annotations

import datetime as dt
import html
import json
import shutil
from collections import Counter
from email.utils import format_datetime
from pathlib import Path
from typing import Any


def get_routes(config: dict[str, Any]) -> dict[str, str]:
    """读取配置化路径表，提供安全默认值。"""
    routes = config.get("routes", {})
    return {
        "issue_prefix": str(routes.get("issue_prefix", "issue")).strip("/"),
        "catalog_path": str(routes.get("catalog_path", "/catalog/")),
        "colophon_path": str(routes.get("colophon_path", "/colophon/")),
        "feed_path": str(routes.get("feed_path", "/feed.xml")),
        "style_path": str(routes.get("style_path", "/static/journal.css")),
    }


def render_journal_stylesheet() -> str:
    """东方报刊双栏与线装书评样式表（宣纸底、黛墨字、朱砂细线与青绿印标）。"""
    return """/* 观象日读 — 报刊双栏 & 线装书评长文样式表 */
:root {
  --xuan: #f7f3eb;
  --xuan-panel: #fdfbf6;
  --xuan-shade: #eee7da;
  --ink: #221f1b;
  --ink-dim: #5e574e;
  --vermilion: #9b2f24;
  --pine: #2e564d;
  --rule: #d8cebd;
  --rule-strong: #3b352e;
  --serif: "Noto Serif SC", "Source Han Serif SC", "Songti SC", "STSong", "SimSun", Georgia, serif;
  --sans: "PingFang SC", "Hiragino Sans GB", "Microsoft YaHei", -apple-system, sans-serif;
}

* { box-sizing: border-box; }

html, body {
  margin: 0;
  padding: 0;
  background: var(--xuan);
  color: var(--ink);
  font-family: var(--sans);
  line-height: 1.88;
  -webkit-font-smoothing: antialiased;
}

a {
  color: var(--ink);
  text-decoration: none;
  border-bottom: 1px solid rgba(155, 47, 36, 0.32);
  transition: color 0.15s ease, border-color 0.15s ease;
}

a:hover {
  color: var(--vermilion);
  border-bottom-color: var(--vermilion);
}

.sheet {
  width: 100%;
  max-width: 1040px;
  margin: 0 auto;
  padding: 0 24px;
}

/* 顶部报眉刊头（与传统居中导航截然不同的双线报刊式） */
.paper-head {
  padding: 26px 0 16px;
  border-bottom: 3px double var(--rule-strong);
}

.paper-topline {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: baseline;
  gap: 12px;
  font-size: 0.82rem;
  color: var(--ink-dim);
  padding-bottom: 10px;
  border-bottom: 1px solid var(--rule);
  margin-bottom: 14px;
}

.paper-brand-row {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  align-items: flex-end;
  gap: 16px;
}

.journal-logo {
  border: none;
  display: inline-flex;
  align-items: center;
  gap: 12px;
}

.chop {
  display: inline-grid;
  place-items: center;
  width: 34px;
  height: 34px;
  background: var(--vermilion);
  color: #fdfbf6;
  font-family: var(--serif);
  font-weight: 700;
  font-size: 1.05rem;
  border-radius: 3px;
}

.journal-title {
  font-family: var(--serif);
  font-size: 1.7rem;
  font-weight: 700;
  letter-spacing: 0.14em;
  line-height: 1.2;
}

.journal-nav {
  display: flex;
  flex-wrap: wrap;
  gap: 22px;
  font-family: var(--serif);
  font-size: 0.96rem;
}

.journal-nav a {
  border-bottom: 2px solid transparent;
  padding-bottom: 4px;
  color: var(--ink-dim);
}

.journal-nav a:hover,
.journal-nav a.current {
  color: var(--vermilion);
  border-bottom-color: var(--vermilion);
}

/* 首页报刊双栏主体 */
.broadsheet {
  display: grid;
  grid-template-columns: minmax(0, 1fr) 280px;
  gap: 40px;
  padding: 34px 0 24px;
  align-items: start;
}

.chronicle-stream {
  border-left: 1px solid var(--rule);
  padding-left: 26px;
}

.chronicle-item {
  position: relative;
  padding: 0 0 32px;
  margin-bottom: 32px;
  border-bottom: 1px dashed var(--rule);
}

.chronicle-item:last-child {
  border-bottom: none;
  margin-bottom: 0;
  padding-bottom: 0;
}

.chronicle-item::before {
  content: "";
  position: absolute;
  left: -31px;
  top: 9px;
  width: 9px;
  height: 9px;
  border-radius: 50%;
  background: var(--vermilion);
  border: 2px solid var(--xuan);
}

.issue-date-stamp {
  font-family: var(--serif);
  font-size: 0.86rem;
  letter-spacing: 0.08em;
  color: var(--vermilion);
  font-weight: 700;
  margin-bottom: 6px;
}

.chronicle-item h2 {
  font-family: var(--serif);
  font-size: 1.46rem;
  margin: 0 0 10px;
  line-height: 1.38;
}

.chronicle-item h2 a {
  border-bottom: none;
}

.chronicle-summary {
  margin: 0 0 14px;
  color: var(--ink-dim);
  font-size: 0.96rem;
  text-align: justify;
}

.preview-picks {
  margin: 0 0 16px;
  padding: 12px 16px;
  background: var(--xuan-panel);
  border-left: 3px solid var(--pine);
  list-style: none;
  font-size: 0.92rem;
}

.preview-picks li {
  padding: 3px 0;
}

.read-more-inline {
  font-family: var(--serif);
  font-weight: 700;
  font-size: 0.92rem;
  color: var(--vermilion);
}

/* 右侧书斋边栏 */
.desk-aside {
  position: sticky;
  top: 24px;
  display: flex;
  flex-direction: column;
  gap: 24px;
}

.aside-box {
  background: var(--xuan-panel);
  border: 1px solid var(--rule);
  border-top: 2px solid var(--rule-strong);
  padding: 18px 20px;
}

.aside-box h3 {
  font-family: var(--serif);
  font-size: 1.02rem;
  margin: 0 0 10px;
  letter-spacing: 0.06em;
  color: var(--ink);
}

.aside-box p {
  margin: 0;
  font-size: 0.88rem;
  color: var(--ink-dim);
  line-height: 1.78;
}

.topic-cloud {
  display: flex;
  flex-wrap: wrap;
  gap: 7px;
  margin: 0;
  padding: 0;
  list-style: none;
}

.topic-cloud li {
  font-size: 0.8rem;
  padding: 2px 9px;
  background: var(--xuan-shade);
  color: var(--ink);
  border-radius: 3px;
}

.month-index {
  list-style: none;
  padding: 0;
  margin: 0;
  font-size: 0.88rem;
}

.month-index li {
  display: flex;
  justify-content: space-between;
  padding: 5px 0;
  border-bottom: 1px dotted var(--rule);
}

/* 每期书单详情页：古典线装书评长文版式 */
.issue-header {
  padding: 34px 0 24px;
  border-bottom: 1px solid var(--rule);
}

.issue-kicker {
  font-size: 0.84rem;
  color: var(--vermilion);
  letter-spacing: 0.1em;
  margin-bottom: 8px;
}

.issue-header h1 {
  font-family: var(--serif);
  font-size: clamp(1.75rem, 3.2vw, 2.35rem);
  margin: 0 0 14px;
  line-height: 1.35;
}

.issue-preface {
  margin: 0;
  color: var(--ink-dim);
  font-size: 1rem;
  max-width: 74ch;
  text-align: justify;
}

.issue-toc {
  margin: 26px 0 32px;
  padding: 18px 22px;
  background: var(--xuan-panel);
  border: 1px solid var(--rule);
}

.issue-toc-title {
  font-family: var(--serif);
  font-size: 0.96rem;
  font-weight: 700;
  color: var(--pine);
  margin: 0 0 10px;
}

.issue-toc ol {
  margin: 0;
  padding-left: 20px;
  columns: 2;
  column-gap: 28px;
  font-size: 0.9rem;
}

.issue-toc li {
  break-inside: avoid;
  padding: 2px 0;
}

.essay-flow {
  margin-top: 8px;
}

.essay-row {
  display: grid;
  grid-template-columns: 74px minmax(0, 1fr);
  gap: 20px;
  padding: 26px 0;
  border-bottom: 1px solid var(--rule);
}

.essay-row:first-child {
  border-top: 1px solid var(--rule);
}

.essay-side-num {
  text-align: right;
  padding-right: 14px;
  border-right: 2px solid var(--rule);
  font-family: var(--serif);
}

.essay-num-big {
  display: block;
  font-size: 1.35rem;
  font-weight: 700;
  color: var(--vermilion);
  line-height: 1.1;
}

.essay-kind {
  display: inline-block;
  margin-top: 6px;
  font-size: 0.72rem;
  padding: 1px 6px;
  background: var(--xuan-shade);
  color: var(--pine);
}

.essay-main h2 {
  font-family: var(--serif);
  font-size: 1.28rem;
  margin: 0 0 8px;
  line-height: 1.42;
}

.essay-main h2 a {
  border-bottom: none;
}

.essay-meta {
  font-size: 0.82rem;
  color: var(--ink-dim);
  margin-bottom: 10px;
}

.essay-commentary {
  margin: 0 0 12px;
  font-size: 0.98rem;
  color: #2f2b26;
  text-align: justify;
}

.essay-commentary em {
  font-style: normal;
  font-weight: 700;
  color: var(--vermilion);
  margin-right: 6px;
}

.source-out {
  font-size: 0.88rem;
  font-weight: 600;
  color: var(--pine);
  border-bottom: 1px solid rgba(46, 86, 77, 0.4);
}

/* 底部往期重温双栏区块 */
.revisit-drawer {
  margin-top: 40px;
  padding: 24px 26px;
  background: var(--xuan-shade);
  border-top: 2px solid var(--pine);
}

.revisit-drawer h2 {
  font-family: var(--serif);
  font-size: 1.24rem;
  margin: 0 0 6px;
}

.revisit-grid {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(260px, 1fr));
  gap: 18px;
  margin-top: 16px;
}

.revisit-note {
  background: var(--xuan-panel);
  border: 1px solid var(--rule);
  padding: 16px 18px;
}

.revisit-note h3 {
  font-family: var(--serif);
  font-size: 1.04rem;
  margin: 6px 0 8px;
}

.issue-pager {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 12px;
  margin: 34px 0 10px;
  padding-top: 18px;
  border-top: 1px dashed var(--rule);
  font-family: var(--serif);
}

/* 目录页与编者记 */
.catalog-dl {
  margin: 24px 0;
}

.catalog-dl dt {
  font-family: var(--serif);
  font-size: 1.22rem;
  font-weight: 700;
  color: var(--vermilion);
  margin: 26px 0 10px;
  padding-bottom: 6px;
  border-bottom: 1px solid var(--rule-strong);
}

.catalog-dl dd {
  margin: 0;
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 10px;
  padding: 11px 4px;
  border-bottom: 1px dotted var(--rule);
}

.colophon-body {
  max-width: 68ch;
  padding: 26px 0 12px;
  font-size: 1rem;
  text-align: justify;
}

.paper-foot {
  margin-top: 48px;
  padding: 22px 0 36px;
  border-top: 3px double var(--rule-strong);
  font-size: 0.84rem;
  color: var(--ink-dim);
}

.paper-foot-row {
  display: flex;
  flex-wrap: wrap;
  justify-content: space-between;
  gap: 12px;
}

@media (max-width: 820px) {
  .broadsheet {
    grid-template-columns: 1fr;
    gap: 28px;
  }
  .desk-aside {
    position: static;
  }
  .issue-toc ol {
    columns: 1;
  }
}

@media (max-width: 600px) {
  .chronicle-stream {
    padding-left: 16px;
  }
  .chronicle-item::before {
    left: -21px;
  }
  .essay-row {
    grid-template-columns: 1fr;
    gap: 8px;
  }
  .essay-side-num {
    text-align: left;
    border-right: none;
    border-bottom: 1px dashed var(--rule);
    padding: 0 0 6px;
    display: flex;
    align-items: center;
    gap: 10px;
  }
}
"""


def render_shell(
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
    """渲染报刊式 HTML5 页面骨架，自动读取配置路由与可选 GSC 验证元标签。"""
    site = config["site"]
    labels = config["ui_labels"]
    routes = get_routes(config)
    domain = site["domain"].rstrip("/")
    canonical_url = f"{domain}{canonical_path}"
    lang = html.escape(site.get("language", "zh-CN"))
    site_name = html.escape(site["name"])
    tagline = html.escape(site["tagline"])
    seal_char = html.escape(site["name"][0] if site["name"] else "观")

    gsc_token = str(site.get("google_site_verification", "")).strip()
    gsc_block = (
        f'\n  <meta name="google-site-verification" content="{html.escape(gsc_token)}">'
        if gsc_token
        else ""
    )

    ld_block = ""
    if json_ld:
        ld_json = json.dumps(json_ld, ensure_ascii=False, indent=2)
        ld_block = f'\n  <script type="application/ld+json">\n{ld_json}\n  </script>'

    def nav_cls(key: str) -> str:
        return ' class="current"' if active_nav == key else ""

    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">{gsc_block}
  <title>{html.escape(title)}</title>
  <meta name="description" content="{html.escape(description)}">
  <link rel="canonical" href="{html.escape(canonical_url)}">
  <link rel="alternate" type="application/rss+xml" title="{site_name}" href="{html.escape(domain + routes['feed_path'])}">
  <meta property="og:type" content="{html.escape(og_type)}">
  <meta property="og:site_name" content="{site_name}">
  <meta property="og:title" content="{html.escape(title)}">
  <meta property="og:description" content="{html.escape(description)}">
  <meta property="og:url" content="{html.escape(canonical_url)}">
  <meta property="og:locale" content="{html.escape(site.get('locale', 'zh_CN'))}">
  <link rel="stylesheet" href="{html.escape(routes['style_path'])}">{ld_block}
</head>
<body>
  <div class="sheet">
    <header class="paper-head">
      <div class="paper-topline">
        <span>{tagline}</span>
        <span>{html.escape(labels['hero_eyebrow'])}</span>
      </div>
      <div class="paper-brand-row">
        <a class="journal-logo" href="/">
          <span class="chop">{seal_char}</span>
          <span class="journal-title">{site_name}</span>
        </a>
        <nav class="journal-nav" aria-label="刊物导航">
          <a href="/"{nav_cls("home")}>{html.escape(labels["nav_home"])}</a>
          <a href="{html.escape(routes['catalog_path'])}"{nav_cls("catalog")}>{html.escape(labels["nav_archive"])}</a>
          <a href="{html.escape(routes['colophon_path'])}"{nav_cls("colophon")}>{html.escape(labels["nav_about"])}</a>
          <a href="{html.escape(routes['feed_path'])}">{html.escape(labels["nav_rss"])}</a>
        </nav>
      </div>
    </header>

    <main>
{body_html}
    </main>

    <footer class="paper-foot">
      <div class="paper-foot-row">
        <span>&copy; {dt.date.today().year} {site_name} &middot; {html.escape(site.get("contact_note", ""))}</span>
        <span>
          <a href="{html.escape(routes['catalog_path'])}">{html.escape(labels["nav_archive"])}</a> &middot;
          <a href="{html.escape(routes['colophon_path'])}">{html.escape(labels["nav_about"])}</a> &middot;
          <a href="{html.escape(routes['feed_path'])}">Feed</a> &middot;
          <a href="/sitemap.xml">Sitemap</a>
        </span>
      </div>
    </footer>
  </div>
</body>
</html>
"""


def render_static_site(config: dict[str, Any], state: dict[str, Any], dist_dir: Path) -> None:
    """清空并全新生成报刊双栏结构静态站点、Sitemap、RSS 2.0（feed.xml + WebSub）与 robots.txt。"""
    site = config["site"]
    labels = config["ui_labels"]
    digest_cfg = config["digest"]
    routes = get_routes(config)
    domain = site["domain"].rstrip("/")
    issue_prefix = routes["issue_prefix"]
    issues_map: dict[str, dict[str, Any]] = state.get("issues", {})
    sorted_dates = sorted(issues_map.keys(), reverse=True)

    # 先清理历史残留目录，避免旧路径文件遗留
    if dist_dir.exists():
        shutil.rmtree(dist_dir)
    dist_dir.mkdir(parents=True, exist_ok=True)

    style_file = dist_dir / routes["style_path"].lstrip("/")
    style_file.parent.mkdir(parents=True, exist_ok=True)
    style_file.write_text(render_journal_stylesheet(), encoding="utf-8")

    # 1. 渲染每期书单详情页 dist/issue/YYYY-MM-DD/index.html
    for idx, date_str in enumerate(sorted_dates):
        issue = issues_map[date_str]
        newer_date = sorted_dates[idx - 1] if idx > 0 else None
        older_date = sorted_dates[idx + 1] if idx + 1 < len(sorted_dates) else None

        toc_items: list[str] = []
        essay_rows: list[str] = []
        ld_elements: list[dict[str, Any]] = []

        for item in issue["items"]:
            anchor_id = f"entry-{item['position']:02d}"
            is_auth = item.get("source_type") == "authority"
            kind_label = labels["reference_badge"] if is_auth else labels["curated_badge"]

            toc_items.append(f'          <li><a href="#{anchor_id}">{html.escape(item["title"])}</a></li>')
            essay_rows.append(
                f"""        <article class="essay-row" id="{anchor_id}">
          <div class="essay-side-num">
            <span class="essay-num-big">{item['position']:02d}</span>
            <span class="essay-kind">{html.escape(kind_label)}</span>
          </div>
          <div class="essay-main">
            <h2><a href="{html.escape(item['url'])}" target="_blank" rel="noopener">{html.escape(item['title'])}</a></h2>
            <div class="essay-meta">{html.escape(item['topic'])} &middot; 出处：{html.escape(item['source_domain'])}</div>
            <p class="essay-commentary"><em>{html.escape(labels['editors_note_label'])}：</em>{html.escape(item['editors_note'])}</p>
            <a class="source-out" href="{html.escape(item['url'])}" target="_blank" rel="noopener">{html.escape(labels['read_source_cta'])} &rarr;</a>
          </div>
        </article>"""
            )
            ld_elements.append(
                {
                    "@type": "ListItem",
                    "position": item["position"],
                    "item": {
                        "@type": "CreativeWork",
                        "name": item["title"],
                        "url": item["url"],
                        "abstract": item["editors_note"],
                        "about": item["topic"],
                    },
                }
            )

        revisit_section = ""
        revisit_items = issue.get("revisit_items", [])
        if revisit_items:
            revisit_cards: list[str] = []
            for r_idx, r_item in enumerate(revisit_items, start=len(ld_elements) + 1):
                revisit_cards.append(
                    f"""          <article class="revisit-note">
            <div class="essay-meta">{html.escape(r_item['topic'])} &middot; {html.escape(labels['first_featured_label'])} {html.escape(r_item['first_seen'])}</div>
            <h3><a href="{html.escape(r_item['url'])}" target="_blank" rel="noopener">{html.escape(r_item['title'])}</a></h3>
            <p class="essay-commentary">{html.escape(r_item['editors_note'])}</p>
            <a class="source-out" href="{html.escape(r_item['url'])}" target="_blank" rel="noopener">{html.escape(labels['read_source_cta'])} &rarr;</a>
          </article>"""
                )
                ld_elements.append(
                    {
                        "@type": "ListItem",
                        "position": r_idx,
                        "item": {
                            "@type": "CreativeWork",
                            "name": r_item["title"],
                            "url": r_item["url"],
                            "abstract": r_item["editors_note"],
                        },
                    }
                )
            revisit_section = f"""
      <section class="revisit-drawer" aria-labelledby="revisit-heading">
        <h2 id="revisit-heading">{html.escape(labels['revisit_heading'])}</h2>
        <p class="issue-preface">{html.escape(labels['revisit_subtitle'])}</p>
        <div class="revisit-grid">
{chr(10).join(revisit_cards)}
        </div>
      </section>"""

        prev_link = (
            f'<a href="/{issue_prefix}/{older_date}/">&larr; {html.escape(labels["prev_edition"])}（{older_date}）</a>'
            if older_date
            else "<span></span>"
        )
        next_link = (
            f'<a href="/{issue_prefix}/{newer_date}/">{html.escape(labels["next_edition"])}（{newer_date}）&rarr;</a>'
            if newer_date
            else "<span></span>"
        )

        body_html = f"""      <section class="issue-header">
        <div class="issue-kicker">期次 {date_str} &middot; 共 {len(issue['items'])} {html.escape(labels['items_count_suffix'])}</div>
        <h1>{html.escape(issue['lead_title'])}</h1>
        <p class="issue-preface">{html.escape(issue['intro'])}</p>
      </section>

      <nav class="issue-toc" aria-label="本期篇目速览">
        <div class="issue-toc-title">{html.escape(labels.get('toc_heading', '本期篇目速览'))}</div>
        <ol>
{chr(10).join(toc_items)}
        </ol>
      </nav>

      <section class="essay-flow">
{chr(10).join(essay_rows)}
      </section>{revisit_section}

      <nav class="issue-pager" aria-label="往期与新期切换">
        {prev_link}
        <a href="{html.escape(routes['catalog_path'])}">{html.escape(labels['nav_archive'])}</a>
        {next_link}
      </nav>"""

        canonical_path = f"/{issue_prefix}/{date_str}/"
        json_ld = {
            "@context": "https://schema.org",
            "@type": "WebPage",
            "name": issue["lead_title"],
            "description": issue["intro"],
            "url": f"{domain}{canonical_path}",
            "datePublished": f"{date_str}T00:00:00Z",
            "dateModified": issue["updated_at"],
            "inLanguage": site.get("language", "zh-CN"),
            "isPartOf": {"@type": "Periodical", "name": site["name"], "url": f"{domain}/"},
            "mainEntity": {
                "@type": "ItemList",
                "numberOfItems": len(ld_elements),
                "itemListElement": ld_elements,
            },
        }

        issue_dir = dist_dir / issue_prefix / date_str
        issue_dir.mkdir(parents=True, exist_ok=True)
        (issue_dir / "index.html").write_text(
            render_shell(
                config,
                title=f"{issue['lead_title']} — {site['name']}",
                description=issue["intro"],
                canonical_path=canonical_path,
                active_nav="home",
                body_html=body_html,
                og_type="article",
                json_ld=json_ld,
            ),
            encoding="utf-8",
        )

    # 2. 渲染报刊双栏首页 dist/index.html（左侧编年书单流，右侧书斋边栏）
    homepage_limit = int(digest_cfg.get("homepage_limit", 30))
    recent_dates = sorted_dates[:homepage_limit]
    topic_counter: Counter[str] = Counter()
    month_counter: Counter[str] = Counter()
    for d in sorted_dates:
        month_counter[d[:7]] += 1
        for it in issues_map[d]["items"]:
            topic_counter[it["topic"]] += 1

    stream_blocks: list[str] = []
    for idx, d in enumerate(recent_dates):
        iss = issues_map[d]
        issue_url = f"/{issue_prefix}/{d}/"
        picks_limit = 5 if idx == 0 else 3
        picks_li = "\n".join(
            f'            <li><a href="{issue_url}#entry-{it["position"]:02d}">{html.escape(it["title"])}</a> <span style="color:var(--ink-dim);font-size:0.82rem;">（{html.escape(it["topic"])}）</span></li>'
            for it in iss["items"][:picks_limit]
        )
        stamp_extra = f" · {labels['latest_edition_badge']}" if idx == 0 else ""
        stream_blocks.append(
            f"""        <article class="chronicle-item">
          <div class="issue-date-stamp">{d}{html.escape(stamp_extra)} &middot; 共 {len(iss['items'])} {html.escape(labels['items_count_suffix'])}</div>
          <h2><a href="{issue_url}">{html.escape(iss['lead_title'])}</a></h2>
          <p class="chronicle-summary">{html.escape(iss['intro'])}</p>
          <ul class="preview-picks">
{picks_li}
          </ul>
          <a class="read-more-inline" href="{issue_url}">{html.escape(labels['read_edition_cta'])} &rarr;</a>
        </article>"""
        )

    topic_pills = "\n".join(
        f"            <li>{html.escape(t)}（{cnt}）</li>"
        for t, cnt in topic_counter.most_common(12)
    )
    month_rows = "\n".join(
        f'            <li><a href="{html.escape(routes["catalog_path"])}#m-{ym}">{ym}</a><span>{cnt} 期</span></li>'
        for ym, cnt in sorted(month_counter.items(), reverse=True)[:12]
    )

    home_body = f"""      <div class="broadsheet">
        <section class="chronicle-stream" aria-label="{html.escape(labels['recent_editions_heading'])}">
{chr(10).join(stream_blocks)}
        </section>

        <aside class="desk-aside" aria-label="刊物导览">
          <section class="aside-box">
            <h3>{html.escape(labels.get('sidebar_about_heading', '卷首小记'))}</h3>
            <p>{html.escape(site['description'])}</p>
          </section>

          <section class="aside-box">
            <h3>{html.escape(labels.get('sidebar_topics_heading', '常设主题脉络'))}</h3>
            <ul class="topic-cloud">
{topic_pills}
            </ul>
          </section>

          <section class="aside-box">
            <h3>{html.escape(labels.get('sidebar_months_heading', '按月翻检'))}</h3>
            <ul class="month-index">
{month_rows}
            </ul>
          </section>
        </aside>
      </div>"""

    home_ld = {
        "@context": "https://schema.org",
        "@type": "Periodical",
        "name": site["name"],
        "url": f"{domain}/",
        "description": site["description"],
        "inLanguage": site.get("language", "zh-CN"),
    }
    (dist_dir / "index.html").write_text(
        render_shell(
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

    # 3. 渲染全刊编年目录页 dist/catalog/index.html
    grouped: dict[str, list[dict[str, Any]]] = {}
    for d in sorted_dates:
        grouped.setdefault(d[:7], []).append(issues_map[d])

    dl_rows: list[str] = []
    for ym, month_issues in grouped.items():
        dl_rows.append(f'        <dt id="m-{ym}">{ym}</dt>')
        for iss in month_issues:
            issue_url = f"/{issue_prefix}/{iss['date']}/"
            topics_str = " / ".join(iss.get("topics", [])[:3])
            dl_rows.append(
                f'        <dd><a href="{issue_url}"><strong>{iss["date"]}</strong> &mdash; {html.escape(iss["lead_title"])}</a><span style="color:var(--ink-dim);font-size:0.86rem;">{html.escape(topics_str)}（{len(iss["items"])} 篇）</span></dd>'
            )

    catalog_body = f"""      <section class="issue-header">
        <div class="issue-kicker">{html.escape(labels['nav_archive'])}</div>
        <h1>{html.escape(labels['archive_heading'])}</h1>
        <p class="issue-preface">{html.escape(labels['archive_subtitle'])}</p>
      </section>
      <dl class="catalog-dl">
{chr(10).join(dl_rows)}
      </dl>"""

    catalog_dir = dist_dir / routes["catalog_path"].strip("/")
    catalog_dir.mkdir(parents=True, exist_ok=True)
    (catalog_dir / "index.html").write_text(
        render_shell(
            config,
            title=f"{labels['archive_heading']} — {site['name']}",
            description=labels["archive_subtitle"],
            canonical_path=routes["catalog_path"],
            active_nav="catalog",
            body_html=catalog_body,
        ),
        encoding="utf-8",
    )

    # 4. 渲染编者记 dist/colophon/index.html
    about_paras = "\n".join(f"        <p>{html.escape(p)}</p>" for p in site.get("about_paragraphs", []))
    colophon_body = f"""      <section class="issue-header">
        <div class="issue-kicker">{html.escape(labels['nav_about'])}</div>
        <h1>{html.escape(labels['about_heading'])}</h1>
        <p class="issue-preface">{html.escape(site['tagline'])}</p>
      </section>
      <article class="colophon-body">
{about_paras}
        <p><a href="{html.escape(routes['feed_path'])}">{html.escape(labels['nav_rss'])}</a> &middot; <a href="{html.escape(routes['catalog_path'])}">{html.escape(labels['nav_archive'])}</a></p>
      </article>"""

    colophon_dir = dist_dir / routes["colophon_path"].strip("/")
    colophon_dir.mkdir(parents=True, exist_ok=True)
    (colophon_dir / "index.html").write_text(
        render_shell(
            config,
            title=f"{labels['about_heading']} — {site['name']}",
            description=site["description"],
            canonical_path=routes["colophon_path"],
            active_nav="colophon",
            body_html=colophon_body,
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
        (f"{domain}{routes['catalog_path']}", latest_mod, "daily", "0.8"),
        (f"{domain}{routes['colophon_path']}", latest_mod, "monthly", "0.5"),
    ]
    for d in sorted_dates:
        sitemap_entries.append((f"{domain}/{issue_prefix}/{d}/", issues_map[d]["updated_at"], "weekly", "0.9"))

    url_xml_rows = "\n".join(
        f"""  <url>
    <loc>{html.escape(loc)}</loc>
    <lastmod>{html.escape(lastmod)}</lastmod>
    <changefreq>{freq}</changefreq>
    <priority>{prio}</priority>
  </url>"""
        for loc, lastmod, freq, prio in sitemap_entries
    )
    (dist_dir / "sitemap.xml").write_text(
        f'<?xml version="1.0" encoding="UTF-8"?>\n<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n{url_xml_rows}\n</urlset>\n',
        encoding="utf-8",
    )

    # 6. dist/feed.xml（RSS 2.0 + WebSub Hub 声明）
    hub_url = config.get("websub", {}).get("hub_url", "https://pubsubhubbub.appspot.com/")
    rss_limit = int(digest_cfg.get("rss_limit", 30))
    feed_full_url = f"{domain}{routes['feed_path']}"
    rss_items_xml: list[str] = []
    for d in sorted_dates[:rss_limit]:
        iss = issues_map[d]
        link = f"{domain}/{issue_prefix}/{d}/"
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
    <atom:link rel="self" href="{html.escape(feed_full_url)}" type="application/rss+xml"/>
    <atom:link rel="hub" href="{html.escape(hub_url)}"/>
{chr(10).join(rss_items_xml)}
  </channel>
</rss>
"""
    (dist_dir / routes["feed_path"].lstrip("/")).write_text(rss_xml, encoding="utf-8")

    # 7. dist/robots.txt
    (dist_dir / "robots.txt").write_text(
        f"User-agent: *\nAllow: /\n\nSitemap: {domain}/sitemap.xml\n",
        encoding="utf-8",
    )


def render_readme(config: dict[str, Any], state: dict[str, Any], readme_path: Path) -> None:
    """将最近 30 期书单按日期倒序渲染到仓库根目录 README.md（使用新路由路径）。"""
    site = config["site"]
    labels = config["ui_labels"]
    digest_cfg = config["digest"]
    routes = get_routes(config)
    domain = site["domain"].rstrip("/")
    issue_prefix = routes["issue_prefix"]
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
        f"- **{labels.get('readme_web_label', '在线阅读版')}：** [{domain}]({domain}/)",
        f"- **{labels.get('readme_rss_label', 'XML 订阅源')}：** [{domain}{routes['feed_path']}]({domain}{routes['feed_path']})",
        f"- **{labels.get('readme_archive_label', '全刊编年目录')}：** [{domain}{routes['catalog_path']}]({domain}{routes['catalog_path']})",
        "",
        "---",
        "",
        f"## {labels.get('readme_recent_heading', '近 {limit} 期每日书单').format(limit=readme_limit)}",
        "",
    ]

    for d in sorted_dates:
        iss = issues_map[d]
        edition_url = f"{domain}/{issue_prefix}/{d}/"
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
            f"## {labels.get('readme_about_heading', '关于本仓库')}",
            "",
            labels.get("readme_about_body", site["description"]),
            "",
        ]
    )

    readme_path.write_text("\n".join(lines), encoding="utf-8")
