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


class CoordinatedReleaseTests(unittest.TestCase):
    SOURCE = '''[project]
name = "echo-module"
version = "1.0.0"
dependencies = ["vade-sdk==0.2.*"]

[project.optional-dependencies]
core = ["vade-sdk[core]"]
'''

    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.project = self.root / "pyproject.toml"
        self.project.write_text(self.SOURCE, encoding="utf-8")

    def test_only_the_approved_pair_is_staged(self):
        from stamp_sdk_version import release_pin, stage_module
        self.assertEqual(release_pin("v0.2.0-beta.1"), PIN)
        self.assertEqual(release_pin("v0.8.0-beta"), "==0.8.*")
        self.assertEqual(release_pin("v0.8.0-beta.1"), "==0.8.*")
        for reserved in ("v0.8.0", "v0.8.0-beta.2", "v0.8.1-beta", "v0.3.0"):
            with self.subTest(tag=reserved), self.assertRaises(ValueError):
                release_pin(reserved)
        stage_module(self.root, "v0.2.0-beta.1", "echo", "0.2.0+b01")
        self.assertEqual(self.project.read_text(encoding="utf-8"), self.SOURCE)
        stage_module(self.root, "v0.8.0-beta", "echo", "0.8.0+b00")
        self.assertEqual(self.project.read_text(encoding="utf-8"),
                         self.SOURCE.replace("==0.2.*", "==0.8.0+b00")
                         .replace('version = "1.0.0"', 'version = "1.0.0+sdk080b00"'))

    def test_unknown_module_source_or_sdk_must_not_get_relabelled(self):
        from stamp_sdk_version import stage_module
        for module, sdk, contents in (
            ("echo", "0.2.0+b01", self.SOURCE),
            ("scheduler", "0.8.0+b00", self.SOURCE.replace("echo", "scheduler")),
            ("fs", "0.8.0+b00", self.SOURCE),
            ("echo", "0.8.0+b00", self.SOURCE.replace("1.0.0", "1.0.1")),
            ("echo", "0.8.0+b00", self.SOURCE.replace("==0.2.*", ">=0.2")),
            ("echo", "0.8.0+b00", self.SOURCE.replace("vade-sdk[core]", "other")),
        ):
            with self.subTest(module=module, sdk=sdk, contents=contents):
                self.project.write_text(contents, encoding="utf-8")
                with self.assertRaises(ValueError):
                    stage_module(self.root, "v0.8.0-beta", module, sdk)
                self.assertEqual(self.project.read_text(encoding="utf-8"), contents)

    def test_old_release_tag_need_not_contain_the_helper(self):
        import subprocess
        import sys
        helper = Path(__file__).with_name("stamp_sdk_version.py").resolve()
        sdk = self.root / "sdk" / "python"
        (sdk / "vade_sdk").mkdir(parents=True)
        (sdk / "pyproject.toml").write_text('[project]\nversion = "0.1.0"\n', encoding="utf-8")
        (sdk / "vade_sdk" / "__init__.py").write_text('__version__ = "0.1.0"\n', encoding="utf-8")
        self.assertFalse((self.root / "tools" / helper.name).exists())
        cmd = [sys.executable, str(helper)]
        pin = subprocess.check_output([*cmd, "--pin", "v0.2.0-beta.1"], cwd=self.root, text=True)
        actual = subprocess.check_output([*cmd, "v0.2.0-beta.1", pin.strip()], cwd=self.root, text=True)
        self.assertEqual(actual.strip(), "0.2.0+b01")
        self.assertIn("0.2.0+b01", (sdk / "pyproject.toml").read_text(encoding="utf-8"))
        self.assertIn("0.2.0+b01", (sdk / "vade_sdk" / "__init__.py").read_text(encoding="utf-8"))

    def test_workflow_separates_pinned_helpers_from_tag_sources(self):
        workflow = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "release.yml"
        text = workflow.read_text(encoding="utf-8")
        self.assertEqual(text.count('ref: ${{ github.workflow_sha }}'), 3)
        self.assertEqual(text.count('sparse-checkout: tools/stamp_sdk_version.py'), 3)
        self.assertEqual(text.count('ref: refs/tags/${{ env.RELEASE_TAG }}'), 3)
        self.assertEqual(text.count('python "$STAMP_HELPER" --pin "$RELEASE_TAG"'), 2)
        self.assertNotIn('python tools/stamp_sdk_version.py', text)
        self.assertIn('--stage-module "$RELEASE_TAG" "${{ matrix.module }}" --disposable-clone', text)
