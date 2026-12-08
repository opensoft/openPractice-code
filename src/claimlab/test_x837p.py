import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

from src.claimlab import x837p


FIX = pathlib.Path(__file__).parent / "fixtures" / "sample_claim.json"


def _built():
    return x837p.build(json.loads(FIX.read_text()))


class X837PTests(unittest.TestCase):
    def test_build_validates(self):
        self.assertEqual(x837p.validate(_built()), [])

    def test_diff_detects_change(self):
        base = _built()
        changed = base.replace("DOE", "SMITH")
        self.assertEqual(x837p.diff(base, changed), ["seg 15 NM103: 'DOE' -> 'SMITH'"])

    def test_se_count(self):
        segments = x837p.parse(_built())
        tags = [segment[0] for segment in segments]
        trailer = segments[tags.index("SE")]
        self.assertEqual(int(trailer[1]), tags.index("SE") - tags.index("ST") + 1)

    def test_validate_returns_invalid_envelopes(self):
        text = _built()
        damaged = {
            "count": (text.replace("SE*23*", "SE*24*"), "SE01 24 != actual 23"),
            "truncated": (text.replace("ST*837*0001*005010X222A1~\n", ""), "Expected ISA, GS, ST"),
            "control": (text.replace("GE*1*1~", "GE*1*9~"), "GS06 != GE02"),
        }
        with tempfile.TemporaryDirectory() as directory:
            for name, (payload, expected) in damaged.items():
                with self.subTest(damage=name):
                    path = pathlib.Path(directory) / f"{name}.837"
                    path.write_text(payload, encoding="ascii")
                    process = subprocess.run(
                        [sys.executable, "-m", "src.claimlab.x837p", "validate", str(path)],
                        capture_output=True,
                        text=True,
                    )
                    self.assertEqual(process.returncode, 1)
                    self.assertIn(expected, process.stdout)
                    self.assertEqual(process.stderr, "")
