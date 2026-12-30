#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""TokenLoop 共享额度池插件本机核心（poolctl）。

提供可 import 的 Python 函数、命令行子命令以及纯标准库 MCP stdio server。
兼容 Python 3.10+，零第三方依赖。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

DEFAULT_POOL_URL = "https://tekii.cn/tokenloop"
DEFAULT_CLOWDER_API = "http://127.0.0.1:3030"
DEFAULT_GATEWAY_PORT = 18765
SERVER_NAME = "tokenloop-pool"
SERVER_VERSION = "1.0.0"

BEGIN_MARK = "# >>> tokenloop-pool >>>"
END_MARK = "# <<< tokenloop-pool <<<"

SETTINGS_DEFAULTS: dict[str, Any] = {
    "pool_url": DEFAULT_POOL_URL,
    "clowder_api": DEFAULT_CLOWDER_API,
    "buyer_key": "",
    "admin_token": "",
    "gateway_mode": "pool-only",
    "enable_pi_provider": True,
    "auto_attach_client": "none",
    "lend_kind": "codex",
    "lend_pair_code": "",
    "lend_background": True,
}
SETTINGS_KEYS = frozenset(SETTINGS_DEFAULTS)
VALID_GATEWAY_MODES = ("pool-only", "official-first", "pool-first")
# 默认优先级：DeepSeek 1214 实测三端最快最稳；GPT-6.3 次之（可能受号主保护线限制）
PREFERRED_MODELS = ("deepseek-v4.1-flash-1214", "gpt-6.3-astra", "deepseek", "glm", "kimi", "codex")
_BUSY_STATUSES = ("offline", "busy", "unavailable", "error", "capped")

IS_WINDOWS = os.name == "nt"
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
CREATE_NEW_PROCESS_GROUP = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x00000200)


class PoolError(Exception):
    """业务错误（message 必须已脱敏）。"""


# ---------------------------------------------------------------------------
# 路径、原子写入、脱敏
# ---------------------------------------------------------------------------


def state_dir() -> Path:
    env_home = os.environ.get("TOKENLOOP_PLUGIN_HOME", "").strip()
    root = Path(env_home).expanduser() if env_home else (Path.home() / ".tokenloop")
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass
    return root


def vendor_dir() -> Path:
    env_vendor = os.environ.get("TOKENLOOP_VENDOR_DIR", "").strip()
    if env_vendor:
        p = Path(env_vendor).expanduser()
        if p.is_dir():
            return p
    return Path(__file__).resolve().parent.parent / "vendor"


def atomic_write_text(path: Path | str, text: str, mode: int = 0o600) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.write(text)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        try:
            os.chmod(tmp_path, mode)
        except OSError:
            pass
        for attempt in range(4):
            try:
                os.replace(str(tmp_path), str(path))
                break
            except PermissionError:
                if attempt == 3:
                    raise
                time.sleep(0.05)
        try:
            os.chmod(path, mode)
        except OSError:
            pass
        return path
    finally:
        try:
            if tmp_path.exists():
                tmp_path.unlink()
        except OSError:
            pass


def atomic_write_json(path: Path | str, data: Any) -> Path:
    return atomic_write_text(path, json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def mask(secret: Any) -> str:
    if secret is None:
        return ""
    s = str(secret).strip()
    if not s:
        return ""
    if len(s) >= 11:
        return f"{s[:6]}••••{s[-4:]}"
    return "••••"


def _load_push_tokens_from_disk() -> list[str]:
    tokens: list[str] = []
    try:
        cfg = json.loads((state_dir() / "push_config.json").read_text(encoding="utf-8"))
        for item in cfg.get("targets") or []:
            if isinstance(item, dict) and item.get("push_token"):
                tokens.append(str(item["push_token"]))
    except Exception:
        pass
    return tokens


def known_secrets(extra: Iterable[Any] = ()) -> list[str]:
    secrets: list[str] = []
    try:
        settings = load_settings()
        for k in ("buyer_key", "admin_token", "lend_pair_code"):
            if settings.get(k):
                secrets.append(str(settings[k]))
    except Exception:
        pass
    for k in ("TOKENLOOP_BUYER_KEY", "TOKENLOOP_ADMIN_TOKEN"):
        if os.environ.get(k):
            secrets.append(os.environ[k])
    secrets.extend(_load_push_tokens_from_disk())
    for s in extra:
        if s and isinstance(s, str):
            secrets.append(s)
    # 去重，长串优先，避免短前缀先替换导致长 token 残留后半段
    return sorted({s for s in secrets if len(s) >= 4}, key=len, reverse=True)


_TOKEN_RE = re.compile(r"tl-(?:sk|pair|push|pt)[A-Za-z0-9_\-]{4,}")
_FIELD_SECRET_RE = re.compile(
    r"(?i)((?:push_token|access_token|refresh_token|admin_token|buyer_key)\s*[\"']?\s*[:=]\s*[\"']?)([A-Za-z0-9_\-]{6,})"
)


def redact(text: Any, extra_secrets: Iterable[Any] = ()) -> str:
    s = str(text if text is not None else "")
    for sec in known_secrets(extra_secrets):
        if sec in s:
            s = s.replace(sec, mask(sec))
    s = _TOKEN_RE.sub(lambda m: mask(m.group(0)), s)
    s = _FIELD_SECRET_RE.sub(lambda m: m.group(1) + mask(m.group(2)), s)
    return s


def scrub_obj(obj: Any) -> Any:
    """递归清除状态/返回结构里敏感字段的明文值。"""
    sensitive_frag = ("token", "secret", "password")
    safe_keys = {"push_token_masked"}
    if isinstance(obj, dict):
        out = {}
        for k, v in obj.items():
            kl = str(k).lower()
            if kl == "api_key":
                out[k] = v  # pool_gift 明确允许返回礼包 api_key；其余接口不返回此键
            elif kl in safe_keys or "masked" in kl:
                out[k] = v
            elif any(f in kl for f in sensitive_frag) or kl in ("api_key_plain", "pairing_code"):
                out[k] = mask(v) if v else v
            else:
                out[k] = scrub_obj(v)
        return out
    if isinstance(obj, list):
        return [scrub_obj(x) for x in obj]
    if isinstance(obj, str):
        return redact(obj)
    return obj


# ---------------------------------------------------------------------------
# 设置与状态
# ---------------------------------------------------------------------------


def load_settings() -> dict[str, Any]:
    merged = dict(SETTINGS_DEFAULTS)
    path = state_dir() / "plugin_settings.json"
    try:
        if path.is_file():
            raw = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                for k in SETTINGS_KEYS:
                    if k in raw and raw[k] is not None:
                        merged[k] = raw[k]
    except Exception:
        pass
    merged["pool_url"] = str(merged.get("pool_url") or DEFAULT_POOL_URL).rstrip("/")
    return merged


def save_settings(settings: dict[str, Any]) -> dict[str, Any]:
    clean = {k: settings[k] for k in SETTINGS_KEYS if k in settings}
    if "pool_url" in clean and clean["pool_url"]:
        clean["pool_url"] = str(clean["pool_url"]).rstrip("/")
    atomic_write_json(state_dir() / "plugin_settings.json", clean)
    return load_settings()


def get_pool_url(explicit: str | None = None) -> str:
    for val in (explicit, os.environ.get("TOKENLOOP_POOL_URL"), load_settings().get("pool_url")):
        if val and str(val).strip():
            return str(val).strip().rstrip("/")
    return DEFAULT_POOL_URL


def get_buyer_key(explicit: str | None = None) -> str:
    for val in (explicit, os.environ.get("TOKENLOOP_BUYER_KEY"), load_settings().get("buyer_key")):
        if val and str(val).strip():
            return str(val).strip()
    return ""


def get_admin_token(explicit: str | None = None) -> str:
    for val in (explicit, os.environ.get("TOKENLOOP_ADMIN_TOKEN"), load_settings().get("admin_token")):
        if val and str(val).strip():
            return str(val).strip()
    return ""


def read_state() -> dict[str, Any]:
    path = state_dir() / "state.json"
    try:
        if path.is_file():
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
    except Exception:
        pass
    return {}


def write_state(state: dict[str, Any]) -> None:
    atomic_write_json(state_dir() / "state.json", state)


def update_state(**fields: Any) -> dict[str, Any]:
    st = read_state()
    st.update(fields)
    write_state(st)
    return st


# ---------------------------------------------------------------------------
# HTTP（默认直连，禁用系统代理；不带 Origin）
# ---------------------------------------------------------------------------


def _opener(use_proxy: bool = False):
    if use_proxy:
        return urllib.request.build_opener()
    return urllib.request.build_opener(urllib.request.ProxyHandler({}))


def http_json(
    method: str,
    url: str,
    body: Any = None,
    headers: dict[str, str] | None = None,
    timeout: float = 8.0,
    use_proxy: bool = False,
    extra_secrets: Iterable[Any] = (),
) -> Any:
    hdrs = {"Accept": "application/json"}
    if headers:
        hdrs.update(headers)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        hdrs.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    try:
        with _opener(use_proxy).open(req, timeout=timeout) as resp:
            raw = resp.read(4 * 1024 * 1024)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(65536)
        except Exception:
            raw = b""
        code = exc.code
        try:
            exc.close()
        except Exception:
            pass
        detail = ""
        try:
            parsed = json.loads(raw.decode("utf-8", errors="replace"))
            if isinstance(parsed, dict):
                err = parsed.get("error")
                detail = (
                    parsed.get("detail")
                    or (err.get("message") if isinstance(err, dict) else err)
                    or parsed.get("message")
                    or ""
                )
        except Exception:
            detail = ""
        if not detail:
            detail = raw.decode("utf-8", errors="replace").strip()[:200]
        raise PoolError(redact(f"HTTP {code}" + (f": {detail}" if detail else ""), extra_secrets)) from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise PoolError(redact(f"网络请求失败 ({url.split('?')[0]}): {reason}", extra_secrets)) from None
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        raise PoolError("服务返回了非 JSON 响应") from None


def pool_api_root(pool_url: str) -> str:
    root = pool_url.rstrip("/")
    if root.endswith("/v1"):
        root = root[:-3].rstrip("/")
    return root


def pool_openai_base(pool_url: str) -> str:
    root = pool_url.rstrip("/")
    return root if root.endswith("/v1") else root + "/v1"


# ---------------------------------------------------------------------------
# 进程安全
# ---------------------------------------------------------------------------


def _subprocess_hidden_kwargs() -> dict[str, Any]:
    if IS_WINDOWS:
        return {"creationflags": CREATE_NO_WINDOW}
    return {}


def get_process_info(pid: int | None) -> tuple[bool, str]:
    """返回 (是否存活, 命令行)。Windows 命令行为空视为非存活/不可信。"""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return False, ""
    if pid <= 0:
        return False, ""
    if IS_WINDOWS:
        ps_cmd = (
            f"$p = Get-CimInstance Win32_Process -Filter \"ProcessId={pid}\" -ErrorAction SilentlyContinue; "
            "if ($p -and $p.CommandLine) { $p.CommandLine }"
        )
        try:
            proc = subprocess.run(
                ["powershell", "-NoProfile", "-NonInteractive", "-Command", ps_cmd],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=12,
                **_subprocess_hidden_kwargs(),
            )
            cmdline = (proc.stdout or "").strip()
            return (bool(cmdline), cmdline)
        except Exception:
            return False, ""
    # POSIX
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False, ""
    except PermissionError:
        pass
    except OSError:
        return False, ""
    try:
        stat_path = Path(f"/proc/{pid}/stat")
        if stat_path.exists():
            stat_txt = stat_path.read_text(encoding="utf-8", errors="replace")
            rparen = stat_txt.rfind(")")
            if rparen != -1 and stat_txt[rparen + 2 : rparen + 3] == "Z":
                return False, ""
    except Exception:
        pass
    cmdline = ""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        cmdline = raw.replace(b"\x00", b" ").decode("utf-8", errors="replace").strip()
    except Exception:
        try:
            proc = subprocess.run(
                ["ps", "-o", "args=", "-p", str(pid)],
                capture_output=True,
                text=True,
                timeout=5,
            )
            cmdline = (proc.stdout or "").strip()
        except Exception:
            cmdline = ""
    return True, cmdline


def is_pid_running(pid: int | None) -> bool:
    alive, _ = get_process_info(pid)
    return alive


def _norm_cmd(s: str) -> str:
    return s.replace("\\", "/")


def _cmd_matches(cmdline: str, expected_marker: str | Iterable[str]) -> bool:
    if not cmdline:
        return False
    norm = _norm_cmd(cmdline).lower()
    if isinstance(expected_marker, str):
        markers = [expected_marker]
    else:
        markers = list(expected_marker)
    return all(_norm_cmd(str(m)).lower() in norm for m in markers if m)


def kill_managed_process(
    pid: int | None,
    expected_marker: str | Iterable[str],
) -> bool:
    """仅当 pid 存活且命令行匹配 expected_marker 时才终止；否则绝不杀进程。返回是否执行了终止。"""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    alive, cmdline = get_process_info(pid)
    if not alive or not _cmd_matches(cmdline, expected_marker):
        return False
    if IS_WINDOWS:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            timeout=20,
            **_subprocess_hidden_kwargs(),
        )
        for _ in range(30):
            if not is_pid_running(pid):
                break
            time.sleep(0.1)
    else:
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            pass
        deadline = time.time() + 3.0
        while time.time() < deadline and is_pid_running(pid):
            time.sleep(0.1)
        if is_pid_running(pid):
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass
    return True


# ---------------------------------------------------------------------------
# 出借推送与本地网关
# ---------------------------------------------------------------------------


def _file_sha256(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return ""


def _logs_dir() -> Path:
    p = state_dir() / "logs"
    p.mkdir(parents=True, exist_ok=True)
    return p


_BG_PROCS: list[subprocess.Popen] = []


def _popen_background(cmd: list[str], log_path: Path) -> subprocess.Popen:
    fh = open(log_path, "ab", buffering=0)
    kwargs: dict[str, Any] = {
        "stdin": subprocess.DEVNULL,
        "stdout": fh,
        "stderr": subprocess.STDOUT,
        "close_fds": True,
    }
    if IS_WINDOWS:
        kwargs["creationflags"] = CREATE_NO_WINDOW | CREATE_NEW_PROCESS_GROUP
    else:
        kwargs["start_new_session"] = True
    try:
        proc = subprocess.Popen(cmd, **kwargs)
        _BG_PROCS.append(proc)
        return proc
    finally:
        fh.close()


def _read_log_tail(path: Path, max_bytes: int = 4000) -> str:
    try:
        data = path.read_bytes()
        return data[-max_bytes:].decode("utf-8", errors="replace").strip()
    except OSError:
        return ""


def _push_key_id(cfg_path: Path) -> str | None:
    try:
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        targets = cfg.get("targets") or []
        if targets and isinstance(targets[0], dict):
            kid = targets[0].get("key_id") or targets[0].get("account_id")
            return str(kid) if kid else None
    except Exception:
        pass
    return None


def lend(
    pairing_code: str | None = None,
    kind: str | None = None,
    codex_home: str | None = None,
    credentials_file: str | None = None,
    background: bool | None = None,
    once: bool = False,
    pool_url: str | None = None,
) -> dict[str, Any]:
    settings = load_settings()
    kind = kind or settings.get("lend_kind") or "codex"
    if kind not in ("codex", "kimi"):
        raise PoolError(f"不支持的出借类型: {kind}")
    if once:
        background = False
    elif background is None:
        background = bool(settings.get("lend_background", True))

    script = vendor_dir() / "token_push_agent.py"
    if not script.is_file():
        raise PoolError(f"未找到推送脚本: {script}（可设置 TOKENLOOP_VENDOR_DIR）")

    cfg_path = state_dir() / "push_config.json"
    server = get_pool_url(pool_url)
    pairing_code = pairing_code.strip() if pairing_code else ""

    if pairing_code or not background:
        if not pairing_code and not cfg_path.is_file():
            raise PoolError("请提供 --pairing-code，或先完成一次配对生成 push_config.json")
        pair_log = _logs_dir() / "push_pair.log"
        with open(pair_log, "ab") as log_fh:
            if pairing_code:
                cmd = [
                    sys.executable, "-X", "utf8", str(script),
                    "--server", server,
                    "--pairing-code", pairing_code,
                    "--kind", kind,
                    "--once",
                    "--save-config", str(cfg_path),
                ]
                if codex_home:
                    cmd += ["--codex-home", str(codex_home)]
                if credentials_file:
                    cmd += ["--credentials-file", str(credentials_file)]
            else:
                cmd = [sys.executable, "-X", "utf8", str(script), "--config", str(cfg_path), "--once"]
            log_fh.write(("\n$ " + redact(" ".join(cmd), [pairing_code]) + "\n").encode("utf-8", errors="replace"))
            log_fh.flush()
            try:
                proc = subprocess.run(
                    cmd,
                    stdin=subprocess.DEVNULL,
                    stdout=log_fh,
                    stderr=subprocess.STDOUT,
                    timeout=60,
                    **_subprocess_hidden_kwargs(),
                )
            except subprocess.TimeoutExpired:
                raise PoolError("配对/单次推送超时（60s）") from None
        if proc.returncode != 0:
            tail = _read_log_tail(pair_log)
            raise PoolError(redact(f"配对/单次推送失败（退出码 {proc.returncode}）: {tail}", [pairing_code]))
        if not cfg_path.is_file():
            raise PoolError("推送脚本未生成 push_config.json")
        # 配对码已写入配置，成功使用后清除 settings 中可能残留的明文配对码？不擅自改 settings，由 hook 管 redeemed hash。
        if not background:
            return {
                "ok": True,
                "key_id": _push_key_id(cfg_path),
                "push_pid": None,
                "background": False,
                "message": "单次推送完成（配对配置已保存，未暴露 push_token）",
            }

    # background=True：需要已有 push_config.json
    if not cfg_path.is_file():
        raise PoolError("缺少 push_config.json，后台出借需要先提供 pairing_code")

    cfg_hash = _file_sha256(cfg_path)
    st = read_state()
    old_pid = st.get("push_pid")
    if old_pid and st.get("push_config_sha256") == cfg_hash:
        alive, cmdline = get_process_info(old_pid)
        if alive and _cmd_matches(cmdline, ["token_push_agent.py", cfg_path.name]) and is_pid_running(old_pid):
            return {
                "ok": True,
                "key_id": _push_key_id(cfg_path),
                "push_pid": int(old_pid),
                "background": True,
                "reused": True,
                "message": f"后台推送已在运行（PID {old_pid}），配置未变，复用现有进程",
            }
    if old_pid:
        stop_lend()
    else:
        # 清理 state 里失效的 pid 字段
        pass

    proc = _popen_background(
        [sys.executable, "-X", "utf8", str(script), "--config", str(cfg_path), "--interval", "60"],
        _logs_dir() / "push.log",
    )
    time.sleep(0.2)
    if proc.poll() is not None:
        tail = _read_log_tail(_logs_dir() / "push.log")
        raise PoolError(redact(f"后台推送进程启动后立即退出（code={proc.returncode}）: {tail}"))
    update_state(
        push_pid=proc.pid,
        push_config_sha256=cfg_hash,
        push_kind=kind,
    )
    return {
        "ok": True,
        "key_id": _push_key_id(cfg_path),
        "push_pid": proc.pid,
        "background": True,
        "reused": False,
        "message": f"后台出借推送已启动（PID {proc.pid}）",
    }


def stop_lend() -> dict[str, Any]:
    st = read_state()
    pid = st.get("push_pid")
    stopped = False
    if pid:
        alive, cmdline = get_process_info(pid)
        if alive and _cmd_matches(cmdline, ["token_push_agent.py"]) and _cmd_matches(cmdline, "push_config.json"):
            stopped = kill_managed_process(pid, ["token_push_agent.py"])
    st.pop("push_pid", None)
    st.pop("push_config_sha256", None)
    write_state(st)
    return {
        "ok": True,
        "stopped": stopped,
        "message": "已停止后台出借推送" if stopped else "后台出借推送未在运行（已清理失效状态）",
    }


# 兼容别名
lend_stop = stop_lend


def _port_open(port: int) -> bool:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.settimeout(0.3)
        return s.connect_ex(("127.0.0.1", int(port))) == 0
    finally:
        s.close()


def _free_port() -> int:
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])
    finally:
        s.close()


def _gateway_health(port: int, timeout: float = 1.5) -> dict[str, Any] | None:
    try:
        data = http_json("GET", f"http://127.0.0.1:{int(port)}/health", timeout=timeout)
        return data if isinstance(data, dict) else None
    except PoolError:
        return None


def stop_local_gateway() -> dict[str, Any]:
    st = read_state()
    pid = st.get("gateway_pid")
    stopped = False
    if pid:
        alive, cmdline = get_process_info(pid)
        if alive and _cmd_matches(cmdline, "local_pool_gateway.py"):
            stopped = kill_managed_process(pid, "local_pool_gateway.py")
    st.pop("gateway_pid", None)
    st.pop("gateway_mode", None)
    write_state(st)
    return {"ok": True, "stopped": stopped, "message": "已停止本地网关" if stopped else "本地网关未由本插件运行"}


# 公开别名
stop_gateway = stop_local_gateway


def ensure_gateway(
    pool_url: str | None = None,
    buyer_key: str | None = None,
    mode: str | None = None,
    port: int | None = None,
    timeout_s: float = 10.0,
) -> tuple[int, str]:
    if mode not in ("official-first", "pool-first"):
        raise PoolError(f"本地网关仅支持 official-first / pool-first，当前 mode={mode}")
    key = get_buyer_key(buyer_key)
    if not key:
        raise PoolError("启动本地网关/借入模式需要 buyer_key，请先在插件设置或参数中提供买家 Key")
    server = get_pool_url(pool_url)
    st = read_state()

    existing_pid = st.get("gateway_pid")
    existing_port = st.get("gateway_port")
    if existing_pid and existing_port and st.get("gateway_mode") == mode and not port:
        alive, cmdline = get_process_info(existing_pid)
        if alive and _cmd_matches(cmdline, "local_pool_gateway.py") and _gateway_health(int(existing_port)):
            return int(existing_port), mode

    if existing_pid:
        stop_local_gateway()
        st = read_state()

    script = vendor_dir() / "local_pool_gateway.py"
    if not script.is_file():
        raise PoolError(f"未找到本地网关脚本: {script}")

    desired = int(port or st.get("gateway_port") or DEFAULT_GATEWAY_PORT)
    chosen: int | None = None
    if not _port_open(desired):
        chosen = desired
    else:
        health = _gateway_health(desired)
        # 是我们兼容的健康网关则复用端口（不重复拉进程）
        if health and health.get("ok") is True and "mode" in health:
            st = read_state()
            st["gateway_port"] = desired
            write_state(st)
            return desired, mode
        chosen = _free_port()

    cmd = [
        sys.executable, "-X", "utf8", str(script),
        "--host", "127.0.0.1",
        "--port", str(chosen),
        "--server", server,
        "--buyer-key", key,
        "--mode", mode,
    ]
    proc = _popen_background(cmd, _logs_dir() / "gateway.log")
    st = read_state()
    st["gateway_pid"] = proc.pid
    st["gateway_port"] = chosen
    st["gateway_mode"] = mode
    write_state(st)

    deadline = time.time() + timeout_s
    while time.time() < deadline:
        if _gateway_health(chosen, timeout=1.0):
            return chosen, mode
        if proc.poll() is not None:
            break
        time.sleep(0.25)
    kill_managed_process(proc.pid, "local_pool_gateway.py")
    tail = _read_log_tail(_logs_dir() / "gateway.log")
    st = read_state()
    st.pop("gateway_pid", None)
    write_state(st)
    raise PoolError(redact(f"本地网关启动后 {timeout_s:.0f}s 内未通过健康检查: {tail}", [key]))


def compute_bases(
    mode: str | None = None,
    pool_url: str | None = None,
    buyer_key: str | None = None,
    gateway_port: int | None = None,
) -> dict[str, Any]:
    settings = load_settings()
    mode = mode or settings.get("gateway_mode") or "pool-only"
    if mode not in VALID_GATEWAY_MODES:
        raise PoolError(f"无效的 gateway_mode: {mode}")
    server = get_pool_url(pool_url)
    if mode == "pool-only":
        openai_base = pool_openai_base(server)
        anthropic_base = pool_api_root(server)
        return {
            "mode": mode,
            "openai_base": openai_base,
            "anthropic_base": anthropic_base,
            "gateway_running": False,
        }
    port, _ = ensure_gateway(pool_url=server, buyer_key=buyer_key, mode=mode, port=gateway_port)
    return {
        "mode": mode,
        "openai_base": f"http://127.0.0.1:{port}/v1",
        "anthropic_base": f"http://127.0.0.1:{port}",
        "gateway_running": True,
        "gateway_port": port,
    }


# ---------------------------------------------------------------------------
# 客户端 attach / detach
# ---------------------------------------------------------------------------


def _timestamp() -> str:
    return datetime.now().strftime("%Y%m%d_%H%M%S")


def _unique_backup(path: Path) -> Path:
    if not path.exists():
        return path
    for i in range(1, 1000):
        cand = path.with_name(f"{path.name}-{i}")
        if not cand.exists():
            return cand
    return path.with_name(f"{path.name}-{time.time_ns()}")


def _toml_str(value: str) -> str:
    return json.dumps(str(value), ensure_ascii=False)


def _strip_kimi_block(text: str) -> str:
    lines = text.splitlines(keepends=True)
    out: list[str] = []
    in_block = False
    found = False
    for line in lines:
        s = line.strip()
        if not in_block and s.startswith(BEGIN_MARK):
            in_block = True
            found = True
            continue
        if in_block and s.startswith(END_MARK):
            in_block = False
            continue
        if not in_block:
            out.append(line)
    result = "".join(out)
    if found:
        result = re.sub(r"\n[ \t]*\n[ \t]*\n+", "\n\n", result)
        result = result.strip("\n")
        if result:
            result += "\n"
    return result


def _split_top_lines(text: str) -> tuple[list[str], list[str]]:
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip().startswith("["):
            return lines[:i], lines[i:]
    return lines, []


def _find_top_assignment(top_lines: list[str], key: str) -> int | None:
    for i, line in enumerate(top_lines):
        if line.lstrip().startswith("#"):
            continue
        if re.match(rf"^\s*{re.escape(key)}\s*=", line):
            return i
    return None


def _set_top_assignment(text: str, key: str, value: str) -> str:
    top, rest = _split_top_lines(text)
    new_line = f"{key} = {_toml_str(value)}"
    idx = _find_top_assignment(top, key)
    if idx is not None:
        top[idx] = new_line
    else:
        insert_at = 0
        while insert_at < len(top) and top[insert_at].lstrip().startswith("#"):
            insert_at += 1
        top.insert(insert_at, new_line)
    joined = "\n".join(top + rest)
    return joined + "\n" if joined else ""


def _restore_top_assignment(text: str, key: str, prev_raw_line: str | None, expected_current: str) -> str:
    top, rest = _split_top_lines(text)
    idx = _find_top_assignment(top, key)
    if idx is not None:
        m = re.match(rf"^\s*{re.escape(key)}\s*=\s*(.+?)\s*$", top[idx])
        cur_val = ""
        if m:
            raw_val = m.group(1)
            try:
                cur_val = json.loads(raw_val)
            except Exception:
                cur_val = raw_val.strip("'\"")
        if cur_val != expected_current:
            # 用户 attach 后自行改过，不覆盖用户修改
            return "\n".join(top + rest) + "\n"
        if prev_raw_line is not None:
            top[idx] = prev_raw_line
        else:
            top.pop(idx)
    elif prev_raw_line is not None:
        insert_at = 0
        while insert_at < len(top) and top[insert_at].lstrip().startswith("#"):
            insert_at += 1
        top.insert(insert_at, prev_raw_line)
    joined = "\n".join(top + rest)
    return joined + "\n" if joined else ""


def discover_usable_models(pool_url: str | None = None, use_proxy: bool = False) -> list[str]:
    """拉取 /api/public/models，返回可用模型 ID（按 PREFERRED_MODELS 排序）。失败返回空列表。"""
    try:
        root = pool_api_root(get_pool_url(pool_url))
        payload = http_json("GET", f"{root}/api/public/models", timeout=6, use_proxy=use_proxy)
    except Exception:
        return []
    items = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        return []
    usable: list[str] = []
    for m in items:
        if isinstance(m, str) and m.strip():
            usable.append(m.strip())
        elif isinstance(m, dict):
            mid = str(m.get("id") or m.get("model") or "").strip()
            st = m.get("status")
            if mid and st not in _BUSY_STATUSES and m.get("available") is not False:
                usable.append(mid)
    uniq = list(dict.fromkeys(usable))
    return sorted(uniq, key=lambda x: (PREFERRED_MODELS.index(x) if x in PREFERRED_MODELS else 99, x))


def resolve_models(pool_url: str | None, model_name: str | None) -> tuple[str, list[str]]:
    requested = (model_name or "").strip()
    discovered = discover_usable_models(pool_url)
    if requested and requested.lower() != "auto":
        models_list = [requested] + [m for m in discovered if m != requested]
        return requested, models_list
    models_list = discovered or ["deepseek-v4.1-flash-1214", "deepseek"]
    return models_list[0], models_list


def _kimi_block(openai_base: str, buyer_key: str, models_list: list[str]) -> str:
    lines = [
        BEGIN_MARK,
        '[providers."tokenloop-pool"]',
        'type = "openai"',
        f"base_url = {_toml_str(openai_base)}",
        f"api_key = {_toml_str(buyer_key)}",
        "",
    ]
    for mid in models_list[:6]:
        alias = f"tokenloop/{mid}"
        lines += [
            f"[models.{_toml_str(alias)}]",
            'provider = "tokenloop-pool"',
            f"model = {_toml_str(mid)}",
            "max_context_size = 128000",
            "max_output_size = 8192",
            "",
        ]
    lines.append(END_MARK)
    return "\n".join(lines)


def _kimi_attach(config_dir: Path | None, openai_base: str, buyer_key: str, mode: str, set_default: bool, use_env_home: bool, model_name: str | None = None, pool_url: str | None = None) -> dict[str, Any]:
    primary_model, models_list = resolve_models(pool_url, model_name)
    primary_alias = f"tokenloop/{primary_model}"
    if config_dir is None:
        if use_env_home and os.environ.get("KIMI_CODE_HOME"):
            config_dir = Path(os.environ["KIMI_CODE_HOME"]).expanduser()
        else:
            config_dir = Path.home() / ".kimi-code"
    config_dir.mkdir(parents=True, exist_ok=True)
    path = config_dir / "config.toml"
    original_text = path.read_text(encoding="utf-8") if path.is_file() else ""
    if path.is_file():
        backup = _unique_backup(path.with_name(f"{path.name}.tokenloop-bak-{_timestamp()}"))
        shutil.copy2(path, backup)

    body = _strip_kimi_block(original_text).rstrip("\n")
    st = read_state()
    attached = st.get("attached") if isinstance(st.get("attached"), dict) else {}
    prev_entry = attached.get("kimi") if isinstance(attached.get("kimi"), dict) else None

    prev_defaults: dict[str, Any] = {}
    if prev_entry and "prev_defaults" in prev_entry:
        prev_defaults = prev_entry.get("prev_defaults") or {}

    if set_default:
        top, _ = _split_top_lines(body)
        if not prev_defaults or ("default_provider" not in prev_defaults and prev_entry is None):
            for key in ("default_provider", "default_model"):
                idx = _find_top_assignment(top, key)
                prev_defaults[key] = top[idx] if idx is not None else None
        body = _set_top_assignment(body, "default_provider", "tokenloop-pool")
        body = _set_top_assignment(body, "default_model", primary_alias)
    elif prev_entry and prev_entry.get("set_default"):
        # 之前改过默认、这次不改：先把旧默认还原再按非默认写入，避免 prev 记录错乱
        pd = prev_defaults
        body = _restore_top_assignment(body, "default_provider", pd.get("default_provider"), "tokenloop-pool")
        body = _restore_top_assignment(body, "default_model", pd.get("default_model"), primary_alias)

    block = _kimi_block(openai_base, buyer_key, models_list)
    new_text = (body.rstrip("\n") + "\n\n" if body.strip() else "") + block + "\n"
    atomic_write_text(path, new_text)

    attached["kimi"] = {
        "config_path": str(path.resolve()),
        "set_default": bool(set_default),
        "prev_defaults": prev_defaults,
        "mode": mode,
        "model": primary_model,
        "available_models": models_list,
    }
    st["attached"] = attached
    write_state(st)
    aliases = [f"tokenloop/{m}" for m in models_list[:4]]
    return {
        "ok": True,
        "client": "kimi",
        "config_path": str(path),
        "base_url": openai_base,
        "model": primary_model,
        "available_models": models_list,
        "message": f"已写入 Kimi Code tokenloop-pool provider，主模型 {primary_alias}（可选别名：{', '.join(aliases)}）" + ("（已设为默认模型）" if set_default else ""),
        "hint": f"重启 Kimi Code 或运行 `kimi -m {primary_alias}`（非交互用 `kimi -m {primary_alias} -p \"任务\"`，不要加 --auto/--yolo）生效。",
    }


def _kimi_detach(info: dict[str, Any] | None, config_dir: Path | None = None) -> None:
    cfg_path = Path(info["config_path"]) if info and info.get("config_path") else None
    if cfg_path is None:
        cfg_dir = config_dir or (Path.home() / ".kimi-code")
        cfg_path = cfg_dir / "config.toml"
    if not cfg_path.is_file():
        return
    text = _strip_kimi_block(cfg_path.read_text(encoding="utf-8"))
    pd = (info or {}).get("prev_defaults") or {}
    if (info or {}).get("set_default"):
        text = _restore_top_assignment(text, "default_provider", pd.get("default_provider"), "tokenloop-pool")
        text = _restore_top_assignment(text, "default_model", pd.get("default_model"), "tokenloop/kimi")
    atomic_write_text(cfg_path, text)


def _write_codex_wrappers(bin_dir: Path, config_dir: Path, buyer_key: str) -> tuple[Path, Path]:
    bin_dir.mkdir(parents=True, exist_ok=True)
    cfg_win = str(config_dir.resolve())
    cmd_path = bin_dir / "tokenloop-codex.cmd"
    cmd_content = (
        "@echo off\r\n"
        f'set "CODEX_HOME={cfg_win}"\r\n'
        f'set "TOKENLOOP_POOL_API_KEY={buyer_key}"\r\n'
        "codex --profile tokenloop %*\r\n"
    )
    atomic_write_text(cmd_path, cmd_content)
    posix_path = bin_dir / "tokenloop-codex"
    esc_dir = cfg_win.replace('"', '\\"')
    esc_key = buyer_key.replace('"', '\\"')
    posix_content = (
        "#!/bin/sh\n"
        f'export CODEX_HOME="{esc_dir}"\n'
        f'export TOKENLOOP_POOL_API_KEY="{esc_key}"\n'
        'exec codex --profile tokenloop "$@"\n'
    )
    atomic_write_text(posix_path, posix_content)
    try:
        os.chmod(posix_path, 0o755)
    except OSError:
        pass
    return cmd_path, posix_path


def _codex_attach(config_dir: Path | None, openai_base: str, buyer_key: str, mode: str, model_name: str | None = None, pool_url: str | None = None) -> dict[str, Any]:
    primary_model, models_list = resolve_models(pool_url, model_name)
    cfg_dir = Path(config_dir).expanduser() if config_dir else (Path.home() / ".codex")
    cfg_dir.mkdir(parents=True, exist_ok=True)
    profile_path = cfg_dir / "tokenloop.config.toml"
    profile_text = "\n".join([
        f"# 池内可用模型（切换：codex --profile tokenloop -m <模型名>）：{', '.join(models_list[:5])}",
        f"model = {_toml_str(primary_model)}",
        'model_provider = "tokenloop-pool"',
        "",
        '[model_providers."tokenloop-pool"]',
        'name = "TokenLoop Pool"',
        f"base_url = {_toml_str(openai_base)}",
        'env_key = "TOKENLOOP_POOL_API_KEY"',
        'wire_api = "responses"',
        "requires_openai_auth = false",
        "",
    ])
    atomic_write_text(profile_path, profile_text)

    env_path = cfg_dir / ".env"
    st = read_state()
    attached = st.get("attached") if isinstance(st.get("attached"), dict) else {}
    prev_entry = attached.get("codex") if isinstance(attached.get("codex"), dict) else None
    env_prev_existed = bool(prev_entry.get("env_prev_existed")) if prev_entry else env_path.is_file()

    env_lines: list[str] = []
    if env_path.is_file():
        env_lines = env_path.read_text(encoding="utf-8").splitlines()
    filtered: list[str] = []
    found = False
    for line in env_lines:
        stripped = line.strip()
        if stripped.startswith("TOKENLOOP_POOL_API_KEY=") or stripped.startswith("export TOKENLOOP_POOL_API_KEY="):
            if not found:
                filtered.append(f"TOKENLOOP_POOL_API_KEY={buyer_key}")
                found = True
            continue
        filtered.append(line)
    if not found:
        filtered.append(f"TOKENLOOP_POOL_API_KEY={buyer_key}")
    atomic_write_text(env_path, "\n".join(filtered) + "\n")

    cmd_path, posix_path = _write_codex_wrappers(state_dir() / "bin", cfg_dir, buyer_key)

    attached["codex"] = {
        "config_dir": str(cfg_dir.resolve()),
        "profile_path": str(profile_path.resolve()),
        "env_path": str(env_path.resolve()),
        "wrapper_cmd": str(cmd_path),
        "wrapper_posix": str(posix_path),
        "env_prev_existed": env_prev_existed,
        "mode": mode,
    }
    st["attached"] = attached
    write_state(st)
    return {
        "ok": True,
        "client": "codex",
        "profile_path": str(profile_path),
        "wrapper_cmd": str(cmd_path),
        "wrapper_posix": str(posix_path),
        "base_url": openai_base,
        "model": primary_model,
        "available_models": models_list,
        "message": f"已生成独立 Codex profile `tokenloop.config.toml`（模型 `{primary_model}`，原生 Responses 接口，未改动主 config.toml）与包装脚本",
        "hint": f"用包装脚本启动：`{posix_path if not IS_WINDOWS else cmd_path}`；或在 CODEX_HOME 下执行 `codex --profile tokenloop`（需设置环境变量 TOKENLOOP_POOL_API_KEY）。",
    }


def _codex_detach(info: dict[str, Any] | None, config_dir: Path | None = None) -> None:
    info = info or {}
    cfg_dir = Path(info["config_dir"]) if info.get("config_dir") else (config_dir or (Path.home() / ".codex"))
    profile_path = Path(info["profile_path"]) if info.get("profile_path") else cfg_dir / "tokenloop.config.toml"
    for p in (
        profile_path,
        Path(info["wrapper_cmd"]) if info.get("wrapper_cmd") else state_dir() / "bin" / "tokenloop-codex.cmd",
        Path(info["wrapper_posix"]) if info.get("wrapper_posix") else state_dir() / "bin" / "tokenloop-codex",
    ):
        try:
            if p.exists():
                p.unlink()
        except OSError:
            pass
    env_path = Path(info["env_path"]) if info.get("env_path") else cfg_dir / ".env"
    if env_path.is_file():
        lines = env_path.read_text(encoding="utf-8").splitlines()
        kept = [
            ln for ln in lines
            if not (ln.strip().startswith("TOKENLOOP_POOL_API_KEY=") or ln.strip().startswith("export TOKENLOOP_POOL_API_KEY="))
        ]
        if not info.get("env_prev_existed", False) and not "\n".join(kept).strip():
            try:
                env_path.unlink()
            except OSError:
                pass
        else:
            atomic_write_text(env_path, ("\n".join(kept) + "\n") if kept else "")


CLAUDE_ENV_KEYS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
    "ANTHROPIC_MODEL",
    "ANTHROPIC_SMALL_FAST_MODEL",
    "ANTHROPIC_DEFAULT_HAIKU_MODEL",
    "ANTHROPIC_DEFAULT_SONNET_MODEL",
    "ANTHROPIC_DEFAULT_OPUS_MODEL",
)


def _claude_attach(
    config_dir: Path | None,
    anthropic_base: str,
    buyer_key: str,
    model_name: str,
    mode: str,
) -> dict[str, Any]:
    cfg_dir = Path(config_dir).expanduser() if config_dir else (Path.home() / ".claude")
    cfg_dir.mkdir(parents=True, exist_ok=True)
    path = cfg_dir / "settings.json"
    existed = path.is_file()
    settings: dict[str, Any] = {}
    if existed:
        raw = path.read_text(encoding="utf-8")
        try:
            parsed = json.loads(raw)
        except ValueError as exc:
            raise PoolError(f"Claude settings.json 不是合法 JSON，未做任何修改: {exc}") from None
        if not isinstance(parsed, dict):
            raise PoolError("Claude settings.json 顶层不是 JSON 对象，未做任何修改")
        settings = parsed

    backups_dir = state_dir() / "backups"
    backups_dir.mkdir(parents=True, exist_ok=True)
    if existed:
        shutil.copy2(path, _unique_backup(backups_dir / f"claude_settings_{_timestamp()}.json"))
        side_bak = _unique_backup(path.with_name(f"{path.name}.tokenloop-bak"))
        shutil.copy2(path, side_bak)

    st = read_state()
    attached = st.get("attached") if isinstance(st.get("attached"), dict) else {}
    prev_entry = attached.get("claude") if isinstance(attached.get("claude"), dict) else None

    env = settings.get("env")
    if not isinstance(env, dict):
        env = {}
    else:
        env = dict(env)

    if prev_entry and "prev" in prev_entry:
        prev_map = prev_entry["prev"]
        had_env = bool(prev_entry.get("had_env", True))
    else:
        prev_map = {k: {"exists": k in env, "value": env.get(k)} for k in CLAUDE_ENV_KEYS}
        had_env = isinstance(settings.get("env"), dict)

    written = {
        "ANTHROPIC_BASE_URL": anthropic_base,
        "ANTHROPIC_AUTH_TOKEN": buyer_key,
        "ANTHROPIC_MODEL": model_name,
        "ANTHROPIC_SMALL_FAST_MODEL": model_name,
        "ANTHROPIC_DEFAULT_HAIKU_MODEL": model_name,
        "ANTHROPIC_DEFAULT_SONNET_MODEL": model_name,
        "ANTHROPIC_DEFAULT_OPUS_MODEL": model_name,
    }
    env.update(written)
    settings["env"] = env
    atomic_write_text(path, json.dumps(settings, ensure_ascii=False, indent=2) + "\n")

    attached["claude"] = {
        "settings_path": str(path.resolve()),
        "prev": prev_map,
        "written": written,
        "had_env": had_env,
        "model_name": model_name,
        "mode": mode,
    }
    st["attached"] = attached
    write_state(st)
    return {
        "ok": True,
        "client": "claude",
        "settings_path": str(path),
        "base_url": anthropic_base,
        "model": model_name,
        "message": f"Claude Code 将重启后通过池子运行模型 `{model_name}`（实际为池内 Kimi/Codex 等模型，不是 Anthropic Claude）；运行 `poolctl.py detach --client claude` 可还原。",
        "hint": "请重启 Claude Code 使环境变量生效（子智能体/小模型调用也已同步指向该模型）。",
    }


def _claude_detach(info: dict[str, Any] | None, config_dir: Path | None = None) -> None:
    info = info or {}
    if info.get("settings_path"):
        path = Path(info["settings_path"])
    else:
        cfg_dir = Path(config_dir).expanduser() if config_dir else (Path.home() / ".claude")
        path = cfg_dir / "settings.json"
    if not path.is_file() or not info.get("written"):
        return
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except ValueError:
        return
    if not isinstance(settings, dict):
        return
    env = settings.get("env")
    if not isinstance(env, dict):
        return
    prev_map = info.get("prev") or {}
    written = info.get("written") or {}
    for k, w_val in written.items():
        if k in env and env[k] == w_val:
            prev = prev_map.get(k) or {"exists": False}
            if prev.get("exists"):
                env[k] = prev.get("value")
            else:
                env.pop(k, None)
    if not info.get("had_env", True) and not env:
        settings.pop("env", None)
    else:
        settings["env"] = env
    atomic_write_text(path, json.dumps(settings, ensure_ascii=False, indent=2) + "\n")


def attach(
    client: str,
    config_dir: str | Path | None = None,
    mode: str | None = None,
    buyer_key: str | None = None,
    pool_url: str | None = None,
    model_name: str | None = None,
    set_default: bool = False,
    use_env_home: bool = False,
    model: str | None = None,
    gateway_port: int | None = None,
) -> dict[str, Any]:
    if model:
        model_name = model
    key = get_buyer_key(buyer_key)
    if not key:
        raise PoolError("attach 借用必须提供 buyer_key（可在参数、TOKENLOOP_BUYER_KEY 或插件设置中配置）")
    settings = load_settings()
    mode = mode or settings.get("gateway_mode") or "pool-only"
    if mode not in VALID_GATEWAY_MODES:
        raise PoolError(f"无效的 gateway_mode: {mode}")
    cfg_dir = Path(config_dir).expanduser() if config_dir else None

    if client == "generic":
        # generic 不启动网关也不改文件；非 pool-only 时只返回池直连地址或提示需网关
        server = get_pool_url(pool_url)
        return {
            "ok": True,
            "client": "generic",
            "mode": mode,
            "base_url": pool_openai_base(server),
            "anthropic_base": pool_api_root(server),
            "recommended_models": discover_usable_models(server),
            "api_key_masked": mask(key),
            "message": "通用 OpenAI 兼容客户端接入参数（未修改任何本地文件；Key 已配置，不重复回显明文）",
            "hint": "base_url 作为 OpenAI Base URL，API Key 使用已配置的 buyer_key（Bearer 认证）。",
        }

    if mode == "pool-only":
        openai_base = pool_openai_base(get_pool_url(pool_url))
        anthropic_base = pool_api_root(get_pool_url(pool_url))
    else:
        port, _ = ensure_gateway(pool_url=pool_url, buyer_key=key, mode=mode, port=gateway_port)
        openai_base = f"http://127.0.0.1:{port}/v1"
        anthropic_base = f"http://127.0.0.1:{port}"

    resolved_pool_url = pool_url or settings.get("pool_url") or DEFAULT_POOL_URL
    if client == "kimi":
        return _kimi_attach(cfg_dir, openai_base, key, mode, set_default, use_env_home, model_name=model_name, pool_url=resolved_pool_url)
    if client == "codex":
        return _codex_attach(cfg_dir, openai_base, key, mode, model_name=model_name, pool_url=resolved_pool_url)
    if client == "claude":
        primary, _ = resolve_models(resolved_pool_url, model_name)
        return _claude_attach(cfg_dir, anthropic_base, key, primary, mode)
    raise PoolError(f"不支持的 attach 客户端: {client}")


def detach(
    client: str = "all",
    stop_gateway: bool = True,
    config_dir: str | Path | None = None,
) -> dict[str, Any]:
    if client not in ("kimi", "codex", "claude", "all"):
        raise PoolError(f"不支持的 detach 客户端: {client}")
    st = read_state()
    attached = st.get("attached") if isinstance(st.get("attached"), dict) else {}
    targets = ["kimi", "codex", "claude"] if client == "all" else [client]
    done: list[str] = []
    for name in targets:
        info = attached.get(name)
        if name == "kimi":
            if info or config_dir:
                _kimi_detach(info, Path(config_dir) if config_dir else None)
        elif name == "codex":
            if info or config_dir:
                _codex_detach(info, Path(config_dir) if config_dir else None)
        elif name == "claude":
            if info or config_dir:
                _claude_detach(info, Path(config_dir) if config_dir else None)
        attached.pop(name, None)
        done.append(name)
    st["attached"] = attached
    write_state(st)

    gw_stopped = False
    if stop_gateway:
        remaining_gw_users = [
            k for k, v in attached.items()
            if isinstance(v, dict) and v.get("mode") in ("official-first", "pool-first")
        ]
        if not remaining_gw_users:
            gw_stopped = bool(stop_local_gateway().get("stopped"))
    return {
        "ok": True,
        "clients": done,
        "gateway_stopped": gw_stopped,
        "message": f"已还原客户端配置: {', '.join(done)}" + ("；本地网关已停止" if gw_stopped else ""),
    }


# ---------------------------------------------------------------------------
# 状态查询
# ---------------------------------------------------------------------------


def get_status(
    pool_url: str | None = None,
    buyer_key: str | None = None,
    use_proxy: bool = False,
) -> dict[str, Any]:
    server = get_pool_url(pool_url)
    api_root = pool_api_root(server)
    key = get_buyer_key(buyer_key)
    st = read_state()

    result: dict[str, Any] = {
        "ok": True,
        "pool_url": server,
        "models": None,
        "models_error": None,
        "buyer_key_masked": mask(key) if key else "",
        "wallet": None,
        "wallet_error": None,
        "gateway": {"running": False, "port": st.get("gateway_port"), "mode": st.get("gateway_mode")},
        "push": {"running": False},
        "attached": [],
    }

    try:
        result["models"] = http_json("GET", f"{api_root}/api/public/models", timeout=8, use_proxy=use_proxy)
    except PoolError as exc:
        result["models_error"] = redact(str(exc), [key])

    if key:
        try:
            sess = http_json(
                "POST",
                f"{api_root}/api/user/session",
                body={"api_key": key},
                timeout=8,
                use_proxy=use_proxy,
                extra_secrets=[key],
            )
            if isinstance(sess, dict):
                result["wallet"] = {
                    "user_id": sess.get("user_id"),
                    "user_name": sess.get("user_name") or sess.get("name"),
                    "available_credits": sess.get("available_credits", sess.get("credits")),
                    "held_credits": sess.get("held_credits"),
                    "spent_credits": sess.get("spent_credits"),
                    "referral": sess.get("referral") if isinstance(sess.get("referral"), dict) else None,
                }
            else:
                result["wallet"] = {}
        except PoolError as exc:
            result["wallet_error"] = redact(str(exc), [key])

    gw_port = st.get("gateway_port")
    gw_pid = st.get("gateway_pid")
    gw_running = False
    if gw_port:
        if gw_pid:
            alive, cmdline = get_process_info(gw_pid)
            gw_running = bool(alive and _cmd_matches(cmdline, "local_pool_gateway.py"))
        health = _gateway_health(int(gw_port), timeout=1.5)
        if health:
            gw_running = True
            result["gateway"]["health"] = {
                k: health.get(k) for k in ("ok", "mode", "pool_configured", "stats") if k in health
            }
        if not gw_running:
            result["gateway"]["mode"] = None
    result["gateway"]["running"] = gw_running

    push_pid = st.get("push_pid")
    push_running = False
    if push_pid:
        alive, cmdline = get_process_info(push_pid)
        push_running = bool(alive and _cmd_matches(cmdline, "token_push_agent.py"))
    result["push"] = {"running": push_running, "pid": int(push_pid) if push_running else None}

    attached = st.get("attached") if isinstance(st.get("attached"), dict) else {}
    result["attached"] = [
        {"client": name, "mode": info.get("mode")}
        for name, info in attached.items()
        if isinstance(info, dict)
    ]
    return scrub_obj(result)


# ---------------------------------------------------------------------------
# 猫咖 provider 同步 & 礼包
# ---------------------------------------------------------------------------


def sync_clowder_provider(
    pool_url: str | None = None,
    buyer_key: str | None = None,
    clowder_api: str | None = None,
) -> dict[str, Any]:
    settings = load_settings()
    api = (clowder_api or settings.get("clowder_api") or DEFAULT_CLOWDER_API).rstrip("/")
    server = pool_api_root(get_pool_url(pool_url))
    openai_base = pool_openai_base(get_pool_url(pool_url))
    key = get_buyer_key(buyer_key)
    if not key:
        raise PoolError("同步猫咖 TokenLoop provider 需要 buyer_key，请先填写买家 Key")

    snap = http_json("GET", f"{api}/api/v1/accounts?snapshot=1", timeout=8, extra_secrets=[key])
    providers = snap.get("providers") if isinstance(snap, dict) else []
    if not isinstance(providers, list):
        providers = []

    st = read_state()
    saved_pid = st.get("clowder_provider_id")
    found: dict[str, Any] | None = None
    if saved_pid:
        for p in providers:
            if isinstance(p, dict) and str(p.get("id")) == str(saved_pid):
                found = p
                break
    if found is None:
        for p in providers:
            if isinstance(p, dict) and p.get("name") == "TokenLoop":
                found = p
                break

    base_api = f"{api}/api/v1/accounts/providers"
    if found is None:
        body = {
            "preset": "custom",
            "name": "TokenLoop",
            "protocol": "openai-completions",
            "baseUrl": openai_base,
            "models": ["kimi", "codex"],
            "targets": {"pi": True},
            "keyAlias": "默认 Key",
            "apiKey": key,
        }
        resp = http_json("POST", base_api, body=body, timeout=8, extra_secrets=[key])
        pid = None
        if isinstance(resp, dict):
            pid = resp.get("id")
            if not pid and isinstance(resp.get("provider"), dict):
                pid = resp["provider"].get("id")
        if not pid:
            raise PoolError("猫咖创建 provider 响应缺少 id")
        action = "created"
    else:
        pid = str(found.get("id"))
        qpid = urllib.parse.quote(pid, safe="")
        http_json(
            "PATCH",
            f"{base_api}/{qpid}",
            body={"baseUrl": openai_base, "models": ["kimi", "codex"], "targets": {"pi": True}},
            timeout=8,
            extra_secrets=[key],
        )
        keys = found.get("keys") if isinstance(found.get("keys"), list) else []
        active_keys = [k for k in keys if isinstance(k, dict) and k.get("active")]
        chosen = active_keys[0] if active_keys else (keys[0] if keys else None)
        if chosen and chosen.get("id"):
            qkid = urllib.parse.quote(str(chosen["id"]), safe="")
            http_json(
                "PATCH",
                f"{base_api}/{qpid}/keys/{qkid}",
                body={"apiKey": key, "active": True},
                timeout=8,
                extra_secrets=[key],
            )
        else:
            http_json(
                "POST",
                f"{base_api}/{qpid}/keys",
                body={"alias": "默认 Key", "apiKey": key, "active": True},
                timeout=8,
                extra_secrets=[key],
            )
        action = "updated"

    pid = str(pid)
    update_state(clowder_provider_id=pid)
    return {
        "ok": True,
        "provider_id": pid,
        "model_ids": [f"{pid}/kimi", f"{pid}/codex"],
        "action": action,
        "message": f"猫咖 TokenLoop provider 已{('创建' if action == 'created' else '更新')}（id={pid}）",
    }


def gift_pack(
    name: str,
    initial_credits: float | int = 100,
    idempotency_key: str | None = None,
    admin_token: str | None = None,
    pool_url: str | None = None,
) -> dict[str, Any]:
    token = get_admin_token(admin_token)
    if not token:
        raise PoolError("未配置 admin_token：请在插件设置中填写管理员 Token（admin_token）后再发放礼包")
    if not name or not str(name).strip():
        raise PoolError("礼包钱包名称 name 不能为空")
    server = get_pool_url(pool_url)
    root = pool_api_root(server)
    idem = idempotency_key or str(uuid.uuid4())
    resp = http_json(
        "POST",
        f"{root}/api/gift-packs",
        body={
            "name": str(name).strip(),
            "initial_credits": initial_credits,
            "idempotency_key": idem,
        },
        headers={"X-Admin-Token": token, "Authorization": f"Bearer {token}"},
        timeout=15,
        extra_secrets=[token],
    )
    if not isinstance(resp, dict) or not resp.get("api_key"):
        raise PoolError("发放礼包响应缺少 api_key")
    api_key = str(resp["api_key"])
    invite = f"{root}/#key={api_key}"
    return {
        "ok": True,
        "name": resp.get("user_name") or str(name).strip(),
        "user_id": resp.get("user_id"),
        "key_id": resp.get("key_id"),
        "initial_credits": resp.get("initial_credits", initial_credits),
        "invite_url": invite,
        "api_key": api_key,
        "message": f"礼包钱包 `{resp.get('user_name') or name}` 已创建（初始积分 {resp.get('initial_credits', initial_credits)}）",
    }


# ---------------------------------------------------------------------------
# 用户自助上架号池（通过买家 Key 鉴权，收益进对应钱包）
# ---------------------------------------------------------------------------


def _require_buyer_key(buyer_key: str | None) -> str:
    key = get_buyer_key(buyer_key)
    if not key:
        raise PoolError("上架号池需要借用/身份 Key（buyer_key，tl-sk-...）：用于标识收益归属的钱包，可在插件设置或参数中配置")
    return key


def _supply_http(method: str, path: str, body: Any = None, buyer_key: str | None = None, pool_url: str | None = None, timeout: float = 20.0) -> Any:
    key = _require_buyer_key(buyer_key)
    root = pool_api_root(get_pool_url(pool_url))
    return http_json(
        method, f"{root}{path}", body=body,
        headers={"Authorization": f"Bearer {key}"},
        timeout=timeout, extra_secrets=[key],
    )


def get_supply_overview(buyer_key: str | None = None, pool_url: str | None = None) -> dict[str, Any]:
    res = _supply_http("GET", "/api/user/supply-overview", buyer_key=buyer_key, pool_url=pool_url)
    return scrub_obj(res) if isinstance(res, dict) else {"raw": res}


def add_api_key_supply(
    channel: str,
    api_key: str,
    base_url: str | None = None,
    upstream_model: str | None = None,
    label: str | None = None,
    monthly_cap_yuan: float | int = 50.0,
    buyer_key: str | None = None,
    pool_url: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {"channel": channel, "api_key": api_key, "monthly_cap_yuan": monthly_cap_yuan}
    if base_url:
        body["base_url"] = base_url
    if upstream_model:
        body["upstream_model"] = upstream_model
    if label:
        body["label"] = label
    res = _supply_http("POST", "/api/user/supply-keys", body=body, buyer_key=buyer_key, pool_url=pool_url, timeout=25.0)
    return scrub_obj(res) if isinstance(res, dict) else {"raw": res}


def manage_supply_key(key_id: str, action: str = "disable", buyer_key: str | None = None, pool_url: str | None = None) -> dict[str, Any]:
    action = (action or "disable").strip().lower()
    if action == "delete":
        return _supply_http("DELETE", f"/api/user/supply-keys/{urllib.parse.quote(key_id, safe='')}", buyer_key=buyer_key, pool_url=pool_url)
    if action in ("disable", "enable"):
        return _supply_http("PATCH", f"/api/user/supply-keys/{urllib.parse.quote(key_id, safe='')}", body={"enabled": action == "enable"}, buyer_key=buyer_key, pool_url=pool_url)
    if action == "test":
        return _supply_http("POST", f"/api/user/supply-keys/{urllib.parse.quote(key_id, safe='')}/test", body={}, buyer_key=buyer_key, pool_url=pool_url, timeout=45.0)
    raise PoolError("action 仅支持 disable、enable、delete、test")


def create_self_pair_code(kind: str = "kimi", lend_max_percent: float | None = None, buyer_key: str | None = None, pool_url: str | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {"kind": kind}
    if lend_max_percent is not None:
        body["lend_max_percent"] = lend_max_percent
    return _supply_http("POST", "/api/user/pairing-codes", body=body, buyer_key=buyer_key, pool_url=pool_url)


# ---------------------------------------------------------------------------
# MCP stdio server（换行分隔 JSON-RPC，stdout 只输出协议帧）
# ---------------------------------------------------------------------------

MCP_TOOLS: list[dict[str, Any]] = [
    {
        "name": "pool_status",
        "description": "查询 TokenLoop 池公开模型状态、买家钱包可用积分、本地网关与后台出借推送运行状态（输出已脱敏）。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "pool_lend_join",
        "description": "把本机 Codex 或 Kimi 订阅号接入 TokenLoop 池出借赚积分；默认后台常驻推送。可传一次性配对码；留空 pairing_code 时会用已配置的买家 Key（buyer_key）自动签发归属该钱包的配对码，收益自动记入该钱包。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "pairing_code": {"type": "string", "description": "一次性配对码（tl-pair-...）；可选，留空自动用买家 Key 自助签发"},
                "kind": {"type": "string", "enum": ["codex", "kimi"], "default": "codex", "description": "出借的客户端类型"},
                "background": {"type": "boolean", "default": True, "description": "是否后台常驻推送（false 则单次推送后退出）"},
            },
            "required": [],
        },
    },
    {
        "name": "pool_lend_stop",
        "description": "停止由本插件启动的后台出借推送进程（会校验进程命令行，不会误杀其他进程）。",
        "inputSchema": {
            "type": "object",
            "properties": {},
            "required": [],
        },
    },
    {
        "name": "pool_attach",
        "description": "把本机 Kimi Code、Codex 或 Claude Code 接入 TokenLoop 共享池借用模型（pool-only 直连池，official-first/pool-first 通过本地网关）。client=generic 只返回接入参数不改文件。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "client": {"type": "string", "enum": ["kimi", "codex", "claude", "generic"], "default": "kimi"},
                "mode": {"type": "string", "enum": ["pool-only", "official-first", "pool-first"], "description": "网关模式，默认取插件设置 gateway_mode"},
                "buyer_key": {"type": "string", "description": "买家 API Key（可选；传入会同时保存到本机插件设置）"},
                "model": {"type": "string", "description": "池内模型名（可选；不填时自动查询 /api/public/models 挑选当前可用模型，默认优先 deepseek-v4.1-flash-1214）"},
                "set_default": {"type": "boolean", "default": False, "description": "Kimi attach 时是否设为默认 provider/model"},
            },
            "required": [],
        },
    },
    {
        "name": "pool_detach",
        "description": "还原本插件写入的 Kimi/Codex/Claude 配置（只还原本插件管理的块或键），可选在没有其他客户端使用网关时停止本地网关。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "client": {"type": "string", "enum": ["kimi", "codex", "claude", "all"], "default": "all"},
                "stop_gateway": {"type": "boolean", "default": True},
            },
            "required": [],
        },
    },
    {
        "name": "pool_gift",
        "description": "用管理员 Token（admin_token）在 TokenLoop 池发放礼包：创建独立钱包、赠送初始积分并生成 API Key，返回邀请链接与 Key（管理员主动发放专用）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "礼包钱包名称"},
                "initial_credits": {"type": "number", "default": 100, "description": "初始赠送积分数"},
                "idempotency_key": {"type": "string", "description": "可选幂等键（默认自动生成 UUID4）"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "pool_supply_overview",
        "description": "查看我的号池收益总览：当前钱包可用积分、累计靠出借赚回的积分、我已上架的号列表及每个号赚了多少积分、状态与接单次数。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "buyer_key": {"type": "string", "description": "买家/身份 Key（可选，默认读取插件设置 buyer_key）"},
            },
            "required": [],
        },
    },
    {
        "name": "pool_supply_add",
        "description": "把用户自己的 API Key / OpenAI 兼容接口上架到共享池赚积分：支持 GLM（glm_api，公开模型 glm）、Kimi（kimi_api，公开模型 kimi）、DeepSeek（deepseek_api，公开模型 deepseek）。上架后别人调用统一模型名自动派单，约 90% 消费积分自动记入该 Key 所属钱包。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "channel": {"type": "string", "enum": ["glm_api", "kimi_api", "deepseek_api"], "description": "glm_api=GLM 号；kimi_api=Kimi 号；deepseek_api=DeepSeek 号"},
                "api_key": {"type": "string", "description": "供给方自己的上游 API Key（密文加密存储在池端，不在返回中明文回显）"},
                "base_url": {"type": "string", "description": "上游接口 Base URL（可选，默认：GLM open.bigmodel.cn/api/paas/v4、Kimi api.moonshot.cn/v1、DeepSeek api.deepseek.com/v1）"},
                "upstream_model": {"type": "string", "description": "上游真实模型名（可选，默认 glm-4.6 / kimi-k3.1-pro / deepseek-chat）"},
                "label": {"type": "string", "description": "备注名称（可选）"},
                "monthly_cap_yuan": {"type": "number", "default": 50, "description": "月度成本保护上限（默认 50，0 表示不限）"},
                "buyer_key": {"type": "string", "description": "收益归属的钱包 Key（可选，默认读取已配置的 buyer_key）"},
            },
            "required": ["channel", "api_key"],
        },
    },
    {
        "name": "pool_supply_manage",
        "description": "管理我已上架的号池供给：停用（disable，默认）、恢复启用（enable）、连通测试（test）、永久删除（delete）。只能操作归属自己钱包的号。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "key_id": {"type": "string", "description": "供给 Key ID（从 pool_supply_overview 获取）"},
                "action": {"type": "string", "enum": ["disable", "enable", "test", "delete"], "default": "disable"},
                "buyer_key": {"type": "string"},
            },
            "required": ["key_id"],
        },
    },
    {
        "name": "pool_self_pair",
        "description": "自助生成归属自己钱包的订阅号出借配对码（Kimi 或 Codex OAuth），并返回可在已登录该订阅电脑运行的后台推送命令。也可直接用 pool_lend_join 不传配对码在当前电脑一键完成。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["kimi", "codex"], "default": "kimi"},
                "lend_max_percent": {"type": "number", "description": "号主保护线百分比（可选，默认 70，达到该用量比例后自动不外借）"},
                "buyer_key": {"type": "string"},
            },
            "required": [],
        },
    },
]


def _format_status_text(st: dict[str, Any]) -> str:
    lines = [f"TokenLoop 池地址: {st.get('pool_url')}"]
    models = st.get("models")
    if isinstance(models, dict) and isinstance(models.get("models"), list):
        mdesc = []
        for m in models["models"][:8]:
            if isinstance(m, dict):
                name = m.get("id") or m.get("name") or m.get("model") or "?"
                status = m.get("status") or m.get("available") or m.get("healthy") or ""
                mdesc.append(f"{name}({status})" if status != "" else str(name))
            else:
                mdesc.append(str(m))
        lines.append("公开模型状态: " + (", ".join(mdesc) if mdesc else "无"))
    elif models is not None:
        lines.append("公开模型状态: " + json.dumps(models, ensure_ascii=False)[:800])
    else:
        lines.append(f"公开模型状态获取失败: {st.get('models_error')}")
    usable = discover_usable_models(st.get("pool_url")) if models is not None else []
    if usable:
        lines.append("当前在线可用模型（按推荐度排序）: " + ", ".join(usable))
    wallet = st.get("wallet")
    if isinstance(wallet, dict) and wallet:
        lines.append(f"买家钱包: {wallet.get('user_name') or wallet.get('user_id')}，可用积分 {wallet.get('available_credits')}")
        ref = wallet.get("referral") if isinstance(wallet.get("referral"), dict) else None
        if ref and ref.get("share_url"):
            lines.append(f"专属邀请链接: {ref.get('share_url')}（好友领 {ref.get('bonus_credits')} 体验金，好友实际用满 {ref.get('trigger_spend_credits')} 积分后你得 {ref.get('inviter_reward_credits')} 积分；已邀请 {ref.get('invited_count')} 人，累计奖励 {ref.get('earned_credits')} 积分）")
    else:
        lines.append(f"买家钱包: {st.get('wallet_error') or '未配置 buyer_key（只查公开状态）'}")
    gw = st.get("gateway") or {}
    lines.append(f"本地网关: {'运行中' if gw.get('running') else '未运行'}" + (f"（端口 {gw.get('port')}，模式 {gw.get('mode') or '-'}）" if gw.get("running") else ""))
    push = st.get("push") or {}
    lines.append(f"后台出借推送: {'运行中 PID ' + str(push.get('pid')) if push.get('running') else '未运行'}")
    names = [x.get("client") for x in (st.get("attached") or []) if isinstance(x, dict)]
    lines.append("已 attach 客户端: " + (", ".join(names) if names else "无"))
    return "\n".join(lines)


def _mcp_call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    def text_result(text: str, is_error: bool = False) -> dict[str, Any]:
        return {"content": [{"type": "text", "text": text}], "isError": is_error}

    try:
        if name == "pool_status":
            return text_result(_format_status_text(get_status()))
        if name == "pool_lend_join":
            code = args.get("pairing_code")
            self_issued = False
            if not code:
                pc = create_self_pair_code(kind=args.get("kind") or "kimi", buyer_key=args.get("buyer_key"))
                code = pc.get("code")
                self_issued = True
            res = lend(
                pairing_code=str(code),
                kind=args.get("kind") or "codex",
                background=args.get("background", True),
            )
            if self_issued and isinstance(res, dict):
                res["self_issued_pairing"] = "已用你的买家 Key 自动签发归属你钱包的配对码，号主奖励积分归你钱包"
            return text_result(json.dumps(scrub_obj(res), ensure_ascii=False))
        if name == "pool_lend_stop":
            return text_result(stop_lend()["message"])
        if name == "pool_attach":
            client = args.get("client") or "kimi"
            settings = load_settings()
            mode = args.get("mode") or settings.get("gateway_mode") or "pool-only"
            key_arg = args.get("buyer_key")
            if key_arg:
                merged = dict(settings)
                merged["buyer_key"] = str(key_arg).strip()
                save_settings(merged)
            res = attach(
                client=client,
                mode=mode,
                buyer_key=key_arg,
                model_name=args.get("model") or None,
                set_default=bool(args.get("set_default", False)),
            )
            if client == "generic":
                txt = (
                    f"通用接入参数（未改文件）：\n"
                    f"base_url（OpenAI /v1）: {res['base_url']}\n"
                    f"Anthropic base: {res['anthropic_base']}\n"
                    f"Key: {res['api_key_masked']}（使用已配置的 buyer_key 作为 Bearer Token，不明文回显）"
                )
                return text_result(txt)
            return text_result(f"{res['message']}\n{res.get('hint', '')}\n接入模式: {mode}，base_url: {res.get('base_url')}，模型: {res.get('model')}，可选模型: {res.get('available_models')}")
        if name == "pool_supply_overview":
            ov = get_supply_overview(buyer_key=args.get("buyer_key"))
            lines = [
                f"钱包：{ov.get('user_name')}（{ov.get('user_id')}）",
                f"当前可用积分：{ov.get('wallet_available_credits')}",
                f"号池累计帮我赚回积分：{ov.get('total_earned_credits')}（累计接单 {ov.get('total_served_calls')} 次，当前在接单号数 {ov.get('active_supply_count')}）",
            ]
            ks = ov.get("keys") or []
            if ks:
                for k in ks[:20]:
                    lines.append(f"- {k.get('id')} [{k.get('channel')}] {k.get('upstream_model')} | {k.get('state_label')} | 已赚 {k.get('earned_credits')} 积分 / 接单 {k.get('served_calls')} 次")
            else:
                lines.append("尚未上架任何号。调用 pool_supply_add 上架 API Key，或用 pool_lend_join 免配对码上架订阅号即可开始赚积分。")
            return text_result("\n".join(lines))
        if name == "pool_supply_add":
            res = add_api_key_supply(
                channel=str(args.get("channel") or "").strip(),
                api_key=str(args.get("api_key") or "").strip(),
                base_url=args.get("base_url"),
                upstream_model=args.get("upstream_model"),
                label=args.get("label"),
                monthly_cap_yuan=args.get("monthly_cap_yuan", 50),
                buyer_key=args.get("buyer_key"),
            )
            return text_result(json.dumps(scrub_obj(res), ensure_ascii=False))
        if name == "pool_supply_manage":
            res = manage_supply_key(
                key_id=str(args.get("key_id") or "").strip(),
                action=str(args.get("action") or "disable"),
                buyer_key=args.get("buyer_key"),
            )
            return text_result(json.dumps(scrub_obj(res), ensure_ascii=False))
        if name == "pool_self_pair":
            res = create_self_pair_code(
                kind=str(args.get("kind") or "kimi"),
                lend_max_percent=args.get("lend_max_percent"),
                buyer_key=args.get("buyer_key"),
            )
            safe = {k: v for k, v in res.items() if k != "command_ps"}
            safe["command_ps"] = res.get("command_ps")
            return text_result(json.dumps(safe, ensure_ascii=False))
        if name == "pool_detach":
            res = detach(
                client=args.get("client") or "all",
                stop_gateway=args.get("stop_gateway", True),
            )
            return text_result(res["message"])
        if name == "pool_gift":
            gift_name = args.get("name")
            if not gift_name:
                return text_result("操作失败: 缺少必填参数 name", True)
            res = gift_pack(
                name=str(gift_name),
                initial_credits=args.get("initial_credits", 100),
                idempotency_key=args.get("idempotency_key"),
            )
            return text_result(
                f"{res['message']}\n"
                f"邀请链接（一键导入 Key）: {res['invite_url']}\n"
                f"API Key: {res['api_key']}\n"
                f"请妥善保存此 Key 并分享邀请链接，链接打开即可自动填入 Key。"
            )
        return text_result(f"操作失败: 未知工具 {name}", True)
    except Exception as exc:
        try:
            msg = redact(str(exc) or type(exc).__name__)
        except Exception:
            msg = type(exc).__name__
        return text_result(f"操作失败: {msg}", True)


def run_mcp_server() -> int:
    if hasattr(sys.stdin, "reconfigure"):
        sys.stdin.reconfigure(encoding="utf-8")
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")

    def send(obj: dict[str, Any]) -> None:
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
        sys.stdout.flush()

    def debug(msg: str) -> None:
        if os.environ.get("TOKENLOOP_MCP_DEBUG") == "1":
            try:
                sys.stderr.write(f"[tokenloop-mcp] {msg}\n")
                sys.stderr.flush()
            except Exception:
                pass

    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except Exception:
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}})
            continue
        if not isinstance(req, dict):
            send({"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}})
            continue
        try:
            has_id = "id" in req and req.get("id") is not None
            req_id = req.get("id")
            method = req.get("method")
            params = req.get("params") if isinstance(req.get("params"), dict) else {}

            if not has_id:
                # 通知一律不回应
                continue
            if method == "initialize":
                proto = params.get("protocolVersion") or "2024-11-05"
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "protocolVersion": proto,
                        "capabilities": {"tools": {}},
                        "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
                    },
                })
            elif method == "ping":
                send({"jsonrpc": "2.0", "id": req_id, "result": {}})
            elif method == "tools/list":
                send({"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}})
            elif method == "tools/call":
                result = _mcp_call_tool(str(params.get("name") or ""), params.get("arguments") or {})
                send({"jsonrpc": "2.0", "id": req_id, "result": result})
            else:
                send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}})
        except Exception as exc:
            debug(f"dispatch error: {type(exc).__name__}: {redact(exc)}")
            if "id" in locals() and req.get("id") is not None:
                send({
                    "jsonrpc": "2.0",
                    "id": req.get("id"),
                    "error": {"code": -32603, "message": redact(f"Internal error: {exc}")},
                })
    return 0


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def _print_result(data: Any, as_json: bool, human_text: str | None = None) -> None:
    if as_json:
        print(json.dumps(scrub_obj(data), ensure_ascii=False))
    elif human_text is not None:
        print(human_text)
    elif isinstance(data, dict) and data.get("message"):
        print(data["message"])
    else:
        print(json.dumps(scrub_obj(data), ensure_ascii=False, indent=2))


def _status_human(st: dict[str, Any]) -> str:
    return _format_status_text(st)


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="poolctl", description="TokenLoop 共享额度池插件本机核心")
    sub = p.add_subparsers(dest="command", required=True)

    sp = sub.add_parser("status", help="查看池模型、钱包与本地状态")
    sp.add_argument("--json", action="store_true")
    sp.add_argument("--use-proxy", action="store_true")

    lp = sub.add_parser("lend", help="出借本机额度（配对或后台推送）")
    lp.add_argument("--pairing-code", default=None)
    lp.add_argument("--kind", choices=["codex", "kimi"], default=None)
    lp.add_argument("--codex-home", default=None)
    lp.add_argument("--credentials-file", default=None)
    lp.add_argument("--once", action="store_true", help="前台单次推送后退出")
    lp.add_argument("--background", dest="background", action="store_true", default=None)
    lp.add_argument("--no-background", dest="background", action="store_false")
    lp.add_argument("--pool-url", default=None)
    lp.add_argument("--json", action="store_true")

    lsp = sub.add_parser("lend-stop", help="停止后台出借推送")
    lsp.add_argument("--json", action="store_true")

    ap = sub.add_parser("attach", help="接入借入客户端")
    ap.add_argument("--client", required=True, choices=["kimi", "codex", "claude", "generic"])
    ap.add_argument("--config-dir", default=None)
    ap.add_argument("--mode", choices=list(VALID_GATEWAY_MODES), default=None)
    ap.add_argument("--buyer-key", default=None)
    ap.add_argument("--pool-url", default=None)
    ap.add_argument("--model", default=None, help="池内模型名（不填自动选择当前在线可用模型）")
    ap.add_argument("--set-default", action="store_true")
    ap.add_argument("--use-env-home", action="store_true")
    ap.add_argument("--gateway-port", type=int, default=None)
    ap.add_argument("--json", action="store_true")

    dp = sub.add_parser("detach", help="还原借入客户端配置")
    dp.add_argument("--client", default="all", choices=["kimi", "codex", "claude", "all"])
    dp.add_argument("--config-dir", default=None)
    dp.add_argument("--stop-gateway", dest="stop_gateway", action="store_true", default=True)
    dp.add_argument("--no-stop-gateway", dest="stop_gateway", action="store_false")
    dp.add_argument("--json", action="store_true")

    sc = sub.add_parser("sync-clowder", help="同步猫咖 API provider")
    sc.add_argument("--pool-url", default=None)
    sc.add_argument("--buyer-key", default=None)
    sc.add_argument("--clowder-api", default=None)
    sc.add_argument("--json", action="store_true")

    gp = sub.add_parser("gift", help="发放礼包钱包")
    gp.add_argument("--name", required=True)
    gp.add_argument("--initial-credits", type=float, default=100)
    gp.add_argument("--idempotency-key", default=None)
    gp.add_argument("--pool-url", default=None)
    gp.add_argument("--json", action="store_true")

    sub.add_parser("mcp", help="运行 MCP stdio server")
    return p


def cli_main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    if args.command == "mcp":
        return run_mcp_server()
    as_json = bool(getattr(args, "json", False))
    try:
        if args.command == "status":
            st = get_status(use_proxy=args.use_proxy)
            _print_result(st, as_json, _status_human(st))
        elif args.command == "lend":
            res = lend(
                pairing_code=args.pairing_code,
                kind=args.kind,
                codex_home=args.codex_home,
                credentials_file=args.credentials_file,
                background=args.background,
                once=args.once,
                pool_url=args.pool_url,
            )
            _print_result(res, as_json, f"{res['message']}（key_id={res.get('key_id') or '-'}）")
        elif args.command == "lend-stop":
            res = stop_lend()
            _print_result(res, as_json)
        elif args.command == "attach":
            res = attach(
                client=args.client,
                config_dir=args.config_dir,
                mode=args.mode,
                buyer_key=args.buyer_key,
                pool_url=args.pool_url,
                model_name=args.model,
                set_default=args.set_default,
                use_env_home=args.use_env_home,
                gateway_port=args.gateway_port,
            )
            _print_result(res, as_json, f"{res['message']}\n{res.get('hint', '')}")
        elif args.command == "detach":
            res = detach(client=args.client, stop_gateway=args.stop_gateway, config_dir=args.config_dir)
            _print_result(res, as_json)
        elif args.command == "sync-clowder":
            res = sync_clowder_provider(args.pool_url, args.buyer_key, args.clowder_api)
            _print_result(res, as_json, f"{res['message']}；模型: {', '.join(res['model_ids'])}")
        elif args.command == "gift":
            res = gift_pack(
                name=args.name,
                initial_credits=args.initial_credits,
                idempotency_key=args.idempotency_key,
                pool_url=args.pool_url,
            )
            if as_json:
                print(json.dumps(res, ensure_ascii=False))
            else:
                print(f"{res['message']}\n邀请链接: {res['invite_url']}\nAPI Key: {res['api_key']}")
        return 0
    except Exception as exc:
        msg = redact(str(exc) or type(exc).__name__)
        if as_json:
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
        else:
            print(f"操作失败: {msg}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(cli_main())
