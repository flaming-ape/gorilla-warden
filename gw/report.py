# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Usage report from the proxy's log.

    .venv/bin/python -m gw.report --db gw.db [--config gw.toml] [--hours 24] [--harm]

Shows, per tenant and agent: requests, tokens, dollars (real for API
traffic, API-equivalent for subscription traffic), how close each agent is
to its limits, warnings and blocks, stopped loops, and the biggest jobs.
--harm adds, per agent, whether Gorilla Warden got in the way: its own time
per forwarded request, queue waits, refusals and failed requests by cause.
"""
import argparse
import math
import os
import sqlite3
import sys
import time
from dataclasses import fields

from . import config as config_mod
from . import harm as harm_mod
from .store import window as usage_window

TOK = "input + cache_read + cache_write + output"
# the app (installer, gw.app) names its database gorilla-warden.db; gw.db is the proxy-only default
WHICH_DB = "gorilla-warden.db in Gorilla Warden's data folder (gw.db for the proxy alone)"


def fmt_tokens(n) -> str:
    n = n or 0
    return f"{n / 1e6:.2f}M" if n >= 1e6 else f"{n / 1e3:.1f}k" if n >= 1e3 else str(int(n))


def agent_cfg(db, cfg, tenant, agent):
    """The limits the proxy applies: a registered agent's own (set in the dashboard) on top of the config
    file's, as in the proxy (Agent.cfg); None if neither has any."""
    import json
    import sqlite3
    from .registry import Agent
    try:
        r = db.execute("SELECT settings FROM agents WHERE tenant=? AND name=?", (tenant, agent)).fetchone()
    except sqlite3.OperationalError:     # a log from the proxy alone has no registry
        r = None
    if r:
        a = Agent(0, tenant, "", agent, None, None, True, json.loads(r[0] or "{}"), None)
        return a.cfg(cfg.agent(tenant, agent) if cfg else None)
    unknown = _ui_json(db, "unknown_agents")
    if unknown and (cfg is None or f"{tenant}/{agent}" not in cfg.agents):   # a name Warden doesn't know (proxy)
        from .config import AgentCfg
        from .registry import unknown_cfg
        return unknown_cfg(unknown, cfg.agent(tenant, agent) if cfg else AgentCfg())
    return cfg.agent(tenant, agent) if cfg else None


def _ui_json(db, key: str) -> dict:
    """A dashboard setting stored as JSON ({} if unset, or a log without the dashboard's tables)."""
    import json
    import sqlite3
    try:
        r = db.execute("SELECT value FROM ui_settings WHERE key=?", (key,)).fetchone()
        v = json.loads(r[0]) if r and r[0] else {}
    except (sqlite3.OperationalError, ValueError):
        return {}
    if not isinstance(v, dict):
        return {}
    from .config import check_settings
    try:            # as the proxy reads it (Registry._json_setting): a hand-edited bad value counts as none
        check_settings(v, key)
    except ValueError:
        return {}
    return v


def limit_line(db, cfg, tenant, agent, now) -> str:
    ac = agent_cfg(db, cfg, tenant, agent)
    if ac is None:
        return "      limits: none set"
    return _limits(db, ac, ac.on_limit, "tenant=? AND agent=? AND ", (tenant, agent), now, "      limits", (tenant, agent))


def machine_line(db, cfg, now) -> str | None:
    """[machine] caps and the dashboard's total (every tenant on this Warden), if any are set. Block or warn follows each agent's on_limit."""
    from .config import TenantCfg
    from .registry import total_cfg
    mc = total_cfg(_ui_json(db, "total_limits"), cfg.machine if cfg else TenantCfg())   # with the dashboard's total
    if not any(getattr(mc, f.name) is not None for f in fields(mc)):
        return None
    return _limits(db, mc, None, "", (), now, "Whole machine", (None, None))


def tenant_line(cfg, db, tenant, now) -> str | None:
    """[tenants."<t>"] caps (all of a tenant's agents together), if any are set; the proxy enforces them too."""
    tc = cfg.tenant(tenant) if cfg else None
    if tc is None or not any(getattr(tc, f.name) is not None for f in fields(tc)):
        return None
    return _limits(db, tc, None, "tenant=? AND ", (tenant,), now, "    tenant limits", (tenant, None))


def _limits(db, lim_cfg, mode, where: str, args: tuple, now, title: str, who: tuple) -> str:
    cols = {r[1] for r in db.execute("PRAGMA table_info(requests)")}
    # the per-minute totals the limit check itself reads (whole minutes, kept 8 days whatever keep_days is), as the
    # dashboard's meters do: the request rows left out the first counted minute, so the report could read under
    # 100% while the proxy blocked. A log from before those totals: the request rows.
    minutes = bool(db.execute("SELECT 1 FROM sqlite_master WHERE name='machine_minute'").fetchone())
    # dollar limits count API-billed spend only, as enforced (store.billed_usd)
    usd_sql = ("COALESCE(SUM(CASE WHEN billing = 'subscription' THEN 0 ELSE cost_usd END),0)" if "billing" in cols
               else "COALESCE(SUM(cost_usd),0)")
    parts = []
    for span, label in ((3600, "hour"), (86400, "day")):
        if minutes:
            tok, usd, _ = usage_window(db, *who, now - span, now)
        else:
            tok, usd = db.execute(f"SELECT COALESCE(SUM({TOK}),0), {usd_sql} FROM requests WHERE {where}ts>? AND ts<=?",
                                  (*args, now - span, now)).fetchone()
        mt, mu = getattr(lim_cfg, f"max_tokens_per_{label}"), getattr(lim_cfg, f"max_usd_per_{label}")
        for lim, used, unit in ((mt, tok, "tokens"), (mu, usd, "$")):
            if lim is not None:   # 0 is a limit too: every request is over it
                parts.append(f"{used / lim * 100:.0f}% of {unit}/{label}" if lim else f"{unit}/{label} limit 0 (every request is over)")
    if not parts:
        return f"{title}: none set"
    return f"{title}{f' ({mode})' if mode else ''}: " + ", ".join(parts)


def report(db_path: str, cfg, hours: float, now: float | None = None, harm: bool = False) -> str:
    db = sqlite3.connect(db_path)
    try:
        text = _report(db, cfg, hours, now)
        if harm:
            now = time.time() if now is None else now
            text += "\n" + "\n".join(harm_mod.section(db, now - hours * 3600, now))
        return text
    finally:
        db.close()


def _report(db, cfg, hours: float, now: float | None) -> str:
    # the clock, not the log's last row: one row stamped in the future (a wrong clock) hid the real usage, and an
    # agent that stopped days ago showed the limits it was at then, not what the proxy counts now
    now = time.time() if now is None else now
    since = now - hours * 3600
    out = [f"Gorilla Warden usage, last {hours:g}h (to {time.strftime('%Y-%m-%d %H:%M', time.gmtime(now))} UTC)"]
    cols = {r[1] for r in db.execute("PRAGMA table_info(requests)")}
    bill = "COALESCE(billing, 'api')" if "billing" in cols else "'api'"  # logs from before billing existed
    unpriced = f"SUM(CASE WHEN priced=0 AND {TOK} > 0 THEN 1 ELSE 0 END)" if "priced" in cols else "0"
    # a refused call that names no model (a batch job) is still a refusal, not an "other API call"
    counted = "(model != '-' OR rules LIKE '%blocked:%')"
    # avoided spend is a stop's or block's projection; a failed request's own (billed) cost is not avoided
    refusal = "rules LIKE '%blocked:%' OR rules LIKE '%loop_halt%'"
    rows = db.execute(f"""
        SELECT tenant, agent, {bill}, COUNT(*),
               SUM(status=200), SUM(CASE WHEN rules LIKE '%blocked:%' THEN 1 ELSE 0 END),
               SUM(CASE WHEN rules LIKE '%limit_warn:%' THEN 1 ELSE 0 END),
               SUM(CASE WHEN rules LIKE '%loop_halt%' THEN 1 ELSE 0 END),
               COALESCE(SUM({TOK}),0), COALESCE(SUM(cache_read),0), COALESCE(SUM(cost_usd),0),
               COALESCE(SUM(CASE WHEN status=200 THEN COALESCE(baseline_usd, cost_usd) - cost_usd END),0),
               COALESCE(SUM(CASE WHEN status!=200 AND ({refusal}) THEN baseline_usd END),0),
               {unpriced}, SUM(CASE WHEN rules LIKE '%usage_estimated%' THEN 1 ELSE 0 END),
               GROUP_CONCAT(DISTINCT model)
        FROM requests WHERE ts>? AND ts<=? AND {counted} GROUP BY tenant, agent, {bill}
        ORDER BY tenant, SUM(cost_usd) DESC""", (since, now)).fetchall()
    if not rows:
        return out[0] + "\n  no requests in this period"
    tenant = None
    for (t, agent, billing, n, ok, blocked, warned, loops, tok, cached, usd, saved_usd, avoided, n_unpriced,
         n_est, models) in rows:
        if t != tenant:
            tenant = t
            tt, api_usd, sub_usd = db.execute(
                f"SELECT COALESCE(SUM({TOK}),0), COALESCE(SUM(CASE WHEN {bill}='subscription' THEN 0 ELSE cost_usd END),0), "
                f"COALESCE(SUM(CASE WHEN {bill}='subscription' THEN cost_usd ELSE 0 END),0) FROM requests "
                "WHERE tenant=? AND ts>? AND ts<=?", (t, since, now)).fetchone()
            other = db.execute(f"SELECT COUNT(*) FROM requests WHERE tenant=? AND ts>? AND ts<=? AND NOT {counted}",
                               (t, since, now)).fetchone()[0]
            extra = f" (+{other} other API calls, e.g. connection checks, no tokens)" if other else ""
            # subscription dollars are a yardstick, not a bill: never added to real API spend
            money = f"${api_usd:.2f} API" + (f" + ${sub_usd:.2f} API-equivalent on subscriptions" if sub_usd else "")
            out.append(f"\n{t}: {fmt_tokens(tt)} tokens, {money}{extra}")
            tl = tenant_line(cfg, db, t, now)
            if tl:
                out.append(tl)
        dollars = f"${usd:.2f}" + (" API-equivalent (subscription: not billed per token)" if billing == "subscription" else "")
        # savings count only on answered requests (the same work done for less); what stops and blocks avoided
        # is a projection, shown apart and marked est.
        saved = f", ~${saved_usd:.2f} est. less than the unmodified requests" if saved_usd > 0.005 else ""
        if avoided > 0.005:
            saved += f", ~${avoided:.2f} est. avoided by stops and blocks"
        refused = f" ({ok} answered)" if ok != n else ""
        out.append(f"  {agent} [{billing}]: {n} requests{refused}, {fmt_tokens(tok)} tokens "
                   f"({fmt_tokens(cached)} from cache), {dollars}{saved}")
        notes = []
        if n_unpriced:
            notes.append(f"{n_unpriced} on models with no known price, counted as $0")
        if n_est:
            notes.append(f"{n_est} with estimated usage")
        if notes:
            out.append("      note: " + "; ".join(notes))
        models = ", ".join(m for m in (models or "").split(",") if m and m != "-")
        out.append(f"      models: {models or '-'}; warnings {warned}, blocked {blocked}, loops stopped {loops}")
        out.append(limit_line(db, cfg, t, agent, now))
    m = machine_line(db, cfg, now)
    if m:
        out.append(m)
    events = db.execute("""SELECT ts, tenant, agent, job, error, rules FROM requests
                           WHERE ts>? AND ts<=? AND (rules LIKE '%blocked:%' OR rules LIKE '%loop_halt%'
                                           OR rules LIKE '%limit_warn:%')
                           ORDER BY ts DESC LIMIT 10""", (since, now)).fetchall()
    if events:
        out.append("\nRecent limit events:")
        for ts, t, agent, job, err, rules in events:
            from .guard import event_words
            what = event_words(rules, err) or rules
            out.append(f"  {time.strftime('%m-%d %H:%M', time.gmtime(ts))} {t}/{agent} job {job}: {what}")
    jobs = db.execute(f"""SELECT tenant, agent, job, COUNT(*), SUM({TOK}),
                                 SUM(CASE WHEN {bill}='subscription' THEN 0 ELSE cost_usd END),
                                 SUM(CASE WHEN {bill}='subscription' THEN cost_usd ELSE 0 END) FROM requests
                          WHERE ts>? AND ts<=? AND job != '-' GROUP BY tenant, agent, job ORDER BY SUM({TOK}) DESC LIMIT 5""",
                      (since, now)).fetchall()
    if jobs:
        out.append("\nBiggest jobs:")
        for t, agent, job, n, tok, usd, sub_usd in jobs:
            # as the tenant line: subscription dollars are a yardstick, never added to real API spend
            money = f"${usd:.2f}" if usd or not sub_usd else ""
            if sub_usd:
                money += (" + " if money else "") + f"${sub_usd:.2f} API-equivalent on subscriptions"
            out.append(f"  {t}/{agent} {job}: {n} requests, {fmt_tokens(tok)} tokens, {money}")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser(description="Gorilla Warden usage report")
    ap.add_argument("--db", default="gw.db")
    ap.add_argument("--config", help="proxy config, to show usage against limits")
    ap.add_argument("--hours", type=float, default=24)
    ap.add_argument("--harm", action="store_true",
                    help="add, per agent, Warden's own time, queue waits, refusals and failed requests by cause")
    a = ap.parse_args()
    if not (math.isfinite(a.hours) and a.hours > 0):
        ap.error("--hours must be a number above 0")
    if not os.path.exists(a.db):   # sqlite would create an empty file and then fail on the missing tables
        sys.exit(f"No database at {a.db}. Use --db with the {WHICH_DB}.")
    try:
        cfg = config_mod.load(a.config) if a.config else None
    except config_mod.ConfigError as e:
        sys.exit(str(e))
    try:
        text = report(a.db, cfg, a.hours, harm=a.harm)
    except sqlite3.OperationalError as e:
        if "no such" not in str(e):   # locked, a folder, no permission: the file itself may be fine
            sys.exit(f"error: the database {a.db} can't be read ({e}).")
        sys.exit(f"error: the database {a.db} isn't a Gorilla Warden database ({e}). Use --db with the {WHICH_DB}.")
    except sqlite3.DatabaseError as e:     # damaged or not a database
        sys.exit(f"error: the database {a.db} is damaged or isn't a Gorilla Warden database ({e}). Use --db with the "
                 f"{WHICH_DB}; if that one is damaged, start Gorilla Warden: it recovers "
                 "the settings from the dashboard's copy if there is one, or says what to do.")
    print(text)


if __name__ == "__main__":
    main()
