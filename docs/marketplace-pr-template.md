# 向官方 Claude Cage 插件市场（`Lee-xeo/cage-plugins`）提交 `xfce-desktop` PR 模板与校验清单

本文档严格对齐上游仓库 [`Lee-xeo/cage-plugins`](https://github.com/Lee-xeo/cage-plugins) 的 `.github/PULL_REQUEST_TEMPLATE.md`、`README.md` 与 `scripts/build.py` 校验规则。

---

## 一、提交前准备步骤（本地操作）

1. Fork 并克隆 [`Lee-xeo/cage-plugins`](https://github.com/Lee-xeo/cage-plugins)，新建分支（例如 `feat/add-xfce-desktop`）。
2. 将本仓库 `plugin/` 下的 10 个普通文件与根目录 `LICENSE`、精简 `README.md` 拷贝到 `plugins/xfce-desktop/`（确保零符号链接、零 `__pycache__`、零 `.DS_Store`，**严禁把截图文件放进 `plugins/` 或 `dist/`**）：
   - `plugins/xfce-desktop/plugin.json`
   - `plugins/xfce-desktop/i18n.json`（已完整包含全部 15 种官方界面语言）
   - `plugins/xfce-desktop/icon.svg`
   - `plugins/xfce-desktop/server.py`
   - `plugins/xfce-desktop/netns_proxy.py`
   - `plugins/xfce-desktop/app_manager.py`
   - `plugins/xfce-desktop/novnc-viewer.html`
   - `plugins/xfce-desktop/view/index.html`
   - `plugins/xfce-desktop/view/style.css`
   - `plugins/xfce-desktop/view/app.js`
   - `plugins/xfce-desktop/LICENSE`
   - `plugins/xfce-desktop/source.json`（可选，内容如下）：
     ```json
     {
       "project": "thedawn3/cage-xfce-desktop",
       "version": "0.4.0",
       "license": "MIT",
       "url": "https://github.com/thedawn3/cage-xfce-desktop"
     }
     ```
3. 在 `Lee-xeo/cage-plugins` 根目录 `authors.json` 中按字母序登记作者：
   ```json
   "xfce-desktop": "thedawn3"
   ```
4. 在 `Lee-xeo/cage-plugins` 根目录执行官方构建与校验脚本：
   ```bash
   python3 scripts/build.py
   python3 scripts/build.py --check
   ```
5. 核对 `git status`（确认 `plugins/xfce-desktop/`、`authors.json`、`index.json`、`dist/xfce-desktop-0.4.0.tar.gz` 均由脚本生成且无多余缓存或截图文件），推送分支并创建 PR。

---

## 二、可直接粘贴的 GitHub PR 描述模板

```markdown
## 变更类型 / Change Type

- [x] 新增插件（New plugin）
- [ ] 更新已有插件（Update existing plugin，已提高 `plugin.json` 版本号）
- [ ] 文档 / 脚本 / 仓库维护（Docs / Scripts / Maintenance）

## 插件概览 / Plugin Overview

| 项目 | 说明 |
| --- | --- |
| 插件名称与版本 | `xfce-desktop` / `0.4.0` |
| 运行位置 (`kind`) | `guest`（环境内） |
| 适用平台 | 全平台宿主（macOS / Windows / Linux）通过 Linux 环境运行 |
| 能力形态 | MCP 工具 (`contributes.mcpServers`，6 个模型高层工具 + 18 个侧栏专用工具) + 扩展页面 (`contributes.views`) |
| 声明权限 (`permissions`) | `[]` |
| 所属分类 (`categories`) | `["desktop", "productivity"]` |
| 上游开源项目与许可 | 社区自研（[`thedawn3/cage-xfce-desktop`](https://github.com/thedawn3/cage-xfce-desktop)，MIT） |

### 功能说明与设计要点

1. **解决的问题与核心能力**：
   - 在环境内提供原生 **XFCE4 Linux 桌面** 管理与增强型 **noVNC** 查看器（通过 `ui/openUrl` 在内置浏览器中呈现，加载后自动擦除 URL 片段中的一次性密码并缓存于 `sessionStorage`，支持指数退避自动重连、全屏、快捷键与 `xrandr` 动态调分辨率）。
   - 支持最多 12 个独立隔离桌面实例（独立端口 `16201–16212`、独立 `HOME`/`XDG_*`、可选独立 `TZ`/`LANG`）以及三种网络模式（`shared` / `env_proxy` / 内核级 `netns_proxy` 强隔离：独立网络命名空间仅保留 `lo` + 黑洞 `dummy` 接口、禁用 IPv6、Fake-IP DNS `198.19.0.0/16` + `iptables OUTPUT REDIRECT -> 15301` + `0600` Unix Domain Socket 出口，物理阻断直连/DNS/IPv6/UDP 泄露）。
   - 提供真实出站出口 IP/地域/ISP 核验（`proxy_test`、`instance_exit_ip`）、systemd 运行日志查看（`desktop_logs`）以及基于 `systemd-run` + `flock` 的后台异步应用/依赖管理（`deps` / `apt` / `.deb` / `.AppImage`，卸载前执行 `apt-get -s remove` 模拟校验拦截核心包直接或级联卸载）。
2. **选择 `guest` 的理由**：
   - XFCE4、TigerVNC、websockify、Linux `ip netns`、`iptables`、`apt` 均运行于 Linux 环境内部，不访问宿主机文件系统或宿主机键鼠，因此声明为 `kind: "guest"` 且 `permissions: []`。
3. **运行依赖与启动方式**：
   - 服务端与代理中继完全基于 **Python 3 标准库**（零 PyPI/npm 外部运行时包下载，`command: ["python3", "-B", "server.py"]`）。
   - 桌面与隔离组件依赖标准 Debian/Ubuntu 系统包（`xfce4`、`tigervnc-standalone-server`、`websockify`、`novnc`、`iproute2`、`iptables`），缺失时可由用户点击控制台「一键安装缺失依赖」异步安装。
4. **数据流向**：
   - 默认不主动联网；仅当用户主动点击「测试连通与出口」或「检测出口 IP」时，经所选直连/代理/`egress.sock` 访问公开 GeoIP 接口（`ipwho.is` / `ipinfo.io` / `api.ip.sb` / `api.ipify.org`）；仅当用户主动提交应用安装时经 `apt` 或用户指定 `https://` URL 下载。
   - 持久化数据仅存于环境内 `~/.local/share/cage-xfce-plugin/`（`instances.json` 权限 `0600`，对外及日志全程密码打码），运行时控制面凭据隔离在 `/run/cage-xfce-plugin-ctrl/<id>/`（`0700`）并对桌面进程 `InaccessiblePaths` 隐藏。

## 运行效果图 / Runtime Screenshots or Demo

<!--
请在此处拖入 2~3 张已脱敏的真实运行截图（切勿提交到仓库目录中）：
1. Cage「插件」页面中 `XFCE Linux 桌面 0.4.0` 加载成功（运行中）的状态截图；
2. 侧栏「XFCE Linux 桌面」扩展页面截图（展示默认桌面、隔离实例、出口 IP 核验结果）；
3. 内置浏览器打开 noVNC XFCE4 桌面的实际画面。
-->

## 测试与验证 / Testing & Verification

- **实测环境**：macOS (Apple Silicon arm64)，Cage `v0.2.5`（Debian 13 arm64 / Python 3.13 环境）；GitHub Actions Ubuntu (`ubuntu-latest`) Python `3.10` / `3.12` / `3.13` 矩阵。
- **自动检查**：
  - [x] `python3 scripts/build.py --check` 通过
  - [x] 插件自带全量单元测试 `PYTHONDONTWRITEBYTECODE=1 python3 -B tests/test_server.py`（14/14 全部通过，含清单、15 国语言、保留词、无 `<form>` CSP、代理闭环、Python 3.13 活跃连接快速退出、级联卸载防绕过、确定性双打包校验）
- **端到端验证**：
  - 在官方签名版 Cage `v0.2.5` 中安装并重载 `xfce-desktop v0.4.0`，确认 6 个模型可见高层工具与 18 个侧栏专用工具加载成功且无保留词报错；
  - 在侧栏页面实测默认桌面出口 IP 核验、创建与启动带真实代理的 `netns_proxy` 隔离实例、验证命名空间内零环境变量裸 `curl` 透明走独立代理出口、完成 4 项 Fail-Closed 防泄露验证（主回环不可达、显式代理 SSRF 拦截、IPv6 阻断、直发公网 UDP 阻断）以及 640 ms 快速清理回收。
- **尚未实测的范围**：Windows (x64/arm64) 与 Linux 桌面宿主机上的 Cage GUI 客户端尚未实机验证（服务端逻辑位于 Linux 环境内，跨宿主架构兼容）。

## 提交前自查清单 / Checklist

- [ ] 已在 PR 描述中附带插件在 Cage 中的**真实运行效果图**（截图 / GIF / 录屏），并已遮盖敏感信息
- [x] 效果图仅上传到 PR 描述中，未提交进 `plugins/`、`targets/` 或 `dist/` 目录
- [x] 已在根目录 `authors.json` 登记插件名与有效的 GitHub 用户名（`thedawn3`）
- [x] 已在插件目录提供覆盖全部 15 种 Cage 界面语言的 `i18n.json`，且 `plugin.json` 保持简洁英文
- [x] `permissions` 如实声明（`[]`），`categories` 填写 1~3 个有效分类（`["desktop", "productivity"]`）
- [x] 工具名称、说明、参数说明及 `i18n.json` 仅描述功能，不含产品名及 `VM` / `guest` / `虚拟机` / `客机` 等保留词
- [x] 运行时不下载未锁定代码（纯 Python 3 标准库，零外部运行时包依赖）
```
