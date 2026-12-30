#!/usr/bin/env python3
"""Local hybrid Codex/Kimi routing gateway (Python standard library only).

Routes local CLI requests between official subscriptions (using local OAuth
credentials refreshed only on this machine) and a TokenLoop shared buyer pool.
Refresh tokens are never sent to inference upstreams or to TokenLoop.
"""

import argparse
import dataclasses
import hmac
import json
import os
import re
import socket
import ssl
import sys
import threading
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from token_push_agent import (  # noqa: E402
    TokenPushError,
    default_codex_home,
    default_kimi_credentials_file,
    ensure_codex_token,
    ensure_kimi_token,
    redact_secrets,
)

DEFAULT_CODEX_UPSTREAM = "https://chatgpt.com/backend-api/codex"
DEFAULT_KIMI_UPSTREAM = "https://api.kimi.com/coding/v1"
FALLBACK_STATUSES = frozenset({401, 403, 408, 409, 429, 500, 502, 503, 504})
MAX_ERROR_BODY = 16384
TOKEN_PATTERN = re.compile(r"tl-(?:sk|push|pair)-[A-Za-z0-9_-]+")
JSON_SECRET_PATTERN = re.compile(
    r'("(?:access_token|refresh_token|buyer_key|push_token)"\s*:\s*")[^"]*(")'
)


def _env_or(name, default):
    value = os.environ.get(name)
    return value if value else default


@dataclass
class GatewayConfig:
    host: str = "127.0.0.1"
    port: int = 18765
    server: str = ""
    buyer_key: str = field(default_factory=lambda: os.environ.get("TOKENLOOP_BUYER_KEY", ""))
    mode: str = "official-first"
    codex_home: str = field(default_factory=lambda: str(default_codex_home()))
    kimi_credentials: str = None
    codex_model: str = "gpt-6.3-astra"
    kimi_model: str = "kimi-for-coding"
    codex_upstream_base: str = field(
        default_factory=lambda: _env_or("GATEWAY_CODEX_UPSTREAM_BASE", DEFAULT_CODEX_UPSTREAM)
    )
    kimi_upstream_base: str = field(
        default_factory=lambda: _env_or("GATEWAY_KIMI_UPSTREAM_BASE", DEFAULT_KIMI_UPSTREAM)
    )
    local_token: str = ""
    insecure: bool = False
    use_env_proxy: bool = False
    codex_token_url: str = None
    kimi_token_url: str = None
    connect_timeout: float = 15.0
    read_timeout: float = 300.0

    def __post_init__(self):
        if not self.codex_home:
            self.codex_home = str(default_codex_home())
        if not self.buyer_key:
            self.buyer_key = os.environ.get("TOKENLOOP_BUYER_KEY", "")
        if not self.codex_upstream_base:
            self.codex_upstream_base = _env_or("GATEWAY_CODEX_UPSTREAM_BASE", DEFAULT_CODEX_UPSTREAM)
        if not self.kimi_upstream_base:
            self.kimi_upstream_base = _env_or("GATEWAY_KIMI_UPSTREAM_BASE", DEFAULT_KIMI_UPSTREAM)
        if self.mode not in ("official-first", "pool-first"):
            raise ValueError(f"unsupported gateway mode: {self.mode!r}")


class GatewayHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def _make_opener(config):
    proxy_handler = urllib.request.ProxyHandler() if config.use_env_proxy else urllib.request.ProxyHandler({})
    context = ssl._create_unverified_context() if config.insecure else ssl.create_default_context()
    return urllib.request.build_opener(proxy_handler, urllib.request.HTTPSHandler(context=context))


def create_gateway_server(host="127.0.0.1", port=0, config=None):
    """Create a configured ThreadingHTTPServer (caller runs serve_forever)."""
    if config is None:
        cfg = GatewayConfig(host=host, port=port)
    elif isinstance(config, GatewayConfig):
        cfg = dataclasses.replace(config, host=host, port=port)
    elif isinstance(config, dict):
        values = dict(config)
        if "kimi_credentials_file" in values and "kimi_credentials" not in values:
            values["kimi_credentials"] = values.pop("kimi_credentials_file")
        allowed = {f.name for f in dataclasses.fields(GatewayConfig)}
        values = {k: v for k, v in values.items() if k in allowed}
        values["host"] = host
        values["port"] = port
        cfg = GatewayConfig(**values)
    else:
        raise TypeError("config must be GatewayConfig, dict, or None")

    server = GatewayHTTPServer((cfg.host, int(cfg.port)), GatewayHandler)
    server.config = cfg
    server.state = {
        "official_ok": 0,
        "pool_ok": 0,
        "fallbacks": 0,
        "errors": 0,
        "last_route": "",
        "last_fallback_reason": "",
    }
    server.stats = server.state
    server.lock = threading.Lock()
    server.opener = _make_opener(cfg)
    return server


def _is_codex_model(model):
    if not isinstance(model, str) or not model:
        return True
    lowered = model.lower()
    return lowered == "codex" or lowered.startswith("gpt-") or lowered.startswith("codex-")


def _redact_text(text, secrets=()):
    cleaned = redact_secrets(str(text), [s for s in secrets if s])
    cleaned = TOKEN_PATTERN.sub("***", cleaned)
    cleaned = JSON_SECRET_PATTERN.sub(r"\1***\2", cleaned)
    return cleaned


def _redact_bytes(raw, secrets=()):
    text = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else str(raw)
    return _redact_text(text, secrets).encode("utf-8")


def _set_stream_timeout(resp, timeout):
    for candidate in (
        lambda: resp.fp.raw._sock,
        lambda: resp.fp._sock,
        lambda: resp.fp.raw._fp.raw._sock,
    ):
        try:
            candidate().settimeout(timeout)
            return
        except (AttributeError, OSError):
            continue


class GatewayHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "TokenLoopLocalGateway/1.0"

    def log_message(self, fmt, *args):
        # Keep default access logs quiet; routing state is exposed via status JSON.
        pass

    def _send_bytes(self, status, body, content_type="application/json", extra_headers=None):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", content_type or "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        for key, value in (extra_headers or []):
            if value:
                self.send_header(key, value)
        self.end_headers()
        if body:
            try:
                self.wfile.write(body)
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError, OSError):
                pass

    def _send_json(self, status, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self._send_bytes(status, body, "application/json")

    def _send_openai_error(self, status, message, err_type="invalid_request_error", code=None):
        self._send_json(status, {
            "error": {"message": _redact_text(message), "type": err_type, "code": code}
        })

    def _stats_update(self, increments=(), fields=None):
        with self.server.lock:
            for key in increments:
                self.server.state[key] = self.server.state.get(key, 0) + 1
            for key, value in (fields or {}).items():
                self.server.state[key] = value

    def _authorized(self):
        expected = self.server.config.local_token
        if not expected:
            return True
        provided = self.headers.get("Authorization", "")
        return hmac.compare_digest(provided, f"Bearer {expected}")

    def do_GET(self):
        path = urllib.parse.urlsplit(self.path).path.rstrip("/") or "/"
        if path in ("/health", "/__gateway/status"):
            cfg = self.server.config
            codex_auth = Path(cfg.codex_home or default_codex_home()).expanduser() / "auth.json"
            kimi_cred = Path(cfg.kimi_credentials or default_kimi_credentials_file()).expanduser()
            with self.server.lock:
                stats = dict(self.server.state)
            self._send_json(200, {
                "ok": True,
                "mode": cfg.mode,
                "pool_configured": bool(cfg.server and cfg.buyer_key),
                "official_codex_available": codex_auth.is_file(),
                "official_kimi_available": kimi_cred.is_file(),
                "stats": stats,
            })
            return
        if path in ("/v1/models", "/models"):
            now = 1700000000
            self._send_json(200, {
                "object": "list",
                "data": [
                    {"id": "codex", "object": "model", "created": now, "owned_by": "gateway"},
                    {"id": "kimi", "object": "model", "created": now, "owned_by": "gateway"},
                ],
            })
            return
        self._send_openai_error(404, "not found", "invalid_request_error", "not_found")

    def do_POST(self):
        path = urllib.parse.urlsplit(self.path).path.rstrip("/")
        is_responses = path in ("/v1/responses", "/responses")
        is_chat = path in ("/v1/chat/completions", "/chat/completions")
        is_messages = path in ("/v1/messages", "/messages")
        if is_messages:
            self._handle_anthropic_messages()
            return
        if not (is_responses or is_chat):
            self._send_openai_error(404, "not found", "invalid_request_error", "not_found")
            return

        self.close_connection = True
        if not self._authorized():
            self._send_openai_error(401, "invalid local gateway token", "invalid_request_error", "invalid_api_key")
            return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > 32 * 1024 * 1024:
            self._send_openai_error(400, "invalid Content-Length")
            return
        raw_body = self.rfile.read(length)
        try:
            body = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            self._send_openai_error(400, "request body must be valid JSON")
            return
        if not isinstance(body, dict):
            self._send_openai_error(400, "request JSON body must be an object")
            return

        raw_model = body.get("model")
        chat_codex = is_chat and _is_codex_model(raw_model) and bool(raw_model)
        # Treat explicit "codex" and gpt-*/codex-* chat models as Codex (no Kimi official fallback).
        if is_chat and isinstance(raw_model, str) and (
            raw_model.lower() == "codex" or raw_model.lower().startswith(("gpt-", "codex-"))
        ):
            chat_codex = True

        cfg = self.server.config
        pool_configured = bool(cfg.server and cfg.buyer_key)
        candidates = []
        if cfg.mode == "official-first":
            if not (is_chat and chat_codex):
                candidates.append("official")
            if pool_configured:
                candidates.append("pool")
        else:
            if pool_configured:
                candidates.append("pool")
            if not (is_chat and chat_codex):
                candidates.append("official")

        route_kind = "codex" if (is_responses or chat_codex) else "kimi"
        if not candidates:
            self._stats_update(increments=("errors",), fields={"last_fallback_reason": "pool not configured"})
            self._send_json(503, {
                "error": {
                    "message": "官方额度与共享池暂不可用（该模型仅支持共享池路由，而共享池未配置）",
                    "type": "server_error",
                    "code": "gateway_exhausted",
                }
            })
            return

        secrets = [cfg.buyer_key, cfg.local_token]
        last_reason = "no route attempted"

        for index, route in enumerate(candidates):
            route_name = f"{route}:{route_kind}"
            has_next = index + 1 < len(candidates)
            secrets_snapshot = list(secrets)
            try:
                if route == "official":
                    req, label_kind = self._build_official_request(body, is_responses)
                    secrets.extend(getattr(self, "_request_extra_secrets", []))
                else:
                    req, label_kind = self._build_pool_request(body, is_responses)
            except Exception as exc:
                if isinstance(exc, TokenPushError):
                    detail = str(exc)
                else:
                    detail = type(exc).__name__
                last_reason = _redact_text(f"{route_name} unavailable: {detail}", secrets_snapshot)[:200]
                if has_next:
                    self._stats_update(
                        increments=("fallbacks",),
                        fields={"last_fallback_reason": last_reason},
                    )
                    continue
                self._stats_update(increments=("errors",), fields={"last_fallback_reason": last_reason})
                continue

            secrets_snapshot = list(secrets)
            try:
                resp = self.server.opener.open(req, timeout=cfg.connect_timeout)
            except urllib.error.HTTPError as exc:
                try:
                    raw = exc.read(MAX_ERROR_BODY)
                    status = exc.code
                    ctype = exc.headers.get("Content-Type") if exc.headers else "application/json"
                    retry_after = exc.headers.get("Retry-After") if exc.headers else None
                finally:
                    exc.close()
                reason = f"{route_name} HTTP {status}"
                last_reason = reason
                if status in FALLBACK_STATUSES and has_next:
                    self._stats_update(increments=("fallbacks",), fields={"last_fallback_reason": reason})
                    continue
                self._stats_update(increments=("errors",), fields={"last_fallback_reason": reason})
                self._send_bytes(
                    status,
                    _redact_bytes(raw, secrets_snapshot),
                    ctype or "application/json",
                    extra_headers=[("Retry-After", retry_after)],
                )
                return
            except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError) as exc:
                err_detail = getattr(exc, "reason", None) or exc
                last_reason = _redact_text(f"{route_name} network error: {err_detail}", secrets_snapshot)[:200]
                if has_next:
                    self._stats_update(increments=("fallbacks",), fields={"last_fallback_reason": last_reason})
                    continue
                self._stats_update(increments=("errors",), fields={"last_fallback_reason": last_reason})
                continue

            try:
                status = resp.getcode() or 200
                ctype = resp.headers.get("Content-Type") or "application/json"
                if status < 200 or status >= 300:
                    raw = resp.read(MAX_ERROR_BODY)
                    reason = f"{route_name} HTTP {status}"
                    if status in FALLBACK_STATUSES and has_next:
                        last_reason = reason
                        self._stats_update(increments=("fallbacks",), fields={"last_fallback_reason": reason})
                        continue
                    self._stats_update(increments=("errors",), fields={"last_fallback_reason": reason})
                    self._send_bytes(status, _redact_bytes(raw, secrets_snapshot), ctype)
                    return

                _set_stream_timeout(resp, cfg.read_timeout)
                is_sse = "text/event-stream" in ctype.lower()
                client_stream = bool(body.get("stream", False))
                if client_stream or not is_sse or not is_responses:
                    self._stream_passthrough(resp, status, ctype, route_name, route)
                    return

                raw = resp.read(64 * 1024 * 1024)
                completed = self._extract_completed_response(raw)
                if completed is not None:
                    completed = dict(completed)
                    completed["model"] = body.get("model", "")
                    out = json.dumps(completed, ensure_ascii=False).encode("utf-8")
                    self._stats_update(
                        increments=("official_ok" if route == "official" else "pool_ok",),
                        fields={"last_route": route_name},
                    )
                    self._send_bytes(200, out, "application/json")
                    return

                last_reason = f"{route_name} SSE stream failed or incomplete"
                if has_next:
                    self._stats_update(increments=("fallbacks",), fields={"last_fallback_reason": last_reason})
                    continue
                self._stats_update(increments=("errors",), fields={"last_fallback_reason": last_reason})
            finally:
                try:
                    resp.close()
                except OSError:
                    pass

        self._send_json(503, {
            "error": {
                "message": f"官方额度与共享池暂不可用（{_redact_text(last_reason, secrets)[:160]}）",
                "type": "server_error",
                "code": "gateway_exhausted",
            }
        })

    def _handle_anthropic_messages(self):
        """Forward Anthropic Messages API requests directly to the TokenLoop pool."""
        self.close_connection = True
        cfg = self.server.config
        expected_local = cfg.local_token or ""
        if expected_local:
            auth_hdr = self.headers.get("Authorization", "")
            x_api_key = self.headers.get("x-api-key", "")
            ok_bearer = hmac.compare_digest(auth_hdr, f"Bearer {expected_local}")
            ok_xkey = bool(x_api_key) and hmac.compare_digest(x_api_key, expected_local)
            if not (ok_bearer or ok_xkey):
                self._stats_update(increments=("errors",), fields={"last_fallback_reason": "pool:messages invalid local token"})
                self._send_json(401, {
                    "type": "error",
                    "error": {"type": "authentication_error", "message": "invalid local gateway token"},
                })
                return

        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if length < 0 or length > 32 * 1024 * 1024:
            self._send_json(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "invalid Content-Length"}})
            return
        raw_body = self.rfile.read(length)
        try:
            parsed_body = json.loads(raw_body.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            parsed_body = None
        if not isinstance(parsed_body, dict):
            self._send_json(400, {"type": "error", "error": {"type": "invalid_request_error", "message": "request body must be a JSON object"}})
            return

        if not (cfg.server and cfg.buyer_key):
            self._stats_update(increments=("errors",), fields={"last_route": "pool:messages", "last_fallback_reason": "pool not configured"})
            self._send_json(503, {
                "type": "error",
                "error": {"type": "api_error", "message": "网关未配置共享池 buyer_key/server"},
            })
            return

        accept = self.headers.get("Accept") or ("text/event-stream" if parsed_body.get("stream") else "application/json")
        headers = {
            "Authorization": f"Bearer {cfg.buyer_key}",
            "Content-Type": "application/json",
            "Accept": accept,
            "Accept-Encoding": "identity",
        }
        for hname in ("anthropic-version", "anthropic-beta", "idempotency-key"):
            hval = self.headers.get(hname)
            if hval:
                headers[hname] = hval
        url = cfg.server.rstrip("/") + "/v1/messages"
        req = urllib.request.Request(url, data=raw_body, headers=headers, method="POST")
        secrets_snapshot = [cfg.buyer_key, cfg.local_token]
        try:
            resp = self.server.opener.open(req, timeout=cfg.connect_timeout)
        except urllib.error.HTTPError as exc:
            try:
                raw = exc.read(MAX_ERROR_BODY)
                status = exc.code
                ctype = exc.headers.get("Content-Type") if exc.headers else "application/json"
                retry_after = exc.headers.get("Retry-After") if exc.headers else None
            finally:
                exc.close()
            self._stats_update(increments=("errors",), fields={"last_route": "pool:messages", "last_fallback_reason": f"pool:messages HTTP {status}"})
            self._send_bytes(status, _redact_bytes(raw, secrets_snapshot), ctype or "application/json", extra_headers=[("Retry-After", retry_after)])
            return
        except (urllib.error.URLError, socket.timeout, TimeoutError, ConnectionError, OSError):
            self._stats_update(increments=("errors",), fields={"last_route": "pool:messages", "last_fallback_reason": "pool:messages network error"})
            self._send_json(503, {
                "type": "error",
                "error": {"type": "api_error", "message": "共享池暂时无法连接，请稍后重试"},
            })
            return

        status = resp.getcode() or 200
        ctype = resp.headers.get("Content-Type") or "application/json"
        if status < 200 or status >= 300:
            retry_after = resp.headers.get("Retry-After") if resp.headers else None
            try:
                raw = resp.read(MAX_ERROR_BODY)
            finally:
                resp.close()
            self._stats_update(increments=("errors",), fields={"last_route": "pool:messages", "last_fallback_reason": f"pool:messages HTTP {status}"})
            self._send_bytes(status, _redact_bytes(raw, secrets_snapshot), ctype, extra_headers=[("Retry-After", retry_after)])
            return

        _set_stream_timeout(resp, cfg.read_timeout)
        self._stream_passthrough(resp, status, ctype, "pool:messages", "pool")

    def _build_official_request(self, body, is_responses):
        cfg = self.server.config
        self._request_extra_secrets = []
        payload = {k: v for k, v in body.items() if k != "refresh_token"}
        if is_responses:
            info = ensure_codex_token(cfg.codex_home, token_url=cfg.codex_token_url, insecure=cfg.insecure)
            at = info.get("access_token")
            if not isinstance(at, str) or not at:
                raise TokenPushError("本地 Codex access_token 无效")
            raw_model = payload.get("model")
            payload["model"] = cfg.codex_model if (not raw_model or raw_model == "codex") else raw_model
            payload["stream"] = True
            payload["store"] = False
            headers = {
                "Authorization": f"Bearer {at}",
                "Content-Type": "application/json",
                "Accept": "text/event-stream",
                "Accept-Encoding": "identity",
                "OpenAI-Beta": "responses=experimental",
                "originator": self.headers.get("originator") or "codex_cli_rs",
            }
            account_id = info.get("account_id")
            if account_id:
                headers["chatgpt-account-id"] = str(account_id)
            ua = self.headers.get("User-Agent") or ""
            headers["User-Agent"] = ua if ua.lower().startswith("codex") else "codex_cli_rs/0.180.0"
            for hname in ("session-id", "thread-id"):
                hval = self.headers.get(hname)
                if hval:
                    headers[hname] = hval
            url = cfg.codex_upstream_base.rstrip("/") + "/responses"
            self._request_extra_secrets = [at, info.get("_refresh_token")]
            return urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"), "codex"

        info = ensure_kimi_token(cfg.kimi_credentials, token_url=cfg.kimi_token_url, insecure=cfg.insecure)
        at = info.get("access_token")
        if not isinstance(at, str) or not at:
            raise TokenPushError("本地 Kimi access_token 无效")
        raw_model = payload.get("model")
        payload["model"] = cfg.kimi_model if (not raw_model or raw_model == "kimi") else raw_model
        client_stream = bool(body.get("stream", False))
        payload["stream"] = client_stream
        headers = {
            "Authorization": f"Bearer {at}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream" if client_stream else "application/json",
            "Accept-Encoding": "identity",
        }
        url = cfg.kimi_upstream_base.rstrip("/") + "/chat/completions"
        self._request_extra_secrets = [at, info.get("_refresh_token")]
        return urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"), "kimi"

    def _build_pool_request(self, body, is_responses):
        cfg = self.server.config
        payload = {k: v for k, v in body.items() if k != "refresh_token"}
        if not payload.get("model"):
            payload["model"] = "codex" if is_responses else "kimi"
        accept = self.headers.get("Accept")
        if not accept:
            accept = "text/event-stream" if payload.get("stream") else "application/json"
        headers = {
            "Authorization": f"Bearer {cfg.buyer_key}",
            "Content-Type": "application/json",
            "Accept": accept,
            "Accept-Encoding": "identity",
        }
        endpoint = "/v1/responses" if is_responses else "/v1/chat/completions"
        url = cfg.server.rstrip("/") + endpoint
        return urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"), headers=headers, method="POST"), None

    def _stream_passthrough(self, resp, status, ctype, route_name, route):
        self.close_connection = True
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        self._stats_update(
            increments=("official_ok" if route == "official" else "pool_ok",),
            fields={"last_route": route_name},
        )
        reader = getattr(resp, "read1", None) or resp.read
        try:
            while True:
                chunk = reader(65536)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception:
            # Either upstream dropped after headers or client disconnected; cannot switch now.
            pass
        finally:
            try:
                resp.close()
            except OSError:
                pass

    @staticmethod
    def _extract_completed_response(raw):
        text = raw.decode("utf-8", errors="replace").replace("\r\n", "\n")
        completed = None
        for block in text.split("\n\n"):
            data_lines = []
            event_name = ""
            for line in block.split("\n"):
                if line.startswith("event:"):
                    event_name = line[6:].strip()
                elif line.startswith("data:"):
                    data_lines.append(line[5:].lstrip())
            if not data_lines:
                continue
            payload_str = "\n".join(data_lines).strip()
            if payload_str == "[DONE]":
                continue
            try:
                evt = json.loads(payload_str)
            except ValueError:
                continue
            if not isinstance(evt, dict):
                continue
            evt_type = evt.get("type") or event_name
            if evt_type == "response.failed" and completed is None:
                continue
            if evt_type == "response.completed" or isinstance(evt.get("response"), dict):
                resp_obj = evt.get("response")
                if isinstance(resp_obj, dict) and (
                    evt_type == "response.completed"
                    or resp_obj.get("status") == "completed"
                    or resp_obj.get("output")
                ):
                    completed = resp_obj
        return completed


def main(argv=None):
    parser = argparse.ArgumentParser(description="Local hybrid Codex/Kimi gateway (official subscription + TokenLoop pool)")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18765)
    parser.add_argument("--server", default="", help="TokenLoop server URL, e.g. https://tekii.cn/tokenloop")
    parser.add_argument("--buyer-key", default=None, help="Pool buyer key (or env TOKENLOOP_BUYER_KEY)")
    parser.add_argument("--mode", choices=["official-first", "pool-first"], default="official-first")
    parser.add_argument("--codex-home", default=None)
    parser.add_argument("--kimi-credentials", default=None)
    parser.add_argument("--codex-model", default="gpt-6.3-astra")
    parser.add_argument("--kimi-model", default="kimi-for-coding")
    parser.add_argument("--codex-upstream-base", default=None)
    parser.add_argument("--kimi-upstream-base", default=None)
    parser.add_argument("--local-token", default="")
    parser.add_argument("--insecure", action="store_true")
    parser.add_argument("--use-env-proxy", action="store_true", help="Use environment proxy settings (default: direct)")
    args = parser.parse_args(argv)

    values = {k: v for k, v in vars(args).items() if v is not None}
    cfg = GatewayConfig(**values)
    server = create_gateway_server(cfg.host, cfg.port, config=cfg)
    bound_host, bound_port = server.server_address[:2]
    print(
        f"[gateway] listening on http://{bound_host}:{bound_port}/v1 mode={cfg.mode} "
        f"pool_configured={bool(cfg.server and cfg.buyer_key)}",
        flush=True,
    )
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
