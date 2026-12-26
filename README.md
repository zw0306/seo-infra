# seo-infra

SEO 报表基础设施仓库，集中管理所有项目通用的 SEO 周报自动化工作流与脚本。

## 目录结构

```
.github/workflows/
  seo-report-core.yml       # Google SEO 周报（Reusable Workflow）
  seo-monitor-core.yml      # SEO 异常健康监控与告警（Reusable Workflow）
scripts/
  check_google_status.py      # Google Search Status Dashboard 算法窗口精准判别（区分 Preannounced / Rolling out / Stabilizing / Clear）
  ga4_admin_provision.py      # GA4 Admin API (REST v1beta) 幂等建站/配置同步/MP 密钥工具（audit/init/sync/create-mp-secret，默认 dry-run）
  gsc_domain_onboard.py       # Cloudflare DNS + Google Site Verification + GSC 全自动闭环接入（auth/check/status/onboard，默认 dry-run，自动授 SA Owner）
  google_ads_keywords.py      # Google Ads Keyword Planner API (REST v26) 按需拓词 / 月搜趋势 / GSC 机会词加权（30天 SQLite 缓存 + 1 QPS 节流）
  google_weekly_fetch.py      # 原生纯 REST Google API 采集器（GSC overall + generativeAi[web/webMultimodal] / URL Inspection / GA4 / PSI，零上游 CLI 依赖）
  ga4_ops_query.py            # GA4 Data API REST 只读多维查询（设备/渠道/国家/AI来源/核心漏斗/互推CTR/A/B实验）
  ops_anomalies.py            # 零 Token 成本规则异常标红（流量/互动/端差/漏斗断层/低互推CTR/收入/逾期复盘）
  ops_log_reminders.py        # 统一复盘台账扫描器（自动识别 reports/ops-log.md 中的 ⏳ 待复盘/待跟进 检查点）
  portfolio_dashboard.py      # 极简跨站总览页生成器（离线单页 HTML / JSON / Markdown，含 GSC AI 占比与多模态拆分）
  seo_gate.py                 # 上线前 6 项 SEO 红绿灯门禁（零依赖，含 AI 摘要资格/X-Robots-Tag/robots.txt/CSR 空壳/JSON-LD 校验）
  seo_health_monitor.py       # HTTP / GSC 抓取收录 / Sitemap / GSC+GA4 流量异动监控
  seo_weekly_summary.py       # Telegram 极简摘要生成（含 GSC Generative AI web + webMultimodal 摘要）
  site_registry.py            # 站群注册表读取与只读一致性巡检（复用 ~/.config/site-ops/sites.json）
  generate_weekly_markdown.py # 语义聚类深度周报生成（支持 CTR 异常词、GSC Generative AI 与 GA4 精细化运营章节）
  fetch_bing.py               # Bing Webmaster Tools 数据拉取
  report_bing.py              # Bing SEO 月报生成（含 GSC 双引擎对比）
config/
  ga4-templates.json          # 按站型分档的 GA4 通用初始化/同步模板（公开仓零真站信息；单站自定义放 ~/.config/site-ops/sites.json）
tests/
  test_ga4_admin_provision.py # GA4 Admin 幂等配置与安全脱敏单元测试
  test_gsc_domain_onboard.py  # Cloudflare DNS + Site Verification + GSC 自动接入单元测试
  test_google_ads_keywords.py # Google Ads 关键词工具（缓存/限流/拓词/GSC 联动）单元测试
  test_google_weekly_fetch.py # 原生 Google REST 采集器与 GSC Generative AI 报表集成单元测试
  test_seo_gate.py            # 上线前 SEO 红绿灯门禁单元测试
  test_seo_health_monitor.py  # 监控脚本单元测试
  test_site_registry.py       # 站群注册表与一致性巡检单元测试
  test_portfolio_dashboard.py # 跨站总览页生成器单元测试
sites.example.json            # 私有站点注册表模板（复制到 ~/.config/site-ops/sites.json，勿提交真站数据）
cloudflare.example.json       # 私有 Cloudflare API 配置模板（复制到 ~/.config/site-ops/cloudflare.json，勿提交真 Token）
google-ads.example.json       # 私有 Google Ads 配置模板（复制到 ~/.config/site-ops/google-ads.json，勿提交真账号与 token）
revenue.example.json          # 私有手动收入台账模板（可选，复制到 ~/.config/site-ops/revenue.json）
```

## 如何在新项目中接入

在你的项目仓库创建 `.github/workflows/seo-weekly-report.yml`，内容如下：

```yaml
name: "SEO Weekly Report"

on:
  schedule:
    - cron: '16 2 * * 5'  # 每周五北京时间 10:16，各项目错开时间
  workflow_dispatch:

jobs:
  seo-report:
    uses: zw0306/seo-infra/.github/workflows/seo-report-core.yml@main
    with:
      seo_domain: ${{ vars.SEO_DOMAIN }}
      ga4_property_id: ${{ vars.GA4_PROPERTY_ID }}
      seo_niche_keywords: ${{ vars.SEO_NICHE_KEYWORDS }}  # 可选，不配置则自动从 domain 推断
      ga4_funnel_steps: "page_view,dive_start,dive_complete,play_again"  # 可选：GA4 核心漏斗事件
      ga4_goal_event: "dive_complete"                                    # 可选：Top 落地页目标事件
      ga4_promo_steps: "promo_impression,promo_click"                    # 可选：站内互推 CTR 漏斗
    secrets:
      GOOGLE_API_KEY: ${{ secrets.GOOGLE_API_KEY }}
      GOOGLE_SERVICE_ACCOUNT_JSON: ${{ secrets.GOOGLE_SERVICE_ACCOUNT_JSON }}
      TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
      TELEGRAM_TARGET_CHAT: ${{ secrets.TELEGRAM_TARGET_CHAT }}
```

## 每个项目需要配置的变量

在项目 GitHub 仓库的 **Settings → Secrets and variables → Actions** 中配置：

### Secrets（机密）
| 变量名 | 说明 |
|---|---|
| `GOOGLE_API_KEY` | Google Cloud API Key |
| `GOOGLE_SERVICE_ACCOUNT_JSON` | Service Account 完整 JSON 内容 |
| `TELEGRAM_BOT_TOKEN` | Telegram 机器人 Token |
| `TELEGRAM_TARGET_CHAT` | Telegram Chat ID |

### Variables（公开变量）
| 变量名 | 示例 | 说明 |
|---|---|---|
| `SEO_DOMAIN` | `piano-sheets.org` | 不含 https:// 的域名 |
| `GA4_PROPERTY_ID` | `412345678` | GA4 纯数字 Property ID |
| `SEO_NICHE_KEYWORDS` | `piano sheet music,free piano sheets,sheet music pdf` | 趋势监控关键词，逗号分隔。**可选**，不配置则自动从 `SEO_DOMAIN` 推断 |

---

## Bing SEO 月报（可选）

> **前提**：先在 [Bing Webmaster Tools](https://www.bing.com/webmasters) 验证站点所有权，然后在 Settings → API Access → Generate Key 生成 API Key。

在你的项目仓库创建 `.github/workflows/seo-bing-monthly.yml`：

```yaml
name: "Bing SEO Monthly Report"

on:
  schedule:
    - cron: '0 3 1 * *'  # 每月 1 日北京时间 11:00，各项目可错开时间
  workflow_dispatch:

jobs:
  bing-report:
    uses: zw0306/seo-infra/.github/workflows/bing-report-core.yml@main
    with:
      seo_domain: ${{ vars.SEO_DOMAIN }}
      # bing_site_url: "https://example.com/"  # 可选，留空则自动推断
    secrets:
      BING_API_KEY: ${{ secrets.BING_API_KEY }}
      TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
      TELEGRAM_TARGET_CHAT: ${{ secrets.TELEGRAM_TARGET_CHAT }}
```

### Bing 月报需额外配置的 Secret

在 **Settings → Secrets and variables → Actions** 中新增：

| 变量名 | 说明 |
|---|---|
| `BING_API_KEY` | Bing Webmaster API Key（Bing Webmaster Tools → Settings → API Access → Generate Key） |

> 其余变量（`SEO_DOMAIN`、`TELEGRAM_BOT_TOKEN`、`TELEGRAM_TARGET_CHAT`）与 Google 周报共用，无需重复配置。

### 报告内容

- **Bing 流量总览**：近 30 天总点击、曝光、平均 CTR、日均趋势
- **Top 20 关键词**：按点击降序，含点击/曝光/CTR/均位
- **Top 20 页面**：`GetPageStats` 接口返回的真实页面流量
- **快速优化机会**：高曝光低 CTR 词（曝光 ≥ 100，CTR < 3%）
- **抓取错误列表**：Bing 无法抓取的 URL 及错误类型
- **Google vs Bing 双引擎对比**：仅 Bing 有流量的词（Google 内容缺口）、仅 Google 有流量的词（Bing 机会词）、双引擎共有热词

---

## SEO 异常健康监控（`seo-monitor-core.yml`）

面向所有接入站点的轻量级巡检工作流：默认全绿静默，发现 `403 ACCESS_FORBIDDEN`、掉索引、`noindex`、Sitemap 报错、或流量同比同星期大幅下跌时立刻推送 Telegram（带 24h 冷却去重与恢复通知闭环，状态通过 `actions/cache` 保存，不污染业务仓库 git log）。

在业务项目仓库创建 `.github/workflows/seo-monitor.yml`：

```yaml
name: "SEO Health Monitor"

on:
  schedule:
    - cron: '18 2,10,18 * * *' # 每 8 小时巡检一次（UTC 02:18 / 10:18 / 18:18）
  workflow_dispatch:
    inputs:
      send_summary:
        description: "即使巡检全绿也发送 Telegram 回执（测试用）"
        required: false
        type: boolean
        default: false

jobs:
  seo-monitor:
    uses: zw0306/seo-infra/.github/workflows/seo-monitor-core.yml@main
    with:
      seo_domain: ${{ vars.SEO_DOMAIN }}
      ga4_property_id: ${{ vars.GA4_PROPERTY_ID }}
      monitor_urls: "/noillirk/,/puffer-party/,/unlimited/"
      send_summary: ${{ inputs.send_summary == true }}
    secrets:
      GOOGLE_SERVICE_ACCOUNT_JSON: ${{ secrets.GOOGLE_SERVICE_ACCOUNT_JSON }}
      TELEGRAM_BOT_TOKEN: ${{ secrets.TELEGRAM_BOT_TOKEN }}
      TELEGRAM_TARGET_CHAT: ${{ secrets.TELEGRAM_TARGET_CHAT }}
```

### 上线前 6-Gate SEO 门禁（`seo_gate.py`）

同时支持 Astro 静态导出（`dist/`）、Next.js 静态导出（`out/`）、Next.js SSR（`.next/BUILD_ID`）及任意自定义预览服；在原有 6 关基础上内置对 Google Search & AI Overviews/AI Mode 展示资格的确定性校验（`robots.txt` 抓取阻断、HTML meta 与 HTTP `X-Robots-Tag` 的 `noindex`/`nosnippet`/`max-snippet:0`、主容器 `data-nosnippet`、工具页 CSR 空壳最小可见词数、`<main>` 地标、JSON-LD 语法与内容图片 `alt`）：

```bash
# 1. 自动识别项目类型（自动读取 .seo-gate.json、seo-gate-baseline.json 与 seo-gate-keywords.json）
#    - Astro / Vite 静态站：直接扫描 dist/
#    - Next.js SSR 站：自动在空闲端口启停 next start 并扫描 http://localhost:<port>
python3 scripts/seo_gate.py --project /path/to/your-site

# 2. 自定义本地预览服命令（支持 {port} 占位符）
python3 scripts/seo_gate.py --project . --serve-cmd "npx astro preview --port {port}"

# 3. 写入/刷新存量基线
python3 scripts/seo_gate.py --project . --write-baseline seo-gate-baseline.json --warn-only
```

### Similarweb 关键词抓取与离线分析（`similarweb_keywords.py`）

同时支持 **Similarweb 官网（`pro.similarweb.com`）** 和 **任意已登录镜像站**（通过本地真实 Chrome 的 `opencli browser` 复用登录态发同源请求，导出 JSON 中不记录私有镜像 IP）：

```bash
# 1. 绑定当前已打开的 Chrome 标签页（官网/镜像通用，零配置）
python3 scripts/similarweb_keywords.py seed "krillion" --target bind --country 999 --limit 1000 --out-dir docs/keywords

# 2. 直接指定官网或镜像环境变量
python3 scripts/similarweb_keywords.py seed "krillion" --target official --country 840 --limit 1000
SIMILARWEB_MIRROR_URL="http://<mirror-host>:<port>" python3 scripts/similarweb_keywords.py seed "krillion" --target mirror --country 999

# 3. 离线分析已有词表并生成 Gate 6 关键词配置草稿
python3 scripts/similarweb_keywords.py analyze docs/keywords/krillion-keywords-2026-11.json --max-kd 10 --emit-gate-draft seo-gate-keywords.draft.json
```

### Google Ads 关键词规划工具按需查询（`google_ads_keywords.py`）

直连 Google Ads REST API `v26`（`KeywordPlanIdeaService`，2026-09-09 后已无需旧版 `developer-token`，需 GCP 项目开通 Basic/Standard Access），纯 `google-auth` + `requests`，内置 **30 天本地 SQLite 缓存**（`~/.cache/seo-infra/google_ads_keywords.sqlite`）与 **1 QPS 节流 + 429/5xx 退避重试**：

```bash
# 首次配置私有凭证指针（勿提交到 Git）
cp google-ads.example.json ~/.config/site-ops/google-ads.json

# 1. 种子词 / URL / 竞品域名拓词，导出 JSON+CSV 并生成 Gate 6 词表草稿
python3 scripts/google_ads_keywords.py ideas "piano sheet music" --geo US --lang en --limit 200 --out-dir docs/keywords --emit-gate-draft seo-gate-keywords.draft.json

# 2. 批量查已知词表的精确月搜、12 月趋势与 CPC（命中缓存自动跳过 API）
python3 scripts/google_ads_keywords.py metrics "piano sheet music" "roblox piano sheets" --geo US --lang en

# 3. 直读站点最新 GSC 归档，为排名 4–20 机会词补月搜天花板与 CPC，并可选挖缺口词
python3 scripts/google_ads_keywords.py enrich-gsc --repo /path/to/your-site --min-pos 4 --max-pos 20 --top 50 --expand-top 3
```

### GA4 精细化运营简报与统一复盘台账（`ga4_ops_query.py` & `ops_log_reminders.py`）

- **单源周报融合**：`seo-report-core.yml` 已原生调用 `ga4_ops_query.py`（纯 HTTPS REST，只需 `google-auth` + `requests`），在原有周报 Telegram 摘要与 Markdown 附件中自动追加设备互动率、AI 助手来源、核心玩法/工具漏斗与站内互推 CTR，并将 `ga4-ops.json` 归档进 `reports/archive/YYYY-MM-DD/`。
- **统一复盘台账（全站群推荐 `reports/ops-log.md`）**：周报运行时只读扫描台账（自动兼容 `reports/ops-log.md` → `reports/archive/ops-log.md` → `docs/seo-action-log.md` → `seo/log.md`），遇到 `⏳ 待复盘 (YYYY-MM-DD)` 且已到期或 7 天内到期的检查点，自动附在 Telegram 摘要末尾提醒，绝不改写台账文件、无 Git 合并冲突。

```bash
# 本地按需直查（自动复用 ~/.config/claude-seo/google-api.json）
python3 scripts/ga4_ops_query.py --site krillion-game.app --report daily-brief --days 7
python3 scripts/ops_log_reminders.py --repo-dir /path/to/your-site --format telegram
```

### GA4 Admin 自动化配置与站型模板（`ga4_admin_provision.py` & `config/ga4-templates.json`）

基于纯 REST `v1beta`（零新依赖），复用 `~/.config/claude-seo/google-api.json` 与 `~/.config/site-ops/sites.json` 双文件台账，默认 **`--dry-run` 只预览不写入**，显式加 `--apply` 才执行；Measurement Protocol 密钥永不写入任何本地 JSON 文件（支持无代理直推 Cloudflare Pages/Workers Secret）：

```bash
# 1. 全站群只读体检（核查数据留存期、Web 流、MP 密钥数量、关键事件与自定义维度缺口）
python3 scripts/ga4_admin_provision.py audit

# 2. 新站 6 步幂等初始化（先 dry-run 预览，确认后追加 --apply 建 Property/Web 流/14个月留存/模板事件与维度并回写台账）
python3 scripts/ga4_admin_provision.py init --domain example.org --archetype free-tool-adsense --repo /path/to/repo --stack astro-cf

# 3. 老站补关键事件 / 开 A/B 实验维度 / 补齐 14 个月留存（默认 dry-run，加 --apply 生效）
python3 scripts/ga4_admin_provision.py sync --site example.org --pack ab_experiment --add-key-event tool_export --apply

# 4. 为付费/混合站创建 GA4_API_SECRET 并无代理直推 Cloudflare Pages（不落盘、不打印明文）
python3 scripts/ga4_admin_provision.py create-mp-secret --site example.org --push-cf-pages example-pages --apply
```

### Cloudflare DNS + Google Site Verification + GSC 全自动接入（`gsc_domain_onboard.py`）

纯 REST 零新依赖（Cloudflare 请求默认无代理），将「确保 Cloudflare Zone（可选绑 Pages 域名，绝不写冲突的 VPS `A` 记录）→ 写谷歌验证 TXT → DoH 传播预检 → Google 所有权验证 → 自动给 `claude-seo` Service Account 授 Verified Owner → 绑定 `sc-domain:` 并提交 `/sitemap.xml` → 回写 `google-api.json`」串为单条幂等命令（默认 `--dry-run`，加 `--apply` 生效）：

```bash
# 0. 首次准备私有 Cloudflare 配置与一次性浏览器 OAuth 登录（自动复用 google-ads 的 client_id/secret，存 0600 JSON，不用 pickle）
cp cloudflare.example.json ~/.config/site-ops/cloudflare.json && chmod 600 ~/.config/site-ops/cloudflare.json
python3 scripts/gsc_domain_onboard.py auth

# 1. 前置连通性体检（Cloudflare Token / Site Verification / Search Console / 自动授权 SA）
python3 scripts/gsc_domain_onboard.py check

# 2. 新站域名全自动接入（先 dry-run 预览，确认后追加 --apply 执行；可选 --pages-project 顺带绑 Pages 自定义域名）
python3 scripts/gsc_domain_onboard.py onboard --domain example.org --pages-project example-pages --ga4-archetype free-tool-adsense
python3 scripts/gsc_domain_onboard.py onboard --domain example.org --pages-project example-pages --ga4-archetype free-tool-adsense --apply

# 3. 查看某域名的 CF Zone / TXT / 验证与 GSC 收录状态（只读）
python3 scripts/gsc_domain_onboard.py status --domain example.org
```

### 统一站点注册表与只读一致性巡检（`site_registry.py`）

与 `ga4_ops_query.py` 共用本机私有真源 `~/.config/site-ops/sites.json`（可通过 `--sites-config` 或 `SEO_SITES_CONFIG` 覆盖），并自动合并 `~/.config/claude-seo/google-api.json` 中的 GA4/GSC 映射。由于本仓库为公开仓库，**仓库内仅保留脱敏模板 `sites.example.json`**，真实 `sites.json` 已加入 `.gitignore` 防止误提交：

```bash
# 首次初始化（如尚未创建）
mkdir -p ~/.config/site-ops && cp sites.example.json ~/.config/site-ops/sites.json

# 查看已登记站点
python3 scripts/site_registry.py list

# 全量只读巡检（校验 workflow、ops-log、归档新鲜度及跨数据源漂移；不修改文件、不联网）
python3 scripts/site_registry.py audit \
  --repos-dir ~/Documents/GitHub \
  --backlinks-db ~/Documents/GitHub/backlink-auto/backlink-platform/data/backlinks.db
```

### 极简跨站总览页（`portfolio_dashboard.py`）

只读聚合 Google 算法窗口状态（`check_google_status.py`）、各站 `reports/ops-log.md` 待复盘/待跟进检查点、各仓库最新两期 `reports/archive/YYYY-MM-DD/` 归档（GSC + 环比、GA4 Ops + 漏斗 + 互推 CTR、索引抽检、P0/P1 异常）、可选外链库（`backlinks.db` 只读计数）与可选手动收入台账（`~/.config/site-ops/revenue.json`）。默认输出到 `~/.config/site-ops/portfolio.html`（零外部 CDN 请求、完全离线可打开；`portfolio.html` / `revenue.json` 已加入 `.gitignore`）：

```bash
# 生成离线总览页并自动打开浏览器
python3 scripts/portfolio_dashboard.py \
  --repos-dir ~/Documents/GitHub \
  --backlinks-db ~/Documents/GitHub/backlink-auto/backlink-platform/data/backlinks.db \
  --open

# 离线输出 Markdown（适合贴进对话或 Telegram）
python3 scripts/portfolio_dashboard.py --no-network --format markdown

# 可选：启用收入列
cp revenue.example.json ~/.config/site-ops/revenue.json
```

### 运行单元测试

```bash
python3 -m unittest discover -s tests -v
```
