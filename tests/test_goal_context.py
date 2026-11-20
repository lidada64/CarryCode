"""Goal 的呈现：模型快照、可见性判断、/goal 状态和终端常驻栏。"""

from __future__ import annotations

import json
import unittest

from carrycode import goal_context, plan_context
from carrycode.goal import GoalManager
from carrycode.plan import PlanManager


def make_goal() -> tuple[PlanManager, GoalManager]:
    plan = PlanManager()
    return plan, GoalManager(plan)


def prepare(plan: PlanManager, goal: GoalManager) -> None:
    goal.create("修好登录流程")
    plan.update(
        [
            {"title": "读代码", "status": "completed"},
            {"title": "补测试", "status": "in_progress"},
        ]
    )
    goal.set_criteria(["测试通过", "文档更新"])


def message(text: str) -> dict:
    return {"role": "user", "content": [{"type": "text", "text": text}]}


def tool_result(text: str, ident: str = "t1") -> dict:
    return {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": ident, "content": text, "is_error": False}],
    }


class RenderTest(unittest.TestCase):
    def test_no_goal_has_a_clear_marker(self):
        self.assertEqual(goal_context.render(None), goal_context.CLEARED)
        self.assertIn(goal_context.SNAPSHOT_MARKER, goal_context.CLEARED)

    def test_the_snapshot_is_one_marked_line_of_json(self):
        _, goal = make_goal()
        goal.create("修好登录")
        text = goal_context.render(goal.snapshot())

        self.assertTrue(text.startswith(goal_context.SNAPSHOT_HEADER))
        self.assertEqual(len(text.splitlines()), 1, "单行才能和计划快照放在同一个工具结果里")
        payload = json.loads(text[len(goal_context.SNAPSHOT_HEADER):])
        self.assertEqual(payload["description"], "修好登录")
        self.assertEqual(payload["status"], "active")
        self.assertTrue(payload["needs_replan"])

    def test_get_goal_returns_both_snapshots(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        text = goal_context.render_get_result(goal)

        self.assertIn(goal_context.SNAPSHOT_HEADER, text)
        self.assertIn(plan_context.SNAPSHOT_HEADER, text)
        self.assertEqual(goal_context.latest([message(text)]), goal_context.render(goal.snapshot()))
        self.assertEqual(plan_context.latest([message(text)]), plan_context.render(plan.snapshot()))

    def test_update_result_ends_with_the_latest_snapshot(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        text = goal_context.render_update_result(goal, "set_criteria")
        self.assertIn("完成标准已更新", text)
        self.assertTrue(text.strip().endswith(goal_context.render(goal.snapshot())))


class VisibilityTest(unittest.TestCase):
    def test_latest_finds_a_snapshot_in_text_and_tool_results(self):
        _, goal = make_goal()
        goal.create("修好登录")
        snapshot = goal_context.render(goal.snapshot())
        self.assertEqual(goal_context.latest([message("随便说说\n" + snapshot)]), snapshot)
        self.assertEqual(goal_context.latest([tool_result("x\n" + snapshot)]), snapshot)

    def test_pending_snapshot_is_none_when_the_history_matches(self):
        _, goal = make_goal()
        goal.create("修好登录")
        snapshot = goal_context.render(goal.snapshot())
        self.assertIsNone(goal_context.pending_snapshot([message(snapshot)], goal))
        self.assertEqual(
            goal_context.pending_snapshot([], goal), snapshot, "空历史里第一份请求也要看到 Goal"
        )

    def test_no_goal_and_no_history_adds_nothing(self):
        _, goal = make_goal()
        self.assertIsNone(goal_context.pending_snapshot([message("普通任务")], goal))

    def test_a_new_goal_is_added_before_the_next_request(self):
        _, goal = make_goal()
        goal.create("修好登录")
        self.assertEqual(
            goal_context.pending_snapshot([message("普通任务")], goal),
            goal_context.render(goal.snapshot()),
        )

    def test_a_changed_goal_replaces_the_visible_snapshot(self):
        _, goal = make_goal()
        goal.create("修好登录")
        old = goal_context.render(goal.snapshot())
        goal.pause("先停一下")
        pending = goal_context.pending_snapshot([message(old)], goal)
        self.assertIsNotNone(pending)
        self.assertNotEqual(pending, old)
        self.assertIn('"status":"paused"', pending)

    def test_clearing_the_goal_leaves_a_clear_marker(self):
        _, goal = make_goal()
        goal.create("修好登录")
        old = goal_context.render(goal.snapshot())
        goal.clear()
        self.assertEqual(goal_context.pending_snapshot([message(old)], goal), goal_context.CLEARED)

    def test_is_snapshot_only_accepts_a_whole_snapshot(self):
        _, goal = make_goal()
        goal.create("修好登录")
        snapshot = goal_context.render(goal.snapshot())
        self.assertTrue(goal_context.is_snapshot(snapshot))
        self.assertTrue(goal_context.is_snapshot(goal_context.CLEARED))
        self.assertFalse(goal_context.is_snapshot("摘要里提到：" + snapshot))
        self.assertFalse(goal_context.is_snapshot("普通对话"))

    def test_a_quoted_header_without_json_is_not_a_snapshot(self):
        fake = goal_context.SNAPSHOT_HEADER + "这里不是 JSON"
        self.assertFalse(goal_context.is_snapshot(fake))
        self.assertIsNone(goal_context.latest([message(fake)]))


class FormatTest(unittest.TestCase):
    def test_a_missing_goal_says_how_to_create_one(self):
        _, goal = make_goal()
        self.assertIn("/goal", goal_context.format_goal(goal))

    def test_status_shows_objective_criteria_plan_and_reason(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        goal.pause("用户暂停")

        text = goal_context.format_goal(goal)
        self.assertIn("修好登录流程", text)
        self.assertIn("测试通过", text)
        self.assertIn("用户暂停", text)
        self.assertIn("[x] 读代码", text)
        self.assertIn("[>] 补测试", text)

    def test_completion_shows_summary_and_checks(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        plan.update(
            [
                {"id": plan.snapshot()[0]["id"], "title": "读代码", "status": "completed"},
                {"id": plan.snapshot()[1]["id"], "title": "补测试", "status": "completed"},
            ]
        )
        goal.report_completed("改完了", ["跑了全部测试", "补了 README"])
        text = goal_context.format_goal(goal)
        self.assertIn("已完成", text)
        self.assertIn("改完了", text)
        self.assertIn("跑了全部测试", text)
        self.assertIn("补了 README", text)


class FooterTest(unittest.TestCase):
    def test_no_goal_means_no_bar(self):
        _, goal = make_goal()
        self.assertEqual(goal_context.footer_lines(goal), [])

    def test_the_bar_shows_state_progress_and_objective(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        lines = goal_context.footer_lines(goal, running=True, width=100)

        self.assertEqual(len(lines), 2)
        self.assertIn("◆ Goal", lines[0])
        self.assertIn("执行中", lines[0])
        self.assertIn("1/2 完成", lines[0])
        self.assertIn("修好登录流程", lines[1])

    def test_paused_and_completed_explain_themselves_on_a_second_line(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        goal.pause("先等用户确认")
        paused = goal_context.footer_lines(goal, width=100)
        self.assertEqual(len(paused), 3)
        self.assertIn("已暂停", paused[0])
        self.assertIn("先等用户确认", paused[2])

        plan.update(
            [
                {"id": plan.snapshot()[0]["id"], "title": "读代码", "status": "completed"},
                {"id": plan.snapshot()[1]["id"], "title": "补测试", "status": "completed"},
            ]
        )
        goal.resume()
        goal.set_criteria(["测试通过", "文档更新"])
        goal.report_completed("改完了", ["跑了全部测试", "补了 README"])
        completed = goal_context.footer_lines(goal, width=100)
        self.assertIn("已完成", completed[0])
        self.assertIn("改完了", completed[2])

    def test_the_bar_fits_the_terminal_width(self):
        _, goal = make_goal()
        goal.create("这是一个非常非常长的目标，长到一屏放不下，需要截断之后仍然能看出开头")
        line = goal_context.footer_lines(goal, width=40)[1]
        self.assertLessEqual(len(line), 40)
        self.assertTrue(line.endswith("…"))


if __name__ == "__main__":
    unittest.main()
