import os
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi.testclient import TestClient

from mitm_proxy_mcp.control import system_proxy as proxy
from mitm_proxy_mcp.control.app import create_app
from mitm_proxy_mcp.control.system_proxy import _windows_write as _write_registry


@pytest.fixture(autouse=True)
def isolated(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("MITMPROXY_DB_PATH", str(tmp_path / "test.db"))
    monkeypatch.setattr(proxy, "PLATFORM", "macOS")
    monkeypatch.setattr(
        proxy,
        "_listener_started",
        lambda port, pid: proxy.psutil.Process(pid).create_time(),
    )
    monkeypatch.setattr(proxy, "_mac_command", Mock(side_effect=AssertionError))
    monkeypatch.setattr(proxy, "_windows_write", Mock(side_effect=AssertionError))


@pytest.fixture
def mac(monkeypatch):
    previous = {
        "webproxy": dict(host="proxy.test", port=1234, enabled=True),
        "securewebproxy": dict(host="127.0.0.1", port=7897, enabled=False),
    }
    settings = previous.copy()
    monkeypatch.setattr(proxy, "_mac_service", lambda: "USB LAN")
    monkeypatch.setattr(proxy, "_mac_command", lambda *args: "Enabled: No")
    monkeypatch.setattr(proxy, "_mac_read", lambda service, p: settings[p])
    monkeypatch.setattr(
        proxy, "_mac_write", lambda service, p, c: settings.update({p: c})
    )
    return previous, settings


def test_uses_primary_service_and_reads_disabled_endpoint(monkeypatch):
    run = Mock(
        side_effect=[
            "  PrimaryService : abc-def\n",
            "  UserDefinedName : USB 10/100/1000 LAN\n",
            "Enabled: No\nServer: 127.0.0.1\nPort: 7897\n"
            "Authenticated Proxy Enabled: 0\n",
        ]
    )
    monkeypatch.setattr(proxy, "_mac_command", run)
    service = proxy._mac_service()
    assert service == "USB 10/100/1000 LAN"
    assert proxy._mac_read(service, "webproxy") == dict(
        enabled=False, host="127.0.0.1", port=7897
    )


def test_control_auth_target_restart_and_restore(mac):
    previous, settings = mac
    pid = os.getpid()
    target = "mac"
    listener = dict(running=True, pid=pid, port=9234)
    app = create_app(
        "secret",
        proxy_status=lambda: listener,
        get_capture_target=lambda: target,
        get_listen_ip=lambda: "localhost",
    )
    client = TestClient(app)
    url = "/v1/ui/system-proxy"
    assert client.put(url, json={"enabled": True}).status_code == 401
    client.headers["Authorization"] = "Bearer secret"
    assert client.put(url, json={"enabled": "false"}).status_code == 422
    target = "device"
    assert client.put(url, json={"enabled": True}).status_code == 409
    target = "mac"
    listener["running"] = False
    assert client.put(url, json={"enabled": True}).status_code == 409
    assert settings == previous
    listener["running"] = True
    assert client.put(url, json={"enabled": True, "port": 1}).json()["enabled"]
    assert all(
        entry == dict(enabled=True, host="127.0.0.1", port=9234)
        for entry in settings.values()
    )
    assert proxy.capture_enabled(listener=True)
    proxy.disable(pid=pid + 1)
    assert client.get("/v1/health").json()["system_proxy"]["enabled"]
    target = "device"
    assert not client.put(url, json={"enabled": False}).json()["enabled"]
    assert not proxy.capture_enabled()
    assert previous == settings


def test_disabled_service_preserves_later_user_change(mac):
    previous, settings = mac
    proxy.enable(8888, os.getpid())
    settings["securewebproxy"] = dict(enabled=True, host="other", port=7000)
    proxy.disable()
    assert settings["webproxy"] == previous["webproxy"]
    assert settings["securewebproxy"]["host"] == "other"


def test_partial_enable_rolls_back_and_keeps_recovery_after_failure(mac, monkeypatch):
    previous, settings = mac
    write = proxy._mac_write

    def fail(service, protocol, config):
        if protocol == "securewebproxy" or config["port"] == 1234:
            raise proxy.ProxyError("access denied")
        write(service, protocol, config)

    monkeypatch.setattr(proxy, "_mac_write", fail)
    with pytest.raises(proxy.ProxyError):
        proxy.enable(8888, os.getpid())
    assert not proxy.capture_enabled()
    assert proxy.status()["needs_restore"]
    monkeypatch.setattr(proxy, "_mac_write", write)
    proxy.disable()
    assert previous == settings
    assert not proxy.status()["needs_restore"]


def test_windows_restores_previous_values(monkeypatch):
    monkeypatch.setattr(proxy, "PLATFORM", "Windows")
    current = dict(server="http=proxy.test:1234", enabled=0)
    previous = current.copy()
    monkeypatch.setattr(proxy, "_windows_read", current.copy)
    monkeypatch.setattr(proxy, "_windows_write", current.update)
    proxy.enable(9898, os.getpid())
    assert current == dict(server="127.0.0.1:9898", enabled=1)
    assert proxy.status()["platform"] == "Windows"
    monkeypatch.setattr(proxy, "_live", lambda _: False)
    assert not proxy.capture_enabled()
    assert proxy.status()["needs_restore"]
    proxy.disable()
    assert current == previous


def test_adb_reverse_requires_matching_socket(monkeypatch):
    from mitm_proxy_mcp.core import traffic_source

    client = SimpleNamespace(
        peername=("127.0.0.1", 55665), sockname=("127.0.0.1", 8888)
    )
    process = Mock()
    process.net_connections.return_value = [
        SimpleNamespace(laddr=client.peername, raddr=client.sockname)
    ]
    monkeypatch.setattr(traffic_source, "_adb_processes", lambda _: (process,))
    assert traffic_source.is_adb_forward(client)
    client.peername = ("127.0.0.1", 55666)
    assert not traffic_source.is_adb_forward(client)


def test_windows_registry_round_trip_without_existing_settings(monkeypatch):
    import ctypes
    import sys
    from unittest.mock import MagicMock

    from mitm_proxy_mcp.control.system_proxy import _windows_read

    registry = {"ProxyOverride": "localhost"}

    def query(key, name):
        if name not in registry:
            raise FileNotFoundError
        return registry[name], None

    module = MagicMock()
    module.QueryValueEx.side_effect = query
    module.SetValueEx.side_effect = (
        lambda key, name, unused, kind, value: registry.update({name: value})
    )
    module.DeleteValue.side_effect = lambda key, name: registry.pop(name)
    notify = Mock(return_value=True)
    monkeypatch.setitem(sys.modules, "winreg", module)
    monkeypatch.setattr(
        ctypes,
        "windll",
        SimpleNamespace(wininet=SimpleNamespace(InternetSetOptionW=notify)),
        raising=False,
    )
    previous = _windows_read()
    assert previous == {"server": None, "enabled": None}
    _write_registry(dict(server="127.0.0.1:9999", enabled=1))
    assert _windows_read() == dict(server="127.0.0.1:9999", enabled=1)
    _write_registry(previous)
    assert registry == {"ProxyOverride": "localhost"}
    assert [call.args[1] for call in notify.call_args_list] == [39, 37, 39, 37]
