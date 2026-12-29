"""核心数据模型定义。"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from datetime import date, datetime
from typing import Any


@dataclass
class NewsItem:
    """单条采集并清洗后的人社新闻条目。"""

    title: str
    url: str
    source: str
    published_at: datetime | None
    snippet: str = ""
    content_excerpt: str = ""
    channel: str = ""  # google_news | bing_news | official_web | official_web_index | official_mobile | custom_rss | bocha | tavily
    region: str = ""  # 全国 | 北京市 | 浙江省 | 深圳市 等
    source_type: str = "media"  # web | mobile | media
    category: str = "practices"  # ai_cases | policies | practices
    score: float = 0.0
    matched_ai_terms: list[str] = field(default_factory=list)
    matched_domain_terms: list[str] = field(default_factory=list)
    is_expanded_window: bool = False

    def published_date_str(self) -> str:
        if not self.published_at:
            return "未知日期"
        return self.published_at.strftime("%Y-%m-%d %H:%M")

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["published_at"] = (
            self.published_at.isoformat() if self.published_at else None
        )
        return data


@dataclass
class BriefingReport:
    """生成的每日人社早报完整对象。"""

    target_date: date
    generated_at: datetime
    title: str
    markdown_content: str
    items: list[NewsItem]
    used_llm: bool
    llm_provider: str = "fallback-rules"
    stats: dict[str, Any] = field(default_factory=dict)

    def to_metadata_dict(self) -> dict[str, Any]:
        return {
            "target_date": self.target_date.isoformat(),
            "generated_at": self.generated_at.isoformat(),
            "title": self.title,
            "used_llm": self.used_llm,
            "llm_provider": self.llm_provider,
            "stats": self.stats,
            "items": [item.to_dict() for item in self.items],
        }
