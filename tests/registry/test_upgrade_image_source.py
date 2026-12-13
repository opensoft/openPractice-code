from io import BytesIO
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
import tarfile
from unittest import TestCase
from unittest.mock import patch

from deploy.registry.verify_image_source import source_archive, verify_packaged_source


def archive(files):
    buffer = BytesIO()
    with tarfile.open(fileobj=buffer, mode="w") as stream:
        for path, content in files:
            member = tarfile.TarInfo(path)
            if content is None:
                member.type = tarfile.SYMTYPE
                member.linkname = "another-file"
                stream.addfile(member)
            else:
                member.size = len(content)
                stream.addfile(member, BytesIO(content))
    buffer.seek(0)
    return buffer


class UpgradeArchiveTest(TestCase):
    revision = "606466c36947509fe1b96d357788ad969f83a2f3"
    image = (
        "acropensoftxfactoryqa.azurecr.io/apps/open-practice@"
        "sha256:ee4794e9f7c5d0b643a678f1bc63aa19e08246b5ee4e68ca7f2a3e0dba87885c"
    )

    def test_published_source_selects_the_exact_windows_archive(self):
        with patch("deploy.registry.verify_image_source.subprocess.check_output", return_value=b"tar") as git:
            self.assertEqual(source_archive(self.revision, self.image), b"tar")
        git.assert_called_once_with([
            "git", "-c", "core.autocrlf=true", "-c", "core.eol=crlf",
            "archive", "--format=tar", self.revision, "--", "pyproject.toml", "src/open_practice", "src/claimlab",
        ])

    def test_other_digests_revisions_and_local_builds_keep_their_own_checkout_format(self):
        for revision, ref in (
            (self.revision, None),
            (self.revision, self.image[:-1] + "0"),
            ("a" * 40, self.image),
        ):
            with self.subTest(revision=revision, ref=ref), patch(
                "deploy.registry.verify_image_source.subprocess.check_output"
            ) as git:
                source_archive(revision, ref)
                git.assert_called_once_with([
                    "git", "archive", "--format=tar", revision, "--",
                    "pyproject.toml", "src/open_practice", "src/claimlab",
                ])

    def test_differing_newlines_are_still_a_byte_mismatch(self):
        path = "src/open_practice/app.py"
        with self.assertRaisesRegex(ValueError, "differs from the Git revision"):
            verify_packaged_source(archive([(path, b"a\r\nb\r\n")]), archive([(path, b"a\r\nb\n")]))


class UpgradeImageSourceTest(TestCase):
    def test_packaged_files_match_with_generated_assets_present(self):
        files = [("pyproject.toml", b"source"), ("src/open_practice/app.py", b"app")]
        packaged = [(f"./{path}", content) for path, content in files]
        packaged.append(("src/open_practice/public/registry_staff/main.dart.js", b"built separately"))
        self.assertEqual(verify_packaged_source(archive(files), archive(packaged)), 2)

    def test_preview_and_fixture_markers_are_held_in_generated_staff_assets(self):
        source = [("pyproject.toml", b"source")]
        prefix = "src/open_practice/public/registry_staff/"
        for marker in (b"synthetic-only", b"@REGISTRY.TEST", b"Registry Demo", b"Synthetic Juniper",
                       b"DEMO-PATIENT", b"Synthetic Fieldmark"):
            # Split each signature across two reads, including in secondary assets.
            body = b"x" * (65536 - 3) + marker + b"suffix"
            for leaf in ("main.dart.js", "assets/assets.json"):
                with self.subTest(leaf=leaf):
                    with self.assertRaisesRegex(ValueError, "test fixture") as error:
                        verify_packaged_source(archive(source), archive(source + [(prefix + leaf, body)]))
                    self.assertNotIn(marker.decode().lower(), str(error.exception).lower())

    def test_committed_staff_file_also_cannot_ship_the_preview(self):
        files = [("src/open_practice/public/registry_staff/main.dart.js", b"synthetic-only")]
        with self.assertRaisesRegex(ValueError, "test fixture"):
            verify_packaged_source(archive(files), archive(files))

    def test_staff_folder_command_checks_the_actual_build_without_echo(self):
        script = Path(__file__).resolve().parents[2] / "deploy/registry/verify_image_source.py"
        with TemporaryDirectory() as folder:
            def check():
                return subprocess.run([sys.executable, "-B", str(script), "--staff-build", folder],
                                      capture_output=True, timeout=20)

            self.assertNotEqual(check().returncode, 0)
            for name in ("index.html", "flutter_bootstrap.js", "main.dart.js"):
                (Path(folder) / name).write_bytes(b"release asset")
            self.assertEqual(check().returncode, 0)
            extra = Path(folder) / "assets" / "preview.data"
            extra.parent.mkdir()
            extra.write_bytes(b"payload: synthetic-only")
            failure = check()
            self.assertNotEqual(failure.returncode, 0)
            self.assertIn(b"test fixture", failure.stderr)
            self.assertNotIn(b"synthetic-only", failure.stdout + failure.stderr)

    def test_mislabeled_image_and_incomplete_or_ambiguous_files_are_refused(self):
        path = "src/claimlab/x837p.py"
        cases = (
            ([(path, b"other revision")], "differs from the Git revision"),
            ([], "missing a packaged app file"),
            ([(path, None)], "unique regular file"),
            ([(path, b"original"), (path, b"original")], "unique regular file"),
        )
        for packaged, message in cases:
            with self.subTest(message=message), self.assertRaisesRegex(ValueError, message):
                verify_packaged_source(archive([(path, b"original")]), archive(packaged))

    def test_untracked_package_files_are_refused(self):
        files = [("pyproject.toml", b"source")]
        for extra in (
            ("src/open_practice/untracked.py", b"# untracked"),
            ("src/claimlab/untracked.pyc", b"cache"),
            ("src/open_practice/public/registry_staff/server.py", b"# not a browser asset"),
            ("src/open_practice/public/registry_staff/main.dart.js", None),
        ):
            with self.subTest(path=extra[0]), self.assertRaisesRegex(ValueError, "Unexpected packaged app file"):
                verify_packaged_source(archive(files), archive([*files, extra]))
