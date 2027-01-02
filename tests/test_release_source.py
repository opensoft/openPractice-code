"""scripts/release_source.py on a throwaway Triad built in a temp directory."""
import hashlib
import importlib.util
import io
import json
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "release_source.py"
spec = importlib.util.spec_from_file_location("release_source", SCRIPT)
rs = importlib.util.module_from_spec(spec)
spec.loader.exec_module(rs)


def run(cwd, *args):
    return subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@example.invalid",
                           "-c", "commit.gpgsign=false", *args], cwd=cwd, check=True,
                          capture_output=True, text=True).stdout.strip()


def repo(path: Path, files: dict) -> str:
    path.mkdir(parents=True)
    run(path, "init", "-q", "-b", "main")
    for name, data in files.items():
        f = path / name
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(data)
    run(path, "add", "-A")
    run(path, "commit", "-q", "-m", "seed")
    return run(path, "rev-parse", "HEAD")


class ReleaseSourceTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "assembly"
        self.root.mkdir()
        run(self.root, "init", "-q", "-b", "main")
        code = repo(self.root / "code", {"pyproject.toml": '[project]\nversion = "1.2.0rc1"\n',
                                         "src/app.py": "print(1)\n"})
        (self.root / "code" / "run.sh").write_text("#!/bin/sh\n")
        (self.root / "code" / "run.sh").chmod(0o755)
        run(self.root / "code", "add", "-A")
        run(self.root / "code", "commit", "-q", "-m", "exec")
        code = run(self.root / "code", "rev-parse", "HEAD")
        spec_ = repo(self.root / "spec", {"README.md": "spec\n"})
        self.code, self.spec = code, spec_
        (self.root / "contracts").mkdir()
        for role, sha in (("code", code), ("spec", spec_)):
            digest = rs.tree_digest(self.root / role, sha)
            (self.root / "contracts" / f"{role}-pin.yaml").write_text(
                f'commit: "{sha}"\ndigests:\n  tree_sha256: "{digest}"\n')
            run(self.root, "update-index", "--add", "--cacheinfo", f"160000,{sha},{role}")
        (self.root / "README.md").write_text("root\n")
        run(self.root, "add", "README.md", "contracts")
        run(self.root, "commit", "-q", "-m", "pin")
        self.assembly = run(self.root, "rev-parse", "HEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def build(self, out, **kw):
        return rs.build(self.root, self.assembly, Path(self.tmp.name) / out, self.code, **kw)

    def test_tag_to_pep440(self):
        self.assertEqual(rs.tag_to_pep440("v0.3.0"), "0.3.0")
        self.assertEqual(rs.tag_to_pep440("v0.2.0-rc.1"), "0.2.0rc1")
        self.assertEqual(rs.tag_to_pep440("v1.0.0-beta.2"), "1.0.0b2")
        with self.assertRaises(rs.Refusal):
            rs.tag_to_pep440("practicelab-qa-2026.12.04-rc.3")

    def test_build_is_reproducible(self):
        self.build("a")
        self.build("b")
        a, b = Path(self.tmp.name) / "a", Path(self.tmp.name) / "b"
        for f in a.iterdir():
            self.assertEqual(f.read_bytes(), (b / f.name).read_bytes(), f.name)

    def test_layout_2_archive_and_manifest(self):
        m = self.build("out", layout=2, profile="p")
        out = Path(self.tmp.name) / "out"
        short = self.assembly[:7]
        archive = (out / f"openPractice-{short}-source.tar.gz").read_bytes()
        self.assertEqual(m["archive_sha256"], hashlib.sha256(archive).hexdigest())
        self.assertEqual(m["version"], "1.2.0rc1")
        self.assertEqual(m["components"]["spec"]["commit"], self.spec)
        with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
            members = tar.getmembers()
        names = [x.name for x in members]
        self.assertEqual(names, sorted(names))
        self.assertIn(f"openPractice-{short}/code/run.sh", names)
        self.assertNotIn(f"openPractice-{short}/code", names)  # no gitlink entries
        exe = next(x for x in members if x.name.endswith("run.sh"))
        self.assertEqual((exe.mode, exe.mtime, exe.uid, exe.uname), (0o755, 0, 0, ""))
        sums = (out / "SHA256SUMS").read_text().splitlines()
        self.assertEqual(len(sums), 3)
        self.assertEqual(json.loads((out / f"openPractice-{short}-source-manifest.json")
                                    .read_text())["file_count"], m["file_count"])

    def test_layout_1_is_flat(self):
        m = self.build("out", layout=1)
        self.assertEqual(m["source_version"], "1.2.0rc1")
        self.assertIn("code/run.sh", [e["path"] for e in m["entries"]])
        self.assertEqual(m["source_files"]["spec"], 1)

    def test_refuses_pin_disagreement(self):
        pin = self.root / "contracts" / "spec-pin.yaml"
        pin.write_text(pin.read_text().replace(self.spec, "0" * 40))
        run(self.root, "commit", "-q", "-am", "drift")
        self.assembly = run(self.root, "rev-parse", "HEAD")
        with self.assertRaises(rs.Refusal):
            self.build("out")

    def test_gzip_header_is_fixed(self):
        data = b"openPractice" * 100
        out = rs.gzip_bytes(data)
        self.assertEqual(out[:10], bytes.fromhex("1f8b08000000000002ff"))
        import gzip
        self.assertEqual(gzip.decompress(out), data)

    def test_notes_compare_spec_from_the_previous_release_assembly(self):
        """A spec-only pin bump after a release must still appear in the next notes."""
        run(self.root / "code", "tag", "v1.1.0")

        def bump(role, files, msg):
            leg = self.root / role
            for name, data in files.items():
                (leg / name).write_text(data)
            run(leg, "commit", "-q", "-am", msg)
            sha = run(leg, "rev-parse", "HEAD")
            digest = rs.tree_digest(leg, sha)
            (self.root / "contracts" / f"{role}-pin.yaml").write_text(
                f'commit: "{sha}"\ndigests:\n  tree_sha256: "{digest}"\n')
            run(self.root, "add", role, "contracts")
            run(self.root, "commit", "-q", "-m", f"pin {role}")
            return sha

        bump("spec", {"README.md": "spec v2\n"}, "Spec change after v1.1.0")
        bump("code", {"pyproject.toml": '[project]\nversion = "1.2.0"\n'}, "Release 1.2.0")
        self.assembly = run(self.root, "rev-parse", "HEAD")
        self.code = run(self.root / "code", "rev-parse", "HEAD")
        out = Path(self.tmp.name) / "assets"
        rs.build(self.root, self.assembly, out, self.code)
        notes = Path(self.tmp.name) / "notes.md"
        rs.main(["notes", "v1.2.0", "--assembly-repo", str(self.root), "--assets", str(out),
                 "--previous", "v1.1.0", "--code-repo", str(self.root / "code"), "-o", str(notes)])
        text = notes.read_text()
        self.assertIn("Spec change after v1.1.0", text)
        self.assertIn("Release 1.2.0", text)

    def test_previous_uses_release_precedence(self):
        code = self.root / "code"
        for tag in ("v1.2.0-rc.1", "v1.2.0", "v1.3.0-rc.1", "v1.3.0"):
            run(code, "commit", "-q", "--allow-empty", "-m", tag)
            run(code, "tag", tag)

        def previous(tag):
            buf = io.StringIO()
            import contextlib
            with contextlib.redirect_stdout(buf):
                rs.main(["previous", tag, "--code-repo", str(code)])
            return buf.getvalue().strip()

        self.assertEqual(previous("v1.3.0-rc.1"), "v1.2.0")  # not v1.2.0-rc.1
        self.assertEqual(previous("v1.3.0"), "v1.2.0")       # stable skips rc
        self.assertEqual(previous("v1.2.0"), "")

    def test_notes_read_the_manifest_named_in_sha256sums(self):
        out = Path(self.tmp.name) / "dist"
        rs.build(self.root, self.assembly, out, self.code)
        (out / "openPractice-0000000-source-manifest.json").write_text(
            '{"assembly": "0", "code": "0", "spec": "0", "source_version": "stale"}')
        notes = Path(self.tmp.name) / "notes.md"
        rs.main(["notes", "v1.2.0-rc.1", "--assembly-repo", str(self.root),
                 "--assets", str(out), "-o", str(notes)])
        self.assertIn(self.assembly[:7], notes.read_text())
        self.assertNotIn("stale", notes.read_text())

    def test_refuses_wrong_code_commit(self):
        with self.assertRaises(rs.Refusal):
            rs.build(self.root, self.assembly, Path(self.tmp.name) / "out", self.spec)


if __name__ == "__main__":
    unittest.main()
