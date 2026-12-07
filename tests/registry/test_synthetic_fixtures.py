"""Validate the manifest consumed by the standalone registry bench."""

import copy
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from bench_acceptance import FIXTURE_MANIFEST_PATH, load_fixture_manifest


class SyntheticFixtureTests(unittest.TestCase):
    def setUp(self):
        self.manifest = json.loads(FIXTURE_MANIFEST_PATH.read_text(encoding="utf-8"))

    def test_repository_manifest_passes(self):
        self.assertEqual(load_fixture_manifest(FIXTURE_MANIFEST_PATH), self.manifest)

    def test_rejects_invalid_scope_dates_audit_and_dependency_values(self):
        invalid = (
            (("practices", 0, "user"), "synthetic.registrar@example.com", "reserved registry.test"),
            (("practices", 0, "practice"), "unmarked-practice", "opaque synthetic IDs"),
            (("practices", 1, "roster_binding"), self.manifest["practices"][0]["roster_binding"], "distinct"),
            (("practices", 0, "access_token"), "unused-fixture-value", "unexpected fields"),
            (("dates", "birth_date"), "1990-02-31", "valid ISO dates"),
            (("dates", "corrected_birth_date"), "1990-01-14", "chronological order"),
            (("audit", "patient_name"), "Unmarked Patient", "synthetic display names"),
            (("dependencies", "openhr_site"), "https://test.example.com", "opaque synthetic IDs"),
            (("dependencies", "lifetime_overrides", "seed-unknown-lifetime"), {"audit_hold": "absent"},
             "lifetime cases"),
        )
        with TemporaryDirectory() as directory:
            path = Path(directory) / "invalid.json"
            for field_path, value, message in invalid:
                with self.subTest(field=field_path):
                    manifest = copy.deepcopy(self.manifest)
                    parent = manifest
                    for key in field_path[:-1]:
                        parent = parent[key]
                    parent[field_path[-1]] = value
                    path.write_text(json.dumps(manifest), encoding="utf-8")
                    with self.assertRaisesRegex(ValueError, message):
                        load_fixture_manifest(path)

    def test_rejects_duplicate_json_fields(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "duplicate.json"
            path.write_text('{"practices": [], "practices": []}', encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "duplicate fields"):
                load_fixture_manifest(path)
