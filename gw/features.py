# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Build-time feature switches. A build made with `packaging/build_bundle.py --no-subscriptions` writes
gw/_build_flags.py, which overrides these (the Docker image: `--build-arg GW_NO_SUBSCRIPTIONS=1`); the source tree has
none, so everything is in.

SUBSCRIPTIONS: personal subscription (sign-in) pass-through. Initech, Oct 30 (final, replacing Oct 7, Oct 21 and the
earlier Oct 30 notes): RESTRICTED. It stays out of beta and public builds, Claude Code's included, unless a provider
authorizes third-party intermediation in writing: the release workflow builds with --no-subscriptions unless a run
asks otherwise. The supported path is the user's own API keys, for every command-line coding agent. Where it is
included (this source tree, the live test instance), it is off by default, on only after the user switches it on,
and only for Claude Code (providers' `subscription_client`). Without it, sign-in traffic is always refused and the
dashboard has no switch for it. Gemini CLI's Google-account sign-in is refused in every build
(providers.refused_signin, on the Gate 1 branch).
"""
SUBSCRIPTIONS = True

try:
    from ._build_flags import *  # noqa: F401,F403
except ImportError:
    pass
