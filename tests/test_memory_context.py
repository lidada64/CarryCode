"""项目记忆的注入块：拼装、版本判定、日志重放与压缩后重排。"""

from __future__ import annotations

import json
import shutil
import unittest
import uuid
from pathlib import Path

from carrycode import compact, memory, memory_context, session_history, session_store

TMP_ROOT = Path(__file__).resolve().parent / ".tmp"
SESSION_ID = "20261114-151611-d048b40b"
MEMORY_ID = "m-20261115-ab12cd34"


def entry(
    *,
    name: str = "缩进用 tab",
    body: str = "写代码用 tab，不用空格。",
    kind: str = "user",
    revision: int = 1,
    memory_id: str = MEMORY_ID,
) -> memory.Entry:
    return memory.Entry(
        id=memory_id,
        name=name,
        description="用户要求 tab 缩进",
        type=kind,
        body=body,
        created="2026-11-15T09:00:00+08:00",
        updated="2026-11-15T10:00:00+08:00",
        revision=revision,
        source_session=SESSION_ID,
        source_turn=2,
    )


def user_block(text: str) -> dict:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def header_record() -> session_store.Record:
    return session_store.Record(
        1,
        {"v": 1, "type": "session", "id": SESSION_ID, "cwd": "D:/demo", "created_at": "2026-11-15T10:00:00+08:00"},
    )


def memory_record(turn: int, text: str, revision: int = 1) -> session_store.Record:
    return session_store.Record(
        2,
        {
            "v": 1,
            "type": "memory_inject",
            "turn": turn,
            "text": text,
            "items": [{"id": MEMORY_ID, "revision": revision, "name": "缩进用 tab"}],
        },
    )


class RenderTest(unittest.TestCase):
    def test_block_carries_source_type_and_body(self) -> None:
        text, items = memory_context.render([entry()])

        self.assertIn("项目记忆", text)
        self.assertIn("缩进用 tab", text)
        self.assertIn("修订 1", text)
        self.assertIn(f"会话 {SESSION_ID} 第 2 轮", text)
        self.assertIn("写代码用 tab，不用空格。", text)
        self.assertLess(text.index("优先级低"), text.index("缩进用 tab"))
        self.assertEqual(items, [{"id": MEMORY_ID, "revision": 1, "name": "缩进用 tab"}])

    def test_new_revision_says_what_it_replaces(self) -> None:
        text, _ = memory_context.render(
            [entry(revision=2, body="改成行宽 100。")],
            supersedes={MEMORY_ID: 1},
        )
        self.assertIn("替代此前的修订 1", text)

    def test_rewritten_entry_names_both_sources(self) -> None:
        rewritten = memory.Entry(
            id=MEMORY_ID,
            name="缩进用 tab",
            description="用户要求 tab 缩进",
            type="user",
            body="写代码用 tab，行宽 100。",
            created="2026-11-15T09:00:00+08:00",
            updated="2026-11-15T11:00:00+08:00",
            revision=2,
            source_session=SESSION_ID,
            source_turn=2,
            updated_session="20261115-120000-aaaaaaaa",
            updated_turn=5,
        )
        text, _ = memory_context.render([rewritten])

        self.assertIn(f"首次记录：会话 {SESSION_ID} 第 2 轮", text)
        self.assertIn("本次修订来自会话 20261115-120000-aaaaaaaa 第 5 轮", text)

    def test_budget_drops_whole_entries_never_halves_one(self) -> None:
        first = entry(body="一" * 400)
        second = entry(name="第二条", memory_id="m-20261115-11111111", body="二" * 400)
        text, items = memory_context.render([first, second], limit=700)

        self.assertEqual([item["name"] for item in items], ["缩进用 tab"])
        self.assertIn("还有 1 条因长度上限", text)
        self.assertNotIn("二二二", text)

    def test_zero_budget_renders_nothing(self) -> None:
        self.assertEqual(memory_context.render([entry()], limit=0), ("", []))


class VersionTest(unittest.TestCase):
    def test_same_revision_is_not_injected_twice(self) -> None:
        context = memory_context.MemoryContext()
        messages: list = []
        block = context.inject(messages, [entry()], turn=1)
        assert block is not None
        messages.append(user_block(block.text))

        self.assertIsNone(context.inject(messages, [entry()], turn=2))
        self.assertEqual(context.versions(messages), {MEMORY_ID: 1})

    def test_new_revision_appends_and_marks_the_old_one(self) -> None:
        context = memory_context.MemoryContext()
        messages: list = []
        first = context.inject(messages, [entry()], turn=1)
        assert first is not None
        messages.append(user_block(first.text))

        second = context.inject(messages, [entry(revision=2, body="新正文")], turn=2)

        assert second is not None
        messages.append(user_block(second.text))
        self.assertIn("替代此前的修订 1", second.text)
        self.assertEqual([item["revision"] for item in second.items], [2])
        self.assertEqual(context.versions(messages), {MEMORY_ID: 2}, "新版替换旧版的版本号")
        self.assertEqual(len(context.active_texts(messages)), 2, "旧块保留，不改写历史")

    def test_rebase_forgets_blocks_that_are_no_longer_present(self) -> None:
        context = memory_context.MemoryContext()
        block = context.inject([], [entry()], turn=1)
        assert block is not None

        context.rebase([user_block("只剩这一条")])

        self.assertEqual(context.blocks, ())
        self.assertEqual(context.reinject_text([user_block(block.text)]), "")

    def test_load_restores_text_and_versions(self) -> None:
        history_blocks = [
            {"text": "旧块正文", "items": [{"id": MEMORY_ID, "revision": 3, "name": "缩进用 tab"}], "turn": 4}
        ]
        context = memory_context.MemoryContext()
        context.load(history_blocks)

        self.assertEqual(context.reinject_text([user_block("旧块正文")]), "旧块正文")
        self.assertEqual(context.versions([user_block("旧块正文")]), {MEMORY_ID: 3})


class RecordTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / f"memory-{uuid.uuid4().hex}"
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.store = session_store.SessionStore(self.base / "workspace", root=self.base / "sessions")
        self.log = self.store.create(model="test")
        self.addCleanup(self.log.close)

    def test_memory_record_round_trips(self) -> None:
        turn = self.log.begin_turn()
        self.log.append(session_store.message_record(turn, user_block("问题")))
        self.log.append(
            session_store.memory_inject_record(turn, "记忆正文", [{"id": MEMORY_ID, "revision": 1, "name": "x"}])
        )
        self.log.append(session_store.turn_end_record(turn, "completed"))

        records = session_store.read_records(self.log.path).records
        memory_records = [record.data for record in records if record.data.get("type") == "memory_inject"]
        self.assertEqual(len(memory_records), 1)
        self.assertEqual(memory_records[0]["text"], "记忆正文")
        self.assertEqual(memory_records[0]["items"][0]["revision"], 1)

    def test_empty_text_is_rejected_before_writing(self) -> None:
        with self.assertRaises(ValueError):
            self.log.append(session_store.memory_inject_record(1, "   ", []))


class RebuildTest(unittest.TestCase):
    def rebuild(self, records):
        return session_history.rebuild(records)

    def test_memory_block_is_replayed_verbatim(self) -> None:
        history = self.rebuild(
            [
                header_record(),
                session_store.Record(2, session_store.message_record(1, user_block("问题"))),
                memory_record(1, "记忆块正文"),
                session_store.Record(4, session_store.turn_end_record(1, "completed")),
            ]
        )

        self.assertEqual(history.messages[0]["content"][0]["text"], "问题")
        self.assertEqual(history.messages[0]["content"][1]["text"], "记忆块正文")
        self.assertEqual(len(history.memory_blocks), 1)
        self.assertEqual(history.memory_blocks[0]["items"][0]["id"], MEMORY_ID)
        kinds = [item.kind for view in history.turns for item in view.items]
        self.assertIn("memory", kinds)

    def test_compaction_keeps_only_blocks_in_the_snapshot(self) -> None:
        snapshot = [user_block("摘要 + 记忆块 B")]
        history = self.rebuild(
            [
                header_record(),
                session_store.Record(2, session_store.message_record(1, user_block("问题"))),
                memory_record(1, "记忆块 A"),
                session_store.Record(4, session_store.compact_record(1, snapshot)),
                session_store.Record(5, session_store.turn_end_record(1, "completed")),
                session_store.Record(6, session_store.message_record(2, user_block("问题二"))),
                memory_record(2, "记忆块 B"),
                session_store.Record(8, session_store.turn_end_record(2, "completed")),
            ]
        )

        self.assertEqual(history.messages[0]["content"][-1]["text"], "记忆块 B")
        self.assertIn("摘要 + 记忆块 B", history.messages[0]["content"][0]["text"])
        self.assertEqual([block["text"] for block in history.memory_blocks], ["记忆块 B"])

    def test_unknown_memory_items_are_a_structural_error(self) -> None:
        bad = session_store.Record(
            2,
            {"v": 1, "type": "memory_inject", "turn": 1, "text": "正文", "items": [{"id": MEMORY_ID, "revision": 0}]},
        )
        with self.assertRaises(session_history.HistoryError):
            self.rebuild(
                [
                    header_record(),
                    session_store.Record(2, session_store.message_record(1, user_block("问题"))),
                    bad,
                ]
            )


class StripTest(unittest.TestCase):
    def test_only_the_exact_block_is_removed(self) -> None:
        messages = [
            {"role": "user", "content": [{"type": "text", "text": "用户问题"}, {"type": "text", "text": "记忆正文"}]},
            {"role": "assistant", "content": [{"type": "text", "text": "回答"}]},
        ]
        stripped = compact.strip_memory(messages, ["记忆正文"])
        self.assertEqual(stripped[0]["content"], [{"type": "text", "text": "用户问题"}])
        self.assertEqual(stripped[1], messages[1])

    def test_message_that_only_held_memory_disappears(self) -> None:
        messages = [{"role": "user", "content": [{"type": "text", "text": "记忆正文"}]}]
        self.assertEqual(compact.strip_memory(messages, ["记忆正文"]), [])

    def test_no_texts_returns_a_shallow_copy(self) -> None:
        messages = [user_block("问题")]
        stripped = compact.strip_memory(messages, [])
        self.assertEqual(stripped, messages)
        self.assertIsNot(stripped, messages)


class CompressWithMemoryTest(unittest.TestCase):
    BUDGET = compact.Budget(window=10_000, max_output=1_000, effective=9_000, source="测试")

    def make_messages(self, memory_text: str) -> list[dict]:
        messages: list[dict] = []
        for index in range(7):
            messages.append(user_block(f"任务 {index}：" + "x" * 900))
            messages.append(
                {"role": "assistant", "content": [{"type": "text", "text": f"回答 {index}：" + "y" * 1900}]}
            )
        # 记忆块挂在最早的一条用户消息里，所以它一定在摘要输入那一段
        messages[0]["content"].append({"type": "text", "text": memory_text})
        return messages

    def test_memory_never_enters_the_summary_and_is_put_after_it(self) -> None:
        context = memory_context.MemoryContext()
        block = context.inject([], [entry()], turn=1)
        assert block is not None
        memory_text = block.text
        messages = self.make_messages(memory_text)
        prompts: list[list] = []

        def request(payload, system, tools):
            prompts.append(payload)
            return {"content": [{"type": "text", "text": "摘要正文"}]}

        result = compact.compress(
            messages,
            request,
            self.BUDGET,
            compact.Estimator(),
            strip_texts=[memory_text],
            inject_text=memory_text,
        )

        assert result is not None
        prompt_text = prompts[0][0]["content"][0]["text"]
        self.assertNotIn(memory_text, prompt_text, "旧注入不进摘要输入")

        def texts_of(items):
            return "\n".join(
                block["text"]
                for message in items
                for block in message.get("content") or []
                if isinstance(block, dict) and block.get("type") == "text"
            )

        self.assertNotIn(memory_text, texts_of(result[1:]), "尾段里也不能残留")
        self.assertEqual(texts_of(result).count(memory_text), 1, "同一块记忆只出现一次")
        self.assertIn("[上下文压缩]", result[0]["content"][0]["text"])
        self.assertIn("旧的项目记忆注入块已从压缩输入里移除", result[0]["content"][0]["text"])
        texts = [b["text"] for b in result[0]["content"] if b.get("type") == "text"]
        memory_index = next(index for index, text in enumerate(texts) if memory_text in text)
        self.assertGreater(memory_index, 0, "记忆块在摘要之后")
        self.assertIn("摘要正文", texts[0])

        # 压缩换过历史之后，注入集合里只剩重新放进去的那一块
        context.rebase(result)
        self.assertEqual(context.reinject_text(result), memory_text)


if __name__ == "__main__":
    unittest.main()
