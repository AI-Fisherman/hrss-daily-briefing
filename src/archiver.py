"""早报本地与仓库归档模块（Markdown、原始 JSON、README 索引与 GitHub Pages 网页）。"""

from __future__ import annotations

import html
import json
import logging
import re
from pathlib import Path

from .models import BriefingReport

logger = logging.getLogger(__name__)

ARCHIVE_START_MARKER = "<!-- ARCHIVE_START -->"
ARCHIVE_END_MARKER = "<!-- ARCHIVE_END -->"


def _markdown_to_simple_html(md_text: str) -> str:
    """将早报 Markdown 转换为干净、无外部依赖的 HTML 片段用于 GitHub Pages 展示。"""
    lines = md_text.splitlines()
    html_parts: list[str] = []
    in_ul = False
    in_ol = False

    def _close_lists() -> None:
        nonlocal in_ul, in_ol
        if in_ul:
            html_parts.append("</ul>")
            in_ul = False
        if in_ol:
            html_parts.append("</ol>")
            in_ol = False

    def _inline(text: str) -> str:
        escaped = html.escape(text)
        # Links [label](url)
        escaped = re.sub(
            r"\[([^\]]+)\]\((https?://[^)]+)\)",
            r'<a href="\2" target="_blank" rel="noopener noreferrer">\1</a>',
            escaped,
        )
        # Bold **text**
        escaped = re.sub(r"\*\*([^*]+)\*\*", r"<strong>\1</strong>", escaped)
        # Inline code `text`
        escaped = re.sub(r"`([^`]+)`", r"<code>\1</code>", escaped)
        # Italic *text*
        escaped = re.sub(r"\*([^*]+)\*", r"<em>\1</em>", escaped)
        return escaped

    for raw in lines:
        s = raw.strip()
        if not s:
            _close_lists()
            continue
        if s == "---":
            _close_lists()
            html_parts.append("<hr/>")
            continue
        if s.startswith("# "):
            _close_lists()
            html_parts.append(f"<h1>{_inline(s[2:])}</h1>")
        elif s.startswith("## "):
            _close_lists()
            html_parts.append(f"<h2>{_inline(s[3:])}</h2>")
        elif s.startswith("### "):
            _close_lists()
            html_parts.append(f"<h3>{_inline(s[4:])}</h3>")
        elif s.startswith("> "):
            _close_lists()
            html_parts.append(f"<blockquote>{_inline(s[2:])}</blockquote>")
        elif s.startswith("- ") or s.startswith("* "):
            if in_ol:
                html_parts.append("</ol>")
                in_ol = False
            if not in_ul:
                html_parts.append("<ul>")
                in_ul = True
            html_parts.append(f"<li>{_inline(s[2:])}</li>")
        elif re.match(r"^\d+\.\s+", s):
            if in_ul:
                html_parts.append("</ul>")
                in_ul = False
            if not in_ol:
                html_parts.append("<ol>")
                in_ol = True
            item_text = re.sub(r"^\d+\.\s+", "", s)
            html_parts.append(f"<li>{_inline(item_text)}</li>")
        else:
            _close_lists()
            html_parts.append(f"<p>{_inline(s)}</p>")

    _close_lists()
    return "\n".join(html_parts)


def _render_web_page(
    report: BriefingReport, recent_dates: list[str]
) -> str:
    body_html = _markdown_to_simple_html(report.markdown_content)
    date_links = "\n".join(
        f'<a class="chip{" active" if d == report.target_date.isoformat() else ""}" '
        f'href="./reports/{d}.html">{d}</a>'
        for d in recent_dates[:14]
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0" />
  <title>{html.escape(report.title)}</title>
  <style>
    :root {{
      --bg: #f5f7fb;
      --card: #ffffff;
      --text: #1f2937;
      --muted: #6b7280;
      --primary: #1d4ed8;
      --border: #e5e7eb;
    }}
    * {{ box-sizing: border-box; }}
    body {{
      margin: 0;
      padding: 24px 16px 48px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "PingFang SC", "Microsoft YaHei", sans-serif;
      line-height: 1.75;
    }}
    .container {{
      max-width: 860px;
      margin: 0 auto;
    }}
    .nav {{
      display: flex;
      flex-wrap: wrap;
      gap: 8px;
      margin-bottom: 16px;
      align-items: center;
    }}
    .nav-label {{
      font-size: 13px;
      color: var(--muted);
      font-weight: 600;
    }}
    .chip {{
      display: inline-block;
      padding: 4px 10px;
      border-radius: 999px;
      background: #fff;
      border: 1px solid var(--border);
      color: var(--text);
      text-decoration: none;
      font-size: 13px;
    }}
    .chip.active, .chip:hover {{
      background: var(--primary);
      color: #fff;
      border-color: var(--primary);
    }}
    .card {{
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 28px 32px;
      box-shadow: 0 4px 20px rgba(15, 23, 42, 0.05);
    }}
    h1 {{ font-size: 24px; margin-top: 0; color: #0f172a; }}
    h2 {{
      font-size: 18px;
      margin-top: 28px;
      padding-bottom: 6px;
      border-bottom: 2px solid #eff6ff;
      color: #1e3a8a;
    }}
    blockquote {{
      margin: 12px 0;
      padding: 10px 14px;
      background: #eff6ff;
      border-left: 4px solid var(--primary);
      border-radius: 6px;
      color: #1e40af;
      font-size: 14px;
    }}
    a {{ color: var(--primary); text-decoration: none; }}
    a:hover {{ text-decoration: underline; }}
    code {{
      background: #f1f5f9;
      padding: 2px 6px;
      border-radius: 4px;
      font-size: 12px;
      color: #0f172a;
    }}
    li {{ margin-bottom: 10px; }}
    .footer {{
      margin-top: 20px;
      text-align: center;
      font-size: 12px;
      color: var(--muted);
    }}
    @media (max-width: 640px) {{
      .card {{ padding: 20px 18px; }}
      h1 {{ font-size: 20px; }}
    }}
  </style>
</head>
<body>
  <div class="container">
    <div class="nav">
      <span class="nav-label">📅 近期归档：</span>
      {date_links}
    </div>
    <article class="card">
      {body_html}
    </article>
    <div class="footer">
      每日北京时间 08:00 云端自动更新 · 生成时间：{report.generated_at.strftime("%Y-%m-%d %H:%M:%S")} (CST)
    </div>
  </div>
</body>
</html>
"""


def archive_report(repo_root: Path, report: BriefingReport) -> dict[str, Path]:
    """保存 Markdown、JSON 数据，并更新 README 归档列表和 docs 网页版。"""
    reports_dir = repo_root / "reports"
    data_dir = repo_root / "data"
    docs_dir = repo_root / "docs"
    docs_reports_dir = docs_dir / "reports"

    reports_dir.mkdir(parents=True, exist_ok=True)
    data_dir.mkdir(parents=True, exist_ok=True)
    docs_reports_dir.mkdir(parents=True, exist_ok=True)

    date_str = report.target_date.isoformat()
    md_path = reports_dir / f"{date_str}.md"
    latest_path = reports_dir / "latest.md"
    json_path = data_dir / f"{date_str}.json"

    md_path.write_text(report.markdown_content, encoding="utf-8")
    latest_path.write_text(report.markdown_content, encoding="utf-8")
    json_path.write_text(
        json.dumps(report.to_metadata_dict(), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    # 收集已有归档日期列表（倒序）
    recent_dates = sorted(
        [
            p.stem
            for p in reports_dir.glob("20??-??-??.md")
        ],
        reverse=True,
    )

    # 生成静态网页（供 GitHub Pages 访问）
    page_html = _render_web_page(report, recent_dates)
    daily_html_path = docs_reports_dir / f"{date_str}.html"
    # 子页面中的链接修正为相对路径
    daily_html = page_html.replace('href="./reports/', 'href="./')
    daily_html_path.write_text(daily_html, encoding="utf-8")
    index_html_path = docs_dir / "index.html"
    index_html_path.write_text(page_html, encoding="utf-8")

    # 更新 README 中的最近早报表格
    readme_path = repo_root / "README.md"
    if readme_path.exists():
        _update_readme_index(readme_path, reports_dir, data_dir, recent_dates)

    logger.info("早报归档完成：%s", md_path)
    return {
        "markdown": md_path,
        "latest": latest_path,
        "json": json_path,
        "html_index": index_html_path,
    }


def _update_readme_index(
    readme_path: Path, reports_dir: Path, data_dir: Path, recent_dates: list[str]
) -> None:
    content = readme_path.read_text(encoding="utf-8")
    if ARCHIVE_START_MARKER not in content or ARCHIVE_END_MARKER not in content:
        return

    rows = [
        "| 覆盖日期 | AI/信息化案例 | 政策动态 | 各地新做法 | 模式 | 查看早报 |",
        "| --- | :---: | :---: | :---: | :---: | --- |",
    ]
    for d in recent_dates[:30]:
        ai_cnt = pol_cnt = pra_cnt = "-"
        mode = "-"
        jpath = data_dir / f"{d}.json"
        if jpath.exists():
            try:
                meta = json.loads(jpath.read_text(encoding="utf-8"))
                st = meta.get("stats", {})
                ai_cnt = str(st.get("ai_cases_count", "-"))
                pol_cnt = str(st.get("policies_count", "-"))
                pra_cnt = str(st.get("practices_count", "-"))
                mode = "AI提炼" if meta.get("used_llm") else "规则聚合"
            except Exception:
                pass
        rows.append(
            f"| {d} | {ai_cnt} | {pol_cnt} | {pra_cnt} | {mode} | "
            f"[Markdown](reports/{d}.md) |"
        )

    table_block = f"{ARCHIVE_START_MARKER}\n" + "\n".join(rows) + f"\n{ARCHIVE_END_MARKER}"
    updated = re.sub(
        rf"{re.escape(ARCHIVE_START_MARKER)}.*?{re.escape(ARCHIVE_END_MARKER)}",
        table_block,
        content,
        flags=re.DOTALL,
    )
    readme_path.write_text(updated, encoding="utf-8")
