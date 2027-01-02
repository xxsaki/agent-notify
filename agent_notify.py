#!/usr/bin/env python3
"""Agent Notify：通过 MCP stdio 工具发送任务通知的本地服务器。

v0.1.0 仅内置邮件通道。程序只使用 Python 标准库，标准输出只写 MCP 协议消息。
"""

from __future__ import annotations

import argparse
import datetime as dt
import getpass
import hashlib
import json
import os
import re
import secrets
import smtplib
import ssl
import subprocess
import sys
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from contextlib import contextmanager
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, BinaryIO, Iterator, Mapping

__version__ = "0.10.0"

SERVER_NAME = "agent-notify"
TOOL_NAME = "notify"
WAIT_TOOL_NAME = "wait_instruction"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18",)

VALID_STATUSES = ("done", "blocked", "failed", "question")
MAX_FIELD_CHARS = 4000
TRUNCATION_MARKER = "（已截断）"
SMTP_TIMEOUT_SECONDS = 15

CONFIG_ENV = "AGENT_NOTIFY_CONFIG"
CONFIG_FILENAME = "config.json"
FAILURE_LOG_FILENAME = "notify-failures.log"
DATA_DIR_ENV = "AGENT_NOTIFY_DATA_DIR"
DEFAULT_DATA_DIR_NAME = "agent-notify-data"
DEFAULT_SMTP_HOST = "smtp.gmail.com"
DEFAULT_SMTP_PORT = 465
DEFAULT_SMTP_SECURITY = "ssl"
DEFAULT_CONFIG_DATA_DIR = "~/agent-notify-data"
WAIT_DEFAULT_SECONDS = 20
WAIT_MAX_SECONDS = 600
STATE_LOCK_TIMEOUT_SECONDS = 5.0
RATE_LIMIT_WINDOW_SECONDS = 300
INSTRUCTIONS_STATE_VERSION = 2
MAX_WARNED_BAD_LINES = 200
MAX_INSTRUCTION_CHARS = 4000
MIN_EXPIRES_HOURS = 1
MAX_EXPIRES_HOURS = 8760
PROJECTS_FILENAME = "projects.json"
PROJECTS_LOCK_FILENAME = ".projects.lock"
AGENTS_FILENAME = "AGENTS.md"
WAKE_TIMEOUT_SECONDS = 15
WAKE_MAX_ARGS = 32
WAKE_MAX_ARG_CHARS = 1000
PROTOCOL_START_MARKER = "<!-- agent-notify:protocol v1 -->"
PROTOCOL_END_MARKER = "<!-- /agent-notify:protocol v1 -->"
PROJECT_PATTERN = re.compile(r"^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$")
PROJECT_RULE = (
    "project 须为 1–64 位小写字母、数字、下划线或连字符，首尾须为字母或数字。"
)

TOOL_DEFINITION: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "向外部接收方发送任务通知（邮件）。可选 project 存档到项目日志并返回通知编号；"
        "同项目/任务/状态 5 分钟内重复调用会被拒绝。勿写入密钥或账号。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "task": {"type": "string", "description": "任务名（必填）"},
            "status": {
                "type": "string",
                "enum": list(VALID_STATUSES),
                "description": "任务状态（必填）：done / blocked / failed / question",
            },
            "summary": {
                "type": "string",
                "description": "做了什么 / 卡在哪 / 失败原因（必填）",
            },
            "source": {
                "type": "string",
                "description": "可选：来源项目或 agent",
            },
            "details": {
                "type": "string",
                "description": "可选：测试结果、提交号等",
            },
            "risk": {"type": "string", "description": "可选：未完成项与风险"},
            "next": {"type": "string", "description": "可选：下一步建议"},
            "project": {
                "type": "string",
                "pattern": "^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$",
                "description": "可选：项目标识，用于存档与限流",
            },
        },
        "required": ["task", "status", "summary"],
        "additionalProperties": False,
    },
}


WAIT_TOOL_DEFINITION: dict[str, Any] = {
    "name": WAIT_TOOL_NAME,
    "description": (
        "等待项目指令：有则立即返回，否则至多等 20 秒（上限 600）。"
        "新协作流程不等待，请传 timeout_seconds=0 只领取不等待。"
        "instruction 执行后带 ack_id；wait_user/stop 返回即停，无需 ack。"
        "同 id 只执行一次；reply_to 不符即停；超时不自动重试。"
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "project": {
                "type": "string",
                "pattern": "^[a-z0-9](?:[a-z0-9_-]{0,62}[a-z0-9])?$",
                "description": "项目标识（必填）：小写字母、数字、下划线或连字符，1–64 位",
            },
            "timeout_seconds": {
                "type": "integer",
                "minimum": 0,
                "maximum": 600,
                "default": 20,
                "description": (
                    "本次最多等待秒数；新协作流程传 0 只领取不等待；"
                    "超过 600 按 600 处理"
                ),
            },
            "ack_id": {
                "type": "string",
                "description": "可选：确认已执行的指令 ID（幂等）",
            },
        },
        "required": ["project"],
        "additionalProperties": False,
    },
}


# ---------------------------------------------------------------------------
# 错误类型


class RpcError(Exception):
    """JSON-RPC 协议层错误。"""

    def __init__(self, code: int, message: str, data: Any = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.data = data


class ToolError(Exception):
    """可以通过 MCP 工具结果（isError=true）返回给调用方的错误。"""


class ValidationError(ToolError):
    """notify 工具参数错误。"""


class ConfigError(ToolError):
    """配置文件读取或校验错误。"""


class CliUsageError(Exception):
    """CLI 参数校验失败：退出码 2（不是运行期发送/配置错误）。"""


class ChannelSendError(Exception):
    """通道发送失败；消息已脱敏，不包含配置中的敏感值。"""


# ---------------------------------------------------------------------------
# 通知对象与文本处理


@dataclass(frozen=True)
class Notification:
    task: str
    status: str
    summary: str
    sent_at: dt.datetime
    source: str | None = None
    details: str | None = None
    risk: str | None = None
    next_step: str | None = None
    project: str | None = None


@dataclass(frozen=True)
class SendResult:
    recipients: tuple[str, ...]
    subject: str


def truncate_field(value: str) -> str:
    """超过 4000 个 Unicode 字符时保留前 4000 个，标记不计入 4000。"""

    if len(value) > MAX_FIELD_CHARS:
        return value[:MAX_FIELD_CHARS] + TRUNCATION_MARKER
    return value


def _validate_text(
    name: str, value: Any, *, required: bool, errors: list[str]
) -> str | None:
    if value is None or (isinstance(value, str) and not value.strip()):
        if required:
            errors.append(f"必填参数 {name} 不能为空")
        return None
    if not isinstance(value, str):
        errors.append(f"参数 {name} 必须是字符串")
        return None
    return truncate_field(value)


def prepare_notification(
    arguments: Mapping[str, Any], sent_at: dt.datetime | None = None
) -> Notification:
    """校验工具参数并生成与通道无关的通知对象。"""

    if not isinstance(arguments, Mapping):
        raise ValidationError("参数错误：arguments 必须是 JSON 对象。")

    errors: list[str] = []
    allowed = {
        "task", "status", "summary", "source", "details", "risk", "next", "project"
    }
    unknown = sorted(set(arguments) - allowed)
    if unknown:
        errors.append("不支持的参数：" + "、".join(unknown))

    required_fields = ("task", "status", "summary")
    for name in required_fields:
        if name not in arguments:
            errors.append(f"缺少必填参数：{name}")

    values: dict[str, str | None] = {}
    for name in ("task", "summary"):
        if name in arguments:
            values[name] = _validate_text(
                name, arguments[name], required=True, errors=errors
            )

    status: str | None = None
    if "status" in arguments:
        raw_status = arguments["status"]
        if raw_status is None or (
            isinstance(raw_status, str) and not raw_status.strip()
        ):
            errors.append("必填参数 status 不能为空")
        elif not isinstance(raw_status, str):
            errors.append("参数 status 必须是字符串")
        elif raw_status not in VALID_STATUSES:
            errors.append("status 必须是 done、blocked、failed、question 之一")
        else:
            status = raw_status

    for name in ("source", "details", "risk", "next"):
        if name in arguments:
            values[name] = _validate_text(
                name, arguments[name], required=False, errors=errors
            )

    project: str | None = None
    if "project" in arguments and arguments["project"] is not None:
        raw_project = arguments["project"]
        if not isinstance(raw_project, str) or PROJECT_PATTERN.fullmatch(raw_project) is None:
            errors.append(PROJECT_RULE)
        else:
            project = raw_project

    if errors:
        raise ValidationError("参数错误：" + "；".join(errors) + "。")

    if sent_at is None:
        sent_at = dt.datetime.now().astimezone()

    return Notification(
        task=values["task"] or "",
        status=status or "",
        summary=values["summary"] or "",
        sent_at=sent_at,
        source=values.get("source"),
        details=values.get("details"),
        risk=values.get("risk"),
        next_step=values.get("next"),
        project=project,
    )


def _subject_text(value: str) -> str:
    """标题是单行邮件头：折叠换行和连续空白。正文内容不受影响。"""

    return re.sub(r"\s+", " ", value).strip()


def build_subject(notification: Notification) -> str:
    status = notification.status
    task = _subject_text(notification.task)
    if notification.source is not None:
        source = _subject_text(notification.source)
        return f"[{status}] [{source}] {task}"
    return f"[{status}] {task}"


def format_local_timestamp(value: dt.datetime) -> str:
    offset = value.utcoffset()
    if offset is None:
        raise ValueError("timestamp must be timezone-aware")
    total_seconds = int(offset.total_seconds())
    sign = "+" if total_seconds >= 0 else "-"
    total_seconds = abs(total_seconds)
    hours, remainder = divmod(total_seconds, 3600)
    minutes = remainder // 60
    return value.strftime("%Y-%m-%d %H:%M:%S") + f" {sign}{hours:02d}:{minutes:02d}"


def build_body(notification: Notification) -> str:
    lines = [
        f"任务：{notification.task}",
        f"状态：{notification.status}",
        f"摘要：{notification.summary}",
    ]
    if notification.source is not None:
        lines.append(f"来源：{notification.source}")
    if notification.details is not None:
        lines.append(f"详情：{notification.details}")
    if notification.risk is not None:
        lines.append(f"风险：{notification.risk}")
    if notification.next_step is not None:
        lines.append(f"下一步建议：{notification.next_step}")
    lines.append(f"发送时间：{format_local_timestamp(notification.sent_at)}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 配置读取与校验


def resolve_config_path(
    env: Mapping[str, str] | None = None, script_path: str | os.PathLike[str] | None = None
) -> Path:
    """优先读 AGENT_NOTIFY_CONFIG；相对路径相对脚本目录，不依赖 cwd。"""

    environment = os.environ if env is None else env
    script_file = Path(script_path if script_path is not None else __file__).resolve()
    base_dir = script_file.parent
    configured = environment.get(CONFIG_ENV)
    if isinstance(configured, str) and configured.strip():
        candidate = Path(configured.strip()).expanduser()
        if not candidate.is_absolute():
            candidate = base_dir / candidate
        return candidate.resolve()
    return base_dir / CONFIG_FILENAME


def _has_header_break(value: str) -> bool:
    return "\r" in value or "\n" in value


def _validate_wake_command_value(value: Any) -> list[str] | None:
    """校验 wake_command；None 与空数组表示关闭唤醒。返回规范化副本。"""

    if value is None:
        return None
    if not isinstance(value, list):
        raise ConfigError("配置错误：wake_command 必须是字符串数组。")
    if not value:
        return None
    if len(value) > WAKE_MAX_ARGS:
        raise ConfigError(f"配置错误：wake_command 最多允许 {WAKE_MAX_ARGS} 项。")
    if not isinstance(value[0], str) or not value[0].strip():
        raise ConfigError("配置错误：wake_command 第一项必须是非空字符串。")
    for index, item in enumerate(value):
        if not isinstance(item, str):
            raise ConfigError(f"配置错误：wake_command[{index}] 必须是字符串。")
        if len(item) > WAKE_MAX_ARG_CHARS:
            raise ConfigError(
                f"配置错误：wake_command[{index}] 超过 {WAKE_MAX_ARG_CHARS} 字符。"
            )
    return list(value)


def load_config(path: str | os.PathLike[str]) -> dict[str, Any]:
    """读取并校验配置文件；错误信息不包含字段值，更不会回显密码。"""

    config_path = Path(path)
    try:
        text = config_path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise ConfigError(
            f"配置错误：找不到配置文件 {config_path}。请复制 config.example.json 为 "
            "config.json，并填写发信账号与收件人。"
        ) from None
    except UnicodeDecodeError:
        raise ConfigError(
            f"配置错误：配置文件 {config_path} 不是 UTF-8 编码的文本。"
        ) from None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ConfigError(
            f"配置错误：无法读取配置文件 {config_path}：{detail}。"
        ) from None

    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"配置错误：配置文件 {config_path} 不是有效的 JSON：{exc.msg}"
            f"（第 {exc.lineno} 行，第 {exc.colno} 列）。"
        ) from None

    if not isinstance(raw, dict):
        raise ConfigError("配置错误：配置文件顶层必须是 JSON 对象。")

    required_fields = (
        "channel",
        "smtp_host",
        "smtp_port",
        "smtp_security",
        "username",
        "password",
        "from",
        "to",
    )
    missing = [name for name in required_fields if name not in raw]
    if missing:
        raise ConfigError("配置错误：缺少必填配置字段：" + "、".join(missing) + "。")

    errors: list[str] = []

    channel = raw.get("channel")
    if not isinstance(channel, str) or channel != "email":
        errors.append("channel 必须是 email（当前版本仅支持邮件通道）")

    smtp_host = raw.get("smtp_host")
    if not isinstance(smtp_host, str) or not smtp_host.strip():
        errors.append("smtp_host 必须是非空字符串")

    smtp_port = raw.get("smtp_port")
    if (
        isinstance(smtp_port, bool)
        or not isinstance(smtp_port, int)
        or not 1 <= smtp_port <= 65535
    ):
        errors.append("smtp_port 必须是 1 到 65535 之间的整数")

    smtp_security = raw.get("smtp_security")
    if smtp_security not in ("ssl", "starttls", "none"):
        errors.append("smtp_security 必须是 ssl、starttls 或 none")

    username = raw.get("username")
    if not isinstance(username, str) or not username.strip():
        errors.append("username 必须是非空字符串")

    password = raw.get("password")
    if not isinstance(password, str) or not password.strip():
        errors.append("password 必须是非空字符串")

    from_address = raw.get("from")
    if not isinstance(from_address, str) or not from_address.strip():
        errors.append("from 必须是非空字符串")
    elif _has_header_break(from_address):
        errors.append("from 不能包含换行")

    to_value = raw.get("to")
    recipients: list[str] = []
    if not isinstance(to_value, list) or not to_value:
        errors.append("to 必须是非空字符串组成的非空数组")
    else:
        for index, item in enumerate(to_value):
            if not isinstance(item, str) or not item.strip():
                errors.append(f"to[{index}] 必须是非空字符串")
            elif _has_header_break(item):
                errors.append(f"to[{index}] 不能包含换行")
            else:
                recipients.append(item)

    data_dir: str | None = None
    if "data_dir" in raw:
        raw_data_dir = raw.get("data_dir")
        if isinstance(raw_data_dir, str):
            if raw_data_dir.strip():
                data_dir = raw_data_dir
        elif raw_data_dir is not None:
            errors.append("data_dir 必须是非空字符串")

    wake_command: list[str] | None = None
    try:
        wake_command = _validate_wake_command_value(raw.get("wake_command"))
    except ConfigError as exc:
        errors.append(str(exc).removeprefix("配置错误：").rstrip("。"))

    if errors:
        raise ConfigError("配置错误：" + "；".join(errors) + "。")

    loaded: dict[str, Any] = {
        "channel": "email",
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_security": smtp_security,
        "username": username,
        "password": password,
        "from": from_address,
        "to": recipients,
    }
    if data_dir is not None:
        loaded["data_dir"] = data_dir
    if wake_command is not None:
        loaded["wake_command"] = wake_command
    return loaded


# ---------------------------------------------------------------------------
# v0.2.0 数据目录、文件锁、指令与限流


class FileLockBusy(Exception):
    """文件锁在超时内未能取得。"""


_process_lock_guard = threading.Lock()
_process_mutexes: dict[str, threading.Lock] = {}


def _process_mutex(path: Path) -> threading.Lock:
    key = os.path.normcase(str(path.resolve()))
    with _process_lock_guard:
        lock = _process_mutexes.get(key)
        if lock is None:
            lock = threading.Lock()
            _process_mutexes[key] = lock
        return lock


class FileLock:
    """进程内互斥 + 操作系统文件锁；非阻塞重试，超时可读报错。"""

    def __init__(self, path: str | os.PathLike[str], *, timeout: float = 5.0) -> None:
        self.path = Path(path)
        self.timeout = timeout
        self._handle: BinaryIO | None = None
        self._mutex: threading.Lock | None = None

    def acquire(self, timeout: float | None = None) -> "FileLock":
        wait = self.timeout if timeout is None else timeout
        deadline = time.monotonic() + max(0.0, float(wait))
        mutex = _process_mutex(self.path)
        if not mutex.acquire(timeout=max(0.0, deadline - time.monotonic())):
            raise FileLockBusy(str(self.path))
        handle: BinaryIO | None = None
        try:
            handle = self.path.open("a+b")
            if os.fstat(handle.fileno()).st_size == 0:
                handle.write(b"\0")
                handle.flush()
            while True:
                try:
                    handle.seek(0)
                    if os.name == "nt":
                        import msvcrt

                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        import fcntl

                        fcntl.flock(
                            handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB
                        )
                    self._handle = handle
                    self._mutex = mutex
                    return self
                except OSError:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        raise FileLockBusy(str(self.path))
                    time.sleep(min(0.05, remaining))
        except Exception:
            if handle is not None:
                try:
                    handle.close()
                except Exception:
                    pass
            try:
                mutex.release()
            except RuntimeError:
                pass
            raise

    def release(self) -> None:
        handle = self._handle
        mutex = self._mutex
        if handle is None:
            return
        try:
            handle.seek(0)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        except OSError:
            pass
        finally:
            try:
                handle.close()
            except Exception:
                pass
            self._handle = None
            self._mutex = None
            if mutex is not None:
                try:
                    mutex.release()
                except RuntimeError:
                    pass

    def __enter__(self) -> "FileLock":
        return self.acquire()

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
        self.release()
        return False


def _now_aware(value: Any = None) -> dt.datetime:
    if callable(value):
        value = value()
    if value is None:
        value = dt.datetime.now().astimezone()
    if not isinstance(value, dt.datetime):
        raise ToolError("内部错误：时钟值不是日期时间。")
    if value.tzinfo is None or value.utcoffset() is None:
        value = value.astimezone()
    return value


def _default_state() -> dict[str, Any]:
    return {
        "instructions_scan_version": INSTRUCTIONS_STATE_VERSION,
        "consumed_ids": [],
        "consumed_expires": {},
        "pending": None,
        "rate_limits": {},
        "warned_bad_lines": [],
    }


def _corrupt_state(path: Path) -> ToolError:
    return ToolError(
        f"状态文件损坏或无法读取：{path}。请手动检查或恢复该文件；"
        "本次未修改它，也不会自动重建。"
    )


def _parse_iso_aware(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _validate_instruction_data(
    data: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(data, dict):
        return None, "不是 JSON 对象"

    ident = data.get("id")
    if not isinstance(ident, str) or not ident.strip():
        return None, "id 必须是非空字符串"
    kind = data.get("type")
    if kind not in ("instruction", "wait_user", "stop"):
        return None, "type 必须是 instruction、wait_user 或 stop"
    text = data.get("text")
    if not isinstance(text, str) or not text.strip():
        return None, "text 必须是非空字符串"
    if len(text) > MAX_INSTRUCTION_CHARS:
        return None, f"text 超过 {MAX_INSTRUCTION_CHARS} 字"
    ts = _parse_iso_aware(data.get("ts"))
    if ts is None:
        return None, "ts 必须是带时区的 ISO 8601 时间"

    expires_raw = data.get("expires_at")
    if expires_raw is None:
        expires_at = ts + dt.timedelta(hours=24)
    else:
        expires_at = _parse_iso_aware(expires_raw)
        if expires_at is None:
            return None, "expires_at 必须是带时区的 ISO 8601 时间"

    reply_to = data.get("reply_to")
    if reply_to is not None:
        if not isinstance(reply_to, str) or not reply_to.strip():
            return None, "reply_to 必须是非空字符串"

    return {
        "id": ident,
        "type": kind,
        "text": text,
        "ts": ts,
        "expires_at": expires_at,
        "reply_to": reply_to,
    }, None


def _pending_from_instruction(instruction: Mapping[str, Any]) -> dict[str, Any]:
    pending: dict[str, Any] = {
        "id": instruction["id"],
        "type": instruction["type"],
        "text": instruction["text"],
        "ts": instruction["ts"].isoformat(),
        "expires_at": instruction["expires_at"].isoformat(),
    }
    if instruction.get("reply_to") is not None:
        pending["reply_to"] = instruction["reply_to"]
    return pending


def _validate_pending(
    raw: Any,
) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(raw, dict):
        return None, "pending 不是 JSON 对象"
    instruction, error = _validate_instruction_data(raw)
    if error is not None:
        return None, error
    if instruction["type"] != "instruction":
        return None, "pending 的 type 必须是 instruction"
    return instruction, None


def _read_legacy_state(raw: dict[str, Any], path: Path) -> dict[str, Any]:
    """校验 v1 状态并原样保留旧字段（不在此处迁移；notify 写回时仍是 v1 形态）。"""
    state: dict[str, Any] = {
        "instructions_scan_version": 1,
        "instructions_offset": 0,
        "instructions_prefix_sha256": None,
        "consumed_ids": [],
        "seen_ids": [],
        "pending": None,
        "rate_limits": {},
    }
    offset = raw.get("instructions_offset", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise _corrupt_state(path)
    state["instructions_offset"] = offset

    prefix_hash = raw.get("instructions_prefix_sha256")
    if prefix_hash is not None:
        if (
            not isinstance(prefix_hash, str)
            or len(prefix_hash) != 64
            or any(ch not in "0123456789abcdef" for ch in prefix_hash)
        ):
            raise _corrupt_state(path)
        state["instructions_prefix_sha256"] = prefix_hash

    for name in ("consumed_ids", "seen_ids"):
        value = raw.get(name, [])
        if not isinstance(value, list) or any(
            not isinstance(item, str) for item in value
        ):
            raise _corrupt_state(path)
        state[name] = list(value)

    pending = raw.get("pending")
    if pending is not None:
        _, error = _validate_pending(pending)
        if error is not None:
            raise _corrupt_state(path)
        state["pending"] = pending

    rate_limits = raw.get("rate_limits", {})
    if not isinstance(rate_limits, dict):
        raise _corrupt_state(path)
    cleaned: dict[str, dict[str, Any]] = {}
    for key, entry in rate_limits.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            raise _corrupt_state(path)
        at = entry.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            raise _corrupt_state(path)
        notification_id = entry.get("notification_id")
        if notification_id is not None and not isinstance(notification_id, str):
            raise _corrupt_state(path)
        item: dict[str, Any] = {"at": float(at)}
        if notification_id is not None:
            item["notification_id"] = notification_id
        cleaned[key] = item
    state["rate_limits"] = cleaned
    return state


def _is_sha256_hex(value: Any) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(ch in "0123456789abcdef" for ch in value)
    )


def _read_state(path: Path) -> dict[str, Any]:
    if not path.exists():
        return _default_state()
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return _default_state()
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        raise _corrupt_state(path) from None
    if not isinstance(raw, dict):
        raise _corrupt_state(path)
    version = raw.get("instructions_scan_version", 1)
    if isinstance(version, bool) or version not in (1, INSTRUCTIONS_STATE_VERSION):
        raise _corrupt_state(path)
    if version == 1:
        return _read_legacy_state(raw, path)

    state = _default_state()
    consumed = raw.get("consumed_ids")
    if not isinstance(consumed, list) or any(
        not isinstance(item, str) for item in consumed
    ):
        raise _corrupt_state(path)
    if len(set(consumed)) != len(consumed):
        raise _corrupt_state(path)
    state["consumed_ids"] = list(consumed)

    expires_raw = raw.get("consumed_expires")
    if not isinstance(expires_raw, dict) or set(expires_raw) != set(consumed):
        raise _corrupt_state(path)
    expires: dict[str, str] = {}
    for key, value in expires_raw.items():
        if not isinstance(key, str) or _parse_iso_aware(value) is None:
            raise _corrupt_state(path)
        expires[key] = value
    state["consumed_expires"] = expires

    pending = raw.get("pending")
    if pending is not None:
        _, error = _validate_pending(pending)
        if error is not None:
            raise _corrupt_state(path)
        state["pending"] = pending

    rate_limits = raw.get("rate_limits", {})
    if not isinstance(rate_limits, dict):
        raise _corrupt_state(path)
    cleaned: dict[str, dict[str, Any]] = {}
    for key, entry in rate_limits.items():
        if not isinstance(key, str) or not isinstance(entry, dict):
            raise _corrupt_state(path)
        at = entry.get("at")
        if isinstance(at, bool) or not isinstance(at, (int, float)):
            raise _corrupt_state(path)
        notification_id = entry.get("notification_id")
        if notification_id is not None and not isinstance(notification_id, str):
            raise _corrupt_state(path)
        item: dict[str, Any] = {"at": float(at)}
        if notification_id is not None:
            item["notification_id"] = notification_id
        cleaned[key] = item
    state["rate_limits"] = cleaned

    warned = raw.get("warned_bad_lines", [])
    if not isinstance(warned, list) or any(
        not _is_sha256_hex(item) for item in warned
    ):
        raise _corrupt_state(path)
    if len(set(warned)) != len(warned):
        raise _corrupt_state(path)
    state["warned_bad_lines"] = list(warned)
    return state


def _write_state(path: Path, state: Mapping[str, Any]) -> None:
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(
                state, handle, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            )
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, path)
        temporary = None
    except Exception as exc:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
        raise ToolError(
            f"状态文件写入失败（{type(exc).__name__}），本次未完成。"
        ) from None


def _ensure_directory(path: Path, label: str) -> None:
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法创建{label}：{detail}。本次未执行。") from None
    if not path.is_dir():
        raise ToolError(f"{label}不是目录：{path}。本次未执行。")


def _acquire_state_lock(data_dir: Path, project: str | None) -> FileLock:
    directory = data_dir / project if project is not None else data_dir
    _ensure_directory(directory, "项目数据目录" if project is not None else "数据目录")
    lock = FileLock(
        directory / ".state.lock", timeout=STATE_LOCK_TIMEOUT_SECONDS
    )
    try:
        lock.acquire()
    except FileLockBusy:
        label = "项目状态文件" if project is not None else "通知限流状态文件"
        raise ToolError(
            f"{label}被占用，等待锁超时"
            f"（{STATE_LOCK_TIMEOUT_SECONDS:g} 秒），本次未执行。"
        ) from None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法打开状态锁文件：{detail}。本次未执行。") from None
    return lock


def _read_config_data_dir(path: Path) -> str | None:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return None
    except UnicodeDecodeError:
        raise ConfigError(
            f"配置错误：配置文件 {path} 不是 UTF-8 编码的文本。"
        ) from None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ConfigError(
            f"配置错误：无法读取配置文件 {path}：{detail}。"
        ) from None
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ConfigError(
            f"配置错误：配置文件 {path} 不是有效的 JSON：{exc.msg}"
            f"（第 {exc.lineno} 行，第 {exc.colno} 列）。"
        ) from None
    if not isinstance(raw, dict):
        raise ConfigError("配置错误：配置文件顶层必须是 JSON 对象。")
    value = raw.get("data_dir")
    if value is None:
        return None
    if isinstance(value, str) and not value.strip():
        return None
    if not isinstance(value, str):
        raise ConfigError("配置错误：data_dir 必须是非空字符串。")
    return value


def resolve_data_dir(
    environment: Mapping[str, str] | None = None,
    *,
    config_path: str | os.PathLike[str] | None = None,
    config_data: Mapping[str, Any] | None = None,
    cwd: str | os.PathLike[str] | None = None,
    home: str | os.PathLike[str] | None = None,
    env: Mapping[str, str] | None = None,
) -> Path:
    """数据目录：环境变量 > 配置 data_dir > ~/agent-notify-data。"""

    if environment is None and env is not None:
        environment = env
    current_env = os.environ if environment is None else environment
    raw_env = current_env.get(DATA_DIR_ENV)
    if isinstance(raw_env, str) and raw_env.strip():
        candidate = Path(raw_env.strip()).expanduser()
        if not candidate.is_absolute():
            base = Path(cwd) if cwd is not None else Path.cwd()
            candidate = base / candidate
        return candidate.resolve()

    raw_config: Any = None
    if config_data is not None:
        raw_config = config_data.get("data_dir")
    elif config_path is not None:
        raw_config = _read_config_data_dir(Path(config_path))

    if raw_config is not None:
        if not isinstance(raw_config, str):
            raise ConfigError("配置错误：data_dir 必须是非空字符串。")
        if raw_config.strip():
            candidate = Path(raw_config.strip()).expanduser()
            if not candidate.is_absolute():
                if config_path is not None:
                    base = Path(config_path).expanduser().resolve().parent
                elif cwd is not None:
                    base = Path(cwd)
                else:
                    base = Path.cwd()
                candidate = base / candidate
            return candidate.resolve()

    base_home = Path(home) if home is not None else Path.home()
    return (base_home / DEFAULT_DATA_DIR_NAME).resolve()


def _rate_limit_key(project: str | None, task: str, status: str) -> str:
    parts = [project, task, status] if project is not None else [task, status]
    return json.dumps(parts, ensure_ascii=False, separators=(",", ":"))


def _prune_rate_limits(state: Mapping[str, Any], now_epoch: float) -> None:
    limits = state["rate_limits"]
    for key in list(limits):
        entry = limits[key]
        at = entry.get("at")
        if not isinstance(at, (int, float)) or isinstance(at, bool):
            del limits[key]
        elif now_epoch - float(at) >= RATE_LIMIT_WINDOW_SECONDS:
            del limits[key]


def _log_block(
    path: Path, heading: str, lines: list[str], at: dt.datetime
) -> None:
    timestamp = format_local_timestamp(at)
    content = f"\n## {timestamp} {heading}\n"
    content += "".join(f"- {line}\n" for line in lines)
    content += "\n"
    try:
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
            handle.flush()
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法写入项目日志：{detail}。本次未完成。") from None


def _notification_log_lines(
    notification: Notification, notification_id: str
) -> list[str]:
    lines = [
        f"通知编号：{notification_id}",
        f"任务：{notification.task}",
        f"状态：{notification.status}",
        f"摘要：{notification.summary}",
    ]
    optional = (
        ("来源", notification.source),
        ("详情", notification.details),
        ("风险", notification.risk),
        ("下一步建议", notification.next_step),
    )
    for label, value in optional:
        if value is not None:
            lines.append(f"{label}：{value}")
    return lines


def _instruction_log_lines(instruction: Mapping[str, Any]) -> list[str]:
    lines = [
        f"指令 ID：{instruction['id']}",
        f"类型：{instruction['type']}",
        f"正文：{instruction['text']}",
    ]
    if instruction.get("reply_to") is not None:
        lines.append(f"reply_to：{instruction['reply_to']}")
    return lines


def _consume_instruction(
    state: dict[str, Any], ident: str, expires_at: dt.datetime
) -> None:
    """把 ID 记入已消费；到期时间只延长不缩短。"""
    expires = state["consumed_expires"]
    if ident not in state["consumed_ids"]:
        state["consumed_ids"].append(ident)
        expires[ident] = expires_at.isoformat()
        return
    current = _parse_iso_aware(expires.get(ident))
    if current is None or expires_at > current:
        expires[ident] = expires_at.isoformat()


def _consumed_expiry(state: Mapping[str, Any], ident: str) -> dt.datetime | None:
    return _parse_iso_aware(state["consumed_expires"].get(ident))


def _prune_consumed(state: dict[str, Any], now: dt.datetime) -> bool:
    """按到期时间淘汰已消费 ID（不设数量上限）；返回状态是否有变化。"""
    expires = state["consumed_expires"]
    keep: list[str] = []
    for ident in state["consumed_ids"]:
        expiry = _parse_iso_aware(expires.get(ident))
        if expiry is not None and expiry > now:
            keep.append(ident)
    if len(keep) == len(state["consumed_ids"]):
        return False
    state["consumed_ids"] = keep
    state["consumed_expires"] = {ident: expires[ident] for ident in keep}
    return True


def _parse_instruction_lines(raw_file: bytes) -> list[dict[str, Any]]:
    """解析到最后一个换行符为止的完整行（半行留待补齐）。

    每条记录：start/end（字节偏移，end 含行尾换行符）、instruction（合法指令或 None）、
    error（坏行原因）、raw（去掉行尾 \\r 后的原始字节，用于坏行告警去重）。
    空行（含仅 \\r）忽略。
    """
    last_newline = raw_file.rfind(b"\n")
    if last_newline < 0:
        return []
    complete = raw_file[: last_newline + 1]
    records: list[dict[str, Any]] = []
    cursor = 0
    while cursor < len(complete):
        newline = complete.find(b"\n", cursor)
        start = cursor
        raw = complete[start:newline]
        cursor = newline + 1
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        if not raw:
            continue
        instruction: dict[str, Any] | None = None
        error: str | None = None
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            error = "无法按 UTF-8 解码"
        else:
            try:
                data = json.loads(text)
            except (json.JSONDecodeError, ValueError):
                error = "不是有效 JSON"
            else:
                instruction, error = _validate_instruction_data(data)
                if instruction is None:
                    error = error or "内容无效"
        records.append(
            {
                "start": start,
                "end": cursor,
                "instruction": instruction,
                "error": error,
                "raw": raw,
            }
        )
    return records


def _instruction_expires_by_id(
    records: list[dict[str, Any]],
) -> dict[str, dt.datetime]:
    expires_by_id: dict[str, dt.datetime] = {}
    for record in records:
        instruction = record["instruction"]
        if instruction is None:
            continue
        ident = instruction["id"]
        expires_at = instruction["expires_at"]
        current = expires_by_id.get(ident)
        if current is None or expires_at > current:
            expires_by_id[ident] = expires_at
    return expires_by_id


def _read_instruction_file(project_dir: Path) -> bytes:
    path = project_dir / "instructions.jsonl"
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return b""
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法读取指令文件：{detail}。") from None


def _migrate_legacy_state(
    project_dir: Path, legacy_state: dict[str, Any], now: dt.datetime
) -> tuple[dict[str, Any], list[tuple[str, list[str]]]]:
    """v1 → v2：旧 offset 前缀（仅哈希匹配时）∪ seen_ids ∪ consumed_ids 并入已消费。"""
    raw_file = _read_instruction_file(project_dir)
    records = _parse_instruction_lines(raw_file)
    expires_by_id = _instruction_expires_by_id(records)
    fallback_expiry = now + dt.timedelta(hours=24)
    pending = legacy_state.get("pending")
    pending_id: str | None = None
    if isinstance(pending, dict) and isinstance(pending.get("id"), str):
        pending_id = pending["id"]

    merged: list[str] = []
    expires: dict[str, str] = {}
    skipped_pending = False

    def merge(ident: str, expiry: dt.datetime) -> None:
        nonlocal skipped_pending
        if ident == pending_id:
            skipped_pending = True
            return
        if expiry <= now:
            return
        current = _parse_iso_aware(expires.get(ident))
        if ident in expires:
            if current is None or expiry > current:
                expires[ident] = expiry.isoformat()
            return
        merged.append(ident)
        expires[ident] = expiry.isoformat()

    offset = legacy_state.get("instructions_offset", 0)
    stored_hash = legacy_state.get("instructions_prefix_sha256")
    if offset > 0 and isinstance(stored_hash, str):
        if hashlib.sha256(raw_file[:offset]).hexdigest() == stored_hash:
            for record in records:
                if record["end"] > offset:
                    break
                instruction = record["instruction"]
                if instruction is None:
                    continue
                merge(instruction["id"], instruction["expires_at"])

    for ident in legacy_state.get("consumed_ids", []):
        merge(ident, expires_by_id.get(ident, fallback_expiry))
    for ident in legacy_state.get("seen_ids", []):
        merge(ident, expires_by_id.get(ident, fallback_expiry))

    state = _default_state()
    state["consumed_ids"] = merged
    state["consumed_expires"] = expires
    state["pending"] = legacy_state.get("pending")
    state["rate_limits"] = legacy_state.get("rate_limits", {})
    note = f"状态文件已升级到整文件扫描（v2）：并入 {len(merged)} 条已消费记录。"
    if skipped_pending:
        note += "当前 pending 指令不计入已消费，待 ack 或过期后再记入。"
    return state, [("状态升级", [note])]


def _scan_instructions(
    project_dir: Path,
    state: dict[str, Any],
    now: dt.datetime,
    *,
    skip_fingerprint: str | None = None,
) -> tuple[dict[str, Any] | None, list[tuple[str, list[str]]], bool, str | None]:
    logs: list[tuple[str, list[str]]] = []
    raw_file = _read_instruction_file(project_dir)
    fingerprint = hashlib.sha256(raw_file).hexdigest()
    if fingerprint == skip_fingerprint:
        return None, logs, _prune_consumed(state, now), fingerprint

    records = _parse_instruction_lines(raw_file)
    dirty = False

    warned = state["warned_bad_lines"]
    warned_set = set(warned)
    for record in records:
        if record["instruction"] is not None:
            continue
        digest = hashlib.sha256(record["raw"]).hexdigest()
        if digest in warned_set:
            continue
        logs.append(
            ("警告", [f"坏行（字节偏移 {record['start']}）：{record['error']}，已跳过。"])
        )
        warned.append(digest)
        warned_set.add(digest)
        dirty = True
    if len(warned) > MAX_WARNED_BAD_LINES:
        del warned[: -MAX_WARNED_BAD_LINES]

    consumed_set = set(state["consumed_ids"])
    for record in records:
        instruction = record["instruction"]
        if instruction is None:
            continue
        ident = instruction["id"]
        if ident in consumed_set:
            current = _parse_iso_aware(state["consumed_expires"].get(ident))
            if current is None or instruction["expires_at"] > current:
                state["consumed_expires"][ident] = instruction["expires_at"].isoformat()
                dirty = True
    if _prune_consumed(state, now):
        dirty = True
    consumed_set = set(state["consumed_ids"])

    pending = state.get("pending")
    pending_id = pending.get("id") if isinstance(pending, dict) else None
    for record in records:
        instruction = record["instruction"]
        if instruction is None:
            continue
        ident = instruction["id"]
        if ident in consumed_set:
            continue
        if pending_id is not None and ident == pending_id:
            continue
        if now >= instruction["expires_at"]:
            continue
        if instruction["type"] == "instruction":
            state["pending"] = _pending_from_instruction(instruction)
            logs.append(("指令送达", _instruction_log_lines(instruction)))
            return instruction, logs, True, fingerprint
        _consume_instruction(state, ident, instruction["expires_at"])
        logs.append(("指令送达", _instruction_log_lines(instruction)))
        return instruction, logs, True, fingerprint
    return None, logs, dirty, fingerprint


def _validate_wait_arguments(
    arguments: Mapping[str, Any],
) -> tuple[str, int, bool, str | None]:
    if not isinstance(arguments, Mapping):
        raise ValidationError("参数错误：arguments 必须是 JSON 对象。")
    unknown = sorted(set(arguments) - {"project", "timeout_seconds", "ack_id"})
    if unknown:
        raise ValidationError("参数错误：不支持的参数：" + "、".join(unknown) + "。")
    if "project" not in arguments:
        raise ValidationError("参数错误：缺少必填参数：project。")
    project = arguments.get("project")
    if not isinstance(project, str) or PROJECT_PATTERN.fullmatch(project) is None:
        raise ValidationError("参数错误：" + PROJECT_RULE)

    raw_timeout = arguments.get("timeout_seconds", WAIT_DEFAULT_SECONDS)
    if (
        isinstance(raw_timeout, bool)
        or not isinstance(raw_timeout, int)
        or raw_timeout < 0
    ):
        raise ValidationError(
            "参数错误：timeout_seconds 须为不小于 0 的整数。"
        )
    clamped = raw_timeout > WAIT_MAX_SECONDS
    timeout = min(raw_timeout, WAIT_MAX_SECONDS)

    ack_id = arguments.get("ack_id")
    if ack_id is not None:
        if not isinstance(ack_id, str) or not ack_id.strip():
            raise ValidationError("参数错误：ack_id 必须是非空字符串。")
    return project, timeout, clamped, ack_id


def _instruction_result_text(instruction: Mapping[str, Any]) -> str:
    payload: dict[str, Any] = {
        "status": "ok",
        "id": instruction["id"],
        "type": instruction["type"],
        "text": instruction["text"],
    }
    if instruction.get("reply_to") is not None:
        payload["reply_to"] = instruction["reply_to"]
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def _timeout_result_text(clamped: bool) -> str:
    payload: dict[str, Any] = {"status": "timeout"}
    if clamped:
        payload["clamped"] = True
        payload["timeout_seconds"] = WAIT_MAX_SECONDS
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


# ---------------------------------------------------------------------------
# v0.3.0 项目登记、只读状态与 instruct CLI


def _validate_project_name(project: Any) -> str:
    if not isinstance(project, str) or PROJECT_PATTERN.fullmatch(project) is None:
        raise ToolError("项目名不合法：" + PROJECT_RULE + "。")
    return project


def _registry_path(data_dir: Path) -> Path:
    return data_dir / PROJECTS_FILENAME


def _read_registry_file(data_dir: Path) -> dict[str, Any] | None:
    """严格只读；缺文件返回 None，损坏时报可读错误且不修改文件。"""

    path = _registry_path(data_dir)
    text: str | None = None
    try:
        for attempt in range(20):
            try:
                if not path.exists():
                    return None
                text = path.read_text(encoding="utf-8")
                break
            except PermissionError:
                # Windows 上 os.replace 期间，并发的只读 list 可能短暂遇到
                # 共享冲突；短暂重试，不把瞬时冲突当成损坏或权限永久错误。
                if attempt == 19:
                    raise
                time.sleep(0.01)
        assert text is not None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法读取项目登记表 {path}：{detail}。") from None
    except UnicodeDecodeError:
        raise ToolError(
            f"项目登记表损坏：{path} 不是 UTF-8 文本；未修改该文件。"
        ) from None
    try:
        raw = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ToolError(
            f"项目登记表损坏：{path} 不是有效 JSON（第 {exc.lineno} 行）。"
            "未修改该文件。"
        ) from None
    if not isinstance(raw, dict) or not isinstance(raw.get("projects"), list):
        raise ToolError(
            f"项目登记表损坏：{path} 顶层必须是含 projects 数组的对象；未修改该文件。"
        )
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    allowed_keys = {"project", "path", "registered_at"}
    for index, item in enumerate(raw["projects"]):
        if not isinstance(item, dict):
            raise ToolError(f"项目登记表损坏：projects[{index}] 不是对象；未修改该文件。")
        project = item.get("project")
        if (
            not isinstance(project, str)
            or PROJECT_PATTERN.fullmatch(project) is None
        ):
            raise ToolError(
                f"项目登记表损坏：projects[{index}].project 不是合法项目名；未修改该文件。"
            )
        unknown = set(item) - allowed_keys
        if unknown:
            raise ToolError(
                f"项目登记表损坏：项目 {project} 含不支持的字段；未修改该文件。"
            )
        if project in seen:
            raise ToolError(
                f"项目登记表损坏：项目 {project} 重复登记；未修改该文件。"
            )
        seen.add(project)
        project_path = item.get("path")
        if project_path is not None and (
            not isinstance(project_path, str) or not project_path.strip()
        ):
            raise ToolError(
                f"项目登记表损坏：项目 {project} 的 path 必须是非空字符串或 null；未修改该文件。"
            )
        registered_at = item.get("registered_at")
        if _parse_iso_aware(registered_at) is None:
            raise ToolError(
                f"项目登记表损坏：项目 {project} 的 registered_at 必须是带时区的 ISO 8601 时间；未修改该文件。"
            )
        entries.append(
            {
                "project": project,
                "path": project_path,
                "registered_at": registered_at,
            }
        )
    return {"projects": entries}


def _write_registry_file(data_dir: Path, registry: Mapping[str, Any]) -> None:
    path = _registry_path(data_dir)
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(registry, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        for attempt in range(20):
            try:
                os.replace(temporary, path)
                break
            except PermissionError:
                # 并发的只读列表可能正在短暂打开旧文件；有限重试后再报错。
                if attempt == 19:
                    raise
                time.sleep(0.01)
        temporary = None
    except Exception as exc:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
        raise ToolError(
            f"项目登记表写入失败（{type(exc).__name__}）；本次登记未完成。"
        ) from None


@contextmanager
def _acquire_registry_lock(data_dir: Path) -> Iterator[FileLock]:
    _ensure_directory(data_dir, "数据目录")
    lock = FileLock(
        data_dir / PROJECTS_LOCK_FILENAME, timeout=STATE_LOCK_TIMEOUT_SECONDS
    )
    try:
        lock.acquire()
    except FileLockBusy:
        raise ToolError(
            f"项目登记表被占用，等待锁超时（{STATE_LOCK_TIMEOUT_SECONDS:g} 秒），本次未执行。"
        ) from None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法打开项目登记表锁：{detail}。本次未执行。") from None
    try:
        yield lock
    finally:
        lock.release()


def _backfill_registry_locked(data_dir: Path) -> dict[str, Any] | None:
    """在已持有登记锁时读取；仅在 projects.json 缺失时补登记一次。"""

    registry = _read_registry_file(data_dir)
    if registry is not None:
        return registry
    try:
        project_dirs = sorted(
            (
                item
                for item in data_dir.iterdir()
                if item.is_dir()
                and PROJECT_PATTERN.fullmatch(item.name) is not None
            ),
            key=lambda item: item.name,
        )
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法扫描数据目录以补登记：{detail}。") from None
    if not project_dirs:
        return None
    now = _now_aware()
    entries = [
        {
            "project": item.name,
            "path": None,
            "registered_at": now.isoformat(timespec="seconds"),
        }
        for item in project_dirs
    ]
    for item in project_dirs:
        _log_block(
            item / "log.md",
            "补登记",
            ["首次启动自动补登记（v0.3.0 兼容旧数据目录）；项目路径未绑定。"],
            now,
        )
    registry = {"projects": entries}
    _write_registry_file(data_dir, registry)
    return registry


def _ensure_registry_ready(data_dir: Path) -> dict[str, Any] | None:
    """脏读路径：不创建数据目录；表缺失且无旧项目目录时不写任何文件。"""

    if not data_dir.is_dir():
        return None
    path = _registry_path(data_dir)
    if path.exists():
        return _read_registry_file(data_dir)
    # 先确认确有旧项目目录再取锁，避免空目录下的启动也留下锁文件。
    try:
        has_projects = any(
            item.is_dir() and PROJECT_PATTERN.fullmatch(item.name) is not None
            for item in data_dir.iterdir()
        )
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法读取数据目录：{detail}。") from None
    if not has_projects:
        return None
    with _acquire_registry_lock(data_dir):
        return _backfill_registry_locked(data_dir)


def _reconcile_registry_at_startup(data_dir: Path) -> None:
    """MCP 启动时仅在 projects.json 缺失的首次初始化中补登记。"""

    # 已有登记表时不再扫描目录：unregister 留下的数据目录不得被自动登记回来。
    _ensure_registry_ready(data_dir)


def _require_registered(data_dir: Path, project: str) -> dict[str, Any]:
    registry = _ensure_registry_ready(data_dir)
    if registry is not None:
        for entry in registry["projects"]:
            if entry["project"] == project:
                return entry
    raise ToolError(
        f"项目未登记：{project}。请先运行：python agent_notify.py register {project}"
        "（可用 --path 绑定项目目录）。"
    )


def _ensure_project_storage(data_dir: Path, project: str) -> Path:
    directory = data_dir / project
    _ensure_directory(directory, "项目数据目录")
    instructions = directory / "instructions.jsonl"
    try:
        with instructions.open("ab"):
            pass
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法创建指令文件：{detail}。本次未完成。") from None
    return directory


def _protocol_snippet(project: str) -> str:
    lines = [
        PROTOCOL_START_MARKER,
        "",
        "## Agent Notify 通知协议",
        "",
        f"- 本项目在 Agent Notify 中的 `project` 标识为：`{project}`。",
        "- 新会话开始时，先调用 `wait_instruction`（`project` 填本标识，`timeout_seconds=0`）检查是否有预置指令；有则按指令执行，无则正常开工。",
        "- 任务完成、卡住、失败或有问题时，调用 `notify` 通知（`project` 填本标识）后停下：不要调用 `wait_instruction` 等待，也不要续等或轮询；新指令由 Muse 派活插件唤醒本会话后领取。",
        "- 收到唤醒消息或 `instruction` 后，调用 `wait_instruction`（`project` 填本标识，`timeout_seconds=0`）非阻塞领取指令正文并执行；执行完再调用 `wait_instruction`（`project` 同上，`timeout_seconds=0`，`ack_id` 填刚执行的指令 ID）确认，随后调用 `notify` 回报并停下；`wait_user` / `stop` 返回即停，无需 ack；同一条指令只执行一次；若没有收到唤醒，保持停下，不要轮询或反复调用 `wait_instruction`。",
        "- 未获得明确批准，不执行 commit、push、创建远程仓库等操作。",
        "- 不读取 `config.json`；不把密码、账号、密钥等敏感信息写入通知内容。",
        PROTOCOL_END_MARKER,
    ]
    return "\n".join(lines) + "\n"


def _append_protocol_if_missing(path: Path, project: str) -> bool:
    try:
        if path.exists():
            existing = path.read_text(encoding="utf-8")
        else:
            existing = ""
    except UnicodeDecodeError:
        raise ToolError(
            f"无法写入协作协议：{path} 不是 UTF-8 文本；未修改该文件。"
        ) from None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法读取 {path} 以追加协作协议：{detail}。") from None
    if PROTOCOL_START_MARKER in existing:
        return False
    separator = "\n" if existing else ""
    try:
        with path.open("a", encoding="utf-8", newline="\n") as handle:
            handle.write(separator + _protocol_snippet(project))
            handle.flush()
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法追加协作协议到 {path}：{detail}。") from None
    return True


def _normalize_registered_path(raw: str) -> Path:
    if not isinstance(raw, str) or not raw.strip():
        raise ToolError("参数错误：--path 必须是非空路径。")
    candidate = Path(raw).expanduser()
    if not candidate.is_absolute():
        candidate = Path.cwd() / candidate
    try:
        candidate = candidate.resolve()
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法解析 --path 指向的目录：{detail}。") from None
    if not candidate.is_dir():
        raise ToolError(f"--path 不存在或不是目录：{candidate}。未修改任何项目登记。")
    return candidate


def _same_path(left: str, right: Path) -> bool:
    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(
        os.path.normpath(str(right))
    )


def register_project(
    project: str,
    path: str | os.PathLike[str] | None = None,
    *,
    data_dir: Path,
    now: Any = None,
) -> dict[str, Any]:
    project = _validate_project_name(project)
    normalized = _normalize_registered_path(str(path)) if path is not None else None
    _ensure_directory(data_dir, "数据目录")
    with _acquire_registry_lock(data_dir):
        registry = _backfill_registry_locked(data_dir)
        if registry is None:
            registry = {"projects": []}
        entries: list[dict[str, Any]] = registry["projects"]
        entry = next((item for item in entries if item["project"] == project), None)
        is_new = entry is None
        changed = False
        protocol_written = False
        if entry is None:
            entry = {
                "project": project,
                "path": str(normalized) if normalized is not None else None,
                "registered_at": _now_aware(now).isoformat(timespec="seconds"),
            }
            changed = True
        elif normalized is not None:
            stored_path = entry.get("path")
            if stored_path is not None and not _same_path(stored_path, normalized):
                raise ToolError(
                    f"项目 {project} 已登记到其他路径，不能覆盖；未修改登记表。"
                )
            if stored_path is None:
                entry["path"] = str(normalized)
                changed = True
        try:
            _ensure_project_storage(data_dir, project)
            if normalized is not None:
                protocol_written = _append_protocol_if_missing(
                    normalized / AGENTS_FILENAME, project
                )
        except ToolError as exc:
            raise ToolError(
                f"{exc} 注意：项目数据目录或 instructions.jsonl 可能已创建；"
                "项目登记表尚未更新，可直接重试 register（重复执行是安全的）。"
            ) from None
        if changed:
            if is_new:
                entries.append(entry)
            try:
                _write_registry_file(data_dir, registry)
            except ToolError as exc:
                raise ToolError(
                    f"{exc} 注意：项目数据目录与 instructions.jsonl 可能已创建，"
                    "项目 AGENTS.md 中的协议片段可能已写入；项目登记表尚未更新，"
                    "可直接重试 register（重复执行是安全的）。"
                ) from None
    return {
        "created": is_new,
        "path_changed": changed and not is_new,
        "protocol_written": protocol_written,
        "entry": entry,
    }


def unregister_project(project: str, *, data_dir: Path) -> None:
    project = _validate_project_name(project)
    # 先严格只读预检，确保对确定未登记的项目不创建锁文件或任何其他文件。
    registry = _read_registry_file(data_dir)
    if registry is None or not any(
        item["project"] == project for item in registry["projects"]
    ):
        # 没有登记表时，可能需要先按 Q2 补登记旧目录；仅当确有旧项目目录才取锁写入。
        if registry is None and data_dir.is_dir():
            try:
                has_projects = any(
                    item.is_dir()
                    and PROJECT_PATTERN.fullmatch(item.name) is not None
                    for item in data_dir.iterdir()
                )
            except OSError as exc:
                detail = exc.strerror or type(exc).__name__
                raise ToolError(f"无法读取数据目录：{detail}。") from None
            if has_projects:
                with _acquire_registry_lock(data_dir):
                    registry = _backfill_registry_locked(data_dir)
            if registry is None or not any(
                item["project"] == project for item in registry["projects"]
            ):
                raise ToolError(f"项目未登记：{project}。未修改任何文件。")
        else:
            raise ToolError(f"项目未登记：{project}。未修改任何文件。")
    with _acquire_registry_lock(data_dir):
        registry = _read_registry_file(data_dir)
        if registry is None:
            raise ToolError(f"项目未登记：{project}。未修改任何文件。")
        remaining = [
            item for item in registry["projects"] if item["project"] != project
        ]
        if len(remaining) == len(registry["projects"]):
            raise ToolError(f"项目未登记：{project}。未修改任何文件。")
        _write_registry_file(data_dir, {"projects": remaining})


def _parse_log_blocks(path: Path) -> list[dict[str, Any]]:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return []
    except UnicodeDecodeError:
        raise ToolError(f"项目日志损坏：{path} 不是 UTF-8 文本。") from None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法读取项目日志：{detail}。") from None
    blocks: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    heading_re = re.compile(
        r"^## (\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{2}:\d{2}) (.+)$"
    )
    for line in text.splitlines():
        matched = heading_re.match(line)
        if matched:
            current = {
                "time": matched.group(1),
                "title": matched.group(2),
                "lines": [],
            }
            blocks.append(current)
        elif current is not None and line.startswith("- "):
            current["lines"].append(line[2:])
    return blocks


def _is_waiter_active(project_dir: Path) -> bool:
    """只读探测等待锁是否被占用；不创建、不截断、不写入锁文件。"""

    path = project_dir / ".waiter.lock"
    try:
        size = path.stat().st_size
    except OSError:
        return False
    mutex = _process_mutex(path)
    if mutex.locked():
        return True
    if size == 0:
        return False
    handle: BinaryIO | None = None
    try:
        handle = path.open("r+b")
        handle.seek(0)
        if os.name == "nt":
            import msvcrt

            try:
                msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
            except OSError:
                return True
            msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            return False
        import fcntl

        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return True
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
        return False
    except OSError:
        return True
    finally:
        if handle is not None:
            handle.close()


def _project_stats(
    data_dir: Path, project: str, *, now: dt.datetime
) -> dict[str, Any]:
    directory = data_dir / project
    if not directory.is_dir():
        raise ToolError(f"项目数据目录缺失：{directory}。")
    state_path = directory / "state.json"
    state = _read_state(state_path)
    seen = set(state.get("seen_ids", [])) | set(state["consumed_ids"])
    pending = state["pending"]
    pending_ids: list[str] = []
    if isinstance(pending, dict) and isinstance(pending.get("id"), str):
        pending_expires = _parse_iso_aware(pending.get("expires_at"))
        if pending_expires is not None and now < pending_expires:
            pending_ids.append(pending["id"])
    pending_set = set(pending_ids)
    waiting = 0
    instructions_path = directory / "instructions.jsonl"
    try:
        data = instructions_path.read_bytes() if instructions_path.exists() else b""
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法读取指令文件：{detail}。") from None
    last_newline = data.rfind(b"\n")
    complete = data[: last_newline + 1] if last_newline >= 0 else b""
    encountered: set[str] = set()
    for raw_line in complete.split(b"\n")[:-1]:
        if raw_line.endswith(b"\r"):
            raw_line = raw_line[:-1]
        if not raw_line:
            continue
        try:
            value = json.loads(raw_line.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        instruction, error = _validate_instruction_data(value)
        if error is not None or instruction is None:
            continue
        ident = instruction["id"]
        if ident in encountered:
            continue
        encountered.add(ident)
        if ident in seen or ident in pending_set:
            continue
        if now >= instruction["expires_at"]:
            continue
        waiting += 1
    blocks = _parse_log_blocks(directory / "log.md")
    last_notification: dict[str, str] | None = None
    for block in blocks:
        title = block["title"]
        if title == "通知":
            last_notification = {"time": block["time"], "status": "未知"}
        elif title == "通知结果":
            result_text = next(
                (line for line in block["lines"] if line.startswith("结果：")),
                "",
            )
            if "失败" in result_text:
                status = "失败"
            elif "成功" in result_text or "接受" in result_text:
                status = "成功（服务器已接受）"
            else:
                status = "未知"
            last_notification = {"time": block["time"], "status": status}
    recent: list[dict[str, str]] = []
    for block in reversed(blocks[-5:]):
        first_line = block["lines"][0] if block["lines"] else ""
        if len(first_line) > 100:
            first_line = first_line[:100] + "…"
        recent.append(
            {"time": block["time"], "title": block["title"], "summary": first_line}
        )
    return {
        "waiting": waiting,
        "pending_ids": pending_ids,
        "pending_count": len(pending_ids),
        "total": waiting + len(pending_ids),
        "waiter_active": _is_waiter_active(directory),
        "last_notification": last_notification,
        "recent": recent,
    }


def list_projects(data_dir: Path, *, now: Any = None) -> list[dict[str, Any]]:
    """只读列出登记项目；单项目统计错误保留在该行，不写任何文件。"""

    registry = _read_registry_file(data_dir)
    if registry is None:
        return []
    current = _now_aware(now)
    rows: list[dict[str, Any]] = []
    for entry in registry["projects"]:
        row = dict(entry)
        try:
            row["stats"] = _project_stats(data_dir, entry["project"], now=current)
            row["error"] = None
        except ToolError as exc:
            row["stats"] = None
            row["error"] = str(exc)
        rows.append(row)
    rows.sort(key=lambda row: row["project"])
    return rows


def status_projects(
    data_dir: Path,
    project: str | None = None,
    *,
    now: Any = None,
) -> tuple[list[dict[str, Any]], bool]:
    """只读汇总；返回 (rows, had_row_error)。指定项目未登记直接报错。"""

    rows = list_projects(data_dir, now=now)
    if project is not None:
        project = _validate_project_name(project)
        registry = _read_registry_file(data_dir)
        if registry is None or not any(
            item["project"] == project for item in registry["projects"]
        ):
            raise ToolError(
                f"项目未登记：{project}。请先运行 register {project}。未修改任何文件。"
            )
        rows = [row for row in rows if row["project"] == project]
    return rows, any(row["error"] is not None for row in rows)


def _read_wake_command_tolerant(config_path: Path) -> list[str] | None:
    """instruct 用：完整校验配置；无效时由调用方只警告并跳过唤醒。"""

    # instruct 的指令写入本身不依赖 SMTP。但配置存在且可解析时，SMTP 字段
    # 或 wake_command 非法都不得触发唤醒，应告警后把本次唤醒当作跳过。
    try:
        with config_path.open("rb"):
            pass
    except FileNotFoundError:
        return None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ConfigError(
            f"配置错误：无法读取配置文件 {config_path}：{detail}。"
        ) from None
    return load_config(config_path).get("wake_command")


def _run_wake_command(command: list[str]) -> str | None:
    try:
        completed = subprocess.run(
            command,
            shell=False,
            timeout=WAKE_TIMEOUT_SECONDS,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    except subprocess.TimeoutExpired:
        return f"wake_command 超过 {WAKE_TIMEOUT_SECONDS} 秒，已终止；跳过唤醒"
    except FileNotFoundError:
        return "wake_command 找不到可执行文件；跳过唤醒"
    except (OSError, ValueError) as exc:
        return f"wake_command 无法启动（{type(exc).__name__}）；跳过唤醒"
    if completed.returncode != 0:
        return f"wake_command 退出码 {completed.returncode}；跳过唤醒"
    return None


def execute_instruct(
    project: str,
    text: str,
    *,
    instruction_type: str = "instruction",
    reply_to: str | None = None,
    expires_hours: Any = 24,
    data_dir: str | os.PathLike[str] | None = None,
    config_path: str | os.PathLike[str] | None = None,
    now: Any = None,
) -> dict[str, Any]:
    """写入一条负责人指令；唤醒失败只记 stderr 警告，不回滚指令。"""

    project = _validate_project_name(project)
    if not isinstance(text, str) or not text.strip():
        raise ToolError("指令正文不能为空。")
    if len(text) > MAX_INSTRUCTION_CHARS:
        raise ToolError(
            f"指令正文超过 {MAX_INSTRUCTION_CHARS} 字符，未写入；请拆分或精简。"
        )
    if instruction_type not in ("instruction", "wait_user", "stop"):
        raise ToolError("指令类型必须是 instruction、wait_user 或 stop。")
    if reply_to is not None and (
        not isinstance(reply_to, str) or not reply_to.strip()
    ):
        raise ToolError("--reply-to 必须是非空字符串。")
    if (
        isinstance(expires_hours, bool)
        or not isinstance(expires_hours, int)
        or not MIN_EXPIRES_HOURS <= expires_hours <= MAX_EXPIRES_HOURS
    ):
        raise ToolError(
            f"--expires-hours 必须是 {MIN_EXPIRES_HOURS}–{MAX_EXPIRES_HOURS} 的整数。"
        )
    current = _now_aware(now)
    resolved_config = (
        Path(config_path) if config_path is not None else resolve_config_path()
    )
    resolved_data = (
        Path(data_dir).resolve()
        if data_dir is not None
        else resolve_data_dir(config_path=resolved_config)
    )
    _require_registered(resolved_data, project)
    lock = _acquire_state_lock(resolved_data, project)
    try:
        project_dir = _ensure_project_storage(resolved_data, project)
        instructions = project_dir / "instructions.jsonl"
        try:
            raw = instructions.read_bytes()
        except OSError as exc:
            detail = exc.strerror or type(exc).__name__
            raise ToolError(f"无法读取指令文件：{detail}。本次未写入。") from None
        existing_ids: set[str] = set()
        for line in raw.split(b"\n"):
            if not line.strip():
                continue
            try:
                value = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
                continue
            if isinstance(value, dict) and isinstance(value.get("id"), str):
                existing_ids.add(value["id"])
        stamp = current.strftime("%Y%m%d-%H%M%S")
        for _ in range(100):
            ident = f"instr-{stamp}-{secrets.token_hex(3)}"
            if ident not in existing_ids:
                break
        else:
            raise ToolError("无法生成唯一指令 ID，本次未写入；请重试。")
        entry: dict[str, Any] = {
            "id": ident,
            "type": instruction_type,
            "text": text,
            "ts": current.isoformat(),
            "expires_at": (
                current + dt.timedelta(hours=expires_hours)
            ).isoformat(),
        }
        if reply_to is not None:
            entry["reply_to"] = reply_to
        payload = (
            json.dumps(entry, ensure_ascii=False, separators=(",", ":")) + "\n"
        ).encode("utf-8")
        prefix = b"" if not raw or raw.endswith(b"\n") else b"\n"
        try:
            with instructions.open("ab") as handle:
                handle.write(prefix + payload)
                handle.flush()
        except OSError as exc:
            detail = exc.strerror or type(exc).__name__
            raise ToolError(f"无法写入指令文件：{detail}。本次指令未写入。") from None
    finally:
        lock.release()

    wake_attempted = False
    wake_warning: str | None = None
    try:
        wake_command = _read_wake_command_tolerant(resolved_config)
    except ConfigError as exc:
        wake_command = None
        wake_warning = f"{exc} 指令已写入，但跳过唤醒。"
    if wake_command is not None:
        wake_attempted = True
        wake_warning = _run_wake_command(wake_command)
    if wake_warning is not None:
        print(f"[agent-notify] 警告：{wake_warning}", file=sys.stderr)
    return {
        "id": ident,
        "path": str(instructions),
        "type": instruction_type,
        "expires_at": entry["expires_at"],
        "wake_attempted": wake_attempted,
        "wake_warning": wake_warning,
    }


_waiter_guard = threading.Lock()
_active_waiters: set[str] = set()


def execute_wait_instruction(
    arguments: Mapping[str, Any],
    *,
    cancel_event: threading.Event | None = None,
    shutdown_event: threading.Event | None = None,
    data_dir: str | os.PathLike[str] | None = None,
    now: Any = None,
) -> str | None:
    """等待或领取项目指令；取消/EOF 返回 None，其余返回紧凑 JSON 文本。

    timeout_seconds=0 时非阻塞：只领取不等待。
    """

    project, timeout, clamped, ack_id = _validate_wait_arguments(arguments)
    if cancel_event is None:
        cancel_event = threading.Event()
    if shutdown_event is None:
        shutdown_event = threading.Event()
    if cancel_event.is_set() or shutdown_event.is_set():
        return None

    if data_dir is None:
        if os.environ.get(DATA_DIR_ENV, "").strip():
            resolved_data_dir = resolve_data_dir()
        else:
            resolved_data_dir = resolve_data_dir(
                config_path=resolve_config_path()
            )
    else:
        resolved_data_dir = Path(data_dir).expanduser().resolve()
    project_dir = resolved_data_dir / project
    _require_registered(resolved_data_dir, project)
    _ensure_directory(resolved_data_dir, "数据目录")
    _ensure_directory(project_dir, "项目数据目录")

    waiter_key = f"{os.path.normcase(str(resolved_data_dir))}|{project}"
    with _waiter_guard:
        if waiter_key in _active_waiters:
            raise ToolError("同一项目已有等待者，本次未开始等待。")
        _active_waiters.add(waiter_key)

    waiter_lock: FileLock | None = None
    try:
        try:
            waiter_lock = FileLock(
                project_dir / ".waiter.lock", timeout=0
            ).acquire()
        except FileLockBusy:
            raise ToolError("同一项目已有等待者，本次未开始等待。") from None
        except OSError as exc:
            detail = exc.strerror or type(exc).__name__
            raise ToolError(
                f"无法获取等待者锁：{detail}。本次未开始等待。"
            ) from None

        deadline = time.monotonic() + timeout
        ack_handled = False
        last_fingerprint: str | None = None
        while True:
            if cancel_event.is_set() or shutdown_event.is_set():
                return None

            result_instruction: dict[str, Any] | None = None
            logs: list[tuple[str, list[str]]] = []
            dirty = False
            now_value = _now_aware(now)
            lock = _acquire_state_lock(resolved_data_dir, project)
            try:
                if cancel_event.is_set() or shutdown_event.is_set():
                    return None
                state = _read_state(project_dir / "state.json")

                if state.get("instructions_scan_version", 1) != INSTRUCTIONS_STATE_VERSION:
                    state, migration_logs = _migrate_legacy_state(
                        project_dir, state, now_value
                    )
                    logs.extend(migration_logs)
                    dirty = True
                    last_fingerprint = None

                pending_raw = state.get("pending")
                if pending_raw is not None:
                    pending_inst, error = _validate_pending(pending_raw)
                    if error is not None:
                        raise _corrupt_state(project_dir / "state.json")
                    if now_value >= pending_inst["expires_at"]:
                        state["pending"] = None
                        _consume_instruction(
                            state, pending_inst["id"], pending_inst["expires_at"]
                        )
                        _prune_consumed(state, now_value)
                        logs.append(
                            (
                                "警告",
                                [f"待确认指令已过期，已丢弃：{pending_inst['id']}。"],
                            )
                        )
                        dirty = True
                        last_fingerprint = None

                if not ack_handled:
                    ack_handled = True
                    pending_raw = state.get("pending")
                    if ack_id is not None:
                        if pending_raw is not None:
                            pending_inst, error = _validate_pending(pending_raw)
                            if error is not None:
                                raise _corrupt_state(project_dir / "state.json")
                            if ack_id == pending_inst["id"]:
                                state["pending"] = None
                                _consume_instruction(
                                    state, ack_id, pending_inst["expires_at"]
                                )
                                logs.append(("指令确认", [f"ack：{ack_id}"]))
                                dirty = True
                                last_fingerprint = None
                            else:
                                raise ToolError(
                                    "参数错误：ack_id 与当前待确认指令不匹配，"
                                    "本次未确认任何指令。"
                                )
                        elif ack_id in state["consumed_ids"] and (
                            (expiry := _consumed_expiry(state, ack_id)) is not None
                            and expiry > now_value
                        ):
                            logs.append(("指令确认", [f"ack：{ack_id}（幂等）"]))
                        else:
                            raise ToolError(
                                "参数错误：ack_id 不存在或尚未送达，无法确认。"
                            )

                pending_raw = state.get("pending")
                if pending_raw is not None:
                    pending_inst, error = _validate_pending(pending_raw)
                    if error is not None:
                        raise _corrupt_state(project_dir / "state.json")
                    result_instruction = pending_inst
                else:
                    instruction, scan_logs, scan_dirty, fingerprint = _scan_instructions(
                        project_dir,
                        state,
                        now_value,
                        skip_fingerprint=last_fingerprint,
                    )
                    last_fingerprint = fingerprint
                    logs.extend(scan_logs)
                    dirty = dirty or scan_dirty
                    result_instruction = instruction

                for heading, lines in logs:
                    _log_block(
                        project_dir / "log.md", heading, lines, now_value
                    )
                if dirty or result_instruction is not None:
                    _write_state(project_dir / "state.json", state)
            finally:
                lock.release()

            if cancel_event.is_set() or shutdown_event.is_set():
                return None
            if result_instruction is not None:
                return _instruction_result_text(result_instruction)

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return _timeout_result_text(clamped)
            cancel_event.wait(min(remaining, 1.0))

    finally:
        if waiter_lock is not None:
            waiter_lock.release()
        with _waiter_guard:
            _active_waiters.discard(waiter_key)


# ---------------------------------------------------------------------------
# 可插拔通道接口与邮件通道


@dataclass(frozen=True)
class EmailConfig:
    smtp_host: str
    smtp_port: int
    smtp_security: str
    username: str
    password: str = field(repr=False)
    from_address: str
    to: tuple[str, ...]

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "EmailConfig":
        return cls(
            smtp_host=data["smtp_host"],
            smtp_port=data["smtp_port"],
            smtp_security=data["smtp_security"],
            username=data["username"],
            password=data["password"],
            from_address=data["from"],
            to=tuple(data["to"]),
        )


class Channel(ABC):
    """通道接口：工具层只传与通道无关的 Notification。"""

    @abstractmethod
    def send(self, notification: Notification) -> SendResult:
        raise NotImplementedError


def _redact(text: str, config: EmailConfig) -> str:
    secrets = [
        config.password,
        config.username,
        config.from_address,
        config.smtp_host,
        *config.to,
    ]
    for secret in sorted({item for item in secrets if item}, key=len, reverse=True):
        flags = 0 if secret == config.password else re.IGNORECASE
        text = re.sub(re.escape(secret), "***", text, flags=flags)
    return text


def _describe_exception(exc: BaseException, config: EmailConfig) -> str:
    detail = str(exc)
    text = type(exc).__name__ + (f": {detail}" if detail else "")
    return _redact(text, config)


class EmailChannel(Channel):
    """SMTP 邮件通道：ssl / starttls / none，所有模式均登录，15 秒操作超时，不重试。"""

    def __init__(self, config: EmailConfig) -> None:
        self.config = config

    def send(self, notification: Notification) -> SendResult:
        config = self.config
        subject = build_subject(notification)
        body = build_body(notification)

        message = EmailMessage()
        message["Subject"] = subject
        message["From"] = config.from_address
        message["To"] = ", ".join(config.to)
        message["Date"] = formatdate(localtime=True)
        message["Message-ID"] = make_msgid()
        message.set_content(body, subtype="plain", charset="utf-8")

        context = ssl.create_default_context()
        to_addrs = list(config.to)
        try:
            if config.smtp_security == "ssl":
                with smtplib.SMTP_SSL(
                    host=config.smtp_host,
                    port=config.smtp_port,
                    timeout=SMTP_TIMEOUT_SECONDS,
                    context=context,
                ) as smtp:
                    smtp.ehlo()
                    smtp.login(config.username, config.password)
                    refused = smtp.send_message(
                        message, from_addr=config.from_address, to_addrs=to_addrs
                    )
            elif config.smtp_security == "starttls":
                with smtplib.SMTP(
                    host=config.smtp_host,
                    port=config.smtp_port,
                    timeout=SMTP_TIMEOUT_SECONDS,
                ) as smtp:
                    smtp.ehlo()
                    smtp.starttls(context=context)
                    smtp.ehlo()
                    smtp.login(config.username, config.password)
                    refused = smtp.send_message(
                        message, from_addr=config.from_address, to_addrs=to_addrs
                    )
            else:
                with smtplib.SMTP(
                    host=config.smtp_host,
                    port=config.smtp_port,
                    timeout=SMTP_TIMEOUT_SECONDS,
                ) as smtp:
                    smtp.ehlo()
                    smtp.login(config.username, config.password)
                    refused = smtp.send_message(
                        message, from_addr=config.from_address, to_addrs=to_addrs
                    )
        except Exception as exc:  # SMTP、TLS、认证、超时等都不向调用方抛堆栈
            raise ChannelSendError(_describe_exception(exc, config)) from exc

        if refused:
            raise ChannelSendError(
                f"部分收件人被服务器拒绝（{len(refused)} 个），无法确认全部收件人已接收"
            )
        return SendResult(recipients=tuple(config.to), subject=subject)


def _create_email_channel(config: Mapping[str, Any]) -> Channel:
    return EmailChannel(EmailConfig.from_mapping(config))


CHANNEL_FACTORIES: dict[str, Any] = {"email": _create_email_channel}


def create_channel(config: Mapping[str, Any]) -> Channel:
    channel = config.get("channel")
    factory = CHANNEL_FACTORIES.get(channel) if isinstance(channel, str) else None
    if factory is None:
        raise ConfigError(
            "配置错误：不支持的 channel（当前版本仅支持 email）。"
        )
    return factory(config)


def probe_smtp_login(
    config: Mapping[str, Any],
) -> tuple[str, str] | None:
    """doctor 专用：只连接并登录，不发送任何邮件；返回 (类别, 脱敏原因) 或 None。"""

    email_config = EmailConfig.from_mapping(config)
    context = ssl.create_default_context()
    try:
        if email_config.smtp_security == "ssl":
            with smtplib.SMTP_SSL(
                host=email_config.smtp_host,
                port=email_config.smtp_port,
                timeout=SMTP_TIMEOUT_SECONDS,
                context=context,
            ) as smtp:
                smtp.ehlo()
                smtp.login(email_config.username, email_config.password)
        elif email_config.smtp_security == "starttls":
            with smtplib.SMTP(
                host=email_config.smtp_host,
                port=email_config.smtp_port,
                timeout=SMTP_TIMEOUT_SECONDS,
            ) as smtp:
                smtp.ehlo()
                smtp.starttls(context=context)
                smtp.ehlo()
                smtp.login(email_config.username, email_config.password)
        else:
            with smtplib.SMTP(
                host=email_config.smtp_host,
                port=email_config.smtp_port,
                timeout=SMTP_TIMEOUT_SECONDS,
            ) as smtp:
                smtp.ehlo()
                smtp.login(email_config.username, email_config.password)
    except Exception as exc:
        detail = _describe_exception(exc, email_config)
        if isinstance(exc, smtplib.SMTPAuthenticationError) or (
            "authentication" in detail.lower()
        ):
            return ("auth", detail)
        return ("connection", detail)
    return None


# ---------------------------------------------------------------------------
# 失败日志与工具执行


def write_failure_log(
    config_path: str | os.PathLike[str],
    notification: Notification,
    reason: str,
    failed_at: dt.datetime,
) -> Path:
    """追加一条 JSON Lines 记录；只存通知内容和已脱敏原因，不存配置值。"""

    log_path = Path(config_path).parent / FAILURE_LOG_FILENAME
    record = {
        "failed_at": format_local_timestamp(failed_at),
        "subject": build_subject(notification),
        "body": build_body(notification),
        "reason": reason,
    }
    line = json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n"
    with log_path.open("a", encoding="utf-8", newline="\n") as handle:
        handle.write(line)
    return log_path


def execute_notify(
    arguments: Mapping[str, Any],
    *,
    config_path: str | os.PathLike[str] | None = None,
    sent_at: dt.datetime | None = None,
    now: Any = None,
    data_dir: str | os.PathLike[str] | None = None,
) -> str:
    """执行一次 notify 调用，成功返回收件人、标题和通知编号。"""

    notification = prepare_notification(arguments, sent_at)
    path = (
        Path(config_path)
        if config_path is not None
        else resolve_config_path()
    )
    config = load_config(path)
    channel = create_channel(config)
    clock = _now_aware(now if now is not None else sent_at)
    if data_dir is None:
        resolved_data_dir = resolve_data_dir(
            config_path=path, config_data=config
        )
    else:
        resolved_data_dir = Path(data_dir).expanduser().resolve()

    project = notification.project
    if project is not None:
        # 必须在建目录、限流状态与 SMTP 之前完成登记检查。
        _require_registered(resolved_data_dir, project)
    key = _rate_limit_key(project, notification.task, notification.status)
    now_epoch = clock.timestamp()
    state_path = (
        resolved_data_dir / project / "state.json"
        if project is not None
        else resolved_data_dir / "state.json"
    )
    log_path = (
        resolved_data_dir / project / "log.md"
        if project is not None
        else None
    )
    notification_id = ""
    lock = _acquire_state_lock(resolved_data_dir, project)
    try:
        state = _read_state(state_path)
        _prune_rate_limits(state, now_epoch)
        existing = state["rate_limits"].get(key)
        if existing is not None:
            age = now_epoch - float(existing["at"])
            if age < RATE_LIMIT_WINDOW_SECONDS:
                raise ToolError(
                    "通知被限流：同一任务和状态在 5 分钟内已发送过，本次未发送。"
                )
        notification_id = (
            notification.sent_at.strftime("%Y%m%d-%H%M%S")
            + "-"
            + secrets.token_hex(3)
        )
        if log_path is not None:
            _log_block(
                log_path,
                "通知",
                _notification_log_lines(notification, notification_id),
                clock,
            )
        state["rate_limits"][key] = {
            "at": now_epoch,
            "notification_id": notification_id,
        }
        _write_state(state_path, state)
    finally:
        lock.release()

    try:
        result = channel.send(notification)
    except ChannelSendError as exc:
        reason = str(exc)
        failed_at = _now_aware(now)
        failure_log_error: Exception | None = None
        try:
            write_failure_log(path, notification, reason, failed_at)
        except Exception as log_exc:
            failure_log_error = log_exc

        archive_note = ""
        try:
            rollback_lock = _acquire_state_lock(resolved_data_dir, project)
            try:
                state = _read_state(state_path)
                entry = state["rate_limits"].get(key)
                if (
                    entry is not None
                    and entry.get("notification_id") == notification_id
                ):
                    del state["rate_limits"][key]
                    _write_state(state_path, state)
                if log_path is not None:
                    _log_block(
                        log_path,
                        "通知结果",
                        [
                            f"通知编号：{notification_id}",
                            "结果：发送失败",
                            f"原因：{reason}",
                        ],
                        failed_at,
                    )
            finally:
                rollback_lock.release()
        except Exception as archive_exc:
            detail = (
                getattr(archive_exc, "strerror", None)
                or type(archive_exc).__name__
            )
            archive_note = (
                f"；项目日志/限流状态回滚失败：{type(archive_exc).__name__}"
                f"（{detail}）"
            )

        if failure_log_error is not None:
            detail = (
                getattr(failure_log_error, "strerror", None)
                or type(failure_log_error).__name__
            )
            raise ToolError(
                f"发送失败：{reason}；并且失败日志写入失败："
                f"{type(failure_log_error).__name__}（{detail}）。"
                "通知内容未能留存，请检查配置目录的写入权限。"
                f"{archive_note}"
            ) from None
        raise ToolError(
            f"发送失败：{reason}；本次通知内容已追加写入失败日志"
            f" {FAILURE_LOG_FILENAME}。{archive_note}"
        ) from None

    result_note = ""
    if project is not None and log_path is not None:
        try:
            result_lock = _acquire_state_lock(resolved_data_dir, project)
            try:
                _log_block(
                    log_path,
                    "通知结果",
                    [
                        f"通知编号：{notification_id}",
                        "结果：发送成功（SMTP 服务器已接受，不保证已到达收件箱）",
                    ],
                    _now_aware(now),
                )
            finally:
                result_lock.release()
        except Exception as archive_exc:
            # 邮件已经被服务器接受，不能因结果归档失败而声称发送失败。
            result_note = (
                "；项目日志追加发送成功记录失败："
                f"{type(archive_exc).__name__}"
            )
    return (
        "发送成功。收件人："
        + "、".join(result.recipients)
        + f"；标题：{result.subject}"
        + f"；通知编号：{notification_id}"
        + result_note
    )


def execute_test_mail(
    *,
    config_path: str | os.PathLike[str] | None = None,
    sent_at: dt.datetime | None = None,
) -> str:
    """发送一封真实的测试邮件。

    只读取配置并调用邮件通道发送：不创建目录，不写 state.json、log.md、
    限流记录或失败日志，也不生成通知编号。失败时抛出 ToolError，消息
    已由通道层脱敏。
    """

    path = Path(config_path) if config_path is not None else resolve_config_path()
    config = load_config(path)
    channel = create_channel(config)
    notification = Notification(
        task="Agent Notify 邮箱配置测试",
        status="question",
        summary="这是一封来自 Agent Notify 的测试邮件：如果你收到它，说明当前邮箱配置可用。",
        sent_at=_now_aware(sent_at),
        details=(
            "由设置页「发送测试邮件」或命令行 test-mail 触发；"
            "不会写入项目状态、项目日志或限流记录。"
        ),
    )
    try:
        result = channel.send(notification)
    except ChannelSendError as exc:
        raise ToolError(f"测试发信失败：{exc}") from None
    return (
        "测试邮件已发送。收件人："
        + "、".join(result.recipients)
        + f"；标题：{result.subject}"
    )


# ---------------------------------------------------------------------------
# v0.3.0 doctor 与 CLI


def run_doctor(
    *, config_path: str | os.PathLike[str] | None = None, no_network: bool = False
) -> tuple[int, str]:
    """只读自检；不创建目录/锁文件，不发送邮件；返回 (退出码, 报告文本)。"""

    config_file = (
        Path(config_path) if config_path is not None else resolve_config_path()
    )
    lines: list[str] = ["Agent Notify 自检（只读，不发送邮件）"]
    failed = False

    if sys.version_info >= (3, 10):
        lines.append(
            f"[通过] Python 版本：{sys.version_info.major}.{sys.version_info.minor}."
            f"{sys.version_info.micro}（要求 3.10+）"
        )
    else:
        failed = True
        lines.append(
            f"[失败] Python 版本：{sys.version_info.major}.{sys.version_info.minor}."
            f"{sys.version_info.micro}（要求 3.10+）"
        )

    config: dict[str, Any] | None = None
    config_error: str | None = None
    try:
        config = load_config(config_file)
    except ConfigError as exc:
        config_error = str(exc)
        failed = True
        lines.append(f"[失败] 配置文件 {config_file}：{config_error}")
        lines.append("[提示] 请检查配置是否存在、JSON 格式与字段名；错误信息不回显字段值。")
    else:
        lines.append(f"[通过] 配置文件：{config_file}（JSON 与字段校验通过）")

    if no_network:
        lines.append("[跳过] SMTP 登录：--no-network 指定跳过联网检查（不影响退出码）。")
    elif config is None:
        lines.append("[跳过] SMTP 登录：配置校验失败，无法测试。")
    else:
        probe = probe_smtp_login(config)
        if probe is None:
            lines.append("[通过] SMTP 登录：成功（只登录后退出，未发送邮件）。")
        else:
            category, detail = probe
            failed = True
            if category == "auth":
                hint = (
                    "认证失败：请检查 username/password；Gmail 需使用应用专用密码。"
                )
            else:
                hint = (
                    "连接或登录失败：请检查 smtp_host、smtp_port、smtp_security 与网络。"
                )
            lines.append(f"[失败] SMTP 登录：{hint} 原因：{detail}")

    data_dir: Path | None = None
    data_dir_error: str | None = None
    try:
        data_dir = resolve_data_dir(config_path=config_file)
    except ConfigError as exc:
        data_dir_error = str(exc)
    if data_dir is None:
        failed = True
        lines.append(
            f"[失败] 数据目录：无法解析（{data_dir_error or '配置错误'}）。"
        )
        lines.append("[跳过] 项目登记表：数据目录无法解析。")
    elif not data_dir.is_dir():
        failed = True
        lines.append(
            f"[失败] 数据目录不存在：{data_dir}。doctor 不会创建它；"
            "请先运行 register 或启动一次 MCP server。"
        )
        lines.append("[跳过] 项目登记表：数据目录不存在。")
    elif not os.access(data_dir, os.W_OK):
        failed = True
        lines.append(
            f"[失败] 数据目录不可写：{data_dir}（仅 os.access 权限检查，未实际写入探测）。"
        )
    else:
        lines.append(
            f"[通过] 数据目录存在且可写（os.access 权限检查，未实际写入探测）：{data_dir}"
        )
        try:
            registry = _read_registry_file(data_dir)
        except ToolError as exc:
            failed = True
            lines.append(f"[失败] 项目登记表：{exc}")
        else:
            if registry is None:
                lines.append(
                    "[通过] 项目登记表：尚无 projects.json；"
                    "首次写入路径将按 v0.3 规则补登记已有项目目录。"
                )
            else:
                missing_dirs = [
                    entry["project"]
                    for entry in registry["projects"]
                    if not (data_dir / entry["project"]).is_dir()
                ]
                if missing_dirs:
                    failed = True
                    lines.append(
                        "[失败] 项目登记表：以下已登记项目的数据目录缺失："
                        + "、".join(missing_dirs)
                        + "。"
                    )
                else:
                    lines.append(
                        f"[通过] 项目登记表：{len(registry['projects'])} 个已登记项目，"
                        "数据目录齐全。"
                    )

    lines.append(
        "[提醒] wait_instruction 仍保留等待能力（默认 20 秒，上限 600 秒）；"
        "新协作流程不等待：唤醒后使用 timeout_seconds=0 非阻塞领取，回报后停下。"
        "如显式传入更长 timeout_seconds，请确认 MCP 客户端工具超时 >600 秒；"
        "DeepSeek Harness 可设置 toolCallTimeoutMs: 660000"
        "（本项只提醒，不探测客户端配置）。"
    )
    tools_ok = (
        isinstance(TOOL_DEFINITION, Mapping)
        and TOOL_DEFINITION.get("name") == "notify"
        and isinstance(WAIT_TOOL_DEFINITION, Mapping)
        and WAIT_TOOL_DEFINITION.get("name") == "wait_instruction"
    )
    if tools_ok:
        lines.append(
            f"[通过] 版本与工具：Agent Notify {__version__}；工具：notify、wait_instruction。"
        )
    else:
        failed = True
        lines.append("[失败] 版本与工具：工具定义不完整。")
    lines.append("结论：" + ("自检发现失败项，请按提示处理。" if failed else "自检通过。"))
    return (1 if failed else 0), "\n".join(lines)


# ---------------------------------------------------------------------------
# v0.3.1 setup 向导


_BASIC_EMAIL_PATTERN = re.compile(r"^[^@\s]+@[^@\s]+$")


def _is_basic_email(value: str) -> bool:
    return _BASIC_EMAIL_PATTERN.fullmatch(value) is not None


def _setup_write_prompt(prompt: str) -> None:
    sys.stdout.write(prompt)
    sys.stdout.flush()


def _setup_read_line(prompt: str) -> str:
    _setup_write_prompt(prompt)
    try:
        return input()
    except EOFError:
        raise ToolError("输入已结束，配置未写入。请重新运行 setup。") from None


def _require_hidden_password_input() -> None:
    try:
        interactive = sys.stdin is not None and sys.stdin.isatty()
    except (AttributeError, OSError):
        interactive = False
    if not interactive:
        raise ToolError(
            "当前输入不是交互式终端，无法隐藏输入应用专用密码，配置未写入。"
            "请直接在终端运行 python agent_notify.py setup。"
        )


def _setup_read_password() -> str:
    try:
        return getpass.getpass("请输入应用专用密码（输入不回显）：")
    except EOFError:
        raise ToolError("输入已结束，配置未写入。请重新运行 setup。") from None


def _setup_prompt_until_valid(prompt: str, normalize: Any, error: str) -> Any:
    while True:
        value = normalize(_setup_read_line(prompt))
        if value is not None:
            return value
        print(error)


def _normalize_setup_sender(raw: str) -> str | None:
    value = raw.strip()
    return value if _is_basic_email(value) else None


def _normalize_setup_recipients(raw: str) -> list[str] | None:
    recipients = [item.strip() for item in raw.split(",")]
    if not recipients or any(not _is_basic_email(item) for item in recipients):
        return None
    return recipients


def _normalize_setup_data_dir(raw: str) -> str | None:
    value = raw.strip() or DEFAULT_CONFIG_DATA_DIR
    if any(char in value for char in ("\r", "\n", "\x00")):
        return None
    return value


def _normalize_setup_smtp_host(raw: str) -> str | None:
    value = raw.strip() or DEFAULT_SMTP_HOST
    if not value or any(char.isspace() or char in "\x00" for char in value):
        return None
    return value


def _normalize_setup_smtp_port(raw: str) -> int | None:
    value = raw.strip() or str(DEFAULT_SMTP_PORT)
    if not value.isdigit():
        return None
    port = int(value)
    return port if 1 <= port <= 65535 else None


def _normalize_setup_smtp_security(raw: str) -> str | None:
    value = raw.strip().lower() or DEFAULT_SMTP_SECURITY
    return value if value in ("ssl", "starttls", "none") else None


def _best_effort_config_permissions(path: Path) -> None:
    """尽力限制为仅当前用户可读写；Windows 等平台不支持时静默跳过。"""

    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


def _atomic_write_config(path: Path, config: Mapping[str, Any]) -> None:
    temporary: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        descriptor, name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent)
        )
        temporary = Path(name)
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as handle:
            json.dump(config, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
            handle.flush()
            os.fsync(handle.fileno())
        _best_effort_config_permissions(temporary)
        os.replace(temporary, path)
        temporary = None
        _best_effort_config_permissions(path)
    except BaseException as exc:
        if temporary is not None:
            try:
                temporary.unlink()
            except OSError:
                pass
        if not isinstance(exc, Exception):
            raise
        detail = getattr(exc, "strerror", None) or type(exc).__name__
        raise ToolError(
            f"无法写入配置文件 {path}：{detail}。配置未写入，请检查路径与目录权限。"
        ) from None


def _setup_failure_detail(detail: str, config: Mapping[str, Any]) -> str:
    try:
        return _redact(detail, EmailConfig.from_mapping(config))
    except Exception:
        return "详细原因已隐藏"


def _collect_setup_config() -> dict[str, Any]:
    _require_hidden_password_input()
    sender = _setup_prompt_until_valid(
        "请输入发信邮箱（同时用作 username 和 from）：",
        _normalize_setup_sender,
        "发信邮箱格式无效（需包含 @），请重新输入。",
    )
    while True:
        password = _setup_read_password()
        if password.strip():
            break
        print("应用专用密码不能为空，请重新输入。")
    recipients = _setup_prompt_until_valid(
        "请输入收件人邮箱（多个用英文逗号分隔）：",
        _normalize_setup_recipients,
        "收件人邮箱格式无效（每项都需包含 @，多个用英文逗号分隔），请重新输入。",
    )
    data_dir = _setup_prompt_until_valid(
        f"请输入数据目录（回车使用默认 {DEFAULT_CONFIG_DATA_DIR}）：",
        _normalize_setup_data_dir,
        "数据目录不能包含换行或空字符，请重新输入。",
    )
    smtp_host = _setup_prompt_until_valid(
        f"SMTP 主机（回车使用 {DEFAULT_SMTP_HOST}）：",
        _normalize_setup_smtp_host,
        "SMTP 主机不能为空或包含空白字符，请重新输入。",
    )
    smtp_port = _setup_prompt_until_valid(
        f"SMTP 端口（回车使用 {DEFAULT_SMTP_PORT}）：",
        _normalize_setup_smtp_port,
        "SMTP 端口必须是 1 到 65535 的整数，请重新输入。",
    )
    smtp_security = _setup_prompt_until_valid(
        "SMTP 安全模式（ssl/starttls/none，回车使用 ssl）：",
        _normalize_setup_smtp_security,
        "SMTP 安全模式必须是 ssl、starttls 或 none，请重新输入。",
    )
    return {
        "channel": "email",
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_security": smtp_security,
        "username": sender,
        "password": password,
        "from": sender,
        "to": recipients,
        "data_dir": data_dir,
        "wake_command": [],
    }


def run_setup(
    *, config_path: str | os.PathLike[str] | None = None
) -> tuple[int, str]:
    """交互式生成 config.json，并在写入后执行 doctor 同款 SMTP 登录测试。"""

    config_file = (
        Path(config_path) if config_path is not None else resolve_config_path()
    )
    if config_file.exists():
        if config_file.is_dir():
            raise ToolError(f"配置路径是目录，无法写入配置：{config_file}。")
        _setup_write_prompt(
            f"配置文件已存在：{config_file}\n"
            "覆盖会重写整个配置，且不会创建含密码的备份。\n"
            "确认覆盖？输入 y 继续，其他输入取消："
        )
        try:
            answer = input().strip().casefold()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            return 0, f"未覆盖，现有配置未修改：{config_file}"

    config = _collect_setup_config()
    _atomic_write_config(config_file, config)
    print(f"配置已写入：{config_file}")
    print(
        "正在测试 SMTP 登录（与 doctor 相同的登录检查，只登录，不发送邮件）...",
        flush=True,
    )
    try:
        loaded = load_config(config_file)
        probe = probe_smtp_login(loaded)
    except Exception as exc:
        detail = _setup_failure_detail(str(exc), config)
        return 1, "\n".join(
            [
                f"SMTP 登录测试：失败（配置已保留）：{detail}",
                "请检查发信邮箱、应用专用密码以及 Gmail 两步验证是否已开启；"
                "使用其他邮箱时请核对 SMTP 主机、端口和安全模式。",
                "修正后可以重新运行 setup（覆盖前会再次确认），或手动编辑 config.json。",
            ]
        )
    if probe is None:
        return 0, "SMTP 登录测试：通过（只登录后退出，未发送邮件）。"
    category, detail = probe
    detail = _setup_failure_detail(detail, loaded)
    if category == "auth":
        hint = (
            "认证失败：请检查发信邮箱和应用专用密码，并确认 Gmail 已开启两步验证"
            "（Gmail 需要应用专用密码，不是普通登录密码）。"
        )
    else:
        hint = (
            "连接或登录失败：请检查 SMTP 主机、端口、安全模式与网络，"
            "以及发信邮箱、应用专用密码和 Gmail 两步验证。"
        )
    return 1, "\n".join(
        [
            f"SMTP 登录测试：失败（配置已保留）：{detail}",
            hint,
            "修正后可以重新运行 setup（覆盖前会再次确认），或手动编辑 config.json。",
        ]
    )


def _format_list(rows: list[dict[str, Any]]) -> str:
    if not rows:
        return "尚无已登记项目。"
    lines = [f"已登记项目（{len(rows)} 个）："]
    for row in rows:
        path_text = row["path"] if row["path"] is not None else "未绑定"
        if row["error"] is not None:
            detail = f"待处理总数：错误（{row['error']}）"
        else:
            stats = row["stats"]
            detail = f"待处理总数：{stats['total']}"
            last = stats["last_notification"]
            recent_text = (
                f"{last['time']}（{last['status']}）" if last is not None else "无"
            )
            detail += f"；最近通知：{recent_text}"
        lines.append(
            f"- {row['project']} | 绑定路径：{path_text} | "
            f"登记时间：{row['registered_at']} | {detail}"
        )
    return "\n".join(lines)


def _status_detail_lines(row: dict[str, Any]) -> list[str]:
    lines = [
        f"项目：{row['project']}",
        f"绑定路径：{row['path'] if row['path'] is not None else '未绑定'}",
        f"登记时间：{row['registered_at']}",
    ]
    if row["error"] is not None:
        lines.append(f"状态：错误（{row['error']}）")
        return lines
    stats = row["stats"]
    pending_text = "无"
    if stats["pending_ids"]:
        pending_text = (
            f"{stats['pending_count']}（" + "、".join(stats["pending_ids"]) + "）"
        )
    last = stats["last_notification"]
    last_text = (
        f"{last['time']}（状态：{last['status']}）"
        if last is not None
        else "无"
    )
    lines.extend(
        [
            f"待领取指令数：{stats['waiting']}",
            f"pending 未 ack：{pending_text}",
            f"待处理总数：{stats['total']}",
            f"等待者：{'有' if stats['waiter_active'] else '无'}",
            f"最近通知：{last_text}",
        ]
    )
    lines.append("最近 5 条日志记录（最新在前）：")
    if not stats["recent"]:
        lines.append("  无")
    else:
        for index, item in enumerate(stats["recent"], start=1):
            summary = item["summary"] if item["summary"] else "（无摘要）"
            lines.append(
                f"  {index}. {item['time']} [{item['title']}] {summary}"
            )
    return lines


def _format_status(rows: list[dict[str, Any]], project: str | None) -> str:
    if project is None:
        if not rows:
            return "尚无已登记项目。"
        lines = [f"已登记项目状态（{len(rows)} 个）："]
        for row in rows:
            if row["error"] is not None:
                lines.append(
                    f"- {row['project']} | 状态：错误（{row['error']}）"
                )
                continue
            stats = row["stats"]
            pending = (
                "无"
                if not stats["pending_ids"]
                else f"{stats['pending_count']}（{'、'.join(stats['pending_ids'])}）"
            )
            last = stats["last_notification"]
            last_text = (
                f"{last['time']}（{last['status']}）"
                if last is not None
                else "无"
            )
            lines.append(
                f"- {row['project']} | 待领取：{stats['waiting']} | "
                f"pending：{pending} | 待处理总数：{stats['total']} | "
                f"等待者：{'有' if stats['waiter_active'] else '无'} | "
                f"最近通知：{last_text}"
            )
        return "\n".join(lines)
    if not rows:
        return ""
    return "\n".join(_status_detail_lines(rows[0]))


def _read_instruction_text_file(raw_path: str) -> str:
    path = Path(raw_path).expanduser()
    try:
        with path.open("r", encoding="utf-8-sig", newline="") as handle:
            return handle.read()
    except FileNotFoundError:
        raise ToolError(f"无法读取 --text-file：文件不存在（{path}）。") from None
    except UnicodeDecodeError:
        raise ToolError(f"无法读取 --text-file：{path} 不是有效 UTF-8 文本。") from None
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法读取 --text-file（{path}）：{detail}。") from None


def _expires_hours_argument(value: str) -> int:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise argparse.ArgumentTypeError("必须是整数小时") from None
    if not MIN_EXPIRES_HOURS <= parsed <= MAX_EXPIRES_HOURS:
        raise argparse.ArgumentTypeError(
            f"必须在 {MIN_EXPIRES_HOURS} 到 {MAX_EXPIRES_HOURS} 之间"
        )
    return parsed


# ---------------------------------------------------------------------------
# DSH 插件改名迁移：dsh-agent-notify → dsh-muse-dispatch
# ---------------------------------------------------------------------------

DSH_PLUGIN_OLD_PACKAGE = "dsh-agent-notify"
DSH_PLUGIN_NEW_PACKAGE = "dsh-muse-dispatch"
DSH_PLUGIN_OLD_ROW_ID = "agent-notify-wake"
DSH_PLUGIN_NEW_ROW_ID = "muse-dispatch"
DSH_PLUGIN_OLD_STATE_DIR = ".dsh-agent-notify"
DSH_PLUGIN_NEW_STATE_DIR = ".dsh-muse-dispatch"

_YAML_ITEM_KEY_RE = re.compile(r"^  ([A-Za-z_][A-Za-z0-9_-]*):(?:\s*(.*))?$")
_YAML_FIRST_KEY_RE = re.compile(r"^- ([A-Za-z_][A-Za-z0-9_-]*):(?:\s*(.*))?$")


def _yaml_scalar(raw: str) -> str:
    value = raw.strip()
    if not value:
        return ""
    if value[0] == "'":
        chars: list[str] = []
        index = 1
        while index < len(value):
            ch = value[index]
            if ch == "'":
                if index + 1 < len(value) and value[index + 1] == "'":
                    chars.append("'")
                    index += 2
                    continue
                break
            chars.append(ch)
            index += 1
        return "".join(chars)
    if value[0] == '"':
        chars = []
        index = 1
        while index < len(value):
            ch = value[index]
            if ch == "\\" and index + 1 < len(value):
                nxt = value[index + 1]
                chars.append(
                    {"n": "\n", "t": "\t", "r": "\r", '"': '"', "\\": "\\", "/": "/"}.get(nxt, nxt)
                )
                index += 2
                continue
            if ch == '"':
                break
            chars.append(ch)
            index += 1
        return "".join(chars)
    match = re.search(r"\s+#", value)
    if match:
        value = value[: match.start()]
    return value.strip()


def _migrate_read_text(path: Path) -> tuple[str, bool, bool]:
    raw = path.read_bytes()
    bom = raw.startswith(b"\xef\xbb\xbf")
    if bom:
        raw = raw[3:]
    text = raw.decode("utf-8")
    return text, bom, text.endswith("\n")


def _migrate_encode_text(text: str, bom: bool) -> bytes:
    data = text.encode("utf-8")
    return (b"\xef\xbb\xbf" + data) if bom else data


def _migrate_atomic_write_bytes(path: Path, data: bytes) -> None:
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _migrate_backup_file(path: Path, timestamp: str) -> Path:
    backup = path.with_name(f"{path.name}.bak-{timestamp}")
    counter = 1
    while backup.exists():
        backup = path.with_name(f"{path.name}.bak-{timestamp}-{counter}")
        counter += 1
    backup.write_bytes(path.read_bytes())
    return backup


def _migrate_link_spec(spec: Any) -> Any:
    if not isinstance(spec, str) or not spec.startswith("link:"):
        return spec
    target = spec[len("link:") :]
    if not target:
        return spec
    path = Path(target)
    if path.name != DSH_PLUGIN_OLD_PACKAGE:
        return spec
    candidate = path.with_name(DSH_PLUGIN_NEW_PACKAGE)
    try:
        if not candidate.is_dir():
            return spec
    except OSError:
        return spec
    new_target = str(candidate) if "\\" in target else candidate.as_posix()
    return "link:" + new_target


def _plan_package_json_migration(original: Mapping[str, Any]) -> tuple[dict[str, Any], list[str]]:
    obj = json.loads(json.dumps(original))
    changes: list[str] = []
    deps = obj.get("dependencies")
    if isinstance(deps, dict) and DSH_PLUGIN_OLD_PACKAGE in deps:
        old_spec = deps[DSH_PLUGIN_OLD_PACKAGE]
        new_spec = _migrate_link_spec(old_spec)
        if DSH_PLUGIN_NEW_PACKAGE in deps:
            existing = deps[DSH_PLUGIN_NEW_PACKAGE]
            if existing not in (new_spec, old_spec):
                raise ToolError(
                    "package.json 同时存在 dsh-agent-notify 与 dsh-muse-dispatch 两个依赖且版本不同，请人工处理后再运行。"
                )
            del deps[DSH_PLUGIN_OLD_PACKAGE]
            changes.append(
                f"package.json: dependencies 中已有 {DSH_PLUGIN_NEW_PACKAGE}，移除旧的 {DSH_PLUGIN_OLD_PACKAGE} 条目"
            )
        else:
            renamed: dict[str, Any] = {}
            for key, value in deps.items():
                if key == DSH_PLUGIN_OLD_PACKAGE:
                    renamed[DSH_PLUGIN_NEW_PACKAGE] = new_spec
                else:
                    renamed[key] = value
            obj["dependencies"] = renamed
            changes.append(
                f"package.json: dependencies.{DSH_PLUGIN_OLD_PACKAGE} → {DSH_PLUGIN_NEW_PACKAGE}（{old_spec} → {new_spec}）"
            )
    dsh = obj.get("dsh")
    profile = dsh.get("profile") if isinstance(dsh, dict) else None
    bundles = profile.get("bundles") if isinstance(profile, dict) else None
    if isinstance(bundles, list) and DSH_PLUGIN_OLD_PACKAGE in bundles:
        new_bundles: list[Any] = []
        replaced = False
        already_has_new = DSH_PLUGIN_NEW_PACKAGE in bundles
        for item in bundles:
            if item == DSH_PLUGIN_OLD_PACKAGE:
                if already_has_new or replaced:
                    continue
                new_bundles.append(DSH_PLUGIN_NEW_PACKAGE)
                replaced = True
            else:
                new_bundles.append(item)
        profile["bundles"] = new_bundles
        if already_has_new:
            changes.append(
                f"package.json: dsh.profile.bundles 中已有 {DSH_PLUGIN_NEW_PACKAGE}，移除旧的 {DSH_PLUGIN_OLD_PACKAGE}"
            )
        else:
            changes.append(
                f"package.json: dsh.profile.bundles 中 {DSH_PLUGIN_OLD_PACKAGE} → {DSH_PLUGIN_NEW_PACKAGE}"
            )
    return obj, changes


def _yaml_top_level_spans(lines: list[str]) -> list[tuple[int, int]]:
    for index, line in enumerate(lines):
        if not line.strip() or line.startswith("#"):
            continue
        if line.startswith("\t"):
            raise ToolError(f"cordis.patch.yml 第 {index + 1} 行以制表符缩进，无法安全解析。")
        if line[0] not in (" ", "-"):
            raise ToolError(f"cordis.patch.yml 第 {index + 1} 行不是预期的 YAML 列表结构。")
        if line.startswith("-") and not re.match(r"^-(?:\s|$)", line):
            raise ToolError(f"cordis.patch.yml 第 {index + 1} 行不是预期的 YAML 列表结构。")
    starts = [i for i, line in enumerate(lines) if re.match(r"^-(?:\s|$)", line)]
    return [
        (start, starts[k + 1] if k + 1 < len(starts) else len(lines))
        for k, start in enumerate(starts)
    ]


def _yaml_item_content_end(lines: list[str], start: int, end: int) -> int:
    content_end = end
    while content_end > start and (
        not lines[content_end - 1].strip() or lines[content_end - 1].startswith("#")
    ):
        content_end -= 1
    return content_end


def _yaml_item_keys(lines: list[str], start: int, content_end: int) -> dict[str, int]:
    keys: dict[str, int] = {}
    for index in range(start + 1, content_end):
        match = _YAML_ITEM_KEY_RE.match(lines[index])
        if match:
            keys[match.group(1)] = index
    return keys


def _yaml_config_span(lines: list[str], key_line: int, content_end: int) -> tuple[int, int]:
    match = _YAML_ITEM_KEY_RE.match(lines[key_line])
    raw = (match.group(2) or "").strip() if match else ""
    if raw and not raw.startswith("#"):
        return key_line, key_line + 1
    end = content_end
    for index in range(key_line + 1, content_end):
        if _YAML_ITEM_KEY_RE.match(lines[index]):
            end = index
            break
    while end > key_line + 1 and not lines[end - 1].strip():
        end -= 1
    return key_line, end


def _yaml_config_data_dir(lines: list[str], config_span: tuple[int, int]) -> str:
    start, end = config_span
    for index in range(start + 1, end):
        match = re.match(r"^    dataDir:\s*(.*)$", lines[index])
        if match:
            return _yaml_scalar(match.group(1))
    inline = re.search(r"dataDir:\s*([^,}]+)", lines[start])
    if inline:
        return _yaml_scalar(inline.group(1))
    return ""


def _rewrite_yaml_identity_line(line: str, *, key: str, old_value: str, new_value: str) -> str | None:
    pattern = re.compile(
        rf"^(\s*(?:-\s+)?{re.escape(key)}:\s*)(['\"]?){re.escape(old_value)}\2(.*)$"
    )
    match = pattern.match(line)
    if not match:
        return None
    quote = match.group(2)
    return f"{match.group(1)}{quote}{new_value}{quote}{match.group(3)}"


def _plan_patch_migration(lines: list[str]) -> tuple[list[str], list[str], str]:
    spans = _yaml_top_level_spans(lines)
    items: list[dict[str, Any]] = []
    for start, span_end in spans:
        content_end = _yaml_item_content_end(lines, start, span_end)
        first = _YAML_FIRST_KEY_RE.match(lines[start])
        if not first:
            raise ToolError(f"cordis.patch.yml 第 {start + 1} 行不是可识别的条目。")
        kind = first.group(1)
        item: dict[str, Any] = {"kind": kind, "start": start, "end": content_end}
        if kind == "id":
            item["id"] = _yaml_scalar(first.group(2) or "")
            keys = _yaml_item_keys(lines, start, content_end)
            item["keys"] = keys
            name_line = keys.get("name")
            item["name"] = (
                _yaml_scalar(_YAML_ITEM_KEY_RE.match(lines[name_line]).group(2) or "")
                if name_line is not None
                else None
            )
        elif kind != "insert":
            block = "\n".join(lines[start:content_end])
            if any(
                token in block
                for token in (
                    DSH_PLUGIN_OLD_ROW_ID,
                    DSH_PLUGIN_NEW_ROW_ID,
                    DSH_PLUGIN_OLD_PACKAGE,
                    DSH_PLUGIN_NEW_PACKAGE,
                )
            ):
                raise ToolError(
                    f"cordis.patch.yml 第 {start + 1} 行存在无法识别的条目且涉及插件 "
                    f"{DSH_PLUGIN_OLD_PACKAGE}/{DSH_PLUGIN_NEW_PACKAGE}，请人工处理后再运行。"
                )
        items.append(item)
    for item in items:
        if item["kind"] != "insert":
            continue
        for index in range(item["start"], item["end"]):
            match = re.match(r"^\s+- id:\s*(.+)$", lines[index])
            if match and _yaml_scalar(match.group(1)) in (
                DSH_PLUGIN_OLD_ROW_ID,
                DSH_PLUGIN_NEW_ROW_ID,
            ):
                raise ToolError(
                    f"cordis.patch.yml 第 {index + 1} 行的 insert 条目使用了插件行 id "
                    f"{_yaml_scalar(match.group(1))}，会与插件包自带条目重复；"
                    "请先人工删除该 insert 条目或改为覆盖条目后再运行。"
                )
    old_items = [it for it in items if it["kind"] == "id" and it["id"] == DSH_PLUGIN_OLD_ROW_ID]
    new_items = [it for it in items if it["kind"] == "id" and it["id"] == DSH_PLUGIN_NEW_ROW_ID]
    if len(old_items) > 1 or len(new_items) > 1:
        raise ToolError("cordis.patch.yml 中插件覆盖条目出现重复，请人工检查后再运行。")
    old = old_items[0] if old_items else None
    new = new_items[0] if new_items else None
    if old is not None and old["name"] != DSH_PLUGIN_OLD_PACKAGE:
        raise ToolError(
            f"cordis.patch.yml 第 {old['start'] + 1} 行的 id 为 {DSH_PLUGIN_OLD_ROW_ID}，"
            f"但 name 不是 {DSH_PLUGIN_OLD_PACKAGE}，请人工确认后再运行。"
        )
    if new is not None and new["name"] != DSH_PLUGIN_NEW_PACKAGE:
        raise ToolError(
            f"cordis.patch.yml 第 {new['start'] + 1} 行的 id 为 {DSH_PLUGIN_NEW_ROW_ID}，"
            f"但 name 不是 {DSH_PLUGIN_NEW_PACKAGE}，请人工确认后再运行。"
        )
    changes: list[str] = []
    data_dir = ""
    if new is not None and new["keys"].get("config") is not None:
        data_dir = _yaml_config_data_dir(
            lines, _yaml_config_span(lines, new["keys"]["config"], new["end"])
        )
    if old is None:
        return list(lines), changes, data_dir
    if old["keys"].get("config") is None:
        raise ToolError(
            f"cordis.patch.yml 第 {old['start'] + 1} 行的旧覆盖条目缺少 config，无法安全迁移。"
        )
    old_config = _yaml_config_span(lines, old["keys"]["config"], old["end"])
    data_dir = _yaml_config_data_dir(lines, old_config)
    if new is None:
        rewritten_id = _rewrite_yaml_identity_line(
            lines[old["start"]],
            key="id",
            old_value=DSH_PLUGIN_OLD_ROW_ID,
            new_value=DSH_PLUGIN_NEW_ROW_ID,
        )
        name_line = old["keys"].get("name")
        rewritten_name = (
            _rewrite_yaml_identity_line(
                lines[name_line],
                key="name",
                old_value=DSH_PLUGIN_OLD_PACKAGE,
                new_value=DSH_PLUGIN_NEW_PACKAGE,
            )
            if name_line is not None
            else None
        )
        if rewritten_id is None or rewritten_name is None:
            raise ToolError(
                f"cordis.patch.yml 第 {old['start'] + 1} 行的覆盖条目格式无法安全改写，请人工处理。"
            )
        new_lines = list(lines)
        new_lines[old["start"]] = rewritten_id
        new_lines[name_line] = rewritten_name
        changes.append(
            f"cordis.patch.yml: 第 {old['start'] + 1} 行覆盖条目 id: {DSH_PLUGIN_OLD_ROW_ID} → {DSH_PLUGIN_NEW_ROW_ID}"
        )
        changes.append(
            f"cordis.patch.yml: 第 {name_line + 1} 行覆盖条目 name: {DSH_PLUGIN_OLD_PACKAGE} → {DSH_PLUGIN_NEW_PACKAGE}（config 原样保留）"
        )
        return new_lines, changes, data_dir
    extra_keys = set(old["keys"]) - {"id", "name", "config"}
    if extra_keys:
        raise ToolError(
            f"cordis.patch.yml 第 {old['start'] + 1} 行的旧覆盖条目含有未知键 "
            f"{', '.join(sorted(extra_keys))}，无法安全合并，请人工处理。"
        )
    new_config_key = new["keys"].get("config")
    new_item = list(lines[new["start"] : new["end"]])
    if new_config_key is not None:
        new_config = _yaml_config_span(lines, new_config_key, new["end"])
        rel_start = new_config[0] - new["start"]
        rel_end = new_config[1] - new["start"]
        merged_item = new_item[:rel_start] + lines[old_config[0] : old_config[1]] + new_item[rel_end:]
    else:
        merged_item = new_item + lines[old_config[0] : old_config[1]]
    composed: list[str] = []
    index = 0
    total = len(lines)
    while index < total:
        if index == old["start"]:
            index = old["end"]
            continue
        if index == new["start"]:
            composed.extend(merged_item)
            index = new["end"]
            continue
        composed.append(lines[index])
        index += 1
    changes.append(
        f"cordis.patch.yml: 合并旧覆盖条目（第 {old['start'] + 1} 行 {DSH_PLUGIN_OLD_ROW_ID}）到新条目"
        f"（第 {new['start'] + 1} 行 {DSH_PLUGIN_NEW_ROW_ID}）：以旧 config 为准，删除旧条目，不产生重复行"
    )
    return composed, changes, data_dir


def run_migrate_dsh_plugin(
    *,
    profile: str | None = None,
    dsh_home: str | None = None,
    apply: bool = False,
) -> tuple[int, str]:
    profile_name = profile or os.environ.get("DSH_PROFILE") or "desktop"
    home = (
        Path(dsh_home).expanduser()
        if dsh_home
        else Path(os.environ.get("DSH_HOME") or (Path.home() / ".dsh")).expanduser()
    )
    profile_dir = home / "profiles" / profile_name
    package_path = profile_dir / "package.json"
    patch_path = profile_dir / "cordis.patch.yml"
    if not package_path.is_file() and not patch_path.is_file():
        raise ToolError(f"未找到 DSH profile：{profile_dir}（缺少 package.json 与 cordis.patch.yml）。")
    home_patch = home / "cordis.patch.yml"
    if home_patch.is_file():
        home_text = home_patch.read_text(encoding="utf-8", errors="replace")
        if any(
            token in home_text
            for token in (
                DSH_PLUGIN_OLD_ROW_ID,
                DSH_PLUGIN_NEW_ROW_ID,
                DSH_PLUGIN_OLD_PACKAGE,
                DSH_PLUGIN_NEW_PACKAGE,
            )
        ):
            raise ToolError(
                f"检测到 home patch {home_patch} 提及插件 {DSH_PLUGIN_OLD_PACKAGE}/{DSH_PLUGIN_NEW_PACKAGE}；"
                "请先人工处理（合并或删除其中的覆盖）后再运行本命令。"
            )
    changes: list[str] = []
    package_new_text: str | None = None
    patch_new_text: str | None = None
    package_bom = False
    patch_bom = False
    data_dir = ""
    if package_path.is_file():
        package_text, package_bom, package_trailing = _migrate_read_text(package_path)
        try:
            package_obj = json.loads(package_text)
        except json.JSONDecodeError as exc:
            raise ToolError(
                f"无法解析 {package_path}：{exc.msg}（第 {exc.lineno} 行）。"
            ) from None
        if not isinstance(package_obj, dict):
            raise ToolError(f"{package_path} 顶层不是 JSON 对象。")
        migrated_obj, package_changes = _plan_package_json_migration(package_obj)
        if package_changes:
            changes.extend(package_changes)
            newline = "\r\n" if "\r\n" in package_text else "\n"
            dumped = json.dumps(migrated_obj, ensure_ascii=False, indent=2)
            if newline != "\n":
                dumped = dumped.replace("\n", newline)
            if package_trailing:
                dumped += newline
            package_new_text = dumped
    if patch_path.is_file():
        patch_text, patch_bom, patch_trailing = _migrate_read_text(patch_path)
        patch_newline = "\r\n" if "\r\n" in patch_text else "\n"
        patch_lines = patch_text.splitlines()
        new_lines, patch_changes, data_dir = _plan_patch_migration(patch_lines)
        if patch_changes:
            changes.extend(patch_changes)
            rebuilt = patch_newline.join(new_lines)
            if patch_trailing:
                rebuilt += patch_newline
            patch_new_text = rebuilt
    wake_action = "none"
    wake_message = ""
    wake_source: Path | None = None
    wake_target: Path | None = None
    if data_dir:
        if os.path.isabs(data_dir):
            source = Path(data_dir) / DSH_PLUGIN_OLD_STATE_DIR / "wake-state.json"
            target = Path(data_dir) / DSH_PLUGIN_NEW_STATE_DIR / "wake-state.json"
            if source.is_file():
                if target.exists():
                    try:
                        same = target.is_file() and target.read_bytes() == source.read_bytes()
                    except OSError:
                        same = False
                    if same:
                        wake_action = "none"
                    else:
                        wake_action = "skip"
                        wake_message = (
                            f"wake-state：新状态文件已存在且内容不同，跳过复制（旧文件保留）：{target}"
                        )
                else:
                    wake_action = "copy"
                    wake_source = source
                    wake_target = target
                    wake_message = f"wake-state：复制 {source} → {target}（旧文件保留作备份）"
    lines_out = [
        "Agent Notify DSH 插件迁移：dsh-agent-notify → dsh-muse-dispatch",
        f"DSH home：{home}",
        f"Profile：{profile_name}（{profile_dir}）",
    ]
    if not changes and wake_action == "none":
        if wake_message:
            lines_out.append(wake_message)
        lines_out.append("没有需要迁移的改动（已是最新状态）。")
        return 0, "\n".join(lines_out)
    lines_out.append(
        "模式：写入（--apply）" if apply else "模式：预演（dry-run，不写入任何文件；加 --apply 才会写入）"
    )
    lines_out.extend(f" - {change}" for change in changes)
    if wake_message:
        lines_out.append(f" - {wake_message}")
    if apply:
        timestamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
        if package_new_text is not None:
            backup = _migrate_backup_file(package_path, timestamp)
            lines_out.append(f"已备份：{backup}")
            _migrate_atomic_write_bytes(
                package_path, _migrate_encode_text(package_new_text, package_bom)
            )
            lines_out.append(f"已写入：{package_path}")
        if patch_new_text is not None:
            backup = _migrate_backup_file(patch_path, timestamp)
            lines_out.append(f"已备份：{backup}")
            _migrate_atomic_write_bytes(
                patch_path, _migrate_encode_text(patch_new_text, patch_bom)
            )
            lines_out.append(f"已写入：{patch_path}")
        if wake_action == "copy" and wake_source is not None and wake_target is not None:
            if wake_target.exists():
                lines_out.append(f"已跳过复制：{wake_target} 已存在")
            else:
                wake_target.parent.mkdir(parents=True, exist_ok=True)
                _migrate_atomic_write_bytes(wake_target, wake_source.read_bytes())
                lines_out.append(f"已复制：{wake_source} → {wake_target}（旧文件保留作备份）")
        lines_out.append(
            "完成。请重启或刷新 DSH，然后打开「Muse Dispatch」设置页确认旧映射仍然存在。"
        )
    return 0, "\n".join(lines_out)


def build_cli_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agent_notify.py",
        description=(
            "Agent Notify：MCP stdio server（无子命令时启动）与本地管理 CLI。"
        ),
    )
    sub = parser.add_subparsers(dest="command", required=True)

    register = sub.add_parser("register", help="登记项目（可绑定项目目录）")
    register.add_argument("project", help="项目标识（小写字母、数字、_、-）")
    register.add_argument("--path", help="可选：项目目录；向其中 AGENTS.md 追加协议片段")

    unregister = sub.add_parser("unregister", help="从登记表移除项目（不删数据）")
    unregister.add_argument("project", help="项目标识")

    sub.add_parser("list", help="只读列出已登记项目")

    instruct = sub.add_parser("instruct", help="向已登记项目写入负责人指令")
    instruct.add_argument("project", help="项目标识")
    body = instruct.add_mutually_exclusive_group(required=True)
    body.add_argument("--text", help="指令正文（与 --text-file 二选一）")
    body.add_argument("--text-file", help="从 UTF-8 文本文件读取指令正文")
    instruct.add_argument(
        "--type",
        choices=("instruction", "wait_user", "stop"),
        default="instruction",
        help="指令类型（默认 instruction）",
    )
    instruct.add_argument("--reply-to", help="可选：关联的通知编号等")
    instruct.add_argument(
        "--expires-hours",
        type=_expires_hours_argument,
        default=24,
        metavar="N",
        help=f"过期小时数（{MIN_EXPIRES_HOURS}–{MAX_EXPIRES_HOURS}，默认 24）",
    )

    status = sub.add_parser("status", help="只读查看项目状态与最近日志")
    status.add_argument("project", nargs="?", help="可选：只查看指定项目")

    notify = sub.add_parser("notify", help="命令行发送通知（等价于 MCP notify）")
    notify.add_argument("--task", required=True, help="任务名（必填）")
    notify.add_argument("--status", required=True, choices=VALID_STATUSES, help="状态（必填）")
    notify.add_argument("--summary", required=True, help="摘要（必填）")
    notify.add_argument("--project", help="已登记的项目标识")
    notify.add_argument("--source", help="来源项目 / agent")
    notify.add_argument("--details", help="测试结果、提交号等")
    notify.add_argument("--risk", help="未完成项与风险")
    notify.add_argument(
        "--next", "--next-step", dest="next_step", help="下一步建议"
    )

    wait = sub.add_parser("wait", help="等待项目指令（输出与 MCP 工具一致）")
    wait.add_argument("project", help="已登记的项目标识")
    wait.add_argument(
        "--timeout",
        "--timeout-seconds",
        dest="timeout_seconds",
        type=int,
        default=WAIT_DEFAULT_SECONDS,
        help=(
            "等待秒数（默认 20，最大 600；默认等待仅人工/兼容用途，"
            "新协作流程请传 0 只领取不等待）"
        ),
    )
    wait.add_argument("--ack-id", help="确认已执行完的指令 ID")

    doctor = sub.add_parser("doctor", help="只读自检（默认会测试 SMTP 登录）")
    doctor.add_argument(
        "--no-network", action="store_true", help="跳过 SMTP 联网检查"
    )

    sub.add_parser(
        "setup",
        help="交互式生成 config.json（密码隐藏输入；写入后测试 SMTP 登录）",
    )
    sub.add_parser(
        "test-mail",
        help="发送一封真实的测试邮件（不写状态、日志与限流记录）",
    )
    migrate = sub.add_parser(
        "migrate-dsh-plugin",
        help="把 DSH profile 从 dsh-agent-notify 迁移到 dsh-muse-dispatch（默认预演，加 --apply 才写入）",
    )
    migrate.add_argument(
        "--profile",
        default=None,
        help="DSH profile 名称（默认 $DSH_PROFILE，否则 desktop）",
    )
    migrate.add_argument(
        "--dsh-home",
        default=None,
        help="DSH home 目录（默认 $DSH_HOME，否则 ~/.dsh）",
    )
    migrate.add_argument(
        "--apply",
        action="store_true",
        help="真正写入迁移结果（默认只预演、不写任何文件）",
    )
    return parser


def _dispatch_cli(args: argparse.Namespace) -> tuple[int, str]:
    command = args.command
    if command == "setup":
        return run_setup()

    if command == "instruct":
        if args.text_file is not None:
            text = _read_instruction_text_file(args.text_file)
        else:
            text = args.text
        result = execute_instruct(
            args.project,
            text,
            instruction_type=args.type,
            reply_to=args.reply_to,
            expires_hours=args.expires_hours,
        )
        if result["wake_attempted"]:
            wake_text = (
                "已执行（失败详情见 stderr）"
                if result["wake_warning"] is not None
                else "已执行成功"
            )
        elif result["wake_warning"] is not None:
            wake_text = "已跳过（配置警告见 stderr）"
        else:
            wake_text = "未启用（wake_command 未配置或为空）"
        return 0, "\n".join(
            [
                "指令已写入。",
                f"指令 ID：{result['id']}",
                f"写入位置：{result['path']}",
                f"类型：{result['type']}",
                f"过期时间：{result['expires_at']}",
                f"唤醒命令：{wake_text}",
            ]
        )

    if command == "doctor":
        return run_doctor(no_network=args.no_network)

    if command == "test-mail":
        return 0, execute_test_mail()

    if command == "migrate-dsh-plugin":
        return run_migrate_dsh_plugin(
            profile=args.profile,
            dsh_home=args.dsh_home,
            apply=args.apply,
        )

    if command == "notify":
        notify_arguments: dict[str, Any] = {
            "task": args.task,
            "status": args.status,
            "summary": args.summary,
        }
        for name in ("project", "source", "details", "risk"):
            value = getattr(args, name)
            if value is not None:
                notify_arguments[name] = value
        if args.next_step is not None:
            notify_arguments["next"] = args.next_step
        try:
            return 0, execute_notify(notify_arguments)
        except ValidationError as exc:
            raise CliUsageError(str(exc)) from None

    if command == "wait":
        wait_arguments: dict[str, Any] = {
            "project": args.project,
            "timeout_seconds": args.timeout_seconds,
        }
        if args.ack_id is not None:
            wait_arguments["ack_id"] = args.ack_id
        try:
            output = execute_wait_instruction(wait_arguments)
        except ValidationError as exc:
            raise CliUsageError(str(exc)) from None
        return 0, output or ""

    config_file = resolve_config_path()
    data_dir = resolve_data_dir(config_path=config_file)
    if command == "register":
        result = register_project(args.project, args.path, data_dir=data_dir)
        entry = result["entry"]
        status_word = "已登记" if result["created"] else "已登记（幂等成功）"
        lines = [
            f"{status_word}：{entry['project']}",
            f"绑定路径：{entry['path'] if entry['path'] is not None else '未绑定'}",
            f"登记时间：{entry['registered_at']}",
            f"数据目录：{data_dir / entry['project']}",
            "指令文件：instructions.jsonl 已就绪（未清空已有内容）。",
        ]
        if result["path_changed"]:
            lines.append("已为既有项目补充绑定路径。")
        if entry["path"] is not None:
            agents_path = Path(entry["path"]) / AGENTS_FILENAME
            if result["protocol_written"]:
                lines.append(f"已向 {agents_path} 追加协作协议片段。")
            else:
                lines.append(f"{agents_path} 已含协议标记，未重复写入。")
        return 0, "\n".join(lines)

    if command == "unregister":
        unregister_project(args.project, data_dir=data_dir)
        return 0, (
            f"已从登记表移除项目：{args.project}。\n"
            "未删除项目数据目录，也未删除项目 AGENTS.md 中的协议片段。"
        )

    if command == "list":
        rows = list_projects(data_dir)
        return (1 if any(row["error"] is not None for row in rows) else 0), _format_list(
            rows
        )

    if command == "status":
        rows, had_error = status_projects(data_dir, args.project)
        return (1 if had_error else 0), _format_status(rows, args.project)

    raise ToolError(f"未知命令：{command}。")


# ---------------------------------------------------------------------------
# MCP JSON-RPC 协议（newline-delimited stdio）


def _probe_log(event: str, **fields: Any) -> None:
    """探针诊断只写 stderr，绝不写 stdout。"""

    record: dict[str, Any] = {
        "at": dt.datetime.now().astimezone().isoformat(timespec="milliseconds"),
        "event": event,
    }
    record.update(fields)
    try:
        sys.stderr.write(
            "agent-notify-probe: "
            + json.dumps(record, ensure_ascii=False, separators=(",", ":"))
            + "\n"
        )
        sys.stderr.flush()
    except Exception:
        pass


@dataclass
class _RequestContext:
    request_id: Any
    cancel_event: threading.Event = field(default_factory=threading.Event)


def _request_key(request_id: Any) -> str:
    try:
        return json.dumps(
            request_id, ensure_ascii=False, sort_keys=True, separators=(",", ":")
        )
    except (TypeError, ValueError):
        return repr(request_id)


def _probe_wait(
    arguments: Mapping[str, Any],
    request_id: Any,
    cancel_event: threading.Event,
    shutdown_event: threading.Event,
) -> dict[str, Any] | None:
    project = arguments.get("project")
    if not isinstance(project, str) or re.fullmatch(
        r"[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?", project
    ) is None:
        _probe_log("invalid_project", request_id=request_id)
        return text_result(
            "参数错误：project 须为 1–64 位小写字母、数字或连字符，首尾须为字母或数字。",
            is_error=True,
        )

    timeout = arguments.get("timeout_seconds", WAIT_DEFAULT_SECONDS)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 0:
        _probe_log("invalid_timeout", request_id=request_id)
        return text_result(
            "参数错误：timeout_seconds 须为不小于 0 的整数。", is_error=True
        )
    clamped = timeout > WAIT_MAX_SECONDS
    if clamped:
        timeout = WAIT_MAX_SECONDS

    _probe_log(
        "wait_start",
        request_id=request_id,
        project=project,
        timeout_seconds=timeout,
        clamped=clamped,
    )
    deadline = time.monotonic() + timeout
    while True:
        # 取消优先于超时；EOF 与取消同时发生时也不发送正常结果。
        if cancel_event.is_set():
            _probe_log("cancelled", request_id=request_id, project=project)
            return None
        if shutdown_event.is_set():
            _probe_log("eof", request_id=request_id, project=project)
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            _probe_log(
                "timeout",
                request_id=request_id,
                project=project,
                timeout_seconds=timeout,
                clamped=clamped,
            )
            result: dict[str, Any] = {"status": "timeout"}
            if clamped:
                result["clamped"] = True
                result["timeout_seconds"] = timeout
            return text_result(
                json.dumps(result, ensure_ascii=False, separators=(",", ":"))
            )
        cancel_event.wait(min(remaining, 1.0))


def negotiate_protocol_version(requested: Any) -> str:
    if isinstance(requested, str) and requested in SUPPORTED_PROTOCOL_VERSIONS:
        return requested
    return DEFAULT_PROTOCOL_VERSION


def text_result(text: str, *, is_error: bool = False) -> dict[str, Any]:
    result: dict[str, Any] = {"content": [{"type": "text", "text": text}]}
    if is_error:
        result["isError"] = True
    return result


def handle_initialize(params: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "protocolVersion": negotiate_protocol_version(params.get("protocolVersion")),
        "capabilities": {"tools": {}},
        "serverInfo": {"name": SERVER_NAME, "version": __version__},
    }


def handle_tool_call(
    params: Mapping[str, Any],
    *,
    request_id: Any = None,
    cancel_event: threading.Event | None = None,
    shutdown_event: threading.Event | None = None,
) -> dict[str, Any] | None:
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise RpcError(-32602, "Invalid params: tool name is required")

    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return text_result("参数错误：arguments 必须是 JSON 对象。", is_error=True)

    if name == WAIT_TOOL_NAME:
        if cancel_event is None:
            cancel_event = threading.Event()
        if shutdown_event is None:
            shutdown_event = threading.Event()
        try:
            text = execute_wait_instruction(
                arguments,
                cancel_event=cancel_event,
                shutdown_event=shutdown_event,
            )
        except ToolError as exc:
            return text_result(str(exc), is_error=True)
        except Exception as exc:
            return text_result(
                f"等待失败：内部错误（{type(exc).__name__}）。",
                is_error=True,
            )
        if text is None:
            return None
        return text_result(text)

    if name != TOOL_NAME:
        return text_result(
            f"未知工具：{name}。当前可用的工具为 notify、wait_instruction。",
            is_error=True,
        )

    try:
        return text_result(execute_notify(arguments))
    except ToolError as exc:
        return text_result(str(exc), is_error=True)
    except Exception as exc:
        return text_result(
            f"通知失败：内部错误（{type(exc).__name__}）。", is_error=True
        )


def error_response(
    request_id: Any, code: int, message: str, data: Any = None
) -> dict[str, Any]:
    error: dict[str, Any] = {"code": code, "message": message}
    if data is not None:
        error["data"] = data
    return {"jsonrpc": "2.0", "id": request_id, "error": error}


def handle_request(
    message: Any,
    *,
    context: _RequestContext | None = None,
    shutdown_event: threading.Event | None = None,
) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return error_response(None, -32600, "Invalid Request")

    # JSON-RPC 通知没有 id，任何情况下都不回复。
    if "id" not in message:
        return None
    request_id = message.get("id")

    if message.get("jsonrpc") != "2.0":
        return error_response(request_id, -32600, "Invalid Request")

    method = message.get("method")
    if not isinstance(method, str) or not method:
        return error_response(request_id, -32600, "Invalid Request")

    params = message.get("params")
    if params is None:
        params = {}

    try:
        if not isinstance(params, dict):
            raise RpcError(-32602, "Invalid params: expected an object")

        if method == "initialize":
            result = handle_initialize(params)
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": [TOOL_DEFINITION, WAIT_TOOL_DEFINITION]}
        elif method == "tools/call":
            result = handle_tool_call(
                params,
                request_id=context.request_id if context is not None else None,
                cancel_event=context.cancel_event if context is not None else None,
                shutdown_event=shutdown_event,
            )
        else:
            raise RpcError(-32601, f"Method not found: {method}")

        if result is None:
            return None
        return {"jsonrpc": "2.0", "id": request_id, "result": result}
    except RpcError as exc:
        return error_response(request_id, exc.code, exc.message, exc.data)
    except Exception:
        return error_response(request_id, -32603, "Internal error")


def handle_line(raw: bytes | str) -> dict[str, Any] | None:
    if isinstance(raw, bytes):
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            return error_response(None, -32700, "Parse error")
    else:
        text = raw
    try:
        message = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        return error_response(None, -32700, "Parse error")
    return handle_request(message)


def write_message(stream: BinaryIO, message: Mapping[str, Any]) -> None:
    payload = (
        json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        + b"\n"
    )
    stream.write(payload)
    stream.flush()


def _is_wait_call(message: Mapping[str, Any]) -> bool:
    if message.get("method") != "tools/call":
        return False
    params = message.get("params")
    return isinstance(params, dict) and params.get("name") == WAIT_TOOL_NAME


def serve(stdin: BinaryIO, stdout: BinaryIO) -> int:
    """读取线程 + 等待工作线程；等待期间仍处理取消、EOF 和其他请求。"""

    write_lock = threading.Lock()
    contexts_lock = threading.Lock()
    shutdown_event = threading.Event()
    contexts: dict[str, _RequestContext] = {}
    workers: list[threading.Thread] = []

    def send(response: Mapping[str, Any] | None) -> None:
        if response is None or shutdown_event.is_set():
            return
        with write_lock:
            if shutdown_event.is_set():
                return
            try:
                write_message(stdout, response)
            except (BrokenPipeError, OSError):
                shutdown_event.set()

    def run_wait(message: Mapping[str, Any], context: _RequestContext) -> None:
        try:
            response = handle_request(
                message, context=context, shutdown_event=shutdown_event
            )
            if (
                response is not None
                and not context.cancel_event.is_set()
                and not shutdown_event.is_set()
            ):
                send(response)
        except Exception:
            _probe_log("worker_error", request_id=context.request_id)
        finally:
            with contexts_lock:
                contexts.pop(_request_key(context.request_id), None)

    while True:
        raw = stdin.readline()
        if not raw:
            shutdown_event.set()
            with contexts_lock:
                active_contexts = list(contexts.values())
                contexts.clear()
            if active_contexts:
                _probe_log("eof", active_waits=len(active_contexts))
            for context in active_contexts:
                context.cancel_event.set()
            for worker in workers:
                worker.join(timeout=2.0)
            return 0
        if not raw.strip():
            continue

        try:
            text = raw.decode("utf-8") if isinstance(raw, bytes) else raw
            message = json.loads(text)
        except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
            send(error_response(None, -32700, "Parse error"))
            continue
        if not isinstance(message, dict):
            send(error_response(None, -32600, "Invalid Request"))
            continue

        if "id" not in message:
            if message.get("method") == "notifications/cancelled":
                params = message.get("params")
                if isinstance(params, dict) and "requestId" in params:
                    request_id = params["requestId"]
                    with contexts_lock:
                        context = contexts.get(_request_key(request_id))
                    if context is not None:
                        context.cancel_event.set()
                        _probe_log("cancel_notification", request_id=request_id)
                    else:
                        _probe_log("cancel_not_found", request_id=request_id)
            # notifications/initialized 及其他通知不回复。
            continue

        if _is_wait_call(message):
            context = _RequestContext(request_id=message.get("id"))
            with contexts_lock:
                contexts[_request_key(context.request_id)] = context
            worker = threading.Thread(
                target=run_wait,
                args=(message, context),
                daemon=True,
                name="agent-notify-wait",
            )
            workers.append(worker)
            worker.start()
        else:
            send(handle_line(raw))


def _run_server_mode() -> int:
    try:
        data_dir = resolve_data_dir(config_path=resolve_config_path())
        _reconcile_registry_at_startup(data_dir)
    except Exception as exc:
        # 补登记失败只警告；标准输出留给 MCP 协议。
        try:
            sys.stderr.write(
                f"[agent-notify] 启动补登记跳过（{type(exc).__name__}）。\n"
            )
            sys.stderr.flush()
        except Exception:
            pass
    try:
        return serve(sys.stdin.buffer, sys.stdout.buffer)
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        # 诊断只写标准错误，且只写异常类型，避免把可能含敏感值的信息写入日志。
        try:
            sys.stderr.write(f"agent-notify: fatal error: {type(exc).__name__}\n")
            sys.stderr.flush()
        except Exception:
            pass
        return 1


def main(argv: list[str] | None = None) -> int:
    arguments = list(sys.argv[1:] if argv is None else argv)
    if not arguments:
        return _run_server_mode()
    parser = build_cli_parser()
    try:
        parsed = parser.parse_args(arguments)
    except SystemExit as exc:
        if isinstance(exc.code, int):
            return exc.code
        return 0 if exc.code is None else 1
    try:
        exit_code, output = _dispatch_cli(parsed)
    except CliUsageError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except ToolError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    except KeyboardInterrupt:
        print("[agent-notify] 已取消。", file=sys.stderr)
        return 1
    except Exception as exc:
        print(f"[agent-notify] 内部错误（{type(exc).__name__}）。", file=sys.stderr)
        return 1
    if output:
        print(output)
    return exit_code


if __name__ == "__main__":
    raise SystemExit(main())
