# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""FAKE AI PROVIDER - TEST ONLY: a Google Gemini API front (generateContent, streamGenerateContent?alt=sse,
countTokens, the model list) on the same fake.

An ADDITION to the frozen fake provider (stated to initech, Oct 29), so the Google adapter and Gemini CLI can run at zero
cost. It changes nothing the existing formats get: a Google request is translated into the OpenAI Chat Completions
request it stands for and sent to this same server's /v1/chat/completions over loopback, so the task brain, scripts,
prompt cache, rate limits and ledger are the existing ones, byte for byte. The answer is translated back into
Google's shape. The translation is written here on its own, independently of Warden's adapter
(gw/providers/google.py), so a mistake in one isn't hidden by the same mistake in the other.

Not simulated: Google's own implicit-cache rules (the OpenAI ones apply), safety ratings, thought parts, several
candidates. A streamed answer arrives after the whole answer's simulated time, in two or more events.
"""
import json
import re

import aiohttp
from aiohttp import web

from gw import tokens

HEADERS = {"X-Fake-Provider": "TEST-ONLY"}
_PATH = re.compile(r"/v1beta/models/([^/:]+):(generateContent|streamGenerateContent|countTokens)$")
_STATUS = {400: "INVALID_ARGUMENT", 401: "UNAUTHENTICATED", 403: "PERMISSION_DENIED", 404: "NOT_FOUND",
           429: "RESOURCE_EXHAUSTED", 500: "INTERNAL", 503: "UNAVAILABLE"}
_FINISH = {"stop": "STOP", "tool_calls": "STOP", "length": "MAX_TOKENS"}
_PASS = ("X-Test-Clock", "X-Fake-Script")      # test headers the brain reads
MODELS = web.AppKey("gemini_models", list)


def error(status: int, msg: str, headers: dict | None = None) -> web.Response:
    return web.json_response({"error": {"code": status, "message": msg, "status": _STATUS.get(status, "UNKNOWN")}},
                             status=status, headers={**HEADERS, **(headers or {})})


def _key(request) -> str:
    return request.headers.get("x-goog-api-key") or request.query.get("key", "")


def _text(parts) -> str:
    return "".join(p["text"] for p in parts or [] if isinstance(p, dict) and isinstance(p.get("text"), str)
                   and not p.get("thought"))


def to_openai(body: dict, model: str) -> dict:
    """A generateContent request as Chat Completions. A functionResponse answers the oldest open call of the same
    name (Google pairs them by name and order when no id is sent)."""
    msgs, open_calls, n = [], [], 0
    system = _text((body.get("systemInstruction") or {}).get("parts"))
    if system:
        msgs.append({"role": "system", "content": system})
    for c in body.get("contents") or []:
        parts = c.get("parts") or []
        if c.get("role") == "model":
            m = {"role": "assistant", "content": _text(parts) or None}
            calls = []
            for p in parts:
                fc = p.get("functionCall") if isinstance(p, dict) else None
                if isinstance(fc, dict):
                    n += 1
                    cid = str(fc.get("id") or f"call_g{n}")
                    open_calls.append((fc.get("name"), cid))
                    calls.append({"id": cid, "type": "function", "function": {
                        "name": fc.get("name"), "arguments": json.dumps(fc.get("args") or {})}})
            if calls:
                m["tool_calls"] = calls
            msgs.append(m)
            continue
        text = _text(parts)
        for p in parts:
            fr = p.get("functionResponse") if isinstance(p, dict) else None
            if isinstance(fr, dict):
                cid = fr.get("id") or next((k for nm, k in open_calls if nm == fr.get("name")), "call_g0")
                open_calls = [(nm, k) for nm, k in open_calls if k != cid]
                msgs.append({"role": "tool", "tool_call_id": str(cid), "content": json.dumps(fr.get("response"))})
        if text:
            msgs.append({"role": "user", "content": text})
    out = {"model": model, "messages": msgs}
    tools = [{"type": "function", "function": {k: d[k] for k in ("name", "description", "parameters") if k in d}}
             for t in body.get("tools") or [] for d in t.get("functionDeclarations") or [] if d.get("name")]
    if tools:
        out["tools"] = tools
    gen = body.get("generationConfig") or {}
    if gen.get("maxOutputTokens"):
        out["max_tokens"] = gen["maxOutputTokens"]
    return out


def from_openai(resp: dict, model: str) -> dict:
    choice = (resp.get("choices") or [{}])[0]
    msg = choice.get("message") or {}
    parts = [{"text": msg["content"]}] if msg.get("content") else []
    for tc in msg.get("tool_calls") or []:
        f = tc.get("function") or {}
        parts.append({"functionCall": {"name": f.get("name"), "args": json.loads(f.get("arguments") or "{}")}})
    u = resp.get("usage") or {}
    cached = (u.get("prompt_tokens_details") or {}).get("cached_tokens") or 0
    usage = {"promptTokenCount": u.get("prompt_tokens", 0), "candidatesTokenCount": u.get("completion_tokens", 0),
             "totalTokenCount": u.get("total_tokens", 0)}
    if cached:
        usage["cachedContentTokenCount"] = cached
    return {"candidates": [{"content": {"role": "model", "parts": parts},
                            "finishReason": _FINISH.get(choice.get("finish_reason"), "STOP"), "index": 0}],
            "usageMetadata": usage, "modelVersion": model, "responseId": resp.get("id", "")}


def stream_events(resp: dict) -> list[bytes]:
    """A whole answer as Google's stream: text in two pieces (so a reader must join them), calls whole in the last
    event with the finish reason and the final usage."""
    cand = resp["candidates"][0]
    parts = cand["content"]["parts"]
    text = "".join(p.get("text", "") for p in parts)
    calls = [p for p in parts if "functionCall" in p]
    half = len(text) // 2
    chunks = [[{"text": t}] for t in (text[:half], text[half:]) if t] or [[]]
    events = []
    for i, ps in enumerate(chunks):
        last = i == len(chunks) - 1
        c = {"content": {"role": "model", "parts": ps + (calls if last else [])}, "index": 0}
        ev = {"candidates": [c], "modelVersion": resp["modelVersion"], "responseId": resp["responseId"]}
        if last:
            c["finishReason"] = cand["finishReason"]
            ev["usageMetadata"] = resp["usageMetadata"]
        events.append(b"data: " + json.dumps(ev).encode() + b"\r\n\r\n")
    return events


async def _brain(request, body: dict) -> tuple[int, dict, dict]:
    """The OpenAI request sent to this same server: (status, answer, headers to pass on)."""
    port = request.transport.get_extra_info("sockname")[1]
    headers = {"Authorization": "Bearer " + _key(request),
               **{h: request.headers[h] for h in _PASS if h in request.headers}}
    async with aiohttp.ClientSession() as s:
        async with s.post(f"http://127.0.0.1:{port}/v1/chat/completions", json=body, headers=headers) as r:
            # Google documents no rate-limit headers: only a 429's retry time is passed on
            limit = {"Retry-After": r.headers["Retry-After"]} if "Retry-After" in r.headers else {}
            return r.status, await r.json(), limit


async def handle(request: web.Request) -> web.StreamResponse:
    key = _key(request)
    if not key.startswith("fake-"):
        return error(401, "TEST-ONLY fake provider: use an API key starting with 'fake-' (x-goog-api-key or ?key=).")
    m = _PATH.search(request.path)
    if request.method == "GET" and request.path.rstrip("/") == "/v1beta/models":
        return web.json_response({"models": [{"name": f"models/{n}", "displayName": n,
                                              "supportedGenerationMethods": ["generateContent", "countTokens"]}
                                             for n in request.app[MODELS]]}, headers=HEADERS)
    if request.method != "POST" or not m:
        return error(404, f"TEST-ONLY fake provider: no Google method at {request.method} {request.path}")
    model, method = m.groups()
    try:
        body = await request.json()
    except ValueError:
        return error(400, "Invalid JSON payload received.")
    if method == "countTokens":
        req = body.get("generateContentRequest") or body
        return web.json_response({"totalTokens": tokens.count(json.dumps(req.get("contents") or []))},
                                 headers=HEADERS)
    stream = method == "streamGenerateContent"
    if stream and request.query.get("alt") != "sse":
        return error(400, "TEST-ONLY fake provider: only alt=sse streams are simulated.")
    status, resp, limit = await _brain(request, to_openai(body, model))
    if status != 200:
        return error(status, (resp.get("error") or {}).get("message", "error"), limit)
    out = from_openai(resp, model)
    if not stream:
        return web.json_response(out, headers={**HEADERS, **limit})
    sr = web.StreamResponse(headers={"Content-Type": "text/event-stream", **HEADERS, **limit})
    await sr.prepare(request)
    for ev in stream_events(out):
        await sr.write(ev)
    await sr.write_eof()
    return sr


def add_routes(app: web.Application, tiers: dict) -> None:
    app[MODELS] = [m for m in tiers if m.startswith("gemini-")]
    app.router.add_route("*", "/v1beta/models", handle)
    app.router.add_route("*", "/v1beta/models/{tail:.*}", handle)
