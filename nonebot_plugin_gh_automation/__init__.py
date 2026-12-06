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
    fetch_text,
    is_fetch,
    parse_fetch,
    reply_fetch,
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
    usage="配置 gh_automation.toml 后可自动同步，也可在群里发送 @bot fetch latest 文件夹。",
    type="application",
    homepage="https://github.com/CMDBookDevelope/nonebot-plugin-gh-automation",
    config=Config,
    supported_adapters={"~onebot.v11"},
)

_task: asyncio.Task[None] | None = None
_fetch_task: asyncio.Task[None] | None = None
_watcher: ReleaseWatcher | None = None
_client: httpx.AsyncClient | None = None

_fetch_matcher = on_message(rule=is_fetch, permission=GROUP_ADMIN | GROUP_OWNER | SUPERUSER)


@_fetch_matcher.handle()
async def _handle_fetch(bot: Bot, event: GroupMessageEvent) -> None:
    global _fetch_task
    watcher = _watcher
    if watcher is None:
        await reply_fetch(bot, event, "同步插件未启动，请检查 gh_automation.toml 和 NoneBot 日志。")
        return
    if watcher.settings.bot_id is not None and watcher.settings.bot_id != bot.self_id:
        return
    try:
        repo_name, version, folder = parse_fetch(fetch_text(event))
        repo = select_repository(watcher.settings, event.group_id, repo_name, folder)
    except ValueError as exc:
        await reply_fetch(bot, event, str(exc))
        return
    if _fetch_task is not None and not _fetch_task.done():
        await reply_fetch(bot, event, "已有手动抓取任务在运行，请等它结束后再试。")
        return
    _fetch_task = asyncio.create_task(
        run_fetch(watcher, bot, event, repo.repo, version, folder), name="gh-release-fetch",
    )


def _select_bot(bot_id: str | None) -> Bot | None:
    bots = [bot for bot in get_bots().values() if isinstance(bot, Bot)]
    if bot_id is not None:
        return next((bot for bot in bots if bot.self_id == bot_id), None)
    return bots[0] if len(bots) == 1 else None


async def _run(watcher: ReleaseWatcher) -> None:
    while True:
        try:
            await watcher.poll()
        except Exception as exc:  # noqa: BLE001 - keep the background loop alive
            logger.warning(f"[GH Automation] 本轮同步失败：{exc}")
        await asyncio.sleep(watcher.settings.poll_interval_seconds)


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
    github = GitHub(_client, token, settings.max_asset_size_mb * 1024 * 1024)
    _watcher = ReleaseWatcher(settings, github, store, lambda: _select_bot(settings.bot_id))
    _task = asyncio.create_task(_run(_watcher), name="gh-release-watcher")
    logger.info(f"[GH Automation] 已启动，监控 {len(settings.repositories)} 个 GitHub 仓库")


@get_driver().on_shutdown
async def _shutdown() -> None:
    global _client, _fetch_task, _task, _watcher
    _watcher = None
    tasks = [task for task in (_fetch_task, _task) if task is not None]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    _fetch_task = _task = None
    if _client is not None:
        await _client.aclose()
        _client = None
