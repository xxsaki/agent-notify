# Agent Notify

中文 | [English](README.en.md)

Agent Notify 是一个本地 MCP server，也是一套本地协作管理 CLI：当 AI agent 完成任务、卡住、失败或需要人确认时，可以通过邮件把结果主动通知到外部收件人；项目负责人也可以通过本地指令通道给 agent 下达下一步指令，不必等人传话。

当前版本为 **0.10.0**（核心；伴随插件 `dsh-muse-dispatch` 未改代码，仍为 0.9.0）。它提供两个工具：可像以前一样通过 MCP 连接器挂载，v0.9.0 起也可由伴随插件 `dsh-muse-dispatch` 直接注册为 DeepSeek Harness 原生工具（`notify` 与 `wait_instruction`）：

- `notify`：发送邮件通知；可选绑定已登记项目，写入项目存档并返回通知编号。
- `wait_instruction`：领取已登记项目的下一条负责人指令（新协作流程用 `timeout_seconds=0` 非阻塞领取），并用 `ack_id` 确认已执行的指令；仍保留阻塞等待能力（默认 20 秒）。

0.3.0 新增项目登记表、只读查看命令、可选的本机唤醒命令和 `doctor` 自检；0.3.1 新增交互式配置向导 `setup`；0.4.0 新增可选的 DeepSeek Harness 伴随插件（当时名为 `dsh-agent-notify`），用于唤醒有空闲会话的已映射项目；0.4.1 为该插件新增设置页（手动映射、数据目录、启用与暂停开关）和唤醒抑制（控制抑制、启动积压、窗口预算、运行时状态文件）；0.5.0 在插件设置页新增邮箱设置区（读取、保存核心 `config.json` 的发信/收件邮箱、授权码与 SMTP 参数，并发送测试邮件），核心新增 `test-mail` 子命令；0.6.0 将 `wait_instruction` 的默认等待从 240 秒改为 20 秒（上限 600 秒与显式 `timeout_seconds` 不变，CLI `wait`、`doctor` 提醒与协作协议同步，配合唤醒插件可让空闲会话被直接叫醒）；0.7.0 将伴随插件改名为 `dsh-muse-dispatch`（显示名「Muse派活 / Muse Dispatch」，行 id `muse-dispatch`，路由 `/muse-dispatch/...`，运行时状态目录 `.dsh-muse-dispatch/`），核心与插件统一版本 0.7.0，并新增 `migrate-dsh-plugin` 子命令，用于把 DSH profile 从旧插件平滑迁移到新插件；0.8.0 改为「`notify` 回报后停下、不等待/不续等，新指令由 `dsh-muse-dispatch` 唤醒插件触发后用 `wait_instruction`（`timeout_seconds=0`）非阻塞领取正文」的协作流程，协议模板、唤醒/积压文案、工具说明、`doctor` 提醒与文档同步，核心与插件统一版本 0.8.0（`wait_instruction` 的阻塞等待与默认 20 秒保留给人工/兼容用途）；0.9.0 为伴随插件新增原生工具注册（`nativeTools`）：插件直接把 `notify` 与 `wait_instruction` 注册为 DeepSeek Harness 原生工具，无需再手动添加 MCP 连接器；插件 Config 默认 `nativeTools: false` 保持升级行为不变，新装模板 `cordis.patch.yml` 默认 `nativeTools: true`（唤醒监控仍需在设置页配置数据目录并启用），核心与插件统一版本 0.9.0；0.9.1 为核心修复（伴随插件未改代码，仍为 0.9.0）：`wait_instruction` 读取指令时校验已读前缀的 SHA-256（`state.json` 的 `instructions_prefix_sha256`），文件被重写插入新指令、同长度改写或变短时自动把偏移归零从头重扫并记警告，不再因旧字节偏移吞掉新指令或误报坏行（详见下文「工具：`wait_instruction`」）；0.10.0 核心改为整文件扫描替代字节偏移：`state.json` 升级为 v2（`instructions_scan_version=2`、`consumed_ids` 与 `consumed_expires`、`warned_bad_lines`，删除 `instructions_offset`、`instructions_prefix_sha256`、`seen_ids`），已消费按过期时间淘汰并去掉 1000 条上限，旧状态自动迁移并入已消费，坏行按内容哈希只告警一次（核心 0.10.0，伴随插件未改代码仍为 0.9.0）。当前版本只实现邮件通道；`notify` 的参数与具体通道解耦，后续增加 ntfy、webhook、企业微信等时不需要改工具参数。

## 适用场景

- agent 完成任务后，把任务名、摘要、测试结果等发给项目负责人。
- agent 卡住或失败时，把原因、风险和下一步建议发出去。
- agent 有需要拍板的问题时，通过邮件提醒收件人。
- 多个人或多个项目共用一台电脑上的 Agent Notify，用项目标识区分存档、限流、等待者和指令。
- 多轮协作时，负责人用 `instruct` 写一条指令，agent 用 `wait_instruction`（`timeout_seconds=0`）领取；agent 发送通知后用 `notify` 回报并停下，新指令由唤醒插件唤醒后领取。
- 专供 Muse app 派活给 DSH：Muse 用专属邮箱接收 DSH 完成、阻塞或待确认的通知；借助长期记忆、定时任务与手机端，负责人不在电脑前也能审核、派单，DSH 在本机执行。优点是协作闭环不必等人守在电脑前，通知进入负责人熟悉的邮箱。
- 只需要单向邮件通知、不需要 DSH 执行与回传协作时，只使用 `notify` / `wait_instruction` 即可，不需要伴随插件与唤醒。

## 运行要求

- Python 3.10 或更高版本。可用 `python --version` 或 `py --version` 确认；已实测 `python` 3.12.4 与 `py` 3.14.0。
- 只用 Python 标准库，不需要安装任何第三方依赖。
- MCP server 由客户端按需拉起，不常驻后台。命令行工具是短进程，执行完即退出。
- 仅支持 Windows、macOS、Linux 上 Python 标准库可用的环境；Windows 并发和文件锁路径已在测试中覆盖。

## 安装与配置

### 1. 获取项目

```powershell
git clone https://github.com/xxsaki/agent-notify.git
cd agent-notify
```

### 2. 创建本地配置

#### 推荐：用交互式向导生成

在交互式终端中运行：

```powershell
python agent_notify.py setup
```

向导会依次询问：发信邮箱（同时写入 `username` 和 `from`）、应用专用密码（输入不回显）、收件人邮箱（多个用英文逗号分隔）、数据目录（回车使用 `~/agent-notify-data`）、SMTP 主机（回车使用 `smtp.gmail.com`）、SMTP 端口（回车使用 `465`）和安全模式（`ssl` / `starttls` / `none`，回车使用 `ssl`）。

写入配置后，向导会像 `doctor` 一样做一次 SMTP 登录测试：只登录后退出，不发送邮件（Gmail 仍会把这算作一次登录）。测试通过时退出码为 `0`；认证或连接失败时退出码为 `1`，但配置会保留，可按提示修正后重新运行 `setup` 或手动编辑 `config.json`。常规输出和错误信息都不会回显应用专用密码。

- 如果配置文件已存在，向导会先询问是否覆盖；只有输入 `y` 或 `yes` 才会继续，其他输入（包括直接回车）会取消且不改动现有配置。覆盖会重写整个配置，`wake_command` 会写回 `[]`，且不会生成含密码的备份。
- 配置写入使用同目录临时文件加原子替换；写入失败时旧配置保持不变。密码输入要求交互式终端；如果 stdin 不是终端（例如被其他程序接管），向导会拒绝写入配置，避免密码以可见方式输入。
- 配置路径仍遵循 `AGENT_NOTIFY_CONFIG` 环境变量；未指定时写入脚本同目录的 `config.json`。`setup` 是 CLI 子命令，不会出现在 MCP 工具列表中，也不改变工具参数。

#### 手动创建

仓库只包含占位示例，真实配置放在本地，不要提交：

```powershell
Copy-Item config.example.json config.json
```

编辑 `config.json`，填写发信账号、应用专用密码和收件人。字段如下：

| 字段 | 必填 | 说明 |
|---|---|---|
| `channel` | 是 | 通道名；0.4.0 只能是 `email` |
| `smtp_host` | 是 | SMTP 服务器地址，例如 Gmail 为 `smtp.gmail.com` |
| `smtp_port` | 是 | SMTP 端口，1 到 65535 的整数 |
| `smtp_security` | 是 | `ssl`、`starttls` 或 `none` |
| `username` | 是 | SMTP 登录账号 |
| `password` | 是 | SMTP 密码；Gmail 填应用专用密码 |
| `from` | 是 | 发件人地址 |
| `to` | 是 | 收件人地址组成的非空数组，可填多个收件人 |
| `data_dir` | 否 | 项目存档、项目登记表、状态和指令文件所在目录；不填时默认 `~/agent-notify-data` |
| `wake_command` | 否 | 本机唤醒命令参数数组；省略、`null` 或 `[]` 表示不启用。详见下文“唤醒命令” |

所有 SMTP 字段都必填。即使 `smtp_security` 为 `none`，也需要 `username` 和 `password`，该模式仍会执行 SMTP 登录。`none` 表示连接不加密，账号和密码会明文传输，只建议在可信本地测试环境使用，不要用于 Gmail 或公网邮件服务器。

`config.example.json` 里的 `data_dir` 写成 `../agent-notify-data`，即配置目录的上一级，避免把运行数据放进仓库；也可以删除该字段，改用 `~/agent-notify-data`。`wake_command` 默认是 `[]`，不要填写你不理解或不需要的命令。

配置文件查找顺序：

1. 环境变量 `AGENT_NOTIFY_CONFIG` 指定了非空路径时，读取该路径。相对路径相对脚本所在目录解析。
2. 否则读取 `agent_notify.py` 同目录下的 `config.json`。

不依赖启动时的工作目录。`notify-failures.log` 始终写到实际读取的配置文件所在目录。配置缺失、JSON 损坏或字段不合法时，邮件工具返回可读错误并指出问题字段，不发送邮件，也不把堆栈抛给调用方。

数据目录解析顺序：

1. 环境变量 `AGENT_NOTIFY_DATA_DIR` 非空时使用它；相对路径相对进程当前目录解析，`~` 会展开。
2. 否则使用配置中的 `data_dir`；相对路径相对配置文件所在目录解析，`~` 会展开。
3. 两者都没有时使用 `~/agent-notify-data`。

项目管理、指令和等待本身不发送邮件，不要求 SMTP 字段齐全。配置文件不存在时使用默认数据目录且不启用唤醒。配置存在但 JSON 损坏时：如果 `AGENT_NOTIFY_DATA_DIR` 已指定数据目录，`instruct` 仍会写入指令，在 stderr 警告并跳过唤醒；如果没有该环境变量，管理/等待/写入指令返回配置错误，避免猜测目录写错位置。配置可解析但 SMTP 字段或 `wake_command` 非法时，`instruct` 照常写入指令，在 stderr 警告并跳过唤醒；邮件工具与 `doctor` 会报告配置错误。

### 3. 获取 Gmail 应用专用密码

普通 Gmail 密码不能用于这里的 SMTP 登录，需要使用应用专用密码：

1. 登录 Google 账号，在“安全性”中开启两步验证（2-Step Verification）。
2. 打开 <https://myaccount.google.com/apppasswords>，按页面提示重新验证身份。
3. 创建一个应用专用密码，名称可填 `Agent Notify`。
4. 复制生成的 16 位密码，去掉空格后填入 `config.json` 的 `password`。Google 只展示一次，请直接保存在本地配置中，不要发到聊天、提交到仓库或写进通知内容。
5. Gmail 的 SMTP 配置可填：`smtp_host` 为 `smtp.gmail.com`，`smtp_port` 为 `465`，`smtp_security` 为 `ssl`；也可以使用 `587` 端口配合 `starttls`。`username` 和 `from` 填该 Gmail 地址。

如果账号没有“应用专用密码”入口，请确认两步验证已开启，或检查 Google Workspace 管理员是否禁用了该功能。0.4.0 不支持 OAuth 发信；受组织策略限制、无法使用 SMTP 应用专用密码时，请改用其他邮箱的 SMTP 设置。

不再使用某个应用专用密码时，可以在同一个 Google 账号页面撤销它。

### 4. 其他邮箱

其他邮箱按其服务商文档填写 `smtp_host`、`smtp_port`、`smtp_security`、`username`、`password` 和 `from`。有的服务商要求使用“应用专用密码”或专门的 SMTP 授权码；请按其要求填写，不要猜测端口或安全模式。收件人写在 `to` 数组中，例如：

```json
"to": ["first@example.com", "second@example.com"]
```

## 项目登记与本地协作

### 数据目录里有什么

项目标识 `project` 必须匹配 `^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$`：1–64 位小写字母、数字、下划线或连字符，首尾必须是字母或数字。

```text
<data_dir>/
  projects.json                 # 项目登记表（由 CLI 或首次写入自动建立）
  .projects.lock                # 登记表并发锁（写入时使用）
  <project>/
    log.md                      # 通知、指令、警告的项目日志
    state.json                  # 指令、pending、限流状态
    .state.lock                 # 项目状态锁
    .waiter.lock                # 等待者锁
    instructions.jsonl          # 指令文件
```

`projects.json` 由 `register`/`unregister` 维护；MCP server 和 `wait_instruction` 不会替换或清空它。登记表损坏时工具返回错误并保留原文件，不会静默覆盖。

### 首次升级和自动补登记

如果数据目录已有**旧版项目目录**（`<data_dir>/<合法标识>/`）但尚无 `projects.json`，第一次需要登记表写入的操作（例如 `register`、带 `project` 的 `notify`、`wait_instruction` 或 `instruct`）会在锁内按目录自动补登记，这些旧项目绑定路径为“未绑定”。这个补登记**仅在 `projects.json` 缺失时发生一次**。只读的 `list`、`status`、`doctor` 不触发补登记，也不创建登记表或锁文件。

一旦登记表已存在，`unregister` 移除项目后不会因为数据目录仍在就被自动登记回来。若登记表已存在而某项目目录没有登记，工具返回“项目未登记”并提示运行 `register`。

### 命令行入口

以下命令都在项目目录内运行；本机 `python` 不可用时改用 `py`，启动命令以你的环境为准：

```powershell
python agent_notify.py --help
```

不带子命令启动时进入 MCP stdio server；带子命令时执行本地管理命令。退出码约定：

| 退出码 | 含义 |
|---|---|
| `0` | 成功（包含“尚无已登记项目”的只读结果，以及指令已写入但唤醒失败的有警告结果） |
| `1` | 业务失败：配置/数据/锁错误、项目未登记、发送失败、校验失败、doctor 有失败项等 |
| `2` | 用法错误：参数缺失、未知子命令、类型/范围不对等 argparse 错误 |

成功结果与普通日志写 stdout；警告和错误写 stderr。`--help` 和子命令帮助只输出帮助并以 0 退出，不启动 server。`list`、`status`、`doctor` 只输出人类可读文本，不输出 JSON。

常用命令：

```powershell
# 交互式生成或覆盖本地配置（密码隐藏输入；写入后只做 SMTP 登录测试，不发信）
python agent_notify.py setup

# 发送一封真实的测试邮件（不写状态、日志与限流记录）
python agent_notify.py test-mail

# 把 DSH profile 从旧插件 dsh-agent-notify 迁移到 dsh-muse-dispatch（默认只预演，加 --apply 才写入）
python agent_notify.py migrate-dsh-plugin --profile desktop
python agent_notify.py migrate-dsh-plugin --profile desktop --apply

# 登记项目，可选绑定项目目录（会向该目录的 AGENTS.md 追加协议片段）
python agent_notify.py register my-project --path C:\work\my-project

# 只登记项目和本地存档，不需要绑定目录
python agent_notify.py register my-project

# 查看已登记项目（只读，不创建目录、锁或登记表）
python agent_notify.py list
python agent_notify.py status
python agent_notify.py status my-project

# 给已登记项目写指令
python agent_notify.py instruct my-project --text "请先运行测试再提交报告。" --type instruction --reply-to 20270101-193000-a1b2c3
python agent_notify.py instruct my-project --text-file C:\notes\instruction.txt --expires-hours 24

# 命令行发送通知（与 MCP notify 使用同一执行逻辑和存档）
python agent_notify.py notify --project my-project --task "完成测试" --status done --summary "全部测试通过" --details "165 项" --next "等待复核"

# 领取/确认指令（stdout 与 MCP 工具返回文本一致：紧凑 JSON）；新协作流程用 --timeout 0 非阻塞领取
python agent_notify.py wait my-project --timeout 0
python agent_notify.py wait my-project --timeout 0 --ack-id instr-20270101-193000-a1b2c3
# 阻塞等待（人工/兼容用途）：默认等待 20 秒
python agent_notify.py wait my-project                      # 默认等待 20 秒
python agent_notify.py wait my-project --timeout 30

# 只读自检；--no-network 跳过 SMTP 登录探测
python agent_notify.py doctor --no-network
python agent_notify.py doctor

# 取消登记，保留 <data_dir>/<project>/ 下的所有数据
python agent_notify.py unregister my-project
```

### `register` 与协作协议

`register` 是幂等的：

- 名称合法且目录存在时登记项目；重复登记已存在项目不会重置已有绑定路径或登记时间。
- 登记表已有项目但从未绑定路径时，再次 `register --path DIR` 可补上路径。
- 同一项目若已绑定到其他路径，拒绝覆盖。
- 绑定目录中的 `AGENTS.md` 没有开始标记 `<!-- agent-notify:protocol v1 -->` 时，会追加一段中文协作协议（以 `<!-- /agent-notify:protocol v1 -->` 结束）。已有内容保留；已有开始标记则跳过。`AGENTS.md` 不是有效 UTF-8 文本、无法写入或路径不是已有目录时报错。
- 失败信息会说明项目数据目录、`instructions.jsonl` 或协议片段是否可能已经写入，以及能否直接重试（重复执行是安全的）。
- `unregister` 只从登记表移除项目，不删除项目数据、指令、日志或 `AGENTS.md`。

写入的协议会告诉该项目的 agent：新会话开始时先用 `wait_instruction`（`timeout_seconds=0`）检查预置指令；任务完成、卡住、失败或有问题时用指定 `project` 标识调用 `notify` 回报后停下，不要调用 `wait_instruction` 等待，也不要续等或轮询；收到唤醒消息或 `instruction` 后调用 `wait_instruction`（`timeout_seconds=0`）非阻塞领取正文并执行，执行完带 `ack_id` 再调用一次确认，随后 `notify` 回报并停下；`wait_user`/`stop` 返回即停、无需 ack；同一条指令只执行一次；未收到唤醒则保持停下；未获明确批准不 commit/push/建远程仓库，不读取 `config.json`，不把敏感信息写进通知。该片段只是协作提示；是否遵守取决于 agent 和项目自身规则，需要人按项目情况复核。已登记项目的 `AGENTS.md` 片段不会自动更新（已有开始标记即跳过）；v0.8.0 之前登记的项目需要人工把旧片段（含「随后调用 `wait_instruction` 等待指导」「超时后最多续等 2 次」）替换为新片段，或删掉旧片段后重新 `register`。

### 唤醒命令 `wake_command`

`config.json` 可选的 `wake_command` 是一个非空字符串组成的数组，例如：

```json
"wake_command": ["python", "C:\\tools\\wake_agent.py", "--project", "my-project"]
```

规则与边界：

- 省略、`null`、`[]` 表示未启用；非空数组最多 32 项，每项最多 1000 字符，首项必须是非空字符串，其余项可以是空字符串。
- 它只在命令行 `instruct` 成功写入指令后执行一次；MCP 的 `notify`、`wait_instruction` 和 server 启动都不会执行它。
- 子进程继承 `instruct` 进程的环境变量与环境变量中的当前工作目录；其标准输出和标准错误会送到 `DEVNULL`，不会污染 `instruct` 的 stdout，也不会回显。
- 最多等待 15 秒；启动失败、非零退出或超时都只向 stderr 打印警告，指令已经写入并保留，`instruct` 仍以 0 退出。超时的子进程会被终止；直接子进程输出被丢弃，但其自行派生的后台进程/全局调用方 `instruct` 不应假设一定被终止。
- 如果你不需要本机唤醒，保持 `wake_command` 为空或不配置即可。

> **安全提醒：`wake_command` 是通用本机命令，可以执行任意已授权程序，不是只运行通知脚本。** 只写入你信任的命令和参数；不要让它读取或回显密钥，也不要把不受信任的输入拼进参数。它只在写指令时显式触发，不能通过远程邮件或 MCP 客户端触发。

### `list`、`status` 与 `doctor`

- `list`：只读列出所有已登记项目的绑定路径、登记时间和待处理总数。没有登记表或没有项目时显示“尚无已登记项目。”并以 0 退出，不创建任何文件。每个项目会标注最近通知结果；最近通知未确定时显示“未知”。
- `status [project]`：默认显示全部已登记项目摘要，指定 `project` 时显示该项目的待领取指令数、pending 未 ack 的 ID、待处理总数、等待者和最近通知，并列出最新在前的最近 5 条日志记录（时间、标题、摘要首条并在超长时截断）。某个项目的状态/日志损坏只在它自己那一行或详情里报错，其他项目仍正常显示，整体退出码为 1。`status` 不创建锁文件、不修改数据；它探测等待者时不会新建锁文件，也不会中断正在等待的进程。
- `doctor`：只读检查 Python 版本、配置 JSON 与字段、SMTP 登录、数据目录、登记表、版本与工具定义，并提醒客户端工具超时。默认联网真实登录 SMTP（只登录后退出，不发送邮件，但 Gmail 仍计为一次真实登录）；`--no-network` 跳过这一项。`doctor` 不创建数据目录、锁文件或登记表；数据目录不存在时会报失败并提示先运行 `register` 或启动一次 MCP server。

### `instruct` 输入规则

- `--text` 与 `--text-file` 二选一。`--text-file` 按 UTF-8（允许 BOM，读取时去掉 BOM）读入，保留换行；文件不是有效 UTF-8 或不可读时报错。
- 指令正文按原文写入，`strip()` 只用于判断是否为空；空、全空白或超过 4000 字会报错而不截断。需要长指令时请拆分。
- `--type` 为 `instruction`（默认）、`wait_user` 或 `stop`。`--expires-hours` 为 1 到 8760 的整数，默认 24。
- `--reply-to` 可选且必须为非空字符串；只原样保存和返回，不校验其业务含义。
- 指令 ID 由服务端生成，格式 `instr-YYYYMMDD-HHMMSS-6位随机十六进制`，在该项目锁内扫描已有 ID 防碰撞。写入 `<data_dir>/<project>/instructions.jsonl`；已有文件缺少末尾换行时先补换行，不会清空已有内容。
- 未登记项目会报错，不会创建项目数据目录、锁文件或指令文件。

## 在 DeepSeek Harness 中挂载

以 DeepSeek Harness 当前版本的连接器界面为例：

1. 打开“插件”，在“连接器”区域点击“添加 MCP 服务器”。
2. 连接方式选择“本地命令”，按下表填写。下面的参数路径是示例，请替换为自己的项目目录；这是界面填写说明，不是可直接导入的 JSON 文件：

```text
名称：agent-notify
连接方式：本地命令
启动命令：python
参数：C:\path\to\agent-notify\agent_notify.py
环境变量：（留空）
工作目录：（留空）
```

如果 `python` 不可用，先在 PowerShell 中用 `python --version` / `py --version` 实测；若用 `py`，把“启动命令”改为 `py`，参数仍是脚本路径。若 PowerShell 找不到启动命令，用 `(Get-Command python).Source`（或 `(Get-Command py).Source`）查出解释器绝对路径填入。不要把 `agent_notify.py` 填在“启动命令”中，它是参数里的脚本路径。

如果配置文件不在脚本同目录，在“环境变量”中添加 `AGENT_NOTIFY_CONFIG`，值为配置文件的绝对路径。需要自定义数据目录时，在“环境变量”中添加 `AGENT_NOTIFY_DATA_DIR`。不需要给 MCP server 配置 `wake_command`，它也不会由 MCP 工具触发。

3. 打开连接器的启用开关。若界面弹出“运行本地命令？”确认，确认这是你刚刚添加的 `agent-notify` 后再允许运行。
4. 点击“测试连接”，正常应显示“连接成功，共 2 个工具”。新建或刷新会话后，工具列表应能看到 `notify` 和 `wait_instruction`；在 DeepSeek Harness 中完整工具名分别是 `mcp__agent-notify__notify` 和 `mcp__agent-notify__wait_instruction`。

修改 `agent_notify.py` 后，DeepSeek Harness 可能仍使用已启动的旧进程。请先在连接器页面停用再重新启用 `agent-notify`，然后确认工具列表和参数已经更新。

### 原生工具注册（v0.9.0）

v0.9.0 起，伴随插件 `dsh-muse-dispatch` 在配置 `nativeTools: true` 时，会通过 DSH 的 `tools` 服务直接注册 `notify` 与 `wait_instruction` 两个原生工具（工具清单在 `dsh-muse-dispatch/native-tools.json`，实现为调用核心 CLI，参数、返回文本与 MCP 工具一致）。此时 DSH 会话里直接出现 `notify` 与 `wait_instruction`，不再需要手动添加 `agent-notify` MCP 连接器；其他 MCP 客户端仍需按上一节手动挂载核心 MCP server。

- **新装默认开启**：插件包自带的 `cordis.patch.yml` 模板设 `nativeTools: true`，安装插件后即注册原生工具（插件的唤醒监控仍默认关闭，需要在设置页配置数据目录并启用）。原生工具注册由 `nativeTools` 控制，与唤醒监控的启用/暂停开关相互独立。
- **升级用户默认不变**：插件配置 schema 中 `nativeTools` 默认为 `false`；已安装用户升级后不会自动注册原生工具，行为与 v0.8.0 相同。要启用，在 profile 的 `cordis.patch.yml` 中给 `muse-dispatch` 覆盖条目的 `config` 加上 `nativeTools: true`（或在设置页保存一次后编辑该覆盖条目），保存并重载插件后生效。
- **与 MCP 连接器并存**：若仍保留 `agent-notify` MCP 连接器，会话里会同时看到 `mcp__agent-notify__notify` / `mcp__agent-notify__wait_instruction` 与原生 `notify` / `wait_instruction`。两者底层调用同一核心、共享同一数据目录与状态，但工具重复会占用提示并可能让模型重复调用；插件注册后会尽力检查 `mcp__agent-notify__notify` 是否存在，若存在会记录警告 `检测到 agent-notify MCP 连接器仍在提供同名工具；建议停用它以免重复。` 建议二选一：启用原生工具后停用 MCP 连接器。
- **可见范围**：原生工具只对加载了本插件且 `nativeTools` 开启的 DSH 宿主会话可见；它们不是 MCP 工具，不出现在其他 MCP 客户端中。
- **超时与取消**：原生 `notify` 的硬超时为 120 秒；原生 `wait_instruction` 的声明超时为 610 秒（`timeout_seconds` 上限 600 秒 + 10 秒余量），`timeout_seconds` 默认仍为 20 秒，传 `0` 只领取不等待，超过 600 按 600 处理。调用取消（`exec.signal`）或插件卸载/停用时会终止正在运行的核心子进程。
- **兼容性**：需要 DSH 提供兼容的 `tools` 服务与 `@deepseek-ai/dsh-tools` 的 `defineTool`（本机在 0.4.0-rc.2 验收）；缺失或版本不兼容时插件记录警告 `nativeTools 已开启，但当前 DSH 版本不提供兼容的 tools API；原生工具未注册。` 并降级，其余功能（唤醒、设置页）继续工作。

### 客户端工具超时设置

新协作流程（v0.8.0）不等待：唤醒后传 `timeout_seconds=0` 非阻塞领取，立即返回指令或 `{"status":"timeout"}`，不会触发客户端超时。`wait_instruction` 仍保留阻塞等待能力：默认等待 20 秒，最长可传入 600 秒。DeepSeek Harness 的 MCP 连接器默认每次工具调用只等 60,000 毫秒（60 秒），默认的 20 秒已在这个范围内，不会再被默认客户端超时掐断。只有显式传入更长的 `timeout_seconds`（例如 240 秒或 600 秒）时，才需要把 DSH 对这个 MCP 服务器的工具调用超时设为大于 600 秒，例如 `660000` 毫秒。

在 DSH 当前 profile 的 `cordis.patch.yml` 中，为 `agent-notify` 这一条 MCP 配置加上 `toolCallTimeoutMs: 660000`（仅在需要显式长等待时）。完整条目示例（启动命令和脚本路径按本机情况修改）：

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

其他 MCP 客户端没有统一的超时字段名。如果显式使用较长等待，请查看各自文档中的工具调用超时设置，将其设为大于 600 秒（例如 660 秒）。如果客户端把单次工具调用超时固定为 60 秒且无法配置，默认的 20 秒仍可用；显式 `timeout_seconds` 则不应超过该限制。其他支持 stdio MCP 的客户端通常可用如下配置，具体字段名以客户端文档为准：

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

## 可选伴随插件：DeepSeek Harness 会话唤醒

`dsh-muse-dispatch`（显示名「Muse Dispatch」，v0.7.0 起由 `dsh-agent-notify` 改名而来）是 v0.4.0 新增、v0.4.1 与 v0.5.0 完善的 DeepSeek Harness 插件，用来补上一个冷启动缺口：本地指令已经写给某个项目，但原来负责该项目的 DSH 会话处于空闲，没有人主动调用 `wait_instruction`。插件发现这个项目有未领取指令时，会提醒已映射的空闲会话去领取；同时用暂停开关、控制抑制、启动积压与窗口预算避免打扰。v0.5.0 起，同一个设置页还可读取、保存核心 `config.json` 的邮件设置并发起测试发信。v0.8.0 起，唤醒消息提示会话用 `wait_instruction`（`timeout_seconds=0`）非阻塞领取指令正文，执行完用 `notify` 回报后停下，不再在会话里等待下一条指令。它专供 Muse 派活给 DSH 使用：Muse 通过专属邮箱接收通知并派发指令，DSH 在本机执行；它不替代核心 Agent Notify，也不需要其他 MCP 客户端安装。

它是 DSH 的伴随插件，不是新的 MCP server，也不替代上一节的核心 MCP server。v0.9.0 起它还可在 DSH 内直接注册 `notify` 与 `wait_instruction` 原生工具（`nativeTools`），启用后不必再手动添加 MCP 连接器；其他 MCP 客户端仍需核心 MCP server。只使用其他 MCP 客户端、且不需要自动唤醒时，可以完全不安装它。插件默认关闭（唤醒监控）；新装模板的 `nativeTools` 默认开启。

要求：

- DeepSeek Harness 0.4.x；本机实际验收使用的是 **0.4.0-rc.2**。它依赖 DSH 的插件包和 `sessionController` 接口，其他 DSH 版本或其他 MCP 客户端不保证可用。
- 已在核心 Agent Notify 中登记项目，并有一个可以接收消息的现有 DSH 会话。插件不会创建会话。
- 运行时只用 Node 内置模块和 DSH 自带的 `@deepseek-ai/schemastery`（由 DSH 宿主提供，无需另行安装第三方依赖）；启用原生工具时还会使用 DSH 自带的 `@deepseek-ai/dsh-tools` 与 `tools` 服务（均为 DSH 宿主提供，`peerDependencies` 声明，无需另行安装第三方依赖）。

### 1. 安装插件

1. 确认已按前面的步骤克隆并配置 Agent Notify；插件就在仓库的 `dsh-muse-dispatch` 子目录。
2. 打开 DeepSeek Harness 的“插件”页面，点击“添加插件”，选择本地目录 `agent-notify\dsh-muse-dispatch` 并完成安装。不同 DSH 版本的界面入口可能略有差异，也可以使用该版本 DSH 提供的本地插件安装方式。
3. 已安装列表里应出现“Muse Dispatch”（包名 `dsh-muse-dispatch`）。它默认不启用唤醒监控；新装模板已设 `nativeTools: true`，装完即注册原生工具（见上文「原生工具注册」）。
4. 从旧版 `dsh-agent-notify`（v0.5.0 及以前）升级时，按下面的“从旧版升级”操作。

#### 从旧版 `dsh-agent-notify` 升级（v0.7.0）

市场里已有同名插件 `dsh-agent-notify`，本插件因此改名为 `dsh-muse-dispatch`；旧目录不保留垫片，升级需要改 profile 里的依赖、bundle 与覆盖条目。建议顺序：

1. `git pull` 拿到 v0.7.0 仓库。
2. 在 DSH 插件页卸载旧插件（如果已安装），再“添加插件”选择新目录 `agent-notify\dsh-muse-dispatch` 并安装。
3. 运行迁移命令（默认只预演，不写任何文件；加 `--apply` 才写入，写入前自动备份为 `package.json.bak-<时间戳>` 与 `cordis.patch.yml.bak-<时间戳>`）：

   ```powershell
   python agent_notify.py migrate-dsh-plugin --profile desktop            # 预演
   python agent_notify.py migrate-dsh-plugin --profile desktop --apply    # 写入
   ```

   也可用 `--dsh-home` 指定 DSH home，或使用环境变量 `DSH_PROFILE` / `DSH_HOME`（默认 desktop 与 `~/.dsh`）。迁移会：把 profile `package.json` 的 `dependencies.dsh-agent-notify` 改名为 `dsh-muse-dispatch`（`link:` 目标若为旧目录名且新目录存在，同步指向新目录），把 `dsh.profile.bundles` 中的旧包名改为新包名；把 `cordis.patch.yml` 里旧覆盖条目 `- id: agent-notify-wake` / `name: 'dsh-agent-notify'` 改为 `- id: muse-dispatch` / `name: 'dsh-muse-dispatch'`，`config` 整块原样保留（启用状态、数据目录与项目映射都不变）。如果新插件已经写入默认覆盖条目 `- id: muse-dispatch`，迁移会把旧条目合并到新条目并删除旧条目，以旧 `config` 为准，不产生重复行。若 `cordis.patch.yml` 的 `insert` 列表里手写过旧/新插件行 id，或 `$DSH_HOME/cordis.patch.yml` 提及旧/新插件标识，迁移会中止并提示人工处理，不静默留下重复行。迁移不读取也不修改真实 `config.json`，输出不包含会话 id。
4. 把旧的运行时状态 `<dataDir>/.dsh-agent-notify/wake-state.json` 复制到 `<dataDir>/.dsh-muse-dispatch/wake-state.json`：`--apply` 时若新路径不存在会自动复制并保留旧文件作备份；若新路径已存在且内容不同则跳过并提示。之后插件只读写新路径。
5. 重启或刷新 DSH，打开“Muse Dispatch”设置页确认旧映射仍然存在。确认无误后可删除旧目录 `dsh-agent-notify\` 与旧状态目录 `.dsh-agent-notify\`；旧目录不保留兼容垫片，也不接受旧包名。

### 2. 在插件设置页配置（v0.4.1 / v0.5.0）

在“插件”页面打开“Muse Dispatch”，在它的设置页点“配置”，即可完成全部配置，不需要手改 `cordis.patch.yml`：

![Muse Dispatch 设置页：唤醒开关、数据目录、项目 ↔ 会话映射、新增映射与已登记项目](dsh-muse-dispatch/assets/settings-page.png)

- **启用开关**：默认关闭；关闭时不读取数据目录、不轮询，也不执行任何唤醒。启用前须先设置合法的数据目录。
- **暂停开关**：独立于启用开关。暂停时插件不轮询、不唤醒、不计次、不写状态文件；从暂停恢复（暂停开→关）会清除运行时唤醒状态（控制抑制、启动积压与窗口预算），这是人工恢复出口。关闭启用开关不影响暂停状态。
- **数据目录**：核心 Agent Notify 数据目录的绝对路径（`AGENT_NOTIFY_DATA_DIR`、配置里的 `data_dir`，或默认的 `~/agent-notify-data`）；**不是** `config.json` 所在目录。页面只读取 `<dataDir>/projects.json` 里的已登记项目名称。
- **项目 ↔ 会话映射**：项目名可从“已登记项目”清单点击填入，也可手动输入（小写字母、数字、下划线或连字符，1–64 位，首尾为字母或数字；未登记的名字会提示但不阻止保存，稍后登记即可生效）；会话可从当前 DSH 会话列表选择（显示标题与 Session ID），也可手动粘贴 Session ID（非空、不超过 512 个字符、不含控制字符）。一个会话只能映射一个项目，保存时会拦截与其他项目重复的会话；同一项目名重复添加也会被拦截，已有条目用“编辑”修改；删除需要确认。
- **保存即热生效**：开关、数据目录与映射的修改直接应用到运行中的插件，无需禁用再启用或重新加载 DSH；保存被拒绝（如版本冲突）时页面会提示。
- 设置由 DSH 写入当前 profile 的 Cordis patch，写入的是 `- id: muse-dispatch` 的覆盖条目（`name: 'dsh-muse-dispatch'`）。手写的同名 `- insert:` 条目会与插件包自带的默认条目重复，设置页能显示但保存会被 DSH 拒绝（`settings/rejected ... is overridden by a home patch or command-line overlay`）；把它改成覆盖条目即可。也可以继续手写覆盖条目（`enabled`、`paused`、`nativeTools`、`dataDir`、`projects`），但推荐使用设置页。旧版 `agent-notify-wake` / `dsh-agent-notify` 的覆盖条目用 `migrate-dsh-plugin` 迁移（见上文）。
- `projects` 的键是小写项目名，且必须已在核心登记；值是现有 DSH 会话 id。多个项目独立检查。没有可用映射或映射冲突时不会唤醒任何人，并记录可见警告。
- 核心工具仍须可用：可用 v0.9.0 的原生工具（`nativeTools: true`），或保留核心 MCP 连接器；真正的领取由 `wait_instruction`（`timeout_seconds=0` 非阻塞）完成。

#### 邮件通知设置（v0.5.0）

设置页新增「邮件通知（核心 config.json）」区，用于配置核心 Agent Notify 的邮件通道；唤醒监控本身仍不读取 `config.json`：

- **发信邮箱**：对应 `config.json` 的 `username`，同时作为 SMTP 用户名；页面会提示它与原 `from` 不一致时保存会把 `username` 改为发信邮箱（否则无法登录 SMTP）。
- **收件邮箱**：对应 `to`，支持多个地址（英文逗号、中文逗号、分号或换行分隔）；至少一个，格式错误会被拦截。
- **SMTP 授权码**：对应 `password`，只写入核心 `config.json`，页面只显示是否已设置（`passwordSet`），永不回显；已设置时留空保持不变，未设置时必填。授权码不会出现在 HTTP 响应、错误消息、子进程命令行或环境变量中。
- **保存邮件设置**：保存前校验现有 `config.json` 可解析且新值合法；保留文件中的未知键，只修改表单涉及的字段；现有文件不是合法 JSON 或校验失败时拒绝覆盖并提示。保存后下一次通知立即生效（核心每次发信都读取 `config.json`）。核心 `data_dir` 与本插件数据目录不一致时只提示，不修改。
- **发送测试邮件**：调用核心 `test-mail` 真实发送一封测试邮件（标题 `[question] Agent Notify 邮箱配置测试`，正文说明适用场景与优点），不写项目状态、日志、限流记录或数据目录；失败时返回脱敏错误。
- **高级设置**：SMTP 服务器、端口与加密方式（默认 Gmail：`smtp.gmail.com` / 465 / `ssl`；可选 `starttls`、`none`）；核心配置文件路径（`coreConfigPath`，留空时自动探测为插件目录上一级的 `config.json`）与 Python 解释器（`pythonPath`，留空使用 `python`）。路径设置保存在本插件配置中，保存后自动重新读取邮件设置。
- **接口与安全**：`/muse-dispatch/email`（GET 读取安全视图 / POST 保存）与 `/muse-dispatch/email/test`（POST 测试发信）要求同源、`Content-Type: application/json` 与请求体大小上限，并沿用 DSH webServer 的鉴权。已在 DSH 桌面 GUI 中验证保存与测试发信（Electron 内的 POST 兼容）。
- **适用场景与优点**：Agent Notify 专供 Muse app 派活给 DSH 使用，Muse 通过专属邮箱接收通知；长期记忆、定时任务与手机端让负责人在不在电脑前时也能审核、派单，DSH 在本机执行。相比手工编辑 JSON，设置页提供单一配置源、授权码只写不回显、未知键保留、损坏文件不覆盖、测试发信不污染状态与日志，以及隔离验收过的失败脱敏。只需要单向通知的用户不需要伴随插件与唤醒。

### 3. 行为与边界

- 每 5 秒检查一次；只读取映射项目的 `<dataDir>/<project>/state.json` 与 `instructions.jsonl`，以及自己的运行时状态文件 `<dataDir>/.dsh-muse-dispatch/wake-state.json`；唤醒检查不读取 `config.json`、密码或邮件内容（只有设置页的邮件区与测试发信会按用户操作读取/写入核心 `config.json`）。
- 以核心状态为准：`consumed_ids` 或 `pending` 中已有的指令视为已领取；过期、非法的指令行忽略。真正的领取与确认仍由核心 `wait_instruction` 完成，插件不改写状态、指令文件或登记表。
- 只有 `type` 为 `instruction` 的未领取、未过期指令才是唤醒候选；`stop` 与 `wait_user` 本身从不触发唤醒。
- **控制抑制**：一条 `stop` 或 `wait_user` 被核心领取（其 id 出现在 `consumed_ids` 中）后，插件记录该控制；在它之后出现新的普通指令（`instruction`，行号更大，无论该指令是否已领取或过期）之前，不唤醒、不提示、不计预算。抑制记录持久化在运行时状态文件里，跨插件重启/重载有效。
- **启动积压**：插件启动或重载后首次成功评估某个项目时，若已存在未领取的普通指令且运行时状态里没有该项目的积压记录，就把这些指令记为启动积压。此时最多向空闲会话提交一次启动提示（告知先询问用户并等待确认，不要直接执行；用户确认后用 `wait_instruction`（`timeout_seconds=0`）领取）；提示计入窗口预算与重试节奏，成功一次后不再唤醒或提示，直到积压中的指令全部被领取；此后新到的普通指令恢复正常唤醒。积压判定只在首次成功评估时做一次，结果持久化。
- **窗口预算**：每个项目在任意 10 分钟滑动窗口内最多 3 次唤醒或启动提示尝试（包括失败；忙碌会话不计次也不占预算）。预算时间戳持久化，跨插件重启/重载有效。同一批未领取指令仍保留进程内的 2 次尝试上限：首次后至少冷却 30 秒，第二次还须距首次至少 120 秒；无法解析会话、会话不可用或 `steer` 被拒绝都算一次尝试。
- 只唤醒状态为 `idle` 的映射会话；忙碌或暂停的会话跳过本次检查，不计尝试次数。
- 运行时状态文件 `<dataDir>/.dsh-muse-dispatch/wake-state.json` 采用同目录临时文件 + fsync + rename 原子写入。文件缺失视为空状态；文件损坏或不可读时插件保守失败：暂停全部自动唤醒、不覆盖该文件、限频（60 秒）记录警告，修复或删除该文件后自动恢复。暂停时完全不读写该文件（恢复时的清除除外）。
- 唤醒消息只包含项目名和 `wait_instruction` 调用提示，不包含指令正文；`source.kind` 为 `user`。普通唤醒文案为 `[Agent Notify] <project> 有新指令，请用 wait_instruction（timeout_seconds=0）领取执行；执行完用 notify 回报后停下，不要等待。`；启动积压提示文案为 `[Agent Notify] <project> 启动时检测到 <n> 条未领取指令，请先提示用户并等待确认，不要直接执行；用户确认后用 wait_instruction（timeout_seconds=0）领取。` 唤醒消息本身不携带指令正文，也不要求会话阻塞等待；没有收到唤醒的会话保持停下，不轮询。
- 唤醒监控不会发邮件或调用 `notify`，也不会创建会话或自动确认指令；只有用户在设置页点击「发送测试邮件」时才会调用核心 `test-mail` 真实发一封测试邮件。禁用或卸载它只停止唤醒，不影响核心 MCP 工具与待处理指令。
- 它不是通用的后台调度器，只在运行中的 DSH 内工作，也不适用于其他 MCP 客户端。

### 4. 本机实测与卸载

v0.4.0 在 Windows、时区 +09:00 使用 DSH **0.4.0-rc.2** 做了隔离实测：临时数据目录、临时登记项目 `wake_v04_test`、临时测试 MCP 连接器和单独创建的测试会话。指令 `instr-20270102-025132-263cd5` 写入后，自动唤醒在会话空闲时成功注入；测试会话通过临时 MCP 连接调用 `wait_instruction` 领取并确认该指令。实测没有使用真实邮件配置、没有发送邮件。验收后临时映射、测试连接、测试会话和临时数据已清理，插件保持默认关闭。

v0.4.1 在同样的 Windows、时区 +09:00、DSH **0.4.0-rc.2** 环境实测：设置页可完成数据目录、启用/暂停开关与项目↔会话映射的增改删，冲突与非法输入被拦截，保存即热生效；暂停时完全不轮询、不唤醒、不写状态文件，恢复后清除控制抑制、启动积压与窗口预算；已领取的 `stop`/`wait_user` 抑制后续唤醒，新 `instruction` 解除；启动积压只提示一次；每项目 10 分钟滑动窗口最多 3 次唤醒尝试；`wake-state.json` 损坏时不唤醒、不覆盖，修复后自动恢复。以上均在临时探针数据目录与测试会话中验证，未动真实映射、未读 `config.json`、未发邮件，探针资产已清理。Node 测试 37 项、Python 测试 165 项通过。

v0.5.0 在同样的 Windows、时区 +09:00、DSH **0.4.0-rc.2** 环境实测：桌面 GUI 通过 Electron 内的 DSH Web 服务以 POST 保存邮件设置、发送测试邮件成功（验证 Electron IPC POST 兼容）；用临时 `config.json`、本机假 SMTP 与哨兵授权码验证了保存后发信/收件邮箱生效、保留未知键、损坏 JSON（带 BOM）拒绝覆盖、测试邮件到达 2 个收件人、连接失败返回脱敏错误且不泄露授权码、`data_dir` 不一致只提示；测试发信未创建数据目录或日志；全程未读取真实 `config.json`、未改动真实映射，临时探针资产已清理。Node 测试 46 项、Python 测试 171 项通过。

v0.6.0 在同一 Windows、时区 +09:00 环境做了隔离实测：临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG` 与临时登记项目 `tmp-wait20`（未绑定路径）。MCP stdio 服务版本 0.6.0，`tools/list` 的 `wait_instruction` schema `timeout_seconds` 默认值为 20、描述为「至多等 20 秒（上限 600）」；`tools/call wait_instruction` 只传 `project` 时约 20.0 秒返回 `{"status":"timeout"}`（未被截断），显式 `timeout_seconds: 0` 约 0.00 秒返回；CLI `wait tmp-wait20` 约 20.1 秒、`--timeout 1` 约 1.1 秒、`--timeout 0` 约 0.1 秒，均返回 `{"status":"timeout"}`；`doctor --no-network` 退出码 0，输出「默认等待 20 秒」「上限 600 秒」「toolCallTimeoutMs: 660000」提醒与版本 0.6.0。未读取真实 `config.json`、未改动真实数据目录与映射，临时资产已清理。Node 测试 46 项、Python 测试 173 项通过。

v0.7.0 改名验收（隔离）：在临时 DSH home 与临时 profile 中模拟旧版 profile（`package.json` 依赖 `link:` 旧目录、bundles 含旧包名、`cordis.patch.yml` 含旧覆盖条目与项目映射、旧 `.dsh-agent-notify/wake-state.json`），`migrate-dsh-plugin` 预演不写任何文件、不新增备份；`--apply` 后依赖键与链接路径、bundle、覆盖条目 id/name 均改为新名，`config` 与映射原样保留，旧条目备份为 `*.bak-<时间戳>`，旧状态复制到 `.dsh-muse-dispatch/wake-state.json` 且旧文件保留；再次运行报告“没有需要迁移的改动”且不新增备份；含旧行 id 的 `insert` 条目、home patch 冲突、同名依赖版本冲突均中止提示。Python 测试 187 项、Node 测试 46 项通过；全程未读取真实 `config.json`、未改动真实 profile 与映射。真实 profile 的迁移另行按上文步骤执行。

v0.8.0 新等待机制验收（隔离）：使用临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG`（不存在）与临时登记项目 `accept-flow`（临时路径）；核对新生成的 `AGENTS.md` 协议片段包含“`notify` 后停下、不要调用 `wait_instruction` 等待、不要续等或轮询、保持停下”与“`wait_instruction`（`timeout_seconds=0`）非阻塞领取/确认”；写入两条 `instruction` 后，`wait_instruction` 传 `timeout_seconds=0` 立即返回第一条正文（`status: ok`，不阻塞），未 ack 时再次调用返回同一条 pending；带 `ack_id` 且 `timeout_seconds=0` 调用一次完成确认并返回第二条正文，不丢指令；再次带 `ack_id` 且无后续指令立即返回 `{"status":"timeout"}`；`state.json` 的 `consumed_ids` 含两条、`pending` 清空；随后再调用 `timeout_seconds=0` 立即返回 `timeout`（无轮询）。默认等待仍为 20 秒（工具 schema 默认值 20）。Python 测试 188 项、Node 测试 46 项通过；未读取真实 `config.json`、未改动真实数据目录与映射，临时资产已清理。

v0.9.0 原生工具验收（隔离）：在临时 DSH home/profile（复制现有 profile 并启用 `nativeTools: true`）、临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG`（配假 SMTP `127.0.0.1:2526`）与临时登记项目 `tmp-native` 下启动隔离的 DSH 桌面实例（独立 user-data 目录）；隔离会话的模型直接调用原生 `wait_instruction`（`project=tmp-native`、`timeout_seconds=0`）并返回 `{"status":"timeout"}`，直接调用原生 `notify`（`project=tmp-native`、`task=native-tool-smoke`、`status=done`）返回通知编号 `20270102-142212-a791a3`，假 SMTP 收到该邮件（`tmp-native/log.md` 与 `state.json` 的限流记录同步写入）。Python 测试 189 项、Node 测试 61 项通过；全程未读取真实 `config.json`，未改动真实 profile 配置与映射；真实数据目录仅由运行中的真实实例自身正常更新 wake-state（验收未写入）。隔离实例已停止，临时资产已清理。

v0.9.1 指令文件重写修复验收（隔离）：临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG` 与临时登记项目 `accept-offset`（未触碰真实数据与真实 state）。写入第一条指令并送达确认后，把文件写成「旧指令 + 重复行」，`state.json` 记录 offset=344 与前缀哈希；再重写为「旧指令 + 新指令（id `accept-new-001`）+ 重复行」（新文件 529 字节），旧 offset 344 正好落在新指令行中间。插件 `collectUnclaimed` 返回 `accept-new-001`；核心 `wait` 从头重扫并正确送达该指令，`log.md` 含「指令文件已被重写（已读位置之前的内容发生变化）」、无「坏行」，state offset=357 且前缀哈希匹配；pending 期间插件视图为空；随后追加第三条指令（`instr-20270102-152645-ef87af`）走增量路径，插件视图与 `wait --ack-id` 均返回它，重写警告只出现一次。Python 测试 198 项、Node 测试 61 项通过；临时目录已清理。

v0.10.0 整文件扫描验收（隔离）：临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG` 与临时登记项目（未触碰真实数据与真实 state）。1) 新项目写入 i-1 送达，ack 同时返回 i-2，`state.json` 为 v2 六键（`instructions_scan_version`、`consumed_ids`、`consumed_expires`、`pending`、`rate_limits`、`warned_bad_lines`），无旧字段；2) 文件头插入新指令送达一次，对已消费行同长度改写不重送且 `state.json` 字节不变，删掉已消费行不重送，再追加新指令正常送达；3) 手写 v1 状态（offset + 匹配哈希）升级后前缀并入 `consumed_ids` 不重送、送达新指令并记「状态文件已升级」；4) v1 哈希不匹配时不并入前缀、未过期未领取指令送达；5) 过期指令（3 秒后过期）ack 后等 4 秒再扫描，`consumed_ids` 与 `consumed_expires` 已清空；6) 坏行多次扫描只告警一次；7) Node 62 项通过，真实数据目录未被验收脚本修改（仅运行中的真实实例自身正常更新 wake-state）。Python 测试 213 项（含属性测试 3 项，6.578 秒）、Node 测试 62 项通过；临时目录已清理。

要停用插件，在 DSH 插件页关闭它的开关或打开暂停开关即可；要移除，选卸载/删除插件并确认 profile 中不再有 `muse-dispatch` 配置。删除插件不会删除核心项目数据。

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
| `project` | 否 | 已登记的项目标识，用于存档和限流；0.3.0 起若传入未登记项目，工具返回错误并提示先 `register`，不发送邮件 |

必填字段缺失、为空白或不是字符串，`status` 不在枚举内，或传入未定义参数，都会返回错误，不发送邮件。每个通知文本字段最多保留 4000 个字符；超出时保留前 4000 个字符并追加“（已截断）”，最终字段最长 4005 个字符。`project` 必须符合上面的项目标识格式且已登记（可通过自动补登记或 `register`）。

### 调用示例

```json
{
  "task": "通知插件测试",
  "status": "done",
  "summary": "已完成最小 server 挂载并验证 notify 与 wait_instruction 工具可见。",
  "source": "agent-notify / deepseek-harness",
  "details": "模拟 SMTP 测试通过；真实发信等待本地配置。",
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

- 标题：`[{status}] {task}`；提供 `source` 时为 `[{status}] [{source}] {task}`。
- 正文：按“任务、状态、摘要、来源、详情、风险、下一步建议、发送时间”的顺序逐项列出；空的可选字段不出现。
- 发送时间为生成通知时的本地时间，包含时区偏移，例如 `2027-01-01 19:30:00 +09:00`。

### 存档、通知编号与限流

- 提供已登记 `project` 时，通知内容、结果和指令等会追加到 `<data_dir>/<project>/log.md`，成功或失败都会留下记录。未提供 `project` 时通知不写项目日志，只在数据目录根下维护限流状态。发送失败时的 `notify-failures.log` 无论是否提供 `project`，都写到实际读取的配置文件同目录。
- 每次调用生成通知编号 `YYYYMMDD-HHMMSS-<6位十六进制随机数>`，并随成功结果返回。
- 同一项目、同一任务、同一状态在 5 分钟内重复调用会被拒绝，不发送邮件；不同任务、不同状态或不同项目分别计数。未提供 `project` 时也按“任务 + 状态”在数据目录根下计数。
- SMTP 发送失败时回滚本次限流预占（仅当状态仍属于本次通知），并在项目日志追加发送失败结果；若项目日志或状态回滚失败，返回错误会一并说明。
- 状态文件 `state.json` 与锁文件由 server 维护，不要手工编辑。状态文件损坏时返回错误并保留原文件，不静默覆盖；项目日志损坏时返回可读错误而不是覆盖日志。0.10.0 起 `state.json` 为 v2：`instructions_scan_version`（值为 `2`）、`consumed_ids` 与 `consumed_expires`（已消费 ID 及其到期时间，成对出现）、`warned_bad_lines`（已告警坏行的内容哈希，最多 200 条）；`instructions_offset`、`instructions_prefix_sha256`、`seen_ids` 已删除，读到含旧字段的 v1 状态时自动迁移（见下文「工具：`wait_instruction`」）。插件忽略未知字段，只读兼容旧字段。

## 工具：`wait_instruction`

> 新协作流程（v0.8.0）：agent 在 `notify` 回报后停下；被 `dsh-muse-dispatch` 唤醒后调用本工具并传 `timeout_seconds=0`，非阻塞领取指令正文，执行完再带 `ack_id` 调用一次确认，随后 `notify` 回报并停下。`wait_instruction` 仍保留阻塞等待与默认 20 秒，供人工/兼容用途使用。

### 参数

| 参数 | 必填 | 说明 |
|---|---|---|
| `project` | 是 | 已登记的项目标识 |
| `timeout_seconds` | 否 | 本次最多等待秒数，默认 20，最大 600；`0` 只检查一次不等待；超过 600 按 600 处理 |
| `ack_id` | 否 | 要确认的指令 ID；确认已执行的 `instruction`，对未过期的已消费 ID 幂等 |

项目必须已登记（或 `projects.json` 缺失时所在的旧项目可按自动补登记规则识别）。0.3.0 的 `wait_instruction` 不会对未登记项目自动登记。同一个项目同时只允许一个等待者，重复等待返回错误；状态文件锁或等待锁等待超过约 5 秒返回错误，本次不执行。`timeout_seconds=0` 时只做一次扫描并立即返回，不等待、不续等；若锁正被其他等待者占用则按上述规则返回错误。

### 指令文件

指令放在 `<data_dir>/<project>/instructions.jsonl`，UTF-8 编码，每行一个 JSON 对象。建议用 `instruct` 写入，不要手工编辑：

```json
{"id":"20270101-001","type":"instruction","text":"请先运行测试再提交报告。","ts":"2027-01-01T19:30:00+09:00","expires_at":"2027-01-02T19:30:00+09:00","reply_to":"20270101-193000-a1b2c3"}
```

| 字段 | 必填 | 说明 |
|---|---|---|
| `id` | 是 | 非空字符串；同一 ID 只处理一次 |
| `type` | 是 | `instruction`、`wait_user` 或 `stop` |
| `text` | 是 | 非空字符串，最长 4000 字 |
| `ts` | 是 | 带时区的 ISO 8601 时间 |
| `expires_at` | 否 | 带时区的 ISO 8601 时间；不填时默认 `ts` 加 24 小时 |
| `reply_to` | 否 | 非空字符串；存在时原样带回给调用方 |

- `instruction`：返回给 agent 后保存在 `pending` 中，执行完应带 `ack_id` 再调用 `wait_instruction`（新流程传 `timeout_seconds=0`）；未确认前再次领取会返回同一条（若未过期）；若同一次调用既确认了上一条又扫描到下一条 `instruction`，会在返回结果中一并返回下一条，不会丢失。`pending` 在 24 小时内确认不受影响；`pending` 已过期或已被淘汰后再带该 `ack_id` 确认，0.10.0 起返回参数错误（0.9.1 为幂等返回 timeout），调用方应在过期前确认。
- `wait_user`、`stop`：返回时即标记已消费，不需要 ack；对未过期的已消费 ID 的重复确认幂等接受。控制指令过期被剪枝后不再计入 `consumed_ids`。调用方收到后按约定停止或转为等用户。
- 指令过期、重复 ID 静默跳过；坏 JSON、坏 UTF-8、字段非法等坏行按去行尾 `\r` 后的原始字节哈希只告警一次（CRLF/LF 同内容视为同一行，`state.json` 的 `warned_bad_lines` 最多记 200 条）；半行仍安全忽略，不写 state；警告写入项目 `log.md`。
- 0.10.0 起读取指令改为整文件扫描：每次扫描完整解析 `instructions.jsonl`，按 ID 跳过 `consumed_ids` 或 `pending` 中已有的指令，因此文件重写插入新指令、同长度改写、删除已消费行、变短都不会丢指令或误报坏行；已消费记录按过期时间淘汰（`consumed_ids` 与 `consumed_expires` 成对维护，去掉 1000 条上限），扫描时先把已消费 ID 的到期时间延长到同 ID 行中最晚的 `expires_at` 再剪枝；长轮询期间在内存中缓存文件内容指纹（SHA-256），文件未变时跳过重复解析与重复告警。旧 v1 状态（含 `instructions_offset` / `seen_ids`）自动迁移：`seen_ids` 与旧 `consumed_ids` 合并进 `consumed_ids`（排除当前 `pending`、去掉已过期项），`pending` 保留，迁移时读取指令文件失败则报错且不修改 state 文件。v2 状态下 `consumed_ids` 或 `warned_bad_lines` 出现重复项按状态损坏报错且不修改 state 文件。
- `reply_to` 的业务含义由调用方核对；服务端只原样带回，不验证它与某条通知匹配。调用方约定“不符即停”时应自行比较并停止。
- 服务端只读取数据文件，不执行其中的文本，也不会把它当作 shell 命令运行；`wake_command` 只在本地命令行 `instruct` 写入后单独执行。

### 调用示例

```json
{
  "project": "agent-notify",
  "timeout_seconds": 0
}
```

有指令时返回 `content[0].text` 紧凑 JSON，例如：

```json
{"status":"ok","id":"20270101-001","type":"instruction","text":"请先运行测试再提交报告。","reply_to":"20270101-193000-a1b2c3"}
```

没有指令且等待超时时返回 `{"status":"timeout"}`。`timeout_seconds=0` 且没有可领取指令时立即返回 `{"status":"timeout"}`；阻塞等待时省略该参数默认 20 秒。若 `timeout_seconds` 超过 600 被按 600 处理，超时结果附带 `"clamped":true` 和 `"timeout_seconds":600`。

执行完 `instruction` 后确认：

```json
{
  "project": "agent-notify",
  "timeout_seconds": 0,
  "ack_id": "20270101-001"
}
```

确认先处理 `ack_id`，再检查是否有下一条可返回指令；`timeout_seconds=0` 时没有可领取指令立即返回 `{"status":"timeout"}`，正数时继续等待。未知或与当前 `pending` 不匹配的 `ack_id` 返回参数错误且不修改状态；已消费 ID 重复确认幂等接受。取消通知会中止等待且不写响应；客户端关闭输入时 server 不返回等待响应并正常退出。

## 发送行为与失败处理

- MCP server 只提供邮件通知和本地等待/项目协作能力：`notify` 通过配置的 SMTP 发邮件，`wait_instruction` 只读写本地数据目录，不联网；CLI 的 `instruct` 还会执行你配置的 `wake_command`，`doctor` 默认会登录 SMTP 做检查。
- MCP 标准输出只输出协议消息，诊断信息只写标准错误，不污染协议流；CLI 成功结果写 stdout，警告/错误写 stderr。
- SMTP 每次网络操作超时 15 秒；这是每次操作的超时，不是整次调用的严格总时长上限。
- 发送失败不自动重试，避免重复邮件。失败原因会脱敏，不包含配置中的密码、账号、SMTP 地址和收件人等值。
- 发送失败时，把本次通知的 `failed_at`、`subject`、`body` 和脱敏后的 `reason` 作为一行 JSON 追加写入配置同目录的 `notify-failures.log`；若提供了已登记 `project`，还会在项目 `log.md` 追加失败结果。参数或配置校验失败时不发邮件，也不写失败日志。
- 如果失败日志也写不进去，返回错误会同时说明发送失败、日志写入失败以及通知内容未能留存。
- 部分收件人被服务器拒绝时视为失败并记录；成功返回表示 SMTP 服务器已接受全部收件人的邮件，不等同于收件人已阅读。
- 0.4.0 不做失败补发、通知队列或自动重试；`notify` 的 5 分钟限流按本地状态计算，不是分布式限流。

## 安全提醒

- 通知的 `task`、`summary`、`details` 等字段会进入邮件正文，失败时也会进入本地失败日志/项目日志，项目日志还保存指令内容。**不要写入密码、令牌、应用专用密码、账号等敏感信息。**
- `config.json` 含 SMTP 密码或应用专用密码，只放本地；不要提交、打包或发给别人。仓库里的 `config.example.json` 只是占位示例。
- `config.json`、`notify-failures.log` 和 `__pycache__/` 已写入 `.gitignore`。提交前仍建议用 `git status` 确认它们没有出现。
- 数据目录中的 `log.md`、`state.json`、`instructions.jsonl` 包含通知/指令内容。数据目录建议放在仓库外；如果设置了仓库内的 `data_dir`，请自行确认它不会被提交。
- `instructions.jsonl` 是本地协作通道，任何能写该文件的人都能影响 agent 收到的指令。请限制目录权限，只接受可信来源写入的指令。
- `register --path` 会向该目录的 `AGENTS.md` 追加协作协议，可能影响该项目的 agent 行为；请确认该目录和既有规则允许。
- `wake_command` 可执行任意已授权本机命令，只配置你信任的命令，且不要让它回显密钥或访问不必要的数据。MCP 工具不会触发它。
- 可选的 `dsh-muse-dispatch` 只会读取映射数据目录下项目的 `state.json` 和 `instructions.jsonl`；只把项目映射到信任的会话。指令正文虽然不会进入唤醒消息，但目标任务从本地指令文件读取，仍需限制数据目录权限。
- 设置页的邮件通知区会把 SMTP 授权码只写入核心 `config.json` 的 `password` 字段，页面只显示是否已设置，永不回显；HTTP 接口要求同源、JSON `Content-Type`、请求体大小上限，并沿用 DSH webServer 鉴权；插件唤醒监控不读取邮件配置。
- 不要把 `config.json` 内容粘贴到 issue、聊天记录或测试输出中。
- `smtp_security` 为 `none` 时不加密传输凭据，仅用于可信测试环境。
- 通知内容会经过你配置的邮箱服务商；对敏感项目请先确认接收方和邮件服务策略可接受。

## 本地测试

在项目目录下执行：

```powershell
python -m py_compile agent_notify.py
python -m unittest discover -s tests -v
node --test dsh-muse-dispatch/tests/dsh_muse_dispatch.test.mjs
```

本机已实测的命令与版本：`python` 3.12.4、`py` 3.14.0 和 DSH 自带 Node v24.22.3；安装后请以自己环境的版本为准。Python 核心测试共 **213** 项（含属性测试 3 项），可选插件另有 **62** 项 Node 测试；使用模拟 SMTP、模拟会话控制器和临时数据目录，不会真实发送邮件或打扰真实会话。

如果系统 PATH 中没有 `node`，可以使用 DSH 安装目录中的 Node，例如：

```powershell
& 'C:\path\to\DeepSeek Harness\resources\runtime\primary-runtime\dependencies\node\bin\node.exe' --test dsh-muse-dispatch/tests/dsh_muse_dispatch.test.mjs
```

Python 核心测试覆盖：

- 参数校验、标题与正文组装、截断、可选字段省略、配置读取与错误提示、SSL/STARTTLS/不加密流程、发送失败与失败日志、JSON-RPC 协议与 stdout 协议纯净；
- 0.2.0 的数据目录解析、项目参数、限流与存档、指令读取与确认、等待取消/EOF 和跨进程文件锁；
- 0.3.0 的项目登记/取消登记/只读列表与状态、自动补登记仅一次、协议片段追加与幂等、`instruct` 唤醒命令隔离与容错、`doctor` 只读与联网登录探测、CLI 退出码与输出、MCP 工具 schema 快照锁定，以及多项目并发等待/通知、并发写入与并发登记。
- 0.3.1 的 `setup` 交互式向导：默认与自定义字段、隐藏密码输入、已有配置确认与取消、整份覆盖且不备份旧密码、非法输入重试、非交互终端拒绝写入、写入失败保留旧配置、SMTP 登录成功/认证失败/连接失败、错误脱敏和权限收紧失败容错（全部使用模拟 SMTP）。
- 0.4.1 / 0.5.0 的版本号、`doctor` 标记与 `test-mail` 子命令：真实发送一封测试邮件但不写状态、日志或限流记录，失败脱敏。
- 0.6.0 的默认等待 20 秒：常量、MCP 工具 schema 默认值与描述、`_validate_wait_arguments` 缺省值、CLI `wait` 默认与帮助、缺省执行路径读取常量，以及 `tools/list` 快照、`doctor` 提醒与协议模板标记同步。
- 0.7.0 的 `migrate-dsh-plugin`：`package.json` 依赖键/`link:` 路径/`bundles` 迁移与冲突处理，`cordis.patch.yml` 旧覆盖条目改写与 config 原样保留、旧新条目合并去重（两种顺序）、insert 含插件行 id 与 home patch 冲突中止，dry-run 不写文件、`--apply` 备份与原子写入、CRLF/BOM 保留、旧 wake-state 复制与冲突跳过、幂等、CLI 参数与不依赖 `config.json`。
- 0.8.0 的「回报后停下、唤醒后非阻塞领取」流程：协议模板新文案（含 `timeout_seconds=0`、`notify` 后停下、不续等/不轮询、`ack_id` 确认）、`tools/list` 快照更新、`doctor` 提醒与工具描述同步；`wait_instruction(timeout_seconds=0)` 立即返回指令或 timeout；`ack_id` 确认时扫描到下一条 `instruction` 一并返回、不丢失。
- 版本号断言（现为 0.10.0）：核心 MCP 工具 schema/描述、默认等待 20 秒、`doctor` 标记、`tools/list` 快照与协议模板保持兼容（原生工具注册在插件侧由 Node 测试覆盖）。
- 0.9.1 的指令文件前缀校验：文件被重写插入新指令、同长度改写、旧偏移落在新指令行中间、文件变短时从头重扫并正确送达；pending 期间重写后 ack 返回新指令；重扫不重复送达也不重复告警；旧状态无哈希只重扫一次；前缀未变不重扫；状态中非法哈希按损坏报错且不修改 state 文件。
- 0.10.0 的整文件扫描：重写插入、同长度改写、删除已消费行、回退后不重送不丢指令且不再告警；`consumed_ids` 按过期时间淘汰、去掉 1000 条上限（1200 条单测覆盖），剪枝前把同 ID 行最晚到期时间延长；v2 状态字段校验与重复项报错；v1 状态升级迁移并入已消费且排除 pending；坏行按内容哈希只告警一次（CRLF/LF 同内容）；pending 过期后 ack 报参数错误；长轮询指纹缓存跳过未变文件；属性测试 `tests/test_scan_property.py` 覆盖扫描等价模型、布局无关性与迁移模型。

`dsh-muse-dispatch` 的 62 项 Node 测试覆盖：

- 配置默认关闭与 `paused` 默认值、`dataDir`/项目名/会话 ID 校验、冲突映射禁用与无映射警告、严格校验（设置页使用）；
- 未领取指令收集、过期/已领取/非法行过滤、半行与 CRLF、损坏状态和文件读取错误；
- 唤醒消息只含项目名与调用提示（`wait_instruction（timeout_seconds=0）`）、不泄漏指令正文，启动积压提示文案（用户确认后用 `timeout_seconds=0` 领取）；
- 空闲会话唤醒、冷却、两次尝试上限与重试间隔、非空闲不计次数、刷新批次重置、确认后清空、解析失败与异常日志脱敏；
- 多项目隔离、数据错误只记一次、停止后的定时器清理、`apply` 生命周期、volatile 配置热更新与无效更新保留上一份有效配置；
- 只读登记项目路由与登记表读取规则；
- 控制抑制与解除、启动积压与一次性提示、窗口预算与滑动窗口清理；
- 运行时状态文件严格校验、原子写入、损坏与写失败时失败关闭、暂停开关与恢复清除；
- 邮件设置读取（授权码只返回 `passwordSet`、不回显、保留未知键、缺失时回退 Gmail 默认）、保存校验与保留未知键、损坏 JSON 拒绝覆盖、`data_dir` 不一致提示；
- `/muse-dispatch/email` 与 `/muse-dispatch/email/test` 的同源、`Content-Type`、请求体大小上限与鉴权；`test-mail` 调用不把授权码放入命令行或环境变量、`PYTHONIOENCODING=utf-8`；
- 包清单（`./client` 导出、`dsh.client` 声明、暂停开关、无第三方依赖）与客户端邮件区渲染。
- 原生工具（v0.9.0）：`native-tools.json` 元数据与参数/输出 schema、`buildNativeTools` 生成的两个工具、与真实 `@deepseek-ai/dsh-tools` `defineTool` 的兼容性、`runCoreCli` 的安全参数/环境/取消/超时/超长命令行、原生 `notify` 字段透传与 120 秒硬超时、原生 `wait_instruction` 默认/零/上限/`ack_id`/610 秒声明超时、`nativeTools` 配置校验与 `apply` 注入 `tools` 服务、热开关/卸载释放/部分注册回滚、与 `mcp__agent-notify__notify` 并存重复告警、缺失 tools API 时降级且插件其余功能继续。

## 实测记录（2027-01-02）

以下为 v0.3.0 在本机的真实验收结果。环境为 Windows，时区 +09:00；CLI 使用 Python 3.12.4，测试套件另用 `py`（3.14.0）复跑。真实配置、密码和收件地址只在本机使用，不写入本文或仓库。

v0.3.1 的 `setup` 向导目前只由模拟测试覆盖，尚未在本机以真实 SMTP 配置运行，因此不在此列出实测数据。

| 项目 | 结果 |
|---|---|
| 真实 `doctor`（联网登录 SMTP，不发信） | 通过：Python 版本、配置、SMTP 登录、数据目录、登记表均通过，CLI 实际耗时（含进程启动）883 ms。 |
| DeepSeek Harness MCP 接入与工具 | `notify`、`wait_instruction` 两个工具均已实际调用成功：`notify` 成功发信，`wait_instruction` 成功领取一条真实指令。`tools/list` 的固定返回见下文。 |
| 真实 SMTP 测试邮件 | 通过 CLI `notify`（`project=agent-notify`）发送并由服务器接受：通知编号 `20270102-012527-017e0d`，标题 `[done] [agent-notify / implementer] Agent Notify v0.3.0 阶段7真实发信验收`，CLI 实际耗时 2,099 ms（含进程启动）。SMTP 成功只表示服务器接受，不等于已到达或已读；到达时间由收件方记录。 |

### 三项目真实并发

2027-01-02 01:27（+09:00）使用真实 SMTP 配置，在一个独立验收数据目录（`E:\agent-notify-data\stage7-acceptance-20270102-012717`，通过 `AGENT_NOTIFY_DATA_DIR` 指定）中登记 `agent-notify`、`financial-analysis` 和临时 `test-project`，避免触发主数据目录中已有的待处理指令。验收后已 `unregister test-project`（数据保留供核对）；三个项目目录、各自 `log.md` 与结果均保留在该验收目录。

三封通知同时启动，每个项目各发一封，全部退出码 0、服务器接受：

| 项目 | 通知编号 | 实际耗时（含进程启动，ms） |
|---|---|---:|
| `agent-notify` | `20270102-012718-48f3f0` | 2,080.5 |
| `financial-analysis` | `20270102-012718-6ef79b` | 2,074.6 |
| `test-project` | `20270102-012718-30a6b8` | 2,290.9 |

从同时启动到三封都收到 SMTP 服务器接受回执，总耗时 **2,302.5 ms**；三个完成时刻的最大差为 **222.0 ms**。这里的差值是服务器接受回执的完成时间差，**不是**收件箱到达间隔；邮箱实际到达时间以收件方记录为准，本机不编造。

随后三个 `wait` 进程先并发启动，再分别写入只属于本项目的指令。结果如下（`wait` 耗时从进程启动算起，包含指令写入前的等待）：

| 项目 | 指令 ID | `wait` 进程耗时（ms） | 指令写完 → `wait` 返回（ms） |
|---|---|---:|---:|
| `agent-notify` | `instr-20270102-012722-b9d212` | 2,194.5 | 532.4 |
| `financial-analysis` | `instr-20270102-012722-f2abaa` | 2,189.7 | 371.3 |
| `test-project` | `instr-20270102-012722-e6be8e` | 2,185.4 | 198.9 |

核对结果：三个 `wait` 各自返回的指令 ID 和正文都与本项目唯一指令逐字符一致，无串扰；每个项目的 `log.md` 都包含本项目的通知、指令送达和 `ack` 记录，且不包含其他项目的通知或指令 ID；每个 `state.json` 的 `pending` 为空、`consumed` 包含本项目指令 ID。三个确认调用并发执行，实际总耗时 **167.3 ms**；`wait --timeout 0 --ack-id` 只做确认时没有下一待处理项，返回 `{"status":"timeout"}` 属预期。三次调用的 `instruct` 均显示 `wake_command` 未启用。

### 调用字符数与 token 约数

取自 DSH 会话中的一次真实闭环：`mcp__agent-notify__notify` 上报阶段 0–6 交付完成（通知编号 `20270102-012235-480321`）→ `mcp__agent-notify__wait_instruction` 确认上一条并领取阶段 7 验收指令。统计对象是这次调用的紧凑 JSON 入参与实际返回文本（Unicode 字符数）；**不含**系统提示、工具定义、JSON-RPC/客户端协议封装、思考或附加说明。

换算只是约数，不是 tokenizer 或计费的精确实测：按 ASCII 字符约 4 字符 = 1 token、非 ASCII 字符（主要是中文）约 1 字符 = 1 token 估算并向上取整。实际值受 tokenizer、客户端注入方式和缓存影响。

| 环节 | 字符数 | UTF-8 字节数 | 粗估 tokens |
|---|---:|---:|---:|
| `notify` 入参 JSON | 1,034 | 1,684 | 约 503 |
| `notify` 返回文本 | 100 | 160 | 约 48 |
| `wait_instruction` 入参 JSON | 81 | 81 | 约 21 |
| `wait_instruction` 返回 JSON | 767 | 1,377 | 约 421 |
| **闭环合计** | **1,982** | **3,302** | **约 993（约 1.0K）** |

另测 `tools/list` 固定返回的 `result` 紧凑 JSON（两个工具的完整 schema）为 **1,392 字符 / 1,924 UTF-8 字节**，按同一粗估方法约 548 tokens；该 schema 与 v0.2 逐字节一致，不计入上表闭环合计。

## 已知限制

- 邮件延迟约为分钟级，具体取决于邮箱服务商和网络；不保证实时送达。SMTP 成功只代表服务器接受，不代表已到达或已读。
- 发送失败不自动重试，失败内容只追加到本地日志，不自动补发；需要人工或后续版本处理。
- 0.4.0 只支持邮件通道，不支持 ntfy、webhook、企业微信等其他通道；不支持 OAuth 发信。
- 核心本身没有图形界面、通知队列、失败补发、跨机器同步或远程推送；指令来自本地文件。
- 可选的 `dsh-muse-dispatch` 依赖 DeepSeek Harness 0.4.x 的宿主接口，升级 DSH 后可能需要适配；它不是通用 watcher。它只尝试唤醒已映射的现有空闲会话，不保证 agent 一定执行指令；同一批指令尝试 2 次后停止，直到未领取指令集合变化或插件重启/重载。
- `wait_instruction` 的 `wake_command` 是显式本机 CLI 触发，不是常驻 watcher；直接子进程超时会被终止，但其派生的后台进程不保证终止。
- 新协作流程不使用阻塞等待：`notify` 回报后停下，不续等不轮询；唤醒后传 `timeout_seconds=0` 非阻塞领取，返回 `{"status":"timeout"}` 即停下，等待下一条由插件唤醒触发。`wait_instruction` 的阻塞等待仅保留给人工/兼容用途，同一项目同时只允许一个等待者；超时不会自动重试，由调用方决定是否继续等待。
- `notify` 的 5 分钟限流和项目登记状态都按本地数据目录计算，不跨机器共享。
- 登记表/项目状态/日志损坏时不会静默覆盖；需要按错误提示保留文件后人工或后续版本修复。
- `project` 路径绑定只校验目录存在，不验证目录归属或是否被其他项目占用。

## 许可证

本项目采用 MIT 许可证，版权行见 [LICENSE](LICENSE)。
