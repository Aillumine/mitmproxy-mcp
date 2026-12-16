"""Own the desktop proxy only for the lifetime of an explicit capture.

仅在用户主动开启本机抓包期间管理电脑的系统代理。
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile

import psutil
from filelock import FileLock

from mitm_proxy_mcp.control.paths import ensure_mitmscope_dir, mitmscope_dir
from mitm_proxy_mcp.control.runtime import MITMDUMP_ENTRY

PLATFORM = {"darwin": "macOS", "win32": "Windows"}.get(sys.platform)
_MAC_PROTOCOLS = ("webproxy", "securewebproxy")
_WIN_PATH = r"Software\Microsoft\Windows\CurrentVersion\Internet Settings"


class ProxyError(RuntimeError):
    pass


def _mac_command(*args: str, query: str | None = None) -> str:
    try:
        return subprocess.run(
            ["/usr/sbin/scutil" if query else "/usr/sbin/networksetup", *args],
            input=query,
            text=True,
            capture_output=True,
            check=True,
            timeout=6,
        ).stdout
    except (OSError, subprocess.SubprocessError) as exc:
        raise ProxyError("无法访问 macOS 网络设置，请检查网络服务及权限") from exc


def _mac_service() -> str:
    # The computer may use Ethernet while phones connect via Wi-Fi. Resolve
    # the current primary service, then restore that same service by name.
    #
    # 手机连 Wi-Fi 时电脑可能通过网线上网。按默认出口找到实际网络服务，
    # 关闭时仍恢复原服务，避免网络切换后误改其他网卡。
    state = _mac_command(query="show State:/Network/Global/IPv4\n")
    match = re.search(r"PrimaryService : ([\w-]+)", state)
    if match:
        setup = _mac_command(query=f"show Setup:/Network/Service/{match[1]}\n")
        name = re.search(r"UserDefinedName : (.+)", setup)
        if name:
            return name[1].strip()
    raise ProxyError("未找到当前 macOS 网络服务，请检查网络连接")


def _mac_read(service: str, protocol: str) -> dict:
    output = _mac_command("-get" + protocol, service)
    values = dict(line.split(": ", 1) for line in output.splitlines() if ": " in line)
    if (
        values.get("Enabled") not in ("Yes", "No")
        or not values.get("Port", "").isdigit()
    ):
        raise ProxyError("无法读取系统代理原配置，已取消修改")
    if values.get("Authenticated Proxy Enabled") != "0":
        raise ProxyError("当前代理需要认证，已保留原配置")
    return dict(
        enabled=values["Enabled"] == "Yes",
        host=values.get("Server", ""),
        port=int(values["Port"]),
    )


def _mac_write(service: str, protocol: str, config: dict) -> None:
    if config["host"]:
        _mac_command("-set" + protocol, service, config["host"], str(config["port"]))
    if not config["enabled"]:
        _mac_command("-set" + protocol + "state", service, "off")


def _windows_read() -> dict:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, _WIN_PATH) as key:

        def read(name: str):
            try:
                return winreg.QueryValueEx(key, name)[0]
            except FileNotFoundError:
                return None

        return dict(server=read("ProxyServer"), enabled=read("ProxyEnable"))


def _windows_write(config: dict) -> None:
    import ctypes
    import winreg

    # Preserve absent registry values and leave bypass rules untouched.
    # Tell WinINet to reload the per-user settings without restarting apps.
    #
    # 保留原先未设置的注册表项及绕过规则，通知 WinINet 刷新当前用户配置。
    with winreg.OpenKey(
        winreg.HKEY_CURRENT_USER, _WIN_PATH, 0, winreg.KEY_SET_VALUE
    ) as key:
        for name, kind, value in (
            ("ProxyServer", winreg.REG_SZ, config["server"]),
            ("ProxyEnable", winreg.REG_DWORD, config["enabled"]),
        ):
            if value is None:
                try:
                    winreg.DeleteValue(key, name)
                except FileNotFoundError:
                    pass
            else:
                winreg.SetValueEx(key, name, 0, kind, value)
    for option in (39, 37):
        if not ctypes.windll.wininet.InternetSetOptionW(None, option, None, 0):
            raise ProxyError("Windows 系统代理刷新失败")


def _listener_started(port: int, pid: int) -> float:
    # Discovery can also see unrelated mitmdump instances. Only our listener
    # understands the capture switch and can restore it when it exits.
    #
    # 端口探测也能发现独立启动的 mitmdump。仅本项目的监听进程支持联动开关、
    # 退出恢复，并且必须确实监听将要交给系统的回环地址。
    try:
        process = psutil.Process(pid)
        if process.cmdline()[1:3] == ["-c", MITMDUMP_ENTRY] and any(
            conn.status == psutil.CONN_LISTEN
            and conn.laddr.port == port
            and conn.laddr.ip in ("0.0.0.0", "127.0.0.1")
            for conn in process.net_connections(kind="tcp4")
        ):
            return process.create_time()
    except (psutil.Error, OSError):
        pass
    raise ProxyError("无法确认本机抓包服务，请使用当前版本重新启动代理")


def _snapshot(port: int, pid: int) -> dict:
    started = _listener_started(port, pid)
    service = None
    if PLATFORM == "macOS":
        service = _mac_service()
        if "Enabled: Yes" in _mac_command("-getautoproxyurl", service):
            raise ProxyError("当前网络使用自动代理脚本，已保留原配置")
        previous = {p: _mac_read(service, p) for p in _MAC_PROTOCOLS}
    elif PLATFORM == "Windows":
        previous = _windows_read()
    else:
        raise ProxyError("当前系统不支持自动设置代理")
    return dict(
        pid=pid,
        started=started,
        port=port,
        service=service,
        previous=previous,
        enabled=False,
    )


def _read() -> dict | None:
    try:
        return json.loads((mitmscope_dir() / "system-proxy.json").read_text())
    except FileNotFoundError:
        return None


def _save(state: dict) -> None:
    directory = ensure_mitmscope_dir()
    with tempfile.NamedTemporaryFile(dir=directory, delete=False, mode="w") as f:
        json.dump(state, f)
    try:
        os.replace(f.name, directory / "system-proxy.json")
    finally:
        if os.path.exists(f.name):
            os.unlink(f.name)


def _live(state: dict) -> bool:
    try:
        return psutil.Process(state["pid"]).create_time() == state["started"]
    except psutil.Error:
        return False


def capture_enabled(*, listener: bool = False) -> bool:
    # A stale snapshot is useful for recovery but never authorizes a new
    # process to record local traffic, even after PID reuse.
    #
    # 异常退出后的快照仅用于恢复，不能让新代理沿用本机抓包权限，包括 PID 被复用的情况。
    try:
        state = _read()
        return bool(
            state
            and state["enabled"]
            and (not listener or state["pid"] == os.getpid())
            and _live(state)
        )
    except (OSError, ValueError, TypeError, KeyError):
        return False


def status() -> dict:
    state = _read()
    enabled = bool(state and state["enabled"] and _live(state))
    return dict(
        platform=PLATFORM,
        enabled=enabled,
        needs_restore=bool(state and not enabled),
        service=state["service"] if state else None,
    )


def _apply(state: dict, *, restore: bool) -> None:
    # Never undo a manual change made during capture. Check each protocol
    # independently, including rollback if the second write fails.
    #
    # 逐项核对是否仍指向本次代理，保护用户中途手动修改的配置。
    # 即使第二项开启失败，也能单独回滚已生效的第一项。
    previous, port = state["previous"], state["port"]
    if service := state["service"]:
        target = dict(host="127.0.0.1", port=port, enabled=True)
        errors = []
        for protocol in _MAC_PROTOCOLS:
            try:
                if restore and _mac_read(service, protocol) != target:
                    continue
                desired = previous[protocol] if restore else target
                _mac_write(service, protocol, desired)
                actual = _mac_read(service, protocol)
                if actual != desired and (desired["host"] or actual["enabled"]):
                    raise ProxyError("系统代理设置未生效，请检查网络设置")
            except ProxyError as exc:
                if not restore:
                    raise
                errors.append(exc)
        if errors:
            raise errors[0]
    else:
        target = dict(server=f"127.0.0.1:{port}", enabled=1)
        if restore:
            current = _windows_read()
            if current["server"] != target["server"] or (
                current["enabled"] != 1 and previous["enabled"] == 1
            ):
                return
        desired = previous if restore else target
        _windows_write(desired)
        if _windows_read() != desired:
            raise ProxyError("Windows 系统代理设置未生效")


def _restore(state: dict) -> None:
    state["enabled"] = False
    _save(state)
    _apply(state, restore=True)
    (mitmscope_dir() / "system-proxy.json").unlink()


def enable(port: int, pid: int) -> None:
    # The controller and proxy wrapper can run in different processes. Save
    # recovery data before the first write and publish capture only on success.
    #
    # 控制台和代理启动脚本运行在不同进程，串行修改配置。先保存恢复信息，
    # 系统设置全部成功后才开始记录本机流量。
    with FileLock(ensure_mitmscope_dir() / "system-proxy.lock", timeout=10):
        current = _read()
        if current:
            if (
                current["pid"] == pid
                and current["port"] == port
                and current["enabled"]
                and _live(current)
            ):
                return
            raise ProxyError("请先恢复上次的系统代理设置")
        state = _snapshot(port, pid)
        _save(state)
        try:
            _apply(state, restore=False)
            if not _live(state):
                raise ProxyError("代理已退出")
            state["enabled"] = True
            _save(state)
        except Exception:
            _restore(state)
            raise


def disable(*, pid: int | None = None) -> None:
    with FileLock(ensure_mitmscope_dir() / "system-proxy.lock", timeout=10):
        state = _read()
        if state and (pid is None or state["pid"] == pid):
            _restore(state)
