"""飞书 / 钉钉 / 企业微信群机器人多渠道推送模块。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import logging
import os
import re
import time
from typing import Any
from urllib.parse import quote_plus

import requests

from .models import BriefingReport

logger = logging.getLogger(__name__)


def split_markdown_by_bytes(text: str, max_bytes: int = 3800) -> list[str]:
    """按 UTF-8 字节上限安全切分 Markdown（兼容企业微信 4096 字节硬限制）。"""
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]

    chunks: list[str] = []
    current_lines: list[str] = []
    current_bytes = 0

    for line in text.splitlines(keepends=True):
        line_bytes = len(line.encode("utf-8"))
        if line_bytes > max_bytes:
            # 极端超长单行，按字符安全切片
            if current_lines:
                chunks.append("".join(current_lines).strip())
                current_lines = []
                current_bytes = 0
            buf = ""
            for ch in line:
                if len((buf + ch).encode("utf-8")) > max_bytes:
                    chunks.append(buf.strip())
                    buf = ch
                else:
                    buf += ch
            if buf.strip():
                current_lines = [buf]
                current_bytes = len(buf.encode("utf-8"))
            continue

        if current_bytes + line_bytes > max_bytes and current_lines:
            chunks.append("".join(current_lines).strip())
            current_lines = [line]
            current_bytes = line_bytes
        else:
            current_lines.append(line)
            current_bytes += line_bytes

    if current_lines:
        chunks.append("".join(current_lines).strip())
    return [c for c in chunks if c]


def _format_for_feishu_card(markdown_text: str) -> str:
    """将标准 Markdown 调整为飞书卡片渲染更友好的格式。"""
    lines: list[str] = []
    for line in markdown_text.splitlines():
        # 去掉一级标题（已显示在卡片 Header 中）
        if line.startswith("# "):
            continue
        # 将二级/三级标题转为粗体段落，避免旧版飞书客户端原样显示 # 号
        if line.startswith("## "):
            lines.append(f"\n**{line[3:].strip()}**")
        elif line.startswith("### "):
            lines.append(f"**{line[4:].strip()}**")
        else:
            lines.append(line)
    body = "\n".join(lines).strip()
    # 飞书卡片 markdown 元素控制在安全长度内
    if len(body) > 9500:
        body = body[:9400] + "\n\n...（内容较长，请点击下方按钮查看完整归档早报）"
    return body


def _feishu_sign(timestamp: str, secret: str) -> str:
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        string_to_sign.encode("utf-8"), digestmod=hashlib.sha256
    ).digest()
    return base64.b64encode(hmac_code).decode("utf-8")


def _dingtalk_signed_url(webhook_url: str, secret: str) -> str:
    timestamp = str(round(time.time() * 1000))
    string_to_sign = f"{timestamp}\n{secret}"
    hmac_code = hmac.new(
        secret.encode("utf-8"),
        string_to_sign.encode("utf-8"),
        digestmod=hashlib.sha256,
    ).digest()
    sign = quote_plus(base64.b64encode(hmac_code))
    sep = "&" if "?" in webhook_url else "?"
    return f"{webhook_url}{sep}timestamp={timestamp}&sign={sign}"


def build_feishu_payload(
    report: BriefingReport, archive_url: str = "", secret: str = ""
) -> dict[str, Any]:
    body = _format_for_feishu_card(report.markdown_content)
    elements: list[dict[str, Any]] = [
        {"tag": "markdown", "content": body},
        {"tag": "hr"},
        {
            "tag": "note",
            "elements": [
                {
                    "tag": "plain_text",
                    "content": (
                        f"生成时间：{report.generated_at.strftime('%Y-%m-%d %H:%M')} (CST)｜"
                        f"模式：{'AI深度提炼' if report.used_llm else '规则聚合'}"
                    ),
                }
            ],
        },
    ]
    if archive_url:
        elements.append(
            {
                "tag": "action",
                "actions": [
                    {
                        "tag": "button",
                        "text": {"tag": "plain_text", "content": "📖 查看 GitHub 完整早报归档"},
                        "type": "primary",
                        "url": archive_url,
                    }
                ],
            }
        )

    payload: dict[str, Any] = {
        "msg_type": "interactive",
        "card": {
            "config": {"wide_screen_mode": True},
            "header": {
                "template": "blue",
                "title": {
                    "tag": "plain_text",
                    "content": f"📰 {report.title}",
                },
            },
            "elements": elements,
        },
    }
    if secret:
        ts = str(int(time.time()))
        payload["timestamp"] = ts
        payload["sign"] = _feishu_sign(ts, secret)
    return payload


def send_feishu(
    webhook_url: str, report: BriefingReport, archive_url: str = "", secret: str = ""
) -> None:
    payload = build_feishu_payload(report, archive_url=archive_url, secret=secret)
    resp = requests.post(webhook_url, json=payload, timeout=15)
    resp.raise_for_status()
    data = resp.json()
    code = data.get("code", data.get("StatusCode", 0))
    if code != 0:
        raise RuntimeError(f"飞书推送返回错误: {data}")
    logger.info("飞书机器人推送成功。")


def send_dingtalk(
    webhook_url: str, report: BriefingReport, archive_url: str = "", secret: str = ""
) -> None:
    target_url = _dingtalk_signed_url(webhook_url, secret) if secret else webhook_url
    content = report.markdown_content.strip()
    if archive_url:
        content += f"\n\n---\n📖 [查看 GitHub 完整归档早报]({archive_url})"
    # 钉钉 Markdown 单条消息上限约 20000 字节
    chunks = split_markdown_by_bytes(content, max_bytes=16000)
    total = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        title = report.title if total == 1 else f"{report.title} ({idx}/{total})"
        payload = {
            "msgtype": "markdown",
            "markdown": {
                "title": title,
                "text": chunk,
            },
        }
        resp = requests.post(target_url, json=payload, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"钉钉推送返回错误: {data}")
        if idx < total:
            time.sleep(0.5)
    logger.info("钉钉机器人推送成功（共 %d 条消息）。", total)


def send_wecom(
    webhook_url: str, report: BriefingReport, archive_url: str = ""
) -> None:
    content = report.markdown_content.strip()
    # 企业微信不支持二级以上的部分复杂语法或一级标题过长，精简优化
    content = re.sub(r"^#\s+", "## ", content, flags=re.MULTILINE)
    if archive_url:
        content += f"\n\n📖 [查看完整归档早报]({archive_url})"

    chunks = split_markdown_by_bytes(content, max_bytes=3750)
    total = len(chunks)
    for idx, chunk in enumerate(chunks, start=1):
        prefix = f"**【{report.target_date.isoformat()} 人社早报 {idx}/{total}】**\n" if total > 1 else ""
        payload = {
            "msgtype": "markdown",
            "markdown": {"content": prefix + chunk},
        }
        resp = requests.post(webhook_url, json=payload, timeout=15)
        resp.raise_for_status()
        data = resp.json()
        if data.get("errcode", 0) != 0:
            raise RuntimeError(f"企业微信推送返回错误: {data}")
        if idx < total:
            time.sleep(0.6)
    logger.info("企业微信机器人推送成功（共 %d 条消息）。", total)


def dispatch_notifications(
    report: BriefingReport, archive_url: str = "", dry_run: bool = False
) -> dict[str, str]:
    """根据环境变量自动向已配置的飞书/钉钉/企业微信机器人发送早报。"""
    results: dict[str, str] = {}

    feishu_url = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    feishu_secret = os.getenv("FEISHU_SECRET", "").strip()
    dingtalk_url = os.getenv("DINGTALK_WEBHOOK_URL", "").strip()
    dingtalk_secret = os.getenv("DINGTALK_SECRET", "").strip()
    wecom_url = os.getenv("WECOM_WEBHOOK_URL", "").strip()

    configured = [
        name
        for name, url in (
            ("feishu", feishu_url),
            ("dingtalk", dingtalk_url),
            ("wecom", wecom_url),
        )
        if url
    ]

    if not configured:
        logger.warning(
            "未检测到任何群机器人 Webhook（FEISHU_WEBHOOK_URL / DINGTALK_WEBHOOK_URL / WECOM_WEBHOOK_URL），"
            "已跳过推送，仅完成仓库归档。"
        )
        return {"status": "skipped_no_webhook"}

    if dry_run:
        logger.info("[dry-run] 检测到已配置推送渠道：%s，跳过实际网络发送。", ", ".join(configured))
        return {ch: "dry_run" for ch in configured}

    if feishu_url:
        try:
            send_feishu(feishu_url, report, archive_url=archive_url, secret=feishu_secret)
            results["feishu"] = "ok"
        except Exception as exc:
            logger.error("飞书推送失败: %s", exc)
            results["feishu"] = f"error: {exc}"

    if dingtalk_url:
        try:
            send_dingtalk(dingtalk_url, report, archive_url=archive_url, secret=dingtalk_secret)
            results["dingtalk"] = "ok"
        except Exception as exc:
            logger.error("钉钉推送失败: %s", exc)
            results["dingtalk"] = f"error: {exc}"

    if wecom_url:
        try:
            send_wecom(wecom_url, report, archive_url=archive_url)
            results["wecom"] = "ok"
        except Exception as exc:
            logger.error("企业微信推送失败: %s", exc)
            results["wecom"] = f"error: {exc}"

    return results
