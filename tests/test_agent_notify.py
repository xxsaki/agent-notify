"""Agent Notify v0.10.0 的单元测试、CLI 与协议集成测试。

全部使用模拟 SMTP 和临时目录，不读取用户本地配置、不发送真实邮件。
运行方式（项目根目录）：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import contextlib
import datetime as dt
import hashlib
import io
import json
import os
import smtplib
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from collections import namedtuple
from email import policy
from email.parser import BytesParser
from pathlib import Path
from unittest import mock

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import agent_notify as an  # noqa: E402


FIXED_TIME = dt.datetime(
    2027, 1, 1, 19, 26, 23, tzinfo=dt.timezone(dt.timedelta(hours=9))
)
SECRET_PASSWORD = "App-Passw0rd-SECRET-987654321"
SECRET_USERNAME = "sender-secret@example.invalid"
SECRET_FROM = "from-secret@example.invalid"
SECRET_HOST = "smtp-secret.example.invalid"
SECRET_TO = ("recipient-secret@example.invalid", "second-secret@example.invalid")


def valid_arguments(**overrides: object) -> dict[str, object]:
    arguments: dict[str, object] = {
        "task": "通知插件测试",
        "status": "done",
        "summary": "完成了任务",
    }
    arguments.update(overrides)
    return arguments


def base_config() -> dict[str, object]:
    return {
        "channel": "email",
        "smtp_host": SECRET_HOST,
        "smtp_port": 465,
        "smtp_security": "ssl",
        "username": SECRET_USERNAME,
        "password": SECRET_PASSWORD,
        "from": SECRET_FROM,
        "to": list(SECRET_TO),
    }


class TemporaryProjectMixin(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self._temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self._temporary.cleanup)
        self.tmp = Path(self._temporary.name)
        self.config_path = self.tmp / "config.json"
        self.data_dir = self.tmp / "data"
        self._data_env = mock.patch.dict(
            os.environ,
            {
                an.DATA_DIR_ENV: str(self.data_dir),
                an.CONFIG_ENV: str(self.tmp / "unused-config.json"),
            },
        )
        self._data_env.start()
        self.addCleanup(self._data_env.stop)

    def register(self, project: str = "proj-1", **overrides: object) -> Path:
        data_dir = Path(overrides.pop("data_dir", self.data_dir))
        result = an.register_project(project, data_dir=data_dir, **overrides)
        return data_dir / result["entry"]["project"]

    def write_config(
        self, data: object, path: Path | None = None
    ) -> Path:
        target = self.config_path if path is None else path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8"
        )
        return target


class ParameterAndCompositionTests(unittest.TestCase):
    def test_version_and_tool_schema(self) -> None:
        self.assertEqual(an.__version__, "0.10.0")
        schema = an.TOOL_DEFINITION
        self.assertEqual(schema["name"], "notify")
        properties = schema["inputSchema"]["properties"]
        self.assertEqual(
            set(properties),
            {
                "task",
                "status",
                "summary",
                "source",
                "details",
                "risk",
                "next",
                "project",
            },
        )
        self.assertEqual(
            schema["inputSchema"]["required"], ["task", "status", "summary"]
        )
        self.assertEqual(
            properties["status"]["enum"],
            ["done", "blocked", "failed", "question"],
        )
        self.assertFalse(schema["inputSchema"]["additionalProperties"])
        self.assertEqual(len(schema["inputSchema"]["required"]), 3)
        self.assertEqual(
            properties["project"]["pattern"], an.PROJECT_PATTERN.pattern
        )
        self.assertEqual(
            an.WAIT_TOOL_DEFINITION["inputSchema"]["properties"]["project"][
                "pattern"
            ],
            an.PROJECT_PATTERN.pattern,
        )

    def test_native_tool_specs_match_core(self) -> None:
        spec_path = (
            Path(__file__).resolve().parent.parent
            / "dsh-muse-dispatch"
            / "native-tools.json"
        )
        spec = json.loads(spec_path.read_text(encoding="utf-8"))
        self.assertEqual(spec["version"], 1)
        by_name = {tool["name"]: tool for tool in spec["tools"]}
        self.assertEqual(
            by_name,
            {
                an.TOOL_DEFINITION["name"]: an.TOOL_DEFINITION,
                an.WAIT_TOOL_DEFINITION["name"]: an.WAIT_TOOL_DEFINITION,
            },
        )

    def test_every_required_field_missing_is_reported(self) -> None:
        with self.assertRaises(an.ValidationError) as caught:
            an.prepare_notification({})
        text = str(caught.exception)
        for field in ("task", "status", "summary"):
            self.assertIn(f"缺少必填参数：{field}", text)

    def test_each_required_field_missing_reported(self) -> None:
        for field in ("task", "status", "summary"):
            with self.subTest(field=field):
                args = valid_arguments()
                del args[field]
                with self.assertRaises(an.ValidationError) as caught:
                    an.prepare_notification(args)
                self.assertIn(f"缺少必填参数：{field}", str(caught.exception))

    def test_required_null_empty_and_whitespace_rejected(self) -> None:
        for field in ("task", "summary"):
            for value in (None, "", "   ", "\t\n"):
                with self.subTest(field=field, value=value):
                    with self.assertRaises(an.ValidationError) as caught:
                        an.prepare_notification(valid_arguments(**{field: value}))
                    text = str(caught.exception)
                    self.assertIn(field, text)
                    self.assertIn("不能为空", text)

        for value in (None, "", "  ", "\t"):
            with self.subTest(status=value):
                with self.assertRaises(an.ValidationError):
                    an.prepare_notification(valid_arguments(status=value))

    def test_status_must_be_one_of_four_allowed_values(self) -> None:
        for status in an.VALID_STATUSES:
            with self.subTest(valid=status):
                notification = an.prepare_notification(
                    valid_arguments(status=status), sent_at=FIXED_TIME
                )
                self.assertEqual(notification.status, status)

        for invalid in ("finished", "DONE", "done ", "ok", 1, ["done"], True):
            with self.subTest(invalid=invalid):
                with self.assertRaises(an.ValidationError) as caught:
                    an.prepare_notification(valid_arguments(status=invalid))
                self.assertIn("status", str(caught.exception))

    def test_wrong_types_are_rejected_without_crashing(self) -> None:
        for field, value in (
            ("task", 123),
            ("task", ["x"]),
            ("summary", {"text": "x"}),
            ("source", 0),
            ("details", True),
            ("risk", []),
            ("next", {}),
        ):
            with self.subTest(field=field, value=value):
                with self.assertRaises(an.ValidationError) as caught:
                    an.prepare_notification(valid_arguments(**{field: value}))
                self.assertIn("必须是字符串", str(caught.exception))

    def test_unknown_argument_is_rejected(self) -> None:
        with self.assertRaises(an.ValidationError) as caught:
            an.prepare_notification(valid_arguments(extra="x", alpha=1))
        text = str(caught.exception)
        self.assertIn("不支持的参数", text)
        self.assertIn("alpha", text)
        self.assertIn("extra", text)

    def test_arguments_must_be_object(self) -> None:
        for value in ([], "text", 1, None):
            with self.subTest(value=value):
                with self.assertRaises(an.ValidationError):
                    an.prepare_notification(value)  # type: ignore[arg-type]

    def test_optional_blank_or_null_is_omitted(self) -> None:
        for value in (None, "", "   ", "\n\t"):
            with self.subTest(value=value):
                notification = an.prepare_notification(
                    valid_arguments(
                        source=value, details=value, risk=value, next=value
                    ),
                    sent_at=FIXED_TIME,
                )
                self.assertIsNone(notification.source)
                self.assertIsNone(notification.details)
                self.assertIsNone(notification.risk)
                self.assertIsNone(notification.next_step)

    def test_truncation_boundary_and_marker_not_counted(self) -> None:
        exact = "字" * 4000
        self.assertEqual(an.truncate_field(exact), exact)
        self.assertFalse(an.truncate_field(exact).endswith(an.TRUNCATION_MARKER))

        longer = "甲" * 4000 + "乙"
        truncated = an.truncate_field(longer)
        self.assertEqual(truncated, "甲" * 4000 + "（已截断）")
        self.assertEqual(len(truncated), 4005)
        self.assertTrue(truncated.endswith("（已截断）"))
        self.assertNotIn("乙", truncated)

    def test_all_text_fields_are_truncated_and_title_uses_truncated_source(self) -> None:
        raw = "x" * 4001
        args = {
            "task": raw,
            "status": "blocked",
            "summary": raw,
            "source": raw,
            "details": raw,
            "risk": raw,
            "next": raw,
        }
        notification = an.prepare_notification(args, sent_at=FIXED_TIME)
        for value in (
            notification.task,
            notification.summary,
            notification.source,
            notification.details,
            notification.risk,
            notification.next_step,
        ):
            self.assertEqual(len(value), 4005)
            self.assertTrue(value.endswith("（已截断）"))
        self.assertEqual(notification.task, "x" * 4000 + "（已截断）")
        self.assertNotIn("x" * 4001, an.build_subject(notification))
        self.assertTrue(an.build_subject(notification).endswith("（已截断）"))

    def test_title_without_and_with_source(self) -> None:
        plain = an.prepare_notification(valid_arguments(), sent_at=FIXED_TIME)
        self.assertEqual(an.build_subject(plain), "[done] 通知插件测试")

        sourced = an.prepare_notification(
            valid_arguments(source="my-project / my-agent"), sent_at=FIXED_TIME
        )
        self.assertEqual(
            an.build_subject(sourced),
            "[done] [my-project / my-agent] 通知插件测试",
        )

    def test_title_cannot_be_broken_by_line_breaks(self) -> None:
        notification = an.prepare_notification(
            valid_arguments(
                task="第一行\n第二行\r\n第三行",
                source="project / agent\tname",
            ),
            sent_at=FIXED_TIME,
        )
        subject = an.build_subject(notification)
        self.assertEqual(subject, "[done] [project / agent name] 第一行 第二行 第三行")
        self.assertNotIn("\n", subject)
        self.assertNotIn("\r", subject)
        # 正文保持调用方提供的原始文本，只截断，不做标题折叠。
        self.assertIn("第一行\n第二行\r\n第三行", an.build_body(notification))

    def test_body_with_all_fields_exact_order_and_timezone(self) -> None:
        notification = an.prepare_notification(
            valid_arguments(
                status="question",
                source="my-project / my-agent",
                details="测试 88/88 通过；提交 abc123",
                risk="尚未真正发信",
                next="待 Muse 审核",
            ),
            sent_at=FIXED_TIME,
        )
        expected = "\n".join(
            [
                "任务：通知插件测试",
                "状态：question",
                "摘要：完成了任务",
                "来源：my-project / my-agent",
                "详情：测试 88/88 通过；提交 abc123",
                "风险：尚未真正发信",
                "下一步建议：待 Muse 审核",
                "发送时间：2027-01-01 19:26:23 +09:00",
            ]
        )
        self.assertEqual(an.build_body(notification), expected)
        labels = [line.split("：", 1)[0] for line in expected.splitlines()]
        self.assertEqual(
            labels,
            ["任务", "状态", "摘要", "来源", "详情", "风险", "下一步建议", "发送时间"],
        )

    def test_body_omits_empty_optional_lines(self) -> None:
        notification = an.prepare_notification(
            valid_arguments(), sent_at=FIXED_TIME
        )
        body = an.build_body(notification)
        self.assertEqual(
            body,
            "\n".join(
                [
                    "任务：通知插件测试",
                    "状态：done",
                    "摘要：完成了任务",
                    "发送时间：2027-01-01 19:26:23 +09:00",
                ]
            ),
        )
        for label in ("来源：", "详情：", "风险：", "下一步建议："):
            self.assertNotIn(label, body)

    def test_timezone_format_includes_half_hour_and_negative_offsets(self) -> None:
        plus = dt.datetime(
            2027, 7, 1, 8, 5, 9, tzinfo=dt.timezone(dt.timedelta(hours=5, minutes=30))
        )
        minus = dt.datetime(
            2027, 7, 1, 8, 5, 9, tzinfo=dt.timezone(dt.timedelta(hours=-4))
        )
        self.assertEqual(an.format_local_timestamp(plus), "2027-07-01 08:05:09 +05:30")
        self.assertEqual(an.format_local_timestamp(minus), "2027-07-01 08:05:09 -04:00")

    def test_default_sent_at_is_local_and_timezone_aware(self) -> None:
        before = dt.datetime.now().astimezone()
        notification = an.prepare_notification(valid_arguments())
        after = dt.datetime.now().astimezone()
        self.assertIsNotNone(notification.sent_at.utcoffset())
        self.assertGreaterEqual(notification.sent_at, before)
        self.assertLessEqual(notification.sent_at, after)


class ConfigurationTests(TemporaryProjectMixin):
    def test_environment_variable_has_priority(self) -> None:
        script = self.tmp / "app" / "agent_notify.py"
        env_path = self.tmp / "elsewhere" / "custom.json"
        resolved = an.resolve_config_path(
            env={an.CONFIG_ENV: str(env_path)}, script_path=script
        )
        self.assertEqual(resolved, env_path.resolve())

    def test_default_is_script_directory_not_cwd(self) -> None:
        script = self.tmp / "app" / "agent_notify.py"
        old_cwd = os.getcwd()
        try:
            os.chdir(self.tmp)
            resolved = an.resolve_config_path(env={}, script_path=script)
        finally:
            os.chdir(old_cwd)
        self.assertEqual(resolved, (self.tmp / "app" / "config.json").resolve())
        self.assertNotEqual(resolved.parent, self.tmp.resolve())

    def test_relative_environment_path_is_relative_to_script(self) -> None:
        script = self.tmp / "app" / "agent_notify.py"
        resolved = an.resolve_config_path(
            env={an.CONFIG_ENV: "alt/custom.json"}, script_path=script
        )
        self.assertEqual(resolved, (self.tmp / "app" / "alt" / "custom.json").resolve())

    def test_blank_environment_variable_falls_back_to_script_directory(self) -> None:
        script = self.tmp / "app" / "agent_notify.py"
        for value in ("", "   "):
            with self.subTest(value=value):
                resolved = an.resolve_config_path(
                    env={an.CONFIG_ENV: value}, script_path=script
                )
                self.assertEqual(resolved, (self.tmp / "app" / "config.json").resolve())

    def test_load_valid_config_returns_explicit_fields(self) -> None:
        data = base_config()
        self.write_config(data)
        loaded = an.load_config(self.config_path)
        self.assertEqual(loaded, data)

    def test_missing_config_file_is_readable_error(self) -> None:
        with self.assertRaises(an.ConfigError) as caught:
            an.load_config(self.tmp / "absent.json")
        text = str(caught.exception)
        self.assertIn("找不到配置文件", text)
        self.assertIn("config.json", text)

    def test_invalid_json_reports_position_without_traceback(self) -> None:
        self.config_path.write_text('{"channel": "email",', encoding="utf-8")
        with self.assertRaises(an.ConfigError) as caught:
            an.load_config(self.config_path)
        text = str(caught.exception)
        self.assertIn("不是有效的 JSON", text)
        self.assertIn("第 1 行", text)
        self.assertNotIn("Traceback", text)

    def test_top_level_must_be_object(self) -> None:
        for value in ([], "text", 1, None):
            with self.subTest(value=value):
                self.write_config(value)
                with self.assertRaises(an.ConfigError) as caught:
                    an.load_config(self.config_path)
                self.assertIn("顶层必须是 JSON 对象", str(caught.exception))

    def test_each_missing_field_is_named(self) -> None:
        for field in (
            "channel",
            "smtp_host",
            "smtp_port",
            "smtp_security",
            "username",
            "password",
            "from",
            "to",
        ):
            with self.subTest(field=field):
                data = base_config()
                del data[field]
                self.write_config(data)
                with self.assertRaises(an.ConfigError) as caught:
                    an.load_config(self.config_path)
                text = str(caught.exception)
                self.assertIn("缺少必填配置字段", text)
                self.assertIn(field, text)

    def test_all_fields_required_even_for_none_security(self) -> None:
        data = base_config()
        data["smtp_security"] = "none"
        del data["password"]
        self.write_config(data)
        with self.assertRaises(an.ConfigError) as caught:
            an.load_config(self.config_path)
        self.assertIn("password", str(caught.exception))

    def test_invalid_field_values_are_named_without_echoing_values(self) -> None:
        cases: list[tuple[str, object, str]] = [
            ("channel", "telegram-secret-value", "channel"),
            ("smtp_host", "", "smtp_host"),
            ("smtp_host", 123, "smtp_host"),
            ("smtp_port", 0, "smtp_port"),
            ("smtp_port", 65536, "smtp_port"),
            ("smtp_port", "465", "smtp_port"),
            ("smtp_port", True, "smtp_port"),
            ("smtp_port", 465.0, "smtp_port"),
            ("smtp_security", "tls", "smtp_security"),
            ("smtp_security", None, "smtp_security"),
            ("username", "", "username"),
            ("password", "", "password"),
            ("password", 12345, "password"),
            ("from", "   ", "from"),
            ("from", "a@example.invalid\r\nBcc: attacker@example.invalid", "from"),
            ("to", [], "to"),
            ("to", "recipient@example.invalid", "to"),
            ("to", ["ok@example.invalid", ""], "to[1]"),
            ("to", ["ok@example.invalid", 7], "to[1]"),
            ("to", ["ok@example.invalid", "x@example.invalid\nBcc: y@example.invalid"], "to[1]"),
        ]
        for field, value, expected_name in cases:
            with self.subTest(field=field, value=value):
                data = base_config()
                data[field] = value
                self.write_config(data)
                with self.assertRaises(an.ConfigError) as caught:
                    an.load_config(self.config_path)
                text = str(caught.exception)
                self.assertIn(expected_name, text)
                self.assertIn("配置错误", text)
                self.assertNotIn(SECRET_PASSWORD, text)
                self.assertNotIn("telegram-secret-value", text)

    def test_secret_not_in_error_and_email_config_repr_hides_password(self) -> None:
        data = base_config()
        data["channel"] = "unknown-secret-channel"
        data["smtp_security"] = "bogus-secret-security"
        self.write_config(data)
        with self.assertRaises(an.ConfigError) as caught:
            an.load_config(self.config_path)
        text = str(caught.exception)
        for secret in (
            SECRET_PASSWORD,
            SECRET_USERNAME,
            SECRET_FROM,
            SECRET_HOST,
            *SECRET_TO,
            "unknown-secret-channel",
            "bogus-secret-security",
        ):
            self.assertNotIn(secret, text)

        loaded = data.copy()
        loaded["channel"] = "email"
        loaded["smtp_security"] = "ssl"
        email_config = an.EmailConfig.from_mapping(loaded)
        self.assertNotIn(SECRET_PASSWORD, repr(email_config))
        self.assertEqual(email_config.password, SECRET_PASSWORD)
        self.assertEqual(email_config.to, SECRET_TO)

    def test_unsupported_channel_when_creating_channel(self) -> None:
        data = base_config()
        data["channel"] = "webhook"
        with self.assertRaises(an.ConfigError) as caught:
            an.create_channel(data)
        self.assertIn("不支持的 channel", str(caught.exception))
        self.assertNotIn("webhook", str(caught.exception))


class FakeSMTPMixin(unittest.TestCase):
    def setUp(self) -> None:
        super().setUp()
        self.notification = an.prepare_notification(
            valid_arguments(source="my-project / my-agent"),
            sent_at=FIXED_TIME,
        )

    @staticmethod
    def make_smtp_mock(*, refused: dict | None = None) -> mock.MagicMock:
        smtp = mock.MagicMock(name="fake_smtp")
        smtp.__enter__.return_value = smtp
        smtp.__exit__.return_value = False
        smtp.send_message.return_value = {} if refused is None else refused
        return smtp

    def make_email_channel(self, security: str = "ssl") -> an.EmailChannel:
        data = base_config()
        data["smtp_security"] = security
        return an.EmailChannel(an.EmailConfig.from_mapping(data))

    @staticmethod
    def extract_message(smtp: mock.MagicMock) -> BytesParser:
        sent_bytes = smtp.send_message.call_args.args[0].as_bytes()
        return BytesParser(policy=policy.default).parsebytes(sent_bytes)


class EmailChannelTests(FakeSMTPMixin):
    def test_ssl_mode_uses_smtp_ssl_timeout_15_login_and_sends_once(self) -> None:
        smtp = self.make_smtp_mock()
        channel = self.make_email_channel("ssl")
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp) as ctor:
            result = channel.send(self.notification)
        self.assertEqual(ctor.call_count, 1)
        kwargs = ctor.call_args.kwargs
        self.assertEqual(kwargs["host"], SECRET_HOST)
        self.assertEqual(kwargs["port"], 465)
        self.assertEqual(kwargs["timeout"], 15)
        self.assertIsInstance(kwargs["context"], object)
        self.assertNotIn("server_hostname", kwargs)
        self.assertEqual(smtp.ehlo.call_count, 1)
        smtp.starttls.assert_not_called()
        smtp.login.assert_called_once_with(SECRET_USERNAME, SECRET_PASSWORD)
        smtp.send_message.assert_called_once()
        call = smtp.send_message.call_args
        self.assertEqual(call.kwargs["from_addr"], SECRET_FROM)
        self.assertEqual(call.kwargs["to_addrs"], list(SECRET_TO))
        self.assertEqual(result.recipients, SECRET_TO)
        self.assertEqual(
            result.subject, "[done] [my-project / my-agent] 通知插件测试"
        )

    def test_starttls_mode_uses_ehlo_starttls_ehlo_before_login(self) -> None:
        smtp = self.make_smtp_mock()
        channel = self.make_email_channel("starttls")
        with (
            mock.patch.object(an.smtplib, "SMTP", return_value=smtp) as ctor,
            mock.patch.object(an.smtplib, "SMTP_SSL") as ssl_ctor,
        ):
            result = channel.send(self.notification)
        ssl_ctor.assert_not_called()
        kwargs = ctor.call_args.kwargs
        self.assertEqual(kwargs["host"], SECRET_HOST)
        self.assertEqual(kwargs["port"], 465)
        self.assertEqual(kwargs["timeout"], 15)
        self.assertNotIn("context", kwargs)
        self.assertEqual(smtp.ehlo.call_count, 2)
        smtp.starttls.assert_called_once()
        self.assertIn("context", smtp.starttls.call_args.kwargs)
        self.assertEqual(smtp.login.call_count, 1)
        self.assertEqual(smtp.send_message.call_count, 1)
        self.assertEqual(result.recipients, SECRET_TO)

    def test_none_mode_still_logs_in_and_does_not_start_tls(self) -> None:
        smtp = self.make_smtp_mock()
        channel = self.make_email_channel("none")
        with mock.patch.object(an.smtplib, "SMTP", return_value=smtp) as ctor:
            channel.send(self.notification)
        self.assertEqual(ctor.call_count, 1)
        self.assertEqual(ctor.call_args.kwargs["timeout"], 15)
        self.assertNotIn("context", ctor.call_args.kwargs)
        smtp.ehlo.assert_called_once()
        smtp.starttls.assert_not_called()
        smtp.login.assert_called_once_with(SECRET_USERNAME, SECRET_PASSWORD)
        smtp.send_message.assert_called_once()

    def test_message_has_expected_headers_plain_body_and_utf8(self) -> None:
        smtp = self.make_smtp_mock()
        channel = self.make_email_channel("ssl")
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            result = channel.send(self.notification)
        parsed = self.extract_message(smtp)
        self.assertEqual(parsed["Subject"], result.subject)
        self.assertEqual(parsed["From"], SECRET_FROM)
        self.assertEqual(parsed["To"], ", ".join(SECRET_TO))
        self.assertIsNotNone(parsed["Date"])
        self.assertIsNotNone(parsed["Message-ID"])
        self.assertEqual(parsed.get_content_type(), "text/plain")
        self.assertEqual(parsed.get_content_charset(), "utf-8")
        expected_body = an.build_body(self.notification)
        # MIME 序列化会补一个正文末尾换行；字段与行序应完全一致。
        self.assertEqual(parsed.get_content().rstrip("\n"), expected_body)
        self.assertIn("通知插件测试", parsed.get_content())
        self.assertNotIn(SECRET_PASSWORD, parsed.as_string())

    def test_email_subject_uses_without_source_variant(self) -> None:
        smtp = self.make_smtp_mock()
        notification = an.prepare_notification(valid_arguments(), sent_at=FIXED_TIME)
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            result = self.make_email_channel().send(notification)
        self.assertEqual(result.subject, "[done] 通知插件测试")
        self.assertEqual(self.extract_message(smtp)["Subject"], "[done] 通知插件测试")

    def test_timeout_returns_error_once_without_retry(self) -> None:
        smtp = self.make_smtp_mock()
        smtp.send_message.side_effect = TimeoutError("timed out")
        channel = self.make_email_channel("ssl")
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp) as ctor:
            with self.assertRaises(an.ChannelSendError) as caught:
                channel.send(self.notification)
        text = str(caught.exception)
        self.assertIn("TimeoutError", text)
        self.assertIn("timed out", text)
        self.assertEqual(ctor.call_count, 1)
        self.assertEqual(smtp.send_message.call_count, 1)
        self.assertEqual(smtp.login.call_count, 1)

    def test_connection_failure_returns_error_without_retry(self) -> None:
        channel = self.make_email_channel("ssl")
        with mock.patch.object(
            an.smtplib, "SMTP_SSL", side_effect=ConnectionRefusedError("refused")
        ) as ctor:
            with self.assertRaises(an.ChannelSendError) as caught:
                channel.send(self.notification)
        self.assertIn("ConnectionRefusedError", str(caught.exception))
        self.assertIn("refused", str(caught.exception))
        self.assertEqual(ctor.call_count, 1)

    def test_auth_or_server_error_is_redacted(self) -> None:
        smtp = self.make_smtp_mock()
        leaked = (
            f"login failed {SECRET_HOST} {SECRET_USERNAME} {SECRET_PASSWORD} "
            f"{SECRET_FROM} {SECRET_TO[0]} {SECRET_TO[1]}"
        )
        smtp.login.side_effect = RuntimeError(leaked)
        channel = self.make_email_channel("ssl")
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ChannelSendError) as caught:
                channel.send(self.notification)
        text = str(caught.exception)
        for secret in (
            SECRET_PASSWORD,
            SECRET_USERNAME,
            SECRET_FROM,
            SECRET_HOST,
            *SECRET_TO,
        ):
            self.assertNotIn(secret, text)
            self.assertNotIn(secret.lower(), text)
        self.assertIn("***", text)
        smtp.send_message.assert_not_called()

    def test_all_recipients_refused_raises_and_does_not_claim_success(self) -> None:
        smtp = self.make_smtp_mock()
        smtp.send_message.side_effect = smtplib.SMTPRecipientsRefused(
            {SECRET_TO[0]: (550, b"mailbox unavailable")}
        )
        channel = self.make_email_channel("ssl")
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ChannelSendError) as caught:
                channel.send(self.notification)
        text = str(caught.exception)
        self.assertIn("SMTPRecipientsRefused", text)
        self.assertNotIn(SECRET_TO[0], text)
        self.assertEqual(smtp.send_message.call_count, 1)

    def test_partial_refused_recipients_is_failure(self) -> None:
        smtp = self.make_smtp_mock(
            refused={SECRET_TO[1]: (550, b"mailbox unavailable")}
        )
        channel = self.make_email_channel("ssl")
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ChannelSendError) as caught:
                channel.send(self.notification)
        self.assertIn("部分收件人被服务器拒绝（1 个）", str(caught.exception))

    def test_multiple_recipients_are_all_passed_once(self) -> None:
        smtp = self.make_smtp_mock()
        channel = self.make_email_channel("ssl")
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            result = channel.send(self.notification)
        self.assertEqual(result.recipients, SECRET_TO)
        self.assertEqual(len(result.recipients), 2)
        self.assertEqual(smtp.send_message.call_count, 1)


class ToolExecutionTests(TemporaryProjectMixin, FakeSMTPMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())

    def test_success_returns_recipients_and_title_and_writes_no_log(self) -> None:
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            text = an.execute_notify(
                valid_arguments(source="project / agent"),
                config_path=self.config_path,
                sent_at=FIXED_TIME,
            )
        self.assertIn("发送成功", text)
        self.assertIn(SECRET_TO[0], text)
        self.assertIn(SECRET_TO[1], text)
        self.assertIn("[done] [project / agent] 通知插件测试", text)
        self.assertNotIn(SECRET_PASSWORD, text)
        self.assertFalse((self.tmp / "notify-failures.log").exists())
        self.assertEqual(smtp.send_message.call_count, 1)

    def test_success_text_contains_no_secret_even_if_smtp_mock_does(self) -> None:
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            text = an.execute_notify(
                valid_arguments(), config_path=self.config_path, sent_at=FIXED_TIME
            )
        self.assertNotIn(SECRET_PASSWORD, text)
        self.assertNotIn(SECRET_USERNAME, text)

    def test_timeout_returns_tool_error_appends_log_and_does_not_retry(self) -> None:
        smtp = self.make_smtp_mock()
        smtp.send_message.side_effect = TimeoutError(
            f"timed out using {SECRET_PASSWORD} {SECRET_USERNAME} {SECRET_HOST} "
            f"{SECRET_FROM} {SECRET_TO[0]} {SECRET_TO[1]}"
        )
        args = valid_arguments(
            task="超时任务",
            status="failed",
            summary="发送超时",
            source="my-project / my-agent",
            details="测试结果 88/88",
            risk="通知未送达",
            next="人工重试",
        )
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp) as ctor:
            with self.assertRaises(an.ToolError) as caught:
                an.execute_notify(
                    args, config_path=self.config_path, sent_at=FIXED_TIME
                )
        text = str(caught.exception)
        self.assertIn("发送失败", text)
        self.assertIn("TimeoutError", text)
        self.assertIn("notify-failures.log", text)
        self.assertNotIn("Traceback", text)
        self.assertEqual(ctor.call_count, 1)
        self.assertEqual(smtp.send_message.call_count, 1)

        log_path = self.tmp / "notify-failures.log"
        self.assertTrue(log_path.is_file())
        lines = log_path.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        record = json.loads(lines[0])
        self.assertEqual(
            set(record), {"failed_at", "subject", "body", "reason"}
        )
        self.assertEqual(record["subject"], "[failed] [my-project / my-agent] 超时任务")
        self.assertEqual(record["body"], an.build_body(self.notification.__class__(
            task="超时任务",
            status="failed",
            summary="发送超时",
            sent_at=FIXED_TIME,
            source="my-project / my-agent",
            details="测试结果 88/88",
            risk="通知未送达",
            next_step="人工重试",
        )))
        self.assertIn("发送时间：2027-01-01 19:26:23 +09:00", record["body"])
        self.assertIn("TimeoutError", record["reason"])
        self.assertIn("***", record["reason"])
        self.assertRegex(record["failed_at"], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2} [+-]\d{2}:\d{2}$")

        raw_log = log_path.read_text(encoding="utf-8")
        for secret in (
            SECRET_PASSWORD,
            SECRET_USERNAME,
            SECRET_FROM,
            SECRET_HOST,
            *SECRET_TO,
        ):
            self.assertNotIn(secret, raw_log)
            self.assertNotIn(secret, text)

    def test_failure_log_is_append_only_and_preserves_previous_content(self) -> None:
        log_path = self.tmp / "notify-failures.log"
        previous = "previous line that is not valid JSON\n"
        log_path.write_text(previous, encoding="utf-8")

        smtp = self.make_smtp_mock()
        smtp.send_message.side_effect = OSError("permanent rejection")
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            for index in range(2):
                with self.subTest(index=index):
                    with self.assertRaises(an.ToolError):
                        an.execute_notify(
                            valid_arguments(task=f"第二次-{index}"),
                            config_path=self.config_path,
                        )
        content = log_path.read_text(encoding="utf-8")
        self.assertTrue(content.startswith(previous))
        new_lines = content[len(previous) :].splitlines()
        self.assertEqual(len(new_lines), 2)
        for line in new_lines:
            self.assertEqual(
                set(json.loads(line)), {"failed_at", "subject", "body", "reason"}
            )
        self.assertEqual(json.loads(new_lines[0])["subject"], "[done] 第二次-0")
        self.assertEqual(json.loads(new_lines[1])["subject"], "[done] 第二次-1")

    def test_failure_log_uses_config_directory_not_cwd(self) -> None:
        other = self.tmp / "another-directory"
        other.mkdir()
        smtp = self.make_smtp_mock()
        smtp.send_message.side_effect = TimeoutError("timed out")
        old_cwd = os.getcwd()
        try:
            os.chdir(other)
            with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
                with self.assertRaises(an.ToolError):
                    an.execute_notify(
                        valid_arguments(), config_path=self.config_path
                    )
        finally:
            os.chdir(old_cwd)
        self.assertTrue((self.tmp / "notify-failures.log").is_file())
        self.assertFalse((other / "notify-failures.log").exists())

    def test_failure_log_contains_truncation_marker(self) -> None:
        smtp = self.make_smtp_mock()
        smtp.send_message.side_effect = TimeoutError("timed out")
        raw = "a" * 4001
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ToolError):
                an.execute_notify(
                    valid_arguments(summary=raw),
                    config_path=self.config_path,
                    sent_at=FIXED_TIME,
                )
        record = json.loads(
            (self.tmp / "notify-failures.log").read_text(encoding="utf-8")
        )
        self.assertIn("a" * 4000 + "（已截断）", record["body"])
        self.assertNotIn("a" * 4001, record["body"])

    def test_log_write_failure_is_reported_alongside_send_failure(self) -> None:
        log_path = self.tmp / "notify-failures.log"
        log_path.mkdir()  # 同名目录使追加打开失败
        smtp = self.make_smtp_mock()
        smtp.send_message.side_effect = TimeoutError(
            f"timed out {SECRET_PASSWORD}"
        )
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ToolError) as caught:
                an.execute_notify(
                    valid_arguments(), config_path=self.config_path
                )
        text = str(caught.exception)
        self.assertIn("发送失败", text)
        self.assertIn("失败日志写入失败", text)
        self.assertIn("通知内容未能留存", text)
        self.assertNotIn(SECRET_PASSWORD, text)
        self.assertNotIn("Traceback", text)

    def test_parameter_error_happens_before_config_and_writes_no_log(self) -> None:
        with mock.patch.object(an, "load_config") as load_mock:
            with mock.patch.object(an, "create_channel") as channel_mock:
                with self.assertRaises(an.ValidationError):
                    an.execute_notify({"task": "x"}, config_path=self.config_path)
        load_mock.assert_not_called()
        channel_mock.assert_not_called()
        self.assertFalse((self.tmp / "notify-failures.log").exists())

    def test_config_error_returns_tool_error_writes_no_log_and_no_smtp(self) -> None:
        data = base_config()
        del data["password"]
        self.write_config(data)
        with mock.patch.object(an.smtplib, "SMTP_SSL") as ctor:
            with self.assertRaises(an.ConfigError) as caught:
                an.execute_notify(
                    valid_arguments(), config_path=self.config_path
                )
        self.assertIn("password", str(caught.exception))
        self.assertIn("缺少必填配置字段", str(caught.exception))
        ctor.assert_not_called()
        self.assertFalse((self.tmp / "notify-failures.log").exists())

    def test_missing_config_file_does_not_write_failure_log(self) -> None:
        missing = self.tmp / "missing.json"
        with self.assertRaises(an.ConfigError) as caught:
            an.execute_notify(valid_arguments(), config_path=missing)
        self.assertNotIn("Traceback", str(caught.exception))
        self.assertFalse((self.tmp / "notify-failures.log").exists())

    def test_environment_variable_config_is_used_for_execution(self) -> None:
        custom_dir = self.tmp / "custom"
        custom_path = custom_dir / "real-config.json"
        self.write_config(base_config(), custom_path)
        smtp = self.make_smtp_mock()
        with (
            mock.patch.dict(os.environ, {an.CONFIG_ENV: str(custom_path)}),
            mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp),
        ):
            text = an.execute_notify(
                valid_arguments(), sent_at=FIXED_TIME
            )
        self.assertIn("发送成功", text)
        self.assertFalse((self.tmp / "notify-failures.log").exists())
        self.assertTrue(custom_path.exists())


class ProtocolTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())
        self.env_patch = mock.patch.dict(
            os.environ, {an.CONFIG_ENV: str(self.config_path)}
        )
        self.env_patch.start()
        self.addCleanup(self.env_patch.stop)

    @staticmethod
    def request(method: str, params: object = None, request_id: object = 1) -> dict:
        message: dict[str, object] = {
            "jsonrpc": "2.0",
            "id": request_id,
            "method": method,
        }
        if params is not None:
            message["params"] = params
        return message

    def test_initialize_returns_supported_version_capabilities_and_server_info(self) -> None:
        response = an.handle_line(
            json.dumps(
                self.request(
                    "initialize",
                    {
                        "protocolVersion": "2025-06-18",
                        "capabilities": {},
                        "clientInfo": {"name": "test-client", "version": "1.0"},
                    },
                )
            )
        )
        self.assertEqual(response["jsonrpc"], "2.0")
        self.assertEqual(response["id"], 1)
        result = response["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertEqual(result["capabilities"], {"tools": {}})
        self.assertEqual(
        result["serverInfo"], {"name": "agent-notify", "version": "0.10.0"}
        )

    def test_initialize_unsupported_version_falls_back(self) -> None:
        for requested in ("1999-01-01", None, 123):
            with self.subTest(requested=requested):
                params = {} if requested is None else {"protocolVersion": requested}
                response = an.handle_request(
                    self.request("initialize", params)
                )
                self.assertNotIn("error", response)
                self.assertEqual(
                    response["result"]["protocolVersion"], "2025-06-18"
                )

    def test_notifications_get_no_response(self) -> None:
        for method in (
            "notifications/initialized",
            "notifications/cancelled",
            "unknown/notification",
        ):
            with self.subTest(method=method):
                message = {"jsonrpc": "2.0", "method": method}
                self.assertIsNone(an.handle_line(json.dumps(message)))

    def test_ping_returns_empty_result(self) -> None:
        for request_id in (0, 1, "abc"):
            with self.subTest(request_id=request_id):
                response = an.handle_request(
                    self.request("ping", request_id=request_id)
                )
                self.assertEqual(
                    response,
                    {"jsonrpc": "2.0", "id": request_id, "result": {}},
                )

    def test_tools_list_exposes_notify_and_wait_instruction(self) -> None:
        response = an.handle_request(self.request("tools/list", {}))
        tools = response["result"]["tools"]
        self.assertEqual([tool["name"] for tool in tools], ["notify", "wait_instruction"])
        self.assertEqual(
            tools[0]["inputSchema"]["required"], ["task", "status", "summary"]
        )
        self.assertEqual(
            tools[0]["inputSchema"]["properties"]["status"]["enum"],
            list(an.VALID_STATUSES),
        )

    def test_v03_tools_schema_matches_v02_compact_json_snapshot(self) -> None:
        # v0.2.0（提交 de6ff64）的 tools/list result 紧凑序列化快照；
        # v0.6.0 默认等待改 20 秒；v0.8.0 改等待机制（wait_instruction 描述
        # 补充「新协作流程不等待，请传 timeout_seconds=0 只领取不等待」）后
        # 为 2017 UTF-8 字节 / 1435 字符。
        # 任何 schema、描述、字段顺序变化都必须显式更新。
        response = an.handle_request(self.request("tools/list", {}))
        serialized = json.dumps(
            response["result"], ensure_ascii=False, separators=(",", ":")
        )
        raw = serialized.encode("utf-8")
        self.assertEqual(len(raw), 2017)
        self.assertEqual(len(serialized), 1435)
        self.assertEqual(
            hashlib.sha256(raw).hexdigest(),
            "3f6ff56573982e53baf41d0eaf2bde33bcc853f1fb3972cea2b93e06ad9ff763",
        )

    def test_unknown_method_returns_standard_error_and_keeps_serving(self) -> None:
        response = an.handle_request(self.request("resources/list", {}))
        self.assertEqual(response["id"], 1)
        self.assertEqual(response["error"]["code"], -32601)
        self.assertIn("Method not found", response["error"]["message"])
        self.assertNotIn("result", response)
        self.assertEqual(an.handle_request(self.request("ping")), {
            "jsonrpc": "2.0", "id": 1, "result": {}
        })

    def test_parse_errors_and_invalid_requests(self) -> None:
        parse_error = an.handle_line("{not json")
        self.assertEqual(parse_error["id"], None)
        self.assertEqual(parse_error["error"]["code"], -32700)
        utf8_error = an.handle_line(b"\xff\xfe")
        self.assertEqual(utf8_error["error"]["code"], -32700)
        self.assertEqual(an.handle_request([])["error"]["code"], -32600)
        for message in (
            {"id": 1, "method": "ping"},
            {"jsonrpc": "1.0", "id": 1, "method": "ping"},
            {"jsonrpc": "2.0", "id": 1},
            {"jsonrpc": "2.0", "id": 1, "method": 123},
        ):
            with self.subTest(message=message):
                self.assertEqual(
                    an.handle_request(message)["error"]["code"], -32600
                )

    def test_non_object_params_are_invalid_params(self) -> None:
        for params in ([], "x", 1, True):
            with self.subTest(params=params):
                response = an.handle_request(self.request("ping", params))
                self.assertEqual(response["error"]["code"], -32602)

    def test_tools_call_invalid_arguments_returns_is_error_tool_result(self) -> None:
        for arguments, message_part in (
            ({}, "缺少必填参数"),
            (valid_arguments(task=""), "task"),
            (valid_arguments(status="unknown"), "status"),
            (valid_arguments(extra="bad"), "不支持的参数"),
        ):
            with self.subTest(arguments=arguments):
                response = an.handle_request(
                    self.request(
                        "tools/call",
                        {"name": "notify", "arguments": arguments},
                    )
                )
                self.assertNotIn("error", response)
                result = response["result"]
                self.assertTrue(result["isError"])
                self.assertEqual(result["content"][0]["type"], "text")
                self.assertIn(message_part, result["content"][0]["text"])
                self.assertFalse((self.tmp / "notify-failures.log").exists())

    def test_tools_call_non_object_arguments_is_tool_error(self) -> None:
        response = an.handle_request(
            self.request(
                "tools/call", {"name": "notify", "arguments": ["task"]}
            )
        )
        self.assertTrue(response["result"]["isError"])
        self.assertIn("arguments 必须是 JSON 对象", response["result"]["content"][0]["text"])

    def test_tools_call_unknown_tool_and_missing_name(self) -> None:
        unknown = an.handle_request(
            self.request(
                "tools/call", {"name": "shell", "arguments": {"cmd": "whoami"}}
            )
        )
        self.assertNotIn("error", unknown)
        self.assertTrue(unknown["result"]["isError"])
        self.assertIn("未知工具：shell", unknown["result"]["content"][0]["text"])

        missing = an.handle_request(
            self.request("tools/call", {"arguments": {}})
        )
        self.assertEqual(missing["error"]["code"], -32602)

    def test_tools_call_notify_success_returns_text_not_error(self) -> None:
        smtp = FakeSMTPMixin.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            response = an.handle_request(
                self.request(
                    "tools/call",
                    {
                        "name": "notify",
                        "arguments": valid_arguments(
                            source="my-project / my-agent"
                        ),
                    },
                )
            )
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertNotIn("isError", result)
        self.assertIn("发送成功", result["content"][0]["text"])
        self.assertIn(SECRET_TO[0], result["content"][0]["text"])
        self.assertIn(
            "[done] [my-project / my-agent] 通知插件测试",
            result["content"][0]["text"],
        )
        self.assertEqual(smtp.send_message.call_count, 1)

    def test_tools_call_send_failure_is_is_error_and_logs_in_config_dir(self) -> None:
        smtp = FakeSMTPMixin.make_smtp_mock()
        smtp.send_message.side_effect = TimeoutError(f"timed out {SECRET_PASSWORD}")
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            response = an.handle_request(
                self.request(
                    "tools/call",
                    {"name": "notify", "arguments": valid_arguments()},
                )
            )
        self.assertNotIn("error", response)
        result = response["result"]
        self.assertTrue(result["isError"])
        text = result["content"][0]["text"]
        self.assertIn("发送失败", text)
        self.assertIn("notify-failures.log", text)
        self.assertNotIn(SECRET_PASSWORD, text)
        self.assertTrue((self.tmp / "notify-failures.log").is_file())

    def test_all_known_methods_emit_no_stdout_when_called_as_library(self) -> None:
        captured = io.StringIO()
        with mock.patch("sys.stdout", captured):
            an.handle_request(self.request("initialize", {}))
            an.handle_request(self.request("ping"))
            an.handle_request(self.request("tools/list"))
            an.handle_request(self.request("tools/call", {"name": "notify", "arguments": {}}))
            an.handle_request(self.request("unknown"))
        self.assertEqual(captured.getvalue(), "")


class StdioSubprocessTests(TemporaryProjectMixin):
    def run_server(self, payload: bytes, cwd: Path | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env[an.CONFIG_ENV] = str(self.tmp / "not-used-by-these-requests.json")
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "agent_notify.py")],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd if cwd is not None else self.tmp),
            env=env,
            timeout=30,
            check=False,
        )

    def test_real_stdio_handshake_and_every_stdout_line_is_protocol_only(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "test-client", "version": "1.0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list"},
            {
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "notify", "arguments": {"task": "missing"}},
            },
            {"jsonrpc": "2.0", "id": 5, "method": "no/such/method"},
            {"jsonrpc": "2.0", "id": 6, "method": "ping"},
        ]
        payload = ("\n".join(json.dumps(item, ensure_ascii=False) for item in requests) + "\n").encode("utf-8")
        completed = self.run_server(payload)

        self.assertEqual(completed.returncode, 0, completed.stderr.decode("utf-8", "replace"))
        self.assertEqual(completed.stderr, b"")
        stdout = completed.stdout
        self.assertTrue(stdout.endswith(b"\n"))
        self.assertNotIn(b"Traceback", stdout)
        lines = stdout.splitlines()
        # initialize、ping、tools/list、tools/call、unknown method、ping：通知不应有回复。
        self.assertEqual(len(lines), 6)
        self.assertEqual(len(lines), len(set(lines)))
        responses = []
        for line in lines:
            text = line.decode("utf-8")
            response = json.loads(text)
            responses.append(response)
            self.assertEqual(response["jsonrpc"], "2.0")
            self.assertIn("id", response)
            self.assertTrue(("result" in response) != ("error" in response))
            # 每行必须以 { 开头、以 } 结尾，不能混入任何日志前缀或后缀。
            self.assertTrue(text.startswith("{"))
            self.assertTrue(text.endswith("}"))
        self.assertEqual([item["id"] for item in responses], [1, 2, 3, 4, 5, 6])
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "0.10.0")
        self.assertEqual(responses[1]["result"], {})
        self.assertEqual(
            [tool["name"] for tool in responses[2]["result"]["tools"]],
            ["notify", "wait_instruction"],
        )
        self.assertTrue(responses[3]["result"]["isError"])
        self.assertIn("缺少必填参数", responses[3]["result"]["content"][0]["text"])
        self.assertEqual(responses[4]["error"]["code"], -32601)
        self.assertEqual(responses[5]["result"], {})
        self.assertFalse((self.tmp / "not-used-by-these-requests.json").exists())
        self.assertFalse((self.tmp / "notify-failures.log").exists())

    def test_eof_after_initialize_exits_cleanly_without_extra_output(self) -> None:
        payload = (
            json.dumps(
                {
                    "jsonrpc": "2.0",
                    "id": 1,
                    "method": "initialize",
                    "params": {"protocolVersion": "2025-06-18"},
                }
            )
            + "\n"
        ).encode("utf-8")
        completed = self.run_server(payload)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stderr, b"")
        lines = completed.stdout.splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["id"], 1)

    def test_empty_input_exits_zero(self) -> None:
        completed = self.run_server(b"")
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stdout, b"")
        self.assertEqual(completed.stderr, b"")

    def test_invalid_json_does_not_kill_server_and_error_is_protocol(self) -> None:
        payload = (
            b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
            b"{broken json\n"
            b'{"jsonrpc":"2.0","id":2,"method":"ping"}\n'
        )
        completed = self.run_server(payload)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(completed.stderr, b"")
        lines = completed.stdout.splitlines()
        self.assertEqual(len(lines), 3)
        responses = [json.loads(line) for line in lines]
        self.assertEqual(responses[0]["id"], 1)
        self.assertEqual(responses[1]["id"], None)
        self.assertEqual(responses[1]["error"]["code"], -32700)
        self.assertEqual(responses[2]["id"], 2)
        self.assertEqual(responses[2]["result"], {})

    def test_server_runs_from_different_working_directory(self) -> None:
        other = self.tmp / "some-other-cwd"
        other.mkdir()
        payload = b'{"jsonrpc":"2.0","id":1,"method":"ping"}\n'
        completed = self.run_server(payload, cwd=other)
        self.assertEqual(completed.returncode, 0)
        self.assertEqual(json.loads(completed.stdout)["result"], {})
        self.assertEqual(list(other.iterdir()), [])


class DataDirectoryTests(TemporaryProjectMixin):
    def test_environment_variable_absolute_path_has_highest_priority(self) -> None:
        env_dir = self.tmp / "custom-data"
        config_path = self.tmp / "cfg" / "config.json"
        resolved = an.resolve_data_dir(
            {an.DATA_DIR_ENV: str(env_dir)},
            config_path=config_path,
            config_data={"data_dir": "ignored"},
        )
        self.assertEqual(resolved, env_dir.resolve())

    def test_config_data_dir_relative_to_config_directory(self) -> None:
        config_dir = self.tmp / "cfg"
        config_path = config_dir / "config.json"
        resolved = an.resolve_data_dir(
            {}, config_path=config_path, config_data={"data_dir": "../archive"}
        )
        self.assertEqual(resolved, (self.tmp / "archive").resolve())

    def test_default_data_dir_is_under_home_not_cwd(self) -> None:
        home = self.tmp / "home"
        cwd = self.tmp / "cwd"
        resolved = an.resolve_data_dir(
            {}, config_data={}, cwd=cwd, home=home
        )
        self.assertEqual(resolved, (home / "agent-notify-data").resolve())
        self.assertNotEqual(resolved, (cwd / "agent-notify-data").resolve())

    def test_non_string_data_dir_is_config_error(self) -> None:
        for value in (123, [], {}, True):
            with self.subTest(value=value):
                with self.assertRaises(an.ConfigError) as caught:
                    an.resolve_data_dir({}, config_data={"data_dir": value})
                self.assertIn("data_dir", str(caught.exception))

    def test_config_file_data_dir_is_read_when_env_missing(self) -> None:
        config_dir = self.tmp / "cfg"
        config_dir.mkdir()
        config_path = self.write_config(
            {"data_dir": "relative-data"}, path=config_dir / "config.json"
        )
        resolved = an.resolve_data_dir({}, config_path=config_path)
        self.assertEqual(resolved, (config_dir / "relative-data").resolve())

    def test_wait_instruction_reads_data_dir_without_smtp_fields(self) -> None:
        config_path = self.write_config({"data_dir": str(self.tmp / "configured")})
        with mock.patch.dict(os.environ, {an.CONFIG_ENV: str(config_path)}):
            os.environ.pop(an.DATA_DIR_ENV, None)
            an.register_project("proj-1", data_dir=self.tmp / "configured")
            result = an.execute_wait_instruction(
                {"project": "proj-1", "timeout_seconds": 0}
            )
        self.assertEqual(json.loads(result), {"status": "timeout"})
        self.assertTrue((self.tmp / "configured" / "proj-1").is_dir())

    def test_wait_instruction_reports_invalid_config_json(self) -> None:
        config_path = self.tmp / "broken.json"
        config_path.write_text("{broken", encoding="utf-8")
        with mock.patch.dict(os.environ, {an.CONFIG_ENV: str(config_path)}):
            os.environ.pop(an.DATA_DIR_ENV, None)
            with self.assertRaises(an.ConfigError) as caught:
                an.execute_wait_instruction(
                    {"project": "proj-1", "timeout_seconds": 0}
                )
        self.assertIn("不是有效的 JSON", str(caught.exception))

    def test_wait_instruction_environment_data_dir_overrides_config(self) -> None:
        config_path = self.write_config({"data_dir": str(self.tmp / "ignored")})
        with mock.patch.dict(os.environ, {an.CONFIG_ENV: str(config_path)}):
            self.register("proj-1")
            result = an.execute_wait_instruction(
                {"project": "proj-1", "timeout_seconds": 0}
            )
        self.assertEqual(json.loads(result), {"status": "timeout"})
        self.assertTrue((self.data_dir / "proj-1").is_dir())
        self.assertFalse((self.tmp / "ignored").exists())

    def test_wait_instruction_missing_config_uses_default_data_dir(self) -> None:
        home = self.tmp / "home"
        an.register_project(
            "proj-1", data_dir=home / "agent-notify-data"
        )
        with mock.patch.dict(
            os.environ, {an.CONFIG_ENV: str(self.tmp / "missing.json")}
        ), mock.patch.object(Path, "home", return_value=home):
            os.environ.pop(an.DATA_DIR_ENV, None)
            result = an.execute_wait_instruction(
                {"project": "proj-1", "timeout_seconds": 0}
            )
        self.assertEqual(json.loads(result), {"status": "timeout"})
        self.assertTrue((home / "agent-notify-data" / "proj-1").is_dir())


class ProjectParameterTests(unittest.TestCase):
    def test_valid_project_names(self) -> None:
        for value in ("0", "a", "my-project", "agent_1", "a" * 64):
            with self.subTest(value=value):
                notification = an.prepare_notification(
                    valid_arguments(project=value)
                )
                self.assertEqual(notification.project, value)

    def test_invalid_project_names_are_rejected(self) -> None:
        for value in (
            "",
            " ",
            " bad",
            "bad ",
            "bad name",
            "bad/name",
            "bad\\name",
            "bad\nname",
            "..",
            "../x",
            "-bad",
            "bad-",
            "a" * 65,
            123,
            True,
            [],
        ):
            with self.subTest(value=value):
                with self.assertRaises(an.ValidationError) as caught:
                    an.prepare_notification(valid_arguments(project=value))
                self.assertIn("project", str(caught.exception))

    def test_null_project_is_treated_as_omitted(self) -> None:
        notification = an.prepare_notification(valid_arguments(project=None))
        self.assertIsNone(notification.project)


class RateLimitAndArchiveTests(TemporaryProjectMixin, FakeSMTPMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())
        self.project = "proj-1"
        self.register(self.project)

    def test_project_notify_writes_archive_fields_and_notification_id(self) -> None:
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            text = an.execute_notify(
                valid_arguments(
                    project=self.project,
                    source="my-project / my-agent",
                    details="测试结果 88/88",
                    risk="有未完成项",
                    next="继续处理",
                ),
                config_path=self.config_path,
                sent_at=FIXED_TIME,
            )
        self.assertIn("发送成功", text)
        self.assertIn("通知编号：", text)
        log_path = self.data_dir / self.project / "log.md"
        self.assertTrue(log_path.is_file())
        content = log_path.read_text(encoding="utf-8")
        for expected in (
            "通知编号：",
            "任务：通知插件测试",
            "状态：done",
            "摘要：完成了任务",
            "来源：my-project / my-agent",
            "详情：测试结果 88/88",
            "风险：有未完成项",
            "下一步建议：继续处理",
        ):
            self.assertIn(expected, content)
        state = json.loads(
            (self.data_dir / self.project / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(state["rate_limits"]), 1)
        notification_id = next(iter(state["rate_limits"].values()))["notification_id"]
        self.assertIn(notification_id, text)
        self.assertIn(notification_id, content)
        self.assertNotIn(SECRET_PASSWORD, content)
        self.assertNotIn(SECRET_USERNAME, content)

    def test_notify_without_project_keeps_legacy_behavior(self) -> None:
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            text = an.execute_notify(
                valid_arguments(),
                config_path=self.config_path,
                sent_at=FIXED_TIME,
            )
        self.assertIn("发送成功", text)
        self.assertFalse((self.data_dir / "log.md").exists())
        self.assertTrue((self.data_dir / "state.json").is_file())
        self.assertFalse((self.data_dir / self.project / "log.md").exists())
        self.assertFalse((self.data_dir / self.project / "state.json").exists())
        self.assertEqual(smtp.send_message.call_count, 1)

    def test_same_task_and_status_is_rate_limited_for_five_minutes(self) -> None:
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            an.execute_notify(
                valid_arguments(project=self.project),
                config_path=self.config_path,
                sent_at=FIXED_TIME,
            )
            with self.assertRaises(an.ToolError) as caught:
                an.execute_notify(
                    valid_arguments(project=self.project),
                    config_path=self.config_path,
                    sent_at=FIXED_TIME + dt.timedelta(seconds=10),
                )
        self.assertIn("限流", str(caught.exception))
        self.assertEqual(smtp.send_message.call_count, 1)
        content = (self.data_dir / self.project / "log.md").read_text(
            encoding="utf-8"
        )
        # 一条待发送记录 + 一条发送结果记录，同一通知编号出现两次，但只发了一封。
        self.assertEqual(content.count("通知编号："), 2)
        self.assertEqual(content.count("结果：发送成功"), 1)

    def test_different_task_or_status_is_not_rate_limited(self) -> None:
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            for task, status in (
                ("任务A", "done"),
                ("任务A", "failed"),
                ("任务B", "done"),
            ):
                an.execute_notify(
                    valid_arguments(project=self.project, task=task, status=status),
                    config_path=self.config_path,
                    sent_at=FIXED_TIME,
                )
        self.assertEqual(smtp.send_message.call_count, 3)

    def test_smtp_failure_does_not_consume_rate_limit_and_retry_is_allowed(self) -> None:
        smtp = self.make_smtp_mock()
        smtp.send_message.side_effect = [
            TimeoutError(f"timed out using {SECRET_PASSWORD}"),
            None,
        ]
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ToolError) as caught:
                an.execute_notify(
                    valid_arguments(project=self.project),
                    config_path=self.config_path,
                    sent_at=FIXED_TIME,
                )
            self.assertIn("发送失败", str(caught.exception))
            text = an.execute_notify(
                valid_arguments(project=self.project),
                config_path=self.config_path,
                sent_at=FIXED_TIME + dt.timedelta(seconds=10),
            )
        self.assertIn("发送成功", text)
        self.assertEqual(smtp.send_message.call_count, 2)
        content = (self.data_dir / self.project / "log.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("通知结果", content)
        self.assertIn("结果：发送失败", content)
        self.assertIn("原因：TimeoutError", content)
        self.assertNotIn(SECRET_PASSWORD, content)
        state = json.loads(
            (self.data_dir / self.project / "state.json").read_text(encoding="utf-8")
        )
        self.assertEqual(len(state["rate_limits"]), 1)

    def test_config_data_dir_is_used_when_environment_is_blank(self) -> None:
        self.write_config({**base_config(), "data_dir": "archive"})
        self.register(self.project, data_dir=self.tmp / "archive")
        smtp = self.make_smtp_mock()
        with mock.patch.dict(os.environ, {an.DATA_DIR_ENV: ""}):
            with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
                an.execute_notify(
                    valid_arguments(project=self.project),
                    config_path=self.config_path,
                    sent_at=FIXED_TIME,
                )
        self.assertTrue((self.tmp / "archive" / self.project / "log.md").is_file())
        self.assertTrue((self.tmp / "archive" / self.project / "state.json").is_file())

    def test_corrupt_state_stops_notify_before_smtp_and_is_preserved(self) -> None:
        project_dir = self.data_dir / self.project
        project_dir.mkdir(parents=True, exist_ok=True)
        state_path = project_dir / "state.json"
        state_path.write_text("{broken", encoding="utf-8")
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ToolError) as caught:
                an.execute_notify(
                    valid_arguments(project=self.project),
                    config_path=self.config_path,
                    sent_at=FIXED_TIME,
                )
        self.assertIn("状态文件损坏", str(caught.exception))
        self.assertEqual(smtp.send_message.call_count, 0)
        self.assertEqual(state_path.read_text(encoding="utf-8"), "{broken")

    def test_archive_write_failure_stops_notify_before_smtp(self) -> None:
        project_dir = self.data_dir / self.project
        project_dir.mkdir(parents=True, exist_ok=True)
        (project_dir / "log.md").mkdir()
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ToolError) as caught:
                an.execute_notify(
                    valid_arguments(project=self.project),
                    config_path=self.config_path,
                    sent_at=FIXED_TIME,
                )
        self.assertIn("无法写入项目日志", str(caught.exception))
        self.assertEqual(smtp.send_message.call_count, 0)


class WaitInstructionTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.project = "proj-1"
        self.project_dir = self.register(self.project)
        self.instructions = self.project_dir / "instructions.jsonl"

    def instruction(
        self, ident: str = "i-1", kind: str = "instruction", text: str = "请继续", **extra: object
    ) -> dict[str, object]:
        data: dict[str, object] = {
            "id": ident,
            "type": kind,
            "text": text,
            "ts": FIXED_TIME.isoformat(),
        }
        data.update(extra)
        return data

    def append_raw(self, data: bytes) -> None:
        with self.instructions.open("ab") as handle:
            handle.write(data)

    def append_instruction(self, item: object) -> None:
        self.append_raw(
            (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")
        )

    def rewrite_raw(self, data: bytes) -> None:
        self.instructions.write_bytes(data)

    def rewrite_lines(self, *items: object) -> None:
        payload = b"".join(
            (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")
            for item in items
        )
        self.rewrite_raw(payload)

    def line_bytes(self, item: object) -> bytes:
        return (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")

    def log_text(self) -> str:
        path = self.project_dir / "log.md"
        return path.read_text(encoding="utf-8") if path.exists() else ""

    def assert_state_v2_shape(self) -> dict[str, object]:
        state = self.read_state()
        self.assertEqual(
            set(state),
            {
                "instructions_scan_version",
                "consumed_ids",
                "consumed_expires",
                "pending",
                "rate_limits",
                "warned_bad_lines",
            },
        )
        self.assertEqual(state["instructions_scan_version"], 2)
        self.assertEqual(set(state["consumed_expires"]), set(state["consumed_ids"]))
        for ident in state["consumed_ids"]:
            self.assertIsNotNone(an._parse_iso_aware(state["consumed_expires"][ident]))
        for item in state["warned_bad_lines"]:
            self.assertEqual(len(item), 64)
        pending = state["pending"]
        if pending is not None:
            self.assertNotIn(pending["id"], state["consumed_ids"])
        return state

    def legacy_state(
        self,
        *,
        offset: int = 0,
        prefix_hash: str | None = None,
        consumed_ids: list[str] | None = None,
        seen_ids: list[str] | None = None,
        pending: dict[str, object] | None = None,
    ) -> None:
        payload = {
            "instructions_offset": offset,
            "instructions_prefix_sha256": prefix_hash,
            "consumed_ids": consumed_ids or [],
            "seen_ids": seen_ids or [],
            "pending": pending,
            "rate_limits": {},
        }
        (self.project_dir / "state.json").write_text(
            json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )

    def wait(self, **overrides: object) -> str | None:
        arguments: dict[str, object] = {
            "project": self.project,
            "timeout_seconds": 0,
        }
        arguments.update(overrides)
        now = arguments.pop("now", FIXED_TIME)
        data_dir = arguments.pop("data_dir", self.data_dir)
        return an.execute_wait_instruction(
            arguments, data_dir=data_dir, now=now
        )

    def read_state(self) -> dict[str, object]:
        return json.loads(
            (self.project_dir / "state.json").read_text(encoding="utf-8")
        )

    def wait_until_active(self, project: str | None = None) -> None:
        target = project or self.project
        key = f"{os.path.normcase(str(self.data_dir.resolve()))}|{target}"
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if key in an._active_waiters:
                return
            time.sleep(0.01)
        self.fail("等待者未在预期时间内启动")

    def start_wait(
        self,
        project: str | None = None,
        timeout_seconds: int = 5,
        cancel_event: threading.Event | None = None,
    ) -> tuple[threading.Thread, dict[str, object]]:
        if cancel_event is None:
            cancel_event = threading.Event()
        holder: dict[str, object] = {}

        def target() -> None:
            try:
                holder["result"] = an.execute_wait_instruction(
                    {
                        "project": project or self.project,
                        "timeout_seconds": timeout_seconds,
                    },
                    cancel_event=cancel_event,
                    data_dir=self.data_dir,
                    now=FIXED_TIME,
                )
            except BaseException as exc:  # 测试线程记录异常供断言
                holder["error"] = exc

        thread = threading.Thread(target=target, daemon=True)
        thread.start()
        return thread, holder

    def test_partial_line_is_not_consumed_until_newline(self) -> None:
        line = (json.dumps(self.instruction(), ensure_ascii=False) + "\n").encode(
            "utf-8"
        )
        self.append_raw(line[:12])
        first = self.wait()
        self.assertEqual(json.loads(first)["status"], "timeout")
        self.assertFalse((self.project_dir / "log.md").exists())
        self.append_raw(line[12:])
        second = self.wait()
        payload = json.loads(second)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["id"], "i-1")
        self.assertEqual(payload["type"], "instruction")
        self.assertEqual(payload["text"], "请继续")

    def test_incremental_delivery_ack_and_no_duplicate_delivery(self) -> None:
        self.append_instruction(self.instruction("i-1"))
        first = json.loads(self.wait())
        self.assertEqual(first["id"], "i-1")
        self.append_instruction(self.instruction("i-2", text="第二条"))
        second = json.loads(self.wait(ack_id="i-1"))
        self.assertEqual(second["id"], "i-2")
        self.assertEqual(self.wait(ack_id="i-2"), '{"status":"timeout"}')
        third = json.loads(self.wait(ack_id="i-2"))
        self.assertEqual(third["status"], "timeout")
        self.append_instruction(self.instruction("i-3", text="第三条"))
        fourth = json.loads(self.wait())
        self.assertEqual(fourth["id"], "i-3")
        state = self.assert_state_v2_shape()
        self.assertIn("i-1", state["consumed_ids"])
        self.assertIn("i-2", state["consumed_ids"])
        self.assertEqual(state["pending"]["id"], "i-3")
        self.assertEqual(
            state["consumed_expires"]["i-1"],
            (FIXED_TIME + dt.timedelta(hours=24)).isoformat(),
        )
        content = self.log_text()
        self.assertEqual(content.count("指令送达"), 3)
        self.assertIn("指令确认", content)

    def test_state_is_v2_after_first_delivery(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一条"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        state = self.assert_state_v2_shape()
        self.assertEqual(state["consumed_ids"], ["i-1"])
        self.assertEqual(
            state["consumed_expires"],
            {"i-1": (FIXED_TIME + dt.timedelta(hours=24)).isoformat()},
        )
        raw = json.loads((self.project_dir / "state.json").read_text(encoding="utf-8"))
        for legacy in ("instructions_offset", "instructions_prefix_sha256", "seen_ids"):
            self.assertNotIn(legacy, raw)

    def test_bad_lines_are_warned_and_skipped(self) -> None:
        self.append_raw(b"\xff\n{bad\n")
        self.append_instruction({"type": "instruction", "text": "缺 id", "ts": FIXED_TIME.isoformat()})
        self.append_instruction(self.instruction("i-1", text="好行"))
        payload = json.loads(self.wait())
        self.assertEqual(payload["id"], "i-1")
        content = self.log_text()
        self.assertIn("UTF-8", content)
        self.assertIn("不是有效 JSON", content)
        self.assertIn("id 必须是非空字符串", content)
        self.assertEqual(self.read_state()["pending"]["id"], "i-1")
        state = self.assert_state_v2_shape()
        self.assertEqual(len(state["warned_bad_lines"]), 3)

    def test_bad_line_warned_once_across_rescans(self) -> None:
        self.append_raw(b"{bad\n")
        self.append_instruction(self.instruction("i-1", text="好行"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        self.assertEqual(self.log_text().count("坏行（字节偏移 0）"), 1)
        self.assertEqual(len(self.read_state()["warned_bad_lines"]), 1)
        self.rewrite_raw(
            b"{bad\n" + self.line_bytes(self.instruction("i-2", text="新"))
        )
        self.assertEqual(json.loads(self.wait())["id"], "i-2")
        self.assertEqual(self.log_text().count("坏行（字节偏移 0）"), 1)
        self.assert_state_v2_shape()

    def test_bad_line_crlf_and_lf_same_content_warned_once(self) -> None:
        self.append_raw(b"{bad\r\n")
        self.assertEqual(self.wait(), '{"status":"timeout"}')
        state = self.assert_state_v2_shape()
        expected = hashlib.sha256(b"{bad").hexdigest()
        self.assertEqual(state["warned_bad_lines"], [expected])
        self.assertEqual(self.log_text().count("坏行（字节偏移 0）"), 1)
        self.rewrite_raw(b"{bad\n")
        self.assertEqual(self.wait(), '{"status":"timeout"}')
        self.assertEqual(self.log_text().count("坏行（字节偏移 0）"), 1)
        self.assertEqual(self.read_state()["warned_bad_lines"], [expected])

    def test_warned_bad_lines_capped_at_200(self) -> None:
        self.append_raw(b"".join(b"bad-%d\n" % n for n in range(205)))
        self.assertEqual(self.wait(), '{"status":"timeout"}')
        state = self.assert_state_v2_shape()
        warned = state["warned_bad_lines"]
        self.assertEqual(len(warned), 200)
        self.assertEqual(
            warned,
            [hashlib.sha256(b"bad-%d" % n).hexdigest() for n in range(5, 205)],
        )
        self.assertEqual(self.log_text().count("坏行（字节偏移"), 205)

    def test_duplicate_id_is_not_delivered_again(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一次"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        self.append_instruction(self.instruction("i-1", text="重复"))
        self.assertEqual(self.wait(), '{"status":"timeout"}')
        content = self.log_text()
        self.assertNotIn("重复指令 id", content)
        self.assertEqual(content.count("指令送达"), 1)
        self.assertEqual(self.read_state()["consumed_ids"], ["i-1"])
        self.assert_state_v2_shape()

    def test_consumed_control_instruction_not_redelivered(self) -> None:
        self.append_instruction(self.instruction("w-1", kind="wait_user", text="等待"))
        self.assertEqual(json.loads(self.wait())["id"], "w-1")
        later = (FIXED_TIME + dt.timedelta(hours=48)).isoformat()
        self.append_instruction(
            self.instruction("w-1", kind="wait_user", text="等待", expires_at=later)
        )
        self.assertEqual(self.wait(), '{"status":"timeout"}')
        state = self.assert_state_v2_shape()
        self.assertEqual(state["consumed_ids"], ["w-1"])
        self.assertEqual(state["consumed_expires"]["w-1"], later)
        self.assertEqual(self.log_text().count("指令送达"), 1)

    def test_expired_instruction_is_skipped_silently_and_not_remembered(self) -> None:
        old = FIXED_TIME - dt.timedelta(hours=2)
        self.append_instruction(
            self.instruction(
                "i-1",
                ts=old.isoformat(),
                expires_at=(FIXED_TIME - dt.timedelta(hours=1)).isoformat(),
            )
        )
        self.assertEqual(self.wait(), '{"status":"timeout"}')
        self.assertFalse((self.project_dir / "state.json").exists())
        self.assertFalse((self.project_dir / "log.md").exists())

    def test_wait_user_and_stop_are_consumed_immediately_with_idempotent_ack(self) -> None:
        for kind in ("wait_user", "stop"):
            with self.subTest(kind=kind):
                ident = f"{kind}-1"
                self.append_instruction(self.instruction(ident, kind=kind, text=f"{kind} 指令"))
                payload = json.loads(self.wait())
                self.assertEqual(payload["status"], "ok")
                self.assertEqual(payload["id"], ident)
                self.assertEqual(payload["type"], kind)
                self.assertEqual(self.wait(ack_id=ident), '{"status":"timeout"}')
                self.assertEqual(self.wait(ack_id=ident), '{"status":"timeout"}')
                state = self.assert_state_v2_shape()
                self.assertIn(ident, state["consumed_ids"])
                self.assertIsNone(state["pending"])
        content = self.log_text()
        self.assertIn("ack：wait_user-1（幂等）", content)
        self.assertIn("ack：stop-1（幂等）", content)

    def test_pending_expires_then_ack_errors_and_id_is_not_remembered(self) -> None:
        self.append_instruction(self.instruction("i-1", text="待确认"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        later = FIXED_TIME + dt.timedelta(hours=25)
        self.assertEqual(self.wait(now=later), '{"status":"timeout"}')
        state = self.assert_state_v2_shape()
        self.assertIsNone(state["pending"])
        self.assertNotIn("i-1", state["consumed_ids"])
        self.assertNotIn("i-1", state["consumed_expires"])
        with self.assertRaises(an.ToolError) as caught:
            self.wait(now=later, ack_id="i-1")
        self.assertIn("参数错误", str(caught.exception))
        content = self.log_text()
        self.assertIn("待确认指令已过期，已丢弃：i-1", content)
        self.assertNotIn("ack：i-1（幂等）", content)
        self.assertEqual(content.count("指令送达"), 1)

    def test_ack_unknown_or_expired_consumed_id_errors(self) -> None:
        self.append_instruction(self.instruction("i-1"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        with self.assertRaises(an.ToolError) as caught:
            self.wait(ack_id="i-unknown")
        self.assertIn("参数错误", str(caught.exception))
        later = FIXED_TIME + dt.timedelta(hours=25)
        self.assertEqual(self.wait(now=later), '{"status":"timeout"}')
        with self.assertRaises(an.ToolError) as caught:
            self.wait(now=later, ack_id="i-1")
        self.assertIn("参数错误", str(caught.exception))
        self.assertEqual(self.read_state()["consumed_ids"], [])

    def test_ack_mismatch_does_not_modify_pending(self) -> None:
        self.append_instruction(self.instruction("i-1"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        with self.assertRaises(an.ToolError) as caught:
            self.wait(ack_id="i-other")
        self.assertIn("不匹配", str(caught.exception))
        self.assertEqual(self.read_state()["pending"]["id"], "i-1")

    def test_ack_returns_next_instruction_without_blocking(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一条"))
        self.append_instruction(self.instruction("i-2", text="第二条"))
        first = json.loads(self.wait())
        self.assertEqual(first["id"], "i-1")
        started = time.monotonic()
        result = self.wait(ack_id="i-1")
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 1.0)
        payload = json.loads(result)
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["id"], "i-2")
        self.assertEqual(payload["text"], "第二条")
        state = self.read_state()
        self.assertIn("i-1", state["consumed_ids"])
        self.assertEqual(state["pending"]["id"], "i-2")

    def test_timeout_zero_returns_immediately(self) -> None:
        started = time.monotonic()
        result = self.wait()
        elapsed = time.monotonic() - started
        self.assertEqual(result, '{"status":"timeout"}')
        self.assertLess(elapsed, 1.0)

    def test_timeout_clamp_validation_and_result_marker(self) -> None:
        project, timeout, clamped, ack_id = an._validate_wait_arguments(
            {"project": "p", "timeout_seconds": 700}
        )
        self.assertEqual(project, "p")
        self.assertEqual(timeout, 600)
        self.assertTrue(clamped)
        self.assertIsNone(ack_id)
        payload = json.loads(an._timeout_result_text(True))
        self.assertEqual(
            payload, {"status": "timeout", "clamped": True, "timeout_seconds": 600}
        )
        for bad in (-1, 1.5, "10", True, False, None):
            with self.subTest(bad=bad):
                with self.assertRaises(an.ValidationError):
                    an._validate_wait_arguments(
                        {"project": "p", "timeout_seconds": bad}
                    )

    def test_default_timeout_is_20_seconds_and_uses_constant(self) -> None:
        self.assertEqual(an.WAIT_DEFAULT_SECONDS, 20)
        self.assertEqual(an.WAIT_MAX_SECONDS, 600)
        definition = an.WAIT_TOOL_DEFINITION
        timeout_schema = definition["inputSchema"]["properties"]["timeout_seconds"]
        self.assertEqual(timeout_schema["default"], 20)
        self.assertIn("20 秒", definition["description"])
        self.assertEqual(
            an._validate_wait_arguments({"project": "p"}),
            ("p", 20, False, None),
        )
        self.assertEqual(
            an._validate_wait_arguments({"project": "p", "timeout_seconds": 0}),
            ("p", 0, False, None),
        )
        with mock.patch.object(an, "WAIT_DEFAULT_SECONDS", 0):
            result = an.execute_wait_instruction(
                {"project": self.project}, data_dir=self.data_dir, now=FIXED_TIME
            )
        self.assertEqual(result, '{"status":"timeout"}')

    def test_rewrite_inserting_instruction_before_old_position_is_delivered(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一次"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        self.rewrite_lines(
            self.instruction("i-new", text="重写前插入"),
            self.instruction("i-1", text="第一次"),
            self.instruction("i-1", text="重复"),
        )
        payload = json.loads(self.wait())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["id"], "i-new")
        self.assertEqual(payload["text"], "重写前插入")
        state = self.assert_state_v2_shape()
        self.assertEqual(state["pending"]["id"], "i-new")
        content = self.log_text()
        self.assertNotIn("指令文件已被重写", content)
        self.assertNotIn("指令文件变短", content)
        self.assertNotIn("重复指令 id", content)
        self.assertEqual(content.count("指令送达"), 2)

    def test_same_length_rewrite_is_detected(self) -> None:
        self.append_instruction(self.instruction("i-1", text="aaaa"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        old_size = self.instructions.stat().st_size
        self.rewrite_lines(self.instruction("i-2", text="bbbb"))
        self.assertEqual(self.instructions.stat().st_size, old_size)
        payload = json.loads(self.wait())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["id"], "i-2")
        self.assertEqual(self.log_text().count("指令送达"), 2)
        self.assert_state_v2_shape()

    def test_rewrite_mid_line_does_not_swallow_new_instruction(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一次"))
        self.append_instruction(self.instruction("i-1", text="重复"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        self.assertEqual(self.log_text().count("指令送达"), 1)
        self.rewrite_lines(
            self.instruction("i-1", text="第一次"),
            self.instruction("i-new", text="新指令"),
            self.instruction("i-1", text="重复"),
        )
        payload = json.loads(self.wait())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["id"], "i-new")
        self.assertNotIn("坏行", self.log_text())
        self.assert_state_v2_shape()

    def test_shrink_rewrite_delivers_new_instruction(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一次"))
        self.append_instruction(self.instruction("i-2", text="第二条"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(json.loads(self.wait(ack_id="i-1"))["id"], "i-2")
        self.assertEqual(self.wait(ack_id="i-2"), '{"status":"timeout"}')
        self.rewrite_lines(self.instruction("i-3", text="第三条"))
        payload = json.loads(self.wait())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["id"], "i-3")
        content = self.log_text()
        self.assertNotIn("指令文件变短", content)
        self.assertNotIn("重复指令 id", content)
        self.assertEqual(content.count("指令送达"), 3)
        self.assert_state_v2_shape()

    def test_rewrite_during_pending_then_ack_returns_new_instruction(self) -> None:
        self.append_instruction(self.instruction("i-1", text="待确认"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.rewrite_lines(
            self.instruction("i-new", text="pending 期间插入"),
            self.instruction("i-1", text="待确认"),
        )
        payload = json.loads(self.wait(ack_id="i-1"))
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["id"], "i-new")
        state = self.assert_state_v2_shape()
        self.assertIn("i-1", state["consumed_ids"])
        self.assertEqual(state["pending"]["id"], "i-new")
        content = self.log_text()
        self.assertNotIn("指令文件已被重写", content)
        self.assertEqual(content.count("指令送达"), 2)

    def test_rescan_does_not_duplicate_delivery_or_warn_again(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一条"))
        self.append_instruction(self.instruction("i-2", text="第二条"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(json.loads(self.wait(ack_id="i-1"))["id"], "i-2")
        self.assertEqual(self.wait(ack_id="i-2"), '{"status":"timeout"}')
        self.rewrite_lines(
            self.instruction("i-3", text="第三条"),
            self.instruction("i-1", text="第一条"),
            self.instruction("i-2", text="第二条"),
        )
        payload = json.loads(self.wait())
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["id"], "i-3")
        content = self.log_text()
        self.assertNotIn("重复指令 id", content)
        self.assertEqual(content.count("指令送达"), 3)
        self.assert_state_v2_shape()

    def test_v2_state_validation_rejects_bad_shapes(self) -> None:
        self.append_instruction(self.instruction("i-1", text="待确认"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        state_path = self.project_dir / "state.json"
        valid = self.read_state()
        good_hash = hashlib.sha256(b"x").hexdigest()
        expiry = (FIXED_TIME + dt.timedelta(hours=24)).isoformat()

        def mutated(**changes: object) -> dict[str, object]:
            data = json.loads(json.dumps(valid))
            data.update(changes)
            return data

        cases = [
            ("unknown-version", mutated(instructions_scan_version=3)),
            ("bool-version", mutated(instructions_scan_version=True)),
            ("string-version", mutated(instructions_scan_version="2")),
            ("duplicate-consumed", mutated(consumed_ids=["i-1", "i-1"])),
            ("expires-extra-key", mutated(consumed_expires={"i-1": expiry, "i-x": expiry})),
            ("expires-missing-key", mutated(consumed_expires={})),
            ("expires-missing-field", {k: v for k, v in valid.items() if k != "consumed_expires"}),
            ("expires-naive", mutated(consumed_expires={"i-1": "2027-01-02T00:00:00"})),
            ("consumed-not-list", mutated(consumed_ids="i-1")),
            ("consumed-missing-field", {k: v for k, v in valid.items() if k != "consumed_ids"}),
            ("consumed-non-string", mutated(consumed_ids=[1])),
            ("warned-not-list", mutated(warned_bad_lines="abc")),
            ("warned-bad-hex", mutated(warned_bad_lines=["A" * 64])),
            ("warned-short", mutated(warned_bad_lines=["0" * 63])),
            ("warned-duplicate", mutated(warned_bad_lines=[good_hash, good_hash])),
            ("rate-limits-not-dict", mutated(rate_limits=[])),
            (
                "pending-bad-type",
                mutated(
                    pending={
                        "id": "i-2",
                        "type": "stop",
                        "text": "x",
                        "ts": FIXED_TIME.isoformat(),
                    }
                ),
            ),
        ]
        for name, payload in cases:
            with self.subTest(case=name):
                state_path.write_text(
                    json.dumps(payload, ensure_ascii=False, separators=(",", ":")),
                    encoding="utf-8",
                )
                before = state_path.read_bytes()
                with self.assertRaises(an.ToolError) as caught:
                    self.wait()
                self.assertIn("状态文件损坏或无法读取", str(caught.exception))
                self.assertEqual(state_path.read_bytes(), before)

    def test_legacy_state_migrates_into_consumed_ids(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一条"))
        self.append_instruction(self.instruction("i-2", text="第二条"))
        self.append_instruction(self.instruction("i-3", text="第三条"))
        prefix = self.line_bytes(
            self.instruction("i-1", text="第一条")
        ) + self.line_bytes(self.instruction("i-2", text="第二条"))
        self.legacy_state(
            offset=len(prefix),
            prefix_hash=hashlib.sha256(prefix).hexdigest(),
            consumed_ids=["i-1", "i-gone"],
            seen_ids=["i-2"],
        )
        payload = json.loads(self.wait())
        self.assertEqual(payload["id"], "i-3")
        state = self.assert_state_v2_shape()
        self.assertEqual(set(state["consumed_ids"]), {"i-1", "i-2", "i-gone"})
        expiry = (FIXED_TIME + dt.timedelta(hours=24)).isoformat()
        self.assertEqual(state["consumed_expires"]["i-1"], expiry)
        self.assertEqual(state["consumed_expires"]["i-2"], expiry)
        self.assertEqual(state["consumed_expires"]["i-gone"], expiry)
        content = self.log_text()
        self.assertIn("状态文件已升级到整文件扫描（v2）：并入 3 条已消费记录。", content)
        self.assertEqual(content.count("指令送达"), 1)
        self.assertNotIn("指令文件已被重写", content)

    def test_legacy_migration_ignores_prefix_when_hash_mismatch(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一条"))
        self.append_instruction(self.instruction("i-2", text="第二条"))
        prefix = self.line_bytes(self.instruction("i-1", text="第一条"))
        self.legacy_state(offset=len(prefix), prefix_hash="0" * 64)
        payload = json.loads(self.wait())
        self.assertEqual(payload["id"], "i-1")
        state = self.assert_state_v2_shape()
        self.assertNotIn("i-1", state["consumed_ids"])
        self.assertNotIn("i-2", state["consumed_ids"])

    def test_legacy_migration_ignores_prefix_without_hash(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一条"))
        prefix = self.line_bytes(self.instruction("i-1", text="第一条"))
        self.legacy_state(offset=len(prefix), prefix_hash=None)
        self.assertEqual(json.loads(self.wait())["id"], "i-1")

    def test_legacy_migration_excludes_pending_from_consumed(self) -> None:
        self.append_instruction(self.instruction("i-p", text="待确认"))
        pending = {
            "id": "i-p",
            "type": "instruction",
            "text": "待确认",
            "ts": FIXED_TIME.isoformat(),
            "expires_at": (FIXED_TIME + dt.timedelta(hours=24)).isoformat(),
        }
        self.legacy_state(consumed_ids=["i-p"], seen_ids=["i-p"], pending=pending)
        first = json.loads(self.wait())
        self.assertEqual(first["id"], "i-p")
        state = self.assert_state_v2_shape()
        self.assertEqual(state["pending"]["id"], "i-p")
        self.assertNotIn("i-p", state["consumed_ids"])
        self.assertNotIn("i-p", state["consumed_expires"])
        self.assertIn("当前 pending 指令不计入已消费", self.log_text())
        self.assertEqual(self.log_text().count("指令送达"), 0)
        self.assertEqual(self.wait(ack_id="i-p"), '{"status":"timeout"}')
        state = self.assert_state_v2_shape()
        self.assertIsNone(state["pending"])
        self.assertEqual(state["consumed_ids"], ["i-p"])
        self.assertEqual(
            state["consumed_expires"]["i-p"],
            (FIXED_TIME + dt.timedelta(hours=24)).isoformat(),
        )

    def test_legacy_migration_pending_expired_is_not_consumed(self) -> None:
        self.append_instruction(self.instruction("i-p", text="待确认"))
        pending = {
            "id": "i-p",
            "type": "instruction",
            "text": "待确认",
            "ts": FIXED_TIME.isoformat(),
            "expires_at": (FIXED_TIME + dt.timedelta(hours=24)).isoformat(),
        }
        self.legacy_state(consumed_ids=["i-p"], pending=pending)
        later = FIXED_TIME + dt.timedelta(hours=25)
        self.assertEqual(self.wait(now=later), '{"status":"timeout"}')
        state = self.assert_state_v2_shape()
        self.assertIsNone(state["pending"])
        self.assertNotIn("i-p", state["consumed_ids"])
        with self.assertRaises(an.ToolError) as caught:
            self.wait(now=later, ack_id="i-p")
        self.assertIn("参数错误", str(caught.exception))

    def test_prune_extends_expiry_from_duplicate_lines_before_dropping(self) -> None:
        short = (FIXED_TIME + dt.timedelta(hours=1)).isoformat()
        long = (FIXED_TIME + dt.timedelta(hours=48)).isoformat()
        self.append_instruction(self.instruction("i-1", text="短", expires_at=short))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        self.append_instruction(self.instruction("i-1", text="长", expires_at=long))
        later = FIXED_TIME + dt.timedelta(hours=2)
        self.assertEqual(self.wait(now=later), '{"status":"timeout"}')
        state = self.assert_state_v2_shape()
        self.assertIn("i-1", state["consumed_ids"])
        self.assertEqual(state["consumed_expires"]["i-1"], long)
        self.assertEqual(self.log_text().count("指令送达"), 1)

    def test_consumed_ids_are_not_capped_at_1000(self) -> None:
        total = 1005
        for index in range(total):
            self.append_instruction(
                self.instruction(f"i-{index}", kind="wait_user", text="继续")
            )
        for index in range(total):
            payload = json.loads(self.wait())
            self.assertEqual(payload["id"], f"i-{index}")
        state = self.assert_state_v2_shape()
        self.assertEqual(len(state["consumed_ids"]), total)
        self.assertEqual(len(state["consumed_expires"]), total)

    def test_long_poll_bad_line_warning_once_then_new_instruction_delivered(self) -> None:
        self.append_raw(b"{bad\n")
        self.assertEqual(self.wait(), '{"status":"timeout"}')
        self.assertEqual(self.log_text().count("坏行（字节偏移 0）"), 1)
        thread, holder = self.start_wait(timeout_seconds=5)
        self.wait_until_active()
        time.sleep(1.3)
        self.assertEqual(self.log_text().count("坏行（字节偏移 0）"), 1)
        self.append_instruction(self.instruction("i-1", text="长轮询期间追加"))
        thread.join(6)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", holder)
        payload = json.loads(holder["result"])
        self.assertEqual(payload["status"], "ok")
        self.assertEqual(payload["id"], "i-1")
        content = self.log_text()
        self.assertEqual(content.count("坏行（字节偏移 0）"), 1)
        self.assertEqual(content.count("指令送达"), 1)
        state = self.assert_state_v2_shape()
        self.assertEqual(state["pending"]["id"], "i-1")

    def test_cancel_during_wait_returns_none_without_archive(self) -> None:
        cancel = threading.Event()
        thread, holder = self.start_wait(timeout_seconds=5, cancel_event=cancel)
        self.wait_until_active()
        started = time.monotonic()
        cancel.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertLess(time.monotonic() - started, 1.5)
        self.assertIsNone(holder.get("result"))
        self.assertNotIn("error", holder)
        self.assertFalse((self.project_dir / "log.md").exists())

    def test_pre_set_cancel_returns_none_without_creating_archive(self) -> None:
        cancel = threading.Event()
        cancel.set()
        result = an.execute_wait_instruction(
            {"project": self.project, "timeout_seconds": 5},
            cancel_event=cancel,
            data_dir=self.data_dir,
            now=FIXED_TIME,
        )
        self.assertIsNone(result)
        self.assertFalse((self.project_dir / "log.md").exists())

    def test_two_waiters_for_same_project_are_rejected(self) -> None:
        cancel = threading.Event()
        thread, holder = self.start_wait(timeout_seconds=5, cancel_event=cancel)
        self.wait_until_active()
        with self.assertRaises(an.ToolError) as caught:
            self.wait(timeout_seconds=0)
        self.assertIn("同一项目已有等待者", str(caught.exception))
        cancel.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(holder.get("result"))

    def test_different_projects_wait_independently(self) -> None:
        self.register("proj-2")
        cancel = threading.Event()
        thread, holder = self.start_wait(timeout_seconds=5, cancel_event=cancel)
        self.wait_until_active()
        started = time.monotonic()
        result = self.wait(project="proj-2", timeout_seconds=0)
        self.assertEqual(result, '{"status":"timeout"}')
        self.assertLess(time.monotonic() - started, 0.8)
        cancel.set()
        thread.join(2)
        self.assertFalse(thread.is_alive())
        self.assertIsNone(holder.get("result"))
        self.assertTrue((self.data_dir / "proj-2").is_dir())

    def test_state_lock_timeout_is_reported_as_tool_error(self) -> None:
        lock = an.FileLock(self.project_dir / ".state.lock", timeout=0)
        lock.acquire()
        try:
            with mock.patch.object(an, "STATE_LOCK_TIMEOUT_SECONDS", 0.15):
                with self.assertRaises(an.ToolError) as caught:
                    an._acquire_state_lock(self.data_dir, self.project)
        finally:
            lock.release()
        self.assertIn("被占用", str(caught.exception))
        self.assertIn("等待锁超时", str(caught.exception))

    def test_cross_process_file_lock_timeout_is_reported(self) -> None:
        lock_path = self.project_dir / ".state.lock"
        code = (
            "import sys,time;"
            f"sys.path.insert(0, {str(PROJECT_ROOT)!r});"
            "import agent_notify as an;"
            f"lock=an.FileLock({str(lock_path)!r}, timeout=2);"
            "lock.acquire();"
            "print('LOCKED', flush=True);"
            "time.sleep(10);"
            "lock.release()"
        )
        process = subprocess.Popen(
            [sys.executable, "-c", code],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
        )
        try:
            self.assertIsNotNone(process.stdout)
            line = process.stdout.readline().strip()
            self.assertEqual(line, "LOCKED")
            with mock.patch.object(an, "STATE_LOCK_TIMEOUT_SECONDS", 0.2):
                with self.assertRaises(an.ToolError) as caught:
                    an._acquire_state_lock(self.data_dir, self.project)
            self.assertIn("被占用", str(caught.exception))
        finally:
            process.terminate()
            try:
                process.wait(timeout=5)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=5)
            if process.stdout is not None:
                process.stdout.close()
            if process.stderr is not None:
                process.stderr.close()

    def test_corrupt_state_is_reported_and_preserved(self) -> None:
        state_path = self.project_dir / "state.json"
        state_path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(an.ToolError) as caught:
            self.wait()
        self.assertIn("状态文件损坏", str(caught.exception))
        self.assertIn("不会自动重建", str(caught.exception))
        self.assertEqual(state_path.read_text(encoding="utf-8"), "{broken")


class V03RegistrationAndBackfillTests(TemporaryProjectMixin, FakeSMTPMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())

    def read_registry(self) -> list[dict[str, object]]:
        return json.loads(
            (self.data_dir / "projects.json").read_text(encoding="utf-8")
        )["projects"]

    def test_register_binds_existing_directory_and_appends_protocol_once(self) -> None:
        project_dir = self.tmp / "source-project"
        project_dir.mkdir()
        (project_dir / "AGENTS.md").write_text("# 既有说明\n", encoding="utf-8")
        first = an.register_project("proj-1", project_dir, data_dir=self.data_dir)
        self.assertTrue(first["created"])
        self.assertTrue(first["protocol_written"])
        self.assertEqual(first["entry"]["path"], str(project_dir.resolve()))
        self.assertEqual(len(self.read_registry()), 1)
        registry = self.read_registry()[0]
        self.assertEqual(set(registry), {"project", "path", "registered_at"})
        self.assertTrue((self.data_dir / "proj-1" / "instructions.jsonl").is_file())
        agents = (project_dir / "AGENTS.md").read_text(encoding="utf-8")
        self.assertIn("# 既有说明", agents)
        self.assertEqual(agents.count(an.PROTOCOL_START_MARKER), 1)
        self.assertIn("`proj-1`", agents)
        self.assertIn("wait_instruction", agents)

        again = an.register_project("proj-1", project_dir, data_dir=self.data_dir)
        self.assertFalse(again["created"])
        self.assertFalse(again["protocol_written"])
        self.assertEqual(len(self.read_registry()), 1)
        self.assertEqual(
            (project_dir / "AGENTS.md").read_text(encoding="utf-8").count(
                an.PROTOCOL_START_MARKER
            ),
            1,
        )

    def test_register_errors_are_readable_and_do_not_overwrite(self) -> None:
        with self.assertRaises(an.ToolError) as caught:
            an.register_project("Bad Name", data_dir=self.data_dir)
        self.assertIn("项目名不合法", str(caught.exception))
        with self.assertRaises(an.ToolError) as caught:
            an.register_project("proj-1", self.tmp / "missing", data_dir=self.data_dir)
        self.assertIn("不存在或不是目录", str(caught.exception))
        self.assertFalse((self.data_dir / "projects.json").exists())

        first_dir = self.tmp / "first"
        second_dir = self.tmp / "second"
        first_dir.mkdir()
        second_dir.mkdir()
        an.register_project("proj-1", first_dir, data_dir=self.data_dir)
        before = (self.data_dir / "projects.json").read_bytes()
        with self.assertRaises(an.ToolError) as caught:
            an.register_project("proj-1", second_dir, data_dir=self.data_dir)
        self.assertIn("已登记到其他路径", str(caught.exception))
        self.assertEqual((self.data_dir / "projects.json").read_bytes(), before)

    def test_register_write_failure_reports_possible_side_effects(self) -> None:
        project_dir = self.tmp / "bound"
        project_dir.mkdir()
        with mock.patch.object(
            an,
            "_write_registry_file",
            side_effect=an.ToolError("项目登记表写入失败（OSError）；本次登记未完成。"),
        ):
            with self.assertRaises(an.ToolError) as caught:
                an.register_project("proj-1", project_dir, data_dir=self.data_dir)
        text = str(caught.exception)
        self.assertIn("项目数据目录", text)
        self.assertIn("AGENTS.md", text)
        self.assertIn("尚未更新", text)
        self.assertIn("重试", text)
        self.assertFalse((self.data_dir / "projects.json").exists())

    def test_unregister_keeps_data_and_reconcile_does_not_revive_it(self) -> None:
        self.register("kept")
        removed_dir = self.register("removed")
        self.assertTrue((removed_dir / "instructions.jsonl").is_file())
        before_registry = self.read_registry()
        self.assertEqual([row["project"] for row in before_registry], ["kept", "removed"])
        an.unregister_project("removed", data_dir=self.data_dir)
        self.assertEqual([row["project"] for row in self.read_registry()], ["kept"])
        self.assertTrue(removed_dir.is_dir())
        an._reconcile_registry_at_startup(self.data_dir)
        self.assertEqual([row["project"] for row in self.read_registry()], ["kept"])
        with self.assertRaises(an.ToolError):
            an.execute_wait_instruction(
                {"project": "removed", "timeout_seconds": 0},
                data_dir=self.data_dir,
            )
        with self.assertRaises(an.ToolError) as caught:
            an.unregister_project("removed", data_dir=self.data_dir)
        self.assertIn("未登记", str(caught.exception))

        # 去掉绑定后，原标识仍可重新登记；旧指令文件不被清空。
        instructions = removed_dir / "instructions.jsonl"
        original = instructions.read_bytes()
        again = an.register_project("removed", data_dir=self.data_dir)
        self.assertTrue(again["created"])
        self.assertEqual(instructions.read_bytes(), original)

    def test_backfill_runs_once_when_registry_missing_and_not_afterward(self) -> None:
        self.data_dir.mkdir()
        for name in ("legacy-a", "legacy-b"):
            (self.data_dir / name).mkdir()
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            text = an.execute_notify(
                valid_arguments(task="兼容旧目录", project="legacy-a"),
                config_path=self.config_path,
                sent_at=FIXED_TIME,
            )
        self.assertIn("发送成功", text)
        registry = self.read_registry()
        self.assertEqual(
            [row["project"] for row in registry], ["legacy-a", "legacy-b"]
        )
        self.assertTrue(all(row["path"] is None for row in registry))
        legacy_b_log = (self.data_dir / "legacy-b" / "log.md").read_text(
            encoding="utf-8"
        )
        self.assertIn("补登记", legacy_b_log)
        self.assertIn("首次启动自动补登记", legacy_b_log)

        (self.data_dir / "legacy-c").mkdir()
        an._reconcile_registry_at_startup(self.data_dir)
        self.assertNotIn(
            "legacy-c", [row["project"] for row in self.read_registry()]
        )
        an.unregister_project("legacy-b", data_dir=self.data_dir)
        an._reconcile_registry_at_startup(self.data_dir)
        self.assertEqual(
            [row["project"] for row in self.read_registry()], ["legacy-a"]
        )
        self.assertTrue((self.data_dir / "legacy-b" / "log.md").is_file())

    def test_corrupt_registry_is_reported_and_not_overwritten(self) -> None:
        self.data_dir.mkdir()
        path = self.data_dir / "projects.json"
        path.write_text("{broken", encoding="utf-8")
        before = path.read_bytes()
        with self.assertRaises(an.ToolError) as caught:
            an._reconcile_registry_at_startup(self.data_dir)
        self.assertIn("项目登记表损坏", str(caught.exception))
        with self.assertRaises(an.ToolError):
            an.register_project("proj-1", data_dir=self.data_dir)
        self.assertEqual(path.read_bytes(), before)


class V03CliTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())

    def run_cli(
        self,
        *arguments: str,
        config_path: Path | None = None,
        include_data_env: bool = True,
    ) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env[an.CONFIG_ENV] = str(config_path or self.config_path)
        if include_data_env:
            env[an.DATA_DIR_ENV] = str(self.data_dir)
        else:
            env.pop(an.DATA_DIR_ENV, None)
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(PROJECT_ROOT / "agent_notify.py"), *arguments],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(self.tmp),
            env=env,
            timeout=15,
            check=False,
        )

    def test_help_lists_all_subcommands_and_bad_arguments_exit_2(self) -> None:
        completed = self.run_cli("--help")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        for name in (
            "register",
            "unregister",
            "list",
            "status",
            "setup",
            "doctor",
            "instruct",
            "notify",
            "wait",
            "test-mail",
            "migrate-dsh-plugin",
        ):
            self.assertIn(name, completed.stdout)
        for bad_args in (
            ("register",),
            ("no-such-command",),
            ("notify", "--status", "done", "--summary", "s"),
            ("notify", "--task", "t", "--status", "bad", "--summary", "s"),
            ("wait",),
            ("wait", "proj-1", "--timeout", "-1"),
            ("wait", "proj-1", "--timeout", "abc"),
        ):
            with self.subTest(args=bad_args):
                completed = self.run_cli(*bad_args)
                self.assertEqual(completed.returncode, 2, completed.stderr)
                self.assertTrue(completed.stderr.strip())
                self.assertNotIn("Traceback", completed.stderr)

    def test_cli_wait_default_timeout_is_20_seconds(self) -> None:
        parser = an.build_cli_parser()
        parsed = parser.parse_args(["wait", "proj-1"])
        self.assertEqual(parsed.timeout_seconds, 20)
        explicit = parser.parse_args(["wait", "proj-1", "--timeout", "30"])
        self.assertEqual(explicit.timeout_seconds, 30)
        completed = self.run_cli("wait", "--help")
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("默认 20", completed.stdout)
        self.assertIn("最大 600", completed.stdout)

    def test_notify_argument_errors_are_exit_2_before_config_and_no_secret(self) -> None:
        missing = self.tmp / "definitely-missing-config.json"
        completed = self.run_cli(
            "notify", "--task", "", "--status", "done", "--summary", "s",
            config_path=missing,
        )
        self.assertEqual(completed.returncode, 2)
        self.assertIn("task", completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)
        self.assertEqual(completed.stdout, "")
        completed = self.run_cli(
            "notify", "--task", "t", "--status", "done", "--summary", "s",
            config_path=missing,
        )
        self.assertEqual(completed.returncode, 1)
        self.assertIn("配置错误", completed.stderr)
        self.assertNotIn("Traceback", completed.stderr)
        self.assertNotIn(SECRET_PASSWORD, completed.stderr)

    def test_instruct_malformed_config_requires_env_data_dir_to_write(self) -> None:
        self.config_path.write_text("{broken", encoding="utf-8")
        # 没有 AGENT_NOTIFY_DATA_DIR 时不能猜测数据目录，拒绝写入。
        refused = self.run_cli(
            "instruct", "proj-1", "--text", "不应写入",
            include_data_env=False,
        )
        self.assertEqual(refused.returncode, 1, refused.stdout + refused.stderr)
        self.assertIn("配置错误", refused.stderr)
        self.assertNotIn("Traceback", refused.stderr)
        self.assertFalse((self.data_dir / "proj-1").exists())

        # 有显式数据目录时照写；配置损坏只警告并跳过唤醒。
        self.register("proj-1")
        written = self.run_cli("instruct", "proj-1", "--text", "环境变量指定目录")
        self.assertEqual(written.returncode, 0, written.stdout + written.stderr)
        self.assertIn("已跳过", written.stdout)
        self.assertIn("配置错误", written.stderr)
        self.assertIn("跳过唤醒", written.stderr)
        lines = (self.data_dir / "proj-1" / "instructions.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(len(lines), 1)
        self.assertEqual(json.loads(lines[0])["text"], "环境变量指定目录")

    def test_notify_aliases_and_success_output_with_mocked_execution(self) -> None:
        for flag in ("--next", "--next-step"):
            with self.subTest(flag=flag):
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(
                    an, "execute_notify", return_value="假成功输出"
                ) as execute:
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        code = an.main(
                            [
                                "notify",
                                "--task", "任务",
                                "--status", "blocked",
                                "--summary", "卡住了",
                                "--project", "proj-1",
                                "--source", "项目 / agent",
                                "--details", "测试 3/3",
                                "--risk", "无",
                                flag, "下一步",
                            ]
                        )
                self.assertEqual(code, 0)
                self.assertEqual(stdout.getvalue().strip(), "假成功输出")
                self.assertEqual(stderr.getvalue(), "")
                execute.assert_called_once_with(
                    {
                        "task": "任务",
                        "status": "blocked",
                        "summary": "卡住了",
                        "project": "proj-1",
                        "source": "项目 / agent",
                        "details": "测试 3/3",
                        "risk": "无",
                        "next": "下一步",
                    }
                )

    def test_cli_register_list_status_unregister_roundtrip(self) -> None:
        project_dir = self.tmp / "project"
        project_dir.mkdir()
        (project_dir / "AGENTS.md").write_text("# 保留\n", encoding="utf-8")
        completed = self.run_cli(
            "register", "proj-1", "--path", str(project_dir)
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("已登记", completed.stdout)
        self.assertIn("已向", completed.stdout)
        self.assertTrue((self.data_dir / "projects.json").is_file())
        self.assertIn("# 保留", (project_dir / "AGENTS.md").read_text(encoding="utf-8"))
        self.assertIn(
            an.PROTOCOL_START_MARKER,
            (project_dir / "AGENTS.md").read_text(encoding="utf-8"),
        )

        again = self.run_cli("register", "proj-1", "--path", str(project_dir))
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertIn("幂等成功", again.stdout)
        self.assertEqual(
            (project_dir / "AGENTS.md").read_text(encoding="utf-8").count(
                an.PROTOCOL_START_MARKER
            ),
            1,
        )
        listed = self.run_cli("list")
        self.assertEqual(listed.returncode, 0, listed.stderr)
        self.assertIn("proj-1", listed.stdout)
        self.assertIn(str(project_dir.resolve()), listed.stdout)
        status = self.run_cli("status")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("待领取", status.stdout)
        detail = self.run_cli("status", "proj-1")
        self.assertEqual(detail.returncode, 0, detail.stderr)
        self.assertIn("proj-1", detail.stdout)

        removed = self.run_cli("unregister", "proj-1")
        self.assertEqual(removed.returncode, 0, removed.stderr)
        self.assertIn("未删除项目数据目录", removed.stdout)
        self.assertTrue((self.data_dir / "proj-1" / "instructions.jsonl").is_file())
        self.assertNotIn("proj-1", [r["project"] for r in json.loads(
            (self.data_dir / "projects.json").read_text(encoding="utf-8")
        )["projects"]])
        missing = self.run_cli("unregister", "proj-1")
        self.assertEqual(missing.returncode, 1)
        self.assertIn("未登记", missing.stderr)

    def test_cli_instruct_and_wait_roundtrip(self) -> None:
        self.register("proj-1")
        text_file = self.tmp / "instruction.txt"
        text_file.write_text("请继续任务", encoding="utf-8")
        instructed = self.run_cli(
            "instruct", "proj-1", "--text-file", str(text_file),
            "--reply-to", "n-1", "--expires-hours", "2",
        )
        self.assertEqual(instructed.returncode, 0, instructed.stderr)
        self.assertIn("指令已写入", instructed.stdout)
        self.assertIn("唤醒命令：未启用", instructed.stdout)
        lines = (self.data_dir / "proj-1" / "instructions.jsonl").read_text(
            encoding="utf-8"
        ).splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["type"], "instruction")
        self.assertEqual(entry["text"], "请继续任务")
        self.assertEqual(entry["reply_to"], "n-1")
        parsed_ts = dt.datetime.fromisoformat(entry["ts"])
        parsed_exp = dt.datetime.fromisoformat(entry["expires_at"])
        self.assertEqual(parsed_exp - parsed_ts, dt.timedelta(hours=2))
        self.assertIsNotNone(parsed_ts.tzinfo)
        self.assertIn(entry["id"], instructed.stdout)

        waited = self.run_cli("wait", "proj-1", "--timeout", "0")
        self.assertEqual(waited.returncode, 0, waited.stderr)
        result = json.loads(waited.stdout)
        self.assertEqual(result["status"], "ok")
        self.assertEqual(result["id"], entry["id"])
        self.assertEqual(result["type"], "instruction")
        self.assertEqual(result["reply_to"], "n-1")
        acked = self.run_cli(
            "wait", "proj-1", "--timeout-seconds", "0", "--ack-id", entry["id"]
        )
        self.assertEqual(acked.returncode, 0, acked.stderr)
        self.assertEqual(json.loads(acked.stdout), {"status": "timeout"})
        again = self.run_cli(
            "wait", "proj-1", "--timeout", "0", "--ack-id", entry["id"]
        )
        self.assertEqual(again.returncode, 0, again.stderr)
        self.assertEqual(json.loads(again.stdout), {"status": "timeout"})
        state = json.loads(
            (self.data_dir / "proj-1" / "state.json").read_text(encoding="utf-8")
        )
        self.assertIsNone(state["pending"])
        self.assertIn(entry["id"], state["consumed_ids"])

    def test_cli_doctor_readonly_passes_with_valid_config(self) -> None:
        self.register("proj-1")
        before = sorted(
            (path.relative_to(self.tmp).as_posix(), path.read_bytes() if path.is_file() else None)
            for path in self.tmp.rglob("*")
        )
        completed = self.run_cli("doctor", "--no-network")
        self.assertEqual(completed.returncode, 0, completed.stdout + completed.stderr)
        self.assertIn("通过", completed.stdout)
        self.assertIn("--no-network", completed.stdout)
        self.assertIn("1 个已登记项目", completed.stdout)
        self.assertNotIn(SECRET_PASSWORD, completed.stdout)
        after = sorted(
            (path.relative_to(self.tmp).as_posix(), path.read_bytes() if path.is_file() else None)
            for path in self.tmp.rglob("*")
        )
        self.assertEqual(before, after)

    def test_cli_doctor_reports_config_and_registry_errors_without_traceback(self) -> None:
        bad_config = base_config()
        bad_config.pop("password")
        self.write_config(bad_config)
        completed = self.run_cli("doctor", "--no-network")
        self.assertEqual(completed.returncode, 1)
        self.assertIn("password", completed.stdout)
        self.assertNotIn("Traceback", completed.stdout + completed.stderr)
        self.assertNotIn(SECRET_PASSWORD, completed.stdout + completed.stderr)

        self.data_dir.mkdir(parents=True)
        registry = self.data_dir / "projects.json"
        registry.write_text("{bad", encoding="utf-8")
        self.write_config(base_config())
        before = registry.read_bytes()
        completed = self.run_cli("doctor", "--no-network")
        self.assertEqual(completed.returncode, 1)
        self.assertIn("项目登记表", completed.stdout)
        self.assertNotIn("Traceback", completed.stdout + completed.stderr)
        self.assertEqual(registry.read_bytes(), before)

    def test_cli_doctor_does_not_create_missing_data_directory(self) -> None:
        completed = self.run_cli("doctor", "--no-network")
        self.assertEqual(completed.returncode, 1)
        self.assertIn("数据目录不存在", completed.stdout)
        self.assertFalse(self.data_dir.exists())

    def test_doctor_with_network_uses_login_probe_and_never_sends(self) -> None:
        self.register("proj-1")
        with mock.patch.object(an, "probe_smtp_login", return_value=None) as probe:
            code, output = an.run_doctor(
                config_path=self.config_path, no_network=False
            )
        self.assertEqual(code, 0, output)
        self.assertIn("只登录后退出，未发送邮件", output)
        probe.assert_called_once()
        details = probe.call_args.args[0]
        self.assertEqual(details["username"], SECRET_USERNAME)
        self.assertNotIn(SECRET_PASSWORD, output)


class V03WakeInstructionTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.register("proj-1")
        self.instructions = self.data_dir / "proj-1" / "instructions.jsonl"

    def test_invalid_wake_command_warns_but_instruction_is_kept(self) -> None:
        data = base_config()
        data["wake_command"] = "python -c print(1)"
        self.write_config(data)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = an.execute_instruct(
                "proj-1", "配置坏了也要写入", data_dir=self.data_dir,
                config_path=self.config_path, now=FIXED_TIME,
            )
        self.assertEqual(stdout.getvalue(), "")
        self.assertFalse(result["wake_attempted"])
        self.assertIn("wake_command", result["wake_warning"])
        self.assertIn("已写入，但跳过唤醒", result["wake_warning"])
        self.assertIn("wake_command", stderr.getvalue())
        entry = json.loads(self.instructions.read_text(encoding="utf-8"))
        self.assertEqual(entry["text"], "配置坏了也要写入")
        self.assertEqual(entry["id"], result["id"])
        with self.assertRaises(an.ConfigError) as caught:
            an.load_config(self.config_path)
        self.assertIn("wake_command", str(caught.exception))

    def test_invalid_smtp_config_warns_but_skips_wake_and_keeps_instruction(self) -> None:
        data = base_config()
        data.pop("password")
        data["wake_command"] = [sys.executable, "-c", "raise SystemExit(9)"]
        self.write_config(data)
        stdout, stderr = io.StringIO(), io.StringIO()
        with mock.patch.object(an.subprocess, "run") as run:
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                result = an.execute_instruct(
                    "proj-1", "SMTP 配置无效时仍写入", data_dir=self.data_dir,
                    config_path=self.config_path, now=FIXED_TIME,
                )
        run.assert_not_called()
        self.assertEqual(stdout.getvalue(), "")
        self.assertFalse(result["wake_attempted"])
        self.assertIn("password", result["wake_warning"])
        self.assertIn("已写入，但跳过唤醒", result["wake_warning"])
        self.assertIn("password", stderr.getvalue())
        entry = json.loads(self.instructions.read_text(encoding="utf-8"))
        self.assertEqual(entry["text"], "SMTP 配置无效时仍写入")

    def test_wake_command_subprocess_output_never_reaches_stdout(self) -> None:
        data = base_config()
        data["wake_command"] = [
            sys.executable,
            "-c",
            "import sys; print('wake-STDOUT'); sys.stderr.write('wake-STDERR\\n')",
        ]
        self.write_config(data)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = an.execute_instruct(
                "proj-1", "唤醒测试", data_dir=self.data_dir,
                config_path=self.config_path, now=FIXED_TIME,
            )
        self.assertTrue(result["wake_attempted"])
        self.assertIsNone(result["wake_warning"])
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(stderr.getvalue(), "")
        self.assertEqual(len(self.instructions.read_text(encoding="utf-8").splitlines()), 1)

    def test_wake_timeout_and_failures_are_warnings_not_write_failures(self) -> None:
        data = base_config()
        data["wake_command"] = ["fake-wake-command"]
        self.write_config(data)
        cases = [
            (subprocess.TimeoutExpired(["fake"], 15), "超过 15 秒"),
            (FileNotFoundError("missing"), "找不到可执行文件"),
            (OSError("denied"), "无法启动"),
        ]
        for exc, expected in cases:
            with self.subTest(expected=expected):
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(an.subprocess, "run", side_effect=exc):
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        result = an.execute_instruct(
                            "proj-1", f"指令-{expected}", data_dir=self.data_dir,
                            config_path=self.config_path, now=FIXED_TIME,
                        )
                self.assertEqual(stdout.getvalue(), "")
                self.assertTrue(result["wake_attempted"])
                self.assertIn(expected, result["wake_warning"])
                self.assertIn(f"指令-{expected}", self.instructions.read_text(encoding="utf-8"))
        completed = subprocess.CompletedProcess(["fake"], 7)
        with mock.patch.object(an.subprocess, "run", return_value=completed):
            self.assertEqual(
                an._run_wake_command(["fake"]),
                "wake_command 退出码 7；跳过唤醒",
            )

    def test_instruct_nonzero_exit_and_non_utf8_agents_behavior(self) -> None:
        data = base_config()
        data["wake_command"] = [sys.executable, "-c", "import sys; sys.exit(3)"]
        self.write_config(data)
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            result = an.execute_instruct(
                "proj-1", "退出码测试", data_dir=self.data_dir,
                config_path=self.config_path, now=FIXED_TIME,
            )
        self.assertEqual(stdout.getvalue(), "")
        self.assertIn("退出码 3", stderr.getvalue())
        self.assertTrue(result["wake_attempted"])
        self.assertIn("退出码 3", result["wake_warning"])

        invalid_project = self.tmp / "invalid-utf8"
        invalid_project.mkdir()
        (invalid_project / "AGENTS.md").write_bytes(b"\xff\xfe")
        with self.assertRaises(an.ToolError) as caught:
            an.register_project("proj-2", invalid_project, data_dir=self.data_dir)
        self.assertIn("不是 UTF-8 文本", str(caught.exception))
        self.assertNotIn("proj-2", [r["project"] for r in json.loads(
            (self.data_dir / "projects.json").read_text(encoding="utf-8")
        )["projects"]])


class StdioWaitTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.register("proj-1")

    def run_server(self, payload: bytes, cwd: Path | None = None) -> subprocess.CompletedProcess:
        env = os.environ.copy()
        env[an.CONFIG_ENV] = str(self.tmp / "unused-config.json")
        env[an.DATA_DIR_ENV] = str(self.data_dir)
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, str(PROJECT_ROOT / "agent_notify.py")],
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(cwd if cwd is not None else self.tmp),
            env=env,
            timeout=15,
            check=False,
        )

    def test_wait_timeout_zero_over_stdio_keeps_stdout_protocol_only(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "wait_instruction",
                    "arguments": {"project": "proj-1", "timeout_seconds": 0},
                },
            },
        ]
        payload = (
            "\n".join(json.dumps(item, ensure_ascii=False) for item in requests)
            + "\n"
        ).encode("utf-8")
        env = os.environ.copy()
        env[an.CONFIG_ENV] = str(self.tmp / "unused-config.json")
        env[an.DATA_DIR_ENV] = str(self.data_dir)
        env["PYTHONIOENCODING"] = "utf-8"
        process = subprocess.Popen(
            [sys.executable, str(PROJECT_ROOT / "agent_notify.py")],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            cwd=str(self.tmp),
            env=env,
            text=True,
            encoding="utf-8",
        )
        lines: list[str] = []
        try:
            self.assertIsNotNone(process.stdin)
            self.assertIsNotNone(process.stdout)
            process.stdin.write(payload.decode("utf-8"))
            process.stdin.flush()

            def reader() -> None:
                for _ in range(2):
                    line = process.stdout.readline()
                    if line:
                        lines.append(line)

            thread = threading.Thread(target=reader, daemon=True)
            thread.start()
            thread.join(5)
            self.assertFalse(thread.is_alive(), "等待服务端返回超时")
            process.stdin.close()
            self.assertEqual(process.wait(timeout=5), 0)
            process.stdout.close()
            process.stderr.close()
        finally:
            if process.poll() is None:
                process.kill()
                process.wait(timeout=5)
            for stream in (process.stdout, process.stderr):
                if stream is not None and not stream.closed:
                    stream.close()
        lines = [line.rstrip("\r\n") for line in lines]
        self.assertEqual(len(lines), 2)
        responses = [json.loads(line) for line in lines]
        self.assertEqual([item["id"] for item in responses], [1, 2])
        text = responses[1]["result"]["content"][0]["text"]
        self.assertEqual(json.loads(text), {"status": "timeout"})

    def test_cancel_notification_suppresses_wait_response(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "wait_instruction",
                    "arguments": {"project": "proj-1", "timeout_seconds": 600},
                },
            },
            {
                "jsonrpc": "2.0",
                "method": "notifications/cancelled",
                "params": {"requestId": 2, "reason": "test cancel"},
            },
            {"jsonrpc": "2.0", "id": 3, "method": "ping"},
        ]
        payload = (
            "\n".join(json.dumps(item, ensure_ascii=False) for item in requests)
            + "\n"
        ).encode("utf-8")
        completed = self.run_server(payload)
        self.assertEqual(completed.returncode, 0)
        lines = completed.stdout.splitlines()
        responses = [json.loads(line) for line in lines]
        ids = [item["id"] for item in responses]
        self.assertIn(1, ids)
        self.assertIn(3, ids)
        self.assertNotIn(2, ids)
        self.assertTrue(all("result" in item or "error" in item for item in responses))

    def test_eof_while_waiting_exits_without_wait_response(self) -> None:
        requests = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-06-18"},
            },
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "wait_instruction",
                    "arguments": {"project": "proj-1", "timeout_seconds": 600},
                },
            },
        ]
        payload = (
            "\n".join(json.dumps(item, ensure_ascii=False) for item in requests)
            + "\n"
        ).encode("utf-8")
        started = time.monotonic()
        completed = self.run_server(payload)
        elapsed = time.monotonic() - started
        self.assertEqual(completed.returncode, 0)
        self.assertLess(elapsed, 5.0)
        responses = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual([item["id"] for item in responses], [1])


class V03RegistryConcurrencyTests(TemporaryProjectMixin):
    def test_concurrent_register_unregister_list_no_corruption(self) -> None:
        old_names = [f"old-{index}" for index in range(4)]
        for name in old_names:
            self.register(name)
        new_names = [f"new-{index}" for index in range(8)]
        removed_names = old_names[:2]
        errors: list[BaseException] = []
        snapshots: list[tuple[str, ...]] = []
        stop = threading.Event()
        barrier = threading.Barrier(len(new_names) + len(removed_names) + 2)

        def register_one(name: str) -> None:
            try:
                barrier.wait(timeout=5)
                an.register_project(name, data_dir=self.data_dir)
            except BaseException as exc:
                errors.append(exc)

        def unregister_one(name: str) -> None:
            try:
                barrier.wait(timeout=5)
                an.unregister_project(name, data_dir=self.data_dir)
            except BaseException as exc:
                errors.append(exc)

        def list_until_done() -> None:
            try:
                barrier.wait(timeout=5)
                while not stop.is_set():
                    names = tuple(
                        row["project"] for row in an.list_projects(self.data_dir)
                    )
                    snapshots.append(names)
                    time.sleep(0.001)
            except BaseException as exc:
                errors.append(exc)

        threads = [
            *(threading.Thread(target=register_one, args=(name,), daemon=True) for name in new_names),
            *(threading.Thread(target=unregister_one, args=(name,), daemon=True) for name in removed_names),
            threading.Thread(target=list_until_done, daemon=True),
        ]
        for thread in threads:
            thread.start()
        try:
            barrier.wait(timeout=5)
            for thread in threads[:-1]:
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive(), "并发登记线程未在时限内结束")
            stop.set()
            threads[-1].join(timeout=5)
            self.assertFalse(threads[-1].is_alive(), "并发读取线程未在时限内结束")
        finally:
            stop.set()
            for thread in threads:
                thread.join(timeout=2)
        if errors:
            self.fail(f"并发登记出现异常：{errors!r}")

        registry_path = self.data_dir / "projects.json"
        registry = json.loads(registry_path.read_text(encoding="utf-8"))
        names = [row["project"] for row in registry["projects"]]
        self.assertEqual(
            sorted(names), sorted(new_names + old_names[2:])
        )
        self.assertEqual(len(names), len(set(names)))
        self.assertTrue(snapshots)
        for snapshot in snapshots:
            self.assertEqual(len(snapshot), len(set(snapshot)))
            self.assertTrue(set(snapshot).issubset(set(old_names + new_names)))
        self.assertEqual(
            [path.name for path in self.data_dir.glob("*.tmp")], []
        )
        self.assertEqual(
            [path.name for path in self.data_dir.glob(".*.tmp")], []
        )


class V03ConcurrencyTests(TemporaryProjectMixin, FakeSMTPMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())

    def test_two_projects_waiters_receive_own_instructions_without_crosstalk(self) -> None:
        projects = ["concurrent-a", "concurrent-b"]
        for project in projects:
            self.register(project)
        results: dict[str, str | None] = {}
        errors: list[BaseException] = []
        barrier = threading.Barrier(len(projects) + 1)

        def waiter(project: str) -> None:
            try:
                barrier.wait(timeout=5)
                results[project] = an.execute_wait_instruction(
                    {"project": project, "timeout_seconds": 5},
                    data_dir=self.data_dir,
                )
            except BaseException as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=waiter, args=(project,), daemon=True)
            for project in projects
        ]
        for thread in threads:
            thread.start()
        try:
            barrier.wait(timeout=5)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and not all(
                an._is_waiter_active(self.data_dir / project)
                for project in projects
            ):
                time.sleep(0.01)
            self.assertTrue(
                all(an._is_waiter_active(self.data_dir / project) for project in projects)
            )
            sent = {
                project: an.execute_instruct(
                    project,
                    f"只给 {project} 的指令",
                    data_dir=self.data_dir,
                    config_path=self.config_path,
                    now=FIXED_TIME,
                )
                for project in projects
            }
        finally:
            for thread in threads:
                thread.join(timeout=8)
        if errors:
            self.fail(f"并发等待出现异常：{errors!r}")
        for thread in threads:
            self.assertFalse(thread.is_alive())
        for project in projects:
            self.assertIsNotNone(results.get(project))
            delivered = json.loads(results[project])
            self.assertEqual(delivered["status"], "ok")
            self.assertEqual(delivered["type"], "instruction")
            self.assertEqual(delivered["text"], f"只给 {project} 的指令")
            self.assertEqual(delivered["id"], sent[project]["id"])
            acked = an.execute_wait_instruction(
                {
                    "project": project,
                    "timeout_seconds": 0,
                    "ack_id": delivered["id"],
                },
                data_dir=self.data_dir,
                now=FIXED_TIME,
            )
            self.assertEqual(json.loads(acked), {"status": "timeout"})
        for project in projects:
            log = (self.data_dir / project / "log.md").read_text(encoding="utf-8")
            self.assertIn(f"只给 {project} 的指令", log)
        self.assertNotIn(
            "只给 concurrent-b 的指令",
            (self.data_dir / "concurrent-a" / "log.md").read_text(encoding="utf-8"),
        )
        self.assertNotIn(
            "只给 concurrent-a 的指令",
            (self.data_dir / "concurrent-b" / "log.md").read_text(encoding="utf-8"),
        )

    def test_concurrent_instruct_and_wait_no_lost_or_partial_lines(self) -> None:
        project = "stream-proj"
        self.register(project)
        payloads = [f"并发指令-{index}" for index in range(6)]
        received: list[dict[str, object]] = []
        errors: list[BaseException] = []
        barrier = threading.Barrier(len(payloads) + 1)

        def writer(text: str) -> None:
            try:
                barrier.wait(timeout=5)
                an.execute_instruct(
                    project,
                    text,
                    data_dir=self.data_dir,
                    config_path=self.config_path,
                    now=FIXED_TIME,
                )
            except BaseException as exc:
                errors.append(exc)

        def waiter() -> None:
            try:
                barrier.wait(timeout=5)
                deadline = time.monotonic() + 10
                pending_ack: str | None = None
                while len(received) < len(payloads) and time.monotonic() < deadline:
                    arguments: dict[str, object] = {
                        "project": project,
                        "timeout_seconds": 1,
                    }
                    if pending_ack is not None:
                        arguments["ack_id"] = pending_ack
                    raw = an.execute_wait_instruction(
                        arguments,
                        data_dir=self.data_dir,
                        now=FIXED_TIME,
                    )
                    self.assertIsNotNone(raw)
                    result = json.loads(raw)
                    # 带 ack_id 的调用确认上一条后，可能在同一调用里返回下一条指令。
                    pending_ack = None
                    if result["status"] == "ok":
                        received.append(result)
                        pending_ack = str(result["id"])
                if pending_ack is not None:
                    ack_raw = an.execute_wait_instruction(
                        {
                            "project": project,
                            "timeout_seconds": 0,
                            "ack_id": pending_ack,
                        },
                        data_dir=self.data_dir,
                        now=FIXED_TIME,
                    )
                    self.assertEqual(json.loads(ack_raw), {"status": "timeout"})
            except BaseException as exc:
                errors.append(exc)

        threads = [
            *(threading.Thread(target=writer, args=(text,), daemon=True) for text in payloads),
            threading.Thread(target=waiter, daemon=True),
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=15)
        if errors:
            self.fail(f"并发写入/等待出现异常：{errors!r}")
        for thread in threads:
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(received), len(payloads))
        self.assertEqual(
            sorted(str(item["text"]) for item in received), sorted(payloads)
        )
        self.assertEqual(
            len({str(item["id"]) for item in received}), len(payloads)
        )
        lines = (
            self.data_dir / project / "instructions.jsonl"
        ).read_text(encoding="utf-8").splitlines()
        entries = [json.loads(line) for line in lines]
        self.assertEqual(sorted(entry["text"] for entry in entries), sorted(payloads))
        self.assertEqual(len({entry["id"] for entry in entries}), len(payloads))
        state = json.loads(
            (self.data_dir / project / "state.json").read_text(encoding="utf-8")
        )
        self.assertIsNone(state["pending"])
        self.assertTrue(
            {entry["id"] for entry in entries}.issubset(set(state["consumed_ids"]))
        )

    def test_concurrent_notify_distinct_projects_isolated_logs_and_limits(self) -> None:
        projects = ["notify-a", "notify-b", "notify-c"]
        for project in projects:
            self.register(project)
        smtp_mocks: list[mock.MagicMock] = []

        def smtp_factory(*args: object, **kwargs: object) -> mock.MagicMock:
            smtp = self.make_smtp_mock()
            smtp_mocks.append(smtp)
            return smtp

        results: dict[str, str] = {}
        errors: list[BaseException] = []
        barrier = threading.Barrier(len(projects))

        def sender(project: str) -> None:
            try:
                barrier.wait(timeout=5)
                results[project] = an.execute_notify(
                    valid_arguments(
                        task="并发通知测试",
                        summary=f"摘要只属于 {project}",
                        project=project,
                    ),
                    config_path=self.config_path,
                    sent_at=FIXED_TIME,
                    now=FIXED_TIME,
                    data_dir=self.data_dir,
                )
            except BaseException as exc:
                errors.append(exc)

        threads = [
            threading.Thread(target=sender, args=(project,), daemon=True)
            for project in projects
        ]
        with mock.patch.object(an.smtplib, "SMTP_SSL", side_effect=smtp_factory):
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)
        if errors:
            self.fail(f"并发通知出现异常：{errors!r}")
        for thread in threads:
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(smtp_mocks), len(projects))
        self.assertTrue(all(item.send_message.call_count == 1 for item in smtp_mocks))
        for project in projects:
            self.assertIn("发送成功", results[project])
            log = (self.data_dir / project / "log.md").read_text(encoding="utf-8")
            self.assertIn(f"摘要只属于 {project}", log)
            for other in projects:
                if other != project:
                    self.assertNotIn(f"摘要只属于 {other}", log)
            state = json.loads(
                (self.data_dir / project / "state.json").read_text(encoding="utf-8")
            )
            self.assertEqual(len(state["rate_limits"]), 1)
            self.assertIn(project, next(iter(state["rate_limits"])))


class V03RegistrationCoverageTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())

    def tree_snapshot(self) -> list[tuple[str, bool, bytes, int]]:
        return sorted(
            (
                path.relative_to(self.tmp).as_posix(),
                path.is_dir(),
                b"" if path.is_dir() else path.read_bytes(),
                path.stat().st_mtime_ns,
            )
            for path in self.tmp.rglob("*")
        )

    def test_register_creates_empty_instruction_file_and_protocol_rules(self) -> None:
        source = self.tmp / "source-project"
        source.mkdir()
        result = an.register_project(
            "proj-1", source, data_dir=self.data_dir, now=FIXED_TIME
        )
        self.assertEqual(result["entry"]["registered_at"], FIXED_TIME.isoformat())
        self.assertIsNone(an.register_project("proj-2", data_dir=self.data_dir)["entry"]["path"])
        self.assertEqual(
            (self.data_dir / "proj-1" / "instructions.jsonl").read_bytes(), b""
        )
        self.assertTrue((self.data_dir / "proj-2" / "instructions.jsonl").is_file())

        protocol = (source / "AGENTS.md").read_text(encoding="utf-8")
        for expected in (
            an.PROTOCOL_START_MARKER,
            an.PROTOCOL_END_MARKER,
            "`proj-1`",
            "`wait_instruction`",
            "`notify`",
            "`ack_id`",
            "timeout_seconds=0",
            "后停下",
            "不要调用 `wait_instruction` 等待",
            "非阻塞领取指令正文并执行",
            "Muse 派活插件",
            "若没有收到唤醒，保持停下",
            "commit",
            "push",
            "config.json",
            "密码",
        ):
            self.assertIn(expected, protocol)
        for unexpected in (
            "续等 2 次",
            "超时后最多续等",
            "每次等待默认 20 秒",
            "等待指导",
        ):
            self.assertNotIn(unexpected, protocol)

    def test_unregistered_notify_and_wait_have_no_side_effects(self) -> None:
        with mock.patch.object(
            an.smtplib, "SMTP_SSL", side_effect=AssertionError("不应连接 SMTP")
        ):
            with self.assertRaises(an.ToolError) as caught:
                an.execute_notify(
                    valid_arguments(project="ghost"),
                    config_path=self.config_path,
                    data_dir=self.data_dir,
                )
        self.assertIn("项目未登记", str(caught.exception))
        self.assertFalse(self.data_dir.exists())
        with self.assertRaises(an.ToolError) as caught:
            an.execute_wait_instruction(
                {"project": "ghost", "timeout_seconds": 0},
                data_dir=self.data_dir,
                now=FIXED_TIME,
            )
        self.assertIn("项目未登记", str(caught.exception))
        self.assertFalse(self.data_dir.exists())

    def test_list_status_doctor_are_strictly_read_only(self) -> None:
        self.register("proj-1")
        before = self.tree_snapshot()
        rows = an.list_projects(self.data_dir, now=FIXED_TIME)
        status, had_error = an.status_projects(self.data_dir, "proj-1", now=FIXED_TIME)
        with mock.patch.object(
            an, "probe_smtp_login", side_effect=AssertionError("不应联网")
        ):
            code, report = an.run_doctor(
                config_path=self.config_path, no_network=True
            )
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["project"], "proj-1")
        self.assertEqual(rows[0]["stats"]["total"], 0)
        self.assertEqual(status, rows)
        self.assertFalse(had_error)
        self.assertEqual(code, 0, report)
        self.assertEqual(before, self.tree_snapshot())
        self.assertFalse((self.data_dir / "proj-1" / ".waiter.lock").exists())

    def run_server_with_initialize(self) -> subprocess.CompletedProcess:
        messages = [
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {},
                    "clientInfo": {"name": "unit-test", "version": "0"},
                },
            },
            {"jsonrpc": "2.0", "method": "notifications/initialized"},
            {"jsonrpc": "2.0", "id": 2, "method": "ping"},
        ]
        env = os.environ.copy()
        env[an.CONFIG_ENV] = str(self.config_path)
        env[an.DATA_DIR_ENV] = str(self.data_dir)
        env["PYTHONIOENCODING"] = "utf-8"
        return subprocess.run(
            [sys.executable, "-X", "utf8", str(PROJECT_ROOT / "agent_notify.py")],
            input="".join(json.dumps(item) + "\n" for item in messages),
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace",
            cwd=str(self.tmp), env=env, timeout=15, check=False,
        )

    def test_server_startup_backfills_legacy_and_survives_corrupt_registry(self) -> None:
        self.data_dir.mkdir()
        legacy = self.data_dir / "legacy-a"
        legacy.mkdir()
        completed = self.run_server_with_initialize()
        self.assertEqual(completed.returncode, 0, completed.stderr)
        responses = [json.loads(line) for line in completed.stdout.splitlines()]
        self.assertEqual([item["id"] for item in responses], [1, 2])
        self.assertIn("result", responses[0])
        self.assertEqual(responses[1]["result"], {})
        self.assertNotIn("[agent-notify]", completed.stdout)
        registry = json.loads(
            (self.data_dir / "projects.json").read_text(encoding="utf-8")
        )
        self.assertEqual([item["project"] for item in registry["projects"]], ["legacy-a"])
        self.assertIsNone(registry["projects"][0]["path"])
        self.assertTrue((legacy / "log.md").is_file())
        self.assertFalse((legacy / "instructions.jsonl").exists())

        corrupt_data = self.tmp / "corrupt-data"
        corrupt_data.mkdir()
        (corrupt_data / "projects.json").write_text("{broken", encoding="utf-8")
        before = (corrupt_data / "projects.json").read_bytes()
        original_data = self.data_dir
        self.data_dir = corrupt_data
        try:
            broken = self.run_server_with_initialize()
        finally:
            self.data_dir = original_data
        self.assertEqual(broken.returncode, 0, broken.stderr)
        self.assertEqual(
            [json.loads(line)["id"] for line in broken.stdout.splitlines()], [1, 2]
        )
        self.assertIn("启动补登记跳过（ToolError）", broken.stderr)
        self.assertEqual((corrupt_data / "projects.json").read_bytes(), before)


class V03InstructAndStatusCoverageTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())
        self.register("proj-1")
        self.instructions = self.data_dir / "proj-1" / "instructions.jsonl"

    def test_instruct_validation_and_4000_boundary_leave_file_unchanged(self) -> None:
        invalid_cases = [
            {"text": "   "},
            {"text": "a" * 4001},
            {"text": "x", "expires_hours": 0},
            {"text": "x", "expires_hours": 8761},
            {"text": "x", "expires_hours": True},
            {"text": "x", "expires_hours": 1.5},
            {"text": "x", "instruction_type": "bad"},
            {"text": "x", "reply_to": " "},
        ]
        for case in invalid_cases:
            with self.subTest(case=case):
                with self.assertRaises(an.ToolError):
                    an.execute_instruct(
                        "proj-1",
                        case["text"],
                        instruction_type=case.get("instruction_type", "instruction"),
                        reply_to=case.get("reply_to"),
                        expires_hours=case.get("expires_hours", 24),
                        data_dir=self.data_dir,
                        config_path=self.config_path,
                        now=FIXED_TIME,
                    )
                self.assertEqual(self.instructions.read_bytes(), b"")

        accepted = an.execute_instruct(
            "proj-1", "a" * 4000, data_dir=self.data_dir,
            config_path=self.config_path, now=FIXED_TIME,
        )
        self.assertEqual(len(json.loads(self.instructions.read_text(encoding="utf-8"))["text"]), 4000)
        self.assertEqual(accepted["type"], "instruction")
        self.assertTrue(accepted["path"].endswith("instructions.jsonl"))
        before = self.instructions.read_bytes()
        with self.assertRaises(an.ToolError):
            an.execute_instruct(
                "proj-1", "b" * 4001, data_dir=self.data_dir,
                config_path=self.config_path, now=FIXED_TIME,
            )
        self.assertEqual(self.instructions.read_bytes(), before)

    def test_instruct_retries_generated_id_collision(self) -> None:
        stamp = FIXED_TIME.strftime("%Y%m%d-%H%M%S")
        old_id = f"instr-{stamp}-aaaaaa"
        existing = {
            "id": old_id,
            "type": "instruction",
            "text": "旧指令",
            "ts": FIXED_TIME.isoformat(),
            "expires_at": (FIXED_TIME + dt.timedelta(hours=24)).isoformat(),
        }
        self.instructions.write_text(
            json.dumps(existing, ensure_ascii=False, separators=(",", ":")) + "\n",
            encoding="utf-8",
        )
        with mock.patch.object(
            an.secrets, "token_hex", side_effect=["aaaaaa", "bbbbbb"]
        ) as generator:
            result = an.execute_instruct(
                "proj-1", "新指令", data_dir=self.data_dir,
                config_path=self.config_path, now=FIXED_TIME,
            )
        self.assertEqual(result["id"], f"instr-{stamp}-bbbbbb")
        self.assertEqual(generator.call_count, 2)
        ids = [
            json.loads(line)["id"]
            for line in self.instructions.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(ids, [old_id, result["id"]])

    def test_status_counts_waiting_and_pending_with_wait_semantics(self) -> None:
        an.execute_instruct(
            "proj-1", "过期指令", instruction_type="instruction",
            data_dir=self.data_dir, config_path=self.config_path,
            now=FIXED_TIME - dt.timedelta(days=3),
        )
        an.execute_instruct(
            "proj-1", "待领取 wait_user", instruction_type="wait_user",
            data_dir=self.data_dir, config_path=self.config_path, now=FIXED_TIME,
        )
        an.execute_instruct(
            "proj-1", "待领取 stop", instruction_type="stop",
            data_dir=self.data_dir, config_path=self.config_path, now=FIXED_TIME,
        )
        before, _ = an.status_projects(self.data_dir, "proj-1", now=FIXED_TIME)
        stats = before[0]["stats"]
        self.assertEqual((stats["waiting"], stats["pending_count"], stats["total"]), (2, 0, 2))
        self.assertEqual(stats["pending_ids"], [])

        first = an.execute_wait_instruction(
            {"project": "proj-1", "timeout_seconds": 0},
            data_dir=self.data_dir, now=FIXED_TIME,
        )
        self.assertEqual(json.loads(first)["type"], "wait_user")
        middle, _ = an.status_projects(self.data_dir, "proj-1", now=FIXED_TIME)
        self.assertEqual(middle[0]["stats"]["waiting"], 1)
        self.assertEqual(middle[0]["stats"]["pending_count"], 0)
        second = an.execute_wait_instruction(
            {"project": "proj-1", "timeout_seconds": 0},
            data_dir=self.data_dir, now=FIXED_TIME,
        )
        self.assertEqual(json.loads(second)["type"], "stop")

        delivered = an.execute_instruct(
            "proj-1", "需要确认", data_dir=self.data_dir,
            config_path=self.config_path, now=FIXED_TIME,
        )
        received = json.loads(
            an.execute_wait_instruction(
                {"project": "proj-1", "timeout_seconds": 0},
                data_dir=self.data_dir, now=FIXED_TIME,
            )
        )
        self.assertEqual(received["id"], delivered["id"])
        later = an.execute_instruct(
            "proj-1", "后续待领取", instruction_type="wait_user",
            data_dir=self.data_dir, config_path=self.config_path,
            now=FIXED_TIME + dt.timedelta(minutes=1),
        )
        after, _ = an.status_projects(
            self.data_dir, "proj-1", now=FIXED_TIME + dt.timedelta(minutes=2)
        )
        stats = after[0]["stats"]
        self.assertEqual((stats["waiting"], stats["pending_count"], stats["total"]), (1, 1, 2))
        self.assertEqual(stats["pending_ids"], [delivered["id"]])
        # 再次等待并确认，pending 清空且不重复计为待领取。
        acked = json.loads(
            an.execute_wait_instruction(
                {"project": "proj-1", "timeout_seconds": 1, "ack_id": delivered["id"]},
                data_dir=self.data_dir, now=FIXED_TIME + dt.timedelta(minutes=2),
            )
        )
        self.assertEqual(acked["id"], later["id"])
        self.assertEqual(acked["type"], "wait_user")
        final, _ = an.status_projects(
            self.data_dir, "proj-1", now=FIXED_TIME + dt.timedelta(minutes=2)
        )
        self.assertEqual(final[0]["stats"]["pending_count"], 0)
        self.assertEqual(final[0]["stats"]["total"], 0)

    def test_status_recent_five_and_last_notification_from_project_log(self) -> None:
        # 使用独立的模拟连接，逐个发送六条通知。
        for index in range(6):
            moment = FIXED_TIME + dt.timedelta(minutes=index + 1)
            smtp = mock.MagicMock()
            smtp.__enter__.return_value = smtp
            smtp.__exit__.return_value = False
            smtp.send_message.return_value = {}
            with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
                an.execute_notify(
                    valid_arguments(
                        task=f"任务{index + 1}", summary=f"摘要{index + 1}",
                        project="proj-1",
                    ),
                    config_path=self.config_path, data_dir=self.data_dir,
                    sent_at=moment, now=moment,
                )
        rows, had_error = an.status_projects(
            self.data_dir, "proj-1", now=FIXED_TIME + dt.timedelta(minutes=7)
        )
        self.assertFalse(had_error)
        stats = rows[0]["stats"]
        self.assertEqual(len(stats["recent"]), 5)
        self.assertEqual(
            [item["title"] for item in stats["recent"]],
            ["通知结果", "通知", "通知结果", "通知", "通知结果"],
        )
        self.assertEqual(
            stats["last_notification"]["status"], "成功（服务器已接受）"
        )
        listed = an.list_projects(
            self.data_dir, now=FIXED_TIME + dt.timedelta(minutes=7)
        )
        self.assertEqual(listed[0]["project"], "proj-1")
        self.assertEqual(listed[0]["stats"]["recent"][0]["title"], "通知结果")
        self.assertEqual(set(listed[0]["stats"]["recent"][0]), {"time", "title", "summary"})

    def test_status_reports_active_waiter_without_creating_lock(self) -> None:
        result: dict[str, object] = {}

        def waiter() -> None:
            try:
                result["text"] = an.execute_wait_instruction(
                    {"project": "proj-1", "timeout_seconds": 1},
                    data_dir=self.data_dir, now=FIXED_TIME,
                )
            except BaseException as exc:
                result["error"] = exc

        thread = threading.Thread(target=waiter, daemon=True)
        thread.start()
        active = False
        try:
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline:
                rows, _ = an.status_projects(self.data_dir, "proj-1", now=FIXED_TIME)
                if rows[0]["stats"]["waiter_active"]:
                    active = True
                    break
                time.sleep(0.02)
        finally:
            thread.join(timeout=5)
        self.assertTrue(active)
        self.assertFalse(thread.is_alive())
        self.assertNotIn("error", result)
        self.assertEqual(json.loads(str(result["text"]))["status"], "timeout")
        rows, _ = an.status_projects(self.data_dir, "proj-1", now=FIXED_TIME)
        self.assertFalse(rows[0]["stats"]["waiter_active"])


class V03DoctorCoverageTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())
        self.register("proj-1")

    def test_doctor_python_version_below_310_fails_and_reports_reminders(self) -> None:
        VersionInfo = namedtuple(
            "version_info", "major minor micro releaselevel serial"
        )
        with mock.patch.object(
            an.sys, "version_info", VersionInfo(3, 9, 0, "final", 0)
        ):
            code, report = an.run_doctor(
                config_path=self.config_path, no_network=True
            )
        self.assertEqual(code, 1, report)
        self.assertIn("[失败] Python 版本", report)
        for marker in (
            "默认 20 秒",
            "timeout_seconds=0",
            "非阻塞领取",
            "600",
            "660000",
            "notify",
            "wait_instruction",
            "0.10.0",
        ):
            self.assertIn(marker, report)

    def test_doctor_no_network_and_failed_config_skip_smtp_without_probe(self) -> None:
        with mock.patch.object(an, "probe_smtp_login") as probe:
            code, report = an.run_doctor(
                config_path=self.config_path, no_network=True
            )
        self.assertEqual(code, 0, report)
        self.assertIn("[跳过] SMTP 登录", report)
        probe.assert_not_called()

        bad = base_config()
        bad.pop("password")
        self.write_config(bad)
        with mock.patch.object(an, "probe_smtp_login") as probe:
            code, report = an.run_doctor(
                config_path=self.config_path, no_network=False
            )
        self.assertEqual(code, 1, report)
        self.assertIn("password", report)
        self.assertIn("[跳过] SMTP 登录：配置校验失败", report)
        self.assertNotIn(SECRET_PASSWORD, report)
        probe.assert_not_called()

    def test_doctor_probe_failure_categories_and_missing_project_dir(self) -> None:
        for category, expected in (
            ("auth", "应用专用密码"),
            ("connection", "smtp_host"),
        ):
            with self.subTest(category=category):
                with mock.patch.object(
                    an, "probe_smtp_login", return_value=(category, "模拟原因")
                ) as probe:
                    code, report = an.run_doctor(
                        config_path=self.config_path, no_network=False
                    )
                self.assertEqual(code, 1, report)
                self.assertIn(expected, report)
                self.assertNotIn(SECRET_PASSWORD, report)
                probe.assert_called_once()
        (self.data_dir / "proj-1").rename(self.tmp / "moved-project")
        code, report = an.run_doctor(
            config_path=self.config_path, no_network=True
        )
        self.assertEqual(code, 1, report)
        self.assertIn("已登记项目的数据目录缺失", report)
        self.assertIn("proj-1", report)


class V03InstructCliCoverageTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())
        self.register("proj-1")
        self.instructions = self.data_dir / "proj-1" / "instructions.jsonl"

    def test_instruct_text_file_bom_and_cli_validation(self) -> None:
        text_file = self.tmp / "instruction.txt"
        text_file.write_bytes(b"\xef\xbb\xbfhello\r\nsecond line")
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = an.main(
                [
                    "instruct", "proj-1", "--text-file", str(text_file),
                    "--type", "wait_user", "--reply-to", "notif-1",
                    "--expires-hours", "1",
                ]
            )
        self.assertEqual(code, 0, stderr.getvalue())
        self.assertIn("指令已写入", stdout.getvalue())
        self.assertIn("指令 ID：instr-", stdout.getvalue())
        lines = self.instructions.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 1)
        entry = json.loads(lines[0])
        self.assertEqual(entry["text"], "hello\r\nsecond line")
        self.assertEqual(entry["type"], "wait_user")
        self.assertEqual(entry["reply_to"], "notif-1")
        expires_at = dt.datetime.fromisoformat(entry["expires_at"])
        issued_at = dt.datetime.fromisoformat(entry["ts"])
        self.assertEqual(expires_at - issued_at, dt.timedelta(hours=1))
        before = self.instructions.read_bytes()

        for invalid_text in (
            None,
            ("--text", "x", "--text-file", str(text_file)),
        ):
            with self.subTest(invalid_text=invalid_text):
                args = ["instruct", "proj-1"]
                if invalid_text is not None:
                    args.extend(invalid_text)
                stdout, stderr = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                    code = an.main(args)
                self.assertEqual(code, 2)
                self.assertEqual(stdout.getvalue(), "")
                self.assertNotIn("Traceback", stderr.getvalue())
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = an.main(["instruct", "proj-1", "--text", "x", "--expires-hours", "0"])
        self.assertEqual(code, 2)
        self.assertEqual(stdout.getvalue(), "")
        self.assertEqual(self.instructions.read_bytes(), before)

        missing = self.tmp / "missing.txt"
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = an.main(["instruct", "proj-1", "--text-file", str(missing)])
        self.assertEqual(code, 1)
        self.assertIn("文件不存在", stderr.getvalue())
        self.assertEqual(self.instructions.read_bytes(), before)


class V03WakeCoverageTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self.register("proj-1")

    def test_wake_disabled_by_default_and_config_example_is_valid(self) -> None:
        self.write_config(base_config())
        with mock.patch.object(an.subprocess, "run") as run:
            result = an.execute_instruct(
                "proj-1", "无唤醒配置", data_dir=self.data_dir,
                config_path=self.config_path, now=FIXED_TIME,
            )
        self.assertFalse(result["wake_attempted"])
        self.assertIsNone(result["wake_warning"])
        run.assert_not_called()
        example_path = PROJECT_ROOT / "config.example.json"
        example_data = json.loads(example_path.read_text(encoding="utf-8"))
        self.assertIsInstance(example_data, dict)
        self.assertEqual(example_data["wake_command"], [])
        self.assertIsNone(an.load_config(example_path).get("wake_command"))

    def test_invalid_wake_shapes_are_skipped_without_execution(self) -> None:
        invalid_values: list[object] = [
            "python -c print(1)",
            [123],
            [""],
            ["python"] + ["arg"] * 32,
            ["python", "x" * 1001],
        ]
        for invalid in invalid_values:
            with self.subTest(invalid=invalid):
                data = base_config()
                data["wake_command"] = invalid
                self.write_config(data)
                with self.assertRaises(an.ConfigError) as caught:
                    an.load_config(self.config_path)
                self.assertIn("wake_command", str(caught.exception))
                stdout, stderr = io.StringIO(), io.StringIO()
                with mock.patch.object(an.subprocess, "run") as run:
                    with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                        result = an.execute_instruct(
                            "proj-1", f"无效配置-{type(invalid).__name__}",
                            data_dir=self.data_dir, config_path=self.config_path,
                            now=FIXED_TIME,
                        )
                run.assert_not_called()
                self.assertEqual(stdout.getvalue(), "")
                self.assertFalse(result["wake_attempted"])
                self.assertIn("wake_command", result["wake_warning"])
                self.assertIn("wake_command", stderr.getvalue())
        self.assertIn("无效配置", (self.data_dir / "proj-1" / "instructions.jsonl").read_text(encoding="utf-8"))

    def test_wake_runs_once_without_shell_or_instruction_content(self) -> None:
        data = base_config()
        data["wake_command"] = [sys.executable, "-c", "raise SystemExit(0)"]
        self.write_config(data)
        completed = subprocess.CompletedProcess(["wake"], 0)
        with mock.patch.object(an.subprocess, "run", return_value=completed) as run:
            result = an.execute_instruct(
                "proj-1", "SECRET-INSTRUCTION-BODY", data_dir=self.data_dir,
                config_path=self.config_path, now=FIXED_TIME,
            )
        self.assertTrue(result["wake_attempted"])
        self.assertIsNone(result["wake_warning"])
        run.assert_called_once()
        called_args, called_kwargs = run.call_args
        self.assertEqual(called_args[0], data["wake_command"])
        self.assertNotIn("SECRET-INSTRUCTION-BODY", " ".join(map(str, called_args[0])))
        self.assertFalse(called_kwargs["shell"])
        self.assertEqual(called_kwargs["timeout"], 15)
        self.assertIs(called_kwargs["stdout"], subprocess.DEVNULL)
        self.assertIs(called_kwargs["stderr"], subprocess.DEVNULL)

    def test_wake_not_called_when_validation_or_registration_fails(self) -> None:
        data = base_config()
        data["wake_command"] = [sys.executable, "-c", "raise SystemExit(0)"]
        self.write_config(data)
        with mock.patch.object(an.subprocess, "run") as run:
            with self.assertRaises(an.ToolError):
                an.execute_instruct(
                    "proj-1", "  ", data_dir=self.data_dir,
                    config_path=self.config_path, now=FIXED_TIME,
                )
            with self.assertRaises(an.ToolError):
                an.execute_instruct(
                    "ghost", "未登记", data_dir=self.data_dir,
                    config_path=self.config_path, now=FIXED_TIME,
                )
        run.assert_not_called()


SETUP_PROBE_SUCCESS = object()


class V031SetupTests(TemporaryProjectMixin):
    def setUp(self) -> None:
        super().setUp()
        self._setup_config_env = mock.patch.dict(
            os.environ, {an.CONFIG_ENV: str(self.config_path)}
        )
        self._setup_config_env.start()
        self.addCleanup(self._setup_config_env.stop)

    def invoke_setup(
        self,
        inputs: list[str],
        passwords: list[str],
        *,
        probe_result: object = SETUP_PROBE_SUCCESS,
        config_path: Path | None = None,
        use_main: bool = False,
    ) -> tuple[int, str, str, mock.Mock, mock.Mock, mock.Mock]:
        probe_value = None if probe_result is SETUP_PROBE_SUCCESS else probe_result
        stdout, stderr = io.StringIO(), io.StringIO()
        fake_stdin = mock.Mock()
        fake_stdin.isatty.return_value = True
        with (
            mock.patch.object(an.sys, "stdin", fake_stdin),
            mock.patch("builtins.input", side_effect=list(inputs)) as input_mock,
            mock.patch.object(
                an.getpass, "getpass", side_effect=list(passwords)
            ) as password_mock,
            mock.patch.object(
                an, "probe_smtp_login", return_value=probe_value
            ) as probe_mock,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            if use_main:
                code = an.main(["setup"])
                report = ""
            else:
                code, report = an.run_setup(
                    config_path=config_path or self.config_path
                )
        text = stdout.getvalue()
        if report:
            if text and not text.endswith("\n"):
                text += "\n"
            text += report
        return code, text, stderr.getvalue(), input_mock, password_mock, probe_mock

    def test_setup_main_writes_defaults_prompts_hidden_and_probes_smtp(self) -> None:
        code, stdout, stderr, input_mock, password_mock, probe_mock = self.invoke_setup(
            [
                "alice@example.com",
                "one@example.com, two@example.com",
                "",
                "",
                "",
                "",
            ],
            [SECRET_PASSWORD],
            use_main=True,
        )
        self.assertEqual(code, 0, stdout + stderr)
        self.assertEqual(stderr, "")
        self.assertIn("配置已写入", stdout)
        self.assertIn("SMTP 登录测试：通过", stdout)
        self.assertIn("只登录后退出，未发送邮件", stdout)
        self.assertNotIn(SECRET_PASSWORD, stdout + stderr)
        self.assertEqual(input_mock.call_count, 6)
        password_mock.assert_called_once()
        probe_mock.assert_called_once()
        self.assertEqual(
            json.loads(self.config_path.read_text(encoding="utf-8")),
            {
                "channel": "email",
                "smtp_host": "smtp.gmail.com",
                "smtp_port": 465,
                "smtp_security": "ssl",
                "username": "alice@example.com",
                "password": SECRET_PASSWORD,
                "from": "alice@example.com",
                "to": ["one@example.com", "two@example.com"],
                "data_dir": "~/agent-notify-data",
                "wake_command": [],
            },
        )
        self.assertEqual(
            probe_mock.call_args.args[0]["password"], SECRET_PASSWORD
        )
        self.assertFalse((self.tmp / "notify-failures.log").exists())
        self.assertEqual(list(self.tmp.glob(".config.json.*.tmp")), [])
        if os.name != "nt":
            self.assertEqual(self.config_path.stat().st_mode & 0o077, 0)

    def test_setup_allows_custom_smtp_recipients_and_data_dir(self) -> None:
        data_dir = str(self.tmp / "custom-data")
        code, stdout, stderr, _, _, probe_mock = self.invoke_setup(
            [
                "sender@example.com",
                "first@example.com, second@example.com",
                data_dir,
                "smtp.example.com",
                "587",
                "STARTTLS",
            ],
            ["custom-app-password-SECRET"],
        )
        self.assertEqual(code, 0, stdout + stderr)
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["smtp_host"], "smtp.example.com")
        self.assertEqual(saved["smtp_port"], 587)
        self.assertEqual(saved["smtp_security"], "starttls")
        self.assertEqual(saved["to"], ["first@example.com", "second@example.com"])
        self.assertEqual(saved["data_dir"], data_dir)
        self.assertEqual(saved["username"], "sender@example.com")
        self.assertEqual(saved["from"], "sender@example.com")
        self.assertEqual(saved["password"], "custom-app-password-SECRET")
        probe_mock.assert_called_once()

    def test_setup_existing_config_decline_never_modifies_or_prompts_for_password(self) -> None:
        for answer in ("n", "", "no"):
            with self.subTest(answer=answer):
                self.write_config(base_config())
                before = self.config_path.read_bytes()
                code, stdout, stderr, input_mock, password_mock, probe_mock = (
                    self.invoke_setup([answer], [])
                )
                self.assertEqual(code, 0, stdout + stderr)
                self.assertIn("未覆盖", stdout)
                self.assertEqual(self.config_path.read_bytes(), before)
                self.assertEqual(input_mock.call_count, 1)
                password_mock.assert_not_called()
                probe_mock.assert_not_called()
                self.assertEqual(list(self.tmp.glob(".config.json.*.tmp")), [])

    def test_setup_overwrite_requires_yes_and_creates_no_password_backup(self) -> None:
        old = base_config()
        old["password"] = SECRET_PASSWORD
        self.write_config(old)
        new_password = "new-app-password-SECRET-123"
        code, stdout, stderr, _, _, _ = self.invoke_setup(
            [
                "yes",
                "new@example.com",
                "recipient@example.com",
                "",
                "",
                "587",
                "starttls",
            ],
            [new_password],
        )
        self.assertEqual(code, 0, stdout + stderr)
        self.assertNotIn(SECRET_PASSWORD, stdout + stderr)
        self.assertNotIn(new_password, stdout + stderr)
        saved_text = self.config_path.read_text(encoding="utf-8")
        saved = json.loads(saved_text)
        self.assertEqual(saved["username"], "new@example.com")
        self.assertEqual(saved["password"], new_password)
        self.assertEqual(saved["smtp_host"], "smtp.gmail.com")
        self.assertEqual(saved["smtp_port"], 587)
        self.assertEqual(saved["smtp_security"], "starttls")
        self.assertNotIn(SECRET_PASSWORD, saved_text)
        self.assertEqual(sorted(path.name for path in self.tmp.iterdir()), ["config.json"])

    def test_setup_reprompts_invalid_fields_until_valid(self) -> None:
        inputs = [
            "bad",
            "still-bad@",
            "valid@example.com",
            "no-at",
            "a@b.com,",
            "a@b.com, c@d.com",
            "",
            "bad host",
            "smtp.example.com",
            "0",
            "65536",
            "abc",
            "587",
            "tls",
            "starttls",
        ]
        code, stdout, stderr, input_mock, password_mock, _ = self.invoke_setup(
            inputs, ["", "   ", SECRET_PASSWORD]
        )
        self.assertEqual(code, 0, stdout + stderr)
        self.assertEqual(input_mock.call_count, 15)
        self.assertEqual(password_mock.call_count, 3)
        self.assertIn("发信邮箱格式无效", stdout)
        self.assertIn("应用专用密码不能为空", stdout)
        self.assertIn("收件人邮箱格式无效", stdout)
        self.assertIn("SMTP 主机不能为空", stdout)
        self.assertIn("SMTP 端口必须是", stdout)
        self.assertIn("SMTP 安全模式必须是", stdout)
        self.assertNotIn(SECRET_PASSWORD, stdout + stderr)
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["smtp_host"], "smtp.example.com")
        self.assertEqual(saved["smtp_port"], 587)
        self.assertEqual(saved["smtp_security"], "starttls")
        self.assertEqual(saved["to"], ["a@b.com", "c@d.com"])

    def test_setup_refuses_noninteractive_password_input_without_echo_or_write(self) -> None:
        stdout, stderr = io.StringIO(), io.StringIO()
        fake_stdin = mock.Mock()
        fake_stdin.isatty.return_value = False
        with (
            mock.patch.object(an.sys, "stdin", fake_stdin),
            mock.patch("builtins.input") as input_mock,
            mock.patch.object(an.getpass, "getpass") as password_mock,
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            with self.assertRaises(an.ToolError) as caught:
                an.run_setup(config_path=self.config_path)
        message = str(caught.exception)
        self.assertIn("不是交互式终端", message)
        self.assertIn("配置未写入", message)
        input_mock.assert_not_called()
        password_mock.assert_not_called()
        self.assertFalse(self.config_path.exists())
        self.assertEqual(stdout.getvalue(), "")
        self.assertNotIn(SECRET_PASSWORD, stdout.getvalue() + stderr.getvalue())

    def test_setup_auth_failure_keeps_config_redacts_secrets_and_hints_2fa(self) -> None:
        raw_detail = (
            f"login failed password={SECRET_PASSWORD} user={SECRET_USERNAME} "
            "Authentication failed"
        )
        code, stdout, stderr, _, _, _ = self.invoke_setup(
            [
                SECRET_USERNAME,
                "recipient@example.com",
                "",
                "",
                "",
                "",
            ],
            [SECRET_PASSWORD],
            probe_result=("auth", raw_detail),
        )
        self.assertEqual(code, 1, stdout + stderr)
        self.assertIn("配置已保留", stdout)
        self.assertIn("认证失败", stdout)
        self.assertIn("应用专用密码", stdout)
        self.assertIn("两步验证", stdout)
        self.assertNotIn(SECRET_PASSWORD, stdout + stderr)
        self.assertNotIn(SECRET_USERNAME, stdout + stderr)
        self.assertTrue(self.config_path.is_file())
        saved = json.loads(self.config_path.read_text(encoding="utf-8"))
        self.assertEqual(saved["password"], SECRET_PASSWORD)
        self.assertFalse((self.tmp / "notify-failures.log").exists())

    def test_setup_connection_failure_keeps_config_and_reports_connection_hint(self) -> None:
        config_path = self.tmp / "connection-config.json"
        code, stdout, stderr, _, _, _ = self.invoke_setup(
            [
                "sender@example.com",
                "recipient@example.com",
                "",
                "smtp.example.com",
                "2525",
                "ssl",
            ],
            [SECRET_PASSWORD],
            probe_result=("connection", "timed out"),
            config_path=config_path,
        )
        self.assertEqual(code, 1, stdout + stderr)
        self.assertIn("配置已保留", stdout)
        self.assertIn("连接或登录失败", stdout)
        self.assertIn("两步验证", stdout)
        self.assertEqual(
            json.loads(config_path.read_text(encoding="utf-8"))["smtp_port"], 2525
        )

    def test_setup_atomic_write_failure_keeps_old_config_and_cleans_temp(self) -> None:
        old = base_config()
        old["password"] = SECRET_PASSWORD
        self.write_config(old)
        before = self.config_path.read_bytes()
        new_password = "new-password-must-not-leak-SECRET"
        with mock.patch.object(
            an.os, "replace", side_effect=OSError(28, "No space left on device")
        ):
            with self.assertRaises(an.ToolError) as caught:
                self.invoke_setup(
                    [
                        "y",
                        "new@example.com",
                        "recipient@example.com",
                        "",
                        "",
                        "",
                        "",
                    ],
                    [new_password],
                )
        message = str(caught.exception)
        self.assertIn("无法写入配置文件", message)
        self.assertNotIn(new_password, message)
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(list(self.tmp.glob(".config.json.*.tmp")), [])

    def test_setup_interrupt_during_atomic_write_cleans_temp_and_keeps_old_config(
        self,
    ) -> None:
        old = base_config()
        old["password"] = SECRET_PASSWORD
        self.write_config(old)
        before = self.config_path.read_bytes()
        new_password = "new-password-must-not-leak-SECRET"
        with mock.patch.object(an.os, "replace", side_effect=KeyboardInterrupt()):
            with self.assertRaises(KeyboardInterrupt):
                self.invoke_setup(
                    [
                        "y",
                        "new@example.com",
                        "recipient@example.com",
                        "",
                        "",
                        "",
                        "",
                    ],
                    [new_password],
                )
        self.assertEqual(self.config_path.read_bytes(), before)
        self.assertEqual(list(self.tmp.glob(".config.json.*.tmp")), [])

    def test_setup_ignores_permission_tightening_errors(self) -> None:
        with mock.patch.object(
            an.os, "chmod", side_effect=OSError("chmod not supported")
        ):
            code, stdout, stderr, _, _, _ = self.invoke_setup(
                [
                    "sender@example.com",
                    "recipient@example.com",
                    "",
                    "",
                    "",
                    "",
                ],
                [SECRET_PASSWORD],
            )
        self.assertEqual(code, 0, stdout + stderr)
        self.assertTrue(self.config_path.is_file())
        self.assertIn("SMTP 登录测试：通过", stdout)


class TestMailTests(TemporaryProjectMixin, FakeSMTPMixin):
    """test-mail：真实发送一封测试邮件，但不写任何状态、日志或限流记录。"""

    def setUp(self) -> None:
        super().setUp()
        self.write_config(base_config())

    def test_execute_test_mail_sends_once_without_writing_state_logs_or_limits(self) -> None:
        smtp = self.make_smtp_mock()
        before = sorted(p.name for p in self.tmp.iterdir())
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            text = an.execute_test_mail(config_path=self.config_path, sent_at=FIXED_TIME)
        self.assertIn("测试邮件已发送", text)
        self.assertIn(SECRET_TO[0], text)
        self.assertIn(SECRET_TO[1], text)
        self.assertIn("[question] Agent Notify 邮箱配置测试", text)
        self.assertNotIn(SECRET_PASSWORD, text)
        self.assertNotIn(SECRET_USERNAME, text)
        smtp.send_message.assert_called_once()
        message = self.extract_message(smtp)
        self.assertEqual(message["Subject"], "[question] Agent Notify 邮箱配置测试")
        self.assertEqual(message["From"], SECRET_FROM)
        body = message.get_body(preferencelist=("plain",)).get_content()
        self.assertIn("这是一封来自 Agent Notify 的测试邮件", body)
        self.assertFalse(self.data_dir.exists())
        self.assertEqual(sorted(p.name for p in self.tmp.iterdir()), before)
        self.assertFalse((self.tmp / "notify-failures.log").exists())

    def test_execute_test_mail_failure_redacts_secrets_and_writes_no_failure_log(self) -> None:
        smtp = self.make_smtp_mock()
        smtp.login.side_effect = smtplib.SMTPAuthenticationError(
            535, f"bad credentials {SECRET_PASSWORD} {SECRET_USERNAME}".encode()
        )
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ToolError) as caught:
                an.execute_test_mail(config_path=self.config_path, sent_at=FIXED_TIME)
        text = str(caught.exception)
        self.assertIn("测试发信失败", text)
        self.assertNotIn(SECRET_PASSWORD, text)
        self.assertNotIn(SECRET_USERNAME, text)
        self.assertNotIn("Traceback", text)
        self.assertFalse((self.tmp / "notify-failures.log").exists())
        self.assertFalse(self.data_dir.exists())

    def test_execute_test_mail_config_error_does_not_send(self) -> None:
        bad = base_config()
        bad["password"] = ""
        self.write_config(bad)
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with self.assertRaises(an.ToolError) as caught:
                an.execute_test_mail(config_path=self.config_path, sent_at=FIXED_TIME)
        self.assertIn("配置错误", str(caught.exception))
        smtp.send_message.assert_not_called()

    def test_cli_test_mail_uses_config_env_and_prints_result_without_password(self) -> None:
        os.environ[an.CONFIG_ENV] = str(self.config_path)
        stdout, stderr = io.StringIO(), io.StringIO()
        smtp = self.make_smtp_mock()
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = an.main(["test-mail"])
        self.assertEqual(code, 0, stdout.getvalue() + stderr.getvalue())
        self.assertIn("测试邮件已发送", stdout.getvalue())
        self.assertNotIn(SECRET_PASSWORD, stdout.getvalue() + stderr.getvalue())
        self.assertEqual(smtp.send_message.call_count, 1)

    def test_cli_test_mail_missing_config_exits_1_with_config_error(self) -> None:
        os.environ[an.CONFIG_ENV] = str(self.tmp / "missing-config.json")
        stdout, stderr = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
            code = an.main(["test-mail"])
        self.assertEqual(code, 1)
        self.assertIn("配置错误", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertNotIn("内部错误", stderr.getvalue())
        self.assertNotIn(SECRET_PASSWORD, stdout.getvalue() + stderr.getvalue())

    def test_cli_test_mail_send_failure_exits_1_without_traceback_or_secret(self) -> None:
        os.environ[an.CONFIG_ENV] = str(self.config_path)
        stdout, stderr = io.StringIO(), io.StringIO()
        smtp = self.make_smtp_mock()
        smtp.send_message.side_effect = TimeoutError(
            f"timed out using {SECRET_PASSWORD} {SECRET_USERNAME} {SECRET_HOST}"
        )
        with mock.patch.object(an.smtplib, "SMTP_SSL", return_value=smtp):
            with contextlib.redirect_stdout(stdout), contextlib.redirect_stderr(stderr):
                code = an.main(["test-mail"])
        self.assertEqual(code, 1)
        self.assertIn("测试发信失败", stderr.getvalue())
        self.assertNotIn("Traceback", stderr.getvalue())
        self.assertNotIn(SECRET_PASSWORD, stdout.getvalue() + stderr.getvalue())
        self.assertNotIn(SECRET_USERNAME, stdout.getvalue() + stderr.getvalue())


class MigrateDshPluginTests(unittest.TestCase):
    SESSION_SENTINEL = "session-sentinel-do-not-print-1234"

    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.dsh_home = self.tmp / "dsh-home"
        self.profile_dir = self.dsh_home / "profiles" / "desktop"
        self.profile_dir.mkdir(parents=True)
        self.data_dir = self.tmp / "data"
        self.package_path = self.profile_dir / "package.json"
        self.patch_path = self.profile_dir / "cordis.patch.yml"
        self.old_plugin_dir = self.tmp / "agent-notify" / "dsh-agent-notify"
        self.old_plugin_dir.mkdir(parents=True)
        self.new_plugin_dir = self.tmp / "agent-notify" / "dsh-muse-dispatch"
        self.new_plugin_dir.mkdir(parents=True)
        self.plugin_link = "link:" + self.old_plugin_dir.as_posix()
        self.package_data = {
            "name": "dsh-profile-desktop",
            "private": True,
            "dependencies": {
                "dsh-agent-notify": self.plugin_link,
                "other-plugin": "link:" + (self.tmp / "other-plugin").as_posix(),
            },
            "dsh": {"profile": {"bundles": ["dsh-base", "dsh-agent-notify"]}},
        }
        self.write_package()
        self.patch_lines = [
            "# DSH profile patch",
            "- id: other-plugin",
            "  name: 'other-plugin'",
            "  config:",
            "    enabled: true",
            "- id: agent-notify-wake",
            "  name: 'dsh-agent-notify'",
            "  config:",
            "    enabled: true",
            "    dataDir: '" + self.data_dir.as_posix() + "'",
            "    projects:",
            "      agent-notify:",
            "        sessionId: '" + self.SESSION_SENTINEL + "'",
            "",
        ]
        self.write_patch(self.patch_lines)
        self.old_wake = self.data_dir / ".dsh-agent-notify" / "wake-state.json"
        self.old_wake.parent.mkdir(parents=True)
        self.old_wake.write_text('{"version":1,"projects":{}}\n', encoding="utf-8")

    def write_package(self, trailing_newline: bool = True) -> None:
        text = json.dumps(self.package_data, ensure_ascii=False, indent=2)
        if trailing_newline:
            text += "\n"
        self.package_path.write_text(text, encoding="utf-8")

    def write_patch(self, lines: list[str]) -> None:
        self.patch_path.write_text("\n".join(lines), encoding="utf-8")

    def test_plan_package_json_migration_renames_dependency_and_bundle(self) -> None:
        migrated, changes = an._plan_package_json_migration(self.package_data)
        deps = migrated["dependencies"]
        self.assertNotIn("dsh-agent-notify", deps)
        self.assertEqual(
            deps["dsh-muse-dispatch"], "link:" + self.new_plugin_dir.as_posix()
        )
        self.assertIn("other-plugin", deps)
        self.assertEqual(
            migrated["dsh"]["profile"]["bundles"], ["dsh-base", "dsh-muse-dispatch"]
        )
        self.assertEqual(
            self.package_data["dependencies"]["dsh-agent-notify"], self.plugin_link
        )
        self.assertEqual(len(changes), 2)

    def test_plan_package_json_migration_keeps_link_target_when_new_dir_missing(self) -> None:
        missing = self.tmp / "nope" / "dsh-agent-notify"
        migrated, _ = an._plan_package_json_migration(
            {
                "dependencies": {"dsh-agent-notify": "link:" + missing.as_posix()},
                "dsh": {"profile": {"bundles": ["dsh-agent-notify"]}},
            }
        )
        self.assertEqual(
            migrated["dependencies"]["dsh-muse-dispatch"], "link:" + missing.as_posix()
        )

    def test_plan_package_json_migration_handles_existing_new_key(self) -> None:
        same = {
            "dependencies": {
                "dsh-agent-notify": self.plugin_link,
                "dsh-muse-dispatch": "link:" + self.new_plugin_dir.as_posix(),
            },
            "dsh": {"profile": {"bundles": ["dsh-muse-dispatch", "dsh-agent-notify"]}},
        }
        migrated, _ = an._plan_package_json_migration(same)
        self.assertEqual(
            migrated["dependencies"],
            {"dsh-muse-dispatch": "link:" + self.new_plugin_dir.as_posix()},
        )
        self.assertEqual(
            migrated["dsh"]["profile"]["bundles"], ["dsh-muse-dispatch"]
        )
        conflict = {
            "dependencies": {
                "dsh-agent-notify": self.plugin_link,
                "dsh-muse-dispatch": "0.7.0",
            }
        }
        with self.assertRaises(an.ToolError):
            an._plan_package_json_migration(conflict)

    def test_plan_patch_migration_rewrites_old_override_and_preserves_config(self) -> None:
        lines = list(self.patch_lines)
        new_lines, changes, data_dir = an._plan_patch_migration(lines)
        self.assertEqual(data_dir, self.data_dir.as_posix())
        text = "\n".join(new_lines)
        self.assertIn("- id: muse-dispatch", text)
        self.assertIn("  name: 'dsh-muse-dispatch'", text)
        self.assertNotIn("agent-notify-wake", text)
        self.assertNotIn("dsh-agent-notify", text)
        self.assertEqual(len(changes), 2)
        old_start = lines.index("- id: agent-notify-wake")
        old_config = lines[old_start + 3 : old_start + 8]
        new_start = new_lines.index("- id: muse-dispatch")
        self.assertEqual(new_lines[new_start + 3 : new_start + 8], old_config)
        self.assertEqual(new_lines[:old_start], lines[:old_start])
        self.assertEqual(len(new_lines), len(lines))

    def test_plan_patch_migration_merges_into_existing_new_override(self) -> None:
        default_new = [
            "- id: muse-dispatch",
            "  name: 'dsh-muse-dispatch'",
            "  config:",
            "    enabled: false",
            "    dataDir: ''",
            "    projects: {}",
        ]
        lines = self.patch_lines[:-1] + default_new + [""]
        new_lines, changes, data_dir = an._plan_patch_migration(lines)
        text = "\n".join(new_lines)
        self.assertEqual(text.count("- id: muse-dispatch"), 1)
        self.assertNotIn("agent-notify-wake", text)
        self.assertNotIn("    projects: {}", text)
        self.assertIn("        sessionId: '" + self.SESSION_SENTINEL + "'", text)
        old_start = lines.index("- id: agent-notify-wake")
        old_config = lines[old_start + 3 : old_start + 8]
        new_start = new_lines.index("- id: muse-dispatch")
        self.assertEqual(new_lines[new_start + 3 : new_start + 8], old_config)
        self.assertEqual(data_dir, self.data_dir.as_posix())
        self.assertEqual(len(changes), 1)
        # 新条目在旧条目之前时同样合并到新条目并删旧。
        reordered = default_new + self.patch_lines[5:-1] + [""]
        merged, _, _ = an._plan_patch_migration(reordered)
        merged_text = "\n".join(merged)
        self.assertEqual(merged_text.count("- id: muse-dispatch"), 1)
        self.assertNotIn("agent-notify-wake", merged_text)
        self.assertIn("    enabled: true", merged_text)
        self.assertNotIn("    enabled: false", merged_text)

    def test_plan_patch_migration_aborts_on_insert_with_plugin_row_id(self) -> None:
        insert = [
            "- insert:",
            "    - id: agent-notify-wake",
            "      name: 'dsh-agent-notify'",
        ]
        lines = self.patch_lines[:-1] + insert + [""]
        with self.assertRaises(an.ToolError) as ctx:
            an._plan_patch_migration(lines)
        self.assertIn("insert", str(ctx.exception))
        self.assertIn("agent-notify-wake", str(ctx.exception))
        # 同一列表里用新行 id 手写 insert 也要中止。
        insert_new = [
            "- insert:",
            "    - id: muse-dispatch",
            "      name: 'dsh-muse-dispatch'",
        ]
        with self.assertRaises(an.ToolError):
            an._plan_patch_migration(self.patch_lines[:-1] + insert_new + [""])

    def test_plan_patch_migration_rejects_mismatched_or_duplicate_override(self) -> None:
        mismatch = list(self.patch_lines)
        mismatch[6] = "  name: 'some-other-plugin'"
        with self.assertRaises(an.ToolError):
            an._plan_patch_migration(mismatch)
        duplicated = self.patch_lines[:-1] + self.patch_lines[5:-1] + [""]
        with self.assertRaises(an.ToolError):
            an._plan_patch_migration(duplicated)

    def test_run_migrate_dsh_plugin_dry_run_then_apply_then_idempotent(self) -> None:
        package_before = self.package_path.read_text(encoding="utf-8")
        patch_before = self.patch_path.read_text(encoding="utf-8")
        code, report = an.run_migrate_dsh_plugin(
            dsh_home=str(self.dsh_home), apply=False
        )
        self.assertEqual(code, 0)
        self.assertIn("预演", report)
        self.assertIn("dsh-agent-notify → dsh-muse-dispatch", report)
        self.assertNotIn(self.SESSION_SENTINEL, report)
        self.assertEqual(self.package_path.read_text(encoding="utf-8"), package_before)
        self.assertEqual(self.patch_path.read_text(encoding="utf-8"), patch_before)
        self.assertFalse((self.data_dir / ".dsh-muse-dispatch").exists())
        self.assertEqual(list(self.profile_dir.glob("*.bak-*")), [])
        code, report = an.run_migrate_dsh_plugin(
            dsh_home=str(self.dsh_home), apply=True
        )
        self.assertEqual(code, 0)
        self.assertIn("已备份", report)
        self.assertNotIn(self.SESSION_SENTINEL, report)
        migrated_package = json.loads(self.package_path.read_text(encoding="utf-8"))
        self.assertIn("dsh-muse-dispatch", migrated_package["dependencies"])
        self.assertNotIn("dsh-agent-notify", migrated_package["dependencies"])
        self.assertEqual(
            migrated_package["dsh"]["profile"]["bundles"],
            ["dsh-base", "dsh-muse-dispatch"],
        )
        migrated_patch = self.patch_path.read_text(encoding="utf-8")
        self.assertIn("- id: muse-dispatch", migrated_patch)
        self.assertIn("  name: 'dsh-muse-dispatch'", migrated_patch)
        self.assertNotIn("agent-notify-wake", migrated_patch)
        self.assertIn("    dataDir: '" + self.data_dir.as_posix() + "'", migrated_patch)
        self.assertIn(
            "        sessionId: '" + self.SESSION_SENTINEL + "'", migrated_patch
        )
        package_backups = list(self.profile_dir.glob("package.json.bak-*"))
        patch_backups = list(self.profile_dir.glob("cordis.patch.yml.bak-*"))
        self.assertEqual(len(package_backups), 1)
        self.assertEqual(len(patch_backups), 1)
        self.assertEqual(package_backups[0].read_text(encoding="utf-8"), package_before)
        self.assertEqual(patch_backups[0].read_text(encoding="utf-8"), patch_before)
        new_wake = self.data_dir / ".dsh-muse-dispatch" / "wake-state.json"
        self.assertTrue(new_wake.is_file())
        self.assertEqual(new_wake.read_bytes(), self.old_wake.read_bytes())
        self.assertTrue(self.old_wake.is_file())
        # 幂等：再次运行不再改动，也不再新增备份。
        package_after = self.package_path.read_text(encoding="utf-8")
        patch_after = self.patch_path.read_text(encoding="utf-8")
        code, report = an.run_migrate_dsh_plugin(
            dsh_home=str(self.dsh_home), apply=True
        )
        self.assertEqual(code, 0)
        self.assertIn("没有需要迁移的改动", report)
        self.assertEqual(self.package_path.read_text(encoding="utf-8"), package_after)
        self.assertEqual(self.patch_path.read_text(encoding="utf-8"), patch_after)
        self.assertEqual(len(list(self.profile_dir.glob("*.bak-*"))), 2)

    def test_run_migrate_preserves_crlf_and_utf8_bom(self) -> None:
        package_text = (
            json.dumps(self.package_data, ensure_ascii=False, indent=2).replace(
                "\n", "\r\n"
            )
            + "\r\n"
        )
        self.package_path.write_bytes(b"\xef\xbb\xbf" + package_text.encode("utf-8"))
        patch_text = "\r\n".join(self.patch_lines)
        self.patch_path.write_bytes(b"\xef\xbb\xbf" + patch_text.encode("utf-8"))
        code, report = an.run_migrate_dsh_plugin(
            dsh_home=str(self.dsh_home), apply=True
        )
        self.assertEqual(code, 0, report)
        raw_package = self.package_path.read_bytes()
        self.assertTrue(raw_package.startswith(b"\xef\xbb\xbf"))
        self.assertIn(b"\r\n", raw_package)
        self.assertNotIn(b"\n", raw_package.replace(b"\r\n", b""))
        raw_patch = self.patch_path.read_bytes()
        self.assertTrue(raw_patch.startswith(b"\xef\xbb\xbf"))
        self.assertIn("- id: muse-dispatch".encode("utf-8"), raw_patch)
        self.assertNotIn(b"\n", raw_patch[3:].replace(b"\r\n", b""))

    def test_run_migrate_rejects_home_patch_mentioning_plugin(self) -> None:
        home_patch = self.dsh_home / "cordis.patch.yml"
        home_patch.write_text(
            "- id: agent-notify-wake\n  name: 'dsh-agent-notify'\n",
            encoding="utf-8",
        )
        with self.assertRaises(an.ToolError) as ctx:
            an.run_migrate_dsh_plugin(dsh_home=str(self.dsh_home), apply=False)
        self.assertIn("home patch", str(ctx.exception))
        self.assertEqual(
            self.package_path.read_text(encoding="utf-8"),
            json.dumps(self.package_data, ensure_ascii=False, indent=2) + "\n",
        )

    def test_run_migrate_skips_wake_state_when_new_file_differs(self) -> None:
        target = self.data_dir / ".dsh-muse-dispatch" / "wake-state.json"
        target.parent.mkdir(parents=True)
        target.write_text('{"version":1,"projects":{"other":{}}}\n', encoding="utf-8")
        before = target.read_bytes()
        code, report = an.run_migrate_dsh_plugin(
            dsh_home=str(self.dsh_home), apply=True
        )
        self.assertEqual(code, 0)
        self.assertIn("跳过复制", report)
        self.assertEqual(target.read_bytes(), before)
        self.assertTrue(self.old_wake.is_file())

    def test_run_migrate_missing_profile_raises_tool_error(self) -> None:
        with self.assertRaises(an.ToolError):
            an.run_migrate_dsh_plugin(dsh_home=str(self.tmp / "no-such-home"))

    def test_cli_parser_migrate_defaults_to_dry_run(self) -> None:
        parser = an.build_cli_parser()
        parsed = parser.parse_args(["migrate-dsh-plugin"])
        self.assertIsNone(parsed.profile)
        self.assertIsNone(parsed.dsh_home)
        self.assertFalse(parsed.apply)
        explicit = parser.parse_args(
            ["migrate-dsh-plugin", "--profile", "p1", "--dsh-home", "H", "--apply"]
        )
        self.assertEqual(explicit.profile, "p1")
        self.assertEqual(explicit.dsh_home, "H")
        self.assertTrue(explicit.apply)

    def test_cli_migrate_dsh_plugin_dry_run_without_config_file(self) -> None:
        env = os.environ.copy()
        env[an.CONFIG_ENV] = str(self.tmp / "missing-config.json")
        env[an.DATA_DIR_ENV] = str(self.tmp / "unused-data")
        env["PYTHONIOENCODING"] = "utf-8"
        package_before = self.package_path.read_text(encoding="utf-8")
        completed = subprocess.run(
            [
                sys.executable,
                "-X",
                "utf8",
                str(PROJECT_ROOT / "agent_notify.py"),
                "migrate-dsh-plugin",
                "--dsh-home",
                str(self.dsh_home),
                "--profile",
                "desktop",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            cwd=str(self.tmp),
            env=env,
            timeout=15,
            check=False,
        )
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertIn("预演", completed.stdout)
        self.assertNotIn(self.SESSION_SENTINEL, completed.stdout + completed.stderr)
        self.assertEqual(self.package_path.read_text(encoding="utf-8"), package_before)
        self.assertFalse((self.data_dir / ".dsh-muse-dispatch").exists())


if __name__ == "__main__":
    unittest.main()
