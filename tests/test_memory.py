"""项目记忆：存储、原始日志读取、提取、筛选、整理、明确要求写入。"""

from __future__ import annotations

import json
import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from carrycode import memory, session_store
from carrycode.tools import memory as memory_tool

TMP_ROOT = Path(__file__).resolve().parent / ".tmp"
SESSION_ID = "20261114-151611-d048b40b"


def make_entry(
    *,
    name: str,
    description: str = "一句话简介",
    body: str = "正文",
    kind: str = "user",
    updated: str = "2026-11-15T10:00:00+08:00",
    created: str = "2026-11-15T09:00:00+08:00",
    revision: int = 1,
    updated_session: str = "",
    updated_turn: int = 0,
) -> memory.Entry:
    return memory.Entry(
        id=memory.new_memory_id(),
        name=name,
        description=description,
        type=kind,
        body=body,
        created=created,
        updated=updated,
        revision=revision,
        source_session=SESSION_ID,
        source_turn=1,
        updated_session=updated_session,
        updated_turn=updated_turn,
    )


def record(kind: str, turn: int, **extra) -> session_store.Record:
    return session_store.Record(1, {"v": 1, "type": kind, "turn": turn, **extra})


def user_message(turn: int, text: str, *, internal: str | None = None) -> session_store.Record:
    data = {
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }
    if internal:
        data["internal"] = internal
    return record("message", turn, **data)


def assistant_message(turn: int, *blocks: dict) -> session_store.Record:
    return record("message", turn, message={"role": "assistant", "content": list(blocks)})


def end_turn(turn: int, outcome: str = "completed") -> session_store.Record:
    return record("turn_end", turn, outcome=outcome)


def add_suggestion(**overrides) -> dict:
    payload = {
        "action": "add",
        "source_turn": 1,
        "name": "缩进用 tab",
        "type": "user",
        "description": "用户要求 tab 缩进",
        "body": "写代码用 tab，不用空格。",
    }
    payload.update(overrides)
    return payload


def update_suggestion(memory_id: str, **overrides) -> dict:
    payload = {
        "action": "update",
        "id": memory_id,
        "source_turn": 1,
        "name": "缩进用 tab",
        "type": "user",
        "description": "用户要求 tab 缩进（更新）",
        "body": "新正文：除了 tab，还要求行宽 100。",
    }
    payload.update(overrides)
    return payload


class FakeModel:
    """按 system 提示分派回复，顺便记下每次请求和用途。"""

    def __init__(self, *, select="[]", extract="[]", consolidate="[]") -> None:
        self.select = select
        self.extract = extract
        self.consolidate = consolidate
        self.calls: list[tuple[str, str, str]] = []
        self.purposes: list[str] = []
        self.fail = False

    def __call__(self, messages, system, tools, purpose=""):
        self.calls.append((system, messages[0]["content"][0]["text"], purpose))
        self.purposes.append(purpose)
        if self.fail:
            raise RuntimeError("HTTP 500")
        if system == memory.SELECT_SYSTEM:
            text = self.select
        elif system == memory.EXTRACT_SYSTEM:
            text = self.extract
        elif system == memory.CONSOLIDATE_SYSTEM:
            text = self.consolidate
        else:
            text = "[]"
        return {"content": [{"type": "text", "text": text}]}

    def of(self, system: str) -> list[tuple[str, str, str]]:
        return [call for call in self.calls if call[0] == system]


class Log:
    """只给 manager 用的小日志：read() 返回预先排好的记录。"""

    def __init__(self, records) -> None:
        self.records = list(records)
        self.id = SESSION_ID

    def read(self):
        return list(self.records)


class StoreTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / f"memory-{uuid.uuid4().hex}"
        self.project = self.base / "project"
        self.project.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.store = memory.MemoryStore(project_root=self.project, root=self.base / "store")

    def test_entry_round_trip_and_catalog(self) -> None:
        entry = make_entry(name="缩进用 tab", description="用户要求 tab 缩进", body="写代码时用 tab。")
        self.store.commit(writes=[entry], catalog=[entry])

        entries, problems = self.store.load()
        self.assertEqual(problems, [])
        self.assertEqual(entries, [entry])

        catalog = self.store.catalog_path.read_text(encoding="utf-8")
        self.assertIn("- [缩进用 tab](entries/", catalog)
        self.assertIn("用户要求 tab 缩进", catalog)
        self.assertTrue(self.store.entry_path(entry.id).is_file())
        # 没有留下临时文件
        self.assertEqual(list(self.store.entries_dir.glob("*.tmp-*")), [])

    def test_malformed_entry_is_reported_not_fatal(self) -> None:
        good = make_entry(name="好的")
        self.store.commit(writes=[good], catalog=[good])
        bad_path = self.store.entries_dir / "m-20261115-deadbeef.md"
        bad_path.write_text("没有元数据", encoding="utf-8")

        entries, problems = self.store.load()

        self.assertEqual([entry.name for entry in entries], ["好的"])
        self.assertEqual(len(problems), 1)
        self.assertIn("元数据", problems[0])

    def test_id_is_the_only_path_input(self) -> None:
        with self.assertRaises(memory.MemoryStoreError):
            self.store.entry_path("../../etc/passwd")
        with self.assertRaises(memory.MemoryStoreError):
            self.store.entry_path("m-20261115-../../../x")

    def test_state_round_trip(self) -> None:
        state = memory.State(sessions={SESSION_ID: 3}, changes_since_consolidation=4)
        self.store.save_state(state)
        loaded, problems = self.store.load_state()
        self.assertEqual(problems, [])
        self.assertEqual(loaded.sessions, {SESSION_ID: 3})
        self.assertEqual(loaded.changes_since_consolidation, 4)

    def test_broken_state_is_reported_and_starts_empty(self) -> None:
        self.store.ensure()
        self.store.state_path.write_text("{not json", encoding="utf-8")
        state, problems = self.store.load_state()
        self.assertEqual(state.sessions, {})
        self.assertEqual(len(problems), 1)
        self.assertIn("提取进度", problems[0])

    def test_entry_larger_than_body_limit_is_rejected(self) -> None:
        entry = make_entry(name="太长", body="x" * (memory.MAX_BODY_CHARS + 1))
        path = self.store.entry_path(entry.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(entry.render(), encoding="utf-8")
        entries, problems = self.store.load()
        self.assertEqual(entries, [])
        self.assertIn("上限", problems[0])

    def test_update_source_round_trips_only_after_a_rewrite(self) -> None:
        plain = make_entry(name="没改过")
        rewritten = make_entry(
            name="改过",
            revision=2,
            updated_session=SESSION_ID,
            updated_turn=4,
        )
        self.store.commit(writes=[plain, rewritten], catalog=[plain, rewritten])
        entries, problems = self.store.load()

        self.assertEqual(problems, [])
        by_id = {entry.id: entry for entry in entries}
        self.assertEqual(by_id[plain.id].updated_session, "")
        self.assertEqual(by_id[rewritten.id].updated_session, SESSION_ID)
        self.assertEqual(by_id[rewritten.id].updated_turn, 4)
        text = self.store.entry_path(plain.id).read_text(encoding="utf-8")
        self.assertNotIn("updated_session", text, "没改过的条目形状不变")
        self.assertIn("updated_session", self.store.entry_path(rewritten.id).read_text(encoding="utf-8"))

    def test_old_entry_without_update_source_still_loads(self) -> None:
        entry = make_entry(name="旧文件")
        path = self.store.entry_path(entry.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(entry.render(), encoding="utf-8")
        entries, problems = self.store.load()
        self.assertEqual(problems, [])
        self.assertEqual(entries[0].updated_turn, 0)

    def test_half_an_update_source_is_rejected(self) -> None:
        entry = make_entry(name="半截来源")
        text = entry.render().replace("---\n\n", "updated_session: " + SESSION_ID + "\n---\n\n")
        path = self.store.entry_path(entry.id)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        entries, problems = self.store.load()
        self.assertEqual(entries, [])
        self.assertIn("updated_turn", problems[0])


class ProjectIdTest(unittest.TestCase):
    def test_same_project_same_id_and_different_projects_differ(self) -> None:
        root = TMP_ROOT / f"memory-{uuid.uuid4().hex}"
        self.addCleanup(shutil.rmtree, root, ignore_errors=True)
        first = root / "a"
        second = root / "b"
        first.mkdir(parents=True)
        second.mkdir()
        self.assertEqual(memory.project_id(first), memory.project_id(str(first)))
        self.assertNotEqual(memory.project_id(first), memory.project_id(second))
        self.assertEqual(len(memory.project_id(first)), 16)


class EvidenceTest(unittest.TestCase):
    def test_ended_turns_are_collected_with_outcome_and_real_text(self) -> None:
        records = [
            user_message(1, "以后用 tab 缩进"),
            assistant_message(1, {"type": "text", "text": "好的"}, {"type": "thinking", "thinking": "想"}),
            end_turn(1),
            user_message(2, "继续"),
            record("tool_result", 2, result={"type": "tool_result", "tool_use_id": "a", "content": "结果" * 500}),
            end_turn(2, "interrupted"),
        ]
        evidence, problems = memory.build_evidence(records, since_turn=0)

        self.assertEqual(problems, [])
        self.assertEqual([item.turn for item in evidence], [1, 2])
        self.assertEqual([item.outcome for item in evidence], ["completed", "interrupted"])
        self.assertIn("用户：以后用 tab 缩进", evidence[0].text)
        self.assertIn("助手：好的", evidence[0].text)
        self.assertNotIn("想", evidence[0].text, "thinking 不提取")
        self.assertIn("中断", evidence[1].text)
        self.assertIn("…（截断）", evidence[1].text)

    def test_unfinished_turn_stops_the_batch(self) -> None:
        records = [
            user_message(1, "第一轮"),
            end_turn(1),
            user_message(2, "做了一半"),
            record("tool_start", 2, tool_use_id="a"),
            user_message(3, "不该被处理"),
            end_turn(3),
        ]
        evidence, problems = memory.build_evidence(records, since_turn=0)
        self.assertEqual([item.turn for item in evidence], [1])
        self.assertTrue(any("第 2 轮没有结束标记" in problem for problem in problems))

    def test_internal_compact_and_memory_inject_records_are_not_evidence(self) -> None:
        records = [
            user_message(1, "真正的问题"),
            user_message(1, "内部综合提示", internal="synthesize"),
            record("compact", 1, messages=[]),
            record("memory_inject", 1, text="注入的记忆正文", items=[]),
            end_turn(1),
        ]
        evidence, _ = memory.build_evidence(records, since_turn=0)
        text = evidence[0].text
        self.assertIn("真正的问题", text)
        self.assertNotIn("内部综合提示", text)
        self.assertNotIn("注入的记忆正文", text)

    def test_progress_starts_after_since_turn(self) -> None:
        records = [user_message(1, "旧"), end_turn(1), user_message(2, "新"), end_turn(2)]
        evidence, _ = memory.build_evidence(records, since_turn=1)
        self.assertEqual([item.turn for item in evidence], [2])

    def test_batch_caps_number_of_turns(self) -> None:
        records = []
        for turn in range(1, 8):
            records += [user_message(turn, f"第 {turn} 轮"), end_turn(turn)]
        evidence, _ = memory.build_evidence(records, since_turn=0, max_turns=3)
        self.assertEqual([item.turn for item in evidence], [1, 2, 3])

    def test_single_oversized_turn_is_left_for_the_next_time(self) -> None:
        # 单条消息会截到 CLIP_USER_CHARS，但一轮里消息很多时仍会超过单批上限
        many = [user_message(2, f"第 {index} 段：" + "长" * 1_900) for index in range(20)]
        records = [user_message(1, "短"), end_turn(1), *many, end_turn(2)]
        evidence, problems = memory.build_evidence(records, since_turn=0)
        self.assertEqual([item.turn for item in evidence], [1])
        self.assertTrue(any("超过单批上限" in problem for problem in problems))


class ManagerTest(unittest.TestCase):
    """发请求的那条路：门槛压到 0，专注提取、更新和整理本身。"""

    def setUp(self) -> None:
        self.base = TMP_ROOT / f"memory-{uuid.uuid4().hex}"
        self.project = self.base / "project"
        self.project.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.events: list[str] = []
        self.model = FakeModel()
        self.manager = memory.MemoryManager(
            project_root=self.project,
            root=self.base / "store",
            emit=self.events.append,
            request=self.model,
        )
        # 这里关心的是「到门槛之后怎么写」，不是门槛本身；门槛另有 TriggerTest。
        patcher = patch.object(memory, "EXTRACT_TRIGGER_TOKENS", 0)
        patcher.start()
        self.addCleanup(patcher.stop)

    def add_entry(self, **kwargs) -> memory.Entry:
        entry = make_entry(**kwargs)
        entries, _ = self.manager.store.load()
        self.manager.store.commit(writes=[entry], catalog=[entry, *entries])
        self.manager.refresh()
        return entry

    def extract(self, records, *, session_id: str = SESSION_ID) -> memory.ExtractionReport:
        return self.manager.extract(records=records, session_id=session_id)

    def test_add_writes_file_catalog_and_progress(self) -> None:
        self.model.extract = json.dumps([add_suggestion(source_turn=1)])
        report = self.extract([user_message(1, "以后用 tab 缩进"), end_turn(1)])

        self.assertEqual(report.added, ["缩进用 tab"])
        self.assertEqual(report.problems, [])
        self.assertEqual(report.processed, [1])
        entries = self.manager.entries
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].source_session, SESSION_ID)
        self.assertEqual(entries[0].source_turn, 1)
        self.assertEqual(entries[0].updated_session, "")
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 1)
        self.assertEqual(self.manager.state.changes_since_consolidation, 1)
        self.assertIn("entries/", self.manager.store.catalog_path.read_text(encoding="utf-8"))
        self.assertIn("memory_extract", self.model.purposes)

    def test_each_suggestion_records_its_own_source_turn(self) -> None:
        self.model.extract = json.dumps([add_suggestion(source_turn=2)])
        records = [
            user_message(1, "第一轮"),
            end_turn(1),
            user_message(2, "以后用 tab 缩进"),
            end_turn(2),
        ]
        report = self.extract(records)
        self.assertEqual(report.added, ["缩进用 tab"])
        self.assertEqual(self.manager.entries[0].source_turn, 2, "不能用这一批的最后一轮顶替")

    def test_source_turn_outside_the_batch_is_skipped(self) -> None:
        self.model.extract = json.dumps([add_suggestion(source_turn=7)])
        report = self.extract([user_message(1, "以后用 tab 缩进"), end_turn(1)])
        self.assertEqual(report.added, [])
        self.assertTrue(any("source_turn 不在这一批里" in note for note in report.skipped))

    def test_missing_source_turn_is_skipped(self) -> None:
        payload = add_suggestion()
        payload.pop("source_turn")
        self.model.extract = json.dumps([payload])
        report = self.extract([user_message(1, "以后用 tab 缩进"), end_turn(1)])
        self.assertEqual(report.added, [])
        self.assertTrue(any("source_turn 必须是整数" in note for note in report.skipped))

    def test_update_bumps_revision_and_records_where_it_came_from(self) -> None:
        original = self.add_entry(name="缩进用 tab", body="旧正文")
        self.model.extract = json.dumps([update_suggestion(original.id, source_turn=2)])
        report = self.extract([user_message(2, "补充一下：行宽 100"), end_turn(2)])

        self.assertEqual(report.updated, ["缩进用 tab"])
        updated = self.manager.entries[0]
        self.assertEqual(updated.id, original.id)
        self.assertEqual(updated.revision, 2)
        self.assertEqual(updated.created, original.created)
        self.assertEqual(updated.source_session, original.source_session)
        self.assertEqual(updated.updated_session, SESSION_ID)
        self.assertEqual(updated.updated_turn, 2, "更新来源是这次修订那一轮")
        self.assertIn("行宽 100", updated.body)
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 2)

    def test_unchanged_update_does_not_bump_revision(self) -> None:
        original = self.add_entry(name="缩进用 tab")
        payload = update_suggestion(
            original.id,
            description=original.description,
            body=original.body,
        )
        self.model.extract = json.dumps([payload])
        report = self.extract([user_message(1, "重复一遍"), end_turn(1)])

        self.assertEqual(report.updated, [])
        self.assertTrue(any("内容没有变化" in note for note in report.skipped))
        self.assertEqual(self.manager.entries[0].revision, 1)

    def test_invalid_suggestions_are_skipped_but_progress_moves(self) -> None:
        self.model.extract = json.dumps(
            [
                {"action": "add", "source_turn": 1, "name": "坏的类型", "type": "nope", "description": "x", "body": "y"},
                {"action": "update", "id": "m-20260101-deadbeef", "source_turn": 1, "name": "不存在", "type": "user", "description": "x", "body": "y"},
            ]
        )
        report = self.extract([user_message(1, "随便说说"), end_turn(1)])

        self.assertEqual(report.added, [])
        self.assertEqual(len(report.skipped), 2)
        self.assertEqual(self.manager.entries, [])
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 1, "空提取成功也要推进进度")

    def test_duplicate_name_is_skipped(self) -> None:
        self.add_entry(name="缩进用 tab")
        self.model.extract = json.dumps([add_suggestion()])
        report = self.extract([user_message(1, "再说一次"), end_turn(1)])
        self.assertEqual(report.added, [])
        self.assertEqual(len(self.manager.entries), 1)
        self.assertTrue(any("同名" in note for note in report.skipped))

    def test_request_failure_keeps_progress(self) -> None:
        self.model.fail = True
        report = self.extract([user_message(1, "记住：用 tab"), end_turn(1)])
        self.assertTrue(any("提取请求失败" in problem for problem in report.problems))
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 0)
        self.assertEqual(self.manager.entries, [])

    def test_non_json_reply_keeps_progress(self) -> None:
        self.model.extract = "我记住了（但没有给 JSON）"
        report = self.extract([user_message(1, "记住：用 tab"), end_turn(1)])
        self.assertTrue(any("不是 JSON" in problem for problem in report.problems))
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 0)

    def test_describe_lists_entries_and_consolidation_progress(self) -> None:
        self.add_entry(name="缩进用 tab")
        lines = self.manager.describe()
        self.assertIn("项目记忆 1 条", lines[0])
        self.assertTrue(any("缩进用 tab" in line for line in lines))
        self.assertTrue(any("距上次整理" in line for line in lines))

    def test_empty_result_advances_progress(self) -> None:
        report = self.extract([user_message(1, "今天天气不错"), end_turn(1)])
        self.assertEqual(report.added, [])
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 1)

    def test_unfinished_turn_is_not_extracted(self) -> None:
        self.model.extract = json.dumps([add_suggestion()])
        records = [user_message(1, "做一半"), record("tool_start", 1, tool_use_id="a")]
        report = self.extract(records)
        self.assertEqual(report.added, [])
        self.assertEqual(self.model.calls, [], "没有可提取的轮次就不发请求")
        self.assertTrue(any("没有结束标记" in problem for problem in report.problems))

    def test_explicit_write_shows_up_as_already_written_in_the_extraction_prompt(self) -> None:
        self.model.extract = "[]"
        log = Log([user_message(1, "记住：以后用 tab 缩进"), end_turn(1)])
        written, failed = self.manager.remember(
            {
                "action": "save",
                "name": "缩进用 tab",
                "type": "user",
                "description": "用户要求 tab 缩进",
                "body": "写代码用 tab，不用空格。",
            },
            log=log,
            session_id=SESSION_ID,
            turn=1,
        )
        self.assertFalse(failed)
        self.assertIn("已记住", written)

        report = self.extract(log.records)
        prompt = self.model.of(memory.EXTRACT_SYSTEM)[0][1]
        self.assertIn("第 1 轮：缩进用 tab", prompt, "批量提取要看到这一轮已经写过什么")
        self.assertFalse(report.deferred)
        self.assertEqual(report.added, [], "工具写过的内容不能在批量提取里再来一条")
        self.assertEqual(len(self.manager.entries), 1)
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 1)

    def test_after_turn_reports_and_consolidates(self) -> None:
        for index in range(10):
            self.add_entry(name=f"记忆 {index}", body=f"正文 {index}")
        self.manager.state.changes_since_consolidation = 10
        self.manager.store.save_state(self.manager.state)
        kept = self.manager.entries[0]
        self.model.consolidate = json.dumps(
            {
                "merges": [
                    {
                        "keep_id": kept.id,
                        "merge_ids": [entry.id for entry in self.manager.entries[1:]],
                        "name": kept.name,
                        "type": kept.type,
                        "description": kept.description,
                        "body": "合并后的正文",
                        "reason": "都是同一类偏好",
                    }
                ],
                "deletes": [],
            }
        )

        report = self.manager.after_turn(log=Log([user_message(3, "随便"), end_turn(3)]), session_id=SESSION_ID)

        self.assertTrue(report.consolidated)
        self.assertEqual(report.consolidated_merged, 9)
        self.assertEqual(report.consolidated_deleted, 0)
        self.assertEqual(len(self.manager.entries), 1)
        self.assertEqual(self.manager.entries[0].body, "合并后的正文")
        self.assertEqual(self.manager.state.changes_since_consolidation, 0)
        self.assertTrue(self.manager.state.last_consolidated_at)
        self.assertFalse(self.manager.due_for_consolidation())
        self.assertTrue(any("合并 9 条、删除 0 条" in event for event in self.events))


class TriggerTest(unittest.TestCase):
    """批量提取的门槛：5 轮或者 1,200 估算 token，先到先触发。"""

    def setUp(self) -> None:
        self.base = TMP_ROOT / f"memory-{uuid.uuid4().hex}"
        self.project = self.base / "project"
        self.project.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.events: list[str] = []
        self.model = FakeModel()
        self.manager = memory.MemoryManager(
            project_root=self.project,
            root=self.base / "store",
            emit=self.events.append,
            request=self.model,
        )

    @staticmethod
    def short_turns(count: int) -> list[session_store.Record]:
        records: list[session_store.Record] = []
        for turn in range(1, count + 1):
            records += [user_message(turn, f"第 {turn} 轮随便聊一句"), end_turn(turn)]
        return records

    def test_one_short_turn_waits_below_the_threshold(self) -> None:
        report = self.manager.after_turn(log=Log(self.short_turns(1)), session_id=SESSION_ID)

        self.assertTrue(report.deferred)
        self.assertEqual(self.model.calls, [], "没到门槛不发请求")
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 0)

    def test_five_pending_turns_trigger_even_when_short(self) -> None:
        report = self.manager.after_turn(log=Log(self.short_turns(5)), session_id=SESSION_ID)

        self.assertFalse(report.deferred)
        self.assertEqual(report.processed, [1, 2, 3, 4, 5])
        self.assertEqual(len(self.model.of(memory.EXTRACT_SYSTEM)), 1)
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 5)

    def test_two_long_turns_can_hit_the_token_threshold_first(self) -> None:
        long = "很长的偏好说明" * 300  # 每条用户消息都被截到 2,000 字符
        records = [
            user_message(1, long),
            end_turn(1),
            user_message(2, long),
            end_turn(2),
        ]
        report = self.manager.after_turn(log=Log(records), session_id=SESSION_ID)

        self.assertFalse(report.deferred)
        self.assertGreaterEqual(report.pending_tokens, memory.EXTRACT_TRIGGER_TOKENS)
        self.assertEqual(report.processed, [1, 2])
        self.assertEqual(len(self.model.of(memory.EXTRACT_SYSTEM)), 1)

    def test_one_batch_per_turn_end_and_the_rest_waits(self) -> None:
        report = self.manager.after_turn(log=Log(self.short_turns(6)), session_id=SESSION_ID)

        self.assertEqual(report.processed, [1, 2, 3, 4, 5], "一批最多 5 轮")
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 5)
        self.assertEqual(len(self.model.of(memory.EXTRACT_SYSTEM)), 1)

    def test_failure_does_not_advance_progress(self) -> None:
        self.model.fail = True
        report = self.manager.after_turn(log=Log(self.short_turns(5)), session_id=SESSION_ID)

        self.assertFalse(report.deferred)
        self.assertTrue(any("提取请求失败" in problem for problem in report.problems))
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 0)

    def test_pending_is_recomputed_from_the_log_and_saved_progress(self) -> None:
        # 恢复会话时没有额外的 token 计数：进度之后的轮次重新读日志、重新估算
        records = self.short_turns(6)
        self.manager.state.sessions[SESSION_ID] = 2
        self.manager.store.save_state(self.manager.state)

        report = self.manager.after_turn(log=Log(records), session_id=SESSION_ID)
        self.assertTrue(report.deferred, "只剩 4 轮、token 不够，等攒够再处理")
        self.assertEqual(report.pending_turns, 4)
        self.assertEqual(self.model.calls, [])

        self.manager.state.sessions[SESSION_ID] = 1
        self.manager.store.save_state(self.manager.state)
        report = self.manager.after_turn(log=Log(records), session_id=SESSION_ID)
        self.assertFalse(report.deferred)
        self.assertEqual(report.processed, [2, 3, 4, 5, 6])

    def test_extraction_prompt_states_the_bar_and_source_rules(self) -> None:
        prompt = memory.extraction_prompt([], memory.build_evidence(self.short_turns(2), since_turn=0)[0])
        for needle in ("门槛", "宁少不多", "助手自己的建议", "source_turn", "update 改写同一条"):
            self.assertIn(needle, prompt)

    def test_save_failure_keeps_progress_and_reports(self) -> None:
        self.model.extract = json.dumps([add_suggestion()])
        with patch.object(
            self.manager.store, "commit", side_effect=memory.MemoryStoreError("磁盘满了")
        ):
            report = self.manager.after_turn(log=Log(self.short_turns(5)), session_id=SESSION_ID)

        self.assertEqual(report.added, [])
        self.assertTrue(any("保存记忆失败" in problem for problem in report.problems))
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 0)
        self.assertEqual(self.manager.entries, [])

    def test_thresholds_are_exposed_as_internal_constants(self) -> None:
        self.assertEqual(memory.EXTRACT_TRIGGER_TOKENS, 1_200)
        self.assertEqual(memory.EXTRACT_TRIGGER_TURNS, 5)


class MemoryToolTest(unittest.TestCase):
    """明确要求记忆：当场写，来源只能是当前轮已经落盘的用户消息。"""

    def setUp(self) -> None:
        self.base = TMP_ROOT / f"memory-{uuid.uuid4().hex}"
        self.project = self.base / "project"
        self.project.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.events: list[str] = []
        self.model = FakeModel()
        self.manager = memory.MemoryManager(
            project_root=self.project,
            root=self.base / "store",
            emit=self.events.append,
            request=self.model,
        )

    def remember(self, log, **overrides) -> tuple[str, bool]:
        args = {
            "action": "save",
            "name": "缩进用 tab",
            "type": "user",
            "description": "用户要求 tab 缩进",
            "body": "写代码用 tab，不用空格。",
        }
        args.update(overrides)
        return self.manager.remember(args, log=log, session_id=SESSION_ID, turn=1)

    def test_add_writes_immediately_and_does_not_touch_progress(self) -> None:
        log = Log([user_message(1, "记住：以后用 tab 缩进"), end_turn(1)])
        text, failed = self.remember(log)

        self.assertFalse(failed)
        self.assertIn("已记住", text)
        entries = self.manager.entries
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].source_session, SESSION_ID)
        self.assertEqual(entries[0].source_turn, 1)
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 0, "明确写入不推进批量进度")
        self.assertEqual(self.manager.state.changes_since_consolidation, 1)
        self.assertTrue(self.manager.store.entry_path(entries[0].id).is_file())

    def test_same_name_updates_the_original_entry(self) -> None:
        log = Log([user_message(1, "记住：以后用 tab 缩进"), end_turn(1)])
        self.remember(log)
        original = self.manager.entries[0]

        log.records.append(user_message(2, "改成行宽 100"))
        log.records.append(end_turn(2))
        text, failed = self.manager.remember(
            {
                "action": "save",
                "name": "缩进用 tab",
                "type": "user",
                "description": "用户要求 tab 缩进（补充）",
                "body": "写 Python 用 tab，行宽 100。",
            },
            log=log,
            session_id=SESSION_ID,
            turn=2,
        )

        self.assertFalse(failed)
        self.assertIn("已更新", text)
        updated = self.manager.entries[0]
        self.assertEqual(updated.id, original.id)
        self.assertEqual(updated.revision, 2)
        self.assertEqual(updated.updated_session, SESSION_ID)
        self.assertEqual(updated.updated_turn, 2)
        self.assertIn("行宽 100", updated.body)
        self.assertTrue(any("修订来自第 2 轮" in line for line in self.manager.describe()))

    def test_update_by_id_and_unknown_id(self) -> None:
        log = Log([user_message(1, "记住：以后用 tab 缩进"), end_turn(1)])
        self.remember(log)
        entry = self.manager.entries[0]

        text, failed = self.manager.remember(
            {
                "action": "save",
                "id": entry.id,
                "name": "缩进",
                "type": "user",
                "description": "改个名字",
                "body": "正文换了。",
            },
            log=log,
            session_id=SESSION_ID,
            turn=1,
        )
        self.assertFalse(failed)
        self.assertEqual(self.manager.entries[0].revision, 2)

        text, failed = self.manager.remember(
            {
                "action": "save",
                "id": "m-20260101-deadbeef",
                "name": "不存在",
                "type": "user",
                "description": "x",
                "body": "y",
            },
            log=log,
            session_id=SESSION_ID,
            turn=1,
        )
        self.assertTrue(failed)
        self.assertIn("没有这条记忆", text)
        self.assertEqual(len(self.manager.entries), 1)

    def test_list_is_read_only(self) -> None:
        log = Log([user_message(1, "记住：以后用 tab 缩进"), end_turn(1)])
        self.remember(log)
        before = self.manager.store.state_path.read_text(encoding="utf-8")

        text, failed = self.manager.remember({"action": "list"}, log=log, session_id=SESSION_ID, turn=1)

        self.assertFalse(failed)
        self.assertIn("缩进用 tab", text)
        self.assertIn(self.manager.entries[0].id, text)
        self.assertEqual(self.manager.store.state_path.read_text(encoding="utf-8"), before)

    def test_without_a_log_nothing_is_written(self) -> None:
        text, failed = self.remember(None)
        self.assertTrue(failed)
        self.assertIn("没有当前轮的会话记录", text)
        self.assertEqual(self.manager.entries, [])

    def test_source_must_be_a_persisted_user_message_in_this_turn(self) -> None:
        no_user = Log([end_turn(1)])
        text, failed = self.remember(no_user)
        self.assertTrue(failed)
        self.assertIn("没有落盘的用户消息", text)

        other_turn = Log([user_message(2, "第 2 轮才说的"), end_turn(2)])
        text, failed = self.remember(other_turn)
        self.assertTrue(failed)
        self.assertEqual(self.manager.entries, [])

    def test_internal_prompt_is_not_a_source(self) -> None:
        log = Log([user_message(1, "内部提示", internal="synthesize"), end_turn(1)])
        text, failed = self.remember(log)
        self.assertTrue(failed)
        self.assertEqual(self.manager.entries, [])

    def test_invalid_fields_are_rejected_before_writing(self) -> None:
        log = Log([user_message(1, "记住：以后用 tab 缩进"), end_turn(1)])
        text, failed = self.remember(log, type="nope")
        self.assertTrue(failed)
        self.assertIn("不认识的 type", text)
        self.assertEqual(self.manager.entries, [])

        text, failed = self.remember(log, body="   ")
        self.assertTrue(failed)
        self.assertIn("body 是空的", text)

    def test_same_content_is_not_a_new_revision(self) -> None:
        log = Log([user_message(1, "记住：以后用 tab 缩进"), end_turn(1)])
        self.remember(log)
        text, failed = self.remember(log)

        self.assertFalse(failed)
        self.assertIn("没有变化", text)
        self.assertEqual(self.manager.entries[0].revision, 1)

    def test_tool_module_refuses_when_not_bound(self) -> None:
        memory_tool.bind(None)
        text, failed = memory_tool.run({"action": "save", "name": "x", "type": "user", "description": "y", "body": "z"})
        self.assertTrue(failed)
        self.assertIn("还没接上", text)

        memory_tool.bind(lambda args: ("已记住「测试」", False))
        self.addCleanup(memory_tool.bind, None)
        text, failed = memory_tool.run({"action": "save"})
        self.assertFalse(failed)
        self.assertEqual(text, "已记住「测试」")


class ConsolidationTest(unittest.TestCase):
    """整理：显式合并／删除，没提到的保留；有一处不对就整次放弃。"""

    def setUp(self) -> None:
        self.base = TMP_ROOT / f"memory-{uuid.uuid4().hex}"
        self.project = self.base / "project"
        self.project.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.events: list[str] = []
        self.model = FakeModel()
        self.manager = memory.MemoryManager(
            project_root=self.project,
            root=self.base / "store",
            emit=self.events.append,
            request=self.model,
        )
        for index in range(10):
            entry = make_entry(name=f"记忆 {index}", body=f"正文 {index}")
            entries, _ = self.manager.store.load()
            self.manager.store.commit(writes=[entry], catalog=[entry, *entries])
        self.manager.refresh()
        self.manager.state.changes_since_consolidation = 10
        self.manager.store.save_state(self.manager.state)

    def entries(self) -> list[memory.Entry]:
        return self.manager.entries

    def merge_payload(self, keep: memory.Entry, merged: list[memory.Entry], **overrides) -> dict:
        item = {
            "keep_id": keep.id,
            "merge_ids": [entry.id for entry in merged],
            "name": keep.name,
            "type": keep.type,
            "description": keep.description,
            "body": "合并后的正文",
            "reason": "同一类偏好",
        }
        item.update(overrides)
        return {"merges": [item], "deletes": []}

    def test_unmentioned_entries_are_kept(self) -> None:
        keep = self.entries()[0]
        self.model.consolidate = json.dumps(self.merge_payload(keep, [self.entries()[1]]))
        report = self.manager.consolidate(session_id=SESSION_ID)

        self.assertTrue(report.done)
        self.assertEqual(report.merged, 1)
        self.assertEqual(report.deleted, 0)
        self.assertEqual(len(self.entries()), 9, "没被提到的 8 条要保留")

    def test_explicit_delete_and_counts(self) -> None:
        doomed = self.entries()[1]
        self.model.consolidate = json.dumps(
            {
                "merges": [],
                "deletes": [{"id": doomed.id, "reason": "已被新要求取代"}],
            }
        )
        report = self.manager.after_turn(
            log=Log([user_message(11, "随便聊一句"), end_turn(11)]),
            session_id=SESSION_ID,
        )

        self.assertTrue(report.consolidated)
        self.assertEqual((report.consolidated_merged, report.consolidated_deleted), (0, 1))
        self.assertEqual(len(self.entries()), 9)
        self.assertFalse(self.manager.store.entry_path(doomed.id).exists())
        self.assertTrue(any("合并 0 条、删除 1 条" in event for event in self.events))

    def test_merge_keeps_creation_source_and_does_not_claim_a_new_one(self) -> None:
        keep = self.entries()[0]
        self.model.consolidate = json.dumps(self.merge_payload(keep, [self.entries()[1]]))
        self.manager.consolidate(session_id=SESSION_ID)

        merged = next(entry for entry in self.entries() if entry.id == keep.id)
        self.assertEqual(merged.revision, keep.revision + 1)
        self.assertEqual(merged.source_session, keep.source_session)
        self.assertEqual(merged.source_turn, keep.source_turn)
        self.assertEqual(merged.updated_session, "", "整理不是新的要求来源")

    def test_empty_plan_finishes_and_resets_the_counter(self) -> None:
        self.model.consolidate = json.dumps({"merges": [], "deletes": []})
        report = self.manager.consolidate(session_id=SESSION_ID)

        self.assertTrue(report.done)
        self.assertEqual((report.merged, report.deleted), (0, 0))
        self.assertEqual(self.manager.state.changes_since_consolidation, 0)

    def test_unknown_id_abandons_the_whole_consolidation(self) -> None:
        before = [(entry.id, entry.revision) for entry in self.entries()]
        keep = self.entries()[0]
        payload = self.merge_payload(keep, [self.entries()[1]])
        payload["deletes"] = [{"id": "m-20260101-deadbeef", "reason": "不存在"}]
        self.model.consolidate = json.dumps(payload)

        report = self.manager.consolidate(session_id=SESSION_ID)

        self.assertFalse(report.done)
        self.assertTrue(any("不在" in problem for problem in report.problems))
        self.assertEqual([(entry.id, entry.revision) for entry in self.entries()], before, "一条都没改")
        self.assertEqual(self.manager.state.changes_since_consolidation, 10, "失败不重置变更计数")

    def test_missing_reason_abandons_the_whole_consolidation(self) -> None:
        keep = self.entries()[0]
        payload = {
            "merges": [],
            "deletes": [{"id": self.entries()[1].id}],
        }
        self.model.consolidate = json.dumps(payload)

        report = self.manager.consolidate(session_id=SESSION_ID)

        self.assertFalse(report.done)
        self.assertTrue(any("reason" in problem for problem in report.problems))
        self.assertEqual(len(self.entries()), 10)

    def test_missing_field_abandons_the_whole_consolidation(self) -> None:
        keep = self.entries()[0]
        payload = self.merge_payload(keep, [self.entries()[1]], body="")
        self.model.consolidate = json.dumps(payload)

        report = self.manager.consolidate(session_id=SESSION_ID)

        self.assertFalse(report.done)
        self.assertEqual(self.manager.entries[0].revision, keep.revision)
        self.assertEqual(len(self.entries()), 10)

    def test_same_id_in_two_places_abandons_the_whole_consolidation(self) -> None:
        keep = self.entries()[0]
        other = self.entries()[1]
        payload = self.merge_payload(keep, [other])
        payload["deletes"] = [{"id": other.id, "reason": "两边都写了"}]
        self.model.consolidate = json.dumps(payload)

        report = self.manager.consolidate(session_id=SESSION_ID)

        self.assertFalse(report.done)
        self.assertTrue(any("两处" in problem for problem in report.problems))
        self.assertEqual(len(self.entries()), 10)

    def test_non_object_reply_abandons(self) -> None:
        self.model.consolidate = "[]"
        report = self.manager.consolidate(session_id=SESSION_ID)
        self.assertFalse(report.done)
        self.assertTrue(any("不是 JSON 对象" in problem for problem in report.problems))

    def test_store_failure_reports_and_keeps_the_change_counter(self) -> None:
        keep = self.entries()[0]
        self.model.consolidate = json.dumps(self.merge_payload(keep, [self.entries()[1]]))
        with patch.object(
            self.manager.store, "commit", side_effect=memory.MemoryStoreError("磁盘满了")
        ):
            report = self.manager.consolidate(session_id=SESSION_ID)

        self.assertFalse(report.done)
        self.assertTrue(any("保存整理结果失败" in problem for problem in report.problems))
        self.assertIn("只写进去一部分", report.problems[-1])
        self.assertEqual(self.manager.state.changes_since_consolidation, 10, "失败不清零，下次重来")
        self.assertEqual(len(self.entries()), 10)


class SelectionTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / f"memory-{uuid.uuid4().hex}"
        self.project = self.base / "project"
        self.project.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.events: list[str] = []
        self.model = FakeModel()
        self.manager = memory.MemoryManager(
            project_root=self.project,
            root=self.base / "store",
            emit=self.events.append,
            request=self.model,
        )

    def add(self, name: str, description: str = "简介", updated: str = "2026-11-15T10:00:00+08:00") -> memory.Entry:
        entry = make_entry(name=name, description=description, updated=updated)
        entries, _ = self.manager.store.load()
        self.manager.store.commit(writes=[entry], catalog=[entry, *entries])
        self.manager.refresh()
        return entry

    def test_model_selection_maps_indices(self) -> None:
        newest = self.add("新记忆", updated="2026-11-15T12:00:00+08:00")
        self.add("旧记忆", updated="2026-11-14T12:00:00+08:00")
        self.model.select = "[0]"
        chosen = self.manager.select("这次任务是什么")
        self.assertEqual([entry.id for entry in chosen], [newest.id])
        self.assertTrue(any("● 记忆 1 条：新记忆" in event for event in self.events))
        self.assertIn("memory_select", self.model.purposes)

    def test_selection_caps_at_five(self) -> None:
        for index in range(8):
            self.add(f"记忆 {index}", updated=f"2026-11-15T0{index}:00:00+08:00")
        self.model.select = json.dumps(list(range(8)))
        chosen = self.manager.select("问题")
        self.assertEqual(len(chosen), memory.MAX_SELECTION)

    def test_model_failure_falls_back_to_keywords(self) -> None:
        self.add("缩进用 tab", description="写代码用 tab 不用空格")
        self.add("测试入口", description="跑测试用 python -m unittest")
        self.model.fail = True
        chosen = self.manager.select("缩进到底用 tab 还是空格？")
        self.assertEqual([entry.name for entry in chosen], ["缩进用 tab"])

    def test_no_entries_makes_no_request(self) -> None:
        self.assertEqual(self.manager.select("问题"), [])
        self.assertEqual(self.model.calls, [])


if __name__ == "__main__":
    unittest.main()
