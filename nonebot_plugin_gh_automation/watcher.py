from __future__ import annotations

import asyncio
import re
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from nonebot import logger
from nonebot.adapters.onebot.v11 import Bot
from nonebot.adapters.onebot.v11.exception import ActionFailed, ApiNotAvailable

from .config import Repository, Settings, Target
from .github import Asset, GitHub, GitHubError, Release
from .state import RepositoryState, StateStore


class FolderError(RuntimeError):
    pass


async def find_folder(bot: Bot, target: Target) -> str:
    if target.folder_id is not None:
        return target.folder_id
    data = await bot.call_api("get_group_root_files", group_id=target.group_id)
    if not isinstance(data, dict) or not isinstance(data.get("folders"), list):
        raise FolderError("get_group_root_files 未返回有效的 folders 列表")
    matches = [
        folder.get("folder_id")
        for folder in data["folders"]
        if isinstance(folder, dict) and folder.get("folder_name") == target.folder
    ]
    if len(matches) == 1 and isinstance(matches[0], str) and matches[0] not in {"", "/"}:
        return matches[0]
    if not matches:
        raise FolderError(f"群文件根目录中找不到 {target.folder!r}，请创建文件夹或填写 folder_id")
    raise FolderError(f"文件夹 {target.folder!r} 的 ID 不明确，请填写 folder_id")


def display_name(asset: Asset) -> str:
    name = re.sub(r"[\\/\x00-\x1f\x7f]", "_", asset.name).strip()
    return name if name not in {"", ".", ".."} else f"asset-{asset.id}"


def delivery_key(target: Target, folder_id: str) -> str:
    return f"{target.group_id}:id:{folder_id}"


def is_retryable_rejection(exc: Exception) -> bool:
    if isinstance(exc, ApiNotAvailable):
        return True
    if not isinstance(exc, ActionFailed):
        return False
    details = repr(exc).casefold()
    return not any(hint in details for hint in ("timeout", "timed out", "time out", "超时", "超時"))


@dataclass(frozen=True)
class FetchResult:
    tag: str
    uploaded: int
    failed: int


@dataclass(frozen=True)
class RemoteDebugResult:
    tag: str
    name: str
    size: int


@dataclass
class TaskProgress:
    name: str
    groups: frozenset[int]
    stage: str = "准备中"
    repo: str | None = None
    tag: str | None = None
    filename: str | None = None
    position: tuple[int, int] | None = None
    written: int = 0
    size: int | None = None

    def set_file(self, filename: str, position: tuple[int, int] | None = None) -> None:
        self.filename = filename
        self.position = position
        self.written = 0
        self.size = None

    def record_bytes(self, written: int) -> None:
        self.written = written


class ReleaseWatcher:
    def __init__(
        self, settings: Settings, github: GitHub, store: StateStore, get_bot: Callable[[], Bot | None],
    ):
        self.settings = settings
        self.github = github
        self.store = store
        self.get_bot = get_bot
        self.auto_progress: TaskProgress | None = None
        self.manual_progress: TaskProgress | None = None
        self.poll_wakeup = asyncio.Event()
        self._bot: Bot | None = None
        self._baselined_repos: set[str] = set()
        self._auto_task: asyncio.Task[None] | None = None

    def cancel_auto(self, group_id: int) -> asyncio.Task[None] | None:
        task = self._auto_task
        progress = self.auto_progress
        if task is not None and progress is not None and group_id in progress.groups:
            if not task.cancelling() and task.cancel():
                return task
        return None

    def bot_disconnected(self, bot: Bot) -> None:
        if bot is not self._bot:
            return
        self._bot = None
        self._baselined_repos.clear()
        task = self._auto_task
        if task is not None and not task.cancelling():
            task.cancel()

    @contextmanager
    def track_manual(self, name: str, group_id: int) -> Iterator[TaskProgress]:
        progress = TaskProgress(name, frozenset({group_id}))
        self.manual_progress = progress
        try:
            yield progress
        finally:
            self.manual_progress = None

    async def poll(self) -> None:
        # If a previous state write failed, finish it before any more uploads.
        self.store.save()
        bot = self.get_bot()
        if bot is not self._bot:
            self._baselined_repos.clear()
            self._bot = bot
        if bot is None:
            return

        folders: dict[str, str | None] = {}
        for repo in self.settings.repositories:
            if bot is not self._bot or bot is not self.get_bot():
                return
            progress = TaskProgress(
                "轮询", frozenset(target.group_id for target in repo.targets), "查询 Release", repo.repo,
            )
            task = asyncio.create_task(self._poll_repository(repo, bot, folders, progress), name="gh-release-auto")
            self._auto_task = task
            self.auto_progress = progress
            try:
                await asyncio.wait((task,))
                if not task.cancelled():
                    task.result()
            except Exception as exc:  # noqa: BLE001 - isolate repository failures
                logger.warning(f"[GH Automation] {repo.repo} 本轮处理失败：{exc}")
                if self.store.dirty:
                    return
            finally:
                if not task.done():
                    if not task.cancelling():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                self._auto_task = None
                self.auto_progress = None

    async def _poll_repository(
        self, repo: Repository, bot: Bot, folders: dict[str, str | None], progress: TaskProgress,
    ) -> None:
        releases = [
            release for release in await self.github.releases(repo.repo)
            if not release.draft and release.published_at is not None
            and (repo.include_prereleases or not release.prerelease)
        ]
        if bot is not self.get_bot():
            return
        releases.sort(key=lambda release: (release.published_at, release.id))
        state = self.store.state.repositories.get(repo.repo)
        if repo.repo not in self._baselined_repos or state is None:
            state = self.store.state.repositories.setdefault(repo.repo, RepositoryState())
            history = releases
            if self.settings.first_run == "latest" and releases:
                history = releases[:-1]
                state.ignored_releases.discard(releases[-1].id)
            state.ignored_releases.update(release.id for release in history)
            self.store.dirty = True
            self.store.save()
            self._baselined_repos.add(repo.repo)
            logger.info(f"[GH Automation] 已为 {repo.repo} 建立基线，跳过 {len(history)} 个历史 Release")
        for release in releases:
            if release.id in state.ignored_releases:
                continue
            # GitHub's generated Source code links are not part of assets.
            assets = [asset for asset in release.assets if asset.state == "uploaded"]
            for index, asset in enumerate(assets, 1):
                if bot is not self.get_bot():
                    return
                progress.groups = frozenset(target.group_id for target in repo.targets)
                progress.tag = release.tag_name
                progress.set_file(display_name(asset), (index, len(assets)))
                progress.stage = "定位群文件夹"
                resolved: dict[str, tuple[Target, str]] = {}
                for target in repo.targets:
                    if target.key not in folders:
                        try:
                            folders[target.key] = await find_folder(bot, target)
                        except Exception as exc:  # noqa: BLE001 - isolate bot API failures
                            folders[target.key] = None
                            logger.warning(f"[GH Automation] 群 {target.group_id} 目标目录解析失败：{exc}")
                    if folder_id := folders[target.key]:
                        key = delivery_key(target, folder_id)
                        resolved.setdefault(key, (target, folder_id))
                        # Promote matching historical folder-name receipts to the canonical key.
                        if state.was_delivered(release.id, asset.id, target.key) and not state.was_delivered(
                            release.id, asset.id, key,
                        ):
                            state.mark_delivered(release.id, asset.id, key)
                            self.store.dirty = True
                self.store.save()
                pending = [
                    destination for key, destination in resolved.items()
                    if not state.was_delivered(release.id, asset.id, key)
                    and not state.was_attempted(release.id, asset.id, key)
                ]
                if pending:
                    progress.groups = frozenset(target.group_id for target, _ in pending)
                    await self._deliver(repo.repo, release, asset, bot, pending, progress, state=state)

    def _save_delivery_state(self) -> None:
        self.store.dirty = True
        self.store.save()

    async def _get_release_assets(
        self, repo: str, version: str, progress: TaskProgress,
    ) -> tuple[Release, list[Asset]]:
        progress.repo = repo
        progress.tag = version
        progress.stage = "查询 Release"
        release = await self.github.get_release(repo, version)
        progress.tag = release.tag_name
        progress.stage = "列出附件"
        return release, await self.github.release_assets(repo, release.id)

    async def fetch(self, bot: Bot, repo: str, version: str, target: Target, progress: TaskProgress) -> FetchResult:
        progress.stage = "定位群文件夹"
        folder_id = await find_folder(bot, target)
        release, assets = await self._get_release_assets(repo, version, progress)
        uploaded = 0
        for index, asset in enumerate(assets, 1):
            progress.set_file(display_name(asset), (index, len(assets)))
            uploaded += await self._deliver(repo, release, asset, bot, [(target, folder_id)], progress)
        return FetchResult(release.tag_name, uploaded, len(assets) - uploaded)

    async def debug_remote(self, repo: str, version: str, progress: TaskProgress) -> RemoteDebugResult:
        release, assets = await self._get_release_assets(repo, version, progress)
        if not assets:
            raise GitHubError(f"{repo}@{release.tag_name} 没有可下载的 Release 附件")
        asset = assets[0]
        name = display_name(asset)
        progress.set_file(name, (1, 1))
        with self._temporary_cache() as tmp:
            await self._download(repo, asset, Path(tmp) / "payload", progress)
        return RemoteDebugResult(release.tag_name, name, asset.size)

    async def debug_push(self, bot: Bot, group_id: int, folder: str | None, progress: TaskProgress) -> None:
        progress.set_file("README.md")
        folder_id = None
        if folder is not None:
            progress.stage = "定位群文件夹"
            folder_id = await find_folder(bot, Target(group_id=group_id, folder=folder))
        readme = files(__package__).joinpath("README.md")
        if not readme.is_file():
            # Running from a source checkout or editable install.
            readme = Path(__file__).resolve().parent.parent / "README.md"
        with self._temporary_cache() as tmp:
            path = Path(tmp) / "README.md"
            path.write_bytes(readme.read_bytes())
            progress.stage = "上传群文件"
            await self._upload(bot, group_id, folder_id, path, "README.md")

    async def _download(self, repo: str, asset: Asset, path: Path, progress: TaskProgress) -> None:
        progress.stage = "下载附件"
        progress.size = asset.size
        await self.github.download(repo, asset, path, on_progress=progress.record_bytes)

    def _temporary_cache(self) -> TemporaryDirectory:
        self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
        return TemporaryDirectory(prefix="gh-release-", dir=self.settings.cache_dir)

    async def _upload(self, bot: Bot, group_id: int, folder_id: str | None, path: Path, name: str) -> None:
        params = {"folder": folder_id} if folder_id is not None else {}
        timeout = self.settings.upload_timeout_seconds
        if timeout is not None:
            params["_timeout"] = timeout
        await bot.call_api(
            "upload_group_file", group_id=group_id, file=self.settings.napcat_path(path), name=name, **params,
        )

    async def _deliver(
        self, repo: str, release: Release, asset: Asset, bot: Bot,
        targets: list[tuple[Target, str]], progress: TaskProgress, *,
        state: RepositoryState | None = None,
    ) -> int:
        uploaded = 0
        name = display_name(asset)
        try:
            temp = self._temporary_cache()
        except OSError as exc:
            logger.warning(f"[GH Automation] {repo}@{release.tag_name} 创建下载缓存失败：{exc}")
            return 0
        with temp as tmp:
            # Never use the remote name as a local filesystem path.
            path = Path(tmp) / "payload"
            try:
                await self._download(repo, asset, path, progress)
            except (GitHubError, OSError) as exc:
                logger.warning(f"[GH Automation] {repo}@{release.tag_name} 下载 {name!r} 失败：{exc}")
                return 0
            progress.stage = "上传群文件"
            for target, folder_id in targets:
                key = delivery_key(target, folder_id)
                if state is not None:
                    state.mark_attempted(release.id, asset.id, key)
                    self._save_delivery_state()
                try:
                    await self._upload(bot, target.group_id, folder_id, path, name)
                except Exception as exc:  # noqa: BLE001 - isolate failure to this destination
                    retry = state is not None and self.settings.retry_failed_uploads and is_retryable_rejection(exc)
                    if retry and state is not None:
                        state.clear_attempt(release.id, asset.id, key)
                        self._save_delivery_state()
                    retry_note = "（下轮重试）" if retry else "（不自动重发）"
                    logger.warning(
                        f"[GH Automation] {repo}@{release.tag_name} 的 {name!r} "
                        f"投递到群 {target.group_id} 未确认成功{retry_note}：{exc}"
                    )
                    continue
                uploaded += 1
                if state is not None:
                    state.mark_delivered(release.id, asset.id, key)
                    state.clear_attempt(release.id, asset.id, key)
                    self._save_delivery_state()
                logger.info(
                    f"[GH Automation] {repo}@{release.tag_name} 的 {name!r} "
                    f"已投递到群 {target.group_id}"
                )
        return uploaded
