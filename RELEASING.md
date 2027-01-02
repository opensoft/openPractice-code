# Releasing openPractice

Releases are tags `vX.Y.Z` (or `vX.Y.Z-rc.N`, `-alpha.N`, `-beta.N`) on
**this repository**, the code leg. Each release ships one source archive of
the whole Triad. `.github/workflows/release.yml` builds it, using
`scripts/release_source.py`.

Promotion and deployment (to PracticeLab, openpractice.opensoft.dev or
production) are decided in codeXfactory Releases and are not part of this
workflow. The workflow builds and attaches source assets to a **draft**
release. Publishing that release is a human act.

## Cut a release

1. Set `version` in `pyproject.toml` to the PEP 440 form of the tag:
   `v0.3.0` → `0.3.0`, `v0.3.0-rc.1` → `0.3.0rc1`. Merge it.
2. Land the pin bump in `opensoft/openPractice`. That is one commit moving the
   `code` gitlink, `contracts/code-pin.yaml` and any workflow references to the
   commit you will tag. The workflow refuses a tag that no assembly commit on
   `main` pins.
3. Tag the merged code commit and push the tag:

   ```sh
   git tag v0.3.0 <code-commit>
   git push origin v0.3.0
   ```

4. The workflow:
   - refuses a tag that isn't on `main`, or whose `pyproject.toml` version doesn't match;
   - selects the assembly commit: the **first** commit on the root's `main`
     that pins the tagged code commit. Later root-only changes don't move it;
   - checks that the assembly commit's gitlinks match `contracts/*-pin.yaml`,
     including the tree digests;
   - builds the four assets;
   - creates a draft release with generated notes. A tag with a `-` in it
     becomes a pre-release. The notes list the source commits, the asset
     checksums, and the code and spec commits since the previous release.
5. Replace the generated summary line with the release prose, then publish.

## Re-running

Run **Release source** manually (`workflow_dispatch`) with these inputs:

- `tag`: the tag to build;
- `assembly`: a specific assembly commit, if the default isn't the one you qualified;
- `layout` and `profile`: see below.

To check a release cut before this workflow existed, give its exact inputs.
For example, v0.2.0 needs `assembly` `4c2aa19` and `layout` `1`. The run uses
the tooling from the branch you start it on, so older tags work.

The run never changes a published release. For one it compares the built
`SHA256SUMS` with the published file and fails if they differ. For a draft it
replaces the assets and keeps any notes already written.

## The assets

| Asset | Contents |
| --- | --- |
| `openPractice-<assembly7>-source.tar.gz` | Every file of assembly, `code/` and `spec/`. PAX tar, sorted by path, Git modes, uid/gid and mtime zero, gzip level 9 with mtime zero. |
| `openPractice-<assembly7>-source-manifest.json` | The commit, tree and `sorted-ls-tree-r-v1` digest of each repository, plus one entry per file (blob, bytes, mode, path, sha256). |
| `openPractice-<assembly7>-source-files.sha256` | `sha256sum`-format checksums of every file. |
| `SHA256SUMS` | Checksums of the three files above. |

Two layouts:

- **Layout 2** (the default, as in the v0.3.0 draft): files sit under
  `openPractice-<assembly7>/`. The manifest has `components`, `files`,
  `profile`, `root` and `version`.
- **Layout 1** (v0.2.0-rc.1, v0.2.0): the archive is flat. The manifest has
  `entries`, `source_version` and per-role `trees` and `tree_sha256`.

The gzip header is written by the script, not by Python: name empty, mtime 0,
XFL 2, OS 255. The result is the same on Python 3.11 through 3.13. The
workflow pins Python 3.13.

The build is reproducible: anyone can rebuild and compare.

```sh
git clone https://github.com/opensoft/openPractice.git && cd openPractice
git submodule update --init
python3 code/scripts/release_source.py build --assembly-repo . --assembly 4c2aa19 --layout 1 -o /tmp/v0.2.0
# /tmp/v0.2.0/SHA256SUMS matches the published v0.2.0 SHA256SUMS.
```

This script reproduces v0.2.0-rc.1, v0.2.0 and the v0.3.0 draft byte for byte.
