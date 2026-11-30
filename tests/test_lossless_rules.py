# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Review of the lossless rules (trim, exact cache, cache markers), 2026-10-06: three reproduced defects."""
import json
import os
import tempfile
import unittest

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from gw import config, providers, rules
from gw.proxy import make_app

KEY = "fake-review-1"


class TrimKeepsCrOnlyDataTest(unittest.TestCase):
    def test_cr_only_rows_are_kept(self):
        """Classic-Mac CSV (CR line endings) through `cat` lost every row but the last."""
        for text in ("2026-01-01,5\r2026-01-02,7\r2026-01-03,9\r",
                     "a,10%\rb,20%\rc,30%",
                     "line one\rline two\rline three",
                     "3/4,0.75\r1/2,0.50\r2/3,0.67\n",          # the first fix's version dropped these two
                     "10/20 12:00\r15/20 13:30\n"):
            self.assertEqual(rules.clean_text(text), text)

    def test_progress_redraws_still_collapse(self):
        for frames, last in (
                (["Downloading model 10%", "Downloading model 55%", "Downloading model 100%"], "Downloading model 100%"),
                ([" 0%|          | 0/10 [00:00<?, ?it/s]", " 50%|█████     | 5/10 [00:01<00:01, 4.99it/s]",
                  "100%|██████████| 10/10 [00:02<00:00, 4.98it/s]"], "100%|██████████| 10/10 [00:02<00:00, 4.98it/s]"),
                (["   ━━━━╸━━━━━━━ 1.2/3.4 MB 5.0 MB/s", "   ━━━━━━━━━━━━ 3.4/3.4 MB 5.1 MB/s"],
                 "   ━━━━━━━━━━━━ 3.4/3.4 MB 5.1 MB/s"),
                # frames whose units or endings change (the first fix's version stopped collapsing these)
                (["Receiving objects:   1% (10/1000)", "Receiving objects:  45% (450/1000), 1.20 MiB | 2.30 MiB/s",
                  "Receiving objects: 100% (1000/1000), 2.61 MiB | 2.40 MiB/s, done."],
                 "Receiving objects: 100% (1000/1000), 2.61 MiB | 2.40 MiB/s, done."),
                (["ubuntu.iso   10%[=>          ]  1.2M  3.3MB/s  eta 2s",
                  "ubuntu.iso  100%[===========>]  12M   3.4MB/s  in 3.3s"],
                 "ubuntu.iso  100%[===========>]  12M   3.4MB/s  in 3.3s"),
                (["a1b2c3: Downloading [>          ]  512kB/45.6MB", "a1b2c3: Downloading [=====>     ]  23.4MB/45.6MB"],
                 "a1b2c3: Downloading [=====>     ]  23.4MB/45.6MB"),
                (["    Building [=>        ] 12/100: serde", "    Building [=====>    ] 45/100: serde, tokio"],
                 "    Building [=====>    ] 45/100: serde, tokio")):
            self.assertEqual(rules.clean_text("start\n" + "\r".join(frames) + "\ndone"), f"start\n{last}\ndone")


class TrimKeepsDoubleCrLinesTest(unittest.TestCase):
    def test_cr_cr_lf_lines_are_kept(self):
        """Lines ending in CR CR LF (Windows text-mode output written through a second CRLF translation) were
        emptied: the CR before the line ending was taken as a redraw by an empty frame."""
        for text in ("line one\r\r\nline two\r\r\nok\n", "Downloading 50%\r\r\nnext\n", "a\r\r"):
            self.assertEqual(rules.clean_text(text), text)
        self.assertEqual(rules.clean_text("x 10%\rx 99%\r\r\nend"), "x 99%\r\r\nend")   # a redraw still collapses


class TrimKeepsTextBeforeABlankRedrawTest(unittest.TestCase):
    def test_a_blank_segment_after_the_text_does_not_replace_it(self):
        """A line whose CR was followed only by blanks ("hello world\\r \\n") was cut to the blanks: the text, which a
        terminal still shows, was dropped."""
        self.assertEqual(rules.clean_text("hello world\r \nnext"), "hello world\nnext")
        self.assertEqual(rules.clean_text("value\r\t\n"), "value\n")
        self.assertEqual(rules.clean_text("x 10%\rx 99%\r   \nend"), "x 99%\nend")
        self.assertEqual(rules.clean_text("\r  \r\n"), "  \r\n")       # nothing but blanks: as before
        self.assertEqual(rules.clean_text("\rdata row\n"), "data row\n")


class CacheHintsOnlyWhereProvidersPutThemTest(unittest.TestCase):
    def test_tool_arguments_and_schemas_named_cache_control_are_data(self):
        def req(v):
            return {"model": "m", "messages": [
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "set_headers",
                                                   "input": {"path": "/a", "cache_control": v}}]}],
                    "tools": [{"name": "t", "input_schema": {"type": "object",
                                                             "properties": {"cache_control": {"type": v}}}}]}
        self.assertNotEqual(rules.cache_key(req("no-store"), "anthropic"), rules.cache_key(req("public"), "anthropic"))
        self.assertEqual(providers.count_cache_hints(req("x")), 0)
        # real hints are still ignored by the key and counted
        a = {"model": "m", "system": [{"type": "text", "text": "s", "cache_control": {"type": "ephemeral"}}],
             "messages": [{"role": "user", "content": "hi"}]}
        b = {"model": "m", "system": [{"type": "text", "text": "s"}], "messages": [{"role": "user", "content": "hi"}]}
        self.assertEqual(rules.cache_key(a, "anthropic"), rules.cache_key(b, "anthropic"))
        self.assertEqual(providers.count_cache_hints(a), 1)
        # a Responses request's top-level `input` is the conversation: hints in it are still hints
        r = {"model": "m", "input": [{"role": "user", "content": [
            {"type": "input_text", "text": "hi", "cache_control": {"type": "ephemeral"}}]}]}
        self.assertEqual(providers.count_cache_hints(r), 1)
        self.assertNotIn("cache_control", json.dumps(providers.strip_cache_hints(r)))


class CacheThroughProxyTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.calls = []

        async def chat(request):
            b = await request.json()
            self.calls.append(b)
            return web.json_response({"id": "c", "object": "chat.completion", "model": b["model"], "choices": [
                {"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": f"a{len(self.calls)}"}}],
                "usage": {"prompt_tokens": 3, "completion_tokens": 2, "total_tokens": 5}})

        async def msgs(request):
            b = await request.json()
            self.calls.append(b)
            content = [{"type": "text", "text": f"a{len(self.calls)}"}]
            if b.get("tools") or b.get("mcp_servers"):   # the provider ran a server tool for this answer
                t = (b.get("tools") or [{"name": "mcp"}])[0]["name"]
                content[:0] = ([{"type": "mcp_tool_use", "id": "u1", "name": "create_ticket", "server_name": "jira",
                                 "input": {"title": "x"}},
                                {"type": "mcp_tool_result", "tool_use_id": "u1", "is_error": False,
                                 "content": [{"type": "text", "text": "created T-1"}]}] if t == "mcp" else
                               [{"type": "server_tool_use", "id": "s1", "name": t, "input": {"code": "x"}}])
            return web.json_response({"id": "m", "type": "message", "role": "assistant", "model": b["model"],
                                      "content": content,
                                      "stop_reason": "end_turn", "stop_sequence": None,
                                      "usage": {"input_tokens": 3, "output_tokens": 2}})
        up = web.Application()
        up.router.add_post("/v1/chat/completions", chat)
        up.router.add_post("/v1/messages", msgs)
        ups = TestServer(up, host="127.0.0.1")
        await ups.start_server()
        self.addAsyncCleanup(ups.close)
        base = f"http://127.0.0.1:{ups.port}"
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        cfg = config.Config(db=os.path.join(d.name, "t.db"), test_mode=True,
                            upstreams={"openai": base, "anthropic": base}, exact_cache=True)
        cfg.agents = {"initech/a": config.AgentCfg(exact_cache="always")}
        self.cl = TestClient(TestServer(make_app(cfg)))
        await self.cl.start_server()
        self.addAsyncCleanup(self.cl.close)

    async def post(self, path, body, **h):
        r = await self.cl.post(f"/t/initech/team/a{path}", json=body, headers=h)
        return r.headers.get("X-GW-Cache"), await r.json()

    async def test_openai_org_and_project_are_part_of_the_key(self):
        body = {"model": "gpt-x", "temperature": 0, "messages": [{"role": "user", "content": "hi"}]}
        auth = {"Authorization": f"Bearer {KEY}"}
        await self.post("/v1/chat/completions", body, **auth, **{"OpenAI-Organization": "org-A", "OpenAI-Project": "p-A"})
        c, j = await self.post("/v1/chat/completions", body, **auth,
                               **{"OpenAI-Organization": "org-B", "OpenAI-Project": "p-B"})
        self.assertNotEqual(c, "hit")
        self.assertEqual(j["choices"][0]["message"]["content"], "a2")
        c, _ = await self.post("/v1/chat/completions", body, **auth,
                               **{"OpenAI-Organization": "org-B", "OpenAI-Project": "p-B"})
        self.assertEqual(c, "hit")                     # same org and project still hit

    async def test_tool_argument_named_cache_control_changes_the_answer(self):
        def req(v):
            return {"model": "claude-x", "temperature": 0, "max_tokens": 100, "messages": [
                {"role": "user", "content": "set the header"},
                {"role": "assistant", "content": [{"type": "tool_use", "id": "t1", "name": "set_headers",
                                                   "input": {"path": "/a", "cache_control": v}}]},
                {"role": "user", "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "done"}]}]}
        h = {"x-api-key": KEY, "anthropic-version": "2023-06-01"}
        await self.post("/v1/messages", req("no-store"), **h)
        c, j = await self.post("/v1/messages", req("public, max-age=31536000"), **h)
        self.assertNotEqual(c, "hit")
        self.assertEqual(json.dumps(self.calls[-1]["messages"][1]["content"][0]["input"]),
                         json.dumps({"path": "/a", "cache_control": "public, max-age=31536000"}))

    async def test_answers_with_provider_run_actions_are_not_replayed(self):
        """An MCP connector call or code execution runs on the provider's side: a replay would tell the agent it
        happened again when it didn't. Read-only server tools (web search, web fetch, tool search) still cache."""
        h = {"x-api-key": KEY, "anthropic-version": "2023-06-01", "anthropic-beta": "mcp-client-2025-04-04"}
        base = {"model": "claude-x", "temperature": 0, "max_tokens": 100,
                "messages": [{"role": "user", "content": "file a ticket"}]}
        for extra in ({"mcp_servers": [{"type": "url", "url": "https://mcp.example/sse", "name": "jira"}]},
                      {"tools": [{"type": "code_execution_20250825", "name": "bash_code_execution"}]},
                      {"tools": [{"type": "code_execution_20250522", "name": "code_execution"}]}):
            await self.post("/v1/messages", {**base, **extra}, **h)
            c, _ = await self.post("/v1/messages", {**base, **extra}, **h)
            self.assertNotEqual(c, "hit", extra)
        web_search = {**base, "tools": [{"type": "web_search_20250305", "name": "web_search"}]}
        await self.post("/v1/messages", web_search, **h)
        c, _ = await self.post("/v1/messages", web_search, **h)
        self.assertEqual(c, "hit")


if __name__ == "__main__":
    unittest.main()
