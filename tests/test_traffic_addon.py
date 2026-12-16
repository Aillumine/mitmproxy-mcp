"""mitmproxy addon 模块测试"""

import asyncio
import importlib
import sqlite3
from unittest.mock import MagicMock

import pytest


def run(coro):
    """addon hooks are coroutines now; drive them to completion in sync tests.

    addon 钩子已改为协程，同步测试里把它跑完。
    """
    return asyncio.run(coro)


@pytest.fixture
def addon(tmp_path, monkeypatch):
    """把 addon 的库路径指到临时目录，避免污染 /tmp 下的真实数据"""
    monkeypatch.setenv("MITMPROXY_DB_PATH", str(tmp_path / "traffic.db"))
    monkeypatch.setenv("MITMPROXY_MOCK_DB_PATH", str(tmp_path / "mock.db"))
    monkeypatch.setenv("MITMPROXY_THROTTLE_PATH", str(tmp_path / "throttle.json"))

    from mitm_proxy_mcp.addon import traffic_addon

    importlib.reload(traffic_addon)
    return traffic_addon


class TestInitDb:
    """建表"""

    def test_creates_traffic_table(self, addon, tmp_path):
        """init_db 建出 traffic 表"""
        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'"
        ).fetchall()
        conn.close()

        assert ("traffic",) in rows

    def test_indexes_client_port(self, addon, tmp_path):
        """The addon creates the table before the control service does, so it
        also has to leave the client_port index behind.

        The attribution sampler runs a client_port UPDATE once a second;
        without an index that's a full table scan.

        addon 先于控制服务建表，client_port 的索引也得由它建上。

        归属采样器每秒按 client_port 跑一次 UPDATE，没索引就是全表扫描。
        """
        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        names = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'"
            )
        }
        conn.close()

        assert "idx_client_port" in names


class TestInferResourceType:
    """资源类型推断"""

    def test_json_is_xhr(self, addon):
        assert addon.infer_resource_type("application/json", "https://a.com/x") == "XHR"

    def test_png_is_image(self, addon):
        assert addon.infer_resource_type("image/png", "https://a.com/x.png") == "Image"

    def test_html_is_document(self, addon):
        assert addon.infer_resource_type("text/html", "https://a.com/") == "Document"


class TestLooksLikeHtml:
    """Google Translate 这类接口常返回 HTML 片段，Content-Type 却不是 text/html。"""

    def test_html_fragment(self, addon):
        assert addon.looks_like_html(b"<p>hello</p>") is True
        assert addon.looks_like_html(b'{"ok":true}') is False

    def test_plain_html_body_is_stored_as_document(self, addon, tmp_path):
        run(addon.response(
            _http_flow(
                method="GET",
                url="https://translate.google.com/m?client=gtx&sl=auto&tl=pt",
                host="translate.google.com",
                content=b"<p><em>hello</em></p>",
                response_headers={"content-type": "text/plain; charset=utf-8"},
            )
        ))
        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        row = conn.execute("SELECT resource_type FROM traffic").fetchone()
        conn.close()
        assert row[0] == "Document"


class TestMatchUrl:
    """Mock 规则 URL 匹配"""

    def test_contains(self, addon):
        assert addon.match_url("https://a.com/v1/user", "/v1/user", "contains") is True

    def test_contains_wildcard(self, addon):
        assert (
            addon.match_url(
                "https://a.com/v1/abc/user", "/v1/*/user", "contains"
            )
            is True
        )

    def test_exact(self, addon):
        assert addon.match_url("https://a.com/x", "https://a.com/x", "exact") is True
        assert addon.match_url("https://a.com/xy", "https://a.com/x", "exact") is False

    def test_regex(self, addon):
        assert addon.match_url("https://a.com/v1/pay/go", r"/v1/pay/.*", "regex") is True

    def test_invalid_regex_does_not_raise(self, addon):
        """规则里写了坏正则不能把整个代理搞崩"""
        assert addon.match_url("https://a.com/x", "[unclosed", "regex") is False


class TestTlsFailure:
    """TLS 握手失败记录"""

    def _fake_tls_data(self, sni, error):
        """构造最小的 TlsData 替身，只带 addon 实际读到的字段"""

        class Conn:
            pass

        class Data:
            pass

        conn = Conn()
        conn.sni = sni
        conn.error = error
        conn.peername = ("192.168.1.50", 51234)

        data = Data()
        data.conn = conn
        return data

    def test_records_failed_handshake(self, addon, tmp_path):
        """握手失败写入一条 status=0 的 TLS 记录"""
        addon.tls_failed_client(
            self._fake_tls_data("api.flowgpt.com", "certificate verify failed")
        )

        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        rows = conn.execute(
            "SELECT id, method, domain, status, resource_type, error FROM traffic"
        ).fetchall()
        conn.close()

        assert len(rows) == 1
        record_id, method, domain, status, resource_type, error = rows[0]
        assert record_id.startswith("tls-")
        assert method == "CONNECT"
        assert domain == "api.flowgpt.com"
        assert status == 0
        assert resource_type == "TLS"
        assert "certificate verify failed" in error

    def test_missing_sni_does_not_crash(self, addon, tmp_path):
        """没有 SNI 的连接不能让 addon 抛异常，否则会拖垮代理"""
        addon.tls_failed_client(self._fake_tls_data(None, "unknown ca"))

        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        count = conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0]
        conn.close()

        assert count == 1

    def test_records_are_distinguishable(self, addon, tmp_path):
        """多次失败要产生多条记录，不能相互覆盖"""
        addon.tls_failed_client(self._fake_tls_data("a.com", "err1"))
        addon.tls_failed_client(self._fake_tls_data("b.com", "err2"))

        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        count = conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0]
        conn.close()

        assert count == 2


def _http_flow(
    *,
    method: str,
    url: str,
    host: str,
    status: int = 200,
    content: bytes = b"",
    request_headers: dict | None = None,
    response_headers: dict | None = None,
) -> MagicMock:
    flow = MagicMock()
    flow.request.method = method
    flow.request.pretty_url = url
    flow.request.host = host
    flow.request.headers = request_headers or {}
    flow.request.content = b""
    flow.request.timestamp_start = 1.0
    flow.response.status_code = status
    flow.response.headers = response_headers or {}
    flow.response.content = content
    flow.response.timestamp_end = 1.1
    flow.response.stream = False
    return flow


class TestSkipConnectTunnels:
    """HTTPS CONNECT 只是建隧道，不应出现在流量列表里"""

    def test_response_does_not_record_connect(self, addon, tmp_path):
        run(addon.response(
            _http_flow(
                method="CONNECT",
                url="https://api.example.com:443/",
                host="api.example.com",
            )
        ))

        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        count = conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0]
        conn.close()
        assert count == 0

    def test_response_still_records_get(self, addon, tmp_path):
        run(addon.response(
            _http_flow(
                method="GET",
                url="https://api.example.com/v1/user",
                host="api.example.com",
                content=b'{"ok":true}',
            )
        ))

        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        rows = conn.execute("SELECT method, url FROM traffic").fetchall()
        conn.close()
        assert rows == [("GET", "https://api.example.com/v1/user")]

    def test_request_does_not_mock_connect(self, addon, tmp_path):
        mock_db = tmp_path / "mock.db"
        conn = sqlite3.connect(str(mock_db))
        conn.execute(
            """
            CREATE TABLE mock_rules (
                id TEXT PRIMARY KEY,
                name TEXT,
                url_pattern TEXT,
                match_type TEXT,
                method TEXT,
                status_code INTEGER,
                response_headers TEXT,
                response_body TEXT,
                delay_ms INTEGER,
                enabled INTEGER,
                updated_at REAL,
                hit_count INTEGER
            )
            """
        )
        conn.execute(
            """
            INSERT INTO mock_rules VALUES (
                'r1', 'all', '/', 'contains', '', 200, '{}', '{}', 0, 1, 1, 0
            )
            """
        )
        conn.commit()
        conn.close()

        flow = _http_flow(
            method="CONNECT",
            url="https://api.example.com:443/",
            host="api.example.com",
        )
        flow.response = None
        run(addon.request(flow))
        assert flow.response is None


class TestCaptureBodyPolicy:
    """大图/视频走流式，不落库；JSON / WebSocket 握手保持原样。"""

    def test_json_is_stored_not_streamed(self, addon):
        assert addon.should_store_body("application/json", "https://api.example.com/v1") is True
        assert addon.should_stream_body("application/json", "https://api.example.com/v1") is False

    def test_images_and_video_are_streamed(self, addon):
        assert addon.should_stream_body("image/png", "https://cdn.example.com/a.png") is True
        assert addon.should_store_body("image/png", "https://cdn.example.com/a.png") is False
        assert addon.should_stream_body("video/mp4", "https://cdn.example.com/a.mp4") is True

    def test_websocket_handshake_is_never_streamed(self, addon):
        headers = {"Upgrade": "websocket"}
        assert addon.should_stream_body("", "wss://api.example.com/ws", headers) is False
        assert addon.should_store_body("", "wss://api.example.com/ws", headers) is True

    def test_binary_passes_through_text_is_teed_wss_is_buffered(self, addon):
        """
        Images pass straight through, text/JSON/SSE are teed (forwarded chunk by
        chunk while still captured), and a WSS handshake is never streamed.

        图片纯透传；文本 / JSON / SSE 走 tee（逐块转发的同时照样抓下来）；
        WSS 握手绝不能 stream。
        """
        image = _http_flow(
            method="GET",
            url="https://cdn.example.com/a.png",
            host="cdn.example.com",
            response_headers={"content-type": "image/png", "content-length": "4096"},
        )
        image.response.stream = False
        image.metadata = {}
        run(addon.responseheaders(image))
        assert image.response.stream is True
        assert image.metadata.get("capture_body") is None

        for content_type in ("application/json", "text/html", "text/event-stream"):
            api = _http_flow(
                method="GET",
                url="https://api.example.com/v1/user",
                host="api.example.com",
                response_headers={"content-type": content_type},
            )
            api.response.stream = False
            api.metadata = {}
            run(addon.responseheaders(api))
            assert callable(api.response.stream), content_type
            assert api.metadata.get("capture_body") is not None, content_type

        ws = _http_flow(
            method="GET",
            url="wss://api.example.com/ws",
            host="api.example.com",
            request_headers={"Upgrade": "websocket"},
        )
        ws.response.stream = False
        ws.metadata = {}
        run(addon.responseheaders(ws))
        assert ws.response.stream is False

    def test_teed_body_is_forwarded_immediately_and_still_captured(self, addon):
        """tee 必须原样放行每个 chunk——缓冲住就是当初 SSE 卡死的原因。"""
        flow = _http_flow(
            method="GET",
            url="https://api.example.com/stream",
            host="api.example.com",
            response_headers={"content-type": "text/event-stream"},
        )
        flow.metadata = {}
        run(addon.responseheaders(flow))
        tee = flow.response.stream

        assert tee(b"data: a\n\n") == b"data: a\n\n"
        assert tee(b"data: b\n\n") == b"data: b\n\n"
        assert tee(b"") == b""

        capture = flow.metadata["capture_body"]
        assert bytes(capture["buf"]) == b"data: a\n\ndata: b\n\n"
        assert capture["size"] == len(b"data: a\n\ndata: b\n\n")

    def test_teed_body_is_capped_but_size_stays_truthful(self, addon):
        flow = _http_flow(
            method="GET",
            url="https://api.example.com/big",
            host="api.example.com",
            response_headers={"content-type": "application/json"},
        )
        flow.metadata = {}
        run(addon.responseheaders(flow))
        tee = flow.response.stream

        chunk = b"x" * 700_000
        for _ in range(3):
            assert tee(chunk) == chunk

        capture = flow.metadata["capture_body"]
        assert len(capture["buf"]) == addon.CAPTURE_BODY_LIMIT
        assert capture["size"] == 2_100_000
        assert capture["truncated"] is True

    def test_teed_gzip_body_is_decoded_before_storage(self, addon, tmp_path):
        """tee 拿到的是压缩后的字节，入库前要解开，否则详情页看到乱码。"""
        import gzip

        payload = b'{"ok":true}'
        flow = _http_flow(
            method="GET",
            url="https://api.example.com/v1/user",
            host="api.example.com",
            response_headers={
                "content-type": "application/json",
                "content-encoding": "gzip",
            },
        )
        flow.metadata = {}
        run(addon.responseheaders(flow))
        flow.response.stream(gzip.compress(payload))
        flow.response.stream(b"")
        run(addon.response(flow))

        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        row = conn.execute("SELECT response_body FROM traffic").fetchone()
        conn.close()
        assert row[0] == payload

    def test_image_record_skips_blob_but_keeps_metadata(self, addon, tmp_path):
        class Guard:
            def __init__(self):
                self.headers = {"content-type": "image/png", "content-length": "2048"}
                self.status_code = 200
                self.timestamp_end = 1.1
                self.stream = True

            @property
            def content(self):
                raise AssertionError("streamed image must not buffer content")

        flow = _http_flow(
            method="GET",
            url="https://cdn.example.com/a.png",
            host="cdn.example.com",
        )
        flow.response = Guard()
        run(addon.response(flow))

        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        row = conn.execute(
            "SELECT method, url, status, size, response_body FROM traffic"
        ).fetchone()
        conn.close()
        assert row[0] == "GET"
        assert row[1] == "https://cdn.example.com/a.png"
        assert row[2] == 200
        assert row[3] == 2048
        assert row[4] in (None, b"")

    def test_json_record_still_stores_body(self, addon, tmp_path):
        run(addon.response(
            _http_flow(
                method="POST",
                url="https://api.example.com/prompt/v2/filter",
                host="api.example.com",
                content=b'{"ok":true}',
                response_headers={"content-type": "application/json"},
            )
        ))
        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        row = conn.execute("SELECT response_body FROM traffic").fetchone()
        conn.close()
        assert row[0] == b'{"ok":true}'


class TestWebsocketCapture:
    """握手改写成 wss://，后续帧单独入库，不能只留一条空的 101。"""

    def test_websocket_url_rewrites_https(self, addon):
        assert addon.websocket_url(
            "https://staging-ws-flow-dev.flowgpt.com/socket.io/?EIO=4&transport=websocket"
        ) == "wss://staging-ws-flow-dev.flowgpt.com/socket.io/?EIO=4&transport=websocket"

    def test_handshake_is_stored_as_wss(self, addon, tmp_path):
        run(addon.response(
            _http_flow(
                method="GET",
                url="https://staging-ws-flow-dev.flowgpt.com/socket.io/?EIO=4&transport=websocket",
                host="staging-ws-flow-dev.flowgpt.com",
                status=101,
                request_headers={"Upgrade": "websocket"},
                response_headers={"Upgrade": "websocket"},
            )
        ))
        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        row = conn.execute("SELECT method, url, status, resource_type FROM traffic").fetchone()
        conn.close()
        assert row[0] == "GET"
        assert row[1].startswith("wss://staging-ws-flow-dev.flowgpt.com/")
        assert row[2] == 101
        assert row[3] == "WebSocket"

    def test_websocket_message_stores_client_and_server_frames(self, addon, tmp_path):
        flow = _http_flow(
            method="GET",
            url="https://staging-ws-flow-dev.flowgpt.com/socket.io/?EIO=4&transport=websocket",
            host="staging-ws-flow-dev.flowgpt.com",
            status=101,
            request_headers={"Upgrade": "websocket"},
        )

        class Msg:
            def __init__(self, from_client, content):
                self.from_client = from_client
                self.content = content

        class Ws:
            messages = []

        flow.websocket = Ws()
        flow.websocket.messages = [Msg(True, b"40")]
        run(addon.websocket_message(flow))
        flow.websocket.messages = [Msg(True, b"40"), Msg(False, b'0{"sid":"abc"}')]
        run(addon.websocket_message(flow))

        conn = sqlite3.connect(str(tmp_path / "traffic.db"))
        rows = conn.execute(
            "SELECT method, url, resource_type, request_body, response_body FROM traffic ORDER BY id"
        ).fetchall()
        conn.close()
        assert len(rows) == 2
        assert rows[0][0] == "WS"
        assert rows[0][1].startswith("wss://")
        assert rows[0][2] == "WebSocket"
        assert rows[0][3] == b"40"
        assert rows[1][4] == b'0{"sid":"abc"}'


    def test_strips_permessage_deflate_so_socketio_open_can_pass(self, addon):
        flow = _http_flow(
            method="GET",
            url="https://staging-ws-flow-dev.flowgpt.com/socket.io/?EIO=4&transport=websocket",
            host="staging-ws-flow-dev.flowgpt.com",
            request_headers={
                "Upgrade": "websocket",
                "Connection": "Upgrade",
                "Sec-WebSocket-Extensions": "permessage-deflate",
            },
        )
        flow.response = None
        run(addon.request(flow))
        assert flow.response is None
        keys = {str(key).lower() for key in flow.request.headers}
        assert "sec-websocket-extensions" not in keys


class TestTrafficRetention:
    """addon 直写 sqlite，之前没有任何行数上限，库会无限膨胀。"""

    def _seed(self, addon, rows: int) -> None:
        conn = addon._get_traffic_conn()
        conn.executemany(
            """
            INSERT OR REPLACE INTO traffic (
                id, timestamp, method, url, domain, status, resource_type,
                size, time_ms, request_headers, request_body,
                request_body_size, response_headers, response_body, error
            ) VALUES (?, ?, 'GET', 'https://e.com/x', 'e.com', 200, 'XHR',
                      0, 0.0, '{}', NULL, 0, '{}', NULL, NULL)
            """,
            [(f"seed-{i}", float(i)) for i in range(rows)],
        )
        conn.commit()

    def test_prune_only_runs_every_prune_every_inserts(self, addon):
        """COUNT(*) 不能每条流都跑一次，否则开销落在代理事件循环上。"""
        self._seed(addon, addon.MAX_TRAFFIC_ROWS + 50)
        conn = addon._get_traffic_conn()

        for _ in range(addon.PRUNE_EVERY - 1):
            addon._prune_traffic(conn)
        assert conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0] == (
            addon.MAX_TRAFFIC_ROWS + 50
        )

        addon._prune_traffic(conn)
        assert conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0] == (
            addon.MAX_TRAFFIC_ROWS
        )

    def test_prune_drops_the_oldest_rows_first(self, addon):
        self._seed(addon, addon.MAX_TRAFFIC_ROWS + 10)
        conn = addon._get_traffic_conn()
        addon._since_prune[0] = addon.PRUNE_EVERY - 1
        addon._prune_traffic(conn)

        oldest = conn.execute("SELECT MIN(timestamp) FROM traffic").fetchone()[0]
        assert oldest == 10.0

    def test_prune_keeps_everything_under_the_cap(self, addon):
        self._seed(addon, 10)
        conn = addon._get_traffic_conn()
        addon._since_prune[0] = addon.PRUNE_EVERY - 1
        addon._prune_traffic(conn)
        assert conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0] == 10


def test_single_oversized_chunk_marks_truncated(addon):
    """一个 chunk 就超限时也要标记截断，不能只认「已装满」的情况。"""
    flow = _http_flow(
        method="GET",
        url="https://api.example.com/big",
        host="api.example.com",
        response_headers={"content-type": "application/json"},
    )
    flow.metadata = {}
    run(addon.responseheaders(flow))
    tee = flow.response.stream

    huge = b"y" * (addon.CAPTURE_BODY_LIMIT + 1)
    assert tee(huge) == huge
    capture = flow.metadata["capture_body"]
    assert capture["truncated"] is True
    assert len(capture["buf"]) == addon.CAPTURE_BODY_LIMIT
    assert capture["size"] == addon.CAPTURE_BODY_LIMIT + 1


def test_mock_response_body_is_stored_even_though_tee_never_runs(addon, tmp_path):
    """
    mitmproxy only emulates responseheaders for an addon-set response and then
    sends it directly, so the tee callback never fires. The record must still
    carry the mock body rather than the untouched empty buffer.

    mitmproxy 对 addon 生成的响应只是「模拟」触发 responseheaders，随后直接发出，
    tee 回调不会被调用。记录里必须是 mock 的 body，而不是那个没被写过的空缓冲。
    """
    body = b'{"mocked":true}'
    flow = _http_flow(
        method="GET",
        url="https://api.example.com/v1/user",
        host="api.example.com",
        status=201,
        content=body,
        response_headers={"content-type": "application/json"},
    )
    flow.metadata = {}
    run(addon.responseheaders(flow))
    assert callable(flow.response.stream)
    run(addon.response(flow))

    conn = sqlite3.connect(str(tmp_path / "traffic.db"))
    row = conn.execute("SELECT status, response_body FROM traffic").fetchone()
    conn.close()
    assert row[0] == 201
    assert row[1] == body


def test_response_persists_actual_request_start(addon, tmp_path):
    from mitm_proxy_mcp.core.sqlite_store import SQLiteTrafficStore

    flow = _http_flow(
        method="GET", url="https://api.example.com/time",
        host="api.example.com", content=b"ok",
    )
    flow.request.timestamp_start = 123.456
    run(addon.response(flow))
    store = SQLiteTrafficStore(tmp_path / "traffic.db")
    with store._get_conn() as conn:
        row = conn.execute("SELECT * FROM traffic").fetchone()
    record = store._row_to_record(row)
    assert record.to_summary()["request_started_at"] == 123.456
    assert record.timestamp != 123.456


@pytest.mark.parametrize("from_client", [True, False])
def test_ws_frame_persists_message_time_not_handshake(addon, tmp_path, from_client):
    from types import SimpleNamespace

    from mitm_proxy_mcp.core.sqlite_store import SQLiteTrafficStore

    flow = _http_flow(
        method="GET", url="https://example.com/ws", host="example.com", status=101,
    )
    flow.websocket = SimpleNamespace(messages=[SimpleNamespace(
        from_client=from_client, content=b"hello", timestamp=123.456,
    )])
    run(addon.websocket_message(flow))
    store = SQLiteTrafficStore(tmp_path / "traffic.db")
    with store._get_conn() as conn:
        row = conn.execute("SELECT * FROM traffic").fetchone()
    record = store._row_to_record(row)
    assert record.to_summary()["request_started_at"] == 123.456
    assert record.to_summary()["request_started_at"] != flow.request.timestamp_start


def test_device_connections_and_scoped_traffic(addon, tmp_path):
    from types import SimpleNamespace

    from mitm_proxy_mcp.core.sqlite_store import SQLiteTrafficStore

    store = SQLiteTrafficStore(tmp_path / "traffic.db")
    clients = [
        SimpleNamespace(id="a1", peername=("192.0.2.1", 5010), timestamp_start=1),
        SimpleNamespace(id="a2", peername=("192.0.2.1", 5020), timestamp_start=2),
        SimpleNamespace(id="b1", peername=("192.0.2.2", 5010), timestamp_start=3),
    ]
    for client in clients:
        addon.client_connected(client)
    assert store.devices() == [
        {"ip": "192.0.2.1", "port": 5020, "connected": True},
        {"ip": "192.0.2.2", "port": 5010, "connected": True},
    ]
    for client in clients:
        flow = _http_flow(method="GET", url="https://test.example/path", host="test.example",
                          content=b"match", response_headers={"content-type": "text/plain"})
        flow.client_conn = client
        run(addon.response(flow))
    assert {r.client_port for r in store.query(filter_client_ip="192.0.2.1")} == {5010, 5020}
    assert [r["client_ip"] for r in store.search("match", limit=1, filter_client_ip="192.0.2.1")] == ["192.0.2.1"]
    addon.client_disconnected(clients[1])
    assert store.devices()[0] == {"ip": "192.0.2.1", "port": 5010, "connected": True}
    addon.client_disconnected(clients[0])
    # Disconnected peer stays visible until explicitly removed by the user.
    assert store.devices() == [
        {"ip": "192.0.2.1", "port": 5010, "connected": False},
        {"ip": "192.0.2.2", "port": 5010, "connected": True},
    ]
    assert len(store.query(filter_client_ip="192.0.2.1")) == 2
    assert store.remove_device("192.0.2.1") == 2
    assert store.devices() == [{"ip": "192.0.2.2", "port": 5010, "connected": True}]
    assert store.query(filter_client_ip="192.0.2.1") == []


def test_devicelist_after_addon_reload(addon, monkeypatch):
    from types import SimpleNamespace

    from fastapi.testclient import TestClient

    from mitm_proxy_mcp.control.app import create_app

    client = SimpleNamespace(id="live", peername=("192.0.2.5", 6000),
                             timestamp_start=10, timestamp_end=None)
    proxy = SimpleNamespace(connections={"live": SimpleNamespace(client=client)})
    monkeypatch.setattr(addon.ctx, "master", SimpleNamespace(
        addons=SimpleNamespace(get=lambda name: proxy)), raising=False)
    addon.running()
    ui = TestClient(create_app(token="test"), headers={"Authorization": "Bearer test"})
    inventory = ui.get("/v1/ui/devices")
    assert inventory.headers["cache-control"] == "no-store"
    assert inventory.json()["devices"] == [{"ip": "192.0.2.5", "port": 6000, "connected": True}]
    addon.client_disconnected(client)
    assert ui.get("/v1/ui/devices").json()["devices"] == [
        {"ip": "192.0.2.5", "port": 6000, "connected": False}
    ]
    addon.done()
    assert ui.get("/v1/ui/devices").json()["devices"] == [
        {"ip": "192.0.2.5", "port": 6000, "connected": False}
    ]
    assert ui.delete("/v1/ui/devices/192.0.2.5").json() == {"success": True, "cleared_count": 0}
    assert ui.get("/v1/ui/devices").json()["devices"] == []


def test_local_capture_and_usb_are_separate(addon, tmp_path, monkeypatch):
    from types import SimpleNamespace

    from mitm_proxy_mcp.core import traffic_source
    from mitm_proxy_mcp.core.sqlite_store import SQLiteTrafficStore

    enabled = False
    monkeypatch.setattr(addon.system_proxy, "capture_enabled", lambda **kw: enabled)
    monkeypatch.setattr(traffic_source, "_addresses", lambda _: {"192.168.130.197", "10.110.10.20"})
    monkeypatch.setattr(addon, "is_adb_forward", lambda c: c.id == "usb")
    store = SQLiteTrafficStore(tmp_path / "traffic.db")
    flow = _http_flow(method="GET", url="https://example.test/hello",
                      host="example.test", content=b"needle")
    for index, host in enumerate(("127.0.0.1", "::1", "::ffff:127.0.0.1",
                                   "192.168.130.197", "::ffff:10.110.10.20")):
        client = SimpleNamespace(peername=(host, 5000 + index), id=str(index), timestamp_start=index)
        addon.client_connected(client)
        flow.client_conn = client
        assert not addon.is_device_client(flow)
        run(addon.response(flow))
        addon.tls_failed_client(SimpleNamespace(conn=client))
        assert store.devices() == []
        enabled = True
        run(addon.response(flow))
        assert len(store.devices()) == 1
        assert store.devices()[0]["ip"] == "@computer"
        assert len(store.query(filter_client_ip="@computer")) == index + 1
        enabled = False
        addon.client_disconnected(client)
    with sqlite3.connect(store.db_path) as conn:
        assert conn.execute("SELECT count(*) FROM device_connections").fetchone()[0] == 0
        assert conn.execute("SELECT count(*) FROM traffic").fetchone()[0] == 5
    assert not store.query()
    assert not store.search("needle")
    client = SimpleNamespace(peername=("127.0.0.1", 5050), id="usb", timestamp_start=10)
    addon.client_connected(client)
    flow.client_conn = client
    run(addon.response(flow))
    assert [d["ip"] for d in store.devices()] == ["@adb"]
    assert store.query(filter_client_ip="@adb")[0].client_ip == "127.0.0.1"
    enabled = True
    assert store.clear_device_traffic("@computer") == 5
    assert len(store) == 1
