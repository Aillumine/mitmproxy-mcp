import json
from unittest.mock import AsyncMock

import httpx
import pytest

from mitm_proxy_mcp.control import paths
from mitm_proxy_mcp.control.runtime import RuntimeInfo


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    monkeypatch.setenv("HOME", str(tmp_path))
    from mitm_proxy_mcp.control import desktop

    monkeypatch.setattr(desktop, "resolve_backend", AsyncMock(return_value=None))
    return desktop


@pytest.mark.asyncio
async def test_directory_switch_keeps_private_state_and_history(desktop, tmp_path):
    previous = paths.ensure_mitmscope_dir()
    original = previous / "traffic.db"
    original.write_text("old")
    target = tmp_path / "Test 项目"
    target.mkdir()
    target.chmod(0o755)
    state = await desktop.run("directory", target)
    assert state["directory"] == str(target)
    assert paths.traffic_db_path() == target / "traffic.db"
    assert paths.mock_db_path() == target / "mock.db"
    assert paths.runtime_json_path().parent == previous
    assert original.read_text() == "old"
    assert target.stat().st_mode & 0o777 == 0o755
    with pytest.raises(ValueError):
        await desktop.run("directory", original)
    conflict = tmp_path / "conflict"
    conflict.mkdir()
    collision = conflict / "mock.db"
    collision.write_bytes(b"not a database")
    with pytest.raises(ValueError):
        await desktop.run("directory", conflict)
    assert collision.read_bytes() == b"not a database"
    assert paths.traffic_db_path() == target / "traffic.db"
    await desktop.run("reset")
    assert paths.traffic_db_path() == original


@pytest.mark.asyncio
async def test_existing_service_is_reused_and_never_reconfigured(
    desktop, tmp_path, monkeypatch
):
    client = AsyncMock()
    client.base_url = "http://127.0.0.1:18765"
    client.call_tool.return_value = {"running": True}
    desktop.resolve_backend.return_value = client
    runtime = RuntimeInfo(
        1,
        1,
        client.base_url,
        "fixture-control-secret",
        str(tmp_path / "traffic.db"),
        str(tmp_path / "mock.db"),
        8888,
        "device",
        "today",
    )
    monkeypatch.setattr(desktop, "read_runtime", lambda: runtime)
    state = await desktop.run("startup")
    assert state["running"] and state["activeDirectory"] == str(tmp_path)
    assert "fixture-control-secret" not in json.dumps(state)
    assert [call.args[0] for call in client.call_tool.await_args_list] == [
        "proxy_status"
    ]
    await desktop.run("disable")
    desktop.resolve_backend.reset_mock()
    assert not (await desktop.run("startup"))["autoStart"]
    desktop.resolve_backend.assert_not_called()


@pytest.mark.asyncio
async def test_start_is_headless_and_does_not_change_system_proxy(
    desktop, tmp_path, monkeypatch
):
    client = AsyncMock()
    client.base_url = "http://127.0.0.1:18765"
    client.call_tool.side_effect = [
        {"running": False},
        {"success": True},
        {"running": True},
    ]
    desktop.resolve_backend.return_value = client
    runtime = RuntimeInfo(
        1,
        1,
        client.base_url,
        "fixture-control-secret",
        str(paths.traffic_db_path()),
        str(paths.mock_db_path()),
        8888,
        "device",
        "today",
    )
    monkeypatch.setattr(desktop, "read_runtime", lambda: runtime)
    assert (await desktop.run("start"))["running"]
    assert client.call_tool.await_args_list[1].args == (
        "proxy_start",
        {"port": 8888, "setup_proxy": False, "open_ui": False},
    )


@pytest.mark.asyncio
async def test_unavailable_service_can_still_disable_auto_start(desktop):
    desktop.resolve_backend.side_effect = httpx.ConnectError("down")
    state = await desktop.run("disable")
    assert not state["autoStart"] and not state["running"]
    assert state["url"] is None
    assert state["error"] == "unavailable"
    desktop.resolve_backend.side_effect = httpx.ReadTimeout("private detail")
    assert (await desktop.run("start"))["error"] == "timeout"


@pytest.mark.asyncio
async def test_open_console_does_not_start_capture_when_stopped(desktop, monkeypatch):
    await desktop.run("disable")
    client = AsyncMock()
    client.base_url = "http://127.0.0.1:20001"
    client.call_tool.return_value = {"running": False}
    desktop.resolve_backend.return_value = client
    runtime = RuntimeInfo(
        1,
        1,
        client.base_url,
        "fixture",
        str(paths.traffic_db_path()),
        str(paths.mock_db_path()),
        8888,
        "device",
        "today",
    )
    monkeypatch.setattr(desktop, "read_runtime", lambda: runtime)
    state = await desktop.run("console")
    desktop.resolve_backend.assert_awaited_with(launch=True)
    client.call_tool.assert_awaited_once_with("proxy_status", {})
    assert state["url"] == client.base_url
    assert not state["running"] and not state["autoStart"]


async def test_apply_folder_reopens_controller_and_preserves_capture(
    desktop, tmp_path, monkeypatch
):
    from dataclasses import replace

    folder = tmp_path / "new"
    folder.mkdir()
    await desktop.run("directory", folder)
    client = AsyncMock()
    client.base_url = "http://127.0.0.1:18765"
    client.call_tool.side_effect = [
        {"running": True},
        {"running": False},
        {"success": True},
        {"running": True},
    ]
    runtime = RuntimeInfo(
        1,
        1,
        client.base_url,
        "secret",
        str(tmp_path / "traffic.db"),
        str(tmp_path / "mock.db"),
        8888,
        "device",
        "today",
    )
    current = runtime

    async def restart():
        nonlocal current
        current = replace(runtime, token="new", traffic_db=str(folder / "traffic.db"))

    client.apply_directory.side_effect = restart
    desktop.resolve_backend.return_value = client
    monkeypatch.setattr(desktop, "read_runtime", lambda: current)
    state = await desktop.run("apply")
    assert state["activeDirectory"] == str(folder)
    assert state["running"]
    assert client.call_tool.await_args_list[2].args[1]["setup_proxy"] is False
    client.call_tool.side_effect = [{"running": False}]
    assert not (await desktop.run("apply"))["running"]
    client.apply_directory.assert_awaited_once()


async def test_apply_does_not_interrupt_a_different_proxy(
    desktop, tmp_path, monkeypatch
):
    client = AsyncMock()
    client.base_url = "http://127.0.0.1:18765"
    client.call_tool.return_value = {"running": True, "port": 8999}
    desktop.resolve_backend.return_value = client
    info = RuntimeInfo(
        1,
        1,
        client.base_url,
        "secret",
        str(tmp_path / "traffic.db"),
        str(tmp_path / "mock.db"),
        8888,
        "device",
        "today",
    )
    monkeypatch.setattr(desktop, "read_runtime", lambda: info)
    paths.ensure_mitmscope_dir()
    state = await desktop.run("apply")
    assert state["error"] == "manual" and state["running"]
    client.apply_directory.assert_not_awaited()
    client.call_tool.return_value = {"running": False}
    client.apply_directory.side_effect = httpx.HTTPStatusError(
        "legacy",
        request=httpx.Request("POST", client.base_url),
        response=httpx.Response(405),
    )
    assert (await desktop.run("apply"))["error"] == "manual"
