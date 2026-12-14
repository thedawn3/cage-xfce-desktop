#!/usr/bin/env bash
# 安全安装 / 卸载 Cage xfce-desktop 纯插件（零源码修改，全程无 rm -rf，确保无 symlink）
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "$0")" && pwd)"
SRC_DIR="$ROOT_DIR/plugin"
CAGE_HOME="${CLAUDE_CAGE_HOME:-$HOME/.claude-cage}"
PLUGINS_DIR="$CAGE_HOME/plugins"
REMOVED_DIR="$CAGE_HOME/plugins-removed"
TARGET_DIR="$PLUGINS_DIR/xfce-desktop"
TIMESTAMP="$(date +%Y%m%d-%H%M%S)"
STAGE_DIR=""

REQUIRED_FILES=(
  plugin.json
  i18n.json
  icon.svg
  server.py
  netns_proxy.py
  app_manager.py
  novnc-viewer.html
  view/index.html
  view/style.css
  view/app.js
)

cleanup_stage() {
  if [[ -n "$STAGE_DIR" && -d "$STAGE_DIR" ]]; then
    for rel in "${REQUIRED_FILES[@]}"; do
      if [[ -f "$STAGE_DIR/$rel" || -L "$STAGE_DIR/$rel" ]]; then
        rm -f -- "$STAGE_DIR/$rel"
      fi
    done
    if [[ -d "$STAGE_DIR/view" ]]; then
      rmdir -- "$STAGE_DIR/view" 2>/dev/null || true
    fi
    rmdir -- "$STAGE_DIR" 2>/dev/null || true
  fi
}
trap cleanup_stage EXIT

if [[ "${1:-}" == "--uninstall" ]]; then
  if [[ ! -e "$TARGET_DIR" ]]; then
    echo "未找到已安装的插件目录：$TARGET_DIR"
    exit 0
  fi
  mkdir -p "$REMOVED_DIR"
  backup_path="$REMOVED_DIR/xfce-desktop-uninstalled-$TIMESTAMP-$$"
  mv "$TARGET_DIR" "$backup_path"
  echo "已卸载 xfce-desktop（旧目录已保留至 ${backup_path}）。请在 Cage 插件页点击「重新加载」。"
  exit 0
fi

if [[ -n "${1:-}" ]]; then
  echo "用法: bash install.sh [--uninstall]" >&2
  exit 2
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "错误：未找到 python3，无法运行插件校验与安装。" >&2
  exit 1
fi

VERSION="$(PYTHONDONTWRITEBYTECODE=1 python3 -B -c 'import json, sys; print(json.load(open(sys.argv[1], encoding="utf-8"))["version"])' "$SRC_DIR/plugin.json")"

echo "[1/4] 运行插件清单、CSP、代理转发、应用管理与 MCP 全量单测（v${VERSION}）..."
PYTHONDONTWRITEBYTECODE=1 python3 -B "$ROOT_DIR/tests/test_server.py"

if [[ -n "$(find "$SRC_DIR" -type l)" ]]; then
  echo "错误：源目录包含符号链接，Cage 插件视图要求全部为真实普通文件。" >&2
  exit 1
fi

echo "[2/4] 复制插件普通文件到外部暂存目录..."
mkdir -p "$PLUGINS_DIR" "$REMOVED_DIR"
# 暂存目录放在 plugins-removed/ 下，避免 Cage LoadPlugins 扫描到临时点目录
STAGE_DIR="$REMOVED_DIR/.stage-xfce-desktop-$TIMESTAMP-$$"
mkdir -p "$STAGE_DIR/view"
chmod 0755 "$STAGE_DIR" "$STAGE_DIR/view"

for rel in "${REQUIRED_FILES[@]}"; do
  if [[ ! -f "$SRC_DIR/$rel" || -L "$SRC_DIR/$rel" ]]; then
    echo "错误：缺少合法普通文件 $SRC_DIR/$rel" >&2
    exit 1
  fi
  cp "$SRC_DIR/$rel" "$STAGE_DIR/$rel"
  chmod 0644 "$STAGE_DIR/$rel"
done
chmod 0755 "$STAGE_DIR/server.py" "$STAGE_DIR/netns_proxy.py" "$STAGE_DIR/app_manager.py"

echo "[3/4] 校验目标目录零 symlink 与文件完整性..."
if [[ -n "$(find "$STAGE_DIR" -type l)" ]]; then
  echo "错误：暂存目录检测到符号链接，中止安装。" >&2
  exit 1
fi

backup_path=""
if [[ -e "$TARGET_DIR" ]]; then
  backup_path="$REMOVED_DIR/xfce-desktop-$TIMESTAMP-$$"
  mv "$TARGET_DIR" "$backup_path"
  echo "旧版插件已备份至：$backup_path"
fi

if ! mv "$STAGE_DIR" "$TARGET_DIR"; then
  echo "错误：替换目标插件目录失败，正在自动回滚..." >&2
  if [[ -n "$backup_path" && -e "$backup_path" ]]; then
    mv "$backup_path" "$TARGET_DIR"
  fi
  exit 1
fi
STAGE_DIR=""

echo "[4/4] 安装完成：${TARGET_DIR}（v${VERSION}）"
echo "下一步：在 Cage 左侧进入「插件」页面，点击右上角「重新加载」；若已打开侧栏页，请先切到「工作台」再重新打开「XFCE Linux 桌面」以刷新视图（已有旧版桌面实例运行时建议重启实例）。"
