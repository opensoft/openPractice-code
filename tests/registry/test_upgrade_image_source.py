from io import BytesIO
import tarfile
from unittest import TestCase

from deploy.registry.verify_image_source import verify_packaged_source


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
