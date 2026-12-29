# 📰 全国人社动态与AI赋能早报（云端自动任务）

基于 **GitHub Actions** 运行的云端全自动任务：每天 **北京时间早上 8:00**（`UTC 00:00`）在云端自动执行，**完全不受本地电脑开关机影响**。

系统自动全网采集前一日全国人力资源和社会保障部门的最新动态，通过加权筛选与大模型深度提炼，生成结构化早报并推送至你的 **飞书 / 钉钉 / 企业微信群机器人**，同时自动归档至本仓库。

---

## ✨ 核心特性

- **⏰ 纯云端无人值守定时执行**：GitHub Actions 每日 08:00 (UTC+8) 自动运行，公开仓库免费无额度限制，且每日自动归档提交确保定时任务永不休眠。
- **🤖 重点聚焦 AI 与信息化赋能人社**：对「人工智能、大模型、DeepSeek、智能体、数字人、智慧人社、智能客服、智能审批、静默认证、政策找人、电子社保卡、数据共享」等案例设置最高权重，单独成章重点呈现。
- **🌐 多源全网采集 + 智能去重**：并发融合 Google News 中文全网新闻、Bing News 中文全网新闻、人社部/中国政府网官方信源（海外云自动容错），并支持按需开启博查搜索（Bocha）或 Tavily 搜索及自定义 RSS。
- **🧠 多大模型兼容 + 免 Key 兜底**：原生支持 **Gemini / DeepSeek / 通义千问 / 任意 OpenAI 兼容接口** 进行深度提炼与趋势观察；未配置或额度耗尽时自动无缝降级为规则聚合排版，绝不漏发。
- **📣 一键推送三大办公平台**：原生支持 **飞书交互卡片（含签名校验）**、**钉钉 Markdown（含加签）**、**企业微信 Markdown（自动按 4096 字节上限分片）**，支持同时推送多个群。

---

## 🚀 3 分钟完成云端配置

打开本仓库的 **Settings → Secrets and variables → Actions → Repository secrets**，按需添加以下密钥即可生效：

### 第一步：配置群机器人推送（三选一，也可同时配置多个）

| 平台 | Secret 名称 | 必填 | 说明 |
| --- | --- | :---: | --- |
| **飞书** | `FEISHU_WEBHOOK_URL` | ✅ | 飞书群 → 设置 → 群机器人 → 添加自定义机器人 → 复制 Webhook 地址 |
| 飞书（可选） | `FEISHU_SECRET` | 可选 | 若机器人开启了「签名校验」，填入签名密钥 |
| **钉钉** | `DINGTALK_WEBHOOK_URL` | ✅ | 钉钉群 → 设置 → 机器人 → 添加自定义机器人 → 复制 Webhook 地址 |
| 钉钉（可选） | `DINGTALK_SECRET` | 可选 | 建议开启「加签」并填入 `SEC...` 密钥；若用关键词校验请添加关键词 `人社` 或 `早报` |
| **企业微信** | `WECOM_WEBHOOK_URL` | ✅ | 企微群 → 右上角设置 → 群机器人 → 添加机器人 → 复制 Webhook 地址 |

### 第二步：配置大模型 API（任选其一，解锁 AI 深度提炼）

> 不配置也可以正常运行（自动使用免 Key 规则聚合早报）；配置任意一个即可启用 AI 深度总结、案例拆解与趋势观察：

| 模型服务 | Secret 名称 | 默认模型 | 说明 |
| --- | --- | --- | --- |
| **Google Gemini（推荐）** | `GEMINI_API_KEY` | `gemini-2.5-flash` | Google AI Studio 免费额度充足，海外云访问最快 |
| **DeepSeek** | `DEEPSEEK_API_KEY` | `deepseek-chat` | 性价比高，中文政策提炼能力强 |
| **通义千问（阿里云）** | `DASHSCOPE_API_KEY` | `qwen-plus` | 中文政务语境表现优异 |
| **任意 OpenAI 兼容接口** | `LLM_API_KEY` | `gpt-4o-mini` | 配合仓库 Variables 中的 `LLM_BASE_URL` 和 `LLM_MODEL` 可接智谱/Kimi/硅基流动等 |

### 第三步（可选）：增强全网中文搜索

若希望进一步扩展微信公众号与细分地方网站覆盖，可在 Secrets 中可选添加：
- `BOCHA_API_KEY`：博查搜索 API（中文全网检索）
- `TAVILY_API_KEY`：Tavily 新闻搜索 API

---

## 🧪 手动立即试运行

进入仓库顶部 **Actions → 每日全国人社与AI赋能早报 → Run workflow**，可随时手动触发一次（支持指定历史日期 `YYYY-MM-DD` 或勾选 `dry_run` 仅测试归档不发群消息）。

> 💡 **关于定时精度的说明**：GitHub Actions 在整点（UTC `00:00` = 北京时间 `08:00`）因全球任务较多，偶尔会有 3~15 分钟的排队延迟。如希望准点在 08:00 前收到，可将 `.github/workflows/daily-briefing.yml` 中的 `cron` 调整为 `"50 23 * * *"`（北京时间 07:50）。

---

## 🛠️ 自定义关键词与全国官方订阅源

项目内置了覆盖全国的 **58 个官方人社发布渠道（Web 端 + 移动端）**，详见 [`config/regional_channels.yaml`](config/regional_channels.yaml)：
- **国家级（2 个）**：人力资源和社会保障部、中国政府网（国务院人社政策）
- **省级全覆盖（32 个）**：全国 31 个省、自治区、直辖市人社厅（局）+ 新疆生产建设兵团人社局
- **重点城市（24 个）**：深圳、广州、杭州、南京、苏州、成都、武汉、西安、青岛、宁波、厦门、大连、济南、长沙、郑州、合肥、沈阳、长春、福州、昆明、无锡、东莞、佛山、雄安新区

采集机制同时兼顾 **Web 端** 与 **移动端**：
- **Web 端**：自动对 58 个官方 `.gov.cn` 门户执行「官方域名定向索引（`site:xxx.gov.cn`）」+「官网容错直采」双通道采集。
- **移动端**：自动按各省市官方微信公众号 / 政务新媒体名称（如 `北京人社`、`上海人力资源和社会保障`、`广东人社`、`浙江人社`、`深圳人社` 等）进行全网聚合检索；若你自建了 **WeWe-RSS / RSSHub**，在 [`config/regional_channels.yaml`](config/regional_channels.yaml) 对应地区的 `mobile.rss_url` 填入订阅链接即可开启微信公众号直连抓取。

你也可以编辑 [`config/sources.yaml`](config/sources.yaml) 随时定制：
- `search_queries`：增减全网检索主题词
- `regional_collection`：开关官网直采、域名索引或移动端聚合策略
- `custom_rss_feeds`：继续追加你关注的区县人社或专题 RSS/Atom 订阅源
- `keywords.ai_and_tech`：微调 AI/信息化重点加权关键词

---

## 📚 历史早报归档（最近 30 期）

<!-- ARCHIVE_START -->
| 覆盖日期 | AI/信息化案例 | 政策动态 | 各地新做法 | 模式 | 查看早报 |
| --- | :---: | :---: | :---: | :---: | --- |
| 2026-12-28 | 1 | 12 | 22 | 规则聚合 | [Markdown](reports/2026-12-28.md) |
<!-- ARCHIVE_END -->

---

## 💻 本地调试命令

```bash
pip install -r requirements.txt
cp .env.example .env
# 执行演练模式（采集前一日新闻并打印，不发群消息）
python -m src.main --dry-run --verbose
# 运行单元测试
python -m unittest discover -s tests -v
```
