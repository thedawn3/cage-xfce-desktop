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
WITH_AGENT_TOOLS=0
DO_UNINSTALL=0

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

for arg in "$@"; do
  case "$arg" in
    --uninstall)
      DO_UNINSTALL=1
      ;;
    --with-agent-tools)
      WITH_AGENT_TOOLS=1
      ;;
    -h|--help)
      echo "用法: bash install.sh [--with-agent-tools] [--uninstall]"
      exit 0
      ;;
    *)
      echo "用法: bash install.sh [--with-agent-tools] [--uninstall]" >&2
      exit 2
      ;;
  esac
done

if [[ "$DO_UNINSTALL" -eq 1 ]]; then
  if [[ ! -e "$TARGET_DIR" ]]; then
    echo "未找到已安装的插件目录：${TARGET_DIR}"
    exit 0
  fi
  mkdir -p "$REMOVED_DIR"
  backup_path="$REMOVED_DIR/xfce-desktop-uninstalled-$TIMESTAMP-$$"
  mv "$TARGET_DIR" "$backup_path"
  echo "已卸载 xfce-desktop（旧目录已保留至 ${backup_path}）。请在 Cage 插件页点击「重新加载」。"
  exit 0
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
  echo "旧版插件已备份至：${backup_path}"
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

if [[ "$WITH_AGENT_TOOLS" -eq 1 ]]; then
  echo ""
  echo "[附加] 正在安装宿主机 CLI（~/.local/bin/cage-xfce）与跨 Agent Skill..."
  CLI_SRC="$ROOT_DIR/scripts/cage_xfce_cli.py"
  SKILL_SRC="$ROOT_DIR/skills/cage-xfce-desktop/SKILL.md"
  if [[ ! -f "$CLI_SRC" ]]; then
    echo "错误：缺少宿主机 CLI 脚本 ${CLI_SRC}" >&2
    exit 1
  fi
  chmod 0755 "$CLI_SRC"

  LOCAL_BIN="${HOME}/.local/bin"
  mkdir -p "$LOCAL_BIN"
  WRAPPER_PATH="${LOCAL_BIN}/cage-xfce"
  cat > "$WRAPPER_PATH" <<EOF
#!/usr/bin/env bash
set -euo pipefail
exec env PYTHONDONTWRITEBYTECODE=1 python3 -B "${CLI_SRC}" "\$@"
EOF
  chmod 0755 "$WRAPPER_PATH"
  echo "  已安装 CLI：${WRAPPER_PATH}"

  if [[ -f "$SKILL_SRC" ]]; then
    for skill_base in "$HOME/.gemini/config/skills" "$HOME/.claude/skills" "$HOME/.codex/skills"; do
      if [[ -d "$skill_base" ]]; then
        dest_dir="${skill_base}/cage-xfce-desktop"
        mkdir -p "$dest_dir"
        cp "$SKILL_SRC" "${dest_dir}/SKILL.md"
        chmod 0644 "${dest_dir}/SKILL.md"
        echo "  已安装 Skill：${dest_dir}/SKILL.md"
      fi
    done
  fi

  echo ""
  echo "=== 外部 Agent MCP 接入配置（按需复制执行，不改动现有全局配置）==="
  "$WRAPPER_PATH" init-agents
fi

echo "下一步：在 Cage 左侧进入「插件」页面，点击右上角「重新加载」；若已打开侧栏页，请先切到「工作台」再重新打开「XFCE Linux 桌面」以刷新视图（已有旧版桌面实例运行时建议重启实例）。"
