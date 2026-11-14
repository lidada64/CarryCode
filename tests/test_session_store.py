"""会话文件：目录隔离、ID、追加读回、跨进程锁、损坏与末尾半行。

全部在仓库内的 tests/.tmp 下跑（沙箱里系统临时目录的权限不一定够）；
不需要联网，也不需要真的模型。

跑法（在 CarryCode 仓库根）：

    python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from carrycode import session_store
from carrycode.session_store import (
    SESSION_ID_RE,
    SessionCorrupt,
    SessionError,
    SessionLocked,
    SessionStore,
    message_record,
    turn_end_record,
    workspace_key,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
# 临时根目录建在仓库里：沙箱下 tempfile 的 0o700 目录会被 ACL 拦住（见 .gitignore）
TMP_ROOT = Path(__file__).resolve().parent / ".tmp"


def _close_child(child: subprocess.Popen) -> None:
    """收掉子进程和它的管道：测试失败时也别留下占着锁的进程。"""
    if child.poll() is None:
        child.kill()
        child.wait(timeout=10)
    for stream in (child.stdin, child.stdout, child.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


class StoreFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / uuid.uuid4().hex
        self.workspace = self.base / "work"
        self.workspace.mkdir(parents=True)
        self.root = self.base / "sessions"
        self.store = SessionStore(self.workspace, root=self.root)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)

    def open_log(self):
        log = self.store.create(model="test-model")
        self.addCleanup(log.close)
        return log

    def path_of(self, log) -> Path:
        return log.path


class CreateTest(StoreFixture):
    def test_create_writes_a_header_and_a_safe_id(self):
        log = self.open_log()

        self.assertTrue(SESSION_ID_RE.match(log.id), log.id)
        self.assertTrue(log.path.is_file())
        records = session_store.read_records(log.path).records
        self.assertEqual(len(records), 1)
        header = records[0].data
        self.assertEqual(header["v"], 1)
        self.assertEqual(header["type"], "session")
        self.assertEqual(header["id"], log.id)
        self.assertEqual(header["cwd"], str(self.workspace.resolve()))
        self.assertEqual(header["model"], "test-model")

    def test_two_sessions_get_different_ids(self):
        first = self.open_log()
        second = self.open_log()
        self.assertNotEqual(first.id, second.id)

    def test_workspaces_get_separate_directories(self):
        other = self.base / "other"
        other.mkdir()
        other_store = SessionStore(other, root=self.root)

        self.assertNotEqual(self.store.directory, other_store.directory)
        self.assertEqual(
            SessionStore(self.workspace.resolve(), root=self.root).directory,
            self.store.directory,
            "同一个目录换个写法要落到同一个会话目录",
        )

    def test_id_format_is_enforced(self):
        for bad in ("../escape", "..", "", "20260405-153012", "a" * 32):
            with self.assertRaises(SessionError):
                self.store.path_of(bad)

    def test_missing_session_is_reported(self):
        with self.assertRaises(SessionError):
            self.store.open("20260405-153012-deadbeef")


class AppendTest(StoreFixture):
    def test_records_round_trip_without_changing_fields(self):
        log = self.open_log()
        message = {
            "role": "assistant",
            "content": [
                {"type": "thinking", "thinking": "想一下", "signature": "sig"},
                {"type": "text", "text": "改好了：中文、标点、emoji 🙂", "unknown_provider_field": {"x": 1}},
            ],
        }
        log.append(message_record(1, message))
        log.append(turn_end_record(1, "completed"))

        records = session_store.read_records(log.path).records
        self.assertEqual([record.data["type"] for record in records], ["session", "message", "turn_end"])
        self.assertEqual(records[1].data["turn"], 1)
        self.assertEqual(records[1].data["message"], message)
        self.assertEqual(records[2].data["outcome"], "completed")

    def test_turn_numbers_only_ever_go_up(self):
        log = self.open_log()
        log.append(message_record(2, {"role": "user", "content": []}))
        with self.assertRaises(ValueError):
            log.append(message_record(1, {"role": "user", "content": []}))

    def test_write_failure_is_a_session_error(self):
        log = self.open_log()
        with patch.object(session_store.os, "fsync", side_effect=OSError("盘坏了")):
            with self.assertRaises(SessionError):
                log.append(message_record(1, {"role": "user", "content": []}))
        # 失败的那一行被截掉了，文件还是干净的一行一个 JSON；之后还能继续写
        records = session_store.read_records(log.path).records
        self.assertEqual([record.data["type"] for record in records], ["session"])
        log.append(turn_end_record(1, "completed"))
        self.assertEqual(session_store.read_records(log.path).truncated_tail, "")

    def test_compact_and_recovery_builders_round_trip(self):
        log = self.open_log()
        snapshot = [{"role": "user", "content": [{"type": "text", "text": "摘要"}]}]
        log.append(session_store.compact_record(1, snapshot))
        log.append(session_store.recovery_record(1, [("a", "unknown"), ("b", "not_started")]))
        log.append(turn_end_record(1, "interrupted"))

        records = session_store.read_records(log.path).records
        self.assertEqual(records[1].data["messages"], snapshot)
        self.assertEqual(
            records[2].data["synthetic"],
            [
                {"tool_use_id": "a", "state": "unknown"},
                {"tool_use_id": "b", "state": "not_started"},
            ],
        )

    def test_session_header_cannot_be_appended_later(self):
        log = self.open_log()
        with self.assertRaises(ValueError):
            log.append({"type": "session", "id": "x", "cwd": str(self.workspace)})


class LockTest(StoreFixture):
    def test_second_writer_is_refused_until_the_first_closes(self):
        log = self.open_log()
        with self.assertRaises(SessionLocked):
            self.store.open(log.id)
        log.close()
        reopened = self.store.open(log.id)
        reopened.close()

    def test_another_process_holding_the_lock_blocks_and_can_be_killed(self):
        log = self.open_log()
        log.close()

        child_code = (
            "import sys\n"
            "from pathlib import Path\n"
            "from carrycode.session_store import SessionStore\n"
            "store = SessionStore(Path(sys.argv[2]), root=Path(sys.argv[1]))\n"
            "log = store.open(sys.argv[3])\n"
            "print('locked', flush=True)\n"
            "sys.stdin.read()\n"
        )
        child = subprocess.Popen(
            [sys.executable, "-c", child_code, str(self.root), str(self.workspace), log.id],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            cwd=str(REPO_ROOT),
            env={**os.environ, "PYTHONPATH": str(REPO_ROOT)},
        )
        self.addCleanup(_close_child, child)
        self.assertEqual(child.stdout.readline().strip(), "locked")
        try:
            with self.assertRaises(SessionLocked):
                self.store.open(log.id)
        finally:
            child.kill()
            child.wait(timeout=10)

        reopened = self.store.open(log.id)
        reopened.close()

    def test_lock_file_left_behind_does_not_count_as_a_lock(self):
        log = self.open_log()
        lock_path = log.path.with_name(log.path.name.replace(".jsonl", ".lock"))
        log.close()
        self.assertTrue(lock_path.exists(), "锁文件本来就留着")

        reopened = self.store.open(log.id)
        reopened.close()


class TailRepairTest(StoreFixture):
    def test_half_line_is_isolated_and_ignored(self):
        log = self.open_log()
        log.append(message_record(1, {"role": "user", "content": [{"type": "text", "text": "你好"}]}))
        partial = '{"v":1,"type":"message","turn":2,"message":{"role":"user"'
        with open(log.path, "ab") as handle:
            handle.write(partial.encode("utf-8"))

        result = session_store.read_records(log.path)
        self.assertEqual(result.truncated_tail, partial)
        self.assertEqual(len(result.records), 2, "半行不算记录")
        log.close()

        repaired = self.store.open(log.id)
        self.addCleanup(repaired.close)
        self.assertEqual(repaired.repaired_tail, partial)
        sidecar = log.path.with_name(log.path.name + ".broken-tail")
        self.assertEqual(sidecar.read_text(encoding="utf-8"), partial + "\n")
        self.assertTrue(log.path.read_bytes().endswith(b"\n"))

        repaired.append(turn_end_record(1, "completed"))
        records = session_store.read_records(log.path).records
        self.assertEqual([record.data["type"] for record in records], ["session", "message", "turn_end"])

    def test_complete_last_line_without_newline_gets_one(self):
        log = self.open_log()
        log.append(turn_end_record(1, "completed"))
        log.close()
        log.path.write_bytes(log.path.read_bytes().rstrip(b"\n"))

        result = session_store.read_records(log.path)
        self.assertEqual(result.truncated_tail, "")
        self.assertTrue(result.needs_newline)
        self.assertEqual(len(result.records), 2)

        reopened = self.store.open(log.id)
        self.addCleanup(reopened.close)
        self.assertTrue(log.path.read_bytes().endswith(b"\n"))

    def test_middle_corruption_reports_the_line(self):
        log = self.open_log()
        log.append(message_record(1, {"role": "user", "content": []}))
        log.close()
        good = log.path.read_bytes().split(b"\n")
        broken = b"\n".join([good[0], b"not json", good[1]]) + b"\n"
        log.path.write_bytes(broken)

        with self.assertRaises(SessionCorrupt) as caught:
            session_store.read_records(log.path)
        self.assertIn("第 2 行", str(caught.exception))
        with self.assertRaises(SessionCorrupt):
            self.store.open(log.id)

    def test_unknown_version_is_rejected(self):
        log = self.open_log()
        log.close()
        header = json.loads(log.path.read_text(encoding="utf-8").splitlines()[0])
        header["v"] = 2
        log.path.write_text(json.dumps(header, ensure_ascii=False) + "\n", encoding="utf-8")

        with self.assertRaises(SessionCorrupt) as caught:
            session_store.read_records(log.path)
        self.assertIn("版本", str(caught.exception))

    def test_header_must_match_the_file_name_and_workspace(self):
        log = self.open_log()
        log.close()

        other_id = session_store.new_session_id()
        renamed = log.path.with_name(f"{other_id}.jsonl")
        log.path.rename(renamed)
        with self.assertRaises(SessionCorrupt):
            self.store.open(other_id)
        renamed.rename(log.path)

        header = json.loads(log.path.read_text(encoding="utf-8").splitlines()[0])
        header["cwd"] = str(self.base / "elsewhere")
        log.path.write_text(json.dumps(header, ensure_ascii=False) + "\n", encoding="utf-8")
        with self.assertRaises(SessionError):
            self.store.open(log.id)


class ListTest(StoreFixture):
    def test_list_reports_id_time_prompt_turns_and_unfinished(self):
        done = self.open_log()
        done.append(message_record(1, {"role": "user", "content": [{"type": "text", "text": "第一个问题"}]}))
        done.append(turn_end_record(1, "completed"))
        done.close()

        open_turn = self.open_log()
        open_turn.append(
            message_record(
                1,
                {"role": "user", "content": [{"type": "text", "text": "帮我看看 tests 目录\n顺便数一下"}]},
            )
        )
        open_turn.close()

        summaries = {summary.id: summary for summary in self.store.list()}
        self.assertEqual(set(summaries), {done.id, open_turn.id})
        self.assertEqual(summaries[done.id].first_prompt, "第一个问题")
        self.assertEqual(summaries[done.id].turns, 1)
        self.assertFalse(summaries[done.id].unfinished)
        self.assertTrue(summaries[open_turn.id].unfinished)
        self.assertIn("帮我看看 tests 目录", summaries[open_turn.id].first_prompt)
        self.assertNotIn("\n", summaries[open_turn.id].first_prompt)
        self.assertEqual(summaries[open_turn.id].problem, "")

    def test_list_skips_internal_messages_when_picking_the_first_prompt(self):
        log = self.open_log()
        log.append(
            message_record(
                1,
                {"role": "user", "content": [{"type": "text", "text": "下面是你派出去的子 agent 的结果"}]},
                internal="synthesize",
            )
        )
        log.append(message_record(1, {"role": "user", "content": [{"type": "text", "text": "真正的问题"}]}))
        log.close()

        summary = self.store.list()[0]
        self.assertEqual(summary.first_prompt, "真正的问题")

    def test_list_survives_a_corrupt_file(self):
        broken_id = "20260405-153012-deadbeef"
        (self.store.directory).mkdir(parents=True, exist_ok=True)
        (self.store.directory / f"{broken_id}.jsonl").write_text("这不是 JSON\n", encoding="utf-8")

        summaries = self.store.list()
        self.assertEqual(len(summaries), 1)
        self.assertEqual(summaries[0].id, broken_id)
        self.assertIn("不是合法 JSON", summaries[0].problem)

    def test_list_on_a_missing_directory_is_empty(self):
        self.assertEqual(SessionStore(self.base / "nope", root=self.root).list(), [])


class RootTest(unittest.TestCase):
    def test_environment_variable_overrides_the_default_root(self):
        with patch.dict(os.environ, {session_store.SESSION_DIR_ENV: str(TMP_ROOT / "elsewhere")}):
            self.assertEqual(session_store.default_root(), TMP_ROOT / "elsewhere")

    def test_workspace_key_is_stable_and_distinct(self):
        key = workspace_key(TMP_ROOT / "a")
        self.assertEqual(key, workspace_key(TMP_ROOT / "a" / ".." / "a"))
        self.assertNotEqual(key, workspace_key(TMP_ROOT / "b"))


if __name__ == "__main__":
    unittest.main()
