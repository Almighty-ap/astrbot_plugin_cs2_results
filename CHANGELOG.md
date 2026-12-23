# 更新日志

## v2.0.0 — 2026-12-20

### 新增

- 全面重构为 `core/` 分层架构（配置、存储、解析、渲染、服务、适配层），移除旧版根目录单体文件。
- 补全 Cloudflare Turnstile 自动过盾：三阶贝塞尔拟真点击、等待放行、指纹伪装与 `cf_clearance` 自动收割。
- 新增 265 项单元测试与 CI。

### 修复

- 修复 HLTV 新闻卡片封面图不显示：`img-cdn.hltv.org` 对 aiohttp 的 TLS 指纹返回 `HTTP 403 text/plain: sig_invalid`，`Fetcher.fetch_bytes()` 在下载失败后回退 `curl_cffi`（Chrome impersonate）重新下载封面。实测 66,572 字节 JPEG 下载成功并进入新闻卡 HTML（`news-cover` data URI）。
- 修复 AstrBot `@filter.llm_tool` / `@filter.on_llm_request` / 事件 handler 未绑定插件实例（`missing 1 required positional argument: 'event'/'req'`）。
- 修复 `战况 <战队>` 查询被顶级赛事白名单过滤导致 TYLOO 等非白名单赛事显示“近期没有找到”。
- 修复 `is_cloudflare_page` 对已放行 HLTV 正常页面的误判。
