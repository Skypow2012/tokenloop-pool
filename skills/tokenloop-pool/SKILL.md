---
name: tokenloop-pool
description: TokenLoop 共享额度池接入指南。当用户提到共享额度、TokenLoop、出借 Codex/Kimi 额度、借用共享池、额度不够借池、配对码出借、一键接入或断开共享池时使用。
---

# TokenLoop 共享额度池

本 Skill 指导你通过本插件的 MCP 服务 `tokenloop-pool`（工具名在不同客户端可能显示为带前缀的全名）帮助用户借用或出借共享额度。

## 池子与端点

- 社区体验池默认地址：`https://tekii.cn/tokenloop`（也可使用用户自建池地址）。
- 公开模型是动态变化的：先查 `GET <池根>/api/public/models` 或调 `pool_status` 看 `status` 为可用（`available`）的模型。截至 2026-12-30 稳定在线的是 `deepseek-v4.1-flash-1214`（别名 `deepseek`）与 `gpt-6.3-astra`（显示名 GPT-6.3 Codex）；`kimi`、`codex`、`glm` 经常处于 `busy`（供应紧张）或 `offline`，不要把它们写死成默认模型。
- 协议端点（池根 URL 后拼 `/v1`）：
  - OpenAI 兼容：`POST <池根>/v1/chat/completions`（流式与非流式、工具调用均已实测）；`POST <池根>/v1/responses` 支持原生 `codex`（OAuth 池）及平台模型 `gpt-6.3-astra`、`deepseek`、`deepseek-v4.1-flash-1214` 桥接（Codex CLI 0.180+ 只支持 `wire_api="responses"`）。
  - Anthropic Messages 兼容：`POST <池根>/v1/messages`（Claude Code 可直连，但跑的是池内模型）
- 鉴权：借用方使用 `tl-sk-...` 调用 Key（Bearer 或 `api_key`）；借用前必须确认用户已拿到自己的 Key。

## MCP 六个工具及调用时机

1. `pool_status`：查询池内公开模型与额度余量、当前借用钱包余额、本机网关状态、本机出借推送状态。状态类询问优先调用它，不要编造数字。
2. `pool_lend_join`：把本机 Codex 或 Kimi 账号加入出借。入参用一次性配对码（通常 `pairing_code`，可选 `kind`: `codex`/`kimi`）。配对码由用户在池管理后台生成（形如 `tl-pair-...`）。默认后台推送，access_token 过期前自动续推。
3. `pool_lend_stop`：停止本机出借推送，不修改借用配置。用户说“停止出借/别推了”时调用。
4. `pool_attach`：把外部 CLI 接入共享池。常见参数 `client`（`kimi`、`codex`、`claude`、`generic`）与 `mode`（`pool-only`、`official-first`、`pool-first`），以及可选 `model`（不填自动从池子在线可用模型里挑最优的，不写死 `kimi`）和 `set_default`（Kimi 是否设为默认）。借用 Key/池地址未给时读取已保存设置。调用后把返回的配置路径、`model`、重载与启动指引如实转述给用户。
5. `pool_detach`：恢复被 `pool_attach` 改动的客户端配置。参数 `client`（或 `kimi|codex|claude|all`，以工具 schema 为准，默认 `all`）。
6. `pool_gift`：仅池管理员发放礼包/充值积分，需要已配置 `admin_token`。普通用户不要主动调用，也不要把普通借用 Key 当管理员令牌使用。

## 自助把号上架到池子赚积分（号主侧，2026-12-30 新增，已上线）

用户想「把自己的号/Key 挂进池子赚积分」时，无需管理员手工审批，引导以下三种方式：

1. **在 CLI 对话里用 API Key 一键上架（支持 GLM / Kimi / DeepSeek）**：
   - 先确认本插件已配置用户的 `buyer_key`（身份与收益归属钱包，未配置请让用户提供他自己的 `tl-sk-...` Key 或去网页绑定 Key）。调用 `pool_supply_add`：`channel` 传 `glm_api`（GLM 号，别人用模型名 `glm` 调用）/ `kimi_api`（Kimi 号，用 `kimi` 调用）/ `deepseek_api`（DeepSeek 号，用 `deepseek` 系列调用）；传用户的 `api_key`（上游 Key 会加密存储在服务端，回复里绝不回显明文），可指定 `base_url`、`upstream_model` 与月度保护上限 `monthly_cap_yuan`（默认 50，0 为不限）。
   - 收益规则：别人用统一模型名调用时自动派单给该号；用户供给订单按平台规则（默认 10% 服务费）把约 90% 消费积分自动划入**号主钱包余额**，实时可在网页「我的积分账户」或 `pool_supply_overview` 查看。
   - 查收益与列表：调 `pool_supply_overview`（返回可用积分、累计赚回积分、每个号赚了多少/接了多少单/状态）。
   - 停用/恢复/测试/删除：调 `pool_supply_manage`（`action` = `disable` / `enable` / `test` / `delete` + `key_id`）。
2. **上架订阅号 OAuth 额度（Kimi / Codex 登录态，本机自动续推）**：
   - 在当前电脑：直接调 `pool_lend_join` **不传 `pairing_code`**（只传 `kind: "kimi"` 或 `"codex"`）——会用买家 Key 自动签发归属该钱包的配对码并后台推送。
   - 想在另一台已登录订阅的电脑上跑：调 `pool_self_pair` 拿配对码和后台推送命令，到那台机器执行；或让用户打开网页「我的号池」面板点「生成配对码」复制一键命令。
3. **网页可视化上架**：用户打开 `https://tekii.cn/tokenloop/` 绑定自己的 Key 后，在聊天页下方「上架我的号赚积分 · 我的号池收益」面板直接填 Key 或生成订阅号配对码，可实时看每个号赚了多少积分。
4. **风控与安全红线**：必须如实告知：池服务器能看到明文 prompt；OAuth 互借受上游条款与风控约束（号主保护线用于保护号主自用额度）；积分是平台内部记账单位不可提现；绝不替用户自动对外发推广帖。

## 典型对话操作流

- **出借**：
  1. 让用户去池管理后台生成一次性配对码，并确认出借类型（Codex 还是 Kimi Code）。
  2. 调 `pool_lend_join`（或 Pi 内 `/pool-lend <配对码> [codex|kimi]`）。
  3. 告诉用户推送已在后台运行、如何查看状态（`pool_status`）、如何停止（`pool_lend_stop`）。
  4. 提醒：出借的是订阅额度使用权，refresh_token 留在出借本机，池服务器只拿到用于代发请求的短效 access_token。
- **借用**：
  1. 确认用户已有池地址与 `tl-sk-...` Key（猫咖插件设置页保存即可，无需把 Key 反复贴进聊天）。
  2. 用户想在猫咖/Pi 内用：猫咖勾 `enable_pi_provider` 后选在线可用模型（以 `pool_status` 和设置返回的 provider.id 为准）；Pi 单独使用运行 `/pool-join tl-sk-...` 后 `/model` 选 `tokenloop-pool/<在线模型id>`（`/pool-join` 会自动拉取在线可用模型）。
  3. 用户想改外部 CLI 默认模型走向：先说明影响，再调 `pool_attach`，完成后转述生效步骤（Kimi `/reload` 或 `kimi -m <返回的主别名如 tokenloop/deepseek-v4.1-flash-1214>`，非交互用 `kimi -p` 且**不能**叠加 `--auto` 或 `--yolo`；Codex `codex --profile tokenloop` 或返回的包装脚本，临时换模型加 `-m <模型id>`；Claude Code 需重开终端/会话并确认环境变量生效）。恢复原配置用 `pool_detach`。
  4. 只是单次借用不想改配置：直接用环境变量或一次性启动参数（见 README）。

## 安全红线（必须遵守）

- 绝不在回复、日志或工具输出说明里打印完整 `buyer_key`、`admin_token`、`push_token`；需要展示时只用末 4 位掩码。也不要主动向无关第三方透露这些凭证。
- 绝不编造池余量、钱包余额、配对码或安装成功状态；查不到就如实说查不到。
- **必须明确告知**：Claude Code 接入池子后，只是借用它的 Agent 外壳与工具循环，实际生成回答的是池内 Kimi/Codex/DeepSeek/GLM 等模型，**不是 Anthropic Claude**，返回的 `model` 字段也是真实池内模型名。
- 订阅 OAuth / 订阅额度互借存在上游风控与封号风险，只适合熟人小圈子互助；池内“积分”是平台内部记账，不等于现金。使用公开社区池前提示隐私边界。
