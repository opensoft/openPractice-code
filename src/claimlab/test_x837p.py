import json
import pathlib
import re
import subprocess
import sys
import tempfile
import unittest

from src.claimlab import x837p
from src.claimlab.synthetic import DEMO_MEMBER_IDS, MEMBER_COUNT, TEST_SUBSCRIBERS


FIX = pathlib.Path(__file__).parent / "fixtures" / "sample_claim.json"


def _built():
    return x837p.build(json.loads(FIX.read_text()))


class X837PTests(unittest.TestCase):
    def test_build_validates(self):
        self.assertEqual(x837p.validate(_built()), [])

    def test_cli_sample_uses_a_local_demo_subscriber(self):
        fixture = json.loads(FIX.read_text())
        patient = fixture["claims"][0]["patient"]
        self.assertTrue(patient["member_id"] in DEMO_MEMBER_IDS)
        self.assertTrue(all(patient[key] == value for key, value in TEST_SUBSCRIBERS[patient["member_id"]].items()))
        self.assertIn("EXAMPLE", patient["address"].upper())
        self.assertIn("EXAMPLE", fixture["billing_provider"]["address"].upper())
        self.assertIn("TEST", fixture["submitter"]["contact"].upper())
        segments = x837p.parse(x837p.build(fixture))
        self.assertEqual(segments[0][15], "T")
        subscriber, = [row for row in segments if row[:2] == ["NM1", "IL"]]
        self.assertTrue(subscriber[9] == patient["member_id"])
        self.assertTrue(subscriber[4].startswith("DEMO-"))

    def test_sandbox_members_have_demo_names_and_synthetic_ids(self):
        self.assertEqual(len(TEST_SUBSCRIBERS), MEMBER_COUNT)
        for member, patient in TEST_SUBSCRIBERS.items():
            self.assertTrue(re.fullmatch(r"SYNTH[0-9]{5}", member))
            self.assertTrue(patient["last"].startswith("DEMO"))
            self.assertRegex(patient["first"], r"^DEMO-[A-Z]+$")

    def test_diff_detects_change(self):
        base = _built()
        changed = base.replace("NM1*IL*1*DEMO*", "NM1*IL*1*DEMO-EDIT*")
        self.assertEqual(x837p.diff(base, changed), ["seg 15 NM103: 'DEMO' -> 'DEMO-EDIT'"])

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
