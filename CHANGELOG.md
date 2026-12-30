# Changelog

## 0.1.0 - 2026-12-30

首个版本：文字版 MVP。

- 纯 Python 3.10+ 标准库实现，零第三方依赖。
- CLI：`qrcode` / `login`（含二维码过期刷新、IDC 重定向）/ `bind`
  （首个发送者绑定主人）/ `poll` / `watch`（长轮询、游标持久化、去重、
  只收主人消息、原子队列）/ `send`（context_token + 幂等键）/
  `inbox` / `ack` / `health`。
- 运行时数据默认在仓库外的数据目录，文件权限 0600，`.gitignore`
  覆盖全部运行时/凭证文件。
- Muse 集成示例：hook 检测脚本、systemd unit 示例、集成文档。
- 离线 unittest 测试（mock HTTP）覆盖登录解析、主人过滤、游标、
  发送构造、幂等与队列原子写入。
- 协议细节尚未实测，待验证清单见 README。
