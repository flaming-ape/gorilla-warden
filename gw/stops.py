# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Resume and Release (initech, Nov 12): what stopped an agent, in words and numbers, and what a person can do about it.

Resume, for an agent stopped by a limit: the limit that stopped it is raised (Option A only: it stays raised), through
the registry the way the Limits page edits limits, so every proxy process reloads it and the agent's next request
goes through. Which limit, from the stopped request's log row: its `blocked:<kind>` rule, and for a refusal before
sending (a request's longest possible answer didn't fit) the `over:<kind>` and `need:<amount>` entries the proxy adds.

  agent's own hour/day limit   a registered agent: its own setting. An agent Warden doesn't know by name: the
                               dashboard's limits for unknown agents (shared by every such agent: said so). A name
                               the config file lists: set there, so no Resume (the dashboard can't change it)
  all agents (the total)       the dashboard's total (shared by every agent: said so). Where the config file's
                               [machine] sets the same limit, the lower one counts: a raise above it is refused,
                               and when the config's value is the one stopping the agent, no Resume
  an owner's agents (tenant)   only set in the config file ([tenants."..."]): no Resume, the line says so
  a job                        no Resume: only that job is stopped; a new job runs anyway
  one request over the limit   Resume; the new limit must cover that request (prefilled so it does)

Release, for an agent stopped by the loop stop: what the stopped request's row kept of each loop it was in
(`loop_run:` entries, gw/rules.py LoopHit) goes into the registry (user_actions), which every proxy process reloads;
the loop stop then lets that run go `loop_threshold` more repeats before stopping it again (gw/rules.py loop_check),
for 24 hours (registry RELEASE_KEEP_S). Both are kept as rows the Limit events list shows.

Everything is worked out again on the server when the person confirms: what the browser shows is never trusted.
"""
import math
import re
import time

from . import guard
from .registry import RegistryError, total_cfg, unknown_cfg
from .rules import parse_loop_runs
from .store import window as usage_window

_LIMIT = re.compile(r"^(agent|tenant|machine)_(usd|tokens)_per_(hour|day)$|^job_(usd|tokens)$")
SPAN = {"hour": 3600.0, "day": 86400.0}
LAST = {"hour": "in the last hour", "day": "in the last 24 hours"}
LOOP_RULE_WORDS = {
    "c": "The same tool call returned identical results {n} times.",
    "r": "The same tool call returned identical results {n} times.",
    "e": "The same incoming message arrived {n} times and the agent only acknowledged it.",
    "i": "The agent acknowledged {n} automatic notifications in a row without doing anything.",
}
RELEASE_WARNING = ("Your agent got stuck repeating itself. Check what it was doing before you release it. Releasing "
                   "this stop doesn't fix your agent. It only lets it keep working. If it loops again, Gorilla Warden "
                   "will stop it again.")
CONTINUE_LINE = "If your agent already ended its run, tell it to continue."


class ResumeError(RegistryError):
    """Refused in plain words (a 400 with the message, as other dashboard edits)."""


def usd_text(x: float, up: bool = False) -> str:
    """Dollars as the limits say them; up: rounded up, so "more than $X" is never already met by $X."""
    if up:
        step = 0.01 if x >= 0.1 or x == 0 else 0.0001
        x = math.ceil(round(x / step, 6)) * step
    return guard._usd(x)


def amount_text(unit: str, x, up: bool = False) -> str:
    return usd_text(float(x), up) if unit == "usd" else f"{int(math.ceil(x)):,} tokens"


def of_text(unit: str, used, cap) -> str:
    """"$0.52 of $0.50", "445 of 100 tokens" (the initech's words: the unit once, at the end)."""
    if unit == "usd":
        return f"{usd_text(float(used))} of {usd_text(float(cap))}"
    return f"{int(math.ceil(used)):,} of {int(math.ceil(cap)):,} tokens"


def nice_up(x: float, unit: str):
    """Up to two significant figures: 0.1234 -> 0.13, 123,456 -> 130,000 (a prefill a person reads at a glance)."""
    if x <= 0:
        return 0.01 if unit == "usd" else 1000
    mag = 10 ** (math.floor(math.log10(x)) - 1)
    v = math.ceil(round(x / mag, 6)) * mag
    if unit == "usd":
        return round(v, 4) if v < 0.1 else round(v, 2)
    return max(int(v), 1)


def parse(rules: str) -> dict | None:
    """What a stopped request's rules say stopped it, or None."""
    entries = [r for r in (rules or "").split(",") if r]
    if "loop_halt" in entries:
        return {"type": "loop", "runs": parse_loop_runs(rules)}
    blocked = [r[8:] for r in entries if r.startswith("blocked:")]
    if not blocked:
        return None
    kind = blocked[0]
    over = next((r[5:] for r in entries if r.startswith("over:")), None)
    need = next((r[5:] for r in entries if r.startswith("need:")), None)
    try:
        need = float(need) if need is not None else None
    except ValueError:
        need = None
    limit = over if kind in ("request_over_limit", "budget_in_flight") else kind
    if not limit or not _LIMIT.match(limit):
        return {"type": "other", "block": kind}
    return {"type": "limit", "block": kind, "limit": limit, "need": need, "oversized": kind == "request_over_limit"}


def latest_stop(db, tenant: str, agent: str, now: float) -> dict | None:
    """The agent's latest stop in the last 24 hours that nothing has ended since (a request that went through, a
    person's Resume or Release): {ts, job, rules, error, status}, or None."""
    rows = db.execute("SELECT ts, job, status, rules, error FROM requests WHERE tenant=? AND agent=? AND ts>? AND "
                      "(rules LIKE '%blocked:%' OR rules LIKE '%loop_halt%') ORDER BY ts DESC LIMIT 20",
                      (tenant, agent, now - 86400)).fetchall()
    stop = next(({"ts": ts, "job": job, "status": st, "rules": r, "error": e} for ts, job, st, r, e in rows
                 if guard.rule_kind(r or "") in ("block", "loop")), None)
    if stop is None:
        return None
    ok = db.execute("SELECT MAX(ts) FROM requests WHERE tenant=? AND agent=? AND ts>? AND status=200",
                    (tenant, agent, stop["ts"])).fetchone()[0]
    if ok is not None:
        return None
    if acted_since(db, tenant, agent, stop["ts"]):
        return None
    return stop


def acted_since(db, tenant: str, agent: str, ts: float) -> bool:
    try:
        return db.execute("SELECT 1 FROM user_actions WHERE tenant=? AND agent=? AND ts>=? "
                          "AND action IN ('resume', 'release') LIMIT 1",
                          (tenant, agent, ts)).fetchone() is not None
    except Exception:     # a log without the registry's tables (a report on a copied file)
        return False


def _agent_cfg(reg, cfg, tenant: str, agent: str):
    """(the agent's limits as the proxy applies them, where its own limits live: "agent" | "unknown" | "config",
    the registered agent or None)."""
    hit = reg.by_name(tenant, agent) if reg else None
    if hit and hit[0].tenant == tenant and hit[0].name == agent:
        a = hit[0]
        return a.cfg(cfg.agent(tenant, agent)), "agent", a
    base = cfg.agent(tenant, agent)
    if f"{tenant}/{agent}" in cfg.agents:
        return base, "config", None
    return unknown_cfg(reg.unknown_agents(), base) if reg else base, "unknown", None


class BatchedUsage:
    """Window totals for many stopped agents at once (the dashboard's snapshot): one grouped read per window and
    level, not one per agent, so the snapshot's statements don't grow with the agents (tests/test_flow_scale.py)."""
    def __init__(self, db, now: float):
        self.db, self.now, self.got = db, now, {}

    def __call__(self, tenant, agent, span: float):
        if tenant is None:
            return usage_window(self.db, None, None, self.now - span, self.now)[:2]
        level = "agent" if agent is not None else "tenant"
        key = (level, span)
        if key not in self.got:
            lo, hi = int((self.now - span) // 60), int(self.now // 60) + 1
            if level == "agent":
                rows = self.db.execute("SELECT tenant, agent, COALESCE(SUM(tokens),0), COALESCE(SUM(usd),0) FROM "
                                       "usage_minute WHERE minute>=? AND minute<=? GROUP BY tenant, agent", (lo, hi))
                self.got[key] = {(t, a): (tk, u) for t, a, tk, u in rows}
            else:
                rows = self.db.execute("SELECT tenant, COALESCE(SUM(tokens),0), COALESCE(SUM(usd),0) FROM tenant_minute "
                                       "WHERE minute>=? AND minute<=? GROUP BY tenant", (lo, hi))
                self.got[key] = {(t, None): (tk, u) for t, tk, u in rows}
        return self.got[key].get((tenant, agent), (0, 0.0))


def describe(db, reg, cfg, tenant: str, agent: str, stop: dict, now: float | None = None, usage=None) -> dict:
    """The stop in words and numbers for the dashboard: the line on the agent's row, what the pop-up says, and
    what Resume or Release would do. action: "resume", "release" or None (no button)."""
    now = now or time.time()
    p = parse(stop.get("rules") or "")
    base = {"tenant": tenant, "agent": agent, "ts": stop.get("ts"), "action": None}
    if p is None or p["type"] == "other":
        words = guard.event_words(stop.get("rules") or "", stop.get("error"))
        return {**base, "kind": "other", "line": f"Stopped: {words.removesuffix('; stopped')}"}
    if p["type"] == "loop":
        ac, _, _ = _agent_cfg(reg, cfg, tenant, agent)
        thr = ac.loop_threshold or cfg.loop_threshold
        rule = p["runs"][0][0] if p["runs"] else "c"
        n = thr + 2 if rule == "i" else thr
        return {**base, "kind": "loop", "line": "Stopped: loop. " + LOOP_RULE_WORDS[rule].format(n=n),
                "threshold": thr, "warning": RELEASE_WARNING,
                "action": "release" if p["runs"] else None,
                **({} if p["runs"] else {"why_not": "This stop is from before Release was added; tell the agent to "
                                                    "try something else instead."})}
    m = _LIMIT.match(p["limit"])
    who, unit, label = (m.group(1), m.group(2), m.group(3)) if m.group(1) else ("job", m.group(4), None)
    field = f"max_{unit}_per_{label}" if who != "job" else ("max_job_cost_usd" if unit == "usd" else "max_job_tokens")
    what = "spend limit" if unit == "usd" else "token limit"
    ac, own, reg_agent = _agent_cfg(reg, cfg, tenant, agent)
    out = {**base, "kind": "limit", "limit": p["limit"], "unit": unit, "window": label, "field": field,
           "oversized": p["oversized"], "need": p["need"]}
    if who == "job":
        job = stop.get("job") or "-"
        tok, usd = _job_usage(db, tenant, agent, job)
        used, cap = (usd if unit == "usd" else tok), getattr(ac, field)
        nums = f"{of_text(unit, used, cap or 0)} for job {job}"
        return {**out, "scope": "job", "used": used, "cap": cap,
                "line": f"Stopped: job {what} ({nums}). Only this job is stopped; a new job runs anyway.",
                "why_not": "A job limit stops only that job: a new job runs anyway, so there is nothing to resume."}
    span = SPAN[label]
    t_arg, a_arg = (None, None) if who == "machine" else (tenant, agent if who == "agent" else None)
    tok, usd = (usage(t_arg, a_arg, span) if usage is not None
                else usage_window(db, t_arg, a_arg, now - span, now)[:2])
    used = usd if unit == "usd" else tok
    config_cap = None
    if who == "machine":
        dash = reg.total_limits() if reg else {}
        cap = getattr(total_cfg(dash, cfg.machine), field)
        config_cap = getattr(cfg.machine, field)
        scope = "machine"
    elif who == "tenant":
        cap, scope = getattr(cfg.tenant(tenant), field), "tenant"
    else:
        cap, scope = getattr(ac, field), own
    out.update(scope=scope, used=used, cap=cap)
    if cap is None:      # changed since the stop: no such limit now
        return {**out, "line": f"Stopped: {what} {LAST[label]} (no longer set)", "action": None,
                "why_not": "That limit has been removed since; the agent's next request goes through."}
    nums = f"{of_text(unit, used, cap)} {LAST[label]}"
    whose = {"machine": " for all agents", "tenant": f" for all of owner {guard.quoted(tenant)}'s agents"}.get(scope, "")
    need = p["need"]
    if p["oversized"] and need is not None:
        line = f"Stopped: one request could cost more than the whole limit (up to {amount_text(unit, need, True)})"
    else:
        if need is not None and used < cap:
            # refused before sending: what's used isn't at the limit yet, the next request's largest cost would pass it
            nums += f", and the next request could {'cost' if unit == 'usd' else 'use'} up to {amount_text(unit, need, True)} more"
        line = f"Stopped: {what}{whose} ({nums})"
    out["line"] = line
    if scope == "tenant":
        return {**out, "why_not": f"This limit is set in the config file ([tenants.\"{tenant}\"]); change it there."}
    if scope == "config":
        return {**out, "why_not": f"This agent's limit is set in the config file ([agents.\"{tenant}/{agent}\"]); "
                                  "register the agent or change it there."}
    dash_val = (reg.total_limits() if reg else {}).get(field) if scope == "machine" else None
    if scope == "machine" and config_cap is not None and (dash_val is None or config_cap <= dash_val
                                                          or config_cap <= used + (need or 0)):
        return {**out, "why_not": "This limit is set in the config file ([machine]); change it there."}
    shared = {"machine": "This raises it for all agents.",
              "unknown": "This raises it for every agent Gorilla Warden doesn't know by name."}.get(scope)
    floor = used + need if p["oversized"] and need is not None else None
    prefill = 2 * cap
    if need is not None and prefill < used + need:
        # the refused request's largest cost doesn't fit in double: enough for it (required when it alone is over)
        prefill = nice_up(max(prefill, used + need), unit)
    elif prefill < 2 * used:
        # well past the limit (one request took it over): room for as much again, not just double a smaller limit
        prefill = nice_up(2 * used, unit)
    if config_cap is not None:
        prefill = min(prefill, config_cap)
    prefill = round(prefill, 4 if prefill < 0.1 else 2) if unit == "usd" else int(math.ceil(prefill))
    if p["oversized"] and need is not None:
        head = (f"One request from this agent could cost up to {amount_text(unit, need, True)}, more than its whole "
                f"limit of {amount_text(unit, cap)} {LAST[label]}. The new limit must cover that one request: enter "
                f"at least {amount_text(unit, floor, True)}.")
        if who == "machine":
            head = head.replace("its whole limit", "the whole limit for all agents")
    elif who == "machine":
        head = f"Your agents reached the limit for all agents: {nums}."
    else:
        head = f"This agent reached its limit: {nums}."
    return {**out, "action": "resume", "prefill": prefill, "popup": head, "shared": shared,
            "max": config_cap, "min_exclusive": used, "min": floor,
            "label": f"{what}{whose} ({LAST[label].removeprefix('in the ')})"}


def _job_usage(db, tenant, agent, job):
    try:
        r = db.execute("SELECT COALESCE(SUM(tokens), 0), COALESCE(SUM(usd), 0) FROM agent_jobs WHERE tenant=? AND "
                       "job=? AND agent=?", (tenant, job, agent)).fetchone()
        return r[0], r[1]
    except Exception:
        return 0, 0.0


def check_value(d: dict, raw) -> float | int:
    """The person's new limit, or a ResumeError in plain words."""
    unit = d["unit"]
    if isinstance(raw, bool) or raw is None:
        raw = ""
    if isinstance(raw, str):
        raw = raw.strip().replace(",", "").removeprefix("$").strip()
    try:
        v = float(raw)
    except (TypeError, ValueError):
        raise ResumeError("Enter a number of dollars, like 5 or 2.50." if unit == "usd"
                          else "Enter a number of tokens, like 200000.")
    if not math.isfinite(v) or v <= 0:
        raise ResumeError("Enter an amount above 0.")
    if unit == "tokens":
        v = int(math.ceil(v))
    who = "All agents have" if d["scope"] == "machine" else "This agent has"
    did = "spent" if unit == "usd" else "used"
    span = LAST[d["window"]]
    shown = amount_text(unit, v)
    if d.get("min") is not None and v < d["min"]:
        raise ResumeError(f"That one request could cost up to {amount_text(unit, d['need'], True)} and {who.lower()} "
                          f"already {did} {amount_text(unit, d['used'])} {span}, so a limit of {shown} would stop "
                          f"it again right away. Enter at least {amount_text(unit, d['min'], True)}.")
    if v <= d["used"]:
        raise ResumeError(f"{who} already {did} {amount_text(unit, d['used'])} {span}, so a limit of {shown} "
                          f"would stop it again right away. Enter more than {amount_text(unit, d['used'], True)}.")
    if d.get("max") is not None and v > d["max"]:
        raise ResumeError(f"The config file sets this limit at {amount_text(unit, d['max'])} ([machine]), and the "
                          f"lower one counts. Enter at most {amount_text(unit, d['max'])}, or change the config file.")
    return round(v, 6) if unit == "usd" else v


def apply_raise(reg, d: dict, value) -> str:
    """Raise the limit through the registry, as the Limits page does; returns the Events line."""
    field = d["field"]
    if d["scope"] == "agent":
        hit = reg.by_name(d["tenant"], d["agent"])
        a = reg.agent(hit[0].id) if hit else None      # its settings as stored now, not the cached copy
        if a is None:
            raise ResumeError("This agent isn't registered any more.")
        reg.update_agent(a.id, settings={**a.settings, field: value})
    elif d["scope"] == "unknown":
        reg.set_limits(unknown_agents={field: value})
    elif d["scope"] == "machine":
        reg.set_limits(total={field: value})
    else:
        raise ResumeError(d.get("why_not") or "This limit can't be raised from the dashboard.")
    return f"Resumed by user: {d['label']} raised to {amount_text(d['unit'], value)}"
