"""OpenAI Responses API <-> Chat Completions 桥接。

用于让只支持 ``wire_api = "responses"`` 的新版 Codex CLI（>=0.180）调用平台公共模型
（如 gpt-6.3-astra、deepseek-v4.1-flash-1214），底层仍走 ``engine.chat`` 的计费与结算。
纯转换函数 + 一个异步流生成器，不持有全局状态。
"""
from __future__ import annotations

import json
import time
import uuid
from typing import Any, AsyncIterator

# Standalone-compatible imports when used outside TokenLoop server package.
try:
    from .config import CATALOG
    from .pricing import normalize_public_model
    from .router_engine import _sse_event
except ImportError:  # pragma: no cover - standalone drop-in mode
    CATALOG = {
        "gpt-6.3-astra": {"route": "platform"},
        "deepseek": {"route": "platform"},
        "deepseek-v4.1-flash-1214": {"route": "platform"},
    }

    def normalize_public_model(model):
        s = (model or "").strip().lower()
        if s in CATALOG:
            return s
        if s.startswith("deepseek"):
            return "deepseek"
        if s in ("codex-local", "gpt-codex", "gpt-6.3-codex"):
            return "gpt-6.3-astra"
        return None

    def _sse_event(etype, obj):
        import json as _json
        NL = chr(10)
        return ("event: " + etype + NL + "data: " + _json.dumps(obj, ensure_ascii=False) + NL + NL).encode("utf-8")


def platform_responses_sku(model: str | None) -> str | None:
    """返回可通过平台公共模型池桥接的 SKU；不可桥接返回 None。"""
    sku = normalize_public_model(model)
    if sku and CATALOG.get(sku, {}).get("route") == "platform":
        return sku
    return None


def _short_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:24]}"


def _content_parts_to_chat(content: Any) -> Any:
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return "" if content is None else str(content)
    out: list[dict[str, Any]] = []
    only_text = True
    texts: list[str] = []
    for p in content:
        if isinstance(p, str):
            texts.append(p)
            out.append({"type": "text", "text": p})
        elif isinstance(p, dict):
            t = p.get("type")
            if t in ("input_text", "output_text", "text") or "text" in p:
                s = str(p.get("text") or "")
                texts.append(s)
                out.append({"type": "text", "text": s})
            elif t == "input_image":
                url = p.get("image_url") or p.get("url") or ""
                if isinstance(url, dict):
                    url = url.get("url") or ""
                if url:
                    only_text = False
                    out.append({"type": "image_url", "image_url": {"url": str(url)}})
            else:
                if p.get("text"):
                    texts.append(str(p["text"]))
                    out.append({"type": "text", "text": str(p["text"])})
    return "".join(texts) if only_text else out


def _convert_tools(raw_tools: Any) -> list[dict[str, Any]] | None:
    if not isinstance(raw_tools, list):
        return None
    out: list[dict[str, Any]] = []
    for t in raw_tools:
        if not isinstance(t, dict):
            continue
        if t.get("type") == "function" and isinstance(t.get("function"), dict):
            fn = t["function"]
            item = {
                "name": str(fn.get("name") or t.get("name") or ""),
                "description": str(fn.get("description") if "description" in fn else (t.get("description") or "")),
                "parameters": fn.get("parameters") if isinstance(fn.get("parameters"), dict) else (t.get("parameters") or {"type": "object", "properties": {}}),
            }
            if fn.get("strict") is not None or t.get("strict") is not None:
                item["strict"] = bool(fn.get("strict", t.get("strict")))
        elif t.get("type") in (None, "function") and t.get("name"):
            item = {
                "name": str(t.get("name")),
                "description": str(t.get("description") or ""),
                "parameters": t.get("parameters") if isinstance(t.get("parameters"), dict) else {"type": "object", "properties": {}},
            }
            if t.get("strict") is not None:
                item["strict"] = bool(t.get("strict"))
        else:
            # 跳过上游 Chat 不认识的内置工具（web_search / custom / image_generation 等）
            continue
        if item["name"]:
            out.append({"type": "function", "function": item})
    return out or None


def responses_to_chat_body(body: dict[str, Any], sku: str) -> dict[str, Any]:
    messages: list[dict[str, Any]] = []
    instructions = body.get("instructions")
    if isinstance(instructions, str) and instructions.strip():
        messages.append({"role": "system", "content": instructions})

    inp = body.get("input")
    items = [{"role": "user", "content": inp, "type": "message"}] if isinstance(inp, str) else (inp or [])
    pending_calls: list[dict[str, Any]] = []

    def flush_calls() -> None:
        nonlocal pending_calls
        if pending_calls:
            messages.append({"role": "assistant", "content": "", "tool_calls": pending_calls})
            pending_calls = []

    for item in items:
        if isinstance(item, str):
            flush_calls()
            if item:
                messages.append({"role": "user", "content": item})
            continue
        if not isinstance(item, dict):
            continue
        itype = item.get("type")
        if itype == "function_call":
            cid = str(item.get("call_id") or item.get("id") or _short_id("call"))
            pending_calls.append({
                "id": cid, "type": "function",
                "function": {"name": str(item.get("name") or ""), "arguments": str(item.get("arguments") or "")},
            })
            continue
        if itype == "function_call_output":
            flush_calls()
            out = item.get("output")
            content = _content_parts_to_chat(out)
            if isinstance(content, list):
                content = "".join(str(x.get("text") or "") for x in content if isinstance(x, dict))
            messages.append({"role": "tool", "tool_call_id": str(item.get("call_id") or item.get("id") or ""), "content": content or ""})
            continue
        if itype in ("reasoning", "item_reference"):
            continue
        role = str(item.get("role") or ("assistant" if itype == "assistant_message" else "user"))
        if role in ("developer", "system"):
            role = "system"
        content = _content_parts_to_chat(item.get("content"))
        if role == "assistant":
            flush_calls()
            msg: dict[str, Any] = {"role": "assistant", "content": content}
            extra_tc = item.get("tool_calls")
            if isinstance(extra_tc, list) and extra_tc:
                msg["tool_calls"] = extra_tc
            messages.append(msg)
        else:
            flush_calls()
            if content != "" or isinstance(content, list):
                messages.append({"role": role, "content": content})
    flush_calls()

    chat: dict[str, Any] = {"model": sku, "messages": messages, "stream": bool(body.get("stream", False))}
    tools = _convert_tools(body.get("tools"))
    if tools:
        chat["tools"] = tools
    tc = body.get("tool_choice")
    if isinstance(tc, str) and tc:
        if tc in ("auto", "required", "none"):
            chat["tool_choice"] = tc
    elif isinstance(tc, dict):
        if tc.get("type") == "function":
            fname = tc.get("name") or (tc.get("function") or {}).get("name")
            if fname:
                chat["tool_choice"] = {"type": "function", "function": {"name": str(fname)}}
    if isinstance(body.get("parallel_tool_calls"), bool):
        chat["parallel_tool_calls"] = body["parallel_tool_calls"]
    for k in ("temperature", "top_p"):
        if isinstance(body.get(k), (int, float)) and not isinstance(body.get(k), bool):
            chat[k] = body[k]
    mt = body.get("max_output_tokens")
    if isinstance(mt, int) and not isinstance(mt, bool) and mt > 0:
        chat["max_tokens"] = mt
    if chat["stream"]:
        chat["stream_options"] = {"include_usage": True}
    return chat


def _map_usage(u: dict[str, Any] | None) -> dict[str, Any]:
    u = u or {}
    it = int(u.get("input_tokens") or u.get("prompt_tokens") or 0)
    ot = int(u.get("output_tokens") or u.get("completion_tokens") or 0)
    tot = int(u.get("total_tokens") or (it + ot))
    in_det = u.get("input_tokens_details") if isinstance(u.get("input_tokens_details"), dict) else {}
    p_det = u.get("prompt_tokens_details") if isinstance(u.get("prompt_tokens_details"), dict) else {}
    cached = int(in_det.get("cached_tokens") or p_det.get("cached_tokens") or 0)
    out_det = u.get("output_tokens_details") if isinstance(u.get("output_tokens_details"), dict) else {}
    reasoning = int(out_det.get("reasoning_tokens") or 0)
    return {
        "input_tokens": it,
        "input_tokens_details": {"cached_tokens": cached},
        "output_tokens": ot,
        "output_tokens_details": {"reasoning_tokens": reasoning},
        "total_tokens": tot or (it + ot),
    }


def _envelope(resp_id: str, sku: str, status: str, output: list[dict[str, Any]], usage: dict[str, Any] | None = None, body: dict[str, Any] | None = None, error: dict[str, Any] | None = None) -> dict[str, Any]:
    b = body or {}
    return {
        "id": resp_id,
        "object": "response",
        "created_at": int(time.time()),
        "status": status,
        "background": False,
        "error": error,
        "incomplete_details": None,
        "instructions": b.get("instructions") if isinstance(b.get("instructions"), str) else None,
        "max_output_tokens": b.get("max_output_tokens") if isinstance(b.get("max_output_tokens"), int) else None,
        "model": sku,
        "output": output,
        "parallel_tool_calls": b.get("parallel_tool_calls", True),
        "previous_response_id": None,
        "store": bool(b.get("store", False)),
        "temperature": b.get("temperature") if isinstance(b.get("temperature"), (int, float)) else 1.0,
        "text": {"format": {"type": "text"}},
        "tool_choice": b.get("tool_choice", "auto") if isinstance(b.get("tool_choice"), (str, dict)) else "auto",
        "tools": [],
        "top_p": b.get("top_p") if isinstance(b.get("top_p"), (int, float)) else 1.0,
        "truncation": "disabled",
        "usage": _map_usage(usage) if status not in ("in_progress", "queued") else None,
        "metadata": b.get("metadata") if isinstance(b.get("metadata"), dict) else {},
    }


def chat_to_response(chat_data: dict[str, Any], sku: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
    choices = chat_data.get("choices") or []
    msg = (choices[0].get("message") if choices and isinstance(choices[0], dict) else {}) or {}
    output: list[dict[str, Any]] = []
    content = msg.get("content")
    if content and str(content).strip():
        output.append({
            "type": "message", "id": _short_id("msg"), "status": "completed", "role": "assistant",
            "content": [{"type": "output_text", "text": str(content), "annotations": []}],
        })
    for tc in msg.get("tool_calls") or []:
        if not isinstance(tc, dict):
            continue
        fn = tc.get("function") or {}
        cid = str(tc.get("id") or _short_id("call"))
        output.append({
            "type": "function_call", "id": cid, "call_id": cid,
            "name": str(fn.get("name") or ""), "arguments": str(fn.get("arguments") or ""),
            "status": "completed",
        })
    return _envelope(_short_id("resp"), sku, "completed", output, chat_data.get("usage"), body)


async def stream_chat_to_responses(
    chat_iter: AsyncIterator[bytes], sku: str, body: dict[str, Any] | None = None
) -> AsyncIterator[bytes]:
    resp_id = _short_id("resp")
    slots: dict[int, dict[str, Any]] = {}  # output_index -> item state
    tc_slots: dict[int, dict[str, Any]] = {}  # chat tool_calls index -> item state
    next_oi = 0
    usage: dict[str, Any] | None = None
    buf = ""
    failed = False

    def alloc_oi() -> int:
        nonlocal next_oi
        oi = next_oi
        next_oi += 1
        return oi

    def close_slot(slot: dict[str, Any]) -> list[bytes]:
        out: list[bytes] = []
        oi = slot["oi"]
        item_id = slot["item_id"]
        if slot["kind"] == "text":
            text = slot["text"]
            part = {"type": "output_text", "text": text, "annotations": []}
            slot["part"] = part
            out.append(ev("response.output_text.done", {
                "type": "response.output_text.done", "item_id": item_id,
                "output_index": oi, "content_index": 0, "text": text, "logprobs": [],
            }))
            out.append(ev("response.content_part.done", {
                "type": "response.content_part.done", "item_id": item_id,
                "output_index": oi, "content_index": 0, "part": part,
            }))
            done_item = {"type": "message", "id": item_id, "status": "completed", "role": "assistant", "content": [part]}
        else:
            out.append(ev("response.function_call_arguments.done", {
                "type": "response.function_call_arguments.done", "item_id": item_id,
                "output_index": oi, "arguments": slot["arguments"],
            }))
            done_item = {
                "type": "function_call", "id": item_id, "call_id": slot["call_id"],
                "name": slot["name"], "arguments": slot["arguments"], "status": "completed",
            }
        slot["done_item"] = done_item
        slot["closed"] = True
        out.append(ev("response.output_item.done", {"type": "response.output_item.done", "output_index": oi, "item": done_item}))
        return out

    def ev(etype: str, payload: dict[str, Any]) -> bytes:
        return _sse_event(etype, payload)

    def open_text_slot() -> tuple[dict[str, Any], list[bytes]]:
        oi = alloc_oi()
        msg_id = _short_id("msg")
        slot = {"kind": "text", "oi": oi, "item_id": msg_id, "text": "", "closed": False}
        slots[oi] = slot
        evs = [
            ev("response.output_item.added", {
                "type": "response.output_item.added", "output_index": oi,
                "item": {"type": "message", "id": msg_id, "status": "in_progress", "role": "assistant", "content": []},
            }),
            ev("response.content_part.added", {
                "type": "response.content_part.added", "item_id": msg_id,
                "output_index": oi, "content_index": 0, "part": {"type": "output_text", "text": "", "annotations": []},
            }),
        ]
        return slot, evs

    def current_open_text() -> dict[str, Any] | None:
        for oi in sorted(slots, reverse=True):
            s = slots[oi]
            if s["kind"] == "text" and not s["closed"]:
                return s
        return None

    def handle_chunk(obj: dict[str, Any]) -> list[bytes]:
        nonlocal usage, failed
        out: list[bytes] = []
        if isinstance(obj.get("error"), dict):
            failed = True
            err_obj = obj["error"]
            msg = str(err_obj.get("message") or "上游流式响应中断")
            # 关闭未完结项不再重复发送 done 事件，直接以 failed 收尾
            out.append(ev("response.failed", {
                "type": "response.failed",
                "response": _envelope(resp_id, sku, "failed", [s["done_item"] for s in slots.values() if s.get("done_item")], usage, body,
                                     error={"code": err_obj.get("code") or "server_error", "message": msg}),
            }))
            return out
        if obj.get("usage"):
            usage = obj["usage"]
        choices = obj.get("choices") or []
        if not choices or not isinstance(choices[0], dict):
            return out
        delta = choices[0].get("delta") or {}
        text = delta.get("content")
        if text:
            slot = current_open_text()
            if slot is None:
                slot, evs = open_text_slot()
                out.extend(evs)
            slot["text"] += str(text)
            out.append(ev("response.output_text.delta", {
                "type": "response.output_text.delta", "item_id": slot["item_id"],
                "output_index": slot["oi"], "content_index": 0, "delta": str(text), "logprobs": [],
            }))
        tcs = delta.get("tool_calls")
        if isinstance(tcs, list) and tcs:
            otext = current_open_text()
            if otext is not None:
                out.extend(close_slot(otext))
            for tc in tcs:
                if not isinstance(tc, dict):
                    continue
                k_raw = tc.get("index")
                k = int(k_raw) if isinstance(k_raw, int) or (isinstance(k_raw, str) and k_raw.isdigit()) else 0
                fn = tc.get("function") or {}
                slot = tc_slots.get(k)
                if slot is None:
                    cid = str(tc.get("id") or _short_id("call"))
                    oi = alloc_oi()
                    slot = {
                        "kind": "tool", "key": ("tc", k), "oi": oi, "item_id": cid, "call_id": cid,
                        "name": str(fn.get("name") or ""), "arguments": "", "closed": False,
                    }
                    tc_slots[k] = slot
                    slots[oi] = slot
                    out.append(ev("response.output_item.added", {
                        "type": "response.output_item.added", "output_index": oi,
                        "item": {"type": "function_call", "id": cid, "call_id": cid, "name": slot["name"], "arguments": "", "status": "in_progress"},
                    }))
                if fn.get("name") and not slot["name"]:
                    slot["name"] = str(fn["name"])
                arg_d = fn.get("arguments")
                if arg_d:
                    slot["arguments"] += str(arg_d)
                    out.append(ev("response.function_call_arguments.delta", {
                        "type": "response.function_call_arguments.delta", "item_id": slot["item_id"],
                        "output_index": slot["oi"], "delta": str(arg_d),
                    }))
        return out

    try:
        base = _envelope(resp_id, sku, "in_progress", [], None, body)
        yield ev("response.created", {"type": "response.created", "response": base})
        yield ev("response.in_progress", {"type": "response.in_progress", "response": {**base}})
        async for raw in chat_iter:
            if not raw:
                continue
            buf += raw.decode("utf-8", "replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            while "\n" in buf:
                line, buf = buf.split("\n", 1)
                line = line.strip()
                if not line.startswith("data:"):
                    continue
                payload = line[5:].strip()
                if payload == "[DONE]":
                    continue
                try:
                    obj = json.loads(payload)
                except ValueError:
                    continue
                if not isinstance(obj, dict):
                    continue
                for b in handle_chunk(obj):
                    yield b
                if failed:
                    return
        if not failed:
            for oi in sorted([k for k in slots if isinstance(k, int)]):
                s = slots[oi]
                if not s["closed"]:
                    for b in close_slot(s):
                        yield b
            output = [slots[oi]["done_item"] for oi in sorted([k for k in slots if isinstance(k, int)])]
            final = _envelope(resp_id, sku, "completed", output, usage, body)
            yield ev("response.completed", {"type": "response.completed", "response": final})
    finally:
        aclose = getattr(chat_iter, "aclose", None)
        if aclose is not None:
            try:
                await aclose()
            except Exception:
                pass
