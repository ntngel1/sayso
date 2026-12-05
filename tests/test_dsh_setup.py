import contextlib
import io
import json
from pathlib import Path
import shlex
import tempfile
import unittest
from unittest import mock

import yaml

from sayso import dsh_setup


class DshInstallTests(unittest.TestCase):

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.repo = (self.root / "repo").resolve()
        (self.repo / ".git").mkdir(parents=True)
        self.sayso = self.root.resolve() / "bin/sayso"
        self.sayso.parent.mkdir()
        self.sayso.write_text("#!/bin/sh\n")
        self.sayso.chmod(0o755)
        self.bundle = self.repo / ".dsh/bundles/sayso-hooks"

    def install(self, version="1.2.3"):
        return dsh_setup.install(self.repo, sayso=str(self.sayso), version=version)

    def hooks(self):
        return json.loads((self.bundle / "hooks.json").read_text())["hooks"]

    def test_install_writes_hooks_for_dsh_tool_names_with_project_guard(self):
        self.install()

        self.assertEqual(sorted(self.hooks()), ["PostToolUse", "PreToolUse", "Stop"])
        guard = self.hooks()["PreToolUse"][0]
        self.assertEqual(guard["matcher"], "write|edit")
        self.assertIn(f"exec {self.sayso} hook guard", guard["hooks"][0]["command"])
        self.assertIn("spec/config.yaml", guard["hooks"][0]["command"])
        self.assertIn("|| exit 0", guard["hooks"][0]["command"])
        self.assertTrue(self.hooks()["PostToolUse"][0]["hooks"][0]["command"].endswith("hook draft --dsh"))
        chat = self.hooks()["PostToolUse"][1]
        self.assertEqual(chat["matcher"], "ask_user_question")
        self.assertTrue(chat["hooks"][0]["command"].endswith("hook chat --dsh"))
        self.assertNotIn("matcher", self.hooks()["Stop"][0])
        self.assertTrue(self.hooks()["Stop"][0]["hooks"][0]["command"].endswith("hook stop --dsh"))

    def test_install_quotes_a_sayso_path_with_spaces(self):
        spaced = self.root.resolve() / "my bin/sayso"
        spaced.parent.mkdir()
        spaced.write_bytes(self.sayso.read_bytes())
        spaced.chmod(0o755)

        dsh_setup.install(self.repo, sayso=str(spaced), version="1.2.3")

        self.assertIn(shlex.quote(str(spaced)), self.hooks()["PreToolUse"][0]["hooks"][0]["command"])

    def test_patch_mounts_the_bridge_on_the_generated_config(self):
        self.install()

        patch = yaml.safe_load((self.bundle / "cordis.patch.yml").read_text())
        row = patch[0]["insert"][0]
        self.assertEqual(row["name"], dsh_setup.BRIDGE)
        self.assertEqual(row["config"]["configPath"], str(self.bundle / "hooks.json"))
        self.assertEqual(row["id"], "sayso-hooks")

    def test_package_pins_the_bridge_to_the_dsh_version(self):
        self.install()

        package = json.loads((self.bundle / "package.json").read_text())

        self.assertEqual(package["dsh"], {"bundle": {"patch": "./cordis.patch.yml"}})
        self.assertEqual(package["dependencies"], {dsh_setup.BRIDGE: "1.2.3"})

    def test_package_without_a_version_leaves_the_bridge_to_the_profile(self):
        self.install(version=None)

        self.assertNotIn("dependencies", json.loads((self.bundle / "package.json").read_text()))

    def test_repeated_install_rewrites_the_same_bundle(self):
        self.install()
        first = {path.name: path.read_bytes() for path in self.bundle.iterdir()}

        self.install()

        self.assertEqual(first, {path.name: path.read_bytes() for path in self.bundle.iterdir()})

    def test_install_requires_a_git_root(self):
        with self.assertRaisesRegex(ValueError, "Не корень git-репозитория"):
            dsh_setup.install(self.root, sayso=str(self.sayso), version="1.2.3")

    def test_main_reports_a_missing_sayso(self):
        with mock.patch.object(dsh_setup.shutil, "which", return_value=None), contextlib.redirect_stderr(io.StringIO()) as error:
            code = dsh_setup.main(["--repo", str(self.repo)])

        self.assertEqual(code, 1)
        self.assertIn("sayso не найден", error.getvalue())
