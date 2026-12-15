# MITM Proxy MCP

基于 MCP (Model Context Protocol) 的代理抓包服务，带本机网页控制台。支持 Android / iOS 真机与模拟器，以及 Mac 本机流量；Cursor 和浏览器都能查看、搜索、Mock HTTP/HTTPS 与 WebSocket。

## 功能特点

- **本机网页**：Traffic / Mock / Android / iOS / Proxy，与 MCP 共用所选目录里的数据库
- **抓包**：HTTP/HTTPS，按域名、状态码、资源类型筛选；CONNECT 隧道不进列表
- **WebSocket**：握手记成 `wss://`，后续帧单独入库；Socket.IO 可看 `0{sid}` / 事件；去掉 `permessage-deflate` 以免 App 连不上
- **分类与预览**：顶栏 HTTP / Socket / HTML / JS / CSS / Image / Media；HTML body 可在原文和渲染之间切换
- **智能搜索**：搜索请求/响应内容，大响应分片读取
- **AI 驱动**：用自然语言让助手分析接口、加 Mock
- **默认不改 Mac 系统代理**：`proxy` / `--proxy` 只听 `8888`，真机请走 adb reverse 或设备 Wi‑Fi

## 架构

```
┌─────────────┐  stdio   ┌──────────────────┐
│ Cursor/IDE  │ ◄──────► │ mitmproxy-mcp    │
└─────────────┘          │ (探测/转发/fallback)│
                         └────────┬─────────┘
                                  │ HTTP Bearer
                                  ▼
┌─────────────┐          ┌──────────────────┐     spawn
│ 本机浏览器   │ ◄──────► │ mitmproxy-control│ ──────────► mitmdump
└─────────────┘  cookie  │ ~/.mitmscope/*   │
                         └──────────────────┘
                                  ▲
                                  │ HTTP/HTTPS/WSS
                         ┌────────┴─────────┐
                         │ 模拟器 / 真机 / Mac │
                         └──────────────────┘
```

- **MCP 服务**（`mitmproxy-mcp`）：Cursor 通过 stdio 调用；启动时自动探测控制服务，健康则 HTTP 转发，否则 fallback 直调 `tools/*`
- **控制服务**（`mitmproxy-control`）：本地 FastAPI 服务，托管本机网页、管理代理进程与流量/Mock 数据
- **代理进程**（`mitmproxy-start` / mitmdump）：实际抓包；控制服务模式下由 `proxy_start` 或 `--proxy` 拉起

**Fallback：** 无健康控制服务时，MCP 行为与旧版一致（直调 `tools/*`，默认 `/tmp/*.db`）。

### 数据目录 `~/.mitmscope/`

控制服务默认使用以下目录。T3 Code 可单独更改两个数据库的位置。

| 文件 | 说明 |
|------|------|
| `traffic.db` | 流量 SQLite 库 |
| `mock.db` | Mock 规则库 |
| `throttle.json` | 弱网档位（off / 4g / 3g / 2g），仅对非本机客户端生效 |
| `runtime.json` | 控制服务运行时信息（含 Bearer token、端口、抓包目标） |
| `control.log` | 控制服务日志 |

> 不自动迁移 `/tmp` 旧库；需要历史数据请手动复制或重新抓包。

### T3 Code 桌面端（macOS）

使用已集成 MITMScope 的 T3 Code 版本。在本仓库根目录运行以下命令。

```sh
./scripts/install-desktop.sh
```

安装脚本使用 uv 将助手和控制台安装到 `~/.local/share/mitmscope/`，安装后可以移动源码目录。更新助手时再次运行脚本。

T3 Code 打开时会复用正在运行的控制服务，必要时在后台启动。点「查看 → 网络抓包」、按 `⌥⌘T` 或点左侧边栏底部的波形图标，即可在应用内查看控制台。要和代码并排查看，点页面右上角的「在独立窗口中打开」。窗口就绪后，主窗口会回到原来的工作页。重复打开会唤起已有窗口。

在「设置 → 通用 → 侧边栏 → 导航项」勾选或隐藏「网络抓包」，不影响菜单和快捷键。「设置 → 设备 → 网络抓包」管理服务状态、自动启动和数据库目录。退出 T3 或关闭自动启动会保留运行中的共享服务。只打开控制台不会启动已停止的抓包，也不会更改系统或设备代理。

在「数据库文件夹」选择可写目录。选择「重启并应用」会短暂中断共享服务，随后恢复之前的抓包状态。如果暂不重启，下次启动时将从该目录打开或创建 `traffic.db` 和 `mock.db`。旧文件留在原处，可重新选择原目录。设置保存在 `~/.mitmscope/desktop.json`。如果旧版控制服务不支持重启，请先在原客户端正常退出它，再从 T3 启动。

T3 的 MCP 服务器可直接使用本仓库 `.venv/bin/mitmproxy-mcp` 的绝对路径，环境变量设为 `MITMSCOPE_REQUIRE_CONTROL=1`。此模式在会话内复用本机连接，控制服务不可用时报告错误，避免访问另一份临时库。

### 本机网页

控制服务托管一个本机网页控制台（流量 / Mock / 代理 / 设备），与 MCP **共用同一套** 数据库（`traffic.db`、`mock.db`）。

```bash
# 构建前端（产物写入 Python 包内的 webui/）
cd web && npm run build

# 启动控制服务
uv run mitmproxy-control
```

启动日志会打印 `UI: http://127.0.0.1:{port}/`，用浏览器打开该地址即可。需要自动打开浏览器时加 `--open`：

```bash
# 日常一条命令：网页控制台 + 抓包代理 + 打开浏览器
uv run mitmproxy-control --proxy
# 或全局别名 / 入口：
proxy
uv run proxy
```

`--proxy` 会启动控制服务、打开本机网页，并在后台拉起 `mitmproxy-start`（不另开终端、默认不改 Mac 系统代理）。只要网页、不要代理时用 `uv run mitmproxy-control --open`。

MCP 自动拉起控制服务时**不会**带 `--open` / `--proxy`，也不会弹出浏览器。在本机网页点「启动」也可以再拉起代理。

网页顶部的「设备连接地址」会列出当前活动网卡及 IPv4 地址，自动模式优先 Wi-Fi。USB 网线和 Wi-Fi 同时连接时，选择手机能够访问的网卡并复制地址，在手机 Wi-Fi 设置中手动填写代理。网卡偏好保存在 `~/.mitmscope/proxy-address.json`，DHCP 地址变化后会随轮询更新；手动选定的网卡断开时会提示重新选择。这项选择仅影响地址展示，不修改代理监听、系统路由或手机设置。

**Traffic 页：**

| 能力 | 说明 |
|------|------|
| 分类 | 全部 / HTTP / Socket / HTML / JS / CSS / Image / Media |
| 分组 | 按 `https://host/` 与 `wss://host/` 折叠 |
| WebSocket | 握手 `GET 101` + 后续 `WS` 帧；Socket.IO 前缀（如 `42[...]`）会格式化里面的 JSON |
| HTML | Response 可切 **原文** / **HTML**（沙箱渲染，不跑脚本） |
| 复制 | cURL、接口 path、请求/响应头与参数 |
| 清空 | 用页面 Clear；**重启代理不会清库** |

图片 / 视频 / 音频走流式转发，列表里仍有 URL，body 可能为空。真机抓包时**不要**勾顶栏 `setup_proxy`。

### WebSocket Mock（WS / WSS）

Mock 页的「规则类型」支持三种模式，规则均可启停、编辑和导入导出；通过 MCP 添加后点「刷新规则」即可看到。

- **HTTP 响应**：沿用原来的固定响应行为，仅匹配普通 HTTP 请求。
- **WebSocket 消息**（`mock_type=ws_message`）：保留真实连接，按 WS URL、消息方向和文本内容匹配，执行替换、丢弃，或丢弃原消息并向发送方回复。替换/回复文本填写在 `response_body`。
- **WebSocket 模拟服务**（`mock_type=ws_server`）：不访问真实目标，由回环服务完成握手及连接后的定时推送。客户端消息响应通过同 URL 的消息规则配置（方向「客户端 → 服务端」、动作「向发送方回复」）。

WS 规则的 URL 使用 `ws://` / `wss://`；握手里的 `http://` / `https://` 会先转换再匹配，不使用 HTTP Method 字段。URL 和消息内容均支持 contains（含 `*` 通配符）、exact、regex。每条消息只执行首条命中规则，最近更新的规则优先；注入回复跳过匹配以免递归。

例如，通过 `mock_add` 创建离线 Socket.IO 服务：

```json
{
  "name": "本地聊天 Socket.IO",
  "url_pattern": "wss://example.com/socket.io/",
  "response_body": "",
  "mock_type": "ws_server",
  "ws_config": {
    "protocol": "socketio",
    "messages": [{"body": "42[\"ready\",{\"mock\":true}]", "delay_ms": 100}],
    "ping_interval_ms": 25000,
    "ping_timeout_ms": 20000
  }
}
```

再创建一条收到事件后回复的规则：

```json
{
  "name": "模拟聊天回复",
  "url_pattern": "wss://example.com/socket.io/",
  "response_body": "42[\"reply\",{\"text\":\"模拟回复\"}]",
  "mock_type": "ws_message",
  "ws_config": {
    "direction": "client",
    "action": "reply",
    "message_pattern": "42[\"chat\",",
    "message_match_type": "contains"
  }
}
```

原生 WebSocket 服务使用 `protocol=raw`。`messages` 中每条 `delay_ms` 是距上一条推送的延迟；Socket.IO 的推送在 namespace 连接完成后开始，自动处理 Engine.IO open、Socket.IO namespace connect 和服务端 ping / 客户端 pong；未按时 pong 会关闭连接。Socket.IO 客户端需使用 **Engine.IO v4、`transports: ['websocket']` 直连**。不支持 polling 升级、v3、二进制附件及自动业务 ACK；可用消息规则显式返回事件或 ACK 文本。

消息规则仅处理 UTF-8 文本；真实连接的二进制消息透传。服务配置在握手时捕获，编辑或停用只影响新连接；消息规则在现有连接上实时生效。流量详情通过 `X-Mock-Rule` 标记命中的规则。

更新代码后需重启控制服务和代理，浏览器重新加载新资源。代理现在使用 lazy 连接策略，离线 WSS 不会为了握手提前连接真实目标；手动运行 addon 时也需设置 `--set connection_strategy=lazy`。

### 中途卡顿与断连

Mock 页选择 **WebSocket 故障**（`mock_type=ws_fault`），即可对真实 WS/WSS 或离线模拟连接注入故障；也作用于 Mac 本机连接。它按 URL 精确限定场景，不依赖 Proxy 页仅面向非本机客户端的整体弱网档位。

- `delay`：消息原样延迟，基础时长为规则的 `delay_ms`；`jitter_ms` 表示正负随机抖动，实际时长最低为 0。可用 `probability` 模拟部分消息随机卡顿。
- `pause`：暂停业务消息 `duration_ms` 后恢复，按每个方向原有顺序发送，正文与二进制类型不变。
- `close`：向两端发送合法 WebSocket 关闭帧，可配置 `close_code` 和 `close_reason`。
- `abort`：不发送 WebSocket 关闭帧，突然切断传输，用于验证异常断连和重连。它不保证底层 TCP RST，也不等同于系统断网。

两种触发方式：`trigger=messages` 时，按 `direction` 统计消息，`after_messages=N` 表示先通过 N 条；延迟/暂停从第 N+1 条开始，关闭/中断在第 N 条实际发出后发生。N=0 的关闭/中断在建连后立即执行。`trigger=time` 时，`after_ms` 从 WebSocket 建立后计时，即使连接空闲也能触发；暂停时间窗结束后到达的消息不会再受这次暂停影响。

例如“先正常接收 5 条消息，随后暂停 10 秒再恢复”：

```json
{
  "name": "回复中途卡住十秒",
  "url_pattern": "wss://example.com/socket.io/",
  "response_body": "",
  "mock_type": "ws_fault",
  "ws_config": {
    "direction": "server",
    "trigger": "messages",
    "after_messages": 5,
    "action": "pause",
    "duration_ms": 10000,
    "preserve_heartbeat": true
  }
}
```

再添加同 URL 的故障规则即可叠加“连接建立 30 秒后突然断开”：

```json
{
  "name": "三十秒后突然断连",
  "url_pattern": "wss://example.com/socket.io/",
  "response_body": "",
  "mock_type": "ws_fault",
  "ws_config": {"trigger": "time", "after_ms": 30000, "action": "abort"}
}
```

`preserve_heartbeat` 默认 true：Socket.IO 的 open/connect 和心跳消息不计入业务条数，并可越过积压的业务消息；设为 false 可压出心跳超时。原生 WebSocket ping/pong 控制帧始终由协议层透传，测试这类连接丢失请使用 `abort`。`direction` 支持 client/server/both（默认 server），both 的消息合计计数；关闭与中断总是结束整条连接。

`probability` 取 0–1，默认 1；暂停、关闭、中断每条连接抽取一次概率且最多执行一次，延迟则逐条消息抽取。可选 `seed` 为 0–4294967295 的整数，固定它可复现随机序列。多条故障规则可叠加：延迟取较晚的放行时刻，暂停时间窗取并集；计时断连会丢弃仍在积压的消息。

故障配置在握手完成时捕获，编辑或停用后需**重新连接**；重新连接会重置条数、计时器和随机状态。断连会清理排队任务。每条连接最多暂存 1000 条或 8 MiB 消息，超出时用 1009 关闭，避免长时间卡顿耗尽内存。延迟重放的流量详情通过 `X-Mock-Rule` 标识故障规则，Mock 列表的 Hits 显示实际触发次数。

### 真机抓包：禁止 Mac 系统代理

真机（Android / iOS）抓包时，**不会也不应**设置 Mac Wi-Fi 系统代理，避免污染本机网络。推荐路径：mitm 只监听 + `android_reverse_proxy` / 设备 Wi-Fi 指向 Mac IP。

| 抓包目标 | Mac 系统代理（`setup_proxy`） |
|----------|-------------------------------|
| `device`（真机） | **强制禁止** |
| `simulator`（模拟器） | 默认 `false`；仅用户显式要求才允许 |
| `mac`（仅本机） | 默认 `false`；仅用户显式要求才允许 |

## 快速开始

### 1. 环境要求

- Python 3.11+
- [uv](https://github.com/astral-sh/uv) (Python 包管理器)
- 改本机网页时需要 Node.js 18+（`cd web && npm run build`）

**安装 uv：**

```bash
# macOS
curl -LsSf https://astral.sh/uv/install.sh | sh

# 或通过 pip
pip install uv
```

### 2. 手动克隆

```bash
git clone --branch main https://github.com/Aillumine/mitmproxy-mcp.git
cd mitmproxy-mcp
bash install-skill.sh
```

手动安装会先把克隆目录更新到远端 `main`，再按该提交的 `uv.lock` 安装依赖和随仓库发布的网页。再次执行同一命令即可升级。如果需要保留开发目录中的改动，可通过 `MITMPROXY_MCP_DIR` 指定独立安装目录。

### 3. 一键安装（推荐）

**远程安装（无需手动 clone，直接运行）：**

```bash
curl -fsSL https://raw.githubusercontent.com/Aillumine/mitmproxy-mcp/main/install.sh | bash
```

首次运行会将 `main` 克隆到 `~/.mitmproxy-mcp`。再次运行会更新该目录里的 `main`，也会将早期通过一键安装落在 `dev` 的副本切到 `main`。脚本还会安装依赖、配置 MCP 和安装用户级 Skill，支持 Cursor、Claude Code、Antigravity。

### 4. 手动配置 MCP

将以下内容写入对应 IDE 的配置文件，并将 `/path/mitmproxy-mcp` 替换为实际项目路径。

**Cursor** — `~/.cursor/mcp.json`

```json
{
  "mcpServers": {
    "user-mitmproxy": {
      "command": "uv",
      "args": ["--directory", "/path/mitmproxy-mcp", "run", "mitmproxy-mcp"]
    }
  }
}
```

**Claude Code** — `~/.claude.json`

```json
{
  "mcpServers": {
    "user-mitmproxy": {
      "command": "uv",
      "args": ["--directory", "/path/mitmproxy-mcp", "run", "mitmproxy-mcp"]
    }
  }
}
```

**Antigravity** — `~/.gemini/antigravity/mcp_config.json`

```json
{
  "mcpServers": {
    "user-mitmproxy": {
      "command": "uv",
      "args": ["--directory", "/path/mitmproxy-mcp", "run", "mitmproxy-mcp"]
    }
  }
}
```

### 5. 重启 IDE

配置完成后，重启对应 IDE 使配置生效。

---

## 使用方法

### 第一步：启动代理

有三种启动方式：

**方式一：在 Cursor 中启动（推荐）**

> "启动代理"

Cursor 会调用 `proxy_start`，MCP 会自动探测或拉起 `mitmproxy-control`。默认**不**设置 Mac 系统代理。

**方式二：全局别名（安装后自动配置）**

```bash
proxy
```

安装脚本会在 `~/.zshrc` 中添加 `proxy` 别名（`mitmproxy-control --proxy`：网页 + 后台抓包，**不改** Mac 系统代理）。新终端窗口直接可用。

**方式三：手动启动**

```bash
# 控制服务（MCP 也会自动拉起，通常无需手动运行）
uv run mitmproxy-control
# 同时打开本机网页：uv run mitmproxy-control --open

# 仅启动代理（不设置 Mac 系统代理）
uv run mitmproxy-start
```

<details>
<summary><strong>可选：显式开启 Mac 系统代理</strong>（仅模拟器/本机抓包且用户明确要求时）</summary>

```bash
uv run mitmproxy-start --setup-proxy
# 或在 Cursor 中说「启动代理并设置 Mac 系统代理」
```

关闭时（Ctrl+C 或 `proxy_stop`）会自动恢复系统代理。真机抓包时此选项会被强制否决。

</details>

> 保持代理进程运行，不要关闭。控制服务退出时会清理 `runtime.json` 并尽力停止代理。

### 第二步：配置设备代理

完整触发条件、方案 A/B/C（与 dreaction 同步）见 **[docs/proxy-access-and-dreaction-sync.md](docs/proxy-access-and-dreaction-sync.md)**。

**Android 默认（推荐，免手填 Wi‑Fi）：**

1. 启动代理（`proxy_start`，不要开 Mac 系统代理）
2. `android_list_devices` → `android_reverse_proxy(serial, 8888)`
3. 设备全局代理变为 `127.0.0.1:8888`，经 USB adb reverse 到本机 mitm

**仅在无 adb / 必须无线同网时**：`android_setup_proxy(serial, MacIP, 8888)`，或手动将手机 Wi‑Fi 代理指向 `192.168.x.x:8888`。

**iOS 模拟器**：可跟随 Mac 系统代理（需用户明确要求 `setup_proxy=true`）；否则在模拟器 Wi‑Fi 填 `127.0.0.1:8888`。

**真机抓包不要开启 Mac 系统代理。**

<details>
<summary><strong>手动配置 Mac 系统代理</strong>（仅本机/模拟器且已显式开启 setup_proxy 时）</summary>

1. Mac 系统设置 → 网络 → Wi-Fi → 高级 → 代理
2. 勾选 **网页代理(HTTP)**：`127.0.0.1:8888`
3. 勾选 **安全网页代理(HTTPS)**：`127.0.0.1:8888`
4. 保存

</details>

### 第三步：安装 CA 证书（抓 HTTPS 必须）

**iOS 模拟器证书安装：**
1. 在 iOS 模拟器的 Safari 中访问 `http://mitm.it`
2. 点击 **Apple** 图标下载证书
3. 设置 → 通用 → VPN与设备管理 → 安装描述文件
4. 设置 → 通用 → 关于本机 → 证书信任设置 → 启用 mitmproxy

**Mac 浏览器证书安装（重要！）：**
如果 Mac 系统代理已开启，Mac 浏览器访问 HTTPS 网站也需要安装证书，否则会显示证书错误无法访问。

1. 在 Mac 浏览器（Safari/Chrome）中访问 `http://mitm.it`
2. 点击 **Apple** 图标下载证书（`mitmproxy-ca-cert.pem`）
3. 双击下载的证书文件，打开"钥匙串访问"
4. 找到 `mitmproxy` 证书，双击打开
5. 展开"信任"选项，将"使用此证书时"设置为"始终信任"
6. 关闭窗口，输入密码确认

> **提示**：安装证书后，Mac 浏览器才能正常访问 HTTPS 网站。如果浏览器仍无法打开网页，请检查代理是否正常启动。

---

### 第四步：在 Cursor 中查询流量

在 **Cursor** 中，用自然语言查询流量：

**基础查询：**
> "显示最近的网络请求"
> "显示 /apim/v3/earn/ 的请求"
> "显示所有失败的请求（状态码 4xx 或 5xx）"

**搜索内容：**
> "搜索响应中包含 '收益先锋-BTC' 的请求"
> "搜索 URL 中包含 search 的请求"
> "搜索请求头中包含 X-Token 的请求"

**查看大响应：**
> "读取 req-5 的响应体"
> "继续读取 req-5 响应体，从 4000 开始"

**智能分析：**
> "帮我找持仓列表接口"
> "分析这个 API 的请求参数"

### 第五步：停止抓包

在 Cursor 中说「停止代理」，或运行 `proxy_stop`。若使用了 `--setup-proxy`，Mac 系统代理会自动关闭。

---

## MCP 工具列表

| 工具 | 说明 |
|-----|------|
| `proxy_start` | **启动代理服务**（后台运行，默认不改 Mac 系统代理）|
| `proxy_stop` | **停止代理服务** |
| `proxy_status` | 获取代理状态 |
| `throttle_get` | 获取弱网档位（关闭 / 4G / 3G / 2G）|
| `throttle_set` | 设置弱网档位（代理运行中立即生效，**只影响连接的设备，不影响 Mac 本机**）|
| `traffic_list` | 列出流量（支持域名/状态码/类型筛选）|
| `traffic_search` | 搜索流量内容（URL/请求头/请求体/响应头/响应体）|
| `traffic_get_detail` | 获取请求元数据（请求头、响应头等）|
| `traffic_read_body` | 分片读取大响应体 |
| `traffic_clear` | 清空流量记录 |
| `get_cert_info` | 获取证书安装指南 |

### 快速启动代理

在 Cursor 中直接对话即可，MCP 会自动管理控制服务与代理：

> "启动代理"
> "启动代理并设置 Mac 系统代理"（仅模拟器/本机；真机会被否决）
> "停止代理"

---

## 常见问题

### Q: iOS 模拟器配置代理后无法连接网络？

1. 确认代理已启动（检查终端窗口）
2. 确认 Mac 系统代理设置正确（127.0.0.1:8888）
3. 检查代理是否监听 0.0.0.0（而不是仅 localhost）
4. 确认已安装并信任 mitmproxy CA 证书

### Q: 能抓到 HTTP 但抓不到 HTTPS？

需要在 iOS 模拟器中安装 CA 证书。在 Safari 中访问 `http://mitm.it` 下载安装，并在证书信任设置中启用。

### Q: 安装了证书但某些请求还是失败？

- 确认证书已在"证书信任设置"中启用
- 部分服务可能有 SSL Pinning（证书锁定），需要特殊处理

### Q: Mac 浏览器打开代理后无法访问网页？

**可能原因：**

1. **未安装 CA 证书**（最常见）
   - Mac 浏览器访问 HTTPS 网站需要安装 mitmproxy CA 证书
   - 在浏览器中访问 `http://mitm.it` 下载证书并安装到钥匙串
   - 将证书设置为"始终信任"

2. **代理未正确启动**
   - 检查代理进程是否在运行：`lsof -i :8888`
   - 检查代理日志是否有错误
   - 尝试手动在终端运行 `uv run mitmproxy-start` 查看错误信息

3. **端口被占用**
   - 检查端口是否被其他进程占用：`lsof -i :8888`
   - 使用 `proxy_stop` 停止旧代理，或使用 `--port` 指定其他端口

4. **系统代理设置错误**
   - 确认代理地址为 `127.0.0.1:8888`（不是其他 IP）
   - 确认 HTTP 和 HTTPS 代理都已启用

### Q: 响应太大，MCP 无法返回？

使用 `traffic_search` 搜索关键词定位，然后用 `traffic_read_body` 分片读取。

### Q: 网页里看不到 WSS，或 App 开代理就连不上 WebSocket？

1. **列表是空的**：先确认代理已启动、设备流量能进 `8888`；重启代理**不会**清库，要用页面 Clear 才清空。
2. **只有心跳 `2`/`3`、没有 `0{sid}`**：旧版本会弄坏 `permessage-deflate`；当前 addon 会去掉该扩展，重启 `proxy` 后再连一次。
3. **TLS `certificate unknown`**：未 root 的 Android 默认不信任用户 CA，部分 HTTPS/WSS 会失败，这不是过滤把 Socket 藏起来了。
4. **分类**：WSS 在 **Socket**，不在 HTTP。

### Q: Google Translate 这类 HTML 响应在哪？

顶栏点 **HTML**。详情 Response 里切 **HTML** 可渲染预览，**原文**仍是源码。Content-Type 不是 `text/html` 但 body 是 HTML 片段的，也会归到这一类。

---

## 项目结构

```
mitmproxy-mcp/
├── README.md
├── pyproject.toml
├── src/
│   └── mitm_proxy_mcp/
│       ├── bridge/           # MCP → 控制服务探测/转发
│       ├── cli/              # mitmproxy-start CLI
│       ├── control/          # mitmproxy-control 控制服务
│       ├── core/             # SQLite 流量/Mock 存储
│       ├── tools/            # MCP 工具实现
│       ├── webui/            # 前端构建产物（control 托管）
│       └── server.py         # MCP 服务入口
├── tests/
├── web/                      # 本机网页源码（Vite + React）
├── docs/                     # 文档
└── resources/                # 资源文件
```

用户数据（控制服务模式）：`~/.mitmscope/`（traffic.db、mock.db、runtime.json）

## 开发

```bash
# 安装开发依赖
uv sync --extra dev

# 运行 Python 测试
uv run pytest tests/ -v

# 前端（改 web/ 后必须 build，control 读的是 webui/）
cd web && npm test && npm run build

# 代码格式化
uv run ruff format .
```
