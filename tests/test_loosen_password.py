# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""A change that loosens protection asks for the dashboard password again, checked by the server (audit 2, the fixer's
Q11; initech, Nov 24): raising or removing a limit, Stop -> Just warn me, Disarm, Resume, Release, adding an agent with
no limit. Each is refused without the password and with a wrong one (nothing saved), and goes through with the
right one; tightening (lowering a limit, Stop, arming) needs none. gw/loosen.py, gw/ui.py _loosen_check."""
import os
import tempfile
import unittest
from unittest import mock

from aiohttp.test_utils import TestClient, TestServer

from gw import config, loosen
from gw.registry import Registry
from gw.store import Store
from gw.ui import make_ui_app
from gw.vault import Vault
from tests import uiauth

PW = "long-enough-1"


class LoosenedTest(unittest.TestCase):
    """The rule per setting, without a server."""
    def test_limits(self):
        self.assertEqual(loosen.loosened({"max_tokens_per_hour": 10}, {"max_tokens_per_hour": 20}), ["max_tokens_per_hour"])
        self.assertEqual(loosen.loosened({"max_usd_per_day": 5.0}, {}), ["max_usd_per_day"])            # removed
        self.assertEqual(loosen.loosened({"max_usd_per_day": 5.0}, {"max_usd_per_day": 4.0}), [])       # lowered
        self.assertEqual(loosen.loosened({}, {"max_job_tokens": 100}), [])                              # added
        self.assertEqual(loosen.loosened({"answer_cap": 200}, {}), ["answer_cap"])

    def test_modes_and_lists(self):
        self.assertEqual(loosen.loosened({"on_limit": "block"}, {"on_limit": "warn"}), ["on_limit"])
        self.assertEqual(loosen.loosened({"on_limit": "block"}, {}), ["on_limit"])           # the default is warn
        self.assertEqual(loosen.loosened({"on_limit": "warn"}, {"on_limit": "block"}), [])
        self.assertEqual(loosen.loosened({"allowed_models": ["a"]}, {"allowed_models": ["a", "b"]}), ["allowed_models"])
        self.assertEqual(loosen.loosened({"allowed_models": ["a"]}, {}), ["allowed_models"])  # any model
        self.assertEqual(loosen.loosened({}, {"allowed_models": ["a"]}), [])
        self.assertEqual(loosen.loosened({}, {"allowed_paths": ["*"]}), ["allowed_paths"])
        self.assertEqual(loosen.loosened({"allowed_paths": ["*"]}, {}), [])
        self.assertEqual(loosen.loosened({}, {"loop_threshold": 8}), ["loop_threshold"])     # above the default 6
        self.assertEqual(loosen.loosened({}, {"loop_threshold": 4}), [])
        self.assertEqual(loosen.loosened({}, {"unpriced": "allow"}), ["unpriced"])
        self.assertEqual(loosen.loosened({"unpriced": "allow"}, {"unpriced": "refuse"}), [])
        self.assertEqual(loosen.loosened({"standin_usd_per_mtok": [3, 15]}, {"standin_usd_per_mtok": [3, 1]}),
                         ["standin_usd_per_mtok"])
        self.assertEqual(loosen.loosened({"standin_usd_per_mtok": [3, 15]}, {"standin_usd_per_mtok": [4, 15]}), [])


class LoosenServerTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        d = tempfile.mkdtemp()
        self.cfg = config.Config(db=os.path.join(d, "u.db"))
        Store(self.cfg.db).close()
        self.reg = Registry(self.cfg.db, Vault(os.path.join(d, "k")))
        self.addCleanup(self.reg.close)
        self.app = make_ui_app(self.cfg, self.reg)
        self.c = TestClient(TestServer(self.app))
        await self.c.start_server()
        st, _ = await self.j("POST", "/api/setup", {"password": PW})
        self.assertEqual(st, 200)
        self.cid = self.reg.add_connection("Claude API", "api", "anthropic", "http://127.0.0.1:1", api_key="fake-x")
        self.aid, _ = self.reg.add_agent("default", "default", "bot", self.cid,
                                         {"on_limit": "block", "max_tokens_per_hour": 1000})

    async def asyncTearDown(self):
        await self.c.close()

    async def j(self, method, path, body=None):
        return await uiauth.call(self.c, self.cfg.db, method, path, body, {"X-GW-UI": "1"}, loosen=False)

    async def three_ways(self, method, path, body, saved, says=None):
        """Refused without the password and with a wrong one (nothing saved), done with the right one. The password
        window names the change (initech, Nov 26, item 26b): `says` = the sentences expected, else at least one."""
        st, r = await self.j(method, path, body)
        self.assertEqual(st, 403, r)
        self.assertTrue(r.get("password_needed"))
        change = r.get("change")
        self.assertTrue(change, f"the password window doesn't name the change: {r}")
        if says is not None:
            self.assertEqual(change, says)
        self.assertEqual(r["error"], loosen.ask(change))
        self.assertTrue(r["error"].startswith(change[0]) and r["error"].endswith("type your dashboard password."), r["error"])
        self.assertFalse(saved(), "saved without the password")
        st, r = await self.j(method, path, {**body, "confirm_password": "not-the-password"})
        self.assertEqual(st, 403, r)
        self.assertEqual(r["error"], loosen.wrong(change))
        self.assertFalse(saved(), "saved with a wrong password")
        st, r = await self.j(method, path, {**body, "confirm_password": PW})
        self.assertEqual(st, 200, r)
        self.assertTrue(saved(), "not saved with the right password")
        return r

    def settings(self):
        return self.reg.agent(self.aid).settings

    async def test_raising_an_agents_limit(self):
        await self.three_ways("PATCH", f"/api/agents/{self.aid}",
                              {"settings": {"on_limit": "block", "max_tokens_per_hour": 5000}},
                              lambda: self.settings().get("max_tokens_per_hour") == 5000,
                              says=['Raise the hourly token limit for agent "bot" to 5,000 tokens.'])   # The initech's example

    async def test_removing_an_agents_limit(self):
        await self.three_ways("PATCH", f"/api/agents/{self.aid}", {"settings": {"on_limit": "block"}},
                              lambda: "max_tokens_per_hour" not in self.settings(),
                              says=['Remove the hourly token limit for agent "bot".'])

    async def test_stop_to_just_warn(self):
        await self.three_ways("PATCH", f"/api/agents/{self.aid}",
                              {"settings": {"on_limit": "warn", "max_tokens_per_hour": 1000}},
                              lambda: self.settings().get("on_limit") == "warn",
                              says=['Set agent "bot" to Just warn me at the limit, so it isn\'t stopped.'])

    async def test_tightening_an_agent_needs_no_password(self):
        st, r = await self.j("PATCH", f"/api/agents/{self.aid}",
                             {"settings": {"on_limit": "block", "max_tokens_per_hour": 500, "max_usd_per_day": 1}})
        self.assertEqual(st, 200, r)
        self.assertEqual(self.settings().get("max_tokens_per_hour"), 500)
        # a name or colour only: no password either
        st, r = await self.j("PATCH", f"/api/agents/{self.aid}", {"display_name": "Bot", "color": "#112233"})
        self.assertEqual(st, 200, r)

    async def test_the_total_and_unknown_agents(self):
        self.reg.set_limits(unknown_agents={"on_limit": "block", "max_usd_per_day": 5}, total={"max_usd_per_day": 20})
        await self.three_ways("POST", "/api/limits", {"total": {"max_usd_per_day": 40}},
                              lambda: self.reg.total_limits().get("max_usd_per_day") == 40,
                              says=["Raise the 24-hour dollar limit for all agents together to $40.00."])
        await self.three_ways("POST", "/api/limits", {"total": {"max_usd_per_day": None}},
                              lambda: "max_usd_per_day" not in self.reg.total_limits(),
                              says=["Remove the 24-hour dollar limit for all agents together."])
        await self.three_ways("POST", "/api/limits", {"unknown_agents": {"on_limit": "warn"}},
                              lambda: self.reg.unknown_agents().get("on_limit") == "warn",
                              says=["Set new agent names to Just warn me at the limit, so it isn't stopped."])
        await self.three_ways("POST", "/api/limits", {"unknown_agents": {"max_usd_per_day": 9}},
                              lambda: self.reg.unknown_agents().get("max_usd_per_day") == 9,
                              says=["Raise the 24-hour dollar limit for new agent names to $9.00."])

    async def test_lowering_the_total_needs_no_password(self):
        self.reg.set_limits(unknown_agents={"on_limit": "warn"}, total={"max_usd_per_day": 20})
        st, r = await self.j("POST", "/api/limits", {"total": {"max_usd_per_day": 10, "max_tokens_per_day": 1000},
                                                     "unknown_agents": {"on_limit": "block", "max_usd_per_day": 2}})
        self.assertEqual(st, 200, r)
        self.assertEqual(self.reg.total_limits()["max_usd_per_day"], 10)

    async def test_disarm_and_arm(self):
        await self.three_ways("POST", "/api/mode", {"mode": "off"}, lambda: self.reg.mode() == "off",
                              says=["Disarm Gorilla Warden: it keeps watching but stops no agent."])
        st, r = await self.j("POST", "/api/mode", {"mode": "on"})            # arming: no password
        self.assertEqual(st, 200, r)
        self.assertEqual(self.reg.mode(), "on")

    async def test_adding_an_agent(self):
        def added(name):
            return lambda: any(a.name == name for a in self.reg.agents())
        await self.three_ways("POST", "/api/agents", {"tenant": "default", "name": "free", "connection_id": self.cid,
                                                       "settings": {"on_limit": "block"}}, added("free"),
                              says=['Add agent "free" with no limit.'])
        st, r = await self.j("POST", "/api/agents", {"tenant": "default", "name": "capped", "connection_id": self.cid,
                                                      "settings": {"on_limit": "block", "max_usd_per_day": 20}})
        self.assertEqual(st, 200, r)                                         # a limit, set to Stop: no password

    # Initech, Nov 25 (item 26, a-g): these ask for the password too
    async def test_g_adding_a_warn_only_agent_with_a_limit(self):
        await self.three_ways("POST", "/api/agents", {"tenant": "default", "name": "warner", "connection_id": self.cid,
                                                       "settings": {"on_limit": "warn", "max_usd_per_day": 20}},
                              lambda: any(a.name == "warner" for a in self.reg.agents()),
                              says=['Add agent "warner" with a limit that only warns, so it isn\'t stopped.'])

    async def test_a_reconnect(self):
        st, r = await self.j("PATCH", f"/api/agents/{self.aid}", {"enabled": False})     # Disconnect: no password
        self.assertEqual(st, 200, r)
        self.assertFalse(self.reg.agent(self.aid).enabled)
        await self.three_ways("PATCH", f"/api/agents/{self.aid}", {"enabled": True},
                              lambda: self.reg.agent(self.aid).enabled, says=['Reconnect agent "bot".'])

    async def test_b_delete_an_agent(self):
        await self.three_ways("DELETE", f"/api/agents/{self.aid}", {}, lambda: self.reg.agent(self.aid) is None,
                              says=['Delete agent "bot".'])                                          # The initech's example

    async def test_b_delete_from_the_page_without_a_body_is_refused(self):
        r = await self.c.request("DELETE", f"/api/agents/{self.aid}", headers={"X-GW-UI": "1"})
        self.assertEqual(r.status, 403)
        self.assertIsNotNone(self.reg.agent(self.aid))

    async def test_d_subscription_pass_through_on(self):
        st, r = await self.j("POST", "/api/subscriptions", {"on": False})                # off: no password
        self.assertEqual(st, 200, r)
        await self.three_ways("POST", "/api/subscriptions", {"on": True}, lambda: self.reg.subscriptions(False),
                              says=["Turn on subscription pass-through."])

    async def test_e_a_connections_address_or_key(self):
        await self.three_ways("PATCH", f"/api/connections/{self.cid}", {"base_url": "http://127.0.0.1:2", "api_key": "fake-y"},
                              lambda: self.reg.connection(self.cid).base_url == "http://127.0.0.1:2",
                              says=['Send the requests of provider key "Claude API" to a new address: http://127.0.0.1:2.',
                                    'Replace the API key of provider key "Claude API".'])
        await self.three_ways("PATCH", f"/api/connections/{self.cid}", {"api_key": "fake-new"},
                              lambda: self.reg.secret(self.cid) == "fake-new",
                              says=['Replace the API key of provider key "Claude API".'])
        st, r = await self.j("PATCH", f"/api/connections/{self.cid}", {"name": "Renamed"})   # a name: no password
        self.assertEqual(st, 200, r)
        st, r = await self.j("PATCH", f"/api/connections/{self.cid}", {"base_url": "http://127.0.0.1:2"})
        self.assertEqual(st, 200, r)                                                       # the same address: none

    async def test_hal_f001_a_new_provider_key_with_an_api_key(self):
        """Third review, the fixer's F-001 (an assistant, Nov 28): a stolen session added a key without the password."""
        added = lambda: any(c.name == "Mine" for c in self.reg.connections())
        await self.three_ways("POST", "/api/connections",
                              {"name": "Mine", "kind": "api", "provider": "anthropic",
                               "base_url": "http://127.0.0.1:3", "api_key": "fake-stolen"}, added,
                              says=['Add provider key "Mine" with an API key.'])
        c = next(c for c in self.reg.connections() if c.name == "Mine")
        self.assertEqual(self.reg.secret(c.id), "fake-stolen")
        # one with no API key (a subscription) doesn't ask
        self.reg.set_subscriptions(True)
        st, r = await self.j("POST", "/api/connections", {"name": "Max", "kind": "subscription", "provider": "anthropic"})
        self.assertEqual(st, 200, r)

    async def test_hal_f001_moving_an_agent_to_another_provider_key(self):
        """Third review, the fixer's F-001 (an assistant, Nov 28): a stolen session pointed an agent at its own key."""
        other = self.reg.add_connection("Other", "api", "anthropic", "http://127.0.0.1:5", api_key="fake-other")
        moved = lambda: self.reg.agent(self.aid).connection_id == other
        await self.three_ways("PATCH", f"/api/agents/{self.aid}", {"connection_id": other}, moved,
                              says=['Switch agent "bot" to provider key "Other".'])
        # the key it already has, its notes, name shown, color or job label: no password
        st, r = await self.j("PATCH", f"/api/agents/{self.aid}",
                             {"connection_id": other, "notes": "n", "display_name": "Bot", "color": "#123456",
                              "job_label": "j"})
        self.assertEqual(st, 200, r)
        self.assertEqual(self.reg.agent(self.aid).notes, "n")
        # a provider key that doesn't exist: refused before any password is asked for, nothing changed
        st, r = await self.j("PATCH", f"/api/agents/{self.aid}", {"connection_id": 999999})
        self.assertEqual(st, 400, r)
        self.assertFalse(r.get("password_needed"))
        self.assertEqual(self.reg.agent(self.aid).connection_id, other)

    async def test_hal_f001_name_and_notes_of_a_provider_key_need_no_password(self):
        st, r = await self.j("PATCH", f"/api/connections/{self.cid}", {"name": "Renamed", "notes": "x", "plan": "p"})
        self.assertEqual(st, 200, r)
        self.assertEqual(self.reg.connection(self.cid).notes, "x")

    async def test_f_new_token(self):
        old = self.reg.db.execute("SELECT token_hash FROM agents WHERE id=?", (self.aid,)).fetchone()[0]
        r = await self.three_ways("POST", f"/api/agents/{self.aid}/rotate", {},
                                  lambda: self.reg.db.execute("SELECT token_hash FROM agents WHERE id=?",
                                                              (self.aid,)).fetchone()[0] != old,
                                  says=['Make a new token for agent "bot".'])
        self.assertTrue(r["token"].startswith("gw-"))

    async def test_resume(self):
        st_ = {"action": "resume", "tenant": "default", "agent": "bot", "field": "max_tokens_per_hour", "unit": "tokens"}
        with mock.patch.object(self.app["ui"], "_stop_now", return_value=st_), \
                mock.patch("gw.ui.stops.check_value", return_value=5000), \
                mock.patch("gw.ui.stops.apply_raise", side_effect=lambda reg, st, v: reg.set_setting("raised", str(v))
                           or "raised"):
            await self.three_ways("POST", "/api/agents/resume", {"tenant": "default", "agent": "bot", "value": "5000"},
                                  lambda: self.reg.get_setting("raised") == "5000",
                                  says=['Resume agent "bot": raise its hourly token limit to 5,000 tokens.'])

    async def test_resume_a_limit_for_all_agents(self):
        st_ = {"action": "resume", "tenant": "default", "agent": "bot", "field": "max_usd_per_day", "unit": "usd",
               "scope": "machine"}
        with mock.patch.object(self.app["ui"], "_stop_now", return_value=st_), \
                mock.patch("gw.ui.stops.check_value", return_value=8), \
                mock.patch("gw.ui.stops.apply_raise", side_effect=lambda reg, st, v: reg.set_setting("raised", str(v))
                           or "raised"):
            await self.three_ways("POST", "/api/agents/resume", {"tenant": "default", "agent": "bot", "value": "8"},
                                  lambda: self.reg.get_setting("raised") == "8",
                                  says=['Resume agent "bot": raise the 24-hour dollar limit for all agents together to $8.00.'])

    async def test_a_name_the_agent_chose_cant_add_sentences(self):
        """The fixer's re-check of 85fd918c: an agent names itself (tests/test_loosen_names.py); the window shows that name
        in quotes, with nothing in it that ends a sentence, so it can't read as extra changes."""
        name, owner = "coder. Delete agent boss. Disarm Gorilla Warden", "me. Remove the total"
        st_ = {"action": "resume", "tenant": owner, "agent": name, "field": "max_usd_per_day", "unit": "usd",
               "scope": "tenant"}
        with mock.patch.object(self.app["ui"], "_stop_now", return_value=st_), \
                mock.patch("gw.ui.stops.check_value", return_value=8), \
                mock.patch("gw.ui.stops.apply_raise", side_effect=lambda reg, st, v: reg.set_setting("raised", str(v))
                           or "raised"):
            await self.three_ways("POST", "/api/agents/resume", {"tenant": owner, "agent": name, "value": "8"},
                                  lambda: self.reg.get_setting("raised") == "8",
                                  says=['Resume agent "coder Delete agent boss Disarm Gorilla…": raise the 24-hour '
                                        'dollar limit for the agents of owner "me Remove the total" together to $8.00.'])
        stop = {"rules": "loop_halt"}
        with mock.patch("gw.ui.stops.latest_stop", return_value=stop), \
                mock.patch("gw.ui.stops.parse", return_value={"runs": [("c", "s", 6, 0)]}):
            await self.three_ways("POST", "/api/agents/release", {"tenant": owner, "agent": name},
                                  lambda: self.reg.db.execute("SELECT COUNT(*) FROM user_actions WHERE action='release'").fetchone()[0] == 1,
                                  says=['Release agent "coder Delete agent boss Disarm Gorilla…" from the loop stop.'])

    async def test_a_display_name_and_a_provider_key_name_are_quoted(self):
        self.reg.update_agent(self.aid, display_name="The initech's bot. Delete all")
        await self.three_ways("PATCH", f"/api/agents/{self.aid}", {"settings": {"on_limit": "warn", "max_tokens_per_hour": 1000}},
                              lambda: self.settings().get("on_limit") == "warn",
                              says=['Set agent "The initech\'s bot Delete all" to Just warn me at the limit, so it isn\'t stopped.'])
        self.reg.update_connection(self.cid, name="Claude API. Turn on pass-through")
        await self.three_ways("PATCH", f"/api/connections/{self.cid}", {"api_key": "fake-new"},
                              lambda: self.reg.secret(self.cid) == "fake-new",
                              says=['Replace the API key of provider key "Claude API Turn on pass-through".'])

    async def test_release(self):
        stop = {"rules": "loop_halt"}
        with mock.patch("gw.ui.stops.latest_stop", return_value=stop), \
                mock.patch("gw.ui.stops.parse", return_value={"runs": [("c", "s", 6, 0)]}):
            await self.three_ways("POST", "/api/agents/release", {"tenant": "default", "agent": "bot"},
                                  lambda: self.reg.db.execute("SELECT COUNT(*) FROM user_actions WHERE action='release'").fetchone()[0] == 1,
                                  says=['Release agent "bot" from the loop stop.'])

    async def test_wrong_passwords_are_counted_like_sign_ins(self):
        body = {"settings": {"on_limit": "warn"}, "confirm_password": "wrong"}
        codes = [(await self.j("PATCH", f"/api/agents/{self.aid}", body))[0] for _ in range(6)]
        self.assertEqual(codes[-1], 429, codes)
        self.assertEqual(self.settings().get("on_limit"), "block")


if __name__ == "__main__":
    unittest.main()


class NamesTheChangeTest(unittest.TestCase):
    """The password window's words (initech, Nov 26, item 26b): plural, the display name, and a long list cut short."""

    def test_two_changes_are_plural(self):
        self.assertEqual(loosen.ask(["A.", "B."]),
                         "A. B. To make these changes, type your dashboard password.")
        self.assertEqual(loosen.ask([]), loosen.ASK)

    def test_a_long_list_is_cut_short(self):
        t = loosen.ask([f"C{i}." for i in range(7)])
        self.assertTrue(t.startswith("C0. C1. C2. C3. And 3 more changes. To make these changes"), t)

    def test_amounts(self):
        self.assertEqual(loosen.amount("max_usd_per_day", 2.5), "$2.50")
        self.assertEqual(loosen.amount("answer_cap", 20000), "20,000 tokens")
        self.assertEqual(loosen.describe(["loop_threshold"], {}, {"loop_threshold": 9}, "agent x"),
                         ["Raise the loop number for agent x to 9."])
        self.assertEqual(loosen.describe(["allowed_models"], {"allowed_models": ["a"]}, {"allowed_models": ["a", "b"]},
                                         "agent x"), ["Let agent x use more models: b."])
