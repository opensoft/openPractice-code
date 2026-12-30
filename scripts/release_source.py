#!/usr/bin/env python3
"""Build the openPractice source release assets for a code-leg tag.

openPractice releases are tags `vX.Y.Z[-rc.N]` on THIS repository (the code
leg). Each release ships one source archive of the whole Triad: the assembly
root (opensoft/openPractice) at the commit that pins the tagged code commit,
with the code and spec legs at the commits that assembly commit pins.

The four assets are byte-for-byte reproducible from those three commits:

Layout 2 (default, as the v0.3.0 draft) puts every file under
`openPractice-<assembly7>/` and writes a `components`/`files` manifest with a
`profile`; layout 1 (as v0.1.x-v0.2.0) is flat with an `entries` manifest.
Both reproduce the published assets byte for byte.

    openPractice-<assembly7>-source.tar.gz       PAX tar, files sorted by path,
                                                 modes from Git, uid/gid and
                                                 timestamps zero, gzip level 9
    openPractice-<assembly7>-source-manifest.json  commits, trees, digests and
                                                 one entry per file
    openPractice-<assembly7>-source-files.sha256   sha256sum of every file
    SHA256SUMS                                   sha256sum of the three above

Standard library only.

    release_source.py version-check <tag> --code-repo DIR --code COMMIT
    release_source.py previous <tag> [--code-repo DIR] [--code COMMIT]
    release_source.py find-assembly --assembly-repo DIR --code COMMIT [--ref origin/main]
    release_source.py build --assembly-repo DIR --assembly COMMIT [--expect-code COMMIT]
                            [--layout 1|2] [--profile NAME] -o OUT
    release_source.py notes <tag> --assembly-repo DIR --assets OUT
                            [--previous TAG --code-repo DIR]

`--assembly-repo` is a clone of opensoft/openPractice whose `code/` and `spec/`
submodules hold the pinned commits (`git submodule update --init`).
Exit codes: 0 ok, 1 usage, 2 refusal.
"""
from __future__ import annotations

import argparse
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
import zlib
from pathlib import Path

PROJECT = "openPractice"
LEGS = ("code", "spec")
ARCHIVE_FORMAT = ("PAX tar, files sorted by path, modes from Git, uid/gid and "
                  "timestamps zero, gzip level 9")
TAG = re.compile(r"^v(\d+)\.(\d+)\.(\d+)(?:-(rc|alpha|beta)\.(\d+))?$")
PEP440_PRE = {"rc": "rc", "alpha": "a", "beta": "b"}
REPOS = {"assembly": "opensoft/openPractice", "code": "opensoft/openPractice-code",
         "spec": "opensoft/openPractice-spec"}


class Refusal(Exception):
    pass


def git(repo: Path, *args: str, binary: bool = False):
    proc = subprocess.run(["git", "-C", str(repo), *args], capture_output=True)
    if proc.returncode != 0:
        raise Refusal(f"git -C {repo} {' '.join(args)}: "
                      f"{proc.stderr.decode(errors='replace').strip() or 'failed'}")
    return proc.stdout if binary else proc.stdout.decode().strip()


def full_sha(repo: Path, rev: str) -> str:
    return git(repo, "rev-parse", "--verify", f"{rev}^{{commit}}")


# --- version ------------------------------------------------------------------

def tag_to_pep440(tag: str) -> str:
    m = TAG.match(tag)
    if not m:
        raise Refusal(f"{tag!r} is not a release tag: expected vX.Y.Z or vX.Y.Z-rc.N "
                      "(also -alpha.N, -beta.N)")
    base = f"{int(m[1])}.{int(m[2])}.{int(m[3])}"
    return base + (f"{PEP440_PRE[m[4]]}{int(m[5])}" if m[4] else "")


def package_version(code_repo: Path, commit: str) -> str:
    text = git(code_repo, "show", f"{commit}:pyproject.toml")
    m = re.search(r'^version\s*=\s*"([^"]+)"', text, re.M)
    if not m:
        raise Refusal(f"no [project] version in pyproject.toml at {commit[:12]}")
    return m[1]


def version_key(tag: str) -> tuple:
    """Release precedence: 1.2.0-rc.1 < 1.2.0 < 1.3.0-alpha.1 < 1.3.0-beta.1 < 1.3.0-rc.1."""
    m = TAG.match(tag)
    rank = {"alpha": 0, "beta": 1, "rc": 2}
    pre = (rank[m[4]], int(m[5])) if m[4] else (3, 0)
    return (int(m[1]), int(m[2]), int(m[3])) + pre


def cmd_previous(a) -> int:
    """The release a tag's notes compare with: the highest release tag reachable
    from the tagged commit's parent and lower than the tag. A stable release skips
    pre-releases, so its notes cover everything since the last stable release."""
    repo = Path(a.code_repo)
    tag_to_pep440(a.tag)
    commit = full_sha(repo, a.code or f"refs/tags/{a.tag}")
    parents = git(repo, "rev-list", "--parents", "-n", "1", commit).split()[1:]
    if not parents:
        return 0
    stable = TAG.match(a.tag)[4] is None
    best = None
    for t in git(repo, "tag", "--list", "v*", "--merged", parents[0]).splitlines():
        m = TAG.match(t)
        if not m or t == a.tag or (stable and m[4]):
            continue
        if version_key(t) >= version_key(a.tag):
            continue
        if best is None or version_key(t) > version_key(best):
            best = t
    if best:
        print(best)
    return 0


def cmd_version_check(a) -> int:
    want = tag_to_pep440(a.tag)
    got = package_version(Path(a.code_repo), full_sha(Path(a.code_repo), a.code))
    if got != want:
        raise Refusal(f"{a.tag} needs pyproject.toml version {want!r}; the tagged commit "
                      f"has {got!r}. Bump the version, merge, then tag that commit.")
    print(f"  ok  {a.tag} == package version {got}")
    return 0


# --- assembly -----------------------------------------------------------------

def gitlink(repo: Path, rev: str, path: str) -> str:
    out = git(repo, "ls-tree", rev, "--", path).split()
    if len(out) < 3 or out[1] != "commit":
        raise Refusal(f"assembly {rev[:12]} records no gitlink at {path}")
    return out[2]


def pin_field(repo: Path, rev: str, role: str, key: str) -> str | None:
    text = git(repo, "show", f"{rev}:contracts/{role}-pin.yaml")
    m = re.search(rf'^\s*{key}:\s*"?([0-9a-f]+)"?', text, re.M)
    return m[1] if m else None


def cmd_find_assembly(a) -> int:
    repo = Path(a.assembly_repo)
    code = full_sha(repo / "code", a.code) if (repo / "code" / ".git").exists() else a.code
    # The OLDEST first-parent commit that pins it: the merge that landed the pin.
    # Newest would drift as later root-only changes keep the same pin.
    for rev in git(repo, "rev-list", "--first-parent", "--reverse", a.ref).splitlines():
        if gitlink(repo, rev, "code") == code:
            print(rev)
            return 0
    raise Refusal(f"no commit on {a.ref} of {REPOS['assembly']} pins code {code[:12]}. "
                  "Land the pin bump in the assembly root first (one commit moving the "
                  "gitlink, contracts/code-pin.yaml and workflow refs), then re-run.")


# --- build --------------------------------------------------------------------

def tree_digest(repo: Path, commit: str) -> str:
    """sorted-ls-tree-r-v1, as contracts/*-pin.yaml define it."""
    raw = git(repo, "ls-tree", "-r", "-z", commit, binary=True)
    records = sorted(r for r in raw.split(b"\0") if r)
    return hashlib.sha256(b"".join(r + b"\n" for r in records)).hexdigest()


def read_blobs(repo: Path, oids: list[str]) -> dict[str, bytes]:
    proc = subprocess.run(["git", "-C", str(repo), "cat-file", "--batch"],
                          input="".join(o + "\n" for o in oids).encode(),
                          capture_output=True, check=True)
    out, buf, pos = {}, proc.stdout, 0
    for oid in oids:
        nl = buf.index(b"\n", pos)
        header = buf[pos:nl].split()
        if len(header) != 3 or header[1] != b"blob":
            raise Refusal(f"{repo}: {oid} is not a readable blob")
        size = int(header[2])
        out[oid] = buf[nl + 1:nl + 1 + size]
        pos = nl + 1 + size + 1
    return out


def leg_entries(repo: Path, commit: str, role: str, prefix: str) -> list[dict]:
    raw = git(repo, "ls-tree", "-r", "-z", "--full-tree", commit, binary=True)
    rows = []
    for rec in (r for r in raw.split(b"\0") if r):
        meta, path = rec.split(b"\t", 1)
        mode, kind, oid = meta.decode().split()
        if kind == "commit":
            continue  # gitlinks: the legs are added from their own repositories
        if mode not in ("100644", "100755"):
            raise Refusal(f"{role}: {path.decode()} has mode {mode}; only regular files "
                          "are supported in the source archive")
        rows.append((mode[-3:], oid, prefix + path.decode()))
    blobs = read_blobs(repo, sorted({oid for _, oid, _ in rows}))
    return [{"blob": oid, "bytes": len(blobs[oid]), "mode": mode, "path": path,
             "role": role, "sha256": hashlib.sha256(blobs[oid]).hexdigest(),
             "_data": blobs[oid]} for mode, oid, path in rows]


def gzip_bytes(data: bytes) -> bytes:
    """gzip level 9 with a fixed header: no name, mtime 0, XFL 2, OS 255.

    `gzip.compress` writes OS 3 on Python 3.11-3.12 and OS 255 on 3.13+, so the
    header is written here rather than left to the interpreter. The deflate
    stream comes from zlib at level 9 with the default memLevel and window.
    """
    comp = zlib.compressobj(9, zlib.DEFLATED, -zlib.MAX_WBITS, 8, zlib.Z_DEFAULT_STRATEGY)
    body = comp.compress(data) + comp.flush()
    trailer = (zlib.crc32(data) & 0xFFFFFFFF).to_bytes(4, "little") + \
        (len(data) & 0xFFFFFFFF).to_bytes(4, "little")
    return b"\x1f\x8b\x08\x00\x00\x00\x00\x00\x02\xff" + body + trailer


def sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def build(assembly_repo: Path, assembly: str, out: Path, expect_code: str | None,
          layout: int = 2, profile: str = "synthetic-portal") -> dict:
    assembly = full_sha(assembly_repo, assembly)
    commits = {"assembly": assembly}
    repos = {"assembly": assembly_repo}
    for leg in LEGS:
        commits[leg] = gitlink(assembly_repo, assembly, leg)
        pinned = pin_field(assembly_repo, assembly, leg, "commit")
        if pinned != commits[leg]:
            raise Refusal(f"assembly {assembly[:12]}: {leg} gitlink {commits[leg][:12]} "
                          f"!= contracts/{leg}-pin.yaml commit {(pinned or '?')[:12]}")
        repos[leg] = assembly_repo / leg
        if not (repos[leg] / ".git").exists():
            raise Refusal(f"{repos[leg]} is not checked out (git submodule update --init)")
        full_sha(repos[leg], commits[leg])
    if expect_code and full_sha(repos["code"], expect_code) != commits["code"]:
        raise Refusal(f"assembly {assembly[:12]} pins code {commits['code'][:12]}, "
                      f"not the tagged {expect_code[:12]}")

    tree_sha = {r: tree_digest(repos[r], commits[r]) for r in commits}
    for leg in LEGS:
        pinned = pin_field(assembly_repo, assembly, leg, "tree_sha256")
        if pinned and pinned != tree_sha[leg]:
            raise Refusal(f"{leg}: tree digest {tree_sha[leg][:12]} != pinned {pinned[:12]}")

    entries = leg_entries(assembly_repo, assembly, "assembly", "")
    for leg in LEGS:
        entries += leg_entries(repos[leg], commits[leg], leg, f"{leg}/")
    entries.sort(key=lambda e: e["path"].encode())
    paths = [e["path"] for e in entries]
    if len(set(paths)) != len(paths):
        raise Refusal("two files share a path in the combined tree")

    short = assembly[:7]
    root = f"{PROJECT}-{short}" if layout == 2 else ""
    prefix = f"{root}/" if root else ""
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tar:
        for e in entries:
            info = tarfile.TarInfo(prefix + e["path"])
            info.size, info.mode, info.mtime = e["bytes"], int(e["mode"], 8), 0
            info.uid = info.gid = 0
            info.uname = info.gname = ""
            tar.addfile(info, io.BytesIO(e["_data"]))
    tar_bytes = tar_buf.getvalue()
    archive = gzip_bytes(tar_bytes)

    names = {k: f"{PROJECT}-{short}-source{s}" for k, s in
             (("archive", ".tar.gz"), ("manifest", "-manifest.json"), ("files", "-files.sha256"))}
    files_sha = "".join(f"{e['sha256']}  {prefix}{e['path']}\n" for e in entries).encode()
    version = package_version(repos["code"], commits["code"])
    trees = {r: git(repos[r], "rev-parse", f"{commits[r]}^{{tree}}") for r in commits}

    if layout == 1:
        manifest = {
            "archive": names["archive"],
            "archive_bytes": len(archive),
            "archive_sha256": sha256(archive),
            "assembly": commits["assembly"],
            "code": commits["code"],
            "entries": [{"blob": e["blob"], "bytes": e["bytes"], "mode": e["mode"],
                         "path": e["path"], "role": e["role"], "sha256": e["sha256"]}
                        for e in entries],
            "file_checksums_sha256": sha256(files_sha),
            "format": ARCHIVE_FORMAT,
            "project": PROJECT,
            "source_files": {r: sum(1 for e in entries if e["role"] == r) for r in commits},
            "source_tar_sha256": sha256(tar_bytes),
            "source_version": version,
            "spec": commits["spec"],
            "tree_sha256": tree_sha,
            "trees": trees,
        }
    else:
        manifest = {
            "archive_sha256": sha256(archive),
            "components": {r: {"commit": commits[r], "repository": REPOS[r],
                               "tree": trees[r], "tree_sha256": tree_sha[r]} for r in commits},
            "file_count": len(entries),
            "files": [{"blob": e["blob"], "bytes": e["bytes"], "mode": "100" + e["mode"],
                       "path": prefix + e["path"], "repository": e["role"],
                       "sha256": e["sha256"]} for e in entries],
            "profile": profile,
            "root": root,
            "version": version,
        }
    manifest_bytes = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode()

    out.mkdir(parents=True, exist_ok=True)
    blobs = {names["archive"]: archive, names["manifest"]: manifest_bytes,
             names["files"]: files_sha}
    for name, data in blobs.items():
        (out / name).write_bytes(data)
    (out / "SHA256SUMS").write_bytes("".join(
        f"{sha256(blobs[n])}  {n}\n" for n in sorted(blobs)).encode())
    return manifest


def cmd_build(a) -> int:
    m = build(Path(a.assembly_repo), a.assembly, Path(a.output), a.expect_code,
              a.layout, a.profile)
    c = summary(m)
    print(f"  ok  layout {a.layout}  archive sha256 {m['archive_sha256']}")
    print(f"      assembly {c['assembly'][:12]}  code {c['code'][:12]}  spec {c['spec'][:12]}"
          f"  version {c['version']}")
    return 0


def summary(m: dict) -> dict:
    """Commits and version from either manifest layout."""
    if "components" in m:
        return {**{r: m["components"][r]["commit"] for r in m["components"]},
                "version": m["version"]}
    return {"assembly": m["assembly"], "code": m["code"], "spec": m["spec"],
            "version": m["source_version"]}


# --- notes --------------------------------------------------------------------

def cmd_notes(a) -> int:
    repo = Path(a.assembly_repo)
    assets = Path(a.assets)
    listed = [line.split(None, 1)[1] for line in
              (assets / "SHA256SUMS").read_text().splitlines() if line.strip()]
    manifests = [n for n in listed if n.endswith("-source-manifest.json")]
    if len(manifests) != 1:
        raise Refusal(f"{assets}/SHA256SUMS must list exactly one source manifest, "
                      f"found {len(manifests)}")
    manifest = json.loads((assets / manifests[0]).read_text())
    c = summary(manifest)
    gh = "https://github.com"
    lines = [
        f"# {PROJECT} {a.tag}",
        "",
        "_Draft generated by the release workflow. Replace this line with the "
        "release summary before publishing._",
        "",
        "## Source",
        "",
        f"This release pairs [assembly {c['assembly'][:7]}]({gh}/{REPOS['assembly']}/tree/{c['assembly']})"
        f" with [code {c['code'][:7]}]({gh}/{REPOS['code']}/tree/{c['code']})"
        f" and [spec {c['spec'][:7]}]({gh}/{REPOS['spec']}/tree/{c['spec']})."
        f" The package version is `{c['version']}`.",
        "",
        "| Release asset | SHA-256 |",
        "| --- | --- |",
    ]
    for line in (assets / "SHA256SUMS").read_text().splitlines():
        digest, name = line.split(None, 1)
        lines.append(f"| `{name}` | `{digest}` |")
    lines.append(f"| `SHA256SUMS` | `{sha256((assets / 'SHA256SUMS').read_bytes())}` |")
    if a.previous and a.code_repo:
        code_repo = Path(a.code_repo)
        log = git(code_repo, "log", "--no-merges", "--format=- %s (%h)",
                  f"{a.previous}..{c['code']}").splitlines()
        lines += ["", f"## Code changes since {a.previous}", ""]
        lines += log[:150] or ["_No commits._"]
        if len(log) > 150:
            lines.append(f"- … and {len(log) - 150} more")
        prev_assembly = None
        try:
            prev_code = full_sha(code_repo, a.previous)
            # Oldest first, as find-assembly chooses: the assembly the previous
            # release was built from, not a later one that kept its code pin.
            for rev in git(repo, "rev-list", "--first-parent", "--reverse",
                           c["assembly"]).splitlines():
                if gitlink(repo, rev, "code") == prev_code:
                    prev_assembly = rev
                    break
        except Refusal:
            pass
        if prev_assembly:
            old_spec = gitlink(repo, prev_assembly, "spec")
            log = git(repo / "spec", "log", "--no-merges", "--format=- %s (%h)",
                      f"{old_spec}..{c['spec']}").splitlines()
            lines += ["", f"## Spec changes since {a.previous}", ""]
            lines += log[:150] or ["_No commits._"]
            if len(log) > 150:
                lines.append(f"- … and {len(log) - 150} more")
    text = "\n".join(lines) + "\n"
    if a.output:
        Path(a.output).write_text(text)
    else:
        sys.stdout.write(text)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    sub = p.add_subparsers(dest="cmd", required=True)
    v = sub.add_parser("version-check")
    v.add_argument("tag")
    v.add_argument("--code-repo", default=".")
    v.add_argument("--code", default="HEAD")
    v.set_defaults(func=cmd_version_check)
    pv = sub.add_parser("previous")
    pv.add_argument("tag")
    pv.add_argument("--code-repo", default=".")
    pv.add_argument("--code", help="the tagged commit (default: the tag)")
    pv.set_defaults(func=cmd_previous)
    f = sub.add_parser("find-assembly")
    f.add_argument("--assembly-repo", required=True)
    f.add_argument("--code", required=True)
    f.add_argument("--ref", default="origin/main")
    f.set_defaults(func=cmd_find_assembly)
    b = sub.add_parser("build")
    b.add_argument("--assembly-repo", required=True)
    b.add_argument("--assembly", required=True)
    b.add_argument("--expect-code")
    b.add_argument("--layout", type=int, choices=(1, 2), default=2,
                   help="1: flat archive, as v0.2.0; 2: under openPractice-<sha>/, as v0.3.0")
    b.add_argument("--profile", default="synthetic-portal",
                   help="layout 2 only: the manifest's profile field")
    b.add_argument("-o", "--output", default="dist")
    b.set_defaults(func=cmd_build)
    n = sub.add_parser("notes")
    n.add_argument("tag")
    n.add_argument("--assembly-repo", required=True)
    n.add_argument("--assets", default="dist")
    n.add_argument("--previous")
    n.add_argument("--code-repo")
    n.add_argument("-o", "--output")
    n.set_defaults(func=cmd_notes)
    a = p.parse_args(argv)
    try:
        return a.func(a)
    except Refusal as exc:
        print(f"release: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
