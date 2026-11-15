"""计划快照：怎么渲染、怎么认出来、下一次请求之前要不要补一份。

计划的可见性只取决于当前有效历史，不看进程内「曾经发过」的标记，所以这里的
用例都从 messages 出发，而不是从会话对象出发。
"""

from __future__ import annotations

import unittest

from carrycode import plan_context
from carrycode.plan import PlanManager


def text_block(text: str) -> dict:
    return {"type": "text", "text": text}


def tool_result(text: str) -> dict:
    return {"type": "tool_result", "tool_use_id": "tool_1", "content": text, "is_error": False}


def user_message(*blocks: dict) -> dict:
    return {"role": "user", "content": list(blocks)}


class RenderTest(unittest.TestCase):
    def test_empty_plan_says_it_is_cleared(self):
        text = plan_context.render([])
        self.assertEqual(text, plan_context.CLEARED)
        self.assertIn(plan_context.SNAPSHOT_MARKER, text)

    def test_filled_plan_carries_ids_status_and_progress(self):
        todos = [
            {"id": "a1", "title": "读入口", "status": "in_progress"},
            {"id": "b2", "title": "写测试", "status": "completed"},
        ]
        text = plan_context.render(todos)
        self.assertTrue(text.startswith(plan_context.SNAPSHOT_HEADER))
        self.assertIn("[>] 读入口 (a1)", text)
        self.assertIn("[x] 写测试 (b2)", text)
        self.assertIn("1/2", text)
        self.assertIn(plan_context.SNAPSHOT_MARKER, text)

    def test_render_is_deterministic(self):
        todos = [{"id": "a1", "title": "读入口", "status": "pending"}]
        self.assertEqual(plan_context.render(todos), plan_context.render(list(todos)))

    def test_changed_result_is_the_full_snapshot(self):
        todos = [{"id": "a1", "title": "读入口", "status": "pending"}]
        self.assertEqual(plan_context.render_result(todos, True), plan_context.render(todos))

    def test_unchanged_result_does_not_pretend_a_change(self):
        todos = [{"id": "a1", "title": "读入口", "status": "completed"}]
        text = plan_context.render_result(todos, False)
        self.assertIn("没有变化", text)
        self.assertIn("1/1", text)
        self.assertNotIn(plan_context.SNAPSHOT_MARKER, text, "没变化就不要产生第二份快照")

    def test_cleared_result_is_the_clear_marker(self):
        self.assertEqual(plan_context.render_result([], True), plan_context.CLEARED)
        self.assertEqual(plan_context.render_result([], False), plan_context.CLEARED)


class VisibilityTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = PlanManager()

    def test_no_plan_and_no_history_adds_nothing(self):
        self.assertIsNone(plan_context.pending_snapshot([], self.plan))

    def test_plan_missing_from_history_is_appended(self):
        todo = self.plan.update([{"title": "读入口", "status": "in_progress"}])[0]
        text = plan_context.pending_snapshot([], self.plan)
        self.assertEqual(text, plan_context.render(self.plan.snapshot()))
        self.assertIn(todo["id"], text)

    def test_snapshot_in_a_text_block_counts(self):
        self.plan.update([{"title": "读入口", "status": "pending"}])
        messages = [user_message(text_block(plan_context.render(self.plan.snapshot())))]
        self.assertIsNone(plan_context.pending_snapshot(messages, self.plan))

    def test_snapshot_inside_a_tool_result_counts(self):
        self.plan.update([{"title": "读入口", "status": "pending"}])
        snapshot = plan_context.render(self.plan.snapshot())
        messages = [user_message(tool_result(snapshot))]
        self.assertIsNone(plan_context.pending_snapshot(messages, self.plan))

    def test_the_last_snapshot_wins(self):
        todo = self.plan.update([{"title": "读入口", "status": "pending"}])[0]
        old = plan_context.render([{**todo, "status": "pending"}])
        self.plan.update([{**todo, "status": "completed"}])
        messages = [user_message(text_block(old))]
        text = plan_context.pending_snapshot(messages, self.plan)
        self.assertIn("[x] 读入口", text)

    def test_unchanged_plan_is_not_appended_again(self):
        self.plan.update([{"title": "读入口", "status": "pending"}])
        snapshot = plan_context.render(self.plan.snapshot())
        messages = [user_message(text_block(snapshot))]
        self.assertIsNone(plan_context.pending_snapshot(messages, self.plan))

    def test_clearing_an_old_plan_appends_the_clear_marker(self):
        self.plan.update([{"title": "读入口", "status": "pending"}])
        messages = [user_message(text_block(plan_context.render(self.plan.snapshot())))]
        self.plan.reset()
        self.assertEqual(plan_context.pending_snapshot(messages, self.plan), plan_context.CLEARED)

    def test_a_cleared_marker_is_not_appended_twice(self):
        messages = [user_message(text_block(plan_context.CLEARED))]
        self.assertIsNone(plan_context.pending_snapshot(messages, self.plan))

    def test_ordinary_text_is_not_a_snapshot(self):
        self.assertFalse(plan_context.is_snapshot("当前计划是先把测试跑一遍。"))
        self.assertFalse(plan_context.is_snapshot("计划没有变化（0/1 已完成）。"))
        self.assertFalse(plan_context.is_snapshot(""))

    def test_cleared_marker_is_a_snapshot(self):
        self.assertTrue(plan_context.is_snapshot(plan_context.CLEARED))

    def test_text_that_merely_mentions_a_snapshot_is_not_one(self):
        todos = [{"id": "a1", "title": "读入口", "status": "pending"}]
        summary = "摘要：\n" + plan_context.render(todos) + "\n后面还有别的内容"
        self.assertFalse(plan_context.is_snapshot(summary))
        self.assertIn(plan_context.SNAPSHOT_HEADER, plan_context.latest([user_message(text_block(summary))]))

    def test_latest_skips_ordinary_messages(self):
        self.plan.update([{"title": "读入口", "status": "pending"}])
        snapshot = plan_context.render(self.plan.snapshot())
        messages = [
            {"role": "assistant", "content": [text_block("先说一句")]},
            user_message(text_block("用户提问")),
            user_message(tool_result(snapshot)),
            {"role": "assistant", "content": [text_block("好的")]},
        ]
        self.assertEqual(plan_context.latest(messages), snapshot)


class PlanToolResultVisibilityTest(unittest.TestCase):
    """工具结果里的快照已经算「可见」，会话层不该再补一份。"""

    def test_successful_update_result_is_enough(self):
        plan = PlanManager()
        document = plan.update([{"title": "读入口", "status": "in_progress"}])
        result = plan_context.render_result(document, True)
        messages = [user_message(tool_result(result))]
        self.assertIsNone(plan_context.pending_snapshot(messages, plan))

    def test_no_change_result_keeps_the_previous_snapshot_valid(self):
        plan = PlanManager()
        document = plan.update([{"title": "读入口", "status": "in_progress"}])
        snapshot = plan_context.render_result(document, True)
        unchanged = plan_context.render_result(document, False)
        messages = [user_message(tool_result(snapshot)), user_message(tool_result(unchanged))]
        self.assertIsNone(plan_context.pending_snapshot(messages, plan))


if __name__ == "__main__":
    unittest.main()
