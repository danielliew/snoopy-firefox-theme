"""Offline run of the release workflow.

A tiny git repo stands in for GitHub. web-ext, the AMO API, and release
downloads are faked, so the tests check ordering and files without signing
or spending Actions minutes.
"""

import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import urllib.request
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import publish

XPI = "snoopy-vertical.xpi"
ZIP = "userChrome.zip"


def git(repo, *args):
    subprocess.check_call(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", "-C", str(repo), *args],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


def signed_xpi(path, version):
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("manifest.json", json.dumps({"version": version}))
        archive.writestr("META-INF/mozilla.sf", "signed")


def xpi_version(blob):
    with zipfile.ZipFile(io.BytesIO(blob)) as archive:
        return json.loads(archive.read("manifest.json"))["version"]


def updates_doc(*versions):
    return {
        "addons": {
            publish.ADDON_ID: {
                "updates": [
                    {"version": version, "update_link": publish.release_asset_url(version)} for version in versions
                ]
            }
        }
    }


class ReleaseHarness:
    """Records gh and npx, and serves the release files they would have uploaded."""

    def __init__(self):
        self.commands = []
        self.releases = {}
        self.latest = None
        self.visible = True
        self.versions_during_sign = None
        self.notes = None

    def handle(self, cmd, env=None):
        argv = list(cmd)
        self.commands.append(argv)
        if argv[0] == "npx":
            return self._npx(argv, env)
        if argv[0] == "gh":
            return self._gh(argv)
        raise AssertionError(argv)

    def _npx(self, argv, env):
        if env:
            secret = env.get("WEB_EXT_API_SECRET", "")
            if secret and secret in " ".join(argv):
                raise AssertionError("web-ext command line contains the API secret")
        if "sign" in argv:
            channel = argv[argv.index("--channel") + 1]
            if channel != "unlisted":
                raise AssertionError(channel)
            version = json.loads((publish.ROOT / "theme" / "manifest.json").read_text())["version"]
            self.versions_during_sign = [
                item["version"] for item in publish.addon_updates(json.loads((publish.ROOT / "updates.json").read_text()))
            ]
            signed_xpi(publish.ROOT / "dist" / "signed" / f"snoopy_vertical-{version}.xpi", version)
        elif "lint" not in argv:
            raise AssertionError(argv)
        return subprocess.CompletedProcess(argv, 0)

    def _gh(self, argv):
        if argv[1:3] == ["release", "view"]:
            return subprocess.CompletedProcess(argv, 0 if argv[3] in self.releases else 1)
        if argv[1:3] == ["release", "create"]:
            tag = argv[3]
            files = {}
            for arg in argv[4:]:
                path = Path(arg)
                if path.name in {XPI, ZIP} and path.is_file():
                    files[path.name] = path.read_bytes()
                if arg == "--notes-file":
                    self.notes = Path(argv[argv.index("--notes-file") + 1]).read_text()
            if self.visible:
                self.releases[tag] = files
                self.latest = tag
            return subprocess.CompletedProcess(argv, 0)
        if argv[1:3] == ["release", "upload"]:
            tag = argv[3]
            self.releases.setdefault(tag, {})
            for arg in argv[4:]:
                path = Path(arg)
                if path.name in {XPI, ZIP} and path.is_file():
                    self.releases[tag][path.name] = path.read_bytes()
            return subprocess.CompletedProcess(argv, 0)
        if argv[1:3] == ["release", "download"]:
            dest = Path(argv[argv.index("--dir") + 1])
            dest.mkdir(parents=True, exist_ok=True)
            (dest / XPI).write_bytes(self.releases[self.latest][XPI])
            return subprocess.CompletedProcess(argv, 0)
        raise AssertionError(argv)

    def try_fetch(self, url, dest, attempts=1, pause=3):
        dest.parent.mkdir(parents=True, exist_ok=True)
        prefix = f"https://github.com/{publish.REPO}/releases/download/"
        if not url.startswith(prefix) or url.count("/") < prefix.count("/") + 1:
            return False
        tag, name = url[len(prefix):].split("/", 1)
        blob = self.releases.get(tag, {}).get(name)
        if blob is None:
            return False
        dest.write_bytes(blob)
        return True


class ReleaseWorkflowTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.origin = Path(self.tmp.name) / "origin.git"
        self.work = Path(self.tmp.name) / "repo"
        subprocess.check_call(
            ["git", "init", "--bare", "-b", "main", str(self.origin)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        subprocess.check_call(
            ["git", "init", "-b", "main", str(self.work)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        git(self.work, "remote", "add", "origin", str(self.origin))
        self.harness = ReleaseHarness()
        self._orig = {
            "ROOT": publish.ROOT,
            "run": publish.run,
            "try_fetch": publish.try_fetch,
            "subprocess_run": publish.subprocess.run,
        }
        publish.ROOT = self.work
        real_run = publish.run

        def run(cmd):
            if cmd[0] in {"gh", "npx"}:
                completed = self.harness.handle(cmd)
                if completed.returncode:
                    raise subprocess.CalledProcessError(completed.returncode, cmd)
                return None
            return real_run(cmd)

        def subprocess_run(cmd, **kwargs):
            argv = list(cmd)
            if argv and argv[0] in {"gh", "npx"}:
                return self.harness.handle(argv, kwargs.get("env"))
            return self._orig["subprocess_run"](cmd, **kwargs)

        publish.run = run
        publish.try_fetch = self.harness.try_fetch
        publish.subprocess.run = subprocess_run
        self.addCleanup(self._restore)
        self._env = {
            "GIT_CONFIG_GLOBAL": os.environ.get("GIT_CONFIG_GLOBAL"),
            "GIT_CONFIG_SYSTEM": os.environ.get("GIT_CONFIG_SYSTEM"),
            "GIT_TERMINAL_PROMPT": os.environ.get("GIT_TERMINAL_PROMPT"),
            "WEB_EXT_API_KEY": os.environ.get("WEB_EXT_API_KEY"),
            "WEB_EXT_API_SECRET": os.environ.get("WEB_EXT_API_SECRET"),
            "RELEASE_NOTES": os.environ.get("RELEASE_NOTES"),
        }
        os.environ["GIT_CONFIG_GLOBAL"] = os.devnull
        os.environ["GIT_CONFIG_SYSTEM"] = os.devnull
        os.environ["GIT_TERMINAL_PROMPT"] = "0"
        os.environ.pop("WEB_EXT_API_KEY", None)
        os.environ.pop("WEB_EXT_API_SECRET", None)
        os.environ.pop("RELEASE_NOTES", None)
        self.addCleanup(self._restore_env)

    def _restore(self):
        publish.ROOT = self._orig["ROOT"]
        publish.run = self._orig["run"]
        publish.try_fetch = self._orig["try_fetch"]
        publish.subprocess.run = self._orig["subprocess_run"]

    def _restore_env(self):
        for name, value in self._env.items():
            if value is None:
                os.environ.pop(name, None)
            else:
                os.environ[name] = value

    def write_project(self, version, updates, css="/* test */\n"):
        theme = self.work / "theme"
        theme.mkdir(parents=True)
        (theme / "manifest.json").write_text(
            json.dumps(
                {
                    "manifest_version": 2,
                    "version": version,
                    "browser_specific_settings": {
                        "gecko": {"id": publish.ADDON_ID, "update_url": publish.UPDATES_URL}
                    },
                }
            )
        )
        (self.work / "updates.json").write_text(json.dumps(updates, indent=2) + "\n")
        chrome = self.work / "userChrome"
        chrome.mkdir()
        (chrome / "userChrome.css").write_text(css)
        (chrome / ".hidden").write_text("skip")
        git(self.work, "add", "theme", "updates.json", "userChrome")
        git(self.work, "commit", "-m", "init")
        git(self.work, "push", "-u", "origin", "main")

    def tag(self, name):
        git(self.work, "tag", name)
        git(self.work, "push", "origin", name)

    def origin_updates(self, rev="origin/main"):
        text = subprocess.check_output(["git", "-C", str(self.work), "show", f"{rev}:updates.json"], text=True)
        return json.loads(text)

    def origin_subjects(self):
        text = subprocess.check_output(["git", "-C", str(self.work), "log", "--format=%s", "origin/main"], text=True)
        return text.splitlines()

    def set_secrets(self):
        os.environ["WEB_EXT_API_KEY"] = "user:1:2"
        os.environ["WEB_EXT_API_SECRET"] = "super-secret-value"

    def test_theme_release_uploads_the_xpi_before_updates_json(self):
        self.write_project("1.18.0", updates_doc("1.6.0"))
        self.tag("v1.6.0")
        self.tag("v1.17.11")
        self.set_secrets()

        publish.publish_theme()

        self.assertNotIn("1.18.0", self.harness.versions_during_sign)
        self.assertEqual(self.harness.notes, "Snoopy Vertical 1.18.0.\n")
        self.assertNotIn("super-secret-value", self.harness.notes)
        release = self.harness.releases["v1.18.0"]
        self.assertEqual(set(release), {XPI, ZIP})
        self.assertEqual(xpi_version(release[XPI]), "1.18.0")
        with zipfile.ZipFile(io.BytesIO(release[ZIP])) as archive:
            self.assertEqual(archive.namelist(), ["userChrome.css"])
        self.assertEqual(
            [item["version"] for item in self.origin_updates()["addons"][publish.ADDON_ID]["updates"]],
            ["1.18.0", "1.6.0"],
        )
        before = self.origin_updates("origin/main~1")
        self.assertEqual(
            [item["version"] for item in before["addons"][publish.ADDON_ID]["updates"]],
            ["1.6.0"],
        )
        self.assertEqual(
            self.origin_subjects(),
            ["Point installed copies at the v1.18.0 theme.", "init"],
        )
        names = subprocess.check_output(
            ["git", "-C", str(self.work), "diff-tree", "--no-commit-id", "--name-only", "-r", "HEAD"],
            text=True,
        )
        self.assertEqual(names.strip(), "updates.json")
        signed = [cmd for cmd in self.harness.commands if "sign" in cmd]
        self.assertEqual(signed[0][signed[0].index("--channel") + 1], "unlisted")
        self.assertTrue(any("lint" in cmd and "--self-hosted" in cmd for cmd in self.harness.commands))

    def test_a_missing_asset_does_not_get_an_update_entry(self):
        self.write_project("1.19.0", updates_doc("1.6.0"))
        self.tag("v1.17.11")
        self.set_secrets()
        self.harness.visible = False

        with self.assertRaises(SystemExit) as caught:
            publish.publish_theme()

        self.assertIn("not downloadable", str(caught.exception))
        self.assertNotIn("1.19.0", self.harness.versions_during_sign)
        versions = [item["version"] for item in self.origin_updates()["addons"][publish.ADDON_ID]["updates"]]
        self.assertEqual(versions, ["1.6.0"])
        self.assertTrue(any(cmd[1:3] == ["release", "create"] for cmd in self.harness.commands))

    def test_an_early_update_entry_is_left_on_main(self):
        self.write_project("1.18.0", updates_doc("1.18.0", "1.6.0"))
        before = (self.work / "updates.json").read_text()
        self.set_secrets()

        with self.assertRaises(SystemExit) as caught:
            publish.publish_theme()

        self.assertIn("already in updates.json", str(caught.exception))
        self.assertIn("Remove that entry", str(caught.exception))
        self.assertEqual((self.work / "updates.json").read_text(), before)
        self.assertEqual(self.harness.commands, [])
        self.assertEqual(self.origin_subjects(), ["init"])

    def test_missing_secrets_stop_before_any_publish(self):
        self.write_project("1.18.0", updates_doc("1.6.0"))
        before = (self.work / "updates.json").read_text()

        with self.assertRaises(SystemExit) as caught:
            publish.publish_theme()

        self.assertIn("gh secret set", str(caught.exception))
        self.assertEqual((self.work / "updates.json").read_text(), before)
        self.assertEqual(self.harness.commands, [])
        self.assertEqual(self.origin_subjects(), ["init"])

    def test_userchrome_release_reuses_the_signed_theme_and_skips_amo(self):
        self.write_project("1.18.0", updates_doc("1.6.0"), css="/* extras */\n")
        self.tag("v1.6.0")
        self.tag("v1.17.11")
        previous = self.work / "previous.xpi"
        signed_xpi(previous, "1.6.0")
        self.harness.releases["v1.17.11"] = {XPI: previous.read_bytes()}
        self.harness.latest = "v1.17.11"
        before = self.origin_updates()

        publish.publish_userchrome()

        self.assertEqual(self.origin_updates(), before)
        self.assertEqual(json.loads((self.work / "theme" / "manifest.json").read_text())["version"], "1.18.0")
        self.assertNotIn("npx", [cmd[0] for cmd in self.harness.commands])
        release = self.harness.releases["v1.17.12"]
        self.assertEqual(xpi_version(release[XPI]), "1.6.0")
        with zipfile.ZipFile(io.BytesIO(release[ZIP])) as archive:
            self.assertEqual(archive.read("userChrome.css"), b"/* extras */\n")
        self.assertIn("signed 1.6.0", self.harness.notes)
        self.assertEqual(self.origin_subjects(), ["init"])

    def test_an_old_userchrome_tag_is_not_signed_as_that_version(self):
        self.write_project("1.17.11", updates_doc("1.6.0"))
        self.tag("v1.17.11")
        old = self.work / "old.xpi"
        signed_xpi(old, "1.6.0")
        self.harness.releases["v1.17.11"] = {XPI: old.read_bytes()}
        self.set_secrets()

        with self.assertRaises(SystemExit) as caught:
            publish.publish_theme()

        self.assertIn("1.6.0", str(caught.exception))
        self.assertNotIn("v1.17.11", self.harness.notes or "")
        self.assertFalse(any("sign" in cmd for cmd in self.harness.commands))
        versions = [item["version"] for item in self.origin_updates()["addons"][publish.ADDON_ID]["updates"]]
        self.assertEqual(versions, ["1.6.0"])

    def test_release_refuses_to_run_off_main(self):
        self.write_project("1.18.0", updates_doc("1.6.0"))
        git(self.work, "checkout", "-b", "side")

        with self.assertRaises(SystemExit) as caught:
            publish.publish_theme()

        self.assertIn("main", str(caught.exception))
        self.assertEqual(self.harness.commands, [])

    def test_update_commit_refuses_any_other_file(self):
        self.write_project("1.18.0", updates_doc("1.6.0"))
        extra = self.work / "mise.toml"
        extra.write_text("unrelated\n")
        git(self.work, "add", "mise.toml")

        with self.assertRaises(SystemExit) as caught:
            publish.commit_updates("Point installed copies at the v1.18.0 theme.")

        self.assertIn("mise.toml", str(caught.exception))
        self.assertEqual(self.origin_subjects(), ["init"])

    def test_workflow_file_is_manual_unlisted_and_free(self):
        text = (ROOT / ".github" / "workflows" / "release.yml").read_text()
        self.assertIn("workflow_dispatch:", text)
        self.assertNotIn("\n  push:", text)
        self.assertNotIn("schedule:", text)
        self.assertIn("runs-on: ubuntu-latest", text)
        self.assertIn("timeout-minutes: 20", text)
        self.assertIn("cancel-in-progress: false", text)
        self.assertIn("contents: write", text)
        self.assertIn("GH_TOKEN: ${{ github.token }}", text)
        self.assertNotIn("id-token:", text)
        self.assertNotIn("macos-", text)
        self.assertIn('test "$GITHUB_REF" = "refs/heads/main"', text)
        self.assertIn("python3 publish.py theme", text)
        self.assertIn("python3 publish.py userchrome", text)
        self.assertIn("WEB_EXT_API_KEY: ${{ secrets.WEB_EXT_API_KEY }}", text)
        self.assertIn("WEB_EXT_API_SECRET: ${{ secrets.WEB_EXT_API_SECRET }}", text)
        userchrome = text.split("Publish userChrome", 1)[1]
        self.assertNotIn("WEB_EXT_API_KEY", userchrome)
        ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text()
        self.assertNotIn("publish.py theme", ci)
        self.assertNotIn("publish.py userchrome", ci)
        self.assertIn("uv run test-release-workflow.py", ci)

    def test_actions_token_authenticates_gh_without_replacing_a_local_one(self):
        saved_actions = os.environ.get("GITHUB_TOKEN")
        saved_gh = os.environ.get("GH_TOKEN")
        try:
            os.environ["GITHUB_TOKEN"] = "actions-token"
            os.environ.pop("GH_TOKEN", None)
            self.assertEqual(publish.command_env()["GH_TOKEN"], "actions-token")
            os.environ["GH_TOKEN"] = "local-token"
            self.assertEqual(publish.command_env()["GH_TOKEN"], "local-token")
        finally:
            if saved_actions is None:
                os.environ.pop("GITHUB_TOKEN", None)
            else:
                os.environ["GITHUB_TOKEN"] = saved_actions
            if saved_gh is None:
                os.environ.pop("GH_TOKEN", None)
            else:
                os.environ["GH_TOKEN"] = saved_gh

    def test_listed_build_and_foreign_hosts_do_not_receive_the_token(self):
        os.environ["WEB_EXT_API_KEY"] = "user:1:2"
        os.environ["WEB_EXT_API_SECRET"] = "super-secret-value"

        def listed(url, token):
            self.assertNotIn("super-secret-value", url)
            self.assertIn("snoopy-vertical%40danielliew", url)
            return {"channel": "listed", "file": {"url": "https://addons.mozilla.org/file.xpi"}}

        original = publish.amo_request
        publish.amo_request = listed
        try:
            with self.assertRaises(SystemExit) as caught:
                publish.download_unlisted_from_amo("1.18.0")
            self.assertIn("listed", str(caught.exception))
        finally:
            publish.amo_request = original

        with self.assertRaises(SystemExit) as caught:
            publish.amo_request("https://example.invalid/collect", "super-secret-value")
        self.assertIn("example.invalid", str(caught.exception))

        request = urllib.request.Request(
            "https://addons.mozilla.org/file.xpi",
            headers={"Authorization": "JWT super-secret-value"},
        )
        handler = publish.AMORedirect()
        off_site = handler.redirect_request(request, None, 302, "Found", {}, "https://cdn.example/file.xpi")
        self.assertIsNone(off_site.get_header("Authorization"))
        on_site = handler.redirect_request(request, None, 302, "Found", {}, "https://addons.mozilla.org/file.xpi")
        self.assertIn("super-secret-value", on_site.get_header("Authorization"))

    def test_usage(self):
        with self.assertRaises(SystemExit):
            publish.main(["publish.py"])
        with self.assertRaises(SystemExit):
            publish.main(["publish.py", "listed"])


if __name__ == "__main__":
    unittest.main()
