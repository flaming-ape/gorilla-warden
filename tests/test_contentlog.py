# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""The opt-in content log (plan D2): off unless configured; files private; old files deleted, and only its own."""
import json
import os
import stat
import tempfile
import unittest
from unittest import mock

from gw import config, contentlog

NOW = 1_800_000_000.0


class ContentLogTest(unittest.TestCase):
    def setUp(self):
        self.dir = os.path.join(tempfile.mkdtemp(), "content")

    def test_private_files(self):
        p = contentlog.write(self.dir, "../job x", b'{"messages": []}', now=NOW)
        self.assertEqual(os.path.dirname(p), self.dir)
        self.assertEqual(os.path.basename(p), "_job_x-1800000000.000.json")
        with open(p, "rb") as f:
            self.assertEqual(f.read(), b'{"messages": []}')
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(p).st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(os.stat(self.dir).st_mode), 0o700)

    def test_same_millisecond_never_overwrites(self):
        """Every request without X-GW-Job is job "-": two in the same millisecond wrote one file, the first lost."""
        a = contentlog.write(self.dir, "-", b'{"n": 1}', now=NOW)
        b = contentlog.write(self.dir, "-", b'{"n": 2}', now=NOW)
        self.assertNotEqual(a, b)
        for p, n in ((a, b'1'), (b, b'2')):
            with open(p, "rb") as f:
                self.assertIn(n, f.read())
            self.assertTrue(contentlog.NAME.match(os.path.basename(p)))   # still pruned as the log's own

    def test_mcp_credentials_in_the_body_are_hidden(self):
        # a remote MCP server's token travels in the request body (Anthropic mcp_servers, OpenAI's mcp tool): the
        # content log saved it as sent
        body = {"model": "m", "messages": [{"role": "user", "content": "hi"}],
                "mcp_servers": [{"type": "url", "url": "https://x", "name": "x", "authorization_token": "fake-tok-1"}],
                "tools": [{"type": "mcp", "server_url": "https://y", "authorization": "fake-tok-2",
                           "headers": {"Authorization": "Bearer fake-tok-3"}}, {"name": "ls", "input_schema": {}}]}
        p = contentlog.write(self.dir, "j", json.dumps(body).encode(), now=NOW)
        with open(p, "rb") as f:
            saved = f.read()
        self.assertNotIn(b"fake-tok", saved)
        self.assertEqual(json.loads(saved)["messages"], body["messages"])
        self.assertEqual(json.loads(saved)["tools"][1], {"name": "ls", "input_schema": {}})
        p = contentlog.write(self.dir, "k", b'{"messages": [], "tools": [{"name": "t"}]}', now=NOW)
        with open(p, "rb") as f:
            self.assertEqual(f.read(), b'{"messages": [], "tools": [{"name": "t"}]}')   # nothing to hide: as sent

    def test_mcp_server_address_cut_to_its_host(self):
        # hosted MCP servers often carry the key in the address itself: the path, the query or user:password@
        cases = [("https://mcp.example.com/api/mcp/s/fake-tok-1/mcp", "https://mcp.example.com/"),
                 ("https://h.example.com/sse?api_key=fake-tok-2", "https://h.example.com/"),
                 ("https://u:fake-tok-3@h.example.com", "https://h.example.com/"),
                 ("http://[::1]:8123/fake-tok-4", "http://[::1]:8123/"),
                 ("https://h.example.com:99999/fake-tok-5", None),       # unreadable port: all of it hidden
                 ("fake-tok-6", None)]
        for url, kept in cases:
            body = {"messages": [], "mcp_servers": [{"type": "url", "url": url, "name": "a"}],
                    "tools": [{"type": "mcp", "server_url": url}, {"type": "mcp", "server_url": ["fake-tok-7"]}]}
            p = contentlog.write(self.dir, "u", json.dumps(body).encode(), now=NOW)
            with open(p, "rb") as f:
                saved = f.read()
            self.assertNotIn(b"fake-tok", saved, url)
            got = json.loads(saved)
            for v in (got["mcp_servers"][0]["url"], got["tools"][0]["server_url"]):
                self.assertTrue(v.startswith(kept) if kept else v == contentlog.HIDDEN, (url, v))
        for url in ("https://mcp.example.com", "https://mcp.example.com/"):     # nothing after the host: as sent
            raw = json.dumps({"messages": [], "mcp_servers": [{"url": url}]}).encode()
            with open(contentlog.write(self.dir, "v", raw, now=NOW), "rb") as f:
                self.assertEqual(f.read(), raw)

    def test_mcp_credentials_hidden_with_a_repeated_name(self):
        # the parsed body keeps the last of a repeated name: a token in an earlier copy stayed in the raw bytes
        for raw in (b'{"messages": [], "mcp_servers": [{"name": "x", "authorization_token": "fake-tok-9"}], '
                    b'"mcp_servers": []}',
                    b'{"messages": [], "tools": [{"type": "mcp", "authorization": "fake-tok-9", "authorization": null}]}'):
            p = contentlog.write(self.dir, "d", raw, now=NOW)
            with open(p, "rb") as f:
                saved = f.read()
            self.assertNotIn(b"fake-tok", saved)
            self.assertEqual(json.loads(saved)["messages"], [])

    def test_too_deep_to_check_saves_a_note_never_fails(self):
        """A body the proxy could read but the check couldn't (nested near the JSON depth limit, with a repeated name
        or an MCP key, so it's encoded again) raised RecursionError: the request was a Warden 500."""
        raw = b'{"messages": [], "mcp_servers": [{"name": "x", "authorization_token": "fake-tok-9"}]}'
        real = json.dumps
        with mock.patch.object(contentlog.json, "dumps", side_effect=RecursionError):
            p = contentlog.write(self.dir, "d", raw, now=NOW)
        with open(p, "rb") as f:
            saved = f.read()
        self.assertEqual(saved, contentlog.TOO_DEEP)
        self.assertNotIn(b"fake-tok", saved)
        with mock.patch.object(contentlog.json, "loads", side_effect=RecursionError):
            p = contentlog.write(self.dir, "d", raw, now=NOW)
        with open(p, "rb") as f:
            self.assertEqual(f.read(), contentlog.TOO_DEEP)
        self.assertIs(json.dumps, real)

    def test_prune_deletes_only_old_own_files(self):
        old = contentlog.write(self.dir, "j", b"{}", now=NOW - 40 * 86400)
        new = contentlog.write(self.dir, "j", b"{}", now=NOW)
        other = os.path.join(self.dir, "notes.txt")             # not the log's: never deleted
        lookalike = os.path.join(self.dir, "report.json")
        for p in (other, lookalike):
            with open(p, "w") as f:
                f.write("mine")
        for p in (old, other, lookalike):
            os.utime(p, (NOW - 40 * 86400, NOW - 40 * 86400))
        os.utime(new, (NOW, NOW))
        self.assertEqual(contentlog.prune(self.dir, 30, now=NOW), 1)
        self.assertEqual(sorted(os.listdir(self.dir)), sorted(map(os.path.basename, (new, other, lookalike))))
        self.assertEqual(contentlog.prune(self.dir, 0, now=NOW + 1e9), 0)      # 0 = keep
        self.assertEqual(contentlog.prune(None, 30), 0)                          # off

    def test_config(self):
        def load(text):
            p = os.path.join(tempfile.mkdtemp(), "gw.toml")
            with open(p, "w") as f:
                f.write(text)
            return config.load(p)
        c = load("")
        self.assertEqual((c.debug_dump_dir, c.content_log_days), (None, 30.0))   # off by default
        c = load('[server]\ncontent_log_dir = "c"\ncontent_log_days = 7\n')
        self.assertEqual((os.path.basename(c.debug_dump_dir), c.content_log_days), ("c", 7.0))
        self.assertEqual(os.path.basename(load('[server]\ndebug_dump_dir = "d"\n').debug_dump_dir), "d")   # old name
        for bad in ('content_log_dir = "c"\ndebug_dump_dir = "d"', "content_log_days = -1", "content_log_days = nan"):
            with self.assertRaises(config.ConfigError):
                load(f"[server]\n{bad}\n")


    def test_a_relative_folder_is_inside_the_settings_files_folder(self):
        """Audit F-007: a relative folder was taken from wherever Warden started; a Windows service starts in
        C:\\Windows\\System32."""
        d = tempfile.mkdtemp()
        p = os.path.join(d, "gw.toml")
        absolute = os.path.join(d, "elsewhere").replace(os.sep, "/")
        for value, want in (("content", os.path.join(d, "content")), ("logs/content", os.path.join(d, "logs/content")),
                            (absolute, absolute), ("~/gwlogs", "~/gwlogs")):
            with open(p, "w") as f:
                f.write(f"[server]\ncontent_log_dir = {json.dumps(value)}\n")
            self.assertEqual(config.load(p).debug_dump_dir, want, value)

    @unittest.skipUnless(os.name == "nt", "Windows permissions")
    def test_windows_files_dont_take_the_folders_permissions(self):
        """Audit F-007: in a folder every user can read (C:\\gwlogs takes C:\\'s), the files could be read too."""
        import subprocess
        folder = tempfile.mkdtemp()
        # Everyone may read, passed on to new files: what a folder made under C:\\ gets for Users
        subprocess.run(["icacls", folder, "/grant", "*S-1-1-0:(OI)(CI)R"], check=True, capture_output=True)
        p = contentlog.write(folder, "j", b"{}", now=NOW)
        sddl = _sddl(p)
        self.assertTrue(sddl.startswith("D:P"), sddl)            # nothing inherited from the folder
        self.assertNotIn(";WD)", sddl)                           # Everyone
        self.assertNotIn(";BU)", sddl)                           # Users
        self.assertIn(";OW)", sddl)
        with open(p, "rb") as f:                                  # this account still reads it
            self.assertEqual(f.read(), b"{}")
        made = os.path.join(folder, "new")                        # a folder it makes is locked the same way
        contentlog.write(made, "j", b"{}", now=NOW)
        self.assertTrue(_sddl(made).startswith("D:P"), _sddl(made))
        self.assertNotIn(";WD)", _sddl(made))


def _sddl(path: str) -> str:
    """path's permissions (its DACL) as an SDDL string, Windows only."""
    import ctypes
    from ctypes import wintypes
    adv = ctypes.WinDLL("advapi32", use_last_error=True)
    adv.GetNamedSecurityInfoW.argtypes = [wintypes.LPCWSTR, ctypes.c_int, wintypes.DWORD, ctypes.c_void_p,
                                          ctypes.c_void_p, ctypes.c_void_p, ctypes.c_void_p,
                                          ctypes.POINTER(ctypes.c_void_p)]
    adv.GetNamedSecurityInfoW.restype = wintypes.DWORD
    sd = ctypes.c_void_p()
    err = adv.GetNamedSecurityInfoW(path, 1, 4, None, None, None, None, ctypes.byref(sd))   # FILE, DACL
    if err:
        raise ctypes.WinError(err)
    out = wintypes.LPWSTR()
    adv.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = [
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD, ctypes.POINTER(wintypes.LPWSTR), ctypes.c_void_p]
    if not adv.ConvertSecurityDescriptorToStringSecurityDescriptorW(sd, 1, 4, ctypes.byref(out), None):
        raise ctypes.WinError(ctypes.get_last_error())
    return out.value


if __name__ == "__main__":
    unittest.main()
