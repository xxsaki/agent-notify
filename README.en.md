# Agent Notify

[中文](README.md) | English

Agent Notify is a local MCP server. When an AI agent finishes a task, gets blocked, fails, or needs a human decision, it notifies an external recipient by email — no human relay needed. The agent can then wait for the next instruction from a local file, closing the loop.

Current version: **0.2.0**. It provides two tools:

- `notify` — send an email notification; optionally bind it to a project, archive it, and get a notification ID back.
- `wait_instruction` — wait for an instruction written to the project's local instruction file and return the next valid one to the agent.

Version 0.2.0 implements the email channel only, but the `notify` parameters are channel-agnostic: adding ntfy, webhook, or other channels later will not change the tool interface.

Why this exists: agents from different vendors (Claude, DeepSeek, Codex, …) have no official way to hand work to each other or to an external supervisor. Agent Notify uses email plus a local file as the middle layer. Waiting costs no tokens — the server watches the file in the background while the model idles.

## Use cases

- An agent reports results, test outcomes, and commit hashes to a project lead when a task is done.
- An agent reports why it is blocked or failed, with risks and a suggested next step.
- An agent asks for a decision by email instead of silently stalling.
- Multi-round collaboration: the agent calls `wait_instruction`; an external supervisor (human or another agent) appends instructions to a local `instructions.jsonl`; the agent executes and acknowledges with `ack_id`.
- One tool serves any project, any agent, any recipient — just change the config.

## Requirements

- Python 3.10 or newer. Check with `python --version` (or `py --version` on Windows). Verified on Python 3.12.4 and 3.14.0. On Windows, `python3` may be a Microsoft Store alias; prefer `python` or `py`.
- Standard library only. No third-party dependencies.
- The server is started on demand by the MCP client; it does not run as a daemon.

## Install and configure

### 1. Get the project

```bash
git clone https://github.com/xxsaki/agent-notify.git
cd agent-notify
```

### 2. Create your local config

The repo ships a placeholder example only. Keep the real config local and never commit it:

```powershell
Copy-Item config.example.json config.json   # Windows PowerShell
# cp config.example.json config.json        # macOS / Linux
```

Edit `config.json` with your sending account, app password, and recipients:

| Field | Required | Description |
| --- | --- | --- |
| `channel` | yes | Channel name; must be `email` in 0.2.0 |
| `smtp_host` | yes | SMTP server, e.g. `smtp.gmail.com` for Gmail |
| `smtp_port` | yes | SMTP port, integer 1–65535 |
| `smtp_security` | yes | `ssl`, `starttls`, or `none` |
| `username` | yes | SMTP login account |
| `password` | yes | SMTP password; for Gmail use an app password |
| `from` | yes | Sender address |
| `to` | yes | Non-empty array of recipient addresses |
| `data_dir` | no | Directory for project archives, state, and instruction files |

All SMTP fields are required, including with `smtp_security: "none"` (login still happens). `none` sends credentials unencrypted — only for trusted local test setups, never for Gmail or public mail servers.

The example config sets `data_dir` to `../agent-notify-data` (next to the repo, not inside it). You can remove the field to use the default `~/agent-notify-data`.

Config lookup order:

1. `AGENT_NOTIFY_CONFIG` environment variable, if set to a non-empty path.
2. Otherwise `config.json` next to `agent_notify.py`.

Paths do not depend on the working directory. A relative `AGENT_NOTIFY_CONFIG` resolves relative to the script directory. The failure log `notify-failures.log` is written next to the config file actually read.

If the config is missing, incomplete, or invalid, `notify` returns a readable error naming the problem field. It sends nothing and never throws a stack trace at the caller.

Project data directory resolution:

1. `AGENT_NOTIFY_DATA_DIR` if set (relative paths resolve against the current directory; `~` expands).
2. Otherwise `data_dir` from the config (relative paths resolve against the config directory; `~` expands).
3. Otherwise `~/agent-notify-data`.

`wait_instruction` only needs the data directory. With `AGENT_NOTIFY_DATA_DIR` set it does not read the config at all; otherwise it reads only `data_dir` and does not require SMTP fields.

### 3. Gmail app password

Your normal Gmail password will not work for SMTP login. Use an app password:

1. Enable 2-Step Verification on your Google account.
2. Open <https://myaccount.google.com/apppasswords> and re-verify your identity.
3. Create an app password, e.g. named `Agent Notify`.
4. Copy the 16-character password, remove spaces, and put it in `config.json` as `password`. Google shows it once. Store it only in the local config — never in chat, in the repo, or in a notification.
5. Gmail SMTP settings: `smtp_host` = `smtp.gmail.com`, `smtp_port` = `465`, `smtp_security` = `ssl` (or port `587` with `starttls`). `username` and `from` are your Gmail address.

If there is no app-password entry, check that 2-Step Verification is on, or whether a Google Workspace admin disabled it. Version 0.2.0 does not support OAuth sending; if SMTP app passwords are blocked by policy, use another provider's SMTP settings. You can revoke an app password on the same Google account page.

### 4. Other mail providers

Fill in `smtp_host`, `smtp_port`, `smtp_security`, `username`, `password`, and `from` from your provider's documentation. Some providers require an app password or a dedicated SMTP authorization code; follow their instructions and do not guess ports or security modes. Multiple recipients go in the `to` array:

```json
"to": ["first@example.com", "second@example.com"]
```

## Mounting in an MCP client

Any stdio MCP client can run it. Typical config (field names vary by client):

```json
{
  "mcpServers": {
    "agent-notify": {
      "command": "python",
      "args": ["/path/to/agent-notify/agent_notify.py"]
    }
  }
}
```

If the config file is not next to the script, set `AGENT_NOTIFY_CONFIG` to its absolute path in the client's env settings. Set `AGENT_NOTIFY_DATA_DIR` to override the data directory.

In DeepSeek Harness: open Plugins → Connectors → Add MCP server, choose "local command", name it `agent-notify`, command `python`, argument the absolute path to `agent_notify.py`. Enable it, run the connection test (expect "2 tools"), and the tools appear as `mcp__agent-notify__notify` and `mcp__agent-notify__wait_instruction`. After editing `agent_notify.py`, disable and re-enable the connector so the client restarts the server process.

### Client tool-call timeout (important)

`wait_instruction` waits 240 seconds by default, up to 600. Many MCP clients cut tool calls off much earlier — DeepSeek Harness defaults to 60,000 ms (60 s) per call — which kills the long wait before the server can return `timeout`. Raise the per-server tool-call timeout above 600 seconds (e.g. `660000` ms).

For DeepSeek Harness, add `toolCallTimeoutMs: 660000` to the `agent-notify` entry in your profile's `cordis.patch.yml`:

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

If you already added the server through the UI, just add the `toolCallTimeoutMs` line to its existing `config` block; do not add a second server. Save, then disable and re-enable the connector.

Other clients name this setting differently; check their docs and set the tool-call timeout above 600 seconds. If a client hard-caps calls at 60 seconds, pass a smaller `timeout_seconds` and re-wait, or do not use long waits there.

## Tool: `notify`

### Parameters

| Parameter | Required | Description |
| --- | --- | --- |
| `task` | yes | Task name |
| `status` | yes | One of `done`, `blocked`, `failed`, `question` |
| `summary` | yes | What was done, where it is blocked, or why it failed |
| `source` | no | Originating project or agent, e.g. `my-project / my-agent` |
| `details` | no | Free text: test results, commit hashes, … |
| `risk` | no | Unfinished items and risks |
| `next` | no | Suggested next step |
| `project` | no | Project slug for archiving and rate limiting; 1–64 chars of lowercase letters, digits, `_`, `-`, starting and ending with a letter or digit |

Missing, blank, or non-string required fields, an unknown `status`, or undefined parameters return an error and send nothing. Each text field keeps at most 4000 characters; longer values are truncated with a marker. `project` is format-validated too.

### Example

```json
{
  "task": "Notification plugin test",
  "status": "done",
  "summary": "Mounted the minimal server and verified the notify tool is visible.",
  "source": "agent-notify / deepseek-harness",
  "details": "Mock SMTP tests pass; no real mail sent yet.",
  "risk": "Real delivery still needs a local config retest.",
  "next": "After review, send one test email and check the format.",
  "project": "agent-notify"
}
```

On success it returns the actual recipients, the final subject, and a notification ID. On failure it returns the explicit reason — it never pretends success.

Email format:

- Subject: `[{status}] {task}`, or `[{status}] [{source}] {task}` when `source` is given.
- Body: task, status, summary, source, details, risk, next step, send time, in that order; empty optional fields are omitted.
- Send time is local time with UTC offset, e.g. `2027-01-01 19:30:00 +08:00`.

### Archive, notification IDs, rate limiting

- With `project`, the notification and its outcome are appended to `<data_dir>/<project>/log.md`, success or failure. Without `project`, no project log is written; rate-limit state lives in the data directory root.
- Every call gets a notification ID: `YYYYMMDD-HHMMSS-<6 hex chars>`, returned on success.
- The same project + task + status within 5 minutes is rejected without sending. Different tasks, statuses, or projects count separately. Calls without `project` are rate-limited by task + status too.
- If SMTP sending fails for a project notification, the rate-limit reservation is rolled back and the failure is logged; rollback or log failures are reported in the returned error.
- `state.json` and lock files are server-managed; do not edit them by hand. A corrupt state file returns an error and is preserved, never silently overwritten.

## Tool: `wait_instruction`

### Parameters

| Parameter | Required | Description |
| --- | --- | --- |
| `project` | yes | Project slug, same format as in `notify` |
| `timeout_seconds` | no | Max wait for this call; default 240, max 600; `0` checks once without waiting; values above 600 are clamped to 600 |
| `ack_id` | no | ID of an executed `instruction` to acknowledge; idempotent for already-consumed IDs |

Only one waiter per project at a time; a concurrent wait returns an error. If the state lock cannot be acquired within 5 seconds, the call errors without side effects.

### Instruction file

Instructions live in `<data_dir>/<project>/instructions.jsonl`, UTF-8, one JSON object per line:

```json
{"id":"20270101-001","type":"instruction","text":"Run the tests first, then submit the report.","ts":"2027-01-01T19:30:00+09:00","expires_at":"2027-01-02T19:30:00+09:00","reply_to":"20270101-193000-a1b2c3"}
```

| Field | Required | Description |
| --- | --- | --- |
| `id` | yes | Non-empty string; each ID is processed at most once |
| `type` | yes | `instruction`, `wait_user`, or `stop` |
| `text` | yes | Non-empty string, max 4000 characters |
| `ts` | yes | ISO 8601 timestamp with timezone |
| `expires_at` | no | ISO 8601 with timezone; defaults to `ts` + 24 hours |
| `reply_to` | no | Non-empty string, echoed back so the caller can match it against a notification ID |

- `instruction` stays `pending` after delivery. The agent executes it, then calls `wait_instruction` again with `ack_id`. Until acknowledged, re-waiting returns the same instruction.
- `wait_user` and `stop` are consumed on delivery and need no ack; acking a consumed ID is accepted idempotently. The caller should stop or hand over to the human.
- Expired instructions, duplicate IDs, bad JSON, bad UTF-8, partial lines, and truncated files are handled or skipped safely, with warnings in the project `log.md`.
- `reply_to` semantics are the caller's responsibility; the server echoes it without verifying the match. If your protocol says "stop on mismatch", compare it yourself.
- The server only reads this data file. It never executes the text or runs it as a shell command.

### Example

```json
{ "project": "agent-notify", "timeout_seconds": 240 }
```

With an instruction available, `content[0].text` is compact JSON:

```json
{"status":"ok","id":"20270101-001","type":"instruction","text":"Run the tests first, then submit the report.","reply_to":"20270101-193000-a1b2c3"}
```

On timeout with nothing to deliver:

```json
{"status":"timeout"}
```

If `timeout_seconds` was clamped, the timeout result also carries `"clamped":true` and `"timeout_seconds":600`.

Acknowledge after executing:

```json
{ "project": "agent-notify", "timeout_seconds": 240, "ack_id": "20270101-001" }
```

The ack is processed first, then the server checks for the next instruction before waiting. An unknown `ack_id`, or one that does not match the current `pending` instruction, returns a parameter error without changing state; re-acking a consumed ID is accepted.

## Sending behavior and failure handling

- Mail is sent only through the configured SMTP server. The server runs no commands, reads no files beyond the config and project data, and makes no other network calls.
- Stdout carries MCP protocol messages only; diagnostics go to stderr.
- SMTP network operations time out after 15 seconds each (per operation, not a strict whole-call cap).
- No automatic retry on send failure, to avoid duplicate mail. Failure reasons are scrubbed of configured account, password, host, and recipient values; the password is never echoed.
- Send failures append one JSON line (`failed_at`, `subject`, `body`, scrubbed `reason`) to `notify-failures.log` next to the config. SMTP settings are never written to the log. Parameter or config validation failures send nothing and write no failure log.
- If the failure log itself cannot be written, the returned error says so, including that the notification content was not preserved.
- If some recipients are rejected, the call counts as failed and is logged. Success means the SMTP server accepted the mail for all recipients, not that anyone read it.
- `wait_instruction` sends no mail and needs no SMTP config; it only reads and writes the local project data directory.
- No failure resending, queue, or auto-retry in 0.2.0. The 5-minute rate limit is a fixed local window, not distributed.

## Security notes

- `task`, `summary`, `details`, etc. end up in the email body, in the local failure log on failure, and in `log.md` when `project` is set. **Never put passwords, tokens, app passwords, or account secrets in them.**
- `config.json` contains your SMTP password or app password. Keep it local; never commit, package, or share it. `config.example.json` is only a placeholder.
- `config.json`, `notify-failures.log`, and `__pycache__/` are in `.gitignore`. Still check `git status` before committing.
- `log.md` and `state.json` in the data directory may contain notification and instruction content. Keep the data directory out of the repo; if you point `data_dir` inside a repo, make sure it cannot be committed.
- `instructions.jsonl` is a local collaboration channel: anyone who can write it can influence what the agent receives. Restrict directory permissions and only accept instructions from trusted writers.
- Never paste `config.json` contents into issues, chats, or test output.
- With `smtp_security: "none"`, credentials travel unencrypted. Trusted test environments only.
- Notification content passes through your mail provider. For sensitive projects, confirm the recipient and provider policy are acceptable first.

## Tests

From the project directory:

```bash
python -m py_compile agent_notify.py
python -m unittest discover -s tests -v
```

The **111** tests use mock SMTP and send no real mail. They cover parameter validation, subject/body assembly, truncation, optional-field omission, config loading and error messages, SSL/STARTTLS/plain connection flows, send failures and the failure log, JSON-RPC handling, clean stdout, and the 0.2.0 additions: data-directory resolution, project slugs, rate limiting and archiving, instruction reading and ack, wait cancellation/EOF, and cross-process file locking.

## Known limitations

- Email latency is on the order of a minute, depending on provider and network. No real-time guarantee.
- Send failures are not retried or resent automatically; failed content is only appended to the local log.
- Email channel only in 0.2.0; no ntfy, webhook, or chat-app channels yet.
- SMTP password/app-password auth only; no OAuth sending.
- No GUI, notification queue, resend, read receipts, or cross-machine sync.
- Instructions come from a local file, not remote push. One waiter per project. Timeouts do not auto-retry or extend — the caller decides whether to wait again.
- The 5-minute rate limit is per local state file and is not shared across machines; calls without `project` are limited too.
- The loop is worker-initiated: the agent must call `notify`/`wait_instruction` first. A supervisor cannot wake an idle agent through this tool alone.

## License

MIT. See [LICENSE](LICENSE).
