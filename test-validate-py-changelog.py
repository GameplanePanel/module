"""Tests for the release notes in changelog.yaml.

An official module fails without a note for its current version, and `--pin`
writes the note of an image refresh. No network is needed: the registry lookup
is replaced.
"""

from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import yaml

import validate

OLD = "sha256:" + "a" * 64
NEW = "sha256:" + "b" * 64

CHANGELOG = """\
# A comment that must survive.
apiVersion: gameplane.local/module-changelog/v1
releases:
  - version: 1.2.3
    notes: |
      The first note.
"""


def _module(root, version="1.2.3", changelog=CHANGELOG, enforced=True):
    module_dir = Path(root) / "demo"
    module_dir.mkdir()
    (module_dir / "module.yaml").write_text(f"name: demo\nversion: {version}\n", encoding="utf-8")
    (module_dir / "template.yaml").write_text(
        "spec:\n"
        f"  version: {version}\n"
        f"  image: example/game:1@{OLD}\n"
        "  versions:\n"
        "    - id: stable\n"
        f"      image: example/game:1@{OLD}\n"
        "    - id: old\n"
        f"      image: example/game:0@{OLD}\n",
        encoding="utf-8",
    )
    if changelog is not None:
        (module_dir / "changelog.yaml").write_bytes(changelog.encode("utf-8"))
    if enforced:
        (module_dir / ".layout-enforced").touch()
    return module_dir


class ReleaseNoteTest(unittest.TestCase):
    def _findings(self, **kwargs):
        with tempfile.TemporaryDirectory() as tmp:
            return validate.rule_release_note(_module(tmp, **kwargs))

    def _assert_missing(self, findings, version="1.2.3"):
        self.assertEqual([f.rule for f in findings], ["release-note-missing"])
        self.assertEqual(findings[0].level, validate.ERROR)
        self.assertIn(f"demo {version}", str(findings[0]))

    def test_note_for_the_current_version_passes(self):
        self.assertEqual(self._findings(), [])

    def test_new_version_without_a_note_fails(self):
        self._assert_missing(self._findings(version="1.3.0"), "1.3.0")

    def test_missing_file_fails(self):
        self._assert_missing(self._findings(changelog=None))

    def test_empty_note_fails(self):
        self._assert_missing(self._findings(changelog='releases:\n  - version: 1.2.3\n    notes: ""\n'))

    def test_unreadable_files_fail(self):
        for text in ("releases: [", "", "releases:\n", "releases:\n  - text\n"):
            with self.subTest(text=text):
                self._assert_missing(self._findings(changelog=text))

    def test_module_outside_the_layout_rule_is_exempt(self):
        self.assertEqual(self._findings(changelog=None, enforced=False), [])


class PinNoteTest(unittest.TestCase):
    def _pin(self, module_dir, digests):
        def resolve(ref):
            return {"ok": True, "digest": digests.get(ref, OLD)}

        with patch.object(validate, "resolve_digest", resolve), redirect_stdout(StringIO()):
            return validate.pin_templates([module_dir])

    def test_refresh_writes_an_ordinary_note(self):
        with tempfile.TemporaryDirectory() as tmp:
            module_dir = _module(tmp)
            code = self._pin(module_dir, {"example/game:1": NEW})
            text = (module_dir / "changelog.yaml").read_text(encoding="utf-8")
            self.assertEqual(validate.rule_release_note(module_dir), [])
        self.assertEqual(code, 0)
        first, second = yaml.safe_load(text)["releases"]
        self.assertEqual(first["version"], "1.2.4")
        self.assertNotIn("important", first)
        # The image used twice is named once; the one that did not move is not.
        self.assertEqual(first["notes"], "Refreshed the game server image:\n\n- `example/game:1`\n")
        self.assertEqual(second["version"], "1.2.3")
        self.assertTrue(text.startswith("# A comment that must survive.\n"))

    def test_nothing_moved_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            module_dir = _module(tmp)
            self._pin(module_dir, {})
            text = (module_dir / "changelog.yaml").read_text(encoding="utf-8")
        self.assertEqual(text, CHANGELOG)

    def test_line_endings_are_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            module_dir = _module(tmp, changelog=CHANGELOG.replace("\n", "\r\n"))
            self._pin(module_dir, {"example/game:1": NEW, "example/game:0": NEW})
            data = (module_dir / "changelog.yaml").read_bytes()
        self.assertEqual(data.count(b"\n"), data.count(b"\r\n"))
        self.assertIn(b"images:", data)

    def test_changelog_without_releases_pins_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            module_dir = _module(tmp, changelog="apiVersion: x\n")
            code = self._pin(module_dir, {"example/game:1": NEW})
            template = (module_dir / "template.yaml").read_text(encoding="utf-8")
        self.assertEqual(code, 1)
        self.assertNotIn(NEW, template)


if __name__ == "__main__":
    unittest.main()
