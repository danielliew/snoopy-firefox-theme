"""Version rules for GitHub releases. No network, no AMO, no secrets."""

import inspect
import json
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import publish

TAKEN_TAGS = ["v1.6.0", "v1.6.1"]
TAKEN_TAGS += [f"v1.{minor}.0" for minor in range(7, 18)]
TAKEN_TAGS += [f"v1.17.{patch}" for patch in range(1, 12)]


class VersionRulesTest(unittest.TestCase):
    def test_numeric_order(self):
        self.assertGreater(publish.cmp_version("1.18.0", "1.6.0"), 0)
        self.assertGreater(publish.cmp_version("1.10.0", "1.9.0"), 0)
        self.assertEqual(publish.cmp_version("1.6", "1.6.0"), 0)

    def test_rejects_unusable_versions(self):
        for bad in ["", "1.18.0-beta", "1.18.0.0.1", "01.2.3", "1.65536", "v"]:
            with self.assertRaises(ValueError):
                publish.parse_version(bad)

    def test_taken_tags_cannot_be_signed_again(self):
        updates = ["1.6.0", "1.5.0", "1.4.2", "1.4.1"]
        for tag in TAKEN_TAGS:
            with self.assertRaises(ValueError):
                publish.new_theme_release_allowed(tag[1:], TAKEN_TAGS, updates)

    def test_an_early_update_entry_is_refused(self):
        with self.assertRaises(ValueError) as caught:
            publish.new_theme_release_allowed("1.18.0", TAKEN_TAGS, ["1.18.0", "1.6.0", "1.5.0"])
        self.assertIn("already in updates.json", str(caught.exception))

    def test_new_theme_version_is_recorded_after_upload(self):
        version = publish.new_theme_release_allowed("1.19.0", TAKEN_TAGS, ["1.6.0"])
        self.assertEqual(version, "1.19.0")

    def test_theme_version_must_be_newer_than_updates(self):
        with self.assertRaises(ValueError):
            publish.new_theme_release_allowed("1.5.0", [], ["1.6.0"])

    def test_old_userchrome_tag_is_not_a_theme_release(self):
        with self.assertRaises(ValueError):
            publish.existing_release_action("1.17.11", "1.6.0", True, False, True)

    def test_finished_theme_release_is_left_alone(self):
        action = publish.existing_release_action("1.6.0", "1.6.0", True, True, True)
        self.assertEqual(action, "already-complete")

    def test_signed_file_without_an_update_entry_is_recorded(self):
        action = publish.existing_release_action("1.18.0", "1.18.0", True, False, True)
        self.assertEqual(action, "record-only")

    def test_missing_file_on_an_existing_tag_does_not_sign_again(self):
        action = publish.existing_release_action("1.18.0", None, False, False, False)
        self.assertEqual(action, "upload-existing-signature")

    def test_userchrome_tag_before_the_unreleased_theme(self):
        got = publish.choose_userchrome_version(TAKEN_TAGS, "1.18.0", ["1.18.0", "1.6.0"])
        self.assertEqual(got, "1.17.12")

    def test_userchrome_tag_after_the_theme_tag(self):
        tags = TAKEN_TAGS + ["v1.18.0"]
        got = publish.choose_userchrome_version(tags, "1.18.0", ["1.18.0", "1.6.0"])
        self.assertEqual(got, "1.18.1")

    def test_successive_userchrome_tags_stay_clear(self):
        tags = ["v1.17.11"]
        manifest = "1.18.0"
        updates = ["1.18.0", "1.6.0"]
        for _ in range(5):
            version = publish.choose_userchrome_version(tags, manifest, updates)
            self.assertNotIn("v" + version, tags)
            self.assertNotEqual(version, manifest)
            self.assertFalse(publish.version_listed(version, updates))
            tags.append("v" + version)

    def test_update_entry_is_prepended_once_and_points_at_the_release(self):
        doc = {
            "addons": {
                publish.ADDON_ID: {
                    "updates": [
                        {"version": "1.6.0", "update_link": "https://example.invalid/1.6.0.xpi"}
                    ]
                }
            }
        }
        self.assertTrue(publish.ensure_update_entry(doc, "1.18.0"))
        entry = doc["addons"][publish.ADDON_ID]["updates"][0]
        self.assertEqual(entry["version"], "1.18.0")
        self.assertEqual(entry["update_link"], publish.release_asset_url("1.18.0"))
        self.assertIn("/releases/download/v1.18.0/snoopy-vertical.xpi", entry["update_link"])
        self.assertFalse(publish.ensure_update_entry(doc, "1.18.0"))
        self.assertEqual(len(doc["addons"][publish.ADDON_ID]["updates"]), 2)

    def test_a_different_update_link_is_rejected(self):
        doc = {
            "addons": {
                publish.ADDON_ID: {
                    "updates": [{"version": "1.18.0", "update_link": "https://example.invalid/wrong.xpi"}]
                }
            }
        }
        with self.assertRaises(ValueError):
            publish.ensure_update_entry(doc, "1.18.0")

    def test_manifest_keeps_the_github_update_url(self):
        data = json.loads((ROOT / "theme" / "manifest.json").read_text())
        self.assertIsNone(publish.manifest_problem(data))
        data["browser_specific_settings"]["gecko"].pop("update_url")
        self.assertIsNotNone(publish.manifest_problem(data))

    def test_userchrome_paths_skip_dotfiles(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            (folder / "userChrome.css").write_text("ok")
            (folder / ".hidden").write_text("no")
            nested = folder / ".git"
            nested.mkdir()
            (nested / "config").write_text("no")
            self.assertEqual(publish.userchrome_paths(folder), ["userChrome.css"])

    def test_xpi_info_requires_a_signature(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "theme.xpi"
            with zipfile.ZipFile(path, "w") as archive:
                archive.writestr("manifest.json", json.dumps({"version": "1.18.0"}))
            version, signed = publish.xpi_info(path)
            self.assertEqual(version, "1.18.0")
            self.assertFalse(signed)
            with zipfile.ZipFile(path, "a") as archive:
                archive.writestr("META-INF/mozilla.sf", "signed")
            version, signed = publish.xpi_info(path)
            self.assertTrue(signed)

    def test_amo_token_stays_on_mozilla_hosts(self):
        self.assertTrue(publish.mozilla_host("https://addons.mozilla.org/api/v5/addons/addon/x/"))
        self.assertFalse(publish.mozilla_host("https://example.invalid/file.xpi"))

    def test_amo_token_keeps_the_secret_out_of_the_token(self):
        secret = "super-secret-value"
        token = publish.amo_token("user:123:456", secret, now=1_700_000_000, jti="abc")
        self.assertEqual(len(token.split(".")), 3)
        self.assertNotIn(secret, token)
        header = json.loads(publish.b64url_decode(token.split(".")[0]))
        self.assertEqual(header["alg"], "HS256")

    def test_signing_command_is_unlisted_and_userchrome_does_not_call_amo(self):
        signing = inspect.getsource(publish.sign_unlisted)
        self.assertIn('"unlisted"', signing)
        self.assertNotIn('"listed"', signing)
        userchrome = inspect.getsource(publish.publish_userchrome)
        self.assertNotIn("sign_unlisted", userchrome)
        self.assertNotIn("web-ext", userchrome)
        self.assertNotIn("WEB_EXT", userchrome)
        self.assertNotIn("updates.json", userchrome)

    def test_workflow_stays_on_the_free_unlisted_path(self):
        text = (ROOT / ".github" / "workflows" / "release.yml").read_text()
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("schedule:", text)
        self.assertNotIn("\n  push:", text)
        self.assertNotIn("macos-", text)
        self.assertNotIn("ubuntu-slim", text)
        self.assertNotIn("larger", text)
        self.assertIn("runs-on: ubuntu-latest", text)
        self.assertIn("timeout-minutes: 20", text)
        self.assertNotIn("--channel listed", text)
        self.assertNotIn("channel: listed", text)
        userchrome = text.split("Publish userChrome", 1)[1]
        self.assertNotIn("WEB_EXT_API_KEY", userchrome)
        theme = text.split("Publish theme", 1)[1].split("Publish userChrome", 1)[0]
        self.assertIn("secrets.WEB_EXT_API_KEY", theme)
        self.assertIn("secrets.WEB_EXT_API_SECRET", theme)


if __name__ == "__main__":
    unittest.main()
