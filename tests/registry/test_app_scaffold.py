"""Portable checks for the resources Bench will need to load the app."""

from importlib import import_module, resources
from pathlib import Path
import tomllib
import unittest


CODE_ROOT = Path(__file__).resolve().parents[2]


class AppScaffoldTests(unittest.TestCase):
    def test_hooks_declare_the_standalone_open_practice_app(self):
        hooks = import_module("open_practice.hooks")

        self.assertEqual(hooks.app_name, "open_practice")
        self.assertEqual(hooks.app_title, "openPractice")
        self.assertFalse(getattr(hooks, "required_apps", []))

    def test_bench_can_find_declared_module_and_patch_registry(self):
        app_files = resources.files("open_practice")

        self.assertEqual(
            app_files.joinpath("modules.txt").read_text(encoding="utf-8").splitlines(),
            ["Open Practice"],
        )
        import_module("open_practice.open_practice")
        self.assertTrue(app_files.joinpath("patches.txt").is_file())

    def test_build_includes_bench_metadata(self):
        with (CODE_ROOT / "pyproject.toml").open("rb") as config_file:
            config = tomllib.load(config_file)

        self.assertEqual(config["project"]["name"], "open_practice")
        package_files = config["tool"]["setuptools"]["package-data"]["open_practice"]
        self.assertIn("modules.txt", package_files)
        self.assertIn("patches.txt", package_files)
