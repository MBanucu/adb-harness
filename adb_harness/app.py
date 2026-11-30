"""The screenstream app as something on the device: its package, and its APK.

A capture is now a thin host edge over screenstream's run helper, and the helper
pins the app by SHA-256: it refuses to record a build whose file is not the one
the run named. So this module is the pin - the release version, the release
checksum, and a cached copy of the APK that `gh release download` fills once.
"""

import hashlib
import os
import re
import subprocess
import tempfile
from dataclasses import dataclass

from .errors import SourceUnavailable

PACKAGE = "io.github.mbanucu.screenstream.app"
ACTIVITY = PACKAGE + "/io.github.mbanucu.screenstream.ScreenStreamActivity"
STATUS = "/sdcard/Android/data/%s/files/screenstream.txt" % PACKAGE
#: The repository whose releases carry the app, with a checksum beside the APK.
RELEASE_REPO = "MBanucu/screenstream"

#: The app this package records with. A different file is a different program:
#: `screenstream_client.run.Run` checks the file's SHA before installing it, and
#: the installed `versionName` after, so the pin is what a run actually ran.
PINNED_VERSION = "0.5.1"
PINNED_SHA256 = "93839572e162f6081d6440333793b26576bb2f513bf45bc338583fd4c3efddba"


@dataclass(frozen=True)
class Pin:
    """The APK a run installs, and the version/SHA it is pinned to."""

    path: str
    version: str
    sha256: str


def digest(path):
    """The SHA-256 of a file, in the spelling the release and the helper use."""
    checksum = hashlib.sha256()
    with open(path, "rb") as handle:
        for block in iter(lambda: handle.read(1 << 20), b""):
            checksum.update(block)
    return checksum.hexdigest()


def cache_dir():
    """Where the release APK is kept between runs: one download, not one a run."""
    explicit = os.environ.get("CAPTURE_CACHE", "")
    if explicit:
        return explicit
    base = os.environ.get("XDG_CACHE_HOME", "")
    if not base:
        base = os.path.join(os.path.expanduser("~"), ".cache")
    return os.path.join(base, "adb-harness")


def version_from_name(path):
    """The version in a release-style `screenstream-X.Y.Z.apk` name, or ''."""
    match = re.search(r"screenstream-(\d+\.\d+\.\d+[^/]*)\.apk$",
                      os.path.basename(path))
    return match.group(1) if match else ""


def _read_checksum(path):
    """The first token of a `.sha256` file: the digest, not the file name."""
    with open(path) as handle:
        return handle.read().split()[0].lower()


def _matches(path, checksum):
    if not os.path.isfile(path) or not os.path.isfile(checksum):
        return False
    try:
        return digest(path) == _read_checksum(checksum)
    except (OSError, IndexError):
        return False


def _fetch(directory):
    """Download the pinned release's APK and checksum into `directory`.

    The release is the only build a machine that has never had the app can use,
    and `gh` is the downloader because it is already how this repository reads
    release assets. A download that does not match the checksum the release
    carries is refused rather than cached.
    """
    os.makedirs(directory, exist_ok=True)
    temporary = tempfile.mkdtemp(prefix=".fetch-", dir=directory)
    apk_name = "screenstream-%s.apk" % PINNED_VERSION
    checksum_name = apk_name + ".sha256"
    try:
        fetched = subprocess.run(
            ["gh", "release", "download", "v%s" % PINNED_VERSION,
             "--repo", RELEASE_REPO,
             "--pattern", apk_name, "--pattern", checksum_name,
             "--dir", temporary, "--clobber"],
            capture_output=True, text=True)
    except FileNotFoundError:
        raise SourceUnavailable(
            "the screenstream app is not installed and there is no `gh` to "
            "fetch release %s; pass --apk or CAPTURE_APK" % PINNED_VERSION
        ) from None
    if fetched.returncode != 0:
        raise SourceUnavailable(
            "the screenstream app is not installed and its release could not "
            "be fetched (%s); pass --apk or CAPTURE_APK"
            % (fetched.stderr.strip() or "gh failed"))
    fetched_apk = os.path.join(temporary, apk_name)
    fetched_checksum = os.path.join(temporary, checksum_name)
    if not os.path.isfile(fetched_apk) or not os.path.isfile(fetched_checksum):
        raise SourceUnavailable(
            "the release carries no APK/checksum pair; pass --apk or CAPTURE_APK")
    actual = digest(fetched_apk)
    expected = _read_checksum(fetched_checksum)
    if actual != expected:
        raise SourceUnavailable(
            "the downloaded APK does not match the release's checksum")
    if actual != PINNED_SHA256:
        raise SourceUnavailable(
            "the downloaded APK has sha256 %s, this capture pins %s"
            % (actual, PINNED_SHA256))
    cached_apk = os.path.join(directory, apk_name)
    cached_checksum = os.path.join(directory, checksum_name)
    os.replace(fetched_apk, cached_apk)
    os.replace(fetched_checksum, cached_checksum)
    return cached_apk


def pin(named="", version="", sha256=""):
    """The APK to install: the one named, or the pinned release, SHA checked.

    A named APK is for a build from a checkout. Its SHA is computed rather than
    taken from the release, so `--apk` keeps the same meaning it had; the version
    comes from `--apk-version`, the file name, or the pin, in that order.
    """
    named = named or os.environ.get("CAPTURE_APK", "")
    if named:
        if not os.path.isfile(named):
            raise SourceUnavailable("no APK at %s" % named)
        actual = digest(named)
        if sha256 and sha256.lower() != actual:
            raise SourceUnavailable(
                "the APK at %s has sha256 %s, not the %s it was pinned to"
                % (named, actual, sha256))
        return Pin(named, version or version_from_name(named) or PINNED_VERSION,
                   actual)
    directory = cache_dir()
    apk_name = "screenstream-%s.apk" % PINNED_VERSION
    cached = os.path.join(directory, apk_name)
    checksum = cached + ".sha256"
    if not _matches(cached, checksum):
        cached = _fetch(directory)
    actual = digest(cached)
    if actual != PINNED_SHA256:
        raise SourceUnavailable(
            "the cached APK has sha256 %s, this capture pins %s; remove %s or "
            "pass --apk" % (actual, PINNED_SHA256, cached))
    return Pin(cached, PINNED_VERSION, PINNED_SHA256)
