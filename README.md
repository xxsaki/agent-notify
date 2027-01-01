# Agent Notify

Agent Notify 是一个本地 MCP server：当 AI agent 完成任务、卡住、失败或需要人确认时，通过已配置的邮件通道主动把结果通知到外部收件人，不用等人传话。

当前版本为 **0.1.0**。它只实现邮件通道，但工具参数与具体通道解耦，后续增加 ntfy、webhook、企业微信等通道时不需要改动 `notify` 的参数。

## 适用场景

- agent 完成任务后，把任务名、摘要、测试结果等发给项目负责人。
- agent 卡住或失败时，把原因、风险和下一步建议发出去。
- agent 有需要拍板的问题时，通过邮件提醒收件人。
- 同一个工具可以服务任何项目、任何 agent、任何收件人，换一份配置即可。

## 运行要求

- Python 3.10 或更高版本。可用 `python --version` 确认版本；若 `python` 不可用，可尝试 `py --version`。Windows 上 `python3` 可能是 Microsoft Store 的别名而不可用，优先使用 `python` 或 `py`。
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
| `channel` | 是 | 通道名；0.1.0 只能是 `email` |
| `smtp_host` | 是 | SMTP 服务器地址，例如 Gmail 为 `smtp.gmail.com` |
| `smtp_port` | 是 | SMTP 端口，1 到 65535 的整数 |
| `smtp_security` | 是 | `ssl`、`starttls` 或 `none` |
| `username` | 是 | SMTP 登录账号 |
| `password` | 是 | SMTP 密码；Gmail 请填写应用专用密码 |
| `from` | 是 | 发件人地址 |
| `to` | 是 | 收件人地址组成的非空数组，可以填写多个收件人 |

所有字段都必填；即使 `smtp_security` 为 `none` 也需要 `username` 和 `password`，该模式仍会执行 SMTP 登录。`none` 表示连接不加密，账号和密码会明文传输，只建议在可信的本地测试环境使用，不要用于 Gmail 或公网邮件服务器。

配置文件查找顺序：

1. 环境变量 `AGENT_NOTIFY_CONFIG` 指定了非空路径时，读取该路径。
2. 否则读取 `agent_notify.py` 同目录下的 `config.json`。

路径不依赖启动时的工作目录。若 `AGENT_NOTIFY_CONFIG` 是相对路径，它相对脚本所在目录解析。失败日志 `notify-failures.log` 始终写到实际读取的配置文件所在目录。

配置缺失、字段缺失、字段值非法或 JSON 格式错误时，`notify` 会返回可读的错误说明并指出问题字段，不发送邮件，也不把堆栈抛给调用方。

### 3. 获取 Gmail 应用专用密码

普通 Gmail 密码不能用于这里的 SMTP 登录，需要使用应用专用密码：

1. 登录 Google 账号，在“安全性”中开启两步验证（2-Step Verification）。
2. 打开 <https://myaccount.google.com/apppasswords>，按页面提示重新验证身份。
3. 创建一个应用专用密码，名称可以填 `Agent Notify`。
4. 复制生成的 16 位密码，去掉空格后填入 `config.json` 的 `password`。Google 只展示一次，请直接保存在本地配置中，不要发到聊天、提交到仓库或写进通知内容。
5. Gmail 的 SMTP 配置可填：`smtp_host` 为 `smtp.gmail.com`，`smtp_port` 为 `465`，`smtp_security` 为 `ssl`；也可以使用 `587` 端口配合 `starttls`。`username` 和 `from` 填该 Gmail 地址。

如果账号没有“应用专用密码”入口，请确认两步验证已开启，或检查 Google Workspace 管理员是否禁用了该功能。0.1.0 不支持 OAuth 发信；受组织策略限制、无法使用 SMTP 应用专用密码时，请改用其他邮箱的 SMTP 设置。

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

如果配置文件不在脚本同目录，在“环境变量”中添加 `AGENT_NOTIFY_CONFIG`，值为配置文件的绝对路径。`agent_notify.py` 不应作为启动命令填在“启动命令”中，它是“参数”里的脚本路径。

3. 打开连接器的启用开关。若界面弹出“运行本地命令？”确认，确认这是你刚刚添加的 `agent-notify` 后再允许运行。
4. 点击“测试连接”，正常应显示“连接成功，共 1 个工具”。新建或刷新会话后，工具列表中应能看到 `notify`；在 DeepSeek Harness 中完整工具名显示为 `mcp__agent-notify__notify`。

修改 `agent_notify.py` 后，DeepSeek Harness 可能仍使用已启动的旧进程。请先在连接器页面停用再重新启用 `agent-notify`，然后确认工具列表和参数已经更新。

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

必填字段缺失、为空白或不是字符串，`status` 不在枚举内，或者传入了未定义的参数，都会返回错误，不发送邮件。每个文本字段最多保留 4000 个字符；超出时只保留前 4000 个字符并追加“（已截断）”，最终字段最长 4005 个字符。

### 调用示例

```json
{
  "task": "通知插件测试",
  "status": "done",
  "summary": "已完成最小 server 挂载并验证 notify 工具可见。",
  "source": "agent-notify / deepseek-harness",
  "details": "71 项模拟 SMTP 测试通过；尚未真实发信。",
  "risk": "真实邮件送达仍需填写本地配置后复测。",
  "next": "审核通过后发送一封测试邮件并核对格式。"
}
```

调用成功后返回实际收件人列表和最终邮件标题，例如：

```text
发送成功。收件人：recipient@example.com；标题：[done] [agent-notify / deepseek-harness] 通知插件测试
```

调用失败时返回明确原因，不假装成功。邮件格式：

- 标题：`[{status}] {task}`；提供了 `source` 时为 `[{status}] [{source}] {task}`。
- 正文：按“任务、状态、摘要、来源、详情、风险、下一步建议、发送时间”的顺序逐项列出；空的可选字段不出现。
- 发送时间为生成通知时的本地时间，包含时区偏移，例如 `2027-01-01 19:30:00 +08:00`。

## 发送行为与失败处理

- 只通过配置的 SMTP 服务器发送邮件，不执行命令、不读取配置文件以外的文件、不做其他联网操作。
- 标准输出只输出 MCP 协议消息，诊断信息只写标准错误，不污染协议流。
- SMTP 网络操作超时为 15 秒。这是每次网络操作的超时，不是整次调用的严格总时长上限。
- 发送失败不自动重试，避免重复邮件。失败原因会去掉配置中的账号、密码、SMTP 地址和收件人等值，不会回显密码。
- 发送失败时，把本次通知的 `failed_at`、`subject`、`body` 和脱敏后的 `reason` 作为一行 JSON 追加写入配置同目录的 `notify-failures.log`，不会把 SMTP 配置写入日志。参数或配置校验失败时不发邮件，也不写失败日志。
- 如果失败日志也写不进去，返回的错误会同时说明发送失败、日志写入失败以及通知内容未能留存。
- 部分收件人被服务器拒绝时视为失败，并写入失败日志；成功返回表示 SMTP 服务器已接受全部收件人的邮件，不等同于收件人已阅读。
- 同一任务的重复通知由调用方自律。0.1.0 不限流、不去重、不排队、不自动补发。

## 安全提醒

- 通知的 `task`、`summary`、`details` 等字段会进入邮件正文，失败时也会进入本地失败日志。**不要写入密码、令牌、应用专用密码、账号等敏感信息。**
- `config.json` 含 SMTP 密码或应用专用密码，只放本地；不要提交、打包或发给别人。仓库里的 `config.example.json` 只是占位示例。
- `config.json`、`notify-failures.log` 和 `__pycache__/` 已写入 `.gitignore`。提交前仍建议用 `git status` 确认它们没有出现。
- 不要把 `config.json` 的内容粘贴到 issue、聊天记录或测试输出中。
- `smtp_security` 为 `none` 时不加密传输凭据，仅用于可信测试环境。
- 通知内容会经过你配置的邮箱服务商；对敏感项目请先确认接收方和邮件服务策略可接受。

## 本地测试

在项目目录下执行：

```powershell
python -m py_compile agent_notify.py
python -m unittest discover -s tests -v
```

当前 71 项测试使用模拟 SMTP，不会真实发送邮件。覆盖参数校验、标题与正文组装、截断、可选字段省略、配置读取与错误提示、SSL/STARTTLS/不加密连接流程、发送失败与失败日志、JSON-RPC 协议处理和标准输出无日志污染。

## 已知限制

- 邮件延迟约为分钟级，具体取决于邮箱服务商和网络；不保证实时送达。
- 发送失败不自动重试，失败内容只追加到本地日志，不自动补发；需要人工或后续版本处理。
- 0.1.0 只支持邮件通道，不支持 ntfy、webhook、企业微信等其他通道。
- 只支持 SMTP 账号密码或应用专用密码方式，不支持 OAuth 发信。
- 没有图形界面、通知队列、失败补发、限流、去重或邮件已读确认。
- README 仅提供中文版本。

## 许可证

本项目采用 MIT 许可证，版权行见 [LICENSE](LICENSE)。
