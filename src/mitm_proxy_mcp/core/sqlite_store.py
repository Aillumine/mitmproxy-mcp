"""
SQLite 流量存储

基于 SQLite 的流量存储，支持跨进程访问。
启动脚本写入，MCP 读取。
"""

import json
import os
import sqlite3
from pathlib import Path
from threading import Lock

from mitm_proxy_mcp.control import system_proxy
from mitm_proxy_mcp.control.runtime import is_pid_alive

from .device_connections import init_device_schema
from .models import TrafficRecord
from .traffic_source import ADB, COMPUTER, device_key, is_local

_SOURCE = "COALESCE(device_key, legacy_device(client_ip))"


def _scope(peer: str | None = None) -> tuple[str, list]:
    # Apply the same scope before pagination, search and counts. Legacy records
    # without any peer remain available under All devices.
    #
    # 设备范围在分页、搜索和计数前统一生效；无来源地址的旧记录仍归全部设备。
    if peer is not None:
        if peer == COMPUTER and not system_proxy.capture_enabled():
            return "0", []
        return f"{_SOURCE} = ?", [peer]
    if system_proxy.capture_enabled():
        return "1", []
    return f"{_SOURCE} IS NOT ?", [COMPUTER]


# 默认数据库路径
DEFAULT_DB_PATH = Path("/tmp/mitmproxy-traffic.db")

# SQLite has no migration framework here, and an existing ~/.mitmscope DB predates
# these columns. ALTER TABLE is the whole migration — adding a nullable column is
# instant and safe to run on every startup.
#
# 这里没有迁移框架，而用户已有的 ~/.mitmscope 数据库建于这两列之前。
# 迁移就是一句 ALTER TABLE——加可空列是瞬时操作，每次启动跑一遍也无妨。
_ATTRIBUTION_COLUMNS = {"client_ip": "TEXT", "client_port": "INTEGER", "package": "TEXT"}


def _migrate_attribution_columns(conn) -> None:
    existing = {row[1] for row in conn.execute("PRAGMA table_info(traffic)")}
    for name, sql_type in _ATTRIBUTION_COLUMNS.items():
        if name not in existing:
            conn.execute(f"ALTER TABLE traffic ADD COLUMN {name} {sql_type}")


class SQLiteTrafficStore:
    """
    SQLite 流量存储

    特性：
    - 跨进程访问（启动脚本写入，MCP 读取）
    - 自动清理旧记录
    - 线程安全
    """

    def __init__(self, db_path: Path | str | None = None, max_size: int = 2000):
        """
        初始化 SQLite 存储

        Args:
            db_path: 数据库文件路径
            max_size: 最大存储条数
        """
        self.db_path = Path(db_path) if db_path is not None else self.get_default_path()
        self.max_size = max_size
        self._lock = Lock()
        self._init_db()

    def _get_conn(self) -> sqlite3.Connection:
        """获取数据库连接"""
        conn = sqlite3.connect(str(self.db_path), timeout=10)
        conn.row_factory = sqlite3.Row
        conn.create_function("legacy_device", 1, device_key, deterministic=True)
        return conn

    def _init_db(self) -> None:
        """初始化数据库表"""
        with self._get_conn() as conn:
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
                    package TEXT,
                    created_at REAL DEFAULT (strftime('%s', 'now'))
                )
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_timestamp ON traffic(timestamp DESC)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_domain ON traffic(domain)
            """)
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_status ON traffic(status)
            """)
            _migrate_attribution_columns(conn)
            init_device_schema(conn)
            # Must come after the migration — an old DB has no client_port column
            # until then. The attribution sampler runs this UPDATE's WHERE clause
            # once a second; without the index it is a full table scan that has to
            # walk every row's body overflow pages to reach the trailing columns.
            #
            # 必须放在迁移之后——老库在迁移前还没有 client_port 列。归属采样器
            # 每秒执行一次带这个条件的 UPDATE；没有索引就是全表扫描，而且要穿过
            # 每一行的 body 溢出页才能读到排在最后的那两列。
            conn.execute("""
                CREATE INDEX IF NOT EXISTS idx_client_port ON traffic(client_port)
            """)
            conn.commit()

    def add(self, record: TrafficRecord) -> None:
        """
        添加流量记录

        Args:
            record: 流量记录
        """
        with self._lock:
            with self._get_conn() as conn:
                conn.execute("""
                    INSERT OR REPLACE INTO traffic (
                        id, timestamp, method, url, domain, status,
                        resource_type, size, time_ms, request_headers,
                        request_body, request_body_size, response_headers,
                        response_body, timing, error, client_port, package, client_ip, device_key
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """, (
                    record.id,
                    record.timestamp,
                    record.method,
                    record.url,
                    record.domain,
                    record.status,
                    record.resource_type,
                    record.size,
                    record.time_ms,
                    json.dumps(record.request_headers),
                    record.request_body,
                    record.request_body_size,
                    json.dumps(record.response_headers),
                    record.response_body,
                    json.dumps(record.timing),
                    record.error,
                    record.client_port,
                    record.package,
                    record.client_ip,
                    device_key(record.client_ip),
                ))
                conn.commit()

                # 清理旧记录
                self._cleanup(conn)

    def _cleanup(self, conn: sqlite3.Connection) -> None:
        """清理超出容量的旧记录"""
        count = conn.execute("SELECT COUNT(*) FROM traffic").fetchone()[0]
        if count > self.max_size:
            # 删除最旧的记录
            delete_count = count - self.max_size
            conn.execute("""
                DELETE FROM traffic WHERE id IN (
                    SELECT id FROM traffic ORDER BY timestamp ASC LIMIT ?
                )
            """, (delete_count,))
            conn.commit()

    def query(
        self,
        limit: int = 10,
        offset: int = 0,
        filter_domain: str | None = None,
        filter_type: str | None = None,
        filter_status: str | None = None,
        filter_url: str | None = None,
        start_time: float | None = None,
        end_time: float | None = None,
        filter_package: str | None = None,
        after_id: str | None = None,
        filter_client_ip: str | None = None,
    ) -> list[TrafficRecord]:
        """
        查询流量记录

        Args:
            limit: 返回最近的 N 条，最大 10
            offset: 跳过前 N 条记录，用于分页
            filter_domain: 按域名筛选，支持通配符
            filter_type: 按资源类型筛选
            filter_status: 按状态码筛选
            filter_url: 按 URL 正则匹配
            filter_package: 按应用包名筛选
            after_id: 仅返回该记录时间戳之后的记录；不存在时忽略

        Returns:
            匹配的流量记录列表，按时间倒序
        """
        # 限制最大返回数量为 10
        limit = min(limit, 10)

        scope, params = _scope(filter_client_ip)
        conditions = [scope]

        if filter_domain:
            # 将通配符转换为 SQL LIKE 模式
            pattern = filter_domain.replace("*", "%")
            conditions.append("domain LIKE ?")
            params.append(pattern)

        if filter_type:
            conditions.append("LOWER(resource_type) = LOWER(?)")
            params.append(filter_type)

        if filter_package:
            conditions.append("package = ?")
            params.append(filter_package)

        if filter_status:
            status_condition = self._build_status_condition(filter_status)
            if status_condition:
                conditions.append(status_condition[0])
                params.extend(status_condition[1])

        if filter_url:
            # SQLite 不支持正则，使用 LIKE
            conditions.append("url LIKE ?")
            params.append(f"%{filter_url}%")

        if start_time is not None:
            conditions.append("timestamp >= ?")
            params.append(start_time)

        if end_time is not None:
            conditions.append("timestamp <= ?")
            params.append(end_time)

        with self._get_conn() as conn:
            if after_id is not None:
                cursor = conn.execute(
                    "SELECT timestamp FROM traffic WHERE id = ?", (after_id,)
                ).fetchone()
                if cursor is not None:
                    conditions.append("timestamp > ?")
                    params.append(cursor["timestamp"])

            where_clause = " AND ".join(conditions) if conditions else "1=1"
            # CONNECT 是 HTTPS 建隧道，不是业务请求；TLS 握手失败仍要保留。
            where_clause = (
                f"({where_clause}) AND "
                "(UPPER(method) != 'CONNECT' OR UPPER(resource_type) = 'TLS')"
            )
            params.extend([limit, offset])
            rows = conn.execute(f"""
                SELECT * FROM traffic
                WHERE {where_clause}
                ORDER BY timestamp DESC
                LIMIT ? OFFSET ?
            """, params).fetchall()

            return [self._row_to_record(row) for row in rows]

    def _build_status_condition(self, pattern: str) -> tuple[str, list] | None:
        """构建状态码查询条件"""
        pattern = pattern.strip().lower()

        # 精确匹配
        if pattern.isdigit():
            return ("status = ?", [int(pattern)])

        # 范围匹配：200-299
        if "-" in pattern:
            try:
                start, end = pattern.split("-")
                return ("status BETWEEN ? AND ?", [int(start), int(end)])
            except ValueError:
                return None

        # xx 模式：2xx, 4xx, 5xx
        if pattern.endswith("xx") and len(pattern) == 3:
            try:
                prefix = int(pattern[0])
                return ("status BETWEEN ? AND ?", [prefix * 100, prefix * 100 + 99])
            except ValueError:
                return None

        return None

    def get_by_id(self, record_id: str) -> TrafficRecord | None:
        """根据 ID 获取记录"""
        with self._get_conn() as conn:
            scope, params = _scope()
            row = conn.execute(
                f"SELECT * FROM traffic WHERE id = ? AND {scope}", [record_id, *params]
            ).fetchone()

            if row:
                return self._row_to_record(row)
            return None

    def devices(self) -> list[dict]:
        # Keep every device that has connected or has captured traffic until the
        # user explicitly deletes it, preferring any still-open socket's port.
        #
        # 只要连接过或存在抓包数据的设备都会一直展示，直到用户手动删除；同一 IP 优先展示仍在线的最新端口。
        with self._get_conn() as conn:
            scope, params = _scope()
            devices = {
                row["ip"]: {"ip": row["ip"], "port": row["port"], "connected": False}
                for row in conn.execute(
                    f"""SELECT {_SOURCE} AS ip, client_port AS port, MAX(timestamp)
                        FROM traffic WHERE client_ip IS NOT NULL AND {scope}
                        GROUP BY ip""", params
                )
            }
            conn_rows = conn.execute(
                """SELECT ip, port, pid, active FROM device_connections
                   ORDER BY active ASC, connected_at ASC, rowid ASC"""
            ).fetchall()
            name_rows = conn.execute("SELECT ip, name FROM device_names").fetchall()
        live_pids = {row["pid"] for row in conn_rows if row["active"] and is_pid_alive(row["pid"])}
        for row in conn_rows:
            ip = row["ip"]
            # Old health probes left persistent sockets. Only actual traffic
            # can create a computer tab, even when the system proxy is enabled.
            #
            # 旧版健康检查会留下连接记录，开启系统代理后也只用真实请求生成本机标签。
            if is_local(ip):
                continue
            device = devices.setdefault(ip, {"ip": ip, "port": row["port"], "connected": False})
            device["port"] = row["port"]
            if row["active"] and row["pid"] in live_pids:
                device["connected"] = True
        for row in name_rows:
            if row["ip"] in devices:
                devices[row["ip"]]["name"] = row["name"]
        for key, label in ((COMPUTER, "本机"), (ADB, "Android · USB 转发")):
            if key in devices:
                devices[key].update(name=label, group=True)
        return sorted(devices.values(), key=lambda device: device["ip"])

    def clear_device_traffic(self, client_ip: str) -> int:
        """Delete this peer's requests across all ports and retain its connection state.

        清除该设备各个源端口的抓包记录，保留设备连接状态，后续请求仍出现在原 Tab。
        """
        with self._lock, self._get_conn() as conn:
            scope, params = _scope(client_ip)
            return conn.execute(f"DELETE FROM traffic WHERE {scope}", params).rowcount

    def remove_device(self, client_ip: str) -> int:
        """Remove a device tab and all of its stored traffic and metadata.

        删除设备及其全部抓包数据和元信息；后续若该设备再次产生流量或连接会自动重新出现。
        """
        with self._lock, self._get_conn() as conn:
            scope, params = _scope(client_ip)
            cleared = conn.execute(f"DELETE FROM traffic WHERE {scope}", params).rowcount
            conn.execute("DELETE FROM device_connections WHERE ip = ?", (client_ip,))
            conn.execute("DELETE FROM device_names WHERE ip = ?", (client_ip,))
            return cleared

    def clear(self, *, visible_only: bool = False) -> int:
        """Empty the table and hand the freed pages back to the filesystem.

        DELETE alone only marks pages free, so a database that once held large
        bodies stays that size forever — one local db had grown to 527 MB while
        holding 123 rows. VACUUM must run outside a transaction, hence the
        commit first.

        清空记录并把释放的页还给文件系统。
        只 DELETE 仅把页标记为空闲，存过大 body 的库会一直维持原来的体积——
        本地曾出现只有 123 行却占 527MB 的情况。VACUUM 必须在事务外执行，
        所以先 commit。
        """
        with self._lock:
            with self._get_conn() as conn:
                # The UI cannot clear hidden computer history. Keep the MCP
                # global clear contract and report the actual deleted count.
                #
                # 页面清空全部设备时保留已隐藏的本机历史；MCP 仍全量清空，并返回实际条数。
                scope, params = _scope() if visible_only else ("1", [])
                count = conn.execute(f"DELETE FROM traffic WHERE {scope}", params).rowcount
                conn.execute("DELETE FROM device_names")
                conn.execute("DELETE FROM device_connections WHERE active = 0")
                conn.commit()
                try:
                    conn.execute("VACUUM")
                except sqlite3.Error:
                    pass
                return count

    def __len__(self) -> int:
        """返回当前记录数"""
        with self._get_conn() as conn:
            scope, params = _scope()
            return conn.execute(
                f"SELECT COUNT(*) FROM traffic WHERE {scope}", params
            ).fetchone()[0]

    def _row_to_record(self, row: sqlite3.Row) -> TrafficRecord:
        """将数据库行转换为 TrafficRecord"""
        return TrafficRecord(
            id=row["id"],
            timestamp=row["timestamp"],
            method=row["method"],
            url=row["url"],
            domain=row["domain"],
            status=row["status"],
            resource_type=row["resource_type"],
            size=row["size"],
            time_ms=row["time_ms"],
            request_headers=json.loads(row["request_headers"] or "{}"),
            request_body=row["request_body"],
            request_body_size=row["request_body_size"] or 0,
            response_headers=json.loads(row["response_headers"] or "{}"),
            response_body=row["response_body"],
            timing=json.loads(row["timing"] or "{}"),
            error=row["error"],
            client_port=row["client_port"],
            package=row["package"],
            client_ip=row["client_ip"],
        )

    def search(
        self,
        keyword: str,
        search_in: list[str] | None = None,
        method: str | None = None,
        domain: str | None = None,
        context_chars: int = 150,
        limit: int = 10,
        filter_client_ip: str | None = None,
    ) -> list[dict]:
        """
        搜索流量记录

        Args:
            keyword: 搜索关键词
            search_in: 搜索范围列表，可选值:
                - "url": URL
                - "request_headers": 请求头
                - "request_body": 请求体
                - "response_headers": 响应头
                - "response_body": 响应体
                - "all": 所有字段（默认）
            method: 限定 HTTP 方法 (GET/POST)
            domain: 限定域名（支持通配符 %）
            context_chars: 返回匹配内容前后字符数
            limit: 最多返回几条匹配

        Returns:
            匹配结果列表，每个元素包含 request_id, url, matched_in, snippet 等
        """
        if search_in is None or "all" in search_in:
            search_in = ["url", "request_headers", "request_body", "response_headers", "response_body"]

        # 构建基础查询条件
        scope, base_params = _scope(filter_client_ip)
        base_conditions = [scope]

        if method:
            base_conditions.append("UPPER(method) = UPPER(?)")
            base_params.append(method)

        if domain:
            pattern = domain.replace("*", "%")
            base_conditions.append("domain LIKE ?")
            base_params.append(pattern)

        base_where = " AND ".join(base_conditions) if base_conditions else "1=1"

        matches = []

        with self._get_conn() as conn:
            # 对每个搜索字段进行查询
            for field in search_in:
                if field == "url":
                    sql = f"""
                        SELECT id, url, method, domain, size, package, client_ip, client_port,
                               'url' as matched_in,
                               url as matched_content
                        FROM traffic
                        WHERE {base_where} AND url LIKE ?
                        ORDER BY timestamp DESC
                        LIMIT ?
                    """
                    params = base_params + [f"%{keyword}%", limit]

                elif field == "request_headers":
                    sql = f"""
                        SELECT id, url, method, domain, size, package, client_ip, client_port,
                               'request_headers' as matched_in,
                               request_headers as matched_content
                        FROM traffic
                        WHERE {base_where} AND request_headers LIKE ?
                        ORDER BY timestamp DESC
                        LIMIT ?
                    """
                    params = base_params + [f"%{keyword}%", limit]

                elif field == "request_body":
                    sql = f"""
                        SELECT id, url, method, domain, size, package, client_ip, client_port,
                               'request_body' as matched_in,
                               CAST(request_body AS TEXT) as matched_content,
                               LENGTH(request_body) as field_size
                        FROM traffic
                        WHERE {base_where} AND CAST(request_body AS TEXT) LIKE ?
                        ORDER BY timestamp DESC
                        LIMIT ?
                    """
                    params = base_params + [f"%{keyword}%", limit]

                elif field == "response_headers":
                    sql = f"""
                        SELECT id, url, method, domain, size, package, client_ip, client_port,
                               'response_headers' as matched_in,
                               response_headers as matched_content
                        FROM traffic
                        WHERE {base_where} AND response_headers LIKE ?
                        ORDER BY timestamp DESC
                        LIMIT ?
                    """
                    params = base_params + [f"%{keyword}%", limit]

                elif field == "response_body":
                    sql = f"""
                        SELECT id, url, method, domain, size, package, client_ip, client_port,
                               'response_body' as matched_in,
                               CAST(response_body AS TEXT) as matched_content,
                               LENGTH(response_body) as field_size
                        FROM traffic
                        WHERE {base_where} AND CAST(response_body AS TEXT) LIKE ?
                        ORDER BY timestamp DESC
                        LIMIT ?
                    """
                    params = base_params + [f"%{keyword}%", limit]

                else:
                    continue

                rows = conn.execute(sql, params).fetchall()

                for row in rows:
                    matched_content = row["matched_content"] or ""
                    # sqlite3.Row doesn't have .get(), use try/except
                    try:
                        field_size = row["field_size"] or len(matched_content)
                    except (KeyError, IndexError):
                        field_size = len(matched_content)

                    # 提取片段
                    snippet = self._extract_snippet(matched_content, keyword, context_chars)

                    # 计算匹配位置
                    match_position = matched_content.lower().find(keyword.lower())

                    matches.append({
                        "request_id": row["id"],
                        "url": row["url"],
                        "method": row["method"],
                        "domain": row["domain"],
                        "response_size": row["size"],
                        # The UI filters search results by package too, so the
                        # column has to travel with every match — all five
                        # SELECTs above carry it.
                        #
                        # 界面也会按包名过滤搜索结果，所以每条匹配都得带上这一列
                        # ——上面 5 条 SELECT 都要取它。
                        "package": row["package"],
                        "client_ip": row["client_ip"],
                        "client_port": row["client_port"],
                        "matched_in": row["matched_in"],
                        "snippet": snippet,
                        "match_position": match_position,
                        "field_size": field_size,
                    })

                    if len(matches) >= limit:
                        break

                if len(matches) >= limit:
                    break

        return matches[:limit]

    def _extract_snippet(self, content: str, keyword: str, context_chars: int) -> str:
        """提取包含关键词的片段"""
        if not content:
            return ""

        # 查找关键词位置（不区分大小写）
        lower_content = content.lower()
        lower_keyword = keyword.lower()
        pos = lower_content.find(lower_keyword)

        if pos == -1:
            return content[:context_chars * 2] + "..." if len(content) > context_chars * 2 else content

        # 计算片段范围
        start = max(0, pos - context_chars)
        end = min(len(content), pos + len(keyword) + context_chars)

        snippet = content[start:end]

        # 添加省略号
        if start > 0:
            snippet = "..." + snippet
        if end < len(content):
            snippet = snippet + "..."

        return snippet

    def read_body(
        self,
        request_id: str,
        field: str,
        offset: int = 0,
        length: int = 4000,
    ) -> dict | None:
        """
        分片读取请求体或响应体

        Args:
            request_id: 请求 ID
            field: 读取字段 ("request_body" | "response_body")
            offset: 起始位置
            length: 读取长度

        Returns:
            包含 content, offset, total_size, has_more 的字典
        """
        # 防止 SQL 注入：只允许特定字段名
        if field not in ("request_body", "response_body"):
            return None
        
        with self._get_conn() as conn:
            # A cached inspector ID must not expose hidden traffic after toggling.
            #
            # 关闭本机抓包后，已缓存的请求 ID 也不能再读到被隐藏的正文。
            scope, params = _scope()
            row = conn.execute(
                f"SELECT {field} AS body FROM traffic WHERE id = ? AND {scope}",
                [request_id, *params],
            ).fetchone()

            if not row:
                return None

            body = row["body"]

            if body is None:
                return {
                    "content": "",
                    "offset": 0,
                    "length": 0,
                    "total_size": 0,
                    "has_more": False,
                }

            # 转换为字符串
            if isinstance(body, bytes):
                try:
                    body_str = body.decode("utf-8")
                except UnicodeDecodeError:
                    body_str = body.decode("latin-1")
            else:
                body_str = str(body)

            # 提取片段
            content = body_str[offset:offset + length]
            has_more = offset + length < len(body_str)

            return {
                "content": content,
                "offset": offset,
                "length": len(content),
                "total_size": len(body_str),
                "has_more": has_more,
            }

    @classmethod
    def get_default_path(cls) -> Path:
        """获取默认数据库路径"""
        env = os.environ.get("MITMPROXY_DB_PATH")
        return Path(env) if env else DEFAULT_DB_PATH

    @classmethod
    def exists(cls, db_path: Path | str | None = None) -> bool:
        """检查数据库文件是否存在"""
        if db_path is None:
            db_path = cls.get_default_path()
        return Path(db_path).exists()
