from io import BytesIO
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
