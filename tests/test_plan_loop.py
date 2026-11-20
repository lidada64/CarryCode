"""循环里怎么用计划：system 整轮不变；快照跟着工具结果走；缺了才补。

假模型只按脚本回放，验证的是管线接对了没有：
- 同一回合的每份请求拿到同一份 system（计划更新不会改 system）；
- update_plan 的结果就是完整快照，会话层不再另加一份；
- 历史里没有当前快照时（压缩、恢复、回退），下一份请求之前补一份；
- 计划快照只追加在完整的一批 tool_result 之后，不拆工具配对。

跑法（在 CarryCode 仓库根）：

    python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import contextlib
import io
import json
import unittest
from pathlib import Path
from unittest.mock import patch

from carrycode import __main__ as cli
from carrycode import plan_context
from carrycode.permissions import Permissions
from carrycode.plan import PlanManager
from carrycode.session_report import SessionStats
from carrycode.skills import SkillManager
from carrycode.subagents import SubAgentManager
from carrycode.tools import bind_agents, load_skill, update_plan

CONFIG = {"api_key": "test", "base_url": "https://example.invalid", "model": "test-model"}

# 计划测试不关心 Skill：根目录指到不存在的路径，目录永远是空的
NO_SKILLS = Path(__file__).resolve().parent / ".tmp" / "no-skills"


def text_reply(text: str = "做完了") -> dict:
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def plan_reply(todos: list[dict], tool_id: str = "tool_1") -> dict:
    return {
        "content": [
            {"type": "tool_use", "id": tool_id, "name": "update_plan", "input": {"todos": todos}}
        ],
        "stop_reason": "tool_use",
    }


def count(messages: list, needle: str) -> int:
    return json.dumps(messages, ensure_ascii=False).count(needle)


class FakeModel:
    """按脚本回放，顺便记下每次请求带的 system。"""

    def __init__(self, replies: list[dict]) -> None:
        self.replies = list(replies)
        self.systems: list[str] = []
        self.calls: list[dict] = []

    def call(self, messages, system, tools, cancel=None):
        self.systems.append(system)
        self.calls.append({"messages": messages, "system": system, "tools": tools})
        return self.replies.pop(0)


class CallbackModel:
    """把一段函数包成模型：函数怎么写都行，Session 只认 .call()。"""

    def __init__(self, respond) -> None:
        self.respond = respond

    def call(self, messages, system, tools, cancel=None):
        return self.respond(messages, system, tools)


class SessionFixture(unittest.TestCase):
    """拼一场假会话：模型是假的，审批不问人，计划和小管理器都是真的。"""

    def make_session(self, model) -> cli.Session:
        permissions = Permissions(mode="auto", workspace=Path.cwd())
        plan = PlanManager()
        update_plan.bind(plan, plan_context.render_result)
        skills = SkillManager(
            workspace=NO_SKILLS / "work",
            home=NO_SKILLS / "home",
        )
        load_skill.bind(skills.load)
        subagents = SubAgentManager(
            model=model,
            permissions=permissions,
            workspace=Path.cwd(),
        )
        bind_agents(subagents)
        stats = SessionStats(model=CONFIG["model"], workspace=str(Path.cwd()))
        return cli.Session(
            config=CONFIG,
            model=model,
            permissions=permissions,
            plan=plan,
            skills=skills,
            subagents=subagents,
            stats=stats,
        )

    def tearDown(self) -> None:
        update_plan.bind(None)
        bind_agents(None)
        load_skill.bind(None)

    def run_turn(self, session, task: str = "做点事", messages: list | None = None) -> tuple[int, list]:
        if messages is None:
            messages = []
        with (
            patch.object(cli, "render_markdown", lambda text: None),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            result = cli.run_turn(messages, task, session)
        return result.code, messages


class PlanLoopTest(SessionFixture):
    def test_the_system_is_one_snapshot_for_the_whole_turn(self):
        model = FakeModel([plan_reply([{"title": "读入口", "status": "in_progress"}]), text_reply()])
        code, _ = self.run_turn(self.make_session(model))
        self.assertEqual(code, 0)
        self.assertEqual(len(model.systems), 2)
        self.assertEqual(len(set(model.systems)), 1, "同一回合内计划更新不该改 system")
        self.assertNotIn(plan_context.SNAPSHOT_HEADER, model.systems[0])

    def test_a_turn_without_a_plan_gets_no_plan_text_at_all(self):
        model = FakeModel([text_reply()])
        _, messages = self.run_turn(self.make_session(model))
        self.assertNotIn("当前计划", model.systems[0])
        self.assertEqual(count(messages, "当前计划"), 0)

    def test_the_tool_result_carries_the_snapshot(self):
        model = FakeModel([plan_reply([{"title": "读入口", "status": "in_progress"}]), text_reply()])
        _, messages = self.run_turn(self.make_session(model))

        result = messages[-2]["content"][0]
        self.assertEqual(result["type"], "tool_result")
        self.assertIn(plan_context.SNAPSHOT_HEADER, result["content"])
        self.assertIn("[>] 读入口", result["content"])
        self.assertEqual(count(messages, plan_context.SNAPSHOT_HEADER), 1, "不要重复追加")

    def test_the_next_request_sees_the_snapshot_just_written(self):
        model = FakeModel([plan_reply([{"title": "读入口", "status": "in_progress"}]), text_reply()])
        session = self.make_session(model)
        self.run_turn(session)

        second_request = json.dumps(model.calls[1]["messages"], ensure_ascii=False)
        self.assertIn("[>] 读入口", second_request)
        self.assertIn(session.plan.snapshot()[0]["id"], second_request)
        self.assertNotIn("[>] 读入口", model.calls[1]["system"])

    def test_latest_snapshot_wins_between_requests(self):
        session = self.make_session(None)

        def model(messages, system, tools):
            if len(session.plan.snapshot()) == 0:
                return plan_reply([{"title": "读入口", "status": "in_progress"}])
            if session.plan.snapshot()[0]["status"] == "in_progress":
                return plan_reply([{**session.plan.snapshot()[0], "status": "completed"}])
            return text_reply()

        session.model = CallbackModel(model)
        _, messages = self.run_turn(session)
        dumped = json.dumps(messages, ensure_ascii=False)
        self.assertIn("[>] 读入口", dumped)
        self.assertIn("[x] 读入口", dumped)
        self.assertEqual(count(messages, plan_context.SNAPSHOT_HEADER), 2, "两次变化两份快照")

    def test_an_unchanged_plan_is_not_replayed_next_turn(self):
        first = FakeModel([plan_reply([{"title": "读入口", "status": "pending"}]), text_reply()])
        session = self.make_session(first)
        _, messages = self.run_turn(session)
        second = FakeModel([text_reply()])
        session.model = second
        self.run_turn(session, task="接着做", messages=messages)

        self.assertEqual(len(set(second.systems)), 1)
        self.assertEqual(count(messages, plan_context.SNAPSHOT_HEADER), 1)
        self.assertIn("[ ] 读入口", json.dumps(first.calls[1]["messages"], ensure_ascii=False))

    def test_a_plan_missing_from_history_is_restored_before_the_request(self):
        first = FakeModel([plan_reply([{"title": "读入口", "status": "pending"}]), text_reply()])
        session = self.make_session(first)
        _, messages = self.run_turn(session)
        # 模拟压缩/恢复之后有效历史里只剩下开头一句用户提问
        kept = [messages[0]]
        second = FakeModel([text_reply()])
        session.model = second
        self.run_turn(session, task="接着做", messages=kept)

        self.assertIn(plan_context.SNAPSHOT_HEADER, json.dumps(kept, ensure_ascii=False))
        self.assertEqual(count(kept, plan_context.SNAPSHOT_HEADER), 1)
        self.assertIn("[ ] 读入口", json.dumps(second.calls[0]["messages"], ensure_ascii=False))

    def test_clearing_the_plan_externally_leaves_a_clear_marker(self):
        first = FakeModel([plan_reply([{"title": "读入口", "status": "pending"}]), text_reply()])
        session = self.make_session(first)
        _, messages = self.run_turn(session)
        session.plan.reset()  # 工具之外的路径（界面、恢复、回退）
        second = FakeModel([text_reply()])
        session.model = second
        self.run_turn(session, task="换个方向", messages=messages)

        self.assertIn(plan_context.CLEARED, json.dumps(messages, ensure_ascii=False))
        self.assertEqual(count(messages, plan_context.CLEARED), 1)

    def test_a_snapshot_never_splits_a_tool_batch(self):
        session = self.make_session(None)

        def model(messages, system, tools):
            if session.plan.is_empty:
                # 工具之外的路径改了计划：这一批工具结果之后必须补一份快照
                session.plan.update([{"title": "读入口", "status": "pending"}])
                return {
                    "content": [
                        {"type": "tool_use", "id": "tool_a", "name": "glob", "input": {"pattern": "*.py"}},
                        {"type": "tool_use", "id": "tool_b", "name": "glob", "input": {"pattern": "*.md"}},
                    ],
                    "stop_reason": "tool_use",
                }
            return text_reply()

        session.model = CallbackModel(model)
        _, messages = self.run_turn(session)

        self.assertEqual(len(messages), 4, "user 提问、assistant、一批结果、assistant 收尾")
        user = messages[2]
        self.assertEqual(user["role"], "user")
        kinds = [block.get("type") for block in user["content"]]
        self.assertEqual(kinds[:2], ["tool_result", "tool_result"])
        self.assertEqual(kinds[2], "text", "计划快照接在一批结果后面，另起文字块")
        self.assertIn(plan_context.SNAPSHOT_HEADER, user["content"][2]["text"])
        ids = [block["tool_use_id"] for block in user["content"][:2]]
        self.assertEqual(ids, [call["id"] for call in messages[1]["content"]])

    def test_plan_state_never_lands_in_history_as_a_user_question(self):
        model = FakeModel([plan_reply([{"title": "读入口", "status": "pending"}]), text_reply()])
        _, messages = self.run_turn(self.make_session(model))
        self.assertEqual(messages[0]["content"][0]["text"], "做点事")

    def test_plan_survives_an_interrupted_turn_without_a_session_file(self):
        """没有会话文件（写不进去）时退回整轮回滚：没有恢复依据，不能留半截历史。"""
        messages: list = []
        session = self.make_session(None)

        def model(messages_arg, system, tools):
            if session.plan.is_empty:
                return plan_reply([{"title": "读入口", "status": "pending"}])
            raise RuntimeError("模型出错")

        session.model = CallbackModel(model)
        with (
            patch.object(cli, "render_markdown", lambda text: None),
            contextlib.redirect_stdout(io.StringIO()),
        ):
            with self.assertRaises(RuntimeError):
                cli.run_turn(messages, "做点事", session)

        self.assertEqual(messages, [], "没有会话文件时整轮回滚")
        self.assertEqual(len(session.plan.snapshot()), 1, "计划不属于历史，不回退")


class ReplCommandTest(SessionFixture):
    def make_repl_session(self, model=None) -> cli.Session:
        return self.make_session(model or FakeModel([]))

    def run_repl(self, session: cli.Session, lines: list[str]) -> str:
        buffer = io.StringIO()
        with (
            patch("builtins.input", side_effect=lines),
            patch.object(cli, "render_markdown", lambda text: None),
            contextlib.redirect_stdout(buffer),
        ):
            code = cli.repl(session)
        self.assertEqual(code, 0)
        return buffer.getvalue()

    def test_slash_plan_prints_the_checklist(self):
        session = self.make_repl_session()
        session.plan.update([{"title": "读入口", "status": "pending"}])
        self.assertIn("[ ] 读入口", self.run_repl(session, ["/plan", "/exit"]))

    def test_new_session_clears_the_plan(self):
        session = self.make_repl_session()
        session.plan.update([{"title": "上一轮的", "status": "in_progress"}])
        self.run_repl(session, ["/new", "/exit"])
        self.assertTrue(session.plan.is_empty)

    def test_help_mentions_plan_and_new(self):
        help_text = self.run_repl(self.make_repl_session(), ["/help", "/exit"])
        self.assertIn("/plan", help_text)
        self.assertIn("/new", help_text)


if __name__ == "__main__":
    unittest.main()
