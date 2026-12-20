# CS2 Results 插件开发文档

本文档面向继续维护和扩展 `astrbot_plugin_cs2_results` 的开发者。当前开发基线为
`v2.0.0`（2026-12-20），目标运行时为 Python `>=3.11`、AstrBot `>=4.25.3,<5` 与
NapCat/OneBot v11。

## 1. 项目定位

本项目是 [canxiaocai/cs2-event-bot](https://github.com/canxiaocai/cs2-event-bot)
的 AstrBot 移植版，并在 v2.0.0 完成全面模块化重构。它保留并扩展了 HLTV 赛事追踪、
逐图战报、开赛/收官卡、Major 赛段赛况、每日晨报、赛程对阵、排名/交手/选手对比与
订阅告警能力，同时提供原生 AstrBot 命令、LLM Function Calling、独立沙箱离线卡片渲染、
统一 SQLite v10 状态库与主动消息 Outbox 投递。

主要能力：

- 自动追踪 HLTV 顶级赛事直播，在开赛、每张地图结束、Major 瑞士轮赛段结束与赛事收官时推送卡片。
- 支持群个性化推送模式：全量逐图（`full`）/ 仅系列赛完赛卡（`concise`）/ 仅本群主队（`home`）。
- 支持群夜间免打扰静音时段（`/cs2 静音`）、每日晨报（`/cs2 晨报`，默认 `08:30`）与群设置总览（`/cs2 设置`）。
- 支持 `/cs2 赛事`、`/cs2 日程`、`/cs2 赛程 [赛事名]`、`/cs2 战况 <战队>`、`/cs2 排名 [vrs|hltv]`、`/cs2 交手`、`/cs2 查询 选手|战队` 与 `/cs2 对比 <选手A> <选手B> [选手C]`。
- 支持群级、战队级和选手级订阅，结合中文外号词典与青训/高歧义词隔离实现精准 `@` 提醒。
- 轮询 HLTV RSS，经条件请求、去重与对话型 LLM 翻译后向订阅会话推送资讯卡。
- 注册 10 个 AstrBot LLM Function Calling 工具。
- 使用统一 SQLite v10 Outbox 处理 6 类主动投递的重试、禁言顺延、不可达退订、死信重放与重启恢复。

## 2. 总体架构

v2.0.0 采用显式依赖注入的分层架构，彻底移除了旧版单体全局状态与 NoneBot 兼容垫片：

```text
AstrBot 事件 / 命令 / OneBot Notice / LLM 工具
                    |
                    v
    main.py (薄入口) -> core/adapters/astrbot.py (Cs2ResultsPlugin)
                    |
                    v
        core/runtime.py (PluginRuntime 显式容器，零模块全局状态)
          |
          +--> core/storage/     异步单写线程 SQLite v10 + 文件缓存 + 统一 Outbox
          +--> core/scraper/     公平优先级门禁 + RPM 限流 + aiohttp 抓取 + Valve VRS + ChallengeHandler
          +--> core/parsers/     HLTV HTML / RSS / 赛事 / 收官 / 档案纯函数解析器
          +--> core/rendering/   独立离线零 JS 沙箱 CardRenderer + BASE_CSS 主题 + 4 类卡片模块
          +--> core/services/    aliases / entities / delivery / news / finale / tracker / queries
```

三条核心数据流彼此解耦：

```text
自动战报 / 收官 / 晨报:
MatchTrackerService / FinaleService -> 解析 -> CardRenderer 渲染 PNG -> StorageBundle.outbox -> DeliveryWorker -> QQ 群

用户查询 / LLM 工具:
Cs2ResultsPlugin -> QueryService -> 读取缓存 / Fetcher -> CardRenderer -> CommandResult -> 当前会话

RSS 资讯推送:
NewsService -> 条件请求 RSS -> GUID 去重 -> 对话型 LLM 翻译 -> CardRenderer -> 统一 Outbox -> DeliveryWorker -> 订阅会话
```

## 3. 目录职责

| 路径 | 职责 |
| --- | --- |
| `main.py` | 19 行薄入口：将插件根目录加入 `sys.path` 并重导出 `Cs2ResultsPlugin` |
| `metadata.yaml` / `.astrbot-plugin/i18n/` | AstrBot 插件元信息与中英文描述 |
| `_conf_schema.json` / `core/config.py` | AstrBot WebUI 配置表与 Pydantic `Config`（100% 字段对齐，`extra="ignore"`） |
| `core/security.py` | `hltv_match_url()` 白名单校验、`validate_hhmm()` 时间校验、`redact_proxy_url()` 脱敏 |
| `core/runtime.py` | `PluginRuntime` 容器，统一管理所有服务实例、后台任务生命周期与无泄漏重载 |
| `core/domain/models.py` | 全链路强类型领域模型（比赛、赛程、档案、排名、收官、Major 赛段、资讯、Outbox、订阅） |
| `core/domain/errors.py` | 分级异常体系与结构化 `CommandResult`（替代旧版异常控制流） |
| `core/domain/majors.py` | Major 历史冠军星标数据与昵称冲突消歧 |
| `core/storage/db.py` | 异步单写线程 SQLite 引擎（WAL、`busy_timeout=15000`）与 v1..v10 自动迁移 |
| `core/storage/subscriptions.py` | 群订阅、推送模式、静音时段、晨报开关、个人目标与 UMO 读写 |
| `core/storage/catalog.py` | 白名单、去重记录、战队名录、VRS 排名、选手队伍缓存、收官状态、Major 赛段缓存、RSS 状态 |
| `core/storage/outbox.py` | 统一通用 Outbox（支持 `map`/`start`/`morning`/`finale`/`major_stage`/`news` 6 类投递） |
| `core/storage/cache.py` | 原子写文件缓存（HTML 页面与 Logo 图片）与周期清理 |
| `core/scraper/gate.py` | `FairPriorityGate`、滑动窗口 `RpmLimiter` 与指数 `ChallengeBackoff` |
| `core/scraper/http_client.py` | 基于 `aiohttp` 的标准传输层、重定向后 Host 白名单、域名隔离 Cookie、代理脱敏与 304 条件请求 |
| `core/scraper/challenge.py` | 纯挑战/拦截页识别、XML 就绪检测与可插拔 `ChallengeHandler` 协议 |
| `core/scraper/vrs_source.py` | Valve 官方 GitHub 仓库（`ValveSoftware/counterstrike_regional_standings`）VRS 直连解析 |
| `core/scraper/fetcher.py` | 单飞去重（`_inflight`）+ SWR 缓存 `Fetcher` 门面与只读健康检查 `check_health()` |
| `core/parsers/` | `common.py`、`matches.py`、`events.py`、`finale.py`、`profiles.py`、`rss.py` 纯解析模块 |
| `core/rendering/engine.py` | 独立沙箱 `CardRenderer`、真 LRU 字节限额 `PngCache`、自适应视口与瘦身 T2I 兜底 |
| `core/rendering/theme.py` | 暖米色设计系统（`BASE_CSS`）、默认转义原语 `esc()` 与 `RawHtml` |
| `core/rendering/*_cards.py` | `match_cards.py`、`schedule_cards.py`、`profile_cards.py`、`digest_cards.py` 卡片构造器 |
| `core/services/aliases.py` | 中英文战队/选手俗称映射、规范化、排名仲裁与安全退订匹配 |
| `core/services/entities.py` | RSS 本地实体匹配（含高歧义英文词与青训/分队负向前瞻隔离） |
| `core/services/delivery.py` | `DeliveryWorker` 统一消费 6 类 Outbox、错误分类、禁言即时唤醒与死信管理 |
| `core/services/news_service.py` | RSS 轮询、对话型 LLM 筛选/翻译、突发限流与静音顺延入队 |
| `core/services/finale_service.py` | 赛事收官卡与 Major 多赛段晋级表检测、宽限重抓与 SQLite 30 天缓存 |
| `core/services/tracker.py` | `MatchTrackerService` 直播追踪、补报、白名单/名录/VRS 同步、每日晨报与周期清理 |
| `core/services/queries.py` | `QueryService` 命令路由、单飞赛程查询、权限/参数校验与结构化 `CommandResult` |
| `core/adapters/astrbot.py` | 原生 `Cs2ResultsPlugin(Star)` 适配层：命令入口、Notice 处理、10 个 LLM 工具与 T2I 绑定 |
| `tests/` | 单元测试、最小 AstrBot 测试桩与脱敏 HLTV HTML fixture（`tests/fixtures/`） |
| `.github/workflows/ci.yml` | GitHub Actions CI（Python 3.11 / 3.12 自动执行 `ruff check .` 与 `pytest -q`） |
| `scripts/build_release.ps1` | 发布 ZIP 打包脚本（自动排除测试、CI、本地字体、缓存与开发配置） |

## 4. AstrBot 接入与运行时生命周期

### 4.1 插件入口与 `PluginRuntime`

入口类 `Cs2ResultsPlugin(Star)` 位于 `core/adapters/astrbot.py`，根目录 `main.py` 仅做路径挂载与重导出。

`initialize()` 负责：

1. 将 WebUI 配置解析为 `Config`（自动忽略已废弃的旧版配置键，并对历史遗留后端值平滑回退为 `camoufox`）。
2. 解析数据目录、AstrBot 管理员 QQ 列表与本机 T2I 回调。
3. 构造单一 `PluginRuntime` 实例（持有 `storage`、`fetcher`、`renderer`、`delivery`、`finale`、`tracker`、`news`、`queries` 与全部后台任务句柄）。
4. 调用 `await runtime.start()` 完成 SQLite 建库/迁移、配置订阅同步与后台循环拉起。

`terminate()` 调用 `await runtime.stop()`，按顺序置位停止信号、取消并等待所有后台任务退出、关闭 `queries`、`fetcher`、`renderer` 浏览器与 SQLite 单写线程，确保 AstrBot 重载插件时零任务/句柄泄漏。

### 4.2 原生事件、命令与权限

v2.0.0 采用原生 AstrBot 事件模型与结构化返回值，彻底告别旧版兼容垫片与异常控制流：

- `@filter.command("cs2")` 为唯一公开命令入口，构造 `CommandContext` 调用 `QueryService.dispatch()`，返回结构化 `CommandResult(messages, images, ok, summary, error_code, mentions)`。
- 适配层 `_send_result()` 显式区分 `Comp.Plain` 与 `Comp.Image.fromBytes`，不会误将普通文本路径当作本地图片读取。
- 所有 5 组群管理命令族（`订阅`/`退订`/`取消`、`模式`、`静音`、`晨报`、`资讯订阅`/`资讯退订`，大小写不敏感）均统一通过 `_resolve_member_role()` 校验群主/群管理员/AstrBot 管理员身份。
- `remember_origins()` 在内存缓存已记录 UMO，未变化时 0 次 SQLite 写入。
- `handle_onebot_notice()` 防御非 dict `raw_message` 与非法 ID；收到 `lift_ban` 时立刻调用 `delivery.clear_group_mute(gid)` 唤醒顺延队列；收到机器人退群/被踢时原子退订该群的战报与资讯两类订阅。

### 4.3 主动发送

主动发送依赖 `unified_msg_origin`（`<platform_id>:GroupMessage:<group_id>` / `<platform_id>:FriendMessage:<user_id>`），优先读取 SQLite 中保存的 origin，缺失时回退当前 `aiocqhttp` 平台实例；每次发送均为每条消息独立构造新的 `MessageChain` 组件实例，避免跨群共享可变组件对象。

## 5. 后台任务

`PluginRuntime.start()` 通过 `_spawn_background()` 登记并去重以下后台任务：

| 任务名 | 调度方式 | 职责 |
| --- | --- | --- |
| `poll-loop` | 持续循环 | 串行公平调度直播扫描、单场追踪、补报扫描与到期赛事收官检查 |
| `outbox-loop` | 事件驱动循环 | 消费统一 `outbox_deliveries`（6 类投递），支持即时唤醒与租约续期 |
| `startup-refresh` | 启动异步初始化 | 延迟后预热 Logo、名录、VRS 与按需补推当日晨报 |
| `news-poll` | 周期循环 | 按 `cs2_news_poll_interval` 轮询 HLTV RSS |
| `event-warm-loop` | 固定间隔 | 保鲜进行中赛事的赛程页缓存（有活跃直播时自动避让） |
| `featured-loop` | 每日定时 | 每日 `cs2_featured_refresh_hour:00` 刷新白名单、Logo 与名录 |
| `cleanup-loop` | 每日定时 | 每日 `cs2_cache_cleanup_hour:20` 清理过期缓存、旧 Outbox 载荷与数据库维护 |
| `vrs-loop` | 每日定时 | 每日 `cs2_vrs_refresh_hour:30` 刷新 Valve VRS 排名 |
| `morning-report-loop` | 每日定时 | 按 `cs2_morning_report_time`（北京时间）生成并投递每日晨报 |

所有每日任务通过 `_run_daily()` 维护 `last_run_date` 并防止提前唤醒导致的同日毫秒级双触发；异常回调使用标准库 `logger.error(..., exc_info=exc)` 记录。

## 6. 赛事追踪与收官流程

- **启动顺序保障**：存在订阅群且白名单为空时，`poll_once()` 保证先完成首次 `refresh_whitelist()` 再进入 `scan_live()`。
- **公平调度**：`poll_once()` 限制单轮连续直播追踪突发次数，并在超期 `scan_backstop()` 与 `check_due_events()` 之间轮换额度，避免并发直播饿死补报或收官检测。
- **推送模式语义**：`concise` 模式独立记录 `concise:final` 投递键，仅在 `series_over=True` 时推送最终决胜图（并在决胜图提前一轮结束时自动补齐）；`home` 模式只推送本群主队相关比赛。
- **卡死追踪清理**：`_prune_stuck_follows()` 仅在比分/完赛图/Rating 指纹真实变化时刷新进展时间戳，并在超过 `cs2_stuck_follow_hours` 后清理长期挂起场次。
- **收官与 Major 多赛段**：常规轮询传入 `force_earlier=False` 不覆盖未来结束时间，系列赛完赛时传入 `force_earlier=True` 且强制 `max_age=0` 消除 4 小时缓存延迟；Major 各赛段 HTML 与参赛队落库 30 天 `major_stage_cache`（不受 24 小时文件缓存清理影响），支持 2 赛段/3 赛段 Major 动态组合并在缺 MVP/阵容时按 `cs2_event_finale_grace_*` 宽限重抓。

## 7. 持久化（SQLite v10）

运行时数据位于 `<AstrBot data>/plugin_data/cs2_results/`，核心数据库为 `state.sqlite3`（当前 schema 版本 **`10`**）：

- 通过独立单线程 `ThreadPoolExecutor(max_workers=1)` 串行化全部 SQLite 操作，启用 `journal_mode=WAL`、`synchronous=NORMAL`、`foreign_keys=ON`、`busy_timeout=15000`，避免阻塞事件循环与 `database is locked`。
- 启动时自动按序从 v1..v9 迁移至 v10，并幂等导入全部旧版 JSON 状态文件，完整保留历史订阅、排名与待发队列。

### 7.1 核心数据表（v10）

| 表名 | 用途 |
| --- | --- |
| `metadata` | `schema_version`、各任务最近刷新时间、会话 origin 等键值状态 |
| `subscriptions` | 群订阅、推送模式（`full`/`concise`/`home`）、静音时段与晨报开关 |
| `subscription_targets` | 群内用户的个人战队/选手订阅 |
| `player_team_cache` | 选手当前所属队伍缓存 |
| `team_index` | 本地战队名录（排名、名次变化、Logo 与国家） |
| `vrs_ranking` | Valve VRS 世界排名（按 `team_id` 键控，兼容同队多阵容消歧） |
| `whitelist_events` | 顶级赛事白名单（替代旧版 JSON） |
| `pushed_maps` / `done_matches` | 已推地图与已完赛去重记录（替代旧版 JSON） |
| `event_logos` | 赛事 Logo URL 映射（替代旧版 JSON） |
| `event_finale_state` / `event_finale_pushes` | 赛事收官状态、持久化 `end_unix`、宽限重试计数与已推记录 |
| `major_stage_cache` | 30 天 Major 多赛段 HTML 与参赛队缓存 |
| `morning_reports` | 每日晨报推送记录 |
| `news_subscribers` / `news_seen_guids` / `news_http_cache` | RSS 订阅会话、GUID 去重与 ETag/Last-Modified/XML 缓存（替代旧版 JSON） |
| `outbox_batches` | 统一 Outbox 批次与已落盘 PNG/文本载荷元数据（6 类：`map`/`start`/`morning`/`finale`/`major_stage`/`news`） |
| `outbox_deliveries` | 统一逐目标投递状态机（`pending`/`sent`/`retry`/`dead`/`cancelled`/`expired`）、租约与 mentions |

### 7.2 Outbox 关键语义

- **Payload-first**：先完成卡片渲染与文件原子落盘，再通过 `prepare_and_commit_batch()` 写入 SQLite，杜绝渲染异常留下空载荷孤儿记录。
- **错误分级**：连接建立前网络异常归类为可重试 `transient`；发送后超时归类为 `ambiguous`；临时禁言顺延且不计入重试次数，超过 `cs2_mute_defer_max_hours` 标记为 `expired`（而非误报 `dead`）；永久群不可达自动原子退订该群的战报与资讯订阅。
- **文件缓存**：`cache/`（HTML 页面）与 `logos/`（队标与赛事图标）采用临时文件 + `os.replace` 原子落盘，并由每日 `cleanup-loop` 清理过期条目。

## 8. 命令与 LLM 工具

### 8.1 命令体系

- 公开命令涵盖查询（`赛事` / `日程` / `赛程` / `战况` / `排名` / `交手` / `查询 选手|战队` / `对比` / `资讯` / `资讯状态`）、个人订阅（`订阅 战队|选手` / `退订 战队|选手` / `我的订阅` / `设置`）与群管理（`订阅` / `退订` / `模式` / `静音` / `晨报` / `资讯订阅` / `资讯退订`）。
- 调试管理命令仅限调试群或超级管理员私聊：`状态`、`验证`、`测试 [比赛ID|URL|晨报]`、`重试投递 [批次ID]`、`刷新名录`、`刷新VRS`、`资讯检查`。
- `/cs2 赛程` 使用实例级 `_inflight_schedules` 单飞合并并发请求，避免重复抓取与重复发送。

### 8.2 LLM 工具

10 个 `@filter.llm_tool` 均接收 `**_kwargs` 兼容模型额外参数，复用 `QueryService` 与共享冷却，包在 60 秒超时保护内，仅在真实发送图片后计入 `cs2_llm_tool_max_image_calls`，失败时返回真实错误摘要。意图提示 `_matches_cs2_llm_intent()` 采用窄词边界正则，避免误命中日常词汇。

## 9. 抓取与流控设计（`core/scraper/`）

### 9.1 优先级与限流

`FairPriorityGate` 采用单事件循环无锁同步状态转换（取消安全，绝不死锁），优先级顺序为：

```text
live (rank 0) == user (rank 0) > scan (rank 1) > warm (rank 2)
```

- `live` 与 `user` 同处最高层，按 FIFO 公平放行；`user` 允许有限突发槽位且**不推进** `_next_grant_at`，保证连续用户查询不会饿死直播追踪。
- `scan` 与 `warm` 每经过 `age_grants`（默认 4）次授予自动升级 1 级，避免后台任务永久饥饿。
- `RpmLimiter` 以 60 秒滑动窗口全局强制执行 `cs2_rpm_limit`，与 `cs2_request_min_gap` 共同约束出站频率。

### 9.2 传输层、安全与扩展钩子

- **VRS 优先官方源**：`refresh_vrs()` 优先调用 `core/scraper/vrs_source.py` 从 `ValveSoftware/counterstrike_regional_standings` 拉取 VRS 快照，不可达时再回退 HLTV `/valve-ranking/teams`。
- **标准传输与白名单**：`HttpClient` 使用标准 `aiohttp` 与域名隔离 `DomainCookieStore`，所有方法（含重定向后最终 URL）强制校验 Host 白名单（页面：`hltv.org` / `www.hltv.org`；资源附加 `img-cdn.hltv.org`），所有日志经过 `redact_proxy_url()` 脱敏。
- **单飞与 SWR**：`Fetcher` 对同 URL 并发缓存未命中做 `_inflight` 单飞合并，支持 fresh TTL 与 stale-while-revalidate 后台刷新。
- **防护识别与 `ChallengeHandler`**：`challenge.py` 提供精确的 `is_challenge_html()`、`is_error_html()` 与 `is_xml_ready()` 检测。默认 `DefaultChallengeHandler` 仅执行拦截识别、指数退避（`5/10/20/40/60` 分钟）与旧缓存降级，不包含自动化验证码绕过逻辑；需要对接自定义网络通道或交互验证的环境，可通过 `ChallengeHandler` 协议向 `Fetcher` 注入扩展实现。`/cs2 验证` 调用只读 `fetcher.check_health()` 汇报连通性与拦截状态。

## 10. 独立沙箱卡片渲染（`core/rendering/`）

- **完全解耦**：`CardRenderer`（`core/rendering/engine.py`）拥有独立的 `_render_lock`、浏览器进程与空闲看门狗（`cs2_render_idle_timeout`，默认 60 秒），与抓取层零共享锁，抓取退避或慢请求永不阻塞卡片渲染。
- **后端回退链**：无头 Chromium（Playwright）→ 无头 Camoufox → `strip_inline_fonts()` 剥离约 176KB 内联 base64 字体后的轻量 AstrBot `Star.html_render()` 远端 T2I（60 秒超时）。
- **离线零 JS 沙箱**：渲染上下文强制 `java_script_enabled=False`、`offline=True`，并通过 `context.route("**/*", abort_non_local)` 拒绝一切 `http(s)://`、`file://`、`127.0.0.1`、`ws://` 与 `data:text/html` 子请求，仅放行 `about:blank` 与安全内联 `data:` 图片/字体/CSS。
- **自动视口与真 LRU 缓存**：视口宽度按 `max(1080, min_width + 140)` 自动扩展（防止 1060px 榜单与 1200px 对阵图裁边）；`PngCache` 实行 32 条与 32 MiB 双上限真 LRU，计算缓存键前剥离易变页脚时间戳，并返回前校验 PNG 魔数头。
- **统一主题与默认转义**：`theme.py` 提供共享 `BASE_CSS`、响应式 `cmd_row()` 与默认转义工具 `esc()` / `RawHtml`，所有 4 个卡片模块（`match_cards.py`、`schedule_cards.py`、`profile_cards.py`、`digest_cards.py`）复用统一组件。

## 11. 新增配置约定

新增配置时必须保持以下位置 100% 同步：

1. `core/config.py`：字段、默认值、边界与校验器。
2. `_conf_schema.json`：WebUI 类型、默认值、中文描述与提示（单测 `tests/test_config_and_schema.py` 自动校验两者严格一致）。
3. 实际消费该配置的业务代码。
4. 单元测试与文档（`README.md` / `DEVELOPMENT.md`）。

## 12. 本地开发、测试与 CI

### 12.1 环境搭建

```bash
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt -r requirements-dev.txt
playwright install chromium
```

Windows PowerShell：

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt -r requirements-dev.txt
playwright install chromium
```

### 12.2 测试与静态检查

仓库配置了 `.github/workflows/ci.yml`，在 `push` 与 `pull_request` 时于 Python `3.11` 与 `3.12` 环境自动执行 `ruff check .` 与 `pytest -q`。

本地开发建议按改动模块定向运行单个测试文件实现毫秒级反馈，发版或提交 PR 前运行全量检查：

```bash
# 日常定向单测（推荐，快速反馈）
python -m pytest tests/test_config_and_schema.py -q
python -m pytest tests/test_parsers_matches_rss.py -k test_parse_match -q

# 提交前完整检查（与 CI 一致）
ruff check .
python -m pytest -q
```

测试通过 `tests/conftest.py` 注入最小 AstrBot 桩，并使用 `tests/fixtures/` 中已脱敏的 HLTV HTML fixture，不依赖真实 NapCat 或外网请求。覆盖范围包括：

- `test_config_and_schema.py`：配置边界、legacy 兼容、`_conf_schema.json` 严格对齐与 URL/时间安全校验。
- `test_storage.py`：SQLite v1..v10 迁移、JSON 无损导入、单写并发安全、统一 Outbox 状态机与文件缓存。
- `test_scraper_and_gate.py`：优先级门禁、防饿死、RPM 限流、挑战识别、重定向白名单、代理脱敏、单飞与 Valve VRS 解析。
- `test_parsers_matches_rss.py`、`test_parsers_events_finale.py`、`test_parsers_profiles.py`：HLTV 赛事/赛程/对阵/收官/Major 赛段/档案/排名/RSS 解析契约。
- `test_rendering.py`：沙箱离线隔离、自动视口、LRU 字节上限缓存、瘦身 T2I 兜底、XSS 转义与各类卡片生成。
- `test_aliases_and_entities.py`：中文外号映射、排名仲裁、退订边界、青训分队与高歧义英文词隔离。
- `test_delivery_and_news.py`、`test_tracker_and_finale.py`、`test_queries_runtime_adapter.py`：投递工人、RSS 服务、赛事追踪/收官、命令查询、运行时重载与 AstrBot 适配层。

### 12.3 在 AstrBot 中联调

1. 将插件目录放入 AstrBot 的 `data/plugins/` 并安装 `requirements.txt` 与对应浏览器内核（`playwright install chromium`，可选 `camoufox fetch`）。
2. 在 WebUI 启用或重载插件，配置至少一个调试群或订阅群。
3. 使用 `/cs2 状态`、`/cs2 验证` 与 `/cs2 测试 <比赛ID|晨报>` 验证抓取连通性、本地沙箱渲染与发送链路。

## 13. 常见修改入口

| 需求 | 入口模块 |
| --- | --- |
| 新增或修改 `/cs2` 子命令 | `core/services/queries.py`、`core/adapters/astrbot.py`、`core/rendering/digest_cards.py` |
| 扩展 HLTV 页面或 RSS 解析 | `core/parsers/*.py`、`core/domain/models.py` 与 `tests/fixtures/` |
| 新增或调整卡片样式 | `core/rendering/theme.py` 与 `core/rendering/*_cards.py` |
| 调整渲染引擎或沙箱策略 | `core/rendering/engine.py` |
| 新增持久化状态或表结构 | `core/storage/db.py`（提升 schema 版本并写迁移）及对应 repository |
| 修改主动投递与重试策略 | `core/services/delivery.py`、`core/storage/outbox.py` |
| 修改直播追踪、晨报或收官逻辑 | `core/services/tracker.py`、`core/services/finale_service.py` |
| 调整中文外号或 RSS 实体匹配 | `core/services/aliases.py`、`core/services/entities.py` |
| 新增或调整 LLM 工具 | `core/adapters/astrbot.py` 中的 `@filter.llm_tool` 方法 |
| 调整抓取流控、VRS 源或防护扩展 | `core/scraper/{gate,http_client,challenge,vrs_source,fetcher}.py` |

## 14. 当前已知边界

v1.8 阶段遗留的未接入配置项、废弃浏览器后端、模块级全局状态、`cs2_rpm_limit` 未实现以及渲染/抓取共享看门狗问题已在 v2.0.0 全部清理或解决。当前仍存在以下边界：

- `/cs2 战况 <战队>` 基于关注赛事日程与近期赛果窗口过滤，不等价于查询任意战队的全历史赛绩（全历史交手请用 `/cs2 交手`，近期赛果与阵容请用 `/cs2 查询 战队`）。
- 自动化测试覆盖核心逻辑与 AstrBot 适配桩，真实 AstrBot + NapCat + 在线 HLTV 端到端链路仍需实机联调验证。
- 默认 `core/scraper/` 仅提供合规请求、限流退避与只读探测；在云主机 IP 遭遇严格 Cloudflare 拦截时，需配合高质量代理网络或自行实现 `ChallengeHandler` 扩展。

## 15. 发布打包检查

发布前至少完成：

1. 核对 `metadata.yaml` 版本号与 `.astrbot-plugin/i18n/{zh-CN,en-US}.json` 描述一致。
2. 运行 `ruff check .` 与 `python -m pytest -q` 全量通过。
3. 执行 `scripts/build_release.ps1` 生成发布包，确认压缩包包含 `main.py`、`core/`、`metadata.yaml`、`requirements.txt`、`_conf_schema.json`、`assets/fonts/HankenGrotesk-Variable.ttf`、`.astrbot-plugin/i18n/`，且不含 `tests/`、`.github/`、`scripts/`、`assets/fonts/local/`、`requirements-dev.txt`、`pyproject.toml`、`data/`、`__pycache__` 或任何内部文档。
4. 在真实 AstrBot 环境中验证插件重载、命令查询、本地渲染与主动推送。

## 16. 参考

- AstrBot 插件开发指南：<https://docs.astrbot.app/dev/star/plugin-new.html>
- AstrBot 项目：<https://github.com/AstrBotDevs/AstrBot>
- Valve 官方 CS2 VRS 仓库：<https://github.com/ValveSoftware/counterstrike_regional_standings>
- 原始 CS2 Event Bot：<https://github.com/canxiaocai/cs2-event-bot>
- 本插件仓库：<https://github.com/Almighty-ap/astrbot_plugin_cs2_results>
