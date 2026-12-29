"""全国人社动态与AI赋能早报 - 主运行入口。"""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import yaml

from .archiver import archive_report
from .collector import NewsCollector
from .notifier import dispatch_notifications
from .summarizer import generate_briefing


def setup_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
    )


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="全国人社动态与AI赋能早报：每日自动采集、提炼、归档并推送至群机器人。"
    )
    parser.add_argument(
        "--date",
        dest="target_date",
        default="",
        help="指定统计日期（YYYY-MM-DD），留空则默认为北京时间前一日。",
    )
    parser.add_argument(
        "--config",
        default="config/sources.yaml",
        help="配置文件路径（默认：config/sources.yaml）。",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="演练模式：执行采集与早报生成，但不实际向外部 Webhook 发送消息。",
    )
    parser.add_argument(
        "--skip-notify",
        action="store_true",
        help="跳过机器人推送，仅执行采集、生成与归档。",
    )
    parser.add_argument(
        "--skip-archive",
        action="store_true",
        help="跳过写入仓库归档文件，仅在终端输出早报内容。",
    )
    parser.add_argument(
        "--resend-latest",
        action="store_true",
        help="直接复用已归档的 reports/latest.md 重发邮件/通知，跳过新闻采集与大模型调用（用于快速验证发信）。",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="输出更详细的调试日志。",
    )
    return parser.parse_args()


def _resolve_archive_url(target_date: date) -> str:
    repo = os.getenv("GITHUB_REPOSITORY", "").strip()
    if repo:
        return f"https://github.com/{repo}/blob/main/reports/{target_date.isoformat()}.md"
    return ""


def _load_latest_archived_report(repo_root: Path, now_cst: datetime, fallback_date: date):
    import json
    from .models import BriefingReport

    latest_md_path = repo_root / "reports" / "latest.md"
    if not latest_md_path.exists():
        raise FileNotFoundError(f"未找到可重发的归档文件: {latest_md_path}")
    md_text = latest_md_path.read_text(encoding="utf-8")

    # 尝试从最新 data JSON 读取元数据
    data_files = sorted((repo_root / "data").glob("20??-??-??.json"), reverse=True)
    target_date = fallback_date
    used_llm = False
    llm_provider = "archived"
    if data_files:
        try:
            meta = json.loads(data_files[0].read_text(encoding="utf-8"))
            target_date = date.fromisoformat(meta.get("target_date", fallback_date.isoformat()))
            used_llm = bool(meta.get("used_llm", False))
            llm_provider = str(meta.get("llm_provider", "archived"))
        except Exception:
            pass

    return BriefingReport(
        target_date=target_date,
        generated_at=now_cst,
        title=f"全国人社动态与AI赋能早报（{target_date.isoformat()}）",
        markdown_content=md_text,
        items=[],
        used_llm=used_llm,
        llm_provider=llm_provider,
    )


def main() -> int:
    args = parse_args()
    setup_logging(verbose=args.verbose)
    logger = logging.getLogger("hrss.main")

    repo_root = Path(__file__).resolve().parent.parent
    config_path = Path(args.config)
    if not config_path.is_absolute():
        config_path = repo_root / config_path

    if not config_path.exists():
        logger.error("未找到配置文件: %s", config_path)
        return 1

    with config_path.open("r", encoding="utf-8") as f:
        config = yaml.safe_load(f) or {}

    tz = ZoneInfo(config.get("timezone", "Asia/Shanghai"))
    now_cst = datetime.now(tz)

    if args.target_date.strip():
        try:
            target_date = date.fromisoformat(args.target_date.strip())
        except ValueError:
            logger.error("日期格式错误，应为 YYYY-MM-DD，收到：%s", args.target_date)
            return 1
    else:
        target_date = (now_cst - timedelta(days=1)).date()

    if args.resend_latest:
        logger.info("快速重发模式：直接加载已归档的 reports/latest.md 执行通知发送...")
        report = _load_latest_archived_report(repo_root, now_cst, target_date)
        target_date = report.target_date
    else:
        logger.info(
            "开始执行全国人社早报任务｜当前北京时间：%s｜目标统计日期（前一日）：%s",
            now_cst.strftime("%Y-%m-%d %H:%M:%S"),
            target_date.isoformat(),
        )

        collector = NewsCollector(config, repo_root=repo_root)
        items, stats = collector.collect(target_date)
        logger.info("新闻采集与筛选统计: %s", stats)

        report = generate_briefing(
            target_date=target_date,
            generated_at=now_cst,
            items=items,
            stats=stats,
        )

        if not args.skip_archive:
            archived = archive_report(repo_root, report)
            logger.info("已归档文件: %s", {k: str(v) for k, v in archived.items()})
        else:
            print("\n" + "=" * 72)
            print(report.markdown_content)
            print("=" * 72 + "\n")

    if not args.skip_notify:
        archive_url = _resolve_archive_url(target_date)
        notify_res = dispatch_notifications(
            report, archive_url=archive_url, dry_run=args.dry_run
        )
        logger.info("消息推送结果: %s", notify_res)
        # 若配置了 Webhook 但全部发送失败，返回非零码以便 GitHub Actions 告警
        errors = [k for k, v in notify_res.items() if isinstance(v, str) and v.startswith("error:")]
        oks = [k for k, v in notify_res.items() if v in ("ok", "dry_run")]
        if errors and not oks:
            logger.error("所有已配置的推送通道均发送失败: %s", notify_res)
            return 2

    logger.info("全国人社早报任务执行完成！")
    return 0


if __name__ == "__main__":
    sys.exit(main())
