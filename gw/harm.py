# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Does Gorilla Warden hurt production? (initech, Oct 15), from the proxy's own log: Warden's own time on each request
it forwarded (whole time minus the provider's, minus deliberate queue waits), every queue wait, every refusal,
and every failed request with its cause: Warden, possibly Warden, or the provider/network. Used by
`gw.report --harm` and by the S03/S04 and demo reports (harness/speed.py, demo/report.py)."""
import statistics
from collections import defaultdict


def refusal_rule(rules) -> str:
    """The rule by which Gorilla Warden refused a request (its log's rules, as a list), or ''."""
    return next((x for x in rules if x.startswith("blocked:") or x == "loop_halt"), "")


def queued_s(rules) -> float:
    """Seconds Warden held the request on purpose (fair share, rate-limit pacing): `queued:<s>` in its rules.
    Logged to the ms; builds before Oct 15 logged it to 0.1 s and left out waits under 0.1 s."""
    return sum(float(x.split(":", 1)[1]) for x in rules if x.startswith("queued:"))


# 502s the proxy logs for what the provider sent: an error event in its stream or in a 200 answer, or a stream it
# closed before the answer's end (gw/proxy.py)
PROVIDER_502 = ("upstream error in stream", "upstream error in a 200 answer", "upstream stream ended before")


def cause_of(status, error, rules) -> tuple[str, str]:
    """(kind, label) for one logged request that went wrong; kind: warden | maybe | provider | agent, or ''.
    Warden's own failures are logged 500 "internal error: ..." with no rule (a provider's 500 is the provider's);
    499 is the agent hanging up: in Warden's queue if logged "...while held in the queue" (with its wait), otherwise
    after Warden forwarded the
    request (or, on builds before Oct 15, possibly in the queue); a 502 is the provider's when it reported the
    error itself or closed the stream mid-answer, otherwise a dropped connection, the provider's or Warden's relay
    (its stream-size limit ends a stream the same way)."""
    refused = refusal_rule(rules)
    if refused:
        return "warden", f"refused ({refused})"
    if _websocket(rules):    # Warden's own 426, by design: the agent switches to HTTPS (not a failure)
        return "", ""
    if "bad_request" in rules:    # not JSON, too deep, malformed or too large: refused before it was read
        return "agent", f"the agent's request couldn't be read (HTTP {status})"
    error = str(error or "")
    if error.startswith("internal error"):   # not every 500: a provider's own is logged "upstream 500: ..." (or,
        # passed through, with no error), and counted as Warden's it showed in the no-harm reports as Warden's failure
        return "warden", f"Warden internal error ({error[:80]})"
    if status == 499 and "held in the queue" in error:
        return "warden", f"the agent gave up while Warden held it in the queue for {queued_s(rules):.1f} s (499)"
    if status == 499:
        return "maybe", "the agent hung up while the request was in Warden (499; queue or stream): check by hand"
    if status == 502 and error.startswith(PROVIDER_502):
        return "provider", f"provider/network HTTP 502 {error[:80]}"
    if status == 502:
        return "maybe", f"dropped stream, provider's or Warden's relay (502 {error[:60]}): check by hand"
    if (status or 0) >= 400:
        return "provider", f"provider/network HTTP {status} {error[:80]}".rstrip()
    return "", ""


def _websocket(rules) -> bool:
    """Warden turned down a WebSocket upgrade itself (426, never sent to the provider); the agent uses HTTPS."""
    return any(x.startswith("websocket_refused:") for x in rules)


# Measured Oct 15 with harness.stream_speed (provider, Warden and client in separate processes). One event every
# 2 ms, as tokens arrive: Warden logged 2.9 / 21 / 50 ms of its own time on answers of 20 / 200 / 600 events, and the
# client's wait for the whole answer grew by none of it (the Warden path even came out a little shorter, an effect of
# this test). All events at once: 2.3 ms logged and 0.8 ms added for 600 events, 6.9 ms and 0.9 ms for 2,000 (6.4/4.2 and
# 21/13 before the events of one read went out in one write). Relaying
# an event takes Warden tens of microseconds, mostly while the provider is still producing the next one, so the
# logged sum is kept as the conservative figure, with this note.
OWN_TIME_NOTE = ("For a streamed answer it adds up Warden's relay of each event as it arrived, mostly done while the "
                 "provider was still writing the next, so the agent's wait for the whole answer grows by less "
                 "(Oct 15 test, 600 events 2 ms apart: 50 ms logged, none added).")


def own_ms(rules, overhead_ms, status):
    """Warden's own ms on one logged request, or None if it has none to count: refusals and cache answers never
    reached the provider, and a hang-up's time is the agent's wait (in the queue or on the stream)."""
    if overhead_ms is None or status == 499 or refusal_rule(rules) or "cache_hit" in rules or _websocket(rules) \
            or "bad_request" in rules:
        return None
    return max(0.0, overhead_ms - queued_s(rules) * 1000)


def _group(kind: str, status) -> str:
    """A short name for like failures, for counting (cause_of's labels carry free text and seconds)."""
    if kind == "warden":
        return "the agent gave up in Warden's queue" if status == 499 else "Warden internal error"
    if kind == "maybe":
        return "the agent hung up (499)" if status == 499 else "dropped stream (502)"
    return f"HTTP {status}"


def _med(xs):
    return statistics.median(xs) if xs else float("nan")


def section(db, since: float, now: float) -> list[str]:
    """`gw.report --harm`: per agent, for the period: requests forwarded, Warden's own time (median, worst), queue
    waits, refusals, and failed requests by cause."""
    cols = {r[1] for r in db.execute("PRAGMA table_info(requests)")}
    over = "overhead_ms" if "overhead_ms" in cols else "NULL"
    agents = defaultdict(lambda: {"own": [], "waits": [], "refused": defaultdict(int), "ws": 0,
                                  "kinds": defaultdict(lambda: defaultdict(int))})
    for tenant, agent, rules, overhead, status, error in db.execute(
            f"SELECT tenant, agent, rules, {over}, status, error FROM requests WHERE ts>? AND ts<=? ORDER BY ts",
            (since, now)):
        a = agents[f"{tenant}/{agent}"]
        rules = [x for x in (rules or "").split(",") if x]
        q, refused = queued_s(rules), refusal_rule(rules)
        if q > 0:
            a["waits"].append(q)
        if refused:
            a["refused"][refused] += 1
            continue
        a["ws"] += _websocket(rules)
        kind, label = cause_of(status, error, rules)
        if kind:
            a["kinds"][kind][_group(kind, status)] += 1
        o = own_ms(rules, overhead, status)
        if o is not None:
            a["own"].append(o)
    out = ["\nDoes Gorilla Warden hurt production? (Warden's own time excludes the provider's time and deliberate "
           "queue waits. " + OWN_TIME_NOTE + ")"]
    if not agents:
        return out + ["  no requests in this period"]
    names = {"warden": "Warden", "maybe": "possibly Warden (check by hand)", "provider": "provider/network",
             "agent": "the agent's own request"}
    for name in sorted(agents):
        a = agents[name]
        own, waits = a["own"], a["waits"]
        line = f"  {name}: Warden's own time per forwarded request ({len(own)}): " + \
            (f"median {_med(own):.1f} ms, worst {max(own):.1f} ms" if own else "none logged")
        line += f"; queue waits {len(waits)}" + \
            (f" (total {sum(waits):.1f} s, longest {max(waits):.1f} s)" if waits else "")
        out.append(line)
        refused = ", ".join(f"{r} x{n}" for r, n in sorted(a["refused"].items()))
        failed = "; ".join(f"{names[k]}: " + ", ".join(f"{label} x{n}" for label, n in sorted(a["kinds"][k].items()))
                           for k in ("warden", "maybe", "provider", "agent") if a["kinds"][k])
        out.append(f"      refused {sum(a['refused'].values())}" + (f" ({refused})" if refused else "")
                   + "; failed requests: " + (failed or "none")
                   + (f"; WebSocket upgrades answered 426 by Warden (the agent switches to HTTPS) x{a['ws']}"
                      if a["ws"] else ""))
    return out
