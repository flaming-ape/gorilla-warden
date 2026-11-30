# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Live request events for the dashboard's data-flow window.

The proxy publishes an event at each stage of a request; dashboards that
are open receive them over Server-Sent Events. Nothing here is persisted:
history comes from the request log. Events carry no message content and no
credentials, only who / where / how much.

Event types:
  start     {id, agent, connection, kind, model, tools}   request received (tools: it carries tool results, so the
                                                           agent is working through its tools)
  upstream  {id}                                           provider answered (headers in)
  done      {id, agent, status, outcome, tokens, cost, tool, saved_est, reason}
            outcome: ok | warn | blocked | loop | error
  user_action {agent, action, reason}                     dashboard side: a person's Resume or Release of a stopped
                                                           agent (gw/stops.py)
  dropped   {id}                                           the dashboard stopped showing a request as in flight:
                                                           its worker no longer has it (its "done" was lost)
  limits    {connection, <plan-usage headers>}             worker -> dashboard only (not sent to browsers): a
                                                           subscription's plan usage, for the plan tiles

Multi-process: each worker's relay tags its events with a worker id and, every
LIVE_EVERY_S, sends {type: "live", worker, ids} with the requests it has in
flight. The dashboard drops in-flight entries of that worker not in the list
(a relay batch lost while the dashboard restarted) and all entries of a worker
silent for WORKER_GONE_S (a worker that crashed or was restarted mid-request).
"""
import asyncio
import itertools
import secrets
import time
from collections import deque

LIVE_EVERY_S = 5.0
WORKER_GONE_S = 30.0
LIMITS_EVERY_S = 60.0
AGENTS_KEPT = 2000    # agent_state / last_cost: the agents seen last (one named per session must not grow them)


class EventHub:
    def __init__(self):
        # ids are unique across proxy workers and restarts (the dashboard and the browser key in-flight
        # requests by id): a random start per process, still an exact integer in JavaScript (< 2**53)
        self._ids = itertools.count(secrets.randbelow(2 ** 31) * 2 ** 20 + 1)
        self._subs: set[asyncio.Queue] = set()
        self.recent: deque = deque(maxlen=200)
        self.inflight: dict[int, dict] = {}
        self.agent_state: dict[str, dict] = {}          # agent -> last tool / activity
        self.conn_limits: dict[str, dict] = {}          # connection -> provider usage-limit headers
        self.last_cost: dict[str, float] = {}           # agent -> cost of its last successful request
        self.forward = None                             # set in worker processes: relay events to the dashboard
        self._workers: dict[str, float] = {}            # dashboard side: worker id -> last heartbeat (monotonic)
        self._limits_sent: dict[str, float] = {}        # worker side: connection -> when its limits were last relayed
        self.storage: dict[str, dict] = {}              # worker -> its last "can't write the request log" report
        self.listeners: list = []                       # dashboard side: called with every shown event (gw/alerts.py)

    def next_id(self) -> int:
        return next(self._ids)

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=1000)
        self._subs.add(q)
        return q

    def unsubscribe(self, q: asyncio.Queue) -> None:
        self._subs.discard(q)

    def close(self) -> None:
        """Shutting down: tell every open stream to end (None), so stopping isn't held up by open dashboards."""
        for q in list(self._subs):
            try:
                q.put_nowait(None)
            except asyncio.QueueFull:
                q.get_nowait()
                q.put_nowait(None)

    def publish(self, event: dict) -> None:
        event.setdefault("ts", time.time())
        t = event.get("type")
        if t == "live":   # a worker's heartbeat (dashboard side): not shown, only corrects the in-flight list
            self._live(event.get("worker"), set(event.get("ids") or ()))
            return
        if t == "limits":   # a worker's plan-usage headers (dashboard side): kept for the plan tiles, not shown
            self._limits(event)
            return
        if t == "storage":  # a proxy can't write the request log (error None: it can again): for the dashboard's warning
            self.storage[str(event.get("worker") or "")] = event
            if self.forward:
                self.forward(event)
            return
        if t == "start":
            self.inflight[event["id"]] = {"agent": event["agent"], "connection": event["connection"],
                                          "stage": "sent", "ts": event["ts"], "worker": event.get("worker"),
                                          "tools": bool(event.get("tools"))}
        elif t == "upstream" and event["id"] in self.inflight:
            self.inflight[event["id"]]["stage"] = "streaming"
        elif t == "queued" and event["id"] in self.inflight:
            self.inflight[event["id"]]["stage"] = "queued"
        elif t == "user_action":
            # a person's Resume or Release (initech, Nov 12): the agent isn't held as stopped any more
            st = self.agent_state.get(event.get("agent"))
            if st is not None:
                st.pop("stopped", None)
        elif t == "done":
            self.inflight.pop(event["id"], None)
            st = self.agent_state.pop(event["agent"], {})   # re-added last: both stay oldest-first
            self.agent_state[event["agent"]] = st
            st.update(last_ts=event["ts"], last_outcome=event["outcome"], last_tool=event.get("tool"),
                      last_tokens=event.get("tokens", 0))
            if event["outcome"] in ("blocked", "loop"):
                # held for the fleet view until the agent's next request that goes through (initech, Nov 1), however
                # long that takes; the request log is read back only 10 minutes
                st["stopped"] = {"kind": event["outcome"], "reason": event.get("reason") or "", "ts": event["ts"]}
            elif event["outcome"] in ("ok", "warn"):
                st.pop("stopped", None)
            if event["outcome"] in ("ok", "warn") and event.get("cost"):
                self.last_cost.pop(event["agent"], None)
                self.last_cost[event["agent"]] = event["cost"]
            for d in (self.agent_state, self.last_cost):
                while len(d) > AGENTS_KEPT:
                    del d[next(iter(d))]
        # the body's fingerprint ("same": length + crc32) is for the alerts' repeat count and the relay to the
        # dashboard only; the snapshot and the browsers' stream don't get it
        shown = {k: v for k, v in event.items() if k != "same"} if "same" in event else event
        self.recent.append(shown)
        for fn in self.listeners:
            try:
                fn(event)
            except Exception:    # an alert must never cost a request event
                pass
        if self.forward:
            self.forward(event)
        self._send(shown)

    def _live(self, worker, ids: set) -> None:
        if not worker:
            return
        self._workers[worker] = time.monotonic()
        self._drop([i for i, f in self.inflight.items() if f.get("worker") == worker and i not in ids])

    def live_inflight(self) -> list[dict]:
        """In-flight requests, after dropping those of workers silent for WORKER_GONE_S."""
        now = time.monotonic()
        gone = {w for w, t in self._workers.items() if now - t > WORKER_GONE_S}
        if gone:
            self._drop([i for i, f in self.inflight.items() if f.get("worker") in gone])
            for w in gone:
                del self._workers[w]
        return list(self.inflight.values())

    def _drop(self, ids: list) -> None:
        for i in ids:
            del self.inflight[i]
            self._send({"type": "dropped", "id": i, "ts": time.time()})

    def worker_ids(self) -> list:
        """What this process has in flight (worker side, for the heartbeat)."""
        return list(self.inflight)

    def _send(self, event: dict) -> None:
        for q in list(self._subs):
            try:
                q.put_nowait(event)
            except asyncio.QueueFull:  # a stalled browser tab must never slow the proxy
                # drop it, and end its stream (None) so the browser reconnects and reloads, instead of
                # showing "Live" on a stream that gets no more events
                self._subs.discard(q)
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(None)

    def note_limits(self, connection: str, headers) -> None:
        """Keep the provider's usage-limit headers (e.g. a subscription's window and reset)."""
        from . import providers
        keep = providers.plan_usage_any(headers)   # only plan-usage headers some adapter knows; never credentials
        if keep:
            prev = self.conn_limits.get(connection, {})
            if set(keep) - set(prev):  # first time: note which usage headers this provider sends (no secrets)
                print(f"usage-limit headers from {connection}: "
                      + ", ".join(f"{k}={v}" for k, v in sorted(keep.items())), flush=True)
            now = time.time()
            self.conn_limits[connection] = {"ts": now, **keep}
            # a worker process: the dashboard runs in another process with its own hub, so send it the kept
            # headers (a few numbers, no credentials, no content). Only when a value changed, or once a minute
            # (or a clock set back by one) so its "as of" stays fresh and a restarted dashboard catches up. At
            # worst (an API key's -remaining counters move on every response) that is one small event per
            # response, as "done" is
            if self.forward and ({k: v for k, v in prev.items() if k != "ts"} != keep
                                 or abs(now - self._limits_sent.get(connection, 0.0)) >= LIMITS_EVERY_S):
                self._limits_sent[connection] = now
                self.forward({"type": "limits", "connection": connection, "ts": now, **keep})

    def storage_trouble(self) -> dict | None:
        """The latest report that a proxy can't write the request log, while it's current (a proxy repeats it
        every few seconds while it lasts, so one that recovered, or died, drops out), else None."""
        now = time.time()
        cur = [e for e in self.storage.values() if e.get("error") and abs(now - e.get("ts", 0)) < WORKER_GONE_S]
        return max(cur, key=lambda e: e.get("ts", 0)) if cur else None

    def _limits(self, event: dict) -> None:
        """Dashboard side: a worker's plan-usage headers. Filtered again, so only plan-usage headers are kept."""
        from . import providers
        keep = providers.plan_usage_any({k: v for k, v in event.items() if isinstance(v, str)})
        if keep and isinstance(event.get("connection"), str):
            self.conn_limits[event["connection"]] = {"ts": event["ts"], **keep}


def relay_token(secret: str) -> str:
    """What the relay sends in X-GW-Relay: derived from the supervisor's secret, never the secret itself, so a
    program that takes the dashboard port while the dashboard restarts learns nothing it can use on the admission
    process (gw/admission.py)."""
    from .admission import channel_key
    return channel_key(secret, "relay").hex()


class EventRelay:
    """Worker side of a multi-process setup: batch events and post them to the
    dashboard process every 50 ms. If the dashboard is down, events are dropped:
    the proxy never waits on it."""

    def __init__(self, url: str, secret: str, hub: EventHub | None = None):
        self.url, self.secret, self.hub = url, relay_token(secret), hub
        self.worker = secrets.token_hex(6)
        self.buf: list = []

    def push(self, event: dict) -> None:
        if len(self.buf) < 5000:
            self.buf.append({**event, "worker": self.worker})

    async def run(self, session) -> None:
        import aiohttp
        beat = 0.0
        while True:
            await asyncio.sleep(0.05)
            if self.hub is not None and time.monotonic() - beat >= LIVE_EVERY_S:
                # after this batch's events: any request started before it and not in the list has ended
                beat = time.monotonic()
                self.buf.append({"type": "live", "worker": self.worker, "ids": self.hub.worker_ids()})
            if not self.buf:
                continue
            batch, self.buf = self.buf, []
            try:
                async with session.post(self.url, json=batch, headers={"X-GW-Relay": self.secret},
                                        timeout=aiohttp.ClientTimeout(total=2)) as r:
                    await r.read()
            except Exception:   # dashboard restarting or down: these events are lost, requests are not
                pass
