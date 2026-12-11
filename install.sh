#!/bin/bash
# 用法：curl -fsSL https://raw.githubusercontent.com/Aillumine/mitmproxy-mcp/main/install.sh | bash

set -e

REPO_URL="https://github.com/Aillumine/mitmproxy-mcp.git"
INSTALL_DIR="${MITMPROXY_MCP_DIR:-$HOME/.mitmproxy-mcp}"
MCP_SERVER_NAME="user-mitmproxy"

CURSOR_MCP_CONFIG="$HOME/.cursor/mcp.json"
CLAUDE_MCP_CONFIG="$HOME/.claude.json"
ANTIGRAVITY_MCP_CONFIG="$HOME/.gemini/antigravity/mcp_config.json"

CURSOR_SKILL_DST="$HOME/.cursor/skills/traffic-capture"
CLAUDE_SKILL_DST="$HOME/.claude/commands"

echo "=========================================="
echo "  MITM Proxy MCP 远程安装"
echo "=========================================="
echo ""

# 1. 检查 uv
echo "[1/6] 检查 uv ..."
if ! command -v uv &> /dev/null; then
  echo "  未找到 uv，正在安装 ..."
  curl -LsSf https://astral.sh/uv/install.sh | sh
  export PATH="$HOME/.local/bin:$PATH"
fi
echo "  uv 已就绪: $(uv --version)"

# 2. 克隆或更新仓库
echo ""
echo "[2/6] 安装到 $INSTALL_DIR ..."
if [ -e "$INSTALL_DIR/.git" ]; then
  echo "  已存在，更新中 ..."
  # Older installs followed the remote default branch (dev) and missed main releases.
  # Fetch main explicitly so single-branch clones can migrate without rewriting local branches.
  #
  # 旧安装跟随远端默认分支（dev），会漏掉 main 上的发布功能。
  # 显式拉取 main，让只克隆了 dev 的安装目录也能切换，并保留原有分支历史。
  # A fast-forward merge can report success when local main is ahead. Install the
  # fetched revision exactly and leave local commits and tracked edits intact.
  #
  # 本地 main 领先时快进合并也可能报告成功。安装前核实目标提交，并保护本地提交及已跟踪文件的改动。
  if [ -n "$(git -C "$INSTALL_DIR" status --porcelain --untracked-files=no)" ]; then
    echo "  安装目录有未提交的改动，请先处理或通过 MITMPROXY_MCP_DIR 指定其他目录。" >&2
    exit 1
  fi
  git -C "$INSTALL_DIR" fetch --quiet origin main
  revision=$(git -C "$INSTALL_DIR" rev-parse FETCH_HEAD)
  if git -C "$INSTALL_DIR" show-ref --verify --quiet refs/heads/main; then
    if ! git -C "$INSTALL_DIR" merge-base --is-ancestor refs/heads/main "$revision"; then
      echo "  本地 main 含远端以外的提交，请先处理或通过 MITMPROXY_MCP_DIR 指定其他目录。" >&2
      exit 1
    fi
    git -C "$INSTALL_DIR" switch --quiet main
    git -C "$INSTALL_DIR" merge --ff-only --quiet "$revision"
  else
    git -C "$INSTALL_DIR" switch --quiet --no-track -c main "$revision"
  fi
else
  git clone --depth=1 --branch main "$REPO_URL" "$INSTALL_DIR"
fi
echo "  main 版本：$(git -C "$INSTALL_DIR" rev-parse --short HEAD)"

# 3. 安装 Python 依赖
echo ""
echo "[3/6] 安装 Python 依赖 ..."
# Install the dependency versions tested with this main revision.
#
# 安装 main 当前提交锁定的依赖，确保升级后的控制台与发布版本一致。
uv sync --locked --quiet --project "$INSTALL_DIR"
echo "  依赖安装完成"

# 4. 安装 Skill（用户级别）
echo ""
echo "[4/6] 安装 Skill（用户级别）..."

# Cursor：~/.cursor/skills/traffic-capture/
SKILL_SRC="$INSTALL_DIR/.cursor/skills/traffic-capture"
if [ -d "$SKILL_SRC" ]; then
  mkdir -p "$CURSOR_SKILL_DST"
  cp -r "$SKILL_SRC/" "$CURSOR_SKILL_DST/"
  echo "  Cursor Skill -> $CURSOR_SKILL_DST"
else
  echo "  [跳过] 未找到 Cursor Skill 源：$SKILL_SRC"
fi

# Claude Code：~/.claude/commands/traffic-capture.md
if [ -f "$SKILL_SRC/SKILL.md" ]; then
  mkdir -p "$CLAUDE_SKILL_DST"
  cp "$SKILL_SRC/SKILL.md" "$CLAUDE_SKILL_DST/traffic-capture.md"
  echo "  Claude Code Skill -> $CLAUDE_SKILL_DST/traffic-capture.md"
else
  echo "  [跳过] 未找到 Skill 源文件"
fi

# 5. 配置 MCP
echo ""
echo "[5/6] 配置 MCP ..."

add_mcp_entry() {
  local config_file="$1"
  local ide_name="$2"

  python3 - "$config_file" "$MCP_SERVER_NAME" "$INSTALL_DIR" <<'PYEOF'
import json, os, sys

config_file, server_name, install_dir = sys.argv[1:]

os.makedirs(os.path.dirname(os.path.abspath(config_file)), exist_ok=True)

config = {}
if os.path.exists(config_file):
    try:
        with open(config_file, "r") as f:
            config = json.load(f)
    except Exception:
        pass

servers = config.setdefault("mcpServers", {})

# Refresh the executable and project path together when upgrading an existing entry.
#
# 升级已有配置时同时更新启动命令和项目路径，避免 IDE 继续运行旧版本。
entry = servers.setdefault(server_name, {})
entry.update(command="uv", args=["--directory", install_dir, "run", "mitmproxy-mcp"])

with open(config_file, "w") as f:
    json.dump(config, f, indent=2)

print(f"  已写入 {config_file}")
PYEOF
}

echo ""
echo "  [Cursor] $CURSOR_MCP_CONFIG"
add_mcp_entry "$CURSOR_MCP_CONFIG" "Cursor"

echo ""
echo "  [Claude Code] $CLAUDE_MCP_CONFIG"
add_mcp_entry "$CLAUDE_MCP_CONFIG" "Claude Code"

echo ""
echo "  [Antigravity] $ANTIGRAVITY_MCP_CONFIG"
add_mcp_entry "$ANTIGRAVITY_MCP_CONFIG" "Antigravity"

# 6. 配置全局 alias
echo ""
echo "[6/6] 配置全局 alias ..."

ALIAS_CMD="alias proxy='uv run --project $INSTALL_DIR mitmproxy-control --proxy'"
ALIAS_MARKER="# mitmproxy-mcp alias"

add_alias_to_shell() {
  local rc_file="$1"
  local shell_name="$2"

  if [ ! -f "$rc_file" ]; then
    return
  fi

  if grep -qF "$ALIAS_MARKER" "$rc_file" 2>/dev/null; then
    # Remove only the generated alias pair. The old GNU sed range failed on macOS upgrades.
    #
    # 仅移除脚本生成的标记和别名；旧写法依赖 GNU sed，在 macOS 重装时可能留下重复别名。
    python3 - "$rc_file" "$ALIAS_MARKER" <<'PYALIAS'
from pathlib import Path
import sys

path = Path(sys.argv[1])
marker = sys.argv[2]
lines = path.read_bytes().splitlines(keepends=True)
keep = []
i = 0
while i < len(lines):
    if lines[i].rstrip(b"\r\n") == marker.encode():
        i += 1
        if i < len(lines) and lines[i].startswith(b"alias proxy="):
            i += 1
    else:
        keep.append(lines[i])
        i += 1
content = b"".join(keep)
path.write_bytes(content if not content or content.endswith(b"\n") else content + b"\n")
PYALIAS
  fi

  echo "$ALIAS_MARKER" >> "$rc_file"
  echo "$ALIAS_CMD" >> "$rc_file"
  echo "  已写入 $rc_file"
}

# 优先写当前 shell 的 rc 文件，zsh 和 bash 都写
if [ -f "$HOME/.zshrc" ]; then
  add_alias_to_shell "$HOME/.zshrc" "zsh"
fi
if [ -f "$HOME/.bashrc" ]; then
  add_alias_to_shell "$HOME/.bashrc" "bash"
fi
# 如果两个都不存在，默认创建 .zshrc（macOS 默认 shell）
if [ ! -f "$HOME/.zshrc" ] && [ ! -f "$HOME/.bashrc" ]; then
  touch "$HOME/.zshrc"
  add_alias_to_shell "$HOME/.zshrc" "zsh"
fi

echo ""
echo "=========================================="
echo "  安装完成！"
echo "=========================================="
echo ""
echo "MCP server 名称：$MCP_SERVER_NAME"
echo "安装路径：$INSTALL_DIR"
echo ""
echo "下一步："
echo "  1. 升级时先退出旧的 proxy 控制台，再运行新版 proxy；重启使用中的 MCP 客户端以加载新版。"
echo "  2. 启动代理（二选一）："
echo ""
echo "     proxy                # 全局别名，启动控制台网页 + 抓包代理"
echo "     # 或当前终端立即使用："
echo "     source ~/.zshrc && proxy"
echo ""
echo "  MCP 会自动探测/拉起 mitmproxy-control；数据在 ~/.mitmscope/"
echo "然后直接对话："
echo '  "帮我抓包看一下 xx 接口"'
echo '  "mock 这个接口返回 {code: 0}"'
echo ""
