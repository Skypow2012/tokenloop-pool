---
description: 一键把指定 CLI 接入 TokenLoop 共享池
---

用户参数：`$ARGUMENTS`
约定格式：`<client: kimi|codex|claude|generic> [mode: pool-only|official-first|pool-first] [model=<模型id>]`，可省略，默认 `kimi` / `pool-only`。例如：`codex pool-only`、`claude`、`kimi pool-only model=deepseek-v4.1-flash-1214`。不指定 `model` 时让插件自动挑选池内当前在线可用模型。

请执行：
1. 解析 client 与 mode，非法值请提示用户并给出支持范围，不要擅自猜测其他客户端名。
2. 调用 MCP 服务 `tokenloop-pool` 的 `pool_attach` 工具（入参为 `client`、`mode`，若解析出 `model=` 则一并传 `model`；借用 Key 与池地址未传时由插件读取已保存配置）。若返回缺少 `buyer_key` 等错误，提示用户先填写 Key（例如猫咖插件设置页，或对应 CLI 的配置命令）后重试，不要把 Key 打印到聊天里。
3. 把返回的配置文件路径、备份路径、生效方式/重载步骤/启动命令**如实逐条转述**给用户，并补充以下对应提醒：
   - **Claude Code（client=claude）**：接入后跑的是池内模型（如 Kimi/Codex/DeepSeek/GLM），**不是 Anthropic Claude**，返回的 `model` 字段也是真实池内模型名；只是借用了 Claude Code 的 Agent 外壳与工具循环。环境变量方式通常需要重开终端或重启 Claude Code 会话才完全生效。
   - **Codex（client=codex）**：生成独立的 `~/.codex/tokenloop.config.toml`（profile，模型默认取池内当前在线模型，使用原生 Responses 接口，服务端已支持桥接到 `gpt-6.3-astra`/`deepseek`），不改主 `config.toml`；使用 `codex --profile tokenloop`（或插件返回的包装脚本）启动，临时换模型加 `-m <模型id>`。
   - **Kimi Code（client=kimi）**：在 Kimi 内 `/reload` 后选择池模型，或用工具返回的主别名 `kimi -m tokenloop/<模型id>` 启动（以返回的 `hint` 为准；非交互 `-p` 模式不要加 `--auto`/`--yolo`）。
   - **恢复原配置**：可随时运行 `/tokenloop-pool:pool-detach <client>`（或对应客户端的 detach 命令）调用 `pool_detach` 回滚。
