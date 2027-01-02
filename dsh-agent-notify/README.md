# dsh-agent-notify

Agent Notify 的可选 DeepSeek Harness 伴随插件。它只做一件事：发现映射项目里有尚未被 `wait_instruction` 领取的普通指令时，在控制抑制、启动积压与频率预算允许的前提下，唤醒对应的空闲会话去领取。

It is an optional DeepSeek Harness companion for Agent Notify. When an explicitly mapped session is idle and its project has an unclaimed instruction (and no claimed `stop`/`wait_user` control, startup backlog, or window budget blocks it), it asks that session to call `wait_instruction`; it never reads mail configuration, sends mail, creates sessions, or consumes instructions.

## 环境与安装

- 需要 DeepSeek Harness 0.4.x；本机实测版本为 **0.4.0-rc.2**。它依赖 DSH 的插件包格式和 `sessionController` 接口，不保证适用于其他 DSH 版本或其他 MCP 客户端。
- 运行时只使用 Node 内置模块和 DSH 自带的 `@deepseek-ai/schemastery`（声明为 `peerDependencies`，由 DSH 宿主提供，无需另行安装）；不会启动常驻进程，代码随 DSH 的插件宿主加载。
- 先在仓库根目录按 `README.md` 配置好 Agent Notify 核心，并登记项目、准备一个现有的 DSH 会话；本插件不会创建会话。

在 DeepSeek Harness 的“插件”页面点击“添加插件”，选择本仓库的 `dsh-agent-notify` 子目录并完成安装。列表中出现“Agent Notify 会话唤醒”（包名 `dsh-agent-notify`）即成功，它默认关闭。

## 映射与启用（插件设置页）

在“插件”页面找到“Agent Notify 会话唤醒”（包名 `dsh-agent-notify`），打开它的设置页即可完成全部配置，不需要手改 `cordis.patch.yml`：

- **唤醒开关**：默认关闭；关闭时不读取数据目录、不轮询，也不执行任何唤醒。启用前须先设置合法的数据目录。
- **暂停开关**：独立于启用开关。暂停时插件不轮询、不唤醒、不计次、不写状态文件；从暂停恢复（暂停开→关）会清除该数据目录下的运行时唤醒状态（控制抑制、启动积压与窗口预算），这是人工恢复出口。关闭启用开关不影响暂停状态。
- **数据目录**：核心 Agent Notify 数据目录的绝对路径（`AGENT_NOTIFY_DATA_DIR`、配置里的 `data_dir`，或默认的 `~/agent-notify-data`），**不是**放 `config.json` 的目录。页面只读取 `<dataDir>/projects.json` 里的已登记项目名称，不读取 `config.json`、密码或邮件内容。
- **项目 ↔ 会话映射**：
  - 项目名可从“已登记项目”清单点击填入，也可手动输入；须为小写字母、数字、下划线或连字符，1–64 位，且首尾为字母或数字。不在已登记清单中的名字会给出提示，但不会阻止保存（稍后登记即可生效）。
  - 会话可从当前现有 DSH 会话列表选择（显示标题与 Session ID），也可手动粘贴 Session ID（校验非空、不超过 512 个字符、不含控制字符）。
  - 一个会话只能映射一个项目：保存时会拦截与其它项目重复的会话；同一项目名重复添加也会被拦截，已有条目请用“编辑”。页面还会标出已有配置中重复的会话。
- **保存即热生效**：开关、数据目录与映射的修改会直接应用到运行中的插件，无需禁用再启用或重新加载 DSH；保存被拒绝（如版本冲突）时页面会提示。
- 设置由 DSH 写入当前 profile 的 Cordis patch，写入的是 `- id: agent-notify-wake` 的覆盖条目（`name: 'dsh-agent-notify'`）。以前手写在 `cordis.patch.yml` 里的同名 `- insert:` 条目会与插件包自带的默认条目重复：设置页能显示它，但保存会被 DSH 拒绝（`settings/rejected ... is overridden by a home patch or command-line overlay`）。把它改成覆盖条目即可（或在设置页关闭后删除旧条目再保存）；覆盖条目里的映射会原样显示在设置页中，可在页面里编辑或删除。
- `projects` 的键是小写项目名，且必须已在核心登记；值是现有 DSH 会话 id。多个项目独立检查。没有可用映射或映射冲突时不会唤醒任何人，并记录可见警告。
- 核心 MCP 连接器仍须保持可用，真正的领取由 `wait_instruction` 完成。

## 行为与限制

- 每 5 秒检查一次；只读取映射项目的 `<dataDir>/<project>/state.json` 与 `instructions.jsonl`，以及自己的运行时状态文件 `<dataDir>/.dsh-agent-notify/wake-state.json`，不读取 `config.json`、密码或邮件内容。
- 以核心的 `state.json` 为准：`seen_ids`、`consumed_ids` 或 `pending` 中的指令视为已领取；过期、非法的指令行忽略。插件不会领取、确认或改写指令与状态。
- 只有 `type` 为 `instruction` 的未领取、未过期指令才是唤醒候选；`stop` 与 `wait_user` 本身从不触发唤醒。
- **控制抑制**：当一条 `stop` 或 `wait_user` 已被核心领取（其 id 出现在 `consumed_ids` 中）后，插件记录该控制；在它之后出现新的普通指令（`instruction`，行号更大，无论该指令是否已领取或过期）之前，不唤醒、不提示、不计预算。抑制记录保存在运行时状态文件里，跨插件重启/重载有效；控制指令在日志中找不到时保守保留抑制并限频警告。
- **启动积压**：插件启动或重载后首次成功评估某个项目时，若已存在未领取的普通指令且运行时状态里没有该项目的积压记录，就把这些指令记为启动积压。此时最多向空闲会话提交一次启动提示（告知先询问用户并等待确认，不要调用 `wait_instruction` 或直接执行）；提示计入窗口预算与重试节奏，成功一次后不再唤醒或提示，直到积压中的指令全部被领取；此后新到的普通指令恢复正常唤醒。积压判定只在首次成功评估时做一次，结果持久化。
- **窗口预算**：每个项目在任意 10 分钟滑动窗口内最多 3 次唤醒或启动提示尝试（包括失败；忙碌会话不计次也不占预算）。预算时间戳持久化在运行时状态文件中，跨插件重启/重载有效。同一批未领取指令仍保留进程内的 2 次尝试上限。
- 只唤醒状态为 `idle` 的映射会话，忙碌或暂停的会话下个周期再看，且不计尝试次数。
- 同一批未领取指令最多尝试 2 次：首次尝试后至少冷却 30 秒，第二次还须距首次至少 120 秒。无法解析会话、会话不可用或被 `steer` 拒绝都算一次尝试。尝试计数保存在进程内，插件重启或重载后重置；窗口预算跨重启保留。
- 运行时状态文件 `<dataDir>/.dsh-agent-notify/wake-state.json` 采用同目录临时文件 + fsync + rename 原子写入。文件缺失视为空状态；文件损坏或不可读时插件保守失败：暂停全部自动唤醒、不覆盖该文件、限频（60 秒）记录警告，修复或删除该文件后自动恢复。暂停时完全不读写该文件（恢复时的清除除外）。
- 不创建会话，不改写通知的 `state.json`、`instructions.jsonl` 或 `projects.json`；真正的领取和确认仍由 `wait_instruction` 完成。
- 唤醒消息只包含项目名和 `wait_instruction` 调用提示，不包含指令正文；消息来源是 `user`。普通唤醒文案为 `[Agent Notify] <project> 有新指令，请用 wait_instruction 领取执行。`；启动积压提示文案为 `[Agent Notify] <project> 启动时检测到 <n> 条未领取指令，请先提示用户并等待确认，不要调用 wait_instruction 或直接执行。`
- 这个插件不发送、接收或检查邮件，不调用 `notify`。关闭或删除它只停止唤醒，不影响 Agent Notify 的 MCP 工具与待处理指令。

## 本机验收

v0.4.0 在 Windows、时区 +09:00 使用 DSH **0.4.0-rc.2** 做了隔离实测：临时数据目录、临时登记项目 `wake_v04_test`、临时测试 MCP 连接器和单独创建的测试会话。指令 `instr-20270102-025132-263cd5` 写入后，自动唤醒在会话空闲时成功注入；测试会话通过临时 MCP 连接调用 `wait_instruction` 领取并确认该指令。没有使用真实邮件配置、没有发送邮件。验收后临时映射、测试连接、测试会话和临时数据已清理，插件保持默认关闭。

v0.4.1 设置页在 Windows、时区 +09:00 使用 DSH **0.4.0-rc.2** 实测：`dataDir` 为空/相对路径被拦截；保存临时数据目录后设置即时生效（已登记项目清单随之切换）并已还原为真实数据目录；开关可关闭再启用并写入 patch；用测试项目 `ui-test-map` → 测试会话新增映射、改名与更换会话、取消删除与确认删除均成功，测试映射已清理；重复会话、重复项目名、非法项目名、空 Session ID、含控制字符的 Session ID 均被拦截；会话下拉可选取并自动填入 Session ID。手写的 `agent-notify-wake` 重复 `insert` 条目已按覆盖条目迁移（值不变），迁移后保存不再被拒；探针插件条目与临时依赖已从 profile 清理。

## 测试

在仓库根目录运行 Node 测试（可用系统 Node；本机使用 DSH 自带的 Electron Node，即设置 `ELECTRON_RUN_AS_NODE=1` 后执行 `DeepSeek Harness.exe`）。测试会从 `DSH_INSTALL_DIR` 或本机 DSH 安装目录解析 `@deepseek-ai/schemastery`：

```powershell
node --test dsh-agent-notify/tests/dsh_agent_notify.test.mjs
```

Python 测试（仓库根目录）：

```powershell
python -m unittest discover -s tests
```

37 项 Node 测试使用临时数据目录和模拟会话控制器，不发送邮件、不干扰真实会话。覆盖配置校验（含设置页使用的严格校验与 `paused`）、未领取指令读取、消息内容与不可变性、空闲判断、冷却与重试上限、批次变化、失败脱敏日志、多项目隔离、生命周期、volatile 配置热更新与无效更新保留上一份有效配置、只读登记项目路由、登记表读取规则、控制抑制与解除、启动积压与一次性提示、窗口预算与滑动窗口清理、运行时状态文件严格校验/原子写入/损坏与写失败时失败关闭、暂停开关与恢复清除、包清单（含客户端入口与暂停开关）。Python 测试共 165 项，核心工具参数与行为未改动。
