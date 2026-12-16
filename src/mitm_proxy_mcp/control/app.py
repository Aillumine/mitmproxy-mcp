"""本地控制服务的 FastAPI 应用。"""

from __future__ import annotations

import os
from collections.abc import Awaitable, Callable
from dataclasses import asdict
from typing import Any

from fastapi import (
    Body,
    Cookie,
    Depends,
    FastAPI,
    HTTPException,
    Request,
    Response,
    status,
)
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles

from mitm_proxy_mcp.android.device_names import device_names
from mitm_proxy_mcp.control import system_proxy, webui_dir
from mitm_proxy_mcp.control.capture_context import get_capture_target
from mitm_proxy_mcp.control.dispatch import (
    UnknownToolError,
    list_tool_names,
)
from mitm_proxy_mcp.control.dispatch import (
    invoke_tool as default_invoke_tool,
)
from mitm_proxy_mcp.control.proxy_addresses import (
    AddressPreference,
    address_state,
    save_preference,
)
from mitm_proxy_mcp.control.runtime import (
    RuntimeInfo,
)
from mitm_proxy_mcp.control.runtime import (
    read_runtime as default_read_runtime,
)
from mitm_proxy_mcp.control.traffic_filter import (
    TrafficFilter,
    read_filter,
    write_filter,
)
from mitm_proxy_mcp.core.sqlite_store import SQLiteTrafficStore
from mitm_proxy_mcp.tools.proxy_tools import proxy_status

ToolInvoker = Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]]
RuntimeReader = Callable[[], RuntimeInfo | None]
ToolLister = Callable[[], list[str]]
ProxyStatus = Callable[[], dict[str, Any]]
CaptureTargetGetter = Callable[[], str]
ListenIpGetter = Callable[[], str]

LOOPBACK_HOSTS = {"127.0.0.1", "::1", "testclient"}
COOKIE_NAME = "mitm_ui"


def default_listen_ip() -> str:
    # Recompute device reachability instead of caching the default route's IP.
    #
    # 不再永久缓存默认出口 IP，每次跟随网卡偏好和当前 DHCP 地址。
    try:
        return address_state()["host"] or "127.0.0.1"
    except (OSError, ValueError):
        return "127.0.0.1"


def _client_host(request: Request) -> str:
    return (request.client.host if request.client else "") or ""


def _error_message(error: Exception) -> str:
    """把工具异常转成可读的错误信息。"""
    if isinstance(error, KeyError):
        return f"missing required argument: {error.args[0]}"
    return str(error) or error.__class__.__name__


def create_app(
    token: str,
    *,
    get_capture_target: CaptureTargetGetter = get_capture_target,
    invoke_tool: ToolInvoker = default_invoke_tool,
    list_tools: ToolLister = list_tool_names,
    proxy_status: ProxyStatus = proxy_status,
    read_runtime: RuntimeReader = default_read_runtime,
    get_listen_ip: ListenIpGetter = default_listen_ip,
) -> FastAPI:
    """创建使用 Bearer token 认证的本地控制服务。"""
    security = HTTPBearer(auto_error=False)

    def require_token(
        request: Request,
        credentials: HTTPAuthorizationCredentials | None = Depends(security),
        mitm_ui: str | None = Cookie(default=None),
    ) -> None:
        presented = None
        if credentials is not None and credentials.scheme.lower() == "bearer":
            presented = credentials.credentials
        elif mitm_ui:
            presented = mitm_ui
        if presented != token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="invalid bearer token",
            )

    app = FastAPI(
        title="mitmproxy-control",
        version="1.0.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )

    @app.post("/v1/ui/session")
    def ui_session(request: Request, response: Response) -> dict[str, bool]:
        if _client_host(request) not in LOOPBACK_HOSTS:
            raise HTTPException(status_code=403, detail="loopback only")
        response.set_cookie(
            COOKIE_NAME,
            token,
            httponly=True,
            samesite="strict",
            path="/",
            max_age=86400,
            secure=False,
        )
        return {"ok": True}

    @app.put("/v1/ui/system-proxy", dependencies=[Depends(require_token)])
    def set_system_proxy(
        request: Request, enabled: bool = Body(embed=True, strict=True)
    ) -> dict:
        # Never accept a destination from the browser. Only attach the OS to
        # the verified local listener, and keep recovery available in device mode.
        #
        # 系统代理只允许指向后端确认的本地监听端口，网页不能指定地址。
        # 真机模式禁止开启，但仍允许恢复先前的系统设置。
        if _client_host(request) not in LOOPBACK_HOSTS:
            raise HTTPException(403, "仅本机可以设置系统代理")
        try:
            if enabled:
                if get_capture_target() == "device":
                    raise HTTPException(409, "真机模式下不能开启系统代理")
                info = proxy_status()
                if not (info.get("running") and info.get("pid") and info.get("port")):
                    raise HTTPException(409, "请先启动抓包代理")
                system_proxy.enable(info["port"], info["pid"])
            else:
                system_proxy.disable()
            return system_proxy.status()
        except system_proxy.ProxyError as exc:
            raise HTTPException(409, str(exc)) from exc
        except (OSError, ValueError) as exc:
            raise HTTPException(500, "系统代理切换失败，请检查网络设置和权限") from exc

    @app.delete("/v1/ui/traffic", dependencies=[Depends(require_token)])
    def clear_visible_traffic() -> dict:
        count = SQLiteTrafficStore().clear(visible_only=True)
        return {"success": True, "cleared_count": count}

    @app.get("/v1/ui/devices", dependencies=[Depends(require_token)])
    def devices(response: Response) -> dict[str, Any]:
        # A page reload and each poll need the current open sockets.
        #
        # 页面刷新和轮询都要读取当下的活动连接，避免浏览器复用旧设备列表。
        response.headers["Cache-Control"] = "no-store"
        return {"devices": SQLiteTrafficStore().devices()}

    @app.delete("/v1/ui/devices/{client_ip}/traffic", dependencies=[Depends(require_token)])
    def clear_device_traffic(client_ip: str) -> dict[str, Any]:
        # A separate route keeps scoped deletes from becoming global clears on older servers.
        #
        # 设备清理使用独立路由，避免旧版服务忽略参数而执行全量清理。
        count = SQLiteTrafficStore().clear_device_traffic(client_ip)
        return {"success": True, "cleared_count": count}

    @app.delete("/v1/ui/devices/{client_ip}", dependencies=[Depends(require_token)])
    def remove_device(client_ip: str) -> dict[str, Any]:
        count = SQLiteTrafficStore().remove_device(client_ip)
        return {"success": True, "cleared_count": count}

    @app.get("/v1/ui/device-names", dependencies=[Depends(require_token)])
    async def names() -> dict[str, str]:
        return await device_names()

    @app.get("/v1/ui/traffic-filter", dependencies=[Depends(require_token)])
    def traffic_filter() -> dict[str, Any]:
        try:
            value = read_filter()
            return {"filter": value.model_dump() if value is not None else None}
        except (OSError, ValueError) as error:
            raise HTTPException(500, "无法读取过滤规则，原文件已保留") from error

    @app.put("/v1/ui/traffic-filter", dependencies=[Depends(require_token)])
    def save_traffic_filter(value: TrafficFilter) -> dict[str, Any]:
        try:
            write_filter(value)
            return {"filter": value.model_dump()}
        except OSError as error:
            raise HTTPException(500, "过滤规则保存失败，请重试") from error

    @app.get("/v1/ui/proxy-address", dependencies=[Depends(require_token)])
    def proxy_address() -> dict[str, Any]:
        try:
            return address_state()
        except (OSError, ValueError) as error:
            raise HTTPException(500, "无法读取网卡偏好，原文件已保留") from error

    @app.put("/v1/ui/proxy-address", dependencies=[Depends(require_token)])
    def select_proxy_address(value: AddressPreference) -> dict[str, Any]:
        current = proxy_address()
        if value.interface is not None and not any(
            item["interface"] == value.interface for item in current["addresses"]
        ):
            raise HTTPException(400, "网卡已断开，请刷新后重新选择")
        try:
            save_preference(value)
        except OSError as error:
            raise HTTPException(500, "连接地址偏好保存失败，请重试") from error
        return proxy_address()

    @app.get("/v1/health", dependencies=[Depends(require_token)])
    def health() -> dict[str, Any]:
        info = proxy_status()
        return {
            "ok": True,
            "version": "1.0.0",
            "proxy_running": bool(info.get("running", False)),
            "proxy_port": info.get("port"),
            "system_proxy": system_proxy.status(),
            "pid": os.getpid(),
            "proxy_host": get_listen_ip(),
        }

    @app.get("/v1/runtime", dependencies=[Depends(require_token)])
    def runtime() -> dict[str, Any]:
        info = read_runtime()
        if info is None:
            return {"capture_target": get_capture_target()}
        data = asdict(info)
        data.pop("token", None)
        # 进程内的抓包目标才是权威值，runtime.json 可能落后于最近一次切换。
        data["capture_target"] = get_capture_target()
        return data

    @app.get("/v1/tools", dependencies=[Depends(require_token)])
    def tools() -> dict[str, list[str]]:
        return {"tools": list_tools()}

    @app.get("/v1/events", dependencies=[Depends(require_token)])
    def events() -> None:
        raise HTTPException(
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
            detail="events are not implemented",
        )

    @app.post(
        "/v1/tools/{tool_name}",
        dependencies=[Depends(require_token)],
        response_model=None,
    )
    async def call_tool(
        tool_name: str, arguments: dict[str, Any] = Body(default_factory=dict)
    ) -> dict[str, Any] | JSONResponse:
        try:
            return await invoke_tool(tool_name, arguments)
        except UnknownToolError as error:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail=f"unknown tool: {tool_name}",
            ) from error
        except Exception as error:
            return JSONResponse(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                content={"success": False, "message": _error_message(error)},
            )

    ui = webui_dir.webui_path()
    if ui is None:

        @app.get("/")
        def no_ui() -> PlainTextResponse:
            return PlainTextResponse(
                "Web UI not built. In repo: cd web && npm install && npm run build",
                status_code=503,
            )
    else:

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(ui / "index.html")

        assets = ui / "assets"
        if assets.is_dir():
            app.mount("/assets", StaticFiles(directory=assets), name="assets")

        @app.get("/{path:path}", response_model=None)
        def spa(path: str) -> FileResponse | PlainTextResponse:
            if path.startswith("v1/") or path in {"docs", "redoc", "openapi.json"}:
                return PlainTextResponse("not found", status_code=404)
            return FileResponse(ui / "index.html")

    return app
