#!/bin/sh
set -eu
cd "$(dirname "$0")/.."
bin="$HOME/.local/bin"
root="$HOME/.local/share/mitmscope"
mkdir -p "$bin" "$root"
if [ -e "$bin/t3-mitmscope" ] && [ ! -L "$bin/t3-mitmscope" ]; then
  echo "Refusing to replace an unrelated t3-mitmscope executable" >&2
  exit 1
fi
# Keep the running controller intact until the new, non-editable installation is ready.
#
# 独立安装成功再切换入口，避免更新时破坏正在运行的控制服务或依赖源码目录。
env_dir=$(mktemp -d "$root/runtime.XXXXXXXX")
trap 'rm -rf "$env_dir"' EXIT
UV_PROJECT_ENVIRONMENT="$env_dir" uv sync --frozen --no-dev --no-editable
"$env_dir/bin/python" -I -c 'from mitm_proxy_mcp.control.webui_dir import webui_path; assert webui_path()'
"$env_dir/bin/mitmscope-desktop" --help >/dev/null
"$env_dir/bin/python" -I - "$env_dir" "$bin" <<'PY'
import os
import sys
from pathlib import Path

runtime, bin_dir = map(Path, sys.argv[1:])
link = bin_dir / (".t3-mitmscope-" + runtime.name)
link.symlink_to(runtime / "bin/mitmscope-desktop")
os.replace(link, bin_dir / "t3-mitmscope")
PY
trap - EXIT
echo "$bin/t3-mitmscope -> $env_dir/bin/mitmscope-desktop"
