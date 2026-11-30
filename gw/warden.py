# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""This Warden's identity (plan F1, docs/plan-onboarding-and-hub.md 5.1): a random 128-bit Warden ID made at first
start and kept in the database (so in the data folder: a reinstall that keeps the data keeps the ID), the machine
name (the OS's, unless renamed in the dashboard), the organisation (blank until the Warden joins a hub) and one
sequence number for every record this Warden stores. A hub de-duplicates on (Warden ID, seq): a resend never
double counts.

A company-wide agent ID is the Warden ID plus the local "tenant/agent" name, shown as "agent @ machine": two
machines can both have a "coder" agent without a collision. Nothing here is sent anywhere (no hub client yet).
"""
import re
import secrets
import socket
import time

from . import db as dbm

SCHEMA = """
CREATE TABLE IF NOT EXISTS warden(
  id INTEGER PRIMARY KEY CHECK (id = 1), warden_id TEXT NOT NULL, created REAL,
  machine TEXT, org TEXT, seq INTEGER NOT NULL DEFAULT 0);
"""

MACHINE_MAX = 64
_BAD = re.compile(r"[\x00-\x1f\x7f]")


def ensure(db) -> str:
    """The Warden ID, made on first use. Safe with several processes starting at once (one row, id = 1). Writes
    only the first time: reading the ID never needs a writable database."""
    r = None
    try:
        r = db.execute("SELECT warden_id FROM warden WHERE id = 1").fetchone()
    except dbm.OperationalError:    # no table yet
        dbm.script(db, SCHEMA)
    if r:
        return r[0]
    db.execute("INSERT INTO warden(id, warden_id, created) VALUES(1, ?, ?) ON CONFLICT DO NOTHING",
               (secrets.token_hex(16), time.time()))
    return db.execute("SELECT warden_id FROM warden WHERE id = 1").fetchone()[0]


def os_machine_name() -> str:
    """The OS's name for this computer, without a DNS domain ("build-01.corp.example" -> "build-01")."""
    try:
        name = socket.gethostname()
    except OSError:
        name = ""
    name = name.split(".")[0] if name and not name.replace(".", "").isdigit() else name
    return _BAD.sub("", name)[:MACHINE_MAX] or "this computer"


def info(db) -> dict:
    """{"warden_id", "machine", "machine_renamed", "org"} for the dashboard and, later, the hub heartbeat."""
    wid = ensure(db)
    machine, org = db.execute("SELECT machine, org FROM warden WHERE id = 1").fetchone()
    return {"warden_id": wid, "machine": machine or os_machine_name(), "machine_renamed": bool(machine),
            "org": org or ""}


def check_machine_name(name) -> str | None:
    """A new machine name, cleaned; None (or blank) = back to the OS's name. ValueError in plain words."""
    if name is None:
        return None
    if not isinstance(name, str):
        raise ValueError("The machine name must be text.")
    name = name.strip()
    if not name:
        return None
    if _BAD.search(name):
        raise ValueError("The machine name can't contain control characters.")
    if len(name) > MACHINE_MAX:
        raise ValueError(f"The machine name can be at most {MACHINE_MAX} characters.")
    return name


def set_machine(db, name) -> dict:
    """Rename this machine (None or blank: use the OS's name again). Returns info()."""
    name = check_machine_name(name)
    ensure(db)
    db.execute("UPDATE warden SET machine = ? WHERE id = 1", (name,))
    return info(db)


def take_seq(db, n: int) -> int:
    """Reserve n sequence numbers; returns the first. Call inside the transaction that stores the records: the
    UPDATE takes the write lock, so two processes never get the same numbers, and a rollback gives them back."""
    db.execute("UPDATE warden SET seq = seq + ? WHERE id = 1", (n,))
    return db.execute("SELECT seq FROM warden WHERE id = 1").fetchone()[0] - n + 1


def agent_uid(warden_id: str, tenant: str, agent: str) -> str:
    """Company-wide agent ID: unique across machines."""
    return f"{warden_id}:{tenant}/{agent}"


def agent_label(agent: str, machine: str) -> str:
    return f"{agent} @ {machine}"
