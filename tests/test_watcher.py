import asyncio
from pathlib import Path

import httpx
import pytest

from nonebot_plugin_gh_automation.config import Settings
from nonebot_plugin_gh_automation.github import GitHub
from nonebot_plugin_gh_automation.state import StateStore
from nonebot_plugin_gh_automation.watcher import ReleaseWatcher

PAYLOAD = b"asset contents"


def release(rid, *, assets=(), draft=False, prerelease=False):
    return {
        "id": rid,
        "tag_name": f"v{rid}",
        "draft": draft,
        "prerelease": prerelease,
        "published_at": None if draft else f"2026-12-05T00:00:{rid:02}Z",
        "assets": [
            {"id": aid, "name": name, "size": len(PAYLOAD), "state": state}
            for aid, name, state in assets
        ],
        "zipball_url": "https://api.github.com/repos/foo/bar/zipball/v1",
        "tarball_url": "https://api.github.com/repos/foo/bar/tarball/v1",
    }


class FakeBot:
    def __init__(self):
        self.calls = []
        self.fail_groups = set()
        self.has_folder = True

    async def call_api(self, name, **params):
        self.calls.append((name, params))
        if name == "get_group_root_files":
            return {"folders": [{"folder_name": "Releases", "folder_id": "/qq-releases"}]
                    if self.has_folder else []}
        assert name == "upload_group_file"
        assert Path(params["file"]).read_bytes() == PAYLOAD
        if params["group_id"] in self.fail_groups:
            raise RuntimeError("NapCat test upload failure")
        return {"file_id": "test-file"}

    def uploads(self):
        return [params for name, params in self.calls if name == "upload_group_file"]


def settings_for(tmp_path, repositories, **kwargs):
    return Settings(
        repositories=repositories, state_file=tmp_path / "state.json", cache_dir=tmp_path / "cache",
        **kwargs,
    )


def test_baseline_assets_only_partial_retry_and_restart(tmp_path):
    old = release(1, assets=[(10, "old.zip", "uploaded")])
    new = release(2, assets=[(20, "app.tar.gz", "uploaded"), (21, "label", "starter")])
    releases = {"foo/bar": [old], "other/project": []}
    downloads = []

    def handle(request):
        repo = "/".join(request.url.path.split("/")[2:4])
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=releases[repo])
        assert request.url.path.endswith("/releases/assets/20")
        downloads.append(repo)
        return httpx.Response(200, content=PAYLOAD)

    settings = settings_for(tmp_path, [
        {"repo": "foo/bar", "targets": [{"group_id": 1, "folder": "Releases"},
                                         {"group_id": 2, "folder_id": "/qq-other"}]},
        {"repo": "other/project", "targets": [{"group_id": 3, "folder_id": "/qq-project"}]},
    ])
    bot = FakeBot()
    bot.fail_groups.add(2)

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            github = GitHub(client, None, 100)
            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: bot)
            await watcher.poll()
            assert not bot.calls
            assert not downloads
            assert set(StateStore(settings.state_file).state.repositories) == {"foo/bar", "other/project"}

            releases["foo/bar"] = [new, old]
            await watcher.poll()
            assert downloads == ["foo/bar"]
            uploads = bot.uploads()
            assert [(upload["group_id"], upload["folder"], upload["name"]) for upload in uploads] == [
                (1, "/qq-releases", "app.tar.gz"), (2, "/qq-other", "app.tar.gz"),
            ]
            assert uploads[0]["file"] == uploads[1]["file"]
            assert not list(settings.cache_dir.iterdir())

            bot.fail_groups.clear()
            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: bot)
            await watcher.poll()
            await watcher.poll()
            assert [upload["group_id"] for upload in bot.uploads()] == [1, 2, 2]
            assert downloads == ["foo/bar", "foo/bar"]
            assert not list(settings.cache_dir.iterdir())

    asyncio.run(run())


def test_latest_first_run_and_assets_added_after_publish(tmp_path):
    releases = [release(1, assets=[(10, "old.zip", "uploaded")]), release(2),
                release(3, prerelease=True), release(4, draft=True)]
    downloads = []

    def handle(request):
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=releases)
        assert request.url.path.endswith("/releases/assets/20")
        downloads.append(request.url.path)
        return httpx.Response(200, content=PAYLOAD)

    settings = settings_for(tmp_path, [
        {"repo": "foo/bar", "targets": [{"group_id": 1, "folder": "Releases"}]},
    ], first_run="latest")
    bot = FakeBot()
    bot.has_folder = False

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            github = GitHub(client, None, 100)
            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: bot)
            await watcher.poll()
            assert StateStore(settings.state_file).state.repositories["foo/bar"].ignored_releases == {1}
            releases[1] = release(2, assets=[(20, "../artifact.zip", "uploaded")])
            await watcher.poll()
            assert not bot.uploads()
            assert not downloads
            bot.has_folder = True
            await watcher.poll()
            [upload] = bot.uploads()
            assert upload["name"] == ".._artifact.zip"
            assert Path(upload["file"]).parent.parent == settings.cache_dir
            assert not list(settings.cache_dir.iterdir())

    asyncio.run(run())


def test_download_failure_and_cancel_both_remove_local_files(tmp_path):
    published = [release(2, assets=[(20, "pkg", "uploaded")])]
    broken_download = True

    def handle(request):
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=published)
        return httpx.Response(200, content=b"short" if broken_download else PAYLOAD)

    settings = settings_for(tmp_path, [
        {"repo": "foo/bar", "targets": [{"group_id": 1, "folder_id": "/qq-releases"}]},
    ], first_run="latest")

    async def run():
        nonlocal broken_download
        started_upload = asyncio.Event()

        class WaitingBot:
            async def call_api(self, name, **params):
                assert name == "upload_group_file"
                assert Path(params["file"]).read_bytes() == PAYLOAD
                started_upload.set()
                await asyncio.Future()

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            github = GitHub(client, None, 100)
            bot = WaitingBot()
            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: bot)
            await watcher.poll()
            assert not started_upload.is_set()
            assert not list(settings.cache_dir.iterdir())
            broken_download = False
            task = asyncio.create_task(watcher.poll())
            await asyncio.wait_for(started_upload.wait(), timeout=2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not list(settings.cache_dir.iterdir())

    asyncio.run(run())
