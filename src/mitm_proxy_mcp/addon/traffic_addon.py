import asyncio
import json
import os
import re
import sqlite3
import time
import zlib
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import urlparse

from mitmproxy import ctx, http
from mitmproxy.net import encoding as net_encoding

from mitm_proxy_mcp.addon.ws_faults import FaultSession, FaultTransport
from mitm_proxy_mcp.addon.ws_server import MockWebSocketServer, socketio_error
from mitm_proxy_mcp.control import system_proxy
from mitm_proxy_mcp.control.runtime import is_pid_alive
from mitm_proxy_mcp.core.device_connections import (
    init_device_schema,
    reported_device_name,
)
from mitm_proxy_mcp.core.throttle import (
    ThrottleConfig,
    host_matches,
    is_keepalive_frame,
    latency_seconds,
    read_config,
    seconds_for_bytes,
)
from mitm_proxy_mcp.core.traffic_source import ADB, COMPUTER, device_key, is_adb_forward

# Paths come from the environment so this module stays importable — and
# therefore testable — instead of being generated as an f-string at runtime.
#
# 路径改从环境变量读取，这样本模块可以被 import（因而可测），
# 而不是运行时用 f-string 拼出来。
DB_PATH = os.environ.get("MITMPROXY_DB_PATH", "/tmp/mitmproxy-traffic.db")
MOCK_DB_PATH = os.environ.get("MITMPROXY_MOCK_DB_PATH", "/tmp/mitmproxy-mock.db")
THROTTLE_PATH = os.environ.get("MITMPROXY_THROTTLE_PATH", "/tmp/mitmproxy-throttle.json")
CAPTURE_BODY_LIMIT = 1_048_576
_BINARY_MIME_PREFIXES = ("image/", "video/", "audio/", "font/")
_BINARY_MIMES = {"application/octet-stream", "application/wasm"}

# The addon writes straight to sqlite instead of going through SQLiteTrafficStore,
# so it never inherited that store's row cap and the file grew without bound.
#
# addon 直接写 sqlite，没走 SQLiteTrafficStore，因此一直没有它的行数上限，
# 库文件会无限增长。
MAX_TRAFFIC_ROWS = max(int(os.environ.get("MITMPROXY_MAX_ROWS") or 2000), 100)
PRUNE_EVERY = 200

_connection_sources: dict[str, str] = {}

_traffic_conn: sqlite3.Connection | None = None
_mock_cache: dict = {"mtime": None, "rules": None}
_ws_server = MockWebSocketServer()
_ws_fault_sessions: dict = {}

_throttle_cache: dict = {"mtime": None, "config": ThrottleConfig()}


def _get_traffic_conn() -> sqlite3.Connection:
    global _traffic_conn
    if _traffic_conn is None:
        _traffic_conn = sqlite3.connect(DB_PATH, timeout=10)
        _traffic_conn.execute("PRAGMA journal_mode=WAL")
        _traffic_conn.execute("PRAGMA synchronous=NORMAL")
    return _traffic_conn


def init_db():
    conn = _get_traffic_conn()
    conn.execute("""
        CREATE TABLE IF NOT EXISTS traffic (
            id TEXT PRIMARY KEY,
            timestamp REAL NOT NULL,
            method TEXT NOT NULL,
            url TEXT NOT NULL,
            domain TEXT NOT NULL,
            status INTEGER NOT NULL,
            resource_type TEXT NOT NULL,
            size INTEGER NOT NULL,
            time_ms REAL NOT NULL,
            request_headers TEXT,
            request_body BLOB,
            request_body_size INTEGER DEFAULT 0,
            response_headers TEXT,
            response_body BLOB,
            timing TEXT,
            error TEXT,
            client_port INTEGER,
            package TEXT
        )
    """)
    # Same migration as core/sqlite_store.py — the addon runs in its own process
    # and opens the DB first, so it must be able to upgrade an old file too.
    #
    # 与 core/sqlite_store.py 同样的迁移——addon 是独立进程且先打开数据库，
    # 所以它也必须能升级老文件。
    existing = {row[1] for row in conn.execute("PRAGMA table_info(traffic)")}
    for name, sql_type in (("client_ip", "TEXT"), ("client_port", "INTEGER"), ("package", "TEXT")):
        if name not in existing:
            conn.execute(f"ALTER TABLE traffic ADD COLUMN {name} {sql_type}")
    # After the migration, or else an old DB has no client_port column yet. The
    # attribution sampler updates rows by client_port once a second, and whoever
    # creates the table first has to leave the index behind — here that is the
    # addon, which opens the DB before the control service does.
    #
    # 放在迁移之后，否则老库还没有 client_port 列。归属采样器每秒按 client_port
    # 更新一次，谁先建表谁就得把索引一起建上——这里是 addon，它比控制服务
    # 更早打开数据库。
    init_device_schema(conn)
    conn.execute("CREATE INDEX IF NOT EXISTS idx_client_port ON traffic(client_port)")
    conn.commit()


def _header_map(headers) -> dict[str, str]:
    if not headers:
        return {}
    try:
        return {str(key): str(value) for key, value in dict(headers).items()}
    except Exception:
        return {}


def _header_ci(headers: dict[str, str], name: str) -> str:
    want = name.lower()
    for key, value in headers.items():
        if key.lower() == want:
            return value
    return ""


def _clean_mime(content_type: str) -> str:
    return (content_type or "").split(";")[0].strip().lower()


def is_websocket_handshake(headers) -> bool:
    mapping = headers if isinstance(headers, dict) else _header_map(headers)
    return _header_ci(mapping, "upgrade").lower() == "websocket"


def declared_body_size(headers) -> int:
    mapping = headers if isinstance(headers, dict) else _header_map(headers)
    raw = _header_ci(mapping, "content-length")
    try:
        return max(int(raw), 0)
    except (TypeError, ValueError):
        return 0


def should_store_body(content_type: str, url: str, headers=None) -> bool:
    """JSON/文本/接口 body 入库；图片视频等二进制不入库。WebSocket 握手始终保留。"""
    mapping = headers if isinstance(headers, dict) else _header_map(headers or {})
    if is_websocket_handshake(mapping):
        return True
    mime = _clean_mime(content_type)
    if mime.startswith(_BINARY_MIME_PREFIXES) or mime in _BINARY_MIMES:
        return False
    resource = infer_resource_type(content_type, url)
    return resource not in ("Image", "Media", "Font")


def should_stream_body(content_type: str, url: str, headers=None) -> bool:
    """流式=边收边转发给客户端，不在代理里拼完整 body。WSS 握手绝不能 stream。"""
    mapping = headers if isinstance(headers, dict) else _header_map(headers or {})
    if is_websocket_handshake(mapping):
        return False
    return not should_store_body(content_type, url, mapping)


def websocket_url(url: str) -> str:
    """mitmproxy 把 WSS 记成 https://，列表分组需要还原成 wss://。"""
    if url.startswith("https://"):
        return "wss://" + url[len("https://") :]
    if url.startswith("http://"):
        return "ws://" + url[len("http://") :]
    return url

def infer_resource_type(mime_type: str, url: str) -> str:
    """推断资源类型"""
    if not mime_type:
        mime_type = ""
    mime_lower = mime_type.split(";")[0].strip().lower()
    
    try:
        parsed = urlparse(url)
        ext = "." + parsed.path.rsplit(".", 1)[-1].lower() if "." in parsed.path else ""
    except:
        ext = ""
    
    if "text/html" in mime_lower or ext in (".html", ".htm"):
        return "Document"
    if "text/css" in mime_lower or ext == ".css":
        return "Stylesheet"
    if mime_lower.startswith("image/") or ext in (".jpg", ".jpeg", ".png", ".gif", ".svg", ".webp", ".ico"):
        return "Image"
    if "javascript" in mime_lower or ext in (".js", ".mjs"):
        return "Script"
    if mime_lower.startswith("video/") or mime_lower.startswith("audio/") or ext in (
        ".mp4", ".mp3", ".webm", ".ogg", ".wav", ".m4a", ".mov",
    ):
        return "Media"
    if "font" in mime_lower or ext in (".woff", ".woff2", ".ttf", ".otf"):
        return "Font"
    if "json" in mime_lower or "xml" in mime_lower or ext in (".json", ".xml"):
        return "XHR"
    if mime_lower.startswith("application/"):
        return "XHR"
    
    return "Other"


_HTML_START = re.compile(
    r"^(?:<!doctype\s+html|<!--|<html[\s>]|<[a-z][\w:.-]*(?:[\s/>]|$))",
    re.I,
)


def looks_like_html(raw) -> bool:
    """Content-Type 不是 text/html 时，仍把 HTML 片段归为 Document。"""
    if not raw:
        return False
    if isinstance(raw, bytes):
        text = raw[:512].decode("utf-8", errors="ignore")
    else:
        text = str(raw)[:512]
    text = text.lstrip("\ufeff \t\r\n")
    return bool(_HTML_START.match(text))

def match_url(url, pattern, match_type):
    """检查 URL 是否匹配 mock 规则"""
    if match_type == "exact":
        return url == pattern
    elif match_type == "regex":
        try:
            return bool(re.search(pattern, url))
        except re.error:
            return False
    else:  # contains
        if "*" in pattern:
            regex_pattern = re.escape(pattern).replace(r"\*", ".*")
            try:
                return bool(re.search(regex_pattern, url))
            except re.error:
                return False
        return pattern in url

def find_matching_mock(
    url, method, mock_type="http", *, content=None, from_client=False, all_matches=False
):
    """Match HTTP or WS rules by type, caching the database until it changes.

    按类型匹配 HTTP 或 WS 规则；数据库变化前复用缓存，避免逐帧查询数据库。
    """
    if not Path(MOCK_DB_PATH).exists():
        _mock_cache["mtime"] = None
        _mock_cache["rules"] = []
        return [] if all_matches else None
    try:
        mtime = Path(MOCK_DB_PATH).stat().st_mtime
        rules = _mock_cache.get("rules")
        if rules is None or _mock_cache.get("mtime") != mtime:
            conn = sqlite3.connect(MOCK_DB_PATH, timeout=5)
            conn.row_factory = sqlite3.Row
            rows = conn.execute(
                "SELECT * FROM mock_rules WHERE enabled = 1 ORDER BY updated_at DESC"
            ).fetchall()
            conn.close()
            rules = [dict(row) for row in rows]
            _mock_cache["mtime"] = mtime
            _mock_cache["rules"] = rules

        matches = []
        method_upper = (method or "").upper()
        for rule in rules:
            if (rule.get("mock_type") or "http") != mock_type:
                continue
            rule_method = rule.get("method") or ""
            if mock_type == "http" and rule_method and rule_method != method_upper:
                continue
            if match_url(url, rule["url_pattern"], rule.get("match_type") or "contains"):
                if mock_type != "http":
                    rule = dict(rule)
                    rule["ws_config"] = json.loads(rule.get("ws_config") or "{}")
                if mock_type == "ws_message":
                    config = rule["ws_config"]
                    direction = "client" if from_client else "server"
                    if config.get("direction", "server") not in (direction, "both"):
                        continue
                    if not match_url(content, config.get("message_pattern", ""),
                                     config.get("message_match_type", "contains")):
                        continue
                if not all_matches:
                    return rule
                matches.append(rule)
        return matches if all_matches else None
    except Exception as e:
        print(f"[Mock] Error reading rules: {e}")
        return [] if all_matches else None

def increment_mock_hit(rule_id):
    """递增 mock 命中计数"""
    try:
        conn = sqlite3.connect(MOCK_DB_PATH, timeout=5)
        conn.execute(
            "UPDATE mock_rules SET hit_count = hit_count + 1 WHERE id = ?",
            (rule_id,)
        )
        conn.commit()
        conn.close()
    except Exception:
        pass


def get_throttle_config() -> ThrottleConfig:
    """按 throttle.json mtime 缓存弱网配置，切换档位后无需重启代理。"""
    path = Path(THROTTLE_PATH)
    if not path.exists():
        _throttle_cache["mtime"] = None
        _throttle_cache["config"] = ThrottleConfig()
        return _throttle_cache["config"]
    try:
        mtime = path.stat().st_mtime
        cached = _throttle_cache.get("config")
        if cached is None or _throttle_cache.get("mtime") != mtime:
            config = read_config(path)
            _throttle_cache["mtime"] = mtime
            _throttle_cache["config"] = config
            return config
        return cached
    except Exception:
        return ThrottleConfig()


def client_ip(flow) -> str:
    """Peer address of the client that opened this flow, "" when unavailable.

    发起这条流的客户端地址；取不到时返回空串。
    """
    conn = getattr(flow, "client_conn", None)
    peername = getattr(conn, "peername", None)
    if not peername:
        return ""
    try:
        host = peername[0]
    except (TypeError, IndexError):
        return ""
    if isinstance(host, bytes):
        host = host.decode("utf-8", "ignore")
    return str(host or "")


def client_port(flow) -> int | None:
    """Source port of the client connection, None when unavailable.

    This is the join key for per-package attribution: the same number shows up in
    the device's /proc/net/tcp as that app's local port.

    发起这条流的客户端源端口，取不到时返回 None。

    它是按应用归属的关联键：同一个数字会出现在设备 /proc/net/tcp 里，
    作为那个应用的本地端口。
    """
    conn = getattr(flow, "client_conn", None)
    peername = getattr(conn, "peername", None)
    if not peername:
        return None
    try:
        port = peername[1]
    except (TypeError, IndexError):
        return None
    return int(port) if isinstance(port, int) else None


def _source(flow) -> str | None:
    client_id = getattr(getattr(flow, "client_conn", None), "id", None)
    return _connection_sources.get(client_id) or device_key(client_ip(flow) or None)


def _skip_recording(flow) -> bool:
    # Check the switch per response/frame, even on connections opened before
    # the toggle. Forwarding and deliberate mock rules remain independent.
    #
    # 旧版不区分电脑请求，现按响应和消息逐条检查开关，已建立的长连接也立即生效。
    # 关闭记录不阻断转发，也不改变用户配置的 Mock 行为。
    return _source(flow) == COMPUTER and not system_proxy.capture_enabled(listener=True)


def is_device_client(flow) -> bool:
    # Avoid throttling the host even when a local app uses a LAN address.
    #
    # 原先只排除回环地址，本机应用连到自身网卡时也不能被手机弱网规则限速。
    return _source(flow) not in (None, COMPUTER, ADB)


def target_host(flow) -> str:
    """Host this flow is aimed at, for CONNECT tunnels and bare SNI too.

    A CONNECT request carries no path, and a failed TLS handshake carries no
    request at all — both still have to be matched against the whitelist.

    这条流的目标域名，CONNECT 隧道和只有 SNI 的情况也能取到。
    CONNECT 请求没有路径，TLS 握手失败时连 request 都没有——两者一样要拿去
    和白名单比对。
    """
    request = getattr(flow, "request", None)
    host = getattr(request, "pretty_host", "") or getattr(request, "host", "") or ""
    if not host:
        host = getattr(getattr(flow, "client_conn", None), "sni", "") or ""
    if isinstance(host, bytes):
        host = host.decode("utf-8", "ignore")
    return str(host or "")


def throttle_applies(flow) -> ThrottleConfig | None:
    """当前档位对这条流生效时返回配置，否则 None。

    Throttling the phone's own system traffic backfires: measured on a real
    device, a 130s RTT on Android's captive-portal check made the OS escalate to
    an HTTPS probe, which certificate pinning then failed, so Android declared
    "no internet" and the app never even sent its request. Whitelisting the
    hosts under test keeps the pressure on the app instead of the platform.

    限速打在手机自己的系统流量上会适得其反：真机实测，Android 的联网检测吃到
    130s RTT 后会升级成 HTTPS 探测，再被证书绑定挡下，于是系统判定「无互联网」，
    App 的请求压根没发出去。把白名单限定在被测域名上，压力才落在应用而不是平台。
    """
    config = get_throttle_config()
    if not config.enabled or not is_device_client(flow):
        return None
    if not host_matches(target_host(flow), config.domains):
        return None
    return config


async def _sleep(seconds: float) -> None:
    """Yield to the event loop instead of blocking it.

    mitmproxy runs every flow on one asyncio loop, so a blocking time.sleep()
    here would freeze all other connections — including the Mac's own traffic
    that is explicitly not supposed to be throttled.

    让出事件循环而不是阻塞它。
    mitmproxy 所有流跑在同一个 asyncio 循环上，这里用阻塞的 time.sleep() 会冻住
    其他所有连接——包括明确不该被限速的 Mac 自身流量。
    """
    if seconds > 0:
        await asyncio.sleep(seconds)


def _is_websocket_upgrade(flow) -> bool:
    """True when this request is a WebSocket handshake.

    这条请求是不是 WebSocket 握手。
    """
    try:
        headers = _flow_headers(getattr(flow.request, "headers", {}) or {})
    except Exception:
        return False
    return is_websocket_handshake(headers)


async def _throttle_upload(flow) -> None:
    """弱网上行：先按带宽「传完」请求体，再叠 RTT 延迟。"""
    config = throttle_applies(flow)
    if config is None:
        return
    # A WebSocket upgrade is an HTTP request, so it used to pay the RTT like any
    # other — and socket.io gives the handshake only a few seconds, so any RTT
    # worth pressing a timeout with guarantees it never connects. Measured on a
    # real phone at 35s RTT: every handshake took 35.2–35.5s, socket.io retried
    # every ~25s forever, and the app failed sends with `network` instead of the
    # `timeout` we were trying to reproduce. Only the RTT is skipped; the
    # handshake's own bytes still pay bandwidth, which is negligible either way.
    #
    # WebSocket 的 upgrade 本身是个 HTTP 请求，所以原先和别的请求一样吃满 RTT——
    # 而 socket.io 给握手的超时只有几秒，任何大到能压出超时的 RTT 都必然让它连不上。
    # 真机在 35s RTT 下实测：每次握手耗时 35.2–35.5s，socket.io 每 ~25s 重连一次、
    # 永远连不上，App 报的是 `network` 而不是我们要复现的 `timeout`。这里只跳过
    # RTT，握手报文该走的带宽照走——反正它小到可以忽略。
    if not (config.keep_connection_alive and _is_websocket_upgrade(flow)):
        await _sleep(latency_seconds(config))
    # Only decode the request body once throttling is actually in play — doing it
    # unconditionally cost a full body decode on every single request.
    #
    # 只有真的要限速时才解码请求体——之前无条件解码，等于每个请求白跑一次解码。
    try:
        raw = flow.request.raw_content or flow.request.content
    except Exception:
        raw = None
    if raw:
        await _sleep(seconds_for_bytes(len(raw), config.upload_bps))


# Per-flow, per-direction release time of the last throttled WebSocket frame.
#
# 每条流、每个方向上一帧被限速的 WS 帧的放行时刻。
_WS_LAST_FRAME_KEY = "throttle_ws_last_frame"

# How long a direction must be silent before its next frame counts as a new
# round trip. It is one RTT, capped at a second: with the `stall` profile's 130s
# RTT an uncapped gate would swallow everything short of a two-minute silence —
# measured on a real phone, socket.io's 25s heartbeats sailed through untouched.
# A second is far above a streamed chunk's sub-millisecond spacing and far below
# any gap that means "the user did something new".
#
# 某个方向静默多久之后，下一帧才算作新一轮往返。取一个 RTT，但封顶 1 秒：
# `stall` 档位的 RTT 有 130s，不封顶的话除非静默两分钟否则什么都算同一突发——
# 真机实测过，socket.io 25s 的心跳就这样一路畅通。1 秒远大于流式 chunk 之间的
# 亚毫秒间隔，也远小于任何「用户又做了一次操作」的间隔。
_WS_BURST_IDLE_CAP = 1.0


async def _throttle_ws_frame(
    flow, config, payload: bytes, nbytes: int, from_client: bool
) -> None:
    """Pace one WebSocket frame: RTT on the first frame of a burst, then bandwidth.

    A real cellular link pays the round trip once per burst; the frames streaming
    out behind it are pipelined and only cost bandwidth. Charging every frame a
    full RTT would make the 2g profile physically fake, while charging none (the
    old behaviour) left socket.io traffic with no perceptible delay at all. So a
    frame pays the RTT only when its direction has been idle (see
    `_WS_BURST_IDLE_CAP`). The `stall` profile bites on the first frame of every
    burst: 130s in one go already outlasts every client receive timeout.

    给单个 WS 帧限速：突发的第一帧付一次 RTT，其余帧只受带宽限制。
    真实蜂窝链路里一次往返只在突发开始时付一次，后面流式吐出来的帧是管道化到达的，
    只受带宽限制。每帧都加满 RTT 会让 2g 档位失真；一帧都不加（旧行为）则让
    socket.io 流量几乎感知不到延迟。因此只有某个方向静默够久（见
    `_WS_BURST_IDLE_CAP`），下一帧才重新付这次往返。`stall` 档位在每轮突发的
    首帧就会咬住：一次 130s 已经超过客户端所有接收超时。
    """
    # Same reason the handshake skips the RTT: a frame that only builds or holds
    # the connection must not be what breaks it. Engine.IO's 25s heartbeat is
    # longer than any burst gate, so every ping would pay a full RTT and
    # socket.io would declare the connection dead; the open/connect frames that
    # follow the handshake are even less forgiving — measured on a real phone,
    # holding them back still produced `SocketIOException: timeout` even after
    # the HTTP upgrade itself came back in 226ms. Either way the failure lands
    # as a disconnect, which is the wrong one to reproduce. The cost is that a
    # dead link can no longer be simulated; `keep_connection_alive=False` buys
    # that back.
    #
    # 和握手跳过 RTT 是同一个理由：只负责建立 / 维持连接的帧，不该成为压垮连接的
    # 那一个。Engine.IO 的心跳间隔 25s 比任何突发阈值都长，每个 ping 都会付满一次
    # RTT，socket.io 随即判定连接死亡；握手之后的 open / connect 帧更不经等——真机
    # 实测，HTTP upgrade 已经 226ms 返回，光卡住这些帧照样刷
    # `SocketIOException: timeout`。两种情况压出来的都是断连，压错了故障形态。
    # 代价是不能再模拟链路彻底死亡；要那个行为就把 `keep_connection_alive` 关掉。
    if config.keep_connection_alive and is_keepalive_frame(payload):
        return
    rtt = latency_seconds(config)
    meta = getattr(flow, "metadata", None)
    marks = meta.setdefault(_WS_LAST_FRAME_KEY, {}) if isinstance(meta, dict) else {}
    key = "up" if from_client else "down"
    last = marks.get(key)
    idle_gate = min(rtt, _WS_BURST_IDLE_CAP)
    if rtt > 0 and (last is None or time.monotonic() - last >= idle_gate):
        await _sleep(rtt)
    bps = config.upload_bps if from_client else config.download_bps
    await _sleep(seconds_for_bytes(nbytes, bps))
    # Mark when this frame was released, not when it arrived: the delay we just
    # injected also delays the next frame's arrival, so measuring arrival-to-
    # arrival would count our own sleep as idle time and make every frame a new
    # burst. Measured on a real phone that turned 2g into a flat 300ms per frame
    # (40 frames took 13.1s instead of ~0.6s).
    #
    # 记的是这帧放行的时刻而不是到达时刻：我们刚注入的延迟同样会推迟下一帧的到达，
    # 用「到达到到达」量空闲，等于把自己的 sleep 算成空闲，于是每帧都成了新突发。
    # 真机实测过：那样会让 2g 变成每帧固定 300ms（40 帧跑了 13.1s，而不是 ~0.6s）。
    marks[key] = time.monotonic()


def _forwarded_size(flow) -> int:
    """转发给客户端的实际字节数（压缩后），限速按它计时。"""
    try:
        raw = flow.response.raw_content
    except Exception:
        raw = None
    if raw:
        return len(raw)
    return declared_body_size(_flow_headers(getattr(flow.response, "headers", {})))


async def _throttle_download(flow, nbytes: int | None = None) -> None:
    """弱网下行：body 已在代理内收齐，按带宽等待后再转发给客户端。"""
    config = throttle_applies(flow)
    if config is None:
        return
    # 体积在这里才算——限速关闭时不该为此多做任何事。
    if nbytes is None:
        nbytes = _forwarded_size(flow)
    if nbytes <= 0:
        return
    await _sleep(seconds_for_bytes(nbytes, config.download_bps))


def _make_tee_stream(flow) -> Callable[[bytes], bytes]:
    """Forward each chunk immediately while keeping a copy for the traffic table.

    Buffering a response end-to-end (the old behaviour for every JSON/HTML/SSE
    body) held the whole payload until the server finished — SSE and chunked
    APIs arrived in one burst at the end. Teeing keeps capture intact without
    ever delaying the client.

    边转发边留一份副本给流量表。
    旧行为是把 JSON/HTML/SSE 的 body 整包缓冲，要等服务端发完才转给客户端——
    SSE 和 chunked 接口会在最后一次性涌出来。改成 tee 后既不耽误客户端，
    也照样能抓到 body。
    """
    capture: dict = {"buf": bytearray(), "size": 0, "truncated": False, "used": False}
    meta = getattr(flow, "metadata", None)
    if isinstance(meta, dict):
        meta["capture_body"] = capture

    def tee(chunk: bytes) -> bytes:
        # mitmproxy always ends a streamed body with an empty chunk, so this flag
        # is set for a genuinely empty body but stays False if the tee never ran.
        #
        # mitmproxy 结束流式 body 时一定会再调一次空 chunk，因此真的空 body 也会
        # 置位；tee 压根没被调用时才保持 False。
        capture["used"] = True
        if chunk:
            capture["size"] += len(chunk)
            room = CAPTURE_BODY_LIMIT - len(capture["buf"])
            if room > 0:
                capture["buf"] += chunk[:room]
            # 单个 chunk 就超限时也要置位，不能只看「已经装满」的情况。
            if capture["size"] > CAPTURE_BODY_LIMIT:
                capture["truncated"] = True
        return chunk

    return tee


def _decode_captured(raw: bytes, content_encoding: str) -> bytes:
    """Undo Content-Encoding on teed bytes, which arrive still compressed.

    A truncated body cannot be decompressed in one shot, so gzip/deflate fall
    back to an incremental decompressor that returns whatever it managed to
    read; anything still undecodable is stored as-is rather than dropped.

    对 tee 下来的字节做 Content-Encoding 解码——流式拿到的是压缩后的原始字节。
    截断的 body 无法整体解压，gzip/deflate 退回增量解压器，能解多少算多少；
    仍解不开的就原样入库，而不是丢弃。
    """
    enc = (content_encoding or "").strip().lower()
    if not raw or not enc or enc == "identity":
        return raw
    try:
        decoded = net_encoding.decode(raw, enc)
        if isinstance(decoded, str):
            return decoded.encode("utf-8", "replace")
        if decoded is not None:
            return decoded
    except Exception:
        pass
    if enc in ("gzip", "x-gzip", "deflate"):
        wbits = zlib.MAX_WBITS | 16 if enc != "deflate" else zlib.MAX_WBITS
        try:
            return zlib.decompressobj(wbits).decompress(raw)
        except Exception:
            pass
    return raw


def _capture_slot(flow) -> dict | None:
    """这条流的 tee 缓冲；没走 tee（或 metadata 不可用）时为 None。"""
    meta = getattr(flow, "metadata", None)
    if not isinstance(meta, dict):
        return None
    capture = meta.get("capture_body")
    return capture if isinstance(capture, dict) else None


def _response_body_for_store(flow, res_headers: dict[str, str], store: bool):
    """返回 (已解码的 body, 线上实际字节数)；未 tee 的流走原来的 content 路径。"""
    capture = _capture_slot(flow)
    # A response set by an addon (a mock) never goes through the stream callback:
    # mitmproxy only emulates the responseheaders hook and then sends it directly.
    # Trusting the untouched buffer there would store an empty mock body.
    #
    # addon 自己生成的响应（mock）不会走 stream 回调：mitmproxy 只是「模拟」触发
    # responseheaders，随后直接发出去。此时若信任没被写过的缓冲，
    # 会把 mock 的 body 存成空。
    if capture is not None and capture.get("used"):
        raw = _decode_captured(
            bytes(capture["buf"]), _header_ci(res_headers, "content-encoding")
        )
        return (raw if store else None), int(capture["size"])
    if not store:
        return None, 0
    try:
        return flow.response.content, 0
    except Exception:
        return None, 0


counter = [0]
_since_prune = [0]


def _prune_traffic(conn: sqlite3.Connection) -> None:
    """Drop the oldest rows once the table passes MAX_TRAFFIC_ROWS.

    Checked every PRUNE_EVERY inserts so the COUNT(*) cost is amortised instead
    of being paid on the proxy's event loop for every single flow.

    表超过 MAX_TRAFFIC_ROWS 后删掉最旧的记录。
    每 PRUNE_EVERY 条插入才检查一次，把 COUNT(*) 的开销摊开，
    而不是每条流都在代理事件循环上付一次。
    """
    _since_prune[0] += 1
    if _since_prune[0] < PRUNE_EVERY:
        return
    _since_prune[0] = 0
    try:
        count = conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0]
        if count <= MAX_TRAFFIC_ROWS:
            return
        conn.execute(
            """
            DELETE FROM traffic WHERE id IN (
                SELECT id FROM traffic ORDER BY timestamp ASC LIMIT ?
            )
            """,
            (count - MAX_TRAFFIC_ROWS,),
        )
        conn.commit()
    except Exception as e:
        print(f"Error pruning traffic: {e}")


def _is_connect_tunnel(flow) -> bool:
    return (getattr(flow.request, "method", "") or "").upper() == "CONNECT"


def _flow_headers(headers) -> dict[str, str]:
    if not headers:
        return {}
    if isinstance(headers, dict):
        return {str(key): str(value) for key, value in headers.items()}
    try:
        return {str(key): str(value) for key, value in headers.items()}
    except Exception:
        return _header_map(headers)


def _store_payload(headers: dict[str, str], raw, store: bool) -> tuple[bytes | None, int]:
    if not store:
        return None, declared_body_size(headers)
    if not raw:
        return None, 0
    size = len(raw)
    if size > CAPTURE_BODY_LIMIT:
        return raw[:CAPTURE_BODY_LIMIT], size
    return raw, size


def _delete_header_ci(headers, name: str) -> None:
    if headers is None:
        return
    want = name.lower()
    try:
        for key in list(headers.keys()):
            if str(key).lower() == want:
                del headers[key]
    except Exception:
        if isinstance(headers, dict):
            for key in list(headers.keys()):
                if str(key).lower() == want:
                    headers.pop(key, None)


def _strip_websocket_extensions(flow) -> None:
    """
    去掉 permessage-deflate。

    OkHttp + Socket.IO 会协商压缩；mitmproxy 拆开再转发时，1 字节的
    Engine.IO ping/pong（2/3）能过，带 JSON 的 OPEN（0{sid}）会被弄坏，
    App 就表现为 WSS「连不上」，关掉代理则正常。
    """
    headers = getattr(getattr(flow, "request", None), "headers", None)
    if headers is None or not is_websocket_handshake(_flow_headers(headers)):
        return
    _delete_header_ci(headers, "sec-websocket-extensions")


async def request(flow):
    """在请求阶段检查 mock 规则，匹配则直接返回 mock 响应"""
    if _is_connect_tunnel(flow):
        return
    _strip_websocket_extensions(flow)
    await _throttle_upload(flow)

    url = flow.request.pretty_url
    method = flow.request.method
    
    # HTTP mocks formerly consumed upgrades as ordinary GETs. Dedicated WS
    # rules now preserve the connection and match the ws/wss URL shown in UI.
    #
    # 原先 HTTP mock 会把升级请求当普通 GET 截断；现在独立 WS 规则保留连接，
    # 并使用与界面一致的 ws/wss URL 匹配。
    if is_websocket_handshake(_flow_headers(flow.request.headers)):
        rule = find_matching_mock(websocket_url(url), method, "ws_server")
        if rule is not None:
            error = socketio_error(url, rule["ws_config"])
            if error:
                flow.response = http.Response.make(400, error.encode("utf-8"))
                return
            if rule.get("delay_ms", 0):
                await asyncio.sleep(rule["delay_ms"] / 1000)
            await _ws_server.redirect(flow, rule)
        return

    mock_rule = find_matching_mock(url, method)
    if mock_rule is None:
        return
    
    delay_ms = mock_rule.get("delay_ms", 0)
    if delay_ms > 0:
        await asyncio.sleep(delay_ms / 1000.0)
    
    headers = json.loads(mock_rule.get("response_headers", "{}"))
    headers["X-Mock-Rule"] = mock_rule["id"]
    
    body = (mock_rule.get("response_body", "") or "").encode("utf-8")
    await _throttle_download(flow, len(body))
    
    flow.response = http.Response.make(
        mock_rule.get("status_code", 200),
        body,
        headers,
    )
    
    increment_mock_hit(mock_rule["id"])
    
    counter[0] += 1
    print(f"[{counter[0]}] [MOCK] {method} {url[:80]} -> {mock_rule.get('status_code', 200)} (rule: {mock_rule['name']})")


async def responseheaders(flow):
    """
    Decide how the body is forwarded, before any of it arrives.

    Three cases: a WSS handshake must never stream; a throttled device flow is
    buffered so the pacing delay can be awaited off the event loop; everything
    else is teed — forwarded chunk by chunk while a capped copy is kept for the
    traffic table. Bodies we never store (images, media, fonts) pass straight
    through with no copy at all.

    在 body 到达前决定转发方式。
    三种情况：WSS 握手绝不能 stream；被限速的设备流走缓冲，好在事件循环外 await
    出限速延迟；其余一律 tee——逐块转发的同时留一份有上限的副本给流量表。
    本来就不入库的（图片 / 音视频 / 字体）纯透传，不做任何拷贝。
    """
    _ws_server.restore(flow)
    metadata = getattr(flow, "metadata", {})
    rule_id = metadata.get("ws_mock_rule") if isinstance(metadata, dict) else None
    if rule_id and getattr(flow, "response", None) and flow.response.status_code == 101:
        increment_mock_hit(rule_id)
    if _is_connect_tunnel(flow) or not getattr(flow, "response", None):
        return
    req_headers = _flow_headers(flow.request.headers)
    res_headers = _flow_headers(flow.response.headers)
    if is_websocket_handshake(req_headers):
        _delete_header_ci(flow.response.headers, "sec-websocket-extensions")
        return

    # A throttled flow must stay buffered: the stream callback is invoked
    # synchronously by the proxy layer and cannot await, so pacing there would
    # block every other connection. mitmproxy still force-streams bodies past
    # stream_large_bodies, which therefore escape pacing.
    #
    # 被限速的流必须保持缓冲：stream 回调由代理层同步调用、无法 await，在里面
    # 限速会阻塞其他所有连接。超过 stream_large_bodies 的 body 仍会被 mitmproxy
    # 强制流式转发，因而不受限速。
    if throttle_applies(flow) is not None:
        return
    if _skip_recording(flow):
        flow.response.stream = True
        return

    content_type = _header_ci(res_headers, "content-type")
    if should_stream_body(content_type, flow.request.pretty_url, req_headers):
        flow.response.stream = True
    else:
        flow.response.stream = _make_tee_stream(flow)


async def response(flow):
    if _is_connect_tunnel(flow) or _skip_recording(flow):
        return
    counter[0] += 1
    record_id = f"req-{counter[0]}"

    if not flow.response:
        return

    try:
        req_headers = _flow_headers(flow.request.headers)
        res_headers = _flow_headers(flow.response.headers)
        url = flow.request.pretty_url
        if is_websocket_handshake(req_headers):
            url = websocket_url(url)
        domain = flow.request.host
        content_type = _header_ci(res_headers, "content-type")
        resource_type = (
            "WebSocket" if is_websocket_handshake(req_headers)
            else infer_resource_type(content_type, url)
        )

        if flow.response.timestamp_end and flow.request.timestamp_start:
            time_ms = (flow.response.timestamp_end - flow.request.timestamp_start) * 1000
        else:
            time_ms = 0.0

        store_res = should_store_body(content_type, url, req_headers)
        store_req = should_store_body(
            _header_ci(req_headers, "content-type"), url, req_headers
        )
        res_raw, wire_size = _response_body_for_store(flow, res_headers, store_res)
        req_raw = flow.request.content if store_req else None

        # Throttled flows are buffered (see responseheaders), so the body is
        # still in hand here and the wait happens before it reaches the client.
        #
        # 被限速的流是缓冲的（见 responseheaders），此刻 body 还在手上，
        # 等待发生在它到达客户端之前。
        await _throttle_download(flow)

        if resource_type in ("Other", "XHR") and looks_like_html(res_raw):
            resource_type = "Document"
        res_body, size = _store_payload(res_headers, res_raw, store_res)
        # 截断入库时 size 仍要反映线上真实字节数，列表里的大小才不会缩水。
        if wire_size > size:
            size = wire_size
        req_body, req_size = _store_payload(req_headers, req_raw, store_req)

        conn = _get_traffic_conn()
        ip = client_ip(flow)
        name = reported_device_name(req_headers)
        if ip and name and _source(flow) not in (COMPUTER, ADB):
            conn.execute("INSERT OR REPLACE INTO device_names (ip, name) VALUES (?, ?)", (ip, name))
        conn.execute("""
            INSERT OR REPLACE INTO traffic (
                id, timestamp, method, url, domain, status,
                resource_type, size, time_ms, request_headers,
                request_body, request_body_size, response_headers, response_body, error,
                client_port, client_ip, device_key, timing
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """, (
            record_id,
            time.time(),
            flow.request.method,
            url,
            domain,
            flow.response.status_code,
            resource_type,
            size,
            time_ms,
            json.dumps(req_headers),
            req_body,
            req_size,
            json.dumps(res_headers),
            res_body,
            None,
            client_port(flow),
            ip or None,
            _source(flow),
            # Keep capture time for polling; expose actual request start separately.
            #
            # 保留入库时间供轮询使用，另存请求开始时间，避免把响应完成误作触发。
            json.dumps({"requestTime": flow.request.timestamp_start}),
        ))
        conn.commit()
        _prune_traffic(conn)
        is_mock = _header_ci(res_headers, "x-mock-rule")
        tag = " [MOCK]" if is_mock else ""
        print(f"[{counter[0]}]{tag} {flow.request.method} {url[:80]}")
    except Exception as e:
        print(f"Error saving traffic: {e}")


async def _apply_ws_mock(flow, msg):
    # Injected replies must bypass rules or a reply can recursively reply to itself.
    # Binary frames keep their opcode and bytes and are deliberately passed through.
    #
    # 注入的响应跳过规则，防止不断对自身回复；二进制帧保留原类型与字节并透传。
    if getattr(msg, "injected", False) or getattr(msg, "type", None) != 1:
        return
    try:
        content = msg.content.decode("utf-8")
    except UnicodeDecodeError:
        return
    rule = find_matching_mock(
        websocket_url(flow.request.pretty_url), "WS", "ws_message",
        content=content, from_client=msg.from_client,
    )
    if rule is None:
        return
    if rule.get("delay_ms", 0):
        await asyncio.sleep(rule["delay_ms"] / 1000)
    action = rule["ws_config"].get("action", "replace")
    if action == "replace":
        msg.content = rule["response_body"].encode("utf-8")
    else:
        msg.drop()
        if action == "reply":
            ctx.master.commands.call("inject.websocket", flow, msg.from_client,
                                     rule["response_body"].encode("utf-8"), True)
    increment_mock_hit(rule["id"])
    return rule["id"]


def websocket_start(flow):
    # Faults are captured per connection so timers, counters, and random seeds
    # cannot leak across reconnects or change while a scenario is running.
    #
    # 故障规则按连接捕获，避免重连间串用计时、计数和随机状态，或运行中变更场景。
    rules = find_matching_mock(
        websocket_url(flow.request.pretty_url), "WS", "ws_fault", all_matches=True,
    )
    if rules:
        _ws_fault_sessions[flow.id] = FaultSession(
            flow, rules, FaultTransport(flow), increment_mock_hit,
        )


def _stop_ws_faults(flow):
    session = _ws_fault_sessions.pop(getattr(flow, "id", None), None)
    if session is not None:
        session.stop()


def _record_connection(conn, client):
    if client.peername:
        ip, port = client.peername[:2]
        source = device_key(ip)
        if source == COMPUTER and is_adb_forward(client):
            source = ADB
        _connection_sources[client.id] = source
        # Health checks only open a socket. Do not retain it as a device,
        # even when the user opted in to recording computer requests.
        #
        # 端口探活只建连、不发请求。即使开启了本机抓包，也不为它保留设备记录。
        if source == COMPUTER:
            return
        ip = source
        conn.execute(
            """INSERT OR REPLACE INTO device_connections
               (id, ip, port, connected_at, pid, active)
               VALUES (?, ?, ?, ?, ?, 1)""",
            (client.id, ip, port, client.timestamp_start, os.getpid()),
        )
        conn.execute(
            "DELETE FROM device_connections WHERE ip = ? AND active = 0",
            (ip,),
        )


def running():
    # Clients already accepted when the addon loads will not emit another connect
    # event. Mark stale sockets from this or dead processes inactive while keeping
    # previously seen devices in the tab list until the user deletes them.
    #
    # 插件加载前已接入的客户端不会再次触发建连事件；把当前或已退出进程的旧活跃连接标记为非活跃，
    # 保留连接过的设备直到用户手动删除，再从当前代理的连接快照恢复在线连接。
    proxy = ctx.master.addons.get("proxyserver")
    with _get_traffic_conn() as conn:
        conn.execute(
            "UPDATE device_connections SET active = 0 WHERE pid = ? AND active = 1",
            (os.getpid(),),
        )
        for (pid,) in conn.execute(
            "SELECT DISTINCT pid FROM device_connections WHERE active = 1"
        ).fetchall():
            if not is_pid_alive(pid):
                conn.execute(
                    "UPDATE device_connections SET active = 0 WHERE pid = ?",
                    (pid,),
                )
        for handler in proxy.connections.values():
            if handler.client.timestamp_end is None:
                _record_connection(conn, handler.client)


def client_connected(client):
    with _get_traffic_conn() as conn:
        _record_connection(conn, client)


def client_disconnected(client):
    _connection_sources.pop(client.id, None)
    with _get_traffic_conn() as conn:
        # Keep the latest disconnected socket per IP so devices remain visible
        # in the tab list until the user explicitly removes them.
        #
        # 每个 IP 保留最近一条断开记录，设备会一直留在标签栏，直到用户主动删除。
        conn.execute(
            "UPDATE device_connections SET active = 0 WHERE id = ?",
            (client.id,),
        )
        conn.execute(
            """DELETE FROM device_connections
               WHERE active = 0
                 AND ip = (SELECT ip FROM device_connections WHERE id = ?)
                 AND id != ?""",
            (client.id, client.id),
        )

    for session in list(_ws_fault_sessions.values()):
        if session.flow.client_conn.id == client.id:
            _stop_ws_faults(session.flow)


def error(flow):
    _stop_ws_faults(flow)
    _ws_server.discard(flow)


def websocket_end(flow):
    _stop_ws_faults(flow)
    _ws_server.discard(flow)


def done():
    _connection_sources.clear()
    with _get_traffic_conn() as conn:
        conn.execute(
            "UPDATE device_connections SET active = 0 WHERE pid = ?",
            (os.getpid(),),
        )
    for session in list(_ws_fault_sessions.values()):
        session.stop()
    _ws_fault_sessions.clear()
    _ws_server.close()


async def websocket_message(flow):
    """Apply text mocks before capturing the actual forwarded WS message.

    先执行文本 mock，再记录实际转发的 WS 消息，避免流量详情仍显示替换前的内容。
    """
    ws = getattr(flow, "websocket", None)
    messages = getattr(ws, "messages", None) if ws is not None else None
    if not messages:
        return
    msg = messages[-1]
    # Previously WS rows omitted timing. Record each frame, not the connection
    # handshake, before mock delays and throttling can shift the capture time.
    #
    # 原先 WS 行未保存时间；在 mock 延迟和限速前记录每条消息的时间，
    # 不使用整条连接共用的握手时间，避免后续消息都显示同一时刻。
    message_time = getattr(msg, "timestamp", None)
    if message_time is None:
        message_time = time.time()
    replay_ids = getattr(msg, "fault_rule_ids", ())
    rule_id = await _apply_ws_mock(flow, msg)
    session = _ws_fault_sessions.get(getattr(flow, "id", None))
    if session is not None and session.apply(msg):
        return
    if _skip_recording(flow):
        return
    rule_id = rule_id or (replay_ids[0] if replay_ids else None)
    metadata = getattr(flow, "metadata", {})
    if not rule_id and isinstance(metadata, dict):
        rule_id = metadata.get("ws_mock_rule")
    content = getattr(msg, "content", b"") or b""
    # Throttle on what actually crosses the wire, not on the capped copy kept
    # for the traffic table — a frame over the cap would otherwise be free.
    #
    # 按真正过线的字节数限速，而不是给流量表留的那份截断副本——否则超出上限的
    # 帧等于不要钱。
    frame_size = len(content)
    if frame_size > CAPTURE_BODY_LIMIT:
        content = content[:CAPTURE_BODY_LIMIT]
    from_client = bool(getattr(msg, "from_client", False))
    config = throttle_applies(flow)
    if config is not None:
        await _throttle_ws_frame(flow, config, content, frame_size, from_client)
    req_headers = _flow_headers(getattr(flow.request, "headers", {}) or {})
    url = websocket_url(getattr(flow.request, "pretty_url", "") or "")
    domain = getattr(flow.request, "host", "") or ""
    counter[0] += 1
    try:
        conn = _get_traffic_conn()
        conn.execute(
            """
            INSERT OR REPLACE INTO traffic (
                id, timestamp, method, url, domain, status,
                resource_type, size, time_ms, request_headers,
                request_body, request_body_size, response_headers, response_body, error,
                client_port, client_ip, device_key, timing
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                f"ws-{counter[0]}",
                time.time(),
                "WS",
                url,
                domain,
                101,
                "WebSocket",
                len(content),
                0.0,
                json.dumps(req_headers),
                content if from_client else None,
                len(content) if from_client else 0,
                json.dumps({"X-Mock-Rule": rule_id}) if rule_id else "{}",
                None if from_client else content,
                None,
                client_port(flow),
                client_ip(flow) or None,
                _source(flow),
                json.dumps({"requestTime": message_time}),
            ),
        )
        conn.commit()
        _prune_traffic(conn)
        direction = "→" if from_client else "←"
        print(f"[{counter[0]}] [WS{direction}] {url[:80]}")
    except Exception as e:
        print(f"Error saving websocket: {e}")


def tls_failed_client(data):
    """
    记录与客户端的 TLS 握手失败

    证书绑定（SSL Pinning）的表现就是握手阶段直接失败，此时不存在
    http flow，原来的 response 钩子永远不会被调用，于是界面上什么都
    看不到。这里把失败连接也写进 traffic 表，让「抓不到包」变成一条
    可见的红色记录。
    """
    try:
        conn_obj = getattr(data, "conn", None)
        pseudo_flow = SimpleNamespace(client_conn=conn_obj)
        if _skip_recording(pseudo_flow):
            return

        # Fall back defensively: a failed handshake may not have got far enough
        # to carry an SNI, and an exception here would take down the proxy.
        #
        # 防御式取值：握手失败时可能还没走到能拿到 SNI 的阶段，
        # 而这里抛异常会把整个代理拖垮。
        sni = getattr(conn_obj, "sni", None) or "unknown"
        if isinstance(sni, bytes):
            sni = sni.decode("utf-8", "ignore")

        error = getattr(conn_obj, "error", None) or "TLS handshake failed"

        counter[0] += 1
        record_id = f"tls-{counter[0]}"

        conn = _get_traffic_conn()
        conn.execute(
            """
            INSERT OR REPLACE INTO traffic (
                id, timestamp, method, url, domain, status, resource_type,
                size, time_ms, request_headers, request_body,
                request_body_size, response_headers, response_body, error,
                client_port, client_ip, device_key
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                record_id,
                time.time(),
                "CONNECT",
                f"https://{sni}",
                sni,
                0,
                "TLS",
                0,
                0.0,
                "{}",
                None,
                0,
                "{}",
                None,
                str(error),
                client_port(pseudo_flow),
                client_ip(pseudo_flow) or None,
                _source(pseudo_flow),
            ),
        )
        conn.commit()

        print(f"[{counter[0]}] [TLS-FAIL] {sni} -> {error}")

    except Exception as e:
        print(f"Error recording TLS failure: {e}")


init_db()
