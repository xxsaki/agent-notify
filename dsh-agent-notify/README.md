# dsh-agent-notify

Agent Notify 的可选 DeepSeek Harness 伴随插件。它只做一件事：发现映射项目里有尚未被 `wait_instruction` 领取的指令时，唤醒对应的空闲会话去领取。

It is an optional DeepSeek Harness companion for Agent Notify. When an explicitly mapped session is idle and its project has an unclaimed instruction, it asks that session to call `wait_instruction`; it never reads mail configuration, sends mail, creates sessions, or consumes instructions.

## 环境与安装

- 需要 DeepSeek Harness 0.4.x；本机实测版本为 **0.4.0-rc.2**。它依赖 DSH 的插件包格式和 `sessionController` 接口，不保证适用于其他 DSH 版本或其他 MCP 客户端。
- 只需 Node 内置模块，没有第三方 npm 依赖，也不会启动常驻进程；代码随 DSH 的插件宿主加载。
- 先在仓库根目录按 `README.md` 配置好 Agent Notify 核心，并登记项目、准备一个现有的 DSH 会话；本插件不会创建会话。

在 DeepSeek Harness 的“插件”页面点击“添加插件”，选择本仓库的 `dsh-agent-notify` 子目录并完成安装。列表中出现“Agent Notify 会话唤醒”（包名 `dsh-agent-notify`）即成功，它默认关闭。

## 映射与启用

在目标会话的“更多操作”菜单里选择“复制 Session ID”，然后把这个条目合并进当前 profile 的 `cordis.patch.yml`（只写你自己的 profile，不要使用示例数据目录，也不要重复添加 `agent-notify-wake`）：

```yaml
- insert:
    - id: agent-notify-wake
      name: 'dsh-agent-notify'
      config:
        enabled: true
        dataDir: 'C:\Users\you\agent-notify-data'
        projects:
          'my-project': { sessionId: 'session-xxxxxxxx-xxxx-xxxx-xxxx-xxxxxxxxxxxx' }
```

- `dataDir` 必须是核心 Agent Notify 数据目录的绝对路径（`AGENT_NOTIFY_DATA_DIR`、配置里的 `data_dir`，或默认的 `~/agent-notify-data`），**不是**放 `config.json` 的目录。
- `projects` 的键是小写项目名，且必须已在核心登记；值是现有 DSH 会话 id。多个项目独立检查。
- 默认关闭；`enabled: false` 时不轮询。没有可用映射或映射冲突时不会唤醒任何人，并记录可见警告。
- 保存后在 DSH 中禁用再启用“Agent Notify 会话唤醒”，或重新加载 DSH。核心 MCP 连接器仍须保持可用，真正的领取由 `wait_instruction` 完成。

## 行为与限制

- 每 5 秒检查一次；只读取映射项目的 `<dataDir>/<project>/state.json` 与 `instructions.jsonl`，不读取 `config.json`、密码或邮件内容。
- 以核心的 `state.json` 为准：`seen_ids`、`consumed_ids` 或 `pending` 中的指令视为已领取；过期、非法的指令行忽略。插件不会领取、确认或改写指令与状态。
- 只唤醒状态为 `idle` 的映射会话，忙碌或暂停的会话下个周期再看，且不计尝试次数。
- 同一批未领取指令最多尝试 2 次：首次尝试后至少冷却 30 秒，第二次还须距首次至少 120 秒。无法解析会话、会话不可用或被 `steer` 拒绝都算一次尝试。尝试计数保存在进程内，插件重启或重载后重置。
- 不创建会话，不改写通知的 `state.json` 或 `instructions.jsonl`；真正的领取和确认仍由 `wait_instruction` 完成。
- 唤醒消息只包含项目名和 `wait_instruction` 调用提示，不包含指令正文；消息来源是 `user`。
- 这个插件不发送、接收或检查邮件，不调用 `notify`。关闭或删除它只停止唤醒，不影响 Agent Notify 的 MCP 工具与待处理指令。

## 本机验收

v0.4.0 在 Windows、时区 +09:00 使用 DSH **0.4.0-rc.2** 做了隔离实测：临时数据目录、临时登记项目 `wake_v04_test`、临时测试 MCP 连接器和单独创建的测试会话。指令 `instr-20270102-025132-263cd5` 写入后，自动唤醒在会话空闲时成功注入；测试会话通过临时 MCP 连接调用 `wait_instruction` 领取并确认该指令。没有使用真实邮件配置、没有发送邮件。验收后临时映射、测试连接、测试会话和临时数据已清理，插件保持默认关闭。

## 测试

在仓库根目录运行（使用 DSH 自带的 Node 也可以）：

```powershell
node --test dsh-agent-notify/tests/dsh_agent_notify.test.mjs
```

19 项 Node 测试使用临时数据目录和模拟会话控制器，不发送邮件、不干扰真实会话。覆盖配置校验、未领取指令读取、消息内容与不可变性、空闲判断、冷却与重试上限、批次变化、失败脱敏日志、多项目隔离和生命周期。
