#!/usr/bin/env python3
"""Upload sandbox tools executables to S3 for a given version.

Normally runs in the ``sandbox-tools-publish.yml`` CI job (which holds the S3
credentials); locally with ``--dry-run`` (no credentials, no upload), or for
real only as the emergency admin path in
``src/inspect_sandbox_tools/design/RELEASING.md``. It
is the single writer of the vendored ``SHA256SUMS`` file: computes digests of
the four local artifacts, refuses to overwrite a published version with
different bytes, skips objects already published with matching bytes, rewrites
``SHA256SUMS``, uploads the rest with ``aws s3api put-object
--if-none-match '*'`` (so a put never overwrites), and round-trip verifies each
uploaded object. With ``--check-no-overwrite`` (the CI job), it first proves
the credentials cannot overwrite an object. The rewritten sums file must be
committed to the release PR alongside the version bump. See
``src/inspect_sandbox_tools/design/BINARY_INTEGRITY.md``.
"""

import argparse
import hashlib
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path
from typing import TYPE_CHECKING

# Mypy follows the package import; runtime supports both module import and plain-file
# execution.
if TYPE_CHECKING:
    from inspect_ai.tool._sandbox_tools_utils._build_config import (
        SandboxToolsArch,
        SandboxToolsBuildConfig,
        config_to_filename,
    )
    from inspect_ai.tool._sandbox_tools_utils._digests import (
        SHA256SUMS_PATH,
        write_sha256sums,
    )
else:
    try:
        from ._build_config import (
            SandboxToolsArch,
            SandboxToolsBuildConfig,
            config_to_filename,
        )
        from ._digests import SHA256SUMS_PATH, write_sha256sums
    except ImportError:
        from _build_config import (
            SandboxToolsArch,
            SandboxToolsBuildConfig,
            config_to_filename,
        )
        from _digests import SHA256SUMS_PATH, write_sha256sums

BINARIES_DIR = Path(__file__).parent.parent.parent / "binaries"
VERSION_FILE = Path(__file__).parent / "sandbox_tools_version.txt"
S3_BUCKET_NAME = "inspect-sandbox-tools"  # Region: us-east-2
BUCKET_BASE_URL = "https://inspect-sandbox-tools.s3.us-east-2.amazonaws.com"
ARCHS: tuple[SandboxToolsArch, ...] = ("amd64", "arm64")
# Private, empty, and not a release file; see _check_no_overwrite.
NO_OVERWRITE_PROBE_KEY = "inspect-sandbox-tools-no-overwrite-probe"

_CHUNK_SIZE = 1 << 20


def _sha256_of_file(path: Path) -> str:
    hasher = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK_SIZE), b""):
            hasher.update(chunk)
    return hasher.hexdigest()


def _sha256_of_s3_object(filename: str) -> str | None:
    """Return the digest of a published object, or None if it isn't published.

    Objects are public-read, so this needs no credentials.
    """
    try:
        hasher = hashlib.sha256()
        with urllib.request.urlopen(
            f"{BUCKET_BASE_URL}/{filename}", timeout=120
        ) as response:
            for chunk in iter(lambda: response.read(_CHUNK_SIZE), b""):
                hasher.update(chunk)
        return hasher.hexdigest()
    except urllib.error.HTTPError as e:
        if e.code in (403, 404):
            return None
        raise


def _put_probe(if_none_match: bool) -> str:
    """Put the empty probe object; return "ok" or the S3 error code."""
    cmd = [
        "aws",
        "s3api",
        "put-object",
        "--bucket",
        S3_BUCKET_NAME,
        "--key",
        NO_OVERWRITE_PROBE_KEY,
        *(["--if-none-match", "*"] if if_none_match else []),
    ]
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode == 0:
        return "ok"
    code = re.search(r"An error occurred \((\w+)\)", result.stderr)
    return code.group(1) if code else f"exit {result.returncode}: {result.stderr}"


def _check_no_overwrite() -> None:
    """Prove the credentials cannot overwrite an object, or exit.

    The CI role's permission policy allows a put only when it carries
    If-None-Match. IAM accepts an unknown condition key when the policy is
    saved, so only a refused put proves the condition works. Three puts of the
    probe object: the first seeds it (412 once it exists), the second omits
    If-None-Match and must be refused by IAM (403), and the third must be
    refused by S3 because the key exists (412). If the second put succeeds, the
    only object overwritten is the probe.
    """
    checks = [
        ("seed the probe", True, {"ok", "PreconditionFailed"}),
        ("put without If-None-Match", False, {"AccessDenied"}),
        ("put with If-None-Match", True, {"PreconditionFailed"}),
    ]
    for label, if_none_match, expected in checks:
        got = _put_probe(if_none_match)
        print(f"No-overwrite check: {label}: {got}")
        if got not in expected:
            print(
                f"Error: no-overwrite check failed: {label} returned {got}, "
                f"expected one of {sorted(expected)}. The role must allow puts "
                f"only with If-None-Match; see design/release-process.md.",
                file=sys.stderr,
            )
            sys.exit(1)


def main() -> None:
    parser = argparse.ArgumentParser(description="Upload sandbox tools to S3")
    parser.add_argument("version", type=int, help="Version number to upload")
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Run the version guard, hashing, immutability check, and SHA256SUMS "
        "write (all credential-free), but skip the upload and round-trip verify.",
    )
    parser.add_argument(
        "--check-no-overwrite",
        action="store_true",
        help="Before uploading, prove the credentials cannot overwrite an object. "
        "The publish workflow passes this; an admin role fails it.",
    )
    args = parser.parse_args()
    if args.dry_run and args.check_no_overwrite:
        parser.error(
            "--check-no-overwrite puts the probe object, which --dry-run never "
            "does; pass one or the other."
        )

    # Version guard: the sums file is keyed to the committed pinned version, so
    # uploading digests for any other version would desync the two.
    committed_version = VERSION_FILE.read_text().strip()
    if str(args.version) != committed_version:
        print(
            f"Error: version argument v{args.version} does not match the committed "
            f"{VERSION_FILE.name} (v{committed_version}). Bump the version file "
            f"first; the SHA256SUMS this script writes must match it.",
            file=sys.stderr,
        )
        sys.exit(1)

    # All four artifacts: arch x {glibc, musl}. The glibc variants are also
    # bundled into the wheel; the musl variants live on S3 only and are fetched at
    # runtime when a musl sandbox is detected.
    filenames = [
        config_to_filename(
            SandboxToolsBuildConfig(
                arch=arch, version=args.version, suffix=None, musl=musl
            )
        )
        for arch in ARCHS
        for musl in [False, True]
    ]

    # Compute digests (and check existence) of all local artifacts upfront so a
    # missing one aborts before anything is published.
    digests: dict[str, str] = {}
    for filename in filenames:
        filepath = BINARIES_DIR / filename
        if not filepath.exists():
            print(f"Error: {filepath} not found", file=sys.stderr)
            sys.exit(1)
        print(f"Hashing {filename}...")
        digests[filename] = _sha256_of_file(filepath)

    # Immutability guard and idempotency, all before any upload so a mismatch
    # can't leave a partial publish: a published version's bytes must never
    # change (released wheels vendor its digests forever), so different bytes
    # abort; matching bytes are already published and skipped; missing objects
    # are queued for upload. Re-running after a complete publish uploads
    # nothing. Deliberately no --force escape hatch.
    to_upload: list[str] = []
    for filename in filenames:
        print(f"Checking S3 for existing {filename}...")
        existing = _sha256_of_s3_object(filename)
        if existing is None:
            to_upload.append(filename)
        elif existing != digests[filename]:
            print(
                f"Error: {filename} is already published with different bytes "
                f"(published {existing}, local {digests[filename]}). Published "
                f"versions are immutable — bump the version and publish fresh "
                f"artifacts instead of overwriting.",
                file=sys.stderr,
            )
            sys.exit(1)
        else:
            print(f"  {filename} already published with matching bytes; skipping.")

    # Write the sums file before uploading: a crash mid-upload then leaves a
    # correct committable file, and the CI release gate stays red until the
    # upload is completed/retried.
    write_sha256sums(digests)
    print(f"Wrote {SHA256SUMS_PATH}")

    if args.dry_run:
        if to_upload:
            print(
                f"Dry run: {len(to_upload)} of {len(filenames)} artifacts are not "
                f"yet published. SHA256SUMS was written but is not committable "
                f"until a real upload publishes them."
            )
        else:
            print(
                "Dry run: all four artifacts are already published with matching "
                "bytes. SHA256SUMS was written and is committable."
            )
        return

    if args.check_no_overwrite:
        _check_no_overwrite()

    if not to_upload:
        print(
            "All four artifacts already published with matching bytes; nothing to upload."
        )
        return

    for filename in to_upload:
        # --if-none-match '*' makes the put fail rather than overwrite if the
        # object appeared since the check above (e.g. a concurrent publish).
        cmd = [
            "aws",
            "s3api",
            "put-object",
            "--bucket",
            S3_BUCKET_NAME,
            "--key",
            filename,
            "--body",
            str(BINARIES_DIR / filename),
            "--acl",
            "public-read",
            "--if-none-match",
            "*",
        ]
        print(f"Uploading {filename}...")
        subprocess.run(cmd, check=True)

    # Round-trip verify the just-uploaded objects: catches truncation and
    # eventual-consistency surprises. Skipped objects were already confirmed to
    # match above.
    for filename in to_upload:
        print(f"Verifying uploaded {filename}...")
        uploaded = _sha256_of_s3_object(filename)
        if uploaded != digests[filename]:
            print(
                f"Error: uploaded {filename} does not match the local digest "
                f"(uploaded {uploaded}, local {digests[filename]}). Retry the "
                f"upload before committing SHA256SUMS.",
                file=sys.stderr,
            )
            sys.exit(1)

    print(f"Done. Published {len(to_upload)} artifact(s) to s3://{S3_BUCKET_NAME}/.")


if __name__ == "__main__":
    main()
