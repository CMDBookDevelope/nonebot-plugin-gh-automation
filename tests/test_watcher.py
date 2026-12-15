import asyncio
from pathlib import Path

import httpx
import pytest
from nonebot.adapters.onebot.v11.exception import ActionFailed, NetworkError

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

    async def call_api(self, api, **params):
        self.calls.append((api, params))
        if api == "get_group_root_files":
            return {"folders": [{"folder_name": "Releases", "folder_id": "/qq-releases"}]
                    if self.has_folder else []}
        assert api == "upload_group_file"
        assert Path(params["file"]).read_bytes() == PAYLOAD
        if params["group_id"] in self.fail_groups:
            raise ActionFailed(retcode=1200, message="NapCat test rejection")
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
    ], retry_failed_uploads=True)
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
            await watcher.poll()
            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: bot)
            await watcher.poll()
            assert [upload["group_id"] for upload in bot.uploads()] == [1, 2, 2]
            assert downloads == ["foo/bar", "foo/bar"]
            assert not list(settings.cache_dir.iterdir())

    asyncio.run(run())


@pytest.mark.parametrize("retry", [False, True])
@pytest.mark.parametrize("error", ["network", "napcat_timeout", "rejected"])
def test_upload_failure_attempts_are_persisted_per_destination(tmp_path, retry, error):
    errors = {
        "network": NetworkError("WebSocket call api upload_group_file timeout"),
        "napcat_timeout": ActionFailed(retcode=1200, message="上传等待超时"),
        "rejected": ActionFailed(retcode=1200, message="拒绝上传"),
    }
    published = release(2, assets=[(20, "app.zip", "uploaded")])
    downloads = []
    settings = settings_for(tmp_path, [{"repo": "foo/bar", "targets": [
        {"group_id": 1, "folder": "Releases"},
        {"group_id": 1, "folder_id": "/qq-releases"},
        {"group_id": 2, "folder": "Releases"},
    ]}], first_run="latest", retry_failed_uploads=retry, upload_timeout_seconds=120)

    def handle(request):
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=[published])
        downloads.append(request.url.path)
        return httpx.Response(200, content=PAYLOAD)

    class Bot(FakeBot):
        failed = False

        async def call_api(self, api, **params):
            result = await super().call_api(api, **params)
            if api == "upload_group_file":
                assert params["_timeout"] == 120
                persisted = StateStore(settings.state_file).state.repositories["foo/bar"]
                assert persisted.was_attempted(2, 20, f'{params["group_id"]}:id:/qq-releases')
                if params["group_id"] == 1 and not self.failed:
                    self.failed = True
                    raise errors[error]
            return result

    async def run():
        bot = Bot()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            github = GitHub(client, None, 100)
            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: bot)
            await watcher.poll()
            assert [upload["group_id"] for upload in bot.uploads()] == [1, 2]
            # Restart before retrying to exercise the saved attempt ledger.
            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: bot)
            await watcher.poll()
            await watcher.poll()
            should_retry = retry and error == "rejected"
            assert [upload["group_id"] for upload in bot.uploads()] == ([1, 2, 1] if should_retry else [1, 2])
            assert len(downloads) == (2 if should_retry else 1)
            state = watcher.store.state.repositories["foo/bar"]
            assert state.was_delivered(2, 20, "2:id:/qq-releases")
            assert state.was_attempted(2, 20, "1:id:/qq-releases") == (not should_retry)

    asyncio.run(run())


def test_legacy_name_receipt_prevents_upload_via_folder_id(tmp_path):
    settings = settings_for(tmp_path, [{"repo": "foo/bar", "targets": [
        {"group_id": 1, "folder_id": "/qq-releases"},
        {"group_id": 1, "folder": "Releases"},
    ]}], first_run="latest")
    settings.state_file.write_text(
        '{"version":1,"repositories":{"foo/bar":{"delivered":{"2":{"20":["1:name:Releases"]}}}}}',
    )
    published = release(2, assets=[(20, "app.zip", "uploaded")])

    def handle(request):
        assert request.url.path.endswith("/releases")
        return httpx.Response(200, json=[published])

    async def run():
        bot = FakeBot()
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            watcher = ReleaseWatcher(settings, GitHub(client, None, 100), StateStore(settings.state_file), lambda: bot)
            await watcher.poll()
            assert not bot.uploads()
            stored = StateStore(settings.state_file).state.repositories["foo/bar"]
            assert stored.was_delivered(2, 20, "1:id:/qq-releases")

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


@pytest.mark.parametrize("mode", ["skip_existing", "latest"])
@pytest.mark.parametrize("restart", [False, True])
def test_resume_skips_offline_backlog_and_keeps_polling(tmp_path, mode, restart):
    releases = []
    requests = []
    bot = FakeBot()
    connected = bot
    settings = settings_for(tmp_path, [
        {"repo": "foo/bar", "targets": [{"group_id": 1, "folder_id": "/qq-releases"}]},
    ], first_run=mode)

    def handle(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/releases"):
            return httpx.Response(200, json=releases)
        return httpx.Response(200, content=PAYLOAD)

    async def run():
        nonlocal connected
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            github = GitHub(client, None, 100)
            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: connected)
            await watcher.poll()
            bot.fail_groups.add(1)
            releases.append(release(1, assets=[(10, "failed-before-disconnect.zip", "uploaded")]))
            await watcher.poll()
            bot.calls.clear()
            bot.fail_groups.clear()

            connected = None
            if restart:
                watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: connected)
            else:
                watcher.bot_disconnected(bot)
            releases.extend([
                release(2, assets=[(20, "older-offline.zip", "uploaded")]),
                release(3, assets=[(30, "latest-offline.zip", "uploaded")]),
            ])
            requests.clear()
            if restart:
                await watcher.poll()
                assert not requests

            # Reconnect with the same object and no poll during the outage.
            connected = bot
            await watcher.poll()
            await watcher.poll()
            expected = ["latest-offline.zip"] if mode == "latest" else []
            assert [upload["name"] for upload in bot.uploads()] == expected
            assert set(StateStore(settings.state_file).state.repositories["foo/bar"].ignored_releases) == (
                {1, 2} if mode == "latest" else {1, 2, 3}
            )

            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: connected)
            await watcher.poll()
            releases.extend([
                release(4, assets=[(40, "new-first.zip", "uploaded")]),
                release(5, assets=[(50, "new-second.zip", "uploaded")]),
            ])
            await watcher.poll()
            assert [upload["name"] for upload in bot.uploads()] == expected + ["new-first.zip", "new-second.zip"]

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
            async def call_api(self, api, **params):
                assert api == "upload_group_file"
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
            assert watcher.auto_progress is None
            assert not list(settings.cache_dir.iterdir())
            watcher = ReleaseWatcher(settings, github, StateStore(settings.state_file), lambda: bot)
            await asyncio.wait_for(watcher.poll(), timeout=2)
            assert watcher.store.state.repositories["foo/bar"].was_attempted(2, 20, "1:id:/qq-releases")

    asyncio.run(run())
