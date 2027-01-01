# 更新日志

本项目采用语义化版本号。以下记录从 0.1.0 开始。

## [0.3.0] - 2027-01-02

### 新增

- 项目管理 CLI：`register`、`unregister`、`list`、`status`、`instruct`、`wait`、`notify`、`doctor`。带子命令时运行 CLI，不带子命令仍启动 MCP stdio server。
- 项目登记表 `<data_dir>/projects.json`，支持可选项目目录绑定，并在该目录的 `AGENTS.md` 追加带首尾标记的协作协议；旧版项目目录仅在需要写入登记表时补登记一次。
- 指令写入命令 `instruct`：支持三种指令类型、过期时间、`reply_to`、文件读入及 4000 字校验；`wait_instruction` 增加 `ack_id`、待确认指令、过期处理、幂等确认及等待者互斥。
- 可选的本地 `wake_command`：仅在 CLI `instruct` 写入成功后执行一次，15 秒超时，不让子进程输出污染标准输出；失败只警告，不影响指令落盘。
- 本地只读诊断：`list`、`status`、`doctor`（`--no-network` 可跳过 SMTP 登录探测）；`doctor` 检查 Python 版本、配置、SMTP 登录、数据目录、登记表和版本/工具定义。
- `notify` 的 `project` 参数现在要求项目已登记；通知与结果写入项目日志，限流状态按项目隔离（未提供 `project` 时仍使用数据目录根状态）。
- 项目级文件锁、跨进程并发写入、碰撞安全的指令与通知编号；并发登记/注销与多项目隔离测试。
- 工具协议快照测试、配置与失败日志脱敏补充、标准输出协议纯净性回归；测试扩展至 154 项。
- 完成阶段 7 真实验收：真实 `doctor` 联网登录通过，CLI 真实发信成功，三项目并发通知/指令/确认在独立验收目录中通过并核对日志隔离，README 中英文版回填实测数据与调用字符/粗略 token 口径。

### 变更

- 版本号更新为 `0.3.0`；MCP 工具仍为 `notify` 与 `wait_instruction` 两个，参数保持既有兼容。
- 配置增加可选的 `data_dir` 与 `wake_command`；`config.example.json` 同步给出示例。
- `README.md` 更新为 0.3.0 完整使用说明并新增英文 `README.en.md`；实测小节记录 2027-01-02 的真实验收结果与测量口径，不写入未测的收件箱到达时间。

## [0.2.0] - 2027-01-01

### 新增

- `wait_instruction` 工具：按项目读取 `instructions.jsonl`，支持半行等待、字节偏移与增量读取、重复与过期指令处理、坏行跳过并记日志。
- 指令类型 `instruction`、`wait_user`、`stop`；`instruction` 执行后通过 `ack_id` 确认，未确认指令保存在 `pending` 中，重启后仍可返回；`wait_user`、`stop` 返回即消费，无需确认。
- `notify` 新增可选 `project` 参数：按项目追加写入 `log.md` 存档，并返回通知编号；通知编号格式为时间戳加随机后缀。
- 项目数据目录解析：`AGENT_NOTIFY_DATA_DIR` 优先，其次是配置中的可选 `data_dir`，最后回退到 `~/agent-notify-data`。
- 同项目、同任务、同状态的通知 5 分钟限流；SMTP 发送失败时回滚限流状态并记录失败结果。
- 跨进程文件锁、原子写入状态文件和等待者互斥锁。
- 测试扩展至 111 项，新增数据目录、项目参数、限流与存档、指令等待、取消/EOF、标准输出协议纯净性等覆盖。

### 变更

- 版本号更新为 `0.2.0`；`tools/list` 现在返回 `notify` 与 `wait_instruction` 两个工具。
- `notify` 的 `project` 参数允许小写字母、数字、下划线和连字符，首尾必须是字母或数字，长度 1–64。
- `notify` 现在对所有调用应用 5 分钟限流（未提供 `project` 时使用数据目录根下的状态文件）；相对 0.1.0 这是有意的行为变化。
- README、配置示例和工具说明同步更新；`config.example.json` 增加可选的 `data_dir` 示例。
- README 增加客户端工具超时配置说明：以 DeepSeek Harness 的 `toolCallTimeoutMs: 660000` 为例，并提醒其他客户端将工具调用超时设为大于 600 秒。

## [0.1.0] - 2027-01-01

### 新增

- 本地 MCP server：Python 标准库单文件实现，stdio 传输，按行分隔 JSON-RPC 2.0。
- 唯一的 `notify` 工具，支持 `task`、`status`、`summary` 及可选字段 `source`、`details`、`risk`、`next`。
- 可插拔通道接口，0.1.0 提供 SMTP 邮件通道，支持 `ssl`、`starttls`、`none` 三种安全模式和多个收件人。
- 本地配置读取：支持 `AGENT_NOTIFY_CONFIG` 环境变量，默认读取脚本同目录的 `config.json`。
- 参数与配置校验、文本字段 4000 字截断、邮件标题与正文组装。
- SMTP 发送超时 15 秒且不自动重试；发送失败时把通知内容追加到配置同目录的 `notify-failures.log`。
- 中文 README、占位配置示例、MIT 许可证和基于模拟 SMTP 的单元测试。
