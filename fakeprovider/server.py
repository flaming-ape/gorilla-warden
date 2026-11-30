# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""FAKE AI PROVIDER - TEST ONLY.

Mimics the OpenAI Chat Completions and Anthropic Messages APIs (including
streaming), and Google's Gemini API through a translating front (google_front.py) so the proxy and replay harness can run at zero cost. It is not
a model. Its "answers" are driven by a <task-spec> block that the replay
harness puts in each job's first user message.

What it simulates:
  * Token counts (gw.tokens.count) and provider-style usage fields.
  * Provider prompt caching:
      - Anthropic: only at cache_control breakpoints, 5-minute TTL, 20-block
        lookback, per-model minimum prefix length, max 4 breakpoints.
      - OpenAI: automatic for prompts >= 1024 tokens, cached length rounded
        down to 128-token steps, 10-minute TTL.
    Caches are scoped per (API key, model), like real per-org caches.
  * Model quality: each model has a capability tier. Each job step has a
    difficulty. If tier < difficulty the model makes a wrong tool call or
    gives a final answer that misses half the required facts.
  * A billing ledger per API key (GET /_test/ledger), used by the harness as
    the independent "provider invoice".

Every response carries the header `X-Fake-Provider: TEST-ONLY`.
"""
import argparse
import asyncio
import hashlib
import json
import random
import re
import sys
import time
import uuid

from aiohttp import web

sys.path.insert(0, __file__.rsplit("/fakeprovider/", 1)[0])
from gw import tokens  # noqa: E402
from gw.formats import ANTHROPIC, OPENAI, sse_from_response, tool_steps  # noqa: E402
from gw.pricing import PRICES, Usage, cost  # noqa: E402
from fakeprovider import google_front  # noqa: E402

TIERS = {
    "claude-opus-5-5": 4, "claude-sonnet-5-5": 3, "claude-haiku-4-5": 2,
    "gpt-5": 3, "gpt-5-mini": 2, "gpt-5-nano": 1,
    # Google front (fakeprovider/google_front.py, an addition stated to initech, Oct 29): new names, no existing job uses them
    "gemini-2.5-pro": 3, "gemini-2.5-flash": 2, "gemini-2.5-flash-lite": 1,
    # xAI (an addition stated to initech, Oct 31): the Grok tests (harness/real_aider, real_grok_cli) ask for grok-4.3
    # through the xAI preset; before, the fake answered 404 "model not found". No existing job uses it
    "grok-4.3": 2,
}
ANTHROPIC_TTL = 300.0
OPENAI_TTL = 600.0
MSG_OVERHEAD = 3

SPEC_RE = re.compile(r"<task-spec>(.*?)</task-spec>", re.S)
FACT_RE = re.compile(r"FACT-[0-9a-f]{4}:[ \t]*[A-Za-z0-9_.=:/-]+")
WORDS = ("the and for with this that step next file code test run data will then "
         "check read line path call make sure plan look into note fix bug edit value "
         "list item need keep also what from have more some time case part when").split()

HEADERS = {"X-Fake-Provider": "TEST-ONLY"}


# ------------------------------------------------------------ prompt model

def _strip_cc(obj):
    if isinstance(obj, dict):
        return {k: _strip_cc(v) for k, v in obj.items() if k != "cache_control"}
    if isinstance(obj, list):
        return [_strip_cc(v) for v in obj]
    return obj


def _block_tokens(b) -> int:
    if isinstance(b, str):
        return tokens.count(b)
    t = b.get("type")
    if t == "text":
        return tokens.count(b.get("text", ""))
    if t == "tool_use":
        return tokens.count(b.get("name", "")) + tokens.count(json.dumps(b.get("input")))
    if t == "tool_result":
        c = b.get("content")
        if isinstance(c, list):
            return sum(_block_tokens(x) for x in c) + 2
        return tokens.count(c or "") + 2
    return tokens.count(json.dumps(b))


def segments(body: dict, fmt: str) -> list[tuple[str, int, bool]]:
    """Prompt as ordered segments: (canonical text, tokens, is_breakpoint)."""
    segs = []

    def add(obj, toks, bp=False):
        segs.append((json.dumps(_strip_cc(obj), sort_keys=True), toks, bp))

    if fmt == ANTHROPIC:
        for t in body.get("tools") or []:
            add(t, tokens.count(json.dumps(_strip_cc(t))), "cache_control" in t)
        system = body.get("system")
        if isinstance(system, str):
            add({"system": system}, tokens.count(system))
        elif isinstance(system, list):
            for b in system:
                add({"system": b}, _block_tokens(b), "cache_control" in b)
        for m in body.get("messages", []):
            c = m.get("content")
            blocks = [c] if isinstance(c, str) else (c or [])
            for i, b in enumerate(blocks):
                over = MSG_OVERHEAD if i == 0 else 0
                add({"role": m.get("role"), "b": b}, _block_tokens(b) + over,
                    isinstance(b, dict) and "cache_control" in b)
    else:
        for t in body.get("tools") or []:
            add(t, tokens.count(json.dumps(t)))
        for m in body.get("messages", []):
            toks = MSG_OVERHEAD + _block_tokens(m.get("content") or "") \
                if isinstance(m.get("content"), str) else MSG_OVERHEAD + sum(
                    _block_tokens(x) for x in (m.get("content") or []))
            for tc in m.get("tool_calls") or []:
                fn = tc.get("function", {})
                toks += tokens.count(fn.get("name", "")) + tokens.count(fn.get("arguments", ""))
            add(m, toks)
    return segs


class PromptCache:
    def __init__(self):
        self.entries: dict[tuple, float] = {}

    def _prune(self, now):
        if len(self.entries) > 200_000:
            self.entries = {k: v for k, v in self.entries.items() if v > now}

    def anthropic(self, org, model, segs, now, commit: bool = True) -> Usage:
        """commit=False: work out the usage without touching the cache (used to price a request
        against a rate limit before deciding whether to serve it)."""
        cum, hashes, h, total = [], [], hashlib.sha256(), 0
        for text, toks, _ in segs:
            h.update(text.encode())
            total += toks
            cum.append(total)
            hashes.append(h.copy().digest())
        bps = [i for i, s in enumerate(segs) if s[2]]
        read = 0
        if bps:
            cands = sorted({j for bp in bps for j in range(bp, max(-1, bp - 20), -1)}, reverse=True)
            for j in cands:
                k = (org, model, hashes[j])
                if self.entries.get(k, 0) > now:
                    read = cum[j]
                    if commit:
                        self.entries[k] = now + ANTHROPIC_TTL
                    break
        write = 0
        minimum = PRICES[model].min_cache_tokens
        for bp in bps:
            if cum[bp] >= minimum and cum[bp] > read:
                if commit:
                    self.entries[(org, model, hashes[bp])] = now + ANTHROPIC_TTL
                write = max(write, cum[bp] - read)
        self._prune(now)
        return Usage(input=total - read - write, cache_read=read, cache_write=write)

    def openai(self, org, model, segs, now) -> Usage:
        h, total, bounds = hashlib.sha256(), 0, []
        for text, toks, _ in segs:
            h.update(text.encode())
            total += toks
            if total >= 1024:
                bounds.append((total, h.copy().digest()))
        read = 0
        for toks, dg in reversed(bounds):
            if self.entries.get((org, model, dg), 0) > now:
                read = (toks // 128) * 128
                break
        for toks, dg in bounds:
            self.entries[(org, model, dg)] = now + OPENAI_TTL
        self._prune(now)
        return Usage(input=total - read, cache_read=read)


# ------------------------------------------------------------ rate limits
class RateLimiter:
    """Per-account limits metered like Anthropic documents them (platform.claude.com/docs/en/api/rate-limits,
    checked 2026-10-02): "The API uses the token bucket algorithm ... your capacity is continuously replenished
    up to your maximum limit, rather than being reset at fixed intervals." So each limit is a bucket holding
    one minute's allowance that refills at limit/60 per second. Tokens read from the prompt cache do not count
    towards the input-token limit (uncached input and cache writes do).
    (Until 2026-10-02 this used a sliding 60 s window: after a burst, nothing came back for a full minute.)
    Not modelled: the docs' note that limits "might be enforced over shorter time intervals"; the docs give
    no figures for it.
    Output tokens per minute (added 2026-10-03, the initech asked): the docs say OTPM is "evaluated in real time as
    output tokens are produced, counting only the actual tokens generated"; here a request is refused while
    the output bucket is empty, and each response's output tokens are taken from it once generated."""

    def __init__(self, rpm: int, itpm: int, otpm: int = 0):
        self.rpm, self.itpm, self.otpm = rpm, itpm, otpm
        self.state: dict[str, list] = {}     # org -> [requests left, input tokens left, last refill, output left]
        self.refused: dict[str, dict] = {}   # org -> {limit name: 429s}: which limit refused requests

    def _refill(self, org, now):
        st = self.state.setdefault(org, [float(self.rpm), float(self.itpm), now, float(self.otpm)])
        dt = max(0.0, now - st[2])
        st[0] = min(self.rpm, st[0] + dt * self.rpm / 60)
        st[1] = min(self.itpm, st[1] + dt * self.itpm / 60)
        st[3] = min(self.otpm, st[3] + dt * self.otpm / 60)
        st[2] = now
        return st

    def spend_output(self, org: str, tokens: int, now: float) -> None:
        if self.otpm:
            self._refill(org, now)[3] -= tokens

    def check(self, org: str, tokens: int, now: float) -> tuple[bool, float, dict]:
        st = self._refill(org, now)
        retry, why = 0.0, []
        if self.rpm and st[0] < 1:
            retry = (1 - st[0]) / (self.rpm / 60)
            why.append("requests")
        need = min(tokens, self.itpm)        # a request bigger than the whole bucket waits for a full bucket
        if self.itpm and st[1] < need:
            retry = max(retry, (need - st[1]) / (self.itpm / 60))
            why.append("input_tokens")
        if self.otpm and st[3] < 1:
            retry = max(retry, (1 - st[3]) / (self.otpm / 60))
            why.append("output_tokens")
        for w in why:
            r = self.refused.setdefault(org, {})
            r[w] = r.get(w, 0) + 1
        if not retry:
            if self.rpm:
                st[0] -= 1
            if self.itpm:
                st[1] -= tokens
        full_in = lambda left, lim: 0.0 if not lim else max(0.0, (lim - left) / (lim / 60))
        rfc = lambda secs: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(now + secs))
        headers = {"anthropic-ratelimit-requests-limit": str(self.rpm),
                   "anthropic-ratelimit-requests-remaining": str(max(0, int(st[0]))),
                   "anthropic-ratelimit-requests-reset": rfc(full_in(st[0], self.rpm)),
                   "anthropic-ratelimit-input-tokens-limit": str(self.itpm),
                   # rounded to the nearest thousand, as documented
                   "anthropic-ratelimit-input-tokens-remaining": str(max(0, int(round(st[1], -3)))),
                   "anthropic-ratelimit-input-tokens-reset": rfc(full_in(st[1], self.itpm))}
        if self.otpm:
            headers.update({"anthropic-ratelimit-output-tokens-limit": str(self.otpm),
                            "anthropic-ratelimit-output-tokens-remaining": str(max(0, int(round(st[3], -3)))),
                            "anthropic-ratelimit-output-tokens-reset": rfc(full_in(st[3], self.otpm))})
        if retry:
            headers["retry-after"] = str(max(1, int(retry + 0.999)))
            return False, retry, headers
        return True, 0.0, headers


# ------------------------------------------------------------------- brain

def _filler(seed: str, n: int) -> str:
    rng = random.Random(hashlib.sha256(seed.encode()).digest())
    return " ".join(rng.choice(WORDS) for _ in range(max(0, n))) + ("." if n else "")


def _texts_for_facts(body: dict, fmt: str) -> list[str]:
    out = []
    for m in body.get("messages", []):
        role, c = m.get("role"), m.get("content")
        if role == "assistant":
            continue
        if isinstance(c, str):
            out.append(SPEC_RE.sub("", c))
        elif isinstance(c, list):
            for b in c:
                if b.get("type") == "text":
                    out.append(SPEC_RE.sub("", b.get("text", "")))
                elif b.get("type") == "tool_result":
                    inner = b.get("content")
                    if isinstance(inner, str):
                        out.append(inner)
                    elif isinstance(inner, list):
                        out.extend(x.get("text", "") for x in inner if x.get("type") == "text")
    return out


def _first_user_text(body: dict) -> str:
    for m in body.get("messages", []):
        if m.get("role") == "user":
            c = m.get("content")
            if isinstance(c, str):
                return c
            return "".join(b.get("text", "") for b in c or [] if b.get("type") == "text")
    return ""


def _corrupt(args: dict) -> dict:
    bad = dict(args)
    for k, v in bad.items():
        if isinstance(v, str):
            bad[k] = v + "_v2"
            return bad
    bad["_guess"] = True
    return bad


def decide(body: dict, fmt: str, model: str) -> dict:
    """Return {'text': str, 'call': (name, args) | None}."""
    m = SPEC_RE.search(_first_user_text(body))
    if not m:
        return {"text": _filler("chat" + model, 40), "call": None}
    spec = json.loads(m.group(1))
    tier = TIERS[model]
    steps = tool_steps(body, fmt)
    job = spec.get("job", "")

    if spec.get("kind") == "chat":
        return {"text": _filler(job + str(len(steps)), spec.get("out_tokens", 100)), "call": None}

    if spec.get("kind") == "runaway":
        cyc = spec["cycle"][len(steps) % len(spec["cycle"])]
        return {"text": _filler(f"{job}:{len(steps)}", spec.get("think", 40)),
                "call": (cyc["tool"], cyc["args"])}

    plan = spec.get("steps", [])
    done = 0
    for s in steps:
        if done >= len(plan):
            break
        p = plan[done]
        if s.name == p["tool"] and s.args == p["args"] and not s.is_error and s.result is not None \
                and (not p.get("until") or p["until"] in s.result):
            done += 1
    if done < len(plan):
        p = plan[done]
        args = p["args"] if tier >= p.get("difficulty", 1) else _corrupt(p["args"])
        return {"text": _filler(f"{job}:step{done}", p.get("think", 50)), "call": (p["tool"], args)}

    facts = []
    for t in _texts_for_facts(body, fmt):
        for f in FACT_RE.findall(t):
            if f not in facts:
                facts.append(f)
    if tier < spec.get("final_difficulty", 1):
        facts = facts[: len(facts) // 2]
    text = _filler(f"{job}:final", spec.get("final_tokens", 200)) + "\n\nFindings:\n" + \
        "\n".join(f"- {f}" for f in facts)
    return {"text": text, "call": None}


# ------------------------------------------- Phase 2 dry-run additions
# Both are opt-in and do not change Phase 1 behaviour.

def scripted(body: dict, scripts: dict, header: str) -> dict:
    """Replay a reference solution: header 'task_id' plays its steps then its
    final answer; 'task_id:null' answers immediately without doing anything."""
    task, _, mode = header.partition(":")
    if mode == "null":
        return {"text": "I could not determine the answer.", "call": None}
    sc = scripts[task]
    step = sum(1 for m in body.get("messages", []) if m.get("role") == "assistant")
    if step < len(sc["steps"]):
        name, args = sc["steps"][step]
        return {"text": "Next I will use " + name + ".", "call": (name, args)}
    return {"text": sc["final"], "call": None}


def _canon_history(body: dict, upto: int) -> str:
    def blocks(c):
        return [{"type": "text", "text": c}] if isinstance(c, str) else c
    system = body.get("system")
    msgs = [{"role": m.get("role"), "content": blocks(m.get("content"))} for m in body.get("messages", [])[:upto]]
    return json.dumps(_strip_cc([blocks(system) if system else None, body.get("tools"), msgs]), sort_keys=True)


def thinking_signature(body: dict, model: str, upto: int) -> str:
    return f"fk:{model}:" + hashlib.sha256(_canon_history(body, upto).encode()).hexdigest()[:32]


def check_thinking(body: dict, model: str) -> str | None:
    """Like the real API's history check: a thinking block is only valid if
    everything before it is unchanged since it was produced."""
    for k, m in enumerate(body.get("messages", [])):
        if m.get("role") != "assistant" or not isinstance(m.get("content"), list):
            continue
        for b in m["content"]:
            sig = b.get("signature", "") if b.get("type") == "thinking" else ""
            if sig.startswith(f"fk:{model}:") and sig != thinking_signature(body, model, k):
                return (f"messages.{k}: thinking block signature does not match the conversation history; "
                        "earlier turns were edited")
    return None


# --------------------------------------------------------------- responses

def _truncate(text: str, max_tokens: int) -> str:
    words = text.split(" ")
    while words and tokens.count(" ".join(words)) > max_tokens:
        words = words[: max(0, len(words) - max(1, len(words) // 10))]
    return " ".join(words)


def build_response(body, fmt, model, decision, usage_in: Usage, call_seed: str) -> tuple[dict, Usage]:
    text, call = decision["text"], decision["call"]
    max_tokens = body.get("max_tokens") or body.get("max_completion_tokens") or 1 << 30
    call_json = json.dumps(call[1]) if call else ""
    out_tokens = tokens.count(text) + (tokens.count(call[0]) + tokens.count(call_json) if call else 0)
    truncated = out_tokens > max_tokens
    if truncated:
        text, call = _truncate(text, max_tokens), None
        out_tokens = tokens.count(text)
    usage = Usage(usage_in.input, usage_in.cache_read, usage_in.cache_write, out_tokens)
    cid = hashlib.sha256(call_seed.encode()).hexdigest()[:20]

    if fmt == OPENAI:
        msg = {"role": "assistant", "content": text or None}
        if call:
            msg["tool_calls"] = [{"id": "call_" + cid, "type": "function",
                                  "function": {"name": call[0], "arguments": call_json}}]
        finish = "length" if truncated else ("tool_calls" if call else "stop")
        resp = {"id": "chatcmpl-fake-" + uuid.uuid4().hex[:16], "object": "chat.completion",
                "created": int(time.time()), "model": model,
                "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
                "usage": {"prompt_tokens": usage.total_input, "completion_tokens": out_tokens,
                          "total_tokens": usage.total_input + out_tokens,
                          "prompt_tokens_details": {"cached_tokens": usage.cache_read}}}
    else:
        content = [{"type": "text", "text": text}] if text else []
        if call:
            content.append({"type": "tool_use", "id": "toolu_" + cid, "name": call[0], "input": call[1]})
        stop = "max_tokens" if truncated else ("tool_use" if call else "end_turn")
        resp = {"id": "msg_fake_" + uuid.uuid4().hex[:16], "type": "message", "role": "assistant",
                "model": model, "content": content, "stop_reason": stop, "stop_sequence": None,
                "usage": {"input_tokens": usage.input,
                          "cache_creation_input_tokens": usage.cache_write,
                          "cache_read_input_tokens": usage.cache_read,
                          "output_tokens": out_tokens}}
    return resp, usage


# ------------------------------------------------------------------ server

class FakeProvider:
    def __init__(self, ttft_ms: float, ms_per_token: float, scripts: dict | None = None,
                 emulate_thinking: bool = False, fast: bool = False, rpm: int = 0, itpm: int = 0, otpm: int = 0):
        self.fast = fast
        self.limiter = RateLimiter(rpm, itpm, otpm) if (rpm or itpm or otpm) else None
        self.scripts = scripts or {}
        self.emulate_thinking = emulate_thinking
        self.cache = PromptCache()
        self.ledger: dict[str, dict] = {}
        self.ttft = ttft_ms / 1000
        self.per_tok = ms_per_token / 1000

    @staticmethod
    def _key(request) -> str | None:
        auth = request.headers.get("Authorization", "")
        key = auth[7:] if auth.startswith("Bearer ") else request.headers.get("x-api-key", "")
        return key or None

    def _err(self, fmt, status, etype, msg):
        body = ({"error": {"message": msg, "type": etype, "code": None}} if fmt == OPENAI
                else {"type": "error", "error": {"type": etype, "message": msg}})
        return web.json_response(body, status=status, headers=HEADERS)

    async def handle(self, request: web.Request, fmt: str):
        key = self._key(request)
        if not key or not key.startswith("fake-"):
            return self._err(fmt, 401, "authentication_error",
                             "TEST-ONLY fake provider: use an API key starting with 'fake-'.")
        try:
            raw = await request.read()
            body = json.loads(raw)
        except ValueError:
            return self._err(fmt, 400, "invalid_request_error", "invalid JSON body")
        model = body.get("model")
        if model not in TIERS:
            return self._err(fmt, 404, "not_found_error", f"model not found: {model}")
        if fmt == ANTHROPIC and not body.get("max_tokens"):
            return self._err(fmt, 400, "invalid_request_error", "max_tokens: Field required")
        if self.fast:
            # Load-test mode: size-based token estimate, no cache simulation, no task brain, so the
            # fake provider is never the bottleneck when measuring Gorilla Warden at high volume.
            usage_in = Usage(input=len(raw) // 4)
            decision = {"text": _filler("load", 60), "call": None}
            resp, usage = build_response(body, fmt, model, decision, usage_in, "load")
            return await self._respond(request, body, fmt, resp, usage, model, key)
        segs = segments(body, fmt)
        if fmt == ANTHROPIC and sum(1 for s in segs if s[2]) > 4:
            return self._err(fmt, 400, "invalid_request_error",
                             "A maximum of 4 blocks with cache_control may be provided.")

        now = float(request.headers.get("X-Test-Clock") or time.time())
        org = hashlib.sha256(key.encode()).hexdigest()
        if self.limiter:
            if fmt == ANTHROPIC:
                peek = self.cache.anthropic(org, model, segs, now, commit=False)
                counted = peek.input + peek.cache_write          # cache reads don't count (Anthropic rule)
            else:
                counted = sum(seg[1] for seg in segs)
            ok, _, lh = self.limiter.check(org, counted, time.time())
            if not ok:
                msg = "This request would exceed your organization's rate limit. Please retry after the retry-after time."
                body429 = ({"type": "error", "error": {"type": "rate_limit_error", "message": msg}} if fmt == ANTHROPIC
                           else {"error": {"message": msg, "type": "rate_limit_error", "code": "rate_limit_exceeded"}})
                led = self.ledger.setdefault(org, {"requests": 0, "input": 0, "cache_read": 0, "cache_write": 0,
                                                    "output": 0, "cost_usd": 0.0, "by_model": {}})
                led["rate_limited"] = led.get("rate_limited", 0) + 1
                return web.json_response(body429, status=429, headers={**HEADERS, **lh})
            request["limit_headers"] = lh    # per request: concurrent requests must not share these
        usage_in = (self.cache.anthropic(org, model, segs, now) if fmt == ANTHROPIC
                    else self.cache.openai(org, model, segs, now))
        if self.emulate_thinking and fmt == ANTHROPIC:
            bad = check_thinking(body, model)
            if bad:
                return self._err(fmt, 400, "invalid_request_error", bad)
        script = request.headers.get("X-Fake-Script")
        decision = scripted(body, self.scripts, script) if script else decide(body, fmt, model)
        seed = f"{model}:{len(body.get('messages', []))}:{decision['call']}"
        resp, usage = build_response(body, fmt, model, decision, usage_in, seed)
        if self.limiter:
            self.limiter.spend_output(org, usage.output, time.time())
        if self.emulate_thinking and fmt == ANTHROPIC:
            resp["content"].insert(0, {"type": "thinking", "thinking": "",
                                       "signature": thinking_signature(body, model, len(body["messages"]))})

        return await self._respond(request, body, fmt, resp, usage, model, key)

    async def _respond(self, request, body, fmt, resp, usage, model, key):
        """Bill the request to the key's ledger, then answer (JSON or SSE) with simulated latency."""
        org = hashlib.sha256(key.encode()).hexdigest()
        led = self.ledger.setdefault(org, {"requests": 0, "input": 0, "cache_read": 0,
                                            "cache_write": 0, "output": 0, "cost_usd": 0.0,
                                            "by_model": {}})
        c = cost(model, usage)
        led["requests"] += 1
        for f in ("input", "cache_read", "cache_write", "output"):
            led[f] += getattr(usage, f)
        led["cost_usd"] += c
        bm = led["by_model"].setdefault(model, {"requests": 0, "cost_usd": 0.0})
        bm["requests"] += 1
        bm["cost_usd"] += c

        if not body.get("stream"):
            await asyncio.sleep(self.ttft + usage.output * self.per_tok)
            return web.json_response(resp, headers={**HEADERS, **request.get("limit_headers", {})})

        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        events = sse_from_response(resp, fmt, include_usage)
        sr = web.StreamResponse(headers={"Content-Type": "text/event-stream", **HEADERS, **request.get("limit_headers", {})})
        await sr.prepare(request)
        await asyncio.sleep(self.ttft)
        pace = usage.output * self.per_tok / max(1, len(events))
        for ev in events:
            await sr.write(ev)
            if pace:
                await asyncio.sleep(pace)
        await sr.write_eof()
        return sr

    async def echo(self, request):
        """TEST ONLY: report the path, query and header names a request arrived with."""
        return web.json_response({"path": request.path, "query": request.query_string,
                                  "headers": sorted(h.lower() for h in request.headers)}, headers=HEADERS)

    async def ledger_view(self, request):
        key = self._key(request)
        if not key or not key.startswith("fake-"):
            return web.json_response({"error": "fake- key required"}, status=401, headers=HEADERS)
        org = hashlib.sha256(key.encode()).hexdigest()
        led = dict(self.ledger.get(org, {"requests": 0, "cost_usd": 0.0}))
        if self.limiter:
            led["rate_limited_by"] = self.limiter.refused.get(org, {})
        return web.json_response(led, headers=HEADERS)


def make_app(ttft_ms=0.0, ms_per_token=0.0, scripts=None, emulate_thinking=False, fast=False,
             rpm=0, itpm=0, otpm=0) -> web.Application:
    fp = FakeProvider(ttft_ms, ms_per_token, scripts, emulate_thinking, fast, rpm, itpm, otpm)
    app = web.Application(client_max_size=64 * 1024 * 1024)
    async def openai(r):
        return await fp.handle(r, OPENAI)

    async def anthropic(r):
        return await fp.handle(r, ANTHROPIC)

    async def health(r):
        return web.json_response({"fake": "TEST-ONLY"}, headers=HEADERS)

    app.router.add_post("/v1/chat/completions", openai)
    app.router.add_post("/v1/messages", anthropic)
    app.router.add_get("/_test/ledger", fp.ledger_view)
    app.router.add_get("/_test/health", health)
    app.router.add_route("*", "/_test/echo", fp.echo)
    google_front.add_routes(app, TIERS)
    return app


def main():
    from gw.httpserver import raise_open_file_limit
    raise_open_file_limit()       # many agents at once: macOS starts programs at 256 open files (Nov 22)
    ap = argparse.ArgumentParser(description="FAKE AI provider (TEST ONLY)")
    ap.add_argument("--port", type=int, default=8791)
    ap.add_argument("--ttft-ms", type=float, default=0.0)
    ap.add_argument("--ms-per-token", type=float, default=0.0)
    ap.add_argument("--reuse-port", action="store_true")
    ap.add_argument("--scripts", help="JSON file of scripted task solutions (Phase 2 dry run)")
    ap.add_argument("--fast", action="store_true", help="load-test mode: size-based token estimate, canned reply")
    ap.add_argument("--rpm", type=int, default=0, help="rate limit: requests per minute per API key (0 = none)")
    ap.add_argument("--itpm", type=int, default=0, help="rate limit: input tokens per minute per API key (0 = none)")
    ap.add_argument("--otpm", type=int, default=0, help="rate limit: output tokens per minute per API key (0 = none)")
    ap.add_argument("--emulate-thinking", action="store_true",
                    help="return signed thinking blocks and reject edited history, like the real API")
    a = ap.parse_args()
    print(f"*** FAKE AI PROVIDER - TEST ONLY - 127.0.0.1:{a.port} - not a real model ***", flush=True)
    scripts = json.load(open(a.scripts)) if a.scripts else None
    web.run_app(make_app(a.ttft_ms, a.ms_per_token, scripts, a.emulate_thinking, a.fast, a.rpm, a.itpm, a.otpm), host="127.0.0.1", port=a.port,
                reuse_port=a.reuse_port, print=None, access_log=None)


if __name__ == "__main__":
    main()
