# wechat-ilink-bridge

一个自研的微信 iLink 桥（文字版 MVP）：让你能在微信里和自己的 AI agent
对话。纯 Python 3.10+ 标准库，零第三方依赖，代码量小、可逐行审计。

> **边界声明**
> - 这不是 Muse 官方的微信通道，Muse 内置消息通道目前只有 WhatsApp。
> - 这不是腾讯官方代码。桥与微信服务器之间走的是腾讯 iLink 接口
>   （`ilinkai.weixin.qq.com`，微信 ClawBot 功能的底层协议），实现为原创。
> - 登录会话可能过期（时长不可预测），过期后需要重新扫码。
> - 腾讯可单方面变更、限速或终止该接口；不要把核心业务押在它上面。

## 它怎么工作

```
你在微信发消息 → iLink 服务器 → 桥长轮询收到 → 写入本地队列
→ agent 被唤醒处理 → 桥把回复发回微信
```

桥只接收发给机器人的消息，读不到你的主账号聊天、联系人或朋友圈。
绑定后只认主人一个账号，其他人发来的消息一律忽略、不入队。

与 Muse 的集成方式见 [docs/muse-integration.md](docs/muse-integration.md)。

## 安装

不需要安装任何依赖，克隆后直接运行：

```bash
git clone <repo-url> wechat-ilink-bridge
cd wechat-ilink-bridge
python3 -m wechat_ilink_bridge --help
```

也可以 `pip install .` 后使用 `wechat-ilink-bridge` 命令（见 `pyproject.toml`）。

运行时数据（会话凭证、主人绑定、游标、队列）默认放在仓库之外的
`~/.local/share/wechat-ilink-bridge/`，可用 `--data-dir` 或环境变量
`WECHAT_ILINK_DATA_DIR` 指定。所有运行时文件权限为 `0600`。

## 扫码登录与绑定

```bash
# 1. 获取登录二维码（输出 QR_CODE:<id>，图片保存为数据目录下的 qrcode.png，
#    或输出 QR_URL:<url>）
python3 -m wechat_ilink_bridge qrcode

# 2. 用微信扫码并确认，然后轮询登录状态（把 <QR_CODE> 换成上一步的 id）
python3 -m wechat_ilink_bridge login <QR_CODE>

# 3. 绑定主人：10 分钟窗口内第一个给机器人发消息的账号成为主人
python3 -m wechat_ilink_bridge bind
```

`login` 也可以不带参数运行，它会先生成新二维码再等扫码。
二维码过期会自动刷新（最多 3 次）；出现 IDC 重定向会自动切换主机。

## 日常运行

```bash
# 长轮询收消息，写入本地队列（常驻；可用 examples/ 里的 systemd unit 托管）
python3 -m wechat_ilink_bridge watch

# 只轮询一轮
python3 -m wechat_ilink_bridge poll

# 查看队列 / 处理完后清掉
python3 -m wechat_ilink_bridge inbox
python3 -m wechat_ilink_bridge ack <message_id...>

# 发文字给主人（--key 为幂等键，重复发送同一 key 不会重复发）
python3 -m wechat_ilink_bridge send --key <入站message_id> '回复内容'
echo '长文本' | python3 -m wechat_ilink_bridge send --key <key> -

# 健康检查（不打印任何凭证；退出码 0=正常 1=未绑定 2=无会话）
python3 -m wechat_ilink_bridge health
```

## 安全说明

- `session.json` 是登录凭证：只存在数据目录、`0600`、绝不进仓库
  （`.gitignore` 已覆盖全部运行时文件），不要发给任何人。
- 扫码在腾讯服务器上授权，桥从不接触你的微信密码。
- 只认绑定主人；新发送者不会自动获得任何权限。
- 游标 `get_updates_buf` 持久化 + 消息去重，重启不重复收；
  发送带幂等键和稳定 `client_id`，重试不重复发。
- 收到 `errcode=-14`（会话超时信号）时 watch 会长时间退避，
  并输出 `TOKEN_EXPIRED_OR_STALE`，此时可能需要重新扫码。

## 协议来源与待实测项

端点与字段名来自公开的 iLink 协议整理文档（事实层面），实现为原创：

- https://github.com/nightsailer/wechat-clawbot/blob/HEAD/docs/ilink-protocol.md
- https://github.com/hao-ji-xing/openclaw-weixin/blob/main/weixin-bot-api.md

以下细节**尚未实测验证**，首次真实扫码时请逐项确认，代码已做防御性解析：

- [ ] `get_bot_qrcode` 响应里二维码图片的实际形态（data URI / URL / 纯文本）
- [ ] `get_qrcode_status` 的状态枚举全集与 `redirect_host` 行为
- [ ] `base_info.channel_version` 传本项目版本号是否被服务端接受
- [ ] `sendmessage` 是否必须带 `from_user_id: ""` 与全部 msg 字段
- [ ] `context_token` 缺失/过期时的服务端行为（主动推送场景）
- [ ] `errcode=-14` 的确切含义（会话过期 vs 暂时限流）与恢复方式
- [ ] 长轮询实际挂起时长与 `longpolling_timeout_ms` 的关系
- [ ] 语音消息转写文本 `voice_item.text` 的可用性

## 测试

全部离线（mock HTTP，不联网、不需要真实账号）：

```bash
python3 -m unittest discover -s tests -v
```

## 路线图

- 文字收发（本版）→ 图片/文件（CDN + AES-128-ECB）→「正在输入」指示
  → 主动推送与 context_token 刷新策略 → 会话过期自动提醒重扫

## License

MIT，见 [LICENSE](LICENSE)。
