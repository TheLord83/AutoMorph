"""Mirror apps: upstream APKs served through the AutoMorph feed without patching.

Some apps only need to be distributed next to the patched ones. The case this
was built for is MicroG RE (`app.revanced.android.gms`), the microG fork that
Morphe's YouTube patches expect: YouTube and YouTube Music nag when the
installed MicroG is older than the patches, and the download is a release APK
from the MorpheApp/MicroG-RE GitHub repository. Importing that as a second
source in Obtainium works but means two places to maintain; a mirror entry
keeps everything in the one feed.

A mirror package has no patch repositories and no Morphe run. It carries the
GitHub repository and the asset name pattern to pick from the newest stable
release:

    packages:
      - package_name: app.revanced.android.gms
        display_name: "MicroG RE"
        mirror:
          source: github
          repo: MorpheApp/MicroG-RE
          asset: "microg-*-icon-arm64-v8a.apk"
          pre-release: false                  # optional, include pre-releases

The config key must be the package name the APK itself carries; the mirror
refuses an asset whose manifest package differs, so a wrong app can never end
up in the feed under the right id. Version name, versionCode, min/target SDK
and the ABI list are read from the downloaded APK, not guessed from the asset
name.

The downloaded APK is stored untouched below apps/patched/<package>/<version>/
in the same layout the patched builds use, and its registry entry carries an
`upstream` block instead of the `patch` block. Nothing here re-signs or rewrites
the APK: the certificate stays the one the project signed with.
"""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from datetime import datetime
from pathlib import Path
from zipfile import ZipFile

import requests

try:
    from version_path import version_slug
except ImportError:  # pragma: no cover - imported as scripts.mirror
    from scripts.version_path import version_slug

logger = logging.getLogger(__name__)


def read_json(file: Path) -> dict | None:
    try:
        with file.open("r", encoding="utf-8") as fh:
            return json.load(fh)
    except (FileNotFoundError, json.JSONDecodeError):
        return None


def write_json(data: dict, file: Path) -> None:
    file.parent.mkdir(parents=True, exist_ok=True)
    with file.open("w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)


def _as_int(value):
    try:
        return int(value)
    except (TypeError, ValueError):
        return value


def _apk_metadata(apk_path: Path) -> dict:
    """Reads package, versions, SDK levels and ABIs from the downloaded APK."""
    from pyaxmlparser import APK

    apk = APK(str(apk_path))
    abis = set()
    with ZipFile(apk_path, "r") as archive:
        for name in archive.namelist():
            parts = name.split("/")
            if len(parts) >= 3 and parts[0] == "lib" and parts[2]:
                abis.add(parts[1])
    return {
        "package": str(apk.package),
        "version_name": str(apk.version_name),
        "version_code": int(apk.version_code),
        "min_sdk": _as_int(apk.get_min_sdk_version()),
        "target_sdk": _as_int(apk.get_target_sdk_version()),
        "nativecode": sorted(abis),
    }


def _hash_file(path: Path) -> str:
    import hashlib

    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(DOWNLOAD_CHUNK):
            digest.update(chunk)
    return digest.hexdigest()

GITHUB_API = "https://api.github.com"
REQUEST_TIMEOUT = 30
DOWNLOAD_CHUNK = 1 << 16
USER_AGENT = "AutoMorph-Mirror"

# Version name used for every app that is mirrored from an upstream release.
# Kept in one place so the pipeline and the tests agree on the directory name.


def is_mirror_package(details: dict) -> bool:
    mirror = (details or {}).get("mirror")
    return isinstance(mirror, dict) and bool(mirror.get("repo") or mirror.get("urls"))


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/vnd.github+json", "User-Agent": USER_AGENT}
    token = os.getenv("GITHUB_TOKEN")
    if token and token.strip():
        headers["Authorization"] = f"Bearer {token.strip()}"
    return headers


def _github_url(path: str) -> str:
    base = os.getenv("MIRROR_GITHUB_API", GITHUB_API).rstrip("/")
    return f"{base}{path}"


def list_releases(repo: str, include_prerelease: bool = False, limit: int = 30) -> list[dict]:
    """Returns releases of a GitHub repository, newest first."""
    response = requests.get(
        _github_url(f"/repos/{repo}/releases"),
        params={"per_page": limit},
        headers=_headers(),
        timeout=REQUEST_TIMEOUT,
    )
    response.raise_for_status()
    releases = response.json()
    if not isinstance(releases, list):
        return []
    out = []
    for release in releases:
        if release.get("draft"):
            continue
        if release.get("prerelease") and not include_prerelease:
            continue
        out.append(release)
    return out


def pick_asset(release: dict, pattern: str) -> dict | None:
    """Selects the asset matching the glob-ish `pattern` (fnmatch syntax)."""
    from fnmatch import fnmatch

    assets = [a for a in release.get("assets") or [] if a.get("name")]
    assets.sort(key=lambda a: (a.get("size") or 0), reverse=True)
    for asset in assets:
        if fnmatch(asset["name"], pattern):
            return asset
    return None


def pick_release(repo: str, pattern: str, include_prerelease: bool = False) -> tuple[dict, dict] | None:
    """First stable release that carries an asset matching the pattern."""
    for release in list_releases(repo, include_prerelease=include_prerelease):
        asset = pick_asset(release, pattern)
        if asset:
            return release, asset
    return None


def _registry_entry(package_name: str, version_name: str, apk_path: Path, info: dict, base_url: str) -> dict:
    size_bytes = apk_path.stat().st_size
    if size_bytes >= 1024 * 1024:
        size_str = f"{size_bytes / (1024 * 1024):.2f} MB"
    elif size_bytes >= 1024:
        size_str = f"{size_bytes / 1024:.2f} KB"
    else:
        size_str = f"{size_bytes} B"

    rel_path = apk_path.as_posix().split("/patched/", 1)[-1]
    if rel_path == apk_path.as_posix():
        # Outside the standard apps/patched/<pkg>/<ver>/<file> layout the
        # relative path cannot be derived; build it from the parts.
        rel_path = f"{package_name}/{version_slug(version_name)}/{apk_path.name}"
    clean_base = base_url.rstrip("/")
    repo_base = clean_base if clean_base.endswith("/repo") else f"{clean_base}/repo"
    now_ms = int(time.time() * 1000)
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

    return {
        "metadata": {
            "time": info.get("time") or now_str,
            "time_ms": info.get("time_ms") or now_ms,
            "summary": info.get("summary"),
        },
        "package": {
            "clean_name": info.get("clean_name") or package_name,
            "source_package_name": package_name,
            "patched_package_name": package_name,
            "app_id": info.get("app_id") or package_name,
            "patched_version_name": str(version_name),
            "source_version_name": str(version_name),
            "patched_version_code": info.get("version_code"),
            "source_version_code": info.get("version_code"),
            "arch": info.get("arch"),
            "min_sdk": info.get("min_sdk"),
            "target_sdk": info.get("target_sdk"),
            "mirror": True,
        },
        "file": {
            "file_name": apk_path.name,
            "location": str(apk_path),
            "url": f"{repo_base}/files/{rel_path}",
            "size_bytes": size_bytes,
            "file_size": size_str,
            "sha256": info.get("sha256") or "",
        },
        "patch": {
            "applied_patches": {},
            "patch_aliases": {},
            "repos": {},
            "strat": None,
            "attempt": None,
            "morphe_desktop_version": None,
        },
        "upstream": {
            "repo": info.get("repo"),
            "release_tag": info.get("release_tag"),
            "release_name": info.get("release_name"),
            "published_at": info.get("published_at"),
            "asset": info.get("asset"),
            "asset_url": info.get("asset_url"),
            "asset_digest": info.get("asset_digest"),
            "license": info.get("license"),
            "mirrored_at": now_str,
        },
    }


def _sha256(path: Path) -> str:
    return _hash_file(path)


def mirror_apk(package_name: str, details: dict, base_url: str, patched_dir: Path, state_dir: Path) -> tuple[bool, str]:
    """Downloads the current upstream release of a mirror package into the feed.

    Returns (changed, message). Downloads only if the registry holds no entry
    for the release that is current on the upstream side.
    """
    mirror = details.get("mirror") or {}
    repo = str(mirror.get("repo") or "").strip()
    pattern = str(mirror.get("asset") or "*.apk").strip()
    include_pre = bool(mirror.get("pre-release"))
    if not repo:
        return False, f"{package_name}: mirror block has no GitHub repo"

    chosen = pick_release(repo, pattern, include_prerelease=include_pre)
    if not chosen:
        if mirror.get("optional"):
            return True, f"{package_name}: no release asset matches {pattern} (optional, skipped)"
        return False, f"{package_name}: no release asset in {repo} matches {pattern}"
    release, asset = chosen

    # patched.json is the only registry. A mirror entry lives under its own
    # package key, so the patched-app cleaner never touches it.
    patched_data = read_json(state_dir / "patched.json") or {}
    previous = next(iter((patched_data.get(package_name) or {}).values()), None)
    if isinstance(previous, dict) and previous.get("upstream"):
        upstream = previous["upstream"]
        known = previous.get("file", {}).get("location") and Path(previous["file"]["location"]).is_file()
        if known and upstream.get("release_tag") == release.get("tag_name") and upstream.get("asset") == asset["name"]:
            return False, f"{package_name}: {release.get('tag_name')} already mirrored"

    staging_dir = patched_dir / package_name
    staging_dir.mkdir(parents=True, exist_ok=True)
    tmp_path = staging_dir / f".{asset['name']}.part"

    logger.info(f"[*] Mirroring {package_name} from {repo} {release.get('tag_name')} ({asset['name']})")
    try:
        with requests.get(asset["browser_download_url"], headers={"User-Agent": USER_AGENT},
                          stream=True, timeout=REQUEST_TIMEOUT) as response:
            response.raise_for_status()
            with tmp_path.open("wb") as fh:
                for chunk in response.iter_content(DOWNLOAD_CHUNK):
                    if chunk:
                        fh.write(chunk)
    except Exception as exc:
        tmp_path.unlink(missing_ok=True)
        return False, f"{package_name}: download failed: {exc}"

    sha = _sha256(tmp_path)
    digest = asset.get("digest") or ""
    if digest.startswith("sha256:") and digest.split(":", 1)[1].lower() != sha.lower():
        tmp_path.unlink(missing_ok=True)
        return False, f"{package_name}: sha256 mismatch against release digest"

    meta = _apk_metadata(tmp_path)
    if meta["package"] != package_name:
        tmp_path.unlink(missing_ok=True)
        return False, (f"{package_name}: asset {asset['name']} belongs to package "
                       f"{meta['package']}, not {package_name}")

    version_name = meta["version_name"] or str(release.get("tag_name") or "")
    slug = version_slug(version_name)
    target_dir = patched_dir / package_name / slug
    target_dir.mkdir(parents=True, exist_ok=True)
    apk_path = target_dir / f"{package_name}_{slug}_{mirror.get('label') or 'upstream'}.apk"
    tmp_path.replace(apk_path)
    old_location = (previous or {}).get("file", {}).get("location") if isinstance(previous, dict) else None
    old_version = (previous or {}).get("package", {}).get("patched_version_name") if isinstance(previous, dict) else None
    old_dir = (patched_dir / package_name / version_slug(str(old_version))) if old_version else None

    entry = _registry_entry(package_name, version_name, apk_path, {
        "package_name": package_name,
        "version_name": version_name,
        "clean_name": details.get("display_name") or package_name,
        "app_id": mirror.get("app_id") or package_name,
        "version_code": meta["version_code"],
        "arch": meta["nativecode"] or mirror.get("arch") or details.get("override_arch"),
        "min_sdk": meta["min_sdk"],
        "target_sdk": meta["target_sdk"],
        "summary": mirror.get("summary") or "Unmodified upstream build, mirrored by AutoMorph",
        "sha256": sha,
        "repo": repo,
        "release_tag": release.get("tag_name"),
        "release_name": release.get("name"),
        "published_at": release.get("published_at") or release.get("created_at"),
        "asset": asset["name"],
        "asset_url": asset["browser_download_url"],
        "asset_digest": digest or None,
        "license": mirror.get("license"),
    }, base_url)

    # The feed reads patched.json; a mirror entry replaces the previous build
    # of its package, it never adds a second version.
    patched_data[package_name] = {entry["package"]["patched_version_name"]: entry}
    write_json(patched_data, state_dir / "patched.json")

    if old_location and str(old_location) != str(apk_path):
        try:
            old_apk = Path(old_location)
            old_apk.unlink(missing_ok=True)
            for suffix in (".idsig",):
                Path(str(old_apk) + suffix).unlink(missing_ok=True)
            if old_dir and old_dir.is_dir() and str(old_dir) != str(target_dir) and not any(old_dir.iterdir()):
                old_dir.rmdir()
        except OSError as exc:
            logger.warning(f"{package_name}: could not remove previous mirror build: {exc}")

    return True, f"{package_name}: mirrored {release.get('tag_name')} ({asset['name']}, {entry['file']['file_size']})"


def check_latest(package_name: str, details: dict) -> dict | None:
    """Returns the release a mirror package would currently pull, without downloading.

    `package_name` and `registry` stay in the signature for the update check
    callers; the lookup itself only needs the mirror block.
    """
    mirror = details.get("mirror") or {}
    repo = str(mirror.get("repo") or "").strip()
    pattern = str(mirror.get("asset") or "*.apk").strip()
    if not repo:
        return None
    chosen = pick_release(repo, pattern, include_prerelease=bool(mirror.get("pre-release")))
    if not chosen:
        return None
    release, asset = chosen
    return {"repo": repo, "tag": release.get("tag_name"), "asset": asset["name"],
            "url": asset["browser_download_url"], "published_at": release.get("published_at"),
            "size": asset.get("size")}
