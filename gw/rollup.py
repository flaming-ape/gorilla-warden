"""Running totals of the request log for the dashboard's polls.

The flow card and the top tiles add up every request since local midnight (and the last 5 hours), every few
seconds. With 1M requests a day that was ~2.4 s of every 10 s poll (probe round 34a, re-measured 2026-10-15).
A Rollup keeps its totals between polls and tops them up with the rows logged since (ids above the last one it
read: rows are only ever appended, and SQLite gives each the next id in commit order), so a poll reads the new
rows only. The figures are the same as a full count: the same filters, applied to every row once.

A full count is redone when the start of the period moves back or jumps (a new day, the clock set back), when
the log's last id goes below the last one read (a restored or replaced database), every REFRESH_S (float sums
added in a different order drift in the last digits; this also bounds anything missed), and on every poll when
history pruning could remove rows inside the period (keep_days shorter than the period).
"""
import threading
import time

REFRESH_S = 600.0
SLIDE_MAX_S = 900.0      # a start moved forward by more than this is counted afresh, not slid


def _add(a, b):
    return b if a is None else a if b is None else a + b


def _sub(a, b):
    return a if b is None else (-b if a is None else a - b)


def _max(a, b):
    return b if a is None else a if b is None else (a if a >= b else b)


class Rollup:
    """Per-group totals over `requests` rows with ts > since that match `where`.

    keys: SQL expressions to group by ("" for one total); cols: (SQL aggregate expression, "sum" | "max").
    Only an all-"sum" Rollup can slide (a window like "the last 5 hours": rows that left it are subtracted)."""

    def __init__(self, keys: list[str], cols: list[tuple[str, str]], where: str = "1"):
        self.keys, self.cols, self.where = keys, cols, where
        self.slides = all(op == "sum" for _, op in cols)
        self.lock = threading.Lock()
        self.state = None      # (since, hi, counted_at, {key: [values]})
        nk = len(keys)
        sel = ", ".join([*keys, *(e for e, _ in cols), "MAX(id)"])
        grp = f" GROUP BY {', '.join('+' + k if k.isidentifier() else k for k in keys)}" if keys else ""
        # +ts and the grouping keys with +: the new rows are read by id (the table itself), not through the ts
        # or (tenant, agent, ts) index, which would walk the whole period
        self._full = f"SELECT {sel} FROM requests WHERE ts > ? AND ({where}){grp}"
        self._new = f"SELECT {sel} FROM requests WHERE id > ? AND +ts > ? AND ({where}){grp}"
        self._gone = f"SELECT {sel} FROM requests WHERE ts > ? AND ts <= ? AND id <= ? AND ({where}){grp}"
        self._nk = nk

    def _rows(self, db, sql, args):
        out, hi = {}, None
        for r in db.execute(sql, args).fetchall():
            out[tuple(r[:self._nk])] = list(r[self._nk:-1])
            hi = _max(hi, r[-1])
        return out, hi

    def _merge(self, into: dict, rows: dict, sign: int = 1) -> None:
        for k, vals in rows.items():
            cur = into.get(k)
            if cur is None:
                into[k] = vals if sign > 0 else [_sub(None, v) for v in vals]
                continue
            for i, (v, (_, op)) in enumerate(zip(vals, self.cols)):
                cur[i] = _max(cur[i], v) if op == "max" else (_add(cur[i], v) if sign > 0 else _sub(cur[i], v))

    def totals(self, db, since: float, now: float | None = None, keep_days: float = 0.0) -> dict:
        """{key tuple: [column values]} as one GROUP BY over rows with ts > since would give (a column with no
        row to add up is None, as in SQL)."""
        now = time.time() if now is None else now
        with self.lock:
            st = self.state
            # history pruning deletes rows older than keep_days: inside the period, totals kept could hold rows
            # no longer in the log
            prunes_inside = keep_days > 0 and now - keep_days * 86400 > since - SLIDE_MAX_S
            fresh = (st is None or prunes_inside or since < st[0] or now - st[2] > REFRESH_S or now < st[2]
                     or since > st[0] and (not self.slides or since - st[0] > SLIDE_MAX_S))
            last = None
            if not fresh:
                last = db.execute("SELECT MAX(id) FROM requests").fetchone()[0]
                fresh = st[1] is not None and (last is None or last < st[1])
            if fresh:
                tot, hi = self._rows(db, self._full, (since,))
                self.state = None if prunes_inside else (since, hi, now, tot)
                return {k: list(v) for k, v in tot.items()}
            old_since, hi, counted_at, tot = st
            if hi is None:      # nothing in the period yet: a full count reads no more than the new rows
                tot, hi = self._rows(db, self._full, (since,))
            else:
                if since > old_since:
                    gone, _ = self._rows(db, self._gone, (old_since, since, hi))
                    self._merge(tot, gone, -1)
                new, new_hi = self._rows(db, self._new, (hi, since))
                self._merge(tot, new)
                # every row up to `last` was committed before this read, so it has been looked at: rows that don't
                # match (e.g. a run of refusals before any model) aren't read again at every poll
                hi = _max(_max(hi, new_hi), last)
            self.state = (since, hi, counted_at, tot)
            return {k: list(v) for k, v in tot.items()}


class Period(Rollup):
    """Totals over rows with since < ts <= until, a period that has ended (e.g. this month's days before today).
    Its rows no longer change, so it is counted once and kept, where a Rollup over a long period would be counted
    in full every REFRESH_S, and at every poll while history pruning reaches into it (a month at 100k requests a
    day: 2.2 s a count). Counted again when the period changes, when the log's last id goes below the one seen at
    the count (a restored or replaced database), and every REFRESH_S during SETTLE_S after `until` (a request that
    started before `until` is logged when it ends; rows kept through a shutdown are written at the next start).
    Pruning doesn't count it again: rows pruned since the count stay counted (they were spent)."""

    SETTLE_S = 3600.0

    def __init__(self, keys: list[str], cols: list[tuple[str, str]], where: str = "1"):
        super().__init__(keys, cols, where)
        nk = len(keys)
        sel = ", ".join([*keys, *(e for e, _ in cols), "MAX(id)"])
        grp = f" GROUP BY {', '.join('+' + k if k.isidentifier() else k for k in keys)}" if keys else ""
        self._closed = f"SELECT {sel} FROM requests WHERE ts > ? AND ts <= ? AND ({where}){grp}"
        self._nk = nk

    def totals(self, db, since: float, until: float, now: float | None = None) -> dict:    # noqa: D401
        """{key tuple: [column values]} as one GROUP BY over rows with since < ts <= until would give."""
        now = time.time() if now is None else now
        if until <= since:
            return {}
        with self.lock:
            st = self.state         # (since, until, last id at the count, counted_at, {key: [values]})
            last = db.execute("SELECT MAX(id) FROM requests").fetchone()[0]
            if (st is not None and st[:2] == (since, until) and not (st[2] is not None and (last is None or last < st[2]))
                    and not (st[3] < until + self.SETTLE_S and (now - st[3] > REFRESH_S or now < st[3]))):
                return {k: list(v) for k, v in st[4].items()}
            tot, _ = self._rows(db, self._closed, (since, until))
            self.state = (since, until, last, now, tot)
            return {k: list(v) for k, v in tot.items()}
