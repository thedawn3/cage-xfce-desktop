# `cage-xfce-desktop` — Claude Cage 零改源码 XFCE4 Linux 桌面插件（v0.4.0）

[![CI](https://github.com/thedawn3/cage-xfce-desktop/actions/workflows/ci.yml/badge.svg)](https://github.com/thedawn3/cage-xfce-desktop/actions/workflows/ci.yml)

以标准 `guest` 插件形态集成到官方签名版 [**Claude Cage**](https://github.com/Lee-xeo/Claude-Cage)（`>= 0.2.1`），**不修改任何 Cage 主仓库源码**，官方应用内自动更新不会覆盖或丢失桌面功能。

## 核心能力

1. **原生 XFCE4 桌面 + 增强 noVNC 内置浏览器查看器**
   - 默认桌面监听 `127.0.0.1:16200`（支持最多 12 个隔离实例 `16201–16212`），通过 `ui/openUrl` 在内置浏览器打开 `viewer.html`。
   - 加载后自动擦除 URL 片段中的一次性随机密码并缓存于 `sessionStorage`（刷新页面免重连），支持指数退避自动重连、自适应缩放、全屏、Super/Alt+Tab/Ctrl+Alt+Del 快捷键、剪贴板双向面板与 `xrandr` 动态调整分辨率。
2. **多实例内核级 `netns` 代理强隔离（零外部代理二进制依赖，Fail-Closed）**
   - 每个隔离实例拥有独立端口、独立 `HOME`/`XDG_*` 目录、可选独立时区（`TZ`）与语言（`LANG`），以及三种网络模式：
     - `shared`：共享当前网络；
     - `env_proxy`：注入应用级代理环境变量；
     - `netns_proxy`（强隔离）：在内核创建独立命名空间 `xfce-net-<id>`（仅 `lo` + 黑洞 `dummy` 接口 `uplink`，无 `eth0`/`veth`，禁 IPv6，`iptables OUTPUT REDIRECT -> 15301`，Fake-IP DNS `198.19.0.0/16`），所有流量必须经 `0600` Unix Domain Socket `egress.sock` 通过指定 HTTP/HTTPS/SOCKS5/SOCKS5H（支持账密认证）上游代理出站，物理阻断直连/DNS/IPv6/UDP 泄露。
   - 带账密的代理配置以 `0600` 权限落盘；`netns_proxy` 模式下凭据隔离在控制面独立目录 `/run/cage-xfce-plugin-ctrl/<id>/`（`0700`）且对桌面进程 `InaccessiblePaths` 隐藏，对外展示、日志与命令行 `argv` 均不泄露明文密码。
3. **真实出口 IP 与地域核验**
   - 支持在创建/编辑代理时一键测试连通性与出口 IP，也支持对默认桌面及任意隔离实例（含运行中 `netns_proxy` 的独立 `egress.sock` 出口）实时检测出站 IP、地域、ISP/ASN 与延迟。
4. **后台异步应用与依赖管理（`apt` / `.deb` / `.AppImage`）**
   - 基于 `systemd-run` + `flock` 执行后台异步安装/卸载，切页自动恢复进度，规避 60 秒单次工具调用超时。
   - 支持缺失依赖一键安装（`deps_install`）、推荐 Debian 应用一键安装、实例级 `.AppImage` 管理（默认 `APPIMAGE_EXTRACT_AND_RUN=1`，可选 `--no-sandbox`），并通过 `apt-get -s remove` 模拟校验拦截针对核心桌面/网络包的直接或级联卸载。
   - 内置 **GNOME Keyring 自动解锁**（`0600` 口令 + `0600` FIFO 投递 + `InaccessiblePaths` 隐藏控制面密钥），避免浏览器弹窗。
5. **渐进披露控制台 + 跨 Agent（Claude / Claude Code / Codex / Antigravity）无缝调用**
   - 侧边栏精简为「启动并打开」主操作、双字段新建独立桌面、折叠高级选项、自动唤醒应用启动器与一键导出脱敏配置 JSON。
   - 向模型仅暴露 **6 个高层幂等 MCP 工具**（`desktop_status`、`desktop_up`、`desktop_down`、`desktop_app`、`desktop_apply`、`desktop_diagnose`），将 18 个细粒度工具收拢为侧边栏内部专用；配套宿主机 `cage-xfce` CLI / MCP 桥接与跨 Agent Skill，详见 [跨 Agent 接入指南](./docs/agent-integration.md)。

## 环境前置依赖

运行于 Debian/Ubuntu Linux 桌面环境，需要 Python 3（仅标准库）及以下系统包（缺失时可在侧栏点击「一键安装缺失依赖」自动安装）：

- 桌面与 VNC：`xfce4`、`xfce4-terminal`、`tigervnc-standalone-server`、`tigervnc-tools`、`xauth`、`x11-xserver-utils`、`websockify`、`novnc`、`dbus-x11`
- `netns_proxy` 强隔离：`iproute2`、`iptables`、`util-linux`（`nsenter`/`setpriv`/`flock`）及免密 `sudo`

## 安装、验证、打包与卸载

```bash
# 1. 运行全量本地单元测试
PYTHONDONTWRITEBYTECODE=1 python3 -B tests/test_server.py

# 2. 安装或升级至 ~/.claude-cage/plugins/xfce-desktop（自动先跑单测并校验零 symlink）
bash install.sh

# 2b. 同时安装宿主机 cage-xfce CLI/MCP 与跨 Agent Skill（Claude Code / Codex / Antigravity）
bash install.sh --with-agent-tools

# 3. 构建 Cage 插件市场确定性发布包（产出 dist/xfce-desktop-0.4.0.tar.gz、SHA256SUMS、market-entry.json）
PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/package_release.py

# 4. 无损卸载（移入 ~/.claude-cage/plugins-removed/）
bash install.sh --uninstall
```

> 持续集成与自动发版：仓库已配置 GitHub Actions（`.github/workflows/ci.yml` 与 `.github/workflows/release.yml`）；每次向 `main` 推送或提交 PR 自动在 Python 3.10/3.12/3.13 上运行全量单测、安装脚本验证与确定性双打包核验，推送形如 `vX.Y.Z` 的标签（须与 `plugin/plugin.json` 及 `CHANGELOG.md` 一致）会自动构建并发布 GitHub Release 资产。

安装或升级完成后，在 Cage 左侧进入 **插件** → 点击右上角 **重新加载**，即可使用 **XFCE Linux 桌面**；若已有旧版实例在运行，建议重启实例以启用新版隔离与查看器。

## 常见问题排查

- **查看实例运行日志**：在侧栏点击「查看日志」，或在终端执行 `sudo journalctl -u cage-xfce-plugin-vnc-<id>.service -n 50 --no-pager`。
- **排查残留隔离命名空间**：运行 `ip netns list`；正常停止或删除实例会自动清理 `xfce-net-<id>` 及内部进程。
- **插件视图 404**：确认 `~/.claude-cage/plugins/xfce-desktop/` 下全部为真实普通文件（无符号链接），建议始终通过 `bash install.sh` 安装。

## 架构文档与协议

- 详细端口段、目录拓扑、`systemd` unit 命名规范与安全红线见 [AGENTS.md](./AGENTS.md)。
- 跨 Agent（Claude Code / Codex / Antigravity）接入与 CLI/MCP 速查见 [docs/agent-integration.md](./docs/agent-integration.md)。
- 版本变更记录见 [CHANGELOG.md](./CHANGELOG.md)。
- 本项目基于 [MIT License](./LICENSE) 开源，作为独立外部插件与上游 [Lee-xeo/Claude-Cage](https://github.com/Lee-xeo/Claude-Cage) 插件接口协作，不包含其私有源码。
