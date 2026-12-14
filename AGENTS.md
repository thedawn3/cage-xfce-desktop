# `cage-xfce-desktop` 项目规范与架构真相源

本项目是面向官方签名版 **Claude Cage（`>= 0.2.1`）** 的纯 `guest` 插件工程，**零源码修改**主仓库，确保官方应用内自动更新不会丢失任何 Linux 桌面能力。

## 目录结构

- `plugin/`：标准 Cage 插件包（`install.sh` 将其中白名单普通文件原子同步至 `~/.claude-cage/plugins/xfce-desktop/`）：
  - `plugin.json` / `i18n.json` / `icon.svg`：插件清单、多语言元数据与矢量图标。
  - `server.py`：MCP stdio JSON-RPC 2.0 服务端（纯 Python 3 标准库，共 24 个工具：6 个模型与侧栏双可见高层幂等工具 + 18 个侧栏专用细粒度工具，含 GNOME Keyring 密钥环自动解锁）。
  - `netns_proxy.py`：独立代理出口守护进程（`egress`）、`netns` 透明中继进程（`relay`：Fake-IP DNS + `SO_ORIGINAL_DST` TCP 转发 + 显式代理入口）与多路径出口 IP 探测器（`probe_exit_ip`）。
  - `app_manager.py`：基于 `systemd-run` 的异步应用与依赖安装/卸载执行器（支持 `apt` / `.deb` / `.AppImage` / `deps`）。
  - `novnc-viewer.html`：noVNC 自定义查看器模板（引用 `/usr/share/novnc/core/rfb.js`，支持 `sessionStorage` 刷新保活、自动重连、全屏、快捷键与隔离态徽标）。
  - `view/{index.html,style.css,app.js}`：侧栏控制台界面（严格遵守无 `<form>`、无 `fetch`/`WebSocket`、无内联脚本 CSP）。
- `install.sh`：运行全量单测后将真实普通文件（零 symlink）经外部暂存目录原子部署至 `~/.claude-cage/plugins/xfce-desktop/`，旧版备份至 `~/.claude-cage/plugins-removed/` 并支持失败自动回滚；传入 `--with-agent-tools` 可同步安装宿主机 CLI（`~/.local/bin/cage-xfce`）与跨 Agent Skill 并输出接入片段（不自动修改外部全局配置文件）。
- `scripts/cage_xfce_cli.py`：宿主机统一 CLI 与 MCP stdio 桥接服务（`cage-xfce mcp` 对外暴露 6 个高层远端工具 + 2 个宿主机工具 `host_plugin_status` / `host_plugin_configure`）。
- `skills/cage-xfce-desktop/SKILL.md` 与 `docs/agent-integration.md`：兼容 Claude / Claude Code / Codex / Antigravity 的通用 Skill 与接入指南。
- `scripts/package_release.py`：构建确定性 Cage 插件市场 `.tar.gz`、`SHA256SUMS` 与 `market-entry.json` 并执行安全与去敏复验。
- `tests/test_server.py`：本地单元测试套件。

## 运行时约定（禁止与官方 Cage 冲突）

- **noVNC 端口段**：`127.0.0.1:16200`（默认桌面 `default`）、`127.0.0.1:16201–16212`（最多 12 个隔离实例）；避开官方占用的 `15900` / `16080` / `18080`。
- **数据面运行时目录**：`/run/cage-xfce-plugin/<id>/`（`0700`）、静态目录 `/run/cage-xfce-plugin/web-root/`（`0755`）、异步任务目录 `/run/cage-xfce-plugin/jobs/<job_id>/`。
- **控制面隔离目录**：`/run/cage-xfce-plugin-ctrl/<id>/`（`0700`），单独存放 `egress.json`、`egress.sock`（`0600`）与 `egress.ready`，通过 `InaccessiblePaths` 对隔离桌面进程隐藏。
- **持久化数据**：`~/.local/share/cage-xfce-plugin/instances.json`（`0600`）、独立 `HOME` 目录 `~/.local/share/cage-xfce-plugin/profiles/<id>/` 以及密钥环解锁口令目录 `~/.local/share/cage-xfce-plugin/keyring-secrets/`（`0700`，口令文件 `0600`，`netns_proxy` 下通过 `InaccessiblePaths` 对桌面进程隐藏）。
- **独立网络命名空间**：`xfce-net-<id>`（`/run/netns/xfce-net-<id>` 与 `/etc/netns/xfce-net-<id>/{resolv.conf,nsswitch.conf}`）；命名空间内仅保留 `lo` 与黑洞 `dummy` 接口 `uplink (192.0.2.1/32)`、禁用 IPv6、`iptables OUTPUT REDIRECT -> 15301`、Fake-IP DNS (`198.19.0.0/16`) 监听 `127.0.0.1:53`，所有流量强制通过 `0600` Unix Socket `egress.sock` 出站（Fail-Closed）。
- **systemd transient unit 命名与级联**：
  - `cage-xfce-plugin-egress-<id>.service`（主 `netns` 上游代理守护进程）
  - `cage-xfce-plugin-relay-<id>.service`（`xfce-net-<id>` 内透明中继与 Fake-IP DNS，`BindsTo=egress`）
  - `cage-xfce-plugin-vnc-<id>.service`（`Xtigervnc -rfbport -1 -rfbunixmode 0600 -auth` + `startxfce4` 双向监护，`netns_proxy` 下启用 `BindsTo=relay`、`NoNewPrivileges=yes`、`RestrictSUIDSGID=yes`、`RestrictNamespaces=yes`、`LockPersonality=yes`、`PrivateTmp=yes`、`InaccessiblePaths`）
  - `cage-xfce-plugin-web-<id>.service`（主 `netns` `websockify`，`BindsTo=vnc`，跨 `netns` 挂载 Unix Socket `vnc.sock`）
  - `cage-xfce-plugin-job-<job_id>.service`（异步应用/依赖安装卸载任务）

## 安全红线与验证命令

- **严禁符号链接**：`~/.claude-cage/plugins/xfce-desktop/` 下任何符号链接都会触发 Cage `servePluginView` 返回 404。
- **严禁视图 `<form>` 与内联脚本**：Cage 视图 iframe 为 `sandbox="allow-scripts"` 且 `form-action 'none'`、`connect-src 'none'`。
- **保留词合规**：`plugin.json`、`i18n.json` 与全部 MCP 工具描述不得包含宿主保留词（由 `test_mcp_tools_and_manifest_wording` 门禁守护）。
- **凭据防泄露**：带账密的 `proxy_url` 仅以 `0600` 落盘，严禁出现在命令行 `argv`、日志与前端回显中，对外统一打码。
- **核心包防绕过保护**：`apps_uninstall` 通过包名黑名单与 `apt-get -s remove` 级联卸载检查双重阻断核心桌面/网络组件被移除。
- **验证、安装与打包命令**：
  - 本地单测：`PYTHONDONTWRITEBYTECODE=1 python3 -B tests/test_server.py`
  - 部署安装：`bash install.sh`（附加宿主机 CLI 与跨 Agent Skill：`bash install.sh --with-agent-tools`）
  - 市场打包：`PYTHONDONTWRITEBYTECODE=1 python3 -B scripts/package_release.py`
  - 无损卸载：`bash install.sh --uninstall`
