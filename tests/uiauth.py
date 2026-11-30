# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Dashboard sign-in for tests: a setup token as `gorilla-warden setup-link` makes it, and the session token kept
as the page keeps it (the Authorization header on every later request; there are no cookies)."""
import json
import sqlite3

from gw import setup


def setup_token(db_path: str) -> str:
    con = sqlite3.connect(db_path, timeout=10, isolation_level=None)
    try:
        return setup.mint_token(con)
    finally:
        con.close()


def keep(client, body: dict, password: str | None = None) -> None:
    """Send this session's token on every later request of an aiohttp TestClient or ClientSession (and remember the
    password it signed in with, for a change that loosens protection: see call)."""
    session = getattr(client, "session", client)
    if body.get("token"):
        session.headers["Authorization"] = "Bearer " + body["token"]
    if password:
        session._gw_password = password


async def sign_up(client, db_path: str, password: str = "long-enough-1", headers=None):
    """POST /api/setup with a fresh setup token; the session is kept on the client. Returns the response."""
    r = await client.post("/api/setup", json={"password": password, "setup_token": setup_token(db_path)},
                          headers=headers or {"X-GW-UI": "1"})
    if r.status == 200:
        keep(client, await r.json(), password)
    return r


async def call(client, db_path: str, method: str, path: str, body=None, headers=None, loosen: bool = True):
    """A JSON request as the page makes it: /api/setup gets a fresh setup token (unless the body has one) and a
    session token from setup / login / a password change is kept. Logout doesn't drop the kept token, so a test
    still sees that the server ended it. A change that loosens protection is sent again with the password, as the
    page does after asking for it (gw/static/app.js api; tests/test_loosen_password checks the asking itself; pass
    loosen=False to see the server's first answer). Returns (status, body)."""
    if path == "/api/setup" and isinstance(body, dict) and "setup_token" not in body:
        body = {**body, "setup_token": setup_token(db_path)}
    r = await client.request(method, path, json=body, headers=headers)
    data = json.loads(await r.read() or b"{}")
    session = getattr(client, "session", client)
    if (loosen and r.status == 403 and isinstance(data, dict) and data.get("password_needed")
            and isinstance(body, dict) and "confirm_password" not in body and getattr(session, "_gw_password", None)):
        return await call(client, db_path, method, path, {**body, "confirm_password": session._gw_password}, headers)
    if r.status == 200 and path in ("/api/setup", "/api/login", "/api/password") and isinstance(data, dict):
        keep(client, data, body.get("new") if path == "/api/password" else body.get("password"))
    return r.status, data
