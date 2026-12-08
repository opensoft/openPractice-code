"""Verify the shipped openPractice source files against an exact Git commit."""

import argparse
import hashlib
import io
import re
import subprocess
import sys
import tarfile


def verify_packaged_source(expected_archive, packaged_archive):
    with tarfile.open(fileobj=expected_archive, mode="r:") as source:
        expected = {
            member.name: hashlib.sha256(source.extractfile(member).read()).digest()
            for member in source
            if member.isfile()
        }
    if not expected:
        raise ValueError("The Git revision has no packaged app files to check.")

    checked = set()
    with tarfile.open(fileobj=packaged_archive, mode="r|") as image:
        for member in image:
            path = member.name.removeprefix("./")
            if path not in expected:
                continue
            if path in checked or not member.isfile():
                raise ValueError(f"The packaged app file must be a unique regular file: {path}")
            if hashlib.sha256(image.extractfile(member).read()).digest() != expected[path]:
                raise ValueError(f"The packaged app file differs from the Git revision: {path}")
            checked.add(path)
    missing = expected.keys() - checked
    if missing:
        raise ValueError(f"The image is missing a packaged app file: {min(missing)}")
    return len(checked)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("revision", help="full Git commit SHA to compare with the packaged tar stream on stdin")
    revision = parser.parse_args().revision
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        parser.error("The source revision must be a full Git commit SHA.")
    raw = subprocess.check_output(
        ["git", "archive", "--format=tar", revision, "--", "pyproject.toml", "src/open_practice", "src/claimlab"],
    )
    try:
        count = verify_packaged_source(io.BytesIO(raw), sys.stdin.buffer)
    except (ValueError, tarfile.TarError) as error:
        sys.exit(str(error))
    print(f"PASS: {count} packaged app files match Git revision {revision}")
