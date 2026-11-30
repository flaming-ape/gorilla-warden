# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The hub outbox (plan F1; protocol in docs/hub-protocol-v1.md). Records wait here until a hub confirms them, so a
Warden offline for days loses nothing. Nothing here runs unless team mode is on, and no hub client exists yet: a
free install makes no calls and fills no outbox.

Records are built from fixed fields only. Prompts, answers, error texts and headers have no field to go in, so
content can't leave a machine by accident: build() refuses any key outside FIELDS.

- "usage": per-minute totals per agent, model and billing (deltas: rows logged late, e.g. held while the disk was
  full, add another record for the same minute; the hub sums them).
- "limit": one record per refused, warned or loop-stopped request: which rule (a fixed label), never the message.
- "usage_hour": usage records still unconfirmed after FOLD_AFTER_S, folded into hourly totals; "replaces" lists the
  sequence numbers it stands for, so a hub that did get some of them can count only the rest.
"""
import json
import math
import re
import time

from . import db as dbm, warden

PROTOCOL = 1
FOLD_AFTER_S = 7 * 86400

SCHEMA = """
CREATE TABLE IF NOT EXISTS outbox(
  seq INTEGER PRIMARY KEY, kind TEXT NOT NULL, ts REAL NOT NULL, body TEXT NOT NULL, created REAL NOT NULL);
CREATE TABLE IF NOT EXISTS outbox_state(k TEXT PRIMARY KEY, v);
"""

_USAGE = ("agent", "team", "model", "billing", "minute", "requests", "ok", "input", "cache_read", "cache_write",
          "output", "cost_usd", "blocks", "warnings", "loops")
FIELDS = {
    "usage": _USAGE,
    "usage_hour": ("agent", "team", "model", "billing", "hour", "requests", "ok", "input", "cache_read", "cache_write",
                   "output", "cost_usd", "blocks", "warnings", "loops", "replaces"),
    "limit": ("agent", "team", "model", "ts", "status", "rule"),
}
# the rule labels a limit record may carry ("blocked:agent_usd_per_day", "limit_warn:...", "loop_halt")
_RULE = re.compile(r"^(?:(?:blocked|limit_warn):[a-z0-9_]{1,40}|loop_halt)$")
_SUMS = ("requests", "ok", "input", "cache_read", "cache_write", "output", "cost_usd", "blocks", "warnings", "loops")


def ensure(db) -> None:
    dbm.script(db, SCHEMA)


def build(kind: str, **fields) -> dict:
    """A record body with exactly the protocol's fields for its kind. Anything else is a programming error."""
    allowed = FIELDS[kind]
    extra = set(fields) - set(allowed)
    if extra:
        raise ValueError(f"not a {kind} field: {sorted(extra)}")
    return {k: fields.get(k) for k in allowed}


def _put(db, kind: str, ts: float, bodies: list[dict], now: float) -> None:
    if not bodies:
        return
    first = warden.take_seq(db, len(bodies))
    db.executemany("INSERT INTO outbox(seq, kind, ts, body, created) VALUES(?,?,?,?,?)",
                   [(first + i, kind, b.get("minute", b.get("hour", b.get("ts", ts))) or ts,
                     json.dumps(b, separators=(",", ":")), now) for i, b in enumerate(bodies)])


def _num(v) -> bool:
    return isinstance(v, (int, float)) and math.isfinite(v)


def _body(raw):
    """A stored record body, or None if the row is damaged (not JSON, not an object)."""
    try:
        b = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return b if isinstance(b, dict) else None


def _state(db, k: str, default=0):
    r = db.execute("SELECT v FROM outbox_state WHERE k = ?", (k,)).fetchone()
    return r[0] if r else default


def start(db) -> None:
    """Joining a hub: report from the next logged request on. Earlier history stays on this machine."""
    ensure(db)
    top = db.execute("SELECT COALESCE(MAX(seq), 0) FROM requests").fetchone()[0]
    db.execute("INSERT INTO outbox_state VALUES('requests_seq', ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v", (top,))


def collect(db, now: float | None = None, limit: int = 50_000) -> int:
    """Turn request rows logged since the last call into outbox records, in one transaction. Reads rows by seq
    (taken under the write lock, in commit order, never reused: request ids restart at 1 once a prune has emptied
    the table), so rows committed late by another proxy process are picked up next time, never skipped. Rows from
    before Warden IDs have no seq and are never read. Returns rows read."""
    now = time.time() if now is None else now
    ensure(db)
    dbm.begin_write(db)
    try:
        last = _state(db, "requests_seq")
        rows = db.execute("SELECT seq, ts, tenant, team, agent, model, status, input, cache_read, cache_write, output, "
                          "cost_usd, rules, COALESCE(billing, 'api') FROM requests WHERE seq > ? ORDER BY seq LIMIT ?",
                          (last, limit)).fetchall()
        usage: dict = {}
        limits = []
        for (rid, ts, tenant, team, agent, model, status, inp, cr, cw, out, cost, rules, billing) in rows:
            if not _num(ts):     # a damaged row: no minute to count it in. Read past it, or every later call stops here
                continue
            inp, cr, cw, out, cost = (v if _num(v) else 0 for v in (inp, cr, cw, out, cost))
            who = f"{tenant}/{agent}"
            labels = [r for r in (rules or "").split(",") if _RULE.match(r)]
            u = usage.setdefault((who, team, model, billing, int(ts // 60) * 60), dict.fromkeys(_SUMS, 0))
            u["requests"] += 1
            u["ok"] += status == 200
            for k, v in (("input", inp), ("cache_read", cr), ("cache_write", cw), ("output", out)):
                u[k] += v or 0
            u["cost_usd"] += cost or 0.0
            u["blocks"] += any(r.startswith("blocked:") for r in labels)
            u["warnings"] += any(r.startswith("limit_warn:") for r in labels)
            u["loops"] += "loop_halt" in labels
            for r in labels:
                limits.append(build("limit", agent=who, team=team, model=model, ts=ts, status=status, rule=r))
        _put(db, "usage", now, [build("usage", agent=k[0], team=k[1], model=k[2], billing=k[3], minute=k[4], **v)
                                for k, v in usage.items()], now)
        _put(db, "limit", now, limits, now)
        if rows:
            db.execute("INSERT INTO outbox_state VALUES('requests_seq', ?) ON CONFLICT(k) DO UPDATE SET v = excluded.v",
                       (rows[-1][0],))
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return len(rows)


def pending(db, after: int = 0, limit: int = 1000) -> list[tuple[int, str, dict]]:
    """Unconfirmed records, oldest first: (seq, kind, body)."""
    rows = db.execute("SELECT seq, kind, body FROM outbox WHERE seq > ? ORDER BY seq LIMIT ?", (after, limit))
    return [(s, k, b) for s, k, b in ((s, k, _body(r)) for s, k, r in rows) if b is not None]   # damaged: not sent


def ack(db, seqs) -> int:
    """The hub confirmed these: they leave the outbox."""
    seqs = list(seqs)
    n = 0
    for i in range(0, len(seqs), 500):
        chunk = seqs[i:i + 500]
        n += db.execute(f"DELETE FROM outbox WHERE seq IN ({','.join('?' * len(chunk))})", chunk).rowcount
    return n


def fold(db, now: float | None = None) -> int:
    """Usage records unconfirmed for FOLD_AFTER_S become hourly totals, so a long-offline outbox stays small.
    Returns the number of records folded."""
    now = time.time() if now is None else now
    ensure(db)
    dbm.begin_write(db)
    try:
        old = db.execute("SELECT seq, body FROM outbox WHERE kind = 'usage' AND created < ? ORDER BY seq",
                         (now - FOLD_AFTER_S,)).fetchall()
        hours: dict = {}
        for seq, body in old:
            b = _body(body)
            if b is None or not _num(b.get("minute")):   # damaged: can't be sent or summed, so it leaves (acked below)
                continue
            who = tuple(b.get(k) for k in ("agent", "team", "model", "billing"))
            if not isinstance(who[0], str) or not all(v is None or isinstance(v, str) for v in who):
                continue    # no agent, or a list for a name: a KeyError or TypeError, rolled back, every fold stuck
            h = hours.setdefault((*who, int(b["minute"] // 3600) * 3600), {**dict.fromkeys(_SUMS, 0), "replaces": []})
            for k in _SUMS:
                h[k] += b.get(k) if _num(b.get(k)) else 0
            h["replaces"].append(seq)
        _put(db, "usage_hour", now, [build("usage_hour", agent=k[0], team=k[1], model=k[2], billing=k[3], hour=k[4],
                                           **{**v, "replaces": _ranges(v["replaces"])}) for k, v in hours.items()], now)
        ack(db, [s for s, _ in old])
        db.execute("COMMIT")
    except BaseException:
        db.execute("ROLLBACK")
        raise
    return len(old)


def _ranges(seqs: list[int]) -> list[list[int]]:
    """[1, 2, 3, 7] -> [[1, 3], [7, 7]]"""
    out: list[list[int]] = []
    for s in sorted(seqs):
        if out and s == out[-1][1] + 1:
            out[-1][1] = s
        else:
            out.append([s, s])
    return out


def envelope(db, records: list[tuple[int, str, dict]], now: float | None = None) -> dict:
    """What a hub client would send: the Warden's identity (no content) and the records."""
    w = warden.info(db)
    return {"protocol": PROTOCOL, "warden_id": w["warden_id"], "machine": w["machine"], "org": w["org"],
            "sent": time.time() if now is None else now,
            "records": [{"seq": s, "kind": k, "body": b} for s, k, b in records]}
