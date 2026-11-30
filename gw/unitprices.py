# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Prices of pass-through calls billed per item, per character or per minute (images, speech, transcription),
and token prices of the image, speech and transcription models (not in gw/pricing.py's table, which is for
chat and embedding models). Initech, Nov 2 (after the auditors saw images logged with 0 tokens at any size): count
them like chat rows, so they meet token and dollar limits.

Every figure was read on the provider's own page on 2026-11-02 (CHECKED); none was checked with a real key:
  - OpenAI: developers.openai.com/api/docs/pricing and the per-model pages developers.openai.com/api/docs/models/<id>
  - xAI: docs.x.ai/developers/pricing and docs.x.ai/developers/models/<id>
A model whose unit price the pages don't confirm has no row and stays unpriced (logged with priced = 0, as an
unpriced chat model is): dall-e-2 and dall-e-3 (removed from the API, no price shown), gpt-image-2's and
gpt-image-2.5-*'s per-image prices (the page points to a calculator; their token prices are below),
gpt-4o-mini-tts per minute (only token prices), the gpt-4o-*transcribe per-minute figures (published as
"estimated cost", not a price: their token prices are used), Gemini's image, speech and transcription models
(their calls are generateContent, priced as chat by gw/pricing.py when they have a row).

What is counted, and how:
  images (POST /v1/images/generations, /edits, /variations): the answer's `usage` (input_tokens, output_tokens,
    input_tokens_details {text_tokens, image_tokens}, output_tokens_details) at the model's token rows; without
    usage, per image by quality and size where the provider publishes it (an "auto" or missing quality or size
    counts at the dearest, the safe side for a budget), the number of images from the answer's `data`.
  speech (POST /v1/audio/speech): per character of `input` for tts-1 / tts-1-hd; by tokens when the answer reports
    usage (a stream_format "sse" answer's speech.audio.done) and the model has token rows.
  transcription (POST /v1/audio/transcriptions, /translations): by usage tokens ({"type": "tokens"}) at the
    model's token rows, else per minute from the answer's `duration` (verbose_json) or usage {"type": "duration",
    "seconds"} for the models priced per minute.
Cached input tokens are counted at the full rate (the safe side).
"""
import re

from .pricing import Usage, name_forms

CHECKED = "2026-11-02"
CHARS_PER_TOKEN = 3.5     # as the proxy's pre-send estimate: tokens logged for calls priced per character or minute

# Image models' token prices, USD per million tokens:
# (text in, image in, image out, text out or None = not listed: counted at the image-out rate, the safe side)
IMAGE_TOKENS = {
    "gpt-image-1":            (5.00, 10.00, 40.00, None),   # shut down Oct 23, 2026 (model page)
    "gpt-image-1-mini":       (2.00, 2.50, 8.00, None),
    "gpt-image-1.5":          (5.00, 8.00, 32.00, 10.00),
    "chatgpt-image-latest":   (5.00, 8.00, 32.00, 10.00),   # "same as gpt-image-1.5" (pricing page)
    "gpt-image-2":            (5.00, 8.00, 30.00, None),
    "gpt-image-2.5-sunburst": (5.00, 8.00, 30.00, 0.0),     # "Text output is not billed"
    "gpt-image-2.5-flare":    (5.00, 8.00, 30.00, 0.0),
}

# Per image by quality, for sizes (1024x1024, 1024x1536, 1536x1024), USD; a flat price where size and quality
# don't change it (xAI)
_SIZES = ("1024x1024", "1024x1536", "1536x1024")
IMAGE_EACH = {
    "gpt-image-1":      {"low": (0.011, 0.016, 0.016), "medium": (0.042, 0.063, 0.063), "high": (0.167, 0.25, 0.25)},
    "gpt-image-1-mini": {"low": (0.005, 0.006, 0.006), "medium": (0.011, 0.015, 0.015), "high": (0.036, 0.052, 0.052)},
    "gpt-image-1.5":    {"low": (0.009, 0.013, 0.013), "medium": (0.034, 0.05, 0.05), "high": (0.133, 0.2, 0.2)},
    # xAI (aliases from the model pages)
    "grok-imagine-image": 0.02, "grok-imagine-image-2026-03-02": 0.02,
    "grok-imagine-image-2.0": 0.04,
    "grok-imagine-image-quality": 0.05, "grok-imagine-image-quality-20260403": 0.05,
    "grok-imagine-image-quality-latest": 0.05, "grok-imagine-image-pro": 0.05,
}

# Speech per character of the input text, USD per million characters
SPEECH_CHARS = {"tts-1": 15.00, "tts-1-hd": 30.00}
# Speech and transcription token prices, USD per million tokens: (input, output)
AUDIO_TOKENS = {
    "gpt-4o-mini-tts":           (0.60, 12.00),    # text in, audio out
    "gpt-4o-transcribe":         (2.50, 10.00),    # audio in, text out
    "gpt-4o-mini-transcribe":    (1.25, 5.00),
    "gpt-4o-transcribe-diarize": (2.50, 10.00),
}
# Transcription per minute of audio, USD
TRANSCRIBE_MINUTE = {"whisper-1": 0.006, "gpt-transcribe": 0.0045}

KINDS = {"/v1/images/generations": "image", "/v1/images/edits": "image", "/v1/images/variations": "image",
         "/v1/audio/speech": "speech", "/v1/audio/transcriptions": "transcription",
         "/v1/audio/translations": "transcription"}


def kind(path: str) -> str | None:
    """'image', 'speech' or 'transcription' for a clean pass-through path priced here, else None."""
    p = path.lower()
    return KINDS.get(p[3:] if p.startswith("/v1/v1/") else p)


def _row(table: dict, model: str):
    for m in name_forms(model):
        if m in table:
            return table[m]
    return None


def priced(model: str) -> bool:
    """Whether this module has a price for the model (any kind)."""
    return any(_row(t, model) is not None for t in (IMAGE_TOKENS, IMAGE_EACH, SPEECH_CHARS, AUDIO_TOKENS,
                                                     TRANSCRIBE_MINUTE))


def _n(v) -> int:
    if isinstance(v, bool):
        return 0
    try:
        return max(0, int(float(v)))
    except (TypeError, ValueError, OverflowError):
        return 0


def _d(v) -> dict:
    return v if isinstance(v, dict) else {}


def _est(text) -> int:
    return int(len(text) / CHARS_PER_TOKEN) if isinstance(text, str) else 0


def _image(model: str, req: dict, ans: dict, usage: dict) -> tuple[Usage, float | None, bool]:
    toks, each = _row(IMAGE_TOKENS, model), _row(IMAGE_EACH, model)
    if usage and ("input_tokens" in usage or "output_tokens" in usage):
        i, o = _n(usage.get("input_tokens")), _n(usage.get("output_tokens"))
        u = Usage(input=i, output=o)
        if toks:
            text_in, image_in, image_out, text_out = toks
            ind, outd = _d(usage.get("input_tokens_details")), _d(usage.get("output_tokens_details"))
            img_in = min(i, _n(ind.get("image_tokens")))
            # an input with no breakdown at the dearer input rate (the safe side)
            txt_in_rate = text_in if ind else max(text_in, image_in)
            txt_out = min(o, _n(outd.get("text_tokens")))
            usd = ((i - img_in) * txt_in_rate + img_in * image_in + (o - txt_out) * image_out
                   + txt_out * (image_out if text_out is None else text_out)) / 1e6
            return u, usd, False
        if not each:
            return u, None, False
    data = ans.get("data")
    count = len(data) if isinstance(data, list) else (_n(req.get("n")) or 1)
    u = Usage(input=_est(req.get("prompt")))
    if isinstance(each, (int, float)):
        return u, count * each, True
    if isinstance(each, dict):
        q = ans.get("quality") if ans.get("quality") in each else req.get("quality")
        rows = [each[q]] if q in each else list(each.values())
        s = ans.get("size") if ans.get("size") in _SIZES else req.get("size")
        col = [_SIZES.index(s)] if s in _SIZES else range(len(_SIZES))
        return u, count * max(r[c] for r in rows for c in col), True
    return u, None, True


def _speech(model: str, req: dict, usage: dict) -> tuple[Usage, float | None, bool]:
    text = req.get("input") if isinstance(req.get("input"), str) else ""
    per_char, toks = _row(SPEECH_CHARS, model), _row(AUDIO_TOKENS, model)
    if per_char is not None:
        return Usage(input=_est(text)), len(text) * per_char / 1e6, True
    if usage and ("input_tokens" in usage or "output_tokens" in usage):
        u = Usage(input=_n(usage.get("input_tokens")), output=_n(usage.get("output_tokens")))
        return u, (u.input * toks[0] + u.output * toks[1]) / 1e6 if toks else None, False
    return Usage(input=_est(text)), None, True


def _transcription(model: str, ans: dict, usage: dict) -> tuple[Usage, float | None, bool]:
    toks, minute = _row(AUDIO_TOKENS, model), _row(TRANSCRIBE_MINUTE, model)
    if usage.get("type") != "duration" and ("input_tokens" in usage or "output_tokens" in usage):
        u = Usage(input=_n(usage.get("input_tokens")), output=_n(usage.get("output_tokens")))
        return u, (u.input * toks[0] + u.output * toks[1]) / 1e6 if toks else None, False
    seconds = usage.get("seconds") if usage.get("type") == "duration" else ans.get("duration")
    u = Usage(output=_est(ans.get("text")))
    try:
        seconds = max(0.0, float(seconds)) if seconds is not None and not isinstance(seconds, bool) else None
    except (TypeError, ValueError):
        seconds = None
    if seconds is not None and seconds != float("inf") and minute is not None:
        return u, seconds / 60 * minute, True
    return u, None, True


# The largest image a token-priced image model makes, in output tokens (OpenAI's table for gpt-image-1: high
# quality, 1024x1536 or 1536x1024 = 6,240 tokens): what a stop-mode budget reserves per image before sending.
IMAGE_OUT_TOKENS_MAX = 6_240


def reserve(what: str, model: str, req: dict) -> tuple[float, int] | None:
    """Before sending, under a stop-mode budget (audit F-002): (the most this call may cost in USD, its output
    tokens) from the request alone, or None when it can't be told (a transcription's audio length; a model with no
    price here)."""
    req = _d(req)
    if what == "image":
        n = _n(req.get("n")) or 1
        toks, each = _row(IMAGE_TOKENS, model), _row(IMAGE_EACH, model)
        if each is not None:   # its tokens too, for a token limit, when the answer counts them
            return _image(model, req, {}, {})[1], n * IMAGE_OUT_TOKENS_MAX if toks else 0
        if toks:
            text_in, image_in, image_out, _ = toks
            return (_est(req.get("prompt")) * max(text_in, image_in) + n * IMAGE_OUT_TOKENS_MAX * image_out) / 1e6, \
                n * IMAGE_OUT_TOKENS_MAX
        return None
    if what == "speech" and _row(SPEECH_CHARS, model) is not None:
        return _speech(model, req, {})[1], 0
    return None


def count(what: str, model: str, req: dict, ans: dict | None, usage: dict | None) -> tuple[Usage, float | None, bool]:
    """(tokens to log, cost in USD or None when the model has no confirmed price here, whether the tokens are an
    estimate) of an answered call of kind `what`. req: the request's fields (JSON body, or a form's fields);
    ans: the answer as JSON, if it was; usage: its usage object (from the answer or its stream)."""
    req, ans = _d(req), _d(ans)
    usage = _d(usage) or _d(ans.get("usage"))
    if what == "image":
        return _image(model, req, ans, usage)
    if what == "speech":
        return _speech(model, req, usage)
    return _transcription(model, ans, usage)


_FIELD = re.compile(rb'name="(model|n|size|quality)"\r\n(?:[^\r\n]+\r\n)*\r\n([^\r\n]{0,200})\r\n')


FORM_NAMES = ("model", "n", "size", "quality")


def form_fields(data: bytes, content_type: str) -> dict | None:
    """A whole multipart form's small text fields (model, n, size, quality), each name with every value given, read
    part by part at the form's own boundary as the provider reads it: bytes inside an uploaded file that only look
    like a field (FormFields reads the stream as it passes, and took the first `name="model"` it saw, one in an
    image's bytes too) are never taken. None if the form has no boundary."""
    m = re.search(r'boundary=(?:"([^"]+)"|([^;\s]+))', content_type or "", re.I)
    if not m:
        return None
    delim = b"--" + (m.group(1) or m.group(2)).encode("latin-1", "replace")
    out: dict = {}
    for part in (b"\r\n" + data).split(b"\r\n" + delim)[1:]:     # a delimiter starts a line
        if part.startswith(b"--"):
            break           # the closing delimiter
        head, sep, value = part.partition(b"\r\n\r\n")
        if not sep:
            continue
        d = re.search(rb'(?im)^content-disposition:[^\r\n]*', head)
        if not d or re.search(rb'filename\*?=', d.group(0), re.I):
            continue        # a file, not a field
        n = re.search(rb'[;\s]name="([^"]*)"', d.group(0))
        if n and n.group(1).decode("latin-1") in FORM_NAMES and len(value) <= 200:
            out.setdefault(n.group(1).decode("latin-1"), []).append(value.decode("utf-8", "replace"))
    return out


class FormFields:
    """A multipart form's small fields (model, n, size, quality), read from the bytes as they stream past: an
    upload (an image to edit, audio to transcribe) is passed on without being read whole, and names its model in
    a form field. Keeps only the last few hundred bytes between chunks."""
    KEEP = 1024

    def __init__(self):
        self.fields, self.tail = {}, b""

    def feed(self, chunk: bytes) -> None:
        buf = self.tail + chunk
        for m in _FIELD.finditer(buf):
            self.fields.setdefault(m.group(1).decode(), m.group(2).decode("utf-8", "replace"))
        self.tail = buf[-self.KEEP:]
