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


def test_version_tuple_plain() -> None:
    assert Morphe.version_tuple("355.10") == (355, 10)
    assert Morphe.version_tuple("355.10.1") == (355, 10, 1)


def test_version_tuple_with_channel_suffix() -> None:
    # The bug: int("10 - Stable") raised and killed every retry.
    assert Morphe.version_tuple("355.10 - Stable") == (355, 10)
    assert Morphe.version_tuple("9.30.53 - Beta") == (9, 30, 53)


def test_version_tuple_stamped_versions() -> None:
    # Our own stamps must keep working, they carry no separator before the count.
    assert Morphe.version_tuple("21.30.215128") == (21, 30, 215128)
    assert Morphe.version_tuple("9.30.5262") == (9, 30, 5262)


def test_version_tuple_unparseable() -> None:
    assert Morphe.version_tuple("latest") == (0, 0, 0)
    assert Morphe.version_tuple("") == (0, 0, 0)
    assert Morphe.version_tuple(None) == (0, 0, 0)


def test_xapk_splits_are_listed() -> None:
    names = [
        "manifest.json",
        "config.armeabi_v7a.apk",
        "config.de.apk",
        "config.xxhdpi.apk",
        "com.discord.apk",
    ]
    assert Downloader.xapk_config_splits(names) == ["armeabi_v7a", "de", "xxhdpi"]


def test_xapk_splits_empty() -> None:
    assert Downloader.xapk_config_splits(["manifest.json", "base.apk"]) == []


def _mixed_config() -> dict:
    return {
        "architecture": "arm64-v8a",
        "striplibs": True,
        "packages": [
            {
                "package_name": "com.google.android.youtube",
                "repos": ["https://github.com/MorpheApp/morphe-patches"],
            },
            {
                "package_name": "com.discord",
                "arch": "armeabi-v7a",
                "repos": ["https://github.com/Kevz-ozz/Bettercord-Patches"],
            },
        ],
    }


def test_parse_yaml_reads_per_package_arch() -> None:
    import main

    arch, _strip, apps, _repos, _low, _mo, _mp = main.parse_yaml(_mixed_config())

    assert arch == "arm64-v8a"
    assert apps["com.google.android.youtube"]["arch"] is None
    assert apps["com.discord"]["arch"] == "armeabi-v7a"


def test_resolve_arch_falls_back_to_global() -> None:
    import main

    assert main.resolve_arch({"arch": None}, "arm64-v8a") == "arm64-v8a"
    assert main.resolve_arch({}, "arm64-v8a") == "arm64-v8a"
    assert main.resolve_arch({"arch": "armeabi-v7a"}, "arm64-v8a") == "armeabi-v7a"
    assert main.resolve_arch(None, "arm64-v8a") == "arm64-v8a"


def _write_xapk(path: Path, abi: str) -> Path:
    """Minimal XAPK: manifest.json plus one ABI split that carries a native lib."""
    import io
    import zipfile

    inner = io.BytesIO()
    with zipfile.ZipFile(inner, "w") as apk:
        apk.writestr(f"lib/{abi}/libfoo.so", b"\x7fELF-fake")
        apk.writestr("AndroidManifest.xml", b"not parsed by this test")

    with zipfile.ZipFile(path, "w") as outer:
        outer.writestr("manifest.json", '{"package_name": "com.example"}')
        outer.writestr(f"config.{abi.replace('-', '_')}.apk", inner.getvalue())
    return path


def test_check_xapk_arch_accepts_matching_abi(tmp_path: Path) -> None:
    xapk = _write_xapk(tmp_path / "v7a.xapk", "armeabi-v7a")
    downloader = Downloader(tmp_path, "arm64-v8a", tmp_path)

    assert downloader.check_xapk_arch(xapk, "armeabi-v7a") == (True, None)


def test_check_xapk_arch_reports_missing_abi(tmp_path: Path) -> None:
    xapk = _write_xapk(tmp_path / "v7a.xapk", "armeabi-v7a")
    downloader = Downloader(tmp_path, "arm64-v8a", tmp_path)

    ok, reason = downloader.check_xapk_arch(xapk, "arm64-v8a")

    assert ok is False
    assert "no arm64-v8a split" in reason
    assert "armeabi_v7a" in reason


def _registry_entry(tmp_path: Path, details_arch: str | None) -> dict:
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
        "repos": [],
        "strat": "test",
        "attempt": 1,
        "time": {"time_ms": 1},
        "package": {"com.example": {"1.0": {"version_code": 42}}},
    }
    if details_arch:
        details["arch"] = details_arch

    patched = manager_mod.Patched(
        repo_details={},
        detailed_patch_list={"com.example": {"patch_aliases": {}}},
        base_url="https://example.com",
        morphe_location=tmp_path / "morphe-desktop-1.2.3.jar",
        patched_data={},
        arch="arm64-v8a",
        enabled_patches_per_app={},
    )
    patched.make_patched_data("com.example", details)
    return patched.patched_data["com.example"]["1.0"]


def test_registry_records_per_package_arch(tmp_path: Path) -> None:
    entry = _registry_entry(tmp_path, "armeabi-v7a")

    assert entry["package"]["arch"] == "armeabi-v7a"


def test_registry_falls_back_to_global_arch(tmp_path: Path) -> None:
    entry = _registry_entry(tmp_path, None)

    assert entry["package"]["arch"] == "arm64-v8a"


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
