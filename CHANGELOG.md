# 更新日志

## v0.3.2 (2026-12-14)

### 重要修复
- **修复官方 Cage 侧栏视图初始化握手协议**：将 `plugin/view/app.js` 内的初始化 RPC 从 `ui/init` 修正为宿主规范的 `ui/initialize`（`{ protocolVersion: 1 }`），并在握手失败时显式展示错误横幅而非静默跳过，彻底消除侧栏打开后报 `call ui/initialize first` 的问题，同时在单测中新增协议门禁防止回归。

## v0.3.1 (2026-12-14)

### 修复与发布工程化
- **修复 Python 3.13 活跃连接阻塞 `egress`/`relay` 优雅退出问题**：在 `run_egress_server` 与 `run_relay_server` 退出阶段主动取消活跃连接任务、调用 `abort_clients()` 并限时等待 `wait_closed()`，同时为 `egress`/`relay`/`web` systemd unit 增加 `TimeoutStopSec=5`，将带活跃慢代理连接时的实例停止/删除耗时从 40s 超时降至 <1s。
- **补齐官方插件市场 15 国语言 `i18n.json`**：完整覆盖 `zh-CN`、`zh-TW`、`ru`、`ar`、`fa`、`ko`、`es`、`my`、`be`、`ps`、`prs`、`am`、`so`、`ti`、`fr` 及 `en`，通过全量保留词与长度单测门禁。
- **新增 GitHub Actions CI 与打 Tag 自动发布工作流**：新增 `.github/workflows/ci.yml`（Python 3.10/3.12/3.13 矩阵测试、安装脚本与确定性双打包核验）与 `.github/workflows/release.yml`（推送 `v*.*.*` 自动校验版本并发布 GitHub Release 资产）。
- **对齐官方插件市场索引与 PR 提交流程**：完善 `scripts/package_release.py` 产出的 `market-entry.json` 字段，并新增 `docs/marketplace-pr-template.md` 提交流程与校验清单。

## v0.3.0 (2026-12-14)

### 重要修复与安全加固
- **修复视图沙箱 `<form>` 提交阻断**：移除控制台全部 `<form>` / `type="submit"`，改用 `type="button"` 点击与 `Enter` 键提交，彻底适配官方 Cage 视图 `sandbox="allow-scripts"` 与 `form-action 'none'`。
- **加强 `netns_proxy` 安全隔离**：
  - 控制面敏感文件（`egress.json` / `egress.sock` / `egress.ready`）迁移至独立目录 `/run/cage-xfce-plugin-ctrl/<id>/`（`0700`），并向 `vnc` unit 注入 `NoNewPrivileges=yes`、`RestrictSUIDSGID=yes`、`RestrictNamespaces=yes`、`LockPersonality=yes`、`PrivateTmp=yes` 与 `InaccessiblePaths`。
  - 新增 `validate_target_host` 防御 HTTP `CONNECT` 头注入，新增 `BLOCKED_EGRESS_NETS` 阻断通过 `netns` 访问宿主机回环/链路本地与未映射网段，修复 `200 Connection Established` 后误写 `502` 字节的协议错位。
  - 修复 `Xtigervnc` 监听配置（显式 `-rfbport -1 -rfbunixmode 0600 -auth`），修复 `session.sh` 双向监护与随机空闲 `DISPLAY` 分配，引入 `BindsTo` 级联启停与孤儿 `netns` 进程清理。
- **加强应用卸载防绕过保护**：收紧 APT 包名正则（拒绝尾部 `-`），卸载前执行 `apt-get -s remove` 模拟校验以拦截任何会级联移除受保护桌面/网络核心包的卸载请求。
- **修复官方插件词表合规性**：全量工具描述、参数与元数据严格规避宿主保留词校验，并通过单测门禁固化。

### 新增功能与体验优化
- **真实出口 IP 与地域核验**：新增 `instance_exit_ip` 与增强版 `proxy_test`，支持针对默认桌面、代理配置及运行中 `netns_proxy` 独立出口（走 `egress.sock`）探测真实出站 IP、地域、ISP/ASN 与延迟。
- **一键安装缺失依赖与实例日志查看**：新增 `deps_install`（后台异步安装缺失的 XFCE4/TigerVNC/websockify/noVNC/netns 依赖）与 `desktop_logs`（在控制台直接查看最近 systemd 日志）。
- **增强 noVNC 查看器**：支持 `sessionStorage` 刷新保活免重输密码、指数退避自动重连、全屏切换、快捷组合键（Super / Alt+Tab / Ctrl+Alt+Del）、隔离态顶栏徽标与动态 SVG 图标。
- **实例独立时区/语言与动态分辨率**：隔离实例支持独立 `TZ` 与 `LANG`，支持在实例卡片直接动态应用分辨率与复制地址，支持多标签页与运行中后台任务状态自动恢复。
- **Cage 插件市场确定性打包**：新增 `scripts/package_release.py`，一键产出确定性 `.tar.gz`、`SHA256SUMS` 与 `market-entry.json`。

## v0.2.0

- 引入独立 `netns` 强隔离与内置零依赖 `netns_proxy.py`（Fake-IP DNS + `iptables REDIRECT` + `SO_ORIGINAL_DST` + Unix Socket 跨命名空间出口）。
- 引入基于 `systemd-run` 的异步应用管理器（`apt` / `.deb` / `.AppImage`）与受管应用面板。
- 升级侧栏控制台与多实例管理流程。

## v0.1.0

- 首个零改源码的 Claude Cage `guest` 纯插件版本，支持原生 XFCE4 桌面启动、noVNC 呈现与多实例原型。
