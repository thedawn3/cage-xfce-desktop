---
name: cage-xfce-desktop
description: 当用户需要启动、停止、配置、隔离多开或诊断 Cage 内的 XFCE Linux 图形桌面，配置独立代理与出口 IP、声明式同步多实例配置，或在桌面内安装/启动 GUI 应用（浏览器、终端、.deb、AppImage）时使用。兼容 Claude / Claude Code / Codex / Antigravity。
---

# XFCE Linux 桌面插件操作指南（v0.4.0）

本技能指导 Agent 通过 **6 个高层幂等 MCP 工具**或宿主机 **`cage-xfce` CLI** 简洁、安全地操控 XFCE4 桌面、隔离代理多开实例与桌面应用。

## 优先调用顺序

1. **已接入 MCP（Cage 内置 Claude，或宿主机已注册 `cage-xfce mcp`）**：优先直接调用 6 个高层 MCP 工具。
2. **宿主机 Shell 环境（未注册 MCP 时）**：直接调用 `~/.local/bin/cage-xfce`（所有命令均支持 `--json` 输出结构化结果）。

## 核心工具与 CLI 对照

| 意图 | MCP 工具 | CLI 等效命令 |
|---|---|---|
| 查看全部桌面、依赖与任务状态 | `desktop_status` | `cage-xfce status --json` |
| 一键创建/更新并启动桌面（幂等） | `desktop_up` | `cage-xfce up "东京浏览器" --proxy socks5h://... --tz Asia/Tokyo --verify-ip --json` |
| 停止或删除桌面实例 | `desktop_down` | `cage-xfce down "东京浏览器" [--delete] [--remove-data] --json` |
| 列出/唤醒启动/安装/卸载应用 | `desktop_app` | `cage-xfce app launch firefox --target "东京浏览器" --json` |
| 声明式 JSON 同步与预检 | `desktop_apply` | `cage-xfce apply desktop.json --dry-run --json` |
| 依赖/服务/出口 IP/日志一键体检 | `desktop_diagnose` | `cage-xfce diagnose default --json` |
| 检查宿主机插件安装与连接 | `host_plugin_status`（宿主机 MCP） | `cage-xfce init-agents` |

## 常用工作流示例

### 1. 一句话起一个独立代理桌面并核验出口
- MCP：`desktop_up(target="东京工作区", proxy_url="socks5h://user:pass@host:port", timezone="Asia/Tokyo", locale="en_US.UTF-8", verify_exit_ip=true)`
- 说明：不存在时自动创建，传入 `proxy_url` 默认启用防泄露强隔离（`netns_proxy`），并在启动前先测代理连通性。

### 2. 直接拉起桌面里的应用（自动唤醒）
- MCP：`desktop_app(action="launch", target="default", app="firefox", auto_start=true)`
- 说明：支持按应用名模糊匹配或 `.desktop` ID；若桌面未运行会自动先启动桌面再打开应用。

### 3. 声明式配置批量同步（推荐先 `dry_run: true`）
```json
{
  "default": { "resolution": "1440x900", "running": true },
  "instances": [
    {
      "name": "东京浏览器",
      "network_mode": "netns_proxy",
      "proxy_url": "socks5h://user:pass@127.0.0.1:1080",
      "resolution": "1440x900",
      "timezone": "Asia/Tokyo",
      "locale": "en_US.UTF-8",
      "running": true
    }
  ],
  "apps": { "apt": ["mousepad"] }
}
```
先执行 `desktop_apply(config=..., dry_run=true)` 预览差异，确认无误再去掉 `dry_run` 执行。

## 安全与隐私约束

- **禁止明文回显代理密码**：汇报或导出配置时使用已打码地址（`user:***@host:port`），不要在日志或聊天中打印明文口令。
- **删除操作必须二次确认**：调用 `desktop_down(delete=true, remove_data=true)` 或 `desktop_apply(prune_extra=true)` 前，需明确告知用户将清理的数据范围并获确认。
- **不篡改其他 Agent 配置**：宿主机接入提示通过 `cage-xfce init-agents` 输出由用户自主执行，不擅自改写全局配置文件。
