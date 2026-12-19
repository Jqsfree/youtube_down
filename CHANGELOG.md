# Changelog

本项目遵循 [语义化版本](https://semver.org/lang/zh-CN/)。

## [Unreleased]

## [1.6.1] - 2026-12-19

- GUI 新增稳定、均衡和高速三档。按平台错开任务，遇到 429 时按服务器要求冷却，再逐步恢复并发。
- 普通公开视频单次解析选格式，合并媒体探测，减少大批量总览的重复读取。CLI 不再因限流自动换节点或刷新身份。
- 包含此前草稿中的 Windows 输出编码和自更新修复、总览保护、CLI 预览和续传校验。
- macOS 构建使用独立 Homebrew 缓存，继续严格检查 FFmpeg 9.1_1。v1.6.0 构建因旧缓存未产生正式发布。
- [下载手册](https://github.com/Jqsfree/youtube_down/blob/v1.6.1/docs/usage.md)

## [1.6.0] - 2026-12-19

- GUI 增加稳定、均衡、高速三档，按平台错开启动。收到 429 后遵守 Retry-After，冷却后逐步恢复并发。
- 普通公开视频在一次提取中完成格式选择，合并下载后媒体探测，减少大批量总览的重复读取。
- CLI 保留并行、限速、预览和断点续传参数，停止因限流或验证自动轮换代理和刷新身份。旧版自动恢复参数仅用于兼容。
- 包含此前草稿中的 Windows 输出编码、更新重启、总览损坏保护和续传校验修复。更新双平台 FFmpeg 构建版本。
- 下载效果取决于网络与平台限制。使用说明见 [下载手册](https://github.com/Jqsfree/youtube_down/blob/v1.6.0/docs/usage.md)。

## [1.5.2] - 2026-11-05

> v1.5.1 已形成独立 Draft，但真实 Windows E2E 发现 `pacing.py` 直接 `print()` 时仍可能触发 CP1252 UnicodeEncodeError。不得修改既有 v1.5.1 标签或安装包。

- CLI 入口统一配置 stdout/stderr 的不可表示字符回退行为，覆盖 `pacing.py` 等公共模块的直接输出，避免仅修复 CLI 自己的 `_print`。
- 新增 Windows CP1252 环境下风控退避消息及 stderr 的离线回归，证明共享模块输出不会导致下载任务异常中断。
- 真实 YouTube 下载仍受 GitHub runner 的 bot/限流影响；未获取真实成功媒体和续传证据前不公开发布。


## [1.5.1] - 2026-11-05

> v1.5.0 草稿在真实联网验收中暴露 Windows CP1252 CLI 输出异常；不得覆盖 v1.5.0 原标签或草稿。本补丁候选需重新构建验收。

- 修复 Windows 非 UTF-8 控制台输出中文时的 `UnicodeEncodeError`：CLI 保留脱敏策略，对不可表示字符回退为反斜杠转义。
- 结构化 `--dry-run` JSON 改为 ASCII-safe 输出，确保 Windows 旧控制台仍可读取和解析。
- CLI 完成或发生异常时释放文件日志句柄，避免临时输出目录在 Windows 删除时发生文件占用。
- 添加 Windows 兼容编码、日志生命周期及预览 JSON 的离线回归测试。
- 限制：GitHub 公共 runner 可能因 YouTube bot/rate 风控无法完成联网下载验收；此时不能宣称真实下载已经通过。


## [1.5.0] - 2026-11-05

> 发布准备记录：此版本构建和原生安装验收以 GitHub Actions 和对应 Release 草稿为准；在草稿正式发布前，不视为已交付安装包。

### 下载体验与恢复

- CLI 新增 `--dry-run` JSON 下载计划，展示新下载与已有媒体复用，预览不创建输出目录或 Cookie 快照；播放列表展开可能联网。
- CLI 续传媒体复用检查要求 ffprobe 返回有效正时长、正确音视频流与最低分辨率，防止只凭文件名/视频尺寸复用损坏文件；此项为轻量媒体探测，不是逐帧校验。

### 文档（2026-11-05）

- 重构 README 为安装/快速开始/版本边界的用户入口；新增使用手册、故障排查、开发验收、架构与 Markdown 规范；修正 BUILD/AGENTS 与当前实现不一致的说明。
- 明确区分源码与已发布安装包、离线回归、联网元数据测试、真实视频 E2E 和原生安装验收。

### 稳定性与工程修复

- 修复总览损坏可能覆盖历史记录的问题；GUI/CLI 在总览不可读取时停止并提供可见错误（PR #6、#7）。
- 修复 CLI 风控熔断时运行中/未开始任务的结果记录；显式定义 GUI/CLI 策略差异，增加 Qt 线程信号与独立真实下载验收入口（PR #7）。
- 修复 Windows 子进程探测黑窗和 PyInstaller onefile 自更新重启环境；本次发布仍以原生安装验收为放行条件（PR #5）。


## [1.4.0] - 2026-10-30

- 批量策略、活动队列和执行控制移入无 Qt 核心，worker 保留线程/信号适配；CLI/GUI 共用完成队列及执行基础，保留各自格式、Cookie 与退避策略。
- 修复总览写入失败导致的批次悬置/并发统计重复、风控熔断遗漏活动待办或不退出、混合及运行中新增浏览器 Cookie 任务绕过串行保护；CLI 中断返回 130。

- 按职责拆出 Cookie IO、工具/媒体验证、错误分类模块，保留 downloader/YoutubeDownloader 原入口；下载策略、输出布局和校验阈值保持兼容。

- 复用日志模块增加 2 MiB/3 份备份轮转、凭据与 URL 脱敏及写入失败保护；GUI 新增“打开日志目录”，CLI 在结果目录保存日志。
- yt-dlp 文件日志记录本地任务编号、平台、阶段和错误类别，不写原始请求头/响应正文；环境缺失规则覆盖 ffmpeg/ffprobe/deno，并优先识别可靠 HTTP 状态。

- PR/main 离线检查、联网冒烟与 tag/手动构建分离；发布仅创建草稿，同版本正式发布或草稿禁止覆盖。
- 运行、测试、打包依赖采用 uv.lock，requirements.txt 由锁文件生成并检查同步；新增工具归档校验和打包后内嵌工具验证，随资产提供构建来源记录。

- Cookie 默认不选择浏览器，GUI 重新读取或 CLI 显式参数才启用；取消 macOS 自动整库导出。
- 导入文件按目标平台生成独立临时副本，避免 yt-dlp 回写用户原文件；显式浏览器导出仅保留支持的平台域名，CLI 会话结束后删除。
- 缺失有效校验清单或资产条目时拒绝自动更新；冲突条目拒绝解析，不支持的 CPU 架构不选择更新包。
- 暂存/恢复按字面文件名匹配；安装脚本使用私有目录，macOS 安全引用路径，Windows 使用 PowerShell 和 JSON 路径数据。
- 双平台真实 v1.3.1→v1.4.0 安装替换与失败回滚已验收；Windows 另验证占用重试和当前用户目录 ACL。

## [1.3.1] - 2026-10-29

- **修复更新检查的报错难以理解**：未认证访问 `api.github.com` 是 60 次/小时/IP，
  公司 NAT 或反复点「检查更新」会撞上 403，旧实现直接弹
  `HTTP Error 403: rate limit exceeded`。现在区分限流 / 404 / 其他 HTTP /
  连接失败 / 超时，给出「稍后再试」或「去 Releases 手动下载」的提示。

## [1.3.0] - 2026-10-29

应用内更新 + 打包图标 + 活动下载队列。**里程碑：从这一版起可以在软件里一键升级。**

> 1.2.0 及更早版本没有更新入口，需手动下载一次 1.3.0。

### 新增

- **应用内更新**（`app_updater.py` + 设置页「检查更新」）
  - 读取 GitHub Releases latest 与本地 `VERSION` 比较，跳过预发布版本。
  - 流式下载对应平台资产，按 API 上报的字节数校验完整性。
  - 若 release 附带 `SHA256SUMS.txt`，强制校验 sha256；不符即删包并报错。
  - Windows 写 `.bat`（`ping` 延迟 + 30 次重命名重试），macOS 写 `.sh`
    （`ditto -x -k` 解压 + `xattr -dr` 去隔离），分离进程执行后退出重启。
  - 替换失败会回滚：把 `.old` 搬回原位并重新拉起，避免旧版新版全丢。
  - 启动后 24 小时内静默检查一次（`QSettings` 键 `update/last_check`）。
  - 源码运行时不自我替换，改为打开 Releases 页面。

- **打包与窗口图标**
  - `assets/icon.svg` 为唯一源文件，`scripts/make_icon.py` 生成
    `icon.png`(1024) / `icon.ico`(7 尺寸，纯 Python PNG-in-ICO) / `icon.icns`(iconutil)。
  - `theme.asset_path()` 兼容 `sys._MEIPASS`，`theme.app_icon()` 在 `main.py` 与主窗口生效。

- **活动下载队列（持续下载）**
  - `BatchDownloadWorker` 从固定列表改为活动队列：`enable_live_queue()` 后
    `run()` 排空会等待新任务（`enqueue()`），空闲 3 秒才退出。
  - 运行中「加入队列」/「粘贴」保持可用，新 ID 直接进当前批次；
    worker 已收尾时返回 `False`，GUI 回退到下一组 `_csv_queue`。
  - `total_changed(int)` 上报新分母，进度条随追加增长而不是跳变。

### 修复

- **进度条到不了 100%**：旧实现分母用「本轮待下载条数」、分子只数实跑条数，
  续传跳过会让进度停在 N-M/N。改为「已完成（含续传跳过）/ 期望总数」，
  并让当前视频的内部进度参与折算。
- **安装更新时线程未停**：`QApplication.quit()` 不触发 `closeEvent`，运行中的
  `QThread` 被析构会 abort，Windows 上还会因 exe 被占用导致脚本替换失败。
  新增 `_stop_background_threads()`，退出与安装更新共用。
- **`QThread.quit()` 对无事件循环的 `run()` 无效**：退出改为
  `close_queue()` + `downloader.cancel()` 让 `run()` 自行返回。
- **更新脚本回滚缺失**：Windows `copy` 失败时 `TARGET` 已被 `move` 走，
  旧逻辑会 `start` 一个不存在的路径；macOS 覆盖失败同样两头落空。两者均补回滚。
- **重定向落点未校验**：`urllib` 会自动跟随 302，现在对 `geturl()` 也做白名单
  校验，并放行 `.githubusercontent.com` 后缀（真实落点是
  `release-assets.githubusercontent.com`）。
- **预发布判定误伤**：`is_prerelease()` 旧实现用子串匹配，`1.2.0` 这类正常版本
  也可能命中；改为只看 `-` / `+` 之后的后缀段。
- **安装前权限检查**：目标目录不可写时提前提示，不让脚本静默失败。
- **取消后行状态卡住**：取消时把仍在「排队中/等待中」的行复位为「已取消」。
- **`_cookie_overrides` 跨线程遍历**：运行中追加改为整体替换而非原地 `update()`。
- **更新包缓存清理**：启动时清理超过 3 天的 `ytdown-update-*` 临时目录。

### 工程

- CI 为每个产物生成 `SHA256SUMS.txt`，在 release job 合并后随 Release 发布。
- macOS 构建从 `--onefile --windowed` 改为 `--onedir --windowed`：
  该组合已被 PyInstaller 6.22 标记弃用（v7 报错），且启动要解包上百 MB；
  实测 zip 体积 113 MB vs 116 MB，基本一致。同时补 `--osx-bundle-identifier`。
- 新增测试：`test_app_updater.py`、`test_progress_accounting.py`、
  `test_gui_live_queue.py`、`test_live_queue.py`、`test_icon_assets.py`。
- `CLAUDE.md` 收敛为指向 `AGENTS.md`，不再重复维护两份 agent 指南。

### 已知限制

- macOS 包未做代码签名 / 公证，手动下载首次打开需「右键 → 打开」；
  应用内更新不受影响（urllib 下载不带 quarantine 标记）。
- Windows 的 `.bat` 替换流程无法在 macOS 上实机验证，仅有脚本内容单测覆盖。

## [1.2.0] - 2026-10-24

- 批量功能完善：文件夹/CSV 导入、输出镜像、`下载总览.csv`、失败重试。
- 通用直链支持、代理预检、文件名净化。
- Windows / macOS 单文件打包与 GitHub Release 自动化。

## [1.1.6] - 2026-10-20

- 取消/续传/Cookie/清晰度校验加固。

[1.3.1]: https://github.com/Jqsfree/youtube_down/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/Jqsfree/youtube_down/compare/v1.2.0...v1.3.0
[1.2.0]: https://github.com/Jqsfree/youtube_down/compare/v1.1.6...v1.2.0
[1.1.6]: https://github.com/Jqsfree/youtube_down/releases/tag/v1.1.6

[1.5.0]: https://github.com/Jqsfree/youtube_down/compare/v1.4.0...v1.5.0
[1.5.1]: https://github.com/Jqsfree/youtube_down/compare/v1.5.0...v1.5.1
[1.5.2]: https://github.com/Jqsfree/youtube_down/compare/v1.5.1...v1.5.2
