<p align="center"><img src="./assets/logo-dark.png" alt="TokenLoop" width="360"></p>

<p align="center">
  <a href="https://github.com/Skypow2012/tokenloop-pool/stargazers"><img src="https://img.shields.io/github/stars/Skypow2012/tokenloop-pool?style=social" alt="GitHub stars"></a>
  <a href="https://github.com/Skypow2012/tokenloop-pool/blob/main/LICENSE"><img src="https://img.shields.io/badge/license-MIT-blue.svg" alt="MIT"></a>
  <a href="https://tekii.cn/tokenloop/"><img src="https://img.shields.io/badge/pool-tekii.cn-38F2D4" alt="Community Pool"></a>
</p>

# TokenLoop 共享额度池插件（tokenloop-pool）

一句话定位：一个仓库同时提供 **猫咖（Clowder）v2 扩展、Pi 原生包、Kimi Code / Claude Code / Codex 插件与 Skill**，让有闲置 Codex / Kimi Code 订阅的用户一键出借短效调用额度，也让额度不够用的用户一键借池、随时恢复原配置。

> 发布状态：已发布公开仓 **https://github.com/Skypow2012/tokenloop-pool**（GitHub topic `clowder-plugin` 可被猫咖 `plugin discover` 官方发现，另见 [English README](./README_EN.md)）。Claude 官方目录（claude.ai/directory/manage）与 Kimi 官方合作伙伴 Curated 目录属厂商人工/门户审核项，在审核通过前可直接用下方各端官方市场命令从本仓安装。安装前建议审阅源码。

## 最新动态（2027-01-02 元旦更新）

- **TokenHub 论坛一键登录已上线**：官网「我的积分账户」点「使用 Tokenhub 论坛账号登录」，邮箱已验证的论坛号直接领 300 积分并自动关联钱包，二次登录找回同一钱包、不重复发赠金；也支持「账号密码注册」跨设备找回钱包。已完成 OAuth 2.0 + PKCE 公网全流程实测。
- **元旦限时邀请加码（截至 2027-01-08 00:00 北京时间）**：朋友通过你的专属链接领 300 积分，朋友真实成功消费满 20 积分后你得 **600** 积分（常规 300），你打开页面或刷新余额时自动结算到账；活动结束自动恢复常规奖励。
- **积分与账号规则统一透明**：积分是池内共享记账单位（不可提现、不充值），**永久有效、不设到期清零**；「积分用完」（余额为 0）**不销号、不清零、不回收钱包**，可继续出借或邀请赚分。新手赠金同一公网 IP 在滚动 24 小时内合计最多领 10 个、全站最多 200 个（邀请链接、账号注册、Tokenhub 首登合并计数）；邀请奖励每邀请人滚动 24 小时最多结算 20 份，同一公网出口 IP（同网络）前 3 份即时结算，超出部分保留待发放、不作废，在后续窗口自动补发（不影响好友正常领 300 和聊天）。
- **解绑 / 退出 / 吊销分清**：「解绑 Key」只删本机浏览器保存的 Key（不会吊销服务端 Key），「退出账号」只结束本机登录状态，两者都不丢钱包积分；Key 泄露需要吊销时请联系站长处理。可用模型与积分单价以官网实时卡片和 `GET https://tekii.cn/tokenloop/api/public/models` 为准（不可用型号自动标「不可用」并禁选，首屏加载先显示「状态检测中」不闪假可用）。

## 近期更新（2027-01-01 元旦更新）

- **Kimi K3.2 Flash 包月池已上线**：公开模型名填 `kimi`（前端卡名「Kimi K3.2 Flash（包月池）」，亦兼容 `k3.2-flash` 别名），上游实走 K3.2 Flash；此外 DeepSeek V4.1 Flash 1214 持续在线，共享 Gemini / GPT 视号源空闲开放。实时状态以 `GET https://tekii.cn/tokenloop/api/public/models` 为准。
- **AI 一句话帮号主上架**：页面包月面板新增「一键复制给 AI 的上架指令」按钮；专属 AI 说明书 **[lend.md](https://tekii.cn/tokenloop/lend.md)**（支持 Kimi / Codex 包月 OAuth 配对码自助上池与 GLM Coding 包月 Key 直挂，含保护参数与自检步骤）。本机推送脚本 `agent.py` 只把短效 `access_token` 推给池子，`refresh_token` 不出本机。
- **给 AI 读的自动接入选项**：**[llms.txt](https://tekii.cn/tokenloop/llms.txt)** —— 把链接发给 Claude Code / Codex / Kimi Code，AI 会自助领 300 共享积分（不充值、不卖积分、欠费上限 0）并在独立配置文件里完成接入与测试。

## 工作原理（文字版架构图）

```text
出借方本机（Windows / macOS / Linux）                    TokenLoop 池服务器
┌──────────────────────────────────┐                 ┌──────────────────────────┐
│ Codex / Kimi 官方登录态            │                 │ 池根：https://.../tokenloop │
│  ├─ refresh_token：只留在本机！    │                 │  ├─ /api/public/models   │
│  └─ 本机连接器 poolctl lend       │ ── HTTPS 只推短效 access_token ──▶ │  ├─ /api/user/session     │
│     （后台常驻自动续推）           │   （配对码一次性兑换绑定关系）   │  └─ /v1/chat/completions  │
└──────────────────────────────────┘                 │     /v1/messages         │
                                                     └────────────┬─────────────┘
借用方本机                                                          │ HTTPS（池端终止 TLS）
┌──────────────────────────────────────────────────────────────────▼─────────────┐
│ 方式 A：CLI 直连池子（pool-only）—— Kimi / Codex / Claude Code / Pi 直接请求池子    │
│ 方式 B：本机混合网关（official-first / pool-first）—— 官方优先或临期池额度优先自动切换│
│ 方式 C：猫咖扩展设置页同步 provider 给 Pi 成员；Pi 原生扩展注册独立 provider 热生效    │
└─────────────────────────────────────────────────────────────────────────────────┘
```

- **refresh_token 不出出借本机**：池服务器接收的是出借端推送的短效 `access_token`，用于代发池内请求。
- **借用 Key**：在官网一键免费领取 300 积分自动签发（或用 Tokenhub 登录 / 账号密码注册自动签发）的 `tl-sk-...`，借用方的 CLI、Pi 扩展或本机网关凭它调用。
- **前置依赖**：本机 `PATH` 中有 Python（Windows 用 `python`，类 Unix 默认 `python3`）。MCP 与 hook 会调用 `src/poolctl.py` 与 `src/hook_runner.py`，出借连接器还依赖插件随仓分发的 `vendor/` 脚本；发行包需包含完整目录，不要只拷清单文件。

## 目录结构

```text
clowder-plugin.json                 # 猫咖 v2 扩展清单（settings + hook + 直挂 MCP + skill）
package.json / pi/index.ts          # Pi package 声明与原生 TypeScript 扩展（4 个斜杠命令）
kimi.plugin.json                    # Kimi Code 插件清单
commands/*.md                       # Kimi / Claude Code 共用斜杠命令模板
.claude-plugin/plugin.json          # Claude Code 插件清单
.claude-plugin/marketplace.json      # Claude Code 单仓市场（source: "./"）
.mcp.json                           # Claude Code 插件根 MCP（裸映射 + ${CLAUDE_PLUGIN_ROOT}）
.codex-plugin/plugin.json           # Codex 插件清单
codex-mcp.json                      # Codex 插件 MCP（{ "mcpServers": ... }）
.agents/plugins/marketplace.json    # Codex 单仓市场（local source path "./"）
skills/tokenloop-pool/SKILL.md      # 各端通用 Skill
src/                                # poolctl.py（MCP/CLI）、hook_runner.py（猫咖 hook）
vendor/                             # 出借连接器脚本（由发行方随仓放入）
```

本插件提供 6 个 MCP 工具：`pool_status`（池余量/钱包/本机状态）、`pool_lend_join`（配对出借）、`pool_lend_stop`（停止出借）、`pool_attach`（外部 CLI 接入）、`pool_detach`（恢复原配置）、`pool_gift`（仅管理员发礼包，需 `admin_token`）。

---

## 0. 最快上手：池站直下插件包 + 一键命令（无需 GitHub）

> 2026-12-30 起插件核心支持**自动发现池内在线可用模型**：`pool_attach` / `/pool-join` 不再写死 `kimi`/`codex`（这两个经常在池里显示「供应紧张」），而是自动查询 `/api/public/models` 挑选当前可用模型（默认优先 `deepseek-v4.1-flash-1214`，可手动指定 `--model` 覆盖）。

### 各平台原生市场一键安装速查

- **猫咖（命令行）**：`clowder plugin install Skypow2012/tokenloop-pool`（或 `clowder plugin discover --refresh --query tokenloop` 从官方 topic 发现）
- **Claude Code**：`claude plugin marketplace add Skypow2012/tokenloop-pool && claude plugin install tokenloop-pool@tokenloop-plugins`
- **Codex CLI（0.180+）**：`codex plugin marketplace add Skypow2012/tokenloop-pool && codex plugin add tokenloop-pool@tokenloop-plugins --json`
- **Kimi Code CLI**（在 Kimi TUI 内执行）：`/plugins install https://github.com/Skypow2012/tokenloop-pool`
  或在 TUI 内浏览本插件目录源：`/plugins marketplace https://raw.githubusercontent.com/Skypow2012/tokenloop-pool/main/kimi-marketplace.json`
- **Pi**：`pi install git:github.com/Skypow2012/tokenloop-pool`（在 Pi TUI 运行 `/pool-join tl-sk-你的Key` 热接入在线模型）

### 借用方一键接入（自动下载插件包并写入对应 CLI 配置）

浏览器打开 TokenLoop 页面并点顶部「API 接入」，顶部「一键接入 Codex CLI / Kimi Code / Claude Code」卡片已自动填好你的 Key 与当前可用模型，直接点「复制一键接入命令」即可。或手动执行：

**Windows PowerShell：**
```powershell
$env:TL_CLIENT="codex"; $env:TL_KEY="在这里填入你的 tl-sk Key"; irm https://tekii.cn/tokenloop/plugin/install.ps1 | iex
```
（`TL_CLIENT` 可改 `kimi` / `claude`；可选 `$env:TL_MODEL="gpt-6.3-astra"` 指定模型；Kimi 如需同时设为默认加 `$env:TL_SET_DEFAULT="1"`。）

**macOS / Linux bash：**
```bash
TL_CLIENT=kimi TL_KEY="在这里填入你的 tl-sk Key" bash -c "$(curl -fsSL https://tekii.cn/tokenloop/plugin/install.sh)"
```

**恢复原配置（detach）：**
```powershell
$env:TL_CLIENT="detach"; $env:TL_TARGET="all"; irm https://tekii.cn/tokenloop/plugin/install.ps1 | iex
```

插件 zip 直下地址：`https://tekii.cn/tokenloop/plugin/tokenloop-plugin.zip`。下载解压后也可用下方各端的原生 marketplace 命令安装本地目录。
各端接入后启动方式（默认模型以实际下发为准，可用 `pool_status` 查看当前在线可用模型）：
- Kimi：`kimi -m tokenloop/<模型id>`（非交互 `kimi -m tokenloop/<模型id> -p "任务"`，**`-p` 不能叠加 `--auto` 或 `--yolo`**）。
- Codex：`codex --profile tokenloop`（或包装脚本 `~/.tokenloop/bin/tokenloop-codex`）。Codex 0.180 只支持 `wire_api="responses"`；池端 `/v1/responses` 已桥接平台模型（`gpt-6.3-astra`、`deepseek` 系列等）到 Chat Completions，原生 `codex` OAuth 池保持原生透传。
- Claude Code：重开终端后运行 `claude`（实际生成的是池内模型，**不是 Anthropic Claude**）。

---

### 自助上架号赚积分（无需管理员审批，网页或 Skill 均可）

- **网页**：打开 `https://tekii.cn/tokenloop/` 绑定你的钱包 Key 后，展开聊天页下方「上架我的号赚积分」面板：
  - 支持填入 **GLM API Key（`glm_api` → 池内 `glm`）**、**Kimi API Key（`kimi_api` → `kimi`）**、**DeepSeek API Key（`deepseek_api` → `deepseek` 系列）**，或自定义 OpenAI 兼容 Base URL。
  - 也支持生成**绑定你钱包的订阅号配对码**（Kimi / Codex OAuth 推送，refresh_token 不出本机）。
- **Skill / MCP 工具**（新版插件含 10 个工具）：`pool_supply_add`（上架 API Key）、`pool_supply_overview`（查看我的收益与每个号赚了多少）、`pool_supply_manage`（停用/启用/测试/删除）、`pool_self_pair`（生成订阅号配对码）；`pool_lend_join` 不传 `pairing_code` 时自动用你的买家 Key 签发归属你钱包的配对码。
- **统一调用与分成**：调用方无感模型来源（统一模型名调用），优先路由到可用用户供给、异常/限流自动回退平台线路；用户供给调用默认扣 10% 服务费后把 **90% 积分实时划入号主钱包**（积分内部记账不可提现）。

## 1. 猫咖（Clowder）

### 安装

- **界面**：设置 → 插件 → `+ 添加`，粘贴 Git 仓 URL（`https://github.com/Skypow2012/tokenloop-pool`）或本地目录 `<本地路径>`。若插件位于仓子目录，填对应子路径。
- **命令行**：
  ```bash
  clowder plugin install https://github.com/Skypow2012/tokenloop-pool
  # 或本地目录
  clowder plugin install <本地路径>
  ```
  （注意 `--data` 等旗标放在子命令源路径之前：`clowder plugin install --data <db路径> <本地路径>`。）

### 借用接入（Pi 成员）

1. 进入已安装的「TokenLoop 共享额度池」插件设置页。
2. 确认 `共享池地址`（默认 `https://tekii.cn/tokenloop`），填入 `借用调用 Key（tl-sk-...）`。
3. 先点 **「测试连接」**，确认池子可达且 Key 有效，再点 **保存**。
4. `自动同步猫咖 TokenLoop 服务商（供 Pi 成员选用）`（`enable_pi_provider`）默认开启。它只在猫咖多账号 API 服务商里新增/更新 TokenLoop，**不会自动修改任何现有成员**。随后在成员设置里把模型选为 `tokenloop/kimi` 或 `tokenloop/codex`——**具体 `<provider.id>` 以设置保存/测试返回结果为准**（若与现有 id 冲突，猫咖会给出实际 id）。
5. `借入路由模式`：
   - `pool-only`：直连共享池；
   - `official-first`：本机官方优先，额度耗尽自动借池（需本机网关）；
   - `pool-first`：优先烧共享池临期额度（需本机网关）。
6. `外部 CLI 自动接入`（`auto_attach_client`）默认 `none`，不会在后台悄悄改你的外部 Kimi/Codex/Claude 配置；需要接入时可在对话里让猫调用 `pool_attach`，或用插件命令模板。

### 出借

在设置页选好 `出借账号类型`（`codex` 或 `kimi`），把管理后台生成的一次性配对码填进 `出借配对码（可选，一次性）` 并保存：插件会把本机该账号加入出借并后台续推，**同一配对码只自动兑换一次**。保持 `出借推送后台常驻` 开启即可自动续期推送。

### 为什么不做 iframe 面板？

猫咖插件 iframe 受 CSP `connect-src 'none'` 限制，面板里无法直接拉取接口数据。因此本插件**刻意不提供 `uiSlots` iframe 面板**，交互全部通过「设置页 + 测试连接 + MCP 工具 / 技能」完成：插件启用后 `tokenloop-pool` MCP 服务与 Skill 会同步给各 CLI/猫成员，直接在对话里对猫说“看下共享池余额”“帮我用配对码出借 Codex”“把 Kimi 接入池子”即可。

---

## 2. Pi 单独使用（不依赖猫咖）

```bash
pi install https://github.com/Skypow2012/tokenloop-pool
# 或本地目录（本地包不复制源码，直接按路径加载；个人安装写入隔离前的 ~/.pi/agent/settings.json）
pi install <本地路径>
```

扩展声明在 `package.json` 的 `pi` 字段（`extensions: ["./pi/index.ts"]`、`skills: ["./skills/tokenloop-pool"]`），无第三方运行时 `dependencies`，本地离线即可安装。

在 Pi TUI 里使用：

- `/pool-join tl-sk-你的Key`：热注册 `tokenloop-pool` provider 并写入 `<TOKENLOOP_PLUGIN_HOME 或 ~/.tokenloop>/pi-extension.json`（原子写入、0600 权限尽力设置），**无需重启**。也支持 `/pool-join key=tl-sk-... url=https://tekii.cn/tokenloop`；不带参数时会用已保存配置重连。
- 输入 `/model` 选择 `tokenloop-pool/kimi`、`tokenloop-pool/codex`、`tokenloop-pool/deepseek`、`tokenloop-pool/glm`。provider 名固定为 `tokenloop-pool`，不会与猫咖同步出来的 `tokenloop` 冲突，两者可共存。
- `/pool-status`：查询 `<池根>/api/public/models` 与钱包余额（POST `/api/user/session`），不触发 LLM 调用。
- `/pool-leave`：从当前会话注销 `tokenloop-pool` provider，**保留配置文件**；下次直接 `/pool-join` 即可恢复。删除 `pi-extension.json` 可彻底清除。
- `/pool-lend <配对码> [codex|kimi]`：调用 `python -X utf8 src/poolctl.py lend --pairing-code ... --kind ... --json` 启动后台出借推送。

扩展读取配置优先级：环境变量 `TOKENLOOP_POOL_URL` / `TOKENLOOP_BUYER_KEY` 高于 `pi-extension.json`；若只设了环境变量 `TOKENLOOP_API_KEY` 和 `TOKENLOOP_POOL_URL`，也会用 `$TOKENLOOP_API_KEY` 方式注册。所有错误日志只写 stderr，不污染 RPC JSONL stdout。

> 安全提醒：Pi 扩展以当前用户权限运行，安装任何第三方包前请审阅源码（本扩展仅使用 Node 内置模块与全局 `fetch`）。

---

## 3. Kimi Code CLI

在 Kimi TUI 内执行：

```text
/plugins install https://github.com/Skypow2012/tokenloop-pool
```
```text
/plugins install <本地路径>
```

然后 `/reload`（或 `/new` 开新会话）。本地安装会被复制到 `$KIMI_CODE_HOME/plugins/managed/tokenloop-pool/`，原目录后续修改需重新安装。可运行 `/plugins info tokenloop-pool` 查看清单诊断。

使用方式：

- 斜杠命令：`/tokenloop-pool:pool-status`、`/tokenloop-pool:pool-lend <配对码> codex`、`/tokenloop-pool:pool-attach kimi pool-only`、`/tokenloop-pool:pool-detach all`。
- 直接在对话里说“查看共享池状态 / 用我的配对码出借 Codex”，模型会按 Skill 调 `tokenloop-pool` MCP 工具。
- 本地隔离实测（Kimi Code 0.31.1）：`/plugins info tokenloop-pool` 显示 `Status: enabled | state: ok`，Skills (1)、MCP servers (1/1 enabled)；新会话自动连接 `plugin-tokenloop-pool:tokenloop-pool`（stdio，6 个工具），输入 `/tokenloop-pool:` 可补全出上述 4 个命令。

若希望 **Kimi 主会话模型本身**走池子：让插件调用 `pool_attach`（`client=kimi`）自动写配置，或在 `config.toml` 里手动加 provider/model（也可运行 `/provider` 交互添加）后 `/reload`。手动模板示例：

```toml
[providers.tokenloop]
type = "openai"
base_url = "https://tekii.cn/tokenloop/v1"
api_key_env = "TOKENLOOP_BUYER_KEY"   # 也可直接写 api_key = "tl-sk-..."；用环境变量则先设置该变量

[models."tokenloop/kimi"]
provider = "tokenloop"
model = "kimi"                  # 发送给池子的真实模型名
max_context_size = 128000
```

生效与 `model` 参数示例：重载后选 `tokenloop/kimi`，或命令行直接指定模型别名启动：

```bash
# 先在环境变量里准备好借用 Key（若上面用 api_key_env）
# bash: export TOKENLOOP_BUYER_KEY=tl-sk-...   PowerShell: $env:TOKENLOOP_BUYER_KEY="tl-sk-..."
kimi -m "tokenloop/kimi"
```

`pool_attach` 写好的模型别名以它返回的说明为准。

---

## 4. Codex CLI

本仓在 `.agents/plugins/marketplace.json` 声明了单插件本地市场 `tokenloop-plugins`，插件 `source.path` 为 `"./"`（仓根）。

```bash
codex plugin marketplace add https://github.com/Skypow2012/tokenloop-pool
# 或本地目录
codex plugin marketplace add <本地路径>

codex plugin add tokenloop-pool@tokenloop-plugins --json
codex plugin list --json
```

- 插件声明 `"mcpServers": "./codex-mcp.json"`，`codex-mcp.json` 中 stdio 服务使用 `"cwd": "./"` + 相对脚本 `"./src/poolctl.py"`。Codex 0.180 安装器会把清单引用的 MCP JSON **原样复制**进 `$CODEX_HOME/plugins/cache/<市场>/<插件>/<版本>/`（不改写文件文本）；运行时解析配置时把相对 `cwd: "./"` 锚定到该缓存插件根目录，因此 Python 打开 `./src/poolctl.py` 始终落在已安装插件目录内（无需手填绝对路径）。实测不要在 Codex 的 `args` 里用 `${CLAUDE_PLUGIN_ROOT}`（不会被 Codex 展开）。
- 本地隔离实测（Codex 0.180）：`skills/list` 识别出已启用技能 `tokenloop-pool:tokenloop-pool`（`pluginId: tokenloop-pool@tokenloop-plugins`），`mcpServerStatus/list` 实际启动 MCP 子进程并拿到全部 6 个工具 schema。
- 出借/借用也可通过 Skill 或直接跑脚本：CLI `poolctl.py` 支持 `lend --pairing-code <code> --kind codex|kimi --json`（默认后台推送）和 `lend-stop --json`。
- 让 Codex 模型走池子：调用 `pool_attach`（`client=codex`），或运行 `python src/poolctl.py attach --client codex` 生成独立的 `~/.codex/tokenloop.config.toml`（**不修改主 `config.toml`**），之后用 `codex --profile tokenloop` 启动。恢复原配置调用 `pool_detach` / `python src/poolctl.py detach --client codex`（具体子命令以 `poolctl.py --help` 为准）。

---

## 5. Claude Code

```bash
claude plugin marketplace add https://github.com/Skypow2012/tokenloop-pool
# 或本地目录
claude plugin marketplace add <本地路径>

claude plugin install tokenloop-pool@tokenloop-plugins
claude plugin details tokenloop-pool@tokenloop-plugins
```

Claude Code 会自动发现插件根目录的 `commands/`、`skills/` 与 `.mcp.json`；`.mcp.json` 使用 `${CLAUDE_PLUGIN_ROOT}/src/poolctl.py`，Claude Code 在逐项启动 MCP 时会替换该变量为实际插件目录（本仓为单仓根目录 `source: "./"`，已在 Claude Code 2.1.358 实测 marketplace add、install、list、details 全部通过）。`claude plugin details` 会把插件命令组件列在组件清单中并显示 `MCP servers (1)`；MCP 在客户端内的完整注册名形如 `plugin:tokenloop-pool:tokenloop-pool`。`claude mcp list` 出于安全策略不会在未信任的工作目录里启动 stdio MCP（显示 `Not checked (folder not trusted...)`），在已信任目录运行 `claude` 后即可健康检查与调用。

### 不改插件、直接用环境变量直连池子的 Anthropic Messages 端点

池子提供 `/v1/messages`。Claude Code 会在 `ANTHROPIC_BASE_URL` 后自动拼 `/v1/messages`，因此 `ANTHROPIC_BASE_URL` 填**池根**（不带 `/v1`）：

**PowerShell：**
```powershell
$env:ANTHROPIC_BASE_URL = "https://tekii.cn/tokenloop"
$env:ANTHROPIC_AUTH_TOKEN = "在这里填入你的 tl-sk Key"
$env:ANTHROPIC_MODEL = "kimi"
$env:ANTHROPIC_SMALL_FAST_MODEL = "kimi"
claude
```

**bash：**
```bash
export ANTHROPIC_BASE_URL="https://tekii.cn/tokenloop"
export ANTHROPIC_AUTH_TOKEN="在这里填入你的 tl-sk Key"
export ANTHROPIC_MODEL="kimi"
export ANTHROPIC_SMALL_FAST_MODEL="kimi"
claude
```

> **重要（请用户务必知悉）**：Claude Code 只是借用其 **Agent 外壳与工具循环**，实际生成内容的是池内 **Kimi / Codex / DeepSeek / GLM** 等模型，**绝不是 Anthropic Claude**！接口返回的 `model` 字段也是真实池内模型名。若希望把池模型映射到特定 Claude 模型别名，以 `pool_attach`（`client=claude`）返回的配置为准。不要把官方 Claude 订阅 OAuth 令牌当作池子 Key 配置；订阅 OAuth 互借共享还存在上游风控/封号风险。

---


### 自部署参考：Responses → Chat Completions 桥接模块

本仓 `bridge/responses_bridge.py` 就是线上用于让 Codex CLI 0.180+（仅支持 `wire_api="responses"`）调用平台模型的桥接模块源码（MIT，含独立回退模式，可单独拷进你的网关项目）。它把 Responses 的 `input`/`tools`/`function_call` 转成 Chat `messages`/`tools`，再把非流式 JSON 或流式 SSE 转回 `response.created` / `response.output_text.delta` / `response.completed` 事件序列。

## 隐私、安全与合规章节

- **池服务器能看到明文 prompt 与代码**：HTTPS 在池端终止，你的代码、工具定义、文件内容与对话上下文对池服务器运营者是可见的。请勿在不可信公共池里处理商业机密、未公开漏洞、生产凭证或个人敏感数据；建议使用熟人/团队小池或完全自部署池子。`https://tekii.cn/tokenloop` 仅是社区体验池，不是官方托管承诺。
- **出借 token 边界**：`refresh_token` 留在出借者本机，连接器只向池服务器推送短效 `access_token`；但持有有效 `access_token` 的一方在有效期内即可代发请求。出借订阅额度可能触发上游厂商的风控、并发限制或服务条款审查，**仅限熟人小圈子互助**。
- **凭证保管**：`buyer_key`（`tl-sk-...`）与 `admin_token` 属于敏感凭证，不要贴到公开 issue、群聊或截图中；Pi 配置文件保存在用户目录 `.tokenloop/`（或 `TOKENLOOP_PLUGIN_HOME`），Windows 上请依赖用户目录 ACL，不要放进项目共享目录。
- **积分记账**：池内钱包/礼包“积分”是平台内部记账单位，不等于法币或现金，不可提现；积分永久有效、用完不销号。`pool_gift` 仅限管理员使用（发放赠送积分）。
- **开源审计**：本插件不含闭源二进制，Pi 扩展只用 Node 标准库与 `fetch`，Python 逻辑集中在 `src/` 与 `vendor/`，安装前可自行审阅网络请求与文件写入路径。

## 补充实测说明（与 `tekii.cn/tokenloop` 联调验证）

- 池子服务端已原生支持 Anthropic `POST /v1/messages`（含 `/messages` 别名与 `/v1/messages/count_tokens`），兼容 `x-api-key` 与 `Authorization: Bearer`，并支持多轮 `tool_use`/`tool_result` 工具调用转换。Claude Code 直连 `ANTHROPIC_BASE_URL=<池根地址，不带 /v1>` 即可。
- `poolctl attach --client codex` 会写独立的 `<CODEX_HOME>/tokenloop.config.toml` 并写入 `<CODEX_HOME>/.env` 的 `TOKENLOOP_POOL_API_KEY`。Codex 0.180 实测 `.env` 会自动加载，且 **`.env` 里的值优先于同名进程环境变量**——若要改换池子 Key，用 `poolctl attach` 更新或 `poolctl detach --client codex` 清理即可，`detach` 会精准移除该 `.env` 键。
- Claude Code 默认请求模型为 `claude-opus-*` 且 `max_tokens` 很大，因此 `poolctl attach --client claude` 会同时写入 `ANTHROPIC_MODEL` 与 `ANTHROPIC_SMALL_FAST_MODEL`（默认 `kimi`，可改 `codex`）并在 settings.json 中保留其他原有字段；`detach` 只还原当前仍等于我们写入值的键，不覆盖你后续手动改的配置。池子管理端可将 `max_hold_output_tokens` 通过 `POST /api/pricing` 调整（线上已设为 16384）。
