# Copyright 2026 Flaming Ape LLC
# SPDX-License-Identifier: Apache-2.0
"""Lay out a release's download files the way the one-line Linux install expects them (GitHub Release assets):

    python packaging/release_files.py OUT FILE...     -> OUT/FILE..., OUT/install-linux.sh, OUT/SHA256SUMS
    python packaging/release_files.py --test-key KEYFILE OUT FILE...   (tests only: also OUT/SHA256SUMS.sig)

SHA256SUMS has one `<sha256>  <name>` line per file (the sha256sum format), the installer script included.
packaging/install-linux.sh picks the `gorilla-warden-<ver>-linux-<arch>.tar.gz` line for its processor and
refuses a download whose hash differs. Publishing the folder is the initech's step; nothing here uploads anything.

The installer also wants SHA256SUMS.sig, the release key's signature over SHA256SUMS. A real release gets it from
The initech's offline signer (gw-release-sign.py), after this step and never on a build machine. For tests of a local copy,
--test-key signs with a throwaway key made on the spot and writes `test-1 <public key>` to KEYFILE: pass that as
GW_INSTALL_TEST_KEY (the installer takes it only for a release on this computer or with GW_INSTALL_ALLOW_HTTP=1).
"""
import base64
import hashlib
import os
import shutil
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SCRIPT = os.path.join(ROOT, "packaging", "install-linux.sh")


def sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def lay_out(out: str, files: list[str]) -> str:
    os.makedirs(out, exist_ok=True)
    names = []
    # a re-run over its own output: the list is rewritten, and the installer is always this tree's
    files = [f for f in files if os.path.basename(f) not in ("SHA256SUMS", "SHA256SUMS.sig", "install-linux.sh")]
    stale = os.path.join(out, "SHA256SUMS.sig")      # signed a list that is about to be rewritten
    if os.path.exists(stale):
        os.remove(stale)
    for f in files + [SCRIPT]:
        name = os.path.basename(f)
        if name in names:
            raise SystemExit(f"two files named {name}")
        if os.path.abspath(f) != os.path.abspath(os.path.join(out, name)):
            shutil.copy2(f, os.path.join(out, name))
        names.append(name)
    sums = os.path.join(out, "SHA256SUMS")
    with open(sums, "w", encoding="ascii", newline="\n") as s:
        for name in sorted(names):
            s.write(f"{sha256(os.path.join(out, name))}  {name}\n")
    return sums


def test_sign(sums: str) -> str:
    """Sign SHA256SUMS with a new throwaway key (SHA256SUMS.sig, as the release signer writes it); returns the
    GW_INSTALL_TEST_KEY value. The private half is never written anywhere."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
    key = Ed25519PrivateKey.generate()
    with open(sums, "rb") as f:
        sig = key.sign(f.read())
    with open(sums + ".sig", "w", encoding="ascii", newline="\n") as f:
        f.write(f"test-1 {base64.b64encode(sig).decode()}\n")
    pub = key.public_key().public_bytes(serialization.Encoding.DER, serialization.PublicFormat.SubjectPublicKeyInfo)
    return f"test-1 {base64.b64encode(pub).decode()}"


def main(argv: list[str]) -> int:
    keyfile = None
    if argv[:1] == ["--test-key"]:
        if len(argv) < 2:
            return main([])
        keyfile, argv = argv[1], argv[2:]
    if len(argv) < 2:
        print(__doc__.strip().splitlines()[2].strip())
        print(__doc__.strip().splitlines()[3].strip())
        return 2
    sums = lay_out(argv[0], argv[1:])
    print("wrote", sums)
    if keyfile:
        os.makedirs(os.path.dirname(os.path.abspath(keyfile)), exist_ok=True)
        with open(keyfile, "w", encoding="ascii") as f:
            f.write(test_sign(sums) + "\n")
        print("wrote", sums + ".sig", "(throwaway test key; GW_INSTALL_TEST_KEY in", keyfile + ")")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
