# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Google's Gemini API format (generateContent), for Gemini CLI: routes, model and streaming from the URL, the key
header or `key=` query (auth_query_names; never forwarded, the engine strips it), the loop stop's view, usage, calls
and stop reasons, the stream reader and replay. docs/design-google-adapter.md. Not yet run with Gemini CLI itself or
a real Google key.
Field names are from ai.google.dev/api/generate-content (read 2026-10-29); the key header from Google's Node SDK
(googleapis/js-genai src/node/_node_auth.ts: `x-goog-api-key`), which Gemini CLI uses."""
import json
import re
from urllib.parse import parse_qsl, urlencode

from ..formats import StreamEventError, count
from ..pricing import Usage
from .base import Adapter

GOOGLE = "google"
# The stable /v1 and the preview /v1alpha serve the same calls as /v1beta (Google's SDKs take the version as an
# option): each is a chat call, sent on under the version the agent asked for. Before, a /v1 call went out as a
# pass-through: no model policy, no loop stop, logged with no tokens
VERSIONS = ("v1", "v1beta", "v1alpha")
_CHAT = re.compile(r"/(v1|v1beta|v1alpha)/models/([^/:?]+):(generateContent|streamGenerateContent)$")
_VERSION_KEY = "_gw_api_version"   # the URL's version, kept in the body the engine reads; never sent
_ALT = ("alt", "$alt")              # the answer's form; Google reads both spellings
# the Batch API (ai.google.dev/api/batch-api, read 2026-10-31): jobs run and are billed later, on the URL's model
_BATCH = re.compile(r"/(v1|v1beta|v1alpha)/models/[^/:?]+:(batchGenerateContent|asyncBatchEmbedContent)$",
                    re.IGNORECASE)   # as the allowed-paths check (gw/providers/paths.py)
_DONE = {"STOP", "MAX_TOKENS"}     # the provider's own ends; SAFETY, RECITATION, ... end the answer too (ended())


def _list(v) -> list:
    return v if isinstance(v, list) else []


def _dict(v) -> dict:
    return v if isinstance(v, dict) else {}


def _int(v) -> int:
    # a count sent as a string ("50") is read, as in the other formats (audit F-006: it was 0)
    return count(v)


def _first(resp: dict) -> dict:
    return _dict((_list(resp.get("candidates")) or [{}])[0])


def _parts(resp: dict) -> list:
    return [p for p in _list(_dict(_first(resp).get("content")).get("parts")) if isinstance(p, dict)]


_PART_KEYS = {"text", "thought", "functionCall", "thoughtSignature"}   # what the stream reader rebuilds
_CANDIDATE_KEYS = {"content", "finishReason", "index", "safetyRatings", "finishMessage"}


class GoogleAccumulator:
    """A streamed answer (`streamGenerateContent?alt=sse`: each event a whole GenerateContentResponse with the next
    parts) rebuilt as the one generateContent answer it stands for. Text pieces in a row are joined (thinking and
    answer text apart); a part with a thought signature stays its own part, so the signature keeps its place;
    calls come whole. usageMetadata: the last one sent (the totals so far)."""

    def __init__(self):
        self.resp: dict = {"candidates": [{"content": {"role": "model", "parts": []}, "index": 0}]}
        self._parts: list[dict] = []
        self.incomplete = False   # the stream had parts result() doesn't rebuild: not cached

    def add(self, data: str) -> dict | None:
        if not data:
            return None
        c = json.loads(data)
        if not isinstance(c, dict):
            raise StreamEventError(c if isinstance(c, str) and c else f"stream event is not an object: {data[:80]}")
        for k in ("modelVersion", "responseId", "usageMetadata", "promptFeedback"):
            if c.get(k) is not None:
                self.resp[k] = c[k]
        cands = _list(c.get("candidates"))
        if len(cands) > 1:
            self.incomplete = True      # several candidates: counted, not rebuilt
        for cand in cands[:1]:
            cand = _dict(cand)
            if set(cand) - _CANDIDATE_KEYS or cand.get("index", 0) != 0:
                self.incomplete = True  # citations, grounding, logprobs, ...
            out = self.resp["candidates"][0]
            for k in ("finishReason", "safetyRatings", "finishMessage"):
                if cand.get(k) is not None:
                    out[k] = cand[k]
            for p in _list(_dict(cand.get("content")).get("parts")):
                if not isinstance(p, dict):
                    continue
                if set(p) - _PART_KEYS:
                    self.incomplete = True   # images, code execution, ...: passed on, kept as they came
                    self._parts.append(dict(p))
                    continue
                last = self._parts[-1] if self._parts else None
                if (isinstance(p.get("text"), str) and "thoughtSignature" not in p and last is not None
                        and set(last) <= {"text", "thought"} and isinstance(last.get("text"), str)
                        and bool(last.get("thought")) == bool(p.get("thought"))):
                    last["text"] += p["text"]
                else:
                    self._parts.append(dict(p))
        return c

    def result(self) -> dict:
        self.resp["candidates"][0]["content"]["parts"] = self._parts
        if self.incomplete:
            self.resp["_gw_incomplete"] = True
        return self.resp


class GoogleAdapter(Adapter):
    fmt = GOOGLE
    path = "/v1beta/models/-:generateContent"     # never called as such: the model is in the URL (routes)
    routes = tuple(f"/{v}/models/{{model}}:{m}" for v in VERSIONS for m in ("generateContent", "streamGenerateContent"))
    models_path = "/v1beta/models"
    view_fmt = "openai"      # chat_view gives Chat Completions-style messages, which the rules read
    auth_header_names = ("x-goog-api-key",)
    auth_query_names = ("key",)       # the docs' curl examples; Gemini CLI (Google's Node SDK) uses the header

    def set_answer_limit(self, body: dict, tokens: int) -> bool:
        gc = body.setdefault("generationConfig", {})
        if not isinstance(gc, dict) or gc.get("maxOutputTokens") is not None:
            return False
        gc["maxOutputTokens"] = tokens
        return True

    def matches(self, path: str) -> bool:
        return bool(_CHAT.search(path))

    def is_batch(self, path: str) -> bool:
        return bool(_BATCH.search(path))

    def from_request(self, path: str, body: dict) -> dict:
        m = _CHAT.search(path)
        if not m:
            return body
        return {**body, "model": m.group(2), "stream": m.group(3) == "streamGenerateContent", _VERSION_KEY: m.group(1)}

    def to_upstream(self, body: dict) -> tuple[str, dict]:
        out = {k: v for k, v in body.items() if k not in ("model", "stream", "stream_options", _VERSION_KEY)}
        method = "streamGenerateContent" if body.get("stream") else "generateContent"
        version = body.get(_VERSION_KEY) if body.get(_VERSION_KEY) in VERSIONS else "v1beta"
        return f"/{version}/models/{body.get('model')}:{method}", out

    def upstream_query(self, query: str, body: dict) -> str:
        """`alt=sse` on a stream, which Warden reads as events (without it Google sends one JSON array); a `$alt`
        (Google's other spelling of the same parameter) is taken out with any `alt`. The engine has already taken out
        a `key=` the provider mustn't get (strip_query_credentials)."""
        if not body.get("stream"):
            return query
        return urlencode([(k, v) for k, v in parse_qsl(query, keep_blank_values=True) if k not in _ALT]
                         + [("alt", "sse")])

    def query_refusal(self, query: str, body: dict) -> str | None:
        """The answer's form, `alt` (or `$alt`) in the query, when Warden couldn't read it, so the call would be
        paid for but neither counted nor checked. A stream asked for without `alt=sse` expects Google's other
        stream form, one JSON array: Warden reads and passes on events only (upstream_query always asks for them),
        so such an agent would get an answer it can't read. A generateContent call asking for anything but JSON
        (`alt=sse`, `alt=proto`) came back to the agent as asked but was logged with 0 tokens and charged to no
        budget. Both refused before anything is sent. Google's own SDKs (and Gemini CLI) send `alt=sse` on streams
        and no `alt` otherwise."""
        alts = [v.strip().lower() for k, v in parse_qsl(query, keep_blank_values=True) if k in _ALT]
        if body.get("stream"):
            if alts and alts[-1] == "sse":
                return None
            return ("Gorilla Warden passes Gemini streams on as server-sent events only: add alt=sse to the "
                    "streamGenerateContent address (Google's SDKs and Gemini CLI do), or use generateContent.")
        odd = next((v for v in alts if v != "json" and not v.startswith("json;")), None)
        if odd is None:
            return None
        return (f"Gorilla Warden reads generateContent answers as JSON only, so alt={odd[:20]} can't be metered: "
                "remove alt from the address, or use streamGenerateContent with alt=sse.")

    def address_probe(self) -> tuple[str, dict, dict]:
        # token counting is free (ai.google.dev/api/tokens); without a key Google answers 401/403
        return ("/v1beta/models/gemini-2.5-flash:countTokens",
                {"contents": [{"role": "user", "parts": [{"text": "test"}]}]}, {})

    def credential(self, headers) -> str:
        return (headers.get("x-goog-api-key") or "").strip()

    def raw_credential(self, headers) -> str:
        return headers.get("x-goog-api-key", "")

    def claims(self, headers) -> bool:
        return "x-goog-api-key" in {k.lower() for k in headers}

    def auth_headers(self, key: str) -> dict:
        return {"x-goog-api-key": key}

    def chat_view(self, body: dict) -> dict:
        """contents[] as Chat Completions-style messages. Google pairs a functionResponse with its functionCall by
        `id` when the API sends one, else by name and order; here a call without an id gets a stable one from its
        place in the history (the history is sent again unchanged each turn)."""
        msgs, pending = [], []
        sys_parts = _list(_dict(body.get("systemInstruction")).get("parts"))
        system = "".join(p["text"] for p in sys_parts if isinstance(p, dict) and isinstance(p.get("text"), str))
        if system:
            msgs.append({"role": "system", "content": system})
        for t, c in enumerate(_list(body.get("contents"))):
            c = _dict(c)
            role = "assistant" if c.get("role") == "model" else "user"
            text, other, calls = "", [], []
            for i, p in enumerate(_list(c.get("parts"))):
                if not isinstance(p, dict) or p.get("thought"):
                    continue
                if isinstance(p.get("functionCall"), dict):
                    fc = p["functionCall"]
                    cid = str(fc.get("id") or f"call-{t}-{i}")
                    pending.append((str(fc.get("name", "")), cid))
                    calls.append({"id": cid, "type": "function", "function": {
                        "name": str(fc.get("name", "")), "arguments": json.dumps(fc.get("args"), sort_keys=True)}})
                elif isinstance(p.get("functionResponse"), dict):
                    fr = p["functionResponse"]
                    name, cid = str(fr.get("name", "")), fr.get("id")
                    if not cid:
                        cid = next((k for n, k in pending if n == name), f"result-{t}-{i}")
                    pending = [(n, k) for n, k in pending if k != cid]
                    msgs.append({"role": "tool", "tool_call_id": str(cid),
                                 "content": json.dumps(fr.get("response"), sort_keys=True)})
                elif isinstance(p.get("text"), str):
                    text += p["text"]
                else:   # images, files, code results: kept whole, so two different ones don't look alike
                    other.append(p)
            if text or other or calls:
                m = {"role": role, "content": ([{"type": "text", "text": text}] if text else []) + other
                     if other else (text or None)}
                if calls:
                    m["tool_calls"] = calls
                msgs.append(m)
        tools = [{"type": "function", "function": {"name": d["name"]}}
                 for t in _list(body.get("tools")) for d in _list(_dict(t).get("functionDeclarations"))
                 if isinstance(d, dict) and d.get("name")]
        return {"model": body.get("model"), "messages": msgs, "tools": tools,
                "max_tokens": _dict(body.get("generationConfig")).get("maxOutputTokens"),
                # candidateCount answers are generated and billed, like n (post-audit review, Nov 3)
                "n": _dict(body.get("generationConfig")).get("candidateCount"), "stream": body.get("stream")}

    def answer_view(self, resp: dict) -> list:
        content = _first(resp).get("content")
        return self.chat_view({"contents": [content]})["messages"] if isinstance(content, dict) else []

    # ---------------------------------------------------------------- responses
    def error_body(self, etype: str, msg: str) -> dict:
        # Google's error shape: {"error": {"code": <http status>, "message": ..., "status": "INVALID_ARGUMENT"}}
        status = {"rate_limit_error": "RESOURCE_EXHAUSTED", "authentication_error": "UNAUTHENTICATED",
                  "permission_error": "PERMISSION_DENIED", "overloaded_error": "UNAVAILABLE",
                  "api_error": "INTERNAL"}.get(etype, "INVALID_ARGUMENT")
        code = {"RESOURCE_EXHAUSTED": 429, "UNAUTHENTICATED": 401, "PERMISSION_DENIED": 403, "UNAVAILABLE": 503,
                "INTERNAL": 500}.get(status, 400)
        return {"error": {"code": code, "message": msg, "status": status}}

    def usage(self, resp: dict, sent: str | None = None) -> Usage:
        u = _dict(resp.get("usageMetadata"))
        prompt, cached = _int(u.get("promptTokenCount")), _int(u.get("cachedContentTokenCount"))
        # the tool-use prompt is outside promptTokenCount (Google: total = prompt + tool-use prompt + thoughts + candidates)
        return Usage(input=max(0, prompt - cached) + _int(u.get("toolUsePromptTokenCount")), cache_read=min(cached, prompt),
                     output=_int(u.get("candidatesTokenCount")) + _int(u.get("thoughtsTokenCount")))

    def served_model(self, resp: dict, sent: str) -> str:
        v = resp.get("modelVersion")
        return v if isinstance(v, str) and v else sent

    def calls(self, resp: dict) -> tuple[list[tuple[str, str]], str]:
        calls, text = [], ""
        for p in _parts(resp):
            if isinstance(p.get("functionCall"), dict):
                fc = p["functionCall"]
                calls.append((str(fc.get("name", "")), json.dumps(fc.get("args"), sort_keys=True)))
            elif isinstance(p.get("text"), str) and not p.get("thought"):
                text += p["text"]
        return calls, text

    def has_answer(self, resp: dict) -> bool:
        calls, text = self.calls(resp)
        return bool(calls or text.strip())

    def finished(self, resp: dict) -> bool:
        return _first(resp).get("finishReason") in _DONE

    def ended(self, resp: dict) -> bool:
        r = _first(resp).get("finishReason")
        return isinstance(r, str) and r not in ("", "FINISH_REASON_UNSPECIFIED")

    def truncated(self, resp: dict) -> bool:
        return _first(resp).get("finishReason") == "MAX_TOKENS"

    def accumulator(self):
        return GoogleAccumulator()

    def sse(self, resp: dict, include_usage: bool = True) -> list[bytes]:
        """A whole answer as a Google event stream: one event holding all of it is a stream Google's clients read."""
        out = {k: v for k, v in resp.items() if not k.startswith("_gw") and (include_usage or k != "usageMetadata")}
        return [b"data: " + json.dumps(out).encode() + b"\n\n"]

    def replayable(self, resp: dict) -> bool:
        return not resp.get("_gw_incomplete")
