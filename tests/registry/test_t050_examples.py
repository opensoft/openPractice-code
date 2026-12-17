"""Regression checks for the reviewed examples and their test-only scope."""

from pathlib import Path
import re
import unittest


ROOT = Path(__file__).resolve().parents[2]


class TestControlledExamples(unittest.TestCase):
    def test_synthetic_booking_aliases(self):
        source = (ROOT / "tests/registry/test_session_staffing.py").read_text(encoding="utf-8")
        for name in ("alice", "bob", "carol"):
            self.assertNotIn(f'"{name}"', source)
            self.assertIn(f'"synthetic-{name}"', source)

    def test_source_and_correction_are_public_examples(self):
        bench = (ROOT / "tests/registry/bench_acceptance.py").read_text(encoding="utf-8")
        billing = (ROOT / "src/open_practice/tests/test_billing.py").read_text(encoding="utf-8")
        self.assertIn('SYNTHETIC_CORRECTED_MBI = "1EG4TE5MK72"', bench)
        for text in (bench, billing):
            self.assertIn('SYNTHETIC_ROSTER_MBI = "1EG4TE5MK73"', text)
        for name in ("bench_acceptance.py", "participation_rehearsal.py"):
            self.assertNotIn("9AA0AA0AA", (ROOT / "tests/registry" / name).read_text(encoding="utf-8"))

    def test_repeated_member_does_not_hide_swapped_claims(self):
        from bench_acceptance import SYNTHETIC_ROSTER_MBI, check_colorado_subscribers

        def row(family):
            return ["NM1", "IL", "1", family, "SYNTHETIC", "", "", "", "MI", SYNTHETIC_ROSTER_MBI]

        first = [row("VAXTESTA"), ["CLM", "case-a"]]
        second = [row("VAXTESTB"), ["CLM", "case-b"]]
        expected = {"case-a": ("VAXTESTA", SYNTHETIC_ROSTER_MBI), "case-b": ("VAXTESTB", SYNTHETIC_ROSTER_MBI)}
        check_colorado_subscribers(second + first, expected)
        for bad in ([first[0], second[1], second[0], first[1]], first, first + first + second,
                    first + second + [first[0]], [second[1]] + first):
            with self.assertRaises(AssertionError):
                check_colorado_subscribers(bad, expected)

    def test_phone_display_matches_diagnostics(self):
        for name in ("bench_acceptance.py", "browser_acceptance.py"):
            source = (ROOT / "tests/registry" / name).read_text(encoding="utf-8")
            for suffix in (0, 1):
                self.assertIn(f"202-555-013{suffix}", source)

    def test_valid_provider_examples_use_controlled_stems(self):
        tests = ROOT / "src/open_practice/tests"
        paths = [tests / f"test_{n}.py" for n in ("session_desk", "billing", "onboarding_npi", "novitas_ack")]
        paths += [ROOT / "deploy/practicelab/onboarding_smoke.py",
                  ROOT / "src/open_practice/open_practice/doctype/openpractice_claim_batch/test_openpractice_claim_batch.py"]
        paths += [ROOT / "tests/registry" / n for n in (
            "bench_acceptance.py", "browser_acceptance.py", "participation_rehearsal.py",
        )]
        seen = set()
        for path in paths:
            for value in re.findall(r"(?<![A-Za-z0-9])\d{10}(?!\d)", path.read_text(encoding="utf-8")):
                digits = list(map(int, value))
                total = 24 + sum(digits[1::2]) + sum(sum(map(int, str(2*x))) for x in digits[::2])
                if total % 10 == 0:
                    self.assertRegex(value, r"^90000000[1-5]\d$")
                    seen.add(value)
        self.assertEqual(len(seen), 5)


if __name__ == "__main__":
    unittest.main()
