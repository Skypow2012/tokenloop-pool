---
description: 断开指定 CLI 与 TokenLoop 共享池的连接并恢复原配置
---

用户参数：`$ARGUMENTS`
约定格式：`kimi|codex|claude|all`，省略时默认为 `all`。

请执行：
1. 将目标客户端规范化为 `kimi`、`codex`、`claude` 或 `all`（空参数用 `all`）。非法值请提示用户重新输入，不要执行断开。
2. 调用本插件 MCP 服务 `tokenloop-pool` 的 `pool_detach` 工具（参数名以工具 schema 为准，通常 `client` 或 `target` 传上述值；若 schema 只接受单个客户端，则按 `all` 的含义逐个调用 `kimi`、`codex`、`claude`）。
3. 把返回的恢复结果、备份还原文件路径、是否需要 `/reload` 或重启 CLI 等信息如实报告给用户。若某客户端原本未接入池子而跳过，明确说明“无需恢复/原本未接入”，不要谎报已修改文件。
