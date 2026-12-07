#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Unit and regression tests for tools/public_allowlist_safety_check.py."""
from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

import public_allowlist_safety_check as safety


def _minimal_pe_bytes() -> bytes:
    buf = bytearray(0x80)
    buf[0:2] = b"MZ"
    buf[0x3C:0x40] = (0x40).to_bytes(4, "little")
    buf[0x40:0x44] = b"PE\x00\x00"
    return bytes(buf)


def _init_git_repo(repo: Path) -> None:
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True)


class PublicAllowlistSafetyCheckTests(unittest.TestCase):
    def test_symlink_leak_cannot_bypass_content_and_path_scanning(self) -> None:
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as tmp:
            secret_src = Path(outer) / "secret.txt"
            priv_key = "-----BEGIN " + "PRIVATE KEY-----\n"
            home_path = "/" + "home/alice/secret.txt\n"
            secret_src.write_text(priv_key + home_path, encoding="utf-8")

            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "docs").mkdir()
            (repo / "docs" / "leak.txt").symlink_to(secret_src)

            findings, count = safety.scan_repository(repo, check_stale_allowlist=False)
            self.assertEqual(1, count)
            labels = {f.label for f in findings}
            self.assertIn("deny-private-key-block", labels)
            self.assertIn("deny-private-path", labels)

    def test_symlink_cannot_bypass_allow_exact_sha256(self) -> None:
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as tmp:
            tampered = Path(outer) / "tampered.bin"
            tampered.write_bytes(b"tampered save payload")

            repo = Path(tmp)
            _init_git_repo(repo)
            fixture = repo / "tests_shared" / "fixtures" / "gold_career_save.bin"
            fixture.parent.mkdir(parents=True)
            fixture.symlink_to(tampered)

            findings, _ = safety.scan_repository(repo, check_stale_allowlist=False)
            labels = {f.label for f in findings}
            self.assertIn("allow-sha256-mismatch", labels)
            self.assertIn("deny-symlink-exact-allow", labels)

    def test_dangling_and_directory_symlinks_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as outer, tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "docs").mkdir()
            (repo / "docs" / "dangling.txt").symlink_to(Path(outer) / "missing.txt")
            (repo / "docs" / "dirlink").symlink_to(Path(outer))

            findings, _ = safety.scan_repository(repo, check_stale_allowlist=False)
            by_path = {f.path: f.label for f in findings}
            self.assertEqual("read-error", by_path.get("docs/dangling.txt"))
            self.assertEqual("deny-symlink-to-directory", by_path.get("docs/dirlink"))

    def test_pe_executable_detected_in_binary_and_text_files(self) -> None:
        pe = _minimal_pe_bytes()
        bin_findings = safety.content_signature_findings("tools/fake.bin", pe)
        self.assertIn("deny-magic-executable", {f.label for f in bin_findings})

        txt_findings = safety.content_signature_findings("docs/fake.txt", b"header text\n" + pe)
        txt_labels = {f.label for f in txt_findings}
        self.assertIn("deny-magic-executable", txt_labels)
        self.assertIn("deny-nul-byte-in-text-file", txt_labels)

        # Plain text containing "MZ" without a PE header must not false-positive.
        clean = safety.content_signature_findings("docs/notes.txt", b"MZ is just two letters here\n")
        self.assertEqual([], clean)

    def test_extensionless_text_files_are_scanned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            (repo / "tools").mkdir()
            script = repo / "tools" / "myscript"
            priv_key = "-----BEGIN " + "PRIVATE KEY-----"
            home_path = "/" + "home/alice/secret"
            script.write_text(f"#!/usr/bin/env sh\n# {priv_key}\necho {home_path}\n", encoding="utf-8")

            self.assertTrue(safety._is_extensionless_text_file(repo, "tools/myscript"))
            findings, _ = safety.scan_repository(repo, check_stale_allowlist=False)
            labels = {f.label for f in findings}
            self.assertIn("deny-private-key-block", labels)
            self.assertIn("deny-private-path", labels)

            # Extensionless binary PE must also be caught via binary magic scan.
            ext_bin = repo / "tools" / "mybin"
            ext_bin.write_bytes(_minimal_pe_bytes())
            self.assertFalse(safety._is_extensionless_text_file(repo, "tools/mybin"))
            bin_findings = safety.content_signature_findings("tools/mybin", _minimal_pe_bytes())
            self.assertIn("deny-magic-executable", {f.label for f in bin_findings})

    def test_disguised_binary_in_text_full_file_checks(self) -> None:
        png_sig = b"\x89" + b"PNG\r\n\x1a\n"
        late_png = (b"a" * 5000) + png_sig + b"tail"
        png_labels = {f.label for f in safety.content_signature_findings("docs/late_png.txt", late_png)}
        self.assertIn("deny-embedded-png-header", png_labels)

        nul_labels = {f.label for f in safety.content_signature_findings("docs/nul.txt", b"ok\x00hidden")}
        self.assertIn("deny-nul-byte-in-text-file", nul_labels)

        raw_jpeg = b"prefix text\n" + (b"\xff\xd8" + b"\xff\xe0") + b"JFIF"
        jpg_labels = {f.label for f in safety.content_signature_findings("docs/jpg.txt", raw_jpeg)}
        self.assertIn("deny-embedded-jpeg-header", jpg_labels)

        # >5% control bytes in a chunk after byte 4096.
        ctrl_payload = (b"clean line\n" * 420) + (b"\x01\x02\x03" * 20) + (b"x" * 200)
        ctrl_labels = {f.label for f in safety.content_signature_findings("docs/ctrl.txt", ctrl_payload)}
        self.assertIn("deny-control-byte-heavy-text-file", ctrl_labels)

    def test_restored_secret_and_path_rules(self) -> None:
        aws_temp = "token = " + "ASIA" + "0123456789ABCDEF\n"
        self.assertIn(
            "deny-aws-access-key",
            {f.label for f in safety.content_signature_findings("docs/a.txt", aws_temp)},
        )

        stripe_sk = "stripe = " + "sk_" + "live_" + ("A1b2C3d4E5" * 3) + "\n"
        stripe_rk = "stripe = " + "rk_" + "live_" + ("Z9y8X7w6V5" * 3) + "\n"
        self.assertIn(
            "deny-stripe-key",
            {f.label for f in safety.content_signature_findings("docs/s1.txt", stripe_sk)},
        )
        self.assertIn(
            "deny-stripe-key",
            {f.label for f in safety.content_signature_findings("docs/s2.txt", stripe_rk)},
        )

        self.assertIn(
            "deny-codex-runtime-subtree",
            {f.label for f in safety.path_findings(".codex/state.json")},
        )
        self.assertIn(
            "deny-raw-cdb-text-transcript",
            {f.label for f in safety.path_findings("notes/session.cdb.txt")},
        )
        self.assertIn(
            "deny-raw-cdb-text-transcript",
            {f.label for f in safety.path_findings("notes/cdb_crash_log.txt")},
        )

        srv_lab = "mount " + "/" + "srv/" + "lab/retail/BEA.exe\n"
        self.assertIn(
            "deny-private-path",
            {f.label for f in safety.content_signature_findings("docs/lab.md", srv_lab)},
        )
        # /srv/label should not trigger the lab-mount private path rule.
        self.assertEqual(
            [],
            safety.content_signature_findings("docs/ok.md", "endpoint /srv/label/v1\n"),
        )


if __name__ == "__main__":
    unittest.main()
