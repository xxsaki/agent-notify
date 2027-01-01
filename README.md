# Agent Notify

中文 | [English](README.en.md)

Agent Notify 是一个本地 MCP server：当 AI agent 完成任务、卡住、失败或需要人确认时，通过已配置的邮件通道主动把结果通知到外部收件人，不用等人传话。

当前版本为 **0.2.0**。它提供两个工具：

- `notify`：发送邮件通知；可选绑定项目，写入项目存档并返回通知编号。
- `wait_instruction`：等待外部写入指定项目的指令文件，并把下一条有效指令返回给 agent。

0.2.0 只实现邮件通道，但通知工具的参数与具体通道解耦，后续增加 ntfy、webhook、企业微信等通道时不需要改动 `notify` 的参数。

## 适用场景

- agent 完成任务后，把任务名、摘要、测试结果等发给项目负责人。
- agent 卡住或失败时，把原因、风险和下一步建议发出去。
- agent 有需要拍板的问题时，通过邮件提醒收件人。
- 同一个工具可以服务任何项目、任何 agent、任何收件人，换一份配置即可。
- 多轮协作时，agent 调用 `wait_instruction` 等待外部指令；外部程序把指令追加到本地 `instructions.jsonl`，agent 执行后用 `ack_id` 确认。

## 运行要求

- Python 3.10 或更高版本。可用 `python --version` 确认版本；若 `python` 不可用，可尝试 `py --version`。开发环境已验证 `python` 3.12.4 和 `py` 3.14.0。Windows 上 `python3` 可能是 Microsoft Store 的别名而不可用，优先使用 `python` 或 `py`。
- 只用 Python 标准库，不需要安装任何第三方依赖。
- server 由 MCP 客户端按需拉起，不常驻后台。

## 安装与配置

### 1. 获取项目

```powershell
git clone https://github.com/xxsaki/agent-notify.git
cd agent-notify
```

### 2. 创建本地配置

仓库只包含占位示例，真实配置放在本地、不要提交：

```powershell
Copy-Item config.example.json config.json
```

编辑 `config.json`，填写发信账号、应用专用密码和收件人。字段如下：

| 字段 | 必填 | 说明 |
|---|---|---|
| `channel` | 是 | 通道名；0.2.0 只能是 `email` |
| `smtp_host` | 是 | SMTP 服务器地址，例如 Gmail 为 `smtp.gmail.com` |
| `smtp_port` | 是 | SMTP 端口，1 到 65535 的整数 |
| `smtp_security` | 是 | `ssl`、`starttls` 或 `none` |
| `username` | 是 | SMTP 登录账号 |
| `password` | 是 | SMTP 密码；Gmail 请填写应用专用密码 |
| `from` | 是 | 发件人地址 |
| `to` | 是 | 收件人地址组成的非空数组，可以填写多个收件人 |
| `data_dir` | 否 | 项目存档、状态和指令文件所在目录；不填时使用默认目录 |

所有 SMTP 字段都必填；即使 `smtp_security` 为 `none` 也需要 `username` 和 `password`，该模式仍会执行 SMTP 登录。`none` 表示连接不加密，账号和密码会明文传输，只建议在可信的本地测试环境使用，不要用于 Gmail 或公网邮件服务器。

`config.example.json` 里的 `data_dir` 写成 `../agent-notify-data`，即配置目录的上一级，避免默认把运行数据放进仓库；也可以删除这个字段，改用 `~/agent-notify-data`。

配置文件查找顺序：

1. 环境变量 `AGENT_NOTIFY_CONFIG` 指定了非空路径时，读取该路径。
2. 否则读取 `agent_notify.py` 同目录下的 `config.json`。

路径不依赖启动时的工作目录。若 `AGENT_NOTIFY_CONFIG` 是相对路径，它相对脚本所在目录解析。失败日志 `notify-failures.log` 始终写到实际读取的配置文件所在目录。

配置缺失、字段缺失、字段值非法或 JSON 格式错误时，`notify` 会返回可读的错误说明并指出问题字段，不发送邮件，也不把堆栈抛给调用方。

项目数据目录按以下顺序解析：

1. 环境变量 `AGENT_NOTIFY_DATA_DIR` 非空时使用它。相对路径相对进程当前目录解析，`~` 会展开。
2. 否则使用配置中的 `data_dir`。相对路径相对配置文件所在目录解析，`~` 会展开。
3. 两者都没有时使用 `~/agent-notify-data`。

`wait_instruction` 只需要数据目录：设置了 `AGENT_NOTIFY_DATA_DIR` 时不会读取配置文件；否则只读取配置中的 `data_dir`，不要求 SMTP 字段齐全。配置文件不存在或没有 `data_dir` 时使用默认目录；配置文件 JSON 格式错误或 `data_dir` 类型错误时返回可读错误。

### 3. 获取 Gmail 应用专用密码

普通 Gmail 密码不能用于这里的 SMTP 登录，需要使用应用专用密码：

1. 登录 Google 账号，在“安全性”中开启两步验证（2-Step Verification）。
2. 打开 <https://myaccount.google.com/apppasswords>，按页面提示重新验证身份。
3. 创建一个应用专用密码，名称可以填 `Agent Notify`。
4. 复制生成的 16 位密码，去掉空格后填入 `config.json` 的 `password`。Google 只展示一次，请直接保存在本地配置中，不要发到聊天、提交到仓库或写进通知内容。
5. Gmail 的 SMTP 配置可填：`smtp_host` 为 `smtp.gmail.com`，`smtp_port` 为 `465`，`smtp_security` 为 `ssl`；也可以使用 `587` 端口配合 `starttls`。`username` 和 `from` 填该 Gmail 地址。

如果账号没有“应用专用密码”入口，请确认两步验证已开启，或检查 Google Workspace 管理员是否禁用了该功能。0.2.0 不支持 OAuth 发信；受组织策略限制、无法使用 SMTP 应用专用密码时，请改用其他邮箱的 SMTP 设置。

不再使用某个应用专用密码时，可以在同一个 Google 账号页面撤销它。

### 4. 其他邮箱

其他邮箱按其服务商文档填写 `smtp_host`、`smtp_port`、`smtp_security`、`username`、`password` 和 `from`。有的服务商要求使用“应用专用密码”或专门的 SMTP 授权码；请按其要求填写，不要猜测端口或安全模式。收件人写在 `to` 数组中，例如：

```json
"to": ["first@example.com", "second@example.com"]
```

## 在 DeepSeek Harness 中挂载

以 DeepSeek Harness 当前版本的连接器界面为例：

1. 打开“插件”，在“连接器”区域点击“添加 MCP 服务器”。
2. 连接方式选择“本地命令”，按下面字段填写。下面的参数路径是示例，请替换为自己的项目目录；界面逐项填写即可，这不是可直接导入的 JSON 文件：

```text
名称：agent-notify
连接方式：本地命令
启动命令：python
参数：C:\path\to\agent-notify\agent_notify.py
环境变量：（留空）
工作目录：（留空）
```

如果启动命令找不到 `python`，在 PowerShell 中用 `(Get-Command python).Source` 查出 Python 解释器的绝对路径，把它填到“启动命令”中替换 `python`。

如果配置文件不在脚本同目录，在“环境变量”中添加 `AGENT_NOTIFY_CONFIG`，值为配置文件的绝对路径。`agent_notify.py` 不应作为启动命令填在“启动命令”中，它是“参数”里的脚本路径。需要自定义数据目录时，可在“环境变量”中添加 `AGENT_NOTIFY_DATA_DIR`。

3. 打开连接器的启用开关。若界面弹出“运行本地命令？”确认，确认这是你刚刚添加的 `agent-notify` 后再允许运行。
4. 点击“测试连接”，正常应显示“连接成功，共 2 个工具”。新建或刷新会话后，工具列表中应能看到 `notify` 和 `wait_instruction`；在 DeepSeek Harness 中完整工具名分别显示为 `mcp__agent-notify__notify` 和 `mcp__agent-notify__wait_instruction`。

修改 `agent_notify.py` 后，DeepSeek Harness 可能仍使用已启动的旧进程。请先在连接器页面停用再重新启用 `agent-notify`，然后确认工具列表和参数已经更新。

### 客户端工具超时设置

`wait_instruction` 默认等待 240 秒，最长可传入 600 秒。DeepSeek Harness 的 MCP 连接器默认每次工具调用只等 60,000 毫秒（60 秒），因此长等待可能先被客户端超时掐断，而不是由 server 返回 `timeout`。应把 DSH 对这个 MCP 服务器的工具调用超时设为大于 600 秒，例如 `660000` 毫秒。

在 DSH 当前 profile 的 `cordis.patch.yml` 中，为 `agent-notify` 这一条 MCP 配置加上 `toolCallTimeoutMs: 660000`。完整条目示例（启动命令和脚本路径按本机情况修改）：

```yaml
- insert:
    - id: mcp-server-agent-notify
      name: "@deepseek-ai/dsh-mcp-manager/server"
      config:
        serverName: agent-notify
        transport: stdio
        command: python
        args:
          - C:\path\to\agent-notify\agent_notify.py
        env: {}
        toolCallTimeoutMs: 660000
```

如果已经通过 DSH 界面添加过 `agent-notify`，只需在该条目的 `config` 下增加 `toolCallTimeoutMs: 660000`，不要重复添加服务器。保存后停用再启用连接器，确认工具列表仍可见。

其他 MCP 客户端没有统一的超时字段名。请查看各自文档中的工具调用超时设置，将其设为大于 600 秒（例如 660 秒）。如果客户端把单次工具调用超时固定为 60 秒且无法配置，就只能使用不超过该限制的 `timeout_seconds`，或者不要在该客户端使用长等待。

其他支持 stdio MCP 的客户端，通常可以使用如下配置；具体字段名以客户端文档为准：

```json
{
  "mcpServers": {
    "agent-notify": {
      "command": "python",
      "args": ["C:\\path\\to\\agent-notify\\agent_notify.py"]
    }
  }
}
```

## 工具：`notify`

### 参数

| 参数 | 必填 | 说明 |
|---|---|---|
| `task` | 是 | 任务名 |
| `status` | 是 | `done`、`blocked`、`failed`、`question` 之一 |
| `summary` | 是 | 做了什么、卡在哪里或失败原因 |
| `source` | 否 | 来源项目或 agent，例如 `my-project / my-agent` |
| `details` | 否 | 测试结果、提交号等自由文本 |
| `risk` | 否 | 未完成项与风险 |
| `next` | 否 | 下一步建议 |
| `project` | 否 | 项目标识，用于存档和限流；1–64 位小写字母、数字、下划线或连字符，首尾必须是字母或数字 |

必填字段缺失、为空白或不是字符串，`status` 不在枚举内，或者传入了未定义的参数，都会返回错误，不发送邮件。每个通知文本字段最多保留 4000 个字符；超出时只保留前 4000 个字符并追加“（已截断）”，最终字段最长 4005 个字符。`project` 同样会做格式校验。

### 调用示例

```json
{
  "task": "通知插件测试",
  "status": "done",
  "summary": "已完成最小 server 挂载并验证 notify 工具可见。",
  "source": "agent-notify / deepseek-harness",
  "details": "模拟 SMTP 测试通过；尚未真实发信。",
  "risk": "真实邮件送达仍需填写本地配置后复测。",
  "next": "审核通过后发送一封测试邮件并核对格式。",
  "project": "agent-notify"
}
```

调用成功后返回实际收件人列表、最终邮件标题和通知编号，例如：

```text
发送成功。收件人：recipient@example.com；标题：[done] [agent-notify / deepseek-harness] 通知插件测试；通知编号：20270101-193000-a1b2c3
```

调用失败时返回明确原因，不假装成功。邮件格式：

- 标题：`[{status}] {task}`；提供了 `source` 时为 `[{status}] [{source}] {task}`。
- 正文：按“任务、状态、摘要、来源、详情、风险、下一步建议、发送时间”的顺序逐项列出；空的可选字段不出现。
- 发送时间为生成通知时的本地时间，包含时区偏移，例如 `2027-01-01 19:30:00 +08:00`。

### 存档、通知编号与限流

- 提供 `project` 时，通知内容和结果会追加到 `<数据目录>/<project>/log.md`，成功或失败都会留下记录。未提供 `project` 时不写项目日志，只在数据目录根下维护限流状态。
- 每次调用生成一个通知编号，格式为 `YYYYMMDD-HHMMSS-<6 位十六进制随机数>`，并随成功结果返回。
- 同一项目、同一任务、同一状态在 5 分钟内重复调用会被拒绝，不发送邮件；不同任务、不同状态或不同项目分别计数。未提供 `project` 时也按“任务 + 状态”在数据目录根下计数。
- 提供 `project` 时，如果 SMTP 发送失败，会回滚本次限流预占（仅当状态仍属于本次通知），并在项目日志中追加发送失败结果；如果项目日志或状态回滚失败，返回的错误会一并说明。
- 状态文件 `state.json` 和锁文件由服务端维护，不要手工编辑。状态文件损坏时，本次操作返回错误并保留原文件，不会静默覆盖。

## 工具：`wait_instruction`

### 参数

| 参数 | 必填 | 说明 |
|---|---|---|
| `project` | 是 | 项目标识，格式与 `notify` 的 `project` 相同 |
| `timeout_seconds` | 否 | 本次最多等待秒数，默认 240，最大 600；`0` 表示只检查一次不等待；超过 600 按 600 处理 |
| `ack_id` | 否 | 要确认的指令 ID；确认已执行的 `instruction`，对已消费 ID 幂等 |

同一个项目同时只允许一个等待者，重复等待会返回错误。状态文件锁等待超过 5 秒会返回错误，本次不执行。

### 指令文件

指令放在 `<数据目录>/<project>/instructions.jsonl`，UTF-8 编码，每行一个 JSON 对象。示例：

```json
{"id":"20270101-001","type":"instruction","text":"请先运行测试再提交报告。","ts":"2027-01-01T19:30:00+09:00","expires_at":"2027-01-02T19:30:00+09:00","reply_to":"20270101-193000-a1b2c3"}
```

字段说明：

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 非空字符串；同一 ID 只会被处理一次 |
| `type` | 是 | `instruction`、`wait_user` 或 `stop` |
| `text` | 是 | 非空字符串，最长 4000 字 |
| `ts` | 是 | 带时区的 ISO 8601 时间 |
| `expires_at` | 否 | 带时区的 ISO 8601 时间；不填时默认是 `ts` 加 24 小时 |
| `reply_to` | 否 | 非空字符串；存在时原样带回给调用方，供其核对关联的通知编号 |

- `instruction`：返回给 agent 后保存在 `pending` 中，agent 执行完成后应带 `ack_id` 再调用 `wait_instruction`；未确认前再次等待会返回同一条指令。
- `wait_user`、`stop`：返回时即标记已消费，不需要确认；对已消费 ID 的重复确认会被幂等接受。调用方收到后按约定停止或转为等待用户。
- 指令过期、重复 ID、坏 JSON、坏 UTF-8、半行未完成、文件变短等情况会被安全处理或跳过，并在项目 `log.md` 中记录警告。
- `reply_to` 的业务含义由调用方核对；服务端只原样带回，不验证它是否与某条通知匹配。调用方约定“不符即停”时，应自行比较并停止等待。
- 服务端只读取这个数据文件，不执行其中的文本，也不会把它当作 shell 命令运行。

### 调用示例

```json
{
  "project": "agent-notify",
  "timeout_seconds": 240
}
```

有指令时返回的 `content[0].text` 是紧凑 JSON，例如：

```json
{"status":"ok","id":"20270101-001","type":"instruction","text":"请先运行测试再提交报告。","reply_to":"20270101-193000-a1b2c3"}
```

没有指令且等待超时时返回：

```json
{"status":"timeout"}
```

如果请求的 `timeout_seconds` 超过 600 并被按 600 处理，超时结果会附带 `"clamped":true` 和 `"timeout_seconds":600`。

执行完 `instruction` 后确认：

```json
{
  "project": "agent-notify",
  "timeout_seconds": 240,
  "ack_id": "20270101-001"
}
```

确认会先处理 `ack_id`，再继续检查是否有下一条可返回指令；没有时再进入等待。未知的 `ack_id`、与当前 `pending` 不匹配的 `ack_id` 会返回参数错误且不修改状态；已消费的 ID 重复确认会被幂等接受。

## 发送行为与失败处理

- 只通过配置的 SMTP 服务器发送邮件，不执行命令、不读取配置文件与项目数据文件以外的文件、不做其他联网操作。
- 标准输出只输出 MCP 协议消息，诊断信息只写标准错误，不污染协议流。
- SMTP 网络操作超时为 15 秒。这是每次网络操作的超时，不是整次调用的严格总时长上限。
- 发送失败不自动重试，避免重复邮件。失败原因会去掉配置中的账号、密码、SMTP 地址和收件人等值，不会回显密码。
- 发送失败时，把本次通知的 `failed_at`、`subject`、`body` 和脱敏后的 `reason` 作为一行 JSON 追加写入配置同目录的 `notify-failures.log`，不会把 SMTP 配置写入日志。参数或配置校验失败时不发邮件，也不写失败日志。
- 如果失败日志也写不进去，返回的错误会同时说明发送失败、日志写入失败以及通知内容未能留存。
- 部分收件人被服务器拒绝时视为失败，并写入失败日志；成功返回表示 SMTP 服务器已接受全部收件人的邮件，不等同于收件人已阅读。
- `wait_instruction` 不发送邮件，不需要 SMTP 配置；它只读写本地项目数据目录。
- 0.2.0 不做失败补发、通知队列或自动重试；`notify` 的限流是 5 分钟固定窗口，不是分布式限流。

## 安全提醒

- 通知的 `task`、`summary`、`details` 等字段会进入邮件正文，失败时也会进入本地失败日志，提供 `project` 时还会进入 `log.md`。**不要写入密码、令牌、应用专用密码、账号等敏感信息。**
- `config.json` 含 SMTP 密码或应用专用密码，只放本地；不要提交、打包或发给别人。仓库里的 `config.example.json` 只是占位示例。
- `config.json`、`notify-failures.log` 和 `__pycache__/` 已写入 `.gitignore`。提交前仍建议用 `git status` 确认它们没有出现。
- 数据目录中的 `log.md`、`state.json` 可能包含通知内容和指令内容。不要把数据目录放进仓库；如果设置了仓库内的 `data_dir`，请自行确认它不会被提交。
- `instructions.jsonl` 是本地协作通道，任何能写该文件的人都能影响 agent 收到的指令。请限制目录权限，并只接受可信来源写入的指令。
- 不要把 `config.json` 的内容粘贴到 issue、聊天记录或测试输出中。
- `smtp_security` 为 `none` 时不加密传输凭据，仅用于可信测试环境。
- 通知内容会经过你配置的邮箱服务商；对敏感项目请先确认接收方和邮件服务策略可接受。

## 本地测试

在项目目录下执行：

```powershell
python -m py_compile agent_notify.py
python -m unittest discover -s tests -v
```

当前 **111** 项测试使用模拟 SMTP，不会真实发送邮件。覆盖参数校验、标题与正文组装、截断、可选字段省略、配置读取与错误提示、SSL/STARTTLS/不加密连接流程、发送失败与失败日志、JSON-RPC 协议处理、标准输出无日志污染，以及 0.2.0 新增的数据目录解析、项目参数、限流与存档、指令读取与确认、等待取消/EOF 和跨进程文件锁。

## 已知限制

- 邮件延迟约为分钟级，具体取决于邮箱服务商和网络；不保证实时送达。
- 发送失败不自动重试，失败内容只追加到本地日志，不自动补发；需要人工或后续版本处理。
- 0.2.0 只支持邮件通道，不支持 ntfy、webhook、企业微信等其他通道。
- 只支持 SMTP 账号密码或应用专用密码方式，不支持 OAuth 发信。
- 没有图形界面、通知队列、失败补发、邮件已读确认或跨机器同步。
- `wait_instruction` 的指令来自本地文件，不是远程推送；同一项目同时只允许一个等待者；超时不会自动重试或续等。
- `notify` 的 5 分钟限流按本地状态文件计算，不跨机器共享；没有 `project` 的调用也受限流约束。

## 许可证

本项目采用 MIT 许可证，版权行见 [LICENSE](LICENSE)。
