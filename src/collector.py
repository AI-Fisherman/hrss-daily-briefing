"""多源全国人社新闻采集、全国省市官方Web/移动端聚合、日期筛选、去重与AI赋能加权分类模块。"""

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
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, urljoin, urlparse
from zoneinfo import ZoneInfo

import feedparser
import requests
import yaml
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


def _parse_chinese_date(
    text: str, tz: ZoneInfo, reference_date: date | None = None
) -> datetime | None:
    """从政府网站文本或链接路径中提取日期（支持 YYYY-MM-DD、/t20261228_ 及 [MM-DD]）。"""
    patterns = [
        r"(20\d{2})[-/.年](\d{1,2})[-/.月](\d{1,2})",
        r"/t(20\d{2})(\d{2})(\d{2})_",
        r"/(20\d{2})(\d{2})/(\d{2})",
    ]
    for pat in patterns:
        m = re.search(pat, text)
        if m:
            try:
                y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
                return datetime(y, mo, d, 12, 0, tzinfo=tz)
            except ValueError:
                continue

    # 兼容省厅首页常见的 [12-28] 或 (12-28) 短日期格式
    if reference_date is not None:
        short_m = re.search(r"[\[\(（](\d{1,2})[-/.月](\d{1,2})[\]\)）日]?", text)
        if short_m:
            try:
                mo, d = int(short_m.group(1)), int(short_m.group(2))
                y = reference_date.year
                cand = date(y, mo, d)
                # 跨年保护（例如 1 月 1 日抓到 12 月 31 日）
                if cand > reference_date + timedelta(days=7):
                    cand = date(y - 1, mo, d)
                return datetime(cand.year, cand.month, cand.day, 12, 0, tzinfo=tz)
            except ValueError:
                pass
    return None


def _canonical_url(url: str) -> str:
    try:
        p = urlparse(url.strip())
        return f"{p.scheme}://{p.netloc}{p.path}".rstrip("/")
    except Exception:
        return url.strip()


def _normalize_title_for_dedup(title: str) -> str:
    t = re.sub(r"[【】\[\]（）()《》“”\"'·—\-：:，,。！？!?\s|｜]", "", title)
    return t.lower()


def _chunk_list(seq: list[Any], size: int) -> list[list[Any]]:
    size = max(1, size)
    return [seq[i : i + size] for i in range(0, len(seq), size)]


def load_regional_channels(
    config: dict[str, Any], repo_root: Path | None = None
) -> list[dict[str, Any]]:
    """加载全国省/自治区/直辖市及重点城市官方 Web + 移动端渠道清单。"""
    channels: list[dict[str, Any]] = []
    rel_file = config.get("regional_channels_file", "")
    if rel_file:
        path = Path(rel_file)
        if not path.is_absolute() and repo_root is not None:
            path = repo_root / path
        if path.exists():
            with path.open("r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            for tier_key in ("national", "provincial", "key_cities"):
                for item in data.get(tier_key, []) or []:
                    if item.get("enabled", True):
                        channels.append(item)
        else:
            logger.warning("未找到区域官方渠道配置文件: %s", path)

    # 兼容旧版 official_sources 字段
    legacy = config.get("official_sources", {}) or {}
    for page in legacy.get("mohrss_pages", []) + legacy.get("gov_cn_pages", []):
        channels.append(
            {
                "id": page.get("name", "official"),
                "region": "全国",
                "name": page.get("name", "官方信源"),
                "tier": "national",
                "enabled": True,
                "web": {
                    "url": page["url"],
                    "domain": urlparse(page["url"]).netloc,
                    "news_urls": [page["url"]],
                },
                "mobile": {},
                "category_hint": page.get("category_hint", "policies"),
            }
        )
    return channels


class NewsCollector:
    """全国人社动态多源采集器（全网新闻 + 58个省市官方Web/移动端渠道）。"""

    def __init__(self, config: dict[str, Any], repo_root: Path | None = None) -> None:
        self.config = config
        self.repo_root = repo_root or Path(__file__).resolve().parent.parent
        self.tz = ZoneInfo(config.get("timezone", "Asia/Shanghai"))
        self.col_cfg = config.get("collection", {})
        self.reg_cfg = config.get("regional_collection", {})
        self.timeout = int(self.col_cfg.get("request_timeout", 12))
        self.direct_timeout = int(self.reg_cfg.get("direct_scrape_timeout", 6))
        self.keywords = config.get("keywords", {})
        self.regional_channels = load_regional_channels(config, self.repo_root)
        self._domain_to_channel, self._mobile_to_channel = self._build_channel_indexes()

        self.session = requests.Session()
        adapter = requests.adapters.HTTPAdapter(pool_connections=20, pool_maxsize=20)
        self.session.mount("https://", adapter)
        self.session.mount("http://", adapter)
        self.session.headers.update(DEFAULT_HEADERS)

    def _build_channel_indexes(
        self,
    ) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
        domain_idx: dict[str, dict[str, Any]] = {}
        mobile_idx: dict[str, dict[str, Any]] = {}
        for ch in self.regional_channels:
            web = ch.get("web") or {}
            domain = (web.get("domain") or "").strip().lower()
            if domain:
                domain_idx[domain] = ch
            mobile = ch.get("mobile") or {}
            wechat = (mobile.get("wechat_official") or "").strip()
            if wechat:
                mobile_idx[wechat] = ch
        return domain_idx, mobile_idx

    def _infer_region_and_type(self, item: NewsItem) -> None:
        """基于域名、信源名称与标题自动标注地区归属与 Web/移动端渠道类型。"""
        netloc = urlparse(item.url).netloc.lower()
        source_lower = item.source.lower()

        if not item.region:
            for domain, ch in self._domain_to_channel.items():
                if domain and (domain in netloc or domain in source_lower):
                    item.region = ch.get("region", "")
                    if item.source_type == "media":
                        item.source_type = "web"
                    break

        if not item.region:
            combined = f"{item.source} {item.title}"
            for wechat, ch in self._mobile_to_channel.items():
                if wechat and wechat in combined:
                    item.region = ch.get("region", "")
                    if item.channel in ("official_mobile", "custom_rss") or wechat in item.source:
                        item.source_type = "mobile"
                    break

        if not item.region:
            for ch in self.regional_channels:
                reg = ch.get("region", "")
                short_reg = re.sub(r"(省|市|壮族自治区|回族自治区|维吾尔自治区|自治区)$", "", reg)
                if short_reg and len(short_reg) >= 2 and short_reg in item.title:
                    item.region = reg
                    break

    def collect(self, target_date: date) -> tuple[list[NewsItem], dict[str, Any]]:
        """执行全网采集 + 全国省市官方Web/移动端多通道并发采集、筛选、去重与摘录。"""
        raw_items: list[NewsItem] = []
        channel_counts: dict[str, int] = {}

        tasks: list[tuple[str, Any, tuple[Any, ...]]] = []
        queries_cfg: dict[str, list[str]] = self.config.get("search_queries", {})
        bing_cfg: dict[str, list[str]] = self.config.get("bing_queries", {}) or queries_cfg

        # 1. 全网专题检索（Google News RSS + Bing News RSS）
        for cat_hint, query_list in queries_cfg.items():
            for q in query_list:
                tasks.append(
                    ("google_news", self._fetch_google_news_rss, (q, cat_hint, "google_news", "media"))
                )
        for cat_hint, query_list in bing_cfg.items():
            for q in query_list:
                tasks.append(("bing_news", self._fetch_bing_news_rss, (q, cat_hint)))

        # 2. 全国各省/自治区/直辖市 + 重点城市官方 Web 端（site: 批量定向检索 + 官网容错直采）
        if self.regional_channels:
            if self.reg_cfg.get("enable_web_site_queries", True):
                domains = [
                    (ch.get("web") or {}).get("domain", "").strip()
                    for ch in self.regional_channels
                    if (ch.get("web") or {}).get("domain", "").strip()
                ]
                # 排除泛域名 www.gov.cn / xiongan.gov.cn 混入无过滤的 site 批量查询，单独加人社关键词限定
                generic_domains = {"www.gov.cn", "xiongan.gov.cn"}
                hrss_domains = [d for d in domains if d not in generic_domains]
                batch_size = int(self.reg_cfg.get("web_site_batch_size", 6))
                for batch in _chunk_list(hrss_domains, batch_size):
                    site_expr = " OR ".join(f"site:{d}" for d in batch)
                    tasks.append(
                        (
                            "official_web_index",
                            self._fetch_google_news_rss,
                            (f"({site_expr})", "policies", "official_web_index", "web"),
                        )
                    )
                for gdom in generic_domains:
                    if gdom in domains:
                        tasks.append(
                            (
                                "official_web_index",
                                self._fetch_google_news_rss,
                                (f"site:{gdom} (人社 OR 社保 OR 就业 OR 养老)", "policies", "official_web_index", "web"),
                            )
                        )

            if self.reg_cfg.get("enable_direct_web_scrape", True):
                for ch in self.regional_channels:
                    web = ch.get("web") or {}
                    urls = list(web.get("news_urls") or [])
                    if not urls and web.get("url"):
                        urls = [web["url"]]
                    for page_url in urls:
                        tasks.append(
                            (
                                "official_web",
                                self._fetch_official_page,
                                (
                                    {
                                        "name": ch.get("name", "官方门户"),
                                        "url": page_url,
                                        "region": ch.get("region", ""),
                                        "category_hint": ch.get("category_hint", "policies"),
                                    },
                                    target_date,
                                ),
                            )
                        )

            # 3. 移动端官方政务新媒体定向检索（微信公众号 / 政务 App / 微博）
            if self.reg_cfg.get("enable_mobile_media_queries", True):
                mobile_names = [
                    (ch.get("mobile") or {}).get("wechat_official", "").strip()
                    for ch in self.regional_channels
                    if (ch.get("mobile") or {}).get("wechat_official", "").strip()
                ]
                # 排除泛称“中国政府网”以免拉入非人社政务号内容
                hrss_mobile_names = [m for m in mobile_names if m != "中国政府网"]
                m_batch_size = int(self.reg_cfg.get("mobile_media_batch_size", 6))
                for batch in _chunk_list(hrss_mobile_names, m_batch_size):
                    or_expr = " OR ".join(f'"{name}"' for name in batch)
                    tasks.append(
                        (
                            "official_mobile",
                            self._fetch_google_news_rss,
                            (f"({or_expr})", "practices", "official_mobile", "mobile"),
                        )
                    )

            # 4. 移动端 RSS 直连（当用户在 regional_channels.yaml 填入 mobile.rss_url 时自动抓取）
            if self.reg_cfg.get("enable_mobile_rss_feeds", True):
                rsshub_base = os.getenv("RSSHUB_BASE_URL", "").strip().rstrip("/")
                for ch in self.regional_channels:
                    mobile = ch.get("mobile") or {}
                    rss_url = (mobile.get("rss_url") or "").strip()
                    if not rss_url and rsshub_base and mobile.get("rsshub_route"):
                        rss_url = f"{rsshub_base}/{mobile['rsshub_route'].lstrip('/')}"
                    if rss_url:
                        tasks.append(
                            (
                                "official_mobile_rss",
                                self._fetch_custom_rss,
                                (
                                    {
                                        "name": mobile.get("wechat_official") or ch.get("name", "官方移动端"),
                                        "url": rss_url,
                                        "region": ch.get("region", ""),
                                        "source_type": "mobile",
                                        "category_hint": ch.get("category_hint", "practices"),
                                    },
                                ),
                            )
                        )

        # 5. 用户在 sources.yaml 中额外追加的自定义 RSS/Atom 源
        for feed_cfg in self.config.get("custom_rss_feeds", []) or []:
            if feed_cfg and feed_cfg.get("url"):
                tasks.append(("custom_rss", self._fetch_custom_rss, (feed_cfg,)))

        # 6. 可选增强搜索 API（博查 / Tavily，支持检索微信公众号与全网新闻）
        if os.getenv("BOCHA_API_KEY"):
            for cat_hint, query_list in queries_cfg.items():
                for q in query_list[:2]:
                    tasks.append(("bocha", self._fetch_bocha_search, (q, cat_hint)))
            # 博查额外定向检索微信公众号人社 AI 与政策动态
            tasks.append(
                ("bocha", self._fetch_bocha_search, ("人社 人工智能 大模型 微信公众号", "ai_cases"))
            )
            tasks.append(
                ("bocha", self._fetch_bocha_search, ("人社厅 人社局 最新政策 公众号", "policies"))
            )

        if os.getenv("TAVILY_API_KEY"):
            for cat_hint, query_list in queries_cfg.items():
                for q in query_list[:2]:
                    tasks.append(("tavily", self._fetch_tavily_search, (q, cat_hint)))

        logger.info(
            "启动并发采集，已加载 %d 个省市官方渠道，共 %d 个采集任务...",
            len(self.regional_channels),
            len(tasks),
        )
        with concurrent.futures.ThreadPoolExecutor(max_workers=12) as executor:
            future_map = {executor.submit(fn, *args): ch for ch, fn, args in tasks}
            for future in concurrent.futures.as_completed(future_map):
                ch = future_map[future]
                try:
                    items = future.result()
                    raw_items.extend(items)
                    channel_counts[ch] = channel_counts.get(ch, 0) + len(items)
                except Exception as exc:
                    logger.debug("通道 %s 采集任务跳过: %s", ch, exc)

        logger.info(
            "原始采集完成，共获取 %d 条候选新闻。分通道统计: %s",
            len(raw_items),
            channel_counts,
        )

        # 过滤、归属标注、打分、分类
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

        regions_covered = sorted({x.region for x in selected if x.region})
        stats = {
            "configured_official_channels": len(self.regional_channels),
            "raw_collected": len(raw_items),
            "channel_counts": channel_counts,
            "primary_window_count": len(primary_dedup),
            "selected_count": len(selected),
            "used_expanded_window": used_expanded,
            "ai_cases_count": sum(1 for x in selected if x.category == "ai_cases"),
            "policies_count": sum(1 for x in selected if x.category == "policies"),
            "practices_count": sum(1 for x in selected if x.category == "practices"),
            "web_official_count": sum(1 for x in selected if x.source_type == "web"),
            "mobile_official_count": sum(1 for x in selected if x.source_type == "mobile"),
            "regions_covered": regions_covered,
        }
        return selected, stats

    def _fetch_google_news_rss(
        self,
        query: str,
        category_hint: str,
        channel_name: str = "google_news",
        source_type: str = "media",
    ) -> list[NewsItem]:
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
                    channel=channel_name,
                    source_type=source_type,
                    category=category_hint,
                )
            )
        return results

    def _fetch_bing_news_rss(self, query: str, category_hint: str) -> list[NewsItem]:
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
                or (
                    entry.get("source", {}).get("title")
                    if isinstance(entry.get("source"), dict)
                    else ""
                )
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
                    source_type="media",
                    category=category_hint,
                )
            )
        return results

    def _fetch_official_page(
        self, page_cfg: dict[str, Any], target_date: date
    ) -> list[NewsItem]:
        """直采各级人社部门官方 Web 门户，短超时容错跳过海外访问受限站点。"""
        url = page_cfg["url"]
        name = page_cfg.get("name", "官方门户")
        region = page_cfg.get("region", "")
        category_hint = page_cfg.get("category_hint", "policies")
        try:
            resp = self.session.get(url, timeout=(4, self.direct_timeout))
            resp.raise_for_status()
            resp.encoding = resp.apparent_encoding or "utf-8"
        except Exception:
            return []

        soup = BeautifulSoup(resp.text, "html.parser")
        results: list[NewsItem] = []
        seen_hrefs: set[str] = set()

        for a in soup.find_all("a", href=True):
            raw_title = _clean_text(a.get("title") or a.get_text())
            title = re.sub(r"\s*[\[\(（]?20\d{2}[-/.年]\d{1,2}[-/.月]\d{1,2}[日\]\)）]?\s*$", "", raw_title).strip()
            if len(title) < 8 or len(title) > 95:
                continue
            full_url = urljoin(url, a["href"].strip())
            if full_url in seen_hrefs or not full_url.startswith("http"):
                continue
            seen_hrefs.add(full_url)

            parent_text = _clean_text(a.parent.get_text(" ", strip=True)) if a.parent else ""
            # 优先使用文章自身链接或标题中的精确日期，避免误读父容器里其他条目的日期
            pub_dt = (
                _parse_chinese_date(full_url, self.tz, target_date)
                or _parse_chinese_date(raw_title, self.tz, target_date)
                or _parse_chinese_date(parent_text, self.tz, target_date)
            )
            if not pub_dt:
                continue

            results.append(
                NewsItem(
                    title=title,
                    url=full_url,
                    source=name,
                    published_at=pub_dt,
                    snippet="",
                    channel="official_web",
                    region=region,
                    source_type="web",
                    category=category_hint,
                )
            )
            if len(results) >= 25:
                break
        return results

    def _fetch_custom_rss(self, feed_cfg: dict[str, Any]) -> list[NewsItem]:
        url = feed_cfg["url"]
        name = feed_cfg.get("name", "自定义订阅")
        region = feed_cfg.get("region", "")
        source_type = feed_cfg.get("source_type", "mobile")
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
                    region=region,
                    source_type=source_type,
                    category=category_hint,
                )
            )
        return results

    def _fetch_bocha_search(self, query: str, category_hint: str) -> list[NewsItem]:
        """可选：博查中文全网搜索 API（含微信公众号与地方官网索引）。"""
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
            src_type = "mobile" if "mp.weixin.qq.com" in link else ("web" if ".gov.cn" in link else "media")
            results.append(
                NewsItem(
                    title=title,
                    url=link,
                    source=_clean_text(item.get("siteName", "")) or urlparse(link).netloc,
                    published_at=pub_dt,
                    snippet=_clean_text(item.get("summary") or item.get("snippet") or "")[:350],
                    channel="bocha",
                    source_type=src_type,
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
            src_type = "web" if ".gov.cn" in link else "media"
            results.append(
                NewsItem(
                    title=title,
                    url=link,
                    source=urlparse(link).netloc,
                    published_at=pub_dt,
                    snippet=_clean_text(item.get("content", ""))[:350],
                    channel="tavily",
                    source_type=src_type,
                    category=category_hint,
                )
            )
        return results

    def _filter_and_score(
        self, items: list[NewsItem], target_date: date
    ) -> tuple[list[NewsItem], list[NewsItem]]:
        """按前一日时间窗口过滤，计算人社相关性、官方渠道权威度与AI赋能权重并分类。"""
        grace_hours = int(self.col_cfg.get("grace_hours_next_day", 8))
        lookback_days = int(self.col_cfg.get("fallback_lookback_days", 3))

        win_start = datetime.combine(target_date, time.min, tzinfo=self.tz)
        win_end = datetime.combine(
            target_date + timedelta(days=1), time(hour=grace_hours, minute=0), tzinfo=self.tz
        )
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

            if item.published_at is None:
                continue
            in_primary = win_start <= item.published_at <= win_end
            in_expanded = exp_start <= item.published_at < win_start
            if not (in_primary or in_expanded):
                continue

            self._infer_region_and_type(item)

            combined_text = f"{item.title} {item.snippet} {item.source}"
            matched_domain = [t for t in domain_terms if _term_in_text(t, combined_text)]
            # 官方人社直采频道（非泛政府门户）默认具备人社领域属性，但仍过滤纯时政转载
            is_official_hrss = item.channel in ("official_web", "official_web_index", "official_mobile", "official_mobile_rss")
            if not matched_domain:
                if is_official_hrss and any(_term_in_text(t, item.title) for t in ("补贴", "职称", "技能", "招聘", "档案", "工伤", "退休", "创业", "劳务")):
                    matched_domain = ["人社"]
                else:
                    continue

            matched_ai = [t for t in ai_terms if _term_in_text(t, f"{item.title} {item.snippet}")]
            matched_policy = [t for t in policy_terms if _term_in_text(t, f"{item.title} {item.snippet}")]
            matched_practice = [t for t in practice_terms if _term_in_text(t, f"{item.title} {item.snippet}")]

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

            # 官方 Web / 移动端渠道与权威媒体加权
            if item.channel in ("official_web", "official_web_index"):
                score += 20.0
            elif item.channel in ("official_mobile", "official_mobile_rss"):
                score += 16.0
            elif any(src in item.source or src in item.title for src in auth_sources):
                score += 14.0

            # 轻微降权自媒体疑问标题党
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

        primary.sort(
            key=lambda x: (x.score, x.published_at or datetime.min.replace(tzinfo=self.tz)),
            reverse=True,
        )
        expanded.sort(
            key=lambda x: (x.score, x.published_at or datetime.min.replace(tzinfo=self.tz)),
            reverse=True,
        )
        return primary, expanded

    def _deduplicate(self, items: list[NewsItem]) -> list[NewsItem]:
        """基于 URL 和标题相似度去重，优先保留高分/官方一手信源。"""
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
        """确保 AI 赋能案例、政策速递、各地新做法三板块均衡，且单个省市不刷屏。"""

        def _take_diverse(pool: list[NewsItem], limit: int, max_per_region: int = 3) -> list[NewsItem]:
            picked: list[NewsItem] = []
            reg_counts: dict[str, int] = {}
            for x in pool:
                if x.region:
                    if reg_counts.get(x.region, 0) >= max_per_region:
                        continue
                    reg_counts[x.region] = reg_counts.get(x.region, 0) + 1
                picked.append(x)
                if len(picked) >= limit:
                    break
            return picked

        ai_items = [x for x in items if x.category == "ai_cases"]
        policy_items = [x for x in items if x.category == "policies"]
        practice_items = [x for x in items if x.category == "practices"]

        selected: list[NewsItem] = []
        selected.extend(_take_diverse(ai_items, limit=14, max_per_region=3))
        selected.extend(_take_diverse(policy_items, limit=11, max_per_region=3))
        selected.extend(_take_diverse(practice_items, limit=10, max_per_region=3))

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
        """为高优先级新闻（非 Google 跳转链接）抓取正文前 500 字以增强摘要深度。"""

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
