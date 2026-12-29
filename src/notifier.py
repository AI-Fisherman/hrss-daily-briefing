"""邮件（SMTP HTML/纯文本）及群机器人多渠道推送模块。"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import logging
import os
import re
import smtplib
import ssl
import time
from email.header import Header
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from email.utils import formataddr, formatdate, make_msgid
from typing import Any
from urllib.parse import quote_plus

import requests

from .archiver import _markdown_to_simple_html
from .models import BriefingReport

logger = logging.getLogger(__name__)

# 常见发件邮箱域名 -> (SMTP服务器, 端口, 是否使用SSL直连)
SMTP_PRESETS: dict[str, tuple[str, int, bool]] = {
    "qq.com": ("smtp.qq.com", 465, True),
    "foxmail.com": ("smtp.qq.com", 465, True),
    "163.com": ("smtp.163.com", 465, True),
    "126.com": ("smtp.126.com", 465, True),
    "yeah.net": ("smtp.yeah.net", 465, True),
    "gmail.com": ("smtp.gmail.com", 465, True),
    "googlemail.com": ("smtp.gmail.com", 465, True),
    "139.com": ("smtp.139.com", 465, True),
    "sina.com": ("smtp.sina.com", 465, True),
    "sina.cn": ("smtp.sina.cn", 465, True),
    "sohu.com": ("smtp.sohu.com", 465, True),
    "aliyun.com": ("smtp.aliyun.com", 465, True),
    "outlook.com": ("smtp.office365.com", 587, False),
    "hotmail.com": ("smtp.office365.com", 587, False),
    "live.com": ("smtp.office365.com", 587, False),
    "exmail.qq.com": ("smtp.exmail.qq.com", 465, True),
    "feishu.cn": ("smtp.feishu.cn", 465, True),
}


def resolve_smtp_config(
    smtp_user: str, smtp_host: str = "", smtp_port: str = ""
) -> tuple[str, int, bool]:
    """根据发件邮箱域名自动推断 SMTP 服务器与端口，也支持显式指定覆盖。"""
    host = smtp_host.strip()
    port_raw = str(smtp_port).strip()

    if host:
        port = int(port_raw) if port_raw.isdigit() else 465
        use_ssl = port == 465
        return host, port, use_ssl

    domain = smtp_user.split("@", 1)[1].strip().lower() if "@" in smtp_user else ""
    if domain in SMTP_PRESETS:
        preset_host, preset_port, preset_ssl = SMTP_PRESETS[domain]
        if port_raw.isdigit():
            port = int(port_raw)
            return preset_host, port, port == 465
        return preset_host, preset_port, preset_ssl

    # 企业邮箱兜底猜测 smtp.<domain>:465（建议在环境变量中显式填写 SMTP_HOST）
    if domain:
        port = int(port_raw) if port_raw.isdigit() else 465
        return f"smtp.{domain}", port, port == 465

    raise ValueError("无法识别 SMTP 服务器地址，请配置 SMTP_HOST。")


def parse_email_recipients(raw_recipients: str) -> list[str]:
    """解析逗号、分号或空白分隔的收件邮箱列表。"""
    parts = re.split(r"[,;，；\s]+", raw_recipients.strip())
    return [p.strip() for p in parts if p.strip() and "@" in p]


def render_email_html(report: BriefingReport, archive_url: str = "") -> str:
    """渲染适配桌面与手机邮件客户端的精排 HTML 邮件正文。"""
    body_html = _markdown_to_simple_html(report.markdown_content)
    # 针对主流邮件客户端补充内联样式，确保 Outlook / 网易 / QQ / Foxmail 样式稳定
    body_html = (
        body_html.replace(
            "<h1>",
            '<h1 style="font-size:21px;line-height:1.4;color:#0f172a;margin:0 0 14px 0;">',
        )
        .replace(
            "<h2>",
            '<h2 style="font-size:16px;line-height:1.4;color:#1e3a8a;margin:24px 0 10px 0;'
            'padding-bottom:6px;border-bottom:2px solid #dbeafe;">',
        )
        .replace(
            "<h3>",
            '<h3 style="font-size:15px;color:#1e40af;margin:16px 0 8px 0;">',
        )
        .replace(
            "<blockquote>",
            '<blockquote style="margin:12px 0 18px 0;padding:10px 14px;background:#eff6ff;'
            'border-left:4px solid #2563eb;border-radius:4px;color:#1e40af;font-size:13px;">',
        )
        .replace("<ul>", '<ul style="padding-left:20px;margin:8px 0 14px 0;">')
        .replace("<ol>", '<ol style="padding-left:20px;margin:8px 0 14px 0;">')
        .replace("<li>", '<li style="margin-bottom:10px;line-height:1.7;">')
        .replace(
            "<code>",
            '<code style="background:#eff6ff;color:#1d4ed8;padding:1px 6px;border-radius:4px;font-size:12px;">',
        )
        .replace("<a ", '<a style="color:#1d4ed8;text-decoration:none;" ')
    )

    archive_btn = ""
    if archive_url:
        safe_url = html.escape(archive_url, quote=True)
        archive_btn = (
            '<div style="margin-top:22px;text-align:center;">'
            f'<a href="{safe_url}" target="_blank" '
            'style="display:inline-block;padding:10px 22px;background:#1d4ed8;color:#ffffff;'
            'text-decoration:none;border-radius:6px;font-size:14px;font-weight:600;">'
            "📖 查看 GitHub 完整早报与历史归档"
            "</a></div>"
        )

    mode_text = "AI 深度提炼" if report.used_llm else "多源规则聚合"
    gen_time = report.generated_at.strftime("%Y-%m-%d %H:%M")

    return f"""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8" /></head>
<body style="margin:0;padding:18px 10px;background-color:#f3f6fb;font-family:-apple-system,BlinkMacSystemFont,'PingFang SC','Microsoft YaHei',sans-serif;color:#1f2937;">
  <div style="max-width:740px;margin:0 auto;background:#ffffff;border:1px solid #e5e7eb;border-radius:10px;overflow:hidden;">
    <div style="background:linear-gradient(135deg,#1e3a8a,#2563eb);padding:20px 26px;color:#ffffff;">
      <div style="font-size:12px;opacity:0.88;letter-spacing:0.5px;">每日 08:00 云端自动送达 · 全国人社情报追踪</div>
      <div style="font-size:20px;font-weight:700;margin-top:6px;">📰 {html.escape(report.title)}</div>
    </div>
    <div style="padding:24px 26px;font-size:14px;line-height:1.75;color:#1f2937;">
      {body_html}
      {archive_btn}
    </div>
    <div style="padding:14px 26px;background:#f8fafc;border-top:1px solid #e5e7eb;font-size:12px;color:#64748b;text-align:center;">
      生成时间：{gen_time} (北京时间) ｜ 摘要模式：{mode_text} ｜ 覆盖全国 58 个省市人社官方渠道及全网动态
    </div>
  </div>
</body>
</html>"""


def build_email_message(
    report: BriefingReport,
    smtp_user: str,
    recipients: list[str],
    archive_url: str = "",
    from_name: str = "全国人社AI早报",
) -> MIMEMultipart:
    """构造同时包含纯文本与 HTML 版本的标准 MIME 邮件对象（含完整 RFC 5322 头部适配 163/企业邮箱）。"""
    msg = MIMEMultipart("alternative")
    msg["Subject"] = Header(report.title, "utf-8").encode()
    msg["From"] = formataddr((Header(from_name, "utf-8").encode(), smtp_user))
    msg["To"] = ", ".join(recipients)
    msg["Date"] = formatdate(localtime=True)
    domain = smtp_user.split("@", 1)[1].strip() if "@" in smtp_user else None
    msg["Message-ID"] = make_msgid(domain=domain)

    plain_text = report.markdown_content.strip()
    if archive_url:
        plain_text += f"\n\n完整归档链接：{archive_url}\n"

    html_content = render_email_html(report, archive_url=archive_url)
    msg.attach(MIMEText(plain_text, "plain", "utf-8"))
    msg.attach(MIMEText(html_content, "html", "utf-8"))
    return msg


AUTH_CODE_DOMAINS = {"gmail.com", "googlemail.com", "qq.com", "foxmail.com", "163.com", "126.com"}


def _normalize_smtp_password(smtp_user: str, smtp_password: str) -> str:
    """去除 Gmail 应用专用密码（xxxx xxxx xxxx xxxx）及 QQ/163 授权码中误复制的空格。"""
    domain = smtp_user.split("@", 1)[1].strip().lower() if "@" in smtp_user else ""
    if domain in AUTH_CODE_DOMAINS:
        return re.sub(r"\s+", "", smtp_password)
    return smtp_password.strip()


def _smtp_authenticate(server: smtplib.SMTP, smtp_user: str, smtp_password: str) -> None:
    """显式执行 SMTP 认证，防止 smtplib 二次尝试在已断连 socket 上掩盖真实 535 错误。"""
    advertised = (server.esmtp_features.get("auth") or "").upper().split()
    logger.info("SMTP 服务端支持的认证方式: %s", advertised or ["(未声明)"])

    if not advertised:
        server.login(smtp_user, smtp_password)
        return

    server.user = smtp_user
    server.password = smtp_password
    # 优先顺序：PLAIN -> LOGIN（若第一种返回明确 5xx 认证拒绝，立即抛出真实错误，避免被二次断连掩盖）
    preferred = [m for m in ("PLAIN", "LOGIN") if m in advertised]
    if not preferred:
        server.login(smtp_user, smtp_password)
        return

    last_auth_err: smtplib.SMTPAuthenticationError | None = None
    for idx, method in enumerate(preferred):
        auth_fn = getattr(server, f"auth_{method.lower()}")
        try:
            code, resp = server.auth(method, auth_fn, initial_response_ok=True)
            if code in (235, 503):
                return
        except smtplib.SMTPAuthenticationError as exc:
            last_auth_err = exc
            resp_text = (
                exc.smtp_error.decode("utf-8", errors="replace")
                if isinstance(exc.smtp_error, bytes)
                else str(exc.smtp_error)
            )
            logger.error("SMTP AUTH %s 认证被拒绝: %s %s", method, exc.smtp_code, resp_text)
            # 535 / 534 属于明确凭据/安全策略拒绝，直接抛出真实原因
            if exc.smtp_code in (534, 535):
                raise
            # 否则继续尝试下一种方式
            continue
        except smtplib.SMTPServerDisconnected as exc:
            if last_auth_err is not None:
                raise last_auth_err from exc
            logger.error("SMTP AUTH %s 阶段被服务端直接断开连接: %s", method, exc)
            raise

    if last_auth_err is not None:
        raise last_auth_err


def _deliver_via_smtp(
    host: str,
    port: int,
    use_ssl: bool,
    smtp_user: str,
    smtp_password: str,
    recipients: list[str],
    raw_message: str,
) -> None:
    """执行单次 SMTP 投递；投递成功后忽略服务端提前断开 QUIT 的无害异常（兼容 QQ 邮箱特性）。"""
    context = ssl.create_default_context()
    server: smtplib.SMTP | None = None
    sent = False
    clean_password = _normalize_smtp_password(smtp_user, smtp_password)
    try:
        if use_ssl:
            server = smtplib.SMTP_SSL(host, port, timeout=30, context=context)
            server.ehlo()
        else:
            server = smtplib.SMTP(host, port, timeout=30)
            server.ehlo()
            server.starttls(context=context)
            server.ehlo()

        logger.info("SMTP 连接建立成功 (%s:%d, ssl=%s)，开始登录认证...", host, port, use_ssl)
        _smtp_authenticate(server, smtp_user, clean_password)
        logger.info("SMTP 登录认证成功，开始投递邮件...")
        refused = server.sendmail(smtp_user, recipients, raw_message)
        if refused:
            raise RuntimeError(f"部分收件人被拒收: {refused}")
        sent = True
        logger.info("SMTP 投递已获服务端接收确认（收件人数量：%d）。", len(recipients))
    finally:
        if server is not None:
            try:
                server.quit()
            except Exception as quit_exc:
                if sent:
                    logger.debug("邮件已成功投递，忽略退出连接时的服务端断连提示: %s", quit_exc)
                try:
                    server.close()
                except Exception:
                    pass


def send_email(
    report: BriefingReport,
    recipients: list[str],
    smtp_user: str,
    smtp_password: str,
    smtp_host: str = "",
    smtp_port: str = "",
    archive_url: str = "",
    from_name: str = "全国人社AI早报",
) -> None:
    """通过 SMTP（SSL/STARTTLS）发送每日人社早报邮件，支持 465/587 自动回退重试。"""
    if not recipients:
        raise ValueError("收件人邮箱列表为空。")

    host, port, use_ssl = resolve_smtp_config(smtp_user, smtp_host, smtp_port)
    msg = build_email_message(
        report=report,
        smtp_user=smtp_user,
        recipients=recipients,
        archive_url=archive_url,
        from_name=from_name,
    )
    raw_message = msg.as_string()

    # 构建尝试序列：优先使用配置端口；若未强制固定端口或连接失败，自动在 465(SSL) 与 587(STARTTLS) 间回退
    attempts: list[tuple[int, bool]] = [(port, use_ssl)]
    if port == 465:
        attempts.append((587, False))
    elif port == 587:
        attempts.append((465, True))

    last_exc: Exception | None = None
    for idx, (try_port, try_ssl) in enumerate(attempts, start=1):
        try:
            logger.info(
                "正在通过 SMTP (%s:%d, ssl=%s) 发送早报邮件（第 %d/%d 次尝试）...",
                host,
                try_port,
                try_ssl,
                idx,
                len(attempts),
            )
            _deliver_via_smtp(
                host=host,
                port=try_port,
                use_ssl=try_ssl,
                smtp_user=smtp_user,
                smtp_password=smtp_password,
                recipients=recipients,
                raw_message=raw_message,
            )
            logger.info("早报邮件发送成功（收件人数量：%d）。", len(recipients))
            return
        except smtplib.SMTPAuthenticationError:
            # 账号或授权码错误无需重试其他端口，直接提示
            raise
        except Exception as exc:
            last_exc = exc
            logger.warning("SMTP (%s:%d, ssl=%s) 尝试失败: %s", host, try_port, try_ssl, exc)
            if idx < len(attempts):
                time.sleep(1.5)

    assert last_exc is not None
    raise last_exc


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
        if line.startswith("# "):
            continue
        if line.startswith("## "):
            lines.append(f"\n**{line[3:].strip()}**")
        elif line.startswith("### "):
            lines.append(f"**{line[4:].strip()}**")
        else:
            lines.append(line)
    body = "\n".join(lines).strip()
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
    """根据环境变量自动通过邮件（优先）或已配置的群机器人发送早报。"""
    results: dict[str, str] = {}

    smtp_user = os.getenv("SMTP_USER", "").strip()
    smtp_password = os.getenv("SMTP_PASSWORD", "").strip()
    smtp_host = os.getenv("SMTP_HOST", "").strip()
    smtp_port = os.getenv("SMTP_PORT", "").strip()
    email_to_raw = os.getenv("EMAIL_TO", "").strip()
    from_name = os.getenv("SMTP_FROM_NAME", "全国人社AI早报").strip() or "全国人社AI早报"
    recipients = parse_email_recipients(email_to_raw)
    email_ready = bool(smtp_user and smtp_password and recipients)

    feishu_url = os.getenv("FEISHU_WEBHOOK_URL", "").strip()
    feishu_secret = os.getenv("FEISHU_SECRET", "").strip()
    dingtalk_url = os.getenv("DINGTALK_WEBHOOK_URL", "").strip()
    dingtalk_secret = os.getenv("DINGTALK_SECRET", "").strip()
    wecom_url = os.getenv("WECOM_WEBHOOK_URL", "").strip()

    configured = [
        name
        for name, enabled in (
            ("email", email_ready),
            ("feishu", bool(feishu_url)),
            ("dingtalk", bool(dingtalk_url)),
            ("wecom", bool(wecom_url)),
        )
        if enabled
    ]

    if not configured:
        if recipients and not (smtp_user and smtp_password):
            logger.warning(
                "已检测到收件邮箱（EMAIL_TO），但尚未配置发件邮箱凭证（SMTP_USER / SMTP_PASSWORD），"
                "已跳过邮件发送，仅完成仓库归档。"
            )
            return {"status": "skipped_missing_smtp_credentials"}
        logger.warning(
            "未检测到已配置完成的邮件或机器人推送通道，已跳过推送，仅完成仓库归档。"
        )
        return {"status": "skipped_no_channel"}

    if dry_run:
        logger.info("[dry-run] 检测到已配置推送渠道：%s，跳过实际发送。", ", ".join(configured))
        return {ch: "dry_run" for ch in configured}

    if email_ready:
        try:
            send_email(
                report=report,
                recipients=recipients,
                smtp_user=smtp_user,
                smtp_password=smtp_password,
                smtp_host=smtp_host,
                smtp_port=smtp_port,
                archive_url=archive_url,
                from_name=from_name,
            )
            results["email"] = "ok"
        except Exception as exc:
            logger.error("邮件发送失败: %s", exc)
            results["email"] = f"error: {exc}"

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
