# TokenLoop Pool Plugin (`tokenloop-pool`)

Share idle AI quota, borrow pool credits — one plugin for **Clowder (猫咖)**, **Pi**, **Kimi Code CLI**, **Codex CLI**, and **Claude Code**.

> 中文版说明：[README.md](./README.md)

## What it does

- **Borrow smoothly (main focus)**: attach your CLI to a TokenLoop gateway (default community pool `https://tekii.cn/tokenloop`, or your own self-hosted instance) with your `tl-sk-...` API key. The plugin queries `/api/public/models` and picks **currently available** models automatically (never hardcodes offline models).
- **Works with Codex 0.180+**: Codex CLI dropped `wire_api="chat"`. TokenLoop's `/v1/responses` supports native `codex` OAuth subscriptions **and bridges platform models** (`gpt-6.3-astra`, `deepseek`, `deepseek-v4.1-flash-1214`) to Chat Completions with streaming, tool calls and usage-based billing.
- **Claude Code via `/v1/messages`**: native Anthropic Messages endpoint with `tool_use` conversion. Note: Claude Code is only the agent shell — answers come from pool models (DeepSeek / GPT / etc.), **not Anthropic Claude**.
- **Lend (optional)**: lend Codex / Kimi subscription quota via pairing codes (`tl-pair-...`). Only short-lived `access_token` is pushed to the pool server; your `refresh_token` stays on your machine.

## One-line install (native marketplaces)

### Clowder (猫咖)
```bash
clowder plugin install Skypow2012/tokenloop-pool
# or discover via the built-in GitHub topic scanner:
clowder plugin discover --refresh --query tokenloop
```

### Claude Code
```bash
claude plugin marketplace add Skypow2012/tokenloop-pool
claude plugin install tokenloop-pool@tokenloop-plugins
```

### Codex CLI (0.180+)
```bash
codex plugin marketplace add Skypow2012/tokenloop-pool
codex plugin add tokenloop-pool@tokenloop-plugins --json
```

### Kimi Code CLI
Run inside Kimi TUI:
```text
/plugins install https://github.com/Skypow2012/tokenloop-pool
```
Or browse the plugin's own marketplace catalog:
```text
/plugins marketplace https://raw.githubusercontent.com/Skypow2012/tokenloop-pool/main/kimi-marketplace.json
```

### Pi
```bash
pi install git:github.com/Skypow2012/tokenloop-pool
```
Inside Pi TUI: `/pool-join tl-sk-your-key` hot-registers provider `tokenloop-pool` with live available models (no restart needed).

## Connect CLIs directly without installing a plugin

Open `https://tekii.cn/tokenloop/`, click **API 接入** (top nav), and use the **One-click CLI** cards — commands come pre-filled with your key and live model IDs.

PowerShell:
```powershell
$env:TL_CLIENT="codex"; $env:TL_KEY="tl-sk-your-key"; irm https://tekii.cn/tokenloop/plugin/install.ps1 | iex
```

MCP tools provided (`tokenloop-pool` stdio server, Python 3.10+ stdlib only): `pool_status`, `pool_lend_join`, `pool_lend_stop`, `pool_attach`, `pool_detach`, `pool_gift` (admin only). Restore original configs anytime with `pool_detach`.

## Privacy, security & compliance

- Pool server terminates HTTPS and **can see plaintext prompts/code**. Use trusted circles or self-host for sensitive code.
- Subscription OAuth sharing may violate upstream provider terms or trigger risk controls; use within small trusted groups.
- Internal "credits" are accounting units, not cash and not withdrawable. Review `src/poolctl.py` and `pi/index.ts` before installing.

License: MIT.
