"""
MITM Proxy 启动脚本

交互式启动代理服务，使用 mitmproxy 原生命令。
支持 Android 和 iOS 设备。

命令：
  mitmproxy-start              只启动代理
  mitmproxy-start --setup-proxy 启动代理并自动设置本机系统代理
"""

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from loguru import logger

from ..control import system_proxy
from ..control.runtime import MITMDUMP_ENTRY, is_pid_alive, read_runtime

# 配置 loguru
logger.remove()
logger.add(
    sys.stderr,
    format="<level>{message}</level>",
    level="INFO",
    colorize=True,
)


def get_local_ip() -> str:
    """获取本机局域网 IP（优先选择私有IP段：192.168.x.x, 10.x.x.x, 172.16-31.x.x）"""
    import ipaddress
    
    def is_private_ip(ip_str: str) -> bool:
        """检查是否是私有IP地址"""
        try:
            ip = ipaddress.IPv4Address(ip_str)
            # 检查是否是私有IP段
            return (
                ip.is_private or
                ip.is_link_local or
                (ip_str.startswith("192.168.")) or
                (ip_str.startswith("10.")) or
                (ip_str.startswith("172.16.") or ip_str.startswith("172.17.") or
                 ip_str.startswith("172.18.") or ip_str.startswith("172.19.") or
                 ip_str.startswith("172.20.") or ip_str.startswith("172.21.") or
                 ip_str.startswith("172.22.") or ip_str.startswith("172.23.") or
                 ip_str.startswith("172.24.") or ip_str.startswith("172.25.") or
                 ip_str.startswith("172.26.") or ip_str.startswith("172.27.") or
                 ip_str.startswith("172.28.") or ip_str.startswith("172.29.") or
                 ip_str.startswith("172.30.") or ip_str.startswith("172.31."))
            )
        except ValueError:
            return False
    
    # 方法1: 遍历系统网络接口获取私有IP（macOS）
    try:
        import re
        # 优先尝试 ip 命令（Linux，macOS 通常没有）
        try:
            result = subprocess.run(
                ["ip", "addr", "show"], capture_output=True, text=True, timeout=5
            )
            for line in result.stdout.split("\n"):
                if "inet " in line and "127.0.0.1" not in line:
                    match = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", line)
                    if match:
                        ip_str = match.group(1)
                        if is_private_ip(ip_str):
                            return ip_str
        except (FileNotFoundError, subprocess.TimeoutExpired):
            # macOS 回退到 ifconfig
            try:
                result = subprocess.run(
                    ["ifconfig"], capture_output=True, text=True, timeout=5
                )
                for line in result.stdout.split("\n"):
                    match = re.search(r"inet (\d+\.\d+\.\d+\.\d+)", line)
                    if match:
                        ip_str = match.group(1)
                        if ip_str != "127.0.0.1" and is_private_ip(ip_str):
                            return ip_str
            except (FileNotFoundError, subprocess.TimeoutExpired):
                pass
    except Exception:
        pass
    
    # 方法2: 通过连接外部地址获取本机IP（原方法）
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("8.8.8.8", 80))
        ip_str = s.getsockname()[0]
        s.close()
        # 如果获取到的是私有IP，直接返回
        if is_private_ip(ip_str):
            return ip_str
        # 如果不是私有IP，继续尝试其他方法
    except Exception:
        pass
    
    # 方法3: 尝试连接本地网关
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.1.1", 80))  # 常见网关地址
        ip_str = s.getsockname()[0]
        s.close()
        if is_private_ip(ip_str):
            return ip_str
    except Exception:
        pass
    
    # 方法4: 如果都失败，返回回环地址
    return "127.0.0.1"


def resolve_db_paths() -> tuple[Path, Path]:
    """返回 (traffic_db, mock_db)，优先复用运行中控制服务的数据库路径。"""
    from ..core.mock_store import MockStore
    from ..core.sqlite_store import SQLiteTrafficStore

    info = read_runtime()
    if info is not None and is_pid_alive(info.pid):
        return Path(info.traffic_db), Path(info.mock_db)
    return SQLiteTrafficStore.get_default_path(), MockStore.get_default_path()


def check_port_available(port: int) -> bool:
    """
    Whether the proxy could bind this port, probed the same way it binds.

    SO_REUSEADDR matters: a device that disconnected leaves sockets in
    TIME_WAIT / FIN_WAIT_2 on the proxy port, and a plain bind fails on those
    even though mitmproxy — which does set SO_REUSEADDR — would start fine.
    Without this the wizard kept refusing to restart right after a stop.

    代理能否绑定该端口，探测方式与它实际绑定时保持一致。
    SO_REUSEADDR 是关键：设备断开后会在代理端口上留下 TIME_WAIT / FIN_WAIT_2
    的连接，不带该选项的 bind 会失败，而设置了 SO_REUSEADDR 的 mitmproxy 其实
    能正常启动。少了这一句，停止后紧接着重启会一直被判为「端口已被占用」。
    """
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        s.bind(("0.0.0.0", port))
        s.close()
        return True
    except OSError:
        return False


def kill_port_process(port: int) -> bool:
    """关闭占用指定端口的进程"""
    try:
        # 使用 lsof 查找占用端口的进程
        result = subprocess.run(
            ["lsof", "-t", "-i", f":{port}"],
            capture_output=True,
            text=True
        )
        pids = [pid.strip() for pid in result.stdout.strip().split('\n') if pid.strip()]
        if not pids:
            return False
        
        # 先尝试 SIGTERM（优雅退出）
        for pid in pids:
            try:
                subprocess.run(["kill", pid], capture_output=True, timeout=1)
            except Exception:
                pass
        
        # 等待一下
        time.sleep(0.5)
        
        # 再次检查，如果还有进程占用端口，强制 kill
        result = subprocess.run(
            ["lsof", "-t", "-i", f":{port}"],
            capture_output=True,
            text=True
        )
        remaining_pids = [pid.strip() for pid in result.stdout.strip().split('\n') if pid.strip()]
        
        if remaining_pids:
            # 强制 kill
            for pid in remaining_pids:
                try:
                    subprocess.run(["kill", "-9", pid], capture_output=True, timeout=1)
                except Exception:
                    pass
            time.sleep(0.5)
        
        # 最终检查端口是否可用
        return check_port_available(port)
    except Exception:
        return False


def mitmdump_args(port: int, addon_path: str) -> list[str]:
    """mitmdump 启动参数。大 body 流式转发，避免整包进内存；不影响 JSON/WSS。"""
    return [
        "--listen-host", "0.0.0.0",
        "-p", str(port),
        "-s", addon_path,
        # Lazy dialing lets offline WSS mocks work without contacting the origin.
        #
        # 延迟建立上游连接，让离线 WSS mock 无需接触真实服务器即可握手。
        "--set", "connection_strategy=lazy",
        "--set", "ssl_insecure=true",
        "--set", "stream_large_bodies=1m",
    ]


def install_sigterm_as_interrupt() -> None:
    """Make SIGTERM raise KeyboardInterrupt so the shutdown path always runs.

    Cleanup (releasing the port, restoring the Mac system proxy) only lives in
    the KeyboardInterrupt branch of main(), but proxy_stop terminates us with
    SIGTERM, whose default action skips it entirely.

    让 SIGTERM 抛出 KeyboardInterrupt，保证退出清理一定执行。

    清理逻辑（释放端口、恢复 Mac 系统代理）只写在 main() 的 KeyboardInterrupt
    分支里，而 proxy_stop 是用 SIGTERM 杀进程的，默认行为会直接退出、跳过清理，
    结果 Mac 系统代理还指着已经死掉的端口，本机断网。
    """

    def _terminate(_signum, _frame):
        raise KeyboardInterrupt

    signal.signal(signal.SIGTERM, _terminate)


def shutdown_proxy(process, port: int) -> None:
    # The UI can enable the system proxy after launch. Restore only this
    # listener's settings, even on SIGTERM or an unexpected child exit.
    #
    # 原先仅按启动参数恢复代理，无法覆盖运行中打开开关的情况。
    # 正常停止、收到终止信号或子进程崩溃时都只恢复该监听进程的设置。
    if process is not None:
        try:
            system_proxy.disable(pid=process.pid)
        except Exception as exc:
            logger.error(f"系统代理恢复失败，请在控制台重试：{exc}")

    # 首先尝试通过 process 对象终止
    if process is not None:
        try:
            # 检查进程是否还在运行
            if process.poll() is None:
                # 先尝试优雅退出
                process.terminate()
                # 等待最多2秒
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    # 如果2秒后还没退出，强制kill
                    logger.warning("    强制终止进程...")
                    process.kill()
                    process.wait(timeout=1)
        except Exception as e:
            logger.warning(f"    停止进程时出错: {e}")

    # A port lookup can also return browsers connected through the proxy.
    # Never kill clients when releasing our listener.
    #
    # 本机抓包时按端口查进程也会命中浏览器，关闭时只终止自己的监听进程。
    if not check_port_available(port):
        logger.warning(f"端口 {port} 仍被占用，请检查监听进程")


def main():
    """主函数"""
    import argparse

    parser = argparse.ArgumentParser(description="MITM Proxy MCP 启动脚本")
    parser.add_argument("--port", type=int, default=8888, help="监听端口 (默认: 8888)")
    parser.add_argument(
        "--setup-proxy",
        action="store_true",
        default=False,
        help="设置 macOS 或 Windows 系统代理（停止时恢复）",
    )
    args = parser.parse_args()

    install_sigterm_as_interrupt()

    # ========== 欢迎界面 ==========
    logger.opt(colors=True).info("<magenta>╔════════════════════════════════════════════════════════════╗</magenta>")
    logger.opt(colors=True).info("<magenta>║            🚀 MITM Proxy MCP 启动向导                     ║</magenta>")
    logger.opt(colors=True).info("<magenta>╚════════════════════════════════════════════════════════════╝</magenta>")

    # ========== 环境检测 ==========
    logger.opt(colors=True).info(f"\n<cyan>{'═' * 60}</cyan>")
    logger.opt(colors=True).info("<cyan>  环境检测</cyan>")
    logger.opt(colors=True).info(f"<cyan>{'═' * 60}</cyan>\n")

    # 端口检测
    if check_port_available(args.port):
        logger.opt(colors=True).success(f"    ✓ 端口 {args.port} 可用")
    else:
        logger.opt(colors=True).warning(f"    ⚠️  端口 {args.port} 已被占用")
        try:
            answer = input("\n    是否关闭占用该端口的进程？(y/N): ").strip().lower()
            if answer == 'y':
                if kill_port_process(args.port):
                    logger.opt(colors=True).success(f"    ✓ 端口 {args.port} 已释放")
                else:
                    logger.error(f"    ✗ 无法释放端口")
                    sys.exit(1)
            else:
                sys.exit(1)
        except (EOFError, KeyboardInterrupt):
            sys.exit(1)

    local_ip = get_local_ip()

    # ========== 显示配置信息 ==========
    logger.opt(colors=True).info(f"\n<cyan>{'═' * 60}</cyan>")
    logger.opt(colors=True).info("<cyan>  设备配置</cyan>")
    logger.opt(colors=True).info(f"<cyan>{'═' * 60}</cyan>\n")

    logger.info("    设备代理设置:")
    logger.info("")
    logger.info(f"       ┌─────────────────────────────────┐")
    logger.opt(colors=True).info(f"       │  服务器: <cyan>{local_ip:^20}</cyan> │")
    logger.opt(colors=True).info(f"       │  端  口: <cyan>{args.port:^20}</cyan> │")
    logger.info(f"       └─────────────────────────────────┘")
    logger.info("")
    logger.opt(colors=True).info("    📱 iOS 模拟器证书安装:")
    logger.info("    1. 在模拟器的 Safari 中访问: http://mitm.it")
    logger.info("    2. 点击 'Apple' 图标下载证书")
    logger.info("    3. 设置 → 通用 → VPN与设备管理 → 安装描述文件")
    logger.info("    4. 设置 → 通用 → 关于本机 → 证书信任设置 → 启用 mitmproxy")
    logger.info("")
    logger.opt(colors=True).info("    💻 本机系统代理:")
    logger.info("    默认不修改、不覆盖本机系统代理。")
    logger.info("    抓手机请在设备 Wi-Fi 里填写上面的服务器和端口。")
    logger.info("")

    # ========== 启动 mitmproxy ==========
    logger.opt(colors=True).info(f"<cyan>{'═' * 60}</cyan>")
    logger.opt(colors=True).info("<cyan>  启动代理 (Ctrl+C 停止)</cyan>")
    logger.opt(colors=True).info(f"<cyan>{'═' * 60}</cyan>\n")

    process = None
    try:
        db_path, mock_db_path = resolve_db_paths()
        # 重启代理不清空历史流量，避免 WSS/接口分组在界面上「消失」。
        # 需要重新开始时用控制台的 Clear。

        # 通过环境变量告诉 addon 该用哪个库，再把真实模块路径交给 mitmdump。
        # 这段原本是写到 /tmp 的 200 行 f-string，既不能 import 也无法测试。
        addon_path = str(
            Path(__file__).resolve().parent.parent / "addon" / "traffic_addon.py"
        )
        os.environ["MITMPROXY_DB_PATH"] = str(db_path)
        os.environ["MITMPROXY_MOCK_DB_PATH"] = str(mock_db_path)
        # 控制服务在跑时弱网配置与 DB 同放 ~/.mitmscope/，否则用默认 /tmp。
        runtime = read_runtime()
        if runtime is not None and is_pid_alive(runtime.pid):
            from mitm_proxy_mcp.control.paths import throttle_json_path

            os.environ["MITMPROXY_THROTTLE_PATH"] = str(throttle_json_path())
        else:
            from mitm_proxy_mcp.core.throttle import get_default_path as throttle_default

            os.environ.setdefault("MITMPROXY_THROTTLE_PATH", str(throttle_default()))

        logger.opt(colors=True).info(f"    📂 流量保存: <dim>{db_path}</dim>")
        logger.info("")

        # Windows installs native .exe launchers. Run the same proxy entry
        # point in a child on every platform so cleanup survives a proxy crash.
        #
        # Windows 的启动器为原生 exe，不能交给 Python 解释器执行。
        # 各平台统一用子进程启动，代理异常退出时仍能恢复系统设置。
        cmd = [sys.executable, "-c", MITMDUMP_ENTRY, *mitmdump_args(args.port, addon_path)]
        process = subprocess.Popen(
            cmd,
            stdout=sys.stdout,
            stderr=sys.stderr,
            env=os.environ.copy(),
        )

        if args.setup_proxy:
            from ..tools.proxy_tools import _find_proxy_process_by_port

            # Never point desktop apps at a port before its listener is ready.
            #
            # 旧版先改系统设置再启动代理，启动失败时会导致本机断网。
            deadline = time.monotonic() + 10
            while process.poll() is None and time.monotonic() < deadline:
                if _find_proxy_process_by_port(args.port) == process.pid:
                    system_proxy.enable(args.port, process.pid)
                    break
                time.sleep(0.2)
            else:
                raise system_proxy.ProxyError("未确认代理监听，未修改系统代理")
        process.wait()

    except KeyboardInterrupt:
        pass
    finally:
        shutdown_proxy(process, args.port)


if __name__ == "__main__":
    main()
