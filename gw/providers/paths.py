# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Which pass-through calls get the stored provider key (audit F-005, initech, Nov 2).

An agent with a Gorilla Warden token never holds the provider key: Warden adds it on the way out. Before, it added
it to ANY path and method under the provider, so an agent could list and download the owner's files, delete them
and fine-tuned models, start fine-tuning jobs, or manage the organization's keys, projects and users, with the
owner's key. The initech's decision: the ordinary inference calls an agent makes are allowed and counted; everything else
is refused unless the agent's `allowed_paths` setting lists it (default deny, so an endpoint a provider adds later
is refused until someone allows it).

What is allowed (one table per [upstreams] family, from the providers' public API references as of 2026-11-02):
  - the chat calls (normally routed by the engine; listed so a pass-through spelling such as a different letter
    case still works as it did), token counting, legacy completions, embeddings, moderation, model lists;
  - images, speech and transcription (counted and priced: gw/unitprices.py);
  - reading back, streaming again or cancelling a Responses answer by its id (ids are long and random: an agent
    only has the ids of its own answers), and the input-token count of a Responses request;
  - uploading a file (an agent attaching a document or image to a request). Listing, downloading or deleting
    files is not: those reach every file of the account, not only the agent's.
What is refused by default (not listed): deleting anything (files, models, stored answers), fine-tuning, batches
(run later on models Warden never sees, billed later: never metered), vector stores, assistants and threads,
evals, containers, realtime sessions (they mint short-lived keys), Ollama's model management (pull, push, create,
copy, delete), Gemini's cached contents (billed storage) and tuned-model management, and every organization,
admin, project, user, key, invite, billing, usage or credits endpoint.

Templates: "*" is one path segment (no "/" in it), compared ignoring letter case. HEAD counts as GET.

A connection on this computer made with the "OpenAI-compatible" preset (Ollama, vLLM, LM Studio, llama.cpp:
catalog `any_path_local`) is not checked: a local model server has no billed account and no account-wide data
behind its key, and its own API has many paths of its own (/api/pull, /tokenize, /props, /slots, ...) that an
agent may need. A connection made with a named provider's preset is checked even on this computer: an address
there is a relay or gateway to that provider's account (or a test stand-in for it), so the same calls reach the
same account.
"""
import re
from urllib.parse import urlparse

from .catalog import CATALOG

_GOOGLE_VERSIONS = ("v1", "v1beta", "v1alpha")
G = "/{v}"    # a Gemini API version prefix, expanded to each of _GOOGLE_VERSIONS

# (methods, path template, why it's allowed)
ALLOWED: dict[str, list[tuple[str, str, str]]] = {
    # OpenAI's API (platform.openai.com/docs/api-reference) and the servers that speak its format: xAI
    # (docs.x.ai/docs/api-reference), Gemini's OpenAI-compatible address, OpenRouter, Groq, ..., and Ollama's own
    # API when the server isn't on this computer (github.com/ollama/ollama docs/api.md)
    "openai": [
        ("POST", "/v1/chat/completions", "chat (normally routed; a pass-through spelling of it)"),
        ("GET", "/v1/chat/completions/*", "read back a stored answer by id (not the list of all of them)"),
        ("GET", "/v1/chat/completions/*/messages", "a stored answer's messages, by id"),
        ("POST", "/v1/chat/completions/*", "update a stored answer's metadata, by id"),
        ("POST", "/v1/completions", "legacy completions (counted)"),
        ("POST", "/v1/embeddings", "embeddings (counted)"),
        ("POST", "/v1/moderations", "moderation (free)"),
        ("GET", "/v1/models", "model list"),
        ("GET", "/v1/models/*", "one model's details (DELETE of a fine-tuned model is not allowed)"),
        ("POST", "/v1/responses", "Responses chat (normally routed)"),
        ("POST", "/v1/responses/compact", "Codex CLI's compaction call (normally routed)"),
        ("POST", "/v1/responses/input_tokens", "token counting for a Responses request (free)"),
        ("GET", "/v1/responses/*", "read back or resume (stream) an answer by id"),
        ("GET", "/v1/responses/*/input_items", "an answer's input items, by id"),
        ("POST", "/v1/responses/*/cancel", "cancel a background answer, by id"),
        ("POST", "/v1/images/generations", "images (counted)"),
        ("POST", "/v1/images/edits", "images (counted)"),
        ("POST", "/v1/images/variations", "images (counted)"),
        ("POST", "/v1/audio/speech", "speech (counted)"),
        ("POST", "/v1/audio/transcriptions", "transcription (counted)"),
        ("POST", "/v1/audio/translations", "transcription into English (counted)"),
        ("POST", "/v1/files", "upload a file to attach to a request (listing, reading or deleting files is not)"),
        ("POST", "/v1/uploads", "a large file upload in parts: start"),
        ("POST", "/v1/uploads/*/parts", "a large file upload in parts: one part"),
        ("POST", "/v1/uploads/*/complete", "a large file upload in parts: finish"),
        ("POST", "/v1/uploads/*/cancel", "a large file upload in parts: cancel"),
        # xAI's model lists and tokenizer (docs.x.ai: "List language models", "Tokenize text")
        ("GET", "/v1/language-models", "xAI model list"),
        ("GET", "/v1/language-models/*", "xAI model details"),
        ("GET", "/v1/image-generation-models", "xAI model list"),
        ("GET", "/v1/image-generation-models/*", "xAI model details"),
        ("GET", "/v1/embedding-models", "xAI model list"),
        ("GET", "/v1/embedding-models/*", "xAI model details"),
        ("POST", "/v1/tokenize-text", "xAI token counting (free)"),
        # OpenRouter-style clients that add /api/v1 themselves, and OpenRouter's generation stats (by id)
        ("GET", "/api/v1/models", "model list"),
        ("GET", "/v1/generation", "OpenRouter: one generation's stats, by id"),
        ("GET", "/api/v1/generation", "OpenRouter: one generation's stats, by id (a client adding /api/v1 itself)"),
        # Ollama's own API on another computer: inference and model lists only (not pull/push/create/copy/delete)
        ("GET", "/", "a server's 'is it running' check (Ollama answers 'Ollama is running')"),
        ("GET", "/api/version", "Ollama version"),
        ("GET", "/api/tags", "Ollama model list"),
        ("GET", "/api/ps", "Ollama: models loaded now"),
        ("POST", "/api/show", "Ollama: one model's details"),
        ("POST", "/api/chat", "Ollama chat (counted)"),
        ("POST", "/api/generate", "Ollama generation (counted)"),
        ("POST", "/api/embed", "Ollama embeddings (counted)"),
        ("POST", "/api/embeddings", "Ollama embeddings, old form (counted)"),
    ],
    # Anthropic's API (docs.anthropic.com / platform.claude.com API reference)
    "anthropic": [
        ("POST", "/v1/messages", "chat (normally routed; a pass-through spelling of it)"),
        ("POST", "/v1/messages/count_tokens", "token counting (free): Claude Code, the address test"),
        ("POST", "/v1/complete", "legacy text completions (counted)"),
        ("GET", "/v1/models", "model list (Claude Code)"),
        ("GET", "/v1/models/*", "one model's details"),
        ("POST", "/v1/files", "upload a file to attach to a request (Files API; listing, reading or deleting is not)"),
        ("GET", "/api/hello", "Claude Code's start-up check (the provider answers 404; harmless)"),
    ],
    # Google's Gemini API (ai.google.dev/api): the model is part of the address
    "google": [
        ("POST", G + "/models/*:generateContent", "chat (normally routed)"),
        ("POST", G + "/models/*:streamGenerateContent", "chat (normally routed)"),
        ("POST", G + "/models/*:countTokens", "token counting (free): Gemini CLI, the address test"),
        ("POST", G + "/models/*:embedContent", "embeddings (counted)"),
        ("POST", G + "/models/*:batchEmbedContents", "several embeddings in one call, answered at once (counted)"),
        ("POST", G + "/models/*:predict", "Imagen images"),
        ("GET", G + "/models", "model list (Gemini CLI)"),
        ("GET", G + "/models/*", "one model's details"),
        ("POST", G + "/tunedModels/*:generateContent", "chat with a tuned model (normally routed)"),
        ("POST", G + "/tunedModels/*:streamGenerateContent", "chat with a tuned model (normally routed)"),
        ("POST", G + "/tunedModels/*:countTokens", "token counting (free)"),
        ("POST", "/upload" + G + "/files", "upload a file to attach to a request"),
        ("GET", G + "/files/*", "an uploaded file's state by name (a video is usable once ACTIVE); not the list"),
    ],
}

METHODS = ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS")


def _compile(template: str) -> re.Pattern:
    out = []
    for part in re.split(r"(\*)", template):
        out.append(r"[^/]+" if part == "*" else re.escape(part))
    return re.compile("".join(out), re.IGNORECASE)


def _expand(template: str) -> list[str]:
    return [template.replace(G, "/" + v) for v in _GOOGLE_VERSIONS] if G in template else [template]


_TABLE = {fam: [(m, _compile(t)) for m, tpl, _ in rows for t in _expand(tpl)] for fam, rows in ALLOWED.items()}


def check_entry(entry) -> str | None:
    """Why an `allowed_paths` entry is unusable, or None. Entries: "*" (every call), "/path-prefix" (any method) or
    "METHOD /path-prefix"."""
    if not isinstance(entry, str) or not entry.strip():
        return "each entry must be text"
    e = entry.strip()
    if e == "*":
        return None
    method, _, path = e.rpartition(" ")
    if method and method.strip().upper() not in METHODS:
        return f"{entry!r}: the method must be one of {', '.join(METHODS)}"
    if not path.startswith("/") or "?" in path or "#" in path:
        return f"{entry!r}: the path must start with / and have no ? or #"
    if any(seg in (".", "..") for seg in path.split("/")):
        return f"{entry!r}: the path must have no '.' or '..' segments"
    return None


def _prefix_match(path: str, prefix: str) -> bool:
    p, prefix = path.lower(), prefix.lower()
    if prefix.endswith("/"):
        return p.startswith(prefix) or p == prefix.rstrip("/")
    return p == prefix or p.startswith(prefix + "/") or p.startswith(prefix + ":")


def extra_allows(entries, method: str, path: str) -> bool:
    for e in entries or ():
        if not isinstance(e, str):
            continue
        e = e.strip()
        if e == "*":
            return True
        m, _, prefix = e.rpartition(" ")
        if m and m.strip().upper() not in (method, "GET" if method == "HEAD" else method):
            continue
        if _prefix_match(path, prefix):
            return True
    return False


def default_allows(family: str, method: str, path: str) -> bool:
    method = "GET" if method == "HEAD" else method
    return any(m == method and rx.fullmatch(path) for m, rx in _TABLE.get(family, ()))


def any_path(provider: str | None, base_url: str | None, local_hosts) -> bool:
    """A connection whose pass-through isn't checked: a model server on this computer (see the module docstring)."""
    return bool(provider and CATALOG.get(provider, {}).get("any_path_local")
                and (urlparse(base_url or "").hostname or "") in local_hosts)


def allowed(family: str, method: str, path: str, extra=None) -> bool:
    """Whether a pass-through call may go out with the stored key. `path`: clean (no doubled or trailing slashes,
    no query string). `extra`: the agent's allowed_paths."""
    method = (method or "").upper()
    if path.lower().startswith("/v1/v1/"):
        path = path[3:]   # a base address ending in /v1: the call it means (sent on as written, as before)
    return default_allows(family, method, path) or extra_allows(extra, method, path)
