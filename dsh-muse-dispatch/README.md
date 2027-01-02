# dsh-muse-dispatch（Muse Dispatch）

Agent Notify 的可选 DeepSeek Harness 插件，**专供 Muse 派活给 DSH 使用**（v0.7.0 起由 `dsh-agent-notify` 改名而来，避免与市场里同名的另一个 `dsh-agent-notify` 插件混淆）。它主要做一件事：发现映射项目里有尚未被 `wait_instruction` 领取的普通指令时，在控制抑制、启动积压与频率预算允许的前提下，唤醒对应的空闲会话去领取。v0.5.0 起，它的设置页还提供核心邮件通道的设置区（读取、保存 `config.json` 并发送测试邮件）。v0.8.0 起，新协作流程是 agent 用 `notify` 回报后停下、不等待不续等；唤醒消息提示会话用 `wait_instruction`（`timeout_seconds=0`）非阻塞领取指令正文并执行，执行完用 `notify` 回报后再次停下。v0.9.0 起，插件还可把 `notify` 与 `wait_instruction` 直接注册为 DSH 原生工具（`nativeTools`），启用后不必再手动添加 MCP 连接器。

It is the optional DeepSeek Harness plugin for Agent Notify, dedicated to Muse task dispatch to DSH (renamed from `dsh-agent-notify` in v0.7.0 to avoid confusion with another marketplace plugin of that name). When an explicitly mapped session is idle and its project has an unclaimed instruction (and no claimed `stop`/`wait_user` control, startup backlog, or window budget blocks it), it asks that session to call `wait_instruction` (`timeout_seconds=0`, non-blocking) to claim the instruction body and to call `notify` and stop after execution; the wake monitor never reads mail configuration, sends mail, creates sessions, or consumes instructions. Since v0.5.0 its settings page also edits the core mail settings in `config.json` and can send a test mail on user action. Since v0.9.0 the plugin can also register `notify` and `wait_instruction` directly as DSH native tools (`nativeTools`), so once enabled a manually added MCP connector is no longer needed.

## 设置页截图

![Muse Dispatch 设置页：唤醒开关、数据目录、项目 ↔ 会话映射、新增映射与已登记项目](assets/settings-page.png)

截图取自隔离实例（演示数据：临时数据目录 `E:/agent-notify-data-demo` 与演示项目 `demo-project`、`my-project`，会话 ID 为演示值），页面下半部分还有「邮件通知」与「高级设置」区，未入图。

## 环境与安装

- 需要 DeepSeek Harness 0.4.x；本机实测版本为 **0.4.0-rc.2**。它依赖 DSH 的插件包格式和 `sessionController` 接口，不保证适用于其他 DSH 版本或其他 MCP 客户端。
- 运行时只使用 Node 内置模块和 DSH 自带的 `@deepseek-ai/schemastery`（声明为 `peerDependencies`，由 DSH 宿主提供，无需另行安装）；启用原生工具（`nativeTools: true`）时还会使用 DSH 自带的 `@deepseek-ai/dsh-tools` 与 `tools` 服务（同样由 DSH 宿主提供，已声明在 `peerDependencies`，无需另行安装）。不会启动常驻进程，代码随 DSH 的插件宿主加载。
- 先在仓库根目录按 `README.md` 配置好 Agent Notify 核心，并登记项目、准备一个现有的 DSH 会话；本插件不会创建会话。

在 DeepSeek Harness 的“插件”页面点击“添加插件”，选择本仓库的 `dsh-muse-dispatch` 子目录并完成安装。列表中出现“Muse Dispatch”（包名 `dsh-muse-dispatch`）即成功。唤醒监控默认关闭；插件包自带的新装模板 `cordis.patch.yml` 默认 `nativeTools: true`，因此装完即注册 `notify` 与 `wait_instruction` 原生工具（见下文「原生工具注册（v0.9.0）」）。已安装用户升级后 `nativeTools` 默认为 `false`，行为与 v0.8.0 相同。

**从旧版 `dsh-agent-notify`（v0.5.0 及以前）升级**：旧目录 `dsh-agent-notify` 已改名为 `dsh-muse-dispatch`，插件行 id 改为 `muse-dispatch`，运行时状态目录改为 `<dataDir>/.dsh-muse-dispatch/`，本地路由改为 `/muse-dispatch/`。请先升级到本版本，再在仓库根目录运行核心迁移命令（默认只预演不写盘）：

```powershell
python agent_notify.py migrate-dsh-plugin --profile desktop            # 预演
python agent_notify.py migrate-dsh-plugin --profile desktop --apply    # 备份后迁移
```

迁移会备份 profile 的 `package.json` 与 `cordis.patch.yml`，把旧依赖键与链接路径、bundles 条目改为新包名，把旧覆盖条目 `agent-notify-wake` 的 `id`/`name` 改为 `muse-dispatch`/`dsh-muse-dispatch`，**原有映射配置逐字保留**；若 DSH 已为新插件生成默认覆盖条目，则以旧配置为准合并到该条目、不会重复出行；并把旧的 `<dataDir>/.dsh-agent-notify/wake-state.json` 复制到新目录并保留备份。旧目录不再保留垫片。命令幂等，不读取 `config.json`，输出不含会话 id。

## 映射与启用（插件设置页）

在“插件”页面找到“Muse Dispatch”（包名 `dsh-muse-dispatch`），打开它的设置页即可完成全部配置，不需要手改 `cordis.patch.yml`：

- **唤醒开关**：默认关闭；关闭时不读取数据目录、不轮询，也不执行任何唤醒。启用前须先设置合法的数据目录。
- **暂停开关**：独立于启用开关。暂停时插件不轮询、不唤醒、不计次、不写状态文件；从暂停恢复（暂停开→关）会清除该数据目录下的运行时唤醒状态（控制抑制、启动积压与窗口预算），这是人工恢复出口。关闭启用开关不影响暂停状态。
- **数据目录**：核心 Agent Notify 数据目录的绝对路径（`AGENT_NOTIFY_DATA_DIR`、配置里的 `data_dir`，或默认的 `~/agent-notify-data`），**不是**放 `config.json` 的目录。页面只读取 `<dataDir>/projects.json` 里的已登记项目名称，不读取 `config.json`、密码或邮件内容。
- **项目 ↔ 会话映射**：
  - 项目名可从“已登记项目”清单点击填入，也可手动输入；须为小写字母、数字、下划线或连字符，1–64 位，且首尾为字母或数字。不在已登记清单中的名字会给出提示，但不会阻止保存（稍后登记即可生效）。
  - 会话可从当前现有 DSH 会话列表选择（显示标题与 Session ID），也可手动粘贴 Session ID（校验非空、不超过 512 个字符、不含控制字符）。
  - 一个会话只能映射一个项目：保存时会拦截与其它项目重复的会话；同一项目名重复添加也会被拦截，已有条目请用“编辑”。页面还会标出已有配置中重复的会话。
- **保存即热生效**：开关、数据目录与映射的修改会直接应用到运行中的插件，无需禁用再启用或重新加载 DSH；保存被拒绝（如版本冲突）时页面会提示。
- 设置由 DSH 写入当前 profile 的 Cordis patch，写入的是 `- id: muse-dispatch` 的覆盖条目（`name: 'dsh-muse-dispatch'`）。以前手写在 `cordis.patch.yml` 里的同名 `- insert:` 条目会与插件包自带的默认条目重复：设置页能显示它，但保存会被 DSH 拒绝（`settings/rejected ... is overridden by a home patch or command-line overlay`）。把它改成覆盖条目即可（或在设置页关闭后删除旧条目再保存）；覆盖条目里的映射会原样显示在设置页中，可在页面里编辑或删除。从旧版 `dsh-agent-notify` 升级时，请用核心的 `migrate-dsh-plugin` 命令迁移旧的 `agent-notify-wake` 条目（见上）。
- `projects` 的键是小写项目名，且必须已在核心登记；值是现有 DSH 会话 id。多个项目独立检查。没有可用映射或映射冲突时不会唤醒任何人，并记录可见警告。
- 核心工具仍须可用：可用 v0.9.0 的原生工具（`nativeTools: true`），或保留核心 MCP 连接器；真正的领取由 `wait_instruction`（`timeout_seconds=0` 非阻塞）完成。

## 原生工具注册（v0.9.0）

配置 `nativeTools: true` 时，插件在加载后通过 DSH 的 `tools` 服务注册 `notify` 与 `wait_instruction` 两个原生工具；工具清单在 `native-tools.json`（单一来源），实现为以安全参数调用核心 CLI，参数、返回文本与 MCP 工具一致。会话里直接出现 `notify` 与 `wait_instruction`，不再需要手动添加 `agent-notify` MCP 连接器；其他 MCP 客户端仍需按根目录 README 手动挂载核心 MCP server。

- **默认值**：插件 Config schema 中 `nativeTools` 默认为 `false`（升级用户行为不变，v0.8.0 兼容）；插件包自带的 `cordis.patch.yml` 模板设为 `true`（新装即注册原生工具）。原生工具注册由 `nativeTools` 控制，与唤醒监控的启用/暂停开关相互独立；唤醒监控仍需在设置页配置数据目录并启用。设置页暂不提供 `nativeTools` 开关，升级用户要启用时在 profile 的 `cordis.patch.yml` 中给 `muse-dispatch` 覆盖条目的 `config` 加上 `nativeTools: true`（或在设置页保存一次后编辑该覆盖条目），保存并重载插件后生效。
- **与 MCP 连接器并存**：若仍保留 `agent-notify` MCP 连接器，会话里会同时看到 `mcp__agent-notify__notify` / `mcp__agent-notify__wait_instruction` 与原生 `notify` / `wait_instruction`；两者底层调用同一核心、共享同一数据目录与状态，但工具重复会占用提示并可能让模型重复调用。插件注册后会尽力检查 `mcp__agent-notify__notify` 是否存在，若存在会记录警告 `检测到 agent-notify MCP 连接器仍在提供同名工具；建议停用它以免重复。` 建议二选一：启用原生工具后停用 MCP 连接器。
- **可见范围**：原生工具只对加载了本插件且 `nativeTools` 开启的 DSH 宿主会话可见；它们不是 MCP 工具，不出现在其他 MCP 客户端中。
- **超时与取消**：原生 `notify` 硬超时 120 秒；原生 `wait_instruction` 声明超时 610 秒（`timeout_seconds` 上限 600 秒 + 10 秒余量），`timeout_seconds` 默认仍为 20 秒，传 `0` 只领取不等待，超过 600 按 600 处理。调用取消（`exec.signal`）或插件卸载/停用时会终止正在运行的核心子进程。
- **热开关与回滚**：`loader/volatile-update` 更新配置时热切换原生工具注册（先释放旧注册与活动子进程，再按新配置注册）；部分注册失败会回滚已注册的工具并告警，插件其余功能继续；成功注册记录 info 日志 `已注册原生工具：notify、wait_instruction。`
- **兼容性**：需要 DSH 提供兼容的 `tools` 服务与 `@deepseek-ai/dsh-tools` 的 `defineTool`（本机在 0.4.0-rc.2 验收）；缺失或版本不兼容时记录警告 `nativeTools 已开启，但当前 DSH 版本不提供兼容的 tools API；原生工具未注册。` 并降级，唤醒与设置页继续工作。

## 邮件通知设置（v0.5.0）

设置页的「邮件通知（核心 config.json）」区用于配置核心 Agent Notify 的邮件通道；唤醒监控本身仍不读取 `config.json`：

- **发信邮箱**：写入 `username`，同时作为 SMTP 用户名；与原 `from` 不一致时页面会提示保存后 `username` 改为发信邮箱（否则无法登录 SMTP）。
- **收件邮箱**：写入 `to`，支持多个地址（英文逗号、中文逗号、分号或换行分隔）；至少一个，格式错误会被拦截。
- **SMTP 授权码**：只写入核心 `config.json` 的 `password`，页面只显示是否已设置（`passwordSet`），永不回显；已设置时留空保持不变，未设置时必填。授权码不会出现在 HTTP 响应、错误消息、子进程命令行或环境变量中。
- **保存邮件设置**：校验现有 `config.json` 可解析且新值合法；保留文件中的未知键，只修改表单涉及的字段；文件不是合法 JSON 或校验失败时拒绝覆盖并提示；保存后下一次通知立即生效。
- **发送测试邮件**：调用核心 `test-mail` 真实发送一封测试邮件（标题 `[question] Agent Notify 邮箱配置测试`，正文说明适用场景与优点），不写项目状态、日志、限流记录或数据目录；失败返回脱敏错误。Python 子进程设置 `PYTHONIOENCODING=utf-8`，避免 Windows 管道输出乱码。
- **高级设置**：SMTP 服务器、端口、加密方式（默认 Gmail：`smtp.gmail.com` / 465 / `ssl`；可选 `starttls`、`none`）；核心配置文件路径（`coreConfigPath`，留空自动探测插件目录上一级的 `config.json`）与 Python 解释器（`pythonPath`，留空使用 `python`）。路径设置保存在本插件配置中，保存后自动重新读取邮件设置。
- **核心 `data_dir` 不一致**：只提示，不修改。
- **接口与安全**：`/muse-dispatch/email`（GET 读取安全视图 / POST 保存）与 `/muse-dispatch/email/test`（POST 测试发信）要求同源、`Content-Type: application/json`、请求体大小上限，并沿用 DSH webServer 鉴权。已在 DSH 桌面 GUI 中验证保存与测试发信（Electron POST 兼容）。
- **适用场景与优点**：Agent Notify 专供 Muse app 派活给 DSH 使用，Muse 用专属邮箱接收通知；长期记忆、定时任务与手机端让负责人在不在电脑前时也能审核、派单，DSH 在本机执行。相比手工编辑 JSON，设置页提供单一配置源、授权码只写不回显、未知键保留、损坏文件不覆盖、测试发信不污染状态与日志，以及隔离验收过的失败脱敏。只需要单向通知的用户不需要本插件与唤醒。

## 行为与限制

- 每 5 秒检查一次；只读取映射项目的 `<dataDir>/<project>/state.json` 与 `instructions.jsonl`，以及自己的运行时状态文件 `<dataDir>/.dsh-muse-dispatch/wake-state.json`；唤醒检查不读取 `config.json`、密码或邮件内容（只有设置页邮件区与测试发信会按用户操作读取/写入核心 `config.json`）。
- 以核心的 `state.json` 为准：`consumed_ids` 或 `pending` 中的指令视为已领取；过期、非法的指令行忽略。插件不会领取、确认或改写指令与状态（旧状态兼容由核心迁移处理；v2 状态下 consumed 项过期被剪后控制抑制随之解除）。
- 只有 `type` 为 `instruction` 的未领取、未过期指令才是唤醒候选；`stop` 与 `wait_user` 本身从不触发唤醒。
- **控制抑制**：当一条 `stop` 或 `wait_user` 已被核心领取（其 id 出现在 `consumed_ids` 中）后，插件记录该控制；在它之后出现新的普通指令（`instruction`，行号更大，无论该指令是否已领取或过期）之前，不唤醒、不提示、不计预算。抑制记录保存在运行时状态文件里，跨插件重启/重载有效；控制指令在日志中找不到时保守保留抑制并限频警告。
- **启动积压**：插件启动或重载后首次成功评估某个项目时，若已存在未领取的普通指令且运行时状态里没有该项目的积压记录，就把这些指令记为启动积压。此时最多向空闲会话提交一次启动提示（告知先询问用户并等待确认，不要直接执行；用户确认后用 `wait_instruction`（`timeout_seconds=0`）领取）；提示计入窗口预算与重试节奏，成功一次后不再唤醒或提示，直到积压中的指令全部被领取；此后新到的普通指令恢复正常唤醒。积压判定只在首次成功评估时做一次，结果持久化。
- **窗口预算**：每个项目在任意 10 分钟滑动窗口内最多 3 次唤醒或启动提示尝试（包括失败；忙碌会话不计次也不占预算）。预算时间戳持久化在运行时状态文件中，跨插件重启/重载有效。同一批未领取指令仍保留进程内的 2 次尝试上限。
- 只唤醒状态为 `idle` 的映射会话，忙碌或暂停的会话下个周期再看，且不计尝试次数。
- 同一批未领取指令最多尝试 2 次：首次尝试后至少冷却 30 秒，第二次还须距首次至少 120 秒。无法解析会话、会话不可用或被 `steer` 拒绝都算一次尝试。尝试计数保存在进程内，插件重启或重载后重置；窗口预算跨重启保留。
- 运行时状态文件 `<dataDir>/.dsh-muse-dispatch/wake-state.json` 采用同目录临时文件 + fsync + rename 原子写入。文件缺失视为空状态；文件损坏或不可读时插件保守失败：暂停全部自动唤醒、不覆盖该文件、限频（60 秒）记录警告，修复或删除该文件后自动恢复。暂停时完全不读写该文件（恢复时的清除除外）。
- 不创建会话，不改写通知的 `state.json`、`instructions.jsonl` 或 `projects.json`；真正的领取和确认仍由 `wait_instruction`（`timeout_seconds=0` 非阻塞）完成。
- 唤醒消息只包含项目名和 `wait_instruction` 调用提示，不包含指令正文；消息来源是 `user`。普通唤醒文案为 `[Agent Notify] <project> 有新指令，请用 wait_instruction（timeout_seconds=0）领取执行；执行完用 notify 回报后停下，不要等待。`；启动积压提示文案为 `[Agent Notify] <project> 启动时检测到 <n> 条未领取指令，请先提示用户并等待确认，不要直接执行；用户确认后用 wait_instruction（timeout_seconds=0）领取。` 唤醒消息本身不携带正文，也不要求会话阻塞等待；未收到唤醒的会话保持停下、不轮询。
- 唤醒监控不发送、接收或检查邮件，不调用 `notify`；只有用户在设置页点击「发送测试邮件」时才会调用核心 `test-mail` 真实发一封测试邮件。关闭唤醒只停止唤醒，不影响原生工具注册与待处理指令；停用或卸载插件会释放原生工具，待处理指令仍保留在核心数据目录中。原生工具本身不读写唤醒状态、不触发唤醒，也不参与控制抑制/积压/预算逻辑。

## 本机验收

v0.4.0 在 Windows、时区 +09:00 使用 DSH **0.4.0-rc.2** 做了隔离实测：临时数据目录、临时登记项目 `wake_v04_test`、临时测试 MCP 连接器和单独创建的测试会话。指令 `instr-20270102-025132-263cd5` 写入后，自动唤醒在会话空闲时成功注入；测试会话通过临时 MCP 连接调用 `wait_instruction` 领取并确认该指令。没有使用真实邮件配置、没有发送邮件。验收后临时映射、测试连接、测试会话和临时数据已清理，插件保持默认关闭。

v0.4.1 设置页在 Windows、时区 +09:00 使用 DSH **0.4.0-rc.2** 实测：`dataDir` 为空/相对路径被拦截；保存临时数据目录后设置即时生效（已登记项目清单随之切换）并已还原为真实数据目录；开关可关闭再启用并写入 patch；用测试项目 `ui-test-map` → 测试会话新增映射、改名与更换会话、取消删除与确认删除均成功，测试映射已清理；重复会话、重复项目名、非法项目名、空 Session ID、含控制字符的 Session ID 均被拦截；会话下拉可选取并自动填入 Session ID。手写的 `agent-notify-wake` 重复 `insert` 条目已按覆盖条目迁移（值不变），迁移后保存不再被拒；探针插件条目与临时依赖已从 profile 清理。

v0.5.0 设置页在同样的 Windows、时区 +09:00、DSH **0.4.0-rc.2** 实测：桌面 GUI 通过 Electron 内的 DSH Web 服务以 POST 保存邮件设置、发送测试邮件成功（验证 Electron IPC POST 兼容）；用临时 `config.json`、本机假 SMTP 与哨兵授权码验证了保存后发信/收件邮箱生效、保留未知键、损坏 JSON（带 BOM）拒绝覆盖、测试邮件到达 2 个收件人、连接失败返回脱敏错误且不泄露授权码、`data_dir` 不一致只提示；测试发信未创建数据目录或日志；全程未读取真实 `config.json`、未改动真实映射，临时探针资产已清理。Node 测试 46 项、Python 测试 171 项通过。

v0.8.0 等待机制（核心协议 + 插件文案）已通过隔离验收：临时数据目录/临时配置/临时项目下验证新协议模板（`notify` 后停下、不等待不续等不轮询、`timeout_seconds=0` 非阻塞领取与 ack）、`wait_instruction(timeout_seconds=0)` 立即返回指令或 `timeout`、未 ack 重复领取同一 pending、带 `ack_id` 一次调用确认并返回下一条 `instruction` 不丢失、无后续指令立即 `timeout`、`consumed_ids` 与 `pending` 状态正确；唤醒与积压新文案（含 `timeout_seconds=0`）由 Node 测试覆盖；阻塞默认仍为 20 秒。Python 测试 188 项、Node 测试 46 项通过；未读取真实 `config.json`、未改动真实数据与映射，临时资产已清理。

v0.9.0 原生工具在隔离环境验收通过：临时 DSH home/profile（复制现有 profile 并启用 `nativeTools: true`）、临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG`（假 SMTP `127.0.0.1:2526`）与临时登记项目 `tmp-native`，独立 user-data 目录启动隔离桌面实例；隔离会话的模型直接调用原生 `wait_instruction`（`project=tmp-native`、`timeout_seconds=0`）返回 `{"status":"timeout"}`，直接调用原生 `notify`（`project=tmp-native`、`task=native-tool-smoke`、`status=done`）返回通知编号 `20270102-142212-a791a3`，假 SMTP 收到该邮件，临时项目 `log.md` 与 `state.json` 限流记录同步写入。Python 测试 189 项、Node 测试 61 项通过；全程未读取真实 `config.json`、未改动真实 profile 配置与映射；真实数据目录仅由运行中的真实实例自身正常更新 wake-state（验收未写入）；隔离实例已停止、临时资产已清理。真实 profile 启用 `nativeTools` 需另行放行。

## 测试

在仓库根目录运行 Node 测试（可用系统 Node；本机使用 DSH 自带的 Electron Node，即设置 `ELECTRON_RUN_AS_NODE=1` 后执行 `DeepSeek Harness.exe`）。测试会从 `DSH_INSTALL_DIR` 或本机 DSH 安装目录解析 `@deepseek-ai/schemastery`：

```powershell
node --test dsh-muse-dispatch/tests/dsh_muse_dispatch.test.mjs
```

Python 测试（仓库根目录）：

```powershell
python -m unittest discover -s tests
```

62 项 Node 测试使用临时数据目录和模拟会话控制器，不发送邮件、不干扰真实会话。覆盖配置校验（含设置页使用的严格校验、`paused` 与 `nativeTools`）、未领取指令读取、消息内容与不可变性（v0.8.0 唤醒与积压新文案，含 `timeout_seconds=0`）、空闲判断、冷却与重试上限、批次变化、失败脱敏日志、多项目隔离、生命周期、volatile 配置热更新与无效更新保留上一份有效配置、只读登记项目路由、登记表读取规则、控制抑制与解除、启动积压与一次性提示、窗口预算与滑动窗口清理、运行时状态文件严格校验/原子写入/损坏与写失败时失败关闭、暂停开关与恢复清除、邮件设置读取（授权码只返回 `passwordSet`、保留未知键、缺失时回退 Gmail 默认）、保存校验与保留未知键、损坏 JSON 拒绝覆盖、`data_dir` 不一致提示、`/muse-dispatch/email` 与 `/muse-dispatch/email/test` 的同源/`Content-Type`/请求体大小上限/鉴权、`test-mail` 调用不把授权码放入命令行或环境变量且设置 `PYTHONIOENCODING=utf-8`、包清单（含客户端入口与暂停开关、新包名/行 id/路由/语言包标题，且运行时代码无旧名残留）与客户端邮件区渲染；以及 v0.9.0 原生工具：`native-tools.json` 元数据与参数/输出 schema、`buildNativeTools` 生成的两个工具、与真实 `@deepseek-ai/dsh-tools` `defineTool` 的兼容性、`runCoreCli` 的安全参数/环境/取消/超时/超长命令行、原生 `notify` 字段透传与 120 秒硬超时、原生 `wait_instruction` 默认/零/上限/`ack_id`/610 秒声明超时、`nativeTools` 配置校验与 `apply` 注入 `tools` 服务、热开关/卸载释放/部分注册回滚、与 `mcp__agent-notify__notify` 并存重复告警、缺失 tools API 时降级且插件其余功能继续；以及 v0.10.0 的 v2 状态兼容：无 offset/seen 的 v2 state 正常读取、consumed 指令保持已领取、consumed 项过期被剪后控制抑制解除。Python 测试共 213 项（含 `test-mail` 子命令、v0.8.0 协议模板与 `timeout_seconds=0` 非阻塞领取/ack 返回下一条指令覆盖，以及 0.10.0 新增属性测试 `tests/test_scan_property.py` 3 项）。
