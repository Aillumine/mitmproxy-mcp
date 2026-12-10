import re
import sqlite3


def init_device_schema(conn: sqlite3.Connection) -> None:
    conn.execute("""CREATE TABLE IF NOT EXISTS device_connections (
        id TEXT PRIMARY KEY, ip TEXT NOT NULL, port INTEGER NOT NULL,
        connected_at REAL NOT NULL, pid INTEGER NOT NULL, active INTEGER NOT NULL
    )""")
    conn.execute("""CREATE TABLE IF NOT EXISTS device_names (
        ip TEXT PRIMARY KEY, name TEXT NOT NULL
    )""")
    conn.execute("""CREATE INDEX IF NOT EXISTS idx_traffic_endpoint
                    ON traffic(client_ip, timestamp DESC, client_port)""")


def reported_device_name(headers: dict[str, str]) -> str:
    # Wi-Fi clients may have no ADB transport. Use only model information
    # actually supplied by a client; generic browser versions identify no model.
    #
    # 纯 Wi-Fi 设备可能没有 ADB 连接，仅采信请求中明示的型号，浏览器版本无法识别设备。
    fields = {key.lower(): value for key, value in headers.items()}
    model = (fields.get("sec-ch-ua-model") or fields.get("x-device-model") or "").strip(
        '" '
    )
    if not model:
        match = re.search(
            r"Android [^();]+;(?: [a-z]{2}[-_][A-Z]{2};)? ([^();]+?) Build/",
            fields.get("user-agent", ""),
        )
        model = match[1].strip() if match else ""
    if not model:
        return ""
    brand = fields.get("x-device-brand", "").strip()
    label = model if model.lower().startswith(brand.lower()) else f"{brand} {model}"
    return label[:120]
