# astrbot_plugin_cs2_results

将 HLTV CS2 顶级赛事战报机器人移植并重构为 AstrBot + NapCat（OneBot v11）插件（v2.0.0）。

> 本项目移植自 [canxiaocai/cs2-event-bot](https://github.com/canxiaocai/cs2-event-bot)，
> 原项目功能和卡片设计版权及许可归原作者所有。

## 预览

| 赛事日程 | 逐图战报 | HLTV 资讯 | 战队详情 |
| :---: | :---: | :---: | :---: |
| ![赛事日程预览](https://raw.githubusercontent.com/Almighty-ap/astrbot_plugin_cs2_results/main/docs/images/preview1.png) | ![逐图战报预览](https://raw.githubusercontent.com/Almighty-ap/astrbot_plugin_cs2_results/main/docs/images/preview2.png) | ![HLTV 资讯预览](https://raw.githubusercontent.com/Almighty-ap/astrbot_plugin_cs2_results/main/docs/images/preview3.png) | ![战队详情预览](https://raw.githubusercontent.com/Almighty-ap/astrbot_plugin_cs2_results/main/docs/images/preview6.png) |

<details>
<summary>帮助卡（命令一览）</summary>

![帮助卡](https://raw.githubusercontent.com/Almighty-ap/astrbot_plugin_cs2_results/main/docs/images/preview4.png?v=26f863a)

</details>

## 功能亮点

- **赛事自动追踪与多类型战报推送**：
  - 顶级赛事直播时逐图推送战报卡，包含比分、半场、十人 Rating 3.0 与 VRS 积分变化。
  - 比赛开赛时推送开赛卡，包含双方阵容、Major 冠军星标与 VRS 胜负预测。
  - 赛事结束后自动推送赛事收官卡，汇总冠军、Top 8 名次、赛事 MVP 与最佳阵容，并定向 `@` 冠军战队或 MVP 订阅者（支持缺项短宽限重抓与降级推送）。
  - 支持 **Major 瑞士轮赛段赛况表**（自动归并多赛段 Major 并推送各阶段晋级/淘汰赛况，依赖 SQLite 30 天赛段缓存，由 `cs2_major_stage_recap_enabled` 控制）。
  - 支持 **每日晨报**（默认 `08:30`，通过 `cs2_morning_report_*` 与 `/cs2 晨报` 控制），汇总昨夜完赛赛果与今日焦点赛程，自动兼容夜间免打扰顺延。
- **群个性化订阅与免打扰**：
  - 支持群级推送模式切换（`/cs2 模式`）：全量逐图（`full`）/ 仅系列赛完赛卡（`concise`）/ 仅本群主队（`home`）。
  - 支持群夜间免打扰静音时段（`/cs2 静音`，默认 `23:00~08:00`）与群设置总览（`/cs2 设置`）。
  - 支持个人战队/选手订阅，命中开赛、逐图战报、收官卡或 RSS 资讯时在群内自动 `@` 对应用户。
  - 内置持续更新的中文社区俗称与外号词典（如“小蜜蜂”→ Vitality、“绿龙”→ Spirit、“天禄”→ TYLOO、“载物”→ ZywOo、“森破”→ s1mple、“小孩”→ m0NESY 等），同时对青训/分队与高歧义英文词做严格隔离，减少误触发 `@`。
- **丰富查询与多选手对比**：
  - 支持 `/cs2 赛事`、`/cs2 日程`（附带上一比赛日赛果）、`/cs2 赛程 [赛事名]`（小组赛/淘汰赛对阵图）、`/cs2 战况 <战队>`。
  - 支持 `/cs2 排名 [vrs|hltv]` 查看 TOP 20 世界排名（默认 Valve VRS，优先直连 Valve 官方 GitHub VRS 仓库，失败时回退 HLTV）。
  - 支持 `/cs2 交手 <队A> <队B>` 查看两队历史交手战绩。
  - 支持 `/cs2 查询 选手 <名字>`、`/cs2 查询 战队 <名字>`，以及 `/cs2 对比 <选手A> <选手B> [选手C]` 同屏对比 2~3 名选手六维雷达图（Firepower / Entrying / Trading / Opening / Closing / Sniping）与 Rating 3.0 / ADR / KAST / K/D。
- **HLTV RSS 资讯与 LLM Function Calling**：
  - 支持 HLTV RSS 订阅、ETag/Last-Modified 304 条件请求、GUID 持久化去重、LLM 中文翻译摘要、资讯卡片渲染与订阅实体 `@` 提醒。
  - 注册 10 个 AstrBot LLM 工具，在群聊或私聊自然语言询问 CS2 赛事、排名、交手、选手/战队与资讯时由模型按需调用并直接发送卡片。
- **v2.0.0 模块化与高可靠底层架构**：
  - 全新分层架构：`main.py` 薄入口 + `core/{domain,storage,scraper,parsers,rendering,services,adapters}` + 显式 `PluginRuntime` 容器（零模块级可变全局状态，支持无泄漏热重载）。
  - **统一异步 SQLite v10 与通用 Outbox**：单写线程 + WAL 模式，所有旧版 JSON 状态与历史数据自动无损迁移至 SQLite；统一 `outbox_batches` / `outbox_deliveries` 支撑 6 类主动推送（`map` / `start` / `morning` / `finale` / `major_stage` / `news`），先渲染落盘再入队，支持退避重试、禁言顺延、死信重放与过期区分。
  - **完全解耦的沙箱离线本地卡片渲染器（`CardRenderer`）**：独立浏览器实例与渲染锁，绝不被抓取任务阻塞；上下文强制 `java_script_enabled=False`、`offline=True` 并拦截一切非本地网络请求（防 XSS/SSRF）；自动适配宽卡视口、32 条 / 32 MiB 真 LRU 缓存、空闲 60 秒（`cs2_render_idle_timeout`）自动释放内存，异常时自动剥离内联字体生成轻量 HTML 回退至 AstrBot T2I。
  - **公平流控与可扩展抓取层（`core/scraper/`）**：`live` 与 `user` 同处最高优先级且带突发保护，全局滑动窗口强制执行 `cs2_rpm_limit` 与最小间隔，内置单飞去重（single-flight）、SWR 缓存、重定向后 Host 白名单、代理凭据日志脱敏、指数退避与可插拔 `ChallengeHandler` 扩展钩子。

## 安装

1. 将整个 `astrbot_plugin_cs2_results` 目录放到 AstrBot 的 `data/plugins/` 下。
2. 在 AstrBot WebUI 中安装插件依赖，或手动执行：

```bash
pip install -r requirements.txt

# 推荐安装 Playwright Chromium（供独立离线卡片渲染器与备用浏览器通道使用）
playwright install chromium

# 可选：若使用 Camoufox 作为渲染/浏览器后端，再拉取对应内核
camoufox fetch
```

3. 在 WebUI 中重载或启用插件。
4. 确保 NapCat 已通过 OneBot v11 连接到 AstrBot。
5. T2I 服务为可选项：卡片默认由插件内置的离线浏览器本地渲染，仅本地渲染异常时自动剔除内联字体（缩小 HTML 体积）后回退 AstrBot `Star.html_render()` / T2I 服务。

## 指令

### 公开指令

| 指令 | 说明 |
| --- | --- |
| `/cs2` | 查看图片帮助卡 |
| `/cs2 赛事` | 查看未来三个月的顶级赛事 |
| `/cs2 日程` | 查看当前或下一个比赛日的赛程与赛果（顶部附带上一比赛日赛果） |
| `/cs2 赛程 [赛事名]` | 查看正在进行或即将开赛赛事的完整赛程（小组赛 / 淘汰赛对阵） |
| `/cs2 战况 <战队>` | 查询指定战队近期比赛、当前比分与赛果 |
| `/cs2 排名 [vrs\|hltv]` | 查看战队世界排名 TOP 20 榜单（默认 Valve VRS / 可选 HLTV） |
| `/cs2 交手 <队A> <队B>` | 查看两支战队历史交手战绩 |
| `/cs2 对比 <选手A> <选手B> [选手C]` | 同屏对比 2~3 名选手的六维雷达图与 Rating 3.0 / ADR / KAST 数据 |
| `/cs2 查询 选手 <名字>` | 查询选手近期 Rating / K/D、角色评分、Major 荣誉与近期比赛 |
| `/cs2 查询 战队 <名字>` | 查询战队现役阵容、世界 / VRS 排名与近期战绩 |
| `/cs2 订阅` | 当前群加入自动战报推送（需群主、群管理员或 AstrBot 管理员） |
| `/cs2 退订` | 当前群退出自动战报推送（需群主、群管理员或 AstrBot 管理员） |
| `/cs2 模式 [全量\|精简\|主队]` | 切换本群推送模式：逐图战报 / 仅完赛卡 / 仅主队（需群管理员） |
| `/cs2 静音 [开启\|关闭\|时段]` | 设置夜间免打扰静音时段，默认 `23:00~08:00`（需群管理员） |
| `/cs2 晨报 [开启\|关闭]` | 开启或关闭本群每日晨报推送（需群管理员） |
| `/cs2 设置` | 查看本群推送模式、免打扰时段与晨报开关概况 |
| `/cs2 订阅 战队 <名字>` | 订阅战队，开赛提醒、逐图战报、收官卡与资讯提及会在群里 `@` 你 |
| `/cs2 订阅 选手 <名字>` | 订阅选手（支持常见中文外号与别名） |
| `/cs2 退订 战队\|选手 <名字>` | 取消个人战队或选手订阅 |
| `/cs2 我的订阅` | 查看当前群的个人订阅列表 |
| `/cs2 资讯` | 查看最新一条 HLTV RSS 资讯卡片 |
| `/cs2 资讯订阅` | 当前会话订阅 HLTV RSS 自动推送（群聊需群管理员） |
| `/cs2 资讯退订` | 取消当前会话的 RSS 订阅（群聊需群管理员） |
| `/cs2 资讯状态` | 查看资讯轮询、订阅和去重状态 |

### 管理指令（仅调试群或超级管理员私聊可用）

| 指令 | 说明 |
| --- | --- |
| `/cs2 状态` | 查看抓取器、渲染器健康度、退避状态、统一 Outbox 队列与磁盘/数据库占用 |
| `/cs2 验证` | 执行一次只读 HLTV 连通性与 Cloudflare 防护状态探测 |
| `/cs2 测试 [比赛ID\|URL\|晨报]` | 立即渲染一张测试战报卡或每日晨报卡 |
| `/cs2 重试投递 [批次ID]` | 重新激活指定批次（支持 `match_id`、`event:*`、`morning:*`、`news:*`）或全部死信投递 |
| `/cs2 刷新名录` | 强制刷新本地战队和选手名录 |
| `/cs2 刷新VRS` | 强制刷新 Valve 世界排名（优先官方 GitHub 源） |
| `/cs2 资讯检查` | 立即检查并推送 RSS 新资讯 |

## RSS 资讯

- 默认订阅 HLTV 官方 RSS：`https://www.hltv.org/rss/news`。
- 首次运行只记录现有新闻 GUID，不补推历史消息，避免刷屏；后续按 GUID 持久化去重。
- 使用 `ETag` / `Last-Modified` 条件请求，HTTP `304` 零重复解析；无效 XML 或拦截页不会污染本地缓存。
- 自动推送先渲染卡片并写入统一 SQLite Outbox，投递失败按退避策略重试，夜间静音群顺延至解除时段。
- 可调用 AstrBot 已配置的对话型 LLM 将英文标题和摘要翻译总结为中文（自动过滤 embedding / TTS / STT 等非对话模型，超时或异常时降级展示原文）。
- 实体提及提醒完全在本地基于已订阅战队/选手词典匹配，不额外消耗 LLM Token，并对青训分队与高频英文通用词做歧义防护。

## LLM 工具

插件注册以下 10 个 AstrBot Function Calling 工具：

```text
query_cs2_events          查询未来三个月顶级赛事
query_cs2_schedule        查询当前或下一个比赛日
query_cs2_bracket         查询正在进行的赛事赛程
query_cs2_news            查询最新 HLTV RSS 资讯
query_cs2_match_status    查询指定战队近期比赛和比分
query_cs2_ranking         查询 CS2 战队世界排名 TOP 20 榜单
query_cs2_h2h             查询两支 CS2 战队历史交手战绩
query_cs2_player          查询指定 CS2 选手近期数据、角色分与荣誉
query_cs2_player_compare  同屏对比 2~3 名 CS2 选手六维能力雷达与正面数据
query_cs2_team            查询指定 CS2 战队当前阵容、排名与近期战绩
```

当用户消息精准命中 CS2 / HLTV 赛事语义关键词时，插件会向当前 LLM 请求附加简短提示，引导模型优先调用对应工具。工具执行受共享冷却、60 秒超时与单次对话最大发图数保护，发送卡片后将真实摘要返回给模型继续回复。

相关配置：

```text
cs2_llm_tools_enabled          启用 LLM 工具
cs2_llm_tool_intent_hint       启用关键词工具提示
cs2_llm_tool_max_image_calls   单次对话最多发送的图片数
```

## 架构概览

### 数据获取与流控（`core/scraper/`）

```text
                        ┌─────────────────────────┐
                        │    业务查询 / 轮询请求    │
                        └────────────┬────────────┘
                                     │
         ┌───────────────────────────┴───────────────────────────┐
         ▼ (VRS 排名优先直连，零 CF 阻力)                         ▼ (HLTV 页面 / RSS / Logo)
┌────────────────────────────────────┐        ┌──────────────────────────────────────────┐
│ Valve 官方 GitHub VRS 数据源         │        │ Fetcher (单飞去重 + SWR 缓存 + 域名白名单) │
│ ValveSoftware/counterstrike_       │        │  · FairPriorityGate: live/user > scan >  │
│   regional_standings               │        │    warm (带用户突发上限与防饿死老化)       │
└────────────────────────────────────┘        │  · RpmLimiter: 滑动窗口强制 cs2_rpm_limit │
                                              │  · HttpClient: 标准 aiohttp + 域名隔离    │
                                              │    Cookie + 代理凭据日志脱敏 + 304 缓存   │
                                              │  · ChallengeHandler: 可插拔防护扩展钩子   │
                                              │    (默认仅识别拦截、指数退避与返回旧缓存) │
                                              └──────────────────────────────────────────┘
```

- **公平优先级与防饿死**：`live` 与 `user` 同享最高优先级（rank 0），用户短突发不会把直播轮询无限延后；`scan` 与 `warm` 随授予次数老化，避免后台任务永久饿死。
- **双层限流**：全局最小请求间隔（`cs2_request_min_gap`）叠加滑动窗口 RPM 限制（`cs2_rpm_limit`），降低高频触发风控的概率。
- **风控识别与退避**：检测到 Cloudflare / WAF 挑战页时默认进入指数退避（`5/10/20/40/60` 分钟），周期扫描期间回落至最近一次有效缓存且不误报故障；如需自定义处理流程，可通过 `ChallengeHandler` 协议注入扩展实现。
- **代理支持**：`cs2_proxy_url` 留空时自动回退读取环境变量 `HTTPS_PROXY` / `HTTP_PROXY`，支持 `http://`、`https://`、`socks4://`、`socks5://`、`socks5h://`，日志输出自动抹除代理账密。

### 独立沙箱卡片渲染（`core/rendering/`）

```text
core/rendering/{match,schedule,profile,digest}_cards.py -> 自动转义 HTML (BASE_CSS + RawHtml)
      │
      ▼
CardRenderer (独立渲染锁 + 32条/32MiB 真 LRU PNG 缓存)
      ├─ 本地离线渲染（默认）: 无头 Chromium (Playwright) / Camoufox
      │    · java_script_enabled=False, offline=True, abort_non_local 拦截一切外部请求
      │    · 自动视口宽度 max(1080, min_width + 140)，宽榜单/对阵图不裁边
      │    · 空闲 cs2_render_idle_timeout (默认 60s) 自动关闭释放内存
      └─ 失败兜底: strip_inline_fonts() 剥离内联字体 -> AstrBot Star.html_render() / T2I
```

### 关键配置项

| 配置字段 | 类型 | 默认值 | 说明 |
| --- | :---: | :---: | --- |
| `cs2_browser_backend` | string | `camoufox` | 浏览器后端：`camoufox` 或 `playwright` |
| `cs2_render_idle_timeout` | int | `60` | 独立卡片渲染浏览器空闲释放超时（秒，`0` 关闭看门狗） |
| `cs2_browser_idle_timeout` | int | `300` | 抓取侧浏览器空闲释放超时（秒，`0` 关闭看门狗） |
| `cs2_browser_recycle_uses` | int | `1` | 浏览器单实例最大复用次数（低内存主机建议保持 `1`） |
| `cs2_browser_recycle_hours` | float | `1.0` | 浏览器单实例最长存活时间（小时） |
| `cs2_request_min_gap` | float | `90` | HLTV 抓取请求最小逻辑间隔（秒） |
| `cs2_rpm_limit` | int | `60` | HLTV 抓取滑动窗口每分钟最大请求数 |
| `cs2_proxy_url` | string | `""` | 专用 HTTP/SOCKS 代理地址，如 `http://127.0.0.1:7890`、`socks5h://127.0.0.1:7892` |
| `cs2_morning_report_enabled` | bool | `true` | 是否启用每日晨报定时推送与启动补推 |
| `cs2_morning_report_time` | string | `"08:30"` | 每日晨报推送时间（严格 `HH:MM`，北京时间） |
| `cs2_event_finale_enabled` | bool | `true` | 是否启用赛事收官卡自动推送 |
| `cs2_major_stage_recap_enabled` | bool | `true` | 是否启用 Major 瑞士轮赛段赛况表推送 |

> 从 v1.8 升级至 v2.0 时，配置模型默认忽略已移除的废弃配置键（`extra="ignore"`），现有配置文件无需手动清理即可平滑加载。

## 数据目录

运行时数据存储在 AstrBot 的：

```text
data/plugin_data/cs2_results/
```

包含统一 SQLite 状态库（`state.sqlite3`，WAL 模式，自动从 v1~v9 及旧版 JSON 文件无损迁移）、页面缓存、Logo 缓存与 Outbox 图片载荷。升级或重装插件不会覆盖该目录。

## 开发与测试

- **架构设计与开发文档**：详见 [DEVELOPMENT.md](DEVELOPMENT.md)
- 仓库已配置 GitHub Actions CI（`.github/workflows/ci.yml`），在 Python 3.11 / 3.12 上自动运行 `ruff check .` 与 `pytest -q`。

本地开发与检查：

```bash
pip install -r requirements.txt -r requirements-dev.txt
ruff check .
python -m pytest -q
```

## 说明

- 本项目为非官方项目，与 HLTV.org 及 Valve 无关联。
- 数据仅用于个人学习和非商业群内使用，请保留合理的抓取间隔与限流配置。
- NapCat 为非官方 QQ 协议实现，使用前请自行评估账号风险。
- 原项目使用 MIT License，字体 Hanken Grotesk 使用 SIL OFL 1.1。

## 致谢

衷心感谢 [canxiaocai](https://github.com/canxiaocai) 开发并开源
[cs2-event-bot](https://github.com/canxiaocai/cs2-event-bot)。原项目完成了 HLTV
赛事跟踪、战报渲染、订阅投递和赛事查询等核心设计，本 AstrBot 移植版是在其基础上
适配 AstrBot 与 NapCat 并完成 v2.0 模块化重构而成的。
