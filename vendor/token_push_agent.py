#!/usr/bin/env python3
"""Local-only TokenLoop token push agent (Python standard library only).

Reads Codex / Kimi CLI OAuth credentials locally, refreshes them on this machine
when near expiry, writes them back atomically, and pushes ONLY short-lived
access tokens to a remote TokenLoop server. Refresh tokens never leave the host.
"""

import argparse
import base64
import json
import os
import ssl
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

CODEX_CLIENT_ID = "app_EMoamEEZ73f0CkXaXp7hrann"
CODEX_DEFAULT_TOKEN_URL = "https://auth.openai.com/oauth/token"
KIMI_CLIENT_ID = "17e5f671-d194-4dfb-9706-5516cb48c098"
KIMI_DEFAULT_TOKEN_URL = "https://auth.kimi.com/api/oauth/token"

CODEX_REFRESH_MARGIN = 300
KIMI_REFRESH_MARGIN = 120
OAUTH_TIMEOUT = 15
PUSH_TIMEOUT = 15
SIX_DAYS = 6 * 86400


class TokenPushError(Exception):
    """Sanitized error safe to show in logs."""


def redact_secrets(text, secrets=()):
    out = str(text)
    for secret in secrets:
        if isinstance(secret, str) and len(secret) >= 4:
            out = out.replace(secret, "***REDACTED***")
    return out


def _safe_error_snippet(raw_body, secrets=(), limit=300):
    text = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, bytes) else str(raw_body)
    text = redact_secrets(text, secrets)
    text = " ".join(text.split())
    return text[:limit]


def _ssl_context(insecure):
    return ssl._create_unverified_context() if insecure else None


def _http_request(url, body_bytes, headers, timeout, insecure, secrets=()):
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=_ssl_context(insecure)) as resp:
            status = resp.getcode()
            raw = resp.read(65536)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(65536)
        finally:
            exc.close()
        status = exc.code
        snippet = _safe_error_snippet(raw, secrets)
        return status, raw, snippet
    except (urllib.error.URLError, OSError) as exc:
        reason = redact_secrets(getattr(exc, "reason", exc), secrets)
        raise TokenPushError(f"网络请求失败: {reason}"[:300]) from None

    if status != 200:
        snippet = _safe_error_snippet(raw, secrets)
        return status, raw, snippet
    return status, raw, ""


def decode_jwt_exp(token):
    """Return exp (seconds) from a JWT payload, or None if undecodable."""
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) < 2 or not parts[1]:
        return None
    segment = parts[1]
    segment += "=" * (-len(segment) % 4)
    try:
        payload = json.loads(base64.urlsafe_b64decode(segment.encode("ascii")).decode("utf-8"))
    except (ValueError, UnicodeDecodeError):
        return None
    exp = payload.get("exp") if isinstance(payload, dict) else None
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return exp
    return None


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        raise TokenPushError(f"凭证文件不存在: {path}") from None
    except (OSError, json.JSONDecodeError) as exc:
        raise TokenPushError(f"读取凭证文件失败 ({type(exc).__name__}): {path}") from None
    if not isinstance(data, dict):
        raise TokenPushError(f"凭证文件格式错误: {path}")
    return data


def _atomic_write_json(path, data):
    directory = os.path.dirname(os.path.abspath(path))
    fd, tmp_path = tempfile.mkstemp(dir=directory, prefix=".token-push-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, ensure_ascii=False, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp_path, 0o600)
        except OSError:
            pass
        os.replace(tmp_path, path)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    finally:
        if os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _iso_utc_now():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _is_invalid_grant(status, raw_body):
    if status not in (400, 401):
        return False
    try:
        obj = json.loads(raw_body.decode("utf-8", errors="replace"))
        if isinstance(obj, dict) and obj.get("error") == "invalid_grant":
            return True
    except ValueError:
        pass
    return b"invalid_grant" in raw_body


def _codex_expiry_seconds(data):
    tokens = data.get("tokens") or {}
    exp = decode_jwt_exp(tokens.get("access_token"))
    if exp is not None:
        return exp
    fallback = tokens.get("token_expires_at") or data.get("token_expires_at")
    if isinstance(fallback, (int, float)) and not isinstance(fallback, bool):
        return fallback / 1000.0 if fallback > 1e11 else float(fallback)
    last_refresh = data.get("last_refresh")
    if isinstance(last_refresh, str) and last_refresh:
        try:
            dt = datetime.fromisoformat(last_refresh.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp() + SIX_DAYS
        except ValueError:
            pass
    return None


def _codex_result(data):
    tokens = data.get("tokens") or {}
    at = tokens.get("access_token")
    if not isinstance(at, str) or not at:
        raise TokenPushError("Codex auth.json 中缺少 access_token")
    exp = _codex_expiry_seconds(data)
    info = {
        "access_token": at,
        "token_expires_at": int(exp * 1000) if exp is not None else 0,
        "kind": "codex",
        "_refresh_token": tokens.get("refresh_token"),
    }
    if tokens.get("account_id"):
        info["account_id"] = tokens["account_id"]
    return info


def default_codex_home():
    """Resolve Codex home from CODEX_HOME or ~/.codex."""
    env_home = os.environ.get("CODEX_HOME")
    if env_home and env_home.strip():
        return Path(env_home).expanduser()
    return Path.home() / ".codex"


def _codex_refresh_needed(data, now):
    exp = _codex_expiry_seconds(data)
    if exp is None:
        return False
    return exp - now < CODEX_REFRESH_MARGIN


def ensure_codex_token(codex_home=None, token_url=None, insecure=False, now=None):
    """Return push info dict for Codex, refreshing locally when needed."""
    auth_path = Path(codex_home or default_codex_home()).expanduser() / "auth.json"
    data = _read_json(auth_path)
    now = time.time() if now is None else now
    if not _codex_refresh_needed(data, now):
        return _codex_result(data)

    initial_rt = (data.get("tokens") or {}).get("refresh_token")
    url = token_url or os.environ.get("CODEX_OAUTH_TOKEN_URL") or CODEX_DEFAULT_TOKEN_URL
    retried_invalid_grant = False

    while True:
        # Re-read right before refreshing in case Codex CLI already refreshed it.
        disk_data = _read_json(auth_path)
        disk_tokens = disk_data.get("tokens") or {}
        rt = disk_tokens.get("refresh_token")
        disk_exp = decode_jwt_exp(disk_tokens.get("access_token"))
        if disk_tokens.get("access_token") and (
            rt != initial_rt or (disk_exp is not None and disk_exp - now >= CODEX_REFRESH_MARGIN)
        ):
            return _codex_result(disk_data)
        if not rt:
            raise TokenPushError("Codex 凭证缺少 refresh_token，请在本地 CLI 重新登录")

        body = json.dumps({
            "grant_type": "refresh_token",
            "refresh_token": rt,
            "client_id": CODEX_CLIENT_ID,
        }).encode("utf-8")
        secrets = [rt, disk_tokens.get("access_token"), initial_rt]
        status, raw, snippet = _http_request(
            url, body,
            {"Content-Type": "application/json", "Accept": "application/json"},
            OAUTH_TIMEOUT, insecure, secrets,
        )
        if status != 200:
            if _is_invalid_grant(status, raw):
                fresh = _read_json(auth_path)
                fresh_rt = (fresh.get("tokens") or {}).get("refresh_token")
                if fresh_rt and fresh_rt != rt and not retried_invalid_grant:
                    retried_invalid_grant = True
                    initial_rt = fresh_rt
                    continue
                raise TokenPushError("Codex 本机凭证刷新失败 (invalid_grant)，请在本地 CLI 重新登录")
            raise TokenPushError(f"Codex OAuth 刷新失败 HTTP {status}: {snippet}")

        try:
            resp = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise TokenPushError("Codex OAuth 刷新响应不是有效 JSON") from None
        new_at = resp.get("access_token") if isinstance(resp, dict) else None
        if not new_at:
            raise TokenPushError("Codex OAuth 刷新响应缺少 access_token")

        # Final pre-write check: never overwrite credentials rotated by another process.
        latest = _read_json(auth_path)
        latest_tokens = latest.get("tokens") or {}
        if latest_tokens.get("refresh_token") != rt:
            if latest_tokens.get("access_token"):
                return _codex_result(latest)
            raise TokenPushError("Codex 凭证在刷新期间被外部修改且缺少 access_token")

        latest_tokens["access_token"] = new_at
        if resp.get("refresh_token"):
            latest_tokens["refresh_token"] = resp["refresh_token"]
        if resp.get("id_token"):
            latest_tokens["id_token"] = resp["id_token"]
        latest["tokens"] = latest_tokens
        latest["last_refresh"] = _iso_utc_now()
        _atomic_write_json(str(auth_path), latest)
        return _codex_result(latest)


def default_kimi_credentials_file():
    candidates = []
    for env_name in ("KIMI_CODE_HOME", "KIMI_SHARE_DIR"):
        env_dir = os.environ.get(env_name)
        if env_dir and env_dir.strip():
            base = Path(env_dir).expanduser()
            candidates.extend([
                base / "credentials" / "kimi-code.json",
                base / "credentials.json",
            ])
    home = Path.home()
    candidates.extend([
        home / ".kimi-code" / "credentials" / "kimi-code.json",
        home / ".kimi-code" / "credentials.json",
        home / ".kimi" / "credentials" / "kimi-code.json",
        home / ".kimi" / "credentials.json",
    ])
    for candidate in candidates:
        if candidate.is_file():
            return str(candidate)
    fallback = home / ".kimi-code" / "credentials" / "kimi-code.json"
    return str(fallback)


def _kimi_expires_seconds(data):
    exp = data.get("expires_at")
    if isinstance(exp, (int, float)) and not isinstance(exp, bool):
        return exp / 1000.0 if exp > 1e11 else float(exp)
    return 0.0


def _kimi_result(data):
    at = data.get("access_token")
    if not isinstance(at, str) or not at:
        raise TokenPushError("Kimi 凭证中缺少 access_token")
    return {
        "access_token": at,
        "token_expires_at": int(_kimi_expires_seconds(data) * 1000),
        "kind": "kimi",
        "_refresh_token": data.get("refresh_token"),
    }


def ensure_kimi_token(credentials_file, token_url=None, insecure=False, now=None):
    """Return push info dict for Kimi Code, refreshing locally when needed."""
    cred_path = Path(credentials_file or default_kimi_credentials_file()).expanduser()
    data = _read_json(cred_path)
    now = time.time() if now is None else now
    rt = data.get("refresh_token")
    if _kimi_expires_seconds(data) - now >= KIMI_REFRESH_MARGIN or not rt:
        return _kimi_result(data)

    url = token_url or os.environ.get("KIMI_OAUTH_TOKEN_URL") or KIMI_DEFAULT_TOKEN_URL
    retried_invalid_grant = False

    while True:
        disk_data = _read_json(cred_path)
        rt_used = disk_data.get("refresh_token") or rt
        at_used = disk_data.get("access_token")
        disk_exp = _kimi_expires_seconds(disk_data)
        if disk_exp - now >= KIMI_REFRESH_MARGIN and disk_data.get("access_token"):
            return _kimi_result(disk_data)

        body = urllib.parse.urlencode({
            "client_id": KIMI_CLIENT_ID,
            "grant_type": "refresh_token",
            "refresh_token": rt_used,
        }).encode("utf-8")
        secrets = [rt_used, at_used, rt]
        status, raw, snippet = _http_request(
            url, body,
            {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"},
            OAUTH_TIMEOUT, insecure, secrets,
        )
        if status != 200:
            if _is_invalid_grant(status, raw):
                fresh = _read_json(cred_path)
                fresh_rt = fresh.get("refresh_token")
                if fresh_rt and fresh_rt != rt_used and not retried_invalid_grant:
                    retried_invalid_grant = True
                    continue
                raise TokenPushError("Kimi 本机凭证刷新失败 (invalid_grant)，请在本地 CLI 重新登录")
            raise TokenPushError(f"Kimi OAuth 刷新失败 HTTP {status}: {snippet}")

        try:
            resp = json.loads(raw.decode("utf-8"))
        except ValueError:
            raise TokenPushError("Kimi OAuth 刷新响应不是有效 JSON") from None
        new_at = resp.get("access_token") if isinstance(resp, dict) else None
        if not new_at:
            raise TokenPushError("Kimi OAuth 刷新响应缺少 access_token")

        latest = _read_json(cred_path)
        if latest.get("refresh_token") != rt_used:
            if latest.get("access_token"):
                return _kimi_result(latest)
            raise TokenPushError("Kimi 凭证在刷新期间被外部修改且缺少 access_token")

        now_sec = int(time.time())
        if resp.get("expires_at") is not None:
            raw_exp = resp["expires_at"]
            exp_sec = int(raw_exp / 1000) if raw_exp > 1e11 else int(raw_exp)
        else:
            expires_in = int(resp.get("expires_in") or 3600)
            exp_sec = now_sec + expires_in
        expires_in_out = int(resp["expires_in"]) if resp.get("expires_in") is not None else int(latest.get("expires_in") or 3600)

        latest["access_token"] = new_at
        if resp.get("refresh_token"):
            latest["refresh_token"] = resp["refresh_token"]
        latest["expires_at"] = exp_sec
        latest["expires_in"] = expires_in_out
        for opt in ("scope", "token_type"):
            if resp.get(opt):
                latest[opt] = resp[opt]
        _atomic_write_json(str(cred_path), latest)
        return _kimi_result(latest)


def push_access_token(server, push_token, kind, access_token, account_id=None,
                      token_expires_at=None, insecure=False, extra_secrets=()):
    url = server.rstrip("/") + "/api/agent/push"
    payload = {"kind": kind, "access_token": access_token}
    if account_id:
        payload["account_id"] = account_id
    if token_expires_at is not None:
        payload["token_expires_at"] = int(token_expires_at)
    body = json.dumps(payload).encode("utf-8")
    status, raw, snippet = _http_request(
        url, body,
        {"Content-Type": "application/json", "X-Push-Token": push_token},
        PUSH_TIMEOUT, insecure, secrets=[access_token, push_token, *extra_secrets],
    )
    if status != 200:
        raise TokenPushError(f"推送失败 HTTP {status}: {snippet}")
    if not raw:
        return {}
    try:
        return json.loads(raw.decode("utf-8"))
    except ValueError:
        return {}


def pair_access_token(server, code, kind, access_token, account_id=None,
                      token_expires_at=None, insecure=False, extra_secrets=()):
    """Exchange a one-time pairing code for a push_token (never sends refresh_token)."""
    url = server.rstrip("/") + "/api/agent/pair"
    payload = {
        "code": code,
        "kind": kind,
        "access_token": access_token,
        "token_expires_at": int(token_expires_at or 0),
    }
    if account_id:
        payload["account_id"] = account_id
    body = json.dumps(payload).encode("utf-8")
    secrets = [code, access_token, *extra_secrets]
    req = urllib.request.Request(
        url, data=body,
        headers={"Content-Type": "application/json", "Accept": "application/json"},
        method="POST",
    )
    retry_after = None
    try:
        with urllib.request.urlopen(req, timeout=PUSH_TIMEOUT, context=_ssl_context(insecure)) as resp:
            status = resp.getcode()
            raw = resp.read(65536)
    except urllib.error.HTTPError as exc:
        try:
            raw = exc.read(65536)
            retry_after = exc.headers.get("Retry-After") if exc.headers else None
        finally:
            exc.close()
        status = exc.code
    except (urllib.error.URLError, OSError) as exc:
        reason = redact_secrets(getattr(exc, "reason", exc), secrets)
        raise TokenPushError(f"配对网络请求失败: {reason}"[:300]) from None

    detail = ""
    try:
        data = json.loads(raw.decode("utf-8", errors="replace"))
    except ValueError:
        data = None
    if isinstance(data, dict):
        if isinstance(data.get("detail"), str):
            detail = data["detail"]
        elif isinstance(data.get("error"), dict) and isinstance(data["error"].get("message"), str):
            detail = data["error"]["message"]
        elif isinstance(data.get("message"), str):
            detail = data["message"]

    if status != 200 or not isinstance(data, dict) or not data.get("push_token"):
        snippet = redact_secrets(detail or _safe_error_snippet(raw, secrets), secrets)
        if retry_after and status == 429:
            snippet = f"{snippet} (Retry-After: {retry_after})"
        raise TokenPushError(f"配对失败 HTTP {status}: {snippet}"[:400])

    push_token = data["push_token"]
    if not isinstance(push_token, str) or not push_token:
        raise TokenPushError("配对响应缺少有效 push_token")
    return data


def _local_token_info(target, insecure=False, token_url=None):
    kind = target.get("kind")
    if kind == "codex":
        return ensure_codex_token(
            target.get("codex_home") or default_codex_home(),
            token_url=token_url or target.get("token_url"),
            insecure=insecure,
        )
    if kind == "kimi":
        return ensure_kimi_token(
            target.get("credentials_file"),
            token_url=token_url or target.get("token_url"),
            insecure=insecure,
        )
    raise TokenPushError(f"不支持的 kind: {kind!r}")


def pair_target(target, server, insecure=False):
    """Pair one target in-place, storing its push_token on the target dict."""
    info = _local_token_info(target, insecure=insecure)
    result = pair_access_token(
        server=server,
        code=target.get("pairing_code"),
        kind=target.get("kind"),
        access_token=info["access_token"],
        account_id=info.get("account_id"),
        token_expires_at=info.get("token_expires_at"),
        insecure=insecure,
        extra_secrets=[info.get("_refresh_token")],
    )
    target["push_token"] = result["push_token"]
    masked = target["push_token"][:12] + "***"
    print(f"[{target.get('kind', '?')}] 配对成功 push_token={masked}", flush=True)
    return result


def sync_target(target, server, insecure=False, token_url=None):
    """Refresh (if needed) one target locally and push its access token."""
    push_token = target.get("push_token")
    if not push_token:
        raise TokenPushError("缺少 push_token")
    kind = target.get("kind")
    if kind not in ("codex", "kimi"):
        raise TokenPushError(f"不支持的 kind: {kind!r}")
    info = _local_token_info(target, insecure=insecure, token_url=token_url)

    return push_access_token(
        server=server,
        push_token=push_token,
        kind=kind,
        access_token=info["access_token"],
        account_id=info.get("account_id"),
        token_expires_at=info.get("token_expires_at"),
        insecure=insecure,
        extra_secrets=[info.get("_refresh_token")],
    )


def _clamp_interval(value):
    try:
        return max(10.0, float(value))
    except (TypeError, ValueError):
        return 60.0


def save_push_config(path, server, interval, targets):
    saved_targets = []
    for target in targets:
        item = {"kind": target.get("kind"), "push_token": target.get("push_token")}
        if target.get("kind") == "kimi":
            item["credentials_file"] = target.get("credentials_file") or default_kimi_credentials_file()
        else:
            item["codex_home"] = str(target.get("codex_home") or default_codex_home())
        saved_targets.append(item)
    cfg = {
        "server": server,
        "interval_seconds": interval,
        "targets": saved_targets,
    }
    path = Path(path).expanduser()
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_json(str(path), cfg)
    print(
        f"[agent] 已保存本机推送配置到 {path}，重启可运行: python token_push_agent.py --config {path}",
        flush=True,
    )


def run_targets_round(targets, server, insecure=False, verbose=True, skip_targets=None):
    errors = 0
    skip_ids = {id(t) for t in (skip_targets or ())}
    for target in targets:
        if id(target) in skip_ids:
            continue
        kind = target.get("kind", "?")
        try:
            sync_target(target, server, insecure=insecure)
            if verbose:
                print(f"[{kind}] token push ok", flush=True)
        except Exception as exc:
            errors += 1
            # Inner errors are already redacted; avoid tracebacks containing locals.
            msg = str(exc) if isinstance(exc, TokenPushError) else f"{type(exc).__name__}: {exc}"
            secrets = [target.get("push_token"), target.get("pairing_code")]
            print(f"[{kind}] {redact_secrets(msg, secrets)}", file=sys.stderr, flush=True)
    return errors


def main(argv=None):
    parser = argparse.ArgumentParser(
        description="Push local Codex/Kimi OAuth access tokens to TokenLoop (refresh_token stays local)."
    )
    parser.add_argument("--config", help="JSON config file path (multi-target mode)")
    parser.add_argument("--server", help="TokenLoop server base URL")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--push-token", help="Per-account push token")
    group.add_argument("--pairing-code", help="One-time pairing code (tl-pair-...)")
    parser.add_argument("--kind", choices=["codex", "kimi"], help="CLI kind for single-account mode")
    parser.add_argument("--codex-home", default=None, help="Codex home directory (default CODEX_HOME or ~/.codex)")
    parser.add_argument("--credentials-file", default=None, help="Kimi credentials JSON path")
    parser.add_argument("--interval", type=float, default=None, help="Loop interval in seconds (min 10, default 60)")
    parser.add_argument("--once", action="store_true", help="Push once and exit (pair-only once exits after pairing)")
    parser.add_argument("--save-config", default=None, help="Atomically save resolved push config JSON")
    parser.add_argument("--insecure", action="store_true", help="Skip TLS certificate verification")
    args = parser.parse_args(argv)

    if args.config:
        try:
            cfg = _read_json(Path(args.config).expanduser())
        except TokenPushError as exc:
            print(str(exc), file=sys.stderr)
            return 1
        server = args.server or cfg.get("server")
        raw_targets = cfg.get("targets") or []
        targets = [dict(t) for t in raw_targets if isinstance(t, dict)] if isinstance(raw_targets, list) else []
        interval = _clamp_interval(args.interval if args.interval is not None else cfg.get("interval_seconds", 60))
        if not server or not isinstance(raw_targets, list) or not targets or len(targets) != len(raw_targets):
            print("配置文件缺少有效的 server 或 targets", file=sys.stderr)
            return 1
    else:
        missing = [name for name, val in (("--server", args.server), ("--kind", args.kind)) if not val]
        if missing or not (args.push_token or args.pairing_code):
            parser.error("非 config 模式必须提供: --server, --kind 以及 --push-token 或 --pairing-code")
        server = args.server
        target = {"kind": args.kind, "codex_home": str(args.codex_home or default_codex_home())}
        if args.push_token:
            target["push_token"] = args.push_token
        else:
            target["pairing_code"] = args.pairing_code
        if args.credentials_file:
            target["credentials_file"] = args.credentials_file
        elif args.kind == "kimi":
            target["credentials_file"] = default_kimi_credentials_file()
        targets = [target]
        interval = _clamp_interval(args.interval if args.interval is not None else 60)

    newly_paired = []
    pair_errors = 0
    for target in targets:
        if target.get("pairing_code") and not target.get("push_token"):
            try:
                pair_target(target, server, insecure=args.insecure)
                newly_paired.append(target)
            except Exception as exc:
                pair_errors += 1
                msg = str(exc) if isinstance(exc, TokenPushError) else type(exc).__name__
                msg = redact_secrets(msg, [target.get("pairing_code")])
                print(f"[{target.get('kind', '?')}] {msg}", file=sys.stderr, flush=True)

    if pair_errors and (args.once or pair_errors == len(targets)):
        return 1

    if args.save_config:
        try:
            save_push_config(args.save_config, server, interval, targets)
        except OSError as exc:
            print(f"保存配置失败: {type(exc).__name__}", file=sys.stderr)
            return 1

    if args.once:
        if args.pairing_code and len(targets) == 1 and newly_paired:
            return 0
        errors = run_targets_round(targets, server, insecure=args.insecure, skip_targets=newly_paired)
        return 1 if (errors or pair_errors) else 0

    while True:
        try:
            run_targets_round(targets, server, insecure=args.insecure)
        except KeyboardInterrupt:
            return 0
        try:
            time.sleep(interval)
        except KeyboardInterrupt:
            return 0


if __name__ == "__main__":
    sys.exit(main())
