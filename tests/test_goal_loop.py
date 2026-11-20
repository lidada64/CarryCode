"""Goal 接进循环：模式工具、快照可见性、续跑标记、取消边界。"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from carrycode import __main__ as cli
from carrycode import compact, goal_context, plan_context, session_history, session_store
from carrycode.goal import GoalManager
from carrycode.goal_runner import EXHAUSTED_CONTINUATION, GoalRunner
from carrycode.permissions import Permissions
from carrycode.plan import PlanManager
from carrycode.session_report import SessionStats
from carrycode.skills import SkillManager
from carrycode.subagents import SubAgentManager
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


def count(messages: list, needle: str) -> int:
    return json.dumps(messages, ensure_ascii=False).count(needle)


class FakeModel:
    def __init__(self, replies: list) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    def call(self, messages, system, tools, cancel=None):
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "system": system,
                "tools": [tool["name"] for tool in tools],
            }
        )
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


class GoalTurnFixture(unittest.TestCase):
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
        bind_goal(
            self.goal,
            goal_context.render_get_result,
            goal_context.render_update_result,
        )
        self.skills = SkillManager(workspace=NO_SKILLS / "work", home=NO_SKILLS / "home")
        load_skill.bind(self.skills.load)
        self.stats = SessionStats(model=CONFIG["model"], workspace=str(Path.cwd()))

    def tearDown(self) -> None:
        update_plan.bind(None)
        bind_goal(None)
        bind_agents(None)
        load_skill.bind(None)
        self.goal.dispose()

    def make_session(self, model) -> cli.Session:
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

    def run_goal_turn(
        self,
        session: cli.Session,
        messages: list,
        task: str,
        *,
        internal: str | None = None,
        goal_mode: bool = True,
        cancel=None,
    ):
        with (
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return cli.run_turn(
                messages,
                task,
                session,
                internal=internal,
                goal_mode=goal_mode,
                cancel=cancel,
            )


class ModeTest(GoalTurnFixture):
    def test_goal_turns_see_goal_tools_and_rules(self):
        self.goal.create("修好登录")
        model = FakeModel([text_reply()])
        session = self.make_session(model)
        messages: list = []

        self.run_goal_turn(session, messages, "修好登录")
        self.assertIn("get_goal", model.calls[0]["tools"])
        self.assertIn("update_goal", model.calls[0]["tools"])
        self.assertIn("当前在 Goal 回合", model.calls[0]["system"])
        self.assertIn(goal_context.SNAPSHOT_HEADER, json.dumps(messages, ensure_ascii=False))

    def test_normal_turns_have_neither_goal_tools_nor_goal_rules(self):
        model = FakeModel([text_reply()])
        session = self.make_session(model)
        messages: list = []

        self.run_goal_turn(session, messages, "普通任务", goal_mode=False)
        self.assertNotIn("get_goal", model.calls[0]["tools"])
        self.assertNotIn("update_goal", model.calls[0]["tools"])
        self.assertNotIn("当前在 Goal 回合", model.calls[0]["system"])
        self.assertNotIn(goal_context.SNAPSHOT_HEADER, json.dumps(messages, ensure_ascii=False))

    def test_a_hallucinated_goal_tool_in_a_normal_turn_is_rejected(self):
        self.goal.create("修好登录")
        model = FakeModel(
            [tool_reply("update_goal", {"action": "blocked", "reason": "缺日志"}), text_reply()]
        )
        session = self.make_session(model)
        messages: list = []

        self.run_goal_turn(session, messages, "普通任务", goal_mode=False)
        result = messages[2]["content"][0]
        self.assertTrue(result["is_error"])
        self.assertIn("只在 Goal 回合", result["content"])
        self.assertEqual(self.goal.status, "active")


class SnapshotFlowTest(GoalTurnFixture):
    def test_the_goal_snapshot_goes_out_before_the_first_request(self):
        self.goal.create("修好登录")
        model = FakeModel([text_reply()])
        session = self.make_session(model)

        self.run_goal_turn(session, [], "修好登录")
        request = json.dumps(model.calls[0]["messages"], ensure_ascii=False)
        self.assertIn(goal_context.SNAPSHOT_HEADER, request)
        self.assertIn("修好登录", request)
        self.assertNotIn(goal_context.SNAPSHOT_HEADER, model.calls[0]["system"])

    def test_update_goal_result_is_the_snapshot_and_is_not_duplicated(self):
        self.goal.create("修好登录")
        model = FakeModel(
            [
                tool_reply("update_plan", {"todos": [{"title": "读代码", "status": "in_progress"}]}, "p1"),
                tool_reply("update_goal", {"action": "set_criteria", "criteria": ["测试通过"]}, "g1"),
                text_reply(),
            ]
        )
        session = self.make_session(model)
        messages: list = []

        self.run_goal_turn(session, messages, "修好登录")
        tool_results = [
            block
            for message in messages
            if isinstance(message.get("content"), list)
            for block in message["content"]
            if block.get("type") == "tool_result"
        ]
        goal_result = [block for block in tool_results if block["tool_use_id"] == "g1"][0]
        self.assertIn(goal_context.SNAPSHOT_HEADER, goal_result["content"])
        self.assertEqual(
            count(messages, goal_context.SNAPSHOT_HEADER),
            3,
            "首个请求前一份；update_plan 让 plan_ready 变了，更新一份；"
            "update_goal 的结果是第三份，之后不再另加",
        )

    def test_a_goal_changed_outside_the_turn_is_refreshed(self):
        plan = self.plan
        plan.update([{"title": "读代码", "status": "pending"}])
        self.goal.create("修好登录")
        first = FakeModel([text_reply()])
        session = self.make_session(first)
        messages: list = []
        self.run_goal_turn(session, messages, "修好登录")
        before = count(messages, goal_context.SNAPSHOT_HEADER)

        self.goal.pause("先停一下")
        second = FakeModel([text_reply()])
        session.model = second
        self.run_goal_turn(session, messages, "继续", internal="goal")
        request = json.dumps(second.calls[0]["messages"], ensure_ascii=False)
        self.assertIn('\\"status\\":\\"paused\\"', request)
        self.assertIn("先停一下", request)
        self.assertEqual(count(messages, goal_context.SNAPSHOT_HEADER), before + 1)

    def test_get_goal_carries_the_plan_without_reinjecting_it(self):
        self.plan.update([{"title": "读代码", "status": "pending"}])
        self.goal.create("修好登录")
        model = FakeModel([tool_reply("get_goal", {}), text_reply()])
        session = self.make_session(model)
        messages: list = []
        self.run_goal_turn(session, messages, "修好登录")

        first_request = json.dumps(model.calls[0]["messages"], ensure_ascii=False)
        self.assertIn(goal_context.SNAPSHOT_HEADER, first_request)
        self.assertIn(plan_context.SNAPSHOT_HEADER, first_request)
        self.assertEqual(count(messages, plan_context.SNAPSHOT_HEADER), 2, "计划快照 + get_goal 结果各一份")


class RecordTest(GoalTurnFixture):
    def test_a_continuation_is_marked_internal_and_is_not_the_title(self):
        self.goal.create("修好登录")
        first = self.run_goal_turn(
            self.make_session(FakeModel([text_reply("先看看。")])), [], "修好登录"
        )
        self.assertEqual(first.kind, "final")

        second = self.run_goal_turn(
            self.make_session(FakeModel([text_reply("继续做。")])),
            [],
            "继续执行当前 Goal",
            internal="goal",
        )
        self.assertEqual(second.kind, "final")

        records = self.log.read()
        internal = [record.data for record in records if record.data.get("internal") == "goal"]
        self.assertEqual(len(internal), 1)
        self.assertEqual(internal[0]["message"]["role"], "user")
        self.assertEqual(
            session_store.SessionStore(Path.cwd(), root=self.base / "sessions").list()[0].first_prompt,
            "修好登录",
            "会话标题取第一个真实用户问题",
        )

        history = session_history.rebuild(records)
        conversation = json.dumps(history.conversation, ensure_ascii=False)
        self.assertNotIn("继续执行当前 Goal", conversation)
        self.assertIn("修好登录", conversation)
        items = [item for turn in history.turns for item in turn.items if item.kind == "internal"]
        self.assertEqual(items[0].name, "goal")

    def test_goal_snapshots_do_not_enter_the_conversation_view(self):
        self.goal.create("修好登录")
        self.run_goal_turn(
            self.make_session(FakeModel([text_reply("做到一半。")])), [], "修好登录"
        )
        history = session_history.rebuild(self.log.read())
        conversation = json.dumps(history.conversation, ensure_ascii=False)
        self.assertNotIn(goal_context.SNAPSHOT_HEADER, conversation)
        self.assertNotIn(plan_context.SNAPSHOT_HEADER, conversation)


class ApprovalCancelTest(GoalTurnFixture):
    def test_pause_cancels_an_approval_and_the_batch_stays_paired(self):
        """停在审批等待上：回答按拒绝处理，不留下半截工具配对。"""
        import threading
        import time

        waiting = threading.Event()
        answers: list[str] = []
        holder: dict[str, object] = {}

        def asker(request):
            waiting.set()
            event = holder["session"].current_cancel  # type: ignore[index]
            while not event.is_set():
                time.sleep(0.005)
            answers.append("n")
            return "n"

        self.permissions = Permissions(mode="ask", asker=asker, workspace=Path.cwd())
        target = self.base / "should-not-exist.txt"
        model = FakeModel(
            [
                tool_reply("write_file", {"path": str(target), "content": "x"}),
                text_reply("不该跑到这"),
            ]
        )
        session = self.make_session(model)
        holder["session"] = session
        self.goal.create("修好登录")
        cancel = threading.Event()
        messages: list = []
        result: list = []

        def work() -> None:
            result.append(self.run_goal_turn(session, messages, "修好登录", cancel=cancel))

        thread = threading.Thread(target=work)
        thread.start()
        self.assertTrue(waiting.wait(2), "工具应该已经进入审批等待")
        cancel.set()
        thread.join(3)

        self.assertFalse(thread.is_alive())
        self.assertEqual(result[0].kind, "cancelled")
        self.assertEqual(result[0].tool_calls, 1, "审批等待中的调用已经算开始执行")
        self.assertEqual(answers, ["n"])
        self.assertFalse(target.exists(), "取消等待不能等于批准")
        tool_result = messages[-1]["content"][0]
        self.assertTrue(tool_result["is_error"])
        self.assertIn("denied", tool_result["content"])
        self.assertEqual(len(model.calls), 1, "停止后不再发下一次请求")
        self.assertEqual(self.log.read()[-1].data["outcome"], "incomplete")
        rebuilt = session_history.rebuild(self.log.read())
        self.assertEqual(rebuilt.messages[-1]["content"][0]["tool_use_id"], "t1")


class StepLimitTest(GoalTurnFixture):
    def test_goal_mode_exhaustion_does_not_send_a_conclusion_request(self):
        """Goal 回合撞到 12 步时只结束这一轮，不再补“工具收起来”的收尾请求。"""
        self.goal.create("修好登录")
        replies = [
            tool_reply("glob", {"pattern": "*"}, f"t{index}")
            for index in range(cli.MAX_STEPS)
        ]
        model = FakeModel(replies)
        session = self.make_session(model)
        messages: list = []

        result = self.run_goal_turn(session, messages, "修好登录")

        self.assertEqual(result.kind, "exhausted")
        self.assertEqual(result.tool_calls, cli.MAX_STEPS)
        self.assertEqual(len(model.calls), cli.MAX_STEPS, "不能多发一次收尾请求")
        self.assertEqual(self.log.read()[-1].data["outcome"], "incomplete")

    def test_a_goal_keeps_going_after_the_step_limit(self):
        """撞 12 步之后 GoalRunner 用“接着做”的消息续跑，而不是暂停 Goal。"""
        self.goal.create("修好登录")
        replies = [
            tool_reply("glob", {"pattern": "*"}, f"t{index}")
            for index in range(cli.MAX_STEPS)
        ]
        replies.append(tool_reply("update_goal", {"action": "blocked", "reason": "测试收尾"}, "g1"))
        replies.append(text_reply("好，停在这里。"))
        model = FakeModel(replies)
        session = self.make_session(model)
        events: list[str] = []
        runner = GoalRunner(
            session=session,
            messages=[],
            goal=self.goal,
            run_turn=cli.run_turn,
            emit=lambda text, error=False: events.append(text),
            background=False,
        )
        self.addCleanup(runner.dispose)

        with (
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            runner.start("修好登录")

        self.assertEqual(self.goal.status, "blocked")
        self.assertEqual(len(model.calls), cli.MAX_STEPS + 2)
        self.assertTrue(
            any(EXHAUSTED_CONTINUATION in json.dumps(call["messages"], ensure_ascii=False) for call in model.calls),
            "第二轮应该收到“接着做”的续跑消息",
        )
        self.assertTrue(any("步数上限" in event for event in events))
        self.assertTrue(any("Goal 已阻塞" in event for event in events))


class CompactionTest(GoalTurnFixture):
    class SummarizingModel:
        """普通请求回长文本，摘要请求回一段短摘要。"""

        def __init__(self) -> None:
            self.summary_requests = 0

        def call(self, messages, system, tools, cancel=None):
            if system == compact.SUMMARY_SYSTEM:
                self.summary_requests += 1
                return {
                    "content": [{"type": "text", "text": "摘要：用户在修登录。"}],
                    "stop_reason": "end_turn",
                }
            return {
                "content": [{"type": "text", "text": "回答：" + "y" * 1_900}],
                "stop_reason": "end_turn",
            }

    def test_compaction_reinjects_the_goal_snapshot(self):
        self.goal.create("修好登录")
        self.plan.update([{"title": "读代码", "status": "in_progress"}])
        self.goal.set_criteria(["测试通过"])
        model = self.SummarizingModel()
        session = self.make_session(model)
        session.budget = compact.Budget(window=1_000, max_output=100, effective=1, source="测试")
        messages: list = []

        for _ in range(10):
            self.run_goal_turn(session, messages, "继续", internal="goal")
            compacts = [
                record.data
                for record in self.log.read()
                if record.data.get("type") == "compact"
            ]
            if compacts:
                break

        compacts = [
            record.data for record in self.log.read() if record.data.get("type") == "compact"
        ]
        self.assertTrue(compacts, "跑这么多轮应该已经压过一次")
        self.assertGreater(model.summary_requests, 0)
        dumped = json.dumps(compacts[-1]["messages"], ensure_ascii=False)
        self.assertIn(goal_context.SNAPSHOT_HEADER, dumped, "压缩快照要带着当前 Goal 一起落盘")
        self.assertIsNone(
            goal_context.pending_snapshot(messages, self.goal),
            "压完之后当前 Goal 已经在上下文里，下一个请求不必再补",
        )

        history = session_history.rebuild(self.log.read())
        self.assertEqual(history.messages, messages)
        self.assertNotIn(
            goal_context.SNAPSHOT_HEADER,
            json.dumps(history.conversation, ensure_ascii=False),
            "Goal 快照是内部上下文，恢复出来的对话文字里不该有它",
        )


class CancelTest(GoalTurnFixture):
    def test_a_stop_before_the_request_returns_cancelled_without_calling_the_model(self):
        import threading

        self.goal.create("修好登录")
        model = FakeModel([text_reply("不该被调用")])
        session = self.make_session(model)
        messages: list = []
        cancel = threading.Event()
        cancel.set()

        result = self.run_goal_turn(session, messages, "修好登录", cancel=cancel)
        self.assertEqual(result.kind, "cancelled")
        self.assertEqual(result.code, 1)
        self.assertEqual(model.calls, [])
        self.assertEqual(messages[0]["content"][0]["text"], "修好登录")

    def test_stopping_mid_batch_leaves_every_tool_call_paired(self):
        import threading

        self.goal.create("修好登录")
        cancel = threading.Event()

        def fake_dispatch(call, permissions, **kwargs):
            cancel.set()  # 第一个调用一开始就请求停止
            return {
                "type": "tool_result",
                "tool_use_id": call["id"],
                "content": "第一个做完了",
                "is_error": False,
            }

        batch = {
            "content": [
                {"type": "tool_use", "id": "a", "name": "glob", "input": {"pattern": "*"}},
                {"type": "tool_use", "id": "b", "name": "glob", "input": {"pattern": "*.md"}},
            ],
            "stop_reason": "tool_use",
        }
        model = FakeModel([batch, text_reply("不该跑到这")])
        session = self.make_session(model)
        messages: list = []
        with patch.object(cli, "dispatch", fake_dispatch):
            result = self.run_goal_turn(session, messages, "修好登录", cancel=cancel)

        self.assertEqual(result.kind, "cancelled")
        self.assertEqual(result.tool_calls, 1, "只有开始的调用计数")
        self.assertEqual(len(model.calls), 1, "停止后不再发下一次请求")
        blocks = messages[-1]["content"]
        self.assertEqual([block["tool_use_id"] for block in blocks], ["a", "b"])
        self.assertIn("没有开始执行", blocks[1]["content"])
        rebuilt = session_history.rebuild(self.log.read())
        rebuilt_blocks = rebuilt.messages[-1]["content"]
        self.assertEqual([block["tool_use_id"] for block in rebuilt_blocks], ["a", "b"])
        self.assertIn("没有开始执行", rebuilt_blocks[1]["content"])
        self.assertEqual(self.log.read()[-1].data["outcome"], "incomplete")


if __name__ == "__main__":
    unittest.main()
