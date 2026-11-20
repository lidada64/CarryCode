"""GoalRunner：自动续跑、空转保护、暂停收尾、恢复、清除和普通任务。

run_turn 在这里是假的：只按脚本改状态、返回 Outcome，验证调度器本身的判断。
"""

from __future__ import annotations

import threading
import time
import unittest

from carrycode.agent_loop import Outcome
from carrycode.goal import GoalError, GoalManager
from carrycode.goal_runner import (
    EMPTY_TURN_LIMIT,
    EXHAUSTED_CONTINUATION,
    RESUME_CONTINUATION,
    GoalRunner,
)
from carrycode.plan import PlanManager


class Session:
    current_cancel = None


class RunnerFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = PlanManager()
        self.goal = GoalManager(self.plan)
        self.calls: list[dict] = []
        self.events: list[str] = []
        self.changes = 0

    def tearDown(self) -> None:
        self.goal.dispose()

    def make_runner(self, run_turn, *, background: bool = False) -> GoalRunner:
        def change() -> None:
            self.changes += 1

        return GoalRunner(
            session=Session(),
            messages=[],
            goal=self.goal,
            run_turn=run_turn,
            emit=lambda text, error=False: self.events.append(text),
            on_change=change,
            background=background,
        )

    def record(self, internal, goal_mode=True, task="任务"):
        self.calls.append({"internal": internal, "goal_mode": goal_mode, "task": task})


class AutoContinueTest(RunnerFixture):
    def test_a_final_ends_the_turn_but_not_the_goal(self):
        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            self.record(internal, goal_mode, task)
            if len(self.calls) == 1:
                self.plan.update([{"title": "读代码", "status": "in_progress"}])
                self.goal.set_criteria(["测试通过"])
                return Outcome(kind="final", code=0, tool_calls=2)
            self.plan.update([{"id": self.plan.snapshot()[0]["id"], "title": "读代码", "status": "completed"}])
            self.goal.set_criteria(["测试通过"])
            self.goal.report_completed("改完了", ["跑了测试"])
            return Outcome(kind="final", code=0, tool_calls=2)

        runner = self.make_runner(run_turn)
        runner.start("修好登录")

        self.assertEqual([call["internal"] for call in self.calls], [None, "goal"])
        self.assertEqual(self.calls[0]["task"], "修好登录")
        self.assertTrue(self.calls[1]["goal_mode"])
        self.assertEqual(self.goal.status, "completed")
        self.assertTrue(any("已完成" in event for event in self.events))
        self.assertGreater(self.changes, 0, "状态变化要通知界面刷新")

    def test_three_empty_automatic_turns_pause_the_goal(self):
        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            self.record(internal, goal_mode, task)
            return Outcome(kind="final", code=0, tool_calls=0)

        runner = self.make_runner(run_turn)
        runner.start("修好登录")

        self.assertEqual(len(self.calls), 1 + EMPTY_TURN_LIMIT)
        self.assertEqual(self.goal.status, "paused")
        self.assertIn("没有调用工具", self.goal.snapshot()["stop_reason"])
        self.assertEqual(self.calls[0]["internal"], None, "初始用户回合不参与空转计数")

    def test_an_unhandled_error_pauses_the_goal_instead_of_leaving_it_active(self):
        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            raise RuntimeError("模型炸了")

        runner = self.make_runner(run_turn)
        runner.start("修好登录")

        self.assertEqual(self.goal.status, "paused")
        self.assertIn("模型炸了", self.goal.snapshot()["stop_reason"])
        self.assertTrue(any("模型炸了" in event for event in self.events))
        self.assertFalse(runner.busy)

    def test_a_tool_call_resets_the_empty_counter(self):
        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            self.record(internal, goal_mode, task)
            if len(self.calls) in (2, 4):
                return Outcome(kind="final", code=0, tool_calls=1)
            if len(self.calls) >= 6:
                self.goal.pause("测试收尾")
            return Outcome(kind="final", code=0, tool_calls=0)

        runner = self.make_runner(run_turn)
        runner.start("修好登录")
        self.assertEqual(len(self.calls), 6, "两次工具调用把空转计数打断，没有提前暂停")
        self.assertEqual(self.goal.status, "paused")

    def test_a_failed_turn_pauses_with_the_reason(self):
        plan = PlanManager()
        goal = GoalManager(plan)
        goal.create("修好登录")
        try:

            def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
                return Outcome(kind="failed", code=1, problem="出错了")

            runner = GoalRunner(
                session=Session(),
                messages=[],
                goal=goal,
                run_turn=run_turn,
                emit=lambda text, error=False: self.events.append(text),
                background=False,
            )
            runner.start("修好登录")
            self.assertEqual(goal.status, "paused")
            self.assertIn("出错了", goal.snapshot()["stop_reason"])
        finally:
            goal.dispose()

    def test_an_exhausted_turn_continues_with_a_no_replan_message(self):
        plan = PlanManager()
        goal = GoalManager(plan)
        goal.create("修好登录")
        tasks: list[str] = []
        try:

            def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
                tasks.append(task)
                if len(tasks) == 1:
                    return Outcome(
                        kind="exhausted",
                        code=1,
                        problem="到 12 步上限，停止。",
                        tool_calls=12,
                    )
                goal.report_blocked("测试收尾")
                return Outcome(kind="final", code=0, tool_calls=1)

            runner = GoalRunner(
                session=Session(),
                messages=[],
                goal=goal,
                run_turn=run_turn,
                emit=lambda text, error=False: self.events.append(text),
                background=False,
            )
            runner.start("修好登录")

            self.assertEqual(len(tasks), 2, "撞到步数上限后应该再开一轮，不是暂停")
            self.assertEqual(tasks[1], EXHAUSTED_CONTINUATION)
            self.assertIn("不要重建整张计划", tasks[1])
            self.assertEqual(goal.status, "blocked", "下一轮由模型显式结束")
            self.assertTrue(any("步数上限" in event for event in self.events))
        finally:
            goal.dispose()


class PauseResumeTest(RunnerFixture):
    def test_pause_waits_for_the_execution_thread_and_keeps_the_status(self):
        started = threading.Event()
        release = threading.Event()

        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            started.set()
            while not release.is_set():
                if cancel is not None and cancel.is_set():
                    return Outcome(kind="cancelled", code=1)
                time.sleep(0.005)
            return Outcome(kind="final", code=0)

        runner = self.make_runner(run_turn, background=True)
        runner.start("修好登录")
        self.assertTrue(started.wait(1))

        thread = threading.Thread(target=lambda: runner.pause("测试暂停", wait=True))
        thread.start()
        thread.join(2)

        self.assertFalse(thread.is_alive(), "pause(wait=True) 应该在执行线程退出后才返回")
        self.assertFalse(runner.busy)
        self.assertEqual(self.goal.status, "paused")
        self.assertIn("测试暂停", self.goal.snapshot()["stop_reason"])
        self.assertFalse(runner.pausing)
        release.set()

    def test_pause_waits_for_a_synchronous_goal_too(self):
        started = threading.Event()

        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            started.set()
            while cancel is not None and not cancel.is_set():
                time.sleep(0.005)
            return Outcome(kind="cancelled", code=1)

        runner = self.make_runner(run_turn, background=False)
        worker = threading.Thread(target=lambda: runner.start("修好登录"))
        worker.start()
        self.assertTrue(started.wait(1))
        runner.pause("同步暂停", wait=True)
        worker.join(2)

        self.assertFalse(worker.is_alive())
        self.assertFalse(runner.busy)
        self.assertEqual(self.goal.status, "paused")

    def test_a_completed_goal_survives_a_late_pause(self):
        completed = threading.Event()

        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            self.plan.update([{"title": "读代码", "status": "completed"}])
            self.goal.set_criteria(["测试通过"])
            self.goal.report_completed("改完了", ["跑了测试"])
            completed.set()
            while cancel is not None and not cancel.is_set():
                time.sleep(0.005)
            return Outcome(kind="final", code=0)

        runner = self.make_runner(run_turn, background=True)
        runner.start("修好登录")
        self.assertTrue(completed.wait(1))

        changed = runner.pause("晚到的暂停", wait=True)
        self.assertFalse(changed)
        self.assertEqual(self.goal.status, "completed")
        self.assertTrue(any("已完成" in event for event in self.events))

    def test_resume_starts_an_internal_continuation(self):
        self.goal.create("修好登录")
        self.plan.update([{"title": "读代码", "status": "in_progress"}])
        self.goal.set_criteria(["测试通过"])
        self.goal.pause("先停一下")

        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            self.record(internal, goal_mode, task)
            self.goal.report_blocked("等用户")
            return Outcome(kind="final", code=0, tool_calls=1)

        runner = self.make_runner(run_turn)
        self.assertFalse(self.goal.snapshot()["needs_replan"], "普通暂停后恢复不应该要求重新规划")
        runner.resume()
        self.assertEqual(self.calls[0]["internal"], "goal")
        self.assertEqual(self.calls[0]["task"], RESUME_CONTINUATION)
        self.assertIn("不要重建整张计划", self.calls[0]["task"])
        self.assertEqual(self.goal.status, "blocked")

    def test_resume_is_rejected_while_the_previous_execution_is_running(self):
        started = threading.Event()
        release = threading.Event()

        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            started.set()
            release.wait(2)
            return Outcome(kind="final", code=0)

        runner = self.make_runner(run_turn, background=True)
        runner.start("修好登录")
        self.assertTrue(started.wait(1))
        with self.assertRaises(GoalError):
            runner.resume()
        runner.pause("停", wait=True)
        release.set()

    def test_clear_removes_the_goal_but_keeps_the_plan(self):
        self.goal.create("修好登录")
        self.plan.update([{"title": "读代码", "status": "pending"}])
        before = self.plan.snapshot()
        runner = self.make_runner(lambda *args, **kwargs: Outcome(kind="final"))
        runner.clear()

        self.assertFalse(self.goal.has_goal)
        self.assertEqual(self.plan.snapshot(), before)

    def test_start_with_an_existing_goal_clears_it_first(self):
        self.goal.create("旧目标")

        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            self.record(internal, goal_mode, task)
            return Outcome(kind="final", code=0)

        runner = self.make_runner(run_turn)
        runner.start("新目标")
        self.assertEqual(self.calls[0]["task"], "新目标")
        self.assertEqual(self.goal.snapshot()["description"], "新目标")


class NormalTurnTest(RunnerFixture):
    def test_submit_runs_a_normal_turn_and_records_the_result(self):
        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            self.record(internal, goal_mode, task)
            return Outcome(kind="final", code=0, tool_calls=1)

        runner = self.make_runner(run_turn, background=True)
        runner.submit("普通任务")
        self.assertTrue(runner.wait_idle(2))
        self.assertEqual(self.calls, [{"internal": None, "goal_mode": False, "task": "普通任务"}])
        self.assertEqual(runner.last_result.kind, "final")
        self.assertFalse(runner.busy)

    def test_submit_is_rejected_while_a_goal_is_running(self):
        started = threading.Event()

        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            started.set()
            while cancel is not None and not cancel.is_set():
                time.sleep(0.005)
            return Outcome(kind="cancelled", code=1)

        runner = self.make_runner(run_turn, background=True)
        runner.start("修好登录")
        self.assertTrue(started.wait(1))
        with self.assertRaises(GoalError):
            runner.submit("插队")
        runner.pause("停", wait=True)

    def test_errors_in_the_background_turn_are_report_not_raised(self):
        def run_turn(messages, task, session, *, internal=None, goal_mode=False, cancel=None):
            raise RuntimeError("连不上")

        runner = self.make_runner(run_turn, background=True)
        runner.submit("普通任务")
        self.assertTrue(runner.wait_idle(2))
        self.assertTrue(any("连不上" in event for event in self.events))
        self.assertFalse(runner.busy)


if __name__ == "__main__":
    unittest.main()
