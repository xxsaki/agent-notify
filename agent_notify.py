#!/usr/bin/env python3
"""Agent Notify：通过 MCP stdio 工具发送任务通知的本地服务器。

v0.1.0 仅内置邮件通道。程序只使用 Python 标准库，标准输出只写 MCP 协议消息。
"""

from __future__ import annotations

import datetime as dt
import json
import os
import re
import smtplib
import ssl
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from pathlib import Path
from typing import Any, BinaryIO, Mapping

__version__ = "0.1.0"

SERVER_NAME = "agent-notify"
TOOL_NAME = "notify"
DEFAULT_PROTOCOL_VERSION = "2025-06-18"
SUPPORTED_PROTOCOL_VERSIONS = ("2025-06-18",)

VALID_STATUSES = ("done", "blocked", "failed", "question")
MAX_FIELD_CHARS = 4000
TRUNCATION_MARKER = "（已截断）"
SMTP_TIMEOUT_SECONDS = 15

CONFIG_ENV = "AGENT_NOTIFY_CONFIG"
CONFIG_FILENAME = "config.json"
FAILURE_LOG_FILENAME = "notify-failures.log"

TOOL_DEFINITION: dict[str, Any] = {
    "name": TOOL_NAME,
    "description": (
        "向外部接收方发送一条任务通知（v0.1.0 使用邮件通道）。当任务完成、卡住、"
        "失败或需要确认时调用。通知内容会进入邮箱，请勿填入密码、令牌、账号等敏感信息。"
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
                "description": "可选：来源项目或 agent，如 my-project / my-agent",
            },
            "details": {
                "type": "string",
                "description": "可选：测试结果、提交号等自由文本",
            },
            "risk": {"type": "string", "description": "可选：未完成项与风险"},
            "next": {"type": "string", "description": "可选：下一步建议"},
        },
        "required": ["task", "status", "summary"],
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
    allowed = {"task", "status", "summary", "source", "details", "risk", "next"}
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
        errors.append("channel 必须是 email（v0.1.0 仅支持邮件通道）")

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

    if errors:
        raise ConfigError("配置错误：" + "；".join(errors) + "。")

    return {
        "channel": "email",
        "smtp_host": smtp_host,
        "smtp_port": smtp_port,
        "smtp_security": smtp_security,
        "username": username,
        "password": password,
        "from": from_address,
        "to": recipients,
    }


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
            "配置错误：不支持的 channel（v0.1.0 仅支持 email）。"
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
) -> str:
    """执行一次 notify 调用，成功返回收件人与最终标题，失败抛 ToolError。"""

    notification = prepare_notification(arguments, sent_at)
    path = (
        Path(config_path)
        if config_path is not None
        else resolve_config_path()
    )
    config = load_config(path)
    channel = create_channel(config)

    try:
        result = channel.send(notification)
    except ChannelSendError as exc:
        reason = str(exc)
        failed_at = dt.datetime.now().astimezone()
        try:
            write_failure_log(path, notification, reason, failed_at)
        except Exception as log_exc:
            detail = getattr(log_exc, "strerror", None) or type(log_exc).__name__
            raise ToolError(
                f"发送失败：{reason}；并且失败日志写入失败："
                f"{type(log_exc).__name__}（{detail}）。"
                "通知内容未能留存，请检查配置目录的写入权限。"
            ) from None
        raise ToolError(
            f"发送失败：{reason}；本次通知内容已追加写入失败日志"
            f" {FAILURE_LOG_FILENAME}。"
        ) from None

    return (
        "发送成功。收件人："
        + "、".join(result.recipients)
        + f"；标题：{result.subject}"
    )


# ---------------------------------------------------------------------------
# MCP JSON-RPC 协议（newline-delimited stdio）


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


def handle_tool_call(params: Mapping[str, Any]) -> dict[str, Any]:
    name = params.get("name")
    if not isinstance(name, str) or not name:
        raise RpcError(-32602, "Invalid params: tool name is required")

    arguments = params.get("arguments")
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        return text_result("参数错误：arguments 必须是 JSON 对象。", is_error=True)

    if name != TOOL_NAME:
        return text_result(
            f"未知工具：{name}。当前可用的工具只有 notify。", is_error=True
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


def handle_request(message: Any) -> dict[str, Any] | None:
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
            result = {"tools": [TOOL_DEFINITION]}
        elif method == "tools/call":
            result = handle_tool_call(params)
        else:
            raise RpcError(-32601, f"Method not found: {method}")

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


def serve(stdin: BinaryIO, stdout: BinaryIO) -> int:
    """逐行处理 JSON-RPC；EOF 时干净退出。仅输出协议响应。"""

    while True:
        raw = stdin.readline()
        if not raw:
            return 0
        if not raw.strip():
            continue
        response = handle_line(raw)
        if response is not None:
            write_message(stdout, response)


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
