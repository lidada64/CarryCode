"""项目记忆：存储、原始日志读取、提取、筛选与整理。"""

from __future__ import annotations

import json
import shutil
import unittest
import uuid
from pathlib import Path

from carrycode import memory, session_store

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


class FakeModel:
    """按 system 提示分派回复，顺便记下每次请求。"""

    def __init__(self, *, select="[]", extract="[]", consolidate="[]") -> None:
        self.select = select
        self.extract = extract
        self.consolidate = consolidate
        self.calls: list[tuple[str, str]] = []
        self.fail = False

    def __call__(self, messages, system, tools):
        self.calls.append((system, messages[0]["content"][0]["text"]))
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

    def add_entry(self, **kwargs) -> memory.Entry:
        entry = make_entry(**kwargs)
        entries, _ = self.manager.store.load()
        self.manager.store.commit(writes=[entry], catalog=[entry, *entries])
        self.manager.refresh()
        return entry

    def extract(self, records, *, session_id: str = SESSION_ID) -> memory.ExtractionReport:
        return self.manager.extract(records=records, session_id=session_id, source_turn=1)

    def test_add_writes_file_catalog_and_progress(self) -> None:
        self.model.extract = json.dumps(
            [
                {
                    "action": "add",
                    "name": "缩进用 tab",
                    "type": "user",
                    "description": "用户要求 tab 缩进",
                    "body": "写代码用 tab，不用空格。",
                }
            ]
        )
        report = self.extract([user_message(1, "以后用 tab 缩进"), end_turn(1)])

        self.assertEqual(report.added, ["缩进用 tab"])
        self.assertEqual(report.problems, [])
        self.assertEqual(report.processed, [1])
        entries = self.manager.entries
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].source_session, SESSION_ID)
        self.assertEqual(entries[0].source_turn, 1)
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 1)
        self.assertEqual(self.manager.state.changes_since_consolidation, 1)
        self.assertIn("entries/", self.manager.store.catalog_path.read_text(encoding="utf-8"))

    def test_update_bumps_revision_and_keeps_origin(self) -> None:
        original = self.add_entry(name="缩进用 tab", body="旧正文")
        self.model.extract = json.dumps(
            [
                {
                    "action": "update",
                    "id": original.id,
                    "name": "缩进用 tab",
                    "type": "user",
                    "description": "用户要求 tab 缩进（更新）",
                    "body": "新正文：除了 tab，还要求行宽 100。",
                }
            ]
        )
        report = self.extract([user_message(2, "补充一下：行宽 100"), end_turn(2)])

        self.assertEqual(report.updated, ["缩进用 tab"])
        updated = self.manager.entries[0]
        self.assertEqual(updated.id, original.id)
        self.assertEqual(updated.revision, 2)
        self.assertEqual(updated.created, original.created)
        self.assertEqual(updated.source_session, original.source_session)
        self.assertIn("行宽 100", updated.body)
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 2)

    def test_invalid_suggestions_are_skipped_but_progress_moves(self) -> None:
        self.model.extract = json.dumps(
            [
                {"action": "add", "name": "坏的类型", "type": "nope", "description": "x", "body": "y"},
                {"action": "update", "id": "m-20260101-deadbeef", "name": "不存在", "type": "user", "description": "x", "body": "y"},
            ]
        )
        report = self.extract([user_message(1, "随便说说"), end_turn(1)])

        self.assertEqual(report.added, [])
        self.assertEqual(len(report.skipped), 2)
        self.assertEqual(self.manager.entries, [])
        self.assertEqual(self.manager.state.processed_through(SESSION_ID), 1, "空提取成功也要推进进度")

    def test_duplicate_name_is_skipped(self) -> None:
        self.add_entry(name="缩进用 tab")
        self.model.extract = json.dumps(
            [{"action": "add", "name": "缩进用 tab", "type": "user", "description": "重复", "body": "重复"}]
        )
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
        self.model.extract = json.dumps(
            [{"action": "add", "name": "半截结论", "type": "project", "description": "x", "body": "y"}]
        )
        records = [user_message(1, "做一半"), record("tool_start", 1, tool_use_id="a")]
        report = self.extract(records)
        self.assertEqual(report.added, [])
        self.assertEqual(self.model.calls, [], "没有可提取的轮次就不发请求")
        self.assertTrue(any("没有结束标记" in problem for problem in report.problems))

    def test_after_turn_reports_and_consolidates(self) -> None:
        for index in range(10):
            self.add_entry(name=f"记忆 {index}", body=f"正文 {index}")
        self.manager.state.changes_since_consolidation = 10
        self.manager.store.save_state(self.manager.state)
        kept = self.manager.entries[0]
        self.model.consolidate = json.dumps(
            [
                {
                    "id": kept.id,
                    "merge_ids": [entry.id for entry in self.manager.entries[1:]],
                    "name": kept.name,
                    "type": kept.type,
                    "description": kept.description,
                    "body": "合并后的正文",
                }
            ]
        )

        class Log:
            def read(self):
                return [user_message(3, "随便"), end_turn(3)]

        report = self.manager.after_turn(log=Log(), session_id=SESSION_ID, turn=3)

        self.assertTrue(report.consolidated)
        self.assertEqual(len(self.manager.entries), 1)
        self.assertEqual(self.manager.entries[0].body, "合并后的正文")
        self.assertEqual(self.manager.state.changes_since_consolidation, 0)
        self.assertTrue(self.manager.state.last_consolidated_at)
        self.assertFalse(self.manager.due_for_consolidation())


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
