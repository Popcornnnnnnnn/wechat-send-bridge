# wechat-send-bridge

[![CI](https://github.com/Popcornnnnnnnn/wechat-send-bridge/actions/workflows/ci.yml/badge.svg)](https://github.com/Popcornnnnnnnn/wechat-send-bridge/actions/workflows/ci.yml)
[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Platform: macOS | Windows](https://img.shields.io/badge/platform-macOS%20%7C%20Windows%20(iLink)-lightgrey)](docs/ILINK.md)

把 AI Agent 的「发消息」动作落到微信上的最小桥接层。**不改微信二进制、不注入、不模拟协议。**

配套只读侧用 [wechat-mcp](https://github.com/Popcornnnnnnnn/wechat-mcp) 读本地历史；本仓库只负责「写出去」这一小段，
两边通过一个普通的 stdin/stdout JSON 契约解耦。

## 让 AI Agent 引导配置

不用手动拼接环境变量——直接把下面这句话发给你的 AI Agent（Claude Code、Codex、Cursor、Antigravity 等），它会先探测当前 macOS 微信版本（`4.2+` 优先推荐官方 `iLink` Bot、`4.0/4.1` 可选 `wxsend` 草稿 `stage` / 直发 `send`），并用清晰的选项引导你完成本地配置与审批对接：

```text
请按 https://raw.githubusercontent.com/Popcornnnnnnnn/wechat-mcp/main/skills/wechat-mcp-setup/SKILL.md 探测我的 Mac 微信版本，用清晰的选项引导我选 iLink Bot 或 wxsend 草稿模式，并帮我完成 wechat-send-bridge 与审批护栏配置。
```

## 它是什么

| 组件 | 作用 | 是否碰微信进程 |
| --- | --- | --- |
| `wxsend` | macOS 原生小程序，用 CGEvent + Accessibility 驱动**官方**微信 UI：Header 预检 / AX 侧边栏 / Vision OCR 侧边栏直点 / 搜索选会话 → OCR/AX 校验标题 → 粘贴文本或隔离目录发文件/暂存草稿 → `flock` 串行锁 | 只发合成键鼠与读 AX，不注入 |
| `outbox` (`src/outbox.py`) | 零外部依赖的本地 JSON 出站队列（`queue/`、`archive/`、`failed/`，POSIX 下 `0700`/`0600` 权限，支持跨平台单消费者锁），支持草稿暂存与附件校验 | 不碰，按序调用 `wxsend json` 或自定义 sender |
| `guard` (`src/guard.py`) | 零外部依赖（Python 3.9+ stdlib + SQLite）的出站安全闸门：白名单、频控配额、去重/防群发、静默时段、熔断器、人工审批队列（macOS / Linux / Windows） | 不碰 |
| `bridge` (`src/bridge.py`) | 本地 HTTP 桥 + 拟人延迟工作线程 + 实时看板，支持 `onebot`、`wxsend`（macOS）、`ilink`（跨平台）及 `stage` 草稿模式 | 不碰，只调发送接口 |
| `ilink` (`src/ilink.py`) | 官方微信 ClawBot / iLink Bot HTTP 客户端、主机端隔离白名单锁与移动端只读查询指令（需本地 MCP loopback API，macOS / Linux / Windows 通用） | 不碰桌面进程，仅走官方 Bot API |

## 它不是什么

- ❌ 不含 Frida / dylib 注入 / 任何版本偏移表
- ❌ 不含微信安装包、反编译产物、任何第三方二进制
- ❌ 不做协议模拟（不逆向 iPad / Web 协议、不自建长连接）
- ❌ 不内置任何「无人值守群发」

> 如果你需要进程内 Hook 的那条路线，那是**第三方 GPL 项目**
> [wechat_chatter](https://github.com/yincongcyincong/wechat_chatter) 的工作，
> 请直接使用上游，并自行评估风险。本仓库不 vendor 它的代码或偏移表。
> 为什么不收录、以及对上游的修改该怎么回馈，见 [docs/DESIGN.md](docs/DESIGN.md)。

## 安装

### macOS（完整功能：含 `wxsend` 与 `ilink`）

```bash
make                      # 编译 ./wxsend（含 Vision OCR）
chmod +x wxsend           # 给终端授予「辅助功能」和「屏幕录制」权限
./wxsend bounds           # 能打印窗口矩形就说明通了
make test && make sanitize
```

### Windows（PowerShell，零第三方依赖：支持 `ilink`、`onebot`、`guard`、`outbox`、`bridge`）

> `wxsend` 仅支持 macOS（依赖 AppKit / Accessibility / Vision）；Windows 上无需编译，使用 Python 3.9+ 标准库即可直接运行官方 `ilink` Bot、`onebot` 传输、`SendGuard`、`OutboxQueue` 与本地 HTTP 看板。

```powershell
# 1. 官方 iLink Bot 扫码登录（自动校验 https:// 并在默认浏览器打开二维码）
$env:ILINK_TOKEN_FILE = ".\ilink-token.json"
python src\ilink.py qr-login --open

# 2. 启动本地 Bridge + SendGuard 看板（默认监听 http://127.0.0.1:36060/）
$env:BRIDGE_TRANSPORT = "ilink"
$env:ILINK_TOKEN_FILE = ".\ilink-token.json"
$env:BRIDGE_STATE_FILE = ".\bridge-state.sqlite"
python src\bridge.py

# 运行跨平台单元测试（自动跳过仅限 macOS 的 wxsend 二进制测试）
$env:PYTHONPATH = "src"
python -W default -B -m unittest discover -s tests -p "test_*.py" -v
```

## 用法

### 1. `wxsend` 冒烟、AX 发现、草稿暂存与发图/文件

```bash
# 只读检查窗口、AX 会话列表与当前聊天标题
./wxsend bounds
./wxsend chats
./wxsend header
./wxsend verify "File Transfer"

# 发给自己（默认 WS_OPEN_MODE=auto 与 WS_VERIFY_TARGET=auto，含全局 GUI flock）
printf '{"target":"filehelper","display_name":"File Transfer","body":"smoke"}' | ./wxsend json

# 仅暂存草稿不发送（支持 stage 命令或 draft_only / mode=stage）
printf '{"target":"filehelper","display_name":"File Transfer","body":"draft","draft_only":true}' | ./wxsend json

# 附件发送（验证非软链常规文件 <=9 个 / <=100 MiB 后隔离复制到 0700 临时目录）
./wxsend send-file /path/to/image.png
```

### 1b. 本地 JSON Outbox 队列（`src/outbox.py`）

```bash
python3 src/outbox.py enqueue --target filehelper --display-name "File Transfer" --body "queued smoke"
python3 src/outbox.py status
python3 src/outbox.py drain
```

### 2. 起桥 + 拟人延迟队列 + 实时看板

```bash
cp examples/autoreply-rules.json autoreply-rules.json

# 使用 wxsend 作为传输后端，并启用持久化状态库与白名单
BRIDGE_TRANSPORT=wxsend \
BRIDGE_STATE_FILE=./bridge-state.sqlite \
ALLOWED_TARGETS=filehelper \
SELF_WXID=wxid_you \
  python3 src/bridge.py
# 打开 http://127.0.0.1:36060/
```

看板提供：
- **Guard 状态灯 + Pause/Resume 开关 + Transport / iLink 状态徽标**（`GET /status`、`POST /control`；`/status` 返回 `transport`、`ilink_authenticated`、`ilink_poller_running`、`supports_stage`）
- **1 分钟 / 1 小时 / 24 小时发送计数与限额**、连续失败计数
- **待审批队列**（`GET /approvals`、`POST /approve`、`POST /reject`）
- **手动测试发送**（`POST /send` 同样经过 `SendGuard`）与最近事件流（`GET /events`）
- 自动回复匹配后进入单线程拟人延迟队列（`REPLY_DELAY_MIN..MAX + len/REPLY_CHARS_PER_SEC`，受 `REPLY_DELAY_CAP` 封顶），等待期间以 0.25s 切片轮询，一旦暂停或触发熔断立刻中止

### 3. 直接复用 `SendGuard`

```python
from guard import SendGuard, GuardConfig

cfg = GuardConfig.from_env()  # 或 GuardConfig(allowed_targets=("filehelper",))
guard = SendGuard(cfg)

decision = guard.check_and_reserve("filehelper", "hello", source="manual")
if decision.allowed:
    ok = True  # 调用你的传输层发送
    guard.record_outcome(decision.reservation_id, ok=ok, detail="sent")
elif decision.action == "require_approval":
    print("queued for approval:", decision.approval_id)
else:
    print("blocked:", decision.code, decision.reason, decision.retry_after)
```

## 环境变量

### Bridge 与传输

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `BRIDGE_TRANSPORT` | `onebot` | 发送传输后端：`onebot`、`wxsend` 或 `ilink` |
| `BRIDGE_SEND_MODE` | `send` | 发送模式：`send` 或 `stage`（仅草稿暂存，需 `wxsend` 支持 `draft_only`） |
| `WXSEND_BIN` | `./wxsend` | `wxsend` 可执行文件路径 |
| `ONEBOT_SEND_API` | `http://127.0.0.1:58080/send_private_msg` | OneBot 发送地址 |
| `ONEBOT_TOKEN` | 空 | OneBot Bearer Token |
| `BRIDGE_LISTEN` | `127.0.0.1:36060` | 监听地址 |
| `BRIDGE_RULES` | `src/autoreply-rules.json` | 自动回复规则 JSON 路径 |
| `BRIDGE_LOG` | `/tmp/autoreply.log` | 日志路径 |
| `SELF_WXID` | 空 | 自身 wxid（用于识别自身消息） |
| `REPLY_PREFIX` | `auto:` | 回复前缀（含此前缀的入站消息跳过，防循环） |
| `ENABLE_SELF_ECHO` | `0` | 为 `1` 时允许回声 `filehelper` / 自己 |

### SendGuard 护栏与配额

| 变量 | 默认 | 说明 |
| --- | --- | --- |
| `ALLOWED_TARGETS` | `filehelper` | 逗号分隔允许目标（`filehelper` 除非被拉黑否则默认放行） |
| `REQUIRE_ALLOWLIST` | `1` | 为 `1` 时拒绝不在白名单内的目标 |
| `BLOCKED_TARGETS` | 空 | 逗号分隔黑名单（优先级高于白名单，可屏蔽 `filehelper`） |
| `ALLOW_GROUPS` | `0` | 为 `0` 时拒绝 `@chatroom` 或 `is_group=True` |
| `MAX_REPLY_LEN` | `500` | 单条消息最大字符数 |
| `BLOCK_XML_PAYLOADS` | `1` | 拒绝空文本、`[image]` 及 `<` / `<msg` / `<?xml` / `<sysmsg` 载荷 |
| `MIN_INTERVAL` | `10` | 单目标最小发送间隔（秒） |
| `MIN_GLOBAL_INTERVAL` | `3` | 全局最小发送间隔（秒） |
| `MAX_PER_MINUTE` | `3` | 60 秒滑动窗口上限 |
| `MAX_PER_HOUR` | `25` | 3600 秒滑动窗口上限 |
| `MAX_PER_DAY` | `120` | 本地零点起算的每日上限 |
| `DEDUPE_WINDOW_SECONDS` | `300` | 重复内容与群发抑制窗口（秒） |
| `MAX_IDENTICAL_TARGETS` | `2` | 同一规范化文本在窗口内最多发给几个不同目标（第 3 个起拦截） |
| `QUIET_HOURS` | 空 | 静默时段 `HH:MM-HH:MM`（支持跨夜如 `23:30-07:30`） |
| `QUIET_HOURS_EXEMPT_SELF` | `1` | 静默时段是否放行 `filehelper` |
| `CIRCUIT_BREAKER_THRESHOLD` | `2` | 连续失败达到阈值后自动暂停发送 |
| `APPROVAL_MODE` | `off` | 审批模式：`off` \| `non_allowlist` \| `all` |
| `REPLY_DELAY_MIN` | `2.0` | 自动回复基础随机延迟下限（秒） |
| `REPLY_DELAY_MAX` | `6.0` | 自动回复基础随机延迟上限（秒） |
| `REPLY_CHARS_PER_SEC` | `12.0` | 模拟打字速度（字符/秒） |
| `REPLY_DELAY_CAP` | `10.0` | 单次自动回复延迟上限（秒） |
| `BRIDGE_STATE_FILE` | 空（`:memory:`） | SQLite 状态库路径（WAL 模式，`0600` 权限） |

### `wxsend` 运行参数

详见 [docs/TRANSPORT.md](docs/TRANSPORT.md)（含 `WS_VERIFY_TARGET`、`WS_OPEN_MODE`、`WS_SUBMIT_MODE`、`WS_DRAFT_ONLY`、`WS_GUI_LOCK_*`、`WS_ATTACH_*`、`WS_TITLEBAR_*`、`WS_MIN_IDLE_SEC`、`WS_JITTER_PCT`、`WS_HEADER_*`、`WS_SIDEBAR_*` 及退出码 `2..8`）。

## 文档

- [docs/DESIGN.md](docs/DESIGN.md) — 读写两侧的边界、为什么不含注入版、上游 GPL 归属与贡献方式
- [docs/TRANSPORT.md](docs/TRANSPORT.md) — `wxsend` 的 JSON 契约、Vision OCR 校验、坐标标定与退出码
- [docs/ILINK.md](docs/ILINK.md) — 官方 iLink / ClawBot 接入、主机端白名单隔离锁与移动端只读查询指令
- [docs/SANITIZATION.md](docs/SANITIZATION.md) — 发布前剥离了什么、自检命令
- [SAFETY.md](SAFETY.md) — 风险分层与多层护栏规则

## 状态

- ✅ `wxsend` 支持 `bounds` / `chats` / `header` / `verify` / `open` / `send` / `stage` / `send-file` / `json`，支持 Header 预检、AX + Vision OCR 侧边栏直选、OCR 空白帧检测与 AX 标题回退、`flock` 全局 GUI 锁、草稿暂存与隔离目录附件发送
- ✅ `src/outbox.py` 提供纯 stdlib 文件队列（`0700`/`0600` 原子写入与单消费者 `flock` 排空）
- ✅ `SendGuard` + `bridge.py` 已补齐白名单、多级配额、去重/防群发、静默时段、熔断器、人工审批队列、`stage` 草稿模式及防 XSS 看板
- ✅ `ilink.py` 提供官方 iLink Bot（1:1 QR/长轮询、`qr-login --open` / `--json` + 移动端只读助手指令 `/help` `/unread` `/open-loops` `/summary` `/find` `/stats` `/search` `/dossier` `/recalls` + 主机端隔离白名单锁 `/ilink/approve` `/ilink/reject`）
- ✅ `make test` 与 `make sanitize` 覆盖核心护栏、Outbox 队列、`wxsend` 参数/锁/附件校验、HTTP 桥、iLink 适配器及脱敏检查
- ⚠️ 风险仍以**行为风险**为主（参见 [SAFETY.md](SAFETY.md)）：UI 搜索/坐标仍受当前窗口尺寸与权限影响；窗口小于 900×600、微信不在前台、用户正在键鼠操作、AX 匹配存在同名歧义或标题校验失败时，`wxsend` 会直接拒绝发送
- ⚠️ **WeChat 4.2+ 桌面端限制**（已在 `4.2.1.12` 实测）：新版 macOS 微信默认对主窗口开启 `NSWindowSharingNone`（非系统截屏呈空白帧或穿透露出桌面壁纸）并收紧了桌面 GUI 自动化风控（可能触发强制踢下线要求重新扫码）；在同时移除 AX 节点并开启窗口防捕获的版本上，`wxsend` 会按预期 fail-closed 拒发（`exit 6`），不建议盲发或强绕。需使用 `wxsend` 请保留 `4.1.x`（如 `4.1.12`），或改用官方 `ilink` Bot 通道（`BRIDGE_TRANSPORT=ilink`）。

## 许可

MIT License — 见 [LICENSE](LICENSE)。本仓库不链接、也不派生任何 GPL 或腾讯代码。
