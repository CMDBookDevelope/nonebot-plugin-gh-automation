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
- **历史版本**：启动或重新连上 OneBot 后，每个仓库重新建立一次基线。`first_run = "skip_existing"`（默认）跳过当时已有的所有 Release。`first_run = "latest"` 只同步当时最新的一个符合条件的 Release，已上传的附件按状态文件去重。草稿始终忽略，预发布在对应仓库配置 `include_prereleases = true` 后纳入。随后继续轮询新发布的 Release。
- **GitHub 凭据**：公开仓库可以匿名访问；监听多个仓库或频繁轮询时，建议给 NoneBot **进程环境**设置 `GITHUB_TOKEN` 以提高 API 配额。私有仓库需要能访问对应仓库的 Token（细粒度 PAT 的仓库 Contents 只读权限即可）。也可通过 `github_token_env` 更改环境变量名称，不要把 Token 写进 TOML。同步私有仓库会把文件共享给目标 QQ 群成员，请先确认权限。
- **附件下载镜像**：在 `gh_automation.toml` 的第一个 `[[repositories]]` 前添加 `mirror = "https://gh-proxy.org/https://github.com/"`。插件把公开 Release 附件 URL 中的 `https://github.com/` 替换为该前缀。自动同步、`ghc fetch` 和 `ghc debug remote` 都使用此设置。仓库可见性与 Release 信息由 GitHub 官方 API 查询，私有附件由官方 API 下载。GitHub Token 只用于官方 API 请求。
- **多个机器人**：设置 `bot_id = "机器人QQ号"` 选择上传账号。不指定时仅在恰好有一个 OneBot v11 机器人在线时上传。
- **Docker / 分容器**：附件在 NoneBot 下载、由 NapCat 读取，所以两端必须能访问同一份文件。把同一共享目录挂载到两端，并设置 `cache_dir` 为 NoneBot 侧路径、`napcat_cache_dir` 为 NapCat 侧绝对路径。若两端看到的绝对路径相同，可省略 `napcat_cache_dir`。临时目录仅供创建账号访问；请确保 NapCat 进程有穿越目录和读取文件的权限（例如使用同一有效 UID）。只连上 WebSocket 不会自动共享磁盘。
- **上传重试**：`retry_failed_uploads = false`（默认）关闭自动上传重试。设为 `true` 时，只有 NapCat 明确返回非超时失败，或 OneBot 确认上传 API 不可用，才会在下一轮重试。超时、断线或上传请求发出后取消，结果可能不明，均不会自动补发。确认群文件确实缺失后，可使用 `ghc fetch` 手动补传。
- **上传回执超时**：`upload_timeout_seconds = 120` 可延长等待 NapCat 上传回执的时间，适合大文件。不配置则沿用 OneBot 的默认 API 超时。
- **大小及频率**：`max_asset_size_mb` 默认 2048（MiB）；群文件仍受 QQ 侧的权限、单文件大小和容量限制。`poll_interval_seconds` 默认 300，最小 30；轮询完成后等待该间隔再检查，避免重叠。大型仓库的 Release 列表可能需要分页并消耗更多 API 配额。

## 群命令

在群里实际 @ 机器人后发送 `ghc` 查看帮助。群主、群管理员和 NoneBot 超级用户可以使用这些命令。

### 手动抓取

```text
@bot ghc fetch latest AAA
@bot ghc fetch v1.2.3 软件 更新
@bot ghc fetch --repo owner/project latest AAA
```

- `latest` 使用 GitHub 标记的最新正式 Release；也可以填写准确的 Release tag（如 `v1.2.3` 或 `release/v1.2.3`），手动按 tag 可以抓取已发布的预发布版本。若标签本身叫 `latest`，请写 `tag:latest`。
- 只会抓取配置了当前群的仓库。当前群只有一个仓库时自动选用；有多个时，优先按配置中的目标文件夹名称匹配唯一仓库，否则要加 `--repo owner/project`。
- 文件夹必须已存在于当前群的群文件根目录。名称可以包含空格，不需要引号，也可以和自动同步用的文件夹不同。
- 抓取结束后会在群里报告上传成功和失败的数量。手动抓取不读取或修改自动同步的去重状态，重复运行会再次上传附件。每个 NoneBot 进程同时只接受一个手动任务。

### 分开排查下载和上传

```text
@bot ghc debug remote
@bot ghc debug remote --repo owner/project v1.2.3
@bot ghc debug push 软件 更新
@bot ghc debug push
```

- `ghc debug remote` 默认查询最新正式 Release，也可指定 tag。它从当前群配置的仓库中选择，有多个仓库时需加 `--repo`。只下载第一个已上传的附件到 `cache_dir` 下的临时目录，校验后清理。成功时回报附件名和大小。若收到 `RemoteProtocolError`，回执会标明错误发生在查询 Release、列出附件或下载附件的阶段。
- `ghc debug push [文件夹]` 把插件自带的 `README.md` 上传到当前群。文件夹名称可以包含空格，须在群文件根目录中已存在。省略文件夹时上传到群文件根目录。该命令使用与正式上传相同的 `cache_dir` / `napcat_cache_dir` 路径映射，每次运行都会尝试上传一份测试文件。
- 两条诊断命令与 `ghc fetch` 共用一个手动任务槽，临时文件在任务结束后清理。

### 查看当前进度

发送 `@bot ghc status` 查看当前群可见的自动同步和手动任务（包括 `debug`）。下载过程显示仓库、版本、附件名、附件序号、已写入字节和总大小。上传期间显示「上传群文件」，等待 NapCat 返回结果。任务运行期间可以重复查询，结束后显示当前群暂无任务。

### 终止任务

```text
@bot ghc cancel auto
@bot ghc cancel manual
@bot ghc cancel all
```

- `auto` 终止当前群可见的仓库同步任务。若该任务正在给多个群投递同一个附件，这次共享任务会一起停止。本轮的其他仓库和后续轮询继续运行。
- `manual` 终止当前群发起的 `ghc fetch` 或诊断任务。`all` 同时终止两类任务。
- 取消会清理临时文件。已经发给 NapCat 的上传请求可能仍会完成，因此不会自动补发。未开始上传的附件仍可在后续轮询中同步。

## 状态和重试

下载后会校验附件大小及 GitHub 提供的 SHA-256（若有）。同一个仓库的附件按实际群号和文件夹 ID 去重：不同群各收一份，同一群文件夹用名称和 ID 重复配置，也只投递一次。临时文件在上传结束或失败后清理。未被基线跳过的 Release 后续增加附件时也会同步。

请保留状态文件（默认 `.gh-automation-state.json`），且只用一个 NoneBot 进程处理同一配置。自动上传发出前会先保存尝试记录；即使超时或重启，也不会把回执丢失当成未上传。`state_file` 和 `cache_dir` 的相对路径以 TOML 所在目录为准。强制杀死进程可能留下 `gh-release-*` 临时目录；确认没有运行中的同步任务后可清理。

群文件 API 参考：[koishi-plugin-qq-tools-mywl](https://github.com/MYwl-yyds/koishi-plugin-qq-tools-mywl#readme)。

## 许可证

[GPL-3.0](LICENSE)。
