"""v0.10.0 整文件扫描的属性测试：独立参考模型对拍。

参考模型不调用 agent_notify 的扫描/迁移/消费内部函数，只按文档规则独立实现，
再与公开入口 execute_wait_instruction 的实际行为（返回值、ToolError、state.json 字节）
逐步比较，覆盖随机操作序列、文件布局变化与 v1→v2 迁移。

运行方式（项目根目录）：python -m unittest discover -s tests -v
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import random
import sys
import unittest
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent
PROJECT_ROOT = TESTS_DIR.parent
for _entry in (str(TESTS_DIR), str(PROJECT_ROOT)):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

import agent_notify as an  # noqa: E402
from test_agent_notify import FIXED_TIME, TemporaryProjectMixin  # noqa: E402

TZ = FIXED_TIME.tzinfo
HOUR = dt.timedelta(hours=1)
MAX_WARNED = 200
MAX_TEXT = 4000

BAD_LINES = [
    b"{bad json\n",
    b"\xff\xfe\n",
    b"[]\n",
    b'{"id":"bad-missing","type":"instruction"}\n',
    b'{"id":"bad-type","type":"bogus","text":"t","ts":"2027-01-01T19:26:23+09:00"}\n',
    b'{"id":"bad-ts","type":"instruction","text":"t","ts":"not-a-time"}\n',
]

TEXTS = [
    "请继续",
    "中文文本",
    "abc123",
    "hello",
    '带 "引号" 的指令',
    "反斜杠 \\ 与制表符\t",
    "emoji 😀 与中文",
    "line1\nline2",
]


def _model_parse_iso(value: object) -> dt.datetime | None:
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


def _model_validate(data: object) -> dict[str, object] | None:
    if not isinstance(data, dict):
        return None
    ident = data.get("id")
    if not isinstance(ident, str) or not ident.strip():
        return None
    kind = data.get("type")
    if kind not in ("instruction", "wait_user", "stop"):
        return None
    text = data.get("text")
    if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT:
        return None
    ts = _model_parse_iso(data.get("ts"))
    if ts is None:
        return None
    expires_raw = data.get("expires_at")
    if expires_raw is None:
        expires = ts + dt.timedelta(hours=24)
    else:
        parsed_expires = _model_parse_iso(expires_raw)
        if parsed_expires is None:
            return None
        expires = parsed_expires
    reply_to = data.get("reply_to")
    if reply_to is not None and (
        not isinstance(reply_to, str) or not reply_to.strip()
    ):
        return None
    return {
        "id": ident,
        "type": kind,
        "text": text,
        "ts": ts.isoformat(),
        "expires_at": expires.isoformat(),
        "expires": expires,
    }


def _model_parse(raw: bytes) -> list[dict[str, object]]:
    last = raw.rfind(b"\n")
    if last < 0:
        return []
    records: list[dict[str, object]] = []
    cursor = 0
    complete = raw[: last + 1]
    while cursor < len(complete):
        newline = complete.find(b"\n", cursor)
        line = complete[cursor:newline]
        cursor = newline + 1
        if line.endswith(b"\r"):
            line = line[:-1]
        if not line:
            continue
        valid: dict[str, object] | None = None
        try:
            obj = json.loads(line.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            obj = None
        if isinstance(obj, dict):
            valid = _model_validate(obj)
        records.append({"raw": line, "valid": valid})
    return records


class _ModelError(Exception):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Outcome:
    __slots__ = ("kind", "payload")

    def __init__(self, kind: str, payload: dict[str, object] | None) -> None:
        self.kind = kind
        self.payload = payload


class ReferenceModel:
    """按文档规则独立实现的 v2 状态模型（不调用核心内部函数）。"""

    def __init__(self) -> None:
        self.raw = b""
        self.pending: dict[str, object] | None = None
        self.pending_expires: dt.datetime | None = None
        self.consumed: dict[str, dt.datetime] = {}
        self.warned: list[str] = []

    def snapshot(self) -> tuple[object, ...]:
        return (
            dict(self.pending) if self.pending is not None else None,
            self.pending_expires,
            dict(self.consumed),
            list(self.warned),
        )

    def restore(self, snapshot: tuple[object, ...]) -> None:
        pending, pending_expires, consumed, warned = snapshot
        self.pending = dict(pending) if pending is not None else None
        self.pending_expires = pending_expires
        self.consumed = dict(consumed)
        self.warned = list(warned)

    def _consume(self, ident: str, expires: dt.datetime) -> None:
        current = self.consumed.get(ident)
        if current is None or expires > current:
            self.consumed[ident] = expires

    def _prune(self, now: dt.datetime) -> None:
        for ident in [key for key, value in self.consumed.items() if value <= now]:
            del self.consumed[ident]

    def expected_state(self) -> dict[str, object]:
        return {
            "instructions_scan_version": 2,
            "consumed_ids": list(self.consumed),
            "consumed_expires": {
                key: value.isoformat() for key, value in self.consumed.items()
            },
            "pending": dict(self.pending) if self.pending is not None else None,
            "rate_limits": {},
            "warned_bad_lines": list(self.warned),
        }

    def wait(self, now: dt.datetime, ack_id: str | None) -> _Outcome:
        saved = self.snapshot()
        try:
            if self.pending is not None and now >= self.pending_expires:
                self.pending = None
                self.pending_expires = None
            if ack_id is not None:
                if self.pending is not None:
                    if ack_id == self.pending["id"]:
                        ident = str(self.pending["id"])
                        expires = self.pending_expires
                        self.pending = None
                        self.pending_expires = None
                        self._consume(ident, expires)
                    else:
                        raise _ModelError("mismatch")
                elif ack_id in self.consumed and self.consumed[ack_id] > now:
                    pass
                else:
                    raise _ModelError("unknown")
            if self.pending is not None:
                return _Outcome("ok", dict(self.pending))
            records = _model_parse(self.raw)
            warned_set = set(self.warned)
            for record in records:
                if record["valid"] is not None:
                    continue
                digest = hashlib.sha256(record["raw"]).hexdigest()
                if digest in warned_set:
                    continue
                self.warned.append(digest)
                warned_set.add(digest)
            if len(self.warned) > MAX_WARNED:
                self.warned = self.warned[-MAX_WARNED:]
            for record in records:
                inst = record["valid"]
                if inst is not None and inst["id"] in self.consumed:
                    self._consume(inst["id"], inst["expires"])
            self._prune(now)
            for record in records:
                inst = record["valid"]
                if inst is None:
                    continue
                ident = inst["id"]
                if ident in self.consumed:
                    continue
                if now >= inst["expires"]:
                    continue
                payload: dict[str, object] = {
                    "id": ident,
                    "type": inst["type"],
                    "text": inst["text"],
                    "ts": inst["ts"],
                    "expires_at": inst["expires_at"],
                }
                if inst["type"] == "instruction":
                    self.pending = payload
                    self.pending_expires = inst["expires"]
                    return _Outcome("ok", dict(payload))
                self._consume(ident, inst["expires"])
                return _Outcome("ok", payload)
            return _Outcome("timeout", None)
        except _ModelError as exc:
            self.restore(saved)
            return _Outcome("error", {"code": exc.code})


def _simple_text(text: str) -> bool:
    return all(
        (ch.isascii() and ch.isalnum()) or ("\u4e00" <= ch <= "\u9fff")
        for ch in text
    )


class Scenario:
    """一个项目的随机操作序列：生成器与参考模型共用同一份字节级文件内容。"""

    def __init__(
        self,
        test: "ScanModelPropertyTests",
        project: str,
        project_dir: Path,
        seed: int,
        steps: int,
    ) -> None:
        self.test = test
        self.project = project
        self.project_dir = project_dir
        self.instructions = project_dir / "instructions.jsonl"
        self.state_path = project_dir / "state.json"
        self.rng = random.Random(seed)
        self.seed = seed
        self.steps = steps
        self.model = ReferenceModel()
        self.now = FIXED_TIME
        self.half: bytes | None = None
        self.new_counter = 0
        self.id_pool = ["a", "b", "c", "d"]
        self.history: list[str] = []

    # --- 文件与时钟 ---
    def _state_bytes(self) -> bytes | None:
        try:
            return self.state_path.read_bytes()
        except FileNotFoundError:
            return None

    def _append(self, raw: bytes) -> None:
        with self.instructions.open("ab") as handle:
            handle.write(raw)
        self.model.raw += raw

    @staticmethod
    def _line(item: dict[str, object]) -> bytes:
        return (json.dumps(item, ensure_ascii=False) + "\n").encode("utf-8")

    def _random_instruction(self) -> dict[str, object]:
        ident = self.rng.choice(self.id_pool)
        if self.rng.random() < 0.25:
            self.new_counter += 1
            ident = f"n{self.new_counter}"
        kind = self.rng.choice(["instruction", "wait_user", "stop"])
        text = self.rng.choice(TEXTS)
        item: dict[str, object] = {
            "id": ident,
            "type": kind,
            "text": text,
            "ts": self.now.isoformat(),
        }
        choice = self.rng.choice(["past", "1s", "1h", "25h", "default"])
        if choice == "past":
            item["expires_at"] = (self.now - HOUR).isoformat()
        elif choice == "1s":
            item["expires_at"] = (self.now + dt.timedelta(seconds=1)).isoformat()
        elif choice == "1h":
            item["expires_at"] = (self.now + HOUR).isoformat()
        elif choice == "25h":
            item["expires_at"] = (self.now + dt.timedelta(hours=25)).isoformat()
        # "default" 省略 expires_at（ts + 24h）
        return item

    # --- 操作 ---
    def _weighted(self, weights: dict[str, int]) -> str:
        names = list(weights)
        return self.rng.choices(
            names, weights=[weights[name] for name in names], k=1
        )[0]

    def run(self) -> None:
        for _ in range(self.steps):
            if self.half is not None:
                op = self._weighted(
                    {
                        "complete_half": 30,
                        "rewrite": 10,
                        "delete_file": 3,
                        "wait_advance": 28,
                        "ack": 29,
                    }
                )
            else:
                op = self._weighted(
                    {
                        "append_valid": 25,
                        "append_bad": 10,
                        "append_half": 8,
                        "rewrite": 12,
                        "delete_file": 3,
                        "wait_advance": 25,
                        "ack": 22,
                    }
                )
            getattr(self, "_op_" + op)()

    def _op_append_valid(self) -> None:
        item = self._random_instruction()
        self.history.append(
            f"append_valid(id={item['id']}, type={item['type']}, expires={item.get('expires_at')})"
        )
        self._append(self._line(item))

    def _op_append_bad(self) -> None:
        raw = self.rng.choice(BAD_LINES)
        if self.rng.random() < 0.3:
            raw = raw.replace(b"\n", b"\r\n")
        self.history.append(f"append_bad({raw!r})")
        self._append(raw)

    def _op_append_half(self) -> None:
        item = self._random_instruction()
        full = self._line(item)
        cut = self.rng.randint(1, len(full) - 1)
        self.history.append(
            f"append_half(id={item['id']}, cut={cut}/{len(full)})"
        )
        self._append(full[:cut])
        self.half = full[cut:]

    def _op_complete_half(self) -> None:
        rest = self.half or b""
        self.history.append(f"complete_half({len(rest)} bytes)")
        self._append(rest)
        self.half = None

    def _rewrite_same_length(self, lines: list[bytes]) -> bytes | None:
        candidates: list[tuple[int, dict[str, object], str]] = []
        for index, line in enumerate(lines):
            try:
                obj = json.loads(line.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            if not isinstance(obj, dict):
                continue
            text = obj.get("text")
            if not isinstance(text, str) or not text or not _simple_text(text):
                continue
            if obj.get("type") not in ("instruction", "wait_user", "stop"):
                continue
            if not isinstance(obj.get("id"), str) or not isinstance(
                obj.get("ts"), str
            ):
                continue
            candidates.append((index, obj, text))
        if not candidates:
            return None
        index, obj, text = self.rng.choice(candidates)
        first = text[0]
        if first.isascii():
            replacement = "x" if first != "x" else "y"
        else:
            replacement = "中" if first != "中" else "文"
        obj["text"] = replacement + text[1:]
        new_line = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
        if len(new_line) != len(lines[index]) + 1:
            return None
        lines[index] = new_line[:-1]
        return b"".join(line + b"\n" for line in lines)

    def _op_rewrite(self) -> None:
        raw = self.model.raw
        if raw:
            lines = [
                line[:-1] if line.endswith(b"\r") else line
                for line in raw.split(b"\n")[:-1]
            ]
        else:
            lines = []
        mode = self.rng.choice(
            [
                "shuffle",
                "delete",
                "duplicate",
                "insert_valid",
                "insert_bad",
                "same_length_replace",
                "truncate",
                "crlf",
                "lf",
            ]
        )
        new_raw: bytes
        if mode == "shuffle":
            self.rng.shuffle(lines)
            new_raw = b"".join(line + b"\n" for line in lines)
        elif mode == "delete":
            if lines:
                del lines[self.rng.randrange(len(lines))]
            new_raw = b"".join(line + b"\n" for line in lines)
        elif mode == "duplicate":
            if lines:
                lines.insert(
                    self.rng.randrange(len(lines) + 1), self.rng.choice(lines)
                )
            new_raw = b"".join(line + b"\n" for line in lines)
        elif mode == "insert_valid":
            lines.insert(
                self.rng.randrange(len(lines) + 1),
                self._line(self._random_instruction()).rstrip(b"\n"),
            )
            new_raw = b"".join(line + b"\n" for line in lines)
        elif mode == "insert_bad":
            lines.insert(
                self.rng.randrange(len(lines) + 1),
                self.rng.choice(BAD_LINES).rstrip(b"\n"),
            )
            new_raw = b"".join(line + b"\n" for line in lines)
        elif mode == "same_length_replace":
            replaced = self._rewrite_same_length(lines)
            if replaced is None:
                self.rng.shuffle(lines)
                new_raw = b"".join(line + b"\n" for line in lines)
            else:
                new_raw = replaced
        elif mode == "truncate":
            if raw:
                keep = self.rng.randint(0, len(raw) - 1)
                new_raw = raw[:keep]
            else:
                new_raw = raw
        elif mode == "crlf":
            new_raw = b"".join(line + b"\r\n" for line in lines)
        else:
            new_raw = b"".join(line + b"\n" for line in lines)
        self.history.append(f"rewrite({mode})")
        self.half = None
        self.instructions.write_bytes(new_raw)
        self.model.raw = new_raw

    def _op_delete_file(self) -> None:
        self.history.append("delete_file")
        self.instructions.unlink(missing_ok=True)
        self.model.raw = b""
        self.half = None

    def _op_wait_advance(self) -> None:
        delta = dt.timedelta(seconds=self.rng.randint(0, 26 * 3600))
        self.now += delta
        self.history.append(f"advance {delta}")
        self._wait(None)

    def _op_ack(self) -> None:
        delta = dt.timedelta(
            seconds=self.rng.choice([0, 0, 0, 60, 600, 1800, 7200])
        )
        self.now += delta
        options = ["none"]
        if self.model.pending is not None:
            options.append("pending")
        if self.model.consumed:
            options.append("consumed")
        options.append("random")
        mode = self.rng.choice(options)
        ack_id: str | None
        if mode == "none":
            ack_id = None
        elif mode == "pending":
            ack_id = str(self.model.pending["id"])
        elif mode == "consumed":
            ack_id = self.rng.choice(list(self.model.consumed))
        else:
            ack_id = f"ghost-{self.rng.randint(0, 5)}"
        self.history.append(f"ack mode={mode}")
        self._wait(ack_id)

    # --- 对拍 ---
    def _wait(self, ack_id: str | None) -> None:
        self.history.append(f"wait(now={self.now.isoformat()}, ack_id={ack_id!r})")
        self.history = self.history[-10:]
        before_bytes = self._state_bytes()
        before_snapshot = self.model.snapshot()
        expected = self.model.wait(self.now, ack_id)

        error: str | None = None
        payload: object = None
        try:
            arguments: dict[str, object] = {
                "project": self.project,
                "timeout_seconds": 0,
            }
            if ack_id is not None:
                arguments["ack_id"] = ack_id
            text = an.execute_wait_instruction(
                arguments, data_dir=self.test.data_dir, now=self.now
            )
            payload = json.loads(text) if text is not None else None
        except an.ToolError as exc:
            error = str(exc)
        after_bytes = self._state_bytes()

        context = " | ".join(self.history[-6:])
        with self.test.subTest(seed=self.seed, context=context):
            if expected.kind == "error":
                self.test.assertIsNotNone(error, "参考模型预期 ToolError")
                self.test.assertIsNone(payload, "报错时不应返回结果")
                code = (expected.payload or {}).get("code")
                if code == "mismatch":
                    self.test.assertIn("不匹配", error or "")
                else:
                    self.test.assertIn("不存在或尚未送达", error or "")
            else:
                self.test.assertIsNone(error, "不应报错")
                if expected.kind == "ok":
                    self.test.assertIsInstance(payload, dict)
                    expected_payload = expected.payload or {}
                    self.test.assertEqual(payload["status"], "ok")
                    self.test.assertEqual(payload["id"], expected_payload["id"])
                    self.test.assertEqual(payload["type"], expected_payload["type"])
                    self.test.assertEqual(payload["text"], expected_payload["text"])
                else:
                    self.test.assertEqual(payload, {"status": "timeout"})
            changed = (
                self.model.snapshot() != before_snapshot
                or expected.kind == "ok"
            )
            if changed:
                self.test.assertIsNotNone(after_bytes, "状态变化后应写出 state.json")
                actual = json.loads((after_bytes or b"{}").decode("utf-8"))
                self.test.assertEqual(actual, self.model.expected_state())
            else:
                self.test.assertEqual(
                    after_bytes, before_bytes, "无变化时 state.json 字节不应改变"
                )


class ScanModelPropertyTests(TemporaryProjectMixin):
    """随机操作序列与独立参考模型逐步对拍。"""

    STEPS = 60
    SEEDS = tuple(range(30))

    def test_random_operation_sequences_match_reference_model(self) -> None:
        for seed in self.SEEDS:
            project = f"proj-{seed}"
            project_dir = self.register(project)
            scenario = Scenario(self, project, project_dir, seed, self.STEPS)
            with self.subTest(seed=seed):
                scenario.run()


class LayoutIndependencePropertyTests(TemporaryProjectMixin):
    """文件布局变化不影响送达集合：每条未过期指令恰好送达一次。"""

    N = 12
    SEEDS = tuple(range(20))

    def _drain(self, project: str, now: dt.datetime) -> list[str]:
        delivered: list[str] = []
        ack_id: str | None = None
        for _ in range(200):
            arguments: dict[str, object] = {
                "project": project,
                "timeout_seconds": 0,
            }
            if ack_id is not None:
                arguments["ack_id"] = ack_id
            text = an.execute_wait_instruction(
                arguments, data_dir=self.data_dir, now=now
            )
            payload = json.loads(text)
            ack_id = None
            if payload["status"] == "timeout":
                return delivered
            self.assertEqual(payload["status"], "ok")
            self.assertEqual(payload["type"], "instruction")
            delivered.append(payload["id"])
            ack_id = payload["id"]
        self.fail("逐条领取未在限定次数内结束")

    def test_layout_variations_deliver_every_instruction_exactly_once(self) -> None:
        now = FIXED_TIME
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                project = f"layout-{seed}"
                project_dir = self.register(project)
                instructions = project_dir / "instructions.jsonl"
                ids = [f"i-{seed}-{k}" for k in range(self.N)]
                lines: list[bytes] = []
                for ident in ids:
                    item: dict[str, object] = {
                        "id": ident,
                        "type": "instruction",
                        "text": f"指令 {ident}",
                        "ts": now.isoformat(),
                        "expires_at": (now + dt.timedelta(hours=25)).isoformat(),
                    }
                    lines.append(
                        (json.dumps(item, ensure_ascii=False) + "\n").encode(
                            "utf-8"
                        )
                    )
                rng.shuffle(lines)
                decorated: list[bytes] = []
                for line in lines:
                    if rng.random() < 0.4:
                        decorated.append(rng.choice(BAD_LINES))
                    decorated.append(line)
                    if rng.random() < 0.3:
                        decorated.append(line)
                        decorated.append(rng.choice(BAD_LINES))
                # CRLF/LF 混用
                mixed = b"".join(
                    line.replace(b"\n", b"\r\n")
                    if rng.random() < 0.5
                    else line
                    for line in decorated
                )
                # 拆成两半追加
                cut = rng.randint(1, len(mixed) - 1)
                instructions.write_bytes(mixed[:cut])
                with instructions.open("ab") as handle:
                    handle.write(mixed[cut:])
                # 整文件重写若干次（打乱/插入坏行/重复副本）
                for _ in range(3):
                    rewritten = list(decorated)
                    rng.shuffle(rewritten)
                    rewritten.insert(
                        rng.randrange(len(rewritten) + 1),
                        rng.choice(BAD_LINES),
                    )
                    instructions.write_bytes(b"".join(rewritten))
                delivered = self._drain(project, now)
                self.assertEqual(
                    len(delivered), len(set(delivered)), "同一指令被重复送达"
                )
                self.assertEqual(
                    set(delivered),
                    set(ids),
                    "送达集合与文件中的 12 条未过期指令不一致",
                )


class MigrationPropertyTests(TemporaryProjectMixin):
    """v1→v2 迁移的随机对拍：并入集合、送达集合、state 形态。"""

    SEEDS = tuple(range(20))

    def _drain_any(
        self,
        project: str,
        now: dt.datetime,
        first_payload: dict[str, object],
    ) -> list[tuple[str, str]]:
        delivered: list[tuple[str, str]] = []
        pending_ack: str | None = None
        payload: dict[str, object] | None = first_payload
        for _ in range(400):
            if payload is None:
                arguments: dict[str, object] = {
                    "project": project,
                    "timeout_seconds": 0,
                }
                if pending_ack is not None:
                    arguments["ack_id"] = pending_ack
                payload = json.loads(
                    an.execute_wait_instruction(
                        arguments, data_dir=self.data_dir, now=now
                    )
                )
            pending_ack = None
            if payload["status"] == "timeout":
                return delivered
            self.assertEqual(payload["status"], "ok")
            ident = str(payload["id"])
            kind = str(payload["type"])
            delivered.append((ident, kind))
            if kind == "instruction":
                pending_ack = ident
            payload = None
        self.fail("领取链未在限定次数内结束")

    def test_legacy_state_migration_matches_reference_model(self) -> None:
        now = FIXED_TIME
        for seed in self.SEEDS:
            with self.subTest(seed=seed):
                rng = random.Random(seed)
                project = f"migrate-{seed}"
                project_dir = self.register(project)
                instructions = project_dir / "instructions.jsonl"
                id_pool = [f"m{k}" for k in range(6)]
                ghosts = [f"ghost-{k}" for k in range(3)]
                raw_parts: list[bytes] = []
                # (id, type, expires) 与行的字节区间
                records: list[tuple[dict[str, object], int, int]] = []
                line_count = rng.randint(8, 16)
                cursor = 0
                for _ in range(line_count):
                    if rng.random() < 0.15:
                        line = rng.choice(BAD_LINES)
                        cursor += len(line)
                        raw_parts.append(line)
                        continue
                    ident = rng.choice(id_pool)
                    kind = rng.choice(["instruction", "wait_user", "stop"])
                    choice = rng.choice(["past", "1h", "25h", "default"])
                    item: dict[str, object] = {
                        "id": ident,
                        "type": kind,
                        "text": rng.choice(TEXTS),
                        "ts": now.isoformat(),
                    }
                    if choice == "past":
                        item["expires_at"] = (now - HOUR).isoformat()
                    elif choice == "1h":
                        item["expires_at"] = (now + HOUR).isoformat()
                    elif choice == "25h":
                        item["expires_at"] = (
                            now + dt.timedelta(hours=25)
                        ).isoformat()
                    expires_dt = _model_parse_iso(item.get("expires_at"))
                    if expires_dt is None:
                        expires_dt = now + dt.timedelta(hours=24)
                    line = (json.dumps(item, ensure_ascii=False) + "\n").encode(
                        "utf-8"
                    )
                    start = cursor
                    cursor += len(line)
                    raw_parts.append(line)
                    records.append(
                        (
                            {
                                "id": ident,
                                "type": kind,
                                "expires": expires_dt,
                            },
                            start,
                            cursor,
                        )
                    )
                raw = b"".join(raw_parts)
                instructions.write_bytes(raw)

                # 偏移量取行边界；哈希匹配/不匹配各半
                boundaries = [0] + [end for (_, _, end) in records]
                offset = rng.choice(boundaries)
                actual_hash = hashlib.sha256(raw[:offset]).hexdigest()
                if rng.random() < 0.5:
                    prefix_hash = actual_hash
                else:
                    prefix_hash = hashlib.sha256(
                        b"mismatch" + bytes([seed])
                    ).hexdigest()
                    if prefix_hash == actual_hash:
                        prefix_hash = hashlib.sha256(
                            b"mismatch2" + bytes([seed])
                        ).hexdigest()
                candidates = id_pool + ghosts
                consumed_ids = rng.sample(
                    candidates, rng.randint(0, len(candidates))
                )
                seen_ids = rng.sample(candidates, rng.randint(0, len(candidates)))
                legacy: dict[str, object] = {
                    "instructions_offset": offset,
                    "instructions_prefix_sha256": prefix_hash,
                    "consumed_ids": consumed_ids,
                    "seen_ids": seen_ids,
                    "pending": None,
                    "rate_limits": {},
                }
                (project_dir / "state.json").write_text(
                    json.dumps(
                        legacy, ensure_ascii=False, separators=(",", ":")
                    ),
                    encoding="utf-8",
                )

                # 参考模型：未过期合法行 ID、前缀（哈希匹配且未过期）、排除集合
                max_expiry: dict[str, dt.datetime] = {}
                valid_unexpired: set[str] = set()
                prefix_ids: set[str] = set()
                prefix_applied = (
                    offset > 0 and prefix_hash == actual_hash
                )
                for inst, _start, end in records:
                    ident = str(inst["id"])
                    expires = inst["expires"]
                    if expires > now:
                        valid_unexpired.add(ident)
                    current = max_expiry.get(ident)
                    if current is None or expires > current:
                        max_expiry[ident] = expires
                    if prefix_applied and end <= offset and expires > now:
                        prefix_ids.add(ident)
                excluded = (
                    set(consumed_ids)
                    | set(seen_ids)
                    | (prefix_ids if prefix_applied else set())
                )
                expected_delivered = valid_unexpired - excluded

                # 首次 wait 触发迁移
                first_text = an.execute_wait_instruction(
                    {"project": project, "timeout_seconds": 0},
                    data_dir=self.data_dir,
                    now=now,
                )
                first = json.loads(first_text)
                state = json.loads(
                    (project_dir / "state.json").read_text(encoding="utf-8")
                )
                self.assertEqual(state["instructions_scan_version"], 2)
                for key in (
                    "instructions_offset",
                    "instructions_prefix_sha256",
                    "seen_ids",
                ):
                    self.assertNotIn(key, state)
                consumed_set = set(state["consumed_ids"])
                for ident in set(consumed_ids) | set(seen_ids):
                    expiry = max_expiry.get(ident, now + dt.timedelta(hours=24))
                    if expiry > now:
                        self.assertIn(ident, consumed_set)
                        self.assertEqual(
                            state["consumed_expires"][ident],
                            expiry.isoformat(),
                        )
                for ident in prefix_ids:
                    expiry = max_expiry[ident]
                    if expiry > now:
                        self.assertIn(ident, consumed_set)
                        self.assertEqual(
                            state["consumed_expires"][ident],
                            expiry.isoformat(),
                        )

                pairs = self._drain_any(project, now, first)
                delivered_ids = [ident for ident, _kind in pairs]
                self.assertEqual(
                    len(delivered_ids),
                    len(set(delivered_ids)),
                    "同一 ID 被重复送达",
                )
                self.assertEqual(
                    set(delivered_ids),
                    expected_delivered,
                    "送达集合与参考模型不一致",
                )
                for ident in excluded:
                    self.assertNotIn(ident, delivered_ids)
                final_state = json.loads(
                    (project_dir / "state.json").read_text(encoding="utf-8")
                )
                self.assertEqual(final_state["instructions_scan_version"], 2)


if __name__ == "__main__":
    unittest.main()
