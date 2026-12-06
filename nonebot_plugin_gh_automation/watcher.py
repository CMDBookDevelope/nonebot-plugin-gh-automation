from __future__ import annotations

import re
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from tempfile import TemporaryDirectory

from nonebot import logger
from nonebot.adapters.onebot.v11 import Bot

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


@dataclass(frozen=True)
class FetchResult:
    tag: str
    uploaded: int
    failed: int


class ReleaseWatcher:
    def __init__(
        self, settings: Settings, github: GitHub, store: StateStore, get_bot: Callable[[], Bot | None],
    ):
        self.settings = settings
        self.github = github
        self.store = store
        self.get_bot = get_bot

    async def poll(self) -> None:
        # If a previous state write failed, finish it before any more uploads.
        self.store.save()
        folders: dict[str, str | None] = {}
        for repo in self.settings.repositories:
            try:
                await self._poll_repository(repo, folders)
            except Exception as exc:  # noqa: BLE001 - isolate repository failures
                logger.warning(f"[GH Automation] {repo.repo} 本轮处理失败：{exc}")
                if self.store.dirty:
                    return

    async def _poll_repository(self, repo: Repository, folders: dict[str, str | None]) -> None:
        releases = [
            release for release in await self.github.releases(repo.repo)
            if not release.draft and release.published_at is not None
            and (repo.include_prereleases or not release.prerelease)
        ]
        releases.sort(key=lambda release: (release.published_at, release.id))
        state = self.store.state.repositories.get(repo.repo)
        if state is None:
            history = releases if self.settings.first_run == "skip_existing" else releases[:-1]
            state = RepositoryState(ignored_releases={release.id for release in history})
            self.store.state.repositories[repo.repo] = state
            self.store.dirty = True
            self.store.save()
            logger.info(f"[GH Automation] 已为 {repo.repo} 建立基线，跳过 {len(history)} 个历史 Release")
        for release in releases:
            if release.id in state.ignored_releases:
                continue
            for asset in release.assets:
                # GitHub's generated Source code (zip/tar.gz) links are not part of assets.
                if asset.state != "uploaded":
                    continue
                pending = [
                    target for target in repo.targets
                    if not state.was_delivered(release.id, asset.id, target.key)
                ]
                if not pending:
                    continue
                bot = self.get_bot()
                if bot is None:
                    logger.warning(f"[GH Automation] {repo.repo} 投递待重试：没有可用的指定 OneBot v11 机器人")
                    return
                resolved: list[tuple[Target, str]] = []
                for target in pending:
                    if target.key not in folders:
                        try:
                            folders[target.key] = await find_folder(bot, target)
                        except Exception as exc:  # noqa: BLE001 - isolate bot API failures
                            folders[target.key] = None
                            logger.warning(f"[GH Automation] 群 {target.group_id} 目标目录解析失败：{exc}")
                    if folder_id := folders[target.key]:
                        resolved.append((target, folder_id))
                if resolved:
                    record = partial(self._record_delivery, state, release.id, asset.id)
                    await self._deliver(repo.repo, release, asset, bot, resolved, on_uploaded=record)

    def _record_delivery(self, state: RepositoryState, release_id: int, asset_id: int, target: Target) -> None:
        state.mark_delivered(release_id, asset_id, target.key)
        self.store.dirty = True
        self.store.save()

    async def fetch(self, bot: Bot, repo: str, version: str, target: Target) -> FetchResult:
        folder_id = await find_folder(bot, target)
        release = await self.github.get_release(repo, version)
        assets = await self.github.release_assets(repo, release.id)
        uploaded = 0
        for asset in assets:
            uploaded += await self._deliver(repo, release, asset, bot, [(target, folder_id)])
        return FetchResult(release.tag_name, uploaded, len(assets) - uploaded)

    async def _deliver(
        self, repo: str, release: Release, asset: Asset, bot: Bot,
        targets: list[tuple[Target, str]], *, on_uploaded: Callable[[Target], None] | None = None,
    ) -> int:
        uploaded = 0
        name = display_name(asset)
        try:
            self.settings.cache_dir.mkdir(parents=True, exist_ok=True)
            temp = TemporaryDirectory(prefix="gh-release-", dir=self.settings.cache_dir)
        except OSError as exc:
            logger.warning(f"[GH Automation] {repo}@{release.tag_name} 创建下载缓存失败：{exc}")
            return 0
        with temp as tmp:
            # Never use the remote name as a local filesystem path.
            path = Path(tmp) / "payload"
            try:
                await self.github.download(repo, asset, path)
            except (GitHubError, OSError) as exc:
                logger.warning(f"[GH Automation] {repo}@{release.tag_name} 下载 {name!r} 失败：{exc}")
                return 0
            file = self.settings.napcat_path(path)
            for target, folder_id in targets:
                try:
                    await bot.call_api(
                        "upload_group_file", group_id=target.group_id, folder=folder_id,
                        file=file, name=name,
                    )
                except Exception as exc:  # noqa: BLE001 - retry this target independently
                    logger.warning(
                        f"[GH Automation] {repo}@{release.tag_name} 的 {name!r} "
                        f"投递到群 {target.group_id} 失败：{exc}"
                    )
                    continue
                uploaded += 1
                if on_uploaded is not None:
                    on_uploaded(target)
                logger.info(
                    f"[GH Automation] {repo}@{release.tag_name} 的 {name!r} "
                    f"已投递到群 {target.group_id}"
                )
        return uploaded
