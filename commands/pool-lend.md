---
description: 使用一次性配对码出借本机 Codex/Kimi 订阅额度（后台推送）
---

用户参数：`$ARGUMENTS`
约定格式：`<一次性配对码> [codex|kimi]`（例如 `tl-pair-xxxx codex`；账号类型省略时默认 `codex`）。

请按以下步骤处理：
1. 若 `$ARGUMENTS` 为空或没有提供配对码：**不要编造配对码**，直接提示用户前往 TokenLoop 池管理后台生成一次性配对码（形如 `tl-pair-...`），再重新运行本命令并附上类型（`codex` 或 `kimi`）。若参数中的类型不在 `codex|kimi` 范围内，也请提示更正。
2. 参数有效时，调用本插件 MCP 服务 `tokenloop-pool` 的 `pool_lend_join` 工具（工具全名可能带 MCP 前缀），传入配对码与账号类型（参数名以工具 schema 为准，通常为 `pairing_code`、`kind`）。若工具尚未出现在当前会话，提示用户先 `/reload`（Kimi）或重启/刷新 MCP 连接后再试。
3. 如实报告返回结果。成功后告诉用户：本机短效 `access_token` 推送已在后台常驻运行，`refresh_token` 不出本机；可通过 `pool_status` 查看推送状态，或调用 `pool_lend_stop` 停止出借。
4. 不要向无关第三方泄露配对码；回复中不要完整回显配对码。
