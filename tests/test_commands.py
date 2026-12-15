import asyncio
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from nonebot.adapters.onebot.v11 import Message, MessageSegment

import nonebot_plugin_gh_automation as plugin
from nonebot_plugin_gh_automation import commands
from nonebot_plugin_gh_automation.config import Settings
from nonebot_plugin_gh_automation.github import GitHub
from nonebot_plugin_gh_automation.state import StateStore
from nonebot_plugin_gh_automation.watcher import ReleaseWatcher


def make_watcher(tmp_path, client, **options):
    settings = Settings(
        repositories=[{"repo": "foo/bar", "targets": [{"group_id": 1, "folder": "软件 更新"}]}],
        cache_dir=tmp_path / "cache", state_file=tmp_path / "state.json", **options,
    )
    return ReleaseWatcher(settings, GitHub(client, None, 1024), StateStore(settings.state_file), lambda: None)


def test_ghc_requires_a_real_mention_and_prefix():
    event = SimpleNamespace(self_id=42, original_message=Message("@42 ghc status"))
    assert not asyncio.run(commands.is_ghc(event))
    event.original_message = MessageSegment.at(7) + MessageSegment.text(" ghc status")
    assert not asyncio.run(commands.is_ghc(event))
    for text in ("fetch latest Releases", "debug remote", "ghcx status"):
        event.original_message = MessageSegment.at(42) + MessageSegment.text(f" {text}")
        assert not asyncio.run(commands.is_ghc(event))
    for text in ("", "fetch latest Releases", "debug remote", "debug push", "status", "cancel all"):
        event.original_message = MessageSegment.at(42) + MessageSegment.text(f" ghc {text}")
        assert asyncio.run(commands.is_ghc(event))
        assert commands.ghc_subcommand(event) == text


@pytest.mark.parametrize("broken", [False, True])
def test_debug_remote_downloads_one_asset_and_never_pushes(tmp_path, broken):
    replies = []
    paths = []

    def handle(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/releases/latest"):
            return httpx.Response(200, json={
                "id": 3, "tag_name": "v3", "draft": False, "prerelease": False,
                "published_at": "2026-12-06T00:00:00Z", "assets": [],
            })
        if request.url.path.endswith("/releases/3/assets"):
            return httpx.Response(200, json=[
                {"id": 9, "name": "incomplete", "size": 3, "state": "starter"},
                {"id": 10, "name": "bundle.zip", "size": 3, "state": "uploaded"},
                {"id": 11, "name": "second.zip", "size": 3, "state": "uploaded"},
            ])
        assert request.url.path.endswith("/releases/assets/10")
        if broken:
            raise httpx.RemoteProtocolError("internal details")
        return httpx.Response(200, content=b"zip")

    class ChatOnlyBot:
        async def send(self, event, message):
            replies.append(str(message))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            watcher = make_watcher(tmp_path, client)
            event = SimpleNamespace(group_id=1)
            await commands.run_debug(watcher, ChatOnlyBot(), event, "debug remote --repo Foo/Bar")
            assert not list(watcher.settings.cache_dir.iterdir())
            assert not watcher.settings.state_file.exists()

    asyncio.run(run())
    assert paths == [
        "/repos/foo/bar/releases/latest", "/repos/foo/bar/releases/3/assets", "/repos/foo/bar/releases/assets/10",
    ]
    if broken:
        assert "下载附件失败：RemoteProtocolError" in replies[-1]
        assert "internal details" not in replies[-1]
    else:
        assert "bundle.zip（3 字节）" in replies[-1]


@pytest.mark.parametrize("folder", [None, "软件 更新"])
def test_debug_push_uses_packaged_readme_and_shared_path_without_github(tmp_path, folder):
    remote_cache = tmp_path / "napcat"
    local_cache = tmp_path / "cache"
    remote_cache.symlink_to(local_cache, target_is_directory=True)
    source_readme = (Path(__file__).resolve().parents[1] / "README.md").read_bytes()
    calls = []
    replies = []

    def offline(request):
        pytest.fail(f"debug push contacted {request.url.host}")

    class FakeBot:
        def __init__(self, watcher):
            self.watcher = watcher

        async def call_api(self, api, **params):
            calls.append(api)
            assert params["group_id"] == 1
            if api == "get_group_root_files":
                return {"folders": [{"folder_name": "软件 更新", "folder_id": "/qq-folder"}]}
            assert api == "upload_group_file"
            if folder is None:
                assert "folder" not in params
            else:
                assert params["folder"] == "/qq-folder"
            assert params["name"] == "README.md"
            status = commands.format_status(self.watcher, 1)
            assert "debug push · 上传群文件 · README.md" in status
            path = Path(params["file"])
            assert path.is_relative_to(remote_cache)
            assert path.read_bytes() == source_readme

        async def send(self, event, message):
            replies.append(str(message))

    async def run():
        async with httpx.AsyncClient(transport=httpx.MockTransport(offline)) as client:
            watcher = make_watcher(tmp_path, client, napcat_cache_dir=str(remote_cache))
            text = f"debug push {folder}" if folder else "debug push"
            await commands.run_debug(watcher, FakeBot(watcher), SimpleNamespace(group_id=1), text)
            assert not list(local_cache.iterdir())
            assert not watcher.settings.state_file.exists()

    asyncio.run(run())
    assert calls == (["get_group_root_files", "upload_group_file"] if folder else ["upload_group_file"])
    assert "README.md 已上传" in replies[-1]


@pytest.mark.parametrize("scope", ["auto", "manual", "all"])
def test_ghc_status_and_cancel_concurrent_downloads(tmp_path, monkeypatch, scope):
    chunk = b"x" * (128 * 1024)
    auto_asset = {"id": 10, "name": "automatic.zip", "size": 2 * len(chunk), "state": "uploaded"}
    debug_asset = {**auto_asset, "id": 11, "name": "debug.zip"}
    release = {
        "id": 3, "tag_name": "v3", "draft": False, "prerelease": False,
        "published_at": "2026-12-06T00:00:00Z", "assets": [auto_asset],
    }
    replies = {}

    class FakeBot:
        self_id = "42"

        async def call_api(self, api, **params):
            if api == "get_group_root_files":
                return {"folders": [{"folder_name": "软件 更新", "folder_id": "/qq-folder"}]}
            assert api == "upload_group_file"
            assert params["name"] == "automatic.zip"

        async def send(self, event, message):
            replies[event.group_id] = str(message)

    def event(group_id, text):
        return SimpleNamespace(
            group_id=group_id, self_id=42,
            original_message=MessageSegment.at(42) + MessageSegment.text(f" {text}"),
        )

    async def run():
        paused = {"10": asyncio.Event(), "11": asyncio.Event()}
        resume = asyncio.Event()

        class PausedDownload(httpx.AsyncByteStream):
            def __init__(self, asset_id):
                self.asset_id = asset_id

            async def __aiter__(self):
                yield chunk
                paused[self.asset_id].set()
                await resume.wait()
                yield chunk

        def handle(request):
            path = request.url.path
            if path.endswith("/releases"):
                return httpx.Response(200, json=[release])
            if path.endswith("/releases/latest"):
                return httpx.Response(200, json=release)
            if path.endswith("/releases/3/assets"):
                return httpx.Response(200, json=[debug_asset])
            return httpx.Response(200, stream=PausedDownload(path.rsplit("/", 1)[-1]))

        async with httpx.AsyncClient(transport=httpx.MockTransport(handle)) as client:
            watcher = make_watcher(tmp_path, client, first_run="latest")
            watcher.github.max_bytes = 2 * len(chunk)
            bot = FakeBot()
            watcher.get_bot = lambda: bot
            monkeypatch.setattr(plugin, "_watcher", watcher)
            monkeypatch.setattr(plugin, "_manual_task", None)
            auto = asyncio.create_task(watcher.poll())
            await plugin._handle_ghc(bot, event(1, "ghc debug remote"))
            manual = plugin._manual_task
            assert manual is not None
            await asyncio.wait_for(asyncio.gather(*(ready.wait() for ready in paused.values())), timeout=2)

            await plugin._handle_ghc(bot, event(1, "ghc status"))
            auto_line, manual_line = replies[1].splitlines()
            assert "自动同步" in auto_line and "automatic.zip" in auto_line
            assert "debug remote" in manual_line and "debug.zip" in manual_line
            assert all("131,072/262,144 字节（50%）" in line for line in (auto_line, manual_line))

            await plugin._handle_ghc(bot, event(2, "ghc status"))
            assert replies[2].count("当前群暂无任务") == 2
            await plugin._handle_ghc(bot, event(2, "ghc cancel all"))
            assert replies[2] == "当前群没有可取消的任务。"
            assert not manual.done()
            assert watcher.auto_progress is not None

            await plugin._handle_ghc(bot, event(1, f"ghc cancel {scope}"))
            expected = {"auto": "自动同步", "manual": "手动任务", "all": "自动同步、手动任务"}
            assert replies[1] == f"已取消{expected[scope]}。"
            assert manual.cancelled() == (scope in {"manual", "all"})
            assert len(list(watcher.settings.cache_dir.iterdir())) == (0 if scope == "all" else 1)
            resume.set()
            await asyncio.gather(auto, manual, return_exceptions=True)
            await plugin._handle_ghc(bot, event(1, "ghc status"))
            assert replies[1].count("当前群暂无任务") == 2
            assert not list(watcher.settings.cache_dir.iterdir())
            delivered = watcher.store.state.repositories["foo/bar"].was_delivered(3, 10, "1:id:/qq-folder")
            assert delivered == (scope == "manual")
            await watcher.poll()
            assert watcher.store.state.repositories["foo/bar"].was_delivered(3, 10, "1:id:/qq-folder")

    asyncio.run(run())
