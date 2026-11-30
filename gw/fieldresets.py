# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The dashboard's per-field resets (initech, Nov 4, round 2): each top tile and the live flow's figures have a small ↺;
after a reset the field counts from then on and says "since HH:MM".

DISPLAY ONLY (the initech's hard rule): a reset stores the field's value at that moment, in the dashboard's settings
(ui_settings, key KEY), and the dashboard shows the value minus it. It never touches the request log, the spend the
limits count, or any limit, so no agent gets a fresh budget. A reset counts within its day: the fields are "today",
so at midnight they start from zero again and the reset is dropped. The Limits tab's meters have no reset (they show
exactly what the limits count).
"""
import json
import threading

KEY = "field_resets"
# field -> what it shows (all "today" figures). Not resettable: active agents (agents in the last 30 days),
# the subscription plan's % (the provider's own figure), right-now counts (agents busy, queued)
FIELDS = {
    "tile.tokens": "tokens today", "tile.api_usd": "API spend today", "tile.sub_tokens": "subscription tokens today",
    "tile.requests": "requests today", "tile.warnings": "warnings today", "tile.blocks": "blocked requests today",
    "tile.loops": "loops stopped today", "tile.saved_usd": "bloat removed today",
    "flow.spent": "spent today", "flow.saved": "saved today", "flow.avoided": "avoided today",
}


class FieldResets:
    def __init__(self, reg):
        self.reg = reg
        self.lock = threading.Lock()
        self.raw: dict[str, float] = {}         # each field's latest value as computed (before any reset)
        self.day: float = 0.0                   # the day those values count from
        try:
            v = json.loads(reg.get_setting(KEY) or "{}")
            self.resets = {k: r for k, r in v.items() if k in FIELDS and isinstance(r, dict)}
        except (ValueError, TypeError):
            self.resets = {}

    def shown(self, values: dict, day: float) -> tuple[dict, dict]:
        """values: {field: today's value}; day: today's start. Returns (the values to show, {field: reset time} for
        the fields reset today). Also keeps the values for reset()."""
        with self.lock:
            self.raw.update(values)
            self.day = day
            out, since = dict(values), {}
            for k, v in values.items():
                r = self.resets.get(k)
                if r and r.get("day") == day:
                    out[k] = max(0, v - r.get("base", 0))
                    since[k] = r.get("ts")
            return out, since

    def reset(self, field: str, now: float) -> bool:
        """Count `field` from now on (display only). False: not a resettable field, or its value isn't known yet."""
        with self.lock:
            if field not in FIELDS or field not in self.raw:
                return False
            self.resets = {k: r for k, r in self.resets.items() if r.get("day") == self.day}   # yesterday's dropped
            self.resets[field] = {"ts": now, "base": self.raw[field], "day": self.day}
            blob = json.dumps(self.resets)
        self.reg.set_setting(KEY, blob)
        return True
