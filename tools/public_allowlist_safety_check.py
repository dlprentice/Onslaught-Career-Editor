#!/usr/bin/env python3
# SPDX-License-Identifier: GPL-3.0-only
"""Public repository safety check for onslaught-toolkit.

Rejects retail game payloads, local lab/generated directories, secret files,
embedded binary headers, debug/memory dumps, retail-derived catalogue markers,
quoted hex byte runs, non-SHA long hex dumps, and private machine paths.
Reviewed text exceptions are strictly scoped and fail closed if stale.
"""
from __future__ import annotations

import argparse
import hashlib
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

sys.dont_write_bytecode = True

ROOT = Path(__file__).resolve().parents[1]
SELF_REL = "tools/public_allowlist_safety_check.py"

DENY_ROOTS = (
    ".vs/",
    "GameProfiles/",
    "Ghidra/",
    "PatchBench/",
    "game/",
    "ghidra-local/",
    "local-game/",
    "local-ghidra/",
    "local-lab/",
    "local-data/",
    "local-media/",
    "local-rom-input/",
    "local-proofs/",
    "local-saves/",
    "mcps/",
    "media/",
    "save-attempts/",
)

DENY_CONTAINS = (
    "/bin/",
    "/obj/",
    "/TestResults/",
    "/__pycache__/",
    ".rep/",
    "/local-data/",
    "/secrets/",
    "/credentials/",
    "/.codex/auth/",
    "/.codex/cache/",
    "/.codex/logs/",
    "/.codex/sessions/",
    "/.codex/tmp/",
)

ALLOW_EXACT_SHA256 = {
    "tests_shared/fixtures/gold_career_save.bin": "0c17e47db9d666e9b26ef88d43d0a25e7cbfbf4f88c8005cc748965050e506fb",
}

DENY_OPERATIONAL_SUFFIXES = (
    ".7z", ".appx", ".appxbundle", ".aya", ".bak", ".bea", ".bes", ".bik",
    ".cab", ".crt", ".cue", ".db", ".dll", ".dmp", ".etl", ".exe", ".gbf",
    ".gdt", ".gpr", ".gz", ".gzf", ".img", ".iso", ".key", ".log", ".msi",
    ".msix", ".msixbundle", ".mso", ".pdb", ".pem", ".pfx", ".pyc", ".pyo",
    ".rar", ".raw", ".sav", ".sqlite", ".tar", ".trx", ".vid", ".zip",
)

MAX_UNREVIEWED_FILE_BYTES = 5 * 1024 * 1024
MAGIC_SCAN_BYTES = 4096

TEXT_SUFFIXES = {
    ".bat", ".c", ".cc", ".cfg", ".cjs", ".cmd", ".conf", ".cpp", ".cs",
    ".css", ".csv", ".cxx", ".go", ".h", ".hh", ".hpp", ".html", ".hxx",
    ".ini", ".java", ".js", ".json", ".jsonc", ".jsonl", ".jsx", ".md",
    ".mjs", ".ps1", ".py", ".rb", ".rs", ".rst", ".sh", ".sql", ".svg",
    ".toml", ".ts", ".tsv", ".tsx", ".txt", ".xaml", ".xml", ".yaml", ".yml",
}
TEXT_EXACT_NAMES = {
    ".editorconfig", ".env", ".gitattributes", ".gitignore", "copying",
    "dockerfile", "justfile", "license", "makefile", "notice", "readme",
}

MAGIC_DENY_SIGNATURES = (
    ("deny-magic-zip-archive", b"PK\x03\x04"),
    ("deny-magic-7z-archive", b"7z\xbc\xaf\x27\x1c"),
    ("deny-magic-rar-archive", b"Rar!\x1a\x07"),
    ("deny-magic-msi-ole-package", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
    ("deny-magic-cab-archive", b"MSCF"),
    ("deny-magic-pdb-symbols", b"Microsoft C/C++"),
    ("deny-magic-sqlite-db", b"SQLite format 3\x00"),
    ("deny-magic-executable", b"\x7fELF"),
)
TEXT_DISGUISED_BINARY_SIGNATURES = (
    ("deny-embedded-png-header", b"\x89PNG\r\n\x1a\n"),
    ("deny-magic-zip-archive", b"PK\x03\x04"),
    ("deny-magic-7z-archive", b"7z\xbc\xaf\x27\x1c"),
    ("deny-magic-rar-archive", b"Rar!\x1a\x07"),
    ("deny-magic-msi-ole-package", b"\xd0\xcf\x11\xe0\xa1\xb1\x1a\xe1"),
    ("deny-magic-sqlite-db", b"SQLite format 3\x00"),
    ("deny-magic-executable", b"\x7fELF"),
)

TEXT_DENY_PATTERNS = (
    ("deny-private-key-block", re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----")),
    ("deny-openai-key", re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b")),
    ("deny-anthropic-key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("deny-aws-access-key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("deny-github-token", re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{20,}\b")),
    ("deny-github-pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}\b")),
    ("deny-cloudflare-token", re.compile(r"\b(?:CF_API_TOKEN|CLOUDFLARE_API_TOKEN)\s*[:=]\s*[A-Za-z0-9_-]{20,}\b")),
    ("deny-huggingface-token", re.compile(r"\bhf_[A-Za-z0-9]{20,}\b")),
    ("deny-sentry-dsn", re.compile(r"https://[A-Fa-f0-9]{16,}@[A-Za-z0-9.-]+/\d+")),
    ("deny-npm-token", re.compile(r"\bnpm_[A-Za-z0-9]{20,}\b")),
    ("deny-supabase-jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{20,}\b")),
    ("deny-discord-token", re.compile(r"\b(?:mfa\.)?[A-Za-z0-9_-]{24}\.[A-Za-z0-9_-]{6}\.[A-Za-z0-9_-]{27,}\b")),
)

CDB_PROMPT_RE = re.compile(r"(?m)^\s*\d+:\d+>\s+")
REGISTER_DUMP_RE = re.compile(r"(?im)\b(?:eax|ebx|ecx|edx|esi|edi|eip|esp|rax|rbx|rcx|rdx|rsi|rdi|rip|rsp)=[0-9a-f`]{4,}\b")
STACK_TRACE_RE = re.compile(r"(?im)^\s*(?:ChildEBP|Child-SP|RetAddr)\s+")
DATA_IMAGE_RE = re.compile(r"data:image/(?:png|jpeg|jpg|gif|webp|bmp);base64,", re.IGNORECASE)
EMBEDDED_PNG_RE = re.compile(r"(?:\\x89PNG|iVBORw0KGgo)", re.IGNORECASE)
EMBEDDED_JPEG_RE = re.compile(r"(?:\\xff\\xd8\\xff|/9j/4AAQSkZJRgABAQ)", re.IGNORECASE)
GENERATED_CATALOGUE_RE = re.compile(r'"generatedRetailDerived"\s*:\s*true')
BASE64_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/=]{512,}(?![A-Za-z0-9+/=])")

RETAIL_BYTE_RUN_RE = re.compile(r"(?<![0-9A-Za-z_])(?:0x)?[0-9A-Fa-f]{2}(?:[ \t]+(?:0x)?[0-9A-Fa-f]{2}){3,}(?![0-9A-Za-z_])")
LONG_HEX_RE = re.compile(r"(?<![0-9A-Za-z_.])(0[xX])?([0-9A-Fa-f]{16,})(?![0-9A-Za-z_])")
LONG_HEX_ALLOWED_LENGTHS = (40, 64)
PRIVATE_PATH_RE = re.compile(
    r"(?<![A-Za-z0-9_-])local-lab/[^\s\"'`<>()\[\]|,;]*|/srv/archive[^\s\"'`<>()\[\]|,;]*"
    r"|~/Projects/[^\s\"'`<>()\[\]|,;]*|/home/[A-Za-z0-9_.][A-Za-z0-9_.-]*[^\s\"'`<>()\[\]|,;]*"
)

RETAIL_TEXT_ALLOW_ANY_FILE = {
    "0123456789abcdef": "lower-case hex alphabet constant",
    "0123456789ABCDEF": "upper-case hex alphabet constant",
    "0123456789abcdefABCDEF": "mixed-case hex alphabet constant",
}

RETAIL_TEXT_ALLOW: dict[str, dict[str, str]] = {
    ".gitignore": {
        "local-lab/": "ignore rule keeping ignored lab folder untracked",
    },
    "tools/aya_texture_fidelity_census_tests.py": {
        "/home/player/data.aya": "synthetic unit-test path; no real user",
    },
    "tools/cmsh_animation_usage_census_tests.py": {
        "local-lab/run/census.json": "ignored lab output-boundary test path",
        "local-lab/census.json": "ignored lab output-boundary test path",
        "local-lab/inputs/asset-mirror/INDEX.jsonl": "ignored lab output-boundary test path",
    },
    "tools/doc_header_check.py": {
        "local-lab/": "rule excluding ignored lab folder from doc header checks",
        "local-lab/NOTES.md": "self-test case for ignored lab folder exclusion",
    },
    "tools/md_link_check.py": {
        "local-lab/": "scope note explaining ignored lab folder exclusion",
    },
    "tools/msl_compile.py": {
        "656e645f736372697074": "ASCII hex constant for end_script record terminator",
    },
    "tools/msl_compile_tests.py": {
        "656e645f736372697074": "ASCII hex constant for end_script record terminator",
    },
    "tools/worldheaders_decode_tests.py": {
        "/home/player/secret.dat": "synthetic unit-test path; no real user",
    },
}

RETAIL_TEXT_ALLOW_PREFIX: dict[str, dict[str, str]] = {
    "AGENTS.md": {"local-lab/": "repository guide documents ignored lab folder"},
    "docs/DOCUMENTATION.md": {"local-lab/": "documentation guide notes ignored lab folder exclusion"},
    "docs/LOCAL_LAB_OVERLAY.md": {"local-lab/": "describes ignored local lab folder"},
    "docs/PROJECT-INDEX.md": {"local-lab/": "repository map notes ignored lab folder"},
}


@dataclass(frozen=True)
class Finding:
    path: str
    label: str
    detail: str


def normalize(path: str) -> str:
    return path.replace("\\", "/")


def is_text_path(rel: str) -> bool:
    name = Path(rel).name.casefold()
    return name in TEXT_EXACT_NAMES or Path(rel).suffix.casefold() in TEXT_SUFFIXES


def public_candidate_files(root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "ls-files", "--cached", "--others", "--exclude-standard", "-z"],
        cwd=root,
        check=True,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    return sorted(
        normalize(entry.decode("utf-8", errors="surrogateescape"))
        for entry in result.stdout.split(b"\0")
        if entry
    )


def path_findings(rel: str) -> list[Finding]:
    norm = normalize(rel)
    if norm in ALLOW_EXACT_SHA256:
        return []
    findings: list[Finding] = []
    lower = norm.casefold()
    for root_prefix in DENY_ROOTS:
        if lower.startswith(root_prefix.casefold()):
            findings.append(Finding(norm, "deny-root", f"path under forbidden root {root_prefix}"))
    padded = "/" + lower
    for segment in DENY_CONTAINS:
        if segment.casefold() in padded:
            findings.append(Finding(norm, "deny-segment", f"path contains forbidden segment {segment}"))
    for suffix in DENY_OPERATIONAL_SUFFIXES:
        if lower.endswith(suffix):
            findings.append(Finding(norm, "deny-suffix", f"forbidden file suffix {suffix}"))
    name = Path(norm).name.casefold()
    if name == ".env" or name.startswith(".env."):
        findings.append(Finding(norm, "deny-env-file", "environment secret file is forbidden"))
    return findings


def _retail_text_tokens(text: str) -> list[tuple[str, str]]:
    found: list[tuple[str, str]] = []
    for m in RETAIL_BYTE_RUN_RE.finditer(text):
        found.append(("deny-retail-byte-run", m.group(0)))
    for m in LONG_HEX_RE.finditer(text):
        prefix, digits = m.group(1), m.group(2)
        if not any(ch in "abcdefABCDEF" for ch in digits):
            continue
        if prefix is None and len(digits) in LONG_HEX_ALLOWED_LENGTHS:
            continue
        if prefix is not None and len(digits) <= 16:
            continue
        found.append(("deny-long-hex-dump", m.group(0)))
    for m in PRIVATE_PATH_RE.finditer(text):
        found.append(("deny-private-path", m.group(0)))
    return found


def content_signature_findings(
    rel: str,
    data: bytes | str,
    *,
    used_allow: set[tuple[str, str]] | None = None,
    used_prefix: set[tuple[str, str]] | None = None,
) -> list[Finding]:
    if isinstance(data, str):
        data = data.encode("utf-8")
    norm = normalize(rel)
    if norm in ALLOW_EXACT_SHA256:
        digest = hashlib.sha256(data).hexdigest()
        if digest != ALLOW_EXACT_SHA256[norm]:
            return [Finding(norm, "allow-sha256-mismatch", f"expected {ALLOW_EXACT_SHA256[norm]}, got {digest}")]
        return []

    findings: list[Finding] = []
    if len(data) > MAX_UNREVIEWED_FILE_BYTES:
        findings.append(Finding(norm, "deny-oversized", f"{len(data)} bytes exceeds {MAX_UNREVIEWED_FILE_BYTES}"))

    head = data[:MAGIC_SCAN_BYTES]
    if is_text_path(norm):
        for label, sig in TEXT_DISGUISED_BINARY_SIGNATURES:
            if sig in head:
                findings.append(Finding(norm, label, "disguised binary signature in text file"))
    else:
        for label, sig in MAGIC_DENY_SIGNATURES:
            if head.startswith(sig):
                findings.append(Finding(norm, label, "forbidden binary magic signature"))
        return findings

    if norm == SELF_REL:
        return findings

    text = data.decode("utf-8", errors="replace")
    for label, pattern in TEXT_DENY_PATTERNS:
        if pattern.search(text):
            findings.append(Finding(norm, label, "matched forbidden secret pattern"))

    for label, pattern in (
        ("deny-cdb-prompt", CDB_PROMPT_RE),
        ("deny-register-dump", REGISTER_DUMP_RE),
        ("deny-stack-trace", STACK_TRACE_RE),
        ("deny-data-uri-image", DATA_IMAGE_RE),
        ("deny-embedded-png", EMBEDDED_PNG_RE),
        ("deny-embedded-jpeg", EMBEDDED_JPEG_RE),
        ("deny-generated-retail-catalogue", GENERATED_CATALOGUE_RE),
        ("deny-long-base64", BASE64_TOKEN_RE),
    ):
        if pattern.search(text):
            findings.append(Finding(norm, label, "matched forbidden payload/dump signature"))

    file_allow = RETAIL_TEXT_ALLOW.get(norm, {})
    prefix_allow = RETAIL_TEXT_ALLOW_PREFIX.get(norm, {})
    for label, token in _retail_text_tokens(text):
        if token in RETAIL_TEXT_ALLOW_ANY_FILE:
            continue
        if token in file_allow:
            if used_allow is not None:
                used_allow.add((norm, token))
            continue
        matched_prefix = next((p for p in prefix_allow if token.startswith(p)), None)
        if matched_prefix is not None:
            if used_prefix is not None:
                used_prefix.add((norm, matched_prefix))
            continue
        findings.append(Finding(norm, label, f"forbidden token {token[:60]!r}"))
    return findings


def scan_repository(root: Path, *, check_stale_allowlist: bool = True) -> tuple[list[Finding], int]:
    candidates = public_candidate_files(root)
    findings: list[Finding] = []
    used_allow: set[tuple[str, str]] = set()
    used_prefix: set[tuple[str, str]] = set()
    for rel in candidates:
        findings.extend(path_findings(rel))
        full = root / rel
        if full.is_file() and not full.is_symlink():
            findings.extend(
                content_signature_findings(rel, full.read_bytes(), used_allow=used_allow, used_prefix=used_prefix)
            )
    if check_stale_allowlist:
        for rel, tokens in RETAIL_TEXT_ALLOW.items():
            for token in tokens:
                if (rel, token) not in used_allow:
                    findings.append(Finding(rel, "stale-allowlist", f"unused RETAIL_TEXT_ALLOW entry {token!r}"))
        for rel, prefixes in RETAIL_TEXT_ALLOW_PREFIX.items():
            for prefix in prefixes:
                if (rel, prefix) not in used_prefix:
                    findings.append(Finding(rel, "stale-allowlist", f"unused RETAIL_TEXT_ALLOW_PREFIX entry {prefix!r}"))
    return findings, len(candidates)


def run_self_test() -> int:
    assert any(f.label == "deny-root" for f in path_findings("local-data/content-catalog/assets.jsonl"))
    assert any(f.label == "deny-suffix" for f in path_findings("notes/dump.exe"))
    assert any(f.label == "deny-env-file" for f in path_findings(".env.local"))
    assert not path_findings("tests_shared/fixtures/gold_career_save.bin")
    assert any(
        f.label == "allow-sha256-mismatch"
        for f in content_signature_findings("tests_shared/fixtures/gold_career_save.bin", b"tampered")
    )
    assert any(f.label == "deny-magic-zip-archive" for f in content_signature_findings("x.bin", b"PK\x03\x04rest"))
    assert any(f.label == "deny-private-key-block" for f in content_signature_findings("x.txt", b"-----BEGIN PRIVATE KEY-----"))
    assert any(f.label == "deny-generated-retail-catalogue" for f in content_signature_findings("x.jsonl", b'{"generatedRetailDerived": true}\n'))
    assert any(f.label == "deny-retail-byte-run" for f in content_signature_findings("x.md", b"bytes: 48 8b c4 90"))
    assert any(f.label == "deny-long-hex-dump" for f in content_signature_findings("x.md", b"dump deadbeefcafebabe0011"))
    assert not content_signature_findings("x.md", b"sha256 " + b"a" * 64)
    assert any(f.label == "deny-private-path" for f in content_signature_findings("x.md", b"path /home/alice/file"))
    with tempfile.TemporaryDirectory() as tmp:
        repo = Path(tmp)
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        (repo / "README.md").write_text("# Clean\n", encoding="utf-8")
        stale_findings, _ = scan_repository(repo, check_stale_allowlist=True)
        assert any(f.label == "stale-allowlist" for f in stale_findings), "stale allowlist did not fail"
    print("Public payload safety self-test: PASS")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check public repository payload and text safety.")
    parser.add_argument("--self-test", action="store_true")
    parser.add_argument("--root", type=Path, default=ROOT)
    args = parser.parse_args(argv)
    if args.self_test:
        return run_self_test()
    findings, count = scan_repository(args.root)
    for item in findings:
        print(f"FAIL {item.path} [{item.label}]: {item.detail}")
    print(f"Public payload safety check: {'PASS' if not findings else 'FAIL'}")
    print(f"Public candidate files checked: {count}")
    return 0 if not findings else 1


if __name__ == "__main__":
    raise SystemExit(main())
