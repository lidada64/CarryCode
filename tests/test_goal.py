"""Goal 状态机：创建、规划门槛、完成校验、暂停/恢复、计划变化。

这里不碰模型、不碰终端：只验证 GoalManager 自己认识的那套规则。
"""

from __future__ import annotations

import unittest

from carrycode.goal import GoalError, GoalManager
from carrycode.plan import PlanManager


def make_goal() -> tuple[PlanManager, GoalManager]:
    plan = PlanManager()
    return plan, GoalManager(plan)


def prepare(plan: PlanManager, goal: GoalManager, *, criteria: list[str] | None = None) -> None:
    """创建 Goal 之后按规矩准备一份非空计划并设置标准。"""
    goal.create("修好登录")
    plan.update([{"title": "读代码", "status": "in_progress"}])
    goal.set_criteria(criteria or ["测试通过"])


class CreateTest(unittest.TestCase):
    def test_a_new_goal_is_active_and_needs_planning(self):
        _, goal = make_goal()
        snapshot = goal.create("修好登录")

        self.assertEqual(snapshot["status"], "active")
        self.assertTrue(snapshot["needs_replan"])
        self.assertFalse(snapshot["plan_ready"])
        self.assertEqual(snapshot["description"], "修好登录")
        self.assertEqual(snapshot["completion_criteria"], [])
        self.assertIsNone(snapshot["completion"])
        self.assertEqual(goal.status, "active")

    def test_a_second_goal_is_rejected_until_cleared(self):
        _, goal = make_goal()
        goal.create("第一个")
        with self.assertRaises(GoalError):
            goal.create("第二个")
        goal.clear()
        self.assertEqual(goal.create("第二个")["description"], "第二个")

    def test_the_description_must_be_real_text(self):
        _, goal = make_goal()
        for bad in ("", "   ", None, 123, "x" * 2_001):
            with self.subTest(bad=bad), self.assertRaises(GoalError):
                goal.create(bad)

    def test_snapshot_is_a_copy(self):
        _, goal = make_goal()
        snapshot = goal.create("修好登录")
        snapshot["description"] = "被改了"
        snapshot["completion_criteria"].append("假标准")
        self.assertEqual(goal.snapshot()["description"], "修好登录")
        self.assertEqual(goal.snapshot()["completion_criteria"], [])


class PlanningGateTest(unittest.TestCase):
    def test_a_plan_that_existed_before_creation_does_not_count(self):
        plan, goal = make_goal()
        plan.update([{"title": "上一个任务的计划", "status": "pending"}])
        goal.create("修好登录")

        self.assertFalse(goal.snapshot()["plan_ready"])
        with self.assertRaises(GoalError):
            goal.set_criteria(["测试通过"])

    def test_resubmitting_the_same_plan_does_not_count_as_planning(self):
        plan, goal = make_goal()
        plan.update([{"title": "上一个任务的计划", "status": "pending"}])
        goal.create("修好登录")
        plan.update(plan.snapshot())  # 内容和现状一样
        self.assertFalse(goal.snapshot()["plan_ready"], "没有真的变化就不算规划过")

    def test_a_changed_plan_after_creation_enables_criteria(self):
        plan, goal = make_goal()
        plan.update([{"title": "旧计划", "status": "pending"}])
        goal.create("修好登录")
        plan.update([{"title": "读代码", "status": "in_progress"}])
        self.assertTrue(goal.snapshot()["plan_ready"])

        snapshot = goal.set_criteria(["测试通过", "文档更新"])
        self.assertEqual(snapshot["completion_criteria"], ["测试通过", "文档更新"])
        self.assertFalse(snapshot["needs_replan"])

    def test_criteria_must_be_a_nonempty_list_of_text(self):
        plan, goal = make_goal()
        goal.create("修好登录")
        plan.update([{"title": "读代码", "status": "in_progress"}])

        for bad in ([], None, "测试通过", [""], ["  "], [123], ["x" * 501], ["a"] * 21):
            with self.subTest(bad=bad), self.assertRaises(GoalError):
                goal.set_criteria(bad)

    def test_clearing_the_plan_after_planning_requires_planning_again(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        plan.reset()

        snapshot = goal.snapshot()
        self.assertFalse(snapshot["plan_ready"])
        self.assertTrue(snapshot["needs_replan"])
        with self.assertRaises(GoalError):
            goal.report_completed("做完了", ["跑了测试"])

        plan.update([{"title": "重新规划", "status": "completed"}])
        goal.set_criteria(["测试通过"])
        self.assertFalse(goal.snapshot()["needs_replan"])

    def test_plan_changes_while_paused_ask_for_a_replan(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        goal.pause("先停一下")
        plan.update([{"title": "读代码", "status": "completed"}, {"title": "补测试", "status": "pending"}])

        snapshot = goal.snapshot()
        self.assertEqual(snapshot["status"], "paused")
        self.assertTrue(snapshot["needs_replan"])
        self.assertIn("计划已改变", snapshot["stop_reason"])

    def test_plan_changes_while_active_do_not_force_a_replan(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        plan.update([{"id": plan.snapshot()[0]["id"], "title": "读代码", "status": "completed"}])
        self.assertFalse(goal.snapshot()["needs_replan"])

    def test_plan_changes_while_completed_do_not_reopen_the_goal(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        plan.update([{"id": plan.snapshot()[0]["id"], "title": "读代码", "status": "completed"}])
        goal.report_completed("做完了", ["跑了测试"])

        plan.update([{"title": "另一件事", "status": "pending"}])
        self.assertEqual(goal.status, "completed")


class BlockedTest(unittest.TestCase):
    def test_blocked_needs_a_reason_and_stops_updates(self):
        _, goal = make_goal()
        goal.create("修好登录")
        with self.assertRaises(GoalError):
            goal.report_blocked("  ")

        snapshot = goal.report_blocked("需要用户提供线上日志")
        self.assertEqual(snapshot["status"], "blocked")
        self.assertEqual(snapshot["stop_reason"], "需要用户提供线上日志")
        with self.assertRaises(GoalError):
            goal.set_criteria(["测试通过"])


class CompletionTest(unittest.TestCase):
    def test_completion_checks_every_structural_rule(self):
        plan, goal = make_goal()
        goal.create("修好登录")
        plan.update([{"title": "读代码", "status": "in_progress"}])

        with self.assertRaises(GoalError):
            goal.report_completed("做完了", ["跑了测试"])  # 还没有标准
        goal.set_criteria(["测试通过"])
        with self.assertRaises(GoalError):
            goal.report_completed("做完了", ["跑了测试"])  # Todo 还没完成

        plan.update([{"id": plan.snapshot()[0]["id"], "title": "读代码", "status": "completed"}])
        with self.assertRaises(GoalError):
            goal.report_completed("做完了", [])  # 标准一条，检查说明零条
        with self.assertRaises(GoalError):
            goal.report_completed("做完了", ["跑了测试", "多了一条"])
        with self.assertRaises(GoalError):
            goal.report_completed("  ", ["跑了测试"])

        snapshot = goal.report_completed("做完了", ["跑了测试"])
        self.assertEqual(snapshot["status"], "completed")
        self.assertEqual(snapshot["completion"]["summary"], "做完了")
        self.assertEqual(snapshot["completion"]["checks"], ["跑了测试"])
        self.assertTrue(snapshot["completion"]["checked_at"])

    def test_completion_is_impossible_while_replanning_is_needed(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        plan.reset()  # needs_replan 重新变真
        plan.update([{"title": "读代码", "status": "completed"}])

        with self.assertRaises(GoalError):
            goal.report_completed("做完了", ["跑了测试"])


class PauseResumeTest(unittest.TestCase):
    def test_pause_does_not_downgrade_a_completed_goal(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        plan.update([{"id": plan.snapshot()[0]["id"], "title": "读代码", "status": "completed"}])
        goal.report_completed("做完了", ["跑了测试"])

        self.assertFalse(goal.pause("暂停一下"))
        self.assertEqual(goal.status, "completed")

    def test_resume_reactivates_paused_and_blocked_goals(self):
        _, goal = make_goal()
        goal.create("修好登录")
        goal.pause("先停一下")
        self.assertEqual(goal.resume()["status"], "active")

        goal.report_blocked("缺日志")
        self.assertEqual(goal.resume()["status"], "active")

    def test_resume_rejects_active_completed_and_missing_goals(self):
        plan, goal = make_goal()
        with self.assertRaises(GoalError):
            goal.resume()
        goal.create("修好登录")
        with self.assertRaises(GoalError):
            goal.resume()  # 本来就在执行

        goal.clear()
        prepare(plan, goal)
        plan.update([{"id": plan.snapshot()[0]["id"], "title": "读代码", "status": "completed"}])
        goal.report_completed("做完了", ["跑了测试"])
        with self.assertRaises(GoalError):
            goal.resume()

    def test_resume_after_the_plan_was_cleared_asks_for_replanning(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        goal.pause("先停一下")
        plan.reset()
        snapshot = goal.resume()
        self.assertEqual(snapshot["status"], "active")
        self.assertFalse(snapshot["plan_ready"])
        self.assertTrue(snapshot["needs_replan"])


class ClearAndSubscriptionTest(unittest.TestCase):
    def test_clear_keeps_the_plan_and_allows_a_new_goal(self):
        plan, goal = make_goal()
        prepare(plan, goal)
        before = plan.snapshot()
        goal.clear()

        self.assertIsNone(goal.snapshot())
        self.assertEqual(plan.snapshot(), before)
        self.assertEqual(goal.create("下一件事")["status"], "active")

    def test_listeners_fire_on_state_and_plan_changes(self):
        plan, goal = make_goal()
        calls: list[int] = []

        def listener() -> None:
            calls.append(1)

        unsubscribe = goal.subscribe(listener)
        goal.create("修好登录")
        self.assertEqual(len(calls), 1)
        plan.update([{"title": "读代码", "status": "pending"}])
        self.assertEqual(len(calls), 2)
        unsubscribe()
        goal.pause("停")
        self.assertEqual(len(calls), 2, "摘掉之后不再回调")

    def test_detached_plan_listener_cannot_be_called_again(self):
        plan, goal = make_goal()
        goal.create("修好登录")
        goal.dispose()
        plan.update([{"title": "读代码", "status": "pending"}])
        self.assertFalse(goal.snapshot()["plan_ready"])


if __name__ == "__main__":
    unittest.main()
