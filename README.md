# GitHub Release 群文件同步

NoneBot 2 插件：轮询一个或多个 GitHub 仓库，把新 Release 的附件上传到 NapCatQQ 的指定群文件夹，也支持在群里手动发起抓取。只下载 Release 附件，不下载 GitHub 自动生成的 **Source code (zip / tar.gz)**；发布者手动上传的 `.zip`、`.tar.gz` 照常同步。自动同步不会发送群聊提示。

## 安装

需要 Python 3.11+、已接入 NapCatQQ 的 NoneBot 2，以及已注册的 OneBot v11 适配器。在 NoneBot 使用的 Python 环境执行：

```bash
python -m pip install nonebot-plugin-gh-automation
```

在 NoneBot 项目的 `pyproject.toml` 已有的 `[tool.nonebot]` 配置中，把 `nonebot_plugin_gh_automation` 加入 `plugins` 列表，例如：

```toml
[tool.nonebot]
plugins = ["nonebot_plugin_gh_automation"]
```

如果是手写启动脚本，在 `nonebot.init()` 和注册 OneBot v11 适配器之后调用 `nonebot.load_plugin("nonebot_plugin_gh_automation")`。插件不会自行建立 QQ 连接。

## 配置

在 **NoneBot 的工作目录**创建 `gh_automation.toml`（可复制仓库里的 [配置示例](gh_automation.example.toml)）：

```toml
poll_interval_seconds = 300
first_run = "skip_existing"

[[repositories]]
repo = "owner/project"

[[repositories.targets]]
group_id = 123456789
folder = "软件更新"
```

可以为同一仓库添加多段 `[[repositories.targets]]`，也可以继续添加 `[[repositories]]` 监听其他仓库。修改配置后重启 NoneBot。要改配置路径，在 NoneBot 的 `.env` 或 `.env.prod` 设置 `GH_AUTOMATION_CONFIG=/path/to/gh_automation.toml`。

- **群文件夹**：先在 QQ 群文件根目录创建目标文件夹，确保机器人账号有上传权限。`folder` 必须是根目录下文件夹的准确名称；也可改用 `folder_id` 直接指定目录 ID，两者只能配置一个。找不到目录时不会回退到群文件根目录。
- **历史版本**：`first_run = "skip_existing"`（默认）从仓库首次成功查询后的新版本开始；`first_run = "latest"` 则额外同步当时最新的一个符合条件的 Release。已有状态时重启不会重设基线。草稿始终忽略；预发布在对应仓库配置 `include_prereleases = true` 后纳入。
- **GitHub 凭据**：公开仓库可以匿名访问；监听多个仓库或频繁轮询时，建议给 NoneBot **进程环境**设置 `GITHUB_TOKEN` 以提高 API 配额。私有仓库需要能访问对应仓库的 Token（细粒度 PAT 的仓库 Contents 只读权限即可）。也可通过 `github_token_env` 更改环境变量名称，不要把 Token 写进 TOML。同步私有仓库会把文件共享给目标 QQ 群成员，请先确认权限。
- **多个机器人**：设置 `bot_id = "机器人QQ号"` 选择上传账号。不指定时仅在恰好有一个 OneBot v11 机器人在线时上传。
- **Docker / 分容器**：附件在 NoneBot 下载、由 NapCat 读取，所以两端必须能访问同一份文件。把同一共享目录挂载到两端，并设置 `cache_dir` 为 NoneBot 侧路径、`napcat_cache_dir` 为 NapCat 侧绝对路径。若两端看到的绝对路径相同，可省略 `napcat_cache_dir`。临时目录仅供创建账号访问；请确保 NapCat 进程有穿越目录和读取文件的权限（例如使用同一有效 UID）。只连上 WebSocket 不会自动共享磁盘。
- **大小及频率**：`max_asset_size_mb` 默认 2048（MiB）；群文件仍受 QQ 侧的权限、单文件大小和容量限制。`poll_interval_seconds` 默认 300，最小 30；轮询完成后等待该间隔再检查，避免重叠。大型仓库的 Release 列表可能需要分页并消耗更多 API 配额。

## 在群里手动抓取

实际 @ 机器人后发送以下指令（不需要 `/`）：

```text
@bot fetch latest AAA
@bot fetch v1.2.3 软件 更新
@bot fetch --repo owner/project latest AAA
```

- `latest` 使用 GitHub 标记的最新正式 Release；也可以填写准确的 Release tag（如 `v1.2.3` 或 `release/v1.2.3`），手动按 tag 可以抓取已发布的预发布版本。若标签本身叫 `latest`，请写 `tag:latest`。
- 命令只接受群主、群管理员或 NoneBot 超级用户，并只会抓取配置了当前群的仓库。当前群只有一个仓库时自动选用；有多个时，优先按配置中的目标文件夹名称匹配唯一仓库，否则要加 `--repo owner/project`。
- 文件夹必须已存在于当前群的群文件根目录。名称可以包含空格，不需要引号，也可以和自动同步用的文件夹不同。
- 抓取结束后会在群里报告上传成功和失败的数量。手动抓取不读取或修改自动同步的去重状态，重复运行会再次上传附件。每个 NoneBot 进程同时只接受一个手动任务。

## 状态和重试

下载后会校验附件大小及 GitHub 提供的 SHA-256（若有）。每个附件只下载一次再依次投递给本轮的目标群，上传结束或失败后清理该附件的临时文件。目标失败时下轮重试；已成功投递的附件不会因为其他目标失败而重传。新 Release 发布后再补传到 GitHub 的附件也会在后续轮询中同步。

请保留状态文件（默认 `.gh-automation-state.json`），且只用一个 NoneBot 进程处理同一配置。`state_file` 和 `cache_dir` 的相对路径以 TOML 所在目录为准。状态文件与临时附件分开；正常停止不需要手工清理。强制杀死进程可能留下 `gh-release-*` 临时目录；确认没有运行中的同步任务后可清理。若 NapCat 实际上传成功但连接在返回结果前断开，或者进程在状态落盘前被强制停止，下轮可能重传。

群文件 API 参考：[koishi-plugin-qq-tools-mywl](https://github.com/MYwl-yyds/koishi-plugin-qq-tools-mywl#readme)。

## 许可证

[GPL-3.0](LICENSE)。
