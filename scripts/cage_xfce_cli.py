#!/usr/bin/env python3
"""宿主机统一 CLI 与 MCP 桥接工具（cage-xfce）。

让宿主机上的 Claude Code / Codex / Antigravity 或终端用户，无需进入 Cage 侧边栏，
即可直接查看状态、一键启停与配置 XFCE 桌面、管理应用、执行声明式配置对齐与体检。

仅使用 Python 3 标准库（兼容 Python 3.10+）。
所有诊断日志仅输出到 stderr 且自动打码代理密码，绝不污染 stdout。
"""

from __future__ import annotations

import argparse
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path
from typing import Any

sys.dont_write_bytecode = True

SCRIPT_PATH = Path(__file__).resolve()
REPO_ROOT = SCRIPT_PATH.parent.parent
LOCAL_PLUGIN_DIR = REPO_ROOT / "plugin"
LOCAL_SERVER_PY = LOCAL_PLUGIN_DIR / "server.py"
GUEST_PLUGIN_REL = ".local/share/plugins/xfce-desktop/server.py"

PROXY_CRED_RE = re.compile(r"((?:https?|socks5h?)://[^:@/\s]+:)([^@/\s]+)(@)")
RESOLUTION_RE = re.compile(r"^(\d{3,4})x(\d{3,4})$")

MODEL_GUEST_TOOL_NAMES = (
    "desktop_status",
    "desktop_up",
    "desktop_down",
    "desktop_app",
    "desktop_apply",
    "desktop_diagnose",
)

HOST_TOOLS: list[dict[str, Any]] = [
    {
        "name": "host_plugin_status",
        "title": "检查宿主机插件与连接状态",
        "description": "只读检查宿主机 xfce-desktop 插件安装目录、版本、零符号链接状态、Agent Skill 安装情况以及本机运行中桌面环境的 SSH 通道可达性。",
        "annotations": {
            "title": "检查宿主机插件与连接状态",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "host_plugin_configure",
        "title": "检查或配置桌面插件默认项",
        "description": "校验宿主机插件安装完整性，并可选更新默认桌面分辨率（不会修改任何外部 Agent 的全局配置文件）。",
        "annotations": {
            "title": "检查或配置桌面插件默认项",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "inputSchema": {
            "type": "object",
            "properties": {
                "default_resolution": {
                    "type": "string",
                    "description": "可选，更新默认桌面分辨率（例如 1440x900 或 1920x1080）",
                },
                "verify_install": {
                    "type": "boolean",
                    "description": "是否校验宿主机插件目录文件完整性，默认 true",
                },
            },
        },
    },
]


def redact_secrets(text: str) -> str:
    return PROXY_CRED_RE.sub(r"\1***\3", str(text or ""))


def log_err(msg: str) -> None:
    sys.stderr.write(f"[cage-xfce] {redact_secrets(msg)}\n")
    sys.stderr.flush()


def cage_home_dir() -> Path:
    override = os.environ.get("CLAUDE_CAGE_HOME", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".claude-cage"


def installed_plugin_dir() -> Path:
    return cage_home_dir() / "plugins" / "xfce-desktop"


def load_local_version() -> str:
    for candidate in (LOCAL_PLUGIN_DIR / "plugin.json", installed_plugin_dir() / "plugin.json"):
        if candidate.is_file():
            try:
                ver = str(json.loads(candidate.read_text(encoding="utf-8")).get("version") or "").strip()
                if ver:
                    return ver
            except (OSError, json.JSONDecodeError):
                pass
    return "0.4.0"


def load_model_guest_tool_schemas() -> list[dict[str, Any]]:
    """直接从仓库或已安装 plugin/server.py 加载 6 个高层工具定义，确保离线也可响应 tools/list。"""
    candidates = [LOCAL_PLUGIN_DIR, installed_plugin_dir()]
    for pdir in candidates:
        srv = pdir / "server.py"
        if not srv.is_file():
            continue
        pdir_str = str(pdir)
        added = False
        if pdir_str not in sys.path:
            sys.path.insert(0, pdir_str)
            added = True
        try:
            import importlib
            mod = importlib.import_module("server")
            tools = getattr(mod, "TOOLS", [])
            selected = [
                t for t in tools
                if "model" in (t.get("_meta", {}).get("ui", {}).get("visibility") or ["model"])
            ]
            if selected:
                return selected
        except Exception as exc:
            log_err(f"从 {srv} 读取工具清单失败: {exc}")
        finally:
            if added and pdir_str in sys.path:
                sys.path.remove(pdir_str)
    return [
        {
            "name": name,
            "description": f"XFCE 桌面高层工具 {name}",
            "inputSchema": {"type": "object", "properties": {}},
        }
        for name in MODEL_GUEST_TOOL_NAMES
    ]


def _parse_ssh_host_alias(ssh_config: Path) -> str:
    try:
        for line in ssh_config.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("host "):
                parts = stripped.split()
                if len(parts) >= 2:
                    return parts[1]
    except OSError:
        pass
    return ""


def _socket_connectable(sock_path: Path) -> bool:
    if not sock_path.is_socket():
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(str(sock_path))
        return True
    except OSError:
        return False
    finally:
        try:
            s.close()
        except OSError:
            pass


def discover_ssh_target() -> dict[str, Any] | None:
    """自动发现运行中的 Cage Lima SSH 通道（支持 CAGE_SSH_SOCK / CAGE_LIMA_DIR 覆盖）。"""
    env_sock = os.environ.get("CAGE_SSH_SOCK", "").strip()
    if env_sock:
        sock = Path(env_sock).expanduser()
        if sock.exists():
            cfg = sock.parent / "ssh.config"
            return {
                "socket": str(sock),
                "ssh_config": str(cfg) if cfg.is_file() else "",
                "host_alias": _parse_ssh_host_alias(cfg) if cfg.is_file() else "",
                "instance_dir": str(sock.parent),
            }
        return None

    env_dir = os.environ.get("CAGE_LIMA_DIR", "").strip()
    if env_dir:
        d = Path(env_dir).expanduser()
        sock = d / "ssh.sock"
        cfg = d / "ssh.config"
        if sock.exists() or cfg.is_file():
            return {
                "socket": str(sock) if sock.exists() else "",
                "ssh_config": str(cfg) if cfg.is_file() else "",
                "host_alias": _parse_ssh_host_alias(cfg) if cfg.is_file() else "",
                "instance_dir": str(d),
            }
        return None

    lima_root = cage_home_dir() / "state" / "lima"
    if not lima_root.is_dir():
        return None

    candidates: list[tuple[int, float, Path]] = []
    for sub in lima_root.iterdir():
        if not sub.is_dir() or sub.name.startswith("_"):
            continue
        sock = sub / "ssh.sock"
        if not sock.is_socket():
            continue
        is_base = 1 if sub.name == "base" else 0
        running_bonus = 0 if (sub / "cage-running.json").is_file() else 1
        alive_bonus = 0 if _socket_connectable(sock) else 1
        try:
            mtime = sock.stat().st_mtime
        except OSError:
            mtime = 0.0
        candidates.append((is_base * 10 + alive_bonus * 4 + running_bonus, -mtime, sub))

    if not candidates:
        return None
    candidates.sort(key=lambda x: (x[0], x[1]))
    chosen = candidates[0][2]
    sock = chosen / "ssh.sock"
    cfg = chosen / "ssh.config"
    return {
        "socket": str(sock),
        "ssh_config": str(cfg) if cfg.is_file() else "",
        "host_alias": _parse_ssh_host_alias(cfg) if cfg.is_file() else "",
        "instance_dir": str(chosen),
    }


def build_guest_server_command(target: dict[str, Any] | None = None) -> list[str]:
    """构造启动远端 server.py（或本地测试桩 server.py）的命令列表。"""
    local_override = os.environ.get("CAGE_XFCE_LOCAL_SERVER", "").strip()
    if local_override:
        return [sys.executable, "-B", local_override]

    info = target if target is not None else discover_ssh_target()
    if not info:
        raise RuntimeError(
            "未检测到运行中的 Cage 实例（未找到 ~/.claude-cage/state/lima/*/ssh.sock）。"
            "请先启动 Cage 应用并打开任意工作区，或通过环境变量 CAGE_SSH_SOCK 指定通道。"
        )

    remote_cmd = (
        f'if [ -f "$HOME/{GUEST_PLUGIN_REL}" ]; then '
        f'exec python3 -B "$HOME/{GUEST_PLUGIN_REL}"; '
        f'else echo "未在环境内找到 xfce-desktop 插件（请先在 Cage 插件页点击重新加载）" >&2; exit 127; fi'
    )
    ssh_cfg = info.get("ssh_config") or ""
    alias = info.get("host_alias") or ""
    sock = info.get("socket") or ""
    if ssh_cfg and alias:
        cmd = ["ssh", "-F", ssh_cfg, "-o", "BatchMode=yes", "-o", "LogLevel=ERROR"]
        if sock:
            cmd.extend(["-o", f"ControlPath={sock}"])
        cmd.extend([alias, "--", remote_cmd])
        return cmd
    if sock:
        return [
            "ssh",
            "-S", sock,
            "-o", "ControlMaster=no",
            "-o", "BatchMode=yes",
            "-o", "LogLevel=ERROR",
            "127.0.0.1",
            "--",
            remote_cmd,
        ]
    raise RuntimeError("SSH 通道配置不完整，无法连接 Cage 桌面环境。")


class GuestMCPClient:
    """复用的远端 server.py MCP stdio 客户端。"""

    def __init__(self) -> None:
        self.proc: subprocess.Popen[str] | None = None
        self.req_id = 0
        self.initialized = False

    def ensure_started(self) -> None:
        if self.proc is not None and self.proc.poll() is None:
            return
        self.close()
        cmd = build_guest_server_command()
        self.proc = subprocess.Popen(
            cmd,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
        self.initialized = False
        init_res = self._raw_rpc("initialize", {"protocolVersion": "2024-11-05"})
        if "error" in init_res:
            raise RuntimeError(f"初始化远端 MCP 服务失败: {init_res['error']}")
        self.initialized = True

    def _raw_rpc(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self.proc is not None and self.proc.stdin is not None and self.proc.stdout is not None
        self.req_id += 1
        payload: dict[str, Any] = {"jsonrpc": "2.0", "id": self.req_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            self.proc.stdin.write(json.dumps(payload, ensure_ascii=False) + "\n")
            self.proc.stdin.flush()
        except BrokenPipeError as exc:
            err_text = self._drain_stderr()
            self.close()
            raise RuntimeError(f"与远端插件连接中断: {err_text or exc}") from exc

        line = self.proc.stdout.readline()
        if not line:
            err_text = self._drain_stderr()
            self.close()
            raise RuntimeError(f"远端插件未返回响应: {err_text or '进程已退出'}")
        return json.loads(line)

    def _drain_stderr(self) -> str:
        if self.proc is None or self.proc.stderr is None:
            return ""
        try:
            if self.proc.poll() is not None:
                return redact_secrets(self.proc.stderr.read().strip())
        except OSError:
            pass
        return ""

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
        self.ensure_started()
        resp = self._raw_rpc("tools/call", {"name": name, "arguments": arguments or {}})
        if "error" in resp:
            raise RuntimeError(resp["error"].get("message", str(resp["error"])))
        result = resp.get("result") or {}
        if result.get("isError"):
            content = result.get("content") or []
            msg = content[0].get("text", "远端工具执行失败") if content else "远端工具执行失败"
            raise RuntimeError(redact_secrets(msg))
        if "structuredContent" in result and result["structuredContent"] is not None:
            return result["structuredContent"]
        content = result.get("content") or []
        if content and content[0].get("text"):
            try:
                return json.loads(content[0]["text"])
            except json.JSONDecodeError:
                return {"text": content[0]["text"]}
        return {}

    def close(self) -> None:
        if self.proc is None:
            return
        try:
            if self.proc.stdin:
                self.proc.stdin.close()
        except OSError:
            pass
        try:
            self.proc.wait(timeout=2.0)
        except subprocess.TimeoutExpired:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream:
                try:
                    stream.close()
                except OSError:
                    pass
        self.proc = None
        self.initialized = False


def inspect_host_plugin_status(check_guest: bool = True) -> dict[str, Any]:
    pdir = installed_plugin_dir()
    manifest_path = pdir / "plugin.json"
    installed = manifest_path.is_file()
    version = ""
    if installed:
        try:
            version = str(json.loads(manifest_path.read_text(encoding="utf-8")).get("version") or "")
        except (OSError, json.JSONDecodeError):
            version = ""

    symlinks: list[str] = []
    file_count = 0
    if pdir.is_dir():
        for item in pdir.rglob("*"):
            if item.is_symlink():
                symlinks.append(str(item.relative_to(pdir)))
            elif item.is_file():
                file_count += 1

    cli_bin = Path.home() / ".local" / "bin" / "cage-xfce"
    skill_roots = {
        "antigravity": Path.home() / ".gemini" / "config" / "skills" / "cage-xfce-desktop" / "SKILL.md",
        "claude_code": Path.home() / ".claude" / "skills" / "cage-xfce-desktop" / "SKILL.md",
        "codex": Path.home() / ".codex" / "skills" / "cage-xfce-desktop" / "SKILL.md",
    }
    skills_status = {k: p.is_file() for k, p in skill_roots.items()}

    local_override = os.environ.get("CAGE_XFCE_LOCAL_SERVER", "").strip()
    ssh_info = None if local_override else discover_ssh_target()
    guest_reachable = False
    guest_version = ""
    guest_error = ""
    if check_guest and (local_override or ssh_info):
        client = GuestMCPClient()
        try:
            st = client.call_tool("desktop_status", {})
            guest_reachable = True
            guest_version = str(st.get("version") or "")
        except Exception as exc:
            guest_error = redact_secrets(str(exc))
        finally:
            client.close()

    return {
        "host_plugin_dir": str(pdir),
        "plugin_installed": installed,
        "plugin_version": version,
        "plugin_file_count": file_count,
        "plugin_symlinks": symlinks,
        "cli_installed": cli_bin.is_file() and os.access(cli_bin, os.X_OK),
        "cli_path": str(cli_bin),
        "skills_installed": skills_status,
        "ssh_target_found": bool(ssh_info) or bool(local_override),
        "ssh_socket": ssh_info.get("socket", "") if ssh_info else "",
        "guest_reachable": guest_reachable,
        "guest_version": guest_version,
        "guest_error": guest_error,
    }


def run_host_plugin_configure(args: dict[str, Any], client: GuestMCPClient | None = None) -> dict[str, Any]:
    verify = args.get("verify_install", True) is not False
    default_res = str(args.get("default_resolution") or "").strip()
    if default_res:
        m = RESOLUTION_RE.match(default_res)
        if not m:
            raise ValueError("default_resolution 格式无效，应为 宽x高（例如 1440x900）")
        w, h = int(m.group(1)), int(m.group(2))
        if not (640 <= w <= 3840 and 480 <= h <= 2160):
            raise ValueError("default_resolution 超出允许范围（宽 640-3840，高 480-2160）")

    result: dict[str, Any] = {}
    if verify:
        status = inspect_host_plugin_status(check_guest=False)
        result["host_status"] = status
        if not status["plugin_installed"]:
            raise RuntimeError(f"宿主机尚未安装插件：{status['host_plugin_dir']}（请先运行 bash install.sh）")
        if status["plugin_symlinks"]:
            raise RuntimeError(f"宿主机插件目录存在非法符号链接: {status['plugin_symlinks']}")

    if default_res:
        own_client = client is None
        c = client or GuestMCPClient()
        try:
            applied = c.call_tool("desktop_apply", {"config": {"default": {"resolution": default_res}}})
            result["default_resolution"] = default_res
            result["apply_result"] = applied
        finally:
            if own_client:
                c.close()

    return result


def build_agent_setup_snippets() -> dict[str, Any]:
    cli_cmd = str(Path.home() / ".local" / "bin" / "cage-xfce")
    if not Path(cli_cmd).is_file():
        cli_cmd = "cage-xfce"
    return {
        "cli_command": cli_cmd,
        "claude_code": {
            "command": f"claude mcp add cage-xfce -- {cli_cmd} mcp",
            "note": "在任意终端执行上述命令即可为 Claude Code 注册 MCP 工具（不会直接改动 ~/.claude.json）。",
        },
        "codex": {
            "command": f"codex mcp add cage-xfce -- {cli_cmd} mcp",
            "toml_snippet": f'[mcp_servers.cage-xfce]\ncommand = "{cli_cmd}"\nargs = ["mcp"]\n',
            "note": "可执行 codex mcp add，或将上方片段粘贴至 ~/.codex/config.toml。",
        },
        "antigravity": {
            "json_snippet": {
                "mcpServers": {
                    "cage-xfce": {
                        "command": cli_cmd,
                        "args": ["mcp"],
                    }
                }
            },
            "note": "可在 Antigravity MCP 配置中添加上述 stdio 服务，或直接通过已安装的 cage-xfce-desktop Skill 调用 cage-xfce CLI。",
        },
    }


def serve_mcp_stdio() -> int:
    """运行宿主机 MCP stdio 桥接服务：对外暴露 6 个高层远端工具 + 2 个宿主机工具。"""
    guest_tools = load_model_guest_tool_schemas()
    all_tools = [*guest_tools, *HOST_TOOLS]
    version = load_local_version()
    client = GuestMCPClient()

    try:
        for line in sys.stdin:
            line = line.strip()
            if not line:
                continue
            try:
                req = json.loads(line)
            except json.JSONDecodeError as exc:
                reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"invalid json: {exc}"}}
                sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
                sys.stdout.flush()
                continue

            if "id" not in req:
                continue

            req_id = req["id"]
            method = req.get("method")
            params = req.get("params") or {}
            result: dict[str, Any] | None = None

            if method == "initialize":
                proto = params.get("protocolVersion", "2024-11-05")
                result = {
                    "protocolVersion": proto,
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "cage-xfce", "version": version},
                }
            elif method == "ping":
                result = {}
            elif method == "tools/list":
                result = {"tools": all_tools}
            elif method == "tools/call":
                tool_name = str(params.get("name") or "").strip()
                tool_args = params.get("arguments") or {}
                try:
                    if tool_name == "host_plugin_status":
                        data = inspect_host_plugin_status(check_guest=True)
                    elif tool_name == "host_plugin_configure":
                        data = run_host_plugin_configure(tool_args, client=client)
                    else:
                        data = client.call_tool(tool_name, tool_args)
                    result = {
                        "content": [{"type": "text", "text": json.dumps(data, ensure_ascii=False)}],
                        "structuredContent": data,
                    }
                except Exception as exc:
                    msg = redact_secrets(str(exc))
                    log_err(f"tool {tool_name} failed: {msg}")
                    result = {
                        "content": [{"type": "text", "text": msg}],
                        "isError": True,
                    }

            reply_out: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id}
            if result is None:
                reply_out["error"] = {"code": -32601, "message": "method not found"}
            else:
                reply_out["result"] = result
            sys.stdout.write(json.dumps(reply_out, ensure_ascii=False) + "\n")
            sys.stdout.flush()
    finally:
        client.close()
    return 0


def _print_result(data: Any, as_json: bool, formatter=None) -> None:
    if as_json or formatter is None:
        print(json.dumps(data, ensure_ascii=False, indent=2))
    else:
        formatter(data)


def _format_status(data: dict[str, Any]) -> None:
    print(f"XFCE Desktop v{data.get('version', '?')} | 依赖就绪: {data.get('dependencies_ready')} | netns 隔离就绪: {data.get('netns_ready')}")
    d = data.get("default") or {}
    d_state = "运行中" if d.get("running") else ("异常降级" if d.get("degraded") else "已停止")
    print(f"  [默认桌面] {d_state} | 端口 {d.get('port')} | {d.get('resolution')} | {d.get('url') or '-'}")
    for inst in data.get("instances") or []:
        st = "运行中" if inst.get("running") else ("异常降级" if inst.get("degraded") else "已停止")
        proxy = f" | 代理 {inst['proxy_url']}" if inst.get("proxy_url") else ""
        print(f"  [{inst.get('name')}] ({inst.get('id')}) {st} | {inst.get('network_mode')} | 端口 {inst.get('port')} | {inst.get('resolution')}{proxy}")
        if inst.get("url"):
            print(f"      URL: {inst['url']}")
    for hint in data.get("hints") or []:
        print(f"提示: {hint}")


def _format_init_agents(data: dict[str, Any]) -> None:
    print("=== Claude Code（复制执行）===")
    print(f"  {data['claude_code']['command']}\n")
    print("=== Codex（复制执行，或写入 ~/.codex/config.toml）===")
    print(f"  {data['codex']['command']}\n")
    print(data["codex"]["toml_snippet"])
    print("=== Antigravity MCP（粘贴至 mcp_config.json）===")
    print(json.dumps(data["antigravity"]["json_snippet"], ensure_ascii=False, indent=2))


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cage-xfce",
        description="XFCE Linux 桌面宿主机统一 CLI 与跨 Agent MCP 桥接工具",
    )
    parser.add_argument("--json", action="store_true", help="输出原始结构化 JSON")
    sub = parser.add_subparsers(dest="command", required=True)

    p_status = sub.add_parser("status", help="查看默认桌面、隔离实例、依赖与后台任务状态")
    p_status.add_argument("--exit-ip", action="store_true", help="顺带探测运行中桌面的出口 IP")
    p_status.add_argument("--apps", action="store_true", help="顺带返回默认桌面应用摘要")
    p_status.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    p_up = sub.add_parser("up", help="幂等创建、配置并启动默认桌面或指定隔离实例")
    p_up.add_argument("target", nargs="?", default="default", help="目标桌面名称或 ID，默认 default")
    p_up.add_argument("--proxy", dest="proxy_url", default=None, help="上游代理地址（传入默认启用 netns_proxy）")
    p_up.add_argument("--mode", dest="network_mode", choices=["shared", "env_proxy", "netns_proxy"], default=None)
    p_up.add_argument("--res", dest="resolution", default=None, help="分辨率，如 1440x900")
    p_up.add_argument("--tz", dest="timezone", default=None, help="IANA 时区，如 Asia/Tokyo")
    p_up.add_argument("--locale", default=None, help="语言，如 en_US.UTF-8")
    p_up.add_argument("--verify-ip", action="store_true", help="启动后自动检测出口 IP")
    p_up.add_argument("--no-test-proxy", action="store_true", help="跳过启动前代理连通性预检")
    p_up.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    p_down = sub.add_parser("down", help="停止（或删除）默认桌面或指定隔离实例")
    p_down.add_argument("target", nargs="?", default="default", help="目标桌面名称或 ID")
    p_down.add_argument("--delete", action="store_true", help="停止后同步删除隔离实例")
    p_down.add_argument("--remove-data", action="store_true", help="配合 --delete 一并删除独立 HOME 数据")
    p_down.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    p_ip = sub.add_parser("ip", help="探测目标桌面的真实出口 IP 与地域")
    p_ip.add_argument("target", nargs="?", default="default", help="目标桌面名称或 ID")
    p_ip.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    p_diag = sub.add_parser("diagnose", help="对目标桌面执行健康体检与日志收集")
    p_diag.add_argument("target", nargs="?", default="default", help="目标桌面名称或 ID")
    p_diag.add_argument("--no-ip", action="store_true", help="跳过出口 IP 探测")
    p_diag.add_argument("--no-logs", action="store_true", help="跳过 systemd 日志收集")
    p_diag.add_argument("--lines", type=int, default=30, help="日志行数（默认 30）")
    p_diag.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    p_app = sub.add_parser("app", help="应用管理（list / launch / install / uninstall / deps / job）")
    app_sub = p_app.add_subparsers(dest="app_action", required=True)

    p_app_list = app_sub.add_parser("list", help="列出已安装应用")
    p_app_list.add_argument("target", nargs="?", default="default")
    p_app_list.add_argument("--query", default="")
    p_app_list.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_app_launch = app_sub.add_parser("launch", help="启动 GUI 应用（桌面未运行时默认自动唤醒）")
    p_app_launch.add_argument("app", help=".desktop ID 或应用名关键词")
    p_app_launch.add_argument("--target", default="default")
    p_app_launch.add_argument("--no-auto-start", action="store_true")
    p_app_launch.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_app_install = app_sub.add_parser("install", help="提交异步应用安装任务")
    p_app_install.add_argument("--kind", choices=["apt", "deb", "appimage"], default="")
    p_app_install.add_argument("--packages", nargs="*", default=None)
    p_app_install.add_argument("--source", default="")
    p_app_install.add_argument("--name", default="")
    p_app_install.add_argument("--target", default="default")
    p_app_install.add_argument("--no-sandbox", action="store_true")
    p_app_install.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_app_uninstall = app_sub.add_parser("uninstall", help="提交异步应用卸载任务")
    p_app_uninstall.add_argument("app", help="APT 包名或 AppImage 标识")
    p_app_uninstall.add_argument("--kind", choices=["apt", "appimage"], default="apt")
    p_app_uninstall.add_argument("--target", default="default")
    p_app_uninstall.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_app_deps = app_sub.add_parser("deps", help="一键补齐桌面与网络隔离基础依赖")
    p_app_deps.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_app_job = app_sub.add_parser("job", help="查询后台任务进度或任务列表")
    p_app_job.add_argument("job_id", nargs="?", default="")
    p_app_job.add_argument("--json", action="store_true", default=argparse.SUPPRESS)

    p_apply = sub.add_parser("apply", help="按声明式 JSON 文件（或 - 标准输入）幂等同步桌面配置")
    p_apply.add_argument("file", help="JSON 文件路径，或 - 从标准输入读取")
    p_apply.add_argument("--dry-run", action="store_true", help="仅预览变更计划")
    p_apply.add_argument("--prune", action="store_true", help="清理未在配置中声明的多余实例")
    p_apply.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    p_export = sub.add_parser("export", help="导出当前桌面与隔离实例为声明式配置 JSON（密码已打码）")
    p_export.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    p_init = sub.add_parser("init-agents", help="输出 Claude Code / Codex / Antigravity 即插即用接入配置")
    p_init.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="输出 JSON")

    sub.add_parser("mcp", help="启动宿主机 MCP stdio 桥接服务")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    ns = parser.parse_args(argv)
    as_json = bool(getattr(ns, "json", False))

    if ns.command == "mcp":
        return serve_mcp_stdio()

    if ns.command == "init-agents":
        data = build_agent_setup_snippets()
        _print_result(data, as_json, _format_init_agents)
        return 0

    client = GuestMCPClient()
    try:
        if ns.command == "status":
            data = client.call_tool("desktop_status", {
                "include_exit_ip": bool(ns.exit_ip),
                "include_apps": bool(ns.apps),
            })
            _print_result(data, as_json, _format_status)
        elif ns.command == "up":
            payload: dict[str, Any] = {
                "target": ns.target,
                "verify_exit_ip": bool(ns.verify_ip),
                "test_proxy": not bool(ns.no_test_proxy),
            }
            if ns.proxy_url is not None:
                payload["proxy_url"] = ns.proxy_url
            if ns.network_mode is not None:
                payload["network_mode"] = ns.network_mode
            if ns.resolution is not None:
                payload["resolution"] = ns.resolution
            if ns.timezone is not None:
                payload["timezone"] = ns.timezone
            if ns.locale is not None:
                payload["locale"] = ns.locale
            data = client.call_tool("desktop_up", payload)
            _print_result(data, as_json)
        elif ns.command == "down":
            data = client.call_tool("desktop_down", {
                "target": ns.target,
                "delete": bool(ns.delete),
                "remove_data": bool(ns.remove_data),
            })
            _print_result(data, as_json)
        elif ns.command == "ip":
            data = client.call_tool("instance_exit_ip", {"instance_id": ns.target})
            _print_result(data, as_json)
        elif ns.command == "diagnose":
            data = client.call_tool("desktop_diagnose", {
                "target": ns.target,
                "check_exit_ip": not bool(ns.no_ip),
                "include_logs": not bool(ns.no_logs),
                "lines": ns.lines,
            })
            _print_result(data, as_json)
        elif ns.command == "app":
            act = ns.app_action
            if act == "list":
                data = client.call_tool("desktop_app", {"action": "list", "target": ns.target, "query": ns.query})
            elif act == "launch":
                data = client.call_tool("desktop_app", {
                    "action": "launch",
                    "target": ns.target,
                    "app": ns.app,
                    "auto_start": not bool(ns.no_auto_start),
                })
            elif act == "install":
                data = client.call_tool("desktop_app", {
                    "action": "install",
                    "target": ns.target,
                    "kind": ns.kind,
                    "packages": ns.packages,
                    "source": ns.source,
                    "name": ns.name,
                    "no_sandbox": bool(ns.no_sandbox),
                })
            elif act == "uninstall":
                data = client.call_tool("desktop_app", {
                    "action": "uninstall",
                    "target": ns.target,
                    "kind": ns.kind,
                    "app": ns.app,
                })
            elif act == "deps":
                data = client.call_tool("desktop_app", {"action": "install_deps"})
            elif act == "job":
                data = client.call_tool("desktop_app", {"action": "job_status", "job_id": ns.job_id})
            else:
                raise ValueError(f"未知应用子命令: {act}")
            _print_result(data, as_json)
        elif ns.command == "apply":
            raw_text = sys.stdin.read() if ns.file == "-" else Path(ns.file).read_text(encoding="utf-8")
            cfg = json.loads(raw_text)
            data = client.call_tool("desktop_apply", {
                "config": cfg,
                "dry_run": bool(ns.dry_run),
                "prune_extra": bool(ns.prune),
            })
            _print_result(data, as_json)
        elif ns.command == "export":
            st = client.call_tool("desktop_status", {})
            d = st.get("default") or {}
            cfg = {
                "default": {
                    "resolution": d.get("resolution") or "1440x900",
                    "running": bool(d.get("running")),
                },
                "instances": [
                    {
                        "name": inst["name"],
                        "network_mode": inst.get("network_mode") or "shared",
                        "resolution": inst.get("resolution") or "1440x900",
                        "running": bool(inst.get("running")),
                        **({"proxy_url": inst["proxy_url"]} if inst.get("proxy_url") else {}),
                        **({"timezone": inst["timezone"]} if inst.get("timezone") else {}),
                        **({"locale": inst["locale"]} if inst.get("locale") else {}),
                    }
                    for inst in (st.get("instances") or [])
                ],
            }
            print(json.dumps(cfg, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        log_err(str(exc))
        return 1
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
