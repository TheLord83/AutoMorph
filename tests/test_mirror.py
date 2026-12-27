"""Tests for the mirror feature (apps served through the feed without patching).

The microG Services release is the case this was built for, so the fixtures use
its real asset names: `com.google.android.gms-252432036.apk` sits next to
`...-hw.apk` and `*.apk.asc` in the same release.
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))


def _release(tag: str, assets: list[tuple[str, int]], prerelease: bool = False) -> dict:
    return {
        "tag_name": tag,
        "name": tag,
        "draft": False,
        "prerelease": prerelease,
        "published_at": "2026-11-12T13:54:29Z",
        "assets": [
            {"name": name, "size": size, "browser_download_url": f"https://example.invalid/{tag}/{name}",
             "digest": "sha256:00"}
            for name, size in assets
        ],
    }


def test_pick_asset_takes_the_unhw_apk_not_the_asc(monkeypatch) -> None:
    import mirror

    release = _release("v0.3.18.252432", [
        ("com.google.android.gms-252432036.apk.asc", 833),
        ("com.google.android.gms-252432036-hw.apk", 95_000_000),
        ("com.google.android.gms-252432036.apk", 108_000_000),
    ])

    asset = mirror.pick_asset(release, "com.google.android.gms-*.apk")

    assert asset["name"] == "com.google.android.gms-252432036.apk"


def test_pick_asset_selects_microg_re_arm64_icon_variant() -> None:
    import mirror

    release = _release("7.6.2", [
        ("microg-7.6.2.apk", 113_704_551),
        ("microg-7.6.2-icon-armeabi-v7a.apk", 44_050_433),
        ("microg-7.6.2-icon-arm64-v8a.apk", 46_270_451),
        ("microg-7.6.2-noicon-arm64-v8a.apk", 46_270_451),
    ])

    asset = mirror.pick_asset(release, "microg-*-icon-arm64-v8a.apk")

    assert asset["name"] == "microg-7.6.2-icon-arm64-v8a.apk"


def test_pick_release_skips_prereleases_and_old_assets(monkeypatch) -> None:
    import mirror

    releases = [
        _release("v0.3.19.0", [("com.google.android.gms-1.apk", 10)], prerelease=True),
        _release("v0.3.18.252432", [("com.google.android.gms-2.apk", 10)]),
        _release("v0.3.17.252432", [("com.google.android.gms-3.apk", 10)]),
    ]
    # list_releases itself filters drafts/prereleases; the stub mirrors that
    # contract instead of returning the raw API list.
    def fake_list(repo, include_prerelease=False, limit=30):
        return [r for r in releases if include_prerelease or not r["prerelease"]]

    monkeypatch.setattr(mirror, "list_releases", fake_list)

    release, asset = mirror.pick_release("microG/GmsCore", "com.google.android.gms-*.apk")

    assert release["tag_name"] == "v0.3.18.252432"
    assert asset["name"] == "com.google.android.gms-2.apk"


def test_pick_release_returns_none_without_matching_asset(monkeypatch) -> None:
    import mirror

    monkeypatch.setattr(mirror, "list_releases",
                        lambda repo, include_prerelease=False, limit=30: [_release("v1", [("other.apk", 1)])])

    assert mirror.pick_release("o/r", "com.google.android.gms-*.apk") is None


def test_is_mirror_package() -> None:
    import mirror

    assert mirror.is_mirror_package({"mirror": {"source": "github", "repo": "microG/GmsCore"}})
    assert not mirror.is_mirror_package({"repos": {"https://github.com/a/b": "latest"}})
    assert not mirror.is_mirror_package({})
    assert not mirror.is_mirror_package(None)


def test_parse_yaml_carries_mirror_block() -> None:
    import main

    conf = {
        "architecture": "arm64-v8a",
        "striplibs": True,
        "packages": [
            {
                "package_name": "com.google.android.gms",
                "display_name": "microG Services",
                "mirror": {"source": "github", "repo": "microG/GmsCore",
                           "asset": "com.google.android.gms-*.apk"},
            },
            {
                "package_name": "com.google.android.youtube",
                "repos": [{"url": "https://github.com/MorpheApp/morphe-patches"}],
            },
        ],
    }

    _strip, apps, _repos, _low, _mo, _mp, _arch = main.parse_yaml(conf)

    assert apps["com.google.android.gms"]["mirror"]["repo"] == "microG/GmsCore"
    assert apps["com.google.android.youtube"].get("mirror") is None
    assert apps["com.google.android.gms"]["repos"] == {}
    assert apps["com.google.android.gms"]["display_name"] == "microG Services"


def test_mirror_entry_publishes_without_patch_block(tmp_path: Path) -> None:
    import mirror as mirror_mod

    apk = tmp_path / "com.google.android.gms_v0.3.18.252432_upstream.apk"
    apk.write_bytes(b"x" * 2048)
    entry = mirror_mod._registry_entry(
        "com.google.android.gms",
        "v0.3.18.252432",
        apk,
        {
            "package_name": "com.google.android.gms",
            "app_id": "com.google.android.gms",
            "clean_name": "microG Services",
            "version_code": 252432036,
            "arch": "universal",
            "summary": "microG Services",
            "repo": "microG/GmsCore",
            "release_tag": "v0.3.18.252432",
            "asset": "com.google.android.gms-252432036.apk",
            "asset_digest": "sha256:abc",
        },
        "https://automorph.piratopedia.de",
    )

    assert entry["package"]["app_id"] == "com.google.android.gms"
    assert entry["package"]["mirror"] is True
    assert entry["patch"]["applied_patches"] == {}
    assert entry["upstream"]["release_tag"] == "v0.3.18.252432"
    assert entry["file"]["url"] == ("https://automorph.piratopedia.de/repo/files/com.google.android.gms/"
                                    "v0.3.18.252432/com.google.android.gms_v0.3.18.252432_upstream.apk")


def test_feed_lists_mirror_with_upstream_changelog(tmp_path: Path) -> None:
    import manager

    registry = {
        "com.google.android.gms": {"v0.3.18.252432": {
            "metadata": {"time": "2026-12-21 10:00:00", "time_ms": 1000},
            "package": {
                "clean_name": "microG Services", "app_id": "com.google.android.gms",
                "patched_version_name": "v0.3.18.252432",
                "patched_version_code": 252432036, "arch": "universal",
                "min_sdk": 19, "target_sdk": 29,
            },
            "file": {
                "file_name": "com.google.android.gms_v0.3.18.252432_upstream.apk",
                "location": str(tmp_path / "missing.apk"),
                "url": "https://example.com/repo/files/com.google.android.gms/v0.3.18.252432/com.google.android.gms_v0.3.18.252432_upstream.apk",
                "size_bytes": 108520063,
                "sha256": "abc",
            },
            "patch": {"applied_patches": {}, "patch_aliases": {}, "repos": {},
                      "strat": None, "attempt": None, "morphe_desktop_version": None},
            "upstream": {"repo": "microG/GmsCore", "release_tag": "v0.3.18.252432",
                         "asset": "com.google.android.gms-252432036.apk"},
        }}
    }
    fdroid = manager.FDroid("https://example.com", registry, {})
    index = fdroid.add_package()

    pkg = index["packages"]["com.google.android.gms"]
    assert pkg["suggestedVersionCode"] == 252432036
    version = pkg["versions"]["vv0_3_18_252432"]
    assert version["manifest"]["nativecode"] == ["universal"]
    assert version["file"]["name"].startswith("files/com.google.android.gms/v0.3.18.252432/")
    assert "microG/GmsCore" in version["whatsNew"]["en-US"]
    assert "Patched:" not in version["whatsNew"]["en-US"]

    ob = manager.Obtanium("https://example.com", registry).add_package()
    app = ob["apps"][0]
    assert app["id"] == "com.google.android.gms"


def test_obtainium_export_picks_newest_build_with_same_version_code() -> None:
    import manager

    def build(version: str, time_ms: int) -> dict:
        return {
            "metadata": {"time": "2026-12-25 14:16:00", "time_ms": time_ms},
            "package": {
                "clean_name": "YouTube", "app_id": "app.morphe.android.youtube",
                "patched_version_name": version,
                "patched_version_code": 1561295329, "source_version_code": 1561295329,
            },
            "file": {
                "file_name": f"com.google.android.youtube_{version}_arm64-v8a_patched.apk",
                "url": (f"https://example.com/repo/files/com.google.android.youtube/{version}/"
                        f"com.google.android.youtube_{version}_arm64-v8a_patched.apk"),
                "size_bytes": 1, "sha256": "abc",
            },
        }

    registry = {
        "com.google.android.youtube": {
            "21.35.447143": build("21.35.447143", 1000),
            "21.35.447144": build("21.35.447144", 2000),
        }
    }

    app = manager.Obtanium("https://example.com", registry).add_package()["apps"][0]

    assert app["latestVersion"] == "21.35.447144"
    assert "21.35.447144" in app["apkUrls"]
    assert "21.35.447143" not in app["apkUrls"]


def test_refresh_keeps_mirror_version_name(tmp_path: Path) -> None:
    import manager

    apk = tmp_path / "x.apk"
    apk.write_bytes(b"apk-bytes")
    registry = {
        "com.google.android.gms": {"v0.3.18.252432": {
            "metadata": {"time": "2026-12-21 10:00:00", "time_ms": 1000},
            "package": {"app_id": "com.google.android.gms", "patched_version_name": "v0.3.18.252432"},
            "file": {"location": str(apk), "sha256": "stale", "size": 1},
            "upstream": {"repo": "microG/GmsCore", "release_tag": "v0.3.18.252432"},
        }}
    }

    refreshed = manager.refresh_patched_versions(registry)

    # The manifest version of a mirror is the upstream string (e.g. -hw), which is
    # why the refresh must not re-key the entry from it.
    assert list(refreshed["com.google.android.gms"]) == ["v0.3.18.252432"]
    import hashlib
    assert refreshed["com.google.android.gms"]["v0.3.18.252432"]["file"]["sha256"] == hashlib.sha256(b"apk-bytes").hexdigest()
