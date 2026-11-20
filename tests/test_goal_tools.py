"""get_goal / update_goal 两个工具：接参、状态转换、结果和回合权限。"""

from __future__ import annotations

import unittest
from pathlib import Path

from carrycode import goal_context, plan_context
from carrycode.goal import GoalManager
from carrycode.permissions import Permissions
from carrycode.plan import PlanManager
from carrycode.tools import bind_goal, get_goal, update_goal
from carrycode.tools import dispatch
from carrycode.subagents import WORKER_SCHEMAS


class ToolFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = PlanManager()
        self.goal = GoalManager(self.plan)
        bind_goal(
            self.goal,
            goal_context.render_get_result,
            goal_context.render_update_result,
        )

    def tearDown(self) -> None:
        bind_goal(None)

    def prepare(self) -> None:
        self.plan.update([{"title": "读代码", "status": "in_progress"}])
        text, failed = update_goal.run({"action": "set_criteria", "criteria": ["测试通过"]})
        self.assertFalse(failed, text)


class GetGoalTest(ToolFixture):
    def test_unbound_is_a_clear_internal_error(self):
        bind_goal(None)
        text, failed = get_goal.run({})
        self.assertTrue(failed)
        self.assertIn("还没接上", text)

    def test_it_returns_goal_and_plan_snapshots(self):
        self.goal.create("修好登录")
        self.plan.update([{"title": "读代码", "status": "pending"}])
        text, failed = get_goal.run({})

        self.assertFalse(failed)
        self.assertIn(goal_context.SNAPSHOT_HEADER, text)
        self.assertIn(plan_context.SNAPSHOT_HEADER, text)
        self.assertIn("修好登录", text)
        self.assertIn("读代码", text)

    def test_it_is_read_only(self):
        self.goal.create("修好登录")
        before = self.goal.snapshot()
        get_goal.run({})
        self.assertEqual(self.goal.snapshot(), before)

    def test_the_schema_takes_no_arguments(self):
        self.assertEqual(get_goal.SCHEMA["input_schema"]["properties"], {})


class UpdateGoalTest(ToolFixture):
    def setUp(self) -> None:
        super().setUp()
        self.goal.create("修好登录")

    def test_set_criteria_needs_a_plan_first(self):
        text, failed = update_goal.run({"action": "set_criteria", "criteria": ["测试通过"]})
        self.assertTrue(failed)
        self.assertIn("update_plan", text)

    def test_set_criteria_success_returns_the_snapshot(self):
        self.prepare()
        text, failed = update_goal.run({"action": "set_criteria", "criteria": ["测试通过", "文档更新"]})
        self.assertFalse(failed, text)
        self.assertIn(goal_context.SNAPSHOT_HEADER, text)
        self.assertEqual(self.goal.snapshot()["completion_criteria"], ["测试通过", "文档更新"])

    def test_blocked_success_and_missing_reason(self):
        text, failed = update_goal.run({"action": "blocked"})
        self.assertTrue(failed)
        self.assertIn("阻塞原因", text)

        text, failed = update_goal.run({"action": "blocked", "reason": "缺线上日志"})
        self.assertFalse(failed, text)
        self.assertEqual(self.goal.status, "blocked")
        self.assertIn("缺线上日志", text)

    def test_completed_success(self):
        self.prepare()
        todo_id = self.plan.snapshot()[0]["id"]
        self.plan.update([{"id": todo_id, "title": "读代码", "status": "completed"}])
        text, failed = update_goal.run(
            {"action": "completed", "summary": "改完了", "checks": ["跑了测试"]}
        )
        self.assertFalse(failed, text)
        self.assertEqual(self.goal.status, "completed")
        self.assertIn("改完了", text)

    def test_unknown_or_missing_action_is_rejected(self):
        for args in ({}, {"action": "pause"}, {"action": ""}):
            with self.subTest(args=args):
                text, failed = update_goal.run(args)
                self.assertTrue(failed)
                self.assertIn("action", text)

    def test_validation_errors_come_back_as_errors_without_changing_state(self):
        before = self.goal.snapshot()
        text, failed = update_goal.run({"action": "set_criteria", "criteria": []})
        self.assertTrue(failed)
        self.assertIn("完成标准", text)
        self.assertEqual(self.goal.snapshot(), before)

    def test_the_schema_lists_the_three_actions(self):
        schema = update_goal.SCHEMA["input_schema"]
        self.assertEqual(schema["properties"]["action"]["enum"], ["set_criteria", "blocked", "completed"])
        self.assertEqual(schema["required"], ["action"])


class DispatchGateTest(ToolFixture):
    def setUp(self) -> None:
        super().setUp()
        self.goal.create("修好登录")

    def call(self, *, allow_goal: bool) -> dict:
        return dispatch(
            {"id": "t1", "name": "update_goal", "input": {"action": "blocked", "reason": "缺日志"}},
            Permissions(mode="auto", workspace=Path.cwd()),
            allow_goal=allow_goal,
        )

    def test_goal_tools_are_rejected_outside_goal_turns(self):
        result = self.call(allow_goal=False)
        self.assertTrue(result["is_error"])
        self.assertIn("只在 Goal 回合", result["content"])
        self.assertEqual(self.goal.status, "active", "拒绝的调用不改状态")

    def test_goal_tools_run_in_goal_turns(self):
        result = self.call(allow_goal=True)
        self.assertFalse(result["is_error"], result["content"])
        self.assertEqual(self.goal.status, "blocked")

    def test_subagents_never_get_goal_tools(self):
        names = {spec["name"] for spec in WORKER_SCHEMAS}
        self.assertTrue(names.isdisjoint({"get_goal", "update_goal"}))


if __name__ == "__main__":
    unittest.main()
