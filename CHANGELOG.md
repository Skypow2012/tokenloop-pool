# Changelog

## 1.0.0 - 2026-12-30

- Initial public release across Clowder, Pi, Kimi Code, Codex CLI and Claude Code.
- Live model discovery via `/api/public/models` (`pool_attach` and Pi `/pool-join` auto-select online models instead of hardcoded `kimi`/`codex`).
- Codex CLI 0.180+ compatibility via `wire_api="responses"` (independent `tokenloop.config.toml` profile, non-destructive to main `config.toml`).
- Claude Code `/v1/messages` attach also syncs `ANTHROPIC_DEFAULT_HAIKU_MODEL` / `SONNET` / `OPUS` to prevent sub-agent fallback to offline models.
- Kimi CLI attach writes multiple online model aliases and non-interactive `-p` usage hint.
- `pool_status` also surfaces the user's personal referral share link when connected to a TokenLoop pool with referral rewards.
- Kimi custom marketplace file `kimi-marketplace.json` and one-line `tekii.cn` plugin zip distribution.
