"""Run with: python -m unittest discover -s tools -p test_stamp_sdk_version.py"""
import tempfile
import unittest
from pathlib import Path

from stamp_sdk_version import sdk_version, stamp


PIN = "==0.2.*"


class ReleaseSdkVersionTests(unittest.TestCase):
    def test_stable(self):
        self.assertEqual(sdk_version("v0.2.17", PIN), "0.2.17")

    def test_beta(self):
        for tag, version in (("v0.2.0-beta", "0.2.0+b00"),
                             ("v0.2.0-beta.1", "0.2.0+b01"),
                             ("0.2.0-beta.12", "0.2.0+b12")):
            with self.subTest(tag=tag):
                self.assertEqual(sdk_version(tag, PIN), version)

    def test_reject_unparseable_beta(self):
        for suffix in ("", "x", "1.2"):
            with self.subTest(suffix=suffix), self.assertRaises(ValueError):
                sdk_version("v0.2.0-beta." + suffix, PIN)

    def test_reject_wrong_module_series(self):
        for tag in ("v0.1.0-beta.3", "v0.3.0", "v0.2"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                sdk_version(tag, PIN)

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        sdk = self.root / "sdk" / "python"
        self.pyproject = sdk / "pyproject.toml"
        self.init = sdk / "vade_sdk" / "__init__.py"
        self.init.parent.mkdir(parents=True)
        self.pyproject.write_text('[project]\nversion = "0.1.0"\n', encoding="utf-8")
        self.init.write_text('__version__ = "0.1.0"\n', encoding="utf-8")

    def test_stamp_both_inputs(self):
        self.assertEqual(stamp(self.root, "v0.2.0-beta.1", PIN), "0.2.0+b01")
        self.assertEqual(self.pyproject.read_text(encoding="utf-8"),
                         '[project]\nversion = "0.2.0+b01"\n')
        self.assertEqual(self.init.read_text(encoding="utf-8"), '__version__ = "0.2.0+b01"\n')

    def test_both_placeholders_checked_before_either_changes(self):
        for source in ('__version__ = "0.1.9"\n', '__version__ = "0.1.0"\n' * 2):
            self.init.write_text(source, encoding="utf-8")
            before = [p.read_bytes() for p in (self.pyproject, self.init)]
            with self.subTest(source=source), self.assertRaises(ValueError):
                stamp(self.root, "v0.2.0-beta.1", PIN)
            self.assertEqual(before, [p.read_bytes() for p in (self.pyproject, self.init)])
