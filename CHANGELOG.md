# Changelog

## 2027-01-02（文档与分发说明同步）

- README / README_EN 补充：TokenHub 论坛 OAuth 一键登录已上线（防重复发赠金、支持账号密码跨设备找回）、元旦邀请加码活动（活动期邀请人奖励 600、新客领 300）、积分永久有效与用完不销号规则、滚动 24 小时 IP 限额与同网络顺延规则。
- 澄清解绑 Key / 退出账号 / 吊销 Key 的区别（普通用户吊销 Key 需联系站长），统一模型实时可用状态口径。
- 仅同步介绍文档与线上插件 zip 内的说明文件，不改变插件功能接口。

## 1.0.0 - 2026-12-30

- Initial public release across Clowder, Pi, Kimi Code, Codex CLI and Claude Code.
- Live model discovery via `/api/public/models` (`pool_attach` and Pi `/pool-join` auto-select online models instead of hardcoded `kimi`/`codex`).
- Codex CLI 0.180+ compatibility via `wire_api="responses"` (independent `tokenloop.config.toml` profile, non-destructive to main `config.toml`).
- Claude Code `/v1/messages` attach also syncs `ANTHROPIC_DEFAULT_HAIKU_MODEL` / `SONNET` / `OPUS` to prevent sub-agent fallback to offline models.
- Kimi CLI attach writes multiple online model aliases and non-interactive `-p` usage hint.
- `pool_status` also surfaces the user's personal referral share link when connected to a TokenLoop pool with referral rewards.
- Kimi custom marketplace file `kimi-marketplace.json` and one-line `tekii.cn` plugin zip distribution.
