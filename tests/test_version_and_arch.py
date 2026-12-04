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
