"""packaging/make_manifest.py: the release manifest it writes is accepted by the same checks every install runs."""
import hashlib
import os
import stat
import tempfile
import unittest
from unittest import mock

from gw import pricing, updatecheck
from gw.registry import Registry
from gw.vault import Vault
from tests.repo_packaging import load

mm = load("make_manifest")


class ManifestToolTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.keyfile = os.path.join(self.d, "release.key")
        self.pub = mm.genkey(self.keyfile)
        with open(self.keyfile) as f:
            self.key = mm._private(f.read())
        # a throwaway key in place of the built-in gw-1 (the release keys' private halves are only with the initech)
        keys = mock.patch.dict(updatecheck.RELEASE_KEYS, {"gw-1": self.pub}, clear=True)
        keys.start()
        self.addCleanup(keys.stop)

    def test_genkey_private_file_never_overwritten(self):
        self.assertEqual(len(bytes.fromhex(self.pub)), 32)
        if os.name != "nt":
            self.assertEqual(stat.S_IMODE(os.stat(self.keyfile).st_mode), 0o600)
        with self.assertRaises(SystemExit):
            mm.genkey(self.keyfile)
        self.assertEqual(mm.public_hex(self.key), self.pub)

    def test_built_file_is_accepted_and_offered(self):
        exe = os.path.join(self.d, "setup.exe")
        open(exe, "wb").write(b"installer bytes")
        dl = mm.download(f"windows={exe}@https://github.com/flaming-ape/gorilla-warden/releases/download/v9.0.0/setup.exe")
        raw = mm.build(self.key, "gw-1", "9.0.0", [dl], notes="Fixes things.", urgent=True)
        keys = {"gw-1": self.pub}
        p = updatecheck.verify(raw, keys)
        self.assertEqual(p["versions"][0]["downloads"][0]["sha256"], hashlib.sha256(b"installer bytes").hexdigest())
        reg = Registry(os.path.join(self.d, "r.db"), Vault(os.path.join(self.d, "k")))
        updatecheck.accept(reg, raw, keys=keys)
        self.assertEqual(updatecheck.offer(p, "0.5.0", "wid")["version"], "9.0.0")
        back = updatecheck.prices_from(p)
        verified = {m: q for m, q in pricing.PRICES.items() if mm.signable(q)}
        self.assertEqual(set(back), set(verified))
        for m, q in verified.items():
            self.assertEqual((back[m].input, back[m].output, back[m].cache_read, back[m].cache_write,
                              back[m].min_cache_tokens, back[m].fast_mult),
                             (q.input, q.output, q.cache_read, q.cache_write, q.min_cache_tokens, q.fast_mult), m)

    def test_long_prompt_card_signed(self):
        """The signed table didn't carry the long-prompt card: an install without the model built in priced long
        prompts at the base rate (Haiku 5.5: a fifth)."""
        rows = mm.prices()
        for m, q in pricing.PRICES.items():
            if mm.signable(q) and q.long_from:
                self.assertEqual((rows[m]["long_from"], rows[m]["long_mult"]), (q.long_from, q.long_mult), m)
        self.assertTrue(any(mm.signable(q) and q.long_from for q in pricing.PRICES.values()))
        p = updatecheck.verify(mm.build(self.key, "gw-1", "9.0.0", []), {"gw-1": self.pub})
        with mock.patch.dict(pricing.PRICES, {}, clear=True):     # an install that doesn't know the models
            back = updatecheck.prices_from(p)
        for m, q in pricing.PRICES.items():
            if mm.signable(q):
                self.assertEqual((back[m].long_from, back[m].long_mult), (q.long_from, q.long_mult), m)

    def test_fixed_tickets_listed(self):
        """Release notes name the support tickets each release fixes, so customer service can tell those
        customers which version has their fix (initech, Oct 8)."""
        raw = mm.build(self.key, "gw-1", "9.0.1", [], notes="Fixed: the top card's token count.",
                       fixed=["cs-1001", "cs-1004", "cs-1001"])
        v = updatecheck.verify(raw, {"gw-1": self.pub})["versions"][0]
        self.assertEqual(v["fixed"], ["cs-1001", "cs-1004"])
        self.assertTrue(v["notes"].endswith("Fixed: cs-1001, cs-1004"))
        with self.assertRaises(updatecheck.ManifestError):
            mm.build(self.key, "gw-1", "9.0.1", [], fixed=["customer jane@example.com"])

    def test_refusals(self):
        with self.assertRaises(SystemExit):
            mm.download(f"windows={self.keyfile}@http://example.invalid/x")
        with self.assertRaises(SystemExit):
            mm._private("abcd")
        other = os.path.join(self.d, "other.key")
        mm.genkey(other)
        out = os.path.join(self.d, "m.json")
        with mock.patch.dict(updatecheck.RELEASE_KEYS, {"gw-1": self.pub}):
            with self.assertRaises(SystemExit):     # not the key built into this version
                mm.main(["build", "--key-id", "gw-1", "--key-file", other, "--version", "9.0.0", "--out", out])
            self.assertEqual(mm.main(["build", "--key-id", "gw-1", "--key-file", self.keyfile, "--version", "9.0.0",
                                      "--out", out]), 0)
            with open(out, "rb") as f:
                updatecheck.verify(f.read())

    def test_bad_input_is_a_clean_refusal(self):
        with self.assertRaises(SystemExit) as cm:
            mm.main(["build", "--key-id", "gw-x", "--key-file", self.keyfile, "--version", "v0.6.0",
                     "--out", os.path.join(self.d, "m3.json")])
        self.assertIn("not written", str(cm.exception))
        self.assertFalse(os.path.exists(os.path.join(self.d, "m3.json")))

    def test_resign_keeps_the_release_and_installs_take_it(self):
        """Re-signing (before expiry, or 10% -> 100%): same versions, notes and downloads, later issue date, so an
        install holding the old copy accepts the new one; only the newest version's rollout changes."""
        keys = {"gw-1": self.pub}
        dl = {"os": "linux-x86_64", "url": "https://example.invalid/a.tar.gz", "sha256": "ab" * 32}
        old = mm.build(self.key, "gw-1", "9.0.0", [dl], notes="First.", rollout=10, now=1_800_000_000)
        p0 = updatecheck.verify(old, keys)
        p0["versions"].append({"version": "8.9.0", "rollout": 50, "notes": "Older.", "downloads": []})
        old = mm._sign(self.key, "gw-1", p0)
        reg = Registry(os.path.join(self.d, "r.db"), Vault(os.path.join(self.d, "k")))
        updatecheck.accept(reg, old, now=1_800_000_100, keys=keys)
        new = mm.resign(self.key, "gw-1", old, rollout=100, now=1_800_500_000)
        p = updatecheck.verify(new, keys)
        updatecheck.accept(reg, new, now=1_800_500_100, keys=keys)
        self.assertEqual(updatecheck.stored(reg, keys)["issued"], 1_800_500_000)
        self.assertEqual(p["expires"], 1_800_500_000 + 35 * 86400)
        by = {v["version"]: v for v in p["versions"]}
        self.assertEqual((by["9.0.0"]["rollout"], by["8.9.0"]["rollout"]), (100, 50))
        self.assertEqual((by["9.0.0"]["notes"], by["9.0.0"]["downloads"]), ("First.", [dl]))
        p0["prices"] = {"m-only-in-the-old-file": {"provider": "anthropic", "input": 1, "output": 2,
                                                    "cache_read": 0.1, "cache_write": 1.25}}
        self.assertEqual(updatecheck.verify(mm.resign(self.key, "gw-1", mm._sign(self.key, "gw-1", p0),
                                                      now=1_800_500_000), keys)["prices"], p0["prices"])
        self.assertEqual(mm.resign(self.key, "gw-1", old, now=1_800_500_000), mm.resign(
            self.key, "gw-1", old, now=1_800_500_000))                        # deterministic
        unchanged = updatecheck.verify(mm.resign(self.key, "gw-1", old, now=1_800_500_000), keys)
        self.assertEqual({v["version"]: v["rollout"] for v in unchanged["versions"]}, {"9.0.0": 10, "8.9.0": 50})
        other = os.path.join(self.d, "other.key")
        mm.genkey(other)
        with open(other) as f:
            okey = mm._private(f.read())
        with self.assertRaises(updatecheck.ManifestError):       # only re-signs what this key signed
            mm.resign(okey, "gw-1", old, now=1_800_500_000)
        with self.assertRaises(updatecheck.ManifestError):       # a clock behind the old file's date
            mm.resign(self.key, "gw-1", old, now=1_799_000_000)
        # an old file dated ahead (installs may hold it): re-signed now, and installs holding it take the new one
        ahead = mm._sign(self.key, "gw-1", {**p0, "issued": 1_800_503_600, "expires": 1_801_000_000})
        reg2 = Registry(os.path.join(self.d, "r2.db"), Vault(os.path.join(self.d, "k2")))
        updatecheck.accept(reg2, ahead, now=1_800_500_000, keys=keys)
        updatecheck.accept(reg2, mm.resign(self.key, "gw-1", ahead, now=1_800_500_100), now=1_800_500_100, keys=keys)
        self.assertEqual(updatecheck.stored(reg2, keys)["issued"], 1_800_500_100)
        with self.assertRaises(updatecheck.ManifestError):       # rollout out of range: the installs' own check
            mm.resign(self.key, "gw-1", old, rollout=150, now=1_800_500_000)

    def test_halt_stops_an_urgent_release_too(self):
        """Pulling a bad release (docs/rollback-plan.md): re-signed with rollout 0, it's offered to no install, also
        when it went out as urgent (urgent skips the rollout check in every install's offer()). Installs already
        out there decide with their own offer(), so the halt is made in the file: rollout 0 makes it normal."""
        keys = {"gw-1": self.pub}
        old = mm.build(self.key, "gw-1", "9.0.0", [], urgent=True, rollout=100, now=1_800_000_000)
        self.assertEqual(updatecheck.offer(updatecheck.verify(old, keys), "0.6.4", "wid")["version"], "9.0.0")
        halted = updatecheck.verify(mm.resign(self.key, "gw-1", old, rollout=0, now=1_800_500_000), keys)
        self.assertEqual((halted["versions"][0]["rollout"], halted["versions"][0]["urgency"]), (0, "normal"))
        for wid in ("wid", "a", "b", "c", "d", "e", "f", "g"):
            self.assertIsNone(updatecheck.offer(halted, "0.6.4", wid), wid)
        # a non-zero rollout keeps the urgency as it was (widening an urgent fix stays urgent)
        wide = updatecheck.verify(mm.resign(self.key, "gw-1", old, rollout=50, now=1_800_500_000), keys)
        self.assertEqual(wide["versions"][0]["urgency"], "urgent")

    def test_resign_command(self):
        src, out = os.path.join(self.d, "old.json"), os.path.join(self.d, "new.json")
        mm.main(["build", "--key-id", "gw-1", "--key-file", self.keyfile, "--version", "9.0.0", "--rollout", "10",
                 "--out", src])
        with mock.patch.object(mm.time, "time", return_value=mm.time.time() + 60):
            self.assertEqual(mm.main(["resign", "--key-id", "gw-1", "--key-file", self.keyfile, "--from", src,
                                      "--rollout", "100", "--out", out]), 0)
        with open(out, "rb") as f:
            self.assertEqual(updatecheck.verify(f.read(), {"gw-1": self.pub})["versions"][0]["rollout"], 100)
        with self.assertRaises(SystemExit) as cm:
            mm.main(["resign", "--key-id", "gw-1", "--key-file", self.keyfile, "--from", src, "--rollout", "-1",
                     "--out", os.path.join(self.d, "bad.json")])
        self.assertIn("not written", str(cm.exception))

    def test_assets_folder(self):
        """--assets: each release file becomes the download the updaters look for (download_name())."""
        up = os.path.join(self.d, "up")
        os.makedirs(up)
        for n in ("gorilla-warden-9.0.0-windows-x86_64-installer.exe", "gorilla-warden-9.0.0-windows-x86_64.zip",
                  "gorilla-warden-9.0.0-linux-x86_64.tar.gz", "gorilla-warden-9.0.0-linux-x86_64.zip",
                  "gorilla-warden-8.0.0-linux-x86_64.tar.gz", "SHA256SUMS", "install-linux.sh"):
            open(os.path.join(up, n), "wb").write(n.encode())
        base = "https://github.com/flaming-ape/gorilla-warden/releases/download/v9.0.0/"
        out = os.path.join(self.d, "m.json")
        mm.main(["build", "--key-id", "gw-1", "--key-file", self.keyfile, "--version", "9.0.0", "--assets", up,
                 "--base-url", base, "--out", out])
        with open(out, "rb") as f:
            dls = updatecheck.verify(f.read(), {"gw-1": self.pub})["versions"][0]["downloads"]
        self.assertEqual({d["os"]: d["url"].rsplit("/", 1)[1] for d in dls},
                         {"windows": "gorilla-warden-9.0.0-windows-x86_64-installer.exe",
                          "windows-x86_64": "gorilla-warden-9.0.0-windows-x86_64.zip",
                          "linux-x86_64": "gorilla-warden-9.0.0-linux-x86_64.tar.gz"})
        self.assertTrue(all(d["url"].startswith(base) and "//gorilla" not in d["url"] for d in dls))
        tgz = next(d for d in dls if d["os"] == "linux-x86_64")
        self.assertEqual(tgz["sha256"], hashlib.sha256(b"gorilla-warden-9.0.0-linux-x86_64.tar.gz").hexdigest())
        from gw import updater
        with mock.patch.object(updater, "arch", return_value="x86_64"), \
                mock.patch.object(updater.sys, "platform", "linux"):
            self.assertIn(updater.download_name(), {d["os"] for d in dls})
        for bad in (["--assets", up, "--base-url", "http://example.invalid/"], ["--assets", up],
                    ["--assets", os.path.join(self.d), "--base-url", base]):
            with self.assertRaises(SystemExit):
                mm.main(["build", "--key-id", "gw-1", "--key-file", self.keyfile, "--version", "9.0.0",
                         "--out", os.path.join(self.d, "bad.json")] + bad)

    def test_key_never_printed(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            mm.main(["build", "--key-id", "gw-x", "--key-file", self.keyfile, "--version", "9.0.0",
                     "--out", os.path.join(self.d, "m2.json")])
            mm.main(["genkey", "--out", os.path.join(self.d, "k3")])
        text = buf.getvalue()
        self.assertNotIn(open(self.keyfile).read().strip(), text)
        self.assertNotIn(open(os.path.join(self.d, "k3")).read().strip(), text)


def sig_line(key, kid: str, data: bytes) -> str:
    """What the initech's gw-release-sign.py writes to <file>.sig: one line, "<key id> <base64>" (Ed25519 is deterministic,
    so the stdlib signer there and cryptography here give the same bytes; the Linux rehearsal checks that)."""
    import base64
    return f"{kid} {base64.b64encode(key.sign(data)).decode()}\n"


class HandSignedManifestTest(unittest.TestCase):
    """Freeze checklist A9 (initech, Nov 16): the initech signs manifest.payload by hand; attach checks it as installs do."""
    NOW = 1_800_000_000

    def setUp(self):
        self.d = tempfile.mkdtemp()
        self.keyfile = os.path.join(self.d, "test.key")
        self.pub = mm.genkey(self.keyfile)
        with open(self.keyfile) as f:
            self.key = mm._private(f.read())
        keys = mock.patch.dict(updatecheck.RELEASE_KEYS, {"gw-1": self.pub}, clear=True)
        keys.start()
        self.addCleanup(keys.stop)
        self.dl = {"os": "linux-x86_64", "url": "https://example.invalid/a.tar.gz", "sha256": "ab" * 32}

    def body(self, **kw):
        return mm.payload_bytes(mm.build_payload("9.0.0", [self.dl], notes="N.", rollout=10, now=self.NOW, **kw))

    def test_payload_signed_by_hand_is_what_installs_accept(self):
        body = self.body()
        raw = mm.attach(body, sig_line(self.key, "gw-1", body), now=self.NOW + 60)
        self.assertEqual(raw, mm.build(self.key, "gw-1", "9.0.0", [self.dl], notes="N.", rollout=10, now=self.NOW))
        reg = Registry(os.path.join(self.d, "r.db"), Vault(os.path.join(self.d, "k")))
        p = updatecheck.accept(reg, raw, now=self.NOW + 60)        # the built-in keys, as an install
        self.assertEqual(p["versions"][0]["rollout"], 10)

    def test_attach_refuses(self):
        body = self.body()
        good = sig_line(self.key, "gw-1", body)
        other = os.path.join(self.d, "other.key")
        mm.genkey(other)
        with open(other) as f:
            okey = mm._private(f.read())
        cases = {"changed after signing": (body.replace(b"N.", b"M."), good),
                 "another key under gw-1": (body, sig_line(okey, "gw-1", body)),
                 "a key not built in": (body, sig_line(self.key, "gw-9", body)),
                 "not one line": (body, "gw-1\n"), "not base64": (body, "gw-1 !!!!\n"),
                 "short signature": (body, "gw-1 AAAA\n")}
        for why, (b, sig) in cases.items():
            with self.assertRaises(ValueError, msg=why):
                mm.attach(b, sig, now=self.NOW + 60)
        with self.assertRaises(updatecheck.ManifestError):          # expired
            mm.attach(body, good, now=self.NOW + 36 * 86400)
        with self.assertRaises(updatecheck.ManifestError):          # dated ahead of this clock
            mm.attach(body, good, now=self.NOW - 2 * 86400)
        crlf = good.replace("\n", "\r\n")                            # a .sig saved on Windows
        self.assertTrue(mm.attach(body, crlf, now=self.NOW + 60))

    def test_payload_contents_checked_before_signing(self):
        with self.assertRaises(updatecheck.ManifestError):
            mm.payload_bytes(mm.build_payload("v9", [], now=self.NOW))
        with self.assertRaises(updatecheck.ManifestError):
            mm.payload_bytes(mm.build_payload("9.0.0", [], rollout=150, now=self.NOW))

    def test_commands(self):
        """payload -> (the initech signs) -> attach; payload --from (re-date) -> attach; checksig for SHA256SUMS."""
        import contextlib
        import io
        up = os.path.join(self.d, "up")
        os.makedirs(up)
        open(os.path.join(up, "gorilla-warden-9.0.0-linux-x86_64.tar.gz"), "wb").write(b"tgz")
        pl, sig, man = (os.path.join(self.d, n) for n in ("manifest.payload", "manifest.payload.sig", "manifest.json"))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(mm.main(["payload", "--version", "9.0.0", "--assets", up, "--base-url",
                                      "https://example.invalid/v9.0.0", "--notes", "N.", "--rollout", "10",
                                      "--out", pl]), 0)
            with open(pl, "rb") as f:
                body = f.read()
            with open(sig, "w", newline="\n") as f:
                f.write(sig_line(self.key, "gw-1", body))
            self.assertEqual(mm.main(["attach", "--payload", pl, "--sig", sig, "--expect-version", "9.0.0",
                                      "--out", man]), 0)
        self.assertIn("signed by gw-1", buf.getvalue())
        with open(man, "rb") as f:
            p = updatecheck.verify(f.read())
        self.assertEqual(p["versions"][0]["downloads"][0]["sha256"], hashlib.sha256(b"tgz").hexdigest())
        with self.assertRaises(SystemExit):
            mm.main(["attach", "--payload", pl, "--sig", sig, "--expect-version", "9.0.1", "--out", man + "2"])
        self.assertFalse(os.path.exists(man + "2"))
        # widen 10% -> 100%: the published file re-dated, signed again, attached; installs take it
        pl2, sig2, man2 = pl + "2", sig + "2", man + "3"
        with mock.patch.object(mm.time, "time", return_value=mm.time.time() + 60), contextlib.redirect_stdout(buf):
            self.assertEqual(mm.main(["payload", "--from", man, "--rollout", "100", "--out", pl2]), 0)
            with open(pl2, "rb") as f:
                body2 = f.read()
            with open(sig2, "w") as f:
                f.write(sig_line(self.key, "gw-1", body2))
            self.assertEqual(mm.main(["attach", "--payload", pl2, "--sig", sig2, "--out", man2]), 0)
        with open(man2, "rb") as f:
            p2 = updatecheck.verify(f.read())
        self.assertEqual((p2["versions"][0]["rollout"], p2["versions"][0]["notes"]), (100, "N."))
        self.assertGreater(p2["issued"], p["issued"])
        with self.assertRaises(SystemExit):          # --from takes only --rollout / --expires-days
            mm.main(["payload", "--from", man, "--version", "9.0.1", "--out", pl2])
        # SHA256SUMS.sig, the same way
        sums = os.path.join(self.d, "SHA256SUMS")
        open(sums, "wb").write(b"ab  x\n")
        with open(sums + ".sig", "w") as f:
            f.write(sig_line(self.key, "gw-1", b"ab  x\n"))
        with contextlib.redirect_stdout(buf):
            self.assertEqual(mm.main(["checksig", sums, sums + ".sig"]), 0)
        open(sums, "wb").write(b"cd  x\n")
        with self.assertRaises(SystemExit):
            mm.main(["checksig", sums, sums + ".sig"])

    def test_no_signing_key_from_the_environment(self):
        """GW_RELEASE_KEY is gone (the initech signs by hand): build without --key-file refuses."""
        with mock.patch.dict(os.environ, {"GW_RELEASE_KEY": "00" * 32}), self.assertRaises(SystemExit) as cm:
            mm.main(["build", "--key-id", "gw-1", "--version", "9.0.0", "--out", os.path.join(self.d, "x.json")])
        self.assertIn("--key-file", str(cm.exception))


class BuiltInKeysTest(unittest.TestCase):
    """The keys the program trusts for the update file are the initech's (Nov 2), and the same ones the one-line installer
    trusts for SHA256SUMS: one pair of keys signs everything."""
    def test_release_keys(self):
        import base64
        from harness import release_check
        self.assertEqual(updatecheck.RELEASE_KEYS, {
            "gw-1": "c1cc25c6743ac8074655fe91b0865cf4d05fea638850dd836519269fc1af27fc",
            "gw-2": "22c321a684d7a82d5a1c96465f88ea7ec4672ae47205bf4932f0e7b779d28c00"})
        spki = {k: base64.b64decode(v)[-32:].hex() for k, v in release_check.installer_keys().items()}
        self.assertEqual(spki, updatecheck.RELEASE_KEYS)
        self.assertTrue(updatecheck.available())


if __name__ == "__main__":
    unittest.main()


class BranchCheckTest(unittest.TestCase):
    """publish -> branch (1.1 #11): what may go on the update-file branch that 1.1+ installs read first."""
    NOW = 1_800_000_000

    def setUp(self):
        self.d = tempfile.mkdtemp()
        keyfile = os.path.join(self.d, "test.key")
        self.pub = mm.genkey(keyfile)
        with open(keyfile) as f:
            self.key = mm._private(f.read())
        keys = mock.patch.dict(updatecheck.RELEASE_KEYS, {"gw-1": self.pub}, clear=True)
        keys.start()
        self.addCleanup(keys.stop)
        self.dl = {"os": "linux-x86_64", "url": "https://example.invalid/a.tar.gz", "sha256": "ab" * 32}

    def made(self, version="9.0.0", at=NOW, rollout=10):
        return mm.build(self.key, "gw-1", version, [self.dl], notes="N.", rollout=rollout, now=at)

    @staticmethod
    def changed(raw):
        import base64
        import json
        env = json.loads(raw)
        body = base64.b64decode(env["payload"]).replace(b'"rollout":10', b'"rollout":100')
        assert b"\"rollout\":100" in body
        env["payload"] = base64.b64encode(body).decode("ascii")
        return json.dumps(env).encode()

    def test_accepts(self):
        cur = self.made(at=self.NOW)
        p = mm.branch_check(self.made(at=self.NOW + 60), cur, {"v9.0.0"}, now=self.NOW + 120)
        self.assertEqual(p["versions"][0]["version"], "9.0.0")
        mm.branch_check(cur, None, {"v9.0.0"}, now=self.NOW + 60)            # an empty branch
        mm.branch_check(cur, cur, {"v9.0.0"}, now=self.NOW + 60)             # the same file again (a re-run)
        mm.branch_check(cur, b"not json", {"v9.0.0"}, now=self.NOW + 60)     # a broken branch file is replaced
        # a halt: the resigned file (rollout 0) of a published release
        halt = mm.resign(self.key, "gw-1", cur, rollout=0, now=self.NOW + 600)
        p = mm.branch_check(halt, cur, {"v9.0.0"}, now=self.NOW + 660)
        self.assertEqual(p["versions"][0]["rollout"], 0)

    def test_refusals(self):
        cur = self.made(at=self.NOW + 600)
        other = os.path.join(self.d, "other.key")
        mm.genkey(other)
        with open(other) as f:
            okey = mm._private(f.read())
        good = self.made(at=self.NOW + 900)
        cases = {
            "older than the branch's file": (self.made(at=self.NOW), cur, {"v9.0.0"}, "older than"),
            "a draft": (good, cur, {"v8.0.0"}, "isn't a published release"),
            "no releases published": (good, None, set(), "isn't a published release"),
            "tag without v": (good, cur, {"9.0.0"}, "isn't a published release"),
            "another key": (mm.build(okey, "gw-1", "9.0.0", [self.dl], now=self.NOW + 900), cur, {"v9.0.0"},
                            "signature"),
            "changed after signing": (self.changed(good), cur, {"v9.0.0"}, "signature"),
            "expired": (self.made(at=self.NOW - 40 * 86400), None, {"v9.0.0"}, "expired"),
            "dated ahead": (self.made(at=self.NOW + 3 * 86400), None, {"v9.0.0"}, "future"),
        }
        for why, (new, current, published, words) in cases.items():
            with self.assertRaises(updatecheck.ManifestError, msg=why) as cm:
                mm.branch_check(new, current, published, now=self.NOW + 960)
            self.assertIn(words, str(cm.exception), why)

    def test_command(self):
        import contextlib
        import io
        new, cur, tags = (os.path.join(self.d, n) for n in ("new.json", "branch.json", "tags.txt"))
        open(new, "wb").write(self.made(at=mm.time.time() - 60))
        open(tags, "w").write("v8.0.0\nv9.0.0\n")
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            self.assertEqual(mm.main(["branch-check", "--new", new, "--current", cur, "--published-tags", tags]), 0)
        self.assertIn("first file on the branch", buf.getvalue())           # --current not there yet: new branch
        open(cur, "wb").write(self.made(at=mm.time.time() - 30))
        with self.assertRaises(SystemExit) as cm:
            mm.main(["branch-check", "--new", new, "--current", cur, "--published-tags", tags])
        self.assertIn("not for the branch: this file is older", str(cm.exception))
        open(tags, "w").write("v8.0.0\n")
        with self.assertRaises(SystemExit) as cm:
            mm.main(["branch-check", "--new", new, "--published-tags", tags])
        self.assertIn("press Publish", str(cm.exception))
