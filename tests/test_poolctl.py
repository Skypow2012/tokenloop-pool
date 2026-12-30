#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TokenLoop 插件本机核心 poolctl 与 Clowder hook 适配器测试（仅标准库）。"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parent.parent
SRC_DIR = PROJECT_ROOT / "src"
sys.path.insert(0, str(SRC_DIR))

import poolctl  # noqa: E402

HOOK_SCRIPT = SRC_DIR / "hook_runner.py"
POOLCTL_SCRIPT = SRC_DIR / "poolctl.py"

VALID_PAIR_CODE = "tl-pair-VALID-CODE-001"
BAD_PAIR_CODE = "tl-pair-BAD-CODE-999"
FAKE_PUSH_TOKEN = "push-tok-SUPER-SECRET-99887766"
TEST_BUYER_KEY = "tl-sk-buyer-SuperSecretKey12345"
TEST_BUYER_KEY_2 = "tl-sk-buyer-SecondSecretKey67890"
ADMIN_TOKEN_VALUE = "admin-SECRET-token-abcdef123456"

MOCK_PUSH_SCRIPT = r'''
import argparse, json, sys, time
import urllib.request, urllib.error

p = argparse.ArgumentParser()
p.add_argument("--config", default=None)
p.add_argument("--server", default="")
p.add_argument("--push-token", default=None)
p.add_argument("--pairing-code", default=None)
p.add_argument("--kind", default="codex")
p.add_argument("--codex-home", default=None)
p.add_argument("--credentials-file", default=None)
p.add_argument("--interval", type=float, default=60)
p.add_argument("--once", action="store_true")
p.add_argument("--save-config", default=None)
a = p.parse_args()

opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

if a.config:
    with open(a.config, encoding="utf-8") as fh:
        cfg = json.load(fh)
    if a.once:
        print("pushed once from config", flush=True)
        sys.exit(0)
    while True:
        time.sleep(5)

if a.pairing_code:
    body = json.dumps({"code": a.pairing_code, "kind": a.kind, "access_token": "fake-local-access"}).encode("utf-8")
    req = urllib.request.Request(a.server.rstrip("/") + "/api/agent/pair", data=body, headers={"Content-Type": "application/json"}, method="POST")
    try:
        with opener.open(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        print("pair failed HTTP %d" % exc.code, file=sys.stderr, flush=True)
        sys.exit(1)
    out = {
        "server": a.server,
        "interval_seconds": int(a.interval or 60),
        "targets": [{"kind": a.kind, "push_token": data["push_token"], "key_id": "key-mock-1"}],
    }
    if a.save_config:
        with open(a.save_config, "w", encoding="utf-8") as fh:
            json.dump(out, fh, ensure_ascii=False)
    if a.once:
        print("paired ok", flush=True)
        sys.exit(0)
    while True:
        time.sleep(5)
sys.exit(2)
'''

MOCK_GATEWAY_SCRIPT = r'''
import argparse, json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

p = argparse.ArgumentParser()
p.add_argument("--host", default="127.0.0.1")
p.add_argument("--port", type=int, required=True)
p.add_argument("--server", default="")
p.add_argument("--buyer-key", default="")
p.add_argument("--mode", default="official-first")
a = p.parse_args()

class H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path.split("?")[0] in ("/health", "/__gateway/status"):
            body = json.dumps({"ok": True, "mode": a.mode, "pool_configured": bool(a.buyer_key), "stats": {"requests": 0}}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()
    def log_message(self, *args):
        pass

ThreadingHTTPServer((a.host, a.port), H).serve_forever()
'''


class MockPoolHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, status: int, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw.decode("utf-8")) if raw else {}
        except Exception:
            return {}

    def _clean_path(self):
        path = urllib.parse.urlsplit(self.path).path
        prefix = self.server.pool_prefix
        if prefix and path.startswith(prefix):
            path = path[len(prefix):]
        return path

    def do_GET(self):
        path = self._clean_path()
        self.server.requests.append(("GET", path, dict(self.headers)))
        if path == "/api/public/models":
            self._json(200, {"models": [{"id": "kimi", "status": "ok"}, {"id": "codex", "status": "ok"}]})
        elif path == "/v1/models":
            self._json(200, {"object": "list", "data": [{"id": "kimi"}, {"id": "codex"}]})
        else:
            self._json(404, {"detail": "not found"})

    def do_POST(self):
        path = self._clean_path()
        body = self._body()
        hdrs = dict(self.headers)
        self.server.requests.append(("POST", path, hdrs, body))
        if path == "/api/user/session":
            if not body.get("api_key"):
                self._json(401, {"detail": "missing api_key"})
            else:
                self._json(200, {
                    "ok": True, "user_id": "u-buyer", "user_name": "测试买家钱包",
                    "available_credits": 321.5, "held_credits": 0, "spent_credits": 12,
                })
        elif path == "/api/agent/pair":
            self.server.pair_calls.append(body)
            if body.get("code") != VALID_PAIR_CODE:
                self._json(400, {"detail": "配对码无效或已过期"})
            else:
                self._json(200, {"push_token": FAKE_PUSH_TOKEN, "key_id": "key-mock-1"})
        elif path == "/api/gift-packs":
            if self.headers.get("X-Admin-Token") != ADMIN_TOKEN_VALUE:
                self._json(401, {"detail": "bad admin token"})
            else:
                self._json(200, {
                    "user_id": "u-gift-1", "user_name": body.get("name"),
                    "key_id": "gk-1", "api_key": "tl-sk-gift-GeneratedKey123456",
                    "initial_credits": body.get("initial_credits", 100),
                })
        else:
            self._json(404, {"detail": "not found"})


class MockClowderHandler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _json(self, status: int, obj):
        raw = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _body(self):
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length else b""
        return json.loads(raw.decode("utf-8")) if raw else {}

    def _public_providers(self):
        out = []
        for p in self.server.providers:
            item = dict(p)
            item["keys"] = [{"id": k["id"], "active": k.get("active", True)} for k in p.get("keys", [])]
            out.append(item)
        return out

    def _handle(self, method: str):
        parsed = urllib.parse.urlsplit(self.path)
        path = parsed.path
        body = self._body() if method in ("POST", "PATCH") else None
        self.server.requests.append({
            "method": method, "path": path, "query": parsed.query,
            "body": body, "origin": self.headers.get("Origin"),
        })
        providers = self.server.providers

        if method == "GET" and path == "/api/v1/accounts":
            self._json(200, {"providers": self._public_providers()})
            return

        if method == "POST" and path == "/api/v1/accounts/providers":
            pid = f"prov-{len(providers) + 1}"
            self.server.key_seq += 1
            prov = {
                "id": pid,
                "name": body.get("name"),
                "preset": body.get("preset"),
                "baseUrl": body.get("baseUrl"),
                "models": body.get("models"),
                "targets": body.get("targets"),
                "keys": [{"id": f"ck-{self.server.key_seq}", "active": True, "apiKey": body.get("apiKey")}],
            }
            providers.append(prov)
            # 返回嵌套 provider.id 结构以覆盖兼容分支
            self._json(200, {"provider": {"id": pid}})
            return

        parts = path.strip("/").split("/")
        # parts: api, v1, accounts, providers, [pid], [keys, kid]
        if len(parts) >= 5 and parts[:4] == ["api", "v1", "accounts", "providers"]:
            pid = parts[4]
            prov = next((p for p in providers if p["id"] == pid), None)
            if prov is None:
                self._json(404, {"error": "no provider"})
                return
            if len(parts) == 5 and method == "PATCH":
                for k, v in body.items():
                    prov[k] = v
                self._json(200, {"ok": True})
                return
            if len(parts) == 6 and parts[5] == "keys" and method == "POST":
                self.server.key_seq += 1
                prov["keys"].append({
                    "id": f"ck-{self.server.key_seq}",
                    "active": body.get("active", True),
                    "apiKey": body.get("apiKey"),
                })
                self._json(200, {"ok": True})
                return
            if len(parts) == 7 and parts[5] == "keys" and method == "PATCH":
                kid = parts[6]
                kobj = next((k for k in prov["keys"] if k["id"] == kid), None)
                if kobj:
                    kobj.update(body)
                self._json(200, {"ok": True})
                return
        self._json(404, {"error": f"unhandled {method} {path}"})

    def do_GET(self):
        self._handle("GET")

    def do_POST(self):
        self._handle("POST")

    def do_PATCH(self):
        self._handle("PATCH")


class PoolctlTestBase(unittest.TestCase):
    def setUp(self):
        self._saved_env = dict(os.environ)
        self.tmp_ctx = tempfile.TemporaryDirectory(prefix="tokenloop_test_")
        self.tmp = Path(self.tmp_ctx.name)
        self.home_dir = self.tmp / "plugin_home"
        self.vendor = self.tmp / "vendor"
        self.vendor.mkdir(parents=True, exist_ok=True)
        (self.vendor / "token_push_agent.py").write_text(MOCK_PUSH_SCRIPT, encoding="utf-8")
        (self.vendor / "local_pool_gateway.py").write_text(MOCK_GATEWAY_SCRIPT, encoding="utf-8")

        os.environ["TOKENLOOP_PLUGIN_HOME"] = str(self.home_dir)
        os.environ["TOKENLOOP_VENDOR_DIR"] = str(self.vendor)
        os.environ["PYTHONIOENCODING"] = "utf-8"
        os.environ["NO_PROXY"] = "127.0.0.1,localhost"
        os.environ["no_proxy"] = "127.0.0.1,localhost"
        for k in ("TOKENLOOP_POOL_URL", "TOKENLOOP_BUYER_KEY", "TOKENLOOP_ADMIN_TOKEN", "KIMI_CODE_HOME"):
            os.environ.pop(k, None)

        self.pool_server = ThreadingHTTPServer(("127.0.0.1", 0), MockPoolHandler)
        self.pool_server.pool_prefix = "/pool"
        self.pool_server.requests = []
        self.pool_server.pair_calls = []
        threading.Thread(target=self.pool_server.serve_forever, daemon=True).start()
        self.pool_root = f"http://127.0.0.1:{self.pool_server.server_address[1]}/pool"

        self.clowder_server = ThreadingHTTPServer(("127.0.0.1", 0), MockClowderHandler)
        self.clowder_server.providers = []
        self.clowder_server.requests = []
        self.clowder_server.key_seq = 0
        threading.Thread(target=self.clowder_server.serve_forever, daemon=True).start()
        self.clowder_url = f"http://127.0.0.1:{self.clowder_server.server_address[1]}"

    def tearDown(self):
        # 1) 用 poolctl 自身停止函数停受管进程
        try:
            poolctl.stop_lend()
            poolctl.stop_gateway()
        except Exception:
            pass
        # 2) 兜底清理所有命令行包含本测试临时目录的 mock 子进程（绝不碰无关进程）
        self._cleanup_own_mock_children()
        self.pool_server.shutdown()
        self.pool_server.server_close()
        self.clowder_server.shutdown()
        self.clowder_server.server_close()
        self.tmp_ctx.cleanup()
        os.environ.clear()
        os.environ.update(self._saved_env)

    def _cleanup_own_mock_children(self):
        if os.name == "nt":
            ps = (
                f"Get-CimInstance Win32_Process -Filter \"ParentProcessId={os.getpid()}\" | "
                "ForEach-Object { $_.ProcessId.ToString() + '|' + $_.CommandLine }"
            )
            try:
                out = subprocess.run(
                    ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                    capture_output=True, text=True, timeout=15,
                    creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                ).stdout or ""
            except Exception:
                return
            tmp_str = str(self.tmp).lower()
            for line in out.splitlines():
                if "|" not in line:
                    continue
                pid_s, cmd = line.split("|", 1)
                if tmp_str in cmd.lower() and ("token_push_agent.py" in cmd or "local_pool_gateway.py" in cmd):
                    try:
                        subprocess.run(
                            ["taskkill", "/PID", str(int(pid_s.strip())), "/T", "/F"],
                            capture_output=True, timeout=10,
                            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000),
                        )
                    except Exception:
                        pass

    def run_hook(self, req: dict):
        proc = subprocess.run(
            [sys.executable, "-B", str(HOOK_SCRIPT)],
            input=json.dumps(req, ensure_ascii=False),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=45,
            env=dict(os.environ),
        )
        self.assertEqual(proc.returncode, 0, f"hook 非零退出: rc={proc.returncode}, stderr={proc.stderr}, stdout={proc.stdout}")
        # 严格单个 JSON（json.loads 会拒绝首尾非空垃圾文本）
        data = json.loads(proc.stdout)
        return proc.stdout, data


class ClientAttachTests(PoolctlTestBase):
    def test_1_kimi_attach_idempotent_and_detach(self):
        cdir = self.tmp / "kimi-home"
        cdir.mkdir(parents=True)
        cfg = cdir / "config.toml"
        original = (
            "# 用户中文注释\n"
            'default_provider = "old-prov"\n'
            'default_model = "old-model"\n'
            "\n"
            "[providers.old-prov]\n"
            'type = "openai"\n'
            'base_url = "https://old.example.com/v1"\n'
        )
        cfg.write_text(original, encoding="utf-8")

        r1 = poolctl.attach(
            "kimi", config_dir=cdir, mode="pool-only", pool_url=self.pool_root,
            buyer_key=TEST_BUYER_KEY, set_default=True,
        )
        self.assertTrue(r1["ok"])
        # 用户在 attach 后加的无关修改（在标记块外）
        txt = cfg.read_text(encoding="utf-8")
        txt = txt.replace(poolctl.BEGIN_MARK, "# 用户 attach 后新增的无关注释\n" + poolctl.BEGIN_MARK, 1)
        cfg.write_text(txt, encoding="utf-8")

        # 第二次 attach（幂等更新）
        poolctl.attach(
            "kimi", config_dir=cdir, mode="pool-only", pool_url=self.pool_root,
            buyer_key=TEST_BUYER_KEY, set_default=True,
        )
        text = cfg.read_text(encoding="utf-8")
        self.assertEqual(text.count(poolctl.BEGIN_MARK), 1)
        self.assertEqual(text.count(poolctl.END_MARK), 1)
        self.assertEqual(text.count('default_provider = "tokenloop-pool"'), 1)
        self.assertIn('default_model = "tokenloop/kimi"', text)
        self.assertIn('base_url = "' + self.pool_root + '/v1"', text)
        # 基础 TOML 合法性检查（引号配对、section 结构；3.10 无内置 tomllib）
        try:
            import tomllib  # type: ignore
            parsed = tomllib.loads(text)
            self.assertEqual(parsed["default_provider"], "tokenloop-pool")
            self.assertIn("tokenloop/kimi", parsed["models"])
        except ImportError:
            for ln in text.splitlines():
                if "=" in ln and not ln.strip().startswith("#"):
                    rhs = ln.split("=", 1)[1].strip()
                    if rhs.startswith('"'):
                        self.assertTrue(rhs.endswith('"'), f"TOML 字符串未闭合: {ln}")

        # 确认备份存在
        backups = list(cdir.glob("config.toml.tokenloop-bak-*"))
        self.assertTrue(backups, "attach 未生成时间戳备份")

        poolctl.detach(client="kimi")
        restored = cfg.read_text(encoding="utf-8")
        self.assertNotIn(poolctl.BEGIN_MARK, restored)
        self.assertNotIn(poolctl.END_MARK, restored)
        self.assertNotIn("tokenloop-pool", restored)
        self.assertIn('default_provider = "old-prov"', restored)
        self.assertIn('default_model = "old-model"', restored)
        self.assertIn("# 用户中文注释", restored)
        self.assertIn("[providers.old-prov]", restored)
        self.assertIn('base_url = "https://old.example.com/v1"', restored)
        self.assertIn("# 用户 attach 后新增的无关注释", restored)
        # 状态里不记录完整 buyer_key
        self.assertNotIn(TEST_BUYER_KEY, json.dumps(poolctl.read_state(), ensure_ascii=False))

    def test_2_codex_attach_and_detach(self):
        cdir = self.tmp / "codex-home"
        cdir.mkdir(parents=True)
        main_cfg = cdir / "config.toml"
        main_bytes = b'model = "gpt-test"\n# keep bytes exact\n'
        main_cfg.write_bytes(main_bytes)
        env_file = cdir / ".env"
        env_file.write_text("OTHER_VAR=1\n", encoding="utf-8")

        r = poolctl.attach("codex", config_dir=cdir, mode="pool-only", pool_url=self.pool_root, buyer_key=TEST_BUYER_KEY)
        self.assertTrue(r["ok"])
        self.assertEqual(main_cfg.read_bytes(), main_bytes, "主 config.toml 被改动了！")
        profile = (cdir / "tokenloop.config.toml").read_text(encoding="utf-8")
        self.assertIn("tokenloop-pool", profile)
        self.assertIn("responses", profile)
        self.assertIn("TOKENLOOP_POOL_API_KEY", profile)
        env_text = env_file.read_text(encoding="utf-8")
        self.assertIn("OTHER_VAR=1", env_text)
        self.assertIn(f"TOKENLOOP_POOL_API_KEY={TEST_BUYER_KEY}", env_text)

        wrapper_cmd = Path(r["wrapper_cmd"])
        wrapper_posix = Path(r["wrapper_posix"])
        self.assertTrue(wrapper_cmd.is_file() and wrapper_posix.is_file())
        self.assertIn("--profile tokenloop", wrapper_cmd.read_text(encoding="utf-8"))
        self.assertIn("tokenloop-pool", profile)

        poolctl.detach(client="codex")
        self.assertFalse((cdir / "tokenloop.config.toml").exists())
        self.assertFalse(wrapper_cmd.exists() and wrapper_posix.exists())
        env_after = env_file.read_text(encoding="utf-8")
        self.assertIn("OTHER_VAR=1", env_after)
        self.assertNotIn("TOKENLOOP_POOL_API_KEY", env_after)
        self.assertEqual(main_cfg.read_bytes(), main_bytes)

        # 原本无 .env 时 detach 后删除空 .env
        cdir2 = self.tmp / "codex-home2"
        poolctl.attach("codex", config_dir=cdir2, mode="pool-only", pool_url=self.pool_root, buyer_key=TEST_BUYER_KEY)
        self.assertTrue((cdir2 / ".env").exists())
        poolctl.detach(client="codex")
        self.assertFalse((cdir2 / ".env").exists())

    def test_3_claude_attach_and_detach_preserves_user_edits(self):
        cdir = self.tmp / "claude-home"
        cdir.mkdir(parents=True)
        settings_file = cdir / "settings.json"
        original = {
            "theme": "dark",
            "permissions": {"allow": ["Bash(ls:*)"]},
            "env": {
                "OTHER": "1",
                "ANTHROPIC_MODEL": "user-prev-model",
                "ANTHROPIC_BASE_URL": "https://api.anthropic.com",
            },
        }
        settings_file.write_text(json.dumps(original, ensure_ascii=False), encoding="utf-8")

        r = poolctl.attach(
            "claude", config_dir=cdir, mode="pool-only", pool_url=self.pool_root,
            buyer_key=TEST_BUYER_KEY, model_name="kimi",
        )
        self.assertIn("Claude Code 将重启后通过池子运行模型 `kimi`", r["message"])
        data = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertEqual(data["theme"], "dark")
        self.assertEqual(data["permissions"], original["permissions"])
        self.assertEqual(data["env"]["OTHER"], "1")
        self.assertEqual(data["env"]["ANTHROPIC_BASE_URL"], self.pool_root)
        self.assertEqual(data["env"]["ANTHROPIC_AUTH_TOKEN"], TEST_BUYER_KEY)
        self.assertEqual(data["env"]["ANTHROPIC_MODEL"], "kimi")
        self.assertEqual(data["env"]["ANTHROPIC_SMALL_FAST_MODEL"], "kimi")
        self.assertTrue((cdir / "settings.json.tokenloop-bak").exists())
        self.assertTrue(list((self.home_dir / "backups").glob("claude_settings_*.json")))

        # 用户 attach 后手动改了 ANTHROPIC_MODEL，并新增了一个键
        data["env"]["ANTHROPIC_MODEL"] = "custom-edit"
        data["env"]["USER_NEW"] = "keep-me"
        settings_file.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

        poolctl.detach(client="claude")
        restored = json.loads(settings_file.read_text(encoding="utf-8"))
        self.assertEqual(restored["env"]["ANTHROPIC_MODEL"], "custom-edit")
        self.assertEqual(restored["env"]["ANTHROPIC_BASE_URL"], "https://api.anthropic.com")
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", restored["env"])
        self.assertEqual(restored["env"]["OTHER"], "1")
        self.assertEqual(restored["env"]["USER_NEW"], "keep-me")
        self.assertEqual(restored["theme"], "dark")

        # 损坏 JSON 不覆盖
        bad_dir = self.tmp / "claude-bad"
        bad_dir.mkdir()
        (bad_dir / "settings.json").write_text("{broken json", encoding="utf-8")
        with self.assertRaises(poolctl.PoolError):
            poolctl.attach("claude", config_dir=bad_dir, pool_url=self.pool_root, buyer_key=TEST_BUYER_KEY)
        self.assertEqual((bad_dir / "settings.json").read_text(encoding="utf-8"), "{broken json")

    def test_gateway_refcount_and_urls(self):
        kdir = self.tmp / "kimi-gw"
        cdir = self.tmp / "codex-gw"
        rk = poolctl.attach("kimi", config_dir=kdir, mode="pool-first", pool_url=self.pool_root, buyer_key=TEST_BUYER_KEY)
        self.assertTrue(rk["base_url"].endswith("/v1") and "127.0.0.1" in rk["base_url"])
        st = poolctl.get_status()
        self.assertTrue(st["gateway"]["running"], f"网关应运行中: {st['gateway']}")

        poolctl.attach("codex", config_dir=cdir, mode="pool-first", pool_url=self.pool_root, buyer_key=TEST_BUYER_KEY)
        # 只 detach kimi，codex 还在用网关 -> 网关不应停
        poolctl.detach(client="kimi", stop_gateway=True)
        self.assertTrue(poolctl.get_status()["gateway"]["running"])
        # detach codex -> 无剩余客户端使用网关 -> 停止网关
        poolctl.detach(client="codex", stop_gateway=True)
        self.assertFalse(poolctl.get_status()["gateway"]["running"])
        # pool-only 不启动本地网关且 Anthropic base 不带 /v1
        rc = poolctl.attach("claude", config_dir=self.tmp / "claude-poolonly", mode="pool-only", pool_url=self.pool_root, buyer_key=TEST_BUYER_KEY)
        self.assertEqual(rc["base_url"], self.pool_root)
        self.assertFalse(rc["base_url"].endswith("/v1"))


class ProcessAndLendTests(PoolctlTestBase):
    def test_4_process_safety_no_false_kill(self):
        me = os.getpid()
        real_run = subprocess.run
        called_cmds = []

        def spy_run(cmd, *args, **kwargs):
            called_cmds.append(cmd)
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(poolctl.subprocess, "run", side_effect=spy_run):
            killed = poolctl.kill_managed_process(me, "local_pool_gateway.py")
            self.assertFalse(killed)
            # 模拟 state 里残留了本测试进程 PID（PID 复用场景）
            poolctl.write_state({"push_pid": me, "gateway_pid": me})
            poolctl.stop_lend()
            poolctl.stop_gateway()
        self.assertTrue(poolctl.is_pid_running(me), "测试进程差点被误杀！")
        for cmd in called_cmds:
            if isinstance(cmd, list) and cmd:
                self.assertNotEqual(cmd[0].lower(), "taskkill", f"不应对不匹配 PID 调 taskkill: {cmd}")
        st = poolctl.read_state()
        self.assertNotIn("push_pid", st)
        self.assertNotIn("gateway_pid", st)

    def test_5_lend_once_and_background(self):
        once_res = poolctl.lend(
            pairing_code=VALID_PAIR_CODE, kind="codex", background=False, pool_url=self.pool_root,
        )
        self.assertTrue(once_res["ok"])
        self.assertFalse(once_res["background"])
        cfg_path = self.home_dir / "push_config.json"
        self.assertTrue(cfg_path.is_file())
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        self.assertEqual(cfg["targets"][0]["push_token"], FAKE_PUSH_TOKEN)
        # state.json 绝不暴露 push_token 明文
        state_text = (self.home_dir / "state.json").read_text(encoding="utf-8") if (self.home_dir / "state.json").exists() else "{}"
        self.assertNotIn(FAKE_PUSH_TOKEN, state_text)
        self.assertNotIn(FAKE_PUSH_TOKEN, json.dumps(once_res))

        bg = poolctl.lend(pairing_code=VALID_PAIR_CODE, kind="codex", background=True, pool_url=self.pool_root)
        self.assertTrue(bg["background"] and bg["push_pid"])
        pid = bg["push_pid"]
        self.assertTrue(poolctl.is_pid_running(pid))
        self.assertTrue(poolctl.get_status()["push"]["running"])

        # 幂等：配置未变不堆多个进程
        bg2 = poolctl.lend(background=True)
        self.assertEqual(bg2["push_pid"], pid)
        self.assertTrue(bg2.get("reused"))

        res_stop = poolctl.stop_lend()
        self.assertTrue(res_stop["stopped"])
        deadline = time.time() + 6
        while time.time() < deadline and poolctl.is_pid_running(pid):
            time.sleep(0.2)
        self.assertFalse(poolctl.is_pid_running(pid), f"后台推送进程 {pid} 未退出")
        self.assertFalse(poolctl.get_status()["push"]["running"])
        self.assertNotIn(FAKE_PUSH_TOKEN, json.dumps(poolctl.get_status(), ensure_ascii=False))

    def test_gift_pack(self):
        r = poolctl.gift_pack("礼包测试钱包", initial_credits=50, admin_token=ADMIN_TOKEN_VALUE, pool_url=self.pool_root)
        self.assertTrue(r["ok"])
        self.assertEqual(r["api_key"], "tl-sk-gift-GeneratedKey123456")
        self.assertEqual(r["invite_url"], self.pool_root + "/#key=" + r["api_key"])
        self.assertNotIn(ADMIN_TOKEN_VALUE, json.dumps(r, ensure_ascii=False))
        with self.assertRaises(poolctl.PoolError) as cm:
            poolctl.gift_pack("无管理员", pool_url=self.pool_root)
        self.assertIn("admin_token", str(cm.exception))


class ClowderSyncTests(PoolctlTestBase):
    def test_6_sync_clowder_provider_no_duplicate_keys(self):
        r1 = poolctl.sync_clowder_provider(
            pool_url=self.pool_root, buyer_key=TEST_BUYER_KEY, clowder_api=self.clowder_url,
        )
        self.assertTrue(r1["ok"])
        self.assertEqual(r1["action"], "created")
        self.assertEqual(r1["model_ids"], [f"{r1['provider_id']}/kimi", f"{r1['provider_id']}/codex"])
        pid = r1["provider_id"]

        # 第二次同步（换 buyer_key）应走 PATCH 更新原 key，不重复 POST provider 或 key
        r2 = poolctl.sync_clowder_provider(
            pool_url=self.pool_root, buyer_key=TEST_BUYER_KEY_2, clowder_api=self.clowder_url,
        )
        self.assertEqual(r2["action"], "updated")
        self.assertEqual(r2["provider_id"], pid)
        self.assertNotIn(TEST_BUYER_KEY_2, json.dumps(r2, ensure_ascii=False))

        reqs = self.clowder_server.requests
        post_provider = [q for q in reqs if q["method"] == "POST" and q["path"] == "/api/v1/accounts/providers"]
        post_key = [q for q in reqs if q["method"] == "POST" and q["path"].endswith("/keys")]
        patch_provider = [q for q in reqs if q["method"] == "PATCH" and q["path"] == f"/api/v1/accounts/providers/{pid}"]
        patch_key = [q for q in reqs if q["method"] == "PATCH" and q["path"].endswith("/keys/ck-1")]
        self.assertEqual(len(post_provider), 1, f"不应重复创建 provider: {post_provider}")
        self.assertEqual(len(post_key), 0, f"不应重复 POST 新 key: {post_key}")
        self.assertEqual(len(patch_provider), 1)
        self.assertEqual(len(patch_key), 1)
        self.assertEqual(patch_provider[0]["body"]["baseUrl"], self.pool_root + "/v1")
        self.assertEqual(patch_key[0]["body"]["apiKey"], TEST_BUYER_KEY_2)

        self.assertEqual(len(self.clowder_server.providers), 1)
        self.assertEqual(len(self.clowder_server.providers[0]["keys"]), 1)
        for q in reqs:
            self.assertIsNone(q["origin"], f"同步请求不应携带 Origin 头: {q}")
            self.assertNotIn("/api/v1/agents", q["path"])


class HookRunnerE2ETests(PoolctlTestBase):
    def test_7_hook_test_and_configure_dedupe_and_errors(self):
        # 1) test：输出严格单 JSON、result.ok=True、不写 plugin_settings
        out_raw, resp = self.run_hook({
            "action": "test", "pluginId": "tokenloop", "payload": {
                "settings": {"pool_url": self.pool_root, "buyer_key": TEST_BUYER_KEY, "lend_pair_code": VALID_PAIR_CODE},
            },
        })
        self.assertTrue(resp["ok"], resp)
        self.assertTrue(resp["result"]["ok"], resp)
        self.assertIn("测试买家钱包", resp["result"]["message"])
        self.assertNotIn(VALID_PAIR_CODE, resp["result"]["message"])
        self.assertFalse((self.home_dir / "plugin_settings.json").exists(), "test 动作不应写 plugin_settings.json")
        self.assertEqual(len(self.pool_server.pair_calls), 0, "test 动作不得消费配对码")

        # 2) configure 带有效配对码第一次成功 pair
        base_settings = {
            "pool_url": self.pool_root,
            "buyer_key": TEST_BUYER_KEY,
            "clowder_api": self.clowder_url,
            "enable_pi_provider": True,
            "auto_attach_client": "none",
            "lend_kind": "codex",
            "lend_pair_code": VALID_PAIR_CODE,
            "lend_background": True,
        }
        out1, r1 = self.run_hook({"action": "configure", "payload": {"version": "1.0.0", "settings": base_settings}})
        self.assertTrue(r1["ok"], f"configure 首次失败: {r1}, stderr/raw={out1}")
        self.assertTrue(r1["result"]["ok"])
        self.assertEqual(len(self.pool_server.pair_calls), 1, "应恰好调用一次 pair")
        self.assertIn("猫咖 API 服务商 TokenLoop", r1["result"]["message"])
        for secret in (TEST_BUYER_KEY, FAKE_PUSH_TOKEN):
            self.assertNotIn(secret, out1)
            self.assertNotIn(secret, r1["result"]["message"])

        # 再次保存（同配对码 + 改 buyer_key）不重复 pair
        s2 = dict(base_settings, buyer_key=TEST_BUYER_KEY_2)
        out2, r2 = self.run_hook({"action": "configure", "payload": {"settings": s2}})
        self.assertTrue(r2["ok"], f"configure 第二次失败: {r2}, raw={out2}")
        self.assertEqual(len(self.pool_server.pair_calls), 1, "相同配对码重保存不应重复兑换")
        self.assertIn("已出借接入过", r2["result"]["message"])
        for secret in (TEST_BUYER_KEY, TEST_BUYER_KEY_2, FAKE_PUSH_TOKEN):
            self.assertNotIn(secret, out2)
        saved_settings = json.loads((self.home_dir / "plugin_settings.json").read_text(encoding="utf-8"))
        self.assertEqual(saved_settings["buyer_key"], TEST_BUYER_KEY_2)

        # 3) 无效配对码 -> 外层 ok:false + error 字段，进程退出码仍为 0（hook.go 契约）
        before_pairs = len(self.pool_server.pair_calls)
        out3, r3 = self.run_hook({
            "action": "configure",
            "payload": {"settings": {"pool_url": self.pool_root, "lend_pair_code": BAD_PAIR_CODE, "enable_pi_provider": False}},
        })
        self.assertFalse(r3["ok"], f"无效配对码应返回 ok:false: {r3}")
        self.assertTrue(r3.get("error"), f"ok:false 必须带 error 字段: {r3}")
        self.assertEqual(len(self.pool_server.pair_calls), before_pairs + 1)
        self.assertNotIn(BAD_PAIR_CODE, r3["error"])
        self.assertNotIn(TEST_BUYER_KEY_2, out3)

        # disable 停掉后台推送但保留猫咖 provider
        _, r_dis = self.run_hook({"action": "disable", "payload": {}})
        self.assertTrue(r_dis["ok"] and r_dis["result"]["ok"])
        self.assertIn("TokenLoop provider 保留", r_dis["result"]["message"])
        self.assertFalse(poolctl.get_status()["push"]["running"])


class McpStdioE2ETests(PoolctlTestBase):
    def test_8_mcp_stdio_protocol_and_tools(self):
        # 预写 plugin_settings（无 admin_token，用于验证 gift 友好 isError）
        poolctl.save_settings({
            **poolctl.SETTINGS_DEFAULTS,
            "pool_url": self.pool_root,
            "buyer_key": TEST_BUYER_KEY,
            "admin_token": "",
        })

        proc = subprocess.Popen(
            [sys.executable, "-B", "-X", "utf8", str(POOLCTL_SCRIPT), "mcp"],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", env=dict(os.environ),
        )
        messages = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "pool_status", "arguments": {}}},
            {"jsonrpc": "2.0", "id": 4, "method": "tools/call", "params": {"name": "pool_attach", "arguments": {"client": "generic", "mode": "pool-only"}}},
            {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": {"name": "pool_gift", "arguments": {"name": "测试"}}},
            {"jsonrpc": "2.0", "id": 6, "method": "tools/call", "params": {"name": "pool_detach", "arguments": {"client": "all"}}},
            {"jsonrpc": "2.0", "id": 7, "method": "ping"},
            {"jsonrpc": "2.0", "id": 8, "method": "unknown/method"},
        ]
        try:
            payload = "".join(json.dumps(m, ensure_ascii=False) + "\n" for m in messages)
            proc.stdin.write(payload)
            proc.stdin.close()
            stdout = proc.stdout.read()
            stderr = proc.stderr.read()
            rc = proc.wait(timeout=25)
            proc.stdout.close()
            proc.stderr.close()
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)

        self.assertEqual(rc, 0, f"MCP 进程退出码非 0: {rc}, stderr={stderr}, stdout={stdout}")
        lines = [ln for ln in stdout.splitlines() if ln.strip()]
        responses = []
        for ln in lines:
            responses.append(json.loads(ln))  # 若有非 JSON 行这里直接抛错
        by_id = {r["id"]: r for r in responses}
        self.assertEqual(len(responses), 8, f"通知不应回包且每个请求只回一次: {responses}")
        self.assertEqual(set(by_id), {1, 2, 3, 4, 5, 6, 7, 8})
        for r in responses:
            self.assertEqual(r.get("jsonrpc"), "2.0")

        init_res = by_id[1]["result"]
        self.assertEqual(init_res["protocolVersion"], "2024-11-05")
        self.assertEqual(init_res["capabilities"], {"tools": {}})
        self.assertEqual(init_res["serverInfo"], {"name": "tokenloop-pool", "version": "1.0.0"})

        tools = by_id[2]["result"]["tools"]
        self.assertEqual(
            {t["name"] for t in tools},
            {"pool_status", "pool_lend_join", "pool_lend_stop", "pool_attach", "pool_detach", "pool_gift", "pool_supply_overview", "pool_supply_add", "pool_supply_manage", "pool_self_pair"},
        )
        for t in tools:
            self.assertTrue(t.get("description"))
            schema = t.get("inputSchema")
            self.assertIsInstance(schema, dict)
            self.assertEqual(schema.get("type"), "object")
            self.assertIsInstance(schema.get("properties"), dict)
            self.assertIsInstance(schema.get("required"), list)
            for req_key in schema["required"]:
                self.assertIn(req_key, schema["properties"])

        s_res = by_id[3]["result"]
        self.assertFalse(s_res.get("isError", True), s_res)
        self.assertNotIn(TEST_BUYER_KEY, json.dumps(s_res, ensure_ascii=False))
        self.assertIn("TokenLoop 池地址", s_res["content"][0]["text"])

        g_res = by_id[4]["result"]
        self.assertFalse(g_res.get("isError", True))
        self.assertIn(self.pool_root + "/v1", g_res["content"][0]["text"])
        self.assertNotIn(TEST_BUYER_KEY, json.dumps(g_res, ensure_ascii=False))

        gift_res = by_id[5]["result"]
        self.assertTrue(gift_res.get("isError"), f"无 admin_token 时 gift 应返回 isError=True: {gift_res}")
        self.assertIn("admin_token", gift_res["content"][0]["text"])

        self.assertFalse(by_id[6]["result"].get("isError", True))
        self.assertEqual(by_id[7]["result"], {})
        self.assertEqual(by_id[8]["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
