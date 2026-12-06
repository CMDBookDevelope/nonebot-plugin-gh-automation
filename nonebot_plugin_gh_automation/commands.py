from __future__ import annotations

from nonebot import logger
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment

from .config import Repository, Settings, Target
from .github import GitHubError
from .watcher import FolderError, ReleaseWatcher

FETCH_USAGE = "用法：@bot fetch <latest|tag> <文件夹>\n或：@bot fetch --repo <owner/repo> <latest|tag> <文件夹>"


def fetch_text(event: GroupMessageEvent) -> str:
    segments = iter(event.original_message)
    for first in segments:
        if not (first.type == "text" and not first.data["text"].strip()):
            break
    else:
        return ""
    if first.type != "at" or str(first.data.get("qq")) != str(event.self_id):
        return ""
    body = list(segments)
    if any(segment.type != "text" for segment in body):
        return ""
    return "".join(segment.data["text"] for segment in body).strip()


async def is_fetch(event: GroupMessageEvent) -> bool:
    return fetch_text(event).split(maxsplit=1)[:1] == ["fetch"]


def parse_fetch(text: str) -> tuple[str | None, str, str]:
    parts = text.split(maxsplit=2)
    if len(parts) != 3:
        raise ValueError(FETCH_USAGE)
    _, version, folder = parts
    if version != "--repo":
        return None, version, folder
    parts = folder.split(maxsplit=2)
    if len(parts) != 3:
        raise ValueError(FETCH_USAGE)
    repo, version, folder = parts
    return repo.lower(), version, folder


def select_repository(settings: Settings, group_id: int, repo: str | None, folder: str) -> Repository:
    candidates = [
        item for item in settings.repositories if any(target.group_id == group_id for target in item.targets)
    ]
    if not candidates:
        raise ValueError("当前群没有配置可用的 GitHub 仓库。")
    if repo is not None:
        for item in candidates:
            if item.repo == repo:
                return item
        raise ValueError("该仓库没有配置给当前群，无法抓取。")
    if len(candidates) == 1:
        return candidates[0]
    matching = [
        item for item in candidates
        if any(target.group_id == group_id and target.folder == folder for target in item.targets)
    ]
    if len(matching) == 1:
        return matching[0]
    repos = "、".join(item.repo for item in candidates)
    raise ValueError(f"当前群有多个仓库，请用 --repo 指定：{repos}\n{FETCH_USAGE}")


async def reply_fetch(bot: Bot, event: GroupMessageEvent, message: str) -> None:
    try:
        await bot.send(event, MessageSegment.text(message))
    except Exception as exc:  # noqa: BLE001 - a failed chat reply should not abort the upload
        logger.warning(f"[GH Automation] 无法向群 {event.group_id} 发送 fetch 回执：{exc}")


async def run_fetch(
    watcher: ReleaseWatcher, bot: Bot, event: GroupMessageEvent, repo: str, version: str, folder: str,
) -> None:
    await reply_fetch(bot, event, f"开始抓取 {repo} 的 {version}，将上传到群文件夹「{folder}」。")
    try:
        target = Target(group_id=event.group_id, folder=folder)
        result = await watcher.fetch(bot, repo, version, target)
    except (GitHubError, FolderError) as exc:
        message = f"抓取失败：{exc}"
    except Exception as exc:  # noqa: BLE001 - report unexpected job failures without exposing details to QQ
        logger.warning(f"[GH Automation] 群 {event.group_id} 手动抓取 {repo} 失败：{exc}")
        message = "抓取失败，请查看 NoneBot 日志。"
    else:
        heading = f"{repo}@{result.tag} →「{folder}」"
        if result.uploaded + result.failed == 0:
            message = f"{heading}：没有可下载的 Release 附件。"
        else:
            message = f"{heading}：已上传 {result.uploaded} 个附件，失败 {result.failed} 个。"
            if result.failed:
                message += "详情请查看 NoneBot 日志。"
    await reply_fetch(bot, event, message)
