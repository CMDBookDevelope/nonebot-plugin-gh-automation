from __future__ import annotations

from nonebot import logger
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent, MessageSegment

from .config import Repository, Settings, Target
from .github import GitHubError
from .watcher import FolderError, ReleaseWatcher, TaskProgress

FETCH_USAGE = (
    "@bot ghc fetch <latest|tag> <文件夹>\n"
    "@bot ghc fetch --repo <owner/repo> <latest|tag> <文件夹>"
)
DEBUG_USAGE = "@bot ghc debug remote [--repo owner/repo] [latest|tag]\n@bot ghc debug push [文件夹]"
STATUS_USAGE = "@bot ghc status"
CANCEL_USAGE = "@bot ghc cancel <auto|manual|all>"
GHC_USAGE = f"用法\n{FETCH_USAGE}\n{DEBUG_USAGE}\n{STATUS_USAGE}\n{CANCEL_USAGE}"


def command_text(event: GroupMessageEvent) -> str:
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


def ghc_subcommand(event: GroupMessageEvent) -> str | None:
    parts = command_text(event).split(maxsplit=1)
    if parts[:1] != ["ghc"]:
        return None
    return parts[1] if len(parts) == 2 else ""


async def is_ghc(event: GroupMessageEvent) -> bool:
    return ghc_subcommand(event) is not None


def format_status(watcher: ReleaseWatcher, group_id: int) -> str:
    auto = watcher.auto_progress
    manual = watcher.manual_progress
    return "\n".join([
        f"自动同步 · {_describe(auto)}" if auto and group_id in auto.groups else "自动同步 · 当前群暂无任务",
        f"手动任务 · {_describe(manual)}" if manual and group_id in manual.groups else "手动任务 · 当前群暂无任务",
    ])


def _describe(progress: TaskProgress) -> str:
    fields = [progress.name, progress.stage]
    if progress.repo:
        fields.append(f"{progress.repo}@{progress.tag}" if progress.tag else progress.repo)
    if progress.filename:
        fields.append(progress.filename)
    if progress.position:
        index, total = progress.position
        fields.append(f"附件 {index}/{total}")
    if progress.size is not None:
        transfer = f"{progress.written:,}/{progress.size:,} 字节"
        if progress.size:
            transfer += f"（{100 * progress.written // progress.size}%）"
        fields.append(transfer)
    return " · ".join(fields)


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


def parse_debug_remote(arguments: str) -> tuple[str | None, str]:
    parts = arguments.split()
    repo = None
    if parts[:1] == ["--repo"]:
        if len(parts) < 2 or parts[1].startswith("--"):
            raise ValueError(DEBUG_USAGE)
        repo = parts[1].lower()
        parts = parts[2:]
    if len(parts) > 1 or (parts and parts[0].startswith("--")):
        raise ValueError(DEBUG_USAGE)
    return repo, parts[0] if parts else "latest"


def select_repository(settings: Settings, group_id: int, repo: str | None, folder: str | None) -> Repository:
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
        if folder is not None and any(target.group_id == group_id and target.folder == folder for target in item.targets)
    ]
    if len(matching) == 1:
        return matching[0]
    repos = "、".join(item.repo for item in candidates)
    usage = DEBUG_USAGE if folder is None else FETCH_USAGE
    raise ValueError(f"当前群有多个仓库，请用 --repo 指定：{repos}\n{usage}")


async def reply(bot: Bot, event: GroupMessageEvent, message: str) -> None:
    try:
        await bot.send(event, MessageSegment.text(message))
    except Exception as exc:  # noqa: BLE001 - a failed chat reply should not abort the upload
        logger.warning(f"[GH Automation] 无法向群 {event.group_id} 发送命令回执：{exc}")


async def run_fetch(
    watcher: ReleaseWatcher, bot: Bot, event: GroupMessageEvent, repo: str, version: str, folder: str,
) -> None:
    with watcher.track_manual("fetch", event.group_id) as progress:
        progress.repo = repo
        progress.tag = version
        await reply(bot, event, f"开始抓取 {repo} 的 {version}，将上传到群文件夹「{folder}」。")
        try:
            target = Target(group_id=event.group_id, folder=folder)
            result = await watcher.fetch(bot, repo, version, target, progress)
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
    await reply(bot, event, message)


async def run_debug(watcher: ReleaseWatcher, bot: Bot, event: GroupMessageEvent, text: str) -> None:
    parts = text.split(maxsplit=2)
    if len(parts) < 2 or parts[1] not in {"remote", "push"}:
        await reply(bot, event, DEBUG_USAGE)
        return
    mode = parts[1]
    arguments = parts[2] if len(parts) == 3 else ""
    if mode == "remote":
        try:
            repo_name, version = parse_debug_remote(arguments)
            repo = select_repository(watcher.settings, event.group_id, repo_name, None)
        except ValueError as exc:
            await reply(bot, event, str(exc))
            return

    try:
        with watcher.track_manual(f"debug {mode}", event.group_id) as progress:
            if mode == "remote":
                progress.repo = repo.repo
                progress.tag = version
                await reply(bot, event, f"开始测试 GitHub 下载（{repo.repo}，{version}）。")
                result = await watcher.debug_remote(repo.repo, version, progress)
                message = f"下载测试成功：{repo.repo}@{result.tag} 的 {result.name}（{result.size} 字节）。"
            else:
                location = f"群文件夹「{arguments}」" if arguments else "群文件根目录"
                await watcher.debug_push(bot, event.group_id, arguments or None, progress)
                message = f"上传测试成功：README.md 已上传到{location}。"
    except (GitHubError, FolderError) as exc:
        message = f"debug {mode} 失败：{exc}"
    except Exception as exc:  # noqa: BLE001 - backend diagnostics belong in NoneBot logs
        logger.warning(f"[GH Automation] 群 {event.group_id} 的 debug {mode} 失败：{exc}")
        message = f"debug {mode} 失败（{type(exc).__name__}），请查看 NoneBot 日志。"
    await reply(bot, event, message)
