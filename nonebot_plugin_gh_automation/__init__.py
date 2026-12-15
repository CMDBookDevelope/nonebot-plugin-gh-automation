from __future__ import annotations

import asyncio
import os
from pathlib import Path

import httpx
from nonebot import get_bots, get_driver, get_plugin_config, logger, on_message
from nonebot.adapters.onebot.v11 import Bot, GroupMessageEvent
from nonebot.adapters.onebot.v11.permission import GROUP_ADMIN, GROUP_OWNER
from nonebot.permission import SUPERUSER
from nonebot.plugin import PluginMetadata
from pydantic import BaseModel

from .commands import (
    CANCEL_USAGE,
    GHC_USAGE,
    STATUS_USAGE,
    format_status,
    ghc_subcommand,
    is_ghc,
    parse_fetch,
    reply,
    run_debug,
    run_fetch,
    select_repository,
)
from .config import load_settings
from .github import GitHub
from .state import StateStore
from .watcher import ReleaseWatcher


class Config(BaseModel):
    gh_automation_config: Path = Path("gh_automation.toml")


__plugin_meta__ = PluginMetadata(
    name="GitHub Release 群文件同步",
    description="自动或手动抓取 GitHub Release 附件并上传到 QQ 群文件夹",
    usage="配置 gh_automation.toml 后可自动同步。在群里发送 @bot ghc 查看命令。",
    type="application",
    homepage="https://github.com/CMDBookDevelope/nonebot-plugin-gh-automation",
    config=Config,
    supported_adapters={"~onebot.v11"},
)

_task: asyncio.Task[None] | None = None
_manual_task: asyncio.Task[None] | None = None
_manual_group_id: int | None = None
_watcher: ReleaseWatcher | None = None
_client: httpx.AsyncClient | None = None

_ghc_matcher = on_message(rule=is_ghc, permission=GROUP_ADMIN | GROUP_OWNER | SUPERUSER)


@_ghc_matcher.handle()
async def _handle_ghc(bot: Bot, event: GroupMessageEvent) -> None:
    global _manual_group_id, _manual_task
    text = ghc_subcommand(event)
    if text is None:
        return
    watcher = _watcher
    if watcher is None:
        await reply(bot, event, "同步插件未启动，请检查 gh_automation.toml 和 NoneBot 日志。")
        return
    if watcher.settings.bot_id is not None and watcher.settings.bot_id != bot.self_id:
        return

    parts = text.split(maxsplit=1)
    command = parts[0] if parts else ""
    if command == "status":
        message = format_status(watcher, event.group_id) if len(parts) == 1 else STATUS_USAGE
        await reply(bot, event, message)
        return
    if command == "cancel":
        scope = parts[1] if len(parts) == 2 else ""
        await reply(bot, event, await _cancel(watcher, event.group_id, scope))
        return
    if command not in {"fetch", "debug"}:
        await reply(bot, event, GHC_USAGE)
        return
    if _manual_task is not None and not _manual_task.done():
        await reply(bot, event, "已有手动任务在运行，请等它结束后再试。")
        return

    if command == "debug":
        _manual_group_id = event.group_id
        _manual_task = asyncio.create_task(run_debug(watcher, bot, event, text), name="gh-release-debug")
        return
    try:
        repo_name, version, folder = parse_fetch(text)
        repo = select_repository(watcher.settings, event.group_id, repo_name, folder)
    except ValueError as exc:
        await reply(bot, event, str(exc))
        return
    _manual_group_id = event.group_id
    _manual_task = asyncio.create_task(
        run_fetch(watcher, bot, event, repo.repo, version, folder), name="gh-release-fetch",
    )


async def _cancel(watcher: ReleaseWatcher, group_id: int, scope: str) -> str:
    if scope not in {"auto", "manual", "all"}:
        return CANCEL_USAGE

    tasks = []
    cancelled = []
    if scope in {"auto", "all"}:
        auto = watcher.cancel_auto(group_id)
        if auto is not None:
            tasks.append(auto)
            cancelled.append("自动同步")
    if scope in {"manual", "all"} and _manual_group_id == group_id:
        manual = _manual_task
        if manual is not None and not manual.cancelling() and manual.cancel():
            tasks.append(manual)
            cancelled.append("手动任务")
    if not tasks:
        return "当前群没有可取消的任务。"
    await asyncio.wait(tasks)
    return f"已取消{'、'.join(cancelled)}。"


def _select_bot(bot_id: str | None) -> Bot | None:
    bots = [bot for bot in get_bots().values() if isinstance(bot, Bot)]
    if bot_id is not None:
        return next((bot for bot in bots if bot.self_id == bot_id), None)
    return bots[0] if len(bots) == 1 else None


@get_driver().on_bot_connect
async def _bot_connected(bot: Bot) -> None:
    watcher = _watcher
    if watcher is not None and bot is watcher.get_bot():
        watcher.poll_wakeup.set()


@get_driver().on_bot_disconnect
async def _bot_disconnected(bot: Bot) -> None:
    watcher = _watcher
    if watcher is not None:
        watcher.bot_disconnected(bot)
        if watcher.get_bot() is not None:
            watcher.poll_wakeup.set()


async def _run(watcher: ReleaseWatcher) -> None:
    while True:
        watcher.poll_wakeup.clear()
        try:
            await watcher.poll()
        except Exception as exc:  # noqa: BLE001 - keep the background loop alive
            logger.warning(f"[GH Automation] 本轮同步失败：{exc}")
        try:
            await asyncio.wait_for(watcher.poll_wakeup.wait(), timeout=watcher.settings.poll_interval_seconds)
        except TimeoutError:
            pass


@get_driver().on_startup
async def _startup() -> None:
    global _client, _task, _watcher
    if _task is not None:
        return
    path = get_plugin_config(Config).gh_automation_config
    try:
        settings = load_settings(path)
        store = StateStore(settings.state_file)
    except (OSError, ValueError) as exc:
        logger.error(f"[GH Automation] 无法读取配置或状态，同步未启动（配置 {path}）：{exc}")
        return
    token = os.getenv(settings.github_token_env, "").strip() or None
    _client = httpx.AsyncClient(timeout=httpx.Timeout(60, connect=15))
    github = GitHub(_client, token, settings.max_asset_size_mb * 1024 * 1024, mirror=settings.mirror)
    _watcher = ReleaseWatcher(settings, github, store, lambda: _select_bot(settings.bot_id))
    _task = asyncio.create_task(_run(_watcher), name="gh-release-watcher")
    logger.info(f"[GH Automation] 已启动，监控 {len(settings.repositories)} 个 GitHub 仓库")


@get_driver().on_shutdown
async def _shutdown() -> None:
    global _client, _manual_group_id, _manual_task, _task, _watcher
    _watcher = None
    tasks = [task for task in (_manual_task, _task) if task is not None]
    for task in tasks:
        if not task.cancelling():
            task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _manual_task = _task = None
    _manual_group_id = None
    if _client is not None:
        await _client.aclose()
        _client = None
