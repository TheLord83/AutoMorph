"""Regression tests for the two bugs from issues #1 and #2 in the fork.

Runs without the container:

    cd /root/AutoMorph && python3 -m pytest tests -q
"""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from downloader import Downloader  # noqa: E402
from morphe import Morphe  # noqa: E402
from version_path import version_slug, versions_match  # noqa: E402


def _mixed_config() -> dict:
    return {
        "architecture": "arm64-v8a",
        "striplibs": True,
        "packages": [
            {
                "package_name": "com.google.android.youtube",
                "repos": [{"url": "https://github.com/MorpheApp/morphe-patches"}],
            },
            {
                "package_name": "com.discord",
                "override_arch": "armeabi-v7a",
                "repos": [{"url": "https://github.com/Kevz-ozz/Bettercord-Patches"}],
            },
        ],
    }


def test_parse_yaml_reads_per_package_override_arch() -> None:
    import main

    _strip, apps, _repos, _low, _mo, _mp, arch = main.parse_yaml(_mixed_config())

    assert arch == "arm64-v8a"
    assert apps["com.google.android.youtube"]["override_arch"] == "arm64-v8a"
    assert apps["com.discord"]["override_arch"] == "armeabi-v7a"


def test_check_abi_libs_accepts_matching_abi(tmp_path: Path) -> None:
    downloader = Downloader(tmp_path, tmp_path)
    summary = {"base.apk": {"abis": {"armeabi-v7a"}}}

    assert downloader.check_abi_libs(summary, "armeabi-v7a") == (True, "armeabi-v7a")


def test_check_abi_libs_reports_what_the_mirror_shipped(tmp_path: Path) -> None:
    downloader = Downloader(tmp_path, tmp_path)
    summary = {"base.apk": {"abis": {"armeabi-v7a"}}}

    ok, reason = downloader.check_abi_libs(summary, "arm64-v8a")

    assert ok is False
    assert reason.startswith("incorrect_arch_libs")
    assert "no arm64-v8a libs" in reason
    assert "armeabi-v7a" in reason


def _registry_entry(tmp_path: Path, details_arch: str) -> dict:
    """Runs the registry write for one fake package and returns the entry."""
    import zipfile

    import manager as manager_mod

    apk = tmp_path / "com.example_1.0_patched.apk"
    with zipfile.ZipFile(apk, "w") as z:
        z.writestr("classes.dex", b"dex\n035\x00")

    details = {
        "version_name": "1.0",
        "output_dest": apk,
        "results_dest": tmp_path / "missing-result.json",
        "options": tmp_path / "missing-options.json",
        "repos": {},
        "scanned_repos": {},
        "strat": "test",
        "attempt": 1,
        "time": {"time_ms": 1},
        "package": {"com.example": {"1.0": {"version_code": 42}}},
    }
    details["arch"] = details_arch

    patched = manager_mod.Patched(
        repo_details={},
        detailed_package_list={"com.example": {"patch_aliases": {}}},
        base_url="https://example.com",
        morphe_location=tmp_path / "morphe-desktop-1.2.3.jar",
        patched_data={},
        enabled_patches_per_app={},
    )
    patched.make_patched_data("com.example", details, {})
    return patched.patched_data["com.example"]["1.0"]


def test_registry_records_per_package_arch(tmp_path: Path) -> None:
    entry = _registry_entry(tmp_path, "armeabi-v7a")

    assert entry["package"]["arch"] == "armeabi-v7a"

    other = _registry_entry(tmp_path, "arm64-v8a")

    assert other["package"]["arch"] == "arm64-v8a"


def test_registry_key_follows_stamped_manifest(tmp_path: Path, monkeypatch) -> None:
    """A stamped build must be keyed by the version it carries, not the source one.

    The cleaner drops registry entries without a matching version folder, so keying
    by the source version deletes the fresh entry and leaves the stale old one.
    """
    import zipfile

    import manager as manager_mod

    apk = tmp_path / "com.example_0.9.9.3_arm64-v8a_patched.apk"
    with zipfile.ZipFile(apk, "w") as z:
        z.writestr("classes.dex", b"dex\n035\x00")
        z.writestr("AndroidManifest.xml", b"stub")

    class _Root:
        attrib = {
            "package": "com.example",
            "{http://schemas.android.com/apk/res/android}versionCode": "43",
            "{http://schemas.android.com/apk/res/android}versionName": "0.9.9.3",
        }

        def find(self, _name):
            return None

    class _Printer:
        def __init__(self, _data):
            pass

        def get_xml_obj(self):
            return _Root()

    monkeypatch.setattr(manager_mod, "AXMLPrinter", _Printer)

    details = {
        "version_name": "1.0.0",
        "output_dest": apk,
        "results_dest": tmp_path / "missing-result.json",
        "options": tmp_path / "missing-options.json",
        "repos": {},
        "scanned_repos": {},
        "strat": "test",
        "attempt": 1,
        "time": {"time_ms": 1},
        "arch": "arm64-v8a",
        "package": {"com.example": {"1.0.0": {"version_code": 42}}},
    }
    patched = manager_mod.Patched(
        repo_details={},
        detailed_package_list={"com.example": {"patch_aliases": {}}},
        base_url="https://example.com",
        morphe_location=tmp_path / "morphe-desktop-1.2.3.jar",
        patched_data={},
        enabled_patches_per_app={},
    )

    patched.make_patched_data("com.example", details, {})

    assert list(patched.patched_data["com.example"]) == ["0.9.9.3"]


def test_stamped_version_stays_below_recommended() -> None:
    # The experimental notice compares lexicographically against the recommended
    # version, so the stamp has to sort below it while growing per patch set.
    assert Morphe.stamped_version("21.30.216", 128) < "21.30.216"
    assert Morphe.stamped_version("9.35.54", 64) < "9.35.54"


def test_stamped_version_grows_with_patch_count() -> None:
    assert Morphe.stamped_version("21.30.216", 128) != Morphe.stamped_version("21.30.216", 129)


def test_stamped_version_drops_the_channel_suffix() -> None:
    # "355.10 - Stable" must lose the suffix, otherwise Obtainium's version regex
    # reads 355.10 for every patch set and offers no update.
    stamped = Morphe.stamped_version("355.10 - Stable", 62)

    assert stamped == "355.962"
    assert " " not in stamped and "Stable" not in stamped
    assert tuple(int(p) for p in stamped.split(".")) > (355, 10)


def test_stamped_version_unparseable() -> None:
    assert Morphe.stamped_version("latest", 5) == "latest.5"


def test_version_slug_turns_path_separator_into_dot() -> None:
    # Teams ships versionName "1416/1.0.0.2026223202"; a literal slash would
    # split one version folder into nested directories.
    assert version_slug("1416/1.0.0.2026223202") == "1416.1.0.0.2026223202"
    assert "/" not in version_slug("a/b")


def test_versions_match_accepts_mirror_label_for_composite_version() -> None:
    # The mirror calls the build "1416" while the manifest carries the full name.
    assert versions_match("1416/1.0.0.2026223202", "1416")
    assert versions_match("1416", "1416/1.0.0.2026223202")
    # Two different builds sharing the leading label must not compare equal.
    assert not versions_match("1416/1.0.0.2026223202", "1416/1.0.0.2026152302")


def test_stamped_version_composite_with_separator() -> None:
    stamped = Morphe.stamped_version("1416/1.0.0.2026223202", 1)

    assert "/" not in stamped
    assert stamped == "1416.1.0.0.20262232011"
    assert stamped < "1416/1.0.0.2026223202"
    assert Morphe.stamped_version("1416/1.0.0.2026223202", 2) != stamped


def test_next_stamp_counter_increments_when_patch_count_stays_same(tmp_path: Path) -> None:
    # A local patch edit can leave the applied patch count unchanged. The version
    # still has to move, otherwise Obtainium sees no update for the rebuilt APK.
    package_dir = tmp_path / "com.google.android.youtube"
    (package_dir / "21.35.447143").mkdir(parents=True)

    counter = Morphe.next_stamp_counter(package_dir, "21.35.448", 143)
    stamped = Morphe.stamped_version("21.35.448", 143, counter)

    assert counter == 144
    assert stamped == "21.35.447144"
    assert stamped > "21.35.447143"
    assert stamped < "21.35.448"


def test_next_stamp_counter_uses_latest_existing_build(tmp_path: Path) -> None:
    package_dir = tmp_path / "com.microsoft.teams"
    for name in ("1416.1.0.0.202622320110", "1416.1.0.0.202622320111"):
        (package_dir / name).mkdir(parents=True)

    counter = Morphe.next_stamp_counter(package_dir, "1416/1.0.0.2026223202", 11)

    assert counter == 12
    assert Morphe.stamped_version("1416/1.0.0.2026223202", 11, counter) == (
        "1416.1.0.0.202622320112"
    )


def test_next_stamp_counter_handles_borrowed_and_unparseable_bases(tmp_path: Path) -> None:
    borrowed = tmp_path / "app.bookorbit.reader"
    (borrowed / "0.9.9.3").mkdir(parents=True)
    assert Morphe.next_stamp_counter(borrowed, "1.0.0", 3) == 4
    assert Morphe.stamped_version("1.0.0", 3, 4) == "0.9.9.4"

    unparseable = tmp_path / "example"
    (unparseable / "latest.5").mkdir(parents=True)
    assert Morphe.next_stamp_counter(unparseable, "latest", 5) == 6


def test_next_stamp_counter_seeds_a_fresh_version_with_patch_count(tmp_path: Path) -> None:
    package_dir = tmp_path / "com.google.android.youtube"
    (package_dir / "21.35.447143").mkdir(parents=True)

    assert Morphe.next_stamp_counter(package_dir, "21.35.448", 143) == 144
    assert Morphe.next_stamp_counter(tmp_path / "new", "21.35.448", 143) == 143
