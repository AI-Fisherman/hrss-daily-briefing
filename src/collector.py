"""多源全国人社新闻采集、日期筛选、去重与AI赋能加权分类模块。"""

from __future__ import annotations

import calendar
import concurrent.futures
import email.utils
import html
import logging
import os
import re
from datetime import date, datetime, time, timedelta
from difflib import SequenceMatcher
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlparse
from zoneinfo import ZoneInfo

import feedparser
import requests
from bs4 import BeautifulSoup

from .models import NewsItem

logger = logging.getLogger(__name__)

DEFAULT_HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
}


def _clean_text(raw: str | None) -> str:
    if not raw:
        return ""
    text = html.unescape(raw)
    if "<" in text and ">" in text:
        text = BeautifulSoup(text, "html.parser").get_text(" ", strip=True)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def _term_in_text(term: str, text: str) -> bool:
    """精确匹配关键词：对纯 ASCII 词（如 AI、RPA、Agent）使用边界保护避免误命中。"""
    if not term or not text:
        return False
    if term.isascii():
        pattern = rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])"
        return re.search(pattern, text, flags=re.IGNORECASE) is not None
    return term in text


def _unwrap_bing_url(url: str) -> str:
    """从 Bing News 跳转链接中提取真实原文 URL。"""
    try:
        parsed = urlparse(url)
        if "bing.com" in parsed.netloc and "apiclick" in parsed.path:
            qs = parse_qs(parsed.query)
            if "url" in qs and qs["url"]:
                return qs["url"][0]
    except Exception:
        pass
    return url


def _split_google_title_source(title: str, fallback_source: str = "") -> tuple[str, str]:
    """拆分 Google News 标题末尾的 ` - 媒体来源`。"""
    cleaned = _clean_text(title)
    if " - " in cleaned:
        parts = cleaned.rsplit(" - ", 1)
        cand_src = parts[1].strip()
        if len(cand_src) <= 48 and len(parts[0]) >= 6:
            cand_src = re.sub(r"^https?://", "", cand_src).rstrip("/")
            return parts[0].strip(), cand_src
    fallback = re.sub(r"^https?://", "", fallback_source or "网络媒体").rstrip("/")
    return cleaned, fallback


def _parse_rss_datetime(entry: Any, tz: ZoneInfo) -> datetime | None:
    """将 RSS 条目发布时间统一转换为目标时区（北京时间）。"""
    for attr in ("published", "updated", "pubDate"):
        raw = entry.get(attr)
        if raw:
            try:
                dt = email.utils.parsedate_to_datetime(raw)
                if dt.tzinfo is None:
                    dt = dt.replace(tzinfo=ZoneInfo("UTC"))
                return dt.astimezone(tz)
            except Exception:
                pass

    for attr in ("published_parsed", "updated_parsed"):
        parsed = entry.get(attr)
        if parsed:
            try:
                ts = calendar.timegm(parsed)
                return datetime.fromtimestamp(ts, tz=ZoneInfo("UTC")).astimezone(tz)
            except Exception:
                pass
    return None


def _parse_chinese_date(text: str, tz: ZoneInfo) -> datetime | None:
    """从政府网站文本或链接路径中提取 YYYY-MM-DD 日期。"""
    patterns = [
        r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})",
        r"/t(20\d{2})(\d{2})(\d{2})_",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            try:
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                return datetime(y, mo, d, 12, 0, tzinfo=tz)
            except ValueError:
                continue
    return None


def _canonical_url(url: str) -> str:
    try:
        p = urlparse(url.strip())
        # 去除常见追踪参数
        return f"{p.scheme}://{p.netloc}{p.path}".rstrip("/")
    except Exception:
        return url.strip()


def _normalize_title_for_dedup(title: str) -> str:
    t = re.sub(r"[【】\[\]（）()《》“”\"'·—\-：:，,。！？!?\s|｜]", "", title)
    return t.lower()


class NewsCollector:
    """全国人社动态多源采集器。"""

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.tz = ZoneInfo(config.get("timezone", "Asia/Shanghai"))
        self.col_cfg = config.get("collection", {})
        self.timeout = int(self.col_cfg.get("request_timeout", 12))
        self.keywords = config.get("keywords", {})
        self.session = requests.Session()
        self.session.headers.update(DEFAULT_HEADERS)

    def collect(self, target_date: date) -> tuple[list[NewsItem], dict[str, Any]]:
        """执行全网采集、时间窗口筛选、相关性打分、去重与正文摘录。"""
        raw_items: list[NewsItem] = []
        channel_counts: dict[str, int] = {}

        tasks: list[tuple[str, Any, tuple[Any, ...]]] = []
        queries_cfg: dict[str, list[str]] = self.config.get("search_queries", {})
        bing_cfg: dict[str, list[str]] = self.config.get("bing_queries", {}) or queries_cfg

        for cat_hint, query_list in queries_cfg.items():
            for q in query_list:
                tasks.append(("google_news", self._fetch_google_news_rss, (q, cat_hint)))

        for cat_hint, query_list in bing_cfg.items():
            for q in query_list:
                tasks.append(("bing_news", self._fetch_bing_news_rss, (q, cat_hint)))

        # 官方网页直采
        official = self.config.get("official_sources", {})
        for page in official.get("mohrss_pages", []) + official.get("gov_cn_pages", []):
            tasks.append(("official", self._fetch_official_page, (page,)))

        # 用户自定义 RSS
        for feed_cfg in self.config.get("custom_rss_feeds", []) or []:
            tasks.append(("custom_rss", self._fetch_custom_rss, (feed_cfg,)))

        # 可选增强搜索 API（博查 / Tavily）
        if os.getenv("BOCHA_API_KEY"):
            for cat_hint, query_list in queries_cfg.items():
                for q in query_list[:2]:
                    tasks.append(("bocha", self._fetch_bocha_search, (q, cat_hint)))

        if os.getenv("TAVILY_API_KEY"):
            for cat_hint, query_list in queries_cfg.items():
                for q in query_list[:2]:
                    tasks.append(("tavily", self._fetch_tavily_search, (q, cat_hint)))

        logger.info("启动并发采集，共 %d 个采集任务...", len(tasks))
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as executor:
            future_map = {
                executor.submit(fn, *args): ch for ch, fn, args in tasks
            }
            for future in concurrent.futures.as_completed(future_map):
                ch = future_map[future]
                try:
                    items = future.result()
                    raw_items.extend(items)
                    channel_counts[ch] = channel_counts.get(ch, 0) + len(items)
                except Exception as exc:
                    logger.warning("通道 %s 采集任务异常: %s", ch, exc)

        logger.info("原始采集完成，共获取 %d 条候选新闻。分通道统计: %s", len(raw_items), channel_counts)

        # 过滤、打分、分类
        scored_primary, scored_expanded = self._filter_and_score(raw_items, target_date)

        # 去重
        primary_dedup = self._deduplicate(scored_primary)
        min_items = int(self.col_cfg.get("min_items_before_expand", 5))
        used_expanded = False

        if len(primary_dedup) < min_items and scored_expanded:
            used_expanded = True
            combined = primary_dedup + self._deduplicate(scored_expanded)
            final_items = self._deduplicate(combined)
        else:
            final_items = primary_dedup

        # 按类别配额与分值排序，确保 AI 赋能案例优先展示
        max_total = int(self.col_cfg.get("max_items_for_llm", 35))
        selected = self._select_balanced(final_items, max_total=max_total)

        # 对重点新闻抓取正文首段，提高 AI 摘要准确度
        enrich_n = int(self.col_cfg.get("enrich_top_n", 12))
        self._enrich_excerpts(selected[:enrich_n])

        stats = {
            "raw_collected": len(raw_items),
            "channel_counts": channel_counts,
            "primary_window_count": len(primary_dedup),
            "selected_count": len(selected),
            "used_expanded_window": used_expanded,
            "ai_cases_count": sum(1 for x in selected if x.category == "ai_cases"),
            "policies_count": sum(1 for x in selected if x.category == "policies"),
            "practices_count": sum(1 for x in selected if x.category == "practices"),
        }
        return selected, stats

    def _fetch_google_news_rss(self, query: str, category_hint: str) -> list[NewsItem]:
        encoded_q = quote(f"{query} when:3d")
        url = (
            f"https://news.google.com/rss/search?q={encoded_q}"
            "&hl=zh-CN&gl=CN&ceid=CN:zh-Hans"
        )
        resp = self.session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)
        results: list[NewsItem] = []
        for entry in parsed.entries[:20]:
            src_obj = entry.get("source")
            src_name = ""
            if isinstance(src_obj, dict):
                src_name = _clean_text(src_obj.get("title", ""))
            title, source = _split_google_title_source(entry.get("title", ""), src_name)
            link = (entry.get("link") or "").strip()
            if not title or not link:
                continue
            snippet = _clean_text(entry.get("summary", ""))
            if snippet == title or snippet.startswith(title):
                snippet = ""
            results.append(
                NewsItem(
                    title=title,
                    url=link,
                    source=source,
                    published_at=_parse_rss_datetime(entry, self.tz),
                    snippet=snippet[:300],
                    channel="google_news",
                    category=category_hint,
                )
            )
        return results

    def _fetch_bing_news_rss(self, query: str, category_hint: str) -> list[NewsItem]:
        # Bing 不支持嵌套 OR 的复杂括号，精简为干净中文检索词
        clean_q = re.sub(r"\bOR\b", " ", query).strip()
        encoded_q = quote(clean_q)
        url = (
            f"https://www.bing.com/news/search?q={encoded_q}"
            "&format=rss&mkt=zh-CN&setlang=zh-Hans"
        )
        resp = self.session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)
        results: list[NewsItem] = []
        for entry in parsed.entries[:20]:
            title = _clean_text(entry.get("title", ""))
            raw_link = (entry.get("link") or "").strip()
            link = _unwrap_bing_url(raw_link)
            if not title or not link:
                continue
            source = _clean_text(
                entry.get("news_source")
                or (entry.get("source", {}).get("title") if isinstance(entry.get("source"), dict) else "")
                or urlparse(link).netloc
            )
            snippet = _clean_text(entry.get("summary", ""))
            results.append(
                NewsItem(
                    title=title,
                    url=link,
                    source=source or "网络媒体",
                    published_at=_parse_rss_datetime(entry, self.tz),
                    snippet=snippet[:320],
                    channel="bing_news",
                    category=category_hint,
                )
            )
        return results

    def _fetch_official_page(self, page_cfg: dict[str, Any]) -> list[NewsItem]:
        """直采人社部 / 中国政府网栏目列表页，容错跳过网络受限情况。"""
        url = page_cfg["url"]
        name = page_cfg.get("name", "官方信源")
        category_hint = page_cfg.get("category_hint", "policies")
        try:
            resp = self.session.get(url, timeout=self.timeout)
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or "utf-8"
        except Exception as exc:
            logger.info("官方信源 %s 暂不可直连（已自动跳过，依赖全网聚合源覆盖）: %s", name, exc)
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        results: list[NewsItem] = []
        seen_hrefs: set[str] = set()

        for a in soup.find_all("a", href=True):
            title = _clean_text(a.get_text())
            if len(title) < 8 or len(title) > 90:
                continue
            full_url = urljoin(url, a["href"].strip())
            if full_url in seen_hrefs or not full_url.startswith("http"):
                continue
            seen_hrefs.add(full_url)

            parent_text = _clean_text(a.parent.get_text(" ", strip=True)) if a.parent else ""
            pub_dt = _parse_chinese_date(parent_text, self.tz) or _parse_chinese_date(full_url, self.tz)
            if not pub_dt:
                continue

            results.append(
                NewsItem(
                    title=title,
                    url=full_url,
                    source=name,
                    published_at=pub_dt,
                    snippet="",
                    channel="official",
                    category=category_hint,
                )
            )
            if len(results) >= 30:
                break
        return results

    def _fetch_custom_rss(self, feed_cfg: dict[str, Any]) -> list[NewsItem]:
        url = feed_cfg["url"]
        name = feed_cfg.get("name", "自定义订阅")
        category_hint = feed_cfg.get("category_hint", "practices")
        resp = self.session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        parsed = feedparser.parse(resp.content)
        results: list[NewsItem] = []
        for entry in parsed.entries[:25]:
            title = _clean_text(entry.get("title", ""))
            link = (entry.get("link") or "").strip()
            if not title or not link:
                continue
            results.append(
                NewsItem(
                    title=title,
                    url=link,
                    source=name,
                    published_at=_parse_rss_datetime(entry, self.tz),
                    snippet=_clean_text(entry.get("summary", ""))[:320],
                    channel="custom_rss",
                    category=category_hint,
                )
            )
        return results

    def _fetch_bocha_search(self, query: str, category_hint: str) -> list[NewsItem]:
        """可选：博查中文全网搜索 API。"""
        api_key = os.getenv("BOCHA_API_KEY", "").strip()
        if not api_key:
            return []
        clean_q = re.sub(r"\bOR\b", " ", query).strip()
        resp = self.session.post(
            "https://api.bochaai.com/v1/web-search",
            headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
            json={
                "query": clean_q,
                "freshness": "oneWeek",
                "summary": True,
                "count": 10,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        payload = resp.json()
        web_pages = payload.get("data", {}).get("webPages", {}).get("value", []) or []
        results: list[NewsItem] = []
        for item in web_pages:
            title = _clean_text(item.get("name", ""))
            link = (item.get("url") or "").strip()
            if not title or not link:
                continue
            pub_raw = item.get("datePublished") or item.get("dateLastCrawled") or ""
            pub_dt = None
            if pub_raw:
                try:
                    dt = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                    pub_dt = dt.astimezone(self.tz)
                except Exception:
                    pub_dt = _parse_chinese_date(pub_raw, self.tz)
            results.append(
                NewsItem(
                    title=title,
                    url=link,
                    source=_clean_text(item.get("siteName", "")) or urlparse(link).netloc,
                    published_at=pub_dt,
                    snippet=_clean_text(item.get("summary") or item.get("snippet") or "")[:350],
                    channel="bocha",
                    category=category_hint,
                )
            )
        return results

    def _fetch_tavily_search(self, query: str, category_hint: str) -> list[NewsItem]:
        """可选：Tavily 新闻搜索 API。"""
        api_key = os.getenv("TAVILY_API_KEY", "").strip()
        if not api_key:
            return []
        clean_q = re.sub(r"\bOR\b", " ", query).strip()
        resp = self.session.post(
            "https://api.tavily.com/search",
            json={
                "api_key": api_key,
                "query": clean_q,
                "topic": "news",
                "days": 2,
                "max_results": 8,
            },
            timeout=self.timeout,
        )
        resp.raise_for_status()
        data = resp.json()
        results: list[NewsItem] = []
        for item in data.get("results", []) or []:
            title = _clean_text(item.get("title", ""))
            link = (item.get("url") or "").strip()
            if not title or not link:
                continue
            pub_raw = item.get("published_date") or ""
            pub_dt = None
            if pub_raw:
                try:
                    dt = email.utils.parsedate_to_datetime(pub_raw)
                    pub_dt = dt.astimezone(self.tz)
                except Exception:
                    pub_dt = _parse_chinese_date(pub_raw, self.tz)
            results.append(
                NewsItem(
                    title=title,
                    url=link,
                    source=urlparse(link).netloc,
                    published_at=pub_dt,
                    snippet=_clean_text(item.get("content", ""))[:350],
                    channel="tavily",
                    category=category_hint,
                )
            )
        return results

    def _filter_and_score(
        self, items: list[NewsItem], target_date: date
    ) -> tuple[list[NewsItem], list[NewsItem]]:
        """按前一日时间窗口过滤，计算人社相关性与AI赋能权重并分类。"""
        grace_hours = int(self.col_cfg.get("grace_hours_next_day", 8))
        lookback_days = int(self.col_cfg.get("fallback_lookback_days", 3))

        # 主窗口：target_date 00:00 ~ 次日 08:00（北京时间）
        win_start = datetime.combine(target_date, time.min, tzinfo=self.tz)
        win_end = datetime.combine(
            target_date + timedelta(days=1), time(hour=grace_hours, minute=0), tzinfo=self.tz
        )
        # 扩展窗口：用于节假日等低新闻量日的兜底补充
        exp_start = win_start - timedelta(days=max(1, lookback_days - 1))

        domain_terms = self.keywords.get("domain_required", [])
        ai_terms = self.keywords.get("ai_and_tech", [])
        policy_terms = self.keywords.get("policy_terms", [])
        practice_terms = self.keywords.get("practice_terms", [])
        auth_sources = self.keywords.get("authoritative_sources", [])
        exclude_terms = self.keywords.get("exclude_title_terms", [])

        primary: list[NewsItem] = []
        expanded: list[NewsItem] = []

        for item in items:
            if not item.title or len(item.title) < 6:
                continue
            if any(_term_in_text(bad, item.title) for bad in exclude_terms):
                continue

            # 时间窗口检查
            if item.published_at is None:
                continue
            in_primary = win_start <= item.published_at <= win_end
            in_expanded = exp_start <= item.published_at < win_start
            if not (in_primary or in_expanded):
                continue

            combined_text = f"{item.title} {item.snippet}"
            matched_domain = [t for t in domain_terms if _term_in_text(t, combined_text)]
            if not matched_domain:
                continue

            matched_ai = [t for t in ai_terms if _term_in_text(t, combined_text)]
            matched_policy = [t for t in policy_terms if _term_in_text(t, combined_text)]
            matched_practice = [t for t in practice_terms if _term_in_text(t, combined_text)]

            # 评分体系：AI/信息化赋能人社最高权重
            score = 10.0
            score += min(len(matched_domain), 4) * 5.0
            if any(_term_in_text(t, item.title) for t in domain_terms):
                score += 8.0

            if matched_ai:
                score += 35.0 + min(len(matched_ai), 4) * 8.0
                if any(_term_in_text(t, item.title) for t in ai_terms):
                    score += 15.0

            if matched_policy:
                score += min(len(matched_policy), 3) * 5.0
            if matched_practice:
                score += min(len(matched_practice), 3) * 4.0

            # 权威信源与官方直采加分
            if item.channel == "official":
                score += 20.0
            elif any(src in item.source or src in item.title for src in auth_sources):
                score += 14.0

            # 轻微降权自媒体疑问标题党（如“公布了吗？”）
            if any(p in item.title for p in ("了吗？", "了吗?", "真的吗", "究竟怎么")):
                score -= 12.0

            # 精确分类：优先识别 AI/信息化赋能案例
            if matched_ai:
                item.category = "ai_cases"
            elif len(matched_policy) >= len(matched_practice) and matched_policy:
                item.category = "policies"
            else:
                item.category = "practices"

            item.score = round(score, 2)
            item.matched_ai_terms = matched_ai[:6]
            item.matched_domain_terms = matched_domain[:6]
            item.is_expanded_window = not in_primary

            if in_primary:
                primary.append(item)
            else:
                expanded.append(item)

        primary.sort(key=lambda x: (x.score, x.published_at or datetime.min.replace(tzinfo=self.tz)), reverse=True)
        expanded.sort(key=lambda x: (x.score, x.published_at or datetime.min.replace(tzinfo=self.tz)), reverse=True)
        return primary, expanded

    def _deduplicate(self, items: list[NewsItem]) -> list[NewsItem]:
        """基于 URL 和标题相似度去重，优先保留高分/权威信源。"""
        kept: list[NewsItem] = []
        seen_urls: set[str] = set()
        seen_titles: list[str] = []

        for item in items:
            c_url = _canonical_url(item.url)
            if c_url in seen_urls:
                continue
            norm_title = _normalize_title_for_dedup(item.title)
            if not norm_title:
                continue

            is_dup = False
            for existing in seen_titles:
                if norm_title == existing:
                    is_dup = True
                    break
                if SequenceMatcher(None, norm_title, existing).ratio() >= 0.72:
                    is_dup = True
                    break
            if is_dup:
                continue

            seen_urls.add(c_url)
            seen_titles.append(norm_title)
            kept.append(item)
        return kept

    def _select_balanced(self, items: list[NewsItem], max_total: int = 35) -> list[NewsItem]:
        """确保 AI 赋能案例、政策速递、各地新做法三板块均衡且 AI 优先。"""
        ai_items = [x for x in items if x.category == "ai_cases"]
        policy_items = [x for x in items if x.category == "policies"]
        practice_items = [x for x in items if x.category == "practices"]

        selected: list[NewsItem] = []
        # 优先分配配额：AI案例最多 14 条，政策最多 11 条，新做法最多 10 条
        selected.extend(ai_items[:14])
        selected.extend(policy_items[:11])
        selected.extend(practice_items[:10])

        # 若有富余配额，从剩余高分条目补齐
        if len(selected) < max_total:
            chosen_urls = {x.url for x in selected}
            for item in items:
                if item.url not in chosen_urls:
                    selected.append(item)
                    chosen_urls.add(item.url)
                if len(selected) >= max_total:
                    break
        return selected[:max_total]

    def _enrich_excerpts(self, items: list[NewsItem]) -> None:
        """为高优先级新闻（非 Google 跳转链接）抓取正文前 450 字以增强摘要深度。"""

        def _fetch_one(item: NewsItem) -> None:
            if "news.google.com" in item.url:
                return
            try:
                resp = self.session.get(item.url, timeout=8)
                if resp.status_code != 200:
                    return
                content_type = resp.headers.get("Content-Type", "")
                if "html" not in content_type.lower():
                    return
                resp.encoding = resp.apparent_encoding or "utf-8"
                soup = BeautifulSoup(resp.text, "html.parser")
                for tag in soup(["script", "style", "nav", "header", "footer", "aside"]):
                    tag.decompose()
                paragraphs = [
                    _clean_text(p.get_text())
                    for p in soup.find_all("p")
                    if len(_clean_text(p.get_text())) >= 25
                ]
                if paragraphs:
                    item.content_excerpt = " ".join(paragraphs[:5])[:500]
            except Exception:
                return

        with concurrent.futures.ThreadPoolExecutor(max_workers=4) as executor:
            list(executor.map(_fetch_one, items))
