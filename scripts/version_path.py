"""Filesystem-safe handling of Android versionName values.

Some apps ship a versionName that contains a path separator (Microsoft Teams
uses "1416/1.0.0.2026223202"). AutoMorph derives directory and file names from
the version string, so a literal slash splits one version into nested
directories. version_slug() turns such separators into dots: the name stays
readable, comparable with the source version, and the stamped version still
sorts below the original.
"""
from __future__ import annotations

_PATH_SEPARATORS = str.maketrans({"/": ".", "\\": "."})


def version_slug(version: object) -> str:
    """Return a version string that is safe to use as one path component."""
    return str(version).translate(_PATH_SEPARATORS).strip() or "0"


def versions_match(detected: str | None, target: str | None) -> bool:
    """True when an APK manifest version satisfies a target version.

    Mirrors sometimes label a build with only the leading part of a composite
    versionName (Teams: mirror says "1416", manifest says
    "1416/1.0.0.2026223202"). Treat that label as matching its own build, but
    never equate two different full versions.
    """
    if not detected or not target:
        return False
    if detected == target:
        return True
    if "/" not in str(target) and str(detected).startswith(f"{target}/"):
        return True
    if "/" not in str(detected) and str(target).startswith(f"{detected}/"):
        return True
    return False
