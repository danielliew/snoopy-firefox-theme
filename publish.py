"""Publish a GitHub release of Snoopy Vertical.

Theme releases sign the unlisted add-on with web-ext and publish
snoopy-vertical.xpi plus userChrome.zip. One commit adds the updates.json
entry, and only after that xpi URL responds. An entry already on main
before the release exists stops the job. userChrome releases reuse the
last signed xpi, skip AMO, and leave the manifest alone.

Listed submission to addons.mozilla.org is intentionally absent: the Peanuts
artwork needs a license from Peanuts Worldwide LLC before it can be offered
on AMO's public catalog.
"""

import base64
import hashlib
import hmac
import json
import os
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
ADDON_ID = "snoopy-vertical@danielliew"
REPO = "danielliew/snoopy-firefox-theme"
UPDATES_URL = f"https://raw.githubusercontent.com/{REPO}/main/updates.json"
XPI_NAME = "snoopy-vertical.xpi"
ZIP_NAME = "userChrome.zip"
WEB_EXT = "web-ext@10.8.0"
USER_AGENT = "snoopy-firefox-theme-release"


def parse_version(value):
    """Firefox manifest version: 1 to 4 dot-separated integers, each 0–65535."""
    text = str(value).strip()
    if text.startswith("v"):
        text = text[1:]
    parts = text.split(".")
    if not 1 <= len(parts) <= 4:
        raise ValueError(f"version must have 1 to 4 components: {value}")
    numbers = []
    for part in parts:
        if not part.isdigit() or (len(part) > 1 and part.startswith("0")):
            raise ValueError(f"version component is not an integer: {value}")
        number = int(part)
        if number > 65535:
            raise ValueError(f"version component is above 65535: {value}")
        numbers.append(number)
    return tuple(numbers)


def format_version(parts):
    return ".".join(str(part) for part in parts)


def padded(value):
    parts = parse_version(value)
    return parts + (0,) * (4 - len(parts))


def cmp_version(left, right):
    pair = (padded(left), padded(right))
    return (pair[0] > pair[1]) - (pair[0] < pair[1])


def tag_versions(tags):
    found = []
    for tag in tags:
        name = tag.removesuffix("^{}")
        if name.startswith("refs/tags/"):
            name = name.removeprefix("refs/tags/")
        try:
            found.append(format_version(parse_version(name)))
        except ValueError:
            continue
    return found


def version_listed(version, versions):
    return any(cmp_version(version, other) == 0 for other in versions)


def bump_patch(version):
    parts = list(parse_version(version))
    parts[-1] += 1
    if parts[-1] > 65535:
        raise ValueError(f"cannot bump {version}")
    return format_version(parts)


def new_theme_release_allowed(manifest_version, tags, update_versions):
    """Return a manifest version that can be signed, then recorded after upload.

    The version must not already be a git tag or an updates.json entry, and it
    must be newer than every entry already there. An early updates.json line
    would send installed copies to a file that is not up yet.
    """
    version = format_version(parse_version(manifest_version))
    if version_listed(version, tag_versions(tags)):
        raise ValueError(
            f"v{version} already exists. A theme release needs a manifest version that is not a git tag. "
            "v1.7.0 through v1.17.11 are taken."
        )
    if version_listed(version, update_versions):
        raise ValueError(
            f"{version} is already in updates.json. Remove that entry. "
            "The release job adds it after snoopy-vertical.xpi is downloadable."
        )
    if update_versions and any(cmp_version(version, other) <= 0 for other in update_versions):
        newest = max(update_versions, key=padded)
        raise ValueError(f"{version} is not newer than {newest} in updates.json")
    return version


def existing_release_action(tag_version, xpi_version, xpi_signed, recorded, xpi_downloadable):
    """What a re-run should do when ``v{tag_version}`` is already a git tag.

    An existing tag whose xpi is an older theme (the userChrome releases
    through v1.17.11 ship the 1.6.0 file) is not a theme release of that tag.
    """
    version = format_version(parse_version(tag_version))
    if xpi_downloadable:
        if not xpi_signed or xpi_version is None or cmp_version(xpi_version, version) != 0:
            shown = xpi_version if xpi_version else "an unsigned file"
            raise ValueError(
                f"v{version} already exists and its xpi is {shown}, so it cannot be published as theme {version}."
            )
        return "already-complete" if recorded else "record-only"
    return "upload-existing-signature"


def choose_userchrome_version(tags, manifest_version, update_versions):
    """Next patch tag that is not an existing tag, the manifest, or an updates.json version."""
    taken = tag_versions(tags)
    if not taken:
        raise ValueError("no existing tags to count from")
    reserved = list(taken)
    reserved.append(format_version(parse_version(manifest_version)))
    reserved.extend(format_version(parse_version(item)) for item in update_versions)
    current = max(taken, key=padded)
    for _ in range(1000):
        current = bump_patch(current)
        if not version_listed(current, reserved):
            return current
    raise ValueError("no free userChrome release version")


def release_download_url(tag, filename):
    return f"https://github.com/{REPO}/releases/download/{tag}/{filename}"


def release_asset_url(version):
    return release_download_url(f"v{format_version(parse_version(version))}", XPI_NAME)


def addon_updates(doc):
    return doc["addons"][ADDON_ID]["updates"]


def ensure_update_entry(doc, version):
    """Prepend the GitHub download for ``version``. Return whether the document changed."""
    version = format_version(parse_version(version))
    link = release_asset_url(version)
    updates = addon_updates(doc)
    for item in updates:
        if cmp_version(item["version"], version) == 0:
            if item.get("update_link") != link:
                raise ValueError(f"updates.json lists {item['version']} with a different link")
            return False
    updates.insert(0, {"version": version, "update_link": link})
    return True


def manifest_problem(data):
    try:
        gecko = data["browser_specific_settings"]["gecko"]
    except (KeyError, TypeError):
        return "manifest is missing browser_specific_settings.gecko"
    if gecko.get("id") != ADDON_ID:
        return f"manifest id is {gecko.get('id')!r}"
    if gecko.get("update_url") != UPDATES_URL:
        return "manifest update_url must stay on the GitHub updates.json"
    try:
        format_version(parse_version(data["version"]))
    except (KeyError, ValueError) as err:
        return f"manifest version: {err}"
    return None


def userchrome_paths(folder):
    paths = []
    for path in sorted(folder.rglob("*")):
        rel = path.relative_to(folder)
        if path.is_file() and not any(part.startswith(".") for part in rel.parts):
            paths.append(rel.as_posix())
    return paths


def b64url_encode(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=")


def b64url_decode(segment):
    pad = "=" * (-len(segment) % 4)
    return base64.urlsafe_b64decode(segment + pad)


def amo_token(key, secret, now=None, jti=None):
    """AMO JWT. The secret is the HMAC key and is not embedded in the token."""
    header = b64url_encode(json.dumps({"alg": "HS256", "typ": "JWT"}, separators=(",", ":")).encode())
    issued = int(time.time() if now is None else now)
    payload = b64url_encode(
        json.dumps(
            {"iss": key, "jti": jti or str(uuid.uuid4()), "iat": issued, "exp": issued + 60},
            separators=(",", ":"),
        ).encode()
    )
    signature = b64url_encode(hmac.new(secret.encode(), header + b"." + payload, hashlib.sha256).digest())
    return (header + b"." + payload + b"." + signature).decode()


def command_env():
    """Give gh the Actions token. A shell that already has GH_TOKEN keeps it."""
    env = os.environ.copy()
    if not env.get("GH_TOKEN") and env.get("GITHUB_TOKEN"):
        env["GH_TOKEN"] = env["GITHUB_TOKEN"]
    return env


def run(cmd):
    print("+", " ".join(cmd), flush=True)
    subprocess.check_call(cmd, cwd=ROOT, env=command_env())


def git(args):
    run(
        [
            "git",
            "-c",
            "user.name=github-actions[bot]",
            "-c",
            "user.email=41898282+github-actions[bot]@users.noreply.github.com",
            *args,
        ]
    )


def require_main_branch():
    branch = subprocess.check_output(["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=ROOT, text=True).strip()
    if branch != "main":
        raise SystemExit("Release runs from main.")


def remote_tags():
    out = subprocess.check_output(["git", "ls-remote", "--tags", "origin"], cwd=ROOT, text=True)
    tags = []
    for line in out.splitlines():
        _sha, ref = line.split()
        if ref.endswith("^{}"):
            continue
        if ref.startswith("refs/tags/"):
            tags.append(ref.removeprefix("refs/tags/"))
    return tags


def load_updates():
    return json.loads((ROOT / "updates.json").read_text())


def update_versions(doc):
    return [item["version"] for item in addon_updates(doc)]


def write_updates(doc):
    (ROOT / "updates.json").write_text(json.dumps(doc, indent=2) + "\n")


def read_theme_version():
    data = json.loads((ROOT / "theme" / "manifest.json").read_text())
    problem = manifest_problem(data)
    if problem:
        raise SystemExit(problem)
    return format_version(parse_version(data["version"]))


def commit_updates(message):
    git(["add", "--", "updates.json"])
    cached = subprocess.check_output(["git", "diff", "--cached", "--name-only"], cwd=ROOT, text=True).split()
    if cached != ["updates.json"]:
        raise SystemExit(f"refusing to commit {cached or 'nothing'}")
    git(["commit", "-m", message])
    git(["pull", "--rebase", "origin", "main"])
    git(["push", "origin", "main"])


def release_notes(kind, version, signed_version=None):
    provided = os.environ.get("RELEASE_NOTES", "").strip()
    if provided:
        return provided if provided.endswith("\n") else provided + "\n"
    if kind == "theme":
        return f"Snoopy Vertical {version}.\n"
    return f"userChrome extras. The theme file is the signed {signed_version} build.\n"


def try_fetch(url, dest, attempts=1, pause=3):
    dest.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(attempts):
        try:
            request = urllib.request.Request(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "application/octet-stream"},
            )
            with urllib.request.urlopen(request, timeout=30) as response:
                dest.write_bytes(response.read())
            return dest.stat().st_size > 0
        except (urllib.error.URLError, OSError):
            if attempt + 1 == attempts:
                return False
            time.sleep(pause)
    return False


def xpi_info(path):
    with zipfile.ZipFile(path) as archive:
        names = archive.namelist()
        signed = any(name.startswith("META-INF/") for name in names)
        manifest = json.loads(archive.read("manifest.json"))
    return format_version(parse_version(manifest["version"])), signed


def write_userchrome_zip(dest):
    folder = ROOT / "userChrome"
    dest.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as archive:
        for rel in userchrome_paths(folder):
            archive.write(folder / rel, rel)


def stage_release(xpi):
    release = ROOT / "dist" / "release"
    shutil.rmtree(release, ignore_errors=True)
    release.mkdir(parents=True)
    staged = release / XPI_NAME
    shutil.copy(xpi, staged)
    zip_path = release / ZIP_NAME
    write_userchrome_zip(zip_path)
    return staged, zip_path


def require_amo_secrets():
    key = os.environ.get("WEB_EXT_API_KEY", "")
    secret = os.environ.get("WEB_EXT_API_SECRET", "")
    if not key or not secret:
        raise SystemExit(
            "Set the Actions secrets WEB_EXT_API_KEY and WEB_EXT_API_SECRET "
            "(`gh secret set` prompts for the value). They stay out of the repo, the workflow, and the logs."
        )
    return key, secret


def amo_request(url, token):
    host = urllib.parse.urlparse(url).hostname or ""
    if host != "addons.mozilla.org":
        raise SystemExit(f"refusing to send the AMO token to {host}")
    request = urllib.request.Request(url, headers={"Authorization": f"JWT {token}", "User-Agent": USER_AGENT})
    try:
        with urllib.request.urlopen(request, timeout=60) as response:
            return json.load(response)
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise SystemExit(f"AMO lookup failed with HTTP {err.code}") from None


def mozilla_host(url):
    host = urllib.parse.urlparse(url).hostname or ""
    return host == "addons.mozilla.org" or host.endswith(".mozilla.org")


class AMORedirect(urllib.request.HTTPRedirectHandler):
    """Follow AMO downloads, and drop the API token when the redirect leaves Mozilla."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        redirected = super().redirect_request(req, fp, code, msg, headers, newurl)
        if redirected is not None and not mozilla_host(newurl):
            redirected.remove_header("Authorization")
        return redirected


def fetch_amo_file(url, dest, token):
    """Download an AMO file. The API token is sent only to addons.mozilla.org."""
    if not mozilla_host(url):
        return try_fetch(url, dest, attempts=3)

    request = urllib.request.Request(
        url,
        headers={
            "Authorization": f"JWT {token}",
            "User-Agent": USER_AGENT,
            "Accept": "application/octet-stream",
        },
    )
    try:
        with urllib.request.build_opener(AMORedirect).open(request, timeout=60) as response:
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(response.read())
        return dest.stat().st_size > 0
    except (urllib.error.URLError, OSError):
        return False


def download_unlisted_from_amo(version):
    """Download an unlisted xpi AMO has already signed. Return None if AMO has no such version."""
    key, secret = require_amo_secrets()
    token = amo_token(key, secret)
    addon = urllib.parse.quote(ADDON_ID, safe="")
    data = amo_request(f"https://addons.mozilla.org/api/v5/addons/addon/{addon}/versions/{version}/", token)
    if data is None:
        return None
    channel = data.get("channel")
    if channel != "unlisted":
        raise SystemExit(f"AMO has {version} on the {channel} channel. The GitHub file has to be the unlisted build.")
    file_url = data["file"]["url"]
    dest = ROOT / "dist" / "signed" / f"amo-{version}.xpi"
    if not try_fetch(file_url, dest, attempts=2) and not fetch_amo_file(file_url, dest, token):
        raise SystemExit(f"AMO returned {version} but the xpi URL is not downloadable")
    got, signed = xpi_info(dest)
    if got != version or not signed:
        raise SystemExit(f"AMO file for {version} is theme {got}, signed={signed}")
    return dest


def sign_unlisted():
    key, secret = require_amo_secrets()
    env = os.environ.copy()
    env["WEB_EXT_API_KEY"] = key
    env["WEB_EXT_API_SECRET"] = secret
    env["WEB_EXT_NO_INPUT"] = "true"
    cmd = [
        "npx",
        "-y",
        WEB_EXT,
        "sign",
        "--source-dir",
        "theme",
        "--channel",
        "unlisted",
        "--artifacts-dir",
        "dist/signed",
        "--approval-timeout",
        "600000",
        "--timeout",
        "300000",
    ]
    print("+", " ".join(cmd), flush=True)
    completed = subprocess.run(cmd, cwd=ROOT, env=env)
    return completed.returncode == 0


def lint_theme():
    run(["npx", "-y", WEB_EXT, "lint", "--source-dir", "theme", "--self-hosted"])


def local_signed_xpi(version):
    directory = ROOT / "dist" / "signed"
    if not directory.exists():
        return None
    for path in sorted(directory.glob("*.xpi")):
        try:
            got, signed = xpi_info(path)
        except (zipfile.BadZipFile, KeyError, ValueError, json.JSONDecodeError):
            continue
        if signed and cmp_version(got, version) == 0:
            return path
    return None


def sign_or_download(version):
    directory = ROOT / "dist" / "signed"
    directory.mkdir(parents=True, exist_ok=True)
    if not sign_unlisted():
        print("web-ext sign did not finish; looking up an unlisted build AMO may already have.")
    found = local_signed_xpi(version)
    if found:
        return found
    downloaded = download_unlisted_from_amo(version)
    if downloaded:
        return downloaded
    raise SystemExit(
        f"No signed unlisted xpi for {version}. "
        "If AMO has already signed it, bump theme/manifest.json to a version AMO has not signed."
    )


def release_exists(tag):
    completed = subprocess.run(
        ["gh", "release", "view", tag],
        cwd=ROOT,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return completed.returncode == 0


def publish_github_release(tag, xpi, notes):
    staged_xpi, zip_path = stage_release(xpi)
    notes_path = ROOT / "dist" / "release-notes.txt"
    notes_path.write_text(notes)
    xpi_url = release_download_url(tag, XPI_NAME)
    zip_url = release_download_url(tag, ZIP_NAME)
    if release_exists(tag):
        if not try_fetch(xpi_url, ROOT / "dist" / "check" / XPI_NAME):
            run(["gh", "release", "upload", tag, str(staged_xpi), "--clobber"])
        if not try_fetch(zip_url, ROOT / "dist" / "check" / ZIP_NAME):
            run(["gh", "release", "upload", tag, str(zip_path), "--clobber"])
        return
    run(
        [
            "gh",
            "release",
            "create",
            tag,
            str(staged_xpi),
            str(zip_path),
            "--title",
            tag,
            "--notes-file",
            str(notes_path),
        ]
    )


def verify_release(tag, expected_version):
    xpi = ROOT / "dist" / "verify" / XPI_NAME
    zip_path = ROOT / "dist" / "verify" / ZIP_NAME
    if not try_fetch(release_download_url(tag, XPI_NAME), xpi, attempts=30):
        raise SystemExit(f"{tag} xpi is not downloadable. updates.json was not pointed at it.")
    if not try_fetch(release_download_url(tag, ZIP_NAME), zip_path, attempts=30):
        raise SystemExit(f"{tag} userChrome.zip is not downloadable. updates.json was not changed.")
    got, signed = xpi_info(xpi)
    if not signed or cmp_version(got, expected_version) != 0:
        raise SystemExit(f"{tag} xpi is theme {got}, signed={signed}. updates.json was not changed.")
    with zipfile.ZipFile(zip_path) as archive:
        if "userChrome.css" not in archive.namelist():
            raise SystemExit(f"{tag} userChrome.zip has no userChrome.css. updates.json was not changed.")


def record_update(version):
    doc = load_updates()
    try:
        changed = ensure_update_entry(doc, version)
    except ValueError as err:
        fail(err)
    if not changed:
        print(f"updates.json already points at {release_asset_url(version)}")
        return
    write_updates(doc)
    commit_updates(f"Point installed copies at the v{version} theme.")


def fail(err):
    raise SystemExit(str(err)) from None


def complete_existing_tag(tag, version):
    """Finish a tag this workflow already started. Refuse tags whose xpi is an older theme."""
    probe = ROOT / "dist" / "check" / XPI_NAME
    downloadable = try_fetch(release_download_url(tag, XPI_NAME), probe, attempts=5)
    recorded = version_listed(version, update_versions(load_updates()))
    try:
        if downloadable:
            got, signed = xpi_info(probe)
            action = existing_release_action(version, got, signed, recorded, True)
            xpi = probe
        else:
            action = existing_release_action(version, None, False, recorded, False)
            xpi = None
    except ValueError as err:
        fail(err)
    if action == "upload-existing-signature":
        xpi = download_unlisted_from_amo(version)
        if xpi is None:
            raise SystemExit(
                f"{tag} already exists and AMO has no unlisted {version} build. "
                "A theme release needs a manifest version that is not already a git tag. "
                "v1.7.0 through v1.17.11 are taken. updates.json was not changed."
            )
    publish_github_release(tag, xpi, release_notes("theme", version))
    verify_release(tag, version)
    record_update(version)
    print(f"{tag} is published.")


def publish_theme():
    require_main_branch()
    version = read_theme_version()
    if version_listed(version, tag_versions(remote_tags())):
        complete_existing_tag(f"v{version}", version)
        return
    try:
        version = new_theme_release_allowed(version, remote_tags(), update_versions(load_updates()))
    except ValueError as err:
        fail(err)
    require_amo_secrets()
    lint_theme()
    xpi = sign_or_download(version)
    tag = f"v{version}"
    publish_github_release(tag, xpi, release_notes("theme", version))
    verify_release(tag, version)
    record_update(version)
    print(f"published {tag}")


def download_latest_xpi():
    dest = ROOT / "dist" / "reuse"
    dest.mkdir(parents=True, exist_ok=True)
    run(["gh", "release", "download", "--pattern", XPI_NAME, "--dir", str(dest), "--clobber"])
    path = dest / XPI_NAME
    if not path.exists():
        raise SystemExit("latest release has no snoopy-vertical.xpi")
    return path


def publish_userchrome():
    require_main_branch()
    manifest_version = read_theme_version()
    try:
        version = choose_userchrome_version(remote_tags(), manifest_version, update_versions(load_updates()))
    except ValueError as err:
        fail(err)
    reused = download_latest_xpi()
    reused_version, signed = xpi_info(reused)
    if not signed:
        raise SystemExit("latest release xpi is not Mozilla-signed")
    tag = f"v{version}"
    publish_github_release(tag, reused, release_notes("userchrome", version, reused_version))
    verify_release(tag, reused_version)
    print(f"published {tag} with userChrome.zip and signed theme {reused_version}")


def main(argv):
    if len(argv) != 2 or argv[1] not in {"theme", "userchrome"}:
        raise SystemExit("usage: publish.py theme|userchrome")
    if argv[1] == "theme":
        publish_theme()
    else:
        publish_userchrome()


if __name__ == "__main__":
    main(sys.argv)
