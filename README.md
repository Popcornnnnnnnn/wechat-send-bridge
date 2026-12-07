# wechat-send-bridge

把 AI Agent 的「发消息」动作落到微信上的最小桥接层。**不改微信二进制、不注入、不模拟协议。**

配套只读侧用 [wechat-mcp](https://github.com/Popcornnnnnnnn/wechat-mcp) 读本地历史；本仓库只负责「写出去」这一小段，
两边通过一个普通的 stdin/stdout JSON 契约解耦。

## 它是什么

| 组件 | 作用 | 是否碰微信进程 |
| --- | --- | --- |
| `wxsend` | macOS 原生小程序，用 CGEvent 驱动**官方**微信 UI：搜索/打开会话 → Vision OCR 校验标题 → 粘贴 → 点发送 | 只发合成键鼠事件，不注入 |
| `guard` (`src/guard.py`) | 零外部依赖（Python 3.9+ stdlib + SQLite）的出站安全闸门：白名单、频控配额、去重/防群发、静默时段、熔断器、人工审批队列 | 不碰 |
| `bridge` (`src/bridge.py`) | 本地 HTTP 桥 + 拟人延迟工作线程 + 实时看板，支持 `onebot` 或 `wxsend` 传输 | 不碰，只调发送接口 |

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

```bash
make                      # 编译 ./wxsend（含 Vision OCR）
chmod +x wxsend           # 给终端授予「辅助功能」和「屏幕录制」权限
./wxsend bounds           # 能打印窗口矩形就说明通了
make test && make sanitize
```

## 用法

### 1. `wxsend` 冒烟与 Vision OCR 标题校验

```bash
# 只读检查窗口与当前聊天标题（需要「屏幕录制」权限）
./wxsend bounds
./wxsend header
./wxsend verify "File Transfer"

# 发给自己（默认开启 OCR 校验与 HID 空闲检查）
printf '{"target":"filehelper","display_name":"File Transfer","body":"smoke"}' | ./wxsend json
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
- **Guard 状态灯 + Pause/Resume 开关**（`GET /status`、`POST /control`）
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
| `BRIDGE_TRANSPORT` | `onebot` | 发送传输后端：`onebot` 或 `wxsend` |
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

详见 [docs/TRANSPORT.md](docs/TRANSPORT.md)（含 `WS_VERIFY_TARGET`、`WS_OPEN_MODE`、`WS_USE_CMDF`、`WS_MIN_IDLE_SEC`、`WS_JITTER_PCT`、`WS_HEADER_*` 及退出码 `2..7`）。

## 文档

- [docs/DESIGN.md](docs/DESIGN.md) — 读写两侧的边界、为什么不含注入版、上游 GPL 归属与贡献方式
- [docs/TRANSPORT.md](docs/TRANSPORT.md) — `wxsend` 的 JSON 契约、Vision OCR 校验、坐标标定与退出码
- [docs/SANITIZATION.md](docs/SANITIZATION.md) — 发布前剥离了什么、自检命令
- [SAFETY.md](SAFETY.md) — 风险分层与多层护栏规则

## 状态

- ✅ `wxsend` 支持 `bounds` / `header` / `verify` / `open` / `send` / `json`，默认启用单窗口 Apple Vision OCR 标题校验、HID 空闲检测与坐标/时间抖动
- ✅ `SendGuard` + `bridge.py` 已补齐白名单、多级配额、去重/防群发、静默时段、熔断器、人工审批队列及防 XSS 看板
- ✅ `make test` 与 `make sanitize` 覆盖核心护栏、HTTP 桥、子进程传输与脱敏检查
- ⚠️ `open` 的搜索步仍依赖显示名称与当前布局坐标；窗口小于 900×600、微信不在前台、用户正在键鼠操作或 OCR 标题不匹配时，`wxsend` 会直接拒绝发送

## 许可

尚未选定（推送前需要定）。本仓库不链接、也不派生任何 GPL 或腾讯代码，
MIT / Apache-2.0 都适用。
