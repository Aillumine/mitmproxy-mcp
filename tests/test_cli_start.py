"""mitmproxy-start 与控制服务共享数据库路径的测试。"""

import os
from pathlib import Path

from mitm_proxy_mcp.cli.start import resolve_db_paths
from mitm_proxy_mcp.control.runtime import RuntimeInfo, write_runtime


def _runtime(pid: int, tmp_path: Path) -> RuntimeInfo:
    return RuntimeInfo(
        version=1,
        pid=pid,
        base_url="http://127.0.0.1:18765",
        token="secret",
        traffic_db=str(tmp_path / "control-traffic.db"),
        mock_db=str(tmp_path / "control-mock.db"),
        proxy_port=8888,
        capture_target="mac",
        started_at="2026-08-06T00:00:00Z",
    )


def test_uses_running_control_service_databases(monkeypatch, tmp_path):
    """控制服务在跑时，启动脚本复用它的 traffic/mock 数据库。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("MITMPROXY_DB_PATH", raising=False)
    monkeypatch.delenv("MITMPROXY_MOCK_DB_PATH", raising=False)
    write_runtime(_runtime(os.getpid(), tmp_path))

    traffic_db, mock_db = resolve_db_paths()

    assert traffic_db == tmp_path / "control-traffic.db"
    assert mock_db == tmp_path / "control-mock.db"


def test_falls_back_when_runtime_process_is_dead(monkeypatch, tmp_path):
    """runtime.json 属于已退出的进程时回退到默认路径。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MITMPROXY_DB_PATH", str(tmp_path / "default-traffic.db"))
    monkeypatch.setenv("MITMPROXY_MOCK_DB_PATH", str(tmp_path / "default-mock.db"))
    write_runtime(_runtime(999_999_999, tmp_path))

    traffic_db, mock_db = resolve_db_paths()

    assert traffic_db == tmp_path / "default-traffic.db"
    assert mock_db == tmp_path / "default-mock.db"


def test_falls_back_without_runtime_file(monkeypatch, tmp_path):
    """没有 runtime.json 时使用默认路径。"""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("MITMPROXY_DB_PATH", str(tmp_path / "default-traffic.db"))
    monkeypatch.setenv("MITMPROXY_MOCK_DB_PATH", str(tmp_path / "default-mock.db"))

    traffic_db, mock_db = resolve_db_paths()

    assert traffic_db == tmp_path / "default-traffic.db"
    assert mock_db == tmp_path / "default-mock.db"


def test_mitmdump_args_stream_large_bodies():
    from mitm_proxy_mcp.cli.start import mitmdump_args

    args = mitmdump_args(8888, "/tmp/addon.py")
    assert "stream_large_bodies=1m" in args
    assert "ssl_insecure=true" in args
    assert "-p" in args
    assert "8888" in args


def test_sigterm_runs_the_shutdown_path():
    """SIGTERM 必须抛 KeyboardInterrupt，否则 proxy_stop 会跳过退出清理。"""
    import os
    import signal

    from mitm_proxy_mcp.cli.start import install_sigterm_as_interrupt

    previous = signal.getsignal(signal.SIGTERM)
    try:
        install_sigterm_as_interrupt()
        cleaned = False
        try:
            os.kill(os.getpid(), signal.SIGTERM)
            # 信号在字节码边界交付，给解释器一次执行机会。
            for _ in range(1000):
                pass
        except KeyboardInterrupt:
            cleaned = True
        assert cleaned, "SIGTERM 没有触发 KeyboardInterrupt，退出清理不会执行"
    finally:
        signal.signal(signal.SIGTERM, previous)


def test_shutdown_restores_runtime_toggle_on_any_exit(monkeypatch):
    from unittest.mock import Mock

    from mitm_proxy_mcp.cli import start

    process = Mock(pid=1234)
    process.poll.return_value = 1
    disable = Mock()
    monkeypatch.setattr(start.system_proxy, "disable", disable)
    monkeypatch.setattr(start, "check_port_available", lambda _port: True)
    start.shutdown_proxy(process, 8888)
    disable.assert_called_once_with(pid=1234)
    start.shutdown_proxy(None, 8888)
    disable.assert_called_once()
