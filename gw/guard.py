# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Guardrails: spend and usage limits and model allowlists.

Checked before a request is forwarded, against usage already logged
(rolling windows: the last hour, the last 24 hours, and the whole job).
A single request can still take usage past a limit; the next one is caught.

By default a limit only WARNS: the request goes through, the event is
logged and the response carries an `X-GW-Warning` header, so agents are
never slowed down. Set `on_limit = "block"` on an agent to refuse
requests past its limits instead. Model allowlists always block.

Nearing a cap (the caution light's yellow, docs/beta-ui-list.md item 4): when asked (check(near=[...])), the
block-mode limits this request's usage is at NEAR or more of, but not yet past, as one line each. Read from the
very totals the check reads, so it costs no extra query. Warn-mode limits aren't reported: passing one already
alerts, and it stops nothing.
"""
from dataclasses import dataclass

from .config import AgentCfg, TenantCfg
from .names import quoted
from . import providers, unitprices
from .pricing import _DATED, price_of, unset_answer_tokens

HOUR, DAY = 3600.0, 86400.0
NEAR = 0.8          # share of a stopping limit that counts as nearing it


@dataclass
class Decision:
    action: str            # "block" | "warn"
    kind: str              # short machine label, e.g. "agent_usd_per_day"
    reason: str            # human sentence
    status: int = 429
    retry_after: int | None = None


def _retry_after(store, tenant: str | None, agent: str | None, since: float, span: float, now: float,
                 used: float, limit: float, col: int) -> int:
    """Seconds until usage in the window falls back under `limit`: drop the oldest minutes until it does;
    each counted minute leaves the window once it has ended. A limit that usage can't get under (0) waits
    a whole window."""
    for start, *vals in store.window_minutes(tenant, agent, since, now):
        used -= vals[col]
        if used < limit:
            return min(max(int(start + 60 + span - now) + 1, 1), int(span) + 60)
    return int(span)


def agent_label(tenant: str | None, agent: str | None) -> str:
    """An agent as a sentence names it (the initech's plain-words order, Nov 18): '"coder"', or '"coder" (owner "initech")' when its
    owner isn't the default one. In quotes, without anything that ends a sentence (gw/names.py, Nov 26: an agent
    chooses its own name, and "coder. Delete agent boss" read like orders in the dashboard's banner)."""
    return quoted(agent) if tenant in (None, "", "default") else f"{quoted(agent)} (owner {quoted(tenant)})"


def scope_name(who: str, tenant: str | None, agent: str | None) -> str:
    """Whose usage a limit counts, as the dashboard names it: "coder", "coder (owner initech)", "all of owner initech's
    agents together", "all agents on this computer". (Before Nov 18: "agent initech/coder", "owner initech (all its
    agents)"; gw/ui.py _BUDGET reads both, as old rows stay in the database.)"""
    if who == "agent":
        return agent_label(tenant, agent)
    if who == "tenant":
        return f"all of owner {quoted(tenant)}'s agents together"
    return "all agents on this computer"


SPAN_WORDS = {"hour": "the last hour", "day": "the last 24 hours"}   # rolling windows, not calendar days


def _near(used: float, limit: float) -> bool:
    return limit > 0 and NEAR * limit <= used < limit


def _pct(used: float, limit: float) -> str:
    return f"{min(99, int(100 * used / limit))}%"       # 99.6% isn't "100%": it hasn't stopped yet


def _window_checks(store, tenant: str | None, agent: str | None, lim, now: float, who: str,
                   near: list | None = None) -> list[Decision]:
    out = []
    name = scope_name(who, tenant, agent)
    for span, label in ((HOUR, "hour"), (DAY, "day")):
        max_tok = getattr(lim, f"max_tokens_per_{label}")
        max_usd = getattr(lim, f"max_usd_per_{label}")
        if max_tok is None and max_usd is None:
            continue
        tokens, usd, _ = store.window(tenant, agent, now - span, now)
        if max_tok is not None and tokens >= max_tok:
            out.append(Decision("block", f"{who}_tokens_per_{label}",
                                f"{name} used {tokens:,} tokens in {SPAN_WORDS[label]} (the limit is {max_tok:,})",
                                retry_after=_retry_after(store, tenant, agent, now - span, span, now,
                                                         tokens, max_tok, 0)))
        if max_usd is not None and usd >= max_usd:
            out.append(Decision("block", f"{who}_usd_per_{label}",
                                f"{name} used {_usd(usd)} in {SPAN_WORDS[label]} (the limit is {_usd(max_usd)})",
                                retry_after=_retry_after(store, tenant, agent, now - span, span, now,
                                                         usd, max_usd, 1)))
        if near is not None:
            if max_tok is not None and _near(tokens, max_tok):
                near.append(f"{name} used {_pct(tokens, max_tok)} of the {span_limit(label)} token limit "
                            f"({tokens:,} of {max_tok:,} tokens in {SPAN_WORDS[label]})")
            if max_usd is not None and _near(usd, max_usd):
                near.append(f"{name} used {_pct(usd, max_usd)} of the {span_limit(label)} spend limit "
                            f"({_usd(usd)} of {_usd(max_usd)} in {SPAN_WORDS[label]})")
    return out


def span_limit(label: str) -> str:
    return {"hour": "1-hour", "day": "24-hour"}[label]


def _usd(x: float) -> str:
    """Dollars for a limit message: cents, or more digits below a dime so a small budget doesn't read
    "$0.00 (limit $0.00)"."""
    return f"${x:.2f}" if x >= 0.1 or x == 0 else f"${x:.4f}".rstrip("0")


def model_allowed(ac: AgentCfg, model: str) -> bool:
    """The agent's model list (None = any model); a dated snapshot of an allowed model counts as allowed."""
    return ac.allowed_models is None or model in ac.allowed_models or _DATED.sub("", model) in ac.allowed_models


def dollar_limited(ac: AgentCfg, tc: TenantCfg, mc: TenantCfg | None = None) -> bool:
    """A dollar limit set to stop covers this agent: its own, its job's, its tenant's or this computer's."""
    return ac.on_limit == "block" and any(
        getattr(c, k, None) is not None for c in (ac, tc, mc) if c is not None
        for k in ("max_usd_per_hour", "max_usd_per_day", "max_job_cost_usd"))


_USD_LIMITS = ("max_usd_per_hour", "max_usd_per_day", "max_job_cost_usd")
_TOKEN_LIMITS = ("max_tokens_per_hour", "max_tokens_per_day", "max_job_tokens")


def reservation_warnings(ac: AgentCfg, models, native_only: bool = False) -> list[str]:
    """Stop-mode limits smaller than one request of this agent that sets no max_tokens (initech, Nov 5, #5 fix 1): such
    a request reserves its longest possible answer (32,768 tokens, the model's own maximum where known, or the
    agent's answer cap), so every one would be refused before sending. models: the agent's model list, else the
    models it used lately; the priciest one priced is named. Shown when the limit is saved and on the agent's
    card; a warning only, never a reason to refuse the setting.
    native_only: the agent reaches its models only in their provider's own format; where that format always
    carries an answer length (Anthropic's max_tokens), such a model can't send a request without one and is left
    out (with no other model left, nothing to warn about). Through another format (an OpenAI-format gateway, say)
    the length can be left out, so those models still count (gw/providers: native_format_sets_length)."""
    if ac.on_limit != "block":
        return []
    if native_only:
        models = [m for m in (models or ()) if not (isinstance(m, str) and providers.native_format_sets_length(m))]
        if not models:
            return []
    priced = [(m, price_of(m)) for m in dict.fromkeys(models or ()) if isinstance(m, str) and m]
    priced = [(m, p) for m, p in priced if p is not None]
    out = []
    usd_lim = [getattr(ac, k) for k in _USD_LIMITS if getattr(ac, k) is not None]
    if usd_lim and priced and ac.billing != "subscription":   # a subscription's dollars never count
        m, usd = max(((m, unset_answer_tokens(m, ac.answer_cap) * p.output / 1e6) for m, p in priced),
                     key=lambda x: x[1])
        if usd > min(usd_lim):
            out.append(f"This limit is smaller than one request on {m}: when the agent doesn't say how long its "
                       f"answer may be, Gorilla Warden has to hold back ${usd:.2f} for the longest possible answer. "
                       "Choose an answer cap below, or raise the limit.\nAdvanced: the agent's own setting for "
                       "this is max_tokens.")
    tok_lim = [getattr(ac, k) for k in _TOKEN_LIMITS if getattr(ac, k) is not None]
    if tok_lim:
        names = [m for m, _ in priced] or [m for m in (models or ()) if isinstance(m, str) and m]
        m, tok = max(((m, unset_answer_tokens(m, ac.answer_cap)) for m in names),
                     key=lambda x: x[1], default=(None, unset_answer_tokens("", ac.answer_cap)))
        if tok > min(tok_lim):
            on = f" on {m}" if m else ""
            out.append(f"This limit is smaller than one request{on}: when the agent doesn't say how long its "
                       f"answer may be, Gorilla Warden has to hold back {tok:,} tokens for the longest possible "
                       "answer. Choose an answer cap below, or raise the limit.\nAdvanced: the agent's own setting "
                       "for this is max_tokens.")
    return out


def unpriced_refused(model: str | None, ac: AgentCfg, tc: TenantCfg, mc: TenantCfg | None, local: bool) -> bool:
    """A model with no price, for an agent whose dollar limit stops it: its cost would count as $0, so the limit
    couldn't hold (audit F-001, initech, Nov 2). Not for a model server on this computer (it really costs
    nothing), nor an agent set to count such models at a stand-in price or to allow them."""
    return (model is not None and not local and ac.unpriced == "refuse" and dollar_limited(ac, tc, mc)
            and price_of(model) is None and not unitprices.priced(model))


def unpriced_words(model: str, tenant: str | None, agent: str | None, what: str = "") -> str:
    """Why a model with no price was refused, with the steps to let it through (the options: config.py unpriced)."""
    name = agent_label(tenant, agent)
    return (f"it doesn't know the price of {model}{what}, and {name} has a dollar limit set to stop, which can't "
            f"count a model with no price. To let it through: 1. Open the Gorilla Warden dashboard, Active AI Agents. "
            f"2. Open {name}'s Settings. 3. Under Models with no price, choose to count it at a price you give, or to "
            "allow it")


def check(store, tenant: str, agent: str, job: str, model: str, now: float,
          ac: AgentCfg, tc: TenantCfg, mc: TenantCfg | None = None, near: list | None = None,
          local: bool = False) -> list[Decision]:
    """All limits this request runs into, most severe first. model None: a call that names no model (a file
    upload, say): limits apply, the model policy has nothing to check. `near`, a list: the block-mode limits
    this request is nearing are appended to it, one line each (see NEAR). local: the agent's provider is a model
    server on this computer."""
    if model is not None and not model_allowed(ac, model):
        return [Decision("block", "model_not_allowed",
                         f"model {model} is not allowed for {agent_label(tenant, agent)} "
                         f"(allowed: {', '.join(ac.allowed_models) or 'none'})", status=403)]
    if unpriced_refused(model, ac, tc, mc, local):
        return [Decision("block", "unpriced_model", unpriced_words(model, tenant, agent), status=403)]
    found = []
    near = near if near is not None and ac.on_limit == "block" else None
    if job != "-" and (ac.max_job_tokens is not None or ac.max_job_cost_usd is not None):
        tokens, usd = store.job_usage(tenant, agent, job)
        if ac.max_job_tokens is not None and tokens >= ac.max_job_tokens:
            found.append(Decision("block", "job_tokens", f"job {quoted(job)} of {agent_label(tenant, agent)} used "
                                  f"{tokens:,} tokens (the limit is {ac.max_job_tokens:,}; a job limit doesn't reset)", status=400))
        if ac.max_job_cost_usd is not None and usd >= ac.max_job_cost_usd:
            found.append(Decision("block", "job_usd", f"job {quoted(job)} of {agent_label(tenant, agent)} used "
                                  f"{_usd(usd)} (the limit is {_usd(ac.max_job_cost_usd)}; a job limit doesn't reset)", status=400))
        if near is not None and ac.max_job_tokens is not None and _near(tokens, ac.max_job_tokens):
            near.append(f"job {quoted(job)} of {agent_label(tenant, agent)} used {_pct(tokens, ac.max_job_tokens)} of the token "
                        f"limit ({tokens:,} of {ac.max_job_tokens:,} tokens)")
        if near is not None and ac.max_job_cost_usd is not None and _near(usd, ac.max_job_cost_usd):
            near.append(f"job {quoted(job)} of {agent_label(tenant, agent)} used {_pct(usd, ac.max_job_cost_usd)} of the spend "
                        f"limit ({_usd(usd)} of {_usd(ac.max_job_cost_usd)})")
    found += _window_checks(store, tenant, agent, ac, now, "agent", near)
    found += _window_checks(store, tenant, None, tc, now, "tenant", near)
    if mc is not None:
        found += _window_checks(store, None, None, mc, now, "machine", near)
    if ac.on_limit != "block":
        for d in found:
            d.action = "warn"
    return found


def remaining(store, tenant: str, agent: str, job: str, now: float, ac: AgentCfg, tc: TenantCfg,
              mc: TenantCfg | None = None) -> dict:
    """Headroom left under every block-mode limit that covers this request, from logged spend:
    {scope_key: {"usd": left or None, "tokens": left or None}}. Used to reserve budget for requests in
    flight (admission.py), which logged spend can't see yet. Warn-mode limits are not reserved."""
    if ac.on_limit != "block":
        return {}
    scopes = {}
    for span, label in ((HOUR, "hour"), (DAY, "day")):
        for who, lim, tenant_arg, agent_arg in (("agent", ac, tenant, agent), ("tenant", tc, tenant, None),
                                                ("machine", mc, None, None)):
            if lim is None:
                continue
            mt, mu = getattr(lim, f"max_tokens_per_{label}"), getattr(lim, f"max_usd_per_{label}")
            if mt is None and mu is None:
                continue
            tok, usd, _ = store.window(tenant_arg, agent_arg, now - span, now)
            key = ("machine:*:*:" + label if who == "machine" else
                   f"{who}:{tenant}:{agent if who == 'agent' else '*'}:{label}")
            scopes[key] = {"usd": None if mu is None else max(0.0, mu - usd),
                           "tokens": None if mt is None else max(0, mt - tok),
                           "cap_usd": mu, "cap_tokens": mt}
    if job != "-" and (ac.max_job_tokens is not None or ac.max_job_cost_usd is not None):
        tok, usd = store.job_usage(tenant, agent, job)
        scopes[f"job:{tenant}:{agent}:{job}"] = {"usd": None if ac.max_job_cost_usd is None else max(0.0, ac.max_job_cost_usd - usd),
                                         "tokens": None if ac.max_job_tokens is None else max(0, ac.max_job_tokens - tok),
                                         "cap_usd": ac.max_job_cost_usd, "cap_tokens": ac.max_job_tokens}
    return scopes


def too_big(scope: dict, usd: float, tokens: int) -> bool:
    """This request alone may cost more than the whole limit allows: waiting can never let it through."""
    return ((scope.get("cap_usd") is not None and usd > scope["cap_usd"])
            or (scope.get("cap_tokens") is not None and tokens > scope["cap_tokens"]))


def budget_retry_after(store, key: str, scope: dict, usd: float, tokens: int, now: float) -> int | None:
    """For a request a rolling-window limit refused before sending (its largest possible cost didn't fit in what's
    left): seconds until enough logged usage leaves the window for it to fit, or None for a job limit (it doesn't
    roll). In-flight requests aren't counted here: they finish within seconds."""
    who, tenant, agent, label = (key.split(":", 3) + ["", "", ""])[:4]
    if label not in SPAN_WORDS:
        return None
    span = HOUR if label == "hour" else DAY
    t_arg, a_arg = (None, None) if who == "machine" else (tenant, agent if who == "agent" else None)
    tok, used_usd, _ = store.window(t_arg, a_arg, now - span, now)
    waits = [1]
    if scope.get("cap_tokens") is not None and tok + tokens > scope["cap_tokens"]:
        waits.append(_retry_after(store, t_arg, a_arg, now - span, span, now, tok, scope["cap_tokens"] - tokens + 1, 0))
    if scope.get("cap_usd") is not None and used_usd + usd > scope["cap_usd"]:
        waits.append(_retry_after(store, t_arg, a_arg, now - span, span, now, used_usd, scope["cap_usd"] - usd + 1e-12, 1))
    return max(waits)


def describe_budget(key: str, scope: dict, usd: float, tokens: int, held_usd: float = 0.0, held_tokens: int = 0) -> str:
    """Why a request was refused before sending, in the logged-usage refusal's words: "agent initech/a used 445 tokens in
    the last hour (limit 700); this request may use up to 600 more". Only the limit(s) it wouldn't fit in."""
    who, tenant, agent, rest = (key.split(":", 3) + ["", "", ""])[:4]
    name = f"job {quoted(rest)} of {agent_label(tenant, agent)}" if who == "job" else scope_name(who, tenant, agent)
    when = "" if who == "job" else f" in {SPAN_WORDS.get(rest, 'the window')}"
    parts = []
    cap, left = scope.get("cap_tokens"), scope.get("tokens")
    if cap is not None and left is not None and held_tokens + tokens > left:
        parts.append(f"{name} used {max(0, cap - left):,} tokens{when} (the limit is {cap:,}); this request may use up to "
                     f"{tokens:,} more" + (f", and requests in flight hold {held_tokens:,}" if held_tokens else ""))
    cap, left = scope.get("cap_usd"), scope.get("usd")
    if cap is not None and left is not None and held_usd + usd > left:
        parts.append(f"{name} used {_usd(max(0.0, cap - left))}{when} (the limit is {_usd(cap)}); this request may cost up "
                     f"to {_usd(usd)} more" + (f", and requests in flight hold {_usd(held_usd)}" if held_usd else ""))
    return "; ".join(parts) or f"it would go over {describe_scope(key)}"


def describe_scope(key: str) -> str:
    """A remaining() scope key in words: "agent:initech:coder:hour" -> "the 1-hour limit of coder (owner initech)"."""
    who, tenant, agent, rest = (key.split(":", 3) + ["", "", ""])[:4]
    if who == "job":
        return f"the limit of job {quoted(rest)} of {agent_label(tenant, agent)}"
    span = span_limit(rest) if rest in SPAN_WORDS else rest
    return f"the {span} limit {'of' if who == 'agent' else 'for'} {scope_name(who, tenant, agent)}"


def rule_kind(rules: str) -> str | None:
    """"loop", "block", "watch", "warn" or "near" (past NEAR of a stopping limit) for a request's rules, or None: entries matched whole, as in event_words."""
    entries = [r for r in (rules or "").split(",") if r]
    if "loop_halt" in entries:
        return "loop"
    if any(r.startswith("blocked:") for r in entries):
        return "block"
    if any(r.startswith("watch_stop:") for r in entries) or "watch_loop" in entries:
        return "watch"      # switched off (watch only): would have stopped, went through (initech, Nov 13)
    if any(r.startswith("limit_warn:") for r in entries):
        return "warn"
    if "near_limit" in entries:
        return "near"
    return None


def event_words(rules: str, err) -> str:
    """A limit event in plain words (#8): "agent initech/x used 445 tokens in the last hour (limit 100); kept going".
    Rule entries are matched whole: a pass-through rule holds a path the agent chose ("passthrough:/x/blocked:y").
    Rows from before the reason was kept with warnings show the limit's name."""
    rules, err = [r for r in (rules or "").split(",") if r], str(err or "")
    blocked = [r.split(":", 1)[1] for r in rules if r.startswith("blocked:")]
    warned = [r.split(":", 1)[1].replace("_", " ") for r in rules if r.startswith("limit_warn:")]
    if "loop_halt" in rules:
        return err.removeprefix("halted: ") or "a runaway loop was stopped"
    if blocked:
        return (err.removeprefix("blocked: ") or blocked[0].replace("_", " ")) + "; stopped"
    if "watch_loop" in rules or any(r.startswith("watch_stop:") for r in rules):
        # switched off (watch only): an armed Warden would have stopped it
        return (err.removeprefix("warned: ") or "a limit set to stop was passed") + \
            "; watch only: not stopped (an armed Warden would have stopped it)"
    if err.startswith("warned: "):
        return err.removeprefix("warned: ") + "; kept going"
    if warned:   # a later outcome took the error column (the agent hung up): both said
        return ", ".join(warned) + " limit passed; kept going" + (f" ({err})" if err else "")
    if err.startswith("nearing: "):
        return err.removeprefix("nearing: ") + "; not stopped yet"
    if "near_limit" in rules:   # a later outcome took the error column
        return "nearing a limit set to stop" + (f" ({err})" if err else "")
    return err
