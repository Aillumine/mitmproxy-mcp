"""发现或启动本地控制服务。"""

from __future__ import annotations

import asyncio
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

from loguru import logger

from mitm_proxy_mcp.bridge.client import ControlClient
from mitm_proxy_mcp.control.paths import control_log_path, ensure_mitmscope_dir
from mitm_proxy_mcp.control.runtime import is_pid_alive, read_runtime

POLL_INTERVAL_S = 0.1


def _get_project_root() -> Path | None:
    """从当前模块位置向上查找项目根目录。"""
    current = Path(__file__).resolve()
    while current != current.parent:
        if (current / "pyproject.toml").is_file():
            return current
        current = current.parent
    return None


def _launch_control() -> subprocess.Popen[bytes] | None:
    """在后台启动控制服务，并将输出追加到控制日志。"""
    uv_command = shutil.which("uv")
    if uv_command is None:
        logger.warning("未找到 uv 命令，无法启动 mitmproxy-control")
        return None

    log_path = control_log_path()
    log_path.parent.mkdir(parents=True, exist_ok=True)
    popen_kwargs: dict[str, object] = {
        "stdin": subprocess.DEVNULL,
        "stdout": None,
        "stderr": subprocess.STDOUT,
        "start_new_session": True,
    }
    project_root = _get_project_root()
    if project_root is not None:
        popen_kwargs["cwd"] = project_root

    try:
        with log_path.open("a", encoding="utf-8") as log_file:
            popen_kwargs["stdout"] = log_file
            return subprocess.Popen(
                [uv_command, "run", "mitmproxy-control"],
                **popen_kwargs,
            )
    except OSError as error:
        logger.warning(f"启动 mitmproxy-control 失败: {error}")
        return None


async def _discover(launch: bool, timeout_s: float) -> ControlClient | None:
    deadline = time.monotonic() + timeout_s
    launched = False
    while True:
        info = read_runtime()
        if info is not None and is_pid_alive(info.pid):
            if not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", info.base_url):
                return None
            client = ControlClient.from_runtime(info)
            if await client.health():
                return client
        elif launch and not launched:
            if _launch_control() is None:
                logger.warning("控制服务无法拉起，MCP 使用本地分发")
                return None
            launched = True
        if not launch or time.monotonic() >= deadline:
            return None
        await asyncio.sleep(POLL_INTERVAL_S)


async def resolve_backend(
    *, launch: bool = True, timeout_s: float = 5.0
) -> ControlClient | None:
    # Share a launch lock until the controller listens, even after it publishes its PID.
    #
    # 控制服务写入进程号后可能还没开始监听。桌面和 MCP 共用启动锁，避免重复启动。
    if not launch or sys.platform == "win32":
        return await _discover(launch, timeout_s)
    import fcntl

    with (ensure_mitmscope_dir() / "startup.lock").open("a") as lock:
        await asyncio.to_thread(fcntl.flock, lock.fileno(), fcntl.LOCK_EX)
        return await _discover(True, timeout_s)
