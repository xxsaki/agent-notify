# 更新日志

本项目采用语义化版本号。以下记录从 0.1.0 开始。

## [0.10.0] - 2027-01-02

### 变更

- 核心读取指令改为整文件扫描：不再依赖字节偏移，每次扫描完整解析 `instructions.jsonl`，按指令 ID 跳过已领取的指令（`consumed_ids`、`pending`），因此重写插入新指令、同长度改写、删除已消费行、文件变短都不会丢指令或误报坏行；0.9.1 的重写/回退/变短告警随之移除。长轮询期间在内存中缓存文件内容指纹（SHA-256），文件未变时跳过重复解析与重复告警。
- `state.json` 升级为 v2：删除 `instructions_offset`、`instructions_prefix_sha256`、`seen_ids`；新增 `instructions_scan_version`（值为 `2`）、`consumed_expires`（已消费 ID 的到期时间映射，与 `consumed_ids` 成对出现）、`warned_bad_lines`（已告警坏行的内容哈希列表，最多 200 条）。v2 状态下 `consumed_ids` 或 `warned_bad_lines` 出现重复项按状态损坏报错且不修改 state 文件；未知字段忽略。
- 已消费记录按过期时间淘汰：`consumed_ids` 只保留尚未过期的指令 ID，去掉 1000 条上限；扫描时先把已消费 ID 的到期时间延长到同 ID 行中最晚的 `expires_at`，再剪枝，保证被剪掉的 ID 对应的所有行都已过期。控制指令（`stop` / `wait_user`）过期被剪枝后不再计入 `consumed_ids`，唤醒插件随之不再把它算作控制抑制。
- 旧状态升级：读到 v1 `state.json`（有 `instructions_offset` / `seen_ids`）时迁移为 v2，把 `seen_ids` 与旧 `consumed_ids` 合并进 `consumed_ids`（排除当前 `pending`、去掉已过期项），`pending` 保留；迁移时读取指令文件失败则报错且不修改 state 文件。旧状态中的已领取指令不会重复送达。
- 告警变化：过期指令、重复 ID 静默跳过不再写警告；坏行（坏 JSON、坏 UTF-8、字段非法）按去行尾 `\r` 后的原始字节哈希只告警一次，CRLF/LF 同内容视为同一行；半行仍安全忽略，不写 state。
- `pending` 过期后 ack 行为变化：pending 已过期或已被淘汰时，带该 `ack_id` 调用返回参数错误（0.9.1 为幂等返回 timeout）；未过期的已消费 ID 重复确认仍幂等接受。
- 核心版本升为 `0.10.0`；伴随插件 `dsh-muse-dispatch` 未改代码、不升版，保持 `0.9.0`（其只读状态读取已兼容 v2 字段）。
- 已知限制：`instructions.jsonl` 无限增长本轮未处理；长轮询每轮读取全量文件并计算 SHA-256，文件很大时仍有开销。
- `README.md`、`README.en.md`、`dsh-muse-dispatch/README.md` 同步当前版本、状态字段、指令文件读取说明、测试数与 v0.10.0 验收记录。

### 测试与验收

- Python 测试从 198 项增至 213 项通过（版本断言更新为 0.10.0；9 项旧回退测试改写为等价的新语义测试；新增单测覆盖 v2 状态校验、过期淘汰、升级迁移、坏行哈希、长轮询指纹等）；新增属性测试 `tests/test_scan_property.py` 3 项通过（30 个随机种子×60 步的扫描等价模型、20 个种子的布局无关性、20 个种子的迁移模型，共 6.578 秒）。Node 插件测试 62 项通过（新增 1 项 v2 state 读取与控制抑制测试，插件代码未变）。
- 隔离验收（临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG`、临时登记项目，未触碰真实数据与真实 state）：1) 新项目写入 i-1 送达、ack 同时返回 i-2，state 为 v2 六键；2) 文件头插入新指令送达一次，对已消费行同长度改写不重送且 state 字节不变，删掉已消费行不重送，再追加新指令正常送达；3) 手写 v1 状态（offset+匹配哈希）升级后前缀并入 `consumed_ids` 不重送、送达新指令并记「状态文件已升级」；4) v1 哈希不匹配时不并入前缀、未过期未领取指令送达；5) 过期指令（3 秒后过期）ack 后等 4 秒再扫描，`consumed_ids` 与 `consumed_expires` 已清空；6) 坏行多次扫描只告警一次；7) Node 62 项通过，真实数据目录未被验收脚本修改。临时目录已清理。

## [0.9.1] - 2027-01-02

### 变更

- 核心修复：`wait_instruction` 读取 `instructions.jsonl` 时，若文件在已读位置之前被改写（重写插入新指令、同长度改写）或变短，旧字节偏移会落在新行中间，导致新指令被吞掉或整行误判为坏行。`state.json` 新增可选字段 `instructions_prefix_sha256`，保存 `sha256(已读前缀)`；每次扫描先校验前缀哈希（在 `size == offset` 提前返回之前），不一致时把偏移归零从头重扫并在项目 `log.md` 记录警告：变短 →「指令文件变短，已从头重读（已见/已确认指令不会重复送达）。」；旧状态缺少哈希 →「状态缺少指令前缀校验信息，已从头重新扫描一次以建立校验（已见/已确认指令不会重复送达）。」；前缀被改写 →「指令文件已被重写（已读位置之前的内容发生变化），已从头重新扫描（已见/已确认指令不会重复送达）。」
- 重扫期间，重扫开始前已在 `seen_ids` / `consumed_ids` 中的 ID 重复出现时静默跳过；本轮新见到的 ID 再次出现仍按原规则告警。每次 offset 推进、回退、送达后都同步刷新 `instructions_prefix_sha256`（`offset == 0` 时可为 `null`），不会留下与非零 offset 不匹配的旧哈希。状态文件中哈希字段非法（非 64 位小写十六进制字符串等）按「状态文件损坏或无法读取」报错，且不修改 state 文件。
- `pending` / `ack` / 过期 / 等待者锁语义不变；`wake-state.json` schema 仍为 `version: 1`。核心版本升为 `0.9.1`；伴随插件 `dsh-muse-dispatch` 未改代码、不升版，保持 `0.9.0`（原生工具注册、唤醒与设置页行为均未变）。
- 已知限制：`seen_ids` 的 1000 条上限本轮未处理（超出后极旧指令的重送由指令 24 小时过期兜底）。
- `README.md`、`README.en.md` 同步当前版本、指令文件读取与校验说明、测试数与 v0.9.1 验收记录。

### 测试与验收

- Python 测试从 189 项增至 198 项通过（版本断言更新为 0.9.1；新增 9 项：重写插入新指令送达、同长度改写、旧偏移落在新指令行中间不吞新指令且不报坏行、变短回退、pending 期间重写后 ack 返回新指令、重扫不重复送达且不刷重复告警、旧状态无哈希只重扫一次、前缀未变不重扫、状态非法哈希按损坏报错且不改 state 文件）。Node 插件测试 61 项通过（插件代码未变，回归全绿）。
- 隔离验收（临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG`、临时项目 `accept-offset`，未触碰真实数据与真实 state）：写入第一条指令并送达确认后，把文件写成「旧指令 + 重复行」模拟线上尾部重复行，确认 `state.json` offset=344 且哈希已写入；随后重写为「旧指令 + 新指令（id `accept-new-001`）+ 重复行」，使旧 offset 344 落在新指令行中间（新文件 529 字节）。插件 `collectUnclaimed` 先看到 `accept-new-001`；核心 `wait` 从头重扫后正确送达该指令，日志含「指令文件已被重写（已读位置之前的内容发生变化）」，无「坏行」，state offset=357 且前缀哈希匹配；pending 时插件视图为空；再追加第三条指令走增量路径，插件视图与 `wait --ack-id` 均返回第三条，「指令文件已被重写」警告只出现一次。临时目录已清理。

## [0.9.0] - 2027-01-02

### 变更

- `dsh-muse-dispatch` 新增原生工具注册（配置项 `nativeTools`）：插件加载后经 DSH 的 `tools` 服务注册 `notify` 与 `wait_instruction` 两个原生工具，会话中直接可见，无需再手动添加 `agent-notify` MCP 连接器；工具清单集中在 `dsh-muse-dispatch/native-tools.json`（单一来源），实现为以安全参数（`--option=value`、`shell: false`）调用核心 CLI，参数与返回文本与 MCP 工具一致。
- 原生 `notify` 字段透传（`task`/`status`/`summary` 必填，`project`/`source`/`details`/`risk`/`next` 可选），硬超时 120 秒；原生 `wait_instruction` 映射 `project`、`timeout_seconds`（默认 20，`0` 只领取不等待，上限 600 截断）、`ack_id`，声明超时 610 秒（`timeout_seconds` 上限 + 10 秒余量）；调用取消（`exec.signal`）或插件卸载/停用会终止正在运行的核心子进程；超出上限的命令行在启动前被拒绝。
- 原生工具注册由 `nativeTools` 控制，与唤醒监控的启用/暂停开关相互独立：`loader/volatile-update` 时热切换（先释放旧注册与活动子进程再按新配置注册），部分注册失败回滚已注册工具并告警，注册成功记录 `已注册原生工具：notify、wait_instruction。`；与 MCP 连接器并存时尽力检查 `mcp__agent-notify__notify` 并告警建议停用 MCP；缺失兼容 `tools` 服务或 `defineTool` 时记录告警并降级，唤醒与设置页继续工作。
- 配置默认值：插件 Config schema 中 `nativeTools` 默认为 `false`（升级用户行为不变，保持 v0.8.0 兼容）；插件包自带的 `cordis.patch.yml` 模板设为 `true`（新装默认开启原生工具，唤醒监控仍默认关闭）。`package.json` 增加 `peerDependencies` `"@deepseek-ai/dsh-tools": "0.4.0-rc.2"`，`files` 增加 `native-tools.json`。
- 核心与插件版本统一为 `0.9.0`；核心 `wait_instruction` 的阻塞等待、默认 20 秒、唤醒抑制、积压、预算与去重规则不变；`wake-state.json` schema 仍为 `version: 1`。
- `README.md`、`README.en.md`、插件 `README.md` 同步新增「原生工具注册（v0.9.0）」说明（默认值、升级启用方式、与 MCP 并存、可见范围、超时与取消、兼容性）及版本历史与验收记录。

### 测试与验收

- Python 测试 189 项通过（版本断言更新为 0.9.0，MCP 工具 schema、`tools/list` 快照、`doctor` 与协议模板保持兼容）；Node 测试从 46 项增至 61 项通过（新增原生工具元数据与 schema、`buildNativeTools`、真实 `defineTool` 兼容、`runCoreCli` 参数/环境/取消/超时/超长命令行、原生 notify 字段透传与 120 秒硬超时、原生 wait 默认/零/上限/`ack_id`/610 秒声明超时、`nativeTools` 配置校验与 `apply` 注入 `tools` 服务、热开关/卸载释放/部分注册回滚、与 MCP 并存重复告警、缺失 tools API 降级）。
- 隔离验收（临时 DSH home/profile 启用 `nativeTools: true`、临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG` 配假 SMTP `127.0.0.1:2526`、临时登记项目 `tmp-native`、独立 user-data 目录启动隔离实例）：隔离会话模型直接调用原生 `wait_instruction`（`timeout_seconds=0`）返回 `{"status":"timeout"}`，直接调用原生 `notify` 返回通知编号 `20270102-142212-a791a3`，假 SMTP 收到该邮件，临时项目 `log.md` 与 `state.json` 限流记录同步写入。全程未读取真实 `config.json`、未改动真实 profile 配置与映射；真实数据目录仅由运行中的真实实例自身正常更新 wake-state（验收未写入）；隔离实例已停止、临时资产已清理。真实 profile 启用 `nativeTools` 需另行放行。

## [0.8.0] - 2027-01-02

### 变更

- 新协作流程「回报后停下」：协议模板与文档改为 agent 调用 `notify` 回报后停下——不要调用 `wait_instruction` 等待，不要续等或轮询；被 `dsh-muse-dispatch` 唤醒后，会话用 `wait_instruction(project, timeout_seconds=0)` 非阻塞领取指令正文并执行，执行完用 `wait_instruction(project, timeout_seconds=0, ack_id=<id>)` 确认，再调用 `notify` 回报并停下。
- `wait_instruction` 保留阻塞等待能力与默认 20 秒、上限 600 秒，供人工/兼容用途使用；`timeout_seconds=0` 立即返回可领取的指令或 `{"status":"timeout"}`，不等待也不自动续等。
- 同步更新 `WAIT_TOOL_DEFINITION`、`doctor` 提醒、CLI `wait` 帮助与协议模板文案；模板说明 `ack_id` 与返回下一条指令的行为，以及未收到唤醒时保持停下、不要轮询。
- `dsh-muse-dispatch` 普通唤醒文案改为 `[Agent Notify] <project> 有新指令，请用 wait_instruction（timeout_seconds=0）领取执行；执行完用 notify 回报后停下，不要等待。`；启动积压提示改为 `[Agent Notify] <project> 启动时检测到 <n> 条未领取指令，请先提示用户并等待确认，不要直接执行；用户确认后用 wait_instruction（timeout_seconds=0）领取。`；设置页语言包与中英文 README 同步。
- 核心与插件版本统一为 `0.8.0`；wake-state schema 仍为 `version: 1`；`stop`/`wait_user` 抑制、启动积压、窗口预算与去重规则不变。
- 已登记项目的 `AGENTS.md` 片段不会自动重写（已有开始标记即跳过）；v0.8.0 之前登记的项目需人工把旧片段替换为新片段，或删掉旧片段后重新 `register`。

### 测试与验收

- Python 测试 188 项通过（新增 0.8.0 断言：协议模板新文案、`tools/list` 快照、`doctor` 提醒、工具描述，以及 `timeout_seconds=0` 非阻塞领取/确认并返回下一条指令）；Node 测试 46 项通过（唤醒与积压新文案）。
- 隔离验收（临时 `AGENT_NOTIFY_DATA_DIR`、临时 `AGENT_NOTIFY_CONFIG`、临时登记项目）：验证新协议模板文案、写入两条 `instruction`、`timeout_seconds=0` 立即领取、未 ack 重复领取同一 pending、一次 ack 调用返回下一条指令不丢失、无后续指令立即 `timeout`、`consumed_ids`/`pending` 状态正确、停下后无轮询。未读取或修改真实 `config.json`、真实数据目录与映射；临时资产已清理。

## [0.7.0] - 2027-01-02

### 变更

- 伴随插件改名为 `dsh-muse-dispatch`（显示名「Muse派活 / Muse Dispatch」，英文显示名 Muse Dispatch），定位为专供 Muse 派活给 DSH 使用的插件：Muse 通过专属邮箱接收通知并派发指令，DSH 在本机执行；它不替代核心 Agent Notify，也不需要其他 MCP 客户端安装。旧目录 `dsh-agent-notify/` 改名为 `dsh-muse-dispatch/`，不保留兼容垫片。
- 插件配置行 id 从 `agent-notify-wake` 改为 `muse-dispatch`；客户端 id 与 slot key、本地路由（`/muse-dispatch/projects`、`/muse-dispatch/email`、`/muse-dispatch/email/test`）、运行时状态目录（`<dataDir>/.dsh-muse-dispatch/wake-state.json`）、日志前缀与测试文件（`tests/dsh_muse_dispatch.test.mjs`）同步改名；核心与插件版本统一为 `0.7.0`。唤醒行为、邮件设置行为与核心 MCP 工具参数不变。
- 核心新增 `migrate-dsh-plugin` 子命令（默认只预演，加 `--apply` 才写入；写入前自动备份为 `*.bak-<时间戳>`，原子替换、保留 CRLF/BOM、幂等）：把 profile `package.json` 的 `dependencies.dsh-agent-notify` 改名为 `dsh-muse-dispatch`（`link:` 目标指向旧目录名且新目录存在时同步改指向）、`dsh.profile.bundles` 中的旧包名改为新包名；把 `cordis.patch.yml` 中旧覆盖条目 `- id: agent-notify-wake` / `name: 'dsh-agent-notify'` 改为 `- id: muse-dispatch` / `name: 'dsh-muse-dispatch'`，`config` 整块原样保留；若新插件已写入默认覆盖条目 `- id: muse-dispatch`，以旧 `config` 为准合并到该条目并删除旧条目，不产生重复行；`insert` 列表含插件行 id、home patch 提及插件标识、同名依赖版本冲突时中止并提示人工处理。迁移不读取也不修改真实 `config.json`，输出不含会话 id。
- 迁移命令在 `--apply` 时把旧运行时状态 `<dataDir>/.dsh-agent-notify/wake-state.json` 复制到 `<dataDir>/.dsh-muse-dispatch/wake-state.json` 并保留旧文件作备份；新路径已存在且内容不同则跳过并提示。
- Python 测试从 173 项增至 187 项（新增 `migrate-dsh-plugin` 的 package/patch 迁移、合并去重、冲突中止、dry-run/apply/幂等、CRLF/BOM、wake-state 复制与 CLI 默认值等）；Node 测试 46 项通过（manifest 断言改为不得残留旧包名/旧行 id/旧路由前缀）。
- `README.md`、`README.en.md`、插件 `README.md` 同步改名、升级步骤、路由、状态目录与测试数；插件 `README.md` 补充改名与迁移说明。

### 隔离验收

- 在临时 DSH home 与临时 profile 中模拟旧版 profile（依赖 `link:` 旧目录、bundles 含旧包名、`cordis.patch.yml` 含旧覆盖条目与项目映射、旧 `.dsh-agent-notify/wake-state.json`）：预演不写文件不新增备份；`--apply` 后依赖键与链接路径、bundle、覆盖条目 id/name 均改为新名，`config` 与映射原样保留，旧条目备份为 `*.bak-<时间戳>`，旧状态复制到 `.dsh-muse-dispatch/wake-state.json` 且旧文件保留；再次运行报告“没有需要迁移的改动”且不新增备份；含旧行 id 的 `insert` 条目、home patch 冲突、同名依赖版本冲突均中止提示。全程未读取真实 `config.json`、未改动真实 profile 与映射。真实 profile 的迁移按 README 步骤另行执行。

## [0.6.0] - 2027-01-02

### 变更

- `wait_instruction` 默认等待从 240 秒改为 20 秒（`WAIT_DEFAULT_SECONDS = 20`）：MCP 工具描述与 schema 默认值、服务端缺省校验、CLI `wait --timeout` 默认值与帮助同步更新；上限 600 秒、显式 `timeout_seconds`（含 `0` 只检查一次不等待、超限截断标记）和 `ack_id` 语义不变；未被调用的 `_probe_wait` 改用同一常量。
- `doctor` 提醒改为「wait_instruction 默认等待 20 秒；如显式传入更长 timeout_seconds（上限 600 秒），请确认 MCP 客户端工具超时 >600 秒；DeepSeek Harness 可设置 toolCallTimeoutMs: 660000」。默认 20 秒落在 DSH 默认 60 秒工具调用超时内，显式长等待仍可按文档配置。
- 写入项目 `AGENTS.md` 的协作协议模板补充「每次等待默认 20 秒，超时后最多续等 2 次（约 1 分钟）；仍无指令就停下报告」；续等次数保持 2 次、服务端仍不自动续等；已登记项目的旧片段不自动改写（幂等保护），文档说明手动更新方式。
- `README.md`、`README.en.md` 同步默认等待、参数表、示例、客户端超时设置、协议摘要、版本号与验收记录；插件设置页不增加默认等待可调项，伴随插件代码与版本（0.5.0）保持不变。
- 版本号更新为 `0.6.0`（核心）；Python 测试从 171 项增至 173 项：更新 `tools/list` 快照（1922 字节 / 1390 字符）、`doctor` 与协议模板标记，新增默认值测试（常量、schema 默认值与描述、缺省校验、CLI 默认与帮助、缺省执行路径读取常量）；Node 测试仍为 46 项。
- 在 Windows、时区 +09:00 完成隔离实测：临时数据目录、临时配置与临时登记项目 `tmp-wait20`。MCP stdio `tools/list` 显示 `timeout_seconds` 默认 20、描述「至多等 20 秒（上限 600）」；`tools/call wait_instruction` 只传 `project` 约 20.0 秒返回 `{"status":"timeout"}`（未截断），显式 `timeout_seconds: 0` 约 0.00 秒返回；CLI `wait` 默认约 20.1 秒、`--timeout 1` 约 1.1 秒、`--timeout 0` 约 0.1 秒；`doctor --no-network` 退出码 0 并输出新提醒与版本 0.6.0。未读取真实 `config.json`、未改动真实数据与映射，临时资产已清理。

## [0.5.0] - 2027-01-02

### 新增

- 伴随插件设置页新增「邮件通知（核心 config.json）」区：可读取并保存核心 `config.json` 的 `username`（发信邮箱）、`to`（收件邮箱，支持一个或多个）、`password`（SMTP 授权码只写不回显，页面只返回 `passwordSet` 标记）、`smtp_host`/`smtp_port`/`smtp_security`（高级区，默认 Gmail 的 `smtp.gmail.com`/465/`ssl`）；插件配置新增 `coreConfigPath` 与 `pythonPath`（高级区），用于指定核心配置文件与 Python 解释器，留空时按默认位置兜底。保存邮件设置时保留 `config.json` 中的未知键，只修改表单涉及的字段；现有 `config.json` 不是合法 JSON 或配置校验失败时拒绝覆盖并提示；保存后热生效（核心每次发信都读取 `config.json`）。核心 `config.json` 的 `data_dir` 与插件数据目录不一致时只提示，不改动。
- 新增核心 CLI `test-mail` 子命令与设置页「发送测试邮件」按钮：真实发送一封测试邮件（标题 `[question] Agent Notify 邮箱配置测试`，正文说明适用场景与优点），不写项目状态、日志、限流记录或数据目录；Python 子进程以 `PYTHONIOENCODING=utf-8` 运行，避免 Windows 管道输出乱码。
- 伴随插件新增 `/agent-notify/email`（GET 读取安全视图 / POST 保存）与 `/agent-notify/email/test`（POST 测试发信）HTTP 接口：校验请求为同源、`Content-Type: application/json` 与请求体大小上限，并沿用 DSH webServer 的鉴权；授权码只写入核心 `config.json`，不出现在 HTTP 响应、错误消息或页面中，也不放入子进程命令行或环境变量。
- 文档补充适用场景与优点：Agent Notify 专供 Muse app 派活给 DSH 使用，Muse 通过专属邮箱接收通知；长期记忆、定时任务与手机端让负责人在不在电脑前时也能审核、派单，DSH 在本机执行。只需要单向通知、不需要 DSH 执行与回传协作的用户不需要伴随插件与唤醒。
- Node 测试从 37 项增至 46 项：覆盖邮件设置读取（不回显授权码、保留未知键、拒绝损坏 JSON）、保存校验、HTTP 同源/Content-Type/大小上限校验、`test-mail` 调用不把授权码放入命令行或环境变量、`PYTHONIOENCODING` 设置与客户端邮件区渲染；Python 测试从 165 项增至 171 项：覆盖 `test-mail` 子命令、版本号与帮助文本。
- 在 Windows、时区 +09:00、DSH 0.4.0-rc.2 上完成隔离实测：桌面 GUI 通过 Electron 内的 DSH Web 服务以 POST 保存邮件设置、发送测试邮件成功（验证 Electron IPC POST 兼容）；临时 `config.json` + 本机假 SMTP + 哨兵授权码验证了保存、保留未知键、损坏 JSON 拒绝覆盖、测试发信到达 2 个收件人、连接失败错误脱敏与 `data_dir` 不一致提示；未读取真实 `config.json`、未改动真实映射，临时资产已清理。

### 变更

- 版本号更新为 `0.5.0`；Python 核心的 `notify` / `wait_instruction` 参数与行为不变；插件的唤醒监控仍不读取 `config.json`、密码或邮件内容。
- `README.md`、`README.en.md` 与插件 `README.md` 同步当前版本、邮件设置说明、适用场景与优点、验收段落与测试数（46 Node / 171 Python）。

## [0.4.1] - 2027-01-02

### 新增

- 伴随插件 `dsh-agent-notify` 新增设置页（`client.js`）：在 DSH 插件页打开“Agent Notify 会话唤醒”的设置，可启用/关闭插件、暂停/恢复自动唤醒、保存数据目录、从已登记项目清单选择项目名并从当前 DSH 会话列表选择或粘贴 Session ID 添加映射，支持编辑与确认删除；拦截非法项目名/Session ID、重复项目名、同一会话映射多个项目等冲突；保存直接写入当前 profile 的 `agent-notify-wake` 覆盖条目并热生效。插件 `package.json` 新增 `./client` 导出与 `dsh.client` 声明；`index.js` 导出 schemastery 配置模式（新增 `paused` 字段，默认 `false`）并注册 `/agent-notify/projects` 只读路由供设置页读取已登记项目。
- 唤醒抑制：已领取的 `stop` / `wait_user`（id 出现在 `consumed_ids`）抑制后续唤醒，直到出现行号更大的新 `instruction`；插件启动/重载后首次评估时把已存在的未领取普通指令记为启动积压，只提交一次启动提示（要求先询问用户并等待确认，不调用 `wait_instruction` 或直接执行）；每个项目在 10 分钟滑动窗口内最多 3 次唤醒或提示尝试（含失败，忙碌会话不计），预算与抑制记录持久化在 `<dataDir>/.dsh-agent-notify/wake-state.json`（临时文件 + fsync + rename 原子写入；损坏或不可读时不唤醒、不覆盖、限频警告，修复或删除后恢复）；暂停时不轮询、不唤醒、不写状态文件，暂停开→关清除运行时状态。
- 唤醒文案简化为 `[Agent Notify] <project> 有新指令，请用 wait_instruction 领取执行。`，不再包含正文或参数提示。
- Node 测试从 19 项增至 37 项：覆盖设置页字段/映射校验、暂停/恢复与热更新、控制抑制、启动积压、窗口预算、状态文件持久化与损坏处理、新文案与 `paused` 默认值等；Python 测试仍为 165 项。
- 在 Windows、时区 +09:00、DSH 0.4.0-rc.2 上完成隔离实测：临时探针数据目录与测试会话验证设置页增改删、冲突拦截、保存热生效、暂停/恢复、控制抑制、启动积压一次提示、窗口预算、损坏状态文件失败关闭与恢复；未动真实映射、未读取 `config.json`、未发送邮件，探针资产已清理。

### 变更

- 版本号更新为 `0.4.1`；Python 核心的 `notify` / `wait_instruction` 参数与行为不变。
- `README.md`、`README.en.md` 的伴随插件章节改为设置页配置与 v0.4.1 行为说明（暂停开关、控制抑制、启动积压、窗口预算、运行时状态文件、新文案、隔离验收与卸载），并同步当前版本与测试数；插件自带 `README.md` 同步更新。

## [0.4.0] - 2027-01-02

### 新增

- 可选 DeepSeek Harness 伴随插件 `dsh-agent-notify`（仓库子目录 `dsh-agent-notify/`）：把已登记的项目显式映射到现有 DSH 会话后，每 5 秒检查核心的 `state.json` 与 `instructions.jsonl`，发现未领取指令且会话空闲时，唤醒会话去调用 `wait_instruction`。它不替代 MCP server、不创建会话、不发送邮件、不读取真实邮件配置。
- 插件默认关闭，采用 `id: agent-notify-wake` 的 profile 配置，可设置数据目录和多个项目映射；没有可用映射或映射冲突时不唤醒并记录警告。
- 唤醒行为：仅 `idle` 时尝试；同一批未领取指令最多 2 次，首次后至少冷却 30 秒，第二次距首次至少 120 秒；`resolveAgent` 失败、会话不可用或 `steer` 被拒绝也计入尝试。只把项目名与 `wait_instruction` 调用提示放入唤醒消息，不包含指令正文；尝试计数保存在进程内。
- 新增 19 项 Node 测试，使用模拟会话控制器和临时数据目录，覆盖配置/映射校验、未领取指令过滤、消息脱敏与不可变性、空闲限制、批次变化、失败日志、多项目隔离和插件生命周期。
- 在 Windows、时区 +09:00 使用 DSH 0.4.0-rc.2 完成隔离实测：临时数据目录、临时项目 `wake_v04_test` 与独立测试会话中，空闲会话收到唤醒并通过临时 MCP 连接调用 `wait_instruction` 成功领取、确认指令；未使用真实邮件配置、未发送邮件，验收后临时资产已清理。

### 变更

- 版本号更新为 `0.4.0`；Python 核心的 `notify` / `wait_instruction` 参数与行为不变，Python 测试仍为 165 项。
- `README.md`、`README.en.md` 增加伴随插件的安装、映射、行为、认证边界、限制与隔离验收说明，并同步当前版本与测试数；插件自带 `README.md` 扩充为独立使用说明。

## [0.3.1] - 2027-01-02

### 新增

- 本地 CLI `setup` 子命令：在交互式终端中逐步询问发信邮箱、隐藏输入的应用专用密码、收件人、数据目录和 SMTP 设置，生成或覆盖本地 `config.json`。未指定 `AGENT_NOTIFY_CONFIG` 时写入脚本同目录的 `config.json`。
- 向导在写入前对已有配置要求输入 `y` 或 `yes` 确认覆盖，其他输入取消且不改文件；覆盖会重写整份配置并把 `wake_command` 重置为 `[]`，不生成含密码的备份。
- 配置通过同目录临时文件加原子替换写入；写入失败或被中断时保留旧配置并清理临时文件。密码输入要求交互式终端，非 TTY 环境拒绝写入配置；常规输出与错误均不回显密码。
- 写入后复用 `doctor` 的 SMTP 登录探测，只登录后退出，不发送邮件。登录成功退出码为 `0`；认证或连接失败退出码为 `1`，配置保留并给出排查提示。
- 新增 11 项 `setup` 测试，覆盖默认/自定义字段、隐藏输入、覆盖确认与取消、非法输入重试、非交互终端拒绝、原子写入失败与中断时清理临时文件、SMTP 登录结果分类与脱敏、权限收紧失败容错；测试全部使用模拟 SMTP。

### 变更

- 版本号更新为 `0.3.1`；MCP 工具列表与参数保持不变。
- `README.md` 与 `README.en.md` 更新当前版本、安装配置说明、`setup` 行为、命令示例、测试数与已知限制；测试总数更新为 165 项。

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
