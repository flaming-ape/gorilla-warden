# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Helpers for the OpenAI Chat Completions and Anthropic Messages formats.

Request side: walk tool calls / tool results in a native request body.
Response side: usage extraction, SSE encoding from a full response, and SSE
accumulation back into a full response.
"""
import base64
import hashlib
import json
import re
import time
import zlib
from dataclasses import dataclass
from typing import Callable, Iterator

from .pricing import Usage

OPENAI = "openai"
ANTHROPIC = "anthropic"


# ---------------------------------------------------------------- requests

@dataclass
class Step:
    """One tool call made by the assistant and the result that came back."""
    call_id: str
    name: str
    args: dict | None      # None if the arguments were not valid JSON
    result: str | None     # None if no result followed (yet)
    is_error: bool
    media: str = ""        # fingerprint of a result's non-text parts (screenshots, documents), "" if none
    turn: int = 0          # which assistant message made the call (parallel calls share one)


def _content_text(content) -> str:
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    out = []
    for part in content:
        if isinstance(part, dict) and part.get("type") == "text":
            out.append(part.get("text", ""))
    return "".join(out)


def _media_fp(content) -> str:
    """Two image-only tool results (e.g. screenshots) have the same text, "", but aren't the same result."""
    if not isinstance(content, list):
        return ""
    other = [p for p in content if not (isinstance(p, dict) and p.get("type") == "text")]
    return hashlib.sha256(json.dumps(other, sort_keys=True).encode()).hexdigest() if other else ""


def looks_like_error(text: str) -> bool:
    return text.lstrip()[:6].lower() == "error:"


def malformed(body) -> str | None:
    """Why a request body can't be a valid chat request (the provider would answer 400), or None. Only the shape
    the rules read is checked; everything else is left to the provider."""
    if not isinstance(body, dict):
        return "request body must be a JSON object"
    if isinstance(body.get("model"), str):
        try:
            body["model"].encode("utf-8")
        except UnicodeEncodeError:   # a lone surrogate escape: no provider has such a model, and it can't be logged
            return "model must be valid text"
    for k in ("system", "tools"):
        v = body.get(k)
        if isinstance(v, list) and not all(isinstance(x, dict) for x in v):
            return f"{k} must be a list of objects"
    if body.get("tools") is not None and not isinstance(body["tools"], list):
        return "tools must be a list"
    if any(t.get("function") is not None and not isinstance(t["function"], dict) for t in body.get("tools") or []):
        return "a tool's function must be an object"
    if body.get("stream_options") is not None and not isinstance(body["stream_options"], dict):
        return "stream_options must be an object"
    msgs = body.get("messages")
    if msgs is None:
        return None
    if not isinstance(msgs, list) or not all(isinstance(m, dict) for m in msgs):
        return "messages must be a list of objects"
    for m in msgs:
        c = m.get("content")
        if (c is not None and not isinstance(c, (str, list))) or (
                isinstance(c, list) and not all(isinstance(b, dict) for b in c)):
            return "message content must be a string or a list of objects"
        if m.get("tool_call_id") is not None and not isinstance(m["tool_call_id"], str):
            return "tool_call_id must be a string"
        # what the loop check reads (texts joined, tool call ids looked up): a number or list there was a 500
        for b in c if isinstance(c, list) else ():
            bad = _bad_block(b)
            if not bad and b.get("type") == "tool_result":
                inner = b.get("content")
                if inner is not None and not isinstance(inner, (str, list)):
                    bad = "a tool result's content must be a string or a list"
                for x in inner if isinstance(inner, list) else ():
                    bad = bad or (_bad_block(x) if isinstance(x, dict) else None)
            if bad:
                return bad
        tc = m.get("tool_calls")
        if tc is not None and not (isinstance(tc, list) and all(isinstance(t, dict) for t in tc)):
            return "tool_calls must be a list of objects"
        if tc and any(t.get("function") is not None and not isinstance(t["function"], dict) for t in tc):
            return "a tool call's function must be an object"
        if tc and any(t.get("id") is not None and not isinstance(t["id"], str) for t in tc):
            return "a tool call's id must be a string"
    return None


def _bad_block(b: dict) -> str | None:
    if b.get("type") == "text" and b.get("text") is not None and not isinstance(b["text"], str):
        return "a text block's text must be a string"
    for k in ("id", "tool_use_id"):
        if b.get(k) is not None and not isinstance(b[k], str):
            return f"a content block's {k} must be a string"
    return None


def tool_steps(body: dict, fmt: str) -> list[Step]:
    steps: list[Step] = []
    by_id: dict[str, Step] = {}
    legacy: Step | None = None     # OpenAI's legacy functions API: one function_call, answered by role "function"
    turn = 0
    for msg in body.get("messages") or []:
        role = msg.get("role")
        turn += role == "assistant"
        if fmt == OPENAI:
            if role == "assistant":
                fc = msg.get("function_call")
                if isinstance(fc, dict):
                    try:
                        args = json.loads(fc.get("arguments") or "{}")
                    except (ValueError, TypeError):
                        args = None
                    legacy = Step("", str(fc.get("name", "")), args, None, False, turn=turn)
                    steps.append(legacy)
                for tc in msg.get("tool_calls") or []:
                    fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                    try:
                        args = json.loads(fn.get("arguments") or "{}")
                    except (ValueError, TypeError):     # not JSON, or not even a string
                        args = None
                    s = Step(tc.get("id", ""), fn.get("name", ""), args, None, False, turn=turn)
                    steps.append(s)
                    by_id[s.call_id] = s
            elif role == "function" and legacy is not None:
                legacy.result = _content_text(msg.get("content"))
                legacy.media = _media_fp(msg.get("content"))
                legacy.is_error = looks_like_error(legacy.result)
                legacy = None
            elif role == "tool":
                s = by_id.get(msg.get("tool_call_id", ""))
                if s is not None:
                    s.result = _content_text(msg.get("content"))
                    s.media = _media_fp(msg.get("content"))
                    s.is_error = looks_like_error(s.result)
        else:
            content = msg.get("content")
            if not isinstance(content, list):
                continue
            for block in content:
                t = block.get("type")
                if role == "assistant" and t == "tool_use":
                    s = Step(block.get("id", ""), block.get("name", ""),
                             block.get("input") if isinstance(block.get("input"), dict) else None,
                             None, False, turn=turn)
                    steps.append(s)
                    by_id[s.call_id] = s
                elif role == "user" and t == "tool_result":
                    s = by_id.get(block.get("tool_use_id", ""))
                    if s is not None:
                        s.result = _content_text(block.get("content"))
                        s.media = _media_fp(block.get("content"))
                        s.is_error = bool(block.get("is_error")) or looks_like_error(s.result)
    return steps


def map_tool_results(body: dict, fmt: str, fn: Callable[[str], str]) -> int:
    """Replace every tool-result text in place with fn(text).

    Returns the number of characters removed.
    """
    removed = 0

    def apply(text: str) -> str:
        nonlocal removed
        new = fn(text)
        removed += len(text) - len(new)
        return new

    for msg in body.get("messages") or []:
        if fmt == OPENAI:
            if msg.get("role") != "tool":
                continue
            c = msg.get("content")
            if isinstance(c, str):
                msg["content"] = apply(c)
            elif isinstance(c, list):
                for part in c:
                    if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                        part["text"] = apply(part["text"])
        else:
            c = msg.get("content")
            if msg.get("role") != "user" or not isinstance(c, list):
                continue
            for block in c:
                if block.get("type") != "tool_result":
                    continue
                inner = block.get("content")
                if isinstance(inner, str):
                    block["content"] = apply(inner)
                elif isinstance(inner, list):
                    for part in inner:
                        # a text that isn't a string is left for the provider to refuse (400), not a crash (500)
                        if isinstance(part, dict) and part.get("type") == "text" and isinstance(part.get("text"), str):
                            part["text"] = apply(part["text"])
    return removed


def last_turn_kind(body: dict, fmt: str) -> str:
    """'tool_ok', 'tool_error', or 'user' for the final message of a request."""
    msgs = body.get("messages") or []
    if not msgs:
        return "user"
    last = msgs[-1]
    if fmt == OPENAI:
        if last.get("role") != "tool":
            return "user"
        # parallel calls come back as one tool message each: any of them failing makes the step a failed one
        # (as for an Anthropic turn's several tool_result blocks), not only the last
        for m in reversed(msgs):
            if not isinstance(m, dict) or m.get("role") != "tool":
                break
            if looks_like_error(_content_text(m.get("content"))):
                return "tool_error"
        return "tool_ok"
    c = last.get("content")
    if last.get("role") == "user" and isinstance(c, list):
        results = [b for b in c if b.get("type") == "tool_result"]
        if results:
            bad = any(b.get("is_error") or looks_like_error(_content_text(b.get("content")))
                      for b in results)
            return "tool_error" if bad else "tool_ok"
    return "user"


def assistant_turns(body: dict) -> int:
    return sum(1 for m in (body.get("messages") or []) if m.get("role") == "assistant")


def tool_names(body: dict, fmt: str) -> set[str]:
    names = set()
    for t in body.get("tools") or []:
        if fmt == OPENAI:
            names.add((t.get("function") or {}).get("name", ""))
        else:
            names.add(t.get("name", ""))
    return names


def has_cache_control(obj) -> bool:
    if isinstance(obj, dict):
        if "cache_control" in obj:
            return True
        return any(has_cache_control(v) for v in obj.values())
    if isinstance(obj, list):
        return any(has_cache_control(v) for v in obj)
    return False


# --------------------------------------------------------------- pre-send estimate of attachments

IMAGE_TOKENS = 2000        # Anthropic: an image is resized to at most ~1.15 MP, about 1,600 tokens (vision docs); with margin
PDF_PAGE_TOKENS = 3000     # a PDF page is billed as its text plus an image of the page (PDF support docs: 1,500-3,000)
DOC_BY_REF_TOKENS = 25000  # a document by file id or URL: its size can't be seen here; about 8 pages
AUDIO_TOKENS_PER_S = 12    # OpenAI audio input: about 1 token per 100 ms (10/s); with margin
AUDIO_TOKENS = 2000        # audio whose length can't be read here (not WAV, or an odd header): about 3 minutes
_IMAGE_BLOCKS = {"image", "image_url", "input_image", "computer_screenshot"}   # last: OpenAI computer use
_DOC_BLOCKS = {"document", "file", "input_file"}
_AUDIO_BLOCKS = {"input_audio"}
_PDF_PAGE = re.compile(rb"/Type\s*/Page(?![a-zA-Z])")
_PDF_OBJSTM = re.compile(rb"/Type\s*/ObjStm(?![a-zA-Z])")


def _strings(x):
    if isinstance(x, str):
        yield x
    elif isinstance(x, dict):
        for v in x.values():
            yield from _strings(v)
    elif isinstance(x, list):
        for v in x:
            yield from _strings(v)


def _pdf_pages(s: str) -> int:
    data = s.split(",", 1)[1] if s.startswith("data:") else s
    try:
        raw = base64.b64decode(data, validate=False)
    except (ValueError, TypeError):
        return 0
    if not raw.startswith(b"%PDF"):
        return 0
    pages = len(_PDF_PAGE.findall(raw))
    # PDF 1.5+ may keep its page objects in compressed object streams: without these, no page was found and a
    # 3-page PDF with a 3 MB scan counted as ~857k tokens of text (billed ~9k), which a block-mode cap refused
    budget = 32 << 20       # bytes inflated in all: a small stream can inflate to gigabytes
    for m in _PDF_OBJSTM.finditer(raw):
        start = raw.find(b"stream", m.end())
        if start < 0 or budget <= 0:
            break
        start += 6
        start += 2 if raw[start:start + 2] == b"\r\n" else 1
        try:
            objs = zlib.decompressobj().decompress(raw[start:start + (8 << 20)], budget)
        except zlib.error:
            continue
        budget -= len(objs)
        pages += len(_PDF_PAGE.findall(objs))
    return pages


def _audio_tokens(strs: list[str]) -> int:
    """Billed-size estimate of an input_audio part: a WAV's length from its header, else AUDIO_TOKENS."""
    big = max(strs, key=len, default="")
    data = big.split(",", 1)[1] if big.startswith("data:") else big
    try:
        head = base64.b64decode(data[:8192], validate=False)     # the header is in the first few hundred bytes
    except (ValueError, TypeError):
        return AUDIO_TOKENS
    if head[:4] != b"RIFF" or head[8:12] != b"WAVE":
        return AUDIO_TOKENS
    pos, byte_rate = 12, 0
    while pos + 8 <= len(head):
        cid, size = head[pos:pos + 4], int.from_bytes(head[pos + 4:pos + 8], "little")
        if cid == b"fmt " and pos + 20 <= len(head):     # format, channels, sample rate, then bytes per second
            byte_rate = int.from_bytes(head[pos + 16:pos + 20], "little")
        elif cid == b"data":
            if byte_rate <= 0:
                break
            # the samples sent, not the header's size (streamed WAVs say 0 or 0xFFFFFFFF there)
            seconds = max(0, len(data) * 3 / 4 - pos - 8) / byte_rate
            return int(seconds * AUDIO_TOKENS_PER_S) + 1
        pos += 8 + size + (size & 1)
    return AUDIO_TOKENS


def attachment_adjustment(body, chars_per_token: float, refs: list | None = None) -> int:
    """Characters to add to (or take off) a request's length so that length / chars_per_token estimates attached
    images, documents and audio the way they're billed. Raw length alone counts a 3 MB base64 screenshot as ~860k
    tokens (billed ~1.6k), 30 s of WAV as ~366k (billed ~300), and a PDF sent by file id or URL as a few tokens.
    Text documents stay as they are. refs, a list: one item is appended for each document sent by file id or URL
    (counted at DOC_BY_REF_TOKENS, whatever its size): the reference's own text, file id or URL."""
    delta = 0.0

    def walk(x):
        nonlocal delta
        if isinstance(x, list):
            for v in x:
                walk(v)
            return
        if not isinstance(x, dict):
            return
        kind = x.get("type")
        if not isinstance(kind, str):       # e.g. a JSON schema's property named "type", or ["string", "null"]
            kind = None
        if kind in _IMAGE_BLOCKS or kind in _DOC_BLOCKS or kind in _AUDIO_BLOCKS:
            src = x.get("source") if isinstance(x.get("source"), dict) else {}
            if src.get("type") in ("text", "content"):      # an Anthropic text document: plain text, already counted
                walk(src)
                return
            strs = list(_strings({k: v for k, v in x.items() if k != "type"}))
            if kind in _IMAGE_BLOCKS:
                tokens_ = IMAGE_TOKENS
            elif kind in _AUDIO_BLOCKS:
                tokens_ = _audio_tokens(strs)
            else:
                # the file's bytes when sent inline (a data: URL, Anthropic's base64 source), however small: a
                # 300-byte CSV counted as a 25k-token file by reference
                inline = src.get("data") if src.get("type") == "base64" else None
                big = [s for s in strs if len(s) > 1000 or s.startswith("data:") or s is inline]
                pages = sum(_pdf_pages(s) for s in big)
                tokens_ = (pages * PDF_PAGE_TOKENS if pages
                           else sum(len(s) * 3 / 4 for s in big) / chars_per_token if big     # not a PDF: decoded text
                           else DOC_BY_REF_TOKENS)
                if not (pages or big) and refs is not None:
                    # the reference itself (file id or URL), so a burst sending the same unsized document can be
                    # told apart from one sending different ones (audit F-015)
                    refs.append("|".join(sorted(str(s) for s in strs))[:512])
            delta += tokens_ * chars_per_token - sum(len(s) for s in strs)
            return
        for k, v in x.items():
            # tool definitions, schemas and a tool call's own arguments aren't attachments, whatever "type" they hold
            if k in _NOT_CONTENT or (k == "input" and kind in ("tool_use", "server_tool_use", "mcp_tool_use")):
                continue
            walk(v)
    try:
        walk(body)
    except RecursionError:      # absurdly deep nesting: an estimate must never fail a request
        return 0
    return int(delta)


_NOT_CONTENT = {"tools", "functions", "input_schema", "parameters", "response_format", "text_format",
                "tool_choice", "arguments", "metadata", "schema"}


# --------------------------------------------------------------- responses

def count(v) -> int:
    """A token count as a whole number of 0 or more: a number, or a number sent as a string ("50", which some
    compatible servers send); anything else is 0 (audit F-006: a string count made the OpenAI and Responses
    readers raise, so a chat answer was estimated and a pass-through logged 0; Google's read it as 0)."""
    if isinstance(v, bool):
        return 0
    if isinstance(v, int):
        return max(0, v)
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _obj(v) -> dict:
    return v if isinstance(v, dict) else {}


def usage_from_response(resp: dict, fmt: str, sent: str | None = None) -> Usage:
    """`sent`: the model the request asked for (prices an Anthropic fallback attempt that doesn't name its own)."""
    u = resp.get("usage") or {}   # a usage that isn't an object still raises: an odd answer (a routed one is rejected)
    if fmt == OPENAI:
        prompt = count(u.get("prompt_tokens"))
        details = _obj(u.get("prompt_tokens_details"))
        cached = count(details.get("cached_tokens"))
        # tokens written to the cache (GPT-5.6 and later bill them at 1.25x input; Chat Completions offers only the
        # "30m" TTL, so no split): read as part of prompt_tokens, as the Responses API's input_tokens is
        written = count(details.get("cache_write_tokens"))
        tier = resp.get("service_tier")     # the tier that served it ("priority" is billed higher: pricing.py)
        return Usage(input=max(0, prompt - cached - written), cache_read=cached, cache_write=written,
                     output=count(u.get("completion_tokens")),
                     service_tier=tier if isinstance(tier, str) else "")
    # A refusal fallback (Anthropic `fallbacks`) re-runs a declined request on another model inside the same
    # call: top-level usage then covers only the attempt that produced the answer, usage.iterations every
    # attempt, each billed at its own model's rates (Claude API reference cached 2026-09-25). The reference
    # doesn't list an iterations entry's fields: assumed to be usage-shaped, with "type" ("fallback_message"
    # when a fallback model ran) and maybe "model". Unverified against a real answer. Counting every attempt (one
    # without its own speed taking the answer's) errs high, the right side for a usage limit.
    its = u.get("iterations") if isinstance(u.get("iterations"), list) else []
    its = [e for e in its if isinstance(e, dict) and any(k in e for k in _TOKEN_KEYS)]
    if len(its) > 1:
        served = answering_model(resp)
        attempts = tuple((e.get("model") if isinstance(e.get("model"), str) and e.get("model")
                          else served if e.get("type") == "fallback_message" else sent or served or "",
                          _anthropic_usage(e, u.get("speed"))) for e in its)
        total = Usage()
        for _, a in attempts:
            total += a
        total.attempts = attempts
        total.web_searches = max(total.web_searches, _anthropic_usage(u).web_searches)
        return total
    return _anthropic_usage(u)


def answering_model(resp: dict) -> str | None:
    """The model that produced an Anthropic answer: the last refusal-fallback switch's `to` model (a mid-stream
    decline keeps the partial, and message_start, sent before it, names the requested model), else `model`."""
    content = resp.get("content") if isinstance(resp, dict) else None
    for block in reversed(content if isinstance(content, list) else []):
        if isinstance(block, dict) and block.get("type") == "fallback":
            m = (block.get("to") or {}).get("model") if isinstance(block.get("to"), dict) else None
            if isinstance(m, str) and m:
                return m
    m = resp.get("model") if isinstance(resp, dict) else None
    return m if isinstance(m, str) and m else None


_TOKEN_KEYS = ("input_tokens", "output_tokens", "cache_read_input_tokens", "cache_creation_input_tokens")


def _anthropic_usage(u: dict, speed: str | None = None) -> Usage:
    stu = _obj(u.get("server_tool_use"))
    return Usage(web_searches=count(stu.get("web_search_requests")),
                 input=count(u.get("input_tokens")),
                 cache_read=count(u.get("cache_read_input_tokens")),
                 cache_write=count(u.get("cache_creation_input_tokens")),
                 cache_write_1h=count(_obj(u.get("cache_creation")).get("ephemeral_1h_input_tokens")),
                 output=count(u.get("output_tokens")), fast=(u.get("speed") or speed) == "fast")


def response_calls(resp: dict, fmt: str) -> tuple[list[tuple[str, str]], str]:
    """(tool calls as (name, json-args), text) from a full response."""
    calls, text = [], ""
    # an answer of an odd shape (choices or content that isn't a list of objects) has no calls or text to find here:
    # it reaches the agent as it came; before, it was a Warden 500 "internal error" (fuzzed, Oct 15)
    if fmt == OPENAI:
        choices = resp.get("choices")
        first = choices[0] if isinstance(choices, list) and choices else {}
        msg = first.get("message") if isinstance(first, dict) else None
        msg = msg if isinstance(msg, dict) else {}
        text = msg.get("content") or ""
        tcs = msg.get("tool_calls")
        for tc in tcs if isinstance(tcs, list) else []:
            fn = tc.get("function") if isinstance(tc, dict) and isinstance(tc.get("function"), dict) else {}
            calls.append((fn.get("name", ""), fn.get("arguments", "")))
    else:
        content = resp.get("content")
        for b in content if isinstance(content, list) else []:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                text += b["text"] if isinstance(b.get("text"), str) else ""
            elif b.get("type") == "tool_use":
                calls.append((b.get("name", ""), json.dumps(b.get("input"))))
    return calls, text


def _pieces(s: str, n: int = 24) -> Iterator[str]:
    for i in range(0, len(s), n):
        yield s[i:i + n]


def _sse(data: dict, event: str | None = None) -> bytes:
    head = f"event: {event}\n" if event else ""
    return (head + "data: " + json.dumps(data, separators=(",", ":")) + "\n\n").encode()


_OPENAI_REPLAYED = {"role", "content", "refusal", "tool_calls"}     # message fields openai_sse streams piece by piece
_OPENAI_REASONING = ("reasoning_content", "reasoning")              # streamed before the text by the servers that send them


def _msg_extras(msg: dict) -> dict:
    # empty ones carry nothing: OpenAI sends "annotations": [] and "audio": null on every plain answer
    return {k: v for k, v in msg.items() if k not in _OPENAI_REPLAYED and v not in (None, "", [], {})}


def openai_extras(resp: dict) -> dict:
    """Message fields of a whole Chat Completions answer that openai_sse sends as one delta rather than in pieces
    (annotations, audio, reasoning_content / reasoning, a legacy function_call, ...), by field name; first choice
    that has any. The stream reader marks such deltas incomplete, so they're never cached from a stream either."""
    choices = resp.get("choices")
    for choice in choices if isinstance(choices, list) else ():
        msg = choice.get("message") if isinstance(choice, dict) else None
        if isinstance(msg, dict) and _msg_extras(msg):
            return _msg_extras(msg)
    return {}


def openai_sse(resp: dict, include_usage: bool) -> list[bytes]:
    base = {"id": resp.get("id"), "object": "chat.completion.chunk",
            "created": resp.get("created", int(time.time())), "model": resp.get("model")}
    if isinstance(resp.get("service_tier"), str):
        base["service_tier"] = resp["service_tier"]
    out = []
    for n, choice in enumerate(resp.get("choices") or [{}]):   # every choice (n > 1), each under its own index
        idx = choice.get("index", n)
        msg = choice.get("message") or {}

        def chunk(delta: dict, finish=None, **extra) -> bytes:
            return _sse(dict(base, choices=[{"index": idx, "delta": delta, "finish_reason": finish, **extra}]))

        out.append(chunk({"role": "assistant", "content": ""}))
        # Other message fields (a routed answer to a streaming client: reasoning text, web-search annotations,
        # audio, ...) go whole in one delta each, which clients merge like any other: simpler than splitting each
        # field the way its provider would, and nothing is lost. Cached answers never have them (_cache_store).
        extra = _msg_extras(msg)
        for k in _OPENAI_REASONING:
            if k in extra:
                out.append(chunk({k: extra.pop(k)}))
        for p in _pieces(msg.get("content") or ""):
            out.append(chunk({"content": p}))
        if msg.get("refusal"):
            out.append(chunk({"refusal": msg["refusal"]}))
        if extra:
            out.append(chunk(extra))
        for i, tc in enumerate(msg.get("tool_calls") or []):
            fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
            out.append(chunk({"tool_calls": [{"index": i, "id": tc.get("id"), "type": "function",
                                              "function": {"name": fn.get("name"), "arguments": ""}}]}))
            for p in _pieces(fn.get("arguments") or ""):
                out.append(chunk({"tool_calls": [{"index": i, "function": {"arguments": p}}]}))
        if choice.get("logprobs"):   # all at once; clients append each chunk's lists
            out.append(chunk({}, logprobs=choice["logprobs"]))
        out.append(chunk({}, choice.get("finish_reason") or "stop"))
    if include_usage:
        out.append(_sse(dict(base, choices=[], usage=resp.get("usage"))))
    out.append(b"data: [DONE]\n\n")
    return out


def anthropic_sse(resp: dict) -> list[bytes]:
    usage = dict(resp.get("usage") or {})
    # every usage field the answer had (cache_creation's 5m/1h split, server_tool_use, service_tier, ...)
    start_usage = {**{k: 0 for k in ("input_tokens", "cache_creation_input_tokens", "cache_read_input_tokens")},
                   **usage, "output_tokens": 1}
    msg = {k: resp.get(k) for k in ("id", "type", "role", "model")}
    msg.update(content=[], stop_reason=None, stop_sequence=None, usage=start_usage)
    out = [_sse({"type": "message_start", "message": msg}, "message_start")]
    for i, b in enumerate(resp.get("content") or []):
        if b.get("type") == "text":
            start = {"type": "text", "text": ""}
            if "citations" in b:
                start["citations"] = []
            out.append(_sse({"type": "content_block_start", "index": i,
                             "content_block": start}, "content_block_start"))
            for p in _pieces(b.get("text", "")):
                out.append(_sse({"type": "content_block_delta", "index": i,
                                 "delta": {"type": "text_delta", "text": p}}, "content_block_delta"))
            for c in b.get("citations") or []:
                out.append(_sse({"type": "content_block_delta", "index": i,
                                 "delta": {"type": "citations_delta", "citation": c}}, "content_block_delta"))
        elif b.get("type") == "tool_use":
            out.append(_sse({"type": "content_block_start", "index": i,
                             "content_block": {"type": "tool_use", "id": b.get("id"),
                                               "name": b.get("name"), "input": {}}},
                            "content_block_start"))
            for p in _pieces(json.dumps(b.get("input"))):
                out.append(_sse({"type": "content_block_delta", "index": i,
                                 "delta": {"type": "input_json_delta", "partial_json": p}},
                                "content_block_delta"))
        elif b.get("type") == "thinking":
            out.append(_sse({"type": "content_block_start", "index": i,
                             "content_block": {"type": "thinking", "thinking": ""}}, "content_block_start"))
            for p in _pieces(b.get("thinking", "")):
                out.append(_sse({"type": "content_block_delta", "index": i,
                                 "delta": {"type": "thinking_delta", "thinking": p}}, "content_block_delta"))
            out.append(_sse({"type": "content_block_delta", "index": i,
                             "delta": {"type": "signature_delta", "signature": b.get("signature", "")}},
                            "content_block_delta"))
        else:  # redacted_thinking and anything else: send the block whole
            out.append(_sse({"type": "content_block_start", "index": i, "content_block": b},
                            "content_block_start"))
        out.append(_sse({"type": "content_block_stop", "index": i}, "content_block_stop"))
    delta = {"stop_reason": resp.get("stop_reason"), "stop_sequence": resp.get("stop_sequence")}
    if resp.get("stop_details") is not None:     # e.g. a refusal's category; Claude Code reads it
        delta["stop_details"] = resp["stop_details"]
    out.append(_sse({"type": "message_delta", "delta": delta,
                     "usage": {**usage, "output_tokens": usage.get("output_tokens", 0)}}, "message_delta"))
    out.append(_sse({"type": "message_stop"}, "message_stop"))
    return out


def sse_from_response(resp: dict, fmt: str, include_usage: bool = True) -> list[bytes]:
    return openai_sse(resp, include_usage) if fmt == OPENAI else anthropic_sse(resp)


class SSEOverflow(ValueError):
    """An event grew past SSEParser.MAX_EVENT without ending: a broken or hostile upstream."""


class SSEParser:
    """Incremental SSE splitter. feed() returns complete events as
    (raw_bytes, data_str) pairs; raw_bytes can be forwarded unchanged."""

    MAX_EVENT = 32 * 2 ** 20   # well above any real event (a large image or tool input is a few MB)

    def __init__(self):
        self._buf = bytearray()
        self._scan = 0           # where to resume looking for a blank line (no rescans of a long event)
        self._after_cr = False   # the last chunk ended in CR: an LF starting the next one is the same line end
        self._first = True       # the stream's first event: a byte order mark in front of it isn't part of a field

    def feed(self, chunk: bytes) -> list[tuple[bytes, str]]:
        if self._after_cr and chunk.startswith(b"\n"):
            chunk, self._after_cr = chunk[1:], False   # that CR's line end is complete: a further LF is another
        if chunk:
            self._after_cr = chunk.endswith(b"\r")
        # SSE lines may end in CRLF, LF or CR
        self._buf += chunk.replace(b"\r\n", b"\n").replace(b"\r", b"\n")
        events = []
        start = 0
        while True:
            i = self._buf.find(b"\n\n", max(start, self._scan - 1))
            if i < 0:
                break
            events.append(self._read(bytes(self._buf[start:i + 2])))
            start, self._scan = i + 2, 0
        if start:
            del self._buf[:start]
        self._scan = len(self._buf)
        if len(self._buf) > self.MAX_EVENT:
            raise SSEOverflow(f"stream event over {self.MAX_EVENT // 2 ** 20} MB without an end")
        return events

    def flush(self) -> tuple[bytes, str] | None:
        """What's left when the stream ends: a last event the upstream didn't end with a blank line."""
        rest, self._buf, self._scan = bytes(self._buf), bytearray(), 0
        if not rest.strip(b"\n"):
            return None
        return self._read(rest.rstrip(b"\n") + b"\n\n")

    def _read(self, raw: bytes) -> tuple[bytes, str]:
        text = raw.decode("utf-8", "replace")
        if self._first:   # the SSE spec drops one leading BOM: "\ufeffdata: {...}" is a data line (the bytes pass on as they came)
            text, self._first = text.removeprefix("\ufeff"), False
        data = []
        for line in text.split("\n"):
            if line.startswith("data:"):
                data.append(line[5:].lstrip(" "))
        return raw, "\n".join(data)


def looks_like_sse(first: bytes) -> bool:
    """The first bytes of a streamed answer labelled as something else read as an event stream: a field line (any
    the SSE spec defines, after one optional BOM) or a comment. Before, one starting with `id:`/`retry:` or a BOM was
    read whole at the end as an unparseable answer, its usage not counted."""
    return first.removeprefix(b"\xef\xbb\xbf").lstrip().startswith((b"event:", b"data:", b"id:", b"retry:", b":"))


class StreamEventError(ValueError):
    """A stream event that is valid JSON but not an object (a bare string such as "overloaded", null, a list):
    the provider's way of reporting an error, or a broken stream. The message is the provider's text, if any."""


class OpenAIAccumulator:
    def __init__(self):
        self.resp = {"id": None, "object": "chat.completion", "created": None, "model": None,
                     "choices": [{"index": 0, "message": {"role": "assistant", "content": None},
                                  "finish_reason": None}], "usage": None}
        self._text: list[str] = []
        self._calls: dict[int, dict] = {}
        self._args: dict[int, list[str]] = {}   # a call's argument pieces, joined in result(): adding each to a string
        # copied the whole so far every time (a 200 KB argument in small pieces took ~0.2 s, the event loop stalled)
        self.incomplete = False   # the stream had parts result() doesn't rebuild: not cached

    def add(self, data: str) -> dict | None:
        """Consume one event's data; returns the parsed chunk (or None)."""
        if not data or data == "[DONE]":
            return None
        c = json.loads(data)
        if not isinstance(c, dict):     # e.g. data: "overloaded" from a compatible server
            raise StreamEventError(c if isinstance(c, str) and c else f"stream event is not an object: {data[:80]}")
        for k in ("id", "created", "model", "system_fingerprint", "service_tier"):
            if c.get(k) is not None:
                self.resp[k] = c[k]
        if c.get("usage"):
            self.resp["usage"] = c["usage"]
        for ch in c.get("choices") or []:
            if not isinstance(ch, dict):
                continue
            d = ch.get("delta") if isinstance(ch.get("delta"), dict) else {}
            if ch.get("index", 0) != 0 or ch.get("logprobs") is not None \
                    or any(v is not None for k, v in d.items() if k not in ("role", "content", "tool_calls")):
                self.incomplete = True   # n > 1, logprobs, refusal, reasoning text, ...
            if isinstance(d.get("content"), str) and d["content"]:
                self._text.append(d["content"])
            for tc in d.get("tool_calls") or []:
                if not isinstance(tc, dict):
                    continue
                i = tc.get("index")
                if i is None:   # a compatible server that sends each call whole, without an index: a new id is a new call
                    i = max(self._calls, default=0)
                    if tc.get("id") and self._calls.get(i, {}).get("id") not in (None, tc["id"]):
                        i += 1
                if not isinstance(i, int):   # "1", [0]: not a slot result() can sort; counted, not rebuilt
                    self.incomplete = True
                    continue
                slot = self._calls.setdefault(i,
                                              {"id": None, "type": "function",
                                               "function": {"name": "", "arguments": ""}})
                if tc.get("id"):
                    slot["id"] = tc["id"]
                fn = tc.get("function") if isinstance(tc.get("function"), dict) else {}
                if isinstance(fn.get("name"), str):
                    slot["function"]["name"] += fn["name"]
                if isinstance(fn.get("arguments"), str):
                    self._args.setdefault(i, []).append(fn["arguments"])
            if ch.get("finish_reason"):
                self.resp["choices"][0]["finish_reason"] = ch["finish_reason"]
        return c

    def result(self) -> dict:
        msg = self.resp["choices"][0]["message"]
        msg["content"] = "".join(self._text) or None
        for i, pieces in self._args.items():
            self._calls[i]["function"]["arguments"] = "".join(pieces)
        if self._calls:
            msg["tool_calls"] = [self._calls[i] for i in sorted(self._calls)]
        if self.incomplete:
            self.resp["_gw_incomplete"] = True
        return self.resp


_DELTA_FIELD = {"text_delta": "text", "thinking_delta": "thinking", "signature_delta": "signature"}


class AnthropicAccumulator:
    def __init__(self):
        self.resp: dict = {}
        self._blocks: dict[int, dict] = {}
        self._json: dict[int, list[str]] = {}
        # a block's text, thinking and signature pieces, joined in result(): adding each to a string copied the
        # whole so far every time, so a long answer took quadratic time on the event loop (32,000 deltas: 1.4 s)
        self._parts: dict[tuple[int, str], list[str]] = {}
        self.incomplete = False   # the stream had parts result() doesn't rebuild: not cached

    def add(self, data: str) -> dict | None:
        if not data:
            return None
        e = json.loads(data)
        if not isinstance(e, dict):
            raise StreamEventError(e if isinstance(e, str) and e else f"stream event is not an object: {data[:80]}")
        t = e.get("type")
        if t == "message_start":
            self.resp = dict(e["message"])
            self.resp["usage"] = dict(self.resp.get("usage") or {})
        elif t == "content_block_start":
            if not isinstance(e["index"], (int, float)):   # null or "x": result() couldn't order the blocks (a 500)
                raise TypeError("index is not a number")
            self._blocks[e["index"]] = dict(e["content_block"])
            for k in ("text", "thinking", "signature"):
                self._parts.pop((e["index"], k), None)
        elif t == "content_block_delta":
            d = e["delta"]
            b = self._blocks[e["index"]]
            k = _DELTA_FIELD.get(d.get("type"))
            if k:
                piece = d.get(k, "")
                if not isinstance(piece, str) or not isinstance(b.get(k, ""), str):
                    raise TypeError(f"{k} is not a string")    # as adding it to the text did
                self._parts.setdefault((e["index"], k), [b.get(k, "")]).append(piece)
            elif d.get("type") == "input_json_delta":
                piece = d.get("partial_json", "")
                if not isinstance(piece, str):   # else result() failed on it: the stream was cut as a Warden 500
                    raise TypeError("partial_json is not a string")
                self._json.setdefault(e["index"], []).append(piece)
            else:
                self.incomplete = True   # e.g. citations_delta
        elif t == "message_delta":
            self.resp.update(e.get("delta") or {})   # stop_reason, stop_sequence
            for k, v in (e.get("usage") or {}).items():
                if v is not None:   # cumulative counts; null means "not reported here"
                    self.resp["usage"][k] = v
        return e

    def result(self) -> dict:
        content = []
        for (i, k), pieces in self._parts.items():
            if i in self._blocks:
                self._blocks[i][k] = "".join(pieces)
        for i in sorted(self._blocks):
            b = self._blocks[i]
            if i in self._json or b.get("type") == "tool_use":   # also server_tool_use, mcp_tool_use
                raw = "".join(self._json.get(i, []))
                try:
                    b["input"] = json.loads(raw) if raw else b.get("input", {})
                except ValueError:
                    b["input"], self.incomplete = {}, True
            content.append(b)
        self.resp["content"] = content
        if self.incomplete:
            self.resp["_gw_incomplete"] = True
        return self.resp


def accumulator(fmt: str):
    return OpenAIAccumulator() if fmt == OPENAI else AnthropicAccumulator()
