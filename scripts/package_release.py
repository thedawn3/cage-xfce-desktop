#!/usr/bin/env python3
"""Cage 插件市场确定性打包脚本（对齐 Claude-Cage internal/hostbridge/archive.go）。

生成内容：
1. dist/<name>-<version>.tar.gz  —— 确定性归档（排序路径、uid=0/gid=0/mtime=0、gzip mtime=0、无 symlink/缓存）
2. dist/SHA256SUMS               —— 标准双空格 SHA-256 校验文件
3. dist/market-entry.json        —— 可直接合入插件市场索引的条目（含 archive/sha256/bytes/content_digest）
"""

import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import tarfile
from pathlib import Path

sys.dont_write_bytecode = True

ROOT_DIR = Path(__file__).resolve().parent.parent
PLUGIN_DIR = ROOT_DIR / "plugin"
TESTS_SCRIPT = ROOT_DIR / "tests" / "test_server.py"

MAX_ARCHIVE_FILES = 2000
MAX_UNPACKED_BYTES = 100 * 1024 * 1024

ALLOWED_REL_FILES = (
    "plugin.json",
    "i18n.json",
    "icon.svg",
    "server.py",
    "netns_proxy.py",
    "app_manager.py",
    "novnc-viewer.html",
    "view/index.html",
    "view/style.css",
    "view/app.js",
)
EXECUTABLE_FILES = {"server.py", "netns_proxy.py", "app_manager.py"}

FORBIDDEN_NAME_PARTS = {"__pycache__", ".git", ".DS_Store"}
FINGERPRINT_RE = re.compile(
    r"(/Users/|C:\\Users\\|192\.168\.|sk-[A-Za-z0-9]{16,}|ghp_|github_pat_|BEGIN [A-Z ]*PRIVATE KEY)",
    re.IGNORECASE,
)


def _scan_plugin_files(plugin_dir: Path) -> tuple[list[str], list[str]]:
    """核对插件目录仅包含白名单普通文件，拒绝 symlink / 缓存 / 杂项。"""
    if not plugin_dir.is_dir():
        raise RuntimeError(f"缺少插件目录: {plugin_dir}")

    discovered_files: list[str] = []
    discovered_dirs: set[str] = set()

    for entry in sorted(plugin_dir.rglob("*")):
        rel = entry.relative_to(plugin_dir).as_posix()
        parts = entry.relative_to(plugin_dir).parts
        if entry.is_symlink():
            raise RuntimeError(f"禁止打包符号链接: {rel}")
        for part in parts:
            if part in FORBIDDEN_NAME_PARTS or part.endswith((".pyc", ".pyo", ".tmp")) or part.startswith("._"):
                raise RuntimeError(f"检测到禁止打包的缓存/临时文件: {rel}")
        if entry.is_dir():
            discovered_dirs.add(rel)
        elif entry.is_file():
            discovered_files.append(rel)
        else:
            raise RuntimeError(f"检测到非普通文件对象: {rel}")

    expected = sorted(ALLOWED_REL_FILES)
    found = sorted(discovered_files)
    missing = sorted(set(expected) - set(found))
    extra = sorted(set(found) - set(expected))
    if missing:
        raise RuntimeError(f"插件目录缺少必需文件: {', '.join(missing)}")
    if extra:
        raise RuntimeError(f"插件目录存在未列入发布白名单的多余文件: {', '.join(extra)}")

    return sorted(discovered_dirs), found


def compute_content_digest(plugin_dir: Path, dirs: list[str], files: list[str]) -> str:
    """对齐 ArchivePlugin 的内容摘要规则：按相对路径排序写入 D/F 记录。"""
    h = hashlib.sha256()
    entries: list[tuple[str, str]] = [("D", d) for d in dirs] + [("F", f) for f in files]
    entries.sort(key=lambda item: item[1])
    for kind, rel in entries:
        if kind == "D":
            h.update(f"D\0{rel}\0\n".encode("utf-8"))
        else:
            raw = (plugin_dir / rel).read_bytes()
            h.update(f"F\0{rel}\0{len(raw)}\0".encode("utf-8"))
            h.update(raw)
            h.update(b"\n")
    return h.hexdigest()


def build_deterministic_tar_gz(plugin_dir: Path, plugin_name: str, dirs: list[str], files: list[str], out_path: Path) -> tuple[str, int]:
    """构建确定性 .tar.gz（POSIX 排序、uid=0/gid=0/mtime=0、gzip mtime=0）。"""
    if len(files) > MAX_ARCHIVE_FILES:
        raise RuntimeError(f"归档文件数量超限: {len(files)} > {MAX_ARCHIVE_FILES}")

    total_unpacked = sum((plugin_dir / rel).stat().st_size for rel in files)
    if total_unpacked > MAX_UNPACKED_BYTES:
        raise RuntimeError(f"解包体积超限: {total_unpacked} > {MAX_UNPACKED_BYTES}")

    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w", format=tarfile.PAX_FORMAT) as tf:
        all_dirs = [""] + sorted(dirs)
        for d in all_dirs:
            arcname = plugin_name if not d else f"{plugin_name}/{d}"
            info = tarfile.TarInfo(name=arcname)
            info.type = tarfile.DIRTYPE
            info.mode = 0o755
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = 0
            tf.addfile(info)

        for rel in sorted(files):
            raw = (plugin_dir / rel).read_bytes()
            info = tarfile.TarInfo(name=f"{plugin_name}/{rel}")
            info.type = tarfile.REGTYPE
            info.size = len(raw)
            info.mode = 0o755 if rel in EXECUTABLE_FILES else 0o644
            info.uid = 0
            info.gid = 0
            info.uname = ""
            info.gname = ""
            info.mtime = 0
            tf.addfile(info, io.BytesIO(raw))

    gz_buf = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=gz_buf, compresslevel=9, mtime=0) as gz:
        gz.write(tar_buf.getvalue())

    archive_bytes = gz_buf.getvalue()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_bytes(archive_bytes)
    sha256 = hashlib.sha256(archive_bytes).hexdigest()
    return sha256, len(archive_bytes)


def verify_archive(archive_path: Path, plugin_name: str, expected_files: list[str]) -> None:
    """二次打开归档校验路径安全性、权限、文件列表及零个人指纹。"""
    seen_files: list[str] = []
    with tarfile.open(archive_path, mode="r:gz") as tf:
        for member in tf.getmembers():
            name = member.name
            if not (name == plugin_name or name.startswith(f"{plugin_name}/")):
                raise RuntimeError(f"归档路径未以 {plugin_name}/ 为根: {name}")
            if ".." in Path(name).parts or name.startswith("/"):
                raise RuntimeError(f"归档包含非法路径穿越: {name}")
            if member.issym() or member.islnk():
                raise RuntimeError(f"归档包含禁止的链接对象: {name}")
            for part in Path(name).parts:
                if part in FORBIDDEN_NAME_PARTS or part.endswith((".pyc", ".pyo", ".tmp")) or part.startswith("._"):
                    raise RuntimeError(f"归档包含禁止文件: {name}")
            if member.isfile():
                rel = name[len(plugin_name) + 1 :]
                seen_files.append(rel)
                extracted = tf.extractfile(member)
                if extracted is None:
                    raise RuntimeError(f"无法读取归档成员: {name}")
                text = extracted.read().decode("utf-8", errors="ignore")
                hit = FINGERPRINT_RE.search(text)
                if hit:
                    raise RuntimeError(f"归档文件 {name} 命中个人指纹/敏感模式: {hit.group(0)!r}")

    if sorted(seen_files) != sorted(expected_files):
        raise RuntimeError(f"归档文件清单不一致: expected={sorted(expected_files)} got={sorted(seen_files)}")


def package_release(
    *,
    plugin_dir: Path = PLUGIN_DIR,
    out_dir: Path | None = None,
    repo_url: str = "https://github.com/thedawn3/cage-xfce-desktop",
    skip_tests: bool = False,
) -> dict:
    if not skip_tests:
        env = __import__("os").environ.copy()
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        proc = subprocess.run([sys.executable, "-B", str(TESTS_SCRIPT)], env=env, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"单元测试未通过（exit={proc.returncode}），已中止打包")

    manifest = json.loads((plugin_dir / "plugin.json").read_text(encoding="utf-8"))
    plugin_name = manifest["name"]
    version = manifest["version"]
    dirs, files = _scan_plugin_files(plugin_dir)

    target_out = out_dir if out_dir is not None else (ROOT_DIR / "dist")
    archive_name = f"{plugin_name}-{version}.tar.gz"
    archive_path = target_out / archive_name

    sha256, size_bytes = build_deterministic_tar_gz(plugin_dir, plugin_name, dirs, files, archive_path)
    verify_archive(archive_path, plugin_name, files)
    content_digest = compute_content_digest(plugin_dir, dirs, files)

    sha_file = target_out / "SHA256SUMS"
    sha_file.write_text(f"{sha256}  {archive_name}\n", encoding="utf-8")

    repo_base = repo_url.rstrip("/")
    i18n_path = plugin_dir / "i18n.json"
    i18n_data = json.loads(i18n_path.read_text(encoding="utf-8")) if i18n_path.is_file() else {}
    market_entry = {
        "name": plugin_name,
        "displayName": manifest.get("displayName", plugin_name),
        "version": version,
        "description": manifest.get("description", ""),
        "author": {"name": "thedawn3"},
        "i18n": i18n_data,
        "kind": manifest.get("kind", "guest"),
        "runtime": "python3",
        "categories": manifest.get("categories", []),
        "permissions": manifest.get("permissions", []),
        "engines": manifest.get("engines", {}),
        "contributes": manifest.get("contributes", {}),
        "source": {
            "project": "thedawn3/cage-xfce-desktop",
            "version": version,
            "license": "MIT",
            "url": repo_base,
        },
        "homepage": repo_base,
        "archive": f"{repo_base}/releases/download/v{version}/{archive_name}",
        "sha256": sha256,
        "bytes": size_bytes,
        "content_digest": content_digest,
    }
    market_file = target_out / "market-entry.json"
    market_file.write_text(json.dumps(market_entry, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    return {
        "archive_path": str(archive_path),
        "sha256sums_path": str(sha_file),
        "market_entry_path": str(market_file),
        "entry": market_entry,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建 Cage 插件市场确定性发布包")
    parser.add_argument("--out-dir", default=str(ROOT_DIR / "dist"), help="输出目录（默认 dist）")
    parser.add_argument(
        "--repo-url",
        default="https://github.com/thedawn3/cage-xfce-desktop",
        help="用于生成 market-entry.json 下载链接的仓库地址",
    )
    parser.add_argument("--skip-tests", action="store_true", help="跳过发布前单元测试")
    args = parser.parse_args(argv)

    result = package_release(
        out_dir=Path(args.out_dir),
        repo_url=args.repo_url,
        skip_tests=args.skip_tests,
    )
    print(json.dumps(result["entry"], ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
