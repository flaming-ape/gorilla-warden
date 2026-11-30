# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Admission control: per-team fair share of a provider account's rate limits, and budget
reservations for requests in flight. See docs/design-fair-share.md.

Rate limits. Anthropic meters rate limits with a token bucket: "your capacity is continuously replenished
up to your maximum limit, rather than being reset at fixed intervals" (platform.claude.com/docs/en/api/
rate-limits). Gorilla Warden keeps the same bucket per provider account (connection + credential), for
requests and for input tokens counted the provider's way (on Anthropic, tokens read from the prompt cache
don't count):
- Work-conserving: a request goes at once if the bucket has room and nobody is waiting. A team working
  alone can burst through the whole allowance, exactly as without Gorilla Warden.
- Fair when contended: once requests wait, the capacity coming back is shared between the teams that are
  waiting by deficit round robin (weights per team), so a team arriving after another has drained the
  bucket gets its share of the next refill, not the leftovers.
- Corrected by the provider: every response's "remaining" headers reset the bucket to what the provider
  reports, minus what Gorilla Warden has admitted since. That also covers requests sent before the limits
  were known and any traffic on the same key that doesn't go through Gorilla Warden.
- Estimates are settled: the bucket is charged a request's estimated tokens when it is admitted, and the
  difference to what the provider really counted is credited or deducted afterwards.
A request that can't be admitted within `max_wait_s` is refused with 429 + retry-after, so agent SDKs back
off as usual. Accounts whose limits are unknown (no headers yet, or subscriptions) are not gated.

Budgets. Spend is logged when a response completes, so requests already in flight were invisible to
budget checks (S05 under concurrency: overshoot of about one request per concurrent agent). Each
request reserves the most it may cost (its prompt and its largest possible answer: max_tokens x n) against
every block-mode budget that covers it, and is refused if that doesn't fit in what's left after the requests
already in flight. The reservation is held until the response is logged (its real cost replaces it), then
kept briefly while the log catches up. A budget can still be passed only when the provider counts more than
the request allowed for (a prompt counted higher than estimated, or a provider that ignores max_tokens).

Everything here is in memory in one place: the supervisor runs it as its own process and proxy
processes ask it over loopback HTTP (AdmissionClient); single-process mode uses Admission directly.
"""
import asyncio
import bisect
import collections
import hashlib
import hmac
import itertools
import json
import math
import secrets
import time
from urllib.parse import urlsplit

CUSHION = 0.01        # keep this share of each bucket unused, for timing differences with the provider
COLD_HOLD_S = 5.0     # longest a request waits for an account's first response to show the limits
SCARCE = 0.8          # a limit counts as scarce once this much of its bucket is used
SETTLE_HOLD_S = 60.0   # forget a settled request this long after its log row was committed (housekeeping only)
RESERVATION_TTL_S = 900.0   # drop an in-flight reservation that was never released (e.g. the proxy died)
RELEASED_KEEP_S = 120.0     # how long a released rid is remembered (see Admission._released)
IDLE_FORGET_S = 3600.0      # an account with nothing running or queued for this long is dropped from memory, its
                            # learned limits kept (Admission._known): subscription logins rotate, each a new account
KNOWN_KEEP_S = 31 * 86400.0  # how long those limits are kept after the account's last use (as account_limits)
LAST_SEEN_MAX = 500          # accounts whose latest headers a proxy re-sends after the shared process restarts
OPEN_MAX = 20000              # unsettled rate tickets a proxy keeps to re-register (a lost settle is dropped oldest first)
RESERVATION_RENEW_S = 300.0  # a proxy renews the hold of a request still running this often (answers can stream > 15 min)
PARK_BATCH_BYTES = 256 * 1024   # parked holds per call to the shared process, by size (the app takes up to 4 MB)
WATCH_S = 0.5           # a proxy with requests running checks this often that the shared process hasn't restarted
RESTART_GRACE_S = 1.5   # after a restart, a proxy's budget checks wait this long so every proxy can re-register its holds
# Partial outage (audit F-005): one proxy on its fallback while the others still use the shared process. The
# fallback may hold up to its share of what's left of a budget, which the shared process can't see; the others could
# hold all of it there, so together they held (1 + share) x what's left. Now every proxy tells the shared process it is
# there (each call, and a call every WATCH_S when it has nothing else to send), and the shared process counts the
# share of every proxy it hasn't heard from for SILENT_S as already held (Admission.reserve). A proxy that falls back
# makes its first fallback budget hold only once SILENT_S has passed since its last call that may have reached the
# shared process (AdmissionClient._fallback_wait), so by then the shared process surely counts its share.
SILENT_S = 2.0
# A proxy's settles ride on its next /admit (one call per request instead of two; S01, Oct 22: the proxy's own work
# around each call, not the admission process, was most of a call's 1-3 ms). Settles that finish in the same event-loop
# tick go together, at the end of that tick, if no admit took them first: no added wait (S14, Oct 23: a 5 ms wait left
# the shared process counting finished requests as running, and a few more provider 429s got through).
SETTLE_BATCH_MAX = 256

# Neutral rate-limit fields: the proxy's provider adapter translates each provider's headers into these
# (gw/providers), so admission never needs to know a provider's header names.
REQ_LIMIT, REQ_LEFT, TOK_LIMIT, TOK_LEFT = ("gw-req-limit",), ("gw-req-left",), ("gw-tok-limit",), ("gw-tok-left",)
RESPONSE_MARKER = "x-gw-response"

# The channel between proxies and the admission process (loopback HTTP). The supervisor's per-start secret is never
# sent: a program of another local user that takes the port while the admission process restarts (or before it
# starts) would otherwise get it, answer "admitted" to everything (block-mode budgets and fair share gone) and, with
# the secret, call the real process later. Each call is signed instead (time, one-time nonce, method, path, body)
# and the answer must carry the process's proof for that nonce; an answer without it counts as "unreachable", so
# the proxy falls back to its own admission.
AUTH_HEADER, PROOF_HEADER = "X-GW-Admission", "X-GW-Admission-Proof"
# Every answer names the admission process's start (a random id, covered by the proof): a proxy that sees it change
# knows the process restarted and forgot its holds, even if it made no call while it was down (aiohttp quietly drops
# pooled connections the server closed, so nothing else would tell it until the next renew, 5 minutes later).
INSTANCE_HEADER = "X-GW-Admission-Instance"
AUTH_WINDOW_S = 30.0    # a signed call older (or newer) than this is refused; within it, each nonce is accepted once


def channel_key(secret: str, channel: str) -> bytes:
    """A key per internal channel ("admission", "relay"), from the supervisor's secret: what one channel's listener
    sees is no use on another."""
    return hmac.new(secret.encode("utf-8", "surrogateescape"), channel.encode(), hashlib.sha256).digest()


def _mac(key: bytes, *parts: str) -> str:
    return hmac.new(key, "\n".join(parts).encode("utf-8", "surrogateescape"), hashlib.sha256).hexdigest()


def sign_call(key: bytes, method: str, path: str, body: bytes) -> tuple[str, str]:
    """(header value, nonce) for one call to the admission process."""
    ts, nonce = str(int(time.time() * 1000)), secrets.token_hex(12)
    return f"{ts}:{nonce}:{_mac(key, 'call', method, path, ts, nonce, hashlib.sha256(body).hexdigest())}", nonce


def reply_proof(key: bytes, nonce: str, instance: str = "") -> str:
    return _mac(key, "reply", nonce, instance)


class NotAdmission(Exception):
    """Something answered on the admission port without the admission process's proof."""


class AdmissionFailed(Exception):
    """The admission process itself answered with an error (5xx, proven): treated like being down (audit
    F-008). Before, the answer read as "no answer" (None): that request quietly used the fallback while the proxy
    stayed "up", nothing was logged, no recovery check ran, and a release that got the error was not kept to send
    again, so its hold stayed in the shared process until RESERVATION_TTL_S."""


def _num(h: dict, keys) -> int | None:
    for k in keys:
        v = h.get(k, "")
        if v.isascii() and v.isdigit():     # "²" passes isdigit() but not int(): the proxy failed at start-up on saved limits
            # over 15 digits is no limit at all, read as none: 400 digits overflowed a float and 5,000 broke int(),
            # both in settle, so the cold-start probe never settled and the account's next request waited 5 s
            return int(v) if len(v.lstrip("0")) <= 15 else None
    return None


def _over(held: float, add: float, remaining: float | None) -> bool:
    """A reserve is refused once what's held reaches the limit, or (add > 0) once this request wouldn't fit."""
    return remaining is not None and (held >= remaining or held + add > remaining)


class _Account:
    def __init__(self, period: float = 60.0, share: float = 1.0):
        self.period = period                    # the limits are per this many seconds (a minute)
        self.share = share                      # this admission's share of the account (fallback: 1/proxies)
        self.rpm = 0                            # learned from headers; 0 = unknown -> not gated
        self.itpm = 0
        self.req = self.tok = 0.0               # what's left in the buckets
        self.ts = 0.0                           # last refill
        self.log = collections.deque()          # (ts, ticket, tokens) admitted in the last period
        self.queues: dict[str, collections.deque] = {}
        self.deficit: dict[str, float] = collections.defaultdict(float)
        self.weights: dict[str, float] = {}
        self.rr: collections.deque = collections.deque()
        self.admitted_by_team: collections.Counter = collections.Counter()
        self.pending: dict[int, int] = {}       # ticket -> estimated tokens, until the provider's count arrives
        self.pending_tok = 0
        # Cold start: until the first response shows the limits, later requests wait (up to COLD_HOLD_S) rather
        # than all going out ungated (S13 realistic: 35-68 provider 429s in the first 2 s).
        self.probe: tuple | None = None         # (ticket, issued_at) of the request sent while limits are unknown
        self.no_limits = False                   # a response came back without rate-limit headers: never hold
        self.learned = asyncio.Event()
        self.cold_waiting = collections.deque() # futures of the requests held for the probe, oldest first
        self.used = time.time()                  # last admit, settle or observe (Admission._forget_idle)
        self.restored: set = set()              # tickets a proxy re-registered after a restart (hold_tickets)

    def idle(self, now: float) -> bool:
        return (now - self.used > IDLE_FORGET_S and not self.log and not self.pending and not self.rr
                and not any(self.queues.values()))

    def gated(self):
        return bool(self.rpm or self.itpm)

    def learn(self, h: dict, now: float) -> None:
        # A fallback's share (1/proxies) of a small limit is at least 1: int() rounded a limit of 1 or 2 a minute down
        # to 0, which reads as "no limits", so the fallback let everything through (audit F-007)
        rpm, itpm = (max(1, int(v * self.share)) if v else 0 for v in (_num(h, REQ_LIMIT), _num(h, TOK_LIMIT)))
        was = self.gated()
        if rpm:
            self.rpm = rpm
        if itpm:
            self.itpm = itpm
        if self.gated() and not was:              # first time: start from a full bucket minus what we sent
            self.ts = now
            self.req = self.rpm - len(self.log)
            self.tok = self.itpm - sum(e[2] for e in self.log)
        if self.gated():
            self.learned.set()
        elif h.get(RESPONSE_MARKER) == "1":       # a real response without per-minute limit headers:
            self.no_limits = True                 # e.g. a local model or a subscription; never hold it
            self.learned.set()

    def prune(self, now):
        if self.log and self.log[-1][0] > now + 1:   # the wall clock went back: what was admitted counts from now
            self.log = collections.deque((min(t, now), k, n) for t, k, n in self.log)
        while self.log and self.log[0][0] <= now - self.period:
            self.pending_tok -= self.pending.pop(self.log.popleft()[1], 0)
        if self.gated():
            dt = max(0.0, now - self.ts)
            self.ts = now
            self.req = min(self.rpm, self.req + dt * self.rpm / self.period)
            self.tok = min(self.itpm, self.tok + dt * self.itpm / self.period)

    def sync(self, ticket: int, h: dict, now: float) -> None:
        """Reset the buckets to the provider's own count, as reported on the response to `ticket`, minus
        everything admitted after it (the provider hadn't seen those yet) plus the refill since."""
        rem_r, rem_t = _num(h, REQ_LEFT), _num(h, TOK_LEFT)
        rem_r = None if rem_r is None else rem_r * self.share
        rem_t = None if rem_t is None else rem_t * self.share
        i = self.find(ticket)
        if i is None or not self.gated():
            return
        entry = self.log[i]
        self.prune(now)
        since = max(0.0, now - entry[0])
        later = list(itertools.takewhile(lambda e: e[1] > ticket, reversed(self.log)))
        if rem_r is not None and self.rpm:
            self.req = min(self.rpm, rem_r + since * self.rpm / self.period - len(later))
        if rem_t is not None and self.itpm:
            self.tok = min(self.itpm, rem_t + since * self.itpm / self.period - sum(e[2] for e in later))

    def find(self, ticket: int) -> int | None:
        """Where `ticket` is in the log (a negative index), or None. Searched from the newest: the log is in ticket
        order and a response usually comes back while only the requests admitted after it are newer. Searching from
        the oldest took the whole last minute's requests on every response (30,000 at 500 a second: ~0.85 ms each,
        about half the proxy's own time per request under load)."""
        for i, e in enumerate(reversed(self.log)):
            if e[1] <= ticket:
                return -1 - i if e[1] == ticket else None
        return None

    def fits(self, tokens):
        # a full bucket always takes one request: with a limit of 1 a minute (or a fallback's share of 2 or 3), the
        # cushion made the bucket too small for any request, and every request was refused after the longest wait
        if self.rpm and self.req < min(1 + CUSHION * self.rpm, self.rpm):
            return False
        if self.itpm:
            # oversized: goes alone once the bucket is full. Compared to the limit itself: "tok - itpm * 0.99" rounds
            # below the cushion for some limits (133333, a 400k limit's share for 3 proxies), and it never went
            if self.tok < min(tokens + CUSHION * self.itpm, self.itpm):
                return False
        return True

    def take(self, tokens):
        self.req -= 1
        self.tok -= tokens

    def charge(self, tokens):
        """What a request's estimate counts against the token bucket: at most one window's limit. An oversized
        estimate (a big first turn before the estimate ratio is learned) used to push the bucket far below zero, and
        a settle arriving after its log entry was pruned never credited it back, so every team waited it out."""
        return min(tokens, max(1, int(self.itpm))) if self.itpm else tokens

    def cost(self, tokens):
        """Share of the account's capacity this request uses, counting only the limits that are scarce
        right now (dominant share over scarce resources). A team whose new agents look token-heavy before
        caching kicks in doesn't lose its share of requests when requests are what runs out."""
        req = 1 / self.rpm if self.rpm else 0.0
        tok = tokens / self.itpm if self.itpm else 0.0
        req_scarce = bool(self.rpm) and self.req <= (1 - SCARCE) * self.rpm
        # judged from what the provider really counted: estimates still in flight are added back
        tok_scarce = bool(self.itpm) and self.tok + self.pending_tok <= (1 - SCARCE) * self.itpm
        if req_scarce and tok_scarce:
            return max(req, tok)
        if tok_scarce:
            return tok
        if req_scarce or self.rpm:
            return req
        return tok

    def retry_after(self, tokens: int = 0) -> int:
        """Seconds until a request of `tokens` would fit: whichever bucket (requests or tokens) refills last."""
        secs = 1.0
        if self.rpm:
            secs = max(secs, (1 + CUSHION * self.rpm - self.req) / (self.rpm / self.period))
        if self.itpm:
            secs = max(secs, (min(tokens, self.itpm) + CUSHION * self.itpm - self.tok) / (self.itpm / self.period))
        return max(1, int(secs + 0.999))


class _Accounts(dict):
    """account -> _Account. A new one starts from the limits remembered when it was last dropped as idle, so a
    forgotten account doesn't start cold (no probe, no hold): its bucket is full, as after any idle minute."""
    def __init__(self, window: float, share: float):
        super().__init__()
        self.window, self.share = window, share
        self.known: dict[str, tuple] = {}       # account -> (rpm, itpm, no_limits, last used)

    def __missing__(self, account):
        acc = self[account] = _Account(self.window, self.share)
        k = self.known.pop(account, None)
        if k:
            acc.rpm, acc.itpm, acc.no_limits = k[0], k[1], k[2]
            acc.ts, acc.req, acc.tok = time.time(), float(acc.rpm), float(acc.itpm)
            if acc.gated() or acc.no_limits:
                acc.learned.set()
        return acc


class Admission:
    def __init__(self, max_wait_s: float = 20.0, window: float = 60.0, share: float = 1.0):
        self.max_wait_s = max_wait_s
        self.share = share          # < 1 for a proxy's fallback: its share of limits and of remaining budgets
        self.accounts: _Accounts = _Accounts(window, share)
        self._forgot = 0.0
        self.tickets: dict[int, _Account] = {}
        # ids start at a random point: a settle or release for a ticket from before a restart (sent late, or
        # replayed after an outage) can't match a new request's ticket or reservation
        self._ids = itertools.count(1 + secrets.randbelow(1 << 48))
        # scope -> {res: (usd, tok, renewed_at, owner)}; owner is set once the hold is parked (see park)
        self.inflight: dict[str, dict[int, tuple]] = collections.defaultdict(dict)
        # scope -> [(committed_at, usd, tok)] sorted by commit time: a check sums only the few committed after
        # its read (a bisect), not every request of the last minute (that scan cost 1.5 ms at 330 requests/s)
        self.settled: dict[str, list] = {}
        # rid -> wall time of its release, kept RELEASED_KEEP_S: a renew still in flight when its request finished
        # must not add the released hold back (nobody would own it; it would count twice for RESERVATION_TTL_S)
        self._released: dict[int, float] = {}
        self._swept = 0.0
        self.instance = secrets.token_hex(8)    # names this start (INSTANCE_HEADER)
        self.proxies: dict[str, tuple] = {}     # proxy (its owner id) -> (its share, when last heard, monotonic): SILENT_S
        self._wake = asyncio.Event()
        self._task = None

    # ------------------------------------------------------------ rate limits
    def note_limits(self, account: str, headers: dict) -> None:
        """Learn the provider's limits from response headers (Anthropic and OpenAI names)."""
        acc = self.accounts[account]
        acc.used = now = time.time()
        acc.learn({k.lower(): v for k, v in headers.items()}, now)
        self._forget_idle(now)

    def _forget_idle(self, now: float) -> None:
        """Drop accounts idle for IDLE_FORGET_S, keeping their limits (at most one sweep a minute). Each subscription
        login is an account of its own and they rotate, so the accounts used to pile up for as long as it ran."""
        if 0 <= now - self._forgot < 60:
            return
        self._forgot = now
        for name, acc in list(self.accounts.items()):
            acc.prune(now)          # an account's last minute is otherwise only cleared by its own next request
            if acc.idle(now):
                del self.accounts[name]
                if acc.gated() or acc.no_limits:
                    self.accounts.known[name] = (acc.rpm, acc.itpm, acc.no_limits, acc.used)
        known = self.accounts.known
        for name in [n for n, k in known.items() if now - k[3] > KNOWN_KEEP_S]:
            del known[name]

    def observe(self, account: str, headers: dict) -> None:
        """Take the provider's limits and remaining capacity from a response that didn't go through this
        admission (its share of them, for a fallback). Used to start a fallback, or a restarted admission
        process, from the provider's real state instead of a full bucket."""
        h = {k.lower(): v for k, v in headers.items()}
        acc = self.accounts[account]
        acc.used = now = time.time()
        acc.learn(h, now)
        self._forget_idle(now)
        if not acc.gated():
            return
        acc.prune(now)
        rem_r, rem_t = _num(h, REQ_LEFT), _num(h, TOK_LEFT)
        # requests still running from before a restart (re-registered by their proxies): the provider's remaining
        # count may not include them yet, so they are taken off it, whichever proxy's headers come last
        acc.restored = {t for t in acc.restored if t in acc.pending}
        if rem_r is not None and acc.rpm:
            acc.req = min(acc.rpm, rem_r * acc.share) - len(acc.restored)
        if rem_t is not None and acc.itpm:
            acc.tok = min(acc.itpm, rem_t * acc.share) - sum(acc.pending[t] for t in acc.restored)

    def hold_tickets(self, items) -> None:
        """A restarted shared process learns the requests the proxies had admitted and not yet settled, each
        [ticket, account, estimated tokens]: counted in its account's buckets as if admitted now, and settled as
        usual when they end (audit F-020: with a full bucket after a restart, agents got the provider's 429s).
        A ticket this process already knows (it didn't restart) is left as it is."""
        now = time.time()
        for it in items:
            try:
                t, account, tokens = int(it[0]), str(it[1]), int(it[2])
            except (TypeError, ValueError, IndexError):
                continue
            if t in self.tickets:
                continue
            acc = self.accounts[account]
            acc.used = now
            tokens = acc.charge(max(0, tokens))
            acc.log.append((now, t, tokens))
            acc.pending[t] = tokens
            acc.pending_tok += tokens
            if acc.gated():
                acc.take(tokens)
            acc.restored.add(t)
            self.tickets[t] = acc

    def set_weight(self, account: str, team: str, weight: float) -> None:
        self.accounts[account].weights[team] = weight

    async def admit(self, account: str, team: str, tokens: int, weight: float | None = None,
                    max_wait: float | None = None) -> dict:
        """Wait for a slot, at most `max_wait` (default max_wait_s). Returns {"ok": True, "ticket", "waited"}
        or {"ok": False, "retry_after"}."""
        max_wait = self.max_wait_s if max_wait is None else max(0.0, max_wait)
        acc = self.accounts[account]
        if weight is None:                      # none given: the one set before (set_weight), else 1
            acc.weights.setdefault(team, 1.0)
        else:
            if not (isinstance(weight, (int, float)) and math.isfinite(weight) and weight > 0):
                weight = 1.0    # nan/inf made the deficit test always serve that team: every other team starved
            acc.weights[team] = weight   # the current setting: a changed team weight used to wait for a full restart
        acc.used = now = time.time()
        self._forget_idle(now)
        acc.prune(now)
        cold = 0.0
        if not acc.gated() and not acc.no_limits:
            # a probe "from the future" (the wall clock went back) is stale too: else, if its answer never came, every
            # request waited the whole COLD_HOLD_S until the clock caught up (an hour back: an hour of 5 s waits)
            t0 = time.monotonic()                  # the hold's budget on the monotonic clock (the wall clock may jump)
            while True:
                if acc.probe is None or not 0 <= now - acc.probe[1] <= COLD_HOLD_S:
                    t = self._grant(acc, team, tokens, now)   # the first request finds out the limits
                    acc.probe = (t, now)
                    return {"ok": True, "ticket": t, "waited": cold}
                # others wait briefly for its response headers. If it settles without them (the agent hung up, a
                # connection error), the oldest one held becomes the probe (settle hands it over; one woken per
                # failure, not all): they used to wait the whole hold. Never longer than COLD_HOLD_S in all.
                me = asyncio.get_running_loop().create_future()
                while acc.cold_waiting and acc.cold_waiting[0].done():
                    acc.cold_waiting.popleft()
                acc.cold_waiting.append(me)
                learned = asyncio.ensure_future(acc.learned.wait())
                wait = min(COLD_HOLD_S - cold, max(0.0, acc.probe[1] + COLD_HOLD_S - now))
                try:
                    await asyncio.wait([learned, me], timeout=max(0.0, wait), return_when=asyncio.FIRST_COMPLETED)
                except asyncio.CancelledError:   # the caller went away just as the probe was handed to it: pass it on
                    if me.done() and not me.cancelled() and acc.probe is None:
                        self._hand_probe(acc)
                    raise
                finally:
                    learned.cancel()
                    handed = me.done() and not me.cancelled()
                    me.cancel()
                cold = time.monotonic() - t0
                now = time.time()
                acc.prune(now)
                if acc.gated() or acc.no_limits:
                    break
                if not handed or cold >= COLD_HOLD_S:
                    return {"ok": True, "ticket": self._grant(acc, team, tokens, now), "waited": cold}
            if not acc.gated():
                return {"ok": True, "ticket": self._grant(acc, team, tokens, now), "waited": cold}
        if not acc.gated() or (not any(acc.queues.values()) and acc.fits(tokens)):
            return {"ok": True, "ticket": self._grant(acc, team, tokens, now), "waited": cold}
        fut = asyncio.get_running_loop().create_future()
        q = acc.queues.setdefault(team, collections.deque())
        if team not in acc.rr:
            acc.rr.append(team)
        q.append((fut, tokens, now))
        self._ensure_scheduler()
        self._wake.set()
        try:
            ticket = await asyncio.wait_for(asyncio.shield(fut), timeout=max_wait)
            return {"ok": True, "ticket": ticket, "waited": cold + time.time() - now}
        except asyncio.TimeoutError:
            if fut.done() and not fut.cancelled():   # granted at the last moment: hand it back
                self.settle(fut.result(), 0)
            else:
                fut.cancel()
            return {"ok": False, "retry_after": acc.retry_after(tokens)}
        except asyncio.CancelledError:              # the caller went away: give up the place in the queue
            if fut.done() and not fut.cancelled():
                self.settle(fut.result(), 0)
            else:
                fut.cancel()
            raise

    @staticmethod
    def _hand_probe(acc):
        """The probe is free again: the oldest request still held for it becomes the next probe."""
        while acc.cold_waiting:
            w = acc.cold_waiting.popleft()
            if not w.done():
                w.set_result(True)
                return

    def _grant(self, acc, team, tokens, now):
        """Every request gets a ticket, gated or not, so requests sent before the limits were known are
        counted too."""
        t = next(self._ids)
        tokens = acc.charge(tokens)
        acc.log.append((now, t, tokens))
        acc.pending[t] = tokens
        acc.pending_tok += tokens
        if acc.gated():
            acc.take(tokens)
        acc.admitted_by_team[team] += 1
        self.tickets[t] = acc
        if len(self.tickets) > 4096 and t % 1024 == 0:   # tickets never settled (a lost reply): dropped once their
            self.tickets = {k: a for k, a in self.tickets.items() if k in a.pending}   # window has passed
        return t

    def settle(self, ticket: int, counted_tokens: int | None, headers: dict | None = None) -> None:
        """The response arrived. Replace the request's estimated tokens with what the provider counted
        (crediting or deducting the difference), learn the limits, and correct the buckets from the
        provider's remaining-capacity headers."""
        acc = self.tickets.pop(ticket, None)
        if acc is None:
            return
        acc.used = now = time.time()
        acc.pending_tok -= acc.pending.pop(ticket, 0)
        h = {k.lower(): v for k, v in (headers or {}).items()}
        i = acc.find(ticket) if counted_tokens is not None else None
        if i is not None:
            ts, t, est = acc.log[i]
            acc.log[i] = (ts, t, counted_tokens)
            if acc.gated():
                acc.tok = min(acc.itpm, acc.tok + est - counted_tokens)
        if h:
            acc.learn(h, now)
            acc.sync(ticket, h, now)
        if acc.probe and acc.probe[0] == ticket and not acc.gated() and not acc.no_limits:
            acc.probe = None    # settled without showing the limits (no answer, or one already told)
            self._hand_probe(acc)
        self._wake.set()

    def _ensure_scheduler(self):
        if self._task is None or self._task.done():
            self._task = asyncio.get_running_loop().create_task(self._schedule())

    async def _schedule(self):
        while True:
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=0.05)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()
            now = time.time()
            busy = False
            for acc in self.accounts.values():
                busy |= self._serve(acc, now)
            if not busy:
                self._task = None
                return

    def _serve(self, acc: _Account, now: float) -> bool:
        """Deficit round robin over the teams with waiting requests: the capacity coming back is shared
        between them. Stops when the head request doesn't fit (until the next refill)."""
        acc.prune(now)
        for team in list(acc.rr):
            q = acc.queues.get(team)
            while q and q[0][0].done():          # timed out / cancelled
                q.popleft()
            if not q:
                acc.rr.remove(team)
                acc.deficit.pop(team, None)
        if not acc.rr:
            return False
        # One request's worth of capacity per round (times the team's weight): teams alternate request by request.
        # Was 2% of a minute (8 requests at 400/min); when capacity returns one request every 0.15 s, a late team
        # then waited ~1.9 s for the other team's 8 (real-speed test, 2026-10-04; the initech: "within about a second").
        quantum = 1 / acc.rpm if acc.rpm else 0.002
        guard = 0
        while acc.rr and guard < 10000:
            guard += 1
            team = acc.rr[0]
            q = acc.queues[team]
            fut, tokens, _ = q[0]
            c = acc.cost(tokens)
            if acc.deficit[team] < c:
                # this team's turn is over: the next team's starts and gets its quantum now, to spend first. It
                # used to be credited at the end of its own turn instead, so a newly arrived team's first turn
                # sent nothing and the other team went again (found by Fix-Test-Bot, practice eval 2026-10-08:
                # late team 0.40 s -> 0.25 s, behind a weight-3 team 0.85 s -> 0.40 s; weights unchanged)
                acc.rr.rotate(-1)
                nxt = acc.rr[0]
                acc.deficit[nxt] += quantum * acc.weights.get(nxt, 1.0)
                continue
            if not acc.gated() or not acc.fits(tokens):
                if not acc.gated():             # limits gone (shouldn't happen): let everyone through
                    q.popleft()
                    if not fut.done():
                        fut.set_result(self._grant(acc, team, tokens, now))
                    continue
                return True                       # bucket empty: try again on the next tick
            q.popleft()
            acc.deficit[team] -= c
            if not fut.done():
                fut.set_result(self._grant(acc, team, tokens, now))
            while q and q[0][0].done():
                q.popleft()
            if not q:
                acc.rr.remove(team)
                acc.deficit.pop(team, None)
        return bool(acc.rr)

    # ------------------------------------------------------------ budget reservations
    def heard(self, proxy: str, share) -> None:
        """A call from a proxy that is using this shared process (not its fallback), with its share (1/proxies)."""
        if not (isinstance(proxy, str) and isinstance(share, (int, float)) and math.isfinite(share) and 0 < share <= 1):
            return
        mono = time.monotonic()
        self.proxies[proxy] = (float(share), mono)
        if len(self.proxies) > 64:      # proxies restarted long ago (each start has a new id)
            self.proxies = {k: v for k, v in self.proxies.items() if mono - v[1] <= 60 * SILENT_S}

    def _absent(self) -> float:
        """The share of the proxies not heard from within SILENT_S: those that may be on their fallback, holding up
        to that share of each budget's remaining where this process can't see it. Counted from what was heard, not
        from a list of the silent ones, so a proxy this process never heard from (it started cut off, or this
        process restarted while it was) counts too, and one that was replaced (a new id) stops counting. 0 when no
        proxy ever said (calls made in the same process, older proxies)."""
        if not self.proxies:
            return 0.0
        mono = time.monotonic()
        absent = 1.0 - sum(share for share, t in self.proxies.values() if mono - t <= SILENT_S)
        return min(1.0, absent) if absent > 1e-6 else 0.0

    def reserve(self, scopes: dict, usd: float, tokens: int, now: float | None = None,
                read_at: float | None = None, rid: int | None = None, owner: str | None = None) -> dict:
        """scopes: {scope_key: {"usd": remaining or None, "tokens": remaining or None}} from the caller's
        logged spend, read from the log at `read_at` (wall clock). Same rule as the guard's check on logged
        spend (refuse once a limit is reached), but counting requests still in flight as already spent and this
        request's own estimate (its largest possible answer, audit F-001), so a limit isn't crossed unless the
        provider counts more than the request allowed for. A finished request counts here until the caller's read of
        the log includes it: if its row was committed after `read_at`, the caller's logged spend can't have
        it yet. Each request is counted exactly once (fixes S14's finding: a 10 s hold double-counted spend
        that was already in the log, and budgets blocked at about half). `owner`: the caller's parked holds
        are left out, since its own logged spend already counts those rows (see park)."""
        wall = time.time()
        read_at = wall if read_at is None else read_at
        self._expire(wall)
        if rid is not None and rid in self._released:
            # its release (sent when the caller gave up on this reserve) arrived first: holding it now would leak
            # the hold until RESERVATION_TTL_S, since nobody releases it again (post-audit review, Nov 3)
            return {"ok": False, "scope": next(iter(scopes), ""), "released": True}
        # The request's whole estimate (its largest possible answer: see the proxy's _reserve_budget) must fit in
        # what's left after the requests already in flight (audit F-001, initech, Nov 2). Before, only "held <
        # remaining" was checked outside fallback, so every concurrent request whose estimate was smaller than what
        # was left got through: 20 requests passed a $0.05 budget 25 times over. In fallback (share < 1) each proxy
        # may use only its share of what's left.
        fallback = self.share < 1
        add_usd, add_tok = usd, tokens
        # Shared process: the share of proxies not heard from (maybe on their fallback, holding up to it out of sight)
        # is not available here, so all the proxies together hold no more than what's left (F-005, see SILENT_S)
        part = self.share if fallback else 1.0 - self._absent()
        held = {}
        for key, rem in scopes.items():
            if part < 1:
                rem = {k: (None if v is None else v * part) for k, v in rem.items()}
            late = self._settled_since(key, read_at, wall)
            # a retried /reserve (the first try may have arrived, see _post) doesn't count its own earlier hold
            mine = [v for r, v in self.inflight.get(key, {}).items()
                    if r != rid and (v[3] is None or v[3] != owner)]
            held_usd = sum(v[0] for v in mine) + sum(x[1] for x in late)
            held_tok = sum(v[1] for v in mine) + sum(x[2] for x in late)
            if _over(held_usd, add_usd, rem.get("usd")):
                return {"ok": False, "scope": key, "held_usd": held_usd}
            if _over(held_tok, add_tok, rem.get("tokens")):
                return {"ok": False, "scope": key, "held_tokens": held_tok}
            held[key] = [held_usd, held_tok]
        # rid: chosen by a remote proxy, so a reply it gave up on (timeout) can still be released by id
        rid = next(self._ids) if rid is None else rid
        for key in scopes:
            self.inflight[key][rid] = (usd, tokens, wall, None)
        # what each limit already holds for other requests in flight: the proxy's "nearing" caution counts it
        return {"ok": True, "reservation": rid, "scopes": list(scopes), "held": held}

    def release(self, rid: int, scopes: list, usd: float, tokens: int, now: float | None = None,
                written_at: float | None = None) -> None:
        """The request finished and its row, with the actual cost, was committed to the log at `written_at`
        (wall clock). Only then does the reservation turn into 'settled': it keeps counting for checks that
        read the log before that commit, and no longer for any check after it."""
        written_at = time.time() if written_at is None else written_at
        self._released[rid] = time.time()
        for key in scopes:
            held = self.inflight.get(key)
            if held is not None and held.pop(rid, None) is not None and (usd or tokens):
                bisect.insort(self.settled.setdefault(key, []), (written_at, usd, tokens))
            if held is not None and not held:
                del self.inflight[key]          # one key per job: don't keep them all

    def finish(self, rid: int, scopes: list, usd: float, tokens: int) -> None:
        """The request finished with this actual cost; its log row isn't committed yet. Until it is (release), its
        hold counts the actual cost, not the estimate made before sending: a check made in between (the agent's next
        request, back to back) can't see the row, and an estimate below what the provider billed (an input the
        estimate can't see, such as a file by id) let request after request through while the log writer was behind.
        A hold already released isn't added back."""
        for key in scopes:
            held = self.inflight.get(key)
            v = None if held is None else held.get(rid)
            if v is not None:
                held[rid] = (float(usd), int(tokens), v[2], v[3])

    def renew(self, rid: int, scopes: list, usd: float | None = None, tokens: int | None = None) -> bool:
        """The request is still running: restart its hold's expiry clock, so an answer that streams for longer
        than RESERVATION_TTL_S keeps counting as in flight. False if the hold is already gone. With usd/tokens
        (a remote proxy re-registering after this process restarted), a missing hold is added back: a restart
        used to forget every request in flight, so each could be overshot by one more request. A hold it still has is
        raised to that cost, never lowered: a proxy's re-registration carries a finished request's actual cost, and its
        /finish may never have arrived (an error answer or a timeout; it isn't sent again), which left the estimate
        counting until the row was written (Nov 12). Never lowered, so a renewal sent before /finish but arriving after
        it can't put the estimate back."""
        wall, found = time.time(), False
        for key in scopes:
            v = self.inflight.get(key, {}).get(rid)
            if v is not None:
                u, t = v[0], v[1]
                if usd is not None:
                    u, t = max(u, float(usd)), max(t, int(tokens or 0))
                self.inflight[key][rid] = (u, t, wall, v[3])
                found = True
            elif usd is not None and rid not in self._released:
                self.inflight[key][rid] = (float(usd), int(tokens or 0), wall, None)
                found = True
        return found

    def park(self, items: list, owner: str) -> int:
        """items: [(rid, scopes, usd, tokens)] of requests that finished but whose log rows the database couldn't
        take yet (an outage: the proxy holds the rows in memory). Each hold stays, now with the actual cost, owned
        by `owner`, until the row is written and released: the other proxies read the log, which doesn't have the
        row, so only the hold counts it for them (before, it was released when the row was held, and another proxy
        never saw that spend during an outage). The owner's own checks leave it out (reserve), as its held rows
        already count it. Calling again renews the holds, and adds back any this process lost by restarting.
        Returns how many were kept (a hold released meanwhile isn't added back)."""
        wall, n = time.time(), 0
        for rid, scopes, usd, tokens in items:
            if rid in self._released:
                continue
            for key in scopes:
                self.inflight[key][rid] = (float(usd), int(tokens), wall, owner)
            n += 1
        return n

    def _settled_since(self, key: str, read_at: float, wall: float) -> list:
        """Settled requests of `key` committed after `read_at`, after dropping those far older than any read
        still in progress and, if the wall clock went back, those 'from the future' (they're in any read now)."""
        lst = self.settled.get(key)
        if not lst:
            return []
        old = bisect.bisect_left(lst, (wall - SETTLE_HOLD_S,))
        if old:
            del lst[:old]
        if lst and lst[-1][0] > wall + 5:
            del lst[bisect.bisect_right(lst, (wall + 5, math.inf, math.inf)):]
        return lst[bisect.bisect_right(lst, (read_at, math.inf, math.inf)):]

    def _expire(self, wall: float) -> None:
        if abs(wall - self._swept) < 1.0:   # a full sweep at most once a second (the clock going back also sweeps)
            return
        self._swept = wall
        if self._released:
            self._released = {r: t for r, t in self._released.items() if abs(wall - t) < RELEASED_KEEP_S}
        for key in list(self.settled):
            self._settled_since(key, wall, wall)
            if not self.settled[key]:
                del self.settled[key]
        for key, held in list(self.inflight.items()):       # a request that never reported back
            for rid, v in list(held.items()):
                if v[2] > wall + 5:                          # clock went back: the TTL counts from now
                    held[rid] = (v[0], v[1], wall, v[3])
            for rid in [r for r, v in held.items() if wall - v[2] > RESERVATION_TTL_S]:
                del held[rid]
            if not held:
                del self.inflight[key]

    def stats(self) -> dict:
        out = {}
        for name, acc in self.accounts.items():
            out[name] = {"rpm": acc.rpm, "itpm": acc.itpm, "requests_left": round(acc.req, 1),
                         "tokens_left": round(acc.tok),
                         "queued": {k: len(v) for k, v in acc.queues.items() if v},
                         "admitted_by_team": dict(acc.admitted_by_team)}
        return out


class AdmissionClient:
    """Proxy-process side when admission runs in its own process (supervisor setup).

    Failure handling (S14; initech, 2026-10-03: fail open, but degrade gracefully):
    - Every call has a short timeout: 1 s to connect and at most 2 s of silence. While a request waits in the
      queue, the admission process sends a heartbeat every second, so a long legitimate wait is fine but a
      hung process is noticed within about 2 s (it used to be up to 120 s). A call that fails to connect or loses
      its connection is tried once more at once before the proxy counts the process as down: one closed pooled
      connection used to be enough.
    - While the shared admission process is unreachable, this proxy uses its own in-process admission with
      its share of the provider's limits (1/number of proxy processes), so the proxies together stay under
      the provider's limits, and budget reservations keep working per process. A share is never below 1 of a
      limit the provider reports: a limit of 1 or 2 requests a minute is still enforced, not read as "no limits". A background check switches
      back as soon as the shared process answers again. Fallback tickets and reservations are negative
      numbers, so their settle/release goes to the right place.
    - Partial outage (one proxy on its fallback, the others not): the shared process counts the share of any
      proxy it hasn't heard from for SILENT_S as already held, and a proxy that falls back makes its first
      fallback budget hold only once that is sure, so all the proxies together hold no more than what's left
      of a budget (see SILENT_S).
    - An error answer from the shared process itself (5xx) counts as down too: the same warning, the fallback,
      the recovery check, and settles and releases kept to send again. Only a refusal of one call (4xx) leaves
      the proxy "up". A kept call that still gets an error once the process is back is dropped with a log line,
      so it can't keep the proxy on its fallback.
    """

    def __init__(self, url: str, secret: str, session, max_wait_s: float = 20.0, share: float = 1.0):
        self.url, self.session = url.rstrip("/"), session
        self.key = channel_key(secret, "admission")      # the secret itself is never sent (see AUTH_HEADER)
        self._base_path = urlsplit(self.url).path
        self.local = Admission(max_wait_s, share=share)
        self.down_since: float | None = None
        self._probe = None
        self.last_seen: dict[str, dict] = {}   # account -> latest rate-limit headers from the provider
        self._open: dict[int, tuple] = {}      # shared tickets not yet settled: ticket -> (account, tokens)
        self._seen_at: dict[str, float] = {}   # account -> when last_seen's headers came (wall clock)
        # settles and releases for the shared process's own tickets that couldn't be sent while it was down: sent when
        # it answers again, or its reservations would count as in flight until RESERVATION_TTL_S
        self._unsent: collections.deque = collections.deque(maxlen=10_000)
        # this proxy's holds in the shared process, rid -> (scopes, usd, tokens): re-registered after it restarts
        self._live: dict[int, tuple] = {}
        self.owner = secrets.token_hex(8)       # names this proxy's parked holds (Admission.park)
        # this proxy's parked holds in the shared process, rid -> (scopes, usd, tokens) at the actual cost: moved out
        # of _live, so a restart of the shared process gets them back parked (owner, actual cost), not as estimates
        self._parked: dict[int, tuple] = {}
        # fallback holds made during an outage, local rid -> rid of the same hold in the shared process once it's back:
        # the other proxies' checks there must count them too, until the request ends
        self._moved: dict[int, int] = {}
        self.instance: str | None = None        # the shared process's start we last heard from (INSTANCE_HEADER)
        self._synced: str | None = None         # the start that has been told this proxy's holds
        self._changed_at: float | None = None   # when a restart was noticed (monotonic)
        self._heard = 0.0                       # last answer from the shared process (monotonic)
        self._sync_lock = asyncio.Lock()
        self._resync_task = self._watch = None
        self._closed = False
        self._settles: list = []                # [ticket, counted, headers] not sent yet (this loop tick)
        self._flush = None                      # the timer that sends them if no admit takes them first
        # Telling the shared process this proxy is there (see SILENT_S): calls that say so, under way and when sent
        # (monotonic); and when the last of them ended, if it may have reached the shared process (not a refused connect)
        self._telling, self._told, self._reached = 0, 0.0, -math.inf
        self._beat = None

    def start(self):
        """Start saying this proxy is there (SILENT_S) before its first request: until then the shared process counts
        its share as held by a fallback. Also started by the first call."""
        if not self._closed and (self._beat is None or self._beat.done()):
            self._beat = asyncio.ensure_future(self._beat_loop())

    async def _beat_loop(self):
        """Say this proxy is there whenever WATCH_S has passed without a call that said so. A failed call marks the
        shared process down as any other does (the recovery check then takes over; nothing is said while down)."""
        while not self._closed:
            await asyncio.sleep(WATCH_S)
            if not self.down and self._tells() and time.monotonic() - self._told >= WATCH_S:
                await self._post("/hello", {})

    def _tells(self) -> bool:
        """Do this proxy's calls say it is there? Not while the shared process may lack some of its holds (a restart
        noticed, fallback holds still to be moved there): until they are re-registered, its share counts as held."""
        return self._synced == self.instance

    def close(self):
        """Stop the background checks (before the session closes, or they'd take the closed session for an outage)."""
        for t in (self._watch, self._probe, self._resync_task, self._flush, self._beat):
            if t is not None:
                t.cancel()
        self._closed = True

    @property
    def down(self) -> bool:
        return self.down_since is not None

    def _mark_down(self):
        if self._closed:
            return
        if self.down_since is None:
            self.down_since = time.time()
            print("admission process unreachable: using this proxy's own fallback admission", flush=True)
        if self._probe is None or self._probe.done():
            self._probe = asyncio.ensure_future(self._probe_loop())

    async def _call(self, method, path, body, timeout):
        """One signed call. The answer (None for a 4xx refusal) counts only with the admission process's proof for
        this call's nonce; without it, NotAdmission: something else holds the port. A proven 5xx is AdmissionFailed."""
        data = b"" if body is None else json.dumps(body).encode()
        auth, nonce = sign_call(self.key, method, self._base_path + path, data)
        headers = {AUTH_HEADER: auth}
        if body is not None:
            headers["Content-Type"] = "application/json"
        async with self.session.request(method, self.url + path, data=data if body is not None else None,
                                        headers=headers, timeout=timeout) as r:
            # every answer, errors included: an unproven 403/500 used to make each call quietly use the fallback with
            # the proxy still "up" (no warning, no recovery check) and dropped settles and releases instead of
            # keeping them for the real process, whose holds then stayed until RESERVATION_TTL_S
            inst = r.headers.get(INSTANCE_HEADER, "")
            if not hmac.compare_digest(r.headers.get(PROOF_HEADER, "").encode("utf-8", "surrogateescape"),
                                       reply_proof(self.key, nonce, inst).encode("utf-8", "surrogateescape")):
                raise NotAdmission()
            self._heard = time.monotonic()
            if inst != self.instance:
                self._new_instance(inst)
            text = await r.text()           # heartbeats (spaces) keep a queued admit alive
            if r.status >= 500:
                raise AdmissionFailed(r.status)
            return json.loads(text) if r.status == 200 else None

    async def ping(self, timeout: float = 1.0) -> bool:
        """Is the real admission process answering?"""
        import aiohttp
        try:
            return await self._call("GET", "/ping", None, aiohttp.ClientTimeout(total=timeout)) is not None
        except (NotAdmission, AdmissionFailed):
            return False

    def _new_instance(self, inst: str) -> None:
        """An answer from a start of the shared process other than the last one heard from."""
        known, self.instance = self.instance, inst
        if known is None:                       # first contact: nothing to tell it
            self._synced = inst
            return
        self._changed_at = time.monotonic()
        if self._live or self._parked or self.local.inflight:
            print("admission process restarted: re-registering this proxy's requests in flight", flush=True)
        if not self.down and not self._closed and (self._resync_task is None or self._resync_task.done()):
            self._resync_task = asyncio.ensure_future(self._resync())

    async def _resync(self):
        try:
            while self._synced != self.instance and not self.down:
                await self._reregister()
        except Exception:
            self._mark_down()                   # the recovery check re-registers once it answers

    async def _reregister(self):
        """Tell the shared process (just back, or restarted) the provider's latest state and this proxy's holds: a
        restarted process knows nothing of the requests still running, so each could be overshot by one more."""
        async with self._sync_lock:
            inst = self.instance
            for account, h in list(self.last_seen.items()):
                await self._call_or_drop("/limits", {"account": account, "headers": h}, 1.0)
            # the rate tickets still running (audit F-020), after the headers: their accounts' buckets are
            # then set from the provider's last count less these
            # and the requests this proxy's fallback let through since those headers (the provider's count in them
            # doesn't have them): S14's crash runs, the restarted process took 47 left and let the next wave of 38
            # through at once, though the fallbacks had just sent 38 (20 refused by the provider)
            items = [[t, a, n] for t, (a, n) in list(self._open.items())]
            for account, acc in list(self.local.accounts.items()):
                since = self._seen_at.get(account, 0.0)
                items += [[-t, account, n] for ts, t, n in list(acc.log) if ts >= since]
            for batch in _batches(items):
                await self._call_or_drop("/inflight", {"items": batch}, 2.0)
            self._move_local()
            for rid, (scopes, usd, tokens) in list(self._live.items()):   # the requests still running
                if rid in self._live:
                    await self._call_or_drop("/renew", {"rid": rid, "scopes": scopes, "usd": usd, "tokens": tokens}, 1.0)
            for batch in _batches([[rid, *v] for rid, v in list(self._parked.items())]):   # and those parked
                await self._call_or_drop("/park", {"items": batch, "owner": self.owner}, 5.0)
            self._synced = inst

    async def _call_or_drop(self, path, body, timeout):
        """A call made while catching up with the shared process (re-registering, sending what was queued). If the
        process answers it with an error, it is dropped with a log line instead of kept: one call it can't take must
        not keep this proxy on its fallback for good (the recovery check would fail on it every time)."""
        import aiohttp
        try:
            await self._call("POST", path, body, aiohttp.ClientTimeout(total=timeout))
        except AdmissionFailed as e:
            print(f"admission process answered a queued {path} with error {e.args[0]}: dropped it", flush=True)

    def _move_local(self):
        """Give each fallback hold still held (a request reserved during the outage, still running or parked) a rid
        in the shared process, registered with the others; release() ends both."""
        holds: dict[int, list] = {}
        for key, held in self.local.inflight.items():
            for lrid, (usd, tokens, _, owner) in held.items():
                if lrid not in self._moved:
                    holds.setdefault(lrid, [[], usd, tokens, owner])[0].append(key)
        for lrid, (scopes, usd, tokens, owner) in holds.items():
            rid = self._moved[lrid] = 1 + secrets.randbelow(1 << 53)
            (self._live if owner is None else self._parked)[rid] = (scopes, usd, tokens)
        return bool(holds)

    async def _watch_loop(self):
        """While this proxy has holds in the shared process, make sure it hasn't restarted unnoticed (an answer names
        its start). Regular calls count: the check only goes out after WATCH_S without one."""
        import aiohttp
        while self._live or self._parked:
            await asyncio.sleep(WATCH_S)
            if not self.down and self._synced != self.instance and (self._resync_task is None or self._resync_task.done()):
                self._resync_task = asyncio.ensure_future(self._resync())     # e.g. it restarted again during recovery
            if self.down or time.monotonic() - self._heard < WATCH_S:
                continue
            for attempt in (1, 2):              # the first try may hit a pooled connection the process closed
                try:
                    await self._call("GET", "/ping", None, aiohttp.ClientTimeout(total=1.0))
                    break
                except Exception:
                    if attempt == 2:
                        self._mark_down()

    def _ensure_watch(self):
        if self._live or self._parked:
            if self._watch is None or self._watch.done():
                self._watch = asyncio.ensure_future(self._watch_loop())

    async def _after_restart(self):
        """Just after a restart of the shared process, a budget check waits until every proxy has had time to
        re-register its holds (they notice within WATCH_S, or at the recovery check); before that it would miss them."""
        if self._changed_at is not None:
            if self._resync_task is not None and not self._resync_task.done():
                await asyncio.shield(self._resync_task)
            elif self._synced != self.instance:
                await self._resync()
            left = RESTART_GRACE_S - (time.monotonic() - self._changed_at)
            if left > 0:
                await asyncio.sleep(left)

    async def _probe_loop(self):
        while self.down_since is not None:
            # quick checks first: a restart of the shared process takes well under a second
            await asyncio.sleep(0.5 if time.time() - self.down_since < 10 else 2.0)
            try:
                if await self.ping():
                    await self._reregister()
                    while self._unsent:
                        path, body = self._unsent[0]
                        await self._call_or_drop(path, body, 1.0)
                        self._unsent.popleft()
                    print("admission process reachable again", flush=True)
                    self.down_since = None
                    if self._move_local():      # fallback holds made while the queued calls went out
                        self._synced = None
                        self._resync_task = asyncio.ensure_future(self._resync())
                    self._ensure_watch()
            except Exception:
                pass

    async def _post(self, path, body, keep=False):
        """POST to the shared process; None if it's down, failed or refused the call (4xx). keep: if it couldn't be
        delivered, or the process answered with an error (5xx, AdmissionFailed), send it once the process answers
        again (settles and releases of its own tickets). An error answer marks it down like a failed call: the
        warning is printed and the recovery check starts, which also sends what was kept."""
        import aiohttp
        if self.down:
            if keep:
                self._unsent.append((path, body))
            return None
        tell = self._tells()
        sent = {**body, "proxy": self.owner, "share": self.local.share} if tell else body
        if tell:
            self._telling += 1
            self._told = time.monotonic()
            if self._beat is None:
                self.start()
        reached = False
        try:
            # One quick second try on a connection error (audit F-005): the usual cause is a pooled connection
            # the shared process had closed, and one such call used to put this proxy on its fallback. Not after a
            # timeout (that's already 1-2 s of waiting: a hung process is still noticed within about 2 s) nor after an
            # answer (AdmissionFailed, NotAdmission).
            for attempt in (1, 2):
                try:
                    r = await self._call("POST", path, sent, aiohttp.ClientTimeout(sock_connect=1.0, sock_read=2.0))
                    reached = True
                    return r
                except aiohttp.ClientConnectorError:    # couldn't connect: this try never reached it
                    if attempt == 2:
                        raise
                except aiohttp.ClientConnectionError as e:
                    reached = True                      # it may have arrived
                    if attempt == 2 or isinstance(e, aiohttp.ServerTimeoutError):
                        raise
                except BaseException:
                    reached = True
                    raise
        except Exception:
            if keep:
                self._unsent.append((path, body))
            self._mark_down()
            return None
        finally:
            if tell:
                self._telling -= 1
                if reached:
                    self._reached = max(self._reached, time.monotonic())

    async def _fallback_wait(self):
        """Before this proxy's first fallback budget hold, wait until the shared process surely counts its share as
        held (F-005, see SILENT_S): SILENT_S after the end of its last call that said it was there and may have
        reached it. That covers both kinds of partial outage. If the shared process can't hear this proxy, it stopped
        hearing it before that call ended. If it hears the calls but this proxy gets no answers (they come too late,
        or not at all), it heard the last of them before that call ended, and this proxy says nothing more while it's
        down (the recovery check's calls don't say it). A refused connect never reached it: a proxy that never got
        through doesn't wait. The wait ends as soon as the shared process answers again (after a crash it's back in
        about 0.2 s, so this is mostly a hang or a cut-off proxy). At most about 2 s, once per outage; requests that
        need no budget hold aren't held."""
        while self.down and not self._closed:
            left = self._reached + SILENT_S + 0.1 - time.monotonic()
            if left <= 0 and not self._telling:
                return
            await asyncio.sleep(min(0.1, max(0.02, left)))

    def _take_settles(self) -> list:
        items, self._settles = self._settles, []
        if self._flush is not None:
            self._flush.cancel()
            self._flush = None
        return items

    def _queue_settles(self, items: list) -> None:
        if self.down:                           # sent once the process answers again
            self._unsent.append(("/settle", {"items": items}))
            return
        self._settles.extend(items)
        if len(self._settles) >= SETTLE_BATCH_MAX:
            asyncio.ensure_future(self._send_settles())
        elif self._flush is None:
            self._flush = asyncio.get_running_loop().call_soon(
                lambda: asyncio.ensure_future(self._send_settles()))

    async def _send_settles(self):
        items = self._take_settles()
        if items:
            await self._post("/settle", {"items": items}, keep=True)

    async def admit(self, account, team, tokens, weight=1.0):
        start = time.monotonic()
        r = None
        if not self.down:
            body = {"account": account, "team": team, "tokens": tokens, "weight": weight}
            items = self._take_settles()
            if items:
                body["settles"] = items         # applied before this admit, in the order they finished
            r = await self._post("/admit", body)
            if r is None and items:             # maybe not applied: settling a ticket twice does nothing
                self._queue_settles(items)
        if r is not None:
            if isinstance(r.get("ticket"), int) and r["ticket"] > 0:
                self._open[r["ticket"]] = (account, int(tokens))     # re-registered if the process restarts
                while len(self._open) > OPEN_MAX:
                    del self._open[next(iter(self._open))]
            return r
        # the shared process went away (maybe mid-queue): the fallback gets only what's left of the longest wait
        r = await self.local.admit(account, team, tokens, weight,
                                   max_wait=self.local.max_wait_s - (time.monotonic() - start))
        if r.get("ticket"):
            r["ticket"] = -r["ticket"]
        return r

    async def settle(self, ticket, counted, headers=None, account=None):
        if account and headers:                 # keep the fallback in step with the provider's real state
            self.last_seen.pop(account, None)    # newest last: the oldest are dropped first
            self.last_seen[account] = headers
            self._seen_at[account] = time.time()
            while len(self.last_seen) > LAST_SEEN_MAX:
                del self.last_seen[next(iter(self.last_seen))]
            if ticket >= 0:
                self.local.observe(account, headers)
        if ticket < 0:
            self.local.settle(-ticket, counted, headers)
        elif ticket:
            self._open.pop(ticket, None)
            self._queue_settles([[ticket, counted, headers or {}]])

    async def note_limits(self, account, headers):
        self.local.note_limits(account, headers)
        await self._post("/limits", {"account": account, "headers": headers})

    async def reserve(self, scopes, usd, tokens, now=None, read_at=None):
        r = await self._reserve_shared(scopes, usd, tokens, now, read_at)
        if r is None and self.down:     # (None while up: a refusal of this one call, 4xx; the fallback, as before)
            await self._fallback_wait()
            if not self.down and not self._closed:      # it answers again: ask it once more
                # if that fails too, the fallback at once (a process failing over and over costs one wait, not more)
                r = await self._reserve_shared(scopes, usd, tokens, now, read_at)
        if r is not None:
            return r
        r = self.local.reserve(scopes, usd, tokens, now, read_at, owner=self.owner)
        if r.get("reservation"):
            r["reservation"] = -r["reservation"]
        return r

    async def _reserve_shared(self, scopes, usd, tokens, now, read_at):
        r = None
        for attempt in range(3):    # asked again if a restarted process answered before it had everyone's holds
            if self.down:
                break
            await self._after_restart()
            if self.down:
                break
            rid = 1 + secrets.randbelow(1 << 53)
            try:
                r = await self._post("/reserve", {"scopes": scopes, "usd": usd, "tokens": tokens, "now": now,
                                                  "read_at": read_at, "rid": rid, "owner": self.owner,
                                                  "known": self.instance})
            except asyncio.CancelledError:      # the caller went away mid-call: the hold may exist all the same
                asyncio.ensure_future(self._post("/release", {"rid": rid, "scopes": list(scopes), "usd": 0, "tokens": 0,
                                                              "now": None, "written_at": None}, keep=True))
                raise
            if r is None:
                # the shared process may have made the hold and answered too late: release it once it's back,
                # or it would count against the budget for RESERVATION_TTL_S on top of the fallback's own hold
                self._unsent.append(("/release", {"rid": rid, "scopes": list(scopes), "usd": 0, "tokens": 0,
                                                  "now": None, "written_at": None}))
            elif r.get("restarted"):            # nothing held: wait for the others to re-register, then ask again
                r = None
                if attempt == 2:                # restarting over and over: treat it as down (fallback, recovery check)
                    self._mark_down()
                continue
            elif r.get("ok") and r.get("reservation"):
                self._live[r["reservation"]] = (list(scopes), usd, tokens)
                self._ensure_watch()
            break
        return r

    async def release(self, rid, scopes, usd, tokens, now=None, written_at=None):
        if rid < 0:
            self.local.release(-rid, scopes, usd, tokens, now, written_at)
            rid = self._moved.pop(-rid, 0)      # also registered in the shared process since (see _move_local)
        if rid > 0:
            self._live.pop(rid, None)
            self._parked.pop(rid, None)
            await self._post("/release", {"rid": rid, "scopes": scopes, "usd": usd, "tokens": tokens, "now": now,
                                          "written_at": written_at}, keep=True)

    def finish(self, rid, scopes, usd, tokens) -> None:
        """See Admission.finish. The local hold (fallback) changes at once; the shared process's is sent."""
        if rid < 0:
            self.local.finish(-rid, scopes, usd, tokens)
            rid = self._moved.get(-rid, 0)
        if rid > 0:
            if rid in self._live:   # re-registered after a restart of the shared process at the actual cost
                self._live[rid] = (list(scopes), usd, tokens)
            f = asyncio.ensure_future(self._post("/finish", {"rid": rid, "scopes": list(scopes), "usd": usd,
                                                             "tokens": tokens}))
            f.add_done_callback(lambda f: f.cancelled() or f.exception())

    async def renew(self, rid, scopes):
        if rid < 0:
            ok = self.local.renew(-rid, scopes)
            if -rid in self._moved:
                await self.renew(self._moved[-rid], scopes)
            return ok
        live = self._live.get(rid)
        r = await self._post("/renew", {"rid": rid, "scopes": scopes, **({"usd": live[1], "tokens": live[2]} if live else {})})
        return None if r is None else bool(r.get("ok"))   # None: unreachable, try again later

    async def park(self, items):
        """Admission.park for [(rid, scopes, usd, tokens)]. A hold the shared process couldn't be told about stays
        as it was (counted at its estimate, by this proxy too) until the next renewal reaches it."""
        local = [(-rid, sc, u, t) for rid, sc, u, t in items if rid < 0]
        if local:
            self.local.park(local, self.owner)
        # a fallback hold registered in the shared process since is parked there too
        remote = [[rid if rid > 0 else self._moved[-rid], sc, u, t] for rid, sc, u, t in items
                  if rid > 0 or -rid in self._moved]
        for rid, sc, u, t in remote:
            if rid in self._live or rid in self._parked:     # not released meanwhile
                self._live.pop(rid, None)
                self._parked[rid] = (sc, u, t)
        for batch in _batches(remote):
            if await self._post("/park", {"items": batch, "owner": self.owner}) is None:
                return      # down: the recovery check sends them all once it answers again


def _batches(items: list) -> list:
    """Split parked holds into calls of about PARK_BATCH_BYTES (a call over the app's size limit is refused, and the
    proxy would take the shared process for down). One item is at most a few KB: header lines are capped at 8 KB."""
    out, cur, size = [], [], 0
    for it in items:
        n = len(json.dumps(it)) + 1
        if cur and size + n > PARK_BATCH_BYTES:
            out.append(cur)
            cur, size = [], 0
        cur.append(it)
        size += n
    return out + [cur] if cur else out


class LocalAdmission:
    """Same async interface as AdmissionClient, backed by an in-process Admission (single process)."""

    def __init__(self, adm: Admission):
        self.adm = adm

    async def admit(self, account, team, tokens, weight=1.0):
        return await self.adm.admit(account, team, tokens, weight)

    async def settle(self, ticket, counted, headers=None, account=None):
        self.adm.settle(ticket, counted, headers)

    async def note_limits(self, account, headers):
        self.adm.observe(account, headers)

    async def reserve(self, scopes, usd, tokens, now=None, read_at=None):
        return self.adm.reserve(scopes, usd, tokens, now, read_at, owner="local")

    async def release(self, rid, scopes, usd, tokens, now=None, written_at=None):
        self.adm.release(rid, scopes, usd, tokens, now, written_at)

    def finish(self, rid, scopes, usd, tokens) -> None:
        self.adm.finish(rid, scopes, usd, tokens)

    async def renew(self, rid, scopes):
        return self.adm.renew(rid, scopes)

    async def park(self, items):
        self.adm.park(items, "local")


def make_admission_app(adm: Admission, secret: str):
    from aiohttp import web

    from . import httpserver
    httpserver.install()
    # no secret (started by hand, outside the supervisor): refuse everything rather than accept anything
    key = channel_key(secret, "admission") if secret else None
    # nonces of accepted calls (oldest first), each with the monotonic time it was accepted: each works once. Kept
    # 2 * AUTH_WINDOW_S by the monotonic clock, so a wall clock stepped back (NTP, by hand) can't stop the pruning and
    # let the set grow by every call until the clock catches up (hours at hundreds of calls a second).
    seen: dict[str, float] = {}

    async def check(request):
        """The call's body and the proof headers for the answer if it is signed with this start's key, recent and not
        a replay; else None."""
        if key is None:
            return None
        try:
            ts, nonce, mac = request.headers.get(AUTH_HEADER, "").split(":")
            sent = int(ts) / 1000
        except (ValueError, OverflowError):     # junk: wrong shape, not a number, or too big for a float
            return None
        if abs(time.time() - sent) > AUTH_WINDOW_S or nonce in seen:
            return None
        body = await request.read()
        want = _mac(key, "call", request.method, request.path, ts, nonce, hashlib.sha256(body).hexdigest())
        if not hmac.compare_digest(mac.encode("utf-8", "surrogateescape"), want.encode()):
            return None
        if nonce in seen:       # the same call sent twice at once: both passed the first look while the bodies came in
            return None
        mono = time.monotonic()
        while seen and next(iter(seen.values())) < mono - 2 * AUTH_WINDOW_S:
            del seen[next(iter(seen))]
        seen[nonce] = mono
        return body, {PROOF_HEADER: reply_proof(key, nonce, adm.instance), INSTANCE_HEADER: adm.instance}

    def guarded(handler):
        async def h(r):
            got = await check(r)
            if got is None:
                return web.json_response({"error": "forbidden"}, status=403)
            body, proof = got
            try:
                b = json.loads(body) if body else {}
                if isinstance(b, dict) and "proxy" in b:      # sent by a proxy using this process (SILENT_S)
                    adm.heard(b["proxy"], b.get("share"))
                return await handler(r, b, proof)
            except (ConnectionResetError, asyncio.CancelledError):
                raise
            except Exception as e:      # a genuine answer all the same: the proxy must not take it for an impostor
                return web.json_response({"error": type(e).__name__}, status=500, headers=proof)
        return h

    def settle_items(items):
        for ticket, counted, headers in items:
            adm.settle(int(ticket), counted, headers)

    async def admit(r, b, proof):
        settle_items(b.get("settles") or ())
        task = asyncio.ensure_future(adm.admit(b["account"], b["team"], int(b["tokens"]), float(b.get("weight", 1))))
        done, _ = await asyncio.wait({task}, timeout=0.5)
        if done:
            return web.json_response(task.result(), headers=proof)
        # queued: answer at once and send a heartbeat every second, so the proxy can tell a long wait from a
        # hung admission process
        resp = web.StreamResponse(headers={"Content-Type": "application/json", **proof})
        await resp.prepare(r)
        try:
            while not task.done():
                await asyncio.wait({task}, timeout=1.0)
                if not task.done():
                    await resp.write(b" ")
        except (ConnectionResetError, asyncio.CancelledError):
            task.cancel()
            raise
        try:
            await resp.write(json.dumps(task.result()).encode())
            await resp.write_eof()
        except (ConnectionResetError, asyncio.CancelledError):
            if task.result().get("ok"):              # the proxy never got its ticket: hand the slot back
                adm.settle(task.result()["ticket"], 0)
            raise
        return resp

    async def ping(r, b, proof):
        return web.json_response({"ok": True}, headers=proof)

    async def hello(r, b, proof):       # a proxy with nothing else to send says it's there (Admission.heard)
        return web.json_response({"ok": True}, headers=proof)

    async def settle(r, b, proof):
        if "items" in b:
            settle_items(b["items"])
        else:
            adm.settle(int(b["ticket"]), b.get("counted"), b.get("headers"))
        return web.json_response({"ok": True}, headers=proof)

    async def inflight(r, b, proof):
        adm.hold_tickets(b.get("items") or ())
        return web.json_response({"ok": True}, headers=proof)

    async def limits(r, b, proof):
        adm.observe(b["account"], b["headers"])   # limits, and remaining capacity if the headers carry it
        return web.json_response({"ok": True}, headers=proof)

    async def reserve(r, b, proof):
        known = b.get("known")
        if isinstance(known, str) and known != adm.instance:
            # the proxy last spoke to an earlier start: this one may not have every proxy's holds yet. Nothing is held;
            # the proxy waits for the others to re-register (RESTART_GRACE_S) and asks again
            return web.json_response({"ok": False, "restarted": True}, headers=proof)
        rid = b.get("rid")
        rid = int(rid) if isinstance(rid, int) and not isinstance(rid, bool) and rid > 0 else None
        owner = b.get("owner")
        return web.json_response(adm.reserve(b["scopes"], float(b["usd"]), int(b["tokens"]), b.get("now"), b.get("read_at"),
                                             rid, owner if isinstance(owner, str) else None), headers=proof)

    async def release(r, b, proof):
        adm.release(int(b["rid"]), b["scopes"], float(b["usd"]), int(b["tokens"]), b.get("now"),
                    b.get("written_at"))
        return web.json_response({"ok": True}, headers=proof)

    async def finish(r, b, proof):
        adm.finish(int(b["rid"]), b["scopes"], float(b["usd"]), int(b["tokens"]))
        return web.json_response({"ok": True}, headers=proof)

    async def renew(r, b, proof):
        usd = b.get("usd")
        ok = adm.renew(int(b["rid"]), b["scopes"], None if usd is None else float(usd), int(b.get("tokens") or 0))
        return web.json_response({"ok": ok}, headers=proof)

    async def park(r, b, proof):
        owner = b["owner"]
        if not isinstance(owner, str) or not owner:
            raise ValueError("owner")
        items = [(int(rid), list(sc), float(u), int(t)) for rid, sc, u, t in b["items"]]
        return web.json_response({"ok": True, "kept": adm.park(items, owner)}, headers=proof)

    async def stats(r, b, proof):
        return web.json_response(adm.stats(), headers=proof)

    app = web.Application(client_max_size=4 * 1024 * 1024)     # batches of parked holds (PARK_BATCH_BYTES)
    app.router.add_post("/admit", guarded(admit))
    app.router.add_post("/settle", guarded(settle))
    app.router.add_post("/limits", guarded(limits))
    app.router.add_post("/inflight", guarded(inflight))
    app.router.add_post("/reserve", guarded(reserve))
    app.router.add_post("/release", guarded(release))
    app.router.add_post("/finish", guarded(finish))
    app.router.add_post("/renew", guarded(renew))
    app.router.add_post("/park", guarded(park))
    app.router.add_get("/stats", guarded(stats))
    app.router.add_get("/ping", guarded(ping))
    app.router.add_post("/hello", guarded(hello))
    return app
