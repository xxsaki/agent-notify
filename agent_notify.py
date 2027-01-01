#!/usr/bin/env python3
"""Agent Notify：通过 MCP stdio 工具发送任务通知的本地服务器。

v0.1.0 仅内置邮件通道。程序只使用 Python 标准库，标准输出只写 MCP 协议消息。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import secrets
import smtplib
import ssl
import sys
import tempfile
import threading
import time
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, BinaryIO, Mapping

__version__ = "0.2.0"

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
WAIT_DEFAULT_SECONDS = 240
WAIT_MAX_SECONDS = 600
STATE_LOCK_TIMEOUT_SECONDS = 5.0
RATE_LIMIT_WINDOW_SECONDS = 300
MAX_TRACKED_IDS = 1000
MAX_INSTRUCTION_CHARS = 4000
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
        "等待项目指令：有则立即返回，否则至多等 240 秒（上限 600）。"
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
                "default": 240,
                "description": "本次最多等待秒数；0 只查不等待；超过 600 按 600 处理",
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
        "instructions_offset": 0,
        "consumed_ids": [],
        "seen_ids": [],
        "pending": None,
        "rate_limits": {},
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

    state = _default_state()
    offset = raw.get("instructions_offset", 0)
    if isinstance(offset, bool) or not isinstance(offset, int) or offset < 0:
        raise _corrupt_state(path)
    state["instructions_offset"] = offset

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


def _append_id(ids: list[str], value: str) -> None:
    if value not in ids:
        ids.append(value)
        if len(ids) > MAX_TRACKED_IDS:
            del ids[: -MAX_TRACKED_IDS]


def _scan_instructions(
    project_dir: Path, state: dict[str, Any], now: dt.datetime
) -> tuple[dict[str, Any] | None, list[tuple[str, list[str]]], bool]:
    logs: list[tuple[str, list[str]]] = []
    path = project_dir / "instructions.jsonl"
    try:
        size = path.stat().st_size
    except FileNotFoundError:
        return None, logs, False
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法读取指令文件：{detail}。") from None

    offset = state["instructions_offset"]
    dirty = False
    if size < offset:
        state["instructions_offset"] = 0
        offset = 0
        dirty = True
        logs.append(("警告", ["指令文件变短，已从头重读。"]))
    if size == offset:
        return None, logs, dirty

    try:
        with path.open("rb") as handle:
            handle.seek(offset)
            chunk = handle.read()
    except FileNotFoundError:
        return None, logs, dirty
    except OSError as exc:
        detail = exc.strerror or type(exc).__name__
        raise ToolError(f"无法读取指令文件：{detail}。") from None

    last_newline = chunk.rfind(b"\n")
    if last_newline < 0:
        return None, logs, dirty
    complete = chunk[: last_newline + 1]
    cursor = 0
    while cursor < len(complete):
        newline = complete.find(b"\n", cursor)
        raw = complete[cursor:newline]
        if raw.endswith(b"\r"):
            raw = raw[:-1]
        cursor = newline + 1
        if not raw:
            dirty = True
            continue
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            logs.append(
                ("警告", [f"坏行（字节偏移 {offset + cursor}）：无法按 UTF-8 解码，已跳过。"])
            )
            dirty = True
            continue
        try:
            data = json.loads(text)
        except (json.JSONDecodeError, ValueError):
            logs.append(
                ("警告", [f"坏行（字节偏移 {offset + cursor}）：不是有效 JSON，已跳过。"])
            )
            dirty = True
            continue
        instruction, error = _validate_instruction_data(data)
        if error is not None:
            logs.append(
                ("警告", [f"坏行（字节偏移 {offset + cursor}）：{error}，已跳过。"])
            )
            dirty = True
            continue

        ident = instruction["id"]
        if ident in state["seen_ids"] or ident in state["consumed_ids"]:
            logs.append(("警告", [f"重复指令 id：{ident}，已忽略。"]))
            dirty = True
            continue
        _append_id(state["seen_ids"], ident)
        if now >= instruction["expires_at"]:
            logs.append(("警告", [f"指令已过期：{ident}，已跳过。"]))
            dirty = True
            continue
        if instruction["type"] == "instruction":
            state["pending"] = _pending_from_instruction(instruction)
            state["instructions_offset"] = offset + cursor
            logs.append(("指令送达", _instruction_log_lines(instruction)))
            return instruction, logs, True

        _append_id(state["consumed_ids"], ident)
        state["instructions_offset"] = offset + cursor
        logs.append(("指令送达", _instruction_log_lines(instruction)))
        return instruction, logs, True

    state["instructions_offset"] = offset + len(complete)
    return None, logs, True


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
    """等待项目指令；取消/EOF 返回 None，其余返回紧凑 JSON 文本。"""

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

                pending_raw = state.get("pending")
                if pending_raw is not None:
                    pending_inst, error = _validate_pending(pending_raw)
                    if error is not None:
                        raise _corrupt_state(project_dir / "state.json")
                    if now_value >= pending_inst["expires_at"]:
                        state["pending"] = None
                        _append_id(state["consumed_ids"], pending_inst["id"])
                        logs.append(
                            (
                                "警告",
                                [f"待确认指令已过期，已丢弃：{pending_inst['id']}。"],
                            )
                        )
                        pending_raw = None
                        dirty = True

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
                                _append_id(state["consumed_ids"], ack_id)
                                logs.append(("指令确认", [f"ack：{ack_id}"]))
                                dirty = True
                            else:
                                raise ToolError(
                                    "参数错误：ack_id 与当前待确认指令不匹配，"
                                    "本次未确认任何指令。"
                                )
                        elif ack_id in state["consumed_ids"]:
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
                    instruction, scan_logs, scan_dirty = _scan_instructions(
                        project_dir, state, now_value
                    )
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

    return (
        "发送成功。收件人："
        + "、".join(result.recipients)
        + f"；标题：{result.subject}"
        + f"；通知编号：{notification_id}"
    )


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

    timeout = arguments.get("timeout_seconds", 240)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 0:
        _probe_log("invalid_timeout", request_id=request_id)
        return text_result(
            "参数错误：timeout_seconds 须为不小于 0 的整数。", is_error=True
        )
    clamped = timeout > 600
    if clamped:
        timeout = 600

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


def main() -> int:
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


if __name__ == "__main__":
    raise SystemExit(main())
