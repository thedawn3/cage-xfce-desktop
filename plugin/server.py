#!/usr/bin/env python3
"""MCP 服务端：管理原生 XFCE4 桌面、netns 代理强隔离多实例、出口 IP 核验与异步应用管理。

仅使用 Python 3 标准库，通过按行分隔的 JSON-RPC 2.0（stdin/stdout）通信。
所有诊断日志仅输出到 stderr，严禁污染 stdout。
"""

import errno
import fcntl
import json
import os
import re
import secrets
import shlex
import shutil
import socket
import stat
import string
import subprocess
import sys
import time
import urllib.parse
from pathlib import Path

sys.dont_write_bytecode = True

PLUGIN_DIR = Path(__file__).resolve().parent
if str(PLUGIN_DIR) not in sys.path:
    sys.path.insert(0, str(PLUGIN_DIR))

import app_manager
import netns_proxy

def _load_plugin_version() -> str:
    manifest_file = PLUGIN_DIR / "plugin.json"
    if manifest_file.is_file():
        try:
            ver = str(json.loads(manifest_file.read_text(encoding="utf-8")).get("version") or "").strip()
            if ver:
                return ver
        except (OSError, json.JSONDecodeError):
            pass
    return "0.4.0"

PLUGIN_VERSION = _load_plugin_version()
SERVER_INFO = {"name": "xfce-desktop", "version": PLUGIN_VERSION}

DEFAULT_INSTANCE_ID = "default"
DEFAULT_PORT = 16200
INSTANCE_PORT_MIN = 16201
INSTANCE_PORT_MAX = 16212
MAX_INSTANCES = 12

VNC_UNIT_PREFIX = "cage-xfce-plugin-vnc-"
WEB_UNIT_PREFIX = "cage-xfce-plugin-web-"
EGRESS_UNIT_PREFIX = "cage-xfce-plugin-egress-"
RELAY_UNIT_PREFIX = "cage-xfce-plugin-relay-"
NETNS_PREFIX = "xfce-net-"

NETWORK_MODES = ("shared", "env_proxy", "netns_proxy")
INSTANCE_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,23}$")
RESOLUTION_RE = re.compile(r"^(\d{3,4})x(\d{3,4})$")
DISPLAY_NUM_RE = re.compile(r"^\d{1,4}$")
TIMEZONE_RE = re.compile(r"^[A-Za-z0-9_+-]+(?:/[A-Za-z0-9_+-]+){0,2}$")
LOCALE_RE = re.compile(r"^[a-z]{2,3}(?:_[A-Z]{2})?(?:\.[A-Za-z0-9-]+)?$")
FIELD_CODE_RE = re.compile(r"%[fFuUdDnNickvm]")

VIEWER_TEMPLATE = PLUGIN_DIR / "novnc-viewer.html"
NETNS_PROXY_SCRIPT = PLUGIN_DIR / "netns_proxy.py"
SYSTEM_NOVNC_DIR = Path("/usr/share/novnc")
SBIN_PATH = "/usr/sbin:/sbin:/usr/bin:/bin"
SAFE_BASE_ENV_KEYS = ("PATH", "USER", "LOGNAME", "SHELL", "LANG", "LC_ALL", "TZ", "TERM")

# MCP 工具可见性元数据：6 个高层幂等工具面向模型与侧边栏双可见，18 个底层细粒度工具仅面向侧边栏 UI
APP_ONLY_META = {"ui": {"visibility": ["app"]}}
MODEL_AND_APP_META = {"ui": {"visibility": ["model", "app"]}}

# 所有 MCP 工具描述、标题、注解与参数说明均保持中性功能描述，严格规避宿主保留词校验
TOOLS = [
    # ---- 面向模型与侧边栏的 6 个高层幂等工具 ----
    {
        "name": "desktop_status",
        "title": "查询桌面与实例状态",
        "description": "查看默认 XFCE4 桌面、全部隔离实例、基础依赖与后台任务的摘要状态，并返回下一步操作提示。",
        "annotations": {
            "title": "查询桌面与实例状态",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "_meta": MODEL_AND_APP_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "include_exit_ip": {"type": "boolean", "description": "是否顺带探测运行中实例的出口 IP，默认 false"},
                "include_apps": {"type": "boolean", "description": "是否顺带返回默认桌面已安装应用摘要，默认 false"},
            },
        },
    },
    {
        "name": "desktop_up",
        "title": "一键准备并启动桌面",
        "description": "幂等准备并启动默认桌面或指定隔离实例：按名称或 ID 定位，不存在时自动创建，配置变更时自动更新并重启，可选先测代理连通性与出口 IP。",
        "annotations": {
            "title": "一键准备并启动桌面",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "_meta": MODEL_AND_APP_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "目标桌面：default、已有实例 ID 或显示名称；不存在的名称将自动新建隔离实例"},
                "proxy_url": {"type": "string", "description": "可选上游代理地址（http/https/socks5/socks5h）；传入且未指定 network_mode 时默认启用 netns_proxy"},
                "network_mode": {"type": "string", "enum": list(NETWORK_MODES), "description": "网络模式：shared / env_proxy / netns_proxy"},
                "resolution": {"type": "string", "description": "可选分辨率，例如 1440x900 或 1920x1080"},
                "timezone": {"type": "string", "description": "可选 IANA 时区，例如 Asia/Tokyo 或 America/New_York"},
                "locale": {"type": "string", "description": "可选界面语言，例如 en_US.UTF-8 或 zh_CN.UTF-8"},
                "verify_exit_ip": {"type": "boolean", "description": "启动后是否自动探测实际出口 IP，默认 false"},
                "test_proxy": {"type": "boolean", "description": "配置代理时是否在启动前先测代理连通性，默认 true"},
            },
        },
    },
    {
        "name": "desktop_down",
        "title": "停止或删除桌面实例",
        "description": "停止默认桌面或指定隔离实例（支持按名称或 ID 定位）；设置 delete=true 可同步删除隔离实例配置并可选清理独立数据目录。",
        "annotations": {
            "title": "停止或删除桌面实例",
            "readOnlyHint": False,
            "destructiveHint": True,
            "idempotentHint": True,
            "openWorldHint": False,
        },
        "_meta": MODEL_AND_APP_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "目标桌面名称或 ID，默认 default"},
                "delete": {"type": "boolean", "description": "是否在停止后删除该隔离实例（默认桌面不可删除），默认 false"},
                "remove_data": {"type": "boolean", "description": "delete=true 时是否一并删除独立 HOME 数据目录，默认 false"},
            },
        },
    },
    {
        "name": "desktop_app",
        "title": "管理与启动桌面应用",
        "description": "统一管理桌面应用：列出已安装应用（list）、启动应用并在桌面未运行时自动唤醒（launch）、异步安装或卸载应用（install / uninstall）、一键安装基础依赖（install_deps）以及查询后台任务进度（job_status）。",
        "annotations": {
            "title": "管理与启动桌面应用",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": False,
            "openWorldHint": True,
        },
        "_meta": MODEL_AND_APP_META,
        "inputSchema": {
            "type": "object",
            "required": ["action"],
            "properties": {
                "action": {
                    "type": "string",
                    "enum": ["list", "install", "launch", "uninstall", "install_deps", "job_status"],
                    "description": "操作类型",
                },
                "target": {"type": "string", "description": "目标桌面名称或 ID，默认 default"},
                "query": {"type": "string", "description": "action=list 时的关键词过滤"},
                "app": {"type": "string", "description": "action=launch 时的 .desktop ID 或应用名关键词；action=uninstall 时的包名或 AppImage 标识"},
                "auto_start": {"type": "boolean", "description": "action=launch 时若目标桌面未运行是否自动先启动，默认 true"},
                "kind": {"type": "string", "enum": ["apt", "deb", "appimage"], "description": "install / uninstall 类型"},
                "packages": {"type": "array", "items": {"type": "string"}, "description": "kind=apt 时提供 1~10 个软件包名"},
                "source": {"type": "string", "description": "kind=deb/appimage 时提供 https:// URL 或本地绝对路径"},
                "name": {"type": "string", "description": "kind=appimage 时的应用标识 slug"},
                "no_sandbox": {"type": "boolean", "description": "kind=appimage 时是否追加 --no-sandbox，默认 false"},
                "job_id": {"type": "string", "description": "action=job_status 时的任务 ID（留空则返回最近任务列表）"},
            },
        },
    },
    {
        "name": "desktop_apply",
        "title": "声明式同步桌面配置",
        "description": "按声明式 JSON 配置幂等对齐默认桌面、隔离实例列表与推荐 APT 应用；支持 dry_run 预览变更计划与可选 prune_extra 清理未声明实例。",
        "annotations": {
            "title": "声明式同步桌面配置",
            "readOnlyHint": False,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "_meta": MODEL_AND_APP_META,
        "inputSchema": {
            "type": "object",
            "required": ["config"],
            "properties": {
                "config": {
                    "type": "object",
                    "description": "声明式配置对象，包含可选 default、instances 与 apps 字段",
                    "properties": {
                        "default": {
                            "type": "object",
                            "properties": {
                                "resolution": {"type": "string"},
                                "running": {"type": "boolean"},
                            },
                        },
                        "instances": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "required": ["name"],
                                "properties": {
                                    "name": {"type": "string"},
                                    "network_mode": {"type": "string", "enum": list(NETWORK_MODES)},
                                    "proxy_url": {"type": "string"},
                                    "resolution": {"type": "string"},
                                    "timezone": {"type": "string"},
                                    "locale": {"type": "string"},
                                    "running": {"type": "boolean"},
                                },
                            },
                        },
                        "apps": {
                            "type": "object",
                            "properties": {
                                "apt": {"type": "array", "items": {"type": "string"}},
                            },
                        },
                    },
                },
                "prune_extra": {"type": "boolean", "description": "是否删除未在 config.instances 中声明的已有隔离实例，默认 false"},
                "dry_run": {"type": "boolean", "description": "是否仅预览变更计划而不执行实际变更，默认 false"},
            },
        },
    },
    {
        "name": "desktop_diagnose",
        "title": "桌面与网络一键体检",
        "description": "对默认桌面或指定隔离实例执行健康体检：汇总依赖状态、服务与隔离命名空间运行状况、出口 IP 探测、最近日志、问题列表与修复建议。",
        "annotations": {
            "title": "桌面与网络一键体检",
            "readOnlyHint": True,
            "destructiveHint": False,
            "idempotentHint": True,
            "openWorldHint": True,
        },
        "_meta": MODEL_AND_APP_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "target": {"type": "string", "description": "目标桌面名称或 ID，默认 default"},
                "check_exit_ip": {"type": "boolean", "description": "是否探测当前出口 IP，默认 true"},
                "include_logs": {"type": "boolean", "description": "是否附带最近 systemd 日志，默认 true"},
                "lines": {"type": "integer", "minimum": 10, "maximum": 200, "description": "日志行数，默认 30"},
            },
        },
    },
    # ---- 仅供侧边栏控制台调用的 18 个细粒度工具 ----
    {
        "name": "desktop_overview",
        "description": "检查当前环境依赖，并返回默认 XFCE4 桌面与全部隔离桌面实例的运行状态、网络隔离状态与 noVNC 访问地址。",
        "_meta": APP_ONLY_META,
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "desktop_start",
        "description": "启动默认桌面或指定隔离实例（若配置 netns_proxy 则自动创建独立 netns、Fake-IP DNS 与专属代理出口）。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "instance_id": {"type": "string", "description": "实例 ID 或名称，默认 default"},
                "resolution": {"type": "string", "description": "可选分辨率，例如 1440x900"},
            },
        },
    },
    {
        "name": "desktop_stop",
        "description": "停止默认桌面或指定隔离实例的全部服务（VNC / noVNC / 独立代理 / netns）。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "instance_id": {"type": "string", "description": "实例 ID 或名称，默认 default"},
            },
        },
    },
    {
        "name": "desktop_resize",
        "description": "通过 xrandr 动态调整运行中桌面的分辨率。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "required": ["width", "height"],
            "properties": {
                "instance_id": {"type": "string", "description": "实例 ID 或名称，默认 default"},
                "width": {"type": "integer", "minimum": 640, "maximum": 3840},
                "height": {"type": "integer", "minimum": 480, "maximum": 2160},
            },
        },
    },
    {
        "name": "desktop_logs",
        "description": "读取指定桌面实例最近的 systemd 运行日志（VNC / Web / 代理中继），便于故障排查。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "instance_id": {"type": "string", "description": "实例 ID 或名称，默认 default"},
                "lines": {"type": "integer", "minimum": 10, "maximum": 200},
            },
        },
    },
    {
        "name": "instance_create",
        "description": "创建一个新的隔离 XFCE4 桌面实例，支持 shared / env_proxy / netns_proxy 三种网络模式与独立时区/语言。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "required": ["name"],
            "properties": {
                "name": {"type": "string", "description": "实例显示名称（1~64 字符）"},
                "network_mode": {"type": "string", "enum": list(NETWORK_MODES)},
                "proxy_url": {"type": "string", "description": "可选代理地址（http/https/socks5/socks5h）"},
                "resolution": {"type": "string", "description": "可选分辨率，例如 1440x900"},
                "timezone": {"type": "string", "description": "可选 IANA 时区，例如 Asia/Tokyo 或 America/New_York"},
                "locale": {"type": "string", "description": "可选界面语言，例如 en_US.UTF-8 或 zh_CN.UTF-8"},
            },
        },
    },
    {
        "name": "instance_update",
        "description": "修改已有隔离桌面实例的名称、网络隔离模式、代理地址、分辨率、时区或语言。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "required": ["instance_id"],
            "properties": {
                "instance_id": {"type": "string"},
                "name": {"type": "string"},
                "network_mode": {"type": "string", "enum": list(NETWORK_MODES)},
                "proxy_url": {"type": "string"},
                "resolution": {"type": "string"},
                "timezone": {"type": "string"},
                "locale": {"type": "string"},
            },
        },
    },
    {
        "name": "instance_delete",
        "description": "删除隔离桌面实例（先自动停止全部服务并清理 netns），可选一并清理独立 HOME 数据。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "required": ["instance_id"],
            "properties": {
                "instance_id": {"type": "string"},
                "remove_profile": {"type": "boolean", "description": "是否同时删除实例独立 HOME 数据"},
            },
        },
    },
    {
        "name": "proxy_test",
        "description": "测试上游 HTTP/HTTPS/SOCKS5/SOCKS5H 代理连通性、认证状态，并可选检测出站真实出口 IP 与地域（结果自动打码）。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "required": ["proxy_url"],
            "properties": {
                "proxy_url": {"type": "string"},
                "check_exit_ip": {"type": "boolean", "description": "连通后是否同步探测出口 IP 与地域，默认 true"},
            },
        },
    },
    {
        "name": "instance_exit_ip",
        "description": "检测默认桌面或指定隔离实例当前生效的出站真实出口 IP、地域与运营商信息。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "instance_id": {"type": "string", "description": "实例 ID 或名称，默认 default"},
                "endpoints": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "可选自定义探测地址（仅限 https:// 或 http://127.0.0.1 测试桩）",
                },
            },
        },
    },
    {
        "name": "deps_install",
        "description": "提交后台异步任务，一键安装缺失的 XFCE4、TigerVNC、websockify、noVNC 与网络隔离基础依赖。",
        "_meta": APP_ONLY_META,
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "apps_list",
        "description": "枚举当前环境已安装的桌面 GUI 应用（.desktop 条目），支持关键词筛选。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "instance_id": {"type": "string", "description": "实例 ID 或名称，默认 default"},
                "query": {"type": "string", "description": "按名称/说明过滤关键词"},
            },
        },
    },
    {
        "name": "apps_launch",
        "description": "在指定的运行中 XFCE4 桌面实例（及其隔离命名空间）中异步拉起已安装的 GUI 应用。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "required": ["desktop_id"],
            "properties": {
                "instance_id": {"type": "string", "description": "实例 ID 或名称，默认 default"},
                "desktop_id": {"type": "string", "description": ".desktop 文件名，如 xfce4-terminal.desktop"},
            },
        },
    },
    {
        "name": "apps_managed",
        "description": "列出指定桌面实例已安装的受管 AppImage 应用，以及推荐 APT 应用安装状态。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "instance_id": {"type": "string", "description": "实例 ID 或名称，默认 default"},
            },
        },
    },
    {
        "name": "apps_install",
        "description": "提交后台异步应用安装任务（支持 apt / deb / appimage），立即返回 job_id 避免单次调用超时。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "required": ["kind"],
            "properties": {
                "kind": {"type": "string", "enum": ["apt", "deb", "appimage"]},
                "packages": {"type": "array", "items": {"type": "string"}, "description": "kind=apt 时提供 1~10 个包名"},
                "source": {"type": "string", "description": "kind=deb/appimage 时提供 https:// URL 或本地绝对路径"},
                "name": {"type": "string", "description": "kind=appimage 时提供应用标识 slug"},
                "instance_id": {"type": "string", "description": "kind=appimage 时的目标桌面实例，默认 default"},
                "no_sandbox": {"type": "boolean", "description": "kind=appimage 时是否追加 --no-sandbox（仅 Electron 应用需要，默认 false）"},
            },
        },
    },
    {
        "name": "apps_uninstall",
        "description": "提交后台异步应用卸载任务（支持 apt / appimage，自动拦截核心系统包及级联卸载）。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "required": ["kind", "target"],
            "properties": {
                "kind": {"type": "string", "enum": ["apt", "appimage"]},
                "target": {"type": "string", "description": "APT 包名或 AppImage 标识 slug"},
                "instance_id": {"type": "string", "description": "kind=appimage 时的目标桌面实例，默认 default"},
            },
        },
    },
    {
        "name": "jobs_list",
        "description": "列出近期异步应用或依赖安装/卸载后台任务。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
        },
    },
    {
        "name": "job_status",
        "description": "查询指定异步任务的实时状态与最近输出日志。",
        "_meta": APP_ONLY_META,
        "inputSchema": {
            "type": "object",
            "required": ["job_id"],
            "properties": {
                "job_id": {"type": "string"},
                "tail_lines": {"type": "integer", "minimum": 1, "maximum": 300},
            },
        },
    },
]

def data_root() -> Path:
    override = os.environ.get("XFCE_PLUGIN_DATA_DIR", "").strip()
    if override:
        return Path(override)
    return Path.home() / ".local" / "share" / "cage-xfce-plugin"

def runtime_root() -> Path:
    override = os.environ.get("XFCE_PLUGIN_RUNTIME_DIR", "").strip()
    if override:
        return Path(override)
    return Path("/run/cage-xfce-plugin")

def ctrl_root() -> Path:
    override = os.environ.get("XFCE_PLUGIN_CTRL_DIR", "").strip()
    if override:
        return Path(override)
    return Path("/run/cage-xfce-plugin-ctrl")

def instances_file() -> Path:
    return data_root() / "instances.json"

def registry_lock_file() -> Path:
    return data_root() / "instances.lock"

def profiles_root() -> Path:
    return data_root() / "profiles"

def keyring_secrets_root() -> Path:
    return data_root() / "keyring-secrets"

def ensure_keyring_secret(instance_id: str) -> str:
    """为指定实例生成并持久化 0600 随机密钥环解锁口令（仅控制面可读，绝不落盘到 session.sh 或 argv）。"""
    root = keyring_secrets_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(root, 0o700)
    secret_path = root / f"{instance_id}.key"
    if secret_path.is_file() and not secret_path.is_symlink():
        existing = secret_path.read_text(encoding="utf-8").strip()
        if len(existing) >= 16:
            return existing
    alphabet = string.ascii_letters + string.digits
    secret = "".join(secrets.choice(alphabet) for _ in range(32))
    _atomic_write_text(secret_path, secret + "\n", mode=0o600)
    return secret

def _feed_keyring_unlock_fifo(
    fifo_path: Path,
    secret: str,
    vnc_unit: str | None = None,
    timeout: float = 15.0,
) -> bool:
    """向 session.sh 创建的 0600 FIFO 投递解锁口令（O_NONBLOCK 轮询等待 reader，避免阻塞与泄露）。"""
    deadline = time.monotonic() + timeout
    payload = (secret + "\n").encode("utf-8")
    while time.monotonic() < deadline:
        if vnc_unit and not unit_active(vnc_unit):
            return False
        try:
            st = os.lstat(str(fifo_path))
        except FileNotFoundError:
            time.sleep(0.05)
            continue
        if not stat.S_ISFIFO(st.st_mode):
            time.sleep(0.05)
            continue
        try:
            fd = os.open(str(fifo_path), os.O_WRONLY | os.O_NONBLOCK)
        except OSError as exc:
            if exc.errno in (errno.ENXIO, errno.ENOENT):
                time.sleep(0.05)
                continue
            return False
        try:
            view = memoryview(payload)
            written = 0
            while written < len(payload):
                written += os.write(fd, view[written:])
            return True
        except OSError:
            return False
        finally:
            try:
                os.close(fd)
            except OSError:
                pass
    return False

def web_root() -> Path:
    return runtime_root() / "web-root"

def which_sbin(name: str) -> str | None:
    return shutil.which(name, path=f"{os.environ.get('PATH', '')}:{SBIN_PATH}")

def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    """使用 O_NOFOLLOW 随机临时文件原子写入，杜绝符号链接覆盖与先建后 chmod 竞态。"""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)

def _atomic_write_bytes(path: Path, data: bytes, mode: int = 0o600) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)

def _with_lock(lock_path: Path, fn):
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            return fn()
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

def default_resolution() -> str:
    raw = os.environ.get("XFCE_DEFAULT_RESOLUTION", "1440x900").strip()
    try:
        return validate_resolution(raw)
    except ValueError:
        return "1440x900"

def default_proxy() -> str:
    raw = os.environ.get("XFCE_DEFAULT_PROXY", "").strip()
    if not raw:
        return ""
    try:
        netns_proxy.parse_proxy_url(raw)
        return raw
    except ValueError:
        return ""

def validate_resolution(raw: str) -> str:
    text = (raw or "").strip()
    match = RESOLUTION_RE.match(text)
    if not match:
        raise ValueError("分辨率格式无效，应为 宽x高（例如 1440x900）")
    w, h = int(match.group(1)), int(match.group(2))
    if not (640 <= w <= 3840 and 480 <= h <= 2160):
        raise ValueError("分辨率超出允许范围（宽 640-3840，高 480-2160）")
    return f"{w}x{h}"

def validate_timezone(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if len(text) > 64 or ".." in text or not TIMEZONE_RE.match(text):
        raise ValueError("时区格式无效（例如 Asia/Tokyo 或 America/New_York）")
    return text

def validate_locale(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    if len(text) > 32 or not LOCALE_RE.match(text):
        raise ValueError("语言格式无效（例如 en_US.UTF-8 或 zh_CN.UTF-8）")
    return text

def validate_optional_proxy(raw: str) -> str:
    text = (raw or "").strip()
    if not text:
        return ""
    netns_proxy.parse_proxy_url(text)
    return text

def validate_network_mode(raw: str | None, proxy_url: str) -> str:
    if raw is None or not str(raw).strip():
        return "env_proxy" if proxy_url else "shared"
    mode = str(raw).strip()
    if mode not in NETWORK_MODES:
        raise ValueError(f"无效的网络模式: {mode}（可选 shared / env_proxy / netns_proxy）")
    if mode == "netns_proxy" and not proxy_url:
        raise ValueError("启用独立 netns 强隔离模式必须先配置合法的上游代理地址")
    return mode

def resolve_record_network_mode(rec: dict) -> str:
    raw = rec.get("network_mode")
    if raw in NETWORK_MODES:
        return raw
    return "env_proxy" if rec.get("proxy_url") else "shared"

def validate_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name or len(name) > 64 or any(ch in name for ch in ("\n", "\r", "\x00")):
        raise ValueError("实例名称不能为空且长度不能超过 64 个字符")
    return name

def validate_instance_id(raw: str, allow_default: bool = True) -> str:
    inst_id = (raw or "").strip() or DEFAULT_INSTANCE_ID
    if inst_id == DEFAULT_INSTANCE_ID:
        if not allow_default:
            raise ValueError("不允许对默认桌面 default 执行此操作")
        return inst_id
    if not INSTANCE_ID_RE.match(inst_id):
        raise ValueError("实例 ID 无效（仅支持小写字母、数字和连字符，长度 1~24）")
    return inst_id

def load_registry() -> dict:
    path = instances_file()
    if not path.exists():
        return {"default": {"resolution": default_resolution()}, "instances": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return {"default": {"resolution": default_resolution()}, "instances": []}
    if not isinstance(data, dict):
        data = {}
    default_cfg = data.get("default")
    if not isinstance(default_cfg, dict):
        default_cfg = {"resolution": default_resolution()}
    instances = data.get("instances")
    if not isinstance(instances, list):
        instances = []
    return {"default": default_cfg, "instances": instances}

def save_registry(registry: dict) -> None:
    root = data_root()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    _atomic_write_text(instances_file(), json.dumps(registry, ensure_ascii=False, indent=2) + "\n", mode=0o600)

def find_instance(registry: dict, instance_id: str) -> dict | None:
    for item in registry["instances"]:
        if item.get("id") == instance_id:
            return item
    return None

def resolve_target_instance(
    target: str | None,
    registry: dict | None = None,
    *,
    allow_default: bool = True,
    allow_missing: bool = False,
    allow_unregistered_id: bool = False,
) -> str | None:
    """按 ID 或显示名称解析目标桌面实例（支持 default/默认/默认桌面、精确 ID、不区分大小写唯一名称）。"""
    raw = str(target or "").strip()
    if not raw or raw.lower() == DEFAULT_INSTANCE_ID or raw in ("默认", "默认桌面", "默认 XFCE4 桌面"):
        if not allow_default:
            raise ValueError("不允许对默认桌面 default 执行此操作")
        return DEFAULT_INSTANCE_ID

    reg = registry if registry is not None else load_registry()
    for item in reg["instances"]:
        if item.get("id") == raw:
            return raw

    low = raw.lower()
    matches = [item for item in reg["instances"] if str(item.get("name", "")).strip().lower() == low]
    if len(matches) == 1:
        return str(matches[0]["id"])
    if len(matches) > 1:
        desc = ", ".join(f"{m.get('name')}({m.get('id')})" for m in matches)
        raise ValueError(f"存在多个同名实例 {raw!r}，请改用具体实例 ID：{desc}")

    if allow_missing:
        return None
    if allow_unregistered_id and INSTANCE_ID_RE.match(raw):
        return raw
    if INSTANCE_ID_RE.match(raw):
        raise ValueError(f"未找到隔离实例: {raw}")
    raise ValueError(f"未找到名为 {raw!r} 的桌面实例")

def allocate_port(registry: dict) -> int:
    used = {DEFAULT_PORT}
    for item in registry["instances"]:
        port = item.get("port")
        if isinstance(port, int):
            used.add(port)
    for port in range(INSTANCE_PORT_MIN, INSTANCE_PORT_MAX + 1):
        if port not in used:
            return port
    raise ValueError(f"隔离实例数量已达上限（最多 {MAX_INSTANCES} 个）")

def generate_instance_id(name: str, registry: dict) -> str:
    existing = {DEFAULT_INSTANCE_ID} | {item.get("id", "") for item in registry["instances"]}
    slug = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:14]
    prefix = slug if slug and slug[0].isalnum() else "desk"
    for _ in range(32):
        suffix = "".join(secrets.choice(string.ascii_lowercase + string.digits) for _ in range(4))
        candidate = f"{prefix}-{suffix}"[:24].strip("-")
        if candidate not in existing and INSTANCE_ID_RE.match(candidate):
            return candidate
    raise RuntimeError("无法分配唯一实例 ID")

def vnc_unit_name(instance_id: str) -> str:
    return f"{VNC_UNIT_PREFIX}{instance_id}.service"

def web_unit_name(instance_id: str) -> str:
    return f"{WEB_UNIT_PREFIX}{instance_id}.service"

def egress_unit_name(instance_id: str) -> str:
    return f"{EGRESS_UNIT_PREFIX}{instance_id}.service"

def relay_unit_name(instance_id: str) -> str:
    return f"{RELAY_UNIT_PREFIX}{instance_id}.service"

def netns_name(instance_id: str) -> str:
    return f"{NETNS_PREFIX}{instance_id}"

def instance_runtime_dir(instance_id: str) -> Path:
    return runtime_root() / instance_id

def instance_ctrl_dir(instance_id: str) -> Path:
    return ctrl_root() / instance_id

def instance_home_dir(instance_id: str) -> Path:
    if instance_id == DEFAULT_INSTANCE_ID:
        return Path.home()
    return profiles_root() / instance_id

def instance_lock_path(instance_id: str) -> Path:
    return data_root() / f".lifecycle-{instance_id}.lock"

def run_cmd(args: list[str], *, input_text: str | None = None, timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run(
        args,
        input=input_text,
        text=True,
        capture_output=True,
        timeout=timeout,
        check=False,
    )

def unit_active(unit: str) -> bool:
    if shutil.which("systemctl") is None:
        return False
    res = run_cmd(["systemctl", "is-active", "--quiet", unit], timeout=5.0)
    return res.returncode == 0

def unit_main_pid(unit: str) -> int:
    if shutil.which("systemctl") is None:
        return 0
    res = run_cmd(["systemctl", "show", "-p", "MainPID", "--value", unit], timeout=5.0)
    if res.returncode != 0:
        return 0
    try:
        return int(res.stdout.strip())
    except ValueError:
        return 0

def check_dependencies() -> dict:
    checks = {
        "xfce4_session": bool(shutil.which("xfce4-session")),
        "startxfce4": bool(shutil.which("startxfce4")),
        "xtigervnc": bool(shutil.which("Xtigervnc")),
        "tigervncpasswd": bool(shutil.which("tigervncpasswd")),
        "xauth": bool(shutil.which("xauth")),
        "websockify": bool(shutil.which("websockify")),
        "novnc_rfb": (SYSTEM_NOVNC_DIR / "core" / "rfb.js").is_file(),
        "systemctl": bool(shutil.which("systemctl")),
        "systemd_run": bool(shutil.which("systemd-run")),
        "sudo_nopasswd": False,
        "ip": bool(which_sbin("ip")),
        "iptables": bool(which_sbin("iptables")),
        "sysctl": bool(which_sbin("sysctl")),
        "nsenter": bool(which_sbin("nsenter")),
    }
    if shutil.which("sudo"):
        res = run_cmd(["sudo", "-n", "true"], timeout=5.0)
        checks["sudo_nopasswd"] = res.returncode == 0
    base_keys = ("xfce4_session", "startxfce4", "xtigervnc", "tigervncpasswd", "websockify", "novnc_rfb", "systemctl", "systemd_run", "sudo_nopasswd")
    netns_keys = ("ip", "iptables", "sysctl", "nsenter", "sudo_nopasswd")
    missing = [k for k in base_keys if not checks[k]]
    netns_missing = [k for k in netns_keys if not checks[k]]
    return {
        "ready": len(missing) == 0,
        "missing": missing,
        "netns_ready": len(netns_missing) == 0,
        "netns_missing": netns_missing,
        "details": checks,
    }

def _ensure_dir_under_run(root: Path, mode_str: str) -> None:
    uid, gid = os.getuid(), os.getgid()
    if root.exists() and os.access(root, os.W_OK | os.X_OK):
        return
    resolved = root.resolve(strict=False)
    is_under_run = False
    try:
        is_under_run = resolved.is_relative_to(Path("/run").resolve(strict=False))
    except OSError:
        is_under_run = str(resolved).startswith("/run/")
    if is_under_run:
        res = run_cmd(
            ["sudo", "-n", "install", "-d", "-m", mode_str, "-o", str(uid), "-g", str(gid), str(resolved)],
            timeout=10.0,
        )
        if res.returncode != 0:
            raise RuntimeError(f"无法创建运行时目录 {resolved}: {res.stderr.strip() or res.stdout.strip()}")
    else:
        root.mkdir(mode=int(mode_str, 8), parents=True, exist_ok=True)

def ensure_runtime_root() -> None:
    _ensure_dir_under_run(runtime_root(), "0755")

def ensure_ctrl_root() -> None:
    _ensure_dir_under_run(ctrl_root(), "0700")

def ensure_web_root() -> None:
    ensure_runtime_root()
    target = web_root()
    target.mkdir(mode=0o755, parents=True, exist_ok=True)
    for sub in ("core", "vendor"):
        src = SYSTEM_NOVNC_DIR / sub
        dst = target / sub
        if not src.is_dir():
            continue
        if sub == "core" and not (dst / "rfb.js").is_file():
            shutil.copytree(src, dst, symlinks=False, dirs_exist_ok=True)
        elif sub == "vendor" and not dst.is_dir():
            shutil.copytree(src, dst, symlinks=False, dirs_exist_ok=True)
    if not VIEWER_TEMPLATE.is_file():
        raise RuntimeError(f"缺少 noVNC 视图模板: {VIEWER_TEMPLATE}")
    viewer_dst = target / "viewer.html"
    content = VIEWER_TEMPLATE.read_bytes()
    if not viewer_dst.is_file() or viewer_dst.read_bytes() != content:
        _atomic_write_bytes(viewer_dst, content, mode=0o644)

def read_runtime_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""

def read_display_num(rdir: Path) -> str:
    val = read_runtime_text(rdir / "display")
    if val and DISPLAY_NUM_RE.match(val):
        return val
    return ""

def unix_socket_alive(sock_path: Path, timeout: float = 0.5) -> bool:
    """对 Unix Domain Socket 做真实 connect 探活，识别崩溃后残留的僵死 socket 文件。"""
    if not sock_path.is_socket():
        return False
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(timeout)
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

def build_viewer_url(port: int, password: str, title: str, network_mode: str = "shared") -> str:
    params = urllib.parse.urlencode(
        {"password": password, "title": title, "scale": "1", "mode": network_mode},
        quote_via=urllib.parse.quote,
    )
    return f"http://127.0.0.1:{port}/viewer.html#{params}"

def tcp_ready(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False

def port_in_use(port: int) -> bool:
    return tcp_ready("127.0.0.1", port, timeout=0.2)

def inspect_desktop_state(
    instance_id: str,
    name: str,
    port: int,
    proxy_url: str,
    resolution: str,
    network_mode: str,
    timezone: str = "",
    locale: str = "",
) -> dict:
    vnc_up = unit_active(vnc_unit_name(instance_id))
    web_up = unit_active(web_unit_name(instance_id))
    egress_up = unit_active(egress_unit_name(instance_id))
    relay_up = unit_active(relay_unit_name(instance_id))
    netns_up = Path(f"/run/netns/{netns_name(instance_id)}").exists()

    rdir = instance_runtime_dir(instance_id)
    sock_alive = unix_socket_alive(rdir / "vnc.sock") if vnc_up else False
    display_num = read_display_num(rdir)
    password = read_runtime_text(rdir / "password")
    running = vnc_up and web_up and sock_alive and bool(display_num) and bool(password)
    if network_mode == "netns_proxy":
        running = running and egress_up and relay_up and netns_up
    degraded = (not running) and any((vnc_up, web_up, egress_up, relay_up, netns_up))
    url = build_viewer_url(port, password, name, network_mode) if running else ""
    return {
        "id": instance_id,
        "name": name,
        "is_default": instance_id == DEFAULT_INSTANCE_ID,
        "running": running,
        "degraded": degraded,
        "vnc_active": vnc_up,
        "web_active": web_up,
        "egress_active": egress_up,
        "relay_active": relay_up,
        "netns_active": netns_up,
        "keyring_ready": (rdir / "keyring-ready").is_file(),
        "network_mode": network_mode,
        "display": f":{display_num}" if display_num else "",
        "port": port,
        "proxy_url": netns_proxy.mask_proxy_url(proxy_url),
        "proxy_configured": bool(proxy_url),
        "resolution": resolution,
        "timezone": timezone,
        "locale": locale,
        "url": url,
        "home": str(instance_home_dir(instance_id)),
    }

def tool_desktop_overview(_args: dict) -> dict:
    registry = load_registry()
    deps = check_dependencies()
    default_res = registry["default"].get("resolution") or default_resolution()
    default_state = inspect_desktop_state(
        DEFAULT_INSTANCE_ID,
        "默认 XFCE4 桌面",
        DEFAULT_PORT,
        "",
        default_res,
        "shared",
    )
    inst_states = []
    for item in registry["instances"]:
        inst_states.append(
            inspect_desktop_state(
                item["id"],
                item["name"],
                int(item["port"]),
                item.get("proxy_url", ""),
                item.get("resolution") or default_resolution(),
                resolve_record_network_mode(item),
                timezone=item.get("timezone", ""),
                locale=item.get("locale", ""),
            )
        )
    return {
        "version": PLUGIN_VERSION,
        "dependencies": deps,
        "default": default_state,
        "instances": inst_states,
        "max_instances": MAX_INSTANCES,
        "settings": {
            "default_resolution": default_resolution(),
            "default_proxy": netns_proxy.mask_proxy_url(default_proxy()),
            "default_proxy_configured": bool(default_proxy()),
        },
    }

def setup_netns(instance_id: str) -> None:
    """在内核中幂等创建 Fail-Closed 隔离命名空间（无 eth0/veth、禁 IPv6、TCP 全量 REDIRECT -> 15301）。"""
    ip_bin = which_sbin("ip") or "/usr/sbin/ip"
    iptables_bin = which_sbin("iptables") or "/usr/sbin/iptables"
    sysctl_bin = which_sbin("sysctl") or "/usr/sbin/sysctl"
    ns = netns_name(instance_id)
    script = f"""set -euo pipefail
ns={shlex.quote(ns)}
exec 9>/run/cage-xfce-plugin-netns.lock
flock -w 20 9
if [[ ! -e "/run/netns/$ns" ]]; then
  {shlex.quote(ip_bin)} netns add "$ns"
  trap '{shlex.quote(ip_bin)} netns del "$ns" 2>/dev/null || true' ERR
  {shlex.quote(ip_bin)} -n "$ns" link set lo up
  {shlex.quote(ip_bin)} netns exec "$ns" {shlex.quote(sysctl_bin)} -qw net.ipv4.ip_unprivileged_port_start=0
  {shlex.quote(ip_bin)} -n "$ns" link add uplink type dummy
  {shlex.quote(ip_bin)} -n "$ns" address add 192.0.2.1/32 dev uplink
  {shlex.quote(ip_bin)} -n "$ns" link set uplink up
  {shlex.quote(ip_bin)} -n "$ns" route add default dev uplink
  {shlex.quote(ip_bin)} netns exec "$ns" {shlex.quote(sysctl_bin)} -qw net.ipv6.conf.all.disable_ipv6=1
  if ! {shlex.quote(ip_bin)} netns exec "$ns" {shlex.quote(iptables_bin)} -t nat -C OUTPUT ! -d 127.0.0.0/8 -p tcp -j REDIRECT --to-ports 15301 2>/dev/null; then
    {shlex.quote(ip_bin)} netns exec "$ns" {shlex.quote(iptables_bin)} -t nat -A OUTPUT ! -d 127.0.0.0/8 -p tcp -j REDIRECT --to-ports 15301
  fi
  trap - ERR
fi
install -d -m 0755 "/etc/netns/$ns"
printf 'nameserver 127.0.0.1\\noptions attempts:1 timeout:4\\n' > "/etc/netns/$ns/resolv.conf"
if grep -q '^hosts:' /etc/nsswitch.conf 2>/dev/null; then
  sed -E 's/^hosts:.*/hosts: files dns/' /etc/nsswitch.conf > "/etc/netns/$ns/nsswitch.conf"
else
  printf 'hosts: files dns\\n' > "/etc/netns/$ns/nsswitch.conf"
fi
"""
    res = run_cmd(["sudo", "-n", "/bin/bash", "-se"], input_text=script, timeout=25.0)
    if res.returncode != 0:
        raise RuntimeError(f"初始化隔离网络命名空间 {ns} 失败: {res.stderr.strip() or res.stdout.strip()}")

def teardown_netns(instance_id: str) -> None:
    """强制清理命名空间内残留孤儿进程后安全销毁命名空间与 /etc/netns 配置。"""
    ns = netns_name(instance_id)
    ip_bin = which_sbin("ip") or "/usr/sbin/ip"
    if not Path(f"/run/netns/{ns}").exists() and not Path(f"/etc/netns/{ns}").exists():
        return
    script = f"""set -euo pipefail
ns={shlex.quote(ns)}
exec 9>/run/cage-xfce-plugin-netns.lock
flock -w 20 9
if [[ -e "/run/netns/$ns" ]]; then
  pids="$({shlex.quote(ip_bin)} netns pids "$ns" 2>/dev/null || true)"
  if [[ -n "$pids" ]]; then
    kill -TERM $pids 2>/dev/null || true
    sleep 0.5
    pids="$({shlex.quote(ip_bin)} netns pids "$ns" 2>/dev/null || true)"
    if [[ -n "$pids" ]]; then
      kill -KILL $pids 2>/dev/null || true
      sleep 0.2
    fi
  fi
  {shlex.quote(ip_bin)} netns del "$ns" 2>/dev/null || true
fi
if [[ -d "/etc/netns/$ns" ]]; then
  rm -f -- "/etc/netns/$ns/resolv.conf" "/etc/netns/$ns/nsswitch.conf"
  rmdir -- "/etc/netns/$ns" 2>/dev/null || true
fi
"""
    run_cmd(["sudo", "-n", "/bin/bash", "-se"], input_text=script, timeout=15.0)

def write_session_script(
    script_path: Path,
    runtime_dir: Path,
    home_dir: Path,
    geometry: str,
    proxy_url: str,
    network_mode: str,
    is_isolated: bool,
    timezone: str = "",
    locale: str = "",
) -> None:
    env_lines = ""
    if network_mode == "netns_proxy":
        env_lines += (
            "export HTTP_PROXY='http://127.0.0.1:15302'\n"
            "export HTTPS_PROXY='http://127.0.0.1:15302'\n"
            "export ALL_PROXY='socks5h://127.0.0.1:15302'\n"
            "export http_proxy='http://127.0.0.1:15302'\n"
            "export https_proxy='http://127.0.0.1:15302'\n"
            "export all_proxy='socks5h://127.0.0.1:15302'\n"
            "export NO_PROXY='127.0.0.1,localhost,::1'\n"
            "export no_proxy='127.0.0.1,localhost,::1'\n"
        )
    elif network_mode == "env_proxy" and proxy_url:
        q_proxy = shlex.quote(proxy_url)
        env_lines += (
            f"export HTTP_PROXY={q_proxy}\n"
            f"export HTTPS_PROXY={q_proxy}\n"
            f"export ALL_PROXY={q_proxy}\n"
            f"export http_proxy={q_proxy}\n"
            f"export https_proxy={q_proxy}\n"
            f"export all_proxy={q_proxy}\n"
            "export NO_PROXY='127.0.0.1,localhost,::1'\n"
            "export no_proxy='127.0.0.1,localhost,::1'\n"
        )
    if timezone:
        env_lines += f"export TZ={shlex.quote(timezone)}\n"
    if locale:
        q_loc = shlex.quote(locale)
        env_lines += f"export LANG={q_loc}\nexport LC_ALL={q_loc}\n"
    if is_isolated:
        env_lines += (
            'export XDG_CONFIG_HOME="$HOME/.config"\n'
            'export XDG_DATA_HOME="$HOME/.local/share"\n'
            'export XDG_CACHE_HOME="$HOME/.cache"\n'
        )

    body = f"""#!/usr/bin/env bash
set -euo pipefail
umask 077

export HOME={shlex.quote(str(home_dir))}
export XDG_RUNTIME_DIR={shlex.quote(str(runtime_dir))}
{env_lines}
mkdir -p "$HOME" "$HOME/.config/xfce4/xfconf/xfce-perchannel-xml" "$XDG_RUNTIME_DIR"
chmod 0700 "$XDG_RUNTIME_DIR"

xfwm4_cfg="$HOME/.config/xfce4/xfconf/xfce-perchannel-xml/xfwm4.xml"
if [[ ! -f "$xfwm4_cfg" ]]; then
  cat > "$xfwm4_cfg" <<'XML'
<?xml version="1.0" encoding="UTF-8"?>
<channel name="xfwm4" version="1.0">
  <property name="general" type="empty">
    <property name="use_compositing" type="bool" value="false"/>
  </property>
</channel>
XML
fi

rm -f "$XDG_RUNTIME_DIR/vnc.sock" "$XDG_RUNTIME_DIR/display" "$XDG_RUNTIME_DIR/Xauthority" "$XDG_RUNTIME_DIR/dbus-address"

# 主动选择空闲 X11 Display 号，提前写入 Xauthority Cookie，彻底消除 X11 鉴权竞态
disp_num=""
for cand in $(seq 10 99); do
  if [[ ! -e "/tmp/.X11-unix/X${{cand}}" ]] && [[ ! -e "/tmp/.X${{cand}}-lock" ]]; then
    disp_num="$cand"
    break
  fi
done
if [[ -z "$disp_num" ]]; then
  echo "未找到可用的 X11 Display 号" >&2
  exit 1
fi

auth_args=()
if command -v xauth >/dev/null 2>&1; then
  cookie="$(python3 -B -c 'import secrets; print(secrets.token_hex(16))')"
  touch "$XDG_RUNTIME_DIR/Xauthority"
  chmod 0600 "$XDG_RUNTIME_DIR/Xauthority"
  xauth -f "$XDG_RUNTIME_DIR/Xauthority" add ":${{disp_num}}" . "$cookie"
  export XAUTHORITY="$XDG_RUNTIME_DIR/Xauthority"
  auth_args=(-auth "$XDG_RUNTIME_DIR/Xauthority")
fi

# -rfbport -1 彻底禁用 5900+N TCP 端口，仅保留 0600 Unix Socket
Xtigervnc ":${{disp_num}}" \\
  "${{auth_args[@]}}" \\
  -rfbport -1 \\
  -rfbunixpath "$XDG_RUNTIME_DIR/vnc.sock" \\
  -rfbunixmode 0600 \\
  -geometry {shlex.quote(geometry)} \\
  -depth 24 \\
  -SecurityTypes VncAuth \\
  -PasswordFile "$XDG_RUNTIME_DIR/vnc-password" \\
  -AlwaysShared \\
  -nolisten tcp &
vnc_pid=$!

xfce_pid=""
cleanup() {{
  rm -f "$XDG_RUNTIME_DIR/unlock" 2>/dev/null || true
  if [[ -n "$xfce_pid" ]]; then
    kill -TERM "$xfce_pid" 2>/dev/null || true
  fi
  kill -TERM "$vnc_pid" 2>/dev/null || true
}}
trap cleanup EXIT INT TERM

for _ in $(seq 1 150); do
  if ! kill -0 "$vnc_pid" 2>/dev/null; then
    echo "Xtigervnc 进程提前退出" >&2
    exit 1
  fi
  if [[ -S "$XDG_RUNTIME_DIR/vnc.sock" ]] && [[ -S "/tmp/.X11-unix/X${{disp_num}}" ]]; then
    break
  fi
  sleep 0.1
done

if [[ ! -S "$XDG_RUNTIME_DIR/vnc.sock" ]]; then
  echo "等待 Xtigervnc Unix Socket 就绪超时" >&2
  exit 1
fi

printf '%s\\n' "$disp_num" > "$XDG_RUNTIME_DIR/display"
export DISPLAY=":${{disp_num}}"
export DESKTOP_SESSION=xfce
export XDG_CURRENT_DESKTOP=XFCE
export XDG_SESSION_TYPE=x11

# 关闭 X11 屏保与 DPMS，避免挂机后黑屏无法交互
if command -v xset >/dev/null 2>&1; then
  xset s off -dpms 2>/dev/null || true
fi

if command -v dbus-run-session >/dev/null 2>&1; then
  dbus-run-session -- /bin/bash -ec '
    set -euo pipefail
    umask 077
    cleanup_unlock() {{
      rm -f "$XDG_RUNTIME_DIR/unlock" 2>/dev/null || true
    }}
    trap cleanup_unlock EXIT INT TERM
    printf "%s\\n" "${{DBUS_SESSION_BUS_ADDRESS:-}}" > "$XDG_RUNTIME_DIR/dbus-address"
    chmod 0600 "$XDG_RUNTIME_DIR/dbus-address" 2>/dev/null || true
    if command -v dbus-update-activation-environment >/dev/null 2>&1; then
      dbus-update-activation-environment DISPLAY XAUTHORITY HOME XDG_RUNTIME_DIR DBUS_SESSION_BUS_ADDRESS XDG_CURRENT_DESKTOP DESKTOP_SESSION XDG_SESSION_TYPE 2>/dev/null || true
    fi
    if command -v gnome-keyring-daemon >/dev/null 2>&1; then
      rm -f "$XDG_RUNTIME_DIR/unlock" "$XDG_RUNTIME_DIR/keyring-ready" "$XDG_RUNTIME_DIR/keyring-skipped"
      mkfifo -m 0600 "$XDG_RUNTIME_DIR/unlock"
      unlock_rc=0
      gnome-keyring-daemon --unlock --components=secrets < "$XDG_RUNTIME_DIR/unlock" >/dev/null 2>&1 || unlock_rc=$?
      rm -f "$XDG_RUNTIME_DIR/unlock"
      keyring_ok=0
      if [[ "$unlock_rc" -eq 0 ]]; then
        if command -v gdbus >/dev/null 2>&1; then
          keyring_unlocked() {{
            gdbus call --session --dest org.freedesktop.secrets --object-path /org/freedesktop/secrets/aliases/login --method org.freedesktop.DBus.Properties.Get org.freedesktop.Secret.Collection Locked 2>/dev/null | grep -q false &&
            gdbus call --session --dest org.freedesktop.secrets --object-path /org/freedesktop/secrets/aliases/default --method org.freedesktop.DBus.Properties.Get org.freedesktop.Secret.Collection Locked 2>/dev/null | grep -q false
          }}
          for _ in $(seq 1 50); do
            if keyring_unlocked; then
              keyring_ok=1
              break
            fi
            sleep 0.1
          done
        else
          keyring_ok=1
        fi
      fi
      if [[ "$keyring_ok" -eq 1 ]]; then
        touch "$XDG_RUNTIME_DIR/keyring-ready"
      else
        # 解锁失败时绝不删除或重置已有 login.keyring，仅记录告警并优雅降级继续启动桌面
        echo "[xfce-desktop] 密钥环自动解锁未就绪，已有密钥数据未修改。" >&2
        touch "$XDG_RUNTIME_DIR/keyring-skipped"
      fi
    fi
    trap - EXIT INT TERM
    exec startxfce4
  ' &
else
  startxfce4 &
fi
xfce_pid=$!

# 双向监护：任一方（Xtigervnc 或 XFCE 会话）退出立即终止另一方，杜绝假活僵尸服务
wait -n "$vnc_pid" "$xfce_pid" || true
"""
    _atomic_write_text(script_path, body, mode=0o700)

def stop_units(instance_id: str) -> None:
    for unit in (web_unit_name(instance_id), vnc_unit_name(instance_id)):
        run_cmd(["sudo", "-n", "systemctl", "stop", unit], timeout=20.0)
        run_cmd(["sudo", "-n", "systemctl", "reset-failed", unit], timeout=10.0)
    if instance_id != DEFAULT_INSTANCE_ID:
        teardown_netns(instance_id)
    for unit in (relay_unit_name(instance_id), egress_unit_name(instance_id)):
        run_cmd(["sudo", "-n", "systemctl", "stop", unit], timeout=20.0)
        run_cmd(["sudo", "-n", "systemctl", "reset-failed", unit], timeout=10.0)

    rdir = instance_runtime_dir(instance_id)
    for fname in (
        "vnc.sock",
        "display",
        "password",
        "vnc-password",
        "session.sh",
        "Xauthority",
        "dbus-address",
        "relay.ready",
        "unlock",
        "keyring-ready",
        "keyring-skipped",
    ):
        target = rdir / fname
        if target.exists() or target.is_symlink():
            try:
                target.unlink()
            except OSError:
                pass

    cdir = instance_ctrl_dir(instance_id)
    for fname in ("egress.sock", "egress.json", "egress.ready"):
        target = cdir / fname
        if target.exists() or target.is_symlink():
            try:
                target.unlink()
            except OSError:
                pass
    if cdir.is_dir():
        try:
            cdir.rmdir()
        except OSError:
            pass

def journal_tail(unit: str, lines: int = 25) -> str:
    res = run_cmd(["sudo", "-n", "journalctl", "-u", unit, "-n", str(lines), "--no-pager"], timeout=5.0)
    return (res.stdout or res.stderr or "").strip()

def _start_desktop_locked(args: dict) -> dict:
    instance_id = validate_instance_id(args.get("instance_id", DEFAULT_INSTANCE_ID))
    deps = check_dependencies()
    if not deps["ready"]:
        raise RuntimeError(f"当前环境缺少必要组件: {', '.join(deps['missing'])}（可点击一键安装依赖）")

    registry = load_registry()
    if instance_id == DEFAULT_INSTANCE_ID:
        name = "默认 XFCE4 桌面"
        port = DEFAULT_PORT
        proxy_url = ""
        network_mode = "shared"
        timezone = ""
        locale = ""
        res_str = registry["default"].get("resolution") or default_resolution()
        if args.get("resolution"):
            res_str = validate_resolution(args["resolution"])
            registry["default"]["resolution"] = res_str
            save_registry(registry)
    else:
        rec = find_instance(registry, instance_id)
        if rec is None:
            raise ValueError(f"未找到隔离实例: {instance_id}")
        name = rec["name"]
        port = int(rec["port"])
        proxy_url = rec.get("proxy_url", "")
        network_mode = resolve_record_network_mode(rec)
        timezone = rec.get("timezone", "")
        locale = rec.get("locale", "")
        res_str = rec.get("resolution") or default_resolution()
        if args.get("resolution"):
            res_str = validate_resolution(args["resolution"])
            rec["resolution"] = res_str
            save_registry(registry)

    if network_mode == "netns_proxy":
        if not proxy_url:
            raise ValueError("该实例启用了 netns 强隔离模式，但未配置上游代理地址")
        if not deps["netns_ready"]:
            raise RuntimeError(f"当前环境缺少 netns 隔离所需组件: {', '.join(deps['netns_missing'])}")
        netns_proxy.parse_proxy_url(proxy_url)

    current = inspect_desktop_state(instance_id, name, port, proxy_url, res_str, network_mode, timezone, locale)
    if current["running"] and tcp_ready("127.0.0.1", port, timeout=0.5):
        return current

    ensure_web_root()
    stop_units(instance_id)

    if port_in_use(port):
        raise RuntimeError(f"端口 127.0.0.1:{port} 已被其他进程占用，请检查后重试")

    rdir = instance_runtime_dir(instance_id)
    rdir.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(rdir, 0o700)

    home_dir = instance_home_dir(instance_id)
    home_dir.mkdir(parents=True, exist_ok=True)

    uid, gid = str(os.getuid()), str(os.getgid())
    python_bin = sys.executable or "/usr/bin/python3"

    try:
        egress_u = egress_unit_name(instance_id)
        relay_u = relay_unit_name(instance_id)
        vnc_u = vnc_unit_name(instance_id)
        web_u = web_unit_name(instance_id)

        if network_mode == "netns_proxy":
            ensure_ctrl_root()
            cdir = instance_ctrl_dir(instance_id)
            cdir.mkdir(mode=0o700, parents=True, exist_ok=True)
            os.chmod(cdir, 0o700)

            setup_netns(instance_id)
            egress_sock = cdir / "egress.sock"
            egress_ready = cdir / "egress.ready"
            egress_cfg = cdir / "egress.json"
            _atomic_write_text(
                egress_cfg,
                json.dumps(
                    {
                        "socket_path": str(egress_sock),
                        "proxy_url": proxy_url,
                        "ready_file": str(egress_ready),
                    },
                    ensure_ascii=False,
                ),
                mode=0o600,
            )

            st_egress = run_cmd(
                [
                    "sudo", "-n", "systemd-run",
                    f"--unit={egress_u}",
                    f"--uid={uid}",
                    f"--gid={gid}",
                    "--property=KillMode=control-group",
                    "--property=TimeoutStopSec=5",
                    "--",
                    python_bin,
                    "-B",
                    str(NETNS_PROXY_SCRIPT),
                    "egress",
                    "--config",
                    str(egress_cfg),
                ],
                timeout=15.0,
            )
            if st_egress.returncode != 0:
                raise RuntimeError(f"启动独立代理出口服务失败: {st_egress.stderr.strip() or st_egress.stdout.strip()}")

            dl = time.monotonic() + 10.0
            while time.monotonic() < dl:
                if egress_sock.is_socket() and egress_ready.is_file():
                    break
                if not unit_active(egress_u):
                    raise RuntimeError(f"独立代理出口服务退出:\n{journal_tail(egress_u)}")
                time.sleep(0.15)
            else:
                raise RuntimeError(f"等待独立代理出口 socket 超时:\n{journal_tail(egress_u)}")

            relay_ready = rdir / "relay.ready"
            ns = netns_name(instance_id)
            st_relay = run_cmd(
                [
                    "sudo", "-n", "systemd-run",
                    f"--unit={relay_u}",
                    f"--uid={uid}",
                    f"--gid={gid}",
                    f"--property=BindsTo={egress_u}",
                    f"--property=NetworkNamespacePath=/run/netns/{ns}",
                    "--property=KillMode=control-group",
                    "--property=TimeoutStopSec=5",
                    "--",
                    python_bin,
                    "-B",
                    str(NETNS_PROXY_SCRIPT),
                    "relay",
                    "--egress-sock",
                    str(egress_sock),
                    "--ready-file",
                    str(relay_ready),
                ],
                timeout=15.0,
            )
            if st_relay.returncode != 0:
                raise RuntimeError(f"启动 netns 透明中继失败: {st_relay.stderr.strip() or st_relay.stdout.strip()}")

            dl = time.monotonic() + 10.0
            while time.monotonic() < dl:
                if relay_ready.is_file() and unit_active(relay_u):
                    break
                if not unit_active(relay_u):
                    raise RuntimeError(f"netns 透明中继服务退出:\n{journal_tail(relay_u)}")
                time.sleep(0.15)
            else:
                raise RuntimeError(f"等待 netns 透明中继就绪超时:\n{journal_tail(relay_u)}")

        alphabet = string.ascii_letters + string.digits
        password = "".join(secrets.choice(alphabet) for _ in range(8))
        _atomic_write_text(rdir / "password", password + "\n", mode=0o600)

        pw_proc = subprocess.run(
            ["tigervncpasswd", "-f"],
            input=(password + "\n").encode("utf-8"),
            capture_output=True,
            timeout=10.0,
            check=False,
        )
        if pw_proc.returncode != 0 or not pw_proc.stdout:
            raise RuntimeError(f"生成 VNC 密码文件失败: {pw_proc.stderr.decode('utf-8', 'ignore').strip()}")
        _atomic_write_bytes(rdir / "vnc-password", pw_proc.stdout, mode=0o600)

        session_script = rdir / "session.sh"
        write_session_script(
            session_script,
            rdir,
            home_dir,
            res_str,
            proxy_url,
            network_mode,
            is_isolated=(instance_id != DEFAULT_INSTANCE_ID),
            timezone=timezone,
            locale=locale,
        )

        has_keyring = bool(shutil.which("gnome-keyring-daemon")) and bool(shutil.which("dbus-run-session"))
        keyring_secret = ensure_keyring_secret(instance_id) if has_keyring else ""

        vnc_cmd = [
            "sudo", "-n", "systemd-run",
            f"--unit={vnc_u}",
            f"--uid={uid}",
            f"--gid={gid}",
            "--property=KillMode=control-group",
            "--property=TimeoutStopSec=15",
        ]
        if network_mode == "netns_proxy":
            ns = netns_name(instance_id)
            inaccessible = " ".join([
                "-/run/systemd/resolve/io.systemd.Resolve",
                "-/run/dbus/system_bus_socket",
                "-/run/nscd/socket",
                "-/run/user",
                f"-{ctrl_root()}",
                f"-{app_manager.jobs_root(runtime_root())}",
                f"-{instances_file()}",
                f"-{keyring_secrets_root()}",
            ])
            vnc_cmd.extend([
                f"--property=BindsTo={relay_u}",
                "--property=NoNewPrivileges=yes",
                "--property=RestrictSUIDSGID=yes",
                "--property=RestrictNamespaces=yes",
                "--property=LockPersonality=yes",
                f"--property=NetworkNamespacePath=/run/netns/{ns}",
                f"--property=BindReadOnlyPaths=/etc/netns/{ns}/resolv.conf:/etc/resolv.conf",
                f"--property=BindReadOnlyPaths=/etc/netns/{ns}/nsswitch.conf:/etc/nsswitch.conf",
                f"--property=InaccessiblePaths={inaccessible}",
                "--property=PrivateTmp=yes",
            ])
        vnc_cmd.extend(["--", "/bin/bash", str(session_script)])

        start_vnc = run_cmd(vnc_cmd, timeout=15.0)
        if start_vnc.returncode != 0:
            raise RuntimeError(f"启动 VNC 服务失败: {start_vnc.stderr.strip() or start_vnc.stdout.strip()}")

        deadline = time.monotonic() + 20.0
        while time.monotonic() < deadline:
            if read_display_num(rdir) and unix_socket_alive(rdir / "vnc.sock"):
                break
            if not unit_active(vnc_u):
                raise RuntimeError(f"XFCE4 VNC 服务启动失败:\n{journal_tail(vnc_u)}")
            time.sleep(0.2)
        else:
            raise RuntimeError(f"等待 XFCE4 VNC 就绪超时:\n{journal_tail(vnc_u)}")

        if has_keyring and keyring_secret:
            _feed_keyring_unlock_fifo(rdir / "unlock", keyring_secret, vnc_unit=vnc_u, timeout=15.0)
            kr_deadline = time.monotonic() + 6.0
            while time.monotonic() < kr_deadline:
                if (rdir / "keyring-ready").is_file() or (rdir / "keyring-skipped").is_file():
                    break
                if not unit_active(vnc_u):
                    break
                time.sleep(0.1)

        websockify_bin = shutil.which("websockify") or "/usr/bin/websockify"
        start_web = run_cmd(
            [
                "sudo", "-n", "systemd-run",
                f"--unit={web_u}",
                f"--uid={uid}",
                f"--gid={gid}",
                f"--property=BindsTo={vnc_u}",
                "--property=KillMode=control-group",
                "--property=TimeoutStopSec=5",
                "--",
                websockify_bin,
                f"--unix-target={rdir / 'vnc.sock'}",
                f"--web={web_root()}",
                "--heartbeat=30",
                "--file-only",
                f"127.0.0.1:{port}",
            ],
            timeout=15.0,
        )
        if start_web.returncode != 0:
            raise RuntimeError(f"启动 noVNC 代理失败: {start_web.stderr.strip() or start_web.stdout.strip()}")

        web_deadline = time.monotonic() + 10.0
        while time.monotonic() < web_deadline:
            if unit_active(web_u) and tcp_ready("127.0.0.1", port, timeout=0.4):
                break
            if not unit_active(web_u):
                raise RuntimeError(f"websockify 服务异常退出:\n{journal_tail(web_u)}")
            time.sleep(0.15)
        else:
            raise RuntimeError(f"等待 noVNC 端口 127.0.0.1:{port} 就绪超时:\n{journal_tail(web_u)}")

        return inspect_desktop_state(instance_id, name, port, proxy_url, res_str, network_mode, timezone, locale)
    except Exception:
        stop_units(instance_id)
        raise

def tool_desktop_start(args: dict) -> dict:
    raw_target = args.get("instance_id") if args.get("instance_id") is not None else args.get("target", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_target)
    resolved_args = dict(args)
    resolved_args["instance_id"] = instance_id
    return _with_lock(instance_lock_path(instance_id), lambda: _start_desktop_locked(resolved_args))

def tool_desktop_stop(args: dict) -> dict:
    raw_target = args.get("instance_id") if args.get("instance_id") is not None else args.get("target", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_target, allow_unregistered_id=True)
    def _do_stop() -> dict:
        stop_units(instance_id)
        return {"id": instance_id, "stopped": True}
    return _with_lock(instance_lock_path(instance_id), _do_stop)

def tool_desktop_logs(args: dict) -> dict:
    raw_target = args.get("instance_id") if args.get("instance_id") is not None else args.get("target", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_target, allow_unregistered_id=True)
    lines = max(10, min(int(args.get("lines", 40)), 200))
    units = [vnc_unit_name(instance_id), web_unit_name(instance_id)]
    if instance_id != DEFAULT_INSTANCE_ID:
        units.extend([relay_unit_name(instance_id), egress_unit_name(instance_id)])
    sections: dict[str, str] = {}
    for unit in units:
        out = journal_tail(unit, lines=lines)
        if out:
            sections[unit] = out
    return {"instance_id": instance_id, "logs": sections}

def _build_safe_base_env() -> dict[str, str]:
    """白名单构造非隔离环境基础变量，避免泄露控制面敏感环境变量（如 XFCE_DEFAULT_PROXY）。"""
    return {k: os.environ[k] for k in SAFE_BASE_ENV_KEYS if k in os.environ}

def _build_instance_exec_prefix(
    instance_id: str,
    network_mode: str,
    env_vars: dict[str, str],
) -> tuple[list[str], dict[str, str] | None]:
    """若实例处于 netns_proxy 强隔离中，严格通过 nsenter 进入其 mount+net 命名空间，绝不 Fail-Open。"""
    vnc_u = vnc_unit_name(instance_id)
    if network_mode == "netns_proxy":
        ns_path = Path(f"/run/netns/{netns_name(instance_id)}")
        pid = unit_main_pid(vnc_u)
        if not ns_path.exists() or pid <= 1:
            raise RuntimeError("隔离网络命名空间或桌面主进程不可用，已拒绝在主网络中降级执行")
        nsenter_bin = which_sbin("nsenter") or "/usr/bin/nsenter"
        setpriv_bin = which_sbin("setpriv") or "/usr/bin/setpriv"
        env_args = [f"{k}={v}" for k, v in env_vars.items()]
        prefix = [
            "sudo", "-n", nsenter_bin,
            f"--mount=/proc/{pid}/ns/mnt",
            f"--net=/proc/{pid}/ns/net",
            setpriv_bin,
            f"--reuid={os.getuid()}",
            f"--regid={os.getgid()}",
            "--init-groups",
            "--no-new-privs",
            "--",
            "/usr/bin/env",
            "--",
            *env_args,
        ]
        return prefix, None
    merged = _build_safe_base_env()
    merged.update(env_vars)
    return [], merged

def _instance_network_mode(instance_id: str) -> str:
    if instance_id == DEFAULT_INSTANCE_ID:
        return "shared"
    registry = load_registry()
    rec = find_instance(registry, instance_id)
    return resolve_record_network_mode(rec) if rec else "shared"

def tool_desktop_resize(args: dict) -> dict:
    raw_target = args.get("instance_id") if args.get("instance_id") is not None else args.get("target", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_target)
    width = int(args.get("width", 0))
    height = int(args.get("height", 0))
    res_str = validate_resolution(f"{width}x{height}")
    rdir = instance_runtime_dir(instance_id)
    display_num = read_display_num(rdir)
    if not display_num or not unit_active(vnc_unit_name(instance_id)):
        raise RuntimeError("桌面未运行，请先启动后再调整分辨率")

    env_vars = {
        "DISPLAY": f":{display_num}",
        "HOME": str(instance_home_dir(instance_id)),
    }
    xauth_file = rdir / "Xauthority"
    if xauth_file.is_file():
        env_vars["XAUTHORITY"] = str(xauth_file)
    prefix, env = _build_instance_exec_prefix(instance_id, _instance_network_mode(instance_id), env_vars)

    def _run_x(cmd: list[str]) -> subprocess.CompletedProcess:
        return subprocess.run([*prefix, *cmd], env=env, text=True, capture_output=True, timeout=10.0, check=False)

    query = _run_x(["xrandr", "--query"])
    if query.returncode != 0:
        raise RuntimeError(f"查询显示器状态失败: {query.stderr.strip()}")
    output_name = ""
    for line in query.stdout.splitlines():
        if " connected" in line:
            output_name = line.split()[0]
            break
    if not output_name:
        raise RuntimeError("未找到可用的 VNC 显示输出")

    if f" {res_str} " in query.stdout:
        applied = _run_x(["xrandr", "--output", output_name, "--mode", res_str])
        if applied.returncode != 0:
            raise RuntimeError(f"切换分辨率失败: {applied.stderr.strip()}")
    else:
        cvt = _run_x(["cvt", str(width), str(height), "60"])
        modeline = ""
        for line in cvt.stdout.splitlines():
            if line.strip().startswith("Modeline "):
                modeline = line.strip()[len("Modeline "):].strip()
                break
        if not modeline:
            raise RuntimeError("当前环境未提供该分辨率模式且 cvt 生成失败，请在重启桌面时选择此分辨率")
        parts = shlex.split(modeline)
        mode_name = f"xfce_{width}x{height}"
        _run_x(["xrandr", "--newmode", mode_name, *parts[1:]])
        _run_x(["xrandr", "--addmode", output_name, mode_name])
        applied = _run_x(["xrandr", "--output", output_name, "--mode", mode_name])
        if applied.returncode != 0:
            raise RuntimeError(f"应用自定义分辨率失败: {applied.stderr.strip()}")

    def _save_res() -> None:
        registry = load_registry()
        if instance_id == DEFAULT_INSTANCE_ID:
            registry["default"]["resolution"] = res_str
            save_registry(registry)
        else:
            rec = find_instance(registry, instance_id)
            if rec is not None:
                rec["resolution"] = res_str
                save_registry(registry)
    _with_lock(registry_lock_file(), _save_res)
    return {"id": instance_id, "resolution": res_str, "output": output_name}

def tool_instance_create(args: dict) -> dict:
    def _do_create() -> dict:
        name = validate_name(args.get("name", ""))
        proxy_raw = args.get("proxy_url")
        if proxy_raw is None:
            proxy_url = default_proxy()
        elif isinstance(proxy_raw, str) and not proxy_raw.strip() and args.get("network_mode") == "shared":
            proxy_url = ""
        else:
            proxy_url = validate_optional_proxy(proxy_raw)
        network_mode = validate_network_mode(args.get("network_mode"), proxy_url)
        resolution = validate_resolution(args["resolution"]) if args.get("resolution") else default_resolution()
        timezone = validate_timezone(args.get("timezone", "")) if args.get("timezone") else ""
        locale = validate_locale(args.get("locale", "")) if args.get("locale") else ""

        registry = load_registry()
        if len(registry["instances"]) >= MAX_INSTANCES:
            raise ValueError(f"隔离实例数量已达上限（最多 {MAX_INSTANCES} 个）")
        inst_id = generate_instance_id(name, registry)
        port = allocate_port(registry)
        rec = {
            "id": inst_id,
            "name": name,
            "port": port,
            "network_mode": network_mode,
            "proxy_url": proxy_url,
            "resolution": resolution,
            "timezone": timezone,
            "locale": locale,
        }
        registry["instances"].append(rec)
        save_registry(registry)
        return inspect_desktop_state(inst_id, name, port, proxy_url, resolution, network_mode, timezone, locale)
    return _with_lock(registry_lock_file(), _do_create)

def tool_instance_update(args: dict) -> dict:
    def _do_update() -> dict:
        instance_id = validate_instance_id(args.get("instance_id", ""), allow_default=False)
        registry = load_registry()
        rec = find_instance(registry, instance_id)
        if rec is None:
            raise ValueError(f"未找到隔离实例: {instance_id}")
        if "name" in args and args["name"] is not None:
            rec["name"] = validate_name(args["name"])

        new_proxy = rec.get("proxy_url", "")
        if "proxy_url" in args and args["proxy_url"] is not None:
            candidate = str(args["proxy_url"]).strip()
            if candidate and candidate == netns_proxy.mask_proxy_url(new_proxy):
                pass
            else:
                new_proxy = validate_optional_proxy(candidate)

        requested_mode = args.get("network_mode")
        if requested_mode is None:
            requested_mode = resolve_record_network_mode(rec)
            if requested_mode == "netns_proxy" and not new_proxy:
                requested_mode = "shared"
        new_mode = validate_network_mode(requested_mode, new_proxy)

        rec["proxy_url"] = new_proxy
        rec["network_mode"] = new_mode
        if "resolution" in args and args["resolution"]:
            rec["resolution"] = validate_resolution(args["resolution"])
        if "timezone" in args and args["timezone"] is not None:
            rec["timezone"] = validate_timezone(args["timezone"])
        if "locale" in args and args["locale"] is not None:
            rec["locale"] = validate_locale(args["locale"])
        save_registry(registry)
        return inspect_desktop_state(
            rec["id"],
            rec["name"],
            int(rec["port"]),
            rec.get("proxy_url", ""),
            rec.get("resolution") or default_resolution(),
            new_mode,
            timezone=rec.get("timezone", ""),
            locale=rec.get("locale", ""),
        )
    return _with_lock(registry_lock_file(), _do_update)

def safe_remove_profile_dir(profile_dir: Path) -> None:
    """仅删除严格位于 profiles_root 下的普通文件与目录，先修复只读权限，拒绝符号链接越界。"""
    base = profiles_root().resolve()
    if not profile_dir.exists() or profile_dir.is_symlink():
        return
    resolved = profile_dir.resolve()
    if resolved == base or not resolved.is_relative_to(base):
        raise ValueError("拒绝清理非受管目录")
    for root, dirs, files in os.walk(resolved, topdown=True, followlinks=False):
        root_p = Path(root)
        try:
            os.chmod(root_p, root_p.stat().st_mode | stat.S_IRWXU)
        except OSError:
            pass
        for f in files:
            p = root_p / f
            if not p.is_symlink():
                try:
                    os.chmod(p, p.stat().st_mode | stat.S_IWUSR)
                except OSError:
                    pass
    for root, dirs, files in os.walk(resolved, topdown=False, followlinks=False):
        root_p = Path(root)
        for f in files:
            (root_p / f).unlink(missing_ok=True)
        for d in dirs:
            p = root_p / d
            if p.is_symlink():
                p.unlink(missing_ok=True)
            else:
                p.rmdir()
    resolved.rmdir()

def tool_instance_delete(args: dict) -> dict:
    instance_id = validate_instance_id(args.get("instance_id", ""), allow_default=False)
    remove_profile = bool(args.get("remove_profile", False))
    def _do_delete() -> dict:
        def _rm_record() -> None:
            registry = load_registry()
            if find_instance(registry, instance_id) is None:
                raise ValueError(f"未找到隔离实例: {instance_id}")
            stop_units(instance_id)
            registry["instances"] = [item for item in registry["instances"] if item.get("id") != instance_id]
            save_registry(registry)
        _with_lock(registry_lock_file(), _rm_record)
        if remove_profile:
            safe_remove_profile_dir(profiles_root() / instance_id)
            kr_key = keyring_secrets_root() / f"{instance_id}.key"
            if kr_key.exists() or kr_key.is_symlink():
                try:
                    kr_key.unlink()
                except OSError:
                    pass
        return {"id": instance_id, "deleted": True, "profile_removed": remove_profile}
    return _with_lock(instance_lock_path(instance_id), _do_delete)

def _parse_custom_endpoints(raw_endpoints) -> list[tuple[str, str]] | None:
    if not raw_endpoints:
        return None
    if not isinstance(raw_endpoints, list) or len(raw_endpoints) > 5:
        raise ValueError("endpoints 必须为不超过 5 项的 URL 列表")
    out: list[tuple[str, str]] = []
    for raw in raw_endpoints:
        url = str(raw or "").strip()
        parsed = urllib.parse.urlparse(url)
        scheme = (parsed.scheme or "").lower()
        host = (parsed.hostname or "").lower()
        if scheme == "https" and host:
            out.append((host, url))
        elif scheme == "http" and host in ("127.0.0.1", "localhost"):
            out.append((host, url))
        elif scheme == "http" and host.endswith(".test"):
            out.append((host, url))
        else:
            raise ValueError(f"不允许的探测地址: {url}")
    return out

def tool_proxy_test(args: dict) -> dict:
    raw = str(args.get("proxy_url", "")).strip()
    check_exit = args.get("check_exit_ip", True) is not False
    result = netns_proxy.test_proxy_connectivity(raw, timeout=8.0)
    if result["ok"] and check_exit:
        exit_info = netns_proxy.probe_exit_ip(proxy_url=raw, timeout=10.0)
        result["exit_ok"] = exit_info["ok"]
        if exit_info["ok"]:
            result["ip"] = exit_info["ip"]
            result["location"] = exit_info["location"]
            result["org"] = exit_info["org"]
            result["source"] = exit_info["source"]
            result["message"] = f"{result['message']} · 出口 {exit_info['ip']}（{exit_info['location']}）"
        else:
            result["exit_error"] = exit_info["message"]
    return result

def tool_instance_exit_ip(args: dict) -> dict:
    raw_target = args.get("instance_id") if args.get("instance_id") is not None else args.get("target", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_target)
    endpoints = _parse_custom_endpoints(args.get("endpoints"))
    if instance_id == DEFAULT_INSTANCE_ID:
        res = netns_proxy.probe_exit_ip(timeout=10.0, endpoints=endpoints)
        res["instance_id"] = DEFAULT_INSTANCE_ID
        res["network_mode"] = "shared"
        return res

    registry = load_registry()
    rec = find_instance(registry, instance_id)
    if rec is None:
        raise ValueError(f"未找到隔离实例: {instance_id}")
    mode = resolve_record_network_mode(rec)
    proxy_url = rec.get("proxy_url", "")

    if mode == "netns_proxy":
        egress_sock = instance_ctrl_dir(instance_id) / "egress.sock"
        egress_running = unit_active(egress_unit_name(instance_id)) and egress_sock.is_socket()
        if egress_running:
            res = netns_proxy.probe_exit_ip(
                proxy_url=proxy_url,
                egress_sock=str(egress_sock),
                timeout=10.0,
                endpoints=endpoints,
            )
            res["instance_running"] = True
        else:
            res = netns_proxy.probe_exit_ip(proxy_url=proxy_url, timeout=10.0, endpoints=endpoints)
            res["instance_running"] = False
    elif mode == "env_proxy" and proxy_url:
        res = netns_proxy.probe_exit_ip(proxy_url=proxy_url, timeout=10.0, endpoints=endpoints)
        res["instance_running"] = unit_active(vnc_unit_name(instance_id))
    else:
        res = netns_proxy.probe_exit_ip(timeout=10.0, endpoints=endpoints)
        res["instance_running"] = unit_active(vnc_unit_name(instance_id))

    res["instance_id"] = instance_id
    res["network_mode"] = mode
    return res

def tool_deps_install(_args: dict) -> dict:
    ensure_runtime_root()
    return app_manager.start_async_job(
        runtime_root(),
        action="install",
        kind="deps",
        summary="一键安装 XFCE4、TigerVNC、websockify、noVNC 与网络隔离依赖",
        params={"target_home": str(Path.home())},
    )

def parse_desktop_entry(path: Path) -> dict | None:
    try:
        lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return None
    in_main = False
    fields: dict[str, str] = {}
    for line in lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("[") and stripped.endswith("]"):
            in_main = stripped == "[Desktop Entry]"
            continue
        if not in_main or "=" not in stripped:
            continue
        key, _, val = stripped.partition("=")
        key = key.strip()
        if key not in fields:
            fields[key] = val.strip()
    if fields.get("Type") != "Application":
        return None
    if fields.get("NoDisplay", "").lower() == "true" or fields.get("Hidden", "").lower() == "true":
        return None
    exec_cmd = fields.get("Exec", "")
    name = fields.get("Name[zh_CN]") or fields.get("Name") or path.stem
    if not exec_cmd:
        return None
    comment = fields.get("Comment[zh_CN]") or fields.get("Comment") or ""
    return {
        "id": path.name,
        "name": name,
        "comment": comment,
        "exec": exec_cmd,
        "terminal": fields.get("Terminal", "").lower() == "true",
    }

def collect_desktop_entries(instance_id: str) -> dict[str, dict]:
    search_dirs = [
        Path("/usr/share/applications"),
        Path("/usr/local/share/applications"),
        instance_home_dir(instance_id) / ".local" / "share" / "applications",
    ]
    entries: dict[str, dict] = {}
    for directory in search_dirs:
        if not directory.is_dir():
            continue
        for file in sorted(directory.glob("*.desktop")):
            if not file.is_file():
                continue
            item = parse_desktop_entry(file)
            if item:
                entries[item["id"]] = item
    return entries

def tool_apps_list(args: dict) -> dict:
    raw_target = args.get("instance_id") if args.get("instance_id") is not None else args.get("target", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_target)
    query = (args.get("query") or "").strip().lower()
    entries = list(collect_desktop_entries(instance_id).values())
    if query:
        entries = [
            e for e in entries
            if query in e["name"].lower() or query in e["id"].lower() or query in e["comment"].lower()
        ]
    entries.sort(key=lambda item: item["name"].lower())
    return {"instance_id": instance_id, "total": len(entries), "apps": entries[:200]}

def build_launch_argv(exec_line: str, terminal: bool) -> list[str]:
    cleaned = exec_line.replace("%%", "\x00PERCENT\x00")
    cleaned = FIELD_CODE_RE.sub("", cleaned)
    argv = [token.replace("\x00PERCENT\x00", "%") for token in shlex.split(cleaned) if token]
    if not argv:
        raise ValueError("桌面条目缺少可执行的 Exec 命令")
    if terminal and shutil.which("xfce4-terminal"):
        return ["xfce4-terminal", "-x", *argv]
    return argv

def tool_apps_launch(args: dict) -> dict:
    raw_target = args.get("instance_id") if args.get("instance_id") is not None else args.get("target", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_target)
    desktop_id = (args.get("desktop_id") or "").strip()
    if not desktop_id or "/" in desktop_id or ".." in desktop_id or not desktop_id.endswith(".desktop"):
        raise ValueError("desktop_id 无效，必须为 .desktop 文件名")

    rdir = instance_runtime_dir(instance_id)
    display_num = read_display_num(rdir)
    if not display_num or not unit_active(vnc_unit_name(instance_id)):
        raise RuntimeError("目标桌面实例未运行，请先启动桌面")

    entries = collect_desktop_entries(instance_id)
    entry = entries.get(desktop_id)
    if not entry:
        raise ValueError(f"未找到应用条目: {desktop_id}")

    argv = build_launch_argv(entry["exec"], entry["terminal"])
    home_dir = instance_home_dir(instance_id)
    env_vars: dict[str, str] = {
        "DISPLAY": f":{display_num}",
        "HOME": str(home_dir),
        "XDG_RUNTIME_DIR": str(rdir),
        "XDG_CURRENT_DESKTOP": "XFCE",
        "XDG_SESSION_TYPE": "x11",
    }
    xauth_file = rdir / "Xauthority"
    if xauth_file.is_file():
        env_vars["XAUTHORITY"] = str(xauth_file)
    dbus_addr = read_runtime_text(rdir / "dbus-address")
    if dbus_addr:
        env_vars["DBUS_SESSION_BUS_ADDRESS"] = dbus_addr

    mode = "shared"
    if instance_id != DEFAULT_INSTANCE_ID:
        env_vars["XDG_CONFIG_HOME"] = str(home_dir / ".config")
        env_vars["XDG_DATA_HOME"] = str(home_dir / ".local" / "share")
        env_vars["XDG_CACHE_HOME"] = str(home_dir / ".cache")
        registry = load_registry()
        rec = find_instance(registry, instance_id)
        mode = resolve_record_network_mode(rec) if rec else "shared"
        if rec and rec.get("timezone"):
            env_vars["TZ"] = rec["timezone"]
        if rec and rec.get("locale"):
            env_vars["LANG"] = rec["locale"]
            env_vars["LC_ALL"] = rec["locale"]
        if mode == "netns_proxy":
            env_vars["HTTP_PROXY"] = "http://127.0.0.1:15302"
            env_vars["HTTPS_PROXY"] = "http://127.0.0.1:15302"
            env_vars["ALL_PROXY"] = "socks5h://127.0.0.1:15302"
            env_vars["http_proxy"] = "http://127.0.0.1:15302"
            env_vars["https_proxy"] = "http://127.0.0.1:15302"
            env_vars["all_proxy"] = "socks5h://127.0.0.1:15302"
            env_vars["NO_PROXY"] = "127.0.0.1,localhost,::1"
            env_vars["no_proxy"] = "127.0.0.1,localhost,::1"
        elif mode == "env_proxy" and rec and rec.get("proxy_url"):
            proxy_url = rec["proxy_url"]
            for k in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
                env_vars[k] = proxy_url
            env_vars["NO_PROXY"] = "127.0.0.1,localhost,::1"
            env_vars["no_proxy"] = "127.0.0.1,localhost,::1"

    prefix, env = _build_instance_exec_prefix(instance_id, mode, env_vars)
    subprocess.Popen(
        [*prefix, *argv],
        cwd=str(home_dir),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
    )
    return {"instance_id": instance_id, "desktop_id": desktop_id, "name": entry["name"], "launched": True}

def tool_apps_managed(args: dict) -> dict:
    raw_target = args.get("instance_id") if args.get("instance_id") is not None else args.get("target", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_target)
    result = app_manager.list_managed_apps(instance_home_dir(instance_id))
    result["instance_id"] = instance_id
    return result

def tool_apps_install(args: dict) -> dict:
    kind = str(args.get("kind", "")).strip()
    raw_target = args.get("instance_id") if args.get("instance_id") is not None else args.get("target", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_target)
    target_home = str(instance_home_dir(instance_id))
    ensure_runtime_root()

    if kind == "apt":
        pkgs = app_manager.validate_apt_packages(args.get("packages") or [])
        summary = f"通过 APT 安装: {', '.join(pkgs)}"
        params = {"packages": pkgs, "target_home": target_home}
    elif kind == "deb":
        source = app_manager.validate_install_source(
            args.get("source", ""),
            check_exists=not str(args.get("source", "")).startswith("https://"),
        )
        summary = f"安装 .deb 安装包: {app_manager.sanitize_source_for_log(source)}"
        params = {"source": source, "target_home": target_home}
    elif kind == "appimage":
        slug = app_manager.validate_appimage_slug(args.get("name", ""))
        source = app_manager.validate_install_source(
            args.get("source", ""),
            check_exists=not str(args.get("source", "")).startswith("https://"),
        )
        summary = f"安装 AppImage ({slug}) 至 {instance_id}"
        params = {
            "name": slug,
            "source": source,
            "target_home": target_home,
            "instance_id": instance_id,
            "no_sandbox": bool(args.get("no_sandbox", False)),
        }
    else:
        raise ValueError(f"不支持的安装类型: {kind}（可选 apt / deb / appimage）")

    return app_manager.start_async_job(
        runtime_root(),
        action="install",
        kind=kind,
        summary=summary,
        params=params,
    )

def tool_apps_uninstall(args: dict) -> dict:
    kind = str(args.get("kind", "")).strip()
    target = str(args.get("target", "")).strip()
    raw_inst = args.get("instance_id", DEFAULT_INSTANCE_ID)
    instance_id = resolve_target_instance(raw_inst)
    target_home = str(instance_home_dir(instance_id))
    ensure_runtime_root()

    if kind == "apt":
        pkg = app_manager.validate_apt_package(target)
        app_manager.verify_apt_removal_safe(pkg)
        summary = f"卸载 APT 软件包: {pkg}"
        params = {"target": pkg, "target_home": target_home}
    elif kind == "appimage":
        slug = app_manager.validate_appimage_slug(target)
        summary = f"卸载 AppImage ({slug}) 从 {instance_id}"
        params = {"target": slug, "target_home": target_home, "instance_id": instance_id}
    else:
        raise ValueError(f"不支持的卸载类型: {kind}（可选 apt / appimage）")

    return app_manager.start_async_job(
        runtime_root(),
        action="uninstall",
        kind=kind,
        summary=summary,
        params=params,
    )

def tool_jobs_list(args: dict) -> dict:
    limit = int(args.get("limit", 20))
    return {"jobs": app_manager.list_jobs(runtime_root(), limit=limit)}

def tool_job_status(args: dict) -> dict:
    job_id = str(args.get("job_id", "")).strip()
    tail_lines = int(args.get("tail_lines", 60))
    return app_manager.read_job_status(runtime_root(), job_id, tail_lines=tail_lines)

def _is_apt_installed(pkg: str) -> bool:
    if shutil.which("dpkg-query") is None:
        return False
    res = run_cmd(["dpkg-query", "-W", "-f=${Status}\n", pkg], timeout=5.0)
    return res.returncode == 0 and "install ok installed" in res.stdout

def _inspect_target_state(instance_id: str, registry: dict | None = None) -> dict:
    reg = registry if registry is not None else load_registry()
    if instance_id == DEFAULT_INSTANCE_ID:
        return inspect_desktop_state(
            DEFAULT_INSTANCE_ID,
            "默认 XFCE4 桌面",
            DEFAULT_PORT,
            "",
            reg["default"].get("resolution") or default_resolution(),
            "shared",
        )
    rec = find_instance(reg, instance_id)
    if rec is None:
        raise ValueError(f"未找到隔离实例: {instance_id}")
    return inspect_desktop_state(
        rec["id"],
        rec["name"],
        int(rec["port"]),
        rec.get("proxy_url", ""),
        rec.get("resolution") or default_resolution(),
        resolve_record_network_mode(rec),
        timezone=rec.get("timezone", ""),
        locale=rec.get("locale", ""),
    )

def _resolve_desktop_entry(instance_id: str, app_query: str) -> dict:
    """支持按 .desktop ID、去后缀 stem 或应用名称模糊匹配唯一 GUI 应用条目。"""
    raw = str(app_query or "").strip()
    if not raw:
        raise ValueError("请指定要启动的应用（.desktop ID 或应用名称）")
    entries = collect_desktop_entries(instance_id)
    if raw in entries:
        return entries[raw]
    if f"{raw}.desktop" in entries:
        return entries[f"{raw}.desktop"]

    low = raw.lower()
    exact_hits = [
        e for e in entries.values()
        if e["id"].lower() == low
        or e["id"].lower() == f"{low}.desktop"
        or e["name"].lower() == low
    ]
    if len(exact_hits) == 1:
        return exact_hits[0]

    hits = [e for e in entries.values() if low in e["name"].lower() or low in e["id"].lower()]
    if not hits:
        hits = [e for e in entries.values() if low in e["comment"].lower()]
    if len(hits) == 1:
        return hits[0]
    if len(hits) > 1:
        pref = [e for e in hits if e["name"].lower().startswith(low) or e["id"].lower().startswith(low)]
        if len(pref) == 1:
            return pref[0]
        candidates = ", ".join(f"{e['name']}({e['id']})" for e in hits[:8])
        raise ValueError(f"应用 {raw!r} 匹配到多个候选，请改用精确 .desktop ID：{candidates}")
    raise ValueError(f"未找到已安装的应用 {raw!r}（可先调用 desktop_app(action='list') 查看可用应用）")

def tool_desktop_status(args: dict) -> dict:
    ov = tool_desktop_overview({})
    deps = ov["dependencies"]
    jobs = app_manager.list_jobs(runtime_root(), limit=10)
    running_jobs = [j for j in jobs if j.get("status") in ("queued", "running")]

    hints: list[str] = []
    if not deps["ready"]:
        hints.append(f"缺少基础依赖（{', '.join(deps['missing'])}），可调用 desktop_app(action='install_deps') 一键安装。")
    all_desktops = [ov["default"], *ov["instances"]]
    running_desktops = [d for d in all_desktops if d.get("running")]
    degraded_desktops = [d for d in all_desktops if d.get("degraded")]
    if degraded_desktops:
        names = "、".join(d["name"] for d in degraded_desktops)
        hints.append(f"检测到异常桌面（{names}），建议调用 desktop_diagnose 排查或 desktop_up 重新拉起。")
    if not running_desktops and deps["ready"]:
        hints.append("当前暂无运行中的桌面，可调用 desktop_up(target='default') 启动默认桌面，或指定新名称创建隔离桌面。")
    elif running_desktops:
        hints.append(f"当前有 {len(running_desktops)} 个桌面运行中，可直接打开返回的 url 访问图形界面。")
    if running_jobs:
        hints.append(f"有 {len(running_jobs)} 个后台任务进行中，可调用 desktop_app(action='job_status') 查看进度。")

    result: dict = {
        "version": ov["version"],
        "dependencies_ready": deps["ready"],
        "missing_deps": deps["missing"],
        "netns_ready": deps["netns_ready"],
        "default": ov["default"],
        "instances": ov["instances"],
        "running_jobs": running_jobs,
        "hints": hints,
    }

    if args.get("include_exit_ip"):
        exit_ips: dict[str, dict] = {}
        for d in running_desktops:
            try:
                exit_ips[d["id"]] = tool_instance_exit_ip({"instance_id": d["id"]})
            except Exception as exc:
                exit_ips[d["id"]] = {"ok": False, "message": str(exc)}
        result["exit_ips"] = exit_ips

    if args.get("include_apps"):
        apps_res = tool_apps_list({"instance_id": DEFAULT_INSTANCE_ID})
        result["apps_summary"] = {
            "total": apps_res["total"],
            "sample": [{"id": a["id"], "name": a["name"]} for a in apps_res["apps"][:30]],
        }
    return result

def tool_desktop_up(args: dict) -> dict:
    target_raw = str(args.get("target") or "").strip() or DEFAULT_INSTANCE_ID
    verify_exit_ip = bool(args.get("verify_exit_ip", False))
    test_proxy = args.get("test_proxy", True) is not False

    is_default = target_raw.lower() == DEFAULT_INSTANCE_ID or target_raw in ("默认", "默认桌面", "默认 XFCE4 桌面")
    if is_default:
        bad_fields = []
        if str(args.get("proxy_url") or "").strip():
            bad_fields.append("proxy_url")
        if args.get("network_mode") and args.get("network_mode") != "shared":
            bad_fields.append("network_mode")
        if str(args.get("timezone") or "").strip():
            bad_fields.append("timezone")
        if str(args.get("locale") or "").strip():
            bad_fields.append("locale")
        if bad_fields:
            raise ValueError(
                f"默认桌面不支持 {', '.join(bad_fields)} 配置；请改用隔离实例名称（例如 target='独立工作区'）以启用独立代理、时区或语言。"
            )
        desired_res = validate_resolution(args["resolution"]) if args.get("resolution") else ""
        before = _inspect_target_state(DEFAULT_INSTANCE_ID)
        if before["running"]:
            if desired_res and desired_res != before["resolution"]:
                w_str, h_str = desired_res.split("x", 1)
                tool_desktop_resize({"instance_id": DEFAULT_INSTANCE_ID, "width": int(w_str), "height": int(h_str)})
                state = _inspect_target_state(DEFAULT_INSTANCE_ID)
                action = "resized"
            else:
                state = before
                action = "already_running"
        else:
            start_args = {"instance_id": DEFAULT_INSTANCE_ID}
            if desired_res:
                start_args["resolution"] = desired_res
            state = tool_desktop_start(start_args)
            action = "started"
    else:
        registry = load_registry()
        existing_id = resolve_target_instance(target_raw, registry, allow_default=False, allow_missing=True)
        proxy_provided = "proxy_url" in args and args["proxy_url"] is not None
        raw_proxy = str(args.get("proxy_url") or "").strip() if proxy_provided else ""

        if existing_id is None:
            effective_proxy = validate_optional_proxy(raw_proxy) if raw_proxy else ("" if proxy_provided else default_proxy())
            requested_mode = args.get("network_mode")
            if not requested_mode:
                requested_mode = "netns_proxy" if effective_proxy else "shared"
            desired_mode = validate_network_mode(requested_mode, effective_proxy)
            if effective_proxy and test_proxy:
                probe = netns_proxy.test_proxy_connectivity(effective_proxy, timeout=8.0)
                if not probe["ok"]:
                    raise RuntimeError(f"上游代理连通性测试失败：{probe['message']}")
            create_args: dict = {
                "name": validate_name(target_raw),
                "network_mode": desired_mode,
                "proxy_url": effective_proxy,
            }
            if args.get("resolution"):
                create_args["resolution"] = validate_resolution(args["resolution"])
            if args.get("timezone"):
                create_args["timezone"] = validate_timezone(args["timezone"])
            if args.get("locale"):
                create_args["locale"] = validate_locale(args["locale"])
            created = tool_instance_create(create_args)
            state = tool_desktop_start({"instance_id": created["id"]})
            action = "created_and_started"
        else:
            rec = find_instance(registry, existing_id)
            assert rec is not None
            old_proxy = rec.get("proxy_url", "")
            old_mode = resolve_record_network_mode(rec)
            old_res = rec.get("resolution") or default_resolution()
            old_tz = rec.get("timezone", "")
            old_loc = rec.get("locale", "")

            if proxy_provided:
                if raw_proxy and raw_proxy == netns_proxy.mask_proxy_url(old_proxy):
                    effective_proxy = old_proxy
                else:
                    effective_proxy = validate_optional_proxy(raw_proxy)
            else:
                effective_proxy = old_proxy

            if args.get("network_mode"):
                desired_mode = validate_network_mode(args["network_mode"], effective_proxy)
            elif proxy_provided:
                if effective_proxy:
                    desired_mode = "netns_proxy" if old_mode == "shared" else old_mode
                else:
                    desired_mode = "shared"
            else:
                desired_mode = old_mode

            desired_res = validate_resolution(args["resolution"]) if args.get("resolution") else old_res
            desired_tz = validate_timezone(args["timezone"]) if ("timezone" in args and args["timezone"] is not None) else old_tz
            desired_loc = validate_locale(args["locale"]) if ("locale" in args and args["locale"] is not None) else old_loc

            restart_needed = (
                effective_proxy != old_proxy
                or desired_mode != old_mode
                or desired_tz != old_tz
                or desired_loc != old_loc
            )
            res_changed = desired_res != old_res
            before = _inspect_target_state(existing_id, registry)

            if effective_proxy and test_proxy and (restart_needed or not before["running"]):
                probe = netns_proxy.test_proxy_connectivity(effective_proxy, timeout=8.0)
                if not probe["ok"]:
                    raise RuntimeError(f"上游代理连通性测试失败：{probe['message']}")

            if restart_needed or res_changed:
                tool_instance_update({
                    "instance_id": existing_id,
                    "network_mode": desired_mode,
                    "proxy_url": effective_proxy,
                    "resolution": desired_res,
                    "timezone": desired_tz,
                    "locale": desired_loc,
                })

            if before["running"]:
                if restart_needed:
                    tool_desktop_stop({"instance_id": existing_id})
                    state = tool_desktop_start({"instance_id": existing_id})
                    action = "updated_and_restarted"
                elif res_changed:
                    w_str, h_str = desired_res.split("x", 1)
                    tool_desktop_resize({"instance_id": existing_id, "width": int(w_str), "height": int(h_str)})
                    state = _inspect_target_state(existing_id)
                    action = "resized"
                else:
                    state = before
                    action = "already_running"
            else:
                state = tool_desktop_start({"instance_id": existing_id})
                action = "updated_and_started" if (restart_needed or res_changed) else "started"

    out: dict = {
        "action": action,
        "instance": state,
        "next_steps": [
            f"在浏览器中打开 {state['url']} 进入图形桌面" if state.get("url") else "检查桌面状态",
            f"使用 desktop_app(action='launch', target={state['name']!r}, app='...') 直接启动 GUI 应用",
            f"使用 desktop_down(target={state['name']!r}) 停止该桌面",
        ],
    }
    if verify_exit_ip:
        out["exit_ip"] = tool_instance_exit_ip({"instance_id": state["id"]})
    return out

def tool_desktop_down(args: dict) -> dict:
    target_raw = str(args.get("target") or "").strip() or DEFAULT_INSTANCE_ID
    delete = bool(args.get("delete", False))
    remove_data = bool(args.get("remove_data", False))

    if delete:
        inst_id = resolve_target_instance(target_raw, allow_default=False, allow_missing=True)
        if inst_id is None:
            return {
                "target": target_raw,
                "id": "",
                "stopped": True,
                "deleted": True,
                "already_absent": True,
                "data_removed": False,
            }
        res = tool_instance_delete({"instance_id": inst_id, "remove_profile": remove_data})
        return {
            "target": target_raw,
            "id": res["id"],
            "stopped": True,
            "deleted": True,
            "already_absent": False,
            "data_removed": res["profile_removed"],
        }

    inst_id = resolve_target_instance(target_raw, allow_unregistered_id=True)
    assert inst_id is not None
    res = tool_desktop_stop({"instance_id": inst_id})
    return {
        "target": target_raw,
        "id": res["id"],
        "stopped": True,
        "deleted": False,
    }

def tool_desktop_app(args: dict) -> dict:
    action = str(args.get("action") or "").strip()
    target_raw = str(args.get("target") or "").strip() or DEFAULT_INSTANCE_ID

    if action == "install_deps":
        return tool_deps_install({})

    if action == "job_status":
        job_id = str(args.get("job_id") or "").strip()
        if job_id:
            return tool_job_status({"job_id": job_id, "tail_lines": int(args.get("tail_lines", 60))})
        return tool_jobs_list({"limit": int(args.get("limit", 15))})

    inst_id = resolve_target_instance(target_raw)
    assert inst_id is not None

    if action == "list":
        listed = tool_apps_list({"instance_id": inst_id, "query": args.get("query", "")})
        managed = tool_apps_managed({"instance_id": inst_id})
        listed["managed_appimages"] = managed.get("appimages", [])
        listed["recommended_apt"] = managed.get("recommended_apt", [])
        return listed

    if action == "launch":
        app_query = str(args.get("app") or args.get("desktop_id") or "").strip()
        entry = _resolve_desktop_entry(inst_id, app_query)
        auto_start = args.get("auto_start", True) is not False
        state = _inspect_target_state(inst_id)
        auto_started = False
        if not state["running"]:
            if not auto_start:
                raise RuntimeError("目标桌面未运行，请先启动桌面或开启 auto_start=true")
            state = tool_desktop_start({"instance_id": inst_id})
            auto_started = True
        launched = tool_apps_launch({"instance_id": inst_id, "desktop_id": entry["id"]})
        launched["auto_started"] = auto_started
        launched["desktop_url"] = state.get("url", "")
        return launched

    if action == "install":
        kind = str(args.get("kind") or "").strip()
        packages = args.get("packages")
        if not kind:
            if packages:
                kind = "apt"
            elif args.get("app"):
                kind = "apt"
                packages = [str(args["app"]).strip()]
        install_args: dict = {
            "kind": kind,
            "instance_id": inst_id,
            "packages": packages,
            "source": args.get("source", ""),
            "name": args.get("name", ""),
            "no_sandbox": bool(args.get("no_sandbox", False)),
        }
        return tool_apps_install(install_args)

    if action == "uninstall":
        kind = str(args.get("kind") or "").strip()
        pkg_or_slug = str(args.get("app") or args.get("name") or "").strip()
        if not kind:
            kind = "apt"
        return tool_apps_uninstall({"kind": kind, "target": pkg_or_slug, "instance_id": inst_id})

    raise ValueError(f"不支持的 desktop_app action: {action!r}（可选 list / launch / install / uninstall / install_deps / job_status）")

def tool_desktop_apply(args: dict) -> dict:
    config = args.get("config")
    if not isinstance(config, dict):
        raise ValueError("config 必须为声明式配置 JSON 对象")
    prune_extra = bool(args.get("prune_extra", False))
    dry_run = bool(args.get("dry_run", False))

    registry = load_registry()
    plan: list[dict] = []

    # 1. 预校验 default 配置
    default_cfg = config.get("default")
    default_state = _inspect_target_state(DEFAULT_INSTANCE_ID, registry)
    if default_cfg is not None:
        if not isinstance(default_cfg, dict):
            raise ValueError("config.default 必须为对象")
        desired_res = validate_resolution(default_cfg["resolution"]) if default_cfg.get("resolution") else ""
        if desired_res and desired_res != default_state["resolution"]:
            plan.append({
                "op": "update_default",
                "target": DEFAULT_INSTANCE_ID,
                "changes": {"resolution": desired_res},
            })
        if "running" in default_cfg:
            want_run = bool(default_cfg["running"])
            if want_run and not default_state["running"]:
                plan.append({"op": "start", "target": DEFAULT_INSTANCE_ID, "resolution": desired_res or default_state["resolution"]})
            elif not want_run and default_state["running"]:
                plan.append({"op": "stop", "target": DEFAULT_INSTANCE_ID})

    # 2. 预校验 instances 配置并计算差异
    inst_cfgs = config.get("instances")
    matched_ids: set[str] = set()
    if inst_cfgs is not None:
        if not isinstance(inst_cfgs, list):
            raise ValueError("config.instances 必须为数组")
        seen_names: set[str] = set()
        for idx, raw_item in enumerate(inst_cfgs):
            if not isinstance(raw_item, dict):
                raise ValueError(f"config.instances[{idx}] 必须为对象")
            name = validate_name(raw_item.get("name", ""))
            low_name = name.lower()
            if low_name in seen_names:
                raise ValueError(f"config.instances 中存在重复实例名称: {name}")
            seen_names.add(low_name)

            existing_id = resolve_target_instance(name, registry, allow_default=False, allow_missing=True)
            if existing_id is None:
                raw_proxy = str(raw_item.get("proxy_url") or "").strip()
                proxy_url = validate_optional_proxy(raw_proxy)
                req_mode = raw_item.get("network_mode") or ("netns_proxy" if proxy_url else "shared")
                mode = validate_network_mode(req_mode, proxy_url)
                res_str = validate_resolution(raw_item["resolution"]) if raw_item.get("resolution") else default_resolution()
                tz = validate_timezone(raw_item.get("timezone", "")) if raw_item.get("timezone") else ""
                loc = validate_locale(raw_item.get("locale", "")) if raw_item.get("locale") else ""
                plan.append({
                    "op": "create",
                    "target": name,
                    "params": {
                        "name": name,
                        "network_mode": mode,
                        "proxy_url": proxy_url,
                        "resolution": res_str,
                        "timezone": tz,
                        "locale": loc,
                    },
                    "display_proxy": netns_proxy.mask_proxy_url(proxy_url),
                })
                if raw_item.get("running") is True:
                    plan.append({"op": "start", "target": name})
            else:
                matched_ids.add(existing_id)
                rec = find_instance(registry, existing_id)
                assert rec is not None
                old_proxy = rec.get("proxy_url", "")
                old_mode = resolve_record_network_mode(rec)
                old_res = rec.get("resolution") or default_resolution()
                old_tz = rec.get("timezone", "")
                old_loc = rec.get("locale", "")

                if "proxy_url" in raw_item and raw_item["proxy_url"] is not None:
                    cand = str(raw_item["proxy_url"]).strip()
                    if cand and cand == netns_proxy.mask_proxy_url(old_proxy):
                        new_proxy = old_proxy
                    else:
                        new_proxy = validate_optional_proxy(cand)
                else:
                    new_proxy = old_proxy

                if raw_item.get("network_mode"):
                    new_mode = validate_network_mode(raw_item["network_mode"], new_proxy)
                elif "proxy_url" in raw_item:
                    new_mode = "netns_proxy" if (new_proxy and old_mode == "shared") else (old_mode if new_proxy else "shared")
                else:
                    new_mode = old_mode

                new_res = validate_resolution(raw_item["resolution"]) if raw_item.get("resolution") else old_res
                new_tz = validate_timezone(raw_item["timezone"]) if ("timezone" in raw_item and raw_item["timezone"] is not None) else old_tz
                new_loc = validate_locale(raw_item["locale"]) if ("locale" in raw_item and raw_item["locale"] is not None) else old_loc

                changes: dict = {}
                if new_mode != old_mode:
                    changes["network_mode"] = new_mode
                if new_proxy != old_proxy:
                    changes["proxy_url"] = netns_proxy.mask_proxy_url(new_proxy)
                if new_res != old_res:
                    changes["resolution"] = new_res
                if new_tz != old_tz:
                    changes["timezone"] = new_tz
                if new_loc != old_loc:
                    changes["locale"] = new_loc

                cur_state = _inspect_target_state(existing_id, registry)
                if changes:
                    plan.append({
                        "op": "update",
                        "target": name,
                        "instance_id": existing_id,
                        "changes": changes,
                        "_update_params": {
                            "instance_id": existing_id,
                            "network_mode": new_mode,
                            "proxy_url": new_proxy,
                            "resolution": new_res,
                            "timezone": new_tz,
                            "locale": new_loc,
                        },
                        "restart_required": cur_state["running"] and any(k != "resolution" for k in changes),
                    })
                if "running" in raw_item:
                    want_run = bool(raw_item["running"])
                    if want_run and not cur_state["running"]:
                        plan.append({"op": "start", "target": name, "instance_id": existing_id})
                    elif not want_run and cur_state["running"]:
                        plan.append({"op": "stop", "target": name, "instance_id": existing_id})

        if prune_extra:
            for item in registry["instances"]:
                if item["id"] not in matched_ids:
                    plan.append({"op": "delete", "target": item["name"], "instance_id": item["id"]})

    # 3. 预校验 apps.apt
    apps_cfg = config.get("apps")
    if apps_cfg is not None:
        if not isinstance(apps_cfg, dict):
            raise ValueError("config.apps 必须为对象")
        if apps_cfg.get("apt"):
            pkgs = app_manager.validate_apt_packages(apps_cfg["apt"])
            missing_pkgs = [p for p in pkgs if not _is_apt_installed(p)]
            if missing_pkgs:
                plan.append({"op": "install_apt", "target": "default", "packages": missing_pkgs})

    def _public_step(step: dict) -> dict:
        out_step = {k: v for k, v in step.items() if not k.startswith("_") and k != "params"}
        if step["op"] == "create":
            out_step["network_mode"] = step["params"]["network_mode"]
            out_step["resolution"] = step["params"]["resolution"]
            if step.get("display_proxy"):
                out_step["proxy_url"] = step["display_proxy"]
        return out_step

    public_plan = [_public_step(s) for s in plan]
    if dry_run:
        return {"dry_run": True, "plan": public_plan, "applied": [], "errors": []}

    applied: list[dict] = []
    errors: list[dict] = []
    for step in plan:
        op = step["op"]
        try:
            if op == "update_default":
                new_res = step["changes"]["resolution"]
                def _save_def() -> None:
                    reg = load_registry()
                    reg["default"]["resolution"] = new_res
                    save_registry(reg)
                _with_lock(registry_lock_file(), _save_def)
                if _inspect_target_state(DEFAULT_INSTANCE_ID)["running"]:
                    w_str, h_str = new_res.split("x", 1)
                    tool_desktop_resize({"instance_id": DEFAULT_INSTANCE_ID, "width": int(w_str), "height": int(h_str)})
                applied.append({"op": op, "target": DEFAULT_INSTANCE_ID, "resolution": new_res})
            elif op == "create":
                created = tool_instance_create(step["params"])
                applied.append({"op": op, "target": step["target"], "id": created["id"]})
            elif op == "update":
                tool_instance_update(step["_update_params"])
                if step.get("restart_required"):
                    tool_desktop_stop({"instance_id": step["instance_id"]})
                    tool_desktop_start({"instance_id": step["instance_id"]})
                elif "resolution" in step["changes"] and _inspect_target_state(step["instance_id"])["running"]:
                    w_str, h_str = step["changes"]["resolution"].split("x", 1)
                    tool_desktop_resize({"instance_id": step["instance_id"], "width": int(w_str), "height": int(h_str)})
                applied.append({"op": op, "target": step["target"], "id": step["instance_id"], "changes": step["changes"]})
            elif op == "start":
                tgt = step.get("instance_id") or step["target"]
                st = tool_desktop_start({"instance_id": tgt})
                applied.append({"op": op, "target": step["target"], "id": st["id"], "url": st.get("url", "")})
            elif op == "stop":
                tgt = step.get("instance_id") or step["target"]
                tool_desktop_stop({"instance_id": tgt})
                applied.append({"op": op, "target": step["target"]})
            elif op == "delete":
                tool_instance_delete({"instance_id": step["instance_id"], "remove_profile": False})
                applied.append({"op": op, "target": step["target"], "id": step["instance_id"]})
            elif op == "install_apt":
                job = tool_apps_install({"kind": "apt", "packages": step["packages"]})
                applied.append({"op": op, "packages": step["packages"], "job_id": job.get("job_id")})
        except Exception as exc:
            errors.append({"op": op, "target": step.get("target", ""), "error": str(exc)})

    return {"dry_run": False, "plan": public_plan, "applied": applied, "errors": errors}

def tool_desktop_diagnose(args: dict) -> dict:
    target_raw = str(args.get("target") or "").strip() or DEFAULT_INSTANCE_ID
    check_exit = args.get("check_exit_ip", True) is not False
    include_logs = args.get("include_logs", True) is not False
    lines = max(10, min(int(args.get("lines", 30)), 200))

    deps = check_dependencies()
    inst_id = resolve_target_instance(target_raw)
    assert inst_id is not None
    state = _inspect_target_state(inst_id)

    issues: list[str] = []
    next_actions: list[str] = []
    if not deps["ready"]:
        issues.append(f"缺少基础运行依赖: {', '.join(deps['missing'])}")
        next_actions.append("调用 desktop_app(action='install_deps') 一键安装缺失的基础组件。")
    if state["network_mode"] == "netns_proxy" and not deps["netns_ready"]:
        issues.append(f"缺少网络隔离组件: {', '.join(deps['netns_missing'])}")
        next_actions.append("调用 desktop_app(action='install_deps') 补齐 iproute2 / iptables 等组件。")
    if state["degraded"]:
        issues.append("桌面处于半启动降级状态（部分 systemd 单元异常）。")
        next_actions.append(f"调用 desktop_up(target={state['name']!r}) 自动清理残留并重新拉起。")
    elif not state["running"]:
        issues.append("目标桌面当前未运行。")
        next_actions.append(f"调用 desktop_up(target={state['name']!r}) 启动桌面。")
    elif not state["keyring_ready"] and shutil.which("gnome-keyring-daemon"):
        issues.append("GNOME Keyring 未处于已解锁状态（浏览器可能弹窗请求密钥环密码）。")
        next_actions.append(f"检查 VNC 会话日志，或调用 desktop_down + desktop_up 重启 {state['name']}。")

    out: dict = {
        "target": target_raw,
        "instance_id": inst_id,
        "dependencies": deps,
        "target_state": state,
    }
    if check_exit:
        try:
            exit_info = tool_instance_exit_ip({"instance_id": inst_id})
            out["exit_ip"] = exit_info
            if not exit_info.get("ok"):
                issues.append(f"出口 IP 探测失败: {exit_info.get('message', '')}")
                next_actions.append("核对上游代理地址、认证信息或网络连通性。")
        except Exception as exc:
            out["exit_ip"] = {"ok": False, "message": str(exc)}
            issues.append(f"出口 IP 探测异常: {exc}")

    if include_logs:
        out["logs"] = tool_desktop_logs({"instance_id": inst_id, "lines": lines}).get("logs", {})

    out["issues"] = issues
    out["next_actions"] = next_actions or ["当前未发现异常，桌面与网络状态正常。"]
    return out

DISPATCH = {
    # 面向模型与侧边栏的 6 个高层幂等工具
    "desktop_status": tool_desktop_status,
    "desktop_up": tool_desktop_up,
    "desktop_down": tool_desktop_down,
    "desktop_app": tool_desktop_app,
    "desktop_apply": tool_desktop_apply,
    "desktop_diagnose": tool_desktop_diagnose,
    # 侧边栏控制台专用 18 个细粒度工具（保持 100% 兼容）
    "desktop_overview": tool_desktop_overview,
    "desktop_start": tool_desktop_start,
    "desktop_stop": tool_desktop_stop,
    "desktop_resize": tool_desktop_resize,
    "desktop_logs": tool_desktop_logs,
    "instance_create": tool_instance_create,
    "instance_update": tool_instance_update,
    "instance_delete": tool_instance_delete,
    "proxy_test": tool_proxy_test,
    "instance_exit_ip": tool_instance_exit_ip,
    "deps_install": tool_deps_install,
    "apps_list": tool_apps_list,
    "apps_launch": tool_apps_launch,
    "apps_managed": tool_apps_managed,
    "apps_install": tool_apps_install,
    "apps_uninstall": tool_apps_uninstall,
    "jobs_list": tool_jobs_list,
    "job_status": tool_job_status,
}

def handle_message(message: dict) -> dict | None:
    method = message.get("method")
    params = message.get("params") or {}
    if method == "initialize":
        proto = params.get("protocolVersion", "2024-11-05")
        return {
            "protocolVersion": proto,
            "capabilities": {"tools": {}},
            "serverInfo": SERVER_INFO,
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": TOOLS}
    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        handler = DISPATCH.get(name)
        if handler is None:
            return {
                "content": [{"type": "text", "text": f"未知工具: {name}"}],
                "isError": True,
            }
        try:
            result = handler(arguments)
            return {
                "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
                "structuredContent": result,
            }
        except Exception as exc:
            sys.stderr.write(f"[xfce-desktop] tool {name} failed: {exc}\n")
            sys.stderr.flush()
            return {
                "content": [{"type": "text", "text": str(exc)}],
                "isError": True,
            }
    return None

def main() -> None:
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            request = json.loads(line)
        except json.JSONDecodeError as exc:
            reply = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"invalid json: {exc}"}}
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
            continue
        if "id" not in request:
            continue
        result = handle_message(request)
        reply = {"jsonrpc": "2.0", "id": request["id"]}
        if result is None:
            reply["error"] = {"code": -32601, "message": "method not found"}
        else:
            reply["result"] = result
        sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
        sys.stdout.flush()

if __name__ == "__main__":
    main()
