"""核心流水线单元测试：覆盖关键词匹配、日期筛选、去重、降级早报与企微/飞书消息构造。"""

from __future__ import annotations

import unittest
from datetime import date, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from src.collector import NewsCollector, _split_google_title_source, _term_in_text, _unwrap_bing_url
from src.models import BriefingReport, NewsItem
from src.notifier import (
    build_email_message,
    build_feishu_payload,
    parse_email_recipients,
    resolve_smtp_config,
    split_markdown_by_bytes,
)
from src.summarizer import generate_fallback_briefing


class PipelineTestCase(unittest.TestCase):
    def setUp(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        with (repo_root / "config" / "sources.yaml").open("r", encoding="utf-8") as f:
            self.config = yaml.safe_load(f)
        self.tz = ZoneInfo("Asia/Shanghai")
        self.collector = NewsCollector(self.config)

    def test_ascii_keyword_boundary_protection(self) -> None:
        # AI 应匹配中文上下文与独立词，不应误匹配英文子串
        self.assertTrue(_term_in_text("AI", "浙江人社推出AI数字人客服"))
        self.assertTrue(_term_in_text("AI", "AI赋能社保经办提质增效"))
        self.assertFalse(_term_in_text("AI", "https://example.com/detail/mail/china"))
        self.assertFalse(_term_in_text("RPA", "corporate announcement"))

    def test_bing_url_unwrap_and_google_title_split(self) -> None:
        raw = "https://www.bing.com/news/apiclick.aspx?ref=FexRss&url=https%3a%2f%2fwww.mohrss.gov.cn%2fa.html"
        self.assertEqual(_unwrap_bing_url(raw), "https://www.mohrss.gov.cn/a.html")

        title, src = _split_google_title_source("某省人社厅上线DeepSeek智能问答系统 - 新华网")
        self.assertEqual(title, "某省人社厅上线DeepSeek智能问答系统")
        self.assertEqual(src, "新华网")

    def test_filter_score_and_ai_priority(self) -> None:
        target = date(2026, 12, 28)
        items = [
            NewsItem(
                title="江苏省人社厅接入大模型打造AI数字人社保顾问，办理提速60%",
                url="https://example.gov.cn/1",
                source="新华网",
                published_at=datetime(2026, 12, 28, 14, 30, tzinfo=self.tz),
                snippet="通过人工智能和智能审批实现政策找人、免申即享。",
                channel="bing_news",
            ),
            NewsItem(
                title="人社部印发通知调整2027年灵活就业社保补贴政策",
                url="https://www.mohrss.gov.cn/2",
                source="人社部-部内要闻",
                published_at=datetime(2026, 12, 28, 10, 0, tzinfo=self.tz),
                snippet="明确各地落实新政与补贴申领办法。",
                channel="official",
            ),
            NewsItem(
                title="某上市公司股票今日涨停",
                url="https://example.com/3",
                source="财经网",
                published_at=datetime(2026, 12, 28, 11, 0, tzinfo=self.tz),
                snippet="社保基金概念股波动。",
                channel="bing_news",
            ),
            NewsItem(
                title="十天前的旧人社新闻",
                url="https://example.com/4",
                source="新华网",
                published_at=datetime(2026, 12, 10, 11, 0, tzinfo=self.tz),
                snippet="人社局开展招聘会。",
                channel="bing_news",
            ),
        ]

        primary, expanded = self.collector._filter_and_score(items, target)
        self.assertEqual(len(primary), 2)
        self.assertEqual(len(expanded), 0)
        # AI 赋能案例应排在第一位并归类为 ai_cases
        self.assertEqual(primary[0].category, "ai_cases")
        self.assertIn("大模型", primary[0].matched_ai_terms)
        self.assertEqual(primary[1].category, "policies")

    def test_deduplication_keeps_higher_scored_source(self) -> None:
        a = NewsItem(
            title="北京市人社局推出AI面试助手助力高校毕业生就业",
            url="https://xinhuanet.com/a",
            source="新华网",
            published_at=datetime(2026, 12, 28, 9, 0, tzinfo=self.tz),
            score=90.0,
        )
        b = NewsItem(
            title="北京市人社局推出AI面试助手助力高校毕业生就业！",
            url="https://other.com/b",
            source="某转发号",
            published_at=datetime(2026, 12, 28, 10, 0, tzinfo=self.tz),
            score=60.0,
        )
        deduped = self.collector._deduplicate([a, b])
        self.assertEqual(len(deduped), 1)
        self.assertEqual(deduped[0].source, "新华网")

    def test_fallback_briefing_and_wecom_byte_splitting(self) -> None:
        target = date(2026, 12, 28)
        items = [
            NewsItem(
                title=f"省市人社AI智能服务案例第{i}条：运用人工智能大模型优化社保经办",
                url=f"https://example.gov.cn/{i}",
                source="人民网",
                published_at=datetime(2026, 12, 28, 15, 0, tzinfo=self.tz),
                snippet="通过大模型智能问答与静默认证机制显著提升群众办事满意度。" * 3,
                category="ai_cases",
                matched_ai_terms=["AI", "人工智能", "大模型"],
            )
            for i in range(1, 12)
        ]
        md = generate_fallback_briefing(target, items, {"used_expanded_window": False})
        self.assertIn("AI与信息化赋能人社案例", md)

        # 验证企业微信 4096 字节上限安全切分
        chunks = split_markdown_by_bytes(md * 3, max_bytes=3750)
        self.assertGreater(len(chunks), 1)
        for ch in chunks:
            self.assertLessEqual(len(ch.encode("utf-8")), 3750)

        # 验证飞书卡片结构
        report = BriefingReport(
            target_date=target,
            generated_at=datetime(2026, 12, 29, 8, 0, tzinfo=self.tz),
            title="全国人社动态与AI赋能早报（2026-12-28）",
            markdown_content=md,
            items=items,
            used_llm=False,
        )
        payload = build_feishu_payload(report, archive_url="https://github.com/test/repo", secret="sec123")
        self.assertEqual(payload["msg_type"], "interactive")
        self.assertIn("sign", payload)
        self.assertIn("timestamp", payload)

    def test_regional_channels_coverage_and_attribution(self) -> None:
        # 应完整覆盖国家级(2) + 31省区市及兵团(32) + 重点城市(24) = 58个官方渠道
        self.assertGreaterEqual(len(self.collector.regional_channels), 58)
        tiers = {ch.get("tier") for ch in self.collector.regional_channels}
        self.assertEqual(tiers, {"national", "provincial", "key_city"})

        for ch in self.collector.regional_channels:
            self.assertTrue((ch.get("web") or {}).get("url"), f"{ch.get('id')} 缺少 Web URL")
            self.assertTrue((ch.get("web") or {}).get("domain"), f"{ch.get('id')} 缺少 Web 域名")
            self.assertTrue((ch.get("mobile") or {}).get("wechat_official"), f"{ch.get('id')} 缺少移动端公众号")

        # 验证地区与 Web/移动端自动识别 + 常规体检/拟聘用公告过滤
        target = date(2026, 12, 28)
        items = [
            NewsItem(
                title="浙江省推出智慧人社AI大模型智能经办助手",
                url="https://rlsbt.zj.gov.cn/art/2026/12/28/art_1.html",
                source="rlsbt.zj.gov.cn",
                published_at=datetime(2026, 12, 28, 10, 0, tzinfo=self.tz),
                channel="official_web_index",
                source_type="web",
            ),
            NewsItem(
                title="深圳人社上线灵活就业社保免申即享移动端服务",
                url="https://news.example.com/sz-mobile",
                source="深圳人社",
                published_at=datetime(2026, 12, 28, 11, 0, tzinfo=self.tz),
                channel="official_mobile",
                source_type="mobile",
            ),
            NewsItem(
                title="某市2026年事业单位拟聘用人员公示",
                url="https://rsj.wuhan.gov.cn/notice/1.html",
                source="武汉市人力资源和社会保障局",
                published_at=datetime(2026, 12, 28, 12, 0, tzinfo=self.tz),
                channel="official_web",
                source_type="web",
            ),
        ]
        primary, _ = self.collector._filter_and_score(items, target)
        self.assertEqual(len(primary), 2)
        by_region = {item.region: item for item in primary}
        self.assertIn("浙江省", by_region)
        self.assertEqual(by_region["浙江省"].source_type, "web")
        self.assertIn("深圳市", by_region)
        self.assertEqual(by_region["深圳市"].source_type, "mobile")

    def test_email_smtp_resolution_and_mime_builder(self) -> None:
        self.assertEqual(resolve_smtp_config("user@qq.com"), ("smtp.qq.com", 465, True))
        self.assertEqual(resolve_smtp_config("user@163.com"), ("smtp.163.com", 465, True))
        self.assertEqual(resolve_smtp_config("user@gmail.com"), ("smtp.gmail.com", 465, True))
        self.assertEqual(resolve_smtp_config("user@outlook.com"), ("smtp.office365.com", 587, False))
        self.assertEqual(
            resolve_smtp_config("user@corp.example.com", smtp_host="mail.corp.example.com", smtp_port="465"),
            ("mail.corp.example.com", 465, True),
        )

        recipients = parse_email_recipients("alice@example.com, bob@example.com; invalid")
        self.assertEqual(recipients, ["alice@example.com", "bob@example.com"])

        report = BriefingReport(
            target_date=date(2026, 12, 28),
            generated_at=datetime(2026, 12, 29, 8, 0, tzinfo=self.tz),
            title="全国人社动态与AI赋能早报（2026-12-28）",
            markdown_content="# 标题\n\n## 🤖 AI赋能\n- **浙江人社**上线大模型服务",
            items=[],
            used_llm=True,
        )
        msg = build_email_message(
            report=report,
            smtp_user="sender@qq.com",
            recipients=["alice@example.com"],
            archive_url="https://github.com/AI-Fisherman/hrss-daily-briefing/blob/main/reports/2026-12-28.md",
        )
        self.assertEqual(msg["To"], "alice@example.com")
        parts = msg.get_payload()
        self.assertEqual(len(parts), 2)
        self.assertEqual(parts[0].get_content_type(), "text/plain")
        self.assertEqual(parts[1].get_content_type(), "text/html")
        html_body = parts[1].get_payload(decode=True).decode("utf-8")
        self.assertIn("查看 GitHub 完整早报与历史归档", html_body)
        self.assertIn("浙江人社", html_body)

    def test_empty_env_var_fallback_for_llm_model(self) -> None:
        from unittest.mock import patch
        from src.summarizer import _detect_llm_config

        with patch.dict(
            "os.environ",
            {"LLM_API_KEY": "", "GEMINI_API_KEY": "test-key", "GEMINI_MODEL": ""},
            clear=False,
        ):
            cfg = _detect_llm_config()
            self.assertIsNotNone(cfg)
            self.assertEqual(cfg["provider"], "gemini")
            self.assertEqual(cfg["model"], "gemini-helium")

    def test_send_email_tolerates_qq_quit_disconnect_and_falls_back_to_587(self) -> None:
        import smtplib
        from unittest.mock import MagicMock, patch
        from src.notifier import send_email

        report = BriefingReport(
            target_date=date(2026, 12, 28),
            generated_at=datetime(2026, 12, 29, 8, 0, tzinfo=self.tz),
            title="测试早报",
            markdown_content="# 测试",
            items=[],
            used_llm=False,
        )

        # 场景 1：QQ 邮箱 sendmail 成功后在 quit() 断开连接，应视为成功
        mock_ssl = MagicMock()
        mock_ssl.sendmail.return_value = {}
        mock_ssl.quit.side_effect = smtplib.SMTPServerDisconnected("Connection unexpectedly closed")
        with patch("src.notifier.smtplib.SMTP_SSL", return_value=mock_ssl):
            send_email(
                report=report,
                recipients=["alice@example.com"],
                smtp_user="sender@qq.com",
                smtp_password="auth-code",
            )
        mock_ssl.sendmail.assert_called_once()

        # 场景 2：465 SSL 连接阶段断连时，应自动降级到 587 STARTTLS 并投递成功
        mock_tls = MagicMock()
        mock_tls.sendmail.return_value = {}
        with (
            patch(
                "src.notifier.smtplib.SMTP_SSL",
                side_effect=smtplib.SMTPServerDisconnected("Connection unexpectedly closed"),
            ),
            patch("src.notifier.smtplib.SMTP", return_value=mock_tls) as smtp_cls,
            patch("src.notifier.time.sleep"),
        ):
            send_email(
                report=report,
                recipients=["alice@example.com"],
                smtp_user="sender@qq.com",
                smtp_password="auth-code",
            )
        smtp_cls.assert_called_once_with("smtp.qq.com", 587, timeout=30)
        mock_tls.starttls.assert_called_once()
        mock_tls.sendmail.assert_called_once()


if __name__ == "__main__":
    unittest.main()
