"""对话框里的 Goal 命令：创建、查看、暂停、恢复、清除、会话切换。"""

from __future__ import annotations

import contextlib
import io
import os
import queue
import shutil
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from carrycode import __main__ as cli
from carrycode import goal_context, plan_context, session_store
from carrycode.goal import GoalManager
from carrycode.permissions import Permissions, Request
from carrycode.plan import PlanManager
from carrycode.session_report import SessionStats
from carrycode.skills import SkillManager
from carrycode.subagents import SubAgentManager
from carrycode.terminal import GOAL_BAR_ENV, Terminal
from carrycode.tools import bind_agents, bind_goal, load_skill, update_plan

CONFIG = {"api_key": "test", "base_url": "https://example.invalid", "model": "test-model"}
NO_SKILLS = Path(__file__).resolve().parent / ".tmp" / "no-skills"
TMP_ROOT = Path(__file__).resolve().parent / ".tmp"


def text_reply(text: str = "做完了") -> dict:
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def tool_reply(name: str, arguments: dict, ident: str = "t1") -> dict:
    return {
        "content": [{"type": "tool_use", "id": ident, "name": name, "input": arguments}],
        "stop_reason": "tool_use",
    }


class CompletingModel:
    """按当前状态一步步规划、设标准、完成；完成之后说一句话。"""

    def __init__(self, goal: GoalManager, plan: PlanManager) -> None:
        self.goal = goal
        self.plan = plan
        self.calls = 0
        self.inner_ids: list[str] = []

    def call(self, messages, system, tools, cancel=None):
        self.calls += 1
        snapshot = self.goal.snapshot()
        if snapshot["status"] == "completed":
            return text_reply("完成了")
        todos = self.plan.snapshot()
        if not todos:
            return tool_reply("update_plan", {"todos": [{"title": "读代码", "status": "in_progress"}]}, f"p{self.calls}")
        if not snapshot["completion_criteria"]:
            return tool_reply("update_goal", {"action": "set_criteria", "criteria": ["测试通过"]}, f"g{self.calls}")
        if any(todo["status"] != "completed" for todo in todos):
            return tool_reply(
                "update_plan",
                {"todos": [{"id": todos[0]["id"], "title": "读代码", "status": "completed"}]},
                f"p{self.calls}",
            )
        return tool_reply(
            "update_goal",
            {"action": "completed", "summary": "改好了", "checks": ["跑了测试"]},
            f"g{self.calls}",
        )


class ContinueModel:
    """先在一个回合里设好标准就收尾，让下一轮自动续跑再完成。"""

    def __init__(self, goal: GoalManager, plan: PlanManager) -> None:
        self.goal = goal
        self.plan = plan
        self.calls = 0
        self.paused_once = False

    def call(self, messages, system, tools, cancel=None):
        self.calls += 1
        snapshot = self.goal.snapshot()
        if snapshot["status"] == "completed":
            return text_reply("完成了")
        todos = self.plan.snapshot()
        if not todos:
            return tool_reply("update_plan", {"todos": [{"title": "读代码", "status": "in_progress"}]}, f"p{self.calls}")
        if not snapshot["completion_criteria"]:
            return tool_reply("update_goal", {"action": "set_criteria", "criteria": ["测试通过"]}, f"g{self.calls}")
        if not self.paused_once:
            self.paused_once = True
            return text_reply("这一轮先做到这里。")
        if any(todo["status"] != "completed" for todo in todos):
            return tool_reply(
                "update_plan",
                {"todos": [{"id": todos[0]["id"], "title": "读代码", "status": "completed"}]},
                f"p{self.calls}",
            )
        return tool_reply(
            "update_goal",
            {"action": "completed", "summary": "改好了", "checks": ["跑了测试"]},
            f"g{self.calls}",
        )


class ReplGoalFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / uuid.uuid4().hex
        self.base.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.store = session_store.SessionStore(Path.cwd(), root=self.base / "sessions")
        self.log = self.store.create(model="test-model")
        self.addCleanup(self.log.close)
        self.permissions = Permissions(mode="auto", workspace=Path.cwd())
        self.plan = PlanManager()
        update_plan.bind(self.plan, plan_context.render_result)
        self.goal = GoalManager(self.plan)
        bind_goal(self.goal, goal_context.render_get_result, goal_context.render_update_result)
        self.skills = SkillManager(workspace=NO_SKILLS / "work", home=NO_SKILLS / "home")
        load_skill.bind(self.skills.load)
        self.stats = SessionStats(model=CONFIG["model"], workspace=str(Path.cwd()))

    def tearDown(self) -> None:
        update_plan.bind(None)
        bind_goal(None)
        bind_agents(None)
        load_skill.bind(None)
        self.goal.dispose()

    def make_session(self, model, messages: list | None = None) -> cli.Session:
        subagents = SubAgentManager(
            model=model,
            permissions=self.permissions,
            workspace=Path.cwd(),
            stats=self.stats,
        )
        bind_agents(subagents)
        return cli.Session(
            config=CONFIG,
            model=model,
            permissions=self.permissions,
            plan=self.plan,
            skills=self.skills,
            subagents=subagents,
            stats=self.stats,
            goal=self.goal,
            store=self.store,
            record=self.log,
        )

    def run_repl(
        self,
        session: cli.Session,
        lines: list[str],
        messages: list | None = None,
        *,
        goal_bar: bool = True,
    ):
        out, err = io.StringIO(), io.StringIO()

        def fake_render(text, stream=None):
            out.write(text + "\n")

        def next_line(prompt: str) -> str:
            if not lines:
                raise EOFError
            return lines.pop(0)

        terminal = Terminal(
            stream=out,
            error_stream=err,
            input_fn=next_line,
            interactive=False,
        )
        session.terminal = terminal
        with (
            patch.object(cli, "render_markdown", fake_render),
            patch.dict(os.environ, {GOAL_BAR_ENV: "1" if goal_bar else "0"}),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.repl(session, messages if messages is not None else [])
        if session.record is not None and session.record is not self.log:
            # /new 换过会话文件：测试结束时把它也关掉，别留锁和句柄。
            self.addCleanup(session.record.close)
        return code, out.getvalue(), err.getvalue()


class PlainCommandTest(ReplGoalFixture):
    def test_goal_command_creates_and_completes_a_goal(self):
        model = ContinueModel(self.goal, self.plan)
        session = self.make_session(model)
        code, out, _err = self.run_repl(session, ["/goal 修好登录", "/goal", "/exit"])

        self.assertEqual(code, 0)
        self.assertEqual(self.goal.status, "completed")
        self.assertIn("Goal 已创建", out)
        self.assertIn("已完成", out)
        self.assertIn("改好了", out)
        internal = [record.data for record in self.log.read() if record.data.get("internal") == "goal"]
        self.assertEqual(len(internal), 1, "自动续跑写进了会话记录并标了 internal")

    def test_the_goal_bar_is_off_by_default(self):
        self.goal.create("修好登录")
        session = self.make_session(CompletingModel(self.goal, self.plan))
        _code, out, _err = self.run_repl(session, ["/goal", "/exit"], goal_bar=False)

        self.assertNotIn("◆ Goal", out, "常驻栏默认关闭，代码保留")
        self.assertIn("修好登录", out, "/goal 仍然能看到状态")

    def test_plain_mode_never_prints_the_goal_bar(self):
        self.goal.create("修好登录")
        session = self.make_session(CompletingModel(self.goal, self.plan))
        _code, out, _err = self.run_repl(session, ["/goal", "/exit"], goal_bar=True)
        self.assertNotIn("◆ Goal", out, "纯文本模式不画栏，即使 GOAL_BAR 打开")

    def test_goal_status_without_a_goal_says_so(self):
        session = self.make_session(CompletingModel(self.goal, self.plan))
        _code, out, _err = self.run_repl(session, ["/goal", "/exit"])
        self.assertIn("当前没有 Goal", out)

    def test_pause_on_an_idle_goal_reports_it_is_not_running(self):
        self.goal.create("修好登录")
        self.goal.pause("先停一下")
        session = self.make_session(CompletingModel(self.goal, self.plan))
        _code, out, _err = self.run_repl(session, ["/goal pause", "/exit"])
        self.assertIn("没有在执行", out)
        self.assertEqual(self.goal.status, "paused")

    def test_clear_removes_the_bar_and_keeps_the_plan(self):
        self.goal.create("修好登录")
        self.plan.update([{"title": "读代码", "status": "pending"}])
        before = self.plan.snapshot()
        session = self.make_session(CompletingModel(self.goal, self.plan))
        _code, out, _err = self.run_repl(session, ["/goal clear", "/goal", "/exit"])

        self.assertIn("已清除", out)
        self.assertIn("当前没有 Goal", out)
        self.assertFalse(self.goal.has_goal)
        self.assertEqual(self.plan.snapshot(), before)

    def test_resume_continues_a_paused_goal(self):
        self.goal.create("修好登录")
        self.plan.update([{"title": "读代码", "status": "in_progress"}])
        self.goal.set_criteria(["测试通过"])
        self.goal.pause("先停一下")

        model = CompletingModel(self.goal, self.plan)
        session = self.make_session(model)
        code, out, _err = self.run_repl(session, ["/goal resume", "/exit"])

        self.assertEqual(code, 0)
        self.assertEqual(self.goal.status, "completed")
        self.assertIn("已恢复", out)
        internal = [record.data for record in self.log.read() if record.data.get("internal") == "goal"]
        self.assertEqual(len(internal), 1)

    def test_new_session_clears_the_goal_and_the_plan(self):
        self.goal.create("修好登录")
        self.plan.update([{"title": "读代码", "status": "pending"}])
        session = self.make_session(CompletingModel(self.goal, self.plan))
        _code, out, _err = self.run_repl(session, ["/new", "/exit"])

        self.assertIn("已开新会话", out)
        self.assertFalse(self.goal.has_goal)
        self.assertTrue(self.plan.is_empty)

    def test_resuming_another_session_clears_the_goal(self):
        other = self.store.create(model="test-model")
        turn = other.begin_turn()
        other.append(
            session_store.message_record(
                turn, {"role": "user", "content": [{"type": "text", "text": "旧问题"}]}
            )
        )
        other.append(
            session_store.message_record(
                turn,
                {"role": "assistant", "content": [{"type": "text", "text": "旧回答"}]},
            )
        )
        other.append(session_store.turn_end_record(turn, "completed"))
        other.close()

        self.goal.create("修好登录")
        self.plan.update([{"title": "读代码", "status": "pending"}])
        session = self.make_session(CompletingModel(self.goal, self.plan))
        _code, out, _err = self.run_repl(session, [f"/resume {other.id}", "/exit"])

        self.assertIn("恢复会话", out)
        self.assertFalse(self.goal.has_goal)
        self.assertTrue(self.plan.is_empty)

    def test_a_goal_command_wins_over_a_plain_task(self):
        self.goal.create("修好登录")
        session = self.make_session(CompletingModel(self.goal, self.plan))
        _code, out, _err = self.run_repl(session, ["/goal status", "/exit"])
        self.assertIn("修好登录", out)
        self.assertIn("完成标准", out)

    def test_an_interactive_permission_question_gets_the_turn_cancel_event(self):
        class StubTerminal:
            interactive = True

            def __init__(self) -> None:
                self.seen = None

            def ask(self, lines, options, *, cancel=None):
                self.seen = cancel
                return "n"

        session = self.make_session(CompletingModel(self.goal, self.plan))
        terminal = StubTerminal()
        session.terminal = terminal
        event = threading.Event()
        session.current_cancel = event
        request = Request(
            tool="bash",
            risk="exec",
            question="要执行命令，允许吗？",
            lines=["命令: git push"],
            options=("y", "n"),
        )

        self.assertEqual(cli._ask_permission(session, request), "n")
        self.assertIs(terminal.seen, event, "审批等待必须能看见这一轮的停止信号")


class InteractivePauseTest(ReplGoalFixture):
    def test_pause_stops_an_in_flight_turn_then_the_footer_shows_paused(self):
        started = threading.Event()
        session: cli.Session | None = None

        class BlockingModel:
            def call(self, messages, system, tools, cancel=None):
                started.set()
                while not (session.current_cancel is not None and session.current_cancel.is_set()):
                    time.sleep(0.005)
                return text_reply("暂停前说完这一句")

        feed: queue.Queue = queue.Queue()

        def char_source():
            while True:
                item = feed.get()
                if item is None:
                    return
                yield item

        out = io.StringIO()
        terminal = Terminal(
            stream=out,
            error_stream=io.StringIO(),
            interactive=True,
            char_source=char_source(),
            width=100,
        )
        session = self.make_session(BlockingModel())
        session.terminal = terminal

        result: list[int] = []
        thread = threading.Thread(target=lambda: result.append(cli.repl(session)))
        with (
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            patch.dict(os.environ, {GOAL_BAR_ENV: "1"}),
        ):
            thread.start()
            self.addCleanup(lambda: (feed.put(None), thread.join(3)))

            feed.put("/goal 修好登录\r")
            self.assertTrue(started.wait(2), "Goal 的第一轮应该已经发出请求")

            feed.put("/goal pause\r")
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and self.goal.status != "paused":
                time.sleep(0.01)
            self.assertEqual(self.goal.status, "paused")

            feed.put("/exit\r")
            thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(result, [0])

        text = out.getvalue()
        self.assertIn("正在暂停", text)
        self.assertIn("已暂停", text)
        self.assertIn("已暂停", "".join(self._footer_rows(text)))


    @staticmethod
    def _footer_rows(text: str) -> list[str]:
        import re

        clean = re.sub(r"\x1b\[[0-9;?]*[A-Za-z]", "", text).replace("\r", "")
        return [row for row in clean.splitlines() if "◆ Goal" in row]


if __name__ == "__main__":
    unittest.main()
