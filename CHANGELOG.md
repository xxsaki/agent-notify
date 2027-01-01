# 更新日志

本项目采用语义化版本号。以下记录从 0.1.0 开始。

## [0.1.0] - 2027-01-01

### 新增

- 本地 MCP server：Python 标准库单文件实现，stdio 传输，按行分隔 JSON-RPC 2.0。
- 唯一的 `notify` 工具，支持 `task`、`status`、`summary` 及可选字段 `source`、`details`、`risk`、`next`。
- 可插拔通道接口，0.1.0 提供 SMTP 邮件通道，支持 `ssl`、`starttls`、`none` 三种安全模式和多个收件人。
- 本地配置读取：支持 `AGENT_NOTIFY_CONFIG` 环境变量，默认读取脚本同目录的 `config.json`。
- 参数与配置校验、文本字段 4000 字截断、邮件标题与正文组装。
- SMTP 发送超时 15 秒且不自动重试；发送失败时把通知内容追加到配置同目录的 `notify-failures.log`。
- 中文 README、占位配置示例、MIT 许可证和基于模拟 SMTP 的单元测试。
