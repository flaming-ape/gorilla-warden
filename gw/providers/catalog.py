# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Connection presets shown in the dashboard: which adapter (format family) each uses and its default address.
Adding a provider: one adapter (if its format is new) plus an entry here."""
CATALOG = {
    "anthropic": {"label": "Anthropic (Claude)", "base_url": "https://api.anthropic.com", "fmt": "anthropic"},
    "openai": {"label": "OpenAI", "base_url": "https://api.openai.com", "fmt": "openai"},
    # xAI's API speaks the OpenAI format (docs.x.ai: OpenAI SDK with base_url https://api.x.ai/v1; checked Oct 29)
    "xai": {"label": "xAI (Grok)", "base_url": "https://api.x.ai", "fmt": "openai"},
    # Gemini's OpenAI-compatible address, API key as a bearer token (ai.google.dev/gemini-api/docs/openai; checked
    # Oct 29). Google's own generateContent format (Gemini CLI) is the "google" preset.
    "gemini": {"label": "Google Gemini (OpenAI-compatible)",
               "base_url": "https://generativelanguage.googleapis.com/v1beta/openai", "fmt": "openai"},
    # Google's own format (generateContent), for Gemini CLI with GEMINI_API_KEY (docs/design-google-adapter.md)
    "google": {"label": "Google Gemini (Gemini API, for Gemini CLI)",
               "base_url": "https://generativelanguage.googleapis.com", "fmt": "google"},
    # any OpenAI-compatible server; a local one (Ollama, vLLM, ...) may need no key. any_path_local: on this
    # computer its pass-through calls aren't checked against the allowed list (gw/providers/paths.py)
    "openai_compatible": {"label": "OpenAI-compatible (OpenRouter, local, ...)", "base_url": "", "fmt": "openai",
                          "key_optional": True, "any_path_local": True},
}
