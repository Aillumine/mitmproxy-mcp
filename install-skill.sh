#!/bin/bash
set -e

SCRIPT_DIR="$(cd "$(dirname "$0")" && pwd)"

# Reuse the main updater for manual clones so upgrades also refresh the MCP paths.
# Source archives use the regular install directory because they have no Git history.
#
# 手动克隆也走 main 更新流程，升级时同步更新 MCP 路径。源码压缩包缺少 Git 历史，使用常规安装目录。
if [ -e "$SCRIPT_DIR/.git" ]; then
  export MITMPROXY_MCP_DIR="${MITMPROXY_MCP_DIR:-$SCRIPT_DIR}"
fi
exec bash "$SCRIPT_DIR/install.sh"
