# 与 Muse 集成

桥本身只做一件事：把微信消息搬进本地队列、把回复发回微信。它不调用任何
大模型，也不含任何 Muse 凭证。让 Muse 本人来回复，靠的是下面这条链路：

```
微信 ──▶ iLink 服务器 ──长轮询──▶ bridge watch 服务
                                      │  只收主人消息
                                      ▼
                              inbox.jsonl 队列（数据目录，0600）
                                      │
                        Muse hook 每隔几秒检查队列文件
                                      │  有新消息才 wake
                                      ▼
                              Muse worker agent 被唤醒
                                      │  读 inbox → 思考/干活
                                      │  send --key <message_id> 回复
                                      │  ack <message_id> 清队列
                                      ▼
                              微信收到回复
```

## 三个部件

1. **watch 服务**（常驻）：`python3 -m wechat_ilink_bridge watch`，
   长轮询 `getupdates`，游标持久化、消息去重、只把主人消息写入队列。
   可用 `examples/wechat-ilink-bridge.service` 做 systemd 托管示例。
   登录和绑定完成之前不要启用它。
2. **hook 检测脚本**（`examples/muse-hook.sh`）：Muse hook 的 script 字段。
   它只看队列文件有没有变化，不含凭证、不访问网络；无新消息时 `silent`，
   有新消息时 `wake`。新 hook 默认禁用，先 dry-run 再启用。
3. **worker 指令**：hook 唤醒 agent 时的 prompt，示例：

   > 微信桥队列里有新消息。运行
   > `python3 -m wechat_ilink_bridge inbox` 读取待处理消息（工作目录
   > `~/workspace/wechat-ilink-bridge`），把同一批消息合并理解后回复一次：
   > `python3 -m wechat_ilink_bridge send --key <第一条 message_id> '<回复>'`，
   > 然后 `python3 -m wechat_ilink_bridge ack <message_id...>` 清掉已处理
   > 的消息。只回复队列里的主人消息，不要回复其他任何人。

## 为什么这样分工

- hook 脚本无凭证、只读本地文件，符合 Muse hook 的安全模型；
- 凭证只存在数据目录的 `session.json`（0600），只有 watch/send 进程读它；
- 幂等键用入站 `message_id`，agent 重跑或 hook 重复唤醒都不会重复发送；
- 队列先落盘再唤醒，agent 慢或重启都不会丢消息；`ack` 前消息一直留在队列。
