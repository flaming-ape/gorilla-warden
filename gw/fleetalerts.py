# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The fleet view's alert list, the Agent Alert System (AAS; initech, Nov 2; inspired by aircraft crew alerting
systems): a RED or YELLOW entry stays listed until someone acknowledges it, also after its condition is over (then marked "cleared"); acknowledged entries can be recalled
for RECALL_S; a condition that comes back after it was acknowledged and had cleared is a new entry. An agent whose
condition is still on after the acknowledgement stays in its box's count, unlisted.

Each box also counts its entries since the last Reset (initech, Nov 4): acknowledging never lowers that count; only
reset() does, which also empties both boxes and Recall. A condition still on at the reset is kept, acknowledged and
out of Recall, so the same stop isn't listed again until it is over and comes back. The request log and the Recent
limit events are not touched (they aren't kept here).

One entry per (agent, kind) at a time. Kinds, by box:
  red     blocked (a block-mode limit or rule refused a request), loop (the loop stop)
  yellow  warn (past a warn-only limit), near (80% of a limit set to stop), errors (repeated provider errors)
Fed from the live request events (gw/events.py, in the dashboard process), so a stop that starts and ends while no
dashboard is open is still listed, and from the fleet view's own reading of the log (gw/ui.py fleet_summary), which
also finds conditions from before a restart and the repeated provider errors (no single event marks those).
A condition ends at the agent's next request that goes through without one (the "ok" event), or when the fleet
view no longer finds it.

Kept across restarts in a small `fleet_alerts` table next to the dashboard's settings: agent name, kind, the short
line the request log already holds for the request (the rule's reason; no prompt or answer text, no credentials) and
times. Written by one background thread on its own connection, as gw/alerts.py does: the event loop never waits for
a database lock. "Delete all history now" deletes them (clear()).
"""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

from . import db as dbm

BOX = {"blocked": "red", "loop": "red", "warn": "yellow", "watch": "yellow", "near": "yellow", "errors": "yellow"}
RECALL_S = 24 * 3600        # acknowledged entries shown by Recall, and kept
KEEP = 10_000               # entries at most (1,000 agents x the 5 kinds, twice); the oldest acknowledged go first
RECALL_ROWS = 50
WRITE_EVERY_S = 60.0        # an entry whose only change is a later time is written at most this often
SETTLE_S = 30.0             # the log may not hold an event's request yet: not called over by the fleet view before
MAX_TEXT = 300
FIELDS = ("id", "agent", "kind", "text", "first_ts", "last_ts", "cleared_ts", "acked_ts")


# also made by the system move's rebuild (sysmove.reference_db)
TABLE_SQL = ("CREATE TABLE IF NOT EXISTS fleet_alerts(id INTEGER PRIMARY KEY, agent TEXT, kind TEXT, text TEXT, "
             "first_ts REAL, last_ts REAL, cleared_ts REAL, acked_ts REAL)",
             "CREATE TABLE IF NOT EXISTS fleet_alert_counts(box TEXT PRIMARY KEY, n INTEGER, reset_ts REAL)")

class FleetAlerts:
    def __init__(self, db: str | None = None, clock=time.time):
        """db: the database file (the registry's); None keeps the entries in memory only (tests)."""
        self.clock = clock
        self.lock = threading.Lock()       # events come on the event loop, the fleet view's reading on a worker
        self.items: dict[int, dict] = {}
        self.current: dict[tuple, int] = {}    # (agent, kind) -> its latest entry's id
        self._next = 1
        self._written: dict[int, float] = {}   # id -> last_ts as last written
        # what the writer thread still has to write: id -> the row's values (None: delete it), and whether the whole
        # table goes first. Only an entry's latest state is kept, so this stays as small as the entries themselves
        # however fast they change (one queued write per change grew without end when the writer fell behind: a
        # fleet whose agents flip between a stop and an ok request, Nov 4 soak)
        self._pending: dict[int, tuple | None] = {}
        self._wipe = False
        self.totals = {"red": 0, "yellow": 0}     # entries per box since reset_ts (initech, Nov 4: kept until Reset)
        self.reset_ts = 0.0
        self._counts_dirty = False
        self._queued = False          # a drain job is waiting in the writer's queue
        self.db = self._writer = None
        if db:
            self._load(db)

    def _load(self, path: str) -> None:
        """Entries kept from earlier runs. A database that can't be read or written only means they aren't kept."""
        try:
            self.db = dbm.connect(path)
        except dbm.Error:
            return
        try:
            rows = self.db.execute(f"SELECT {', '.join(FIELDS)} FROM fleet_alerts ORDER BY id").fetchall()
        except dbm.Error:
            rows = []
        for r in rows:
            e = dict(zip(FIELDS, r))
            if e["kind"] not in BOX:
                continue
            self.items[e["id"]] = e
            self.current[(e["agent"], e["kind"])] = e["id"]
            self._written[e["id"]] = e["last_ts"]
            self._next = max(self._next, e["id"] + 1)
        try:
            counts = self.db.execute("SELECT box, n, reset_ts FROM fleet_alert_counts").fetchall()
        except dbm.Error:
            counts = []
        if counts:
            for box, n, ts in counts:
                if box in self.totals:
                    self.totals[box], self.reset_ts = int(n or 0), float(ts or 0.0)
        else:       # kept before the counts were (an update): the entries still kept
            for e in self.items.values():
                self.totals[BOX[e["kind"]]] += 1
            self._counts_dirty = bool(self.items)
        self._writer = ThreadPoolExecutor(1, thread_name_prefix="gw-fleet-alerts")
        self._writer.submit(self._create)

    def _create(self) -> None:
        try:
            for sql in TABLE_SQL:
                self.db.execute(sql)
        except dbm.Error:
            pass

    def _drain(self) -> None:
        """Write everything pending, in one transaction (the writer thread)."""
        with self.lock:
            pending, wipe = self._pending, self._wipe
            counts = [(b, n, self.reset_ts) for b, n in self.totals.items()] if self._counts_dirty else None
            self._pending, self._wipe, self._queued, self._counts_dirty = {}, False, False, False
        if not pending and not wipe and not counts:
            return
        try:
            self.db.execute("BEGIN")
            try:
                if wipe:
                    self.db.execute("DELETE FROM fleet_alerts")
                gone = [i for i, row in pending.items() if row is None]
                for k in range(0, len(gone), 500):
                    part = gone[k:k + 500]
                    self.db.execute(f"DELETE FROM fleet_alerts WHERE id IN ({', '.join('?' * len(part))})", part)
                rows = [row for row in pending.values() if row is not None]
                if rows:
                    self.db.executemany(f"INSERT OR REPLACE INTO fleet_alerts({', '.join(FIELDS)}) "
                                        f"VALUES({', '.join('?' * len(FIELDS))})", rows)
                if counts:
                    self.db.executemany("INSERT OR REPLACE INTO fleet_alert_counts(box, n, reset_ts) VALUES(?, ?, ?)",
                                        counts)
                self.db.execute("COMMIT")
            except BaseException:
                self.db.execute("ROLLBACK")
                raise
        except dbm.Error:
            pass             # not kept this time, as before; the entries stay right in memory

    def _later(self, out) -> None:
        """Hand what `out` collected to the writer thread (called holding self.lock)."""
        if self._writer is None or not (out or self._counts_dirty):
            return
        if not self._queued:
            try:
                self._writer.submit(self._drain)
                self._queued = True
            except RuntimeError:        # closed (shutting down)
                pass

    def _save(self, e: dict, out: list) -> None:
        self._pending[e["id"]] = tuple(e[f] for f in FIELDS)
        out.append(e["id"])
        self._written[e["id"]] = e["last_ts"]

    def flush(self) -> None:
        if self._writer is not None:
            try:
                self._writer.submit(lambda: None).result(30)
            except RuntimeError:
                pass

    def close(self) -> None:
        with self.lock:      # the latest times too
            out = []
            for i, e in self.items.items():
                if self._written.get(i) != e["last_ts"]:
                    self._save(e, out)
            self._later(out)
        if self._writer is not None:
            self._writer.shutdown(wait=True)
            self._writer = None
        if self.db is not None:
            try:
                self.db.close()
            except dbm.Error:
                pass
            self.db = None

    def clear(self) -> None:
        """Delete every entry (the dashboard's Delete all history now). Ids keep growing."""
        with self.lock:
            self.items.clear()
            self.current.clear()
            self._written.clear()
            self._pending.clear()
            self._wipe = True
            self.totals = {"red": 0, "yellow": 0}
            self.reset_ts = self.clock()
            self._counts_dirty = True
            self._later([None])

    def reset(self) -> None:
        """The Agent Alert System's Reset (initech, Nov 4): both boxes, their counts and Recall emptied. Display only:
        the request log, the limit events and every limit are untouched (none of them are kept here). A condition
        still on stays as an acknowledged entry left out of Recall, so it isn't listed again until it is over and
        comes back."""
        out = []
        with self.lock:
            now = self.clock()
            for i, e in list(self.items.items()):
                on = e["cleared_ts"] is None and self.current.get((e["agent"], e["kind"])) == i
                if on:
                    e["acked_ts"] = now
                    self._save(e, out)
                else:
                    self.items.pop(i)
                    self._written.pop(i, None)
                    if self.current.get((e["agent"], e["kind"])) == i:
                        del self.current[(e["agent"], e["kind"])]
                    self._pending[i] = None
                    out.append(i)
            self.totals = {"red": 0, "yellow": 0}
            self.reset_ts = now
            self._counts_dirty = True
            self._later(out)

    def counts(self) -> dict:
        """{"red": n, "yellow": n, "since": time}: entries per box since the last Reset (0: never reset)."""
        with self.lock:
            return {**self.totals, "since": self.reset_ts}

    # ------------------------------------------------------------ conditions
    def seen(self, agent: str, kind: str, ts: float | None, text: str | None) -> None:
        """A condition of `agent` going on at `ts` (an event, or the fleet view finding it)."""
        ts = ts or self.clock()
        text = (text or "")[:MAX_TEXT]
        out = []
        with self.lock:
            e = self.items.get(self.current.get((agent, kind)))
            if e is not None and (e["cleared_ts"] is None or e["acked_ts"] is None):
                # still on (listed, or acknowledged and unlisted); or over, not yet acknowledged, and back: the
                # same entry, on again. A time from before it ended is old news (the fleet view's reading lags)
                if e["cleared_ts"] is not None:
                    if ts <= e["cleared_ts"]:
                        return
                    e["cleared_ts"] = None
                    self._save(e, out)
                if ts >= e["last_ts"]:
                    changed = bool(text) and text != e["text"]
                    e["last_ts"] = ts
                    if changed:
                        e["text"] = text
                    if changed or ts - self._written.get(e["id"], 0) >= WRITE_EVERY_S:
                        self._save(e, out)
                self._later(out)
                return
            if e is not None and ts <= e["cleared_ts"]:
                return       # acknowledged and over: this is the same condition, read late
            e = {"id": self._next, "agent": agent, "kind": kind, "text": text, "first_ts": ts, "last_ts": ts,
                 "cleared_ts": None, "acked_ts": None}
            self._next += 1
            self.items[e["id"]] = e
            self.current[(agent, kind)] = e["id"]
            self.totals[BOX[kind]] += 1
            self._counts_dirty = True
            self._save(e, out)
            self._trim(out)
            self._later(out)

    def ended(self, agent: str, ts: float | None, kinds=None) -> None:
        """`agent`'s conditions (of `kinds`; all of them when None) are over at `ts`."""
        ts = ts or self.clock()
        out = []
        with self.lock:
            for kind in (kinds or BOX):
                e = self.items.get(self.current.get((agent, kind)))
                if e is not None and e["cleared_ts"] is None and ts >= e["last_ts"]:
                    e["cleared_ts"] = ts
                    self._save(e, out)
            self._later(out)

    def resolved(self, agent: str, kinds, ts: float | None = None) -> None:
        """A person's Resume or Release (initech, Nov 12): the agent's entries of `kinds` are over and acknowledged, so
        it isn't listed as stopped any more, and a later stop is a new entry."""
        ts = ts or self.clock()
        out = []
        with self.lock:
            for kind in kinds:
                e = self.items.get(self.current.get((agent, kind)))
                if e is not None and (e["cleared_ts"] is None or e["acked_ts"] is None):
                    if e["cleared_ts"] is None:
                        e["cleared_ts"] = max(ts, e["last_ts"])
                    if e["acked_ts"] is None:
                        e["acked_ts"] = ts
                    self._save(e, out)
            self._later(out)

    def on_event(self, ev: dict) -> None:
        """A live request event: a "done" with outcome blocked / loop / warn, or ok nearing a stopping limit, is a
        condition; any other request that went through ends the agent's conditions (not repeated errors: those
        end when the fleet view no longer counts them)."""
        if ev.get("type") != "done" or not ev.get("agent"):
            return
        agent, o, ts = str(ev["agent"]), ev.get("outcome"), ev.get("ts")
        if o in ("blocked", "loop", "warn", "watch"):
            self.seen(agent, o, ts, ev.get("reason"))
        elif o == "ok" and ev.get("near"):
            self.ended(agent, ts, ("blocked", "loop", "warn", "watch"))
            self.seen(agent, "near", ts, str(ev["near"]))
        elif o == "ok":
            self.ended(agent, ts, ("blocked", "loop", "warn", "watch", "near"))

    def reconcile(self, found: dict, now: float | None = None) -> None:
        """The fleet view's reading of every agent: found = {agent: (kind, ts, text)} for the agents it puts in RED
        or YELLOW. Each is seen; an entry still on for an agent no longer found in that kind (and not changed in the
        last SETTLE_S, which the log may still be catching up on) is over."""
        now = now or self.clock()
        for agent, (kind, ts, text) in found.items():
            if kind in BOX:
                self.seen(agent, kind, ts, text)
        with self.lock:
            stale = [(e["agent"], e["kind"]) for e in self.items.values()
                     if e["cleared_ts"] is None and self.current.get((e["agent"], e["kind"])) == e["id"]
                     and (found.get(e["agent"]) or (None,))[0] != e["kind"] and now - e["last_ts"] >= SETTLE_S]
        for agent, kind in stale:
            self.ended(agent, now, (kind,))

    # ------------------------------------------------------------ acknowledge and recall
    def ack(self, ids=None) -> int:
        """Acknowledge the listed entries `ids` (all listed ones when None). Returns how many."""
        now, n, out = self.clock(), 0, []
        with self.lock:
            for e in self.items.values():
                if e["acked_ts"] is None and (ids is None or e["id"] in ids):
                    e["acked_ts"] = now
                    self._save(e, out)
                    n += 1
            self._trim(out)
            self._later(out)
        return n

    def listed(self) -> dict:
        """{"red": [...], "yellow": [...]}: the entries not yet acknowledged, newest first."""
        with self.lock:
            out = {"red": [], "yellow": []}
            for e in self.items.values():
                if e["acked_ts"] is None:
                    out[BOX[e["kind"]]].append(dict(e, box=BOX[e["kind"]]))
        for v in out.values():
            v.sort(key=lambda e: -e["last_ts"])
        return out

    def since_reset(self) -> dict:
        """{"red": [...], "yellow": [...]}: every entry since the last Reset All, acknowledged or not, newest first
        (the initech's load review, Nov 12, note 17: a box lists these and its number is how many there are). Each says
        whether its condition is still on ("on"). An entry kept on through a Reset isn't one of them."""
        with self.lock:
            out = {"red": [], "yellow": []}
            for e in self.items.values():
                if e["first_ts"] > self.reset_ts:
                    on = e["cleared_ts"] is None and self.current.get((e["agent"], e["kind"])) == e["id"]
                    out[BOX[e["kind"]]].append(dict(e, box=BOX[e["kind"]], on=on))
        for v in out.values():
            v.sort(key=lambda e: -e["last_ts"])
        return out

    def unacked(self) -> dict:
        """{"red": n, "yellow": n}: entries not yet acknowledged, also those whose condition is over (they keep the
        caution light lit until acknowledged; initech, Nov 4)."""
        out = {"red": 0, "yellow": 0}
        with self.lock:
            for e in self.items.values():
                if e["acked_ts"] is None:
                    out[BOX[e["kind"]]] += 1
        return out

    def on_now(self) -> dict:
        """{agent: "red" or "yellow"}: the agents with a condition on now (acknowledged or not), the worse box
        winning; the Usage tab's three charts group the agents by it."""
        out = {}
        with self.lock:
            for e in self.items.values():
                if e["cleared_ts"] is None and self.current.get((e["agent"], e["kind"])) == e["id"]:
                    if out.get(e["agent"]) != "red":
                        out[e["agent"]] = BOX[e["kind"]]
        return out

    def acked_on(self) -> set:
        """(agent, kind) of the acknowledged entries whose condition is still on."""
        with self.lock:
            return {(e["agent"], e["kind"]) for e in self.items.values()
                    if e["acked_ts"] is not None and e["cleared_ts"] is None
                    and self.current.get((e["agent"], e["kind"])) == e["id"]}

    def recall(self) -> list[dict]:
        """Acknowledged entries of the last RECALL_S, the latest acknowledged first; none from before the last
        Reset (those it acknowledged itself included)."""
        since = self.clock() - RECALL_S
        with self.lock:
            rows = [dict(e, box=BOX[e["kind"]]) for e in self.items.values()
                    if e["acked_ts"] is not None and e["acked_ts"] >= since and e["acked_ts"] > self.reset_ts]
        rows.sort(key=lambda e: (-e["acked_ts"], -e["last_ts"]))
        return rows[:RECALL_ROWS]

    def _trim(self, out: list) -> None:
        """Under the lock: acknowledged entries past RECALL_S go once over; past KEEP, the oldest acknowledged."""
        now = self.clock()
        drop = [i for i, e in self.items.items() if e["acked_ts"] is not None and e["cleared_ts"] is not None
                and now - e["acked_ts"] > RECALL_S and e["first_ts"] <= self.reset_ts]
        if len(self.items) - len(drop) > KEEP:
            rest = sorted((e["acked_ts"], i) for i, e in self.items.items()
                          if e["acked_ts"] is not None and i not in set(drop))
            drop += [i for _, i in rest[:len(self.items) - len(drop) - KEEP]]
        for i in drop:
            e = self.items.pop(i)
            self._written.pop(i, None)
            if self.current.get((e["agent"], e["kind"])) == i:
                del self.current[(e["agent"], e["kind"])]
            self._pending[i] = None
        out.extend(drop)
