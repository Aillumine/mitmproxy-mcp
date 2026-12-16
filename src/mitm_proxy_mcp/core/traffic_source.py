"""Group requests by their origin while preserving the actual peer endpoint.

保留请求的真实来源地址，同时按来源归并设备。
"""

import ipaddress
import socket
import time
from functools import lru_cache

import psutil

COMPUTER = "@computer"
ADB = "@adb"


@lru_cache(maxsize=1)
def _addresses(interval: int) -> frozenset[str]:
    # Include wired, Wi-Fi and virtual interfaces regardless of which address
    # the UI advertises to phones. Refresh after DHCP and interface changes.
    #
    # 本机可能同时使用网线、Wi-Fi 和虚拟网卡，不能只排除手机连接地址。
    # 短暂缓存避免逐包枚举网卡，同时跟随 DHCP 和网络切换。
    return frozenset(
        addr.address.split("%")[0]
        for addresses in psutil.net_if_addrs().values()
        for addr in addresses
        if addr.family in (socket.AF_INET, socket.AF_INET6)
    )


def is_local(host: str | None) -> bool:
    if not host:
        return False
    try:
        ip = ipaddress.ip_address(host.split("%")[0])
    except ValueError:
        return host.lower() == "localhost"
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return (
        ip.is_loopback
        or ip.is_unspecified
        or str(ip) in _addresses(int(time.monotonic() / 3))
    )


def device_key(host: str | None) -> str | None:
    return COMPUTER if is_local(host) else host


@lru_cache(maxsize=1)
def _adb_processes(interval: int) -> tuple[psutil.Process, ...]:
    return tuple(
        proc
        for proc in psutil.process_iter(["name"])
        if proc.info["name"] in ("adb", "adb.exe")
    )


def is_adb_forward(client) -> bool:
    # adb reverse also enters on loopback. Match the actual socket once at
    # accept time. A running adb server alone says nothing about other clients.
    #
    # USB 转发也来自回环地址。建连时只读核对 adb 进程持有的那条连接，
    # 避免因 adb 在运行就把浏览器和健康检查也算作手机。
    local = getattr(client, "sockname", None)
    if not local:
        return False
    for proc in _adb_processes(int(time.monotonic() / 2)):
        try:
            if any(
                sock.laddr == client.peername[:2] and sock.raddr == local[:2]
                for sock in proc.net_connections(kind="tcp")
            ):
                return True
        except (psutil.Error, OSError):
            continue
    return False
