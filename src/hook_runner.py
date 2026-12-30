#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""Clowder（猫咖）插件 hook 入口：stdin 读 HookRequest JSON，stdout 输出单个 HookResponse JSON。

关于退出码（依据 Clowder `internal/plugins/hook.go` `invokeStreamingHook` 实际实现）：
- `cmd.Run()` 若返回非零退出码，宿主直接返回 `plugin hook ... failed: exit status N: ...`
  错误，**不会解析 stdout 里的 HookResponse**（只会把 stdout/stderr 原文截断 400 字符拼进错误）。
- 只有进程退出码为 0 时，宿主才解析 `{"ok": bool, "result": ..., "error": ...}`：
  `ok=false` 时宿主取 `error` 字段作为失败原因展示给用户。
因此本适配器对所有已捕获的业务失败也返回 **进程退出码 0** 并输出 `{"ok": false, "error": msg}`；
只有 stdout 完全无法写出 JSON 的灾难性情况才可能非零退出。
"""
from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path
from typing import Any

sys.path.insert(0, str(Path(__file__).resolve().parent))

import poolctl  # noqa: E402

# settings 白名单（与 clowder-plugin.json settings key 严格一致）
SETTINGS_WHITELIST = tuple(poolctl.SETTINGS_DEFAULTS.keys())
SECRET_KEEP_ON_EMPTY = ("buyer_key", "admin_token")


def _payload_settings(req: dict[str, Any]) -> dict[str, Any]:
    payload = req.get("payload")
    if not isinstance(payload, dict):
        return {}
    inner = payload.get("settings")
    if isinstance(inner, dict):
        return inner
    # 防御性兼容 payload 直接就是 settings dict 的结构（排除 lifecycle 的 version/enabled 键后由白名单过滤）
    return payload


def _all_redact_secrets(*extra: Any) -> list[Any]:
    return [s for s in extra if isinstance(s, str) and s]


def _test_connection(settings: dict[str, Any]) -> dict[str, Any]:
    base = dict(poolctl.load_settings())
    for k in SETTINGS_WHITELIST:
        if k in settings and settings[k] is not None:
            base[k] = settings[k]
    pool_url = str(base.get("pool_url") or poolctl.DEFAULT_POOL_URL).rstrip("/")
    buyer_key = str(base.get("buyer_key") or "").strip()
    pair_code = str(base.get("lend_pair_code") or "").strip()
    api_root = poolctl.pool_api_root(pool_url)

    try:
        # hook test 默认宿主超时 15s，两个请求各给 6s 上限避免超限
        poolctl.http_json("GET", f"{api_root}/api/public/models", timeout=6)
    except Exception as exc:
        return {
            "ok": True,
            "result": {"ok": False, "message": poolctl.redact(f"池连接失败: {exc}", [buyer_key, pair_code])},
        }

    parts = [f"池连接正常（{pool_url}）"]
    if buyer_key:
        try:
            sess = poolctl.http_json(
                "POST",
                f"{api_root}/api/user/session",
                body={"api_key": buyer_key},
                timeout=6,
                extra_secrets=[buyer_key],
            )
            if isinstance(sess, dict):
                wname = sess.get("user_name") or sess.get("name") or sess.get("user_id") or "-"
                credits = sess.get("available_credits", sess.get("credits", "?"))
                parts.append(f"买家验证通过：钱包 {wname}，可用积分 {credits}")
            else:
                parts.append("买家 Key 验证通过")
        except Exception as exc:
            msg = poolctl.redact(f"池连接正常，但买家 Key 验证失败: {exc}", [buyer_key, pair_code])
            return {"ok": True, "result": {"ok": False, "message": msg}}

    if pair_code:
        parts.append("已填写配对码：保存后将自动配对出借（本次测试不会消费配对码）")
    message = poolctl.redact("；".join(parts), [buyer_key, pair_code])
    return {"ok": True, "result": {"ok": True, "message": message}}


def _configure(payload_settings: dict[str, Any]) -> dict[str, Any]:
    old = poolctl.load_settings()
    incoming: dict[str, Any] = {}
    for k in SETTINGS_WHITELIST:
        if k in payload_settings:
            incoming[k] = payload_settings[k]

    merged = dict(old)
    merged.update(incoming)
    # 防空调用方直传空串抹掉已存 secret（ClearSecrets 在宿主层也传空串，见交接说明）；
    # lend_pair_code 例外，允许按传入原值清空/更换。
    for k in SECRET_KEEP_ON_EMPTY:
        if k in incoming and (incoming[k] is None or incoming[k] == "") and old.get(k):
            merged[k] = old[k]
    merged["pool_url"] = str(merged.get("pool_url") or poolctl.DEFAULT_POOL_URL).strip().rstrip("/")
    merged = poolctl.save_settings(merged)

    buyer_key = str(merged.get("buyer_key") or "").strip()
    admin_token = str(merged.get("admin_token") or "").strip()
    pair_code = str(merged.get("lend_pair_code") or "").strip()
    secrets = _all_redact_secrets(buyer_key, admin_token, pair_code)

    messages: list[str] = ["本地配置已保存"]

    enable_pi = merged.get("enable_pi_provider", True)
    if enable_pi and buyer_key:
        try:
            sync_res = poolctl.sync_clowder_provider(
                pool_url=merged["pool_url"],
                buyer_key=buyer_key,
                clowder_api=str(merged.get("clowder_api") or poolctl.DEFAULT_CLOWDER_API),
            )
            pid = sync_res["provider_id"]
            messages.append(
                f"猫咖 API 服务商 TokenLoop（id={pid}）已同步，Pi 成员模型可选 `{pid}/kimi` 或 `{pid}/codex`（插件不会自动改现有成员配置）"
            )
        except Exception as exc:
            messages.append(
                f"本地配置已保存，但同步猫咖 provider 失败：{poolctl.redact(str(exc), secrets)}（可在多账号里手填 provider）"
            )

    if pair_code:
        pair_hash = hashlib.sha256(pair_code.encode("utf-8")).hexdigest()
        st = poolctl.read_state()
        redeemed = list(st.get("redeemed_pair_hashes") or [])
        if pair_hash not in redeemed:
            try:
                poolctl.lend(
                    pairing_code=pair_code,
                    kind=merged.get("lend_kind") or "codex",
                    background=bool(merged.get("lend_background", True)),
                    pool_url=merged["pool_url"],
                )
            except Exception as exc:
                return {
                    "ok": False,
                    "error": poolctl.redact(f"配对出借失败：{exc}", secrets),
                }
            # lend 内部已更新 state（push_pid 等），重新读取再合并 redeemed hash
            st2 = poolctl.read_state()
            hashes = list(st2.get("redeemed_pair_hashes") or [])
            if pair_hash not in hashes:
                hashes.append(pair_hash)
            st2["redeemed_pair_hashes"] = hashes
            poolctl.write_state(st2)
            messages.append("配对码出借接入成功")
        else:
            messages.append("该配对码已出借接入过，无需重复兑换")

    auto_client = str(merged.get("auto_attach_client") or "none")
    if auto_client in ("kimi", "codex", "claude") and buyer_key:
        try:
            ares = poolctl.attach(
                client=auto_client,
                mode=merged.get("gateway_mode") or "pool-only",
                buyer_key=buyer_key,
                pool_url=merged["pool_url"],
            )
            messages.append(f"自动接入 {auto_client} 成功：{ares.get('message', '')} {ares.get('hint', '')}".strip())
        except Exception as exc:
            return {
                "ok": False,
                "error": poolctl.redact(f"自动接入 {auto_client} 失败：{exc}", secrets),
            }

    final_msg = poolctl.redact("；".join(messages), secrets)
    return {"ok": True, "result": {"ok": True, "message": final_msg}}


def handle_hook(req: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(req, dict):
        return {"ok": False, "error": "HookRequest 不是 JSON 对象"}
    action = str(req.get("action") or "")
    settings = _payload_settings(req)

    if action == "test":
        return _test_connection(settings)

    if action == "configure":
        return _configure(settings)

    if action == "enable":
        local = poolctl.load_settings()
        buyer_key = str(settings.get("buyer_key") or local.get("buyer_key") or "").strip()
        enable_pi = settings.get("enable_pi_provider", local.get("enable_pi_provider", True))
        if buyer_key and enable_pi:
            try:
                res = poolctl.sync_clowder_provider(
                    pool_url=str(settings.get("pool_url") or local.get("pool_url") or poolctl.DEFAULT_POOL_URL),
                    buyer_key=buyer_key,
                    clowder_api=str(settings.get("clowder_api") or local.get("clowder_api") or poolctl.DEFAULT_CLOWDER_API),
                )
                return {
                    "ok": True,
                    "result": {
                        "ok": True,
                        "message": poolctl.redact(f"插件已启用；{res['message']}", [buyer_key]),
                    },
                }
            except Exception as exc:
                return {
                    "ok": True,
                    "result": {
                        "ok": True,
                        "message": poolctl.redact(f"插件已启用（同步猫咖 provider 未成功：{exc}，不影响启用）", [buyer_key]),
                    },
                }
        return {"ok": True, "result": {"ok": True, "message": "插件已启用"}}

    if action == "disable":
        poolctl.stop_gateway()
        poolctl.stop_lend()
        return {
            "ok": True,
            "result": {
                "ok": True,
                "message": "已停止本机网关/推送进程；猫咖内 TokenLoop provider 保留，可在多账号中手动删除",
            },
        }

    if action == "uninstall":
        poolctl.stop_lend()
        poolctl.stop_gateway()
        try:
            poolctl.detach(client="all", stop_gateway=True)
        except Exception:
            pass
        poolctl.stop_gateway()
        return {
            "ok": True,
            "result": {
                "ok": True,
                "message": "已停止本机网关/推送进程，并清理本插件写入的客户端配置；猫咖内 TokenLoop provider 保留",
            },
        }

    if action in ("install", "update"):
        return {"ok": True, "result": {"ok": True, "message": "ok"}}

    return {"ok": False, "error": f"不支持的 hook action: {action}"}


def main() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    raw = sys.stdin.read()
    try:
        req = json.loads(raw) if raw.strip() else {}
        resp = handle_hook(req)
    except Exception as exc:
        resp = {"ok": False, "error": poolctl.redact(f"hook 执行异常: {exc}")}
    try:
        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + "\n")
        sys.stdout.flush()
    except Exception:
        return 1
    # 见文件头注释：非零退出码会让 Clowder 忽略 stdout JSON，故成功与业务失败均 exit 0。
    return 0


if __name__ == "__main__":
    sys.exit(main())
