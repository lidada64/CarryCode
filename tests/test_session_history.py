"""恢复投影：模型 messages 与展示条目都从同一份记录算出来。

这里不碰文件、不联网、不打印：全部用合成记录验证配对、中断占位、压缩快照和报错。

跑法（在 CarryCode 仓库根）：

    python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import json
import unittest

from carrycode import goal_context, plan_context
from carrycode.session_history import (
    NOT_STARTED,
    UNKNOWN,
    HistoryError,
    append_message,
    rebuild,
)
from carrycode.session_store import Record

SESSION_ID = "20260405-153012-deadbeef"
HEADER = {
    "v": 1,
    "type": "session",
    "id": SESSION_ID,
    "cwd": r"C:\work",
    "created_at": "2026-04-05T15:30:12+08:00",
}


def log(*entries: dict) -> list[Record]:
    return [Record(index + 1, data) for index, data in enumerate([HEADER, *entries])]


def user(turn: int, text: str, internal: str = "") -> dict:
    record = {
        "v": 1,
        "type": "message",
        "turn": turn,
        "message": {"role": "user", "content": [{"type": "text", "text": text}]},
    }
    if internal:
        record["internal"] = internal
    return record


def assistant(turn: int, *blocks: dict) -> dict:
    return {
        "v": 1,
        "type": "message",
        "turn": turn,
        "message": {"role": "assistant", "content": list(blocks)},
    }


def text(value: str) -> dict:
    return {"type": "text", "text": value}


def tool_use(tool_id: str, name: str, arguments: dict | None = None) -> dict:
    return {"type": "tool_use", "id": tool_id, "name": name, "input": arguments or {}}


def start(turn: int, tool_id: str) -> dict:
    return {"v": 1, "type": "tool_start", "turn": turn, "tool_use_id": tool_id}


def result(turn: int, tool_id: str, content: str, is_error: bool = False) -> dict:
    return {
        "v": 1,
        "type": "tool_result",
        "turn": turn,
        "result": {
            "type": "tool_result",
            "tool_use_id": tool_id,
            "content": content,
            "is_error": is_error,
        },
    }


def end(turn: int, outcome: str = "completed") -> dict:
    return {"v": 1, "type": "turn_end", "turn": turn, "outcome": outcome}


def compact(turn: int, messages: list[dict]) -> dict:
    return {"v": 1, "type": "compact", "turn": turn, "messages": messages}


def recovery(turn: int, states: list[tuple[str, str]]) -> dict:
    return {
        "v": 1,
        "type": "recovery",
        "turn": turn,
        "synthetic": [{"tool_use_id": tool_id, "state": state} for tool_id, state in states],
    }


def memory_inject(turn: int, body: str) -> dict:
    return {
        "v": 1,
        "type": "memory_inject",
        "turn": turn,
        "text": body,
        "items": [{"id": "m-20260405-abcdef12", "revision": 1, "name": "测试记忆"}],
    }


class ConversationTest(unittest.TestCase):
    """恢复只回放对话文字：工具、thinking、内部提示、记忆块都不算交流。"""

    def test_conversation_drops_everything_that_is_not_dialogue(self) -> None:
        thinking = {"type": "thinking", "thinking": "先列目录", "signature": "sig"}
        records = log(
            user(1, "看看目录"),
            assistant(1, thinking, text("我先看看"), tool_use("a", "glob", {"pattern": "*"})),
            start(1, "a"),
            result(1, "a", "a.py\nb.py"),
            assistant(1, text("有两个文件")),
            user(1, "内部综合提示", internal="synthesize"),
            memory_inject(1, "[项目记忆] 这段不是对话"),
            end(1, "completed"),
        )

        history = rebuild(records)

        self.assertEqual(
            history.conversation,
            [
                {"role": "user", "content": [text("看看目录")]},
                {"role": "assistant", "content": [text("我先看看"), text("有两个文件")]},
            ],
        )
        # 完整 messages 仍然是原来的上下文，供同进程中断后对齐用
        self.assertEqual(len(history.messages), 5)
        self.assertEqual(history.messages[1]["content"][-1]["type"], "tool_use")

    def test_conversation_follows_the_compact_snapshot_and_skips_memory(self) -> None:
        memory_text = "[项目记忆] 缩进用 tab"
        summary = "[上下文压缩] 摘要：前面聊过目录"
        snapshot = [
            {"role": "user", "content": [text(summary), text(memory_text)]},
            {"role": "assistant", "content": [text("最近回答")]},
        ]
        records = log(
            user(1, "旧问题"),
            assistant(1, text("旧回答")),
            memory_inject(1, memory_text),
            end(1, "completed"),
            compact(2, snapshot),
            end(2, "completed"),
            user(3, "新问题"),
            assistant(3, text("新回答")),
            end(3, "completed"),
        )

        history = rebuild(records)

        self.assertEqual(
            history.conversation,
            [
                {"role": "user", "content": [text(summary)]},
                {"role": "assistant", "content": [text("最近回答")]},
                {"role": "user", "content": [text("新问题")]},
                {"role": "assistant", "content": [text("新回答")]},
            ],
        )
        self.assertNotIn(memory_text, json.dumps(history.conversation, ensure_ascii=False))

    def test_conversation_excludes_goal_and_plan_snapshots_after_compact(self) -> None:
        summary = "[上下文压缩] 摘要：前面在修登录"
        goal_text = (
            goal_context.SNAPSHOT_HEADER
            + '{"id":"g1","description":"修好登录","status":"active"}'
        )
        plan_text = plan_context.render([{"id": "t1", "title": "读代码", "status": "pending"}])
        snapshot = [
            {"role": "user", "content": [text(summary), text(goal_text), text(plan_text)]},
            {"role": "assistant", "content": [text("最近回答")]},
        ]
        records = log(
            compact(1, snapshot),
            end(1, "completed"),
            user(2, "继续"),
            assistant(2, text("接着做")),
            end(2, "completed"),
        )

        history = rebuild(records)

        self.assertEqual(
            history.conversation,
            [
                {"role": "user", "content": [text(summary)]},
                {"role": "assistant", "content": [text("最近回答")]},
                {"role": "user", "content": [text("继续")]},
                {"role": "assistant", "content": [text("接着做")]},
            ],
        )

    def test_conversation_of_an_unfinished_turn_keeps_the_user_text(self) -> None:
        records = log(user(1, "做一半"), assistant(1, tool_use("a", "glob", {"pattern": "*"})))

        history = rebuild(records)

        self.assertEqual(history.conversation, [{"role": "user", "content": [text("做一半")]}])


class RebuildTest(unittest.TestCase):
    def test_a_complete_turn_keeps_the_original_blocks(self):
        thinking = {"type": "thinking", "thinking": "先列一下目录", "signature": "sig"}
        records = log(
            user(1, "看看目录"),
            assistant(1, thinking, text("我先看看"), tool_use("a", "glob", {"pattern": "*"})),
            start(1, "a"),
            result(1, "a", "a.py\nb.py"),
            assistant(1, text("有两个文件")),
            end(1, "completed"),
        )

        history = rebuild(records)

        self.assertEqual(
            history.messages,
            [
                {"role": "user", "content": [text("看看目录")]},
                {"role": "assistant", "content": [thinking, text("我先看看"), tool_use("a", "glob", {"pattern": "*"})]},
                {"role": "user", "content": [result(1, "a", "a.py\nb.py")["result"]]},
                {"role": "assistant", "content": [text("有两个文件")]},
            ],
        )
        self.assertEqual(history.unfinished_turn, None)
        self.assertEqual(history.warnings, [])

        kinds = [item.kind for item in history.turns[0].items]
        self.assertEqual(kinds, ["user", "text", "call", "result", "text"])
        self.assertEqual(history.turns[0].outcome, "completed")
        self.assertEqual(history.turns[0].items[0].text, "看看目录")
        self.assertEqual(history.turns[0].items[2].name, "glob")
        self.assertEqual(history.turns[0].items[2].args, {"pattern": "*"})
        self.assertEqual(history.turns[0].items[3].text, "a.py\nb.py")
        self.assertFalse(history.turns[0].items[3].is_error)

        shown = json.dumps(
            [
                [item.kind, item.text, item.name]
                for turn in history.turns
                for item in turn.items
            ],
            ensure_ascii=False,
        )
        self.assertNotIn("先列一下目录", shown, "thinking 不当聊天内容打印")

    def test_unfinished_batch_gets_correct_placeholders(self):
        records = log(
            user(1, "改点东西"),
            assistant(
                1,
                tool_use("a", "write_file", {"path": "a.txt"}),
                tool_use("b", "bash", {"command": "dir"}),
                tool_use("c", "glob", {"pattern": "*"}),
            ),
            start(1, "a"),
            result(1, "a", "写好了"),
            start(1, "b"),
            # b 开始了没结果；c 连开始都没有；这一轮没有 turn_end
        )

        history = rebuild(records)
        self.assertEqual(rebuild(records).messages, history.messages, "恢复两次结果要一致")

        self.assertEqual(history.unfinished_turn, 1)
        self.assertEqual(
            {(call.tool_use_id, call.state) for call in history.synthetic},
            {("b", UNKNOWN), ("c", NOT_STARTED)},
        )
        batch = history.messages[2]["content"]
        self.assertEqual(batch[0]["content"], "写好了")
        self.assertTrue(batch[1]["is_error"])
        self.assertIn("结果未知", batch[1]["content"])
        self.assertIn("没有开始", batch[2]["content"])

        statuses = {
            item.tool_use_id: item.state
            for item in history.turns[0].items
            if item.kind == "status"
        }
        self.assertEqual(statuses, {"b": UNKNOWN, "c": NOT_STARTED})
        warnings = "\n".join(history.warnings)
        self.assertIn("未完成轮次", warnings)
        self.assertIn("bash", warnings)
        self.assertIn("glob", warnings)

    def test_recovery_record_is_applied_once_and_idempotently(self):
        records = log(
            user(1, "跑一下"),
            assistant(1, tool_use("a", "bash", {"command": "sleep 10"})),
            start(1, "a"),
            recovery(1, [("a", UNKNOWN)]),
            end(1, "interrupted"),
        )

        first = rebuild(records)
        second = rebuild(records)

        self.assertEqual(first.messages, second.messages)
        self.assertIsNone(first.unfinished_turn, "恢复记录已经把这轮结束了")
        self.assertEqual([(c.tool_use_id, c.state) for c in first.synthetic], [("a", UNKNOWN)])
        placeholder = first.messages[2]["content"][0]
        self.assertEqual(placeholder["tool_use_id"], "a")
        self.assertIn("结果未知", placeholder["content"])
        self.assertTrue(placeholder["is_error"])

    def test_continuing_after_an_interrupted_turn_keeps_roles_alternating(self):
        records = log(
            user(1, "跑一下"),
            assistant(1, tool_use("a", "bash", {"command": "dir"})),
            start(1, "a"),
            recovery(1, [("a", UNKNOWN)]),
            end(1, "interrupted"),
            user(2, "接着来"),
            assistant(2, text("好")),
            end(2, "completed"),
        )

        history = rebuild(records)

        self.assertEqual([message["role"] for message in history.messages], ["user", "assistant", "user", "assistant"])
        merged = history.messages[2]["content"]
        self.assertEqual(merged[0]["type"], "tool_result")
        self.assertEqual(merged[1], text("接着来"), "新问题并入上一条 user 消息，不出现连续两条 user")
        self.assertEqual(len(history.turns), 2)
        self.assertEqual(history.turns[1].items[0].text, "接着来")

    def test_internal_messages_are_kept_for_the_model_but_not_shown_as_chat(self):
        records = log(
            user(1, "查一下"),
            assistant(1, tool_use("a", "spawn_agent", {"task": "查"})),
            start(1, "a"),
            result(1, "a", "报告：查完了"),
            assistant(1, text("等我派出去的那个 agent。")),
            user(1, "下面是你派出去的子 agent 的结果。请基于它们给出最终答复：", internal="synthesize"),
            assistant(1, text("综合结论")),
            end(1, "completed"),
        )

        history = rebuild(records)

        dumped = json.dumps(history.messages, ensure_ascii=False)
        self.assertIn("下面是你派出去的子 agent", dumped)
        self.assertIn("综合结论", dumped)

        internal_items = [item for item in history.turns[0].items if item.kind == "internal"]
        self.assertEqual([item.name for item in internal_items], ["synthesize"])
        self.assertEqual(internal_items[0].text, "", "内部提示不进入展示文本")


class CompactTest(unittest.TestCase):
    SNAPSHOT = [
        {"role": "user", "content": [text("压缩后的摘要问题")]},
        {"role": "assistant", "content": [text("压缩后的摘要回答")]},
    ]

    def test_committed_snapshot_becomes_the_model_context(self):
        records = log(
            user(1, "第一轮"),
            assistant(1, text("第一轮回答")),
            compact(1, self.SNAPSHOT),
            end(1, "completed"),
            user(2, "第二轮"),
            assistant(2, text("第二轮回答")),
            end(2, "completed"),
        )

        history = rebuild(records)

        self.assertEqual(history.messages[0], self.SNAPSHOT[0])
        self.assertEqual(history.messages[1], self.SNAPSHOT[1])
        self.assertEqual(history.messages[2], {"role": "user", "content": [text("第二轮")]})
        self.assertEqual(history.messages[3], {"role": "assistant", "content": [text("第二轮回答")]})
        self.assertEqual(len(history.messages), 4)

        # 展示仍按原始记录：第一轮的问题和回答都在，压缩只有一个标记。
        self.assertEqual(history.turns[0].items[0].text, "第一轮")
        self.assertEqual(history.turns[0].items[1].text, "第一轮回答")
        compact_items = [item for item in history.turns[0].items if item.kind == "compact"]
        self.assertEqual([item.state for item in compact_items], ["effective"])

    def test_snapshot_from_an_interrupted_turn_is_ignored(self):
        records = log(
            user(1, "第一轮"),
            assistant(1, text("第一轮回答")),
            compact(1, self.SNAPSHOT),
            end(1, "interrupted"),
        )

        history = rebuild(records)

        self.assertEqual(history.messages[0], {"role": "user", "content": [text("第一轮")]})
        self.assertEqual(history.messages[1], {"role": "assistant", "content": [text("第一轮回答")]})
        compact_items = [item for item in history.turns[0].items if item.kind == "compact"]
        self.assertEqual([item.state for item in compact_items], ["ignored"])
        self.assertTrue(any("没有采用" in warning for warning in history.warnings))

    def test_snapshot_without_turn_end_is_ignored(self):
        records = log(
            user(1, "第一轮"),
            assistant(1, text("第一轮回答")),
            compact(1, self.SNAPSHOT),
        )

        history = rebuild(records)

        self.assertEqual(history.messages[0], {"role": "user", "content": [text("第一轮")]})
        self.assertEqual(history.unfinished_turn, 1)
        self.assertTrue(any("没有采用" in warning for warning in history.warnings))

    def test_the_latest_committed_snapshot_wins(self):
        second_snapshot = [
            {"role": "user", "content": [text("第二次摘要")]},
            {"role": "assistant", "content": [text("第二次摘要回答")]},
        ]
        records = log(
            user(1, "第一轮"),
            assistant(1, text("第一轮回答")),
            compact(1, self.SNAPSHOT),
            end(1, "completed"),
            user(2, "第二轮"),
            assistant(2, text("第二轮回答")),
            compact(2, second_snapshot),
            end(2, "completed"),
        )

        history = rebuild(records)

        self.assertEqual(history.messages[0], second_snapshot[0])
        self.assertEqual(history.messages[1], second_snapshot[1])
        self.assertEqual(len(history.messages), 2)


class StructureErrorTest(unittest.TestCase):
    def assert_rejected(self, records: list[Record], needle: str) -> None:
        with self.assertRaises(HistoryError) as caught:
            rebuild(records)
        self.assertIn(needle, str(caught.exception))

    def test_duplicate_tool_ids_are_rejected(self):
        records = log(
            user(1, "做"),
            assistant(1, tool_use("a", "glob"), tool_use("a", "glob")),
        )
        self.assert_rejected(records, "ID 重复")

    def test_tool_use_without_an_id_is_rejected(self):
        records = log(
            user(1, "做"),
            assistant(1, {"type": "tool_use", "name": "glob", "input": {}}),
        )
        self.assert_rejected(records, "缺 ID")

    def test_orphan_tool_result_is_rejected(self):
        records = log(user(1, "做"), result(1, "missing", "结果"))
        self.assert_rejected(records, "没有对应的调用")

    def test_duplicate_tool_result_is_rejected(self):
        records = log(
            user(1, "做"),
            assistant(1, tool_use("a", "glob")),
            start(1, "a"),
            result(1, "a", "第一次"),
            result(1, "a", "第二次"),
        )
        self.assert_rejected(records, "两条结果")

    def test_tool_start_without_a_call_is_rejected(self):
        records = log(user(1, "做"), start(1, "missing"))
        self.assert_rejected(records, "没有对应的调用")

    def test_recovery_for_an_unknown_call_is_rejected(self):
        records = log(
            user(1, "做"),
            assistant(1, tool_use("a", "glob")),
            recovery(1, [("missing", UNKNOWN)]),
        )
        self.assert_rejected(records, "恢复记录里的调用不存在")

    def test_compact_in_the_middle_of_a_tool_batch_is_rejected(self):
        records = log(
            user(1, "做"),
            assistant(1, tool_use("a", "glob")),
            start(1, "a"),
            compact(1, []),
        )
        self.assert_rejected(records, "批次中间")

    def test_turn_numbers_may_not_go_backwards(self):
        records = log(user(2, "先二"), user(1, "后一"))
        self.assert_rejected(records, "轮次倒退")


class AppendMessageTest(unittest.TestCase):
    def test_consecutive_same_role_messages_are_merged(self):
        messages = [{"role": "user", "content": [text("一句")]}]
        append_message(messages, {"role": "user", "content": [text("又一句")]})
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["content"], [text("一句"), text("又一句")])

    def test_a_different_role_appends_a_new_message(self):
        messages = [{"role": "user", "content": [text("问")]}]
        append_message(messages, {"role": "assistant", "content": [text("答")]})
        self.assertEqual([message["role"] for message in messages], ["user", "assistant"])

    def test_malformed_messages_are_refused(self):
        with self.assertRaises(ValueError):
            append_message([], {"role": "user", "content": "不是列表"})


if __name__ == "__main__":
    unittest.main()
