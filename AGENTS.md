# netretry — 协作约定与工程红线

本仓库为**公开开源仓库**，提供零三方依赖的 CLI 网络容错重试引擎与 Clash/Mihomo/Stash 手动 `Selector` 组自动切节点工具。

## 核心红线

- **公开仓库卫生（强制过隐私词表守卫）**：严禁提交任何个人绝对路径（如 `/Users/<username>`）、个人邮箱、私有机器名/内部基础设施称呼、内部工单编号、代理节点名/机场域名、API Secret 或运行时快照文件。所有示例配置仅使用占位符和相对/标准 `$HOME` 路径。
- **纯标准库零三方依赖**：运行时仅依赖 Bash（兼容 macOS 默认 Bash 3.2+ 与 Linux Bash）与 Python 3.10+ 标准库（`urllib.request` / `http.client` 等），**严禁重新引入 `requests` 等第三方 Python 依赖**。
- **代理控制安全边界**：仅允许切换接口实时返回类型为 `Selector` 的手动策略组；拒绝 `URLTest`、`Fallback`、`LoadBalance`、`GLOBAL`、`PROXY`、`DIRECT`；默认仅允许 loopback controller 地址，且发请求时禁用环境代理与 3xx 重定向；不改 TUN/运行模式/其他策略组，不掐断已有连接。
- **本地 `git` 零开销快路径**：`bin/git` 对本地子命令（`status`/`commit`/`diff`/`log` 等）与嵌套调用必须保持纯 Bash 零 fork 直接 `exec` 真实 `git`，不得启动 Python。
- **四目录物理隔离**：源码仓绝不进入本机运行态；运行态（`~/.local/share/netretry`）、命令入口（`~/.local/bin`）、用户配置（`~/.config/netretry`）与运行状态/日志（`~/.local/state/netretry`）彻底分离；升级、回滚、默认卸载严格保留用户配置与状态目录。
- **不透明劫持 `brew` 或包管理器**：默认仅纳管 `netretry`、`git`、`gh`、`gitr`、`ghr`、`netretry-status`、`github-switch-status`；`npm`/`pnpm`/`uv`/`pip`/`docker`/`brew` 均通过 `netretry run -- ...` 显式调用。
- **测试先行**：任何改动必须通过 `bash scripts/dev/checks.sh`（覆盖单测、包装器集成测试、隔离沙盒生命周期测试与隐私词表守卫），且不依赖本机真实代理或网络。

## 研发底座协作（dev-platform）

- 本项目已接入 `~/dev-platform` 底座，项目配置见仓库根 `dev-platform.json`。
- 任务开发在隔离 worktree 中进行，提交验收前运行 `~/dev-platform/tools/merge/gate.py prepare` 执行全量检查。
- 外部贡献者未安装 `~/dev-platform` 时，可直接执行 `bash scripts/dev/checks.sh` 独立运行全量测试与守卫检查。
