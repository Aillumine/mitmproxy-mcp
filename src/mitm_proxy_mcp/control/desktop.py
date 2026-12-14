import argparse
import asyncio
import json
import re
import tempfile
from dataclasses import replace
from pathlib import Path

import httpx

from mitm_proxy_mcp.bridge import resolve_backend
from mitm_proxy_mcp.control.paths import DesktopPreferences
from mitm_proxy_mcp.control.runtime import read_runtime


def _preferences(action: str, directory: Path | None) -> DesktopPreferences:
    current = DesktopPreferences.read()
    if action == "directory":
        if not directory or not directory.is_absolute() or not directory.is_dir():
            raise ValueError("Choose an existing absolute directory")
        directory = directory.resolve(strict=True)
        # Probe write access without changing the selected folder's permissions.
        #
        # 通过临时文件确认可写，不能把用户选择的已有目录改成私有目录。
        with tempfile.TemporaryFile(dir=directory):
            pass
        current = replace(current, directory=str(directory))
        current.checked_database_dir()
    elif action == "reset":
        current = replace(current, directory=None)
    elif action in ("enable", "disable"):
        current = replace(current, auto_start=action == "enable")
    else:
        return current
    current.save()
    return current


async def run(action: str, directory: Path | None = None) -> dict:
    prefs = _preferences(action, directory)
    state = {
        "autoStart": prefs.auto_start,
        "directory": str(prefs.database_dir),
        "customDirectory": prefs.directory is not None,
        "activeDirectory": None,
        "running": False,
        "url": None,
    }
    if action == "startup" and not prefs.auto_start:
        return state
    start = action in ("start", "startup", "enable")
    try:
        # Opening the console only needs the UI server, even if capture is disabled.
        #
        # 以前只能启动抓包才能打开离线控制台。查看历史记录只需控制服务，保留停止状态。
        client = await resolve_backend(launch=start or action == "console")
        if client is None:
            return state
        info = read_runtime()
        if (
            not info
            or info.base_url != client.base_url
            or not re.fullmatch(r"http://127\.0\.0\.1:[0-9]{1,5}", info.base_url)
        ):
            return state
        status = await client.call_tool("proxy_status", {})
        state["url"] = info.base_url
        state["activeDirectory"] = str(Path(info.traffic_db).parent)
        # A shared controller can outlive T3. Do not interrupt another client.
        #
        # 控制服务也可能由其他客户端启动。复用现有实例，不能为应用新目录中断其他客户端。
        if (
            start
            and not status.get("running")
            and state["activeDirectory"] == state["directory"]
        ):
            await client.call_tool(
                "proxy_start",
                {"port": info.proxy_port, "setup_proxy": False, "open_ui": False},
            )
            status = await client.call_tool("proxy_status", {})
        state["running"] = bool(status.get("running"))
    except httpx.HTTPError:
        pass
    return state


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "action",
        choices=(
            "status",
            "console",
            "startup",
            "start",
            "enable",
            "disable",
            "directory",
            "reset",
        ),
    )
    parser.add_argument("directory", nargs="?", type=Path)
    args = parser.parse_args()
    print(json.dumps(asyncio.run(run(args.action, args.directory)), ensure_ascii=False))
