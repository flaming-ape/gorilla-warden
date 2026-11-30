# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Which dashboard changes loosen protection (audit 2, the fixer's Q11; initech, Nov 24): those ask for the dashboard password
again, checked by the server (gw/ui.py `_loosen_check`), so a program that got hold of a signed-in browser's session
(an agent running as the user can read the browser's files) can't raise its own limits with it.

Loosening, per setting (each compared as it takes effect, after the config file's floors):
  - a limit (max_*, answer_cap): removed, or raised;
  - on_limit: "Stop the agent and warn me" (block) to "Just warn me" (warn);
  - allowed_models: the list removed (any model), or a model added;
  - allowed_paths: a pass-through path added beyond what was allowed;
  - loop_threshold: raised (more repeats before the loop stop);
  - unpriced: refuse < standin < allow (a model with no price counted for less);
  - standin_usd_per_mtok: removed, or either price lowered.
Lowering a limit, switching to Stop, arming, narrowing a list: no password. Resume, Release, Disarm and adding an
agent with no limit are always loosening (gw/ui.py), and so are a provider key's new address or API key, a new
provider key with an API key, and moving an agent to another provider key (third review, the fixer's F-001). A provider
key's name, plan or notes, and an agent's notes, name shown, color or job label: no password."""
from gw.names import NAME_SHOWN, quoted  # noqa: F401  (names in the window; gw/names.py)

LIMITS = ("max_tokens_per_hour", "max_tokens_per_day", "max_usd_per_hour", "max_usd_per_day",
          "max_job_tokens", "max_job_cost_usd", "answer_cap")
UNPRICED_RANK = {"refuse": 0, "standin": 1, "allow": 2}

# plain words for the dashboard (the initech's standing order: no codes on the main line)
ASK = "This change loosens protection. Type your dashboard password to confirm."
WRONG = "That password is wrong, so nothing was changed. Type your dashboard password to confirm."
NOTE = ("Changes that loosen protection ask for your dashboard password again. "
        "This stops an agent from raising its own limits.")

NAMES = {"max_tokens_per_hour": "tokens per hour", "max_tokens_per_day": "tokens per day",
         "max_usd_per_hour": "dollars per hour", "max_usd_per_day": "dollars per day",
         "max_job_tokens": "tokens per job", "max_job_cost_usd": "dollars per job", "answer_cap": "longest answer",
         "on_limit": "stop at the limit", "allowed_models": "allowed models", "allowed_paths": "allowed paths",
         "loop_threshold": "loop stop", "unpriced": "models with no price", "standin_usd_per_mtok": "stand-in price",
         "reconnect": "reconnect the agent", "delete": "delete the agent", "subscriptions": "subscription pass-through",
         "address": "the provider's address", "key": "the provider key", "connection": "the agent's provider key", "new token": "a new agent token",
         "warn only": "a limit that only warns"}


def _get(d, k):
    return d.get(k) if isinstance(d, dict) else getattr(d, k, None)


def loosened(old, new, loop_default: int = 6, on_limit_default: str = "warn") -> list[str]:
    """The settings `new` loosens compared with `old` (dicts or config objects, as they take effect). [] = none."""
    out = []
    for k in LIMITS:
        o, n = _get(old, k), _get(new, k)
        if o is not None and (n is None or n > o):
            out.append(k)
    if (_get(old, "on_limit") or on_limit_default) == "block" and (_get(new, "on_limit") or on_limit_default) != "block":
        out.append("on_limit")
    o, n = _get(old, "allowed_models"), _get(new, "allowed_models")
    if o is not None and (n is None or set(n) - set(o)):
        out.append("allowed_models")
    o, n = _get(old, "allowed_paths") or [], _get(new, "allowed_paths") or []
    if set(n) - set(o):
        out.append("allowed_paths")
    if (_get(new, "loop_threshold") or loop_default) > (_get(old, "loop_threshold") or loop_default):
        out.append("loop_threshold")
    if UNPRICED_RANK.get(_get(new, "unpriced") or "refuse", 0) > UNPRICED_RANK.get(_get(old, "unpriced") or "refuse", 0):
        out.append("unpriced")
    o, n = _get(old, "standin_usd_per_mtok"), _get(new, "standin_usd_per_mtok")
    if o is not None and (n is None or any(b < a for a, b in zip(o, n))):
        out.append("standin_usd_per_mtok")
    return out


def has_limit(settings) -> bool:
    """A new agent is "added with no limit" when none of its token or dollar limits is set."""
    return any(_get(settings, k) is not None for k in LIMITS if k.startswith("max_"))


def words(fields: list[str]) -> str:
    return ", ".join(("total: " if f.startswith("total: ") else "") + NAMES.get(f.removeprefix("total: "), f.removeprefix("total: "))
                     for f in fields)


# The password window names the change it approves (initech, Nov 26, item 26b): one plain sentence per change, e.g.
# 'Delete agent "coder".' or 'Raise the hourly token limit for agent "coder" to 5,000 tokens.'
LABEL = {"max_tokens_per_hour": "hourly token limit", "max_tokens_per_day": "daily token limit",
         "max_usd_per_hour": "hourly dollar limit", "max_usd_per_day": "24-hour dollar limit",
         "max_job_tokens": "token limit per job", "max_job_cost_usd": "dollar limit per job",
         "answer_cap": "longest-answer limit"}
UNPRICED_WORDS = {"refuse": "refused", "standin": "counted at a stand-in price", "allow": "let through at $0"}
SHOWN = 4      # at most this many sentences, then "and N more changes."


def amount(field: str, v) -> str:
    if v is None:
        return "none"
    if "usd" in field:
        return f"${float(v):,.2f}"
    return f"{int(v):,} tokens" if field != "loop_threshold" else f"{int(v)}"


def describe(fields: list, old, new, who: str, loop_default: int = 6) -> list[str]:
    """Sentences for loosened() fields of one agent (or of "new agent names" / "all agents together"), old -> new."""
    out = []
    for f in fields:
        k = f.removeprefix("total: ")
        n = _get(new, k)
        if k in LIMITS:
            out.append(f"Remove the {LABEL[k]} for {who}." if n is None
                       else f"Raise the {LABEL[k]} for {who} to {amount(k, n)}.")
        elif k == "on_limit":
            out.append(f"Set {who} to Just warn me at the limit, so it isn't stopped.")
        elif k == "allowed_models":
            more = sorted(set(n) - set(_get(old, k) or [])) if n is not None else []
            out.append(f"Let {who} use any model." if n is None else f"Let {who} use more models: {', '.join(more)}.")
        elif k == "allowed_paths":
            more = sorted(set(n or []) - set(_get(old, k) or []))
            out.append(f"Allow {who} more provider features: {', '.join(more)}.")
        elif k == "loop_threshold":
            out.append(f"Raise the loop number for {who} to {n or loop_default}.")
        elif k == "unpriced":
            out.append(f"Models with no price: {UNPRICED_WORDS.get(n or 'refuse', n)} for {who}.")
        elif k == "standin_usd_per_mtok":
            out.append(f"Remove the stand-in price for {who}." if n is None else
                       f"Lower the stand-in price for {who} to ${n[0]} in / ${n[1]} out per million tokens.")
        else:
            out.append(f"Change {NAMES.get(k, k)} for {who}.")
    return out


def _text(change: list, tail_one: str, tail_more: str) -> str:
    if not change:
        return tail_one
    shown = change[:SHOWN] + ([f"And {len(change) - SHOWN} more changes."] if len(change) > SHOWN else [])
    return " ".join(shown) + " " + (tail_one if len(change) == 1 else tail_more)


def ask(change: list) -> str:
    return _text(change, ASK, ASK.replace("This change loosens", "These changes loosen"))


def wrong(change: list) -> str:
    return _text(change, WRONG, WRONG)

