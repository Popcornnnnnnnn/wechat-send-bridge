# wechat-send-bridge

把 AI Agent 的「发消息」动作落到微信上的最小桥接层。**不改微信二进制、不注入、不模拟协议。**

配套只读侧用 [wechat-mcp](https://github.com/) 读本地历史；本仓库只负责「写出去」这一小段，
两边通过一个普通的 stdin/stdout JSON 契约解耦。

## 它是什么

| 组件 | 作用 | 是否碰微信进程 |
| --- | --- | --- |
| `wxsend` | macOS 原生小程序，用 CGEvent 驱动**官方**微信 UI：搜索会话 → 粘贴 → 点发送 | 只发合成键鼠事件，不注入 |
| `bridge` | 本地 HTTP 桥 + 规则引擎 + 实时看板，把事件变成受控的自动回复 | 不碰，只调发送接口 |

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
make                      # 编译 ./wxsend
sudo chmod +x wxsend      # 然后给终端授予 辅助功能 权限
./wxsend bounds           # 能打印窗口矩形就说明通了
```

## 用法

```bash
# 只读检查
./wxsend bounds

# 发给自己（最安全的冒烟）
printf '{"target":"filehelper","display_name":"File Transfer","body":"smoke"}' | ./wxsend json

# 起桥 + 看板（先复制示例规则，再填你自己的会话）
cp examples/autoreply-rules.json autoreply-rules.json
SELF_WXID=wxid_you ONEBOT_SEND_API=http://127.0.0.1:58080/send_private_msg \
  python3 src/bridge.py
# 打开 http://127.0.0.1:36060/
```

## 文档

- [docs/DESIGN.md](docs/DESIGN.md) — 读写两侧的边界、为什么不含注入版、上游 GPL 归属与贡献方式
- [docs/TRANSPORT.md](docs/TRANSPORT.md) — `wxsend` 的 JSON 契约、坐标标定、已知限制
- [docs/SANITIZATION.md](docs/SANITIZATION.md) — 发布前剥离了什么、自检命令
- [SAFETY.md](SAFETY.md) — 风险分层与使用规则

## 安全默认值

| 开关 | 默认 | 说明 |
| --- | --- | --- |
| `rules` | 空 | 没有规则就什么都不回 |
| `allow_groups` | `false` | 群消息一律忽略 |
| `ENABLE_SELF_ECHO` | `0` | 不回声自己 |
| `MIN_INTERVAL` | `3` 秒 | 每个发送者限流 |
| `MAX_REPLY_LEN` | `500` | 单条长度上限 |
| `SELF_WXID` | 空 | 必须自己填，仓库里没有任何真实 wxid |

风险分层和「为什么不做注入版」见 [SAFETY.md](SAFETY.md)。

## 状态

- ✅ 已验证：在**已打开**的会话里输入 + 点发送（消息确实落到 File Transfer）
- ⚠️ 未可靠：`open` 的搜索步可能没切到目标会话，发前请自行确认窗口标题
- 窗口小于 900×600 或微信不在前台时，`wxsend` 直接拒绝执行

## 许可

尚未选定（推送前需要定）。本仓库不链接、也不派生任何 GPL 或腾讯代码，
MIT / Apache-2.0 都适用。
