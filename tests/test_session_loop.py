"""入口与循环的集成：真会话文件 + 假模型，验证保存、恢复、中断和命令。

不联网：模型只是按脚本回放的 FakeModel；文件全部落在 tests/.tmp 下。

跑法（在 CarryCode 仓库根）：

    python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from carrycode import __main__ as cli
from carrycode import memory, plan_context, session_history, session_store
from carrycode.permissions import Permissions
from carrycode.plan import PlanManager
from carrycode.session_report import SessionStats
from carrycode.skills import SkillManager
from carrycode.subagents import SubAgentManager
from carrycode.tools import bind_agents, load_skill, update_plan

CONFIG = {"api_key": "sk-test-secret", "base_url": "https://example.invalid", "model": "test-model"}

# 这些测试不关心 Skill：指向不存在的目录，目录永远是空的
NO_SKILLS = Path(__file__).resolve().parent / ".tmp" / "no-skills"
TMP_ROOT = Path(__file__).resolve().parent / ".tmp"


def text_reply(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def tool_reply(name: str, arguments: dict, tool_id: str = "tool_1") -> dict:
    return {
        "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": arguments}],
        "stop_reason": "tool_use",
    }


def record_count(path: Path) -> int:
    return len([line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()])


class FakeModel:
    """按脚本回放；记下每次请求带的 messages（副本）。"""

    def __init__(self, replies: list) -> None:
        self.replies = list(replies)
        self.calls: list[list[dict]] = []

    def call(self, messages, system, tools, cancel=None):
        self.calls.append(copy.deepcopy(messages))
        reply = self.replies.pop(0)
        if isinstance(reply, BaseException):
            raise reply
        return reply


class PersistenceFixture(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / uuid.uuid4().hex
        self.base.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.root = self.base / "sessions"
        self.workspace = Path.cwd()
        self.store = session_store.SessionStore(self.workspace, root=self.root)
        self.log = self.store.create(model="test-model")
        self.addCleanup(self.log.close)

        self.permissions = Permissions(mode="auto", workspace=self.workspace)
        self.plan = PlanManager()
        update_plan.bind(self.plan, plan_context.render_result)
        self.skills = SkillManager(workspace=NO_SKILLS / "work", home=NO_SKILLS / "home")
        load_skill.bind(self.skills.load)
        self.stats = SessionStats(model=CONFIG["model"], workspace=str(self.workspace))

    def tearDown(self) -> None:
        update_plan.bind(None)
        bind_agents(None)
        load_skill.bind(None)

    def make_session(self, model, worker_model=None) -> cli.Session:
        subagents = SubAgentManager(
            model=worker_model or model,
            permissions=self.permissions,
            workspace=self.workspace,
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
            store=self.store,
            record=self.log,
        )

    def run_turn(self, session: cli.Session, task: str = "做点事") -> tuple[int, list]:
        messages: list = []
        with (
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = cli.run_turn(messages, task, session)
        return result.code, messages

    def run_repl(self, session: cli.Session, lines: list[str], messages: list | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()

        def fake_render(text, stream=None):
            # 恢复展示里的 assistant 文本走 render_markdown；写进 captured stdout 才能断言
            print(text, file=out)

        with (
            patch("builtins.input", side_effect=lines),
            patch.object(cli, "render_markdown", fake_render),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.repl(session, messages if messages is not None else [])
        return code, out.getvalue(), err.getvalue()

    def _finished_session(self, prompt: str, answer: str):
        """另开一条已正常结束的会话，用来测 /sessions 和 /resume。"""
        log = self.store.create(model="test-model")
        turn = log.begin_turn()
        log.append(session_store.message_record(turn, session_history.text_message("user", prompt)))
        log.append(
            session_store.message_record(
                turn, {"role": "assistant", "content": [{"type": "text", "text": answer}]}
            )
        )
        log.append(session_store.turn_end_record(turn, "completed"))
        log.close()
        return log

    def run_cli(self, argv: list[str], model_replies: list | None = None) -> tuple[int, str, str]:
        out, err = io.StringIO(), io.StringIO()
        patches = [
            patch.object(cli, "load_config", lambda: dict(CONFIG)),
            patch.dict(
                os.environ,
                {
                    session_store.SESSION_DIR_ENV: str(self.root),
                    # 记忆目录也指向临时目录：不能读真实项目记忆，否则测试的假模型
                    # 会被筛选/提取请求多消费一轮
                    memory.MEMORY_DIR_ENV: str(self.base / "memory"),
                },
            ),
            patch("builtins.input", side_effect=EOFError),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ]
        if model_replies is not None:
            patches.append(patch.object(cli, "Model", lambda config: FakeModel(model_replies)))
        with contextlib.ExitStack() as stack:
            for item in patches:
                stack.enter_context(item)
            code = cli.main(argv)
        return code, out.getvalue(), err.getvalue()


class SaveTurnTest(PersistenceFixture):
    def test_a_complete_turn_is_saved_and_rebuilds_to_the_same_messages(self):
        model = FakeModel([tool_reply("glob", {"pattern": "*.md"}), text_reply("找到了")])
        code, messages = self.run_turn(self.make_session(model), task="找找 markdown")

        self.assertEqual(code, 0)
        types = [record.data["type"] for record in self.log.read()]
        self.assertEqual(
            types,
            ["session", "message", "message", "tool_start", "tool_result", "message", "turn_end"],
        )
        outcome = self.log.read()[-1].data
        self.assertEqual(outcome["outcome"], "completed")
        self.assertEqual(session_history.rebuild(self.log.read()).messages, messages)
        self.assertEqual(messages[0]["content"][0]["text"], "找找 markdown")
        self.assertEqual(messages[2]["content"][0]["tool_use_id"], "tool_1")

    def test_save_failure_on_the_user_message_does_not_send_a_request(self):
        model = FakeModel([text_reply("不该跑")])
        session = self.make_session(model)

        def broken(record, *, sync=True):
            raise session_store.SessionError("磁盘满了")

        with patch.object(self.log, "append", side_effect=broken):
            with self.assertRaises(session_store.SessionError):
                self.run_turn(session)

        self.assertEqual(model.calls, [], "没存下用户提问就不发请求")
        self.assertEqual([record.data["type"] for record in self.log.read()], ["session"])

    def test_save_failure_before_a_tool_stops_the_loop(self):
        model = FakeModel([tool_reply("glob", {"pattern": "*"}), text_reply("不该跑到这")])
        session = self.make_session(model)
        original = self.log.append

        def failing(record, *, sync=True):
            if record.get("type") == "tool_start":
                raise session_store.SessionError("磁盘满了")
            return original(record, sync=sync)

        with patch.object(self.log, "append", side_effect=failing):
            with self.assertRaises(session_store.SessionError):
                self.run_turn(session)

        self.assertEqual(session.stats.total_tool_calls, 0, "tool_start 没写进去就不执行工具")
        records = self.log.read()
        self.assertEqual(records[-1].data["outcome"], "interrupted")
        recovery = [record for record in records if record.data["type"] == "recovery"]
        self.assertEqual(recovery[-1].data["synthetic"], [{"tool_use_id": "tool_1", "state": "not_started"}])
        rebuilt = session_history.rebuild(records)
        self.assertIsNone(rebuilt.unfinished_turn)
        self.assertIn("没有开始", rebuilt.messages[-1]["content"][0]["content"])

    def test_save_failure_after_a_tool_keeps_the_side_effect_and_marks_it_unknown(self):
        target = self.base / "written.txt"
        model = FakeModel(
            [
                tool_reply("write_file", {"path": str(target), "content": "hello"}),
                text_reply("不该跑到这"),
            ]
        )
        session = self.make_session(model)
        original = self.log.append

        def failing(record, *, sync=True):
            if record.get("type") == "tool_result":
                raise session_store.SessionError("磁盘满了")
            return original(record, sync=sync)

        with patch.object(self.log, "append", side_effect=failing):
            with self.assertRaises(session_store.SessionError):
                self.run_turn(session)

        self.assertEqual(target.read_text(encoding="utf-8"), "hello", "工具副作用已经发生，不能假装没有")
        rebuilt = session_history.rebuild(self.log.read())
        self.assertIn("结果未知", rebuilt.messages[-1]["content"][0]["content"])
        recovery = [record for record in self.log.read() if record.data["type"] == "recovery"]
        self.assertEqual(recovery[-1].data["synthetic"], [{"tool_use_id": "tool_1", "state": "unknown"}])

    def test_interrupt_after_a_tool_start_keeps_partial_records(self):
        model = FakeModel([tool_reply("glob", {"pattern": "*"}), text_reply("不该跑到这")])
        session = self.make_session(model)
        session.plan.update([{"title": "读入口", "status": "pending"}])

        with patch.object(cli, "dispatch", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.run_turn(session)

        records = self.log.read()
        self.assertEqual(records[-1].data["outcome"], "interrupted")
        rebuilt = session_history.rebuild(records)
        self.assertEqual(rebuilt.messages[-1]["content"][0]["type"], "tool_result")
        self.assertIn("结果未知", rebuilt.messages[-1]["content"][0]["content"])
        self.assertEqual(len(session.plan.snapshot()), 1, "计划不属于历史，不跟着回退")

    def test_model_failure_after_tools_keeps_the_tool_records(self):
        model = FakeModel([tool_reply("glob", {"pattern": "*"}), RuntimeError("连不上了")])
        session = self.make_session(model)
        session.plan.update([{"title": "先看文件", "status": "in_progress"}])
        messages: list = []
        with (
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(RuntimeError):
                cli.run_turn(messages, "做点事", session)

        records = self.log.read()
        self.assertIn("tool_result", [record.data["type"] for record in records])
        self.assertEqual(records[-1].data["outcome"], "interrupted")
        self.assertEqual(session_history.rebuild(records).messages, messages)
        self.assertEqual(len(session.plan.snapshot()), 1, "计划在中断后保持原样")

    def test_a_failing_second_tool_result_stops_the_rest_of_the_batch(self):
        target = self.base / "batch.txt"
        batch = {
            "content": [
                {"type": "tool_use", "id": "tool_a", "name": "write_file", "input": {"path": str(target), "content": "x"}},
                {"type": "tool_use", "id": "tool_b", "name": "glob", "input": {"pattern": "*"}},
            ],
            "stop_reason": "tool_use",
        }
        session = self.make_session(FakeModel([batch, text_reply("不该跑到这")]))
        original = self.log.append

        def failing(record, *, sync=True):
            if record.get("type") == "tool_result":
                raise session_store.SessionError("磁盘满了")
            return original(record, sync=sync)

        with patch.object(self.log, "append", side_effect=failing):
            with self.assertRaises(session_store.SessionError):
                self.run_turn(session)

        self.assertEqual(target.read_text(encoding="utf-8"), "x", "第一个工具的副作用已经发生")
        self.assertEqual(session.stats.total_tool_calls, 1, "第二个工具不该执行")
        rebuilt = session_history.rebuild(self.log.read())
        self.assertEqual(
            [(call.tool_use_id, call.state) for call in rebuilt.synthetic],
            [("tool_a", "unknown"), ("tool_b", "not_started")],
        )
        batch_blocks = rebuilt.messages[-1]["content"]
        self.assertEqual([block["tool_use_id"] for block in batch_blocks], ["tool_a", "tool_b"], "同批结果放在同一条 user 消息里")

    def test_empty_model_response_is_not_saved_as_an_assistant_message(self):
        model = FakeModel([{"content": [], "stop_reason": "end_turn"}] * 3)
        code, messages = self.run_turn(self.make_session(model))

        self.assertEqual(code, 1)
        self.assertEqual(len(messages), 1)
        self.assertEqual(messages[0]["role"], "user")
        self.assertEqual(len(messages[0]["content"]), 3)
        records = self.log.read()
        self.assertEqual([record.data["type"] for record in records], ["session", "message", "message", "message", "turn_end"])
        self.assertEqual(records[-1].data["outcome"], "incomplete")
        self.assertEqual(session_history.rebuild(records).messages, messages)

    def test_long_tool_output_is_stored_in_full(self):
        long_output = "第几行\n" * 800

        def fake_dispatch(call, permissions):
            return {"type": "tool_result", "tool_use_id": call["id"], "content": long_output, "is_error": False}

        session = self.make_session(FakeModel([tool_reply("glob", {"pattern": "*"}), text_reply("看完了")]))
        with patch.object(cli, "dispatch", fake_dispatch):
            code, messages = self.run_turn(session)

        self.assertEqual(code, 0)
        results = [record.data for record in self.log.read() if record.data["type"] == "tool_result"]
        self.assertEqual(results[0]["result"]["content"], long_output, "终端可以截断，记录里必须是全文")
        self.assertEqual(messages[-2]["content"][0]["content"], long_output)

    def test_synthesis_messages_are_saved_when_they_stay_in_history(self):
        worker = FakeModel([text_reply("worker 报告：查完了")])
        main = FakeModel(
            [
                tool_reply("spawn_agent", {"task": "查"}),
                text_reply("等报告。"),
                text_reply("综合结论"),
            ]
        )
        session = self.make_session(main, worker)
        code, messages = self.run_turn(session)

        self.assertEqual(code, 0)
        records = self.log.read()
        internal = [record.data for record in records if record.data.get("internal") == "synthesize"]
        self.assertEqual(len(internal), 1)
        self.assertEqual([record.data["type"] for record in records[-3:-1]], ["message", "message"])
        self.assertEqual(session_history.rebuild(records).messages, messages)
        self.assertEqual(messages[-1]["content"][0]["text"], "综合结论")

    def test_failed_synthesis_withdraws_its_internal_message(self):
        worker = FakeModel([text_reply("worker 报告：查完了")])
        main = FakeModel(
            [
                tool_reply("spawn_agent", {"task": "查"}),
                text_reply("等报告。"),
                RuntimeError("连不上 https://example.invalid"),
            ]
        )
        code, messages = self.run_turn(self.make_session(main, worker))

        self.assertEqual(code, 1)
        records = self.log.read()
        self.assertFalse(
            any(record.data.get("internal") for record in records),
            "被撤掉的综合请求不能进恢复历史",
        )
        self.assertIn("tool_result", [record.data["type"] for record in records], "已执行的工具记录要留着")
        self.assertEqual(records[-1].data["outcome"], "incomplete")
        self.assertEqual(session_history.rebuild(records).messages, messages)
        self.assertEqual(messages[-1]["role"], "assistant")

    def test_save_failure_during_synthesis_is_not_swallowed(self):
        worker = FakeModel([text_reply("worker 报告：查完了")])
        main = FakeModel(
            [
                tool_reply("spawn_agent", {"task": "查"}),
                text_reply("等报告。"),
                text_reply("综合结论"),
            ]
        )
        session = self.make_session(main, worker)
        original = self.log.append
        messages: list = []

        def failing(record, *, sync=True):
            if record.get("internal") == "synthesize":
                raise session_store.SessionError("磁盘满了")
            return original(record, sync=sync)

        with (
            patch.object(self.log, "append", side_effect=failing),
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            with self.assertRaises(session_store.SessionError):
                cli.run_turn(messages, "做点事", session)

        records = self.log.read()
        self.assertEqual(records[-1].data["outcome"], "interrupted")
        self.assertEqual(session_history.rebuild(records).messages, messages)

    def test_step_limit_is_recorded_as_incomplete_and_the_conclusion_is_saved(self):
        replies = [tool_reply("glob", {"pattern": "*"}, f"tool_{index}") for index in range(cli.MAX_STEPS)]
        replies.append(text_reply("收尾结论"))
        code, messages = self.run_turn(self.make_session(FakeModel(replies)))

        self.assertEqual(code, 0)
        records = self.log.read()
        self.assertEqual(records[-1].data["outcome"], "incomplete", "撞了步数上限就不算完成")
        internal = [record.data for record in records if record.data.get("internal") == "conclude"]
        self.assertEqual(len(internal), 1, "收尾请求也留在记录里")
        self.assertEqual(session_history.rebuild(records).messages, messages)


class CommandTest(PersistenceFixture):
    def test_sessions_lists_the_current_workspace(self):
        other = self._finished_session("旧问题在这里", "旧回答在这里")
        session = self.make_session(FakeModel([]))

        code, out, _err = self.run_repl(session, ["/sessions", "/exit"])

        self.assertEqual(code, 0)
        self.assertIn(other.id, out)
        self.assertIn("旧问题在这里", out)
        self.assertIn(self.log.id, out)

    def test_resume_shows_the_history_and_resets_the_plan(self):
        other = self._finished_session("旧问题在这里", "旧回答在这里")
        session = self.make_session(FakeModel([]))
        session.plan.update([{"title": "上一场的计划", "status": "pending"}])
        messages = [session_history.text_message("user", "当前会话里的")]

        code, out, _err = self.run_repl(session, [f"/resume {other.id}", "/exit"], messages)
        self.addCleanup(session.record.close)

        self.assertEqual(code, 0)
        self.assertIn("恢复会话", out)
        self.assertIn("旧问题在这里", out)
        self.assertIn("旧回答在这里", out)
        self.assertEqual(out.count("旧问题在这里"), 1, "用户问题只展示一次")
        self.assertEqual(session.record.id, other.id)
        self.assertEqual(messages[0]["content"][0]["text"], "旧问题在这里")
        self.assertEqual(messages[1]["content"][0]["text"], "旧回答在这里")
        self.assertTrue(session.plan.is_empty, "恢复不恢复计划")

    def _partial_tool_session(self):
        log = self.store.create(model="test-model")
        turn = log.begin_turn()
        log.append(session_store.message_record(turn, session_history.text_message("user", "跑个命令")))
        log.append(
            session_store.message_record(
                turn,
                {
                    "role": "assistant",
                    "content": [
                        {"type": "text", "text": "我先看看"},
                        {"type": "tool_use", "id": "tool_1", "name": "bash", "input": {"command": "dir"}},
                    ],
                },
            )
        )
        log.append(session_store.tool_start_record(turn, {"id": "tool_1"}))
        log.append(
            session_store.tool_result_record(
                turn,
                {"type": "tool_result", "tool_use_id": "tool_1", "content": "a.txt", "is_error": False},
            )
        )
        log.append(
            session_store.message_record(turn, {"role": "assistant", "content": [{"type": "text", "text": "看完了"}]})
        )
        log.append(session_store.turn_end_record(turn, "completed"))
        log.close()
        return log

    def test_resume_restores_tool_history(self):
        partial = self._partial_tool_session()
        session = self.make_session(FakeModel([]))
        messages: list = []

        code, out, _err = self.run_repl(session, [f"/resume {partial.id}", "/exit"], messages)
        self.addCleanup(session.record.close)

        self.assertEqual(code, 0)
        self.assertEqual([message["role"] for message in messages], ["user", "assistant", "user", "assistant"])
        self.assertEqual([block["text"] for block in messages[0]["content"]], ["跑个命令"])
        self.assertEqual(
            messages[1]["content"][0]["text"],
            "我先看看",
        )
        self.assertEqual(messages[1]["content"][1]["type"], "tool_use")
        self.assertEqual(messages[2]["content"][0]["type"], "tool_result")
        self.assertIn("未在此展开", out)
        self.assertNotIn("bash:", out)
        self.assertIn("看完了", out)

    def test_turn_after_resume_gets_tool_blocks(self):
        partial = self._partial_tool_session()
        model = FakeModel([text_reply("继续做完了")])
        session = self.make_session(model)
        messages: list = []

        code, _out, _err = self.run_repl(
            session, [f"/resume {partial.id}", "继续", "/exit"], messages
        )
        self.addCleanup(session.record.close)

        self.assertEqual(code, 0)
        self.assertTrue(model.calls, "恢复后接着跑了一轮")
        sent = model.calls[0]
        self.assertIn("tool_use", json.dumps(sent, ensure_ascii=False))
        self.assertIn("tool_result", json.dumps(sent, ensure_ascii=False))
        self.assertEqual([block["text"] for block in sent[0]["content"]], ["跑个命令"])
        self.assertEqual(sent[1]["content"][0]["text"], "我先看看")
        self.assertEqual([block["text"] for block in sent[-1]["content"]], ["继续"])

    def test_resume_failure_keeps_the_current_session(self):
        broken_id = "20260405-153012-deadbeef"
        (self.store.directory / f"{broken_id}.jsonl").write_text("这不是 JSON\n", encoding="utf-8")
        session = self.make_session(FakeModel([]))
        messages = [session_history.text_message("user", "还在当前会话")]

        code, _out, err = self.run_repl(session, [f"/resume {broken_id}", "/exit"], messages)

        self.assertEqual(code, 0)
        self.assertNotEqual(session.record.id, broken_id)
        self.assertEqual(session.record.id, self.log.id)
        self.assertEqual(messages, [session_history.text_message("user", "还在当前会话")])
        self.assertIn("不是合法 JSON", err)

    def test_new_starts_a_new_session_and_keeps_the_old_file(self):
        session = self.make_session(FakeModel([]))
        old_id = self.log.id
        old_path = self.log.path
        messages = [session_history.text_message("user", "旧的一轮")]

        code, out, _err = self.run_repl(session, ["/new", "/exit"], messages)
        self.addCleanup(session.record.close)

        self.assertEqual(code, 0)
        self.assertNotEqual(session.record.id, old_id)
        self.assertTrue(old_path.is_file(), "旧记录不能删")
        self.assertEqual(messages, [])
        self.assertIn("已开新会话", out)

    def test_resume_command_without_an_id_prints_usage(self):
        session = self.make_session(FakeModel([]))
        code, out, _err = self.run_repl(session, ["/resume", "/exit"])
        self.assertEqual(code, 0)
        self.assertIn("用法：/resume", out)

    def test_help_mentions_the_new_commands(self):
        session = self.make_session(FakeModel([]))
        _code, out, _err = self.run_repl(session, ["/help", "/exit"])
        for command in ("/sessions", "/resume", "/new"):
            self.assertIn(command, out)


class CliTest(PersistenceFixture):
    def test_one_shot_run_prints_the_session_id_and_saves_it(self):
        code, out, _err = self.run_cli(["做个小事"], model_replies=[text_reply("做完了")])

        self.assertEqual(code, 0)
        self.assertIn("会话 ID", out)
        summary = next(summary for summary in self.store.list() if summary.id != self.log.id)
        self.assertIn(summary.id, out)
        self.assertIn("--resume", out)
        with self.store.open(summary.id) as saved_log:
            saved = session_history.rebuild(saved_log.read())
        self.assertEqual(saved.turns[0].outcome, "completed")
        self.assertEqual(saved.turns[0].items[-1].text, "做完了")

    def test_resume_cli_shows_history_writes_recovery_once_and_can_continue(self):
        partial = self.store.create(model="test-model")
        turn = partial.begin_turn()
        partial.append(session_store.message_record(turn, session_history.text_message("user", "跑个命令")))
        partial.append(
            session_store.message_record(
                turn,
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "tool_1", "name": "bash", "input": {"command": "dir"}}],
                },
            )
        )
        partial.append(session_store.tool_start_record(turn, {"id": "tool_1"}))
        partial.close()
        before = len(session_store.read_records(partial.path).records)

        code, out, err = self.run_cli(["--resume", partial.id])

        self.assertEqual(code, 0)
        self.assertIn("恢复会话", out)
        self.assertIn("跑个命令", out)
        self.assertIn("上一轮（第 1 轮）没有结束标记", err)
        self.assertIn("结果未知", err)
        records = session_store.read_records(partial.path).records
        self.assertEqual(len(records), before + 2, "recovery + turn_end 各写一次")
        self.assertEqual(records[-2].data["type"], "recovery")
        self.assertEqual(records[-2].data["synthetic"], [{"tool_use_id": "tool_1", "state": "unknown"}])
        self.assertEqual(records[-1].data["outcome"], "interrupted")

        # 再恢复一次：历史一样，不再追加记录。
        code, out, err = self.run_cli(["--resume", partial.id])
        self.assertEqual(code, 0)
        self.assertIn("跑个命令", out)
        self.assertEqual(len(session_store.read_records(partial.path).records), before + 2)
        self.assertNotIn("恢复标记已写回", out)

    def test_resume_cli_with_a_task_continues_on_the_restored_history(self):
        partial = self.store.create(model="test-model")
        turn = partial.begin_turn()
        partial.append(session_store.message_record(turn, session_history.text_message("user", "跑个命令")))
        partial.append(
            session_store.message_record(
                turn,
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "tool_1", "name": "bash", "input": {"command": "dir"}}],
                },
            )
        )
        partial.append(session_store.tool_start_record(turn, {"id": "tool_1"}))
        partial.close()

        model_replies = [text_reply("继续做完了")]
        code, out, _err = self.run_cli(["--resume", partial.id, "继续"], model_replies=model_replies)

        self.assertEqual(code, 0)
        self.assertIn("继续做完了", out)
        records = session_store.read_records(partial.path).records
        self.assertEqual(
            [record.data["turn"] for record in records if record.data.get("type") == "message"],
            [1, 1, 2, 2],
            "恢复后接着的轮次号从 2 开始，不回退也不重复",
        )
        rebuilt = session_history.rebuild(records)
        self.assertEqual([message["role"] for message in rebuilt.messages], ["user", "assistant", "user", "assistant"])
        self.assertIn("结果未知", rebuilt.messages[2]["content"][0]["content"])
        self.assertIn("继续", rebuilt.messages[2]["content"][1]["text"])
        self.assertEqual(rebuilt.messages[-1]["content"][0]["text"], "继续做完了")

    def test_resume_repairs_and_reports_a_truncated_tail(self):
        partial = self._finished_session("旧问题", "旧回答")
        with open(partial.path, "ab") as handle:
            handle.write('{"v":1,"type":"message","turn":1'.encode("utf-8"))

        code, out, err = self.run_cli(["--resume", partial.id])

        self.assertEqual(code, 0)
        self.assertIn("不完整", err)
        self.assertIn("broken-tail", err)
        self.assertIn("旧问题", out)
        self.assertEqual(
            session_store.read_records(partial.path).truncated_tail,
            "",
            "打开会话时应该已经修好末尾",
        )

    def test_recovery_retry_does_not_duplicate_the_recovery_record(self):
        """上次写了 recovery、没来得及写 turn_end：重试只补结束标记。"""
        partial = self.store.create(model="test-model")
        turn = partial.begin_turn()
        partial.append(session_store.message_record(turn, session_history.text_message("user", "跑个命令")))
        partial.append(
            session_store.message_record(
                turn,
                {
                    "role": "assistant",
                    "content": [{"type": "tool_use", "id": "tool_1", "name": "bash", "input": {"command": "dir"}}],
                },
            )
        )
        partial.append(session_store.tool_start_record(turn, {"id": "tool_1"}))
        partial.append(session_store.recovery_record(turn, [("tool_1", "unknown")]))
        partial.close()
        before = record_count(partial.path)

        code, out, _err = self.run_cli(["--resume", partial.id])

        self.assertEqual(code, 0)
        self.assertIn("跑个命令", out)
        records = session_store.read_records(partial.path).records
        self.assertEqual(records[-1].data["type"], "turn_end")
        self.assertEqual([record.data["type"] for record in records].count("recovery"), 1)
        self.assertEqual(record_count(partial.path), before + 1)

    def test_resume_of_a_missing_session_exits_with_an_error(self):
        code, _out, err = self.run_cli(["--resume", "20260405-153012-deadbeef"])
        self.assertEqual(code, 2)
        self.assertIn("找不到会话", err)

    def test_session_file_is_private_and_not_in_the_workspace(self):
        _code, _out, _err = self.run_cli(["做个小事"], model_replies=[text_reply("好")])
        summary = next(summary for summary in self.store.list() if summary.id != self.log.id)
        self.assertEqual(summary.path.parent, self.store.directory)
        self.assertIn("sessions", str(summary.path))
        self.assertNotIn(str(Path.cwd().name), str(summary.path.parent.name), "目录名是工作区哈希")
        # 记录里不能出现密钥
        raw = summary.path.read_text(encoding="utf-8")
        self.assertNotIn("api_key", raw)
        self.assertNotIn(CONFIG["api_key"], raw)

class RecordShapeTest(PersistenceFixture):
    def test_a_turn_can_be_replayed_by_a_second_process(self):
        """模拟“退出再进来”：关掉写者，重新打开并重建，消息一字不差。"""
        model = FakeModel(
            [
                tool_reply("glob", {"pattern": "*.py"}),
                text_reply("数完了"),
            ]
        )
        _code, messages = self.run_turn(self.make_session(model))
        self.log.close()

        reopened = self.store.open(self.log.id)
        self.addCleanup(reopened.close)
        rebuilt = session_history.rebuild(reopened.read())
        self.assertEqual(rebuilt.messages, messages)
        self.assertIsNone(rebuilt.unfinished_turn)
        self.assertEqual(json.dumps(rebuilt.messages, ensure_ascii=False), json.dumps(messages, ensure_ascii=False))

    def test_thinking_and_unknown_blocks_survive_the_round_trip(self):
        thinking = {"type": "thinking", "thinking": "想一想", "signature": "sig"}
        model = FakeModel(
            [
                {
                    "content": [thinking, {"type": "text", "text": "答案", "provider_extra": {"k": 1}}],
                    "stop_reason": "end_turn",
                }
            ]
        )
        _code, messages = self.run_turn(self.make_session(model))
        self.log.close()

        reopened = self.store.open(self.log.id)
        self.addCleanup(reopened.close)
        rebuilt = session_history.rebuild(reopened.read())
        self.assertEqual(rebuilt.messages, messages)
        self.assertEqual(rebuilt.messages[1]["content"][0], thinking)
        self.assertEqual(rebuilt.messages[1]["content"][1]["provider_extra"], {"k": 1})


if __name__ == "__main__":
    unittest.main()

