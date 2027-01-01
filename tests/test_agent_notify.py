"""Agent Notify v0.2.0 的单元测试与协议集成测试。

全部使用模拟 SMTP 和临时目录，不读取用户本地配置、不发送真实邮件。
运行方式（项目根目录）：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import copy
import datetime as dt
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
            os.environ, {an.DATA_DIR_ENV: str(self.data_dir)}
        )
        self._data_env.start()
        self.addCleanup(self._data_env.stop)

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
        self.assertEqual(an.__version__, "0.2.0")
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
            result["serverInfo"], {"name": "agent-notify", "version": "0.2.0"}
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
        self.assertEqual(responses[0]["result"]["serverInfo"]["version"], "0.2.0")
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
            result = an.execute_wait_instruction(
                {"project": "proj-1", "timeout_seconds": 0}
            )
        self.assertEqual(json.loads(result), {"status": "timeout"})
        self.assertTrue((self.data_dir / "proj-1").is_dir())
        self.assertFalse((self.tmp / "ignored").exists())

    def test_wait_instruction_missing_config_uses_default_data_dir(self) -> None:
        home = self.tmp / "home"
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
        self.assertFalse((self.data_dir / self.project).exists())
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
        self.assertEqual(content.count("通知编号："), 1)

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
        project_dir.mkdir(parents=True)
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
        project_dir.mkdir(parents=True)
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
        self.project_dir = self.data_dir / self.project
        self.project_dir.mkdir(parents=True)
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

    def test_incremental_offset_ack_and_no_duplicate_delivery(self) -> None:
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
        state = self.read_state()
        self.assertIn("i-1", state["consumed_ids"])
        self.assertIn("i-2", state["consumed_ids"])
        self.assertEqual(state["pending"]["id"], "i-3")
        content = (self.project_dir / "log.md").read_text(encoding="utf-8")
        self.assertEqual(content.count("指令送达"), 3)
        self.assertIn("指令确认", content)

    def test_bad_lines_are_warned_and_skipped(self) -> None:
        self.append_raw(b"\xff\n{bad\n")
        self.append_instruction({"type": "instruction", "text": "缺 id", "ts": FIXED_TIME.isoformat()})
        self.append_instruction(self.instruction("i-1", text="好行"))
        payload = json.loads(self.wait())
        self.assertEqual(payload["id"], "i-1")
        content = (self.project_dir / "log.md").read_text(encoding="utf-8")
        self.assertIn("UTF-8", content)
        self.assertIn("不是有效 JSON", content)
        self.assertIn("id 必须是非空字符串", content)
        self.assertEqual(self.read_state()["pending"]["id"], "i-1")

    def test_duplicate_id_is_ignored(self) -> None:
        self.append_instruction(self.instruction("i-1", text="第一次"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        self.assertEqual(self.wait(ack_id="i-1"), '{"status":"timeout"}')
        self.append_instruction(self.instruction("i-1", text="重复"))
        self.assertEqual(self.wait(), '{"status":"timeout"}')
        content = (self.project_dir / "log.md").read_text(encoding="utf-8")
        self.assertIn("重复指令 id：i-1", content)
        self.assertNotIn("指令送达\n- 指令 ID：i-1\n- 类型：instruction\n- 正文：重复", content)

    def test_expired_instruction_is_skipped(self) -> None:
        old = FIXED_TIME - dt.timedelta(hours=2)
        self.append_instruction(
            self.instruction(
                "i-1",
                ts=old.isoformat(),
                expires_at=(FIXED_TIME - dt.timedelta(hours=1)).isoformat(),
            )
        )
        self.assertEqual(self.wait(), '{"status":"timeout"}')
        content = (self.project_dir / "log.md").read_text(encoding="utf-8")
        self.assertIn("指令已过期：i-1", content)
        self.assertIsNone(self.read_state()["pending"])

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
                state = self.read_state()
                self.assertIn(ident, state["consumed_ids"])
                self.assertIsNone(state["pending"])
        content = (self.project_dir / "log.md").read_text(encoding="utf-8")
        self.assertIn("ack：wait_user-1（幂等）", content)
        self.assertIn("ack：stop-1（幂等）", content)

    def test_pending_expires_then_ack_is_idempotent(self) -> None:
        self.append_instruction(self.instruction("i-1", text="待确认"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        later = FIXED_TIME + dt.timedelta(hours=25)
        self.assertEqual(self.wait(now=later), '{"status":"timeout"}')
        state = self.read_state()
        self.assertIsNone(state["pending"])
        self.assertIn("i-1", state["consumed_ids"])
        self.assertEqual(self.wait(now=later, ack_id="i-1"), '{"status":"timeout"}')
        content = (self.project_dir / "log.md").read_text(encoding="utf-8")
        self.assertIn("待确认指令已过期，已丢弃：i-1", content)
        self.assertIn("ack：i-1（幂等）", content)

    def test_ack_mismatch_does_not_modify_pending(self) -> None:
        self.append_instruction(self.instruction("i-1"))
        self.assertEqual(json.loads(self.wait())["id"], "i-1")
        with self.assertRaises(an.ToolError) as caught:
            self.wait(ack_id="i-other")
        self.assertIn("不匹配", str(caught.exception))
        self.assertEqual(self.read_state()["pending"]["id"], "i-1")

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


class StdioWaitTests(TemporaryProjectMixin):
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


if __name__ == "__main__":
    unittest.main()
