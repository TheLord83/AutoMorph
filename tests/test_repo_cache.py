"""Tests for authenticated release-asset downloads in the repo cache."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest
import requests

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from morphe import Morphe  # noqa: E402


API_RELEASE = "https://api.github.com/repos/TheLord83/morphe-patches/releases/latest"
API_ASSET = "https://api.github.com/repos/TheLord83/morphe-patches/releases/assets/926729434"
BROWSER_ASSET = (
    "https://github.com/TheLord83/morphe-patches/releases/download/v1.2.25/patches-1.2.25.mpp"
)


def _release() -> dict:
    return {
        "tag_name": "v1.2.25",
        "assets": [
            {
                "name": "patches-1.2.25.mpp",
                "url": API_ASSET,
                "browser_download_url": BROWSER_ASSET,
            }
        ],
    }


def _morphe(tmp_path: Path) -> Morphe:
    morphe = object.__new__(Morphe)
    morphe.project_root = tmp_path
    morphe.repo_details = {
        "TheLord83-morphe-patches": {
            "owner": "TheLord83",
            "repo_name": "morphe-patches",
            "repo_type": "github",
            "channels": {"latest": ["1", "2", "25"]},
            "api_urls": [API_RELEASE],
            "headers": {
                "User-Agent": "MorpheUpdater",
                "Accept": "application/json",
                "Authorization": "Bearer test-token",
            },
        }
    }
    return morphe


class _Response:
    def __init__(self, data: dict, content: bytes = b"") -> None:
        self._data = data
        self._content = content

    def raise_for_status(self) -> None:
        return None

    def json(self) -> dict:
        return self._data

    def iter_content(self, chunk_size: int = 1):
        yield self._content

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


def test_private_github_asset_download_uses_api_endpoint_and_token() -> None:
    headers = {
        "Accept": "application/json",
        "Authorization": "Bearer test-token",
    }
    asset = _release()["assets"][0]

    url, download_headers = Morphe.repo_asset_download(asset, "github", headers)

    assert url == API_ASSET
    assert download_headers["Accept"] == "application/octet-stream"
    assert download_headers["Authorization"] == "Bearer test-token"
    # The JSON headers stored on the repo must stay usable for release lookups.
    assert headers["Accept"] == "application/json"


def test_public_github_asset_download_uses_browser_url() -> None:
    asset = _release()["assets"][0]

    url, download_headers = Morphe.repo_asset_download(asset, "github", {})

    assert url == BROWSER_ASSET
    assert download_headers == {"User-Agent": "MorpheDownloader"}


def test_gitlab_asset_download_keeps_direct_asset_url() -> None:
    asset = {
        "name": "patches.mpp",
        "direct_asset_url": "https://gitlab.example/assets/patches.mpp",
    }

    url, download_headers = Morphe.repo_asset_download(asset, "gitlab", {})

    assert url == asset["direct_asset_url"]
    assert "Authorization" not in download_headers


def test_build_repo_cache_downloads_private_asset_via_api(tmp_path: Path, monkeypatch) -> None:
    morphe = _morphe(tmp_path)
    calls: list[tuple[str, dict]] = []

    def fake_get(url, headers=None, **_kwargs):
        calls.append((url, headers or {}))
        if url == API_RELEASE:
            return _Response(_release())
        return _Response({}, content=b"mpp-bytes")

    monkeypatch.setattr("morphe.requests.get", fake_get)

    morphe.build_repo_cache({"TheLord83-morphe-patches": {"latest": {"com.example"}}})

    assert calls[0][0] == API_RELEASE
    assert calls[1][0] == API_ASSET
    assert calls[1][1]["Accept"] == "application/octet-stream"
    assert calls[1][1]["Authorization"] == "Bearer test-token"
    dest = (
        tmp_path
        / "tools"
        / "morphe-data"
        / "patches"
        / "TheLord83-morphe-patches"
        / "1.2.25_latest_patches-1.2.25.mpp"
    )
    assert dest.read_bytes() == b"mpp-bytes"


def test_build_repo_cache_aborts_when_private_download_fails(tmp_path: Path, monkeypatch) -> None:
    morphe = _morphe(tmp_path)

    def fake_get(url, **_kwargs):
        if url == API_RELEASE:
            return _Response(_release())
        raise requests.exceptions.HTTPError("404 Client Error")

    monkeypatch.setattr("morphe.requests.get", fake_get)

    with pytest.raises(RuntimeError, match="refusing to patch with a stale cached bundle"):
        morphe.build_repo_cache({"TheLord83-morphe-patches": {"latest": {"com.example"}}})
