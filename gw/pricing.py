# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Price table and cost calculation.

Prices are USD per million tokens, standard (non-batch) paid tier. Every row marked verified was read on the
provider's own pages on 2026-11-02 (audit F-004, audit F-001: a model with no row cost $0, so a dollar limit on
it never fired); none was checked with a real key. Sources:
- Anthropic: platform.claude.com/docs/en/about-claude/pricing, .../model-deprecations, .../models/overview,
  .../build-with-claude/prompt-caching (minimum cacheable prefix per model, "Cache limitations").
- OpenAI: developers.openai.com/api/docs/pricing and the per-model pages developers.openai.com/api/docs/models/<id>
  (status, default snapshot; the only source for shut-down models, which the pricing page no longer lists).
- Google: aistudio.google.com/docs/pricing (ai.google.dev/gemini-api/docs/pricing redirects there; no "Last
  updated" date on the page) and aistudio.google.com/docs/models/<id>.
- xAI: docs.x.ai/developers/pricing and docs.x.ai/developers/models/<id> (aliases).
Shut-down or retired models keep their last published price (an agent on an older SDK may still name one; a
provider that refuses it costs nothing anyway), commented with the page and date.

Anthropic: cache write = 1.25x input for the 5-minute TTL, 2x input for the 1-hour TTL; cache read 0.1x input,
except Fable 5.1 and Mythos 5.1 (0.025x, $0.25) and Opus 5.5 and Sonnet 5.5 (0.05x: $0.20 and $0.10).
Fast mode (usage.speed == "fast", Claude API only): Opus 5.5 at $8 / $40, Opus 5 and Opus 4.8 at $10 / $50, 2x
standard; cache reads and writes are assumed to scale by the same 2x. Anthropic's server web search is $10 per
1,000 searches on top of tokens; web fetch has no extra charge. Code-execution container time is not priced here
(WHAT-IT-DOES). Data residency (inference_geo "us", 1.1x) is not priced.
OpenAI: cached input as listed; a model with no cached-input price is counted at the input rate. Fast mode (the
answer's service_tier "priority": "Priority processing was renamed Fast mode on July 30, 2026") is priced at the
row's priority_mult: the published Fast/Standard ratio where the page gives one (gpt-5.5 2.5x, gpt-5-mini 1.8x,
o4-mini 1.82x, gpt-4.1, gpt-4.1-mini, gpt-4o-2024-05-13 and o3 1.75x, gpt-4o 1.7x, gpt-4o-mini 1.67x, the gpt-6,
gpt-5.6, gpt-5.4, gpt-5.2, gpt-5.1, gpt-5 and gpt-4.1-nano rows 2x), else 2x; cache reads included. "Ultrafast"
(gpt-6-astra, gpt-6.1-sol, 6x) isn't priced: the pages read don't say what service_tier such an answer carries.
"flex" is billed lower but is priced at the standard row here: counting high is the safe side for a budget.
Long context (>272K input tokens) is a second card on the rows that list one; priced at 2x for all (one multiple
per row: input and cache reads double, output is 1.5x), so output counts high there.
Cache writes: OpenAI publishes write prices ("30m write", "12h write" = 2x) for the gpt-6 and gpt-5.6 families
only; those rows carry the 30-minute write price as cache_write, every other OpenAI row 0 (writes there cost the
input rate: "no additional cache-write charge"). The answer's usage reports the tokens written
(input_tokens_details / prompt_tokens_details .cache_write_tokens, inside the input count) and, in the Responses
API, the 12-hour part (cache_write_tokens_details.ttl_12h_tokens), priced at 2x the row's 30-minute write. The 10% uplift on regional / FedRAMP endpoints isn't priced. OpenAI's hosted web search
tool (a Responses answer's `web_search_call` items) is priced at $10 per 1,000 calls (the page's rate for all
models; "web search preview" at $25 isn't told apart). File search and code interpreter calls are not priced.
Image, speech and transcription rows (both providers) are priced per token at the rate of what the model is
for (image models: image output, image input; TTS: audio output; transcription: audio input); live and omni
models at the highest token rate listed. Models priced only per image, minute, second or character
(dall-e-*, gpt-transcribe, whisper-1, tts-1, gpt-live-transcribe, gemini-2.5-flash-image, grok-imagine-*,
grok-voice-*) have no row. Embedding rows have output 0 (input only).
xAI and Google bill the whole request at a higher card once the prompt is long. xAI doubles every rate from 200K
prompt tokens (X-P: "billed at the higher rate for all tokens in the request"). Gemini 2.5 Pro and 3.1 Pro above
200K: 2x input and cache reads, 1.5x output; priced here at 2x for all. Gemini's audio input is priced higher than
text on several rows; the text rows use the text rate. Gemini's cache storage per hour isn't priced. Prices
Google has announced to change are in SCHEDULED below with dates and rates from the same pages (every rate
doubles: gemini-4-argon from Dec 1, 2026, gemini-3.6/3.8-flash and the 3.8 TTS and robotics rows from Jan 1, 2027;
from Dec 1, 2026 gemini-2.5-flash and gemini-2.5-pro requests are served and billed as gemini-3.5-flash-lite and
gemini-3.8-flash), so a build counts the new price from that day without a download.
Aliases a name strip would misprice or miss have their own exact rows (_ALIASES): gpt-4o-2024-05-13 is its own
SKU ($5 / $15, not gpt-4o's price), the codex and chat-latest ids are their own SKUs, grok-build-latest is
grok-4.5 (not grok-build-0.1), grok-code-fast-1 is grok-build-0.1, and xAI's grok-4.20 alias names.
Not priced (no figure on the pages): gpt-5.6-sol after its promotion ("at least through November 21, 2026"),
claude-3-7-sonnet, claude-mythos-preview, grok-4 / grok-3 / grok-3-mini, text-embedding-004, "Grok 4.7 Fast"
(no public API id).
"""
import re
import time
from dataclasses import dataclass


@dataclass(frozen=True)
class Price:
    provider: str          # "anthropic" | "openai" | "xai" | "google"
    input: float
    output: float
    cache_read: float
    cache_write: float     # Anthropic 5-minute write; OpenAI 30-minute write where published (else 0 = input rate)
    min_cache_tokens: int  # shortest prefix the provider will cache (Anthropic: prompt-caching docs, "Cache limitations"; checked Nov 2)
    verified: bool
    fast_mult: float = 1.0  # price multiplier when the answer says it ran in fast mode (Anthropic)
    long_from: int = 0      # a second rate card for prompts (input + cache reads + writes) longer than this; 0 = none
    long_mult: float = 1.0  # ... at this multiple of every rate above
    priority_mult: float = 2.0  # (PRIORITY_MULT) OpenAI: multiplier for service_tier "priority" (Fast mode); unused for other providers


def _oa(i, o, cr=None, cw=0.0, prio=2.0, long=False):
    """An OpenAI row: no cached-input price = the input rate; long=True: the >272K card at 2x."""
    return Price("openai", i, o, i if cr is None else cr, cw, 1024, True, 1.0,
                 272_000 if long else 0, 2.0 if long else 1.0, prio)


def _xai(i, o, cr):
    return Price("xai", i, o, cr, i, 1024, True, 1.0, 199_999, 2.0)


def _g(i, o, cr=None, long=False):
    """A Gemini row: no context-caching price = the input rate; long=True: the >200K card at 2x."""
    return Price("google", i, o, i if cr is None else cr, i, 1024, True, 1.0, 200_000 if long else 0,
                 2.0 if long else 1.0)



PRICES: dict[str, Price] = {
    "claude-fable-5-1":  Price("anthropic", 10.00, 50.00, 0.25, 12.50, 512, True),
    "claude-mythos-5-1": Price("anthropic", 10.00, 50.00, 0.25, 12.50, 512, True),
    "claude-fable-5":    Price("anthropic", 10.00, 50.00, 1.00, 12.50, 512, True),
    "claude-mythos-5":   Price("anthropic", 10.00, 50.00, 1.00, 12.50, 512, True),
    "claude-opus-5-5":   Price("anthropic", 4.00, 20.00, 0.20, 5.00, 512, True, 2.0),
    "claude-opus-5":     Price("anthropic", 5.00, 25.00, 0.50, 6.25, 512, True, 2.0),
    "claude-opus-4-8":   Price("anthropic", 5.00, 25.00, 0.50, 6.25, 1024, True, 2.0),
    "claude-opus-4-7":   Price("anthropic", 5.00, 25.00, 0.50, 6.25, 2048, True),
    "claude-opus-4-6":   Price("anthropic", 5.00, 25.00, 0.50, 6.25, 4096, True),
    "claude-opus-4-5":   Price("anthropic", 5.00, 25.00, 0.50, 6.25, 4096, True),   # = claude-opus-4-5-20251101
    "claude-sonnet-5-5": Price("anthropic", 2.00, 10.00, 0.10, 2.50, 512, True),
    "claude-sonnet-5":   Price("anthropic", 2.00, 10.00, 0.20, 2.50, 1024, True),
    "claude-sonnet-4-6": Price("anthropic", 3.00, 15.00, 0.30, 3.75, 1024, True),
    # deprecated Sep 30, 2026, retires Nov 30, 2026 per model-deprecations; = claude-sonnet-4-5-20250929
    "claude-sonnet-4-5": Price("anthropic", 3.00, 15.00, 0.30, 3.75, 1024, True),
    # two rate cards: $0.10/$0.50 up to a 100K-token prompt, $0.50/$2.50 above (pricing page, read 2026-11-02)
    "claude-haiku-5-5":  Price("anthropic", 0.10, 0.50, 0.01, 0.125, 512, True, 1.0, 100_000, 5.0),
    "claude-haiku-4-5":  Price("anthropic", 1.00, 5.00, 0.10, 1.25, 4096, True),
    # retired on the Claude API (still on Bedrock / Google Cloud), last published price:
    "claude-opus-4-1":   Price("anthropic", 15.00, 75.00, 1.50, 18.75, 1024, True),  # shut down per model-deprecations, 2026-08-05
    "claude-opus-4":     Price("anthropic", 15.00, 75.00, 1.50, 18.75, 1024, True),  # shut down per model-deprecations, 2026-06-15
    "claude-sonnet-4":   Price("anthropic", 3.00, 15.00, 0.30, 3.75, 1024, True),    # shut down per model-deprecations, 2026-06-15
    "claude-3-5-haiku":  Price("anthropic", 0.80, 4.00, 0.08, 1.00, 2048, True),     # shut down per model-deprecations, 2026-02-19
    # OpenAI (see the docstring): _oa(input, output, cached input, 30m cache write, Fast multiple, >272K card)
    "gpt-6-astra":       _oa(10.00, 50.00, 1.00, 12.50, long=True),
    "gpt-6-astra-law":   _oa(10.00, 50.00, 1.00),
    "gpt-6-sol":         _oa(2.00, 10.00, 0.20, 2.50, long=True),
    "gpt-6-luna":        _oa(0.10, 0.50, 0.01, 0.125, long=True),
    "gpt-6-rosalind":    _oa(15.00, 75.00, 1.50, 18.75, long=True),
    "gpt-6.1-sol":       _oa(2.00, 10.00, 0.10, 2.50, long=True),
    "gpt-6.1-terra":     _oa(1.00, 5.00, 0.05, 1.25, long=True),
    "gpt-5.6-sol":       _oa(4.00, 20.00, 0.40, 5.00, long=True),    # promotional "at least through November 21, 2026"
    "gpt-5.6-terra":     _oa(2.00, 12.00, 0.20, 2.50, long=True),
    "gpt-5.6-luna":      _oa(0.20, 1.20, 0.02, 0.25, long=True),
    "gpt-5.6-cyber":     _oa(12.50, 75.00, 1.25, 15.625),
    "gpt-5.5":           _oa(5.00, 30.00, 0.50, prio=2.5, long=True),
    "gpt-5.5-pro":       _oa(30.00, 180.00, long=True),
    "gpt-5.5-cyber":     _oa(12.50, 75.00, 1.25),
    "gpt-5.4":           _oa(2.50, 15.00, 0.25, long=True),
    "gpt-5.4-pro":       _oa(30.00, 180.00, long=True),
    "gpt-5.4-mini":      _oa(0.75, 4.50, 0.075),
    "gpt-5.4-nano":      _oa(0.20, 1.25, 0.02),
    "gpt-5.3-codex":     _oa(1.75, 14.00, 0.175),
    "gpt-5.2":           _oa(1.75, 14.00, 0.175),
    "gpt-5.2-pro":       _oa(21.00, 168.00),
    "gpt-5.1":           _oa(1.25, 10.00, 0.125),
    "gpt-5":             _oa(1.25, 10.00, 0.125),
    "gpt-5-mini":        _oa(0.25, 2.00, 0.025, prio=1.8),
    "gpt-5-nano":        _oa(0.05, 0.40, 0.005),
    "gpt-5-pro":         _oa(15.00, 120.00),
    "gpt-5-search-api":  _oa(1.25, 10.00, 0.125),
    "chat-latest":       _oa(5.00, 30.00, 0.50),    # its own SKU ("the latest Instant model used in ChatGPT")
    "gpt-rosalind-research":  _oa(5.00, 25.00, 0.50),
    "gpt-rosalind-discovery": _oa(5.00, 25.00, 0.50),
    # older OpenAI models still in wide use (initech, Oct 19: gpt-4o-mini cost $0.00 + ? on his mini-PC test)
    "gpt-4o":            _oa(2.50, 10.00, 1.25, prio=1.7),
    "gpt-4o-2024-05-13": _oa(5.00, 15.00, prio=1.75),     # its own price, not gpt-4o's; shut down per OpenAI model page, read 2026-11-02
    "gpt-4o-mini":       _oa(0.15, 0.60, 0.075, prio=0.25 / 0.15),
    "gpt-4.1":           _oa(2.00, 8.00, 0.50, prio=1.75),
    "gpt-4.1-mini":      _oa(0.40, 1.60, 0.10, prio=1.75),
    "gpt-4.1-nano":      _oa(0.10, 0.40, 0.025),         # shut down per OpenAI model page, read 2026-11-02
    "gpt-4-turbo-2024-04-09": _oa(10.00, 30.00),
    "gpt-4-0613":        _oa(30.00, 60.00),
    "gpt-3.5-turbo":     _oa(0.50, 1.50),
    "gpt-3.5-turbo-0125": _oa(0.50, 1.50),
    "o1":                _oa(15.00, 60.00, 7.50),
    "o1-pro":            _oa(150.00, 600.00),
    "o3":                _oa(2.00, 8.00, 0.50, prio=1.75),
    "o3-mini":           _oa(1.10, 4.40, 0.55),
    "o3-pro":            _oa(20.00, 80.00),
    "o4-mini":           _oa(1.10, 4.40, 0.275, prio=2.00 / 1.10),   # shut down per OpenAI model page, read 2026-11-02
    # shut down per developers.openai.com/api/docs/models/<id>, read 2026-11-02 (last published price)
    "gpt-5-codex":         _oa(1.25, 10.00, 0.125),
    "gpt-5.1-codex":       _oa(1.25, 10.00, 0.125),
    "gpt-5.1-codex-mini":  _oa(0.25, 2.00, 0.025),    # gpt-5-mini's price, not gpt-5.1's
    "gpt-5.1-codex-max":   _oa(1.25, 10.00, 0.125),
    "gpt-5.2-codex":       _oa(1.75, 14.00, 0.175),
    "codex-mini-latest":   _oa(1.50, 6.00, 0.375),
    "chatgpt-4o-latest":   _oa(5.00, 15.00),
    "gpt-5-chat-latest":   _oa(1.25, 10.00, 0.125),
    "gpt-5.1-chat-latest": _oa(1.25, 10.00, 0.125),
    "gpt-5.2-chat-latest": _oa(1.75, 14.00, 0.175),
    # embeddings and moderation: input only
    "text-embedding-3-small": _oa(0.02, 0.0),
    "text-embedding-3-large": _oa(0.13, 0.0),
    "text-embedding-ada-002": _oa(0.10, 0.0),
    "omni-moderation-latest": _oa(0.0, 0.0),           # free
    # image, speech, transcription (see the docstring): image models at image in / out / cached image
    "gpt-image-1":          _oa(10.00, 40.00, 2.50),    # shut down per OpenAI model page, 2026-10-23
    "gpt-image-1-mini":     _oa(2.50, 8.00, 0.25),
    "gpt-image-1.5":        _oa(8.00, 32.00, 2.00),
    "chatgpt-image-latest": _oa(8.00, 32.00, 2.00),
    "gpt-image-2":          _oa(8.00, 30.00, 2.00),
    "gpt-image-2.5-sunburst": _oa(8.00, 30.00, 2.00),
    "gpt-image-2.5-flare":  _oa(8.00, 30.00, 2.00),
    "gpt-4o-mini-tts":      _oa(0.60, 12.00),
    "gpt-4o-transcribe":    _oa(2.50, 10.00),
    "gpt-4o-mini-transcribe": _oa(1.25, 5.00),
    "gpt-4o-transcribe-diarize": _oa(2.50, 10.00),
    # xAI (see the docstring): cached input as listed, no write premium; long card from 200K prompt tokens
    "grok-4.7":                     _xai(2.00, 6.00, 0.50),
    "grok-4.6":                     _xai(2.00, 6.00, 0.50),
    "grok-4.5":                     _xai(2.00, 6.00, 0.30),
    "grok-4.3":                     _xai(1.25, 2.50, 0.20),
    "grok-4.20-0309-reasoning":     _xai(1.25, 2.50, 0.20),
    "grok-4.20-0309-non-reasoning": _xai(1.25, 2.50, 0.20),
    "grok-4.20-multi-agent-0309":   _xai(1.25, 2.50, 0.20),
    "grok-build-0.1":               _xai(1.00, 2.00, 0.20),
    # Google Gemini (see the docstring): "context caching" price as the cache read; long card above 200K
    "gemini-4-argon":         _g(2.00, 10.00, 0.10),
    "gemini-3.8-flash":       _g(0.75, 3.75, 0.075),
    "gemini-3.6-flash":       _g(0.75, 3.75, 0.075),
    "gemini-3.5-flash-lite":  _g(0.30, 2.50, 0.03),
    "gemini-3.1-pro-preview": _g(2.00, 12.00, 0.20, long=True),
    "gemini-3.1-pro-preview-customtools": _g(2.00, 12.00, 0.20, long=True),   # shares 3.1-pro-preview's row
    "gemini-3.1-flash-lite":  _g(0.25, 1.50, 0.025),
    "gemini-3-flash-preview": _g(0.50, 3.00, 0.05),
    "gemini-2.5-pro":         _g(1.25, 10.00, 0.125, long=True),
    "gemini-2.5-flash":       _g(0.30, 2.50, 0.03),
    "gemini-2.5-flash-lite":  _g(0.10, 0.40, 0.01),
    "gemini-embedding-001":   _g(0.15, 0.0),
    "gemini-embedding-2":     _g(0.20, 0.0),           # text; image, audio and video input cost more
    "gemini-3.5-transcribe":      _g(2.00, 12.00),
    "gemini-3.5-transcribe-live": _g(3.50, 21.00),
    "gemini-omni-1.1-flash":      _g(1.50, 17.50),     # video output; text output 9.00
    "gemini-3.8-live":            _g(3.00, 12.00),     # audio; text 0.75 / 4.50
    "gemini-3.8-live-extended-thinking": _g(3.00, 12.00),
    "gemini-3.1-flash-live-preview": _g(3.00, 12.00),
    "gemini-2.5-flash-native-audio-preview-12-2025": _g(3.00, 12.00),
    "gemini-nano-banana-2.1":     _g(1.50, 30.00),     # image output; text output 7.50
    "gemini-3.1-flash-image":     _g(0.50, 60.00),
    "gemini-3.1-flash-lite-image": _g(0.25, 30.00),
    "gemini-3-pro-image":         _g(2.00, 120.00),
    "gemini-3.8-flash-tts":       _g(0.50, 9.00),      # audio output; doubles Jan 1, 2027 (SCHEDULED)
    "gemini-3.8-flash-lite-tts":  _g(0.50, 6.00),
    "gemini-3.1-flash-tts-preview": _g(1.00, 20.00),
    "gemini-2.5-flash-preview-tts": _g(0.50, 10.00),
    "gemini-2.5-pro-preview-tts": _g(1.00, 20.00),
    "gemini-robotics-er-2-preview": _g(1.00, 5.00, 0.10),
}

# Alias names with their own exact row (a name strip would misprice or miss them): alias -> the row it is billed
# as, per the providers' model pages read 2026-11-02 (xAI: each model page's "Aliases").
_ALIASES: dict[str, str] = {
    "grok-build-latest": "grok-4.5",           # NOT grok-build-0.1
    "grok-4.5-latest": "grok-4.5",
    "grok-4.3-latest": "grok-4.3",
    **dict.fromkeys(("grok-code-fast-1", "grok-code-fast", "grok-code-fast-1-0825"), "grok-build-0.1"),
    **dict.fromkeys((
        "grok-4.20", "grok-4.20-reasoning", "grok-4.20-reasoning-latest", "grok-4.20-0309", "grok-4.20-beta",
        "grok-4.20-beta-0309", "grok-4.20-beta-0309-reasoning", "grok-4.20-beta-latest",
        "grok-4.20-beta-latest-reasoning", "grok-4.20-beta-reasoning", "grok-4.20-experimental-beta-0304",
        "grok-4.20-experimental-beta-0304-reasoning", "grok-4.20-experimental-beta-latest",
        "grok-4.20-experimental-beta-reasoning-latest", "grok-4.20-reasoning-gv2"), "grok-4.20-0309-reasoning"),
    **dict.fromkeys((
        "grok-4.20-non-reasoning", "grok-4.20-non-reasoning-latest", "grok-4.20-beta-non-reasoning",
        "grok-4.20-beta-latest-non-reasoning", "grok-4.20-experimental-beta-0304-non-reasoning",
        "grok-4.20-experimental-beta-non-reasoning-latest", "grok-4.20-beta-0309-non-reasoning",
        "grok-4.20-non-reasoning-gv2"), "grok-4.20-0309-non-reasoning"),
    **dict.fromkeys((
        "grok-4.20-multi-agent", "grok-4.20-multi-agent-latest", "grok-4.20-multi-agent-beta-latest",
        "grok-4.20-multi-agent-experimental-beta-0304", "grok-4.20-multi-agent-experimental-beta-latest",
        "grok-4.20-multi-agent-beta-0309"), "grok-4.20-multi-agent-0309"),
}
for _a, _t in _ALIASES.items():
    assert _a not in PRICES, _a
    PRICES[_a] = PRICES[_t]


@dataclass
class Usage:
    """Normalized usage. `input` excludes cached reads and cache writes."""
    input: int = 0
    cache_read: int = 0
    cache_write: int = 0
    output: int = 0
    cache_write_1h: int = 0   # part of cache_write with the longer TTL (Anthropic 1 h: 2x input; OpenAI 12 h: 2x write)
    fast: bool = False        # the provider ran it in fast mode (Anthropic usage.speed == "fast")
    attempts: tuple = ()      # (model, Usage) per billed attempt when one call ran several (refusal fallback)
    web_searches: int = 0     # server web searches (Anthropic usage.server_tool_use; OpenAI web_search_call items)
    service_tier: str = ""    # OpenAI: the tier that served the answer ("priority", "flex", "default", ...)

    @property
    def total_input(self) -> int:
        return self.input + self.cache_read + self.cache_write

    def __add__(self, o: "Usage") -> "Usage":
        return Usage(self.input + o.input, self.cache_read + o.cache_read,
                     self.cache_write + o.cache_write, self.output + o.output,
                     self.cache_write_1h + o.cache_write_1h, self.fast or o.fast,
                     web_searches=self.web_searches + o.web_searches,
                     service_tier="priority" if "priority" in (self.service_tier, o.service_tier)
                     else self.service_tier or o.service_tier)


WEB_SEARCH_USD = 10.0 / 1000
PRIORITY_MULT = 2.0       # OpenAI service_tier "priority" (Fast mode) without a published ratio: Price.priority_mult


_DATED = re.compile(r"-(\d{8}|\d{4}-\d{2}-\d{2})$")   # claude-haiku-4-5-20251001, gpt-5-2025-08-07
# Other spellings of a priced model (audit F-003/F-004, initech, Nov 2): a router's or SDK's prefix
# ("anthropic/claude-sonnet-4-6", "models/gemini-2.5-flash"), capitals, Bedrock's ids
# ("us.anthropic.claude-sonnet-4-6-20260101-v1:0"), Vertex's "@20260101", a "-latest" alias and Gemini's
# versions ("gemini-2.5-flash-001", "gemini-2.5-flash-preview-09-2025"). Each is stripped in turn and the first
# form with a price wins. A different product with its own price (o3-pro, gpt-5-codex) isn't a spelling: it needs
# its own row, or it stays unpriced.
_BEDROCK_PREFIX = re.compile(r"^(?:(?:us|eu|apac|global)\.)?(?:anthropic|meta|amazon|mistral|cohere|ai21)\.")
_BEDROCK_VERSION = re.compile(r"-v\d+(?::\d+)?$")
_VERTEX_DATE = re.compile(r"@(\d{8})$")
_LATEST = re.compile(r"-latest$")
_GEMINI_VERSION = re.compile(r"^(gemini-.+?)(?:-\d{3}|-preview-\d{2}-\d{4})$")


def name_forms(model: str) -> list[str]:
    """The model's name, then its other spellings, most specific first (see above)."""
    forms = [model or ""]
    n = (model or "").strip().lower().rsplit("/", 1)[-1]
    for step in (lambda m: m, lambda m: _BEDROCK_VERSION.sub("", _BEDROCK_PREFIX.sub("", m)),
                 lambda m: _VERTEX_DATE.sub(r"-\1", m), lambda m: _LATEST.sub("", m),
                 lambda m: _GEMINI_VERSION.sub(r"\1", m), lambda m: _DATED.sub("", m)):
        n = step(n)
        forms.append(n)
    return list(dict.fromkeys(f for f in forms if f))


# Announced price changes: model -> [(start, row)], start in unix seconds, oldest first. A row applies from its
# start on. Starts are 00:00 UTC on the provider's date (Google gives no time zone; UTC is the earlier reading of
# midnight in the US, so a budget counts the new price early rather than late). Google's pricing and model pages,
# read 2026-11-02.
_DEC_1, _JAN_1 = 1796083200, 1798761600      # 2026-12-01, 2027-01-01
SCHEDULED: dict[str, list[tuple[int, Price]]] = {
    "gemini-4-argon":   [(_DEC_1, _g(4.00, 20.00, 0.20))],
    "gemini-3.8-flash": [(_JAN_1, _g(1.50, 7.50, 0.15))],
    "gemini-3.6-flash": [(_JAN_1, _g(1.50, 7.50, 0.15))],
    # "Effective December 1, 2026, all API requests to gemini-2.5-flash will automatically route to Gemini 3.5
    # Flash-Lite ... and be billed at Gemini 3.5 Flash-Lite rates" (the same rates as today); gemini-2.5-pro routes
    # to gemini-3.8-flash from the same date (its rates, no long-prompt card, then 3.8 Flash's Jan 1 rise)
    "gemini-2.5-flash": [(_DEC_1, _g(0.30, 2.50, 0.03))],
    "gemini-2.5-pro":   [(_DEC_1, _g(0.75, 3.75, 0.075)), (_JAN_1, _g(1.50, 7.50, 0.15))],
    "gemini-3.8-flash-tts":      [(_JAN_1, _g(1.00, 18.00))],
    "gemini-3.8-flash-lite-tts": [(_JAN_1, _g(1.00, 12.00))],
    "gemini-robotics-er-2-preview": [(_JAN_1, _g(2.00, 10.00, 0.20))],
}

# The table above was checked on this date (2026-11-02 00:00 UTC). A signed price table from the daily check
# (gw/updatecheck.py) replaces rows only if it was issued later.
TABLE_DATE = 1793577600
_OVERRIDES: dict[str, Price] = {}
_OVERRIDES_ISSUED = float("inf")


def set_overrides(prices: dict[str, Price], issued: float = float("inf")) -> None:
    """issued: when the signed table was made. A scheduled change that starts after it wins over its row (the
    table didn't know the new price yet)."""
    global _OVERRIDES, _OVERRIDES_ISSUED
    _OVERRIDES, _OVERRIDES_ISSUED = dict(prices), issued     # swapped whole: a lookup never sees half a table


def overrides() -> dict[str, Price]:
    return _OVERRIDES


def price_of(model: str, now: float | None = None) -> Price | None:
    """Exact id, a dated snapshot of a known id (the API may answer with e.g. 'claude-haiku-4-5-20251001' for
    'claude-haiku-4-5'), or another spelling of one (name_forms). The daily check's signed table first, then the
    built-in one. A scheduled change (SCHEDULED) applies from its start, over the signed table's row too if that
    table was made before the start. now: default the current time."""
    o, issued = _OVERRIDES, _OVERRIDES_ISSUED
    for m in name_forms(model):
        start, row = _scheduled(m, now)
        if m in o and not (row and start > issued):
            return o[m]
        if row:
            return row
        if m in PRICES:
            return PRICES[m]
    return None


def _scheduled(model: str, now: float | None) -> tuple[float, Price | None]:
    """The newest scheduled row that has started, with its start; (0, None) if none has."""
    rows = SCHEDULED.get(model)
    if not rows:
        return 0, None
    t = time.time() if now is None else now
    best = (0, None)
    for start, row in rows:
        if start <= t:
            best = (start, row)
    return best


def tier_mult(p: Price, prompt_tokens: int) -> float:
    """The long-prompt rate card's multiple, for models priced by prompt length (1.0 for the rest)."""
    return p.long_mult if p.long_from and prompt_tokens > p.long_from else 1.0


def premium_mult(p: Price, fast: bool, service_tier) -> float:
    """The multiple of the standard rates for fast mode (Anthropic) and the priority tier (OpenAI)."""
    mult = p.fast_mult if fast else 1.0
    if service_tier == "priority" and p.provider == "openai":
        mult *= p.priority_mult
    return mult


def cost(model: str, u: Usage, fallback: Price | None = None) -> float:
    """Cost in USD. A model with no price costs `fallback`'s rates (an agent's stand-in price), or 0 without one;
    callers must check price_of() and report them as unpriced rather than trusting the 0."""
    if u.attempts:   # each attempt at its own model's rates; the fields above are their sum
        extra = max(0, u.web_searches - sum(a.web_searches for _, a in u.attempts))   # reported only at the top
        return sum(cost(m, a, fallback) for m, a in u.attempts) + extra * WEB_SEARCH_USD
    p = price_of(model) or fallback
    if p is None:
        return 0.0
    mult = premium_mult(p, u.fast, u.service_tier) * tier_mult(p, u.total_input)
    # a write on a row without a write price costs the input rate (OpenAI: "no additional cache-write charge");
    # the longer write: Anthropic's 1-hour at 2x input, OpenAI's 12-hour at 2x its 30-minute write (2.5x input)
    write = p.cache_write or p.input
    long_write = 2 * write if p.provider == "openai" else 2 * p.input
    return ((u.input * p.input + u.cache_read * p.cache_read
             + (u.cache_write - u.cache_write_1h) * write + u.cache_write_1h * long_write
             + u.output * p.output) * mult / 1_000_000
            + u.web_searches * WEB_SEARCH_USD)


def canonical(model: str) -> str:
    """The name a model is priced under (its first spelling with a price), or its plainest spelling."""
    forms = name_forms(model)
    m = next((m for m in forms if m in PRICES or m in _OVERRIDES or m in SCHEDULED), forms[-1])
    return _ALIASES.get(m, m)


def standin(usd_per_mtok) -> Price | None:
    """An agent's stand-in price for models with no price ([input, output] dollars per million tokens): cache reads
    and writes are counted at the input rate (the safe side)."""
    if not usd_per_mtok:
        return None
    i, o = (float(x) for x in usd_per_mtok)
    return Price("standin", i, o, i, i, 0, False)


def same_model(a: str, b: str) -> bool:
    """Same model, a dated snapshot or another spelling counting as its id."""
    return canonical(a) == canonical(b)


# Reserved for an answer when the request sets no limit on its length (OpenAI's max_tokens is optional; most
# models' own default is below this). Initech, Nov 2: a stop-mode budget reserves the largest answer the request allows.
UNSET_ANSWER_TOKENS = 32_768

# The longest answer a model can give, in output tokens, where a provider page states it and it is below the
# 32,768 a stop-mode budget reserves for a request that sets no max_tokens (initech, Nov 5, #5 fix 3: reserving more
# than the model can produce refuses requests that would fit). Only figures read on a provider's page go here,
# with the page and date; a model left out keeps the 32,768 (UNSET_ANSWER_TOKENS), and none is guessed.
# Source for every row: OpenAI's model pages, developers.openai.com/api/docs/models/<model> ("Max output
# tokens"), read 2026-11-05. The pages give one figure per model, none per snapshot, so a dated snapshot
# (gpt-4o-2024-05-13) takes its model's figure through name_forms: never below what that model's page states.
# Checked and left out because their page says 32,768 or more: gpt-4.1, gpt-4.1-mini, gpt-4.1-nano (32,768);
# Google's model pages (aistudio.google.com/docs/models/<model>, read 2026-11-05): every Gemini text model in the
# price table 65,536 or more. xAI's model pages (docs.x.ai/developers/models/<model>, same day) state no answer
# maximum for any Grok model, so none is listed.
MAX_ANSWER_TOKENS: dict[str, int] = {
    "gpt-4o": 16_384,               # developers.openai.com/api/docs/models/gpt-4o, 2026-11-05
    "gpt-4o-mini": 16_384,          # .../models/gpt-4o-mini, 2026-11-05
    "chatgpt-4o-latest": 16_384,    # .../models/chatgpt-4o-latest, 2026-11-05 (page: shut down)
    "gpt-4-turbo": 4_096,           # .../models/gpt-4-turbo, 2026-11-05 (snapshot gpt-4-turbo-2024-04-09)
    "gpt-4-turbo-2024-04-09": 4_096,  # same page, its only snapshot
    "gpt-4": 8_192,                 # .../models/gpt-4, 2026-11-05 (snapshots gpt-4-0613, gpt-4-0314)
    "gpt-4-0613": 8_192,            # same page
    "gpt-3.5-turbo": 4_096,         # .../models/gpt-3.5-turbo, 2026-11-05 (default snapshot gpt-3.5-turbo-0125)
    "gpt-3.5-turbo-0125": 4_096,    # same page
    "gpt-5-chat-latest": 16_384,    # .../models/gpt-5-chat-latest, 2026-11-05
    "gpt-5.1-chat-latest": 16_384,  # .../models/gpt-5.1-chat-latest, 2026-11-05
    "gpt-5.2-chat-latest": 16_384,  # .../models/gpt-5.2-chat-latest, 2026-11-05
}


def max_answer_tokens(model: str) -> int | None:
    """The model's own longest answer (MAX_ANSWER_TOKENS, any spelling name_forms knows), or None if not known."""
    for m in name_forms(model):
        if m in MAX_ANSWER_TOKENS:
            return MAX_ANSWER_TOKENS[m]
    return None


def unset_answer_tokens(model: str, cap: int | None = None) -> int:
    """What a stop-mode budget reserves for the answer of a request on `model` that sets no max_tokens: the agent's
    answer cap if it has one (sent as the request's max_tokens), else the model's own longest answer where known
    and smaller, else UNSET_ANSWER_TOKENS."""
    if cap:
        return cap
    m = max_answer_tokens(model)
    return min(UNSET_ANSWER_TOKENS, m) if m else UNSET_ANSWER_TOKENS


# Default "cheaper model" for each model, used only by agents that opt in to routing.
DEFAULT_ROUTE_MAP = {
    "claude-opus-5-5": "claude-sonnet-5-5",
    "claude-sonnet-5-5": "claude-haiku-4-5",
    "gpt-5": "gpt-5-mini",
    "gpt-5-mini": "gpt-5-nano",
}
