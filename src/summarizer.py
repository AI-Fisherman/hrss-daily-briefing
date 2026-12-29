"""大模型早报摘要生成与无 Key 自动降级排版模块。"""

from __future__ import annotations

import logging
import os
from datetime import date, datetime
from typing import Any

import requests

from .models import BriefingReport, NewsItem

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """你是一位资深的全国人力资源和社会保障（人社）领域政策与数字化转型研究专家，负责每日清晨 8:00 为读者撰写《全国人社动态与AI赋能早报》。

写作要求（必须严格遵守）：
1. **严格基于事实**：所有内容必须严格来源于我提供的当日新闻素材，严禁编造政策文号、数据、地区或链接；每条要点必须保留原始信源名称和 Markdown 原文链接 `[来源](URL)`。
2. **突出重点**：
   - 第一板块「🤖 AI与信息化赋能人社案例」是重中之重！对每一条 AI/大模型/数字化/智慧人社案例，尽量提炼出：**【地区/单位】+ 应用场景 + 技术/AI做法 + 服务成效亮点**。
   - 第二板块「📜 人社新政策与法规动态」聚焦人社部及各地新印发或落地的政策（就业、社保、养老、工伤、失业、人才、工资、劳动关系等），提炼核心变化与影响对象。
   - 第三板块「💡 各地人社新做法与服务创新」提炼各地“高效办成一件事”、跨省通办、零工市场、技能培训、欠薪治理等可复制的经验做法。
3. **合并同类项**：若多条素材报道同一事件或同一政策，请合并为一条更完整的深度简讯，不要重复罗列。
4. **排版克制清晰**：适配飞书/钉钉/企业微信及 Markdown 阅读，语言精炼、干货密集、重点加粗，不要写空洞客套话。
5. 若某板块当日素材较少或为空，如实说明“前一日全网暂未监测到新增典型案例/政策”即可，绝不凑数编造。

请严格按以下 Markdown 结构输出：

# 📰 全国人社动态与AI赋能早报（YYYY-MM-DD）

> 覆盖周期：YYYY-MM-DD（前一日）全国人社部门最新动态｜重点聚焦：AI 与信息化赋能人社服务提升

## 📌 今日速览（3条核心看点）
- ...
- ...
- ...

## 🤖 重点聚焦：AI与信息化赋能人社案例
（按重要性排序，每条包含地区/主体、AI或信息化做法、业务场景与成效，附原文链接）

## 📜 政策速递：人社新政策与法规动态
（提炼发文单位/地区、核心举措与受益群体，附原文链接）

## 💡 各地新做法：人社服务创新实践
（提炼创新举措与亮点，附原文链接）

## 🧭 趋势观察与启发
（基于今日监测内容，给出 2-3 条面向人社信息化/业务条线的简短可落地观察）
"""


def _build_user_prompt(target_date: date, items: list[NewsItem], stats: dict[str, Any]) -> str:
    lines = [
        f"早报统计日期（前一日）：{target_date.isoformat()}",
        f"共筛选出 {len(items)} 条高相关人社新闻（其中 AI/信息化相关 {stats.get('ai_cases_count', 0)} 条，政策类 {stats.get('policies_count', 0)} 条，创新做法类 {stats.get('practices_count', 0)} 条）。",
    ]
    if stats.get("used_expanded_window"):
        lines.append("说明：因前一日新闻量较少，已补充少量近48~72小时动态，请在对应条目中注明实际发布日期。")
    lines.append("\n以下是按重要度排序的候选新闻素材：\n")

    cat_label = {
        "ai_cases": "AI与信息化赋能",
        "policies": "政策动态",
        "practices": "各地新做法",
    }
    type_label = {
        "web": "官方Web端",
        "mobile": "官方移动端",
        "media": "媒体报道",
    }
    for idx, item in enumerate(items, start=1):
        excerpt = item.content_excerpt or item.snippet or "（无正文摘录，请依据标题客观呈现）"
        ai_tag = f" | AI关键词: {','.join(item.matched_ai_terms)}" if item.matched_ai_terms else ""
        region_tag = f"【{item.region}】" if item.region else ""
        src_type = type_label.get(item.source_type, "媒体报道")
        lines.append(
            f"[{idx}] 【{cat_label.get(item.category, item.category)}】{region_tag}{item.title}\n"
            f"- 来源：{item.source}（{src_type}） | 发布时间：{item.published_date_str()}{ai_tag}\n"
            f"- 链接：{item.url}\n"
            f"- 摘录：{excerpt}\n"
        )
    return "\n".join(lines)


def _env_or_default(name: str, default: str) -> str:
    val = (os.getenv(name) or "").strip()
    return val if val else default


def _detect_llm_config() -> dict[str, str] | None:
    """自动识别已配置的大模型 API（支持通用 OpenAI 兼容 / Gemini / DeepSeek / 通义千问）。"""
    if (os.getenv("LLM_API_KEY") or "").strip():
        return {
            "provider": "openai-compatible",
            "api_key": os.environ["LLM_API_KEY"].strip(),
            "base_url": _env_or_default("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/"),
            "model": _env_or_default("LLM_MODEL", "gpt-4o-mini"),
        }
    if (os.getenv("GEMINI_API_KEY") or "").strip():
        return {
            "provider": "gemini",
            "api_key": os.environ["GEMINI_API_KEY"].strip(),
            "model": _env_or_default("GEMINI_MODEL", "gemini-2.5-flash"),
        }
    if (os.getenv("DEEPSEEK_API_KEY") or "").strip():
        return {
            "provider": "deepseek",
            "api_key": os.environ["DEEPSEEK_API_KEY"].strip(),
            "base_url": _env_or_default("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1").rstrip("/"),
            "model": _env_or_default("DEEPSEEK_MODEL", "deepseek-chat"),
        }
    if (os.getenv("DASHSCOPE_API_KEY") or "").strip():
        return {
            "provider": "dashscope-qwen",
            "api_key": os.environ["DASHSCOPE_API_KEY"].strip(),
            "base_url": _env_or_default(
                "DASHSCOPE_BASE_URL",
                "https://dashscope.aliyuncs.com/compatible-mode/v1",
            ).rstrip("/"),
            "model": _env_or_default("DASHSCOPE_MODEL", "qwen-plus"),
        }
    return None


def _call_openai_compatible(cfg: dict[str, str], user_prompt: str) -> str:
    url = f"{cfg['base_url']}/chat/completions"
    resp = requests.post(
        url,
        headers={
            "Authorization": f"Bearer {cfg['api_key']}",
            "Content-Type": "application/json",
        },
        json={
            "model": cfg["model"],
            "temperature": 0.3,
            "messages": [
                {"role": "system", "content": SYSTEM_PROMPT},
                {"role": "user", "content": user_prompt},
            ],
        },
        timeout=90,
    )
    resp.raise_for_status()
    data = resp.json()
    return data["choices"][0]["message"]["content"].strip()


def _call_gemini(cfg: dict[str, str], user_prompt: str) -> str:
    model = cfg["model"]
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    resp = requests.post(
        url,
        params={"key": cfg["api_key"]},
        headers={"Content-Type": "application/json"},
        json={
            "systemInstruction": {"parts": [{"text": SYSTEM_PROMPT}]},
            "contents": [{"role": "user", "parts": [{"text": user_prompt}]}],
            "generationConfig": {"temperature": 0.3},
        },
        timeout=90,
    )
    resp.raise_for_status()
    data = resp.json()
    candidates = data.get("candidates") or []
    parts = candidates[0]["content"]["parts"]
    return "".join(p.get("text", "") for p in parts).strip()


def generate_fallback_briefing(
    target_date: date, items: list[NewsItem], stats: dict[str, Any]
) -> str:
    """无大模型 Key 或 API 异常时的纯规则结构化排版兜底。"""
    date_str = target_date.isoformat()
    ai_items = [x for x in items if x.category == "ai_cases"]
    policy_items = [x for x in items if x.category == "policies"]
    practice_items = [x for x in items if x.category == "practices"]
    regions = stats.get("regions_covered") or []
    region_summary = f"｜涉及地区：{'、'.join(regions[:8])}{'等' if len(regions) > 8 else ''}" if regions else ""

    lines: list[str] = [
        f"# 📰 全国人社动态与AI赋能早报（{date_str}）",
        "",
        f"> 覆盖周期：{date_str}（前一日）全国人社部门最新动态｜"
        f"共精选 **{len(items)}** 条（AI/信息化 **{len(ai_items)}** 条 · "
        f"政策 **{len(policy_items)}** 条 · 新做法 **{len(practice_items)}** 条）{region_summary}",
        "",
    ]
    if stats.get("used_expanded_window"):
        lines.append("> ℹ️ 注：前一日全网人社新增信息较少，已自动补充近 48~72 小时重点动态（各条已标注发布时间）。")
        lines.append("")

    # 今日速览
    lines.append("## 📌 今日速览")
    highlights = (ai_items[:2] + policy_items[:1] + practice_items[:1])[:3]
    if highlights:
        for h in highlights:
            reg_prefix = f"【{h.region}】" if h.region else ""
            lines.append(f"- **{reg_prefix}{h.title}**（{h.source}）")
    else:
        lines.append("- 前一日暂未监测到显著新增的全国人社公开报道，请留意官方渠道后续发布。")
    lines.append("")

    type_badge = {"web": "🌐官网", "mobile": "📱移动端", "media": "📰媒体"}

    def _render_section(section_title: str, sec_items: list[NewsItem], empty_hint: str, limit: int) -> None:
        lines.append(f"## {section_title}")
        if not sec_items:
            lines.append(f"- {empty_hint}")
            lines.append("")
            return
        for idx, item in enumerate(sec_items[:limit], start=1):
            tag = ""
            if item.matched_ai_terms:
                tag = f" `{' / '.join(item.matched_ai_terms[:3])}`"
            reg_prefix = f"【{item.region}】" if item.region else ""
            badge = type_badge.get(item.source_type, "📰媒体")
            summary = item.snippet or item.content_excerpt
            summary_line = f"  \n  摘要：{summary[:130]}..." if summary else ""
            lines.append(
                f"{idx}. **{reg_prefix}[{item.title}]({item.url})**{tag}  \n"
                f"   来源：{item.source}（{badge}）｜发布时间：{item.published_date_str()}{summary_line}"
            )
        lines.append("")

    _render_section(
        "🤖 重点聚焦：AI与信息化赋能人社案例",
        ai_items,
        "前一日全网暂未监测到新增 AI/信息化赋能人社专项案例。",
        limit=10,
    )
    _render_section(
        "📜 政策速递：人社新政策与法规动态",
        policy_items,
        "前一日全网暂未监测到新增国家级或省级人社政策文件。",
        limit=8,
    )
    _render_section(
        "💡 各地新做法：人社服务创新实践",
        practice_items,
        "前一日全网暂未监测到新增地方人社服务创新报道。",
        limit=8,
    )

    lines.append("---")
    lines.append(
        "*提示：当前早报由规则聚合模式生成；在 GitHub Secrets 中配置 `GEMINI_API_KEY` / "
        "`DEEPSEEK_API_KEY` / `DASHSCOPE_API_KEY` 或 `LLM_API_KEY` 后，将自动启用 AI 深度提炼与趋势研判。*"
    )
    return "\n".join(lines).strip() + "\n"


def generate_briefing(
    target_date: date,
    generated_at: datetime,
    items: list[NewsItem],
    stats: dict[str, Any],
) -> BriefingReport:
    """生成完整早报：优先使用已配置的大模型 API，未配置或出错时自动降级。"""
    title = f"全国人社动态与AI赋能早报（{target_date.isoformat()}）"
    llm_cfg = _detect_llm_config()

    if not items:
        md = generate_fallback_briefing(target_date, items, stats)
        return BriefingReport(
            target_date=target_date,
            generated_at=generated_at,
            title=title,
            markdown_content=md,
            items=items,
            used_llm=False,
            llm_provider="empty-fallback",
            stats=stats,
        )

    if llm_cfg:
        user_prompt = _build_user_prompt(target_date, items, stats)
        provider_label = f"{llm_cfg['provider']}:{llm_cfg['model']}"
        try:
            logger.info("调用大模型生成早报：%s", provider_label)
            if llm_cfg["provider"] == "gemini":
                content = _call_gemini(llm_cfg, user_prompt)
            else:
                content = _call_openai_compatible(llm_cfg, user_prompt)

            if content and len(content) >= 120:
                return BriefingReport(
                    target_date=target_date,
                    generated_at=generated_at,
                    title=title,
                    markdown_content=content.strip() + "\n",
                    items=items,
                    used_llm=True,
                    llm_provider=provider_label,
                    stats=stats,
                )
            logger.warning("大模型返回内容过短，切换规则兜底排版。")
        except Exception as exc:
            logger.warning("大模型调用失败（%s），自动降级为规则排版兜底：%s", provider_label, exc)
    else:
        logger.info("未检测到 LLM API Key，使用免 Key 规则聚合排版模式。")

    md = generate_fallback_briefing(target_date, items, stats)
    return BriefingReport(
        target_date=target_date,
        generated_at=generated_at,
        title=title,
        markdown_content=md,
        items=items,
        used_llm=False,
        llm_provider="fallback-rules",
        stats=stats,
    )
