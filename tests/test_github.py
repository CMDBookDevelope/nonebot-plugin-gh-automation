import asyncio
import hashlib

import httpx
import pytest

from nonebot_plugin_gh_automation.github import Asset, GitHub, GitHubError


def test_download_follows_redirect_without_leaking_token(tmp_path):
    payload = b"binary payload"
    asset = Asset(
        id=123, name="file.tar.gz", size=len(payload), state="uploaded",
        digest="sha256:" + hashlib.sha256(payload).hexdigest(),
    )

    def handle(request):
        if request.url.host == "api.github.com":
            assert request.url.path == "/repos/foo/bar/releases/assets/123"
            assert request.headers["Authorization"] == "Bearer test-only"
            assert request.headers["Accept"] == "application/octet-stream"
            return httpx.Response(302, headers={"Location": "https://release-assets.example/file"})
        assert request.url.host == "release-assets.example"
        assert "Authorization" not in request.headers
        return httpx.Response(200, content=payload)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            github = GitHub(client, "test-only", 100)
            destination = tmp_path / "payload"
            await github.download("foo/bar", asset, destination)
            assert destination.read_bytes() == payload

    asyncio.run(run())


@pytest.mark.parametrize(
    "metadata,use_mirror",
    [
        ({"private": False, "visibility": "public"}, True),
        ({"private": True, "visibility": "private"}, False),
        ({"private": False, "visibility": "internal"}, False),
        (None, False),
    ],
)
def test_mirror_only_downloads_public_assets_without_github_token(tmp_path, metadata, use_mirror):
    payload = b"public release artifact"
    asset_path = "/foo/bar/releases/download/v1.0/my%20asset.zip"
    asset = Asset(
        id=123, name="my asset.zip", size=len(payload), state="uploaded",
        digest="sha256:" + hashlib.sha256(payload).hexdigest(),
        browser_download_url="https://github.com" + asset_path,
    )
    hosts = []
    received = []

    def handle(request):
        hosts.append(request.url.host)
        if request.url.host == "mirror.example":
            assert str(request.url) == f"https://mirror.example/https://github.com{asset_path}"
            assert "Authorization" not in request.headers
        else:
            assert request.url.host == "api.github.com"
            assert request.headers["Authorization"] == "Bearer test-only"
            if request.url.path == "/repos/foo/bar":
                return httpx.Response(200, json=metadata) if metadata else httpx.Response(403)
            assert request.url.path == "/repos/foo/bar/releases/assets/123"
        return httpx.Response(200, content=payload)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            github = GitHub(client, "test-only", 100, mirror="https://mirror.example/https://github.com/")
            destination = tmp_path / "payload"
            await github.download("foo/bar", asset, destination, on_progress=received.append)
            assert destination.read_bytes() == payload

    asyncio.run(run())
    assert hosts == ["api.github.com", "mirror.example" if use_mirror else "api.github.com"]
    assert received == [len(payload)]


def test_download_rejects_truncated_and_corrupt_assets(tmp_path):
    async def run():
        def handle(request):
            return httpx.Response(200, content=b"wrong")

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            github = GitHub(client, None, 10)
            asset = Asset(id=1, name="release.bin", size=6, state="uploaded")
            with pytest.raises(GitHubError, match="下载不完整"):
                await github.download("foo/bar", asset, tmp_path / "truncated")
            corrupt = asset.model_copy(update={"size": 5, "digest": "sha256:" + "0" * 64})
            with pytest.raises(GitHubError, match="SHA-256"):
                await github.download("foo/bar", corrupt, tmp_path / "corrupt")
            oversize = asset.model_copy(update={"size": 11})
            with pytest.raises(GitHubError, match="超过配置上限"):
                await github.download("foo/bar", oversize, tmp_path / "oversize")
            assert not (tmp_path / "oversize").exists()

    asyncio.run(run())


def test_releases_paginate_and_reuse_each_pages_etag():
    seen = []

    def handle(request):
        page = request.url.params["page"]
        validator = request.headers.get("If-None-Match")
        seen.append((page, validator))
        assert request.url.host == "api.github.com"
        if validator:
            return httpx.Response(304)
        headers = {"ETag": f'"{page}"'}
        if page == "1":
            headers["Link"] = '<https://api.github.com/repos/foo/bar/releases?page=2>; rel="next"'
        return httpx.Response(200, headers=headers, json=[{
            "id": int(page), "tag_name": f"v{page}", "draft": False, "prerelease": False,
            "published_at": "2026-12-05T00:00:00Z", "assets": [],
        }])

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            github = GitHub(client, None, 100)
            for _ in range(2):
                assert [release.id for release in await github.releases("foo/bar")] == [1, 2]

    asyncio.run(run())
    assert seen == [("1", None), ("2", None), ("1", '"1"'), ("2", '"2"')]
