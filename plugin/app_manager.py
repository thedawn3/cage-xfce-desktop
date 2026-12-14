#!/usr/bin/env python3
"""异步桌面应用与环境依赖管理器（支持 deps / apt / .deb / .AppImage）。

通过 systemd-run 后台 transient unit 执行耗时操作，规避 60 秒单次调用超时限制；
对 apt / dpkg 操作使用全局 flock 串行化，并对核心桌面与网络包实施模拟卸载防绕过保护。
"""

import argparse
import fcntl
import fnmatch
import json
import os
import re
import secrets
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.parse
from pathlib import Path

# 严格包名正则：不允许尾缀 '-'，防止通过 'xfce4-' 触发 apt-get 卸载语法绕过
APT_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.]+(?:-[a-z0-9+.]+)*$")
APPIMAGE_SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
JOB_ID_RE = re.compile(r"^[a-z0-9]{8,24}$")
MAX_APT_BATCH = 10
MAX_JOBS_RETAINED = 50
MAX_DOWNLOAD_BYTES = 2 * 1024 * 1024 * 1024  # 2 GiB
JOB_UNIT_PREFIX = "cage-xfce-plugin-job-"

# 禁止通过插件卸载的核心系统/桌面/隔离依赖包
PROTECTED_APT_PATTERNS = (
    "xfce4*",
    "libxfce*",
    "tigervnc*",
    "websockify",
    "novnc",
    "python3*",
    "systemd*",
    "openssh*",
    "sudo",
    "bash",
    "apt*",
    "dpkg*",
    "libc6",
    "iproute2",
    "iptables*",
    "dbus*",
    "xorg*",
    "x11-*",
    "coreutils",
    "base-files",
)

# 一键补齐桌面与 netns 隔离运行所需基础包
BASE_DEPS_PACKAGES = (
    "xfce4",
    "xfce4-terminal",
    "dbus-x11",
    "x11-xserver-utils",
    "xauth",
    "xdg-utils",
    "tigervnc-standalone-server",
    "tigervnc-tools",
    "websockify",
    "novnc",
    "iproute2",
    "iptables",
    "gnome-keyring",
    "libglib2.0-bin",
    "fonts-noto-cjk",
)

RECOMMENDED_APT_APPS = [
    {"package": "firefox-esr", "name": "Firefox ESR", "description": "独立 Linux 桌面浏览器"},
    {"package": "mousepad", "name": "Mousepad", "description": "XFCE 轻量文本编辑器"},
    {"package": "fonts-noto-cjk", "name": "Noto CJK 字体", "description": "完善中日韩桌面中文显示"},
    {"package": "gimp", "name": "GIMP", "description": "开源图像处理工具"},
    {"package": "keepassxc", "name": "KeePassXC", "description": "离线密码管理工具"},
    {"package": "filezilla", "name": "FileZilla", "description": "FTP / SFTP 文件传输客户端"},
    {"package": "meld", "name": "Meld", "description": "可视化文件与目录对比工具"},
    {"package": "thunar-archive-plugin", "name": "Thunar 归档插件", "description": "文件管理器右键压缩与解压"},
]

def validate_apt_package(name: str) -> str:
    pkg = (name or "").strip()
    if not pkg or len(pkg) > 64 or not APT_PKG_RE.match(pkg):
        raise ValueError(f"无效的 APT 软件包名称: {pkg!r}")
    return pkg

def validate_apt_packages(raw_packages: list[str]) -> list[str]:
    if not isinstance(raw_packages, list) or not raw_packages:
        raise ValueError("请至少提供一个 APT 软件包名称")
    if len(raw_packages) > MAX_APT_BATCH:
        raise ValueError(f"单次最多安装 {MAX_APT_BATCH} 个软件包")
    cleaned: list[str] = []
    seen: set[str] = set()
    for item in raw_packages:
        pkg = validate_apt_package(str(item))
        if pkg not in seen:
            cleaned.append(pkg)
            seen.add(pkg)
    return cleaned

def is_protected_apt_package(pkg: str) -> bool:
    for pattern in PROTECTED_APT_PATTERNS:
        if fnmatch.fnmatch(pkg, pattern):
            return True
    return False

def parse_apt_simulated_removals(stdout: str) -> list[str]:
    """解析 apt-get -s remove 输出中所有 Remv <pkg> 行。"""
    removed: list[str] = []
    for line in stdout.splitlines():
        if line.startswith("Remv "):
            parts = line.split()
            if len(parts) >= 2:
                removed.append(parts[1].split(":")[0].strip())
    return removed

def verify_apt_removal_safe(pkg: str) -> None:
    """双重校验：静态黑名单 + apt-get -s remove 模拟检查，防止反向依赖级联删除核心包。"""
    clean_pkg = validate_apt_package(pkg)
    if is_protected_apt_package(clean_pkg):
        raise ValueError(f"拒绝卸载核心系统或桌面依赖包: {clean_pkg}")
    if shutil.which("apt-get") is None:
        return
    sim = subprocess.run(
        ["apt-get", "-s", "remove", "--", clean_pkg],
        text=True,
        capture_output=True,
        timeout=30.0,
        check=False,
    )
    if sim.returncode != 0:
        # 找不到包或其他 apt 模拟报错交由上层直观提示
        err = (sim.stderr or sim.stdout or "").strip()
        if "Unable to locate package" in err or "not installed" in err:
            raise ValueError(f"软件包未安装或不存在: {clean_pkg}")
        return
    cascade = parse_apt_simulated_removals(sim.stdout)
    blocked = [p for p in cascade if is_protected_apt_package(p)]
    if blocked:
        raise ValueError(f"卸载 {clean_pkg} 会级联移除核心受保护包（{', '.join(blocked[:5])}），已拦截")

def validate_appimage_slug(raw: str) -> str:
    slug = (raw or "").strip().lower()
    if not APPIMAGE_SLUG_RE.match(slug):
        raise ValueError("AppImage 应用标识仅支持小写字母、数字、连字符和下划线（长度 1~64）")
    return slug

def sanitize_source_for_log(source: str) -> str:
    """日志与任务摘要中脱敏 URL 的 userinfo 与 query，避免凭据 token 落盘。"""
    if not source.startswith("https://"):
        return source
    parsed = urllib.parse.urlparse(source)
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    port_part = f":{parsed.port}" if parsed.port else ""
    q_part = "?<redacted>" if parsed.query else ""
    return f"https://{host}{port_part}{parsed.path}{q_part}"

def validate_install_source(raw: str, *, check_exists: bool = False) -> str:
    src = (raw or "").strip()
    if not src or len(src) > 2048 or any(ch in src for ch in ("\n", "\r", "\x00")):
        raise ValueError("安装包来源不能为空或包含控制字符")
    if src.startswith("https://"):
        if any(ch in src for ch in (" ", "\t")):
            raise ValueError("HTTPS 下载地址不能包含空白字符")
        parsed = urllib.parse.urlparse(src)
        host = (parsed.hostname or "").lower()
        if not host or host in ("localhost", "127.0.0.1", "::1") or host.startswith("127."):
            raise ValueError("HTTPS 下载地址不允许指向本机回环地址")
        return src
    if os.path.isabs(src):
        parts = Path(src).parts
        if ".." in parts:
            raise ValueError("本地路径不允许包含 ..")
        if check_exists and not Path(src).is_file():
            raise ValueError(f"找不到指定的本地安装包: {src}")
        return src
    raise ValueError("安装包来源仅支持 https:// 下载地址或本地绝对路径")

def dpkg_installed_set(packages: list[str]) -> set[str]:
    if not packages or shutil.which("dpkg-query") is None:
        return set()
    res = subprocess.run(
        ["dpkg-query", "-W", "-f=${Package}\t${Status}\n", *packages],
        text=True,
        capture_output=True,
        timeout=10.0,
        check=False,
    )
    installed: set[str] = set()
    for line in res.stdout.splitlines():
        if "\t" not in line:
            continue
        pkg, status = line.split("\t", 1)
        if "install ok installed" in status:
            installed.add(pkg.strip())
    return installed

def list_managed_apps(target_home: Path) -> dict:
    """列出目标实例下受管的 AppImage 应用与推荐 APT 应用安装状态。"""
    apps_dir = target_home / ".local" / "share" / "cage-apps"
    desktop_dir = target_home / ".local" / "share" / "applications"
    appimages: list[dict] = []
    if apps_dir.is_dir():
        for file in sorted(apps_dir.glob("*.AppImage")):
            if not file.is_file() or file.is_symlink():
                continue
            slug = file.stem
            desktop_file = desktop_dir / f"cage-app-{slug}.desktop"
            appimages.append(
                {
                    "slug": slug,
                    "path": str(file),
                    "desktop_id": desktop_file.name if desktop_file.is_file() else "",
                    "size_bytes": file.stat().st_size,
                }
            )
    installed_apt = dpkg_installed_set([item["package"] for item in RECOMMENDED_APT_APPS])
    recommended = [
        {**item, "installed": item["package"] in installed_apt}
        for item in RECOMMENDED_APT_APPS
    ]
    return {"appimages": appimages, "recommended_apt": recommended}

def jobs_root(runtime_dir: Path) -> Path:
    return runtime_dir / "jobs"

def _atomic_write_text(path: Path, text: str, mode: int = 0o600) -> None:
    tmp = path.parent / f".{path.name}.{secrets.token_hex(4)}.tmp"
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, mode)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    os.replace(tmp, path)

def _write_meta(job_dir: Path, meta: dict) -> None:
    _atomic_write_text(job_dir / "meta.json", json.dumps(meta, ensure_ascii=False, indent=2) + "\n", mode=0o600)

def _read_meta(job_dir: Path) -> dict | None:
    meta_path = job_dir / "meta.json"
    if not meta_path.is_file():
        return None
    try:
        return json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None

def _append_log(log_path: Path, message: str) -> None:
    with log_path.open("a", encoding="utf-8") as fh:
        fh.write(message)
        if not message.endswith("\n"):
            fh.write("\n")

def _run_logged(cmd: list[str], log_path: Path, *, display_cmd: str = "", timeout: float = 600.0) -> int:
    _append_log(log_path, f"$ {display_cmd or ' '.join(cmd)}")
    with log_path.open("a", encoding="utf-8") as fh:
        proc = subprocess.run(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=fh,
            stderr=subprocess.STDOUT,
            timeout=timeout,
            check=False,
        )
    return proc.returncode

def _fetch_or_copy(source: str, dest: Path, log_path: Path) -> None:
    safe_src = sanitize_source_for_log(source)
    if source.startswith("https://"):
        rc = _run_logged(
            [
                "curl",
                "--proto", "=https",
                "--proto-redir", "=https",
                "-fL",
                "--connect-timeout", "20",
                "--max-time", "600",
                "--max-filesize", str(MAX_DOWNLOAD_BYTES),
                source,
                "-o", str(dest),
            ],
            log_path,
            display_cmd=f"curl -fL --max-filesize {MAX_DOWNLOAD_BYTES} {safe_src} -o {dest}",
            timeout=630.0,
        )
        if rc != 0:
            raise RuntimeError(f"下载安装包失败（curl 退出码 {rc}）")
    else:
        src_path = Path(source)
        if not src_path.is_file() or src_path.is_symlink():
            raise RuntimeError(f"找不到指定的普通文件安装包: {source}")
        # 使用 O_NOFOLLOW 目标防符号链接覆写
        fd = os.open(str(dest), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o644)
        try:
            with os.fdopen(fd, "wb") as out_fh, src_path.open("rb") as in_fh:
                shutil.copyfileobj(in_fh, out_fh, length=1024 * 1024)
        except BaseException:
            dest.unlink(missing_ok=True)
            raise
        _append_log(log_path, f"已复制本地文件: {source} -> {dest}")

def _refresh_desktop_db(target_home: Path, *, system: bool = False) -> None:
    if shutil.which("update-desktop-database") is None:
        return
    if system:
        subprocess.run(["sudo", "-n", "update-desktop-database"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
    user_apps = target_home / ".local" / "share" / "applications"
    if user_apps.is_dir():
        subprocess.run(["update-desktop-database", str(user_apps)], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

def _with_apt_lock(lock_path: Path, fn) -> None:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as lock_file:
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
        try:
            fn()
        finally:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)

def _apt_env_prefix() -> list[str]:
    prefix = ["sudo", "-n", "env", "DEBIAN_FRONTEND=noninteractive"]
    apt_cfg = os.environ.get("CAGE_APT_CONFIG", "").strip()
    if apt_cfg and os.path.isabs(apt_cfg) and Path(apt_cfg).is_file():
        prefix.append(f"APT_CONFIG={apt_cfg}")
    return prefix

def _escape_desktop_exec_arg(path_str: str) -> str:
    """按 Freedesktop Desktop Entry 规范转义 Exec 路径参数。"""
    escaped = path_str.replace("\\", "\\\\").replace('"', '\\"').replace("$", "\\$").replace("`", "\\`")
    return f'"{escaped}"'

def execute_job_dir(job_dir: Path) -> int:
    """在后台任务目录中实际执行安装/卸载，更新 meta.json 与 output.log。"""
    meta = _read_meta(job_dir)
    if meta is None:
        return 1
    log_path = job_dir / "output.log"
    runtime_dir = job_dir.parent.parent
    lock_path = runtime_dir / "apt.lock"
    action = meta.get("action")
    kind = meta.get("kind")
    params = meta.get("params") or {}
    target_home = Path(params.get("target_home") or str(Path.home()))

    try:
        if action == "install" and kind == "deps":
            pkgs = list(BASE_DEPS_PACKAGES)
            def _do_deps_install() -> None:
                apt_pre = _apt_env_prefix()
                rc_upd = _run_logged([*apt_pre, "apt-get", "-o", "DPkg::Lock::Timeout=60", "update"], log_path, timeout=300.0)
                if rc_upd != 0:
                    raise RuntimeError(f"apt-get update 失败（退出码 {rc_upd}）")
                rc_ins = _run_logged(
                    [*apt_pre, "apt-get", "-o", "DPkg::Lock::Timeout=60", "install", "-y", "--no-install-recommends", "--", *pkgs],
                    log_path,
                    timeout=900.0,
                )
                if rc_ins != 0:
                    raise RuntimeError(f"安装桌面基础依赖失败（退出码 {rc_ins}）")
                _refresh_desktop_db(target_home, system=True)
            _with_apt_lock(lock_path, _do_deps_install)

        elif action == "install" and kind == "apt":
            pkgs = validate_apt_packages(params.get("packages") or [])
            def _do_apt_install() -> None:
                apt_pre = _apt_env_prefix()
                rc_upd = _run_logged([*apt_pre, "apt-get", "-o", "DPkg::Lock::Timeout=60", "update"], log_path, timeout=300.0)
                if rc_upd != 0:
                    raise RuntimeError(f"apt-get update 失败（退出码 {rc_upd}）")
                rc_ins = _run_logged(
                    [*apt_pre, "apt-get", "-o", "DPkg::Lock::Timeout=60", "install", "-y", "--no-install-recommends", "--", *pkgs],
                    log_path,
                    timeout=900.0,
                )
                if rc_ins != 0:
                    raise RuntimeError(f"apt-get install 失败（退出码 {rc_ins}）")
                _refresh_desktop_db(target_home, system=True)
            _with_apt_lock(lock_path, _do_apt_install)

        elif action == "install" and kind == "deb":
            source = validate_install_source(params.get("source", ""))
            def _do_deb_install() -> None:
                stage = Path(tempfile.mkdtemp(prefix="xfce-deb-"))
                deb_file = stage / "package.deb"
                try:
                    _fetch_or_copy(source, deb_file, log_path)
                    os.chmod(deb_file, 0o644)
                    apt_pre = _apt_env_prefix()
                    rc_upd = _run_logged([*apt_pre, "apt-get", "-o", "DPkg::Lock::Timeout=60", "update"], log_path, timeout=300.0)
                    if rc_upd != 0:
                        raise RuntimeError(f"apt-get update 失败（退出码 {rc_upd}）")
                    rc_ins = _run_logged(
                        [*apt_pre, "apt-get", "-o", "DPkg::Lock::Timeout=60", "install", "-y", "--no-install-recommends", str(deb_file)],
                        log_path,
                        timeout=900.0,
                    )
                    if rc_ins != 0:
                        raise RuntimeError(f"安装 .deb 失败（退出码 {rc_ins}）")
                    _refresh_desktop_db(target_home, system=True)
                finally:
                    if deb_file.exists():
                        deb_file.unlink(missing_ok=True)
                    try:
                        stage.rmdir()
                    except OSError:
                        pass
            _with_apt_lock(lock_path, _do_deb_install)

        elif action == "install" and kind == "appimage":
            slug = validate_appimage_slug(params.get("name", ""))
            source = validate_install_source(params.get("source", ""))
            no_sandbox = bool(params.get("no_sandbox", False))
            apps_dir = target_home / ".local" / "share" / "cage-apps"
            desktop_dir = target_home / ".local" / "share" / "applications"
            apps_dir.mkdir(parents=True, exist_ok=True)
            desktop_dir.mkdir(parents=True, exist_ok=True)
            target_bin = apps_dir / f"{slug}.AppImage"
            tmp_bin = apps_dir / f".{slug}.{secrets.token_hex(4)}.AppImage.tmp"
            try:
                _fetch_or_copy(source, tmp_bin, log_path)
                os.chmod(tmp_bin, 0o755)
                os.replace(tmp_bin, target_bin)
            finally:
                if tmp_bin.exists():
                    tmp_bin.unlink(missing_ok=True)
            desktop_file = desktop_dir / f"cage-app-{slug}.desktop"
            extra_flags = " --no-sandbox" if no_sandbox else ""
            # 注入 APPIMAGE_EXTRACT_AND_RUN=1 兼容无 /dev/fuse 环境，--no-sandbox 按需启用
            exec_line = f"env APPIMAGE_EXTRACT_AND_RUN=1 {_escape_desktop_exec_arg(str(target_bin))}{extra_flags} %U"
            desktop_content = (
                "[Desktop Entry]\n"
                "Type=Application\n"
                f"Name={slug}\n"
                "Comment=XFCE 插件受管 AppImage 应用\n"
                f"Exec={exec_line}\n"
                "Terminal=false\n"
                "Categories=Utility;\n"
                "StartupNotify=true\n"
            )
            _atomic_write_text(desktop_file, desktop_content, mode=0o644)
            _refresh_desktop_db(target_home, system=False)
            _append_log(log_path, f"已安装 AppImage: {target_bin} 与桌面入口 {desktop_file}")

        elif action == "uninstall" and kind == "apt":
            pkg = validate_apt_package(params.get("target", ""))
            def _do_apt_remove() -> None:
                verify_apt_removal_safe(pkg)
                apt_pre = _apt_env_prefix()
                rc = _run_logged(
                    [*apt_pre, "apt-get", "-o", "DPkg::Lock::Timeout=60", "remove", "-y", "--", pkg],
                    log_path,
                    timeout=600.0,
                )
                if rc != 0:
                    raise RuntimeError(f"apt-get remove 失败（退出码 {rc}）")
                _refresh_desktop_db(target_home, system=True)
            _with_apt_lock(lock_path, _do_apt_remove)

        elif action == "uninstall" and kind == "appimage":
            slug = validate_appimage_slug(params.get("target", ""))
            base = (target_home / ".local" / "share").resolve()
            removed_any = False
            for candidate in (
                target_home / ".local" / "share" / "cage-apps" / f"{slug}.AppImage",
                target_home / ".local" / "share" / "applications" / f"cage-app-{slug}.desktop",
            ):
                if candidate.exists() or candidate.is_symlink():
                    resolved_parent = candidate.parent.resolve()
                    if not resolved_parent.is_relative_to(base):
                        raise ValueError("拒绝删除非受管路径")
                    candidate.unlink(missing_ok=True)
                    _append_log(log_path, f"已移除: {candidate}")
                    removed_any = True
            if not removed_any:
                raise RuntimeError(f"未找到受管的 AppImage 应用: {slug}")
            _refresh_desktop_db(target_home, system=False)
        else:
            raise ValueError(f"不支持的任务类型: {action}/{kind}")

        meta["status"] = "succeeded"
        meta["exit_code"] = 0
        meta["error"] = ""
        meta["finished_at"] = int(time.time())
        _write_meta(job_dir, meta)
        return 0
    except Exception as exc:
        _append_log(log_path, f"ERROR: {exc}")
        meta["status"] = "failed"
        meta["exit_code"] = 1
        meta["error"] = str(exc)
        meta["finished_at"] = int(time.time())
        _write_meta(job_dir, meta)
        return 1

def _prune_old_jobs(jroot: Path) -> None:
    """保留最近 MAX_JOBS_RETAINED 条已完成任务，逐文件安全清理过旧记录。"""
    if not jroot.is_dir():
        return
    entries: list[tuple[int, Path, str]] = []
    for child in jroot.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        meta = _read_meta(child)
        created = int(meta.get("created_at") or 0) if meta else 0
        status = str(meta.get("status") or "") if meta else ""
        entries.append((created, child, status))
    if len(entries) <= MAX_JOBS_RETAINED:
        return
    entries.sort(key=lambda item: item[0], reverse=True)
    for _, old_dir, status in entries[MAX_JOBS_RETAINED:]:
        if status == "running":
            continue
        for fname in ("meta.json", "output.log"):
            (old_dir / fname).unlink(missing_ok=True)
        try:
            old_dir.rmdir()
        except OSError:
            pass

def start_async_job(
    runtime_dir: Path,
    *,
    action: str,
    kind: str,
    summary: str,
    params: dict,
) -> dict:
    """创建任务目录并通过 systemd-run 异步拉起，立即返回 job 元数据。"""
    jroot = jobs_root(runtime_dir)
    jroot.mkdir(parents=True, exist_ok=True)
    _prune_old_jobs(jroot)
    job_id = secrets.token_hex(6)
    job_dir = jroot / job_id
    job_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    unit = f"{JOB_UNIT_PREFIX}{job_id}.service"
    meta = {
        "job_id": job_id,
        "action": action,
        "kind": kind,
        "summary": summary,
        "status": "running",
        "exit_code": None,
        "error": "",
        "unit": unit,
        "params": params,
        "created_at": int(time.time()),
        "finished_at": None,
    }
    _write_meta(job_dir, meta)
    _atomic_write_text(job_dir / "output.log", f"[job {job_id}] {summary}\n", mode=0o600)

    uid, gid = str(os.getuid()), str(os.getgid())
    script = str(Path(__file__).resolve())
    python_bin = sys.executable or "/usr/bin/python3"
    if shutil.which("systemd-run") and shutil.which("sudo"):
        res = subprocess.run(
            [
                "sudo", "-n", "systemd-run",
                f"--unit={unit}",
                f"--uid={uid}",
                f"--gid={gid}",
                "--property=KillMode=control-group",
                "--",
                python_bin,
                "-B",
                script,
                "run-job",
                str(job_dir),
            ],
            text=True,
            capture_output=True,
            timeout=15.0,
            check=False,
        )
        if res.returncode != 0:
            meta["status"] = "failed"
            meta["exit_code"] = res.returncode
            meta["error"] = f"无法拉起后台任务服务: {res.stderr.strip() or res.stdout.strip()}"
            meta["finished_at"] = int(time.time())
            _write_meta(job_dir, meta)
            raise RuntimeError(meta["error"])
    else:
        subprocess.Popen(
            [python_bin, "-B", script, "run-job", str(job_dir)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
        )

    return _public_job_view(meta, log_tail="")

def _public_job_view(meta: dict, *, log_tail: str | None = None) -> dict:
    view = {
        "job_id": meta.get("job_id", ""),
        "action": meta.get("action", ""),
        "kind": meta.get("kind", ""),
        "summary": meta.get("summary", ""),
        "status": meta.get("status", "unknown"),
        "exit_code": meta.get("exit_code"),
        "error": meta.get("error", ""),
        "created_at": meta.get("created_at"),
        "finished_at": meta.get("finished_at"),
    }
    if log_tail is not None:
        view["log"] = log_tail
    return view

def _reconcile_job_meta(job_dir: Path, meta: dict) -> dict:
    """若任务标记 running 但对应 systemd unit 已退出，自动收敛状态防前端无限轮询。"""
    if meta.get("status") == "running" and meta.get("unit") and shutil.which("systemctl"):
        chk = subprocess.run(["systemctl", "is-active", "--quiet", meta["unit"]], check=False)
        if chk.returncode != 0:
            latest = _read_meta(job_dir) or meta
            if latest.get("status") == "running":
                latest["status"] = "failed"
                latest["exit_code"] = 1
                latest["error"] = "后台任务进程已提前结束"
                latest["finished_at"] = int(time.time())
                _write_meta(job_dir, latest)
            return latest
    return meta

def read_job_status(runtime_dir: Path, job_id: str, tail_lines: int = 60) -> dict:
    clean_id = (job_id or "").strip()
    if not JOB_ID_RE.match(clean_id):
        raise ValueError("无效的 job_id")
    job_dir = jobs_root(runtime_dir) / clean_id
    meta = _read_meta(job_dir)
    if meta is None:
        raise ValueError(f"未找到任务记录: {clean_id}")
    meta = _reconcile_job_meta(job_dir, meta)

    log_path = job_dir / "output.log"
    tail = ""
    if log_path.is_file():
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        limit = max(1, min(int(tail_lines or 60), 300))
        tail = "\n".join(lines[-limit:])
    return _public_job_view(meta, log_tail=tail)

def list_jobs(runtime_dir: Path, limit: int = 20) -> list[dict]:
    jroot = jobs_root(runtime_dir)
    if not jroot.is_dir():
        return []
    items: list[dict] = []
    for child in jroot.iterdir():
        if not child.is_dir() or child.is_symlink():
            continue
        meta = _read_meta(child)
        if meta:
            meta = _reconcile_job_meta(child, meta)
            items.append(_public_job_view(meta))
    items.sort(key=lambda x: x.get("created_at") or 0, reverse=True)
    return items[: max(1, min(limit, 50))]

def main() -> None:
    parser = argparse.ArgumentParser(description="XFCE 插件异步应用管理执行器")
    sub = parser.add_subparsers(dest="cmd", required=True)
    p_run = sub.add_parser("run-job", help="执行指定目录中的异步任务")
    p_run.add_argument("job_dir", help="任务目录路径")
    args = parser.parse_args()
    if args.cmd == "run-job":
        sys.exit(execute_job_dir(Path(args.job_dir)))

if __name__ == "__main__":
    main()
