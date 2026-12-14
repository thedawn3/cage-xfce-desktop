# 跨 Agent 接入指南（Claude / Claude Code / Codex / Antigravity）

`xfce-desktop` v0.4.0 提供两套无缝衔接的 Agent 接入能力：
1. **Cage 内置 Claude（零配置自动可用）**：安装插件后，Cage 自动将 6 个高层幂等 MCP 工具暴露给模型，并将 18 个细粒度控制台工具隐藏在侧边栏内部（`_meta.ui.visibility: ["app"]`），大幅降低上下文噪声。
2. **宿主机外部 Agent（Claude Code / Codex / Antigravity）**：通过宿主机桥接命令 `cage-xfce` 提供标准 MCP stdio 服务（`cage-xfce mcp`）、结构化 CLI（`--json`）与跨 Agent 通用 Skill。

---

## 一、一键安装宿主机 CLI 与跨 Agent Skill

在项目根目录执行：

```bash
bash install.sh --with-agent-tools
```

该命令会安全完成以下动作（**不会修改** `~/.claude.json` 或 `~/.codex/config.toml`）：
1. 运行完整单元测试并原子安装插件至 `~/.claude-cage/plugins/xfce-desktop/`；
2. 安装可执行命令 `~/.local/bin/cage-xfce`；
3. 自动检测本机已存在的 Agent Skills 目录并安装 `cage-xfce-desktop/SKILL.md`：
   - Antigravity：`~/.gemini/config/skills/cage-xfce-desktop/`
   - Claude Code：`~/.claude/skills/cage-xfce-desktop/`
   - Codex：`~/.codex/skills/cage-xfce-desktop/`
4. 打印可直接复制的 MCP 注册命令与配置片段。

> 若 `~/.local/bin` 不在 `$PATH` 中，请在 `~/.zshrc` 或 `~/.bashrc` 中加入 `export PATH="$HOME/.local/bin:$PATH"`。

---

## 二、各 Agent 即插即用 MCP 注册方式

随时执行 `cage-xfce init-agents` 即可打印当前机器路径对应的完整命令：

### 1. Claude Code

```bash
claude mcp add cage-xfce -- ~/.local/bin/cage-xfce mcp
```

### 2. Codex

方式 A（CLI 注册）：
```bash
codex mcp add cage-xfce -- ~/.local/bin/cage-xfce mcp
```

方式 B（手动追加至 `~/.codex/config.toml`）：
```toml
[mcp_servers.cage-xfce]
command = "/path/to/.local/bin/cage-xfce"
args = ["mcp"]
```

### 3. Antigravity

- **Skill 方式（已自动安装）**：直接对 Antigravity 说“启动默认 XFCE 桌面”或“新建一个东京代理桌面并测出口 IP”，即可自动命中 `cage-xfce-desktop` Skill 并调用 `cage-xfce` CLI。
- **MCP 方式（可选）**：在 Antigravity MCP 配置中添加：

```json
{
  "mcpServers": {
    "cage-xfce": {
      "command": "/path/to/.local/bin/cage-xfce",
      "args": ["mcp"]
    }
  }
}
```

---

## 三、高层 MCP 工具一览

注册 `cage-xfce mcp` 后，宿主机 Agent 将获得 **8 个工具**（6 个桌面高层工具 + 2 个宿主机管理工）：

| 工具名 | 作用 |
|---|---|
| `desktop_status` | 查看默认桌面、全部独立桌面、依赖与后台任务状态 |
| `desktop_up` | 幂等创建/更新并启动桌面（支持按名称定位、可选代理预检与出口 IP 核验） |
| `desktop_down` | 停止桌面，或配合 `delete=true` 删除独立桌面 |
| `desktop_app` | 统一列出、自动唤醒并启动、安装/卸载应用、安装基础依赖与查任务进度 |
| `desktop_apply` | 按声明式 JSON 配置幂等对齐多实例与 APT 应用（支持 `dry_run` 预览） |
| `desktop_diagnose` | 对桌面执行依赖、服务、出口 IP 与日志一键体检 |
| `host_plugin_status` | 只读检查宿主机插件版本、零符号链接完整性、Skill 与 SSH 通道状态 |
| `host_plugin_configure` | 校验插件安装并可选更新默认桌面分辨率 |

---

## 四、CLI 常用命令速查

```bash
# 查看状态（加 --json 便于脚本或 Agent 解析）
cage-xfce status
cage-xfce status --json

# 一键启动默认桌面
cage-xfce up default

# 一键创建并启动带强隔离代理的独立桌面并验证出口 IP
cage-xfce up "东京浏览器" \
  --proxy socks5h://user:pass@127.0.0.1:1080 \
  --tz Asia/Tokyo \
  --locale en_US.UTF-8 \
  --verify-ip

# 在未启动的桌面中直接启动应用（自动唤醒桌面）
cage-xfce app launch xfce4-terminal --target default

# 导出当前配置为声明式 JSON，并预览回放
cage-xfce export > desktops.json
cage-xfce apply desktops.json --dry-run

# 一键体检
cage-xfce diagnose default

# 停止或删除独立桌面
cage-xfce down "东京浏览器"
cage-xfce down "东京浏览器" --delete
```

## 五、常见问题

- **提示未找到运行中的 Cage 实例**：请先启动 Cage 应用并进入任意工作区，再重试；如需指定特定工作区实例，可设置环境变量 `CAGE_SSH_SOCK=/path/to/ssh.sock`。
- **更新插件后远端仍是旧版**：在 Cage 左侧「插件」页面点击右上角「重新加载」即可将新版插件同步至运行环境。
