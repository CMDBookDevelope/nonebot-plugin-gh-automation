from __future__ import annotations

import asyncio
import os
from contextlib import suppress
from pathlib import Path

import httpx
from nonebot import get_bots, get_driver, get_plugin_config, logger
from nonebot.adapters.onebot.v11 import Bot
from nonebot.plugin import PluginMetadata
from pydantic import BaseModel

from .config import Settings, load_settings
from .github import GitHub
from .state import StateStore
from .watcher import ReleaseWatcher


class Config(BaseModel):
    gh_automation_config: Path = Path("gh_automation.toml")


__plugin_meta__ = PluginMetadata(
    name="GitHub Release 群文件同步",
    description="轮询 GitHub Releases，把附件上传到指定 QQ 群文件夹",
    usage="复制 gh_automation.example.toml 为 gh_automation.toml，配置仓库、群号和文件夹。",
    type="application",
    homepage="https://github.com/CMDBookDevelope/nonebot-plugin-gh-automation",
    config=Config,
    supported_adapters={"~onebot.v11"},
)

_task: asyncio.Task[None] | None = None


def _select_bot(bot_id: str | None) -> Bot | None:
    bots = [bot for bot in get_bots().values() if isinstance(bot, Bot)]
    if bot_id is not None:
        return next((bot for bot in bots if bot.self_id == bot_id), None)
    return bots[0] if len(bots) == 1 else None


async def _run(settings: Settings, store: StateStore) -> None:
    token = os.getenv(settings.github_token_env, "").strip() or None
    async with httpx.AsyncClient(timeout=httpx.Timeout(60, connect=15)) as client:
        github = GitHub(client, token, settings.max_asset_size_mb * 1024 * 1024)
        watcher = ReleaseWatcher(settings, github, store, lambda: _select_bot(settings.bot_id))
        while True:
            try:
                await watcher.poll()
            except Exception as exc:  # noqa: BLE001 - keep the background loop alive
                logger.warning(f"[GH Automation] 本轮同步失败：{exc}")
            await asyncio.sleep(settings.poll_interval_seconds)


@get_driver().on_startup
async def _startup() -> None:
    global _task
    if _task is not None:
        return
    path = get_plugin_config(Config).gh_automation_config
    try:
        settings = load_settings(path)
        store = StateStore(settings.state_file)
    except (OSError, ValueError) as exc:
        logger.error(f"[GH Automation] 无法读取配置或状态，同步未启动（配置 {path}）：{exc}")
        return
    _task = asyncio.create_task(_run(settings, store), name="gh-release-watcher")
    logger.info(f"[GH Automation] 已启动，监控 {len(settings.repositories)} 个 GitHub 仓库")


@get_driver().on_shutdown
async def _shutdown() -> None:
    global _task
    if _task is not None:
        _task.cancel()
        with suppress(asyncio.CancelledError):
            await _task
        _task = None
