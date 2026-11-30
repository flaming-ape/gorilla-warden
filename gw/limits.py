# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The one place where agent/team limits would be checked. Unlimited, and staying that way.

Gorilla Warden is open core (initech, 2026-10-04): the Apache-2.0 core is fully functional and UNLIMITED, with no
agent or team caps. Paid plans sell optional team features (commercial/), not capacity. This check point and the
active counts are kept as groundwork (the counts are shown on the dashboard); no caps are built on them.

What counts:
- **Active agent:** a distinct agent (tenant/agent) that sent a request in the last 30 days.
- **Active team:** a distinct tenant/team among active agents.
Counts come from the request log (Store.active_counts).

The guarantee: only something **new** is ever checked, either an agent being created in the dashboard,
or the first request from an agent that hasn't been active in the last 30 days. An agent that is
active is never checked again, not even if its requests arrive under a new team tag. So no limit can
cut off a running agent; at most it refuses a new one, with a plain message.
"""
from dataclasses import dataclass

ACTIVE_DAYS = 30


@dataclass
class Limits:
    max_agents: int | None = None    # None = unlimited (the current setting for every install)
    max_teams: int | None = None


@dataclass
class Decision:
    ok: bool
    reason: str = ""


UNLIMITED = Limits()


def check_new_agent(limits: Limits, active_agents: int, active_teams: int, team_is_new: bool) -> Decision:
    """Called only for an agent that isn't active yet. active_* are the current 30-day counts, not
    including this agent."""
    if limits.max_agents is not None and active_agents >= limits.max_agents:
        return Decision(False, f"this installation allows {limits.max_agents} active agents and {active_agents} "
                               "are active in the last 30 days. Running agents are not affected; remove an agent "
                               "you no longer use to free its place.")
    if team_is_new and limits.max_teams is not None and active_teams >= limits.max_teams:
        return Decision(False, f"this installation allows {limits.max_teams} active teams and {active_teams} are "
                               "active in the last 30 days. Running agents are not affected; add this agent to an "
                               "existing team, or retire a team you no longer use.")
    return Decision(True)
