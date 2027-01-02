# Agent Notify

[中文](README.md) | English

Agent Notify is a local MCP server with a small local collaboration CLI. When an AI agent finishes a task, gets blocked, fails, or needs a decision, it can notify a recipient by email. A supervisor can also write a local instruction for an agent project, and the agent can wait for and acknowledge it.

Current version: **0.10.0** (core; the companion plugin `dsh-muse-dispatch` has no code changes and stays at 0.9.0). It exposes two tools, which can be mounted through the MCP connector as before or, since v0.9.0, registered directly by the companion plugin `dsh-muse-dispatch` as DeepSeek Harness native tools (`notify` and `wait_instruction`):

- `notify` — send an email notification; optionally attach it to a registered project, archive it, and get a notification ID back.
- `wait_instruction` — claim the next instruction of a registered project (new collaboration flow: non-blocking with `timeout_seconds=0`) and acknowledge delivered instructions; blocking wait remains available (default 20 seconds).

Version 0.3.0 added the project registry, read-only inspection, the optional local wake command, and `doctor`; version 0.3.1 added the interactive `setup` configuration wizard; version 0.4.0 added the optional DeepSeek Harness companion plugin (then named `dsh-agent-notify`), which wakes a mapped idle session when its project has an unclaimed instruction; version 0.4.1 adds a settings page for the plugin (manual mappings, data directory, enable and pause switches) and wake suppression (control suppression, startup backlog, window budget, and a runtime state file); version 0.5.0 adds an email settings section to the plugin settings page (read and save the core `config.json` sender/recipient addresses, app password, and SMTP parameters, and send a test mail) plus a core `test-mail` subcommand; version 0.6.0 lowers the default wait of `wait_instruction` from 240 to 20 seconds (the 600-second cap and explicit `timeout_seconds` are unchanged; CLI `wait`, the `doctor` reminder, and the collaboration protocol are updated in sync, so an idle session can be woken by the companion plugin); version 0.7.0 renames the plugin to `dsh-muse-dispatch` (display name “Muse派活 / Muse Dispatch”, positioned as the plugin through which Muse dispatches work to DSH; it does not replace the core Agent Notify and other MCP clients do not need it), aligns the core and plugin versions to 0.7.0, and adds the core `migrate-dsh-plugin` subcommand to migrate the old profile dependency, bundle, override entry, and runtime state directory; version 0.8.0 changes the collaboration flow to “stop after `notify`, do not wait or keep waiting; new instructions are delivered when `dsh-muse-dispatch` wakes the session, which then claims the instruction body with `wait_instruction` (`timeout_seconds=0`) without blocking”, syncing the protocol template, wake/backlog texts, tool description, `doctor` reminder, and documentation, and aligning core and plugin to 0.8.0 (the blocking wait and 20-second default of `wait_instruction` remain for manual/compatibility use); version 0.9.0 adds native tool registration to the companion plugin (`nativeTools`): the plugin registers `notify` and `wait_instruction` as DeepSeek Harness native tools directly, so no manually added MCP connector is needed; the plugin Config defaults `nativeTools: false` to keep upgrade behavior unchanged, while the new-install `cordis.patch.yml` template defaults `nativeTools: true` (the wake monitor still needs a data directory and explicit enablement); core and plugin are aligned to 0.9.0; version 0.9.1 is a core fix (the companion plugin has no code changes and stays at 0.9.0): when `wait_instruction` reads instructions it verifies the SHA-256 of the already-read prefix (`instructions_prefix_sha256` in `state.json`), and when the file is rewritten with a new instruction inserted, rewritten with the same length, or shrinks, it rewinds the offset to zero, rescans from the start, and logs a warning, so a stale byte offset no longer swallows a new instruction or misreports a bad line (see “Tool: `wait_instruction`” below); version 0.10.0 replaces byte offsets with a full-file scan: `state.json` becomes v2 (`instructions_scan_version=2`, `consumed_ids` with `consumed_expires`, and `warned_bad_lines`; `instructions_offset`, `instructions_prefix_sha256`, and `seen_ids` are removed), consumed IDs are pruned by expiry with the 1000-entry cap removed, legacy state is migrated into consumed IDs, and bad lines warn only once by content hash (core 0.10.0; the companion plugin has no code changes and stays at 0.9.0). The current version sends mail only through the email channel. The `notify` parameters stay channel-agnostic so ntfy, webhooks, or other channels can be added later without changing them.

## Use cases

- Report completion, test results, or commit hashes to a project lead.
- Report why work is blocked or failed, with risks and a suggested next step.
- Ask a question by email instead of silently stalling.
- Share one installation among several projects, separated by project identifiers.
- Close the loop: a supervisor writes an instruction with `instruct`, the agent claims it with `wait_instruction` (`timeout_seconds=0`), reports back with `notify` and stops; the next instruction arrives when the wake plugin wakes the session.
- Built for Muse app dispatching work to DSH: Muse receives DSH completion, blocked, or question notices in its dedicated mailbox; long-term memory, scheduled tasks, and mobile access let the supervisor review and dispatch away from the computer while DSH runs locally. The advantage is a closed loop that does not need someone sitting at the machine, with notices landing in the supervisor's familiar mailbox.
- For one-way email notices only (no DSH execution or back-and-forth collaboration), `notify` / `wait_instruction` alone suffice; the companion plugin and waking are not needed.

## Requirements

- Python 3.10 or newer. Check `python --version` or `py --version`. Verified with `python` 3.12.4 and `py` 3.14.0.
- Python standard library only; no third-party packages.
- The MCP server starts on demand and is not a daemon. CLI commands are short-lived processes.
- Uses standard-library file locking available on Windows, macOS, and Linux. Concurrent registry reads/writes have been exercised on Windows.

## Install and configure

### 1. Get the project

```powershell
git clone https://github.com/xxsaki/agent-notify.git
cd agent-notify
```

### 2. Create your local config

#### Recommended: interactive setup

Run this in an interactive terminal:

```powershell
python agent_notify.py setup
```

The wizard prompts for: sender address (also used as `username` and `from`), app password (hidden input), recipient addresses (separated by ASCII commas), data directory (Enter uses `~/agent-notify-data`), SMTP host (Enter uses `smtp.gmail.com`), SMTP port (Enter uses `465`), and security mode (`ssl` / `starttls` / `none`, Enter uses `ssl`).

After writing the config, it runs the same kind of SMTP login check as `doctor`: log in and quit without sending mail (Gmail still counts this as a real login). It exits `0` if the check passes. On authentication or connection failure it exits `1` but keeps the config, so you can correct the problem and rerun `setup` or edit `config.json`. Normal output and errors never echo the app password.

- If a config file already exists, the wizard asks before overwriting. Only `y` or `yes` continues; anything else, including Enter, cancels without changing the file. Overwriting rewrites the whole config, resets `wake_command` to `[]`, and creates no backup containing the password.
- The write uses a temporary file in the same directory and an atomic replace; a failed write leaves the old config intact. Password entry requires an interactive terminal. If stdin is not a TTY (for example, because another program owns it), the wizard refuses to write the config so the password is not echoed visibly.
- Config lookup still follows `AGENT_NOTIFY_CONFIG`, falling back to `config.json` next to the script. `setup` is a CLI-only subcommand: it does not appear in the MCP tool list and does not change tool parameters.

#### Manual configuration

The repository contains only a placeholder. Keep the real config local and never commit it:

```powershell
Copy-Item config.example.json config.json
```

On macOS/Linux use `cp config.example.json config.json` instead. Edit `config.json`:

| Field | Required | Description |
| --- | --- | --- |
| `channel` | yes | Channel name; must be `email` in 0.4.0 |
| `smtp_host` | yes | SMTP server, e.g. `smtp.gmail.com` |
| `smtp_port` | yes | SMTP port, integer 1–65535 |
| `smtp_security` | yes | `ssl`, `starttls`, or `none` |
| `username` | yes | SMTP login account |
| `password` | yes | SMTP password or app password |
| `from` | yes | Sender address |
| `to` | yes | Non-empty array of recipient addresses |
| `data_dir` | no | Registry, archives, state, and instructions directory; defaults to `~/agent-notify-data` |
| `wake_command` | no | Local wake command as an argument array; omitted, `null`, or `[]` disables it |

All SMTP fields are required. Even `smtp_security: "none"` still logs in with `username` and `password`; `none` transmits credentials unencrypted, so use it only in trusted local tests, never with Gmail or public servers.

`config.example.json` uses `data_dir: "../agent-notify-data"` (outside the repo), and `wake_command: []` (disabled). Leave `wake_command` empty unless you intentionally configure it.

Config lookup order:

1. `AGENT_NOTIFY_CONFIG` when it names a non-empty path. A relative path resolves against the script directory.
2. Otherwise `config.json` next to `agent_notify.py`.

Paths do not depend on the starting working directory. `notify-failures.log` is written next to the config file actually read. A missing, malformed, or incomplete config produces a readable error naming the problem field; mail is not sent and no stack trace is returned to the caller.

Data directory resolution:

1. `AGENT_NOTIFY_DATA_DIR` when set; relative paths resolve against the current directory, and `~` expands.
2. Otherwise `data_dir` in the config; relative paths resolve against the config directory, and `~` expands.
3. Otherwise `~/agent-notify-data`.

Project management, instructions, and waiting do not send mail and do not require valid SMTP fields. A missing config means the default data directory and wake disabled. If the config exists but contains invalid JSON: when `AGENT_NOTIFY_DATA_DIR` supplies the data directory, `instruct` still writes the instruction, warns on stderr, and skips wake; without that environment variable, management/wait/instruct return a config error rather than guessing a directory. If the config parses but SMTP fields or `wake_command` are invalid, `instruct` still writes the instruction, warns on stderr, and skips wake; mail tools and `doctor` report the config error.

### 3. Gmail app password

Your normal Gmail password does not work for SMTP login. Use an app password:

1. Enable 2-Step Verification for the Google account.
2. Open <https://myaccount.google.com/apppasswords> and re-verify if prompted.
3. Create an app password, for example named `Agent Notify`.
4. Copy the 16-character password, remove spaces, and place it in `config.json` as `password`. Google shows it once. Store it only in the local config — never in chat, the repo, or a notification.
5. Gmail SMTP: `smtp_host` `smtp.gmail.com`, `smtp_port` `465`, `smtp_security` `ssl`; port `587` with `starttls` is also supported. `username` and `from` are the Gmail address.

If no app-password entry exists, check 2-Step Verification and Google Workspace admin policies. Version 0.4.0 does not support OAuth sending; use a provider that permits SMTP app passwords instead. Revoke unused app passwords on the same account page.

### 4. Other mail providers

Fill `smtp_host`, `smtp_port`, `smtp_security`, `username`, `password`, and `from` from the provider's documentation. Some providers require an app password or SMTP authorization code. Multiple recipients go in `to`:

```json
"to": ["first@example.com", "second@example.com"]
```

## Project registration and local collaboration

Project identifiers (`project`) must match `^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$`: 1–64 lowercase letters, digits, `_`, or `-`, starting and ending with a letter or digit.

```text
<data_dir>/
  projects.json          # project registry, created by CLI or first registry write
  .projects.lock         # registry writer lock
  <project>/
    log.md               # notification, instruction, and warning archive
    state.json           # instruction, pending, and rate-limit state
    .state.lock          # project state lock
    .waiter.lock         # waiter lock
    instructions.jsonl   # instruction file
```

`register`/`unregister` manage `projects.json`. A corrupt registry is reported and preserved, never silently replaced.

### Legacy directories and backfill

If the data directory contains old project directories (`<data_dir>/<valid-slug>/`) but has no `projects.json`, the first operation that needs a registry write (for example `register`, `notify` with `project`, `wait_instruction`, or `instruct`) scans those directories and registers them once with the path unbound. Read-only `list`, `status`, and `doctor` do not trigger backfill and create no registry or lock file.

Once `projects.json` exists, projects are never inferred from directories again. After `unregister`, leftover data is not re-registered automatically. A tool call naming an unregistered project fails and suggests running `register`.

### CLI commands and exit codes

Run from the project directory, using `python` or `py` according to your installation:

```powershell
python agent_notify.py --help
```

With no subcommand, the script starts the MCP stdio server. With a subcommand it runs the local management CLI:

| Exit code | Meaning |
| --- | --- |
| `0` | Success, including an empty listing, and an `instruct` whose instruction was written even if wake failed with a warning |
| `1` | Business failure: config/data/lock error, unregistered project, send failure, validation error, doctor failure, etc. |
| `2` | Usage error from argparse: missing/unknown arguments, wrong types, out-of-range option values |

Normal results go to stdout; warnings and errors go to stderr. `--help` and subcommand help print help, exit 0, and do not start a server. `list`, `status`, and `doctor` emit human-readable text, not JSON.

Examples:

```powershell
# Generate or overwrite the local config interactively (hidden password; login check only, no mail)
python agent_notify.py setup

# Send one real test email (writes no state, log, or rate-limit record)
python agent_notify.py test-mail

# Migrate the old dsh-agent-notify profile entry to dsh-muse-dispatch (dry run by default; add --apply to write)
python agent_notify.py migrate-dsh-plugin --profile desktop
python agent_notify.py migrate-dsh-plugin --profile desktop --apply

# Register with an optional project directory (appends protocol text to AGENTS.md there)
python agent_notify.py register my-project --path C:\work\my-project

# Register without binding a directory
python agent_notify.py register my-project

# Read-only inspection
python agent_notify.py list
python agent_notify.py status
python agent_notify.py status my-project

# Write an instruction to a registered project
python agent_notify.py instruct my-project --text "Run the tests first." --type instruction --reply-to 20270101-193000-a1b2c3
python agent_notify.py instruct my-project --text-file C:\notes\instruction.txt --expires-hours 24

# CLI equivalent of the notify tool
python agent_notify.py notify --project my-project --task "Tests" --status done --summary "All tests passed" --details "165 tests"

# Claim / acknowledge; stdout is the same compact JSON as the MCP tool text
python agent_notify.py wait my-project --timeout 0          # non-blocking claim for the new flow
python agent_notify.py wait my-project --timeout 0 --ack-id instr-20270101-193000-a1b2c3
# Blocking wait (manual/compatibility use): waits 20 seconds by default
python agent_notify.py wait my-project                      # waits 20 seconds by default
python agent_notify.py wait my-project --timeout 30

# Read-only self-check; --no-network skips the SMTP login probe
python agent_notify.py doctor --no-network
python agent_notify.py doctor

# Remove from the registry; keep all <data_dir>/<project>/ data
python agent_notify.py unregister my-project
```

### `register` and the collaboration protocol

`register` is idempotent:

- Re-registering an existing project does not reset its bound path or registration time.
- Re-running with `--path DIR` fills in a previously unbound path. A different path for an already bound project is rejected.
- If the bound directory's `AGENTS.md` lacks the start marker `<!-- agent-notify:protocol v1 -->`, a Chinese collaboration protocol block is appended, ending with `<!-- /agent-notify:protocol v1 -->`. Existing content is preserved. If the start marker is already present, nothing is appended. An `AGENTS.md` that is not valid UTF-8, an unwritable file, or a non-existent/not-directory `--path` returns an error.
- Errors explain whether project data, `instructions.jsonl`, or `AGENTS.md` may already have been written and whether retrying is safe (it is).
- `unregister` removes only the registry entry. It deletes no project data, instructions, logs, or `AGENTS.md` content.

The appended protocol tells the project's agent to check for preset instructions at session start with `wait_instruction` (`timeout_seconds=0`); when a task is done, stuck, failed, or there is a question, call `notify` with the project identifier and then stop — do not call `wait_instruction` to wait, and do not keep waiting or polling; when a wake-up message or `instruction` arrives, call `wait_instruction` (`timeout_seconds=0`) to claim the instruction body without blocking and execute it, then call `wait_instruction` again (`timeout_seconds=0`, `ack_id` set to the executed instruction ID) to acknowledge, call `notify`, and stop again; `wait_user`/`stop` stop immediately without ack; execute each instruction once; if no wake-up arrives, stay stopped without polling; not commit/push/create remotes without explicit approval, not read `config.json`, and not put secrets in notifications. It is guidance only; agents and project rules still determine actual behavior, so review it for your project. An existing project's `AGENTS.md` snippet is not rewritten automatically (a present start marker is skipped); projects registered before v0.8.0 need the old snippet (containing “wait for guidance after notify” / “continue waiting at most 2 times”) replaced manually, or the old snippet removed and `register` run again.

### Optional local wake command

`config.json` may contain a non-empty array of strings:

```json
"wake_command": ["python", "C:\\tools\\wake_agent.py", "--project", "my-project"]
```

- Omitted, `null`, or `[]` disables it. A non-empty array has at most 32 items, each at most 1000 characters; the first must be non-empty and later items may be empty strings.
- Only a successful CLI `instruct` write runs it, once. It never runs from MCP `notify` or `wait_instruction`, and never at server startup.
- The child inherits the `instruct` process environment and its working directory. Its stdout and stderr go to `DEVNULL`, so it neither pollutes stdout nor gets echoed.
- The wait limit is 15 seconds. Failure to start, nonzero exit, or timeout only prints a stderr warning; the instruction remains written and `instruct` exits 0. A timed-out child is terminated; directly spawned descendants are not guaranteed to be terminated.

> **Security: `wake_command` runs an arbitrary local command, not just a notification script.** Configure only commands and arguments you trust. Do not echo secrets or insert untrusted input. It is triggered only when you explicitly write an instruction locally, not by remote mail or MCP clients.

### `list`, `status`, and `doctor`

- `list` is read-only: bound path, registration time, pending total, and latest notification outcome per project. An empty or missing registry prints `尚无已登记项目。` (no projects) and exits 0 without creating files. A notification without a recorded outcome is shown as unknown.
- `status [project]` shows a summary for all projects, or detailed state for one: waiting instructions, pending unacknowledged IDs, total pending, waiters, latest notification, and the five newest log entries (time, title, first summary truncated if needed). A corrupt state/log for one project produces an error only in that project's row/detail; other projects still show. Its waiter check creates no lock file and does not interrupt a waiter. A named unregistered project is an error.
- `doctor` is read-only and checks the Python version, config, SMTP login, data directory, registry, and version/tool definitions, plus a client timeout reminder. By default it performs a real SMTP login and quits without sending a message (still a real Gmail login); `--no-network` skips it. It creates no data directory, lock, or registry. A missing data directory is reported as a failure with a hint to run `register` or start the MCP server once.

### `instruct` rules

- `--text` and `--text-file` are mutually exclusive. `--text-file` reads UTF-8 (a BOM is accepted and removed) and preserves newlines.
- The text is stored as given; `strip()` is used only to reject empty/whitespace-only input. More than 4000 characters is rejected, not truncated. Split long instructions.
- `--type`: `instruction` (default), `wait_user`, or `stop`. `--expires-hours`: integer 1–8760, default 24. `--reply-to` is an optional non-empty string stored and returned verbatim without business validation.
- The server generates IDs as `instr-YYYYMMDD-HHMMSS-<6 hex chars>` under the project lock and checks existing IDs to avoid collisions. It appends to `instructions.jsonl`, adding a separating newline first if the existing file lacks one; existing content is kept.
- Unregistered projects fail without creating project data, lock files, or instructions.

## Mounting in an MCP client

Any stdio MCP client can start the script. A typical config (field names vary):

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

If `python` is not available, verify `py --version` and use `py` as `command`. If config is not next to the script, set `AGENT_NOTIFY_CONFIG` to its absolute path in the client's environment; `AGENT_NOTIFY_DATA_DIR` overrides the data directory.

In DeepSeek Harness: open Plugins → Connectors → Add MCP server, choose local command, and fill in:

```text
Name: agent-notify
Command: python
Arguments: C:\path\to\agent-notify\agent_notify.py
Environment variables: (empty unless overriding config/data paths)
Working directory: (empty)
```

Confirm the prompt to run the local command, then use the connection test. It should report two tools; new or refreshed sessions should list `mcp__agent-notify__notify` and `mcp__agent-notify__wait_instruction`. After editing `agent_notify.py`, disable and re-enable the connector so the old process is replaced.

### Native tool registration (v0.9.0)

Since v0.9.0, the companion plugin `dsh-muse-dispatch`, when configured with `nativeTools: true`, registers `notify` and `wait_instruction` as DSH native tools through the DSH `tools` service (the tool manifest lives in `dsh-muse-dispatch/native-tools.json`, and the implementation calls the core CLI with the same parameters and returned text as the MCP tools). The session then sees `notify` and `wait_instruction` directly and no longer needs a manually added `agent-notify` MCP connector; other MCP clients still need to mount the core MCP server as described in the previous section.

- **Enabled by default for new installs**: the plugin package's `cordis.patch.yml` template sets `nativeTools: true`, so the native tools are registered as soon as the plugin is installed (the plugin's wake monitor stays disabled by default and needs a data directory and explicit enablement on the settings page). Native tool registration is controlled by `nativeTools`, independent of the wake monitor's enable/pause switches.
- **Unchanged by default for upgrades**: the plugin config schema defaults `nativeTools` to `false`; existing users keep the v0.8.0 behavior after upgrading. To enable it, add `nativeTools: true` to the `config` of the `muse-dispatch` override entry in the profile's `cordis.patch.yml` (or save once from the settings page and then edit that override entry); it takes effect after saving and reloading the plugin.
- **Coexisting with the MCP connector**: if the `agent-notify` MCP connector is still present, sessions see both `mcp__agent-notify__notify` / `mcp__agent-notify__wait_instruction` and the native `notify` / `wait_instruction`. Both call the same core and share the same data directory and state, but the duplicate tools consume prompt space and may cause repeated calls; after registering, the plugin checks `mcp__agent-notify__notify` when possible and logs the warning `检测到 agent-notify MCP 连接器仍在提供同名工具；建议停用它以免重复。` Choose one: disable the MCP connector once the native tools are enabled.
- **Visibility**: native tools are visible only to DSH host sessions that load this plugin with `nativeTools` on; they are not MCP tools and do not appear in other MCP clients.
- **Timeouts and cancellation**: native `notify` has a hard timeout of 120 seconds; native `wait_instruction` declares a timeout of 610 seconds (`timeout_seconds` cap 600 seconds + 10 seconds margin), `timeout_seconds` still defaults to 20 seconds, `0` claims without waiting, and values above 600 are clamped to 600. Call cancellation (`exec.signal`) or plugin unload/disable terminates the running core child process.
- **Compatibility**: requires a compatible `tools` service and `@deepseek-ai/dsh-tools` `defineTool` from DSH (verified on 0.4.0-rc.2 here); when missing or incompatible, the plugin logs the warning `nativeTools 已开启，但当前 DSH 版本不提供兼容的 tools API；原生工具未注册。` and degrades gracefully while the rest (waking, settings page) keeps working.

### Client tool-call timeout

The new collaboration flow (v0.8.0) does not wait: after a wake-up, pass `timeout_seconds=0` to claim without blocking; it returns an instruction or `{"status":"timeout"}` immediately and never triggers a client timeout. `wait_instruction` still supports blocking waits: 20 seconds by default and up to 600. DeepSeek Harness defaults to 60,000 ms per tool call, so the default 20-second wait fits inside it. Only when passing a longer explicit `timeout_seconds` (for example 240 or 600 seconds) do you need to set the per-server tool-call timeout above 600 seconds, for example `660000` ms, in the `agent-notify` entry of the profile's `cordis.patch.yml`:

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
        toolCallTimeoutMs: 660000
```

If the server already exists from the UI, add only `toolCallTimeoutMs` to its `config` (needed only for explicit long waits); do not add a duplicate. Save, then disable and re-enable the connector. Other clients use different setting names. If a client hard-caps calls at 60 seconds and cannot be changed, the default 20 seconds still works; explicit `timeout_seconds` values should stay within that limit.

## Optional companion plugin: wake an idle DSH session

`dsh-muse-dispatch` (display name “Muse Dispatch”, renamed from `dsh-agent-notify` in v0.7.0) is an optional DeepSeek Harness plugin added in v0.4.0 and completed in v0.4.1 and v0.5.0. It covers one cold-start gap: an instruction has been written to a project, but the DSH session that owns the project is idle and nobody calls `wait_instruction`. When the plugin sees an unclaimed instruction for a mapped project, it asks the mapped idle session to claim it; a pause switch, control suppression, startup backlog, and a window budget keep it from becoming a nuisance. Since v0.5.0 the same settings page can also read and save the core `config.json` mail settings and send a test mail. Since v0.8.0 the wake message tells the session to claim the instruction body with `wait_instruction` (`timeout_seconds=0`) without blocking and to call `notify` and stop after execution, instead of waiting inside the session for the next instruction. It is intended for Muse dispatching work to DSH: Muse receives notifications in its dedicated mailbox and dispatches instructions, and DSH executes them locally; it does not replace the core Agent Notify, and users of other MCP clients do not need it.

This is a DSH companion plugin, not another MCP server, and it does not replace the core server described above. Since v0.9.0 it can also register the `notify` and `wait_instruction` native tools directly inside DSH (`nativeTools`), so once enabled you no longer need to add the MCP connector manually; other MCP clients still need the core MCP server. Users of other MCP clients, or anyone who does not need automatic waking, can skip it entirely. The plugin is disabled by default (wake monitor); the new-install template enables `nativeTools` by default.

Requirements:

- DeepSeek Harness 0.4.x; this host's acceptance run used **0.4.0-rc.2**. It depends on the DSH plugin bundle format and the `sessionController` service, so other DSH versions and other MCP clients are not guaranteed to work.
- A project registered with core Agent Notify and an existing DSH session that can receive a message. The plugin never creates a session.
- At runtime it uses only Node built-ins and the DSH-provided `@deepseek-ai/schemastery` (supplied by the DSH host; no third-party npm dependencies to install); with native tools enabled it also uses the DSH-provided `@deepseek-ai/dsh-tools` and `tools` service (both supplied by the DSH host and declared as `peerDependencies`).

### 1. Install the plugin

1. Clone and configure core Agent Notify as described above. The plugin lives in the repository's `dsh-muse-dispatch` subdirectory.
2. Open DeepSeek Harness → Plugins → Add plugin, choose the local directory `agent-notify\dsh-muse-dispatch`, and finish installation. The exact local-install entry may differ between DSH versions; the version's own local-plugin installation method is also fine.
3. The installed list should show “Muse Dispatch” (package `dsh-muse-dispatch`). The wake monitor starts disabled; the new-install template sets `nativeTools: true`, so native tools are registered right after install (see “Native tool registration” above).
4. To upgrade from the old `dsh-agent-notify` (v0.5.0 and earlier), follow the upgrade steps below.

#### Upgrading from the old `dsh-agent-notify` (v0.7.0)

Because a plugin named `dsh-agent-notify` already exists on the marketplace, this plugin is renamed `dsh-muse-dispatch`; the old directory is not kept as a shim, so upgrading requires renaming the dependency, bundle, and override entry in the profile. Recommended order:

1. Run `git pull` to get the v0.7.0 repository.
2. On the DSH Plugins page, uninstall the old plugin (if installed), then Add plugin and choose the new directory `agent-notify\dsh-muse-dispatch` and finish installation.
3. Run the migration command (dry run by default, writes nothing; add `--apply` to write, and each written file is backed up first as `package.json.bak-<timestamp>` and `cordis.patch.yml.bak-<timestamp>`):

   ```powershell
   python agent_notify.py migrate-dsh-plugin --profile desktop            # dry run
   python agent_notify.py migrate-dsh-plugin --profile desktop --apply    # write
   ```

   Use `--dsh-home` to point at another DSH home, or the environment variables `DSH_PROFILE` / `DSH_HOME` (defaults: desktop and `~/.dsh`). The migration renames `dependencies.dsh-agent-notify` to `dsh-muse-dispatch` in the profile `package.json` (and when the `link:` target points at the old directory name and the new directory exists, repoints it at the new directory), and renames the old package name in `dsh.profile.bundles`; in `cordis.patch.yml` it rewrites the old override entry `- id: agent-notify-wake` / `name: 'dsh-agent-notify'` to `- id: muse-dispatch` / `name: 'dsh-muse-dispatch'` while keeping the `config` block intact (enable state, data directory, and project mappings unchanged). If the new plugin has already written a default override entry `- id: muse-dispatch`, the migration merges the old entry into the new one and removes the old entry, keeping the old `config` as the source of truth so no duplicate row remains. If the `insert` list of `cordis.patch.yml` hand-writes the old or new plugin row id, or `$DSH_HOME/cordis.patch.yml` mentions the old or new plugin identifier, the migration aborts and asks for manual handling instead of silently leaving a duplicate row. It never reads or modifies the real `config.json`, and its output contains no session IDs.
4. Copy the old runtime state `<dataDir>/.dsh-agent-notify/wake-state.json` to `<dataDir>/.dsh-muse-dispatch/wake-state.json`: with `--apply`, if the new path does not exist it is copied automatically and the old file is kept as a backup; if the new path already exists with different content the copy is skipped with a notice. Afterwards the plugin only reads and writes the new path.
5. Restart or refresh DSH and open the “Muse Dispatch” settings page to confirm the old mappings are still there. Once confirmed, you may delete the old directory `dsh-agent-notify\` and the old state directory `.dsh-agent-notify\`; the old directory is not kept as a compatibility shim and the old package name is not accepted.

### 2. Configure on the plugin settings page (v0.4.1 / v0.5.0)

Open “Muse Dispatch” on the Plugins page and click **Configure** on its settings page to finish all configuration without editing `cordis.patch.yml` by hand:

![Muse Dispatch settings page: wake switches, data directory, project ↔ session mappings, add-mapping form, and registered projects](dsh-muse-dispatch/assets/settings-page.png)

- **Enable switch**: off by default; when off the plugin does not read the data directory, does not poll, and performs no wakes. A valid data directory is required before enabling.
- **Pause switch**: independent of the enable switch. While paused the plugin does not poll, wake, count attempts, or write its state file; resuming from pause (pause on → off) clears the runtime wake state (control suppression, startup backlog, and window budget) as the manual recovery path. Turning the enable switch off does not change the pause state.
- **Data directory**: absolute path to the **core** Agent Notify data directory (`AGENT_NOTIFY_DATA_DIR`, the config's `data_dir`, or the default `~/agent-notify-data`), **not** the directory containing `config.json`. The page only reads registered project names from `<dataDir>/projects.json`.
- **Project ↔ session mappings**: a project name can be picked from the Registered projects list or typed by hand (lowercase letters, digits, underscore, or hyphen, 1–64 characters, starting and ending with a letter or digit; an unregistered name shows a hint but does not block saving and takes effect once registered). A session can be chosen from the current DSH session list (showing title and Session ID) or pasted as a Session ID (non-empty, at most 512 characters, no control characters). One session can map to only one project: saving rejects a session already used by another project; adding the same project name again is rejected too, edit existing entries with Edit, and deleting asks for confirmation.
- **Saving applies immediately**: changes to the switches, data directory, and mappings are applied to the running plugin without disabling/re-enabling it or reloading DSH; a rejected save (such as a revision conflict) is shown on the page.
- DSH stores the settings in the current profile's Cordis patch as an override entry `- id: muse-dispatch` (`name: 'dsh-muse-dispatch'`). A hand-written `- insert:` entry with the same id duplicates the default row shipped by the plugin bundle: the settings page can display it, but saving is refused by DSH (`settings/rejected ... is overridden by a home patch or command-line overlay`); change it to an override entry. Hand-written override entries (`enabled`, `paused`, `nativeTools`, `dataDir`, `projects`) still work, but the settings page is recommended. Old `agent-notify-wake` / `dsh-agent-notify` override entries are migrated with `migrate-dsh-plugin` (see above).
- Keys in `projects` are lowercase project names that must be registered in core; values are existing DSH session IDs. Multiple projects are evaluated independently. With no usable mapping or with conflicting mappings the plugin wakes nobody and logs a visible warning.
- Keep the core tools working: use the v0.9.0 native tools (`nativeTools: true`) or keep the core MCP connector; the actual claim still comes from `wait_instruction` (`timeout_seconds=0`, non-blocking).

#### Email settings (v0.5.0)

The settings page adds an “邮件通知（核心 config.json）” (email notifications, core config.json) section for the core Agent Notify mail channel; the wake monitor itself still never reads `config.json`:

- **Sender address**: maps to `username` in `config.json` and doubles as the SMTP user name. The page warns that if it differs from the existing `from`, saving changes `username` to the sender address (otherwise SMTP login fails).
- **Recipients**: maps to `to`; multiple addresses are allowed (separated by ASCII comma, Chinese comma, semicolon, or newline). At least one is required and malformed addresses are rejected.
- **SMTP app password**: maps to `password`, written only to the core `config.json`. The page only shows whether one is set (`passwordSet`) and never echoes it; leave blank while set to keep it unchanged, and it is required when none is set. The password never appears in HTTP responses, error messages, child-process arguments, or environment variables.
- **Save email settings**: validates that the existing `config.json` parses and that new values are valid; unknown keys in the file are preserved and only form fields change; an unparseable file or invalid values are refused without overwriting. Saves take effect for the next notification immediately (core reads `config.json` on every send). A mismatch between the core `data_dir` and the plugin data directory is only a notice and is not changed.
- **Send test mail**: calls the core `test-mail` to really send one test email (subject `[question] Agent Notify 邮箱配置测试`, body explaining use cases and advantages) without writing project state, logs, rate-limit records, or the data directory; failures return a scrubbed error.
- **Advanced settings**: SMTP server, port, and security (Gmail defaults: `smtp.gmail.com` / 465 / `ssl`; `starttls` and `none` are also available); core config file path (`coreConfigPath`, empty means auto-detect `config.json` one level above the plugin directory) and Python interpreter (`pythonPath`, empty means `python`). Path settings are stored in this plugin's configuration, and saving reloads the email settings.
- **API and security**: `/muse-dispatch/email` (GET safe view / POST save) and `/muse-dispatch/email/test` (POST test mail) require same-origin, `Content-Type: application/json`, and a request-body size limit, and keep DSH webServer authentication. Saving and test sending were verified in the DSH desktop GUI (Electron POST compatibility).
- **Use cases and advantages**: Agent Notify is built for Muse app dispatching work to DSH, with Muse receiving notices in its dedicated mailbox; long-term memory, scheduled tasks, and mobile access let the supervisor review and dispatch away from the computer while DSH runs locally. Compared with editing JSON by hand, the page offers a single source of truth, a write-only app password, preservation of unknown keys, refusal to overwrite a corrupt file, test sending that does not pollute state or logs, and failure scrubbing verified in isolation. Users who only need one-way notices do not need the companion plugin or waking.

### 3. Behavior and boundaries

- Every 5 seconds the plugin reads the mapped projects' `<dataDir>/<project>/state.json` and `instructions.jsonl`, plus its own runtime state file `<dataDir>/.dsh-muse-dispatch/wake-state.json`; wake checks do not read `config.json`, passwords, or mail content (only the email section of the settings page and test sending read/write the core `config.json`, on user action).
- Core state decides what is claimed: IDs in `consumed_ids` or `pending` are treated as claimed; expired and invalid instruction lines are ignored. The plugin never claims, acknowledges, or rewrites instructions, state, or the registry.
- Only unclaimed, unexpired instructions with `type` `instruction` are wake candidates; `stop` and `wait_user` never trigger wakes themselves.
- **Control suppression**: once a `stop` or `wait_user` is claimed by core (its id appears in `consumed_ids`), the plugin records that control and does not wake, hint, or charge the budget until a later normal instruction (`instruction` with a larger line number, whether claimed or expired) appears. The suppression record is persisted in the runtime state file across plugin restarts/reloads.
- **Startup backlog**: on the first successful evaluation of a project after the plugin starts or reloads, if unclaimed normal instructions already exist and the runtime state has no backlog record for that project, those instructions are recorded as startup backlog. The plugin then submits at most one startup hint to an idle session (telling it to ask the user and wait for confirmation first, without executing directly; after the user confirms, claim with `wait_instruction` (`timeout_seconds=0`)); the hint counts toward the window budget and retry pacing, and after one successful hint no further wake or hint happens until every backlog instruction has been claimed; normal instructions arriving later wake normally. The backlog decision is made once on that first successful evaluation and persisted.
- **Window budget**: each project gets at most 3 wake or startup-hint attempts in any sliding 10-minute window (including failures; busy sessions are neither counted nor charged). Budget timestamps are persisted across plugin restarts/reloads. The same batch of unclaimed instructions still has the in-process cap of 2 attempts: at least a 30-second cooldown after the first, and the second must be at least 120 seconds after the first; resolve failures, unavailable sessions, and a rejected `steer` all count as attempts.
- Only sessions whose status is `idle` are woken; busy or paused sessions are skipped and do not consume an attempt.
- The runtime state file `<dataDir>/.dsh-muse-dispatch/wake-state.json` is written atomically (temporary file in the same directory + fsync + rename). A missing file means empty state; a corrupt or unreadable file makes the plugin fail closed: it pauses all automatic waking, does not overwrite the file, and logs a rate-limited warning (at most once per 60 seconds) until the file is repaired or deleted. While paused the plugin neither reads nor writes this file (except clearing it on resume).
- The wake message contains only the project name and a pointer to `wait_instruction`, never the instruction body; `source.kind` is `user`. The normal wake text is `[Agent Notify] <project> 有新指令，请用 wait_instruction（timeout_seconds=0）领取执行；执行完用 notify 回报后停下，不要等待。`; the startup backlog hint text is `[Agent Notify] <project> 启动时检测到 <n> 条未领取指令，请先提示用户并等待确认，不要直接执行；用户确认后用 wait_instruction（timeout_seconds=0）领取。` The wake message itself carries no instruction body and does not require the session to block; sessions that receive no wake stay stopped without polling.
- The wake monitor sends no email, does not call `notify`, create sessions, or acknowledge instructions; only when the user clicks “Send test mail” on the settings page does the plugin call the core `test-mail` to really send one test email. Disabling or removing it only stops waking; core MCP tools and pending instructions remain.
- It is not a general-purpose background scheduler. It runs inside DSH and does not serve other MCP clients.

### 4. Local acceptance and removal

The v0.4.0 acceptance run on Windows (+09:00) used DSH **0.4.0-rc.2** with an isolated temporary data directory, temporary registered project `wake_v04_test`, temporary test MCP connector, and a separate test session. After instruction `instr-20270102-025132-263cd5` was written, automatic wake was injected once the session was idle; the test session claimed and acknowledged it through the temporary MCP connector with `wait_instruction`. No real mail configuration was used and no mail was sent. Temporary mappings, test connector, test session, and temporary data were removed afterward; the plugin remains disabled by default.

The v0.4.1 acceptance run used the same Windows, +09:00, and DSH **0.4.0-rc.2** environment: the settings page added, edited, and deleted the data directory, enable/pause switches, and project↔session mappings, rejected conflicts and invalid input, and applied saves immediately; while paused the plugin did not poll, wake, or write its state file, and resuming cleared control suppression, startup backlog, and the window budget; a claimed `stop`/`wait_user` suppressed later wakes and a new `instruction` lifted the suppression; startup backlog produced a single hint; each project got at most 3 wake attempts per sliding 10-minute window; a corrupt `wake-state.json` caused no wakes and was not overwritten, and waking recovered after repair. All of this was verified with temporary probe data directories and test sessions; real mappings were untouched, `config.json` was not read, no mail was sent, and probe assets were cleaned up. 37 Node tests and 165 Python tests passed.

The v0.5.0 acceptance run used the same Windows, +09:00, and DSH **0.4.0-rc.2** environment: the desktop GUI saved email settings and sent a test mail through the DSH web service inside Electron using POST (verifying Electron POST compatibility); with a temporary `config.json`, a local fake SMTP server, and a sentinel app password it verified that saving applies the sender/recipient addresses, unknown keys are preserved, corrupt JSON (with BOM) is refused without overwriting, the test mail reaches 2 recipients, connection failures return scrubbed errors without leaking the password, and a `data_dir` mismatch is only a notice; test sending created no data directory or log; the real `config.json` was not read and real mappings were untouched, and temporary probe assets were cleaned up. 46 Node tests and 171 Python tests passed.

The v0.6.0 acceptance run used the same Windows, +09:00 environment with a temporary `AGENT_NOTIFY_DATA_DIR`, a temporary `AGENT_NOTIFY_CONFIG`, and a temporary registered project `tmp-wait20` (no path bound). The MCP stdio server reported version 0.6.0; in `tools/list` the `wait_instruction` schema had `timeout_seconds` default 20 and the description "at most 20 seconds (cap 600)"; `tools/call wait_instruction` with only `project` returned `{"status":"timeout"}` after about 20.0 seconds (not clamped), and an explicit `timeout_seconds: 0` returned in about 0.00 seconds; CLI `wait tmp-wait20` took about 20.1 seconds, `--timeout 1` about 1.1 seconds, and `--timeout 0` about 0.1 seconds, each returning `{"status":"timeout"}`; `doctor --no-network` exited 0 and printed the "default wait 20 seconds", "cap 600 seconds", and "toolCallTimeoutMs: 660000" reminder plus version 0.6.0. The real `config.json` was not read, the real data directory and mappings were untouched, and temporary assets were cleaned up. 46 Node tests and 173 Python tests passed.

The v0.7.0 rename was verified in isolation: a temporary DSH home and temporary profile simulated an old profile (`package.json` dependency `link:` to the old directory, bundles containing the old package name, `cordis.patch.yml` with the old override entry and project mappings, old `.dsh-agent-notify/wake-state.json`); `migrate-dsh-plugin` dry run wrote no file and created no backup; after `--apply` the dependency key and link path, bundle, and override entry id/name were all renamed, the `config` and mappings were preserved, the old entries were backed up as `*.bak-<timestamp>`, the old state was copied to `.dsh-muse-dispatch/wake-state.json` with the old file kept, and running it again reported “nothing to migrate” without creating new backups; an `insert` entry with the old row id, a home patch conflict, and a dependency conflict with the same name all aborted with a notice. 187 Python tests and 46 Node tests passed; the real `config.json` was not read, and the real profile and mappings were untouched. The real profile is migrated separately by following the steps above.

The v0.8.0 new wait mechanism was verified in isolation: with a temporary `AGENT_NOTIFY_DATA_DIR`, a temporary `AGENT_NOTIFY_CONFIG` (absent), and a temporary registered project `accept-flow` (temporary path); the newly generated `AGENTS.md` protocol snippet contained the “stop after `notify`, do not call `wait_instruction` to wait, do not keep waiting or polling, stay stopped” rules and the `wait_instruction` (`timeout_seconds=0`) non-blocking claim/ack rules; after writing two `instruction` entries, `wait_instruction` with `timeout_seconds=0` returned the first body immediately (`status: ok`, non-blocking), calling again before ack returned the same pending instruction, calling once with `ack_id` and `timeout_seconds=0` acknowledged it and returned the second instruction in the same call without loss, a further `ack_id` call with no following instruction returned `{"status":"timeout"}` immediately, `state.json` `consumed_ids` contained both IDs and `pending` was cleared, and a subsequent `timeout_seconds=0` call returned `timeout` immediately (no polling). The blocking default remains 20 seconds (tool schema default 20). 188 Python tests and 46 Node tests passed; the real `config.json`, real data directory, and mappings were untouched, and temporary assets were cleaned up.

The v0.9.0 native tool acceptance was verified in isolation: with a temporary DSH home/profile (copy of the current profile with `nativeTools: true` enabled), a temporary `AGENT_NOTIFY_DATA_DIR`, a temporary `AGENT_NOTIFY_CONFIG` (fake SMTP `127.0.0.1:2526`), and a temporary registered project `tmp-native`, an isolated DSH desktop instance was started (separate user-data directory); the isolated session's model called the native `wait_instruction` (`project=tmp-native`, `timeout_seconds=0`) directly and got `{"status":"timeout"}`, called the native `notify` (`project=tmp-native`, `task=native-tool-smoke`, `status=done`) directly and got notification ID `20270102-142212-a791a3`, and the fake SMTP received that mail (`tmp-native/log.md` and the rate-limit record in `state.json` were written accordingly). 189 Python tests and 61 Node tests passed; the real `config.json` was not read, and the real profile config and mappings were untouched; the real data directory was only updated normally by the running real instance's own wake-state (the acceptance wrote nothing). The isolated instance was stopped and temporary assets were cleaned up.

The v0.9.1 instruction-file rewrite fix was verified in isolation: with a temporary `AGENT_NOTIFY_DATA_DIR`, a temporary `AGENT_NOTIFY_CONFIG`, and a temporary registered project `accept-offset` (the real data and real state were untouched); after the first instruction was written, delivered, and acknowledged, the file was rewritten as “old instruction + duplicate line”, and `state.json` recorded offset=344 with the prefix hash; it was then rewritten as “old instruction + new instruction (id `accept-new-001`) + duplicate line” (529 bytes), so the old offset 344 landed in the middle of the new instruction line. The plugin's `collectUnclaimed` returned `accept-new-001`; the core `wait` rescanned from the start and delivered it correctly, with `log.md` containing “指令文件已被重写（已读位置之前的内容发生变化）” and no “坏行”, state offset=357 and a matching prefix hash; while pending the plugin view was empty; after appending a third instruction (`instr-20270102-152645-ef87af`) the incremental path was used, and both the plugin view and `wait --ack-id` returned it, with the rewrite warning appearing only once. 198 Python tests and 61 Node tests passed; the temporary directory was cleaned up.

The v0.10.0 full-file-scan acceptance was verified in isolation: with a temporary `AGENT_NOTIFY_DATA_DIR`, a temporary `AGENT_NOTIFY_CONFIG`, and a temporary registered project (the real data and real state were untouched). 1) Writing i-1 to a new project delivered it; an ack also returned i-2, and `state.json` had exactly the six v2 keys (`instructions_scan_version`, `consumed_ids`, `consumed_expires`, `pending`, `rate_limits`, `warned_bad_lines`) with no legacy fields. 2) Inserting a new instruction at the head of the file delivered it once; a same-length rewrite of a consumed line did not redeliver and left the `state.json` bytes unchanged; deleting a consumed line did not redeliver; appending another instruction delivered it normally. 3) Upgrading a hand-written v1 state (offset plus matching hash) merged the prefix into `consumed_ids` without redelivery, delivered the new instruction, and logged 「状态文件已升级」. 4) A v1 state with a mismatched hash did not merge the prefix and delivered the unexpired, unclaimed instruction. 5) After acknowledging an instruction that expired in 3 seconds and waiting 4 seconds, a scan showed `consumed_ids` and `consumed_expires` cleared. 6) A bad line warned only once across repeated scans. 7) 62 Node tests passed, and the real data directory was not modified by the acceptance script (only the running real instance updated its own wake-state normally). 213 Python tests (including 3 property tests, 6.578 s) and 62 Node tests passed; the temporary directory was cleaned up.

To stop waking, turn the plugin off in DSH or turn on the pause switch. To remove it, uninstall/delete the plugin and confirm the profile no longer contains `muse-dispatch`. Removing the plugin does not delete core project data.

## Tool: `notify`

| Parameter | Required | Description |
| --- | --- | --- |
| `task` | yes | Task name |
| `status` | yes | `done`, `blocked`, `failed`, or `question` |
| `summary` | yes | What was done, where it is blocked, or why it failed |
| `source` | no | Originating project/agent, e.g. `my-project / my-agent` |
| `details` | no | Free text: test results, commit hashes, etc. |
| `risk` | no | Unfinished work and risks |
| `next` | no | Suggested next step |
| `project` | no | Registered project identifier for archive/rate limit; an unregistered value is an error before sending |

Missing, blank, or non-string required fields, an invalid `status`, or unknown parameters return an error without sending mail. Each notification text field is limited to 4000 characters; longer content keeps the first 4000 characters followed by `（已截断）`, so the final field can be 4005 characters. `project` must match the format and be registered (backfill or `register`).

```json
{
  "task": "Notification plugin test",
  "status": "done",
  "summary": "Mounted the server and confirmed both tools are visible.",
  "source": "agent-notify / deepseek-harness",
  "details": "Mock SMTP tests passed.",
  "risk": "Real delivery awaits local config.",
  "next": "Send a real test mail and check the format.",
  "project": "agent-notify"
}
```

On success the result names the actual recipients, final subject, and notification ID. Subject is `[{status}] {task}`, or `[{status}] [{source}] {task}` when `source` is present. The body lists task, status, summary, source, details, risk, next step, and send time in order; empty optional fields are omitted. Send time is local time with UTC offset, e.g. `2027-01-01 19:30:00 +09:00`.

With a registered `project`, the notification and its outcome are archived in `<data_dir>/<project>/log.md`. Without `project`, there is no project log and rate-limit state lives at the data directory root. IDs have the form `YYYYMMDD-HHMMSS-<6 hex chars>`. The same project + task + status within five minutes is rejected without sending; different keys count independently. Without `project`, rate limiting still applies by task + status. On SMTP failure the rate-limit reservation is rolled back, a failure result is appended to the project log when applicable, and rollback/archive errors are included in the returned error. Do not edit server-managed state or lock files; corrupt state is reported and preserved. Since 0.10.0 `state.json` is v2: `instructions_scan_version` (value `2`), `consumed_ids` with `consumed_expires` (consumed IDs and their expiry, kept in pairs), and `warned_bad_lines` (content hashes of warned bad lines, at most 200); `instructions_offset`, `instructions_prefix_sha256`, and `seen_ids` are removed, and a v1 state containing the legacy fields is migrated automatically (see “Tool: `wait_instruction`” below). The plugin ignores unknown fields and reads legacy fields only for compatibility.

## Tool: `wait_instruction`

> New collaboration flow (v0.8.0): the agent stops after reporting with `notify`; when woken by `dsh-muse-dispatch`, it calls this tool with `timeout_seconds=0` to claim the instruction body without blocking, executes it, calls once more with `ack_id` to acknowledge, then reports with `notify` and stops again. `wait_instruction` keeps blocking waits with a 20-second default for manual/compatibility use.

| Parameter | Required | Description |
| --- | --- | --- |
| `project` | yes | Registered project identifier |
| `timeout_seconds` | no | Default 20, maximum 600; `0` claims once without waiting (use this in the new flow); larger values are clamped to 600 |
| `ack_id` | no | ID of an executed `instruction` to acknowledge; idempotent for unexpired consumed IDs |

The project must be registered (legacy directories may be backfilled on this first write). Only one waiter per project is allowed; another returns an error. A state or waiter lock that cannot be acquired within about five seconds gives an error before waiting. With `timeout_seconds=0` the tool scans once and returns immediately without waiting or continuing; if the lock is held by another waiter it returns an error under the rule above.

Instructions are UTF-8 JSON lines in `<data_dir>/<project>/instructions.jsonl`; prefer writing them with `instruct`:

```json
{"id":"20270101-001","type":"instruction","text":"Run the tests first.","ts":"2027-01-01T19:30:00+09:00","expires_at":"2027-01-02T19:30:00+09:00","reply_to":"20270101-193000-a1b2c3"}
```

| Field | Required | Description |
| --- | --- | --- |
| `id` | yes | Non-empty string; each ID is processed once |
| `type` | yes | `instruction`, `wait_user`, or `stop` |
| `text` | yes | Non-empty string, at most 4000 characters |
| `ts` | yes | ISO 8601 timestamp with timezone |
| `expires_at` | no | ISO 8601 with timezone; defaults to `ts` + 24 hours |
| `reply_to` | no | Non-empty string echoed back verbatim |

- `instruction` remains pending until acknowledged; claiming again before ack returns the same instruction if it has not expired. A call that both acknowledges the previous instruction and scans the next `instruction` returns the next one in the same result, so nothing is lost. Acking a pending instruction within its 24 hours is unaffected; since 0.10.0, acking a pending instruction that has expired or been pruned returns an invalid-argument error (0.9.1 returned timeout idempotently), so callers should acknowledge before expiry.
- `wait_user` and `stop` are consumed when delivered and need no ack. Re-acking an unexpired consumed ID is accepted idempotently. Control instructions pruned after expiry are no longer counted in `consumed_ids`. The caller should stop or wait for the user.
- Expired entries and duplicate IDs are skipped silently; bad JSON, bad UTF-8, and invalid fields are bad lines warned only once by the raw-byte hash after stripping a trailing `\r` (CRLF and LF with the same content count as one line; `warned_bad_lines` in `state.json` keeps at most 200 hashes); partial lines are still ignored safely without writing state; warnings go to the project `log.md`.
- Since 0.10.0, reading instructions is a full-file scan: every scan parses `instructions.jsonl` completely and skips instructions already in `consumed_ids` or `pending` by ID, so a rewrite inserting a new instruction, a same-length rewrite, deleting consumed lines, or shrinking the file neither loses instructions nor misreports bad lines; consumed records are pruned by expiry (`consumed_ids` and `consumed_expires` are maintained as pairs, with the 1000-entry cap removed), and before pruning the expiry of a consumed ID is extended to the latest `expires_at` among lines with that ID; during a long poll the file content fingerprint (SHA-256) is cached in memory, and an unchanged file skips repeated parsing and repeated warnings. Legacy v1 state (with `instructions_offset` / `seen_ids`) is migrated: `seen_ids` and old `consumed_ids` are merged into `consumed_ids` (excluding the current `pending` and dropping expired entries), `pending` is kept, and a failure to read the instruction file during migration reports an error without modifying the state file. In v2 state, duplicate entries in `consumed_ids` or `warned_bad_lines` are reported as corrupt state without modifying the state file.
- `reply_to` is not validated against notifications; compare it yourself if your protocol says “stop on mismatch”. The server never executes instruction text.

Call:

```json
{"project":"agent-notify","timeout_seconds":0}
```

An available instruction is returned as compact JSON in `content[0].text`:

```json
{"status":"ok","id":"20270101-001","type":"instruction","text":"Run the tests first.","reply_to":"20270101-193000-a1b2c3"}
```

With nothing within the wait: `{"status":"timeout"}`. With `timeout_seconds=0` and no deliverable instruction it returns `{"status":"timeout"}` immediately; a blocking wait that omits the parameter defaults to 20 seconds. If the requested timeout was clamped, the timeout result also includes `"clamped":true` and `"timeout_seconds":600`. To acknowledge, call again with `ack_id`. The ack is handled first, then the next deliverable instruction may be returned in the same call before waiting (or the call returns `{"status":"timeout"}` immediately when `timeout_seconds=0`). Unknown/mismatched acks are parameter errors and change nothing; re-acking consumed IDs is accepted. Cancellation aborts the wait without a response; input EOF exits without a wait response.

## Sending behavior and failure handling

- `notify` sends mail only through the configured SMTP server. `wait_instruction` reads and writes local data only and makes no network calls. `instruct` may run the configured local `wake_command`; `doctor` may log in to SMTP for its check.
- MCP stdout carries protocol messages only; diagnostics go to stderr. CLI results go to stdout and warnings/errors to stderr.
- SMTP network operations time out after 15 seconds each (not a strict whole-call cap).
- No automatic retry on send failure, to avoid duplicates. Failure reasons are scrubbed of configured accounts, passwords, SMTP addresses, and recipients.
- A send failure appends one JSON line (`failed_at`, `subject`, `body`, scrubbed `reason`) to `notify-failures.log` next to the config, whether or not `project` was supplied. SMTP settings are never logged. A registered project also gets a failure result in its `log.md`. Parameter/config validation errors send nothing and write no failure log.
- If the failure log cannot be written, the error reports both failures and that content was not preserved.
- Rejected recipients count as failure. Success means the SMTP server accepted the message for all recipients, not that anyone received or read it.
- No resend, queue, or auto-retry in 0.4.0. The five-minute rate limit is local, not distributed.

## Security notes

- Notification fields and instruction text go into email, logs, or archives. **Never include passwords, tokens, app passwords, account secrets, or other sensitive data.**
- `config.json` contains credentials. Keep it local; never commit, package, or share it. `config.example.json` contains placeholders only.
- `config.json`, `notify-failures.log`, and `__pycache__/` are in `.gitignore`. Check `git status` before committing anyway.
- `log.md`, `state.json`, and `instructions.jsonl` can contain notification or instruction content. Keep the data directory outside repositories; verify it cannot be committed if placed inside one.
- `instructions.jsonl` is a local collaboration channel. Anyone who can write it can influence the agent. Restrict permissions and trust only its writers.
- `register --path` appends collaboration rules to that directory's `AGENTS.md`. Confirm the directory and its existing rules allow this.
- `wake_command` can run an arbitrary authorized local command. Use only trusted commands; it is never triggered by MCP tools.
- The optional `dsh-muse-dispatch` reads only `state.json` and `instructions.jsonl` for mapped projects. Map only trusted sessions. The instruction body is not put in the wake message, but the target agent still reads it from the local instruction file, so protect that directory.
- The settings page's email section writes the SMTP app password only to `password` in the core `config.json`; the page only shows whether it is set and never echoes it. The HTTP endpoints require same-origin, JSON `Content-Type`, a request-body size limit, and DSH webServer authentication; the wake monitor does not read mail settings.
- Do not paste config values into issues, chats, or test output.
- With `smtp_security: "none"`, credentials are unencrypted. Use only in trusted test settings.
- Mail passes through your provider. Confirm that recipient and provider policies are acceptable for sensitive projects.

## Tests

From the project directory (shown for PowerShell; `py` may be used where `python` is):

```powershell
python -m py_compile agent_notify.py
python -m unittest discover -s tests -v
node --test dsh-muse-dispatch/tests/dsh_muse_dispatch.test.mjs
```

Verified locally with `python` 3.12.4, `py` 3.14.0, and DSH's bundled Node v24.22.3. The Python core has **213** tests (including 3 property tests) and the optional plugin has **62** Node tests, using mock SMTP, a mock session controller, and temporary data directories; no real mail is sent and no live session is disturbed.

If `node` is not on PATH, use the Node bundled with DSH, for example:

```powershell
& 'C:\path\to\DeepSeek Harness\resources\runtime\primary-runtime\dependencies\node\bin\node.exe' --test dsh-muse-dispatch/tests/dsh_muse_dispatch.test.mjs
```

The Python core covers parameters, subject/body and truncation, config/error handling, SSL/STARTTLS/none flows, failure logging, JSON-RPC/stdout purity, rate limiting and archives, instruction reading and ack, cancellation/EOF, file locks, and the 0.3.0 registry, backfill, read-only list/status/doctor, CLI exit codes, wake-command isolation, tool-schema snapshot, and concurrent registry/instruction/notification behavior. The 0.3.1 tests cover the `setup` wizard: default and custom fields, hidden password input, existing-config confirmation and cancel, whole-file overwrite without a password backup, invalid-input retries, refusal on a non-interactive stdin, preserving the old config when a write fails or is interrupted, SMTP login success/auth failure/connection failure, error redaction, and tolerance when permission tightening fails (all with mock SMTP). The 0.4.1/0.5.0 tests cover the version string, the `doctor` marker, and the `test-mail` subcommand: sending one real test email without writing state, logs, or rate-limit records, with scrubbed failures. The 0.6.0 tests cover the 20-second default wait: the constant, the MCP tool schema default and description, the `_validate_wait_arguments` default, the CLI `wait` default and help, the default execution path reading the constant, and the synced `tools/list` snapshot, `doctor` reminder, and protocol template markers. The 0.7.0 tests cover `migrate-dsh-plugin`: `package.json` dependency key / `link:` path / `bundles` migration and conflicts, `cordis.patch.yml` old override rewrite with the config preserved, old/new entry merging in both orders, abort on an `insert` mentioning a plugin row id or a home patch conflict, dry run writing nothing, `--apply` backups and atomic writes, CRLF/BOM preservation, old wake-state copy and conflict skip, idempotency, and CLI arguments without depending on `config.json`. The 0.8.0 tests cover the “stop after notify, claim non-blocking after wake” flow: the new protocol template text (with `timeout_seconds=0`, stopping after `notify`, no continued waiting or polling, `ack_id` acknowledgement), the updated `tools/list` snapshot, the synced `doctor` reminder and tool description, `wait_instruction(timeout_seconds=0)` returning an instruction or timeout immediately, and an `ack_id` call that also returns the next `instruction` without losing it. The 0.9.1 tests cover the instruction prefix hash: a rewrite inserting a new instruction, a same-length rewrite, an old offset landing in the middle of the new instruction line, a shrinking file rewinding, a rewrite during pending followed by an ack returning the new instruction, no duplicate delivery or duplicate-warning spam after a rescan, legacy state without a hash rescanning only once, an unchanged prefix not rescanning, and an invalid hash in state reported as corrupt without modifying the state file. The 0.10.0 tests cover the full-file scan: rewrites, same-length rewrites, deleting consumed lines, and shrinking files neither redeliver nor lose instructions and no longer warn; `consumed_ids` pruned by expiry with the 1000-entry cap removed (covered by a 1200-entry test) and the latest expiry among same-ID lines extended before pruning; v2 state field validation and duplicate-entry errors; v1 state migration merging into consumed IDs while excluding pending; bad lines warned once by content hash (CRLF/LF with the same content); acking an expired pending instruction returning an invalid-argument error; the long-poll fingerprint cache skipping unchanged files; and the property tests in `tests/test_scan_property.py` covering a scan-equivalence model, layout independence, and a migration model.

The 62 plugin tests cover default-disabled config and the `paused` default, `dataDir`/project/session validation, conflicting mappings and the no-mapping warning, strict validation for the settings page; unclaimed-instruction collection, expiry/claimed/invalid filtering, partial lines and CRLF, corrupt state and unreadable files; message privacy and the startup-backlog hint text; idle-only waking, cooldown, the two-attempt limit and retry delay, busy sessions not consuming attempts, batch refresh and claim reset, redacted failure logging; multi-project isolation, one-time data-error notices, timer disposal, the `apply` lifecycle, volatile config hot-update with invalid updates keeping the last valid config; the read-only registered-projects route and registry reading rules; control suppression and lifting, startup backlog and the one-time hint, window budget and sliding-window cleanup; runtime state file strict validation, atomic writes, fail-closed on corrupt files or write failures, the pause switch and resume clearing; email settings reading (password only as `passwordSet`, never echoed, unknown keys preserved, Gmail defaults when missing), save validation preserving unknown keys, refusal to overwrite corrupt JSON, the `data_dir` mismatch notice; same-origin, `Content-Type`, and body-size checks plus authentication for `/muse-dispatch/email` and `/muse-dispatch/email/test`; `test-mail` not putting the password in arguments or environment and setting `PYTHONIOENCODING=utf-8`; and the manifest (`./client` export, `dsh.client` declaration, pause switch, no third-party dependencies) plus client email-section rendering; and the v0.9.0 native tools: `native-tools.json` metadata and parameter/output schemas, `buildNativeTools` output, compatibility with the real `@deepseek-ai/dsh-tools` `defineTool`, safe `runCoreCli` arguments/environment/cancellation/timeouts/oversized command lines, native `notify` field passthrough and 120-second hard timeout, native `wait_instruction` default/zero/cap/`ack_id`/610-second declared timeout, `nativeTools` config validation and `apply` injecting the `tools` service, hot toggle/unload disposal/partial-registration rollback, duplicate warning when `mcp__agent-notify__notify` coexists, and graceful degradation when the tools API is missing; and the v0.10.0 v2 state compatibility: reading v2 state without offset/seen, consumed instructions staying claimed, and pruned control suppression being lifted.

## Real-world measurements (recorded 2027-01-02)

Measured on this Windows host in the +09:00 time zone. The CLI used Python 3.12.4; the test suite was also rerun with `py` (3.14.0). Real configuration, passwords, and recipient details stay on this machine and are not reproduced here.

The v0.3.1 `setup` wizard is currently covered only by mock tests; it has not yet been run with a real SMTP configuration on this machine, so no real-world measurements are listed for it here.

| Item | Result |
|---|---|
| Real `doctor` (SMTP login over the network, no mail sent) | Passed: Python version, config, SMTP login, data directory, and registry all passed. CLI wall time, including process start: 883 ms. |
| DeepSeek Harness MCP access and tools | Both `notify` and `wait_instruction` were called for real: `notify` sent mail successfully and `wait_instruction` returned a real instruction. See below for the fixed `tools/list` result. |
| Real SMTP test mail | Sent with CLI `notify` (`project=agent-notify`) and accepted by the server: notification ID `20270102-012527-017e0d`, subject `[done] [agent-notify / implementer] Agent Notify v0.3.0 阶段7真实发信验收`, CLI wall time 2,099 ms including process start. SMTP success means server acceptance, not delivery or reading; the recipient records arrival. |

### Three-project concurrency

At 01:27 on 2027-01-02 (+09:00), using the real SMTP configuration and an isolated acceptance data directory (`E:\agent-notify-data\stage7-acceptance-20270102-012717`, selected with `AGENT_NOTIFY_DATA_DIR`), the projects `agent-notify`, `financial-analysis`, and temporary `test-project` were registered. This avoided consuming existing pending instructions in the main data directory. After acceptance, `test-project` was unregistered (data retained for inspection); the three project directories, their `log.md` files, and the results remain in that acceptance directory.

Three notifications were started concurrently, one per project; all exited 0 and were accepted by the server:

| Project | Notification ID | Wall time including process start (ms) |
|---|---|---:|
| `agent-notify` | `20270102-012718-48f3f0` | 2,080.5 |
| `financial-analysis` | `20270102-012718-6ef79b` | 2,074.6 |
| `test-project` | `20270102-012718-30a6b8` | 2,290.9 |

From the simultaneous start until all three SMTP server-acceptance receipts arrived: **2,302.5 ms**. The largest difference between the three completion times was **222.0 ms**. That difference is between server-acceptance receipts, **not** inbox-arrival intervals; actual inbox arrival is recorded by the recipient and is not invented here.

Next, three `wait` processes were started concurrently, then given distinct instructions belonging to their own projects. Results (the `wait` duration starts at process launch and includes waiting before the instruction was written):

| Project | Instruction ID | `wait` process wall time (ms) | Instruction written → `wait` returned (ms) |
|---|---|---:|---:|
| `agent-notify` | `instr-20270102-012722-b9d212` | 2,194.5 | 532.4 |
| `financial-analysis` | `instr-20270102-012722-f2abaa` | 2,189.7 | 371.3 |
| `test-project` | `instr-20270102-012722-e6be8e` | 2,185.4 | 198.9 |

Verification: each `wait` returned exactly its own instruction ID and text, character for character, with no crosstalk. Each `log.md` contains that project's notification, instruction delivery, and `ack` records, and contains no notification or instruction ID from another project. In each `state.json`, `pending` is empty and `consumed` contains that project's instruction ID. Three acknowledgement calls ran concurrently in **167.3 ms** total; `wait --timeout 0 --ack-id` only acknowledges and has no next pending item to return, so `{"status":"timeout"}` is expected. All three `instruct` calls reported that `wake_command` was disabled.

### Call size and approximate token cost

Measured on one real closed loop in the DSH session: `mcp__agent-notify__notify` reported completion of implementation stages 0–6 (notification ID `20270102-012235-480321`) → `mcp__agent-notify__wait_instruction` acknowledged the previous instruction and returned the stage 7 acceptance instruction. Counted are the compact JSON arguments and actual returned text of these calls, in Unicode characters. **Excluded:** system prompts, tool definitions, JSON-RPC/client framing, reasoning, and any extra assistant text.

This conversion is a rough estimate, not an exact tokenizer or billing measurement: ASCII at roughly 4 characters per token, non-ASCII (mostly Chinese) at roughly 1 character per token, rounded up. Actual cost depends on the tokenizer, client injection, and caching.

| Part | Characters | UTF-8 bytes | Rough tokens |
|---|---:|---:|---:|
| `notify` argument JSON | 1,034 | 1,684 | about 503 |
| `notify` returned text | 100 | 160 | about 48 |
| `wait_instruction` argument JSON | 81 | 81 | about 21 |
| `wait_instruction` returned JSON | 767 | 1,377 | about 421 |
| **Closed-loop total** | **1,982** | **3,302** | **about 993 (about 1.0K)** |

Separately, the fixed `tools/list` `result` compact JSON (full schema for both tools) is **1,392 characters / 1,924 UTF-8 bytes**, roughly 548 tokens by the same rough conversion. That schema is byte-for-byte unchanged from v0.2 and is not included in the loop total above.

## Known limitations

- Email latency is minute-scale and provider/network dependent; no real-time guarantee. SMTP acceptance does not mean delivery or reading.
- Send failures are not retried or resent automatically; failed content is only logged.
- Email channel only in 0.4.0; no ntfy, webhook, WeCom, or OAuth sending.
- The core has no GUI, notification queue, resend, remote push, or cross-machine sync.
- The optional `dsh-muse-dispatch` depends on DeepSeek Harness 0.4.x host interfaces and may need adaptation when DSH is upgraded; it is not a general watcher. It only tries to wake an existing mapped idle session and does not guarantee the agent will act on the instruction. After two attempts on the same batch, it stops until the unclaimed-instruction set changes or the plugin restarts/reloads.
- `wake_command` is only triggered explicitly by local CLI `instruct`; there is no resident watcher. Timed-out direct children are terminated, but descendants they spawn are not guaranteed to be stopped.
- The new collaboration flow does not use blocking waits: after reporting with `notify` the agent stops without continuing to wait or polling; after a wake it claims with `timeout_seconds=0` and stops if the result is `{"status":"timeout"}`; the next instruction arrives when the plugin wakes the session. The blocking wait remains for manual/compatibility use with a 20-second default; one waiter per project, and timeouts do not auto-retry.
- Rate limiting and the project registry are local per data directory, not shared across machines.
- Corrupt registry, state, or log files are reported and preserved rather than overwritten; recovery is manual or via a future version.
- Binding a path only checks that the directory exists; it does not verify ownership or prevent directories from being referenced elsewhere.

## License

MIT. See [LICENSE](LICENSE).
