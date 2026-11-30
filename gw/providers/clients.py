# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Agent programs Gorilla Warden can connect on this computer (onboarding, gw/connect.py): where each keeps the
setting that says where to send, and what goes in it. Adding a program means one entry here.

format "json": a JSON settings file; keys = the path to the setting inside it.
format "toml": a TOML file; keys = [a top-level key] (top-level keys come before the first [table]).
format "yaml": a YAML file; keys = [top-level section, key] in a flat section (gw/connect.py refuses other shapes).
format "env":  the user's permanent environment variables (vars: name -> what follows the agent's address).
dir_env moves the program's settings folder (the program's own variable); binary = its command, for detection.
suffix: what follows the agent's address (OpenAI-format clients add /v1).
platforms: where it's offered (default: everywhere). forward: the program sends to its own endpoint, so Gorilla
Warden must forward the agent there (a connection made by the dashboard; gw/connect.py forward_target).
"""

CLIENTS = {
    # Claude Code applies the "env" block of its settings file at start (Claude Code settings documentation)
    "claude-code": {"label": "Claude Code", "restart": False, "binary": "claude", "format": "json",
                    "dir_env": "CLAUDE_CONFIG_DIR", "dir": ".claude", "file": "settings.json",
                    "keys": ["env", "ANTHROPIC_BASE_URL"], "suffix": "",
                    # how it signs in (initech, Nov 15, review 7 note 4): an API key wins over the Claude plan sign-in;
                    # the sign-in is in .credentials.json (Linux, Windows) or recorded in ~/.claude.json (also macOS)
                    "signin": [{"is": "key", "env": ["ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"]},
                               {"is": "key", "file": "settings.json",
                                "any": [["env", "ANTHROPIC_API_KEY"], ["env", "ANTHROPIC_AUTH_TOKEN"], ["apiKeyHelper"]]},
                               {"is": "subscription", "file": ".credentials.json", "any": [["claudeAiOauth"]]},
                               {"is": "subscription", "file": "home:.claude.json", "any": [["oauthAccount"]]}]},
    # checked with the real Codex CLI 0.160.0 against a local stub (one line; its own login and key keep working)
    "codex": {"label": "Codex CLI", "restart": False, "binary": "codex", "format": "toml",
              "dir_env": "CODEX_HOME", "dir": ".codex", "file": "config.toml",
              "keys": ["openai_base_url"], "suffix": "/v1",
              # ChatGPT sign-in (auth.json auth_mode "chatgpt", or its tokens) unless an API key is chosen or set
              "signin": [{"is": "key", "file": "config.toml", "equals": [["preferred_auth_method"], "apikey"]},
                         {"is": "subscription", "file": "auth.json", "equals": [["auth_mode"], "chatgpt"]},
                         {"is": "key", "file": "auth.json", "equals": [["auth_mode"], "apikey"]},
                         {"is": "key", "file": "auth.json", "any": [["OPENAI_API_KEY"]]},
                         {"is": "subscription", "file": "auth.json", "any": [["tokens"]]},
                         {"is": "key", "env": ["OPENAI_API_KEY"]}]},
    # Hermes Agent honours model.base_url for provider "custom" (hermes_cli/runtime_provider.py; loopback addresses
    # are trusted); other providers ignore or override it, so only that setup is connected
    "hermes": {"label": "Hermes Agent", "restart": False, "binary": "hermes", "format": "yaml",
               "dir_env": "HERMES_HOME", "dir": ".hermes", "file": "config.yaml",
               "keys": ["model", "base_url"], "suffix": "/v1", "platforms": ["linux", "darwin"],
               # base_url is its endpoint only for provider "custom"; CUSTOM_BASE_URL (environment or the .env in
               # its folder) overrides it; api_base / another api_mode would change what it sends
               "forward": {"provider": "custom", "connection": "openai_compatible", "env": "CUSTOM_BASE_URL", "dotenv": ".env",
                           "what": 'its own OpenAI-compatible address (provider "custom", e.g. a local Ollama)',
                           "unchanged": {"api_base": "", "api_mode": "chat_completions"}}},
    # the Anthropic and OpenAI SDKs read these when no address is passed in code
    "python-apps": {"label": "Python apps (Anthropic and OpenAI SDKs)", "restart": True, "format": "env",
                    "vars": {"ANTHROPIC_BASE_URL": "", "OPENAI_BASE_URL": "/v1"},
                    # the SDKs send an API key; there's no plan sign-in to pass through
                    "signin": [{"is": "key", "always": True}]},
}
