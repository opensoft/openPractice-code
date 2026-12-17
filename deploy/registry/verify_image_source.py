"""Verify the shipped openPractice source files against an exact Git commit."""

import argparse
import hashlib
import io
from pathlib import Path, PurePosixPath
import re
import subprocess
import sys
import tarfile


PACKAGE_TREES = ("src/open_practice", "src/claimlab")
PACKAGE_PREFIXES = tuple(f"{path}/" for path in PACKAGE_TREES)
BROWSER_ASSET_PREFIX = "src/open_practice/public/registry_staff/"
PYTHON_SOURCE_SUFFIXES = {".py", ".pyc", ".pyo", ".pyd", ".so", ".pth"}


# These published PracticeLab and v0.1.1 images came from Windows Git exports.
# Select the original archive format before hashing. Never rewrite packaged bytes.
WINDOWS_SOURCE = (
    "606466c36947509fe1b96d357788ad969f83a2f3",
    "acropensoftxfactoryqa.azurecr.io/apps/open-practice@"
    "sha256:ee4794e9f7c5d0b643a678f1bc63aa19e08246b5ee4e68ca7f2a3e0dba87885c",
)
WINDOWS_RELEASE_SOURCE = (
    "dde87cd61bf3af0e17d232e16ca34a3481c68383",
    "acropensoftxfactoryqa.azurecr.io/apps/openpractice-release@"
    "sha256:e28e0ace54c8b75cc7ef4dadb2ea7cb89b862f978ed5ca5890726637dd0b5a69",
)


def source_archive(revision, source_image=None):
    options = []
    if (revision, source_image) in (WINDOWS_SOURCE, WINDOWS_RELEASE_SOURCE):
        options = ["-c", "core.autocrlf=true", "-c", "core.eol=crlf"]
    return subprocess.check_output([
        "git", *options, "archive", "--format=tar", revision, "--", "pyproject.toml", *PACKAGE_TREES,
    ])


# The isolated EHR preview embeds synthetic-only. Other markers identify
# known test data that must stay out of the generated staff release.
STAFF_FIXTURES = (
    b"synthetic-only", b"@registry.test", b"registry demo",
    b"synthetic juniper", b"synthetic fieldmark", b"demo-patient",
)
OVERLAP = max(map(len, STAFF_FIXTURES)) - 1


def _file_digest(stream, *, staff):
    digest = hashlib.sha256()
    tail = b""
    for chunk in iter(lambda: stream.read(65536), b""):
        digest.update(chunk)
        if staff:
            window = tail + chunk.lower()
            if any(marker in window for marker in STAFF_FIXTURES):
                raise ValueError("The staff release contains a test fixture.")
            tail = window[-OVERLAP:]
    return digest.digest()


def _check_staff_files(folder):
    for path in folder.iterdir():
        if path.is_symlink():
            raise ValueError("The staff build cannot contain symbolic links.")
        if path.is_dir():
            _check_staff_files(path)
        elif path.is_file():
            with path.open("rb") as stream:
                _file_digest(stream, staff=True)
        else:
            raise ValueError("The staff build must contain only directories and regular files.")


def verify_staff_build(folder):
    if folder.is_symlink():
        raise ValueError("The staff build cannot be a symbolic link.")
    for name in ("index.html", "flutter_bootstrap.js", "main.dart.js"):
        entry = folder / name
        if not entry.is_file() or not entry.stat().st_size:
            raise ValueError("The staff build is missing a required entry point.")
    _check_staff_files(folder)


def _check_manifest(manifest, expected_digest):
    if not all(
        manifest.get(BROWSER_ASSET_PREFIX + name) not in (None, hashlib.sha256(b"").hexdigest())
        for name in ("index.html", "flutter_bootstrap.js", "main.dart.js")
    ):
        raise ValueError("The packaged staff build is missing a required entry point.")
    listing = "".join(f"{digest}  {name}\n" for name, digest in sorted(manifest.items()))
    if hashlib.sha256(listing.encode()).hexdigest() != expected_digest:
        raise ValueError("Packaged source and generated staff assets differ from the approved manifest.")


# Generated installation metadata is outside the source manifest. It may
# appear under src/, but cannot introduce another importable module.
INSTALL_METADATA = {
    "src/open_practice.egg-info/" + name
    for name in ("PKG-INFO", "SOURCES.txt", "dependency_links.txt", "requires.txt", "top_level.txt")
}


def _member_path(member, strict):
    path = PurePosixPath(member.name)
    if strict and (path.is_absolute() or ".." in path.parts or "\n" in member.name or "\r" in member.name):
        raise ValueError("Invalid manifest path in the image.")
    return path.as_posix()


def _check_extra_member(image, member, path, manifest, strict):
    if member.isdir():
        return
    if not path.startswith(PACKAGE_PREFIXES):
        if strict and (path == "src" or path.startswith("src/")):
            if path not in INSTALL_METADATA or not member.isfile():
                raise ValueError(f"Unexpected installed source path: {path}")
        return
    if (not path.startswith(BROWSER_ASSET_PREFIX) or not member.isfile()
            or PurePosixPath(path).suffix.lower() in PYTHON_SOURCE_SUFFIXES):
        raise ValueError(f"Unexpected packaged app file in the image: {path}")
    if path in manifest:
        raise ValueError(f"Duplicate generated asset in the image: {path}")
    manifest[path] = _file_digest(image.extractfile(member), staff=True).hex()


def verify_packaged_source(expected_archive, packaged_archive, *, manifest_sha256=None):
    with tarfile.open(fileobj=expected_archive, mode="r:") as source:
        expected = {
            member.name: hashlib.sha256(source.extractfile(member).read()).digest()
            for member in source
            if member.isfile()
        }
    if not expected:
        raise ValueError("The Git revision has no packaged app files to check.")

    checked = set()
    manifest = {}
    with tarfile.open(fileobj=packaged_archive, mode="r|") as image:
        for member in image:
            path = _member_path(member, manifest_sha256 is not None)
            if path not in expected:
                _check_extra_member(image, member, path, manifest, manifest_sha256 is not None)
                continue
            staff = path.startswith(BROWSER_ASSET_PREFIX)
            if path in checked or not member.isfile():
                raise ValueError(f"The packaged app file must be a unique regular file: {path}")
            if _file_digest(image.extractfile(member), staff=staff) != expected[path]:
                raise ValueError(f"The packaged app file differs from the Git revision: {path}")
            checked.add(path)
            manifest[path] = expected[path].hex()
    missing = expected.keys() - checked
    if missing:
        raise ValueError(f"The image is missing a packaged app file: {min(missing)}")
    if manifest_sha256 is not None:
        _check_manifest(manifest, manifest_sha256)
        print(f"PASS: {len(manifest)} files match app manifest {manifest_sha256}")
    return len(checked)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    target = parser.add_mutually_exclusive_group(required=True)
    target.add_argument("revision", nargs="?", help="full Git commit SHA to compare with the tar stream on stdin")
    target.add_argument("--staff-build", type=Path, help="check a local staff web build before packaging")
    parser.add_argument("--source-image", help="verified repository digest of the published upgrade source")
    parser.add_argument("--manifest-sha256", help="expected digest of the complete sorted app file manifest")
    args = parser.parse_args()
    if args.manifest_sha256 is not None and (
        args.staff_build is not None or args.source_image is not None or not re.fullmatch(r"[0-9a-f]{64}", args.manifest_sha256)
    ):
        parser.error("--manifest-sha256 requires a target revision and lowercase SHA-256")
    if args.staff_build is not None:
        if args.source_image:
            parser.error("--source-image requires a Git revision")
        try:
            verify_staff_build(args.staff_build)
        except ValueError as error:
            sys.exit(str(error))
        except OSError:
            sys.exit("Unable to read the staff build.")
        print("PASS: staff build entry points present and known test fixture markers absent")
        sys.exit(0)
    revision = args.revision
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        parser.error("The source revision must be a full Git commit SHA.")
    raw = source_archive(revision, args.source_image)
    try:
        count = verify_packaged_source(io.BytesIO(raw), sys.stdin.buffer, manifest_sha256=args.manifest_sha256)
    except (ValueError, tarfile.TarError) as error:
        sys.exit(str(error))
    print(f"PASS: {count} packaged app files match Git revision {revision}")
