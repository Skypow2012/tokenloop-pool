import * as fs from "node:fs";
import * as os from "node:os";
import * as path from "node:path";
import { spawn } from "node:child_process";
import type { ExtensionAPI } from "@earendil-works/pi-coding-agent";

declare const __dirname: string;

const PROVIDER_NAME = "tokenloop-pool";
const DEFAULT_POOL_ROOT = "https://tekii.cn/tokenloop";
const CONFIG_FILE_NAME = "pi-extension.json";

interface PoolConfigFile {
	baseUrl?: string;
	apiKey?: string;
	[key: string]: unknown;
}

function stateDir(): string {
	const override = process.env.TOKENLOOP_PLUGIN_HOME?.trim();
	return override ? override : path.join(os.homedir(), ".tokenloop");
}

function configPath(): string {
	return path.join(stateDir(), CONFIG_FILE_NAME);
}

function redact(text: string): string {
	return String(text ?? "")
		.replace(/tl-sk-[A-Za-z0-9_-]{12,}/g, "tl-sk-***")
		.replace(/tl-push-[A-Za-z0-9_-]{8,}/g, "tl-push-***")
		.replace(/tl-pair-[A-Za-z0-9_-]{8,}/g, "tl-pair-***");
}

function logError(message: string): void {
	console.error(`[tokenloop-pool] ${redact(message)}`);
}

function normalizePoolUrl(raw: string): { root: string; v1: string } {
	let cleaned = String(raw || "").trim().replace(/\/+$/, "");
	if (!cleaned) cleaned = DEFAULT_POOL_ROOT;
	if (/\/v1$/i.test(cleaned)) {
		const root = cleaned.slice(0, -3).replace(/\/+$/, "");
		return { root, v1: `${root}/v1` };
	}
	return { root: cleaned, v1: `${cleaned}/v1` };
}

function readConfigFile(): PoolConfigFile {
	try {
		const raw = fs.readFileSync(configPath(), "utf8");
		const parsed = JSON.parse(raw);
		return parsed && typeof parsed === "object" ? (parsed as PoolConfigFile) : {};
	} catch {
		return {};
	}
}

function effectiveConfig(): { baseUrl: string; apiKey: string } {
	const file = readConfigFile();
	const envUrl = process.env.TOKENLOOP_POOL_URL?.trim() || "";
	const envKey = process.env.TOKENLOOP_BUYER_KEY?.trim() || "";
	return {
		baseUrl: envUrl || (typeof file.baseUrl === "string" ? file.baseUrl.trim() : ""),
		apiKey: envKey || (typeof file.apiKey === "string" ? file.apiKey.trim() : ""),
	};
}

const MODEL_PREFERENCE = ["deepseek-v4.1-flash-1214", "gpt-6.3-astra", "deepseek", "glm", "kimi", "codex"];
const BUSY_STATUSES = new Set(["offline", "busy", "unavailable", "error", "capped"]);
const FALLBACK_IDS = ["deepseek-v4.1-flash-1214", "deepseek"];

async function fetchUsableModelIds(root: string): Promise<string[]> {
	try {
		const res = await fetch(`${root}/api/public/models`, {
			signal: AbortSignal.timeout(5000),
			headers: { Accept: "application/json" },
		});
		if (!res.ok) return [...FALLBACK_IDS];
		const body: any = await res.json();
		const list = Array.isArray(body?.models) ? body.models : [];
		const ids: string[] = [];
		for (const item of list) {
			if (typeof item === "string" && item.trim()) ids.push(item.trim());
			else if (item && typeof item.id === "string") {
				if (!BUSY_STATUSES.has(String(item.status || "")) && item.available !== false) ids.push(item.id);
			}
		}
		const uniq = Array.from(new Set(ids));
		if (!uniq.length) return [...FALLBACK_IDS];
		return uniq.sort((a, b) => {
			const ia = MODEL_PREFERENCE.indexOf(a), ib = MODEL_PREFERENCE.indexOf(b);
			return (ia < 0 ? 99 : ia) - (ib < 0 ? 99 : ib);
		});
	} catch {
		return [...FALLBACK_IDS];
	}
}

function buildModels(ids: string[]) {
	const defs = ids.map((id) => ({ id, name: id === "gpt-6.3-astra" ? "GPT-6.3 Codex (Pool)" : `Pool ${id}`, reasoning: true }));
	return defs.map((m) => ({
		type: "chat" as const,
		id: m.id,
		name: m.name,
		reasoning: m.reasoning,
		input: ["text" as const],
		cost: { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 },
		contextWindow: 128000,
		maxTokens: 8192,
	}));
}

function maskKey(key: string): string {
	if (!key) return "(未设置)";
	return key.length >= 4 ? `****${key.slice(-4)}` : "****";
}

function tokenizeArgs(args: string): string[] {
	const matches = String(args || "").match(/"[^"]*"|'[^']*'|\S+/g) || [];
	return matches.map((t) => {
		if ((t.startsWith('"') && t.endsWith('"')) || (t.startsWith("'") && t.endsWith("'"))) {
			return t.slice(1, -1);
		}
		return t;
	});
}

function writeConfigAtomic(baseUrl: string, apiKey: string): void {
	const dir = stateDir();
	fs.mkdirSync(dir, { recursive: true });
	const target = path.join(dir, CONFIG_FILE_NAME);
	const tmp = path.join(dir, `.${CONFIG_FILE_NAME}.${process.pid}.${Date.now()}.tmp`);
	const payload = { baseUrl, apiKey };
	try {
		fs.writeFileSync(tmp, JSON.stringify(payload, null, 2) + "\n", { encoding: "utf8", mode: 0o600 });
		try {
			fs.chmodSync(tmp, 0o600);
		} catch {
			// Windows ACL 由用户目录继承，chmod 失败不影响使用
		}
		fs.renameSync(tmp, target);
		try {
			fs.chmodSync(target, 0o600);
		} catch {
			// ignore chmod failure on Windows
		}
	} finally {
		try {
			if (fs.existsSync(tmp)) fs.unlinkSync(tmp);
		} catch {
			// ignore cleanup failure
		}
	}
}

function findNumberField(obj: unknown, keys: string[], depth = 0): number | undefined {
	if (!obj || typeof obj !== "object" || depth > 4) return undefined;
	const rec = obj as Record<string, unknown>;
	for (const k of keys) {
		const v = rec[k];
		if (typeof v === "number" && Number.isFinite(v)) return v;
		if (typeof v === "string" && v.trim() !== "" && Number.isFinite(Number(v))) return Number(v);
	}
	for (const v of Object.values(rec)) {
		if (v && typeof v === "object") {
			const found = findNumberField(v, keys, depth + 1);
			if (found !== undefined) return found;
		}
	}
	return undefined;
}

function findStringField(obj: unknown, keys: string[], depth = 0): string | undefined {
	if (!obj || typeof obj !== "object" || depth > 4) return undefined;
	const rec = obj as Record<string, unknown>;
	for (const k of keys) {
		const v = rec[k];
		if (typeof v === "string" && v.trim()) return v.trim();
	}
	for (const v of Object.values(rec)) {
		if (v && typeof v === "object") {
			const found = findStringField(v, keys, depth + 1);
			if (found) return found;
		}
	}
	return undefined;
}

function extractModelList(payload: unknown): string[] {
	let list: unknown = payload;
	if (payload && typeof payload === "object" && !Array.isArray(payload)) {
		const rec = payload as Record<string, unknown>;
		list = rec.models ?? rec.data ?? rec.items ?? payload;
		if (!Array.isArray(list) && list && typeof list === "object") {
			const inner = list as Record<string, unknown>;
			list = inner.models ?? inner.data ?? [];
		}
	}
	if (!Array.isArray(list)) return [];
	return list
		.slice(0, 10)
		.map((item) => {
			if (typeof item === "string") return item;
			if (item && typeof item === "object") {
				const rec = item as Record<string, unknown>;
				const id = typeof rec.id === "string" ? rec.id : typeof rec.name === "string" ? rec.name : "";
				const label = typeof rec.name === "string" && rec.name !== id ? `${id}（${rec.name}）` : id;
				return label;
			}
			return "";
		})
		.filter(Boolean);
}

export default function (pi: ExtensionAPI) {
	async function registerPoolProvider(baseUrl: string, apiKey: string, replace: boolean): Promise<string[]> {
		const { root, v1 } = normalizePoolUrl(baseUrl);
		try {
			const ids = await fetchUsableModelIds(root);
			if (replace) {
				try {
					pi.unregisterProvider(PROVIDER_NAME);
				} catch (err) {
					logError(`注销旧 provider 失败：${err instanceof Error ? err.message : String(err)}`);
				}
			}
			pi.registerProvider(PROVIDER_NAME, {
				name: "TokenLoop 共享池",
				baseUrl: v1,
				apiKey: apiKey || "$TOKENLOOP_API_KEY",
				api: "openai-completions",
				models: buildModels(ids),
			});
			return ids;
		} catch (err) {
			logError(`注册 provider 失败：${err instanceof Error ? err.message : String(err)}`);
			throw err;
		}
	}

	try {
		const initial = effectiveConfig();
		if (initial.baseUrl && (initial.apiKey || process.env.TOKENLOOP_API_KEY)) {
			registerPoolProvider(initial.baseUrl, initial.apiKey, false).catch((err) => logError(`初始注册失败：${String(err)}`));
		} else {
			logError("未找到共享池配置，运行 /pool-join <tl-sk-key> 接入共享额度池。");
		}
	} catch (err) {
		logError(`初始化跳过：${err instanceof Error ? err.message : String(err)}`);
	}

	async function reply(ctx: any, text: string): Promise<void> {
		try {
			await Promise.resolve(
				pi.sendMessage(
					{ customType: "tokenloop-pool", content: redact(text), display: true },
					{ triggerTurn: false },
				),
			);
		} catch (err) {
			if (ctx?.mode === "tui") {
				try {
					ctx.ui.notify(redact(text), "info");
					return;
				} catch {
					// fall through
				}
			}
			logError(`回复失败：${err instanceof Error ? err.message : String(err)}`);
		}
	}

	pi.registerCommand("pool-join", {
		description: "热接入 TokenLoop 共享池：/pool-join <tl-sk-key> 或 key=<key> url=<池地址>",
		handler: async (args, ctx) => {
			try {
				const saved = effectiveConfig();
				let key = "";
				let url = saved.baseUrl || process.env.TOKENLOOP_POOL_URL || DEFAULT_POOL_ROOT;
				for (const token of tokenizeArgs(args)) {
					if (/^key=/i.test(token)) key = token.slice(token.indexOf("=") + 1).trim();
					else if (/^(url|baseUrl|base_url)=/i.test(token)) url = token.slice(token.indexOf("=") + 1).trim();
					else if (!key && token) key = token.trim();
				}
				if (!key) key = saved.apiKey || process.env.TOKENLOOP_API_KEY || "";
				if (!key) {
					await reply(ctx, "缺少调用 Key。用法：/pool-join tl-sk-xxx，或 /pool-join key=<key> url=<池地址>。");
					return;
				}
				const normalized = normalizePoolUrl(url || DEFAULT_POOL_ROOT);
				writeConfigAtomic(normalized.root, key);
				const ids = await registerPoolProvider(normalized.root, key, true);
				const opts = ids.map((id) => `${PROVIDER_NAME}/${id}`).join("、");
				await reply(
					ctx,
					`已热接入 TokenLoop 共享池（provider: ${PROVIDER_NAME}，Key: ${maskKey(key)}，端点: ${normalized.v1}）。当前在线可用模型：${opts}，无需重启，输入 /model 选择。`,
				);
			} catch (err) {
				await reply(ctx, `接入失败：${err instanceof Error ? err.message : String(err)}`);
			}
		},
	});

	pi.registerCommand("pool-status", {
		description: "查看 TokenLoop 共享池模型与钱包余额",
		handler: async (_args, ctx) => {
			try {
				const cfg = effectiveConfig();
				const root = normalizePoolUrl(cfg.baseUrl || DEFAULT_POOL_ROOT).root;
				const lines: string[] = [`共享池地址：${root}`];
				try {
					const res = await fetch(`${root}/api/public/models`, {
						signal: AbortSignal.timeout(8000),
						headers: { Accept: "application/json" },
					});
					if (res.ok) {
						const body = await res.json();
						const models = extractModelList(body);
						lines.push(`公共模型：${models.length ? models.join("、") : "接口已连通（未解析到列表项）"}`);
					} else {
						lines.push(`公共模型查询失败：HTTP ${res.status}`);
					}
				} catch (err) {
					lines.push(`公共模型查询异常：${err instanceof Error ? err.message : String(err)}`);
				}
				if (cfg.apiKey) {
					try {
						const res = await fetch(`${root}/api/user/session`, {
							method: "POST",
							signal: AbortSignal.timeout(8000),
							headers: { "Content-Type": "application/json", Accept: "application/json" },
							body: JSON.stringify({ api_key: cfg.apiKey }),
						});
						if (res.ok) {
							const body = await res.json();
							const credits = findNumberField(body, [
								"available_credits",
								"availableCredits",
								"balance",
								"credits",
							]);
							const name = findStringField(body, ["user_name", "userName", "username", "name"]);
							lines.push(
								`钱包余额：${credits !== undefined ? `${credits} 积分` : "已返回钱包信息（未找到余额字段）"}${name ? `（${name}）` : ""}`,
							);
						} else {
							lines.push(`钱包查询失败：HTTP ${res.status}（Key 尾号 ${maskKey(cfg.apiKey)}）`);
						}
					} catch (err) {
						lines.push(`钱包查询异常：${err instanceof Error ? err.message : String(err)}`);
					}
				} else {
					lines.push("尚未配置借用 Key（可运行 /pool-join tl-sk-... 配置后查看钱包）。");
				}
				await reply(ctx, lines.join("\n"));
			} catch (err) {
				await reply(ctx, `查询状态失败：${err instanceof Error ? err.message : String(err)}`);
			}
		},
	});

	pi.registerCommand("pool-leave", {
		description: "从当前会话注销 TokenLoop 共享池 provider（保留配置文件）",
		handler: async (_args, ctx) => {
			try {
				pi.unregisterProvider(PROVIDER_NAME);
				await reply(
					ctx,
					`已从当前会话注销 ${PROVIDER_NAME} provider。配置文件仍保留在 ${configPath()}，下次可直接运行 /pool-join 恢复；删除该文件可彻底清除。`,
				);
			} catch (err) {
				await reply(ctx, `注销 provider 失败：${err instanceof Error ? err.message : String(err)}`);
			}
		},
	});

	pi.registerCommand("pool-lend", {
		description: "出借本机账号额度：/pool-lend <配对码> [codex|kimi]",
		handler: async (args, ctx) => {
			const tokens = tokenizeArgs(args);
			const code = tokens[0] || "";
			const kind = (tokens[1] || "codex").toLowerCase();
			if (!code) {
				await reply(ctx, "请提供一次性配对码：/pool-lend <tl-pair-...> [codex|kimi]（在 TokenLoop 管理后台生成）。");
				return;
			}
			if (kind !== "codex" && kind !== "kimi") {
				await reply(ctx, "出借类型仅支持 codex 或 kimi。用法：/pool-lend <配对码> [codex|kimi]。");
				return;
			}
			const script = process.env.POOLCTL_SCRIPT?.trim()
				? process.env.POOLCTL_SCRIPT.trim()
				: path.resolve(__dirname, "../src/poolctl.py");
			const pythonBin = process.env.PYTHON?.trim() || (process.platform === "win32" ? "python" : "python3");
			const pyArgs = ["-X", "utf8", script, "lend", "--pairing-code", code, "--kind", kind, "--json"];

			const result = await new Promise<{ stdout: string; stderr: string; code: number | null; timedOut: boolean; error?: string }>(
				(resolve) => {
					let stdout = "";
					let stderr = "";
					let settled = false;
					let timedOut = false;
					let child: ReturnType<typeof spawn>;
					const finish = (codeNum: number | null, errorMsg?: string) => {
						if (settled) return;
						settled = true;
						clearTimeout(timer);
						resolve({ stdout, stderr, code: codeNum, timedOut, error: errorMsg });
					};
					const timer = setTimeout(() => {
						timedOut = true;
						try {
							child.kill();
						} catch {
							// ignore kill failure
						}
						setTimeout(() => finish(null, "执行超时（75 秒）"), 3000).unref();
					}, 75000);
					try {
						child = spawn(pythonBin, pyArgs, {
							windowsHide: true,
							shell: false,
							cwd: path.dirname(path.dirname(script)) || process.cwd(),
							env: { ...process.env, TOKENLOOP_PLUGIN_HOME: stateDir() },
						});
					} catch (err) {
						finish(null, err instanceof Error ? err.message : String(err));
						return;
					}
					const appendCapped = (current: string, chunk: Buffer | string) => {
						if (current.length >= 65536) return current;
						const next = current + chunk.toString();
						return next.length > 65536 ? next.slice(0, 65536) : next;
					};
					child.stdout?.on("data", (c) => {
						stdout = appendCapped(stdout, c);
					});
					child.stderr?.on("data", (c) => {
						stderr = appendCapped(stderr, c);
					});
					child.on("error", (err) => finish(null, err.message));
					child.on("close", (codeNum) => finish(codeNum));
				},
			);

			const rawOut = redact(result.stdout.trim());
			if (result.error || result.timedOut || result.code !== 0) {
				const detail = result.error || result.stderr.trim().slice(-1500) || rawOut.slice(-1000) || `退出码 ${result.code}`;
				await reply(ctx, `出借启动失败${result.timedOut ? "（超时已终止）" : ""}：${detail}\n脚本：${script}`);
				return;
			}
			let summary = rawOut.slice(0, 2000);
			try {
				const start = rawOut.indexOf("{");
				const end = rawOut.lastIndexOf("}");
				const parsed = JSON.parse(start >= 0 && end > start ? rawOut.slice(start, end + 1) : rawOut);
				if (parsed && typeof parsed === "object") {
					const msg = typeof parsed.message === "string" ? parsed.message : typeof parsed.msg === "string" ? parsed.msg : "";
					summary = `${parsed.ok === false ? "出借返回未成功" : "出借命令已执行"}${msg ? `：${msg}` : ""}\n${JSON.stringify(parsed).slice(0, 1200)}`;
				}
			} catch {
				// 非 JSON 输出直接展示脱敏摘要
			}
			await reply(ctx, `本机出借（${kind}）：${summary || "已后台启动"}\n如需停止可在本插件对话中调用 pool_lend_stop，或运行 python src/poolctl.py lend-stop --json。`);
		},
	});
}
