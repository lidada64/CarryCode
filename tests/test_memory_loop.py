"""循环里的项目记忆：轮后提取、次轮注入、压缩后重排、恢复与新会话复用。"""

from __future__ import annotations

import contextlib
import io
import json
import shutil
import sys
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from carrycode import compact, memory, memory_context, plan_context, session_history, session_store
from carrycode import __main__ as cli
from carrycode.permissions import Permissions
from carrycode.plan import PlanManager
from carrycode.rules import RuleManager
from carrycode.session_report import SessionStats
from carrycode.skills import SkillManager
from carrycode.subagents import SubAgentManager
from carrycode.tools import bind_agents, load_skill, update_plan
from carrycode.tools import memory as memory_tool

TMP_ROOT = Path(__file__).resolve().parent / ".tmp"
CONFIG = {"api_key": "sk-test", "base_url": "https://demo.invalid", "model": "deepseek-flash"}

TASK = "任务：看完这个目录里的文件，说清各自负责什么。" + "细节" * 300
REPLY = "回答：看完了。这里有三处重复的校验逻辑，建议合并。" + "结论" * 800
SUMMARY = "1. 原始目标：看完目录并总结。\n2. 已做的决定：合并重复校验。\n3. 当前状态：尚未开始。"

ADD_TAB = json.dumps(
    [
        {
            "action": "add",
            "source_turn": 1,
            "name": "缩进用 tab",
            "type": "user",
            "description": "用户要求 Python 缩进用 tab",
            "body": "写 Python 用 tab 缩进，不要用空格。和现有代码保持一致。",
        }
    ]
)


def update_tab(entry_id: str, source_turn: int = 4) -> str:
    return json.dumps(
        [
            {
                "action": "update",
                "id": entry_id,
                "source_turn": source_turn,
                "name": "缩进用 tab",
                "type": "user",
                "description": "用户要求 Python 缩进用 tab（补充行宽）",
                "body": "写 Python 用 tab 缩进，行宽 100，不用空格。",
            }
        ]
    )


class FakeModel:
    """按 system 分派：主对话、筛选、提取、整理、摘要各走一条。"""

    def __init__(self) -> None:
        self.select = "[0]"
        self.extract = "[]"
        self.consolidate = "[]"
        self.summary = SUMMARY
        self.main = REPLY
        # 非空时下一次主对话先回一个 tool_use，用来走 memory 工具那条路
        self.main_tool: dict | None = None
        self.calls: list[dict] = []

    def call(self, messages, system, tools, cancel=None):
        if system == memory.SELECT_SYSTEM:
            kind, text = "select", self.select
        elif system == memory.EXTRACT_SYSTEM:
            kind, text = "extract", self.extract
        elif system == memory.CONSOLIDATE_SYSTEM:
            kind, text = "consolidate", self.consolidate
        elif system == compact.SUMMARY_SYSTEM:
            kind, text = "summary", self.summary
        else:
            kind, text = "main", self.main
        self.calls.append({"kind": kind, "system": system, "messages": json.loads(json.dumps(messages))})
        usage = {"input_tokens": max(1, compact.base_estimate(messages)), "output_tokens": 10}
        if kind == "main" and self.main_tool is not None:
            tool = self.main_tool
            self.main_tool = None
            block = {"type": "tool_use", "id": "tool-1", "name": tool["name"], "input": tool["input"]}
            return {"content": [block], "stop_reason": "tool_use", "usage": usage}
        return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn", "usage": usage}

    def of(self, kind: str) -> list[dict]:
        return [call for call in self.calls if call["kind"] == kind]


class LoopCase(unittest.TestCase):
    """装配和断言；不自己收用例，免得基类的用例被子类重复跑一遍。

    low_trigger 为真时把批量提取门槛压到 0，让每轮都提取：这些用例关心的是
    提取之后怎么注入；门槛本身在 tests/test_memory.py 的 TriggerTest 里单独验。
    """

    low_trigger = True

    def setUp(self) -> None:
        self.base = TMP_ROOT / f"memory-loop-{uuid.uuid4().hex}"
        self.workspace = self.base / "workspace"
        self.workspace.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.home = self.base / "home"
        self.memory_root = self.base / "memory"
        self.store = session_store.SessionStore(self.workspace, root=self.base / "sessions")
        self.events: list[str] = []
        self.model = FakeModel()
        if self.low_trigger:
            patcher = patch.object(memory, "EXTRACT_TRIGGER_TOKENS", 0)
            patcher.start()
            self.addCleanup(patcher.stop)

    def tearDown(self) -> None:
        update_plan.bind(None)
        bind_agents(None)
        load_skill.bind(None)
        memory_tool.bind(None)

    # -- 装配 -------------------------------------------------------

    def make_session(self, log) -> cli.Session:
        permissions = Permissions(mode="auto", workspace=self.workspace)
        plan = PlanManager()
        update_plan.bind(plan, plan_context.render_result)
        skills = SkillManager(workspace=self.workspace, home=self.home / "skills")
        load_skill.bind(skills.load)
        stats = SessionStats(model=CONFIG["model"], workspace=str(self.workspace))
        subagents = SubAgentManager(
            model=self.model, permissions=permissions, workspace=self.workspace, stats=stats
        )
        bind_agents(subagents)
        rules = RuleManager(
            workspace=self.workspace,
            home=self.home,
            project_root=self.workspace,
            emit=self.events.append,
        )
        manager = memory.MemoryManager(
            project_root=self.workspace, root=self.memory_root, emit=self.events.append
        )
        session = cli.Session(
            config=CONFIG,
            model=self.model,
            permissions=permissions,
            plan=plan,
            skills=skills,
            subagents=subagents,
            stats=stats,
            rules=rules,
            memory=manager,
            store=self.store,
            record=log,
            # 小窗口让压缩在十几轮内发生；注入预算按触发线算，仍然放得下一块记忆
            budget=compact.Budget(window=9_000, max_output=1_000, effective=8_000, source="测试"),
        )
        manager.bind_request(
            lambda messages, system, tools, purpose="memory": session.request(
                messages, system, tools, track_context=False, purpose=purpose
            )
        )
        return session

    def run_turn(self, session, messages, task: str) -> int:
        with (
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return cli.run_turn(messages, task, session)

    def records(self, log) -> list[dict]:
        return [record.data for record in session_store.read_records(log.path).records]

    def memory_injects(self, log) -> list[dict]:
        return [record for record in self.records(log) if record.get("type") == "memory_inject"]

    def memory_block_text(self, messages) -> str:
        for text in self.texts(messages):
            if text.startswith("[项目记忆]"):
                return text
        return ""

    @staticmethod
    def texts(messages) -> list[str]:
        """按顺序取出所有纯文本块，避免拿 JSON 序列化结果比带换行的正文。"""
        result: list[str] = []
        for message in messages:
            for block in message.get("content") or []:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ):
                    result.append(block["text"])
        return result

    def assert_same_rebuild(self, log, messages) -> session_history.History:
        history = session_history.rebuild(log.read())
        self.assertEqual(history.messages, messages, "会话文件重建的历史必须和内存逐字一致")
        return history

    # -- 用例 -------------------------------------------------------


class MemoryLoopTest(LoopCase):
    def test_extract_then_inject_then_dedupe_then_update(self) -> None:
        log = self.store.create(model=CONFIG["model"])
        self.addCleanup(log.close)
        session = self.make_session(log)
        messages: list = []

        # 第一轮：用户表达偏好；轮后提取写入记忆，但这一轮不注入
        self.model.extract = ADD_TAB
        self.run_turn(session, messages, "记住：以后写 Python 用 tab 缩进，不要用空格。")

        entries = session.memory.entries
        self.assertEqual([entry.name for entry in entries], ["缩进用 tab"])
        self.assertTrue(session.memory.store.entry_path(entries[0].id).is_file())
        self.assertEqual(session.memory.state.processed_through(log.id), 1)
        self.assertEqual(self.memory_injects(log), [])
        self.assertEqual(self.memory_block_text(messages), "")

        # 第二轮：相关问题 → 筛选命中 → 追加一块记忆
        self.model.extract = "[]"
        self.model.select = "[0]"
        self.run_turn(session, messages, "第一次写代码，缩进用哪种？")

        block = self.memory_block_text(messages)
        self.assertIn("缩进用 tab", block)
        self.assertIn("写 Python 用 tab 缩进", block)
        injects = self.memory_injects(log)
        self.assertEqual(len(injects), 1)
        self.assertEqual(injects[0]["turn"], 2)
        self.assertEqual(injects[0]["text"], block)
        # 记忆只追加在用户提问后面，主请求的 system 里不出现记忆正文
        main = self.model.of("main")[-1]
        self.assertIn(block, self.texts(main["messages"]))
        self.assertNotIn("写 Python 用 tab 缩进", main["system"])
        # 筛选/提取请求不进主对话 messages
        main_texts = "\n".join(self.texts(messages))
        self.assertNotIn("记忆目录", main_texts)
        self.assertNotIn("对话证据", main_texts)

        # 第三轮：同一修订不再重复追加
        self.run_turn(session, messages, "再写一个文件看看。")
        self.assertEqual(len(self.memory_injects(log)), 1)

        # 第四轮：轮后更新出修订 2
        entry_id = session.memory.entries[0].id
        self.model.extract = update_tab(entry_id)
        self.run_turn(session, messages, "补充一下：行宽 100。")
        self.assertEqual(session.memory.entries[0].revision, 2)

        # 第五轮：新版本追加成一块，并标明替代哪个修订
        self.model.extract = "[]"
        self.run_turn(session, messages, "缩进和行宽按什么来？")

        injects = self.memory_injects(log)
        self.assertEqual(len(injects), 2)
        self.assertIn("替代此前的修订 1", injects[1]["text"])
        self.assertIn("行宽 100", injects[1]["text"])
        self.assertEqual(session.memory_context.versions(messages), {entry_id: 2})
        self.assert_same_rebuild(log, messages)

    def test_relevant_selection_can_return_nothing(self) -> None:
        log = self.store.create(model=CONFIG["model"])
        self.addCleanup(log.close)
        session = self.make_session(log)
        messages: list = []
        self.model.extract = ADD_TAB
        self.run_turn(session, messages, "记住：以后写 Python 用 tab 缩进。")

        self.model.extract = "[]"
        self.model.select = "[]"  # 模型判断与当前任务无关
        self.run_turn(session, messages, "今天天气怎么样？")

        self.assertEqual(self.memory_injects(log), [])
        self.assertEqual(self.memory_block_text(messages), "")

    def test_extraction_reads_raw_log_across_compaction(self) -> None:
        log = self.store.create(model=CONFIG["model"])
        self.addCleanup(log.close)
        session = self.make_session(log)
        messages: list = []
        self.model.extract = ADD_TAB
        self.run_turn(session, messages, "记住：以后写 Python 用 tab 缩进，不要用空格。")
        first_task = session.memory.entries[0].name

        self.model.extract = "[]"
        for _ in range(16):
            self.run_turn(session, messages, TASK)
            if any(record.get("type") == "compact" for record in self.records(log)):
                break
        compacts = [record for record in self.records(log) if record.get("type") == "compact"]
        self.assertTrue(compacts, "这么多轮应该已经压缩过一次")

        # 压缩把第一轮的原文挤出了上下文
        self.assertNotIn("以后写 Python 用 tab 缩进", "\n".join(self.texts(messages)))

        # 把提取进度清掉，模拟「进度落后」：提取必须从原始日志拿到被压掉的原文
        state = session.memory.state
        state.sessions.clear()
        session.memory.store.save_state(state)
        report = session.memory.extract(records=log.read(), session_id=log.id)

        extract_prompts = [call["messages"][0]["content"][0]["text"] for call in self.model.of("extract")]
        self.assertTrue(
            any("以后写 Python 用 tab 缩进" in prompt for prompt in extract_prompts),
            "提取输入来自原始日志，不是压缩后的 messages",
        )
        self.assertEqual(report.problems, [])
        self.assertEqual([entry.name for entry in session.memory.entries], [first_task])
        self.assert_same_rebuild(log, messages)

    def test_compaction_keeps_memory_after_summary_and_matches_rebuild(self) -> None:
        log = self.store.create(model=CONFIG["model"])
        self.addCleanup(log.close)
        session = self.make_session(log)
        messages: list = []
        self.model.extract = ADD_TAB
        self.run_turn(session, messages, "记住：以后写 Python 用 tab 缩进，不要用空格。")
        self.model.extract = "[]"
        self.run_turn(session, messages, "第一次写代码，缩进用哪种？")
        block = self.memory_block_text(messages)
        self.assertTrue(block)

        for _ in range(16):
            self.run_turn(session, messages, TASK)
            if any(record.get("type") == "compact" for record in self.records(log)):
                break
        compacts = [record for record in self.records(log) if record.get("type") == "compact"]
        self.assertTrue(compacts)

        # 摘要输入里不能出现记忆块
        summary_prompts = [
            call["messages"][0]["content"][0]["text"] for call in self.model.of("summary")
        ]
        self.assertTrue(summary_prompts)
        self.assertFalse(any("缩进用 tab" in prompt for prompt in summary_prompts))

        # 压缩后的形状：摘要在前，记忆块在摘要之后、尾段之前，且只出现一次
        first_texts = [block["text"] for block in messages[0]["content"]]
        self.assertIn("[上下文压缩]", first_texts[0])
        memory_texts = [text for text in first_texts if text.startswith("[项目记忆]")]
        self.assertEqual(len(memory_texts), 1)
        self.assertEqual(memory_texts[0], block, "重新放进去的还是同一块正文")
        self.assertEqual(self.texts(messages).count(block), 1)
        self.assertEqual(session.memory_context.versions(messages), {session.memory.entries[0].id: 1})

        history = self.assert_same_rebuild(log, messages)
        self.assertEqual([item["text"] for item in history.memory_blocks], [block])
        self.assertEqual(
            {block["text"] for block in history.memory_blocks},
            {item.text for item in session.memory_context.blocks},
            "恢复出来的注入集合要和内存里的一致",
        )

    def test_repl_memory_command_is_read_only(self) -> None:
        log = self.store.create(model=CONFIG["model"])
        self.addCleanup(log.close)
        session = self.make_session(log)
        out = io.StringIO()

        with (
            patch("builtins.input", side_effect=["/memory", "/exit"]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = cli.repl(session, [])

        self.assertEqual(code, 0)
        self.assertIn("项目记忆 0 条", out.getvalue())
        self.assertIn(str(session.memory.store.base), out.getvalue())
        self.assertEqual(self.memory_injects(log), [], "/memory 不许写会话文件")

    def test_new_session_clears_injections_but_keeps_project_memory(self) -> None:
        log = self.store.create(model=CONFIG["model"])
        session = self.make_session(log)
        self.addCleanup(lambda: session.record.close() if session.record is not None else None)
        messages: list = []
        self.model.extract = ADD_TAB
        self.run_turn(session, messages, "记住：以后写 Python 用 tab 缩进。")
        self.model.extract = "[]"
        self.run_turn(session, messages, "缩进用哪种？")
        self.assertTrue(session.memory_context.blocks)
        entries_before = [entry.id for entry in session.memory.entries]

        out = io.StringIO()
        with (
            patch("builtins.input", side_effect=["/new", "/memory", "/exit"]),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            code = cli.repl(session, messages)

        self.assertEqual(code, 0)
        self.assertEqual(messages, [], "/new 要清空会话上下文")
        self.assertEqual(session.memory_context.blocks, (), "/new 要清空注入集合")
        self.assertIn("项目记忆 1 条", out.getvalue(), "/new 不清项目记忆")
        self.assertEqual([entry.id for entry in session.memory.entries], entries_before)

    def test_resume_restores_conversation_and_reinjects_memory(self) -> None:
        log = self.store.create(model=CONFIG["model"])
        session = self.make_session(log)
        messages: list = []
        self.model.extract = ADD_TAB
        self.run_turn(session, messages, "记住：以后写 Python 用 tab 缩进。")
        self.model.extract = "[]"
        self.run_turn(session, messages, "缩进用哪种？")
        block = self.memory_block_text(messages)
        self.assertTrue(block)
        log.close()

        # 恢复只带回对话文字：旧注入块和工具块都不回放
        reopened = self.store.open(log.id)
        history = session_history.rebuild(reopened.read())
        reopened.close()
        current = self.store.create(model=CONFIG["model"])
        resumed = self.make_session(current)
        self.addCleanup(lambda: resumed.record.close() if resumed.record is not None else None)
        resumed_messages: list = []
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            resumed_ok = cli._resume_into(resumed, resumed_messages, log.id)

        self.assertTrue(resumed_ok)
        self.assertEqual(resumed_messages, history.conversation)
        self.assertEqual(self.memory_block_text(resumed_messages), "")
        self.assertEqual(resumed.memory_context.blocks, ())
        self.assertIn("以后写 Python 用 tab 缩进", self.texts(resumed_messages)[0])

        # 下一轮重新筛选：同一修订在新的上下文里重新注入一次
        self.run_turn(resumed, resumed_messages, "缩进和行宽按什么来？")
        injects = self.memory_injects(resumed.record)
        self.assertEqual(len(injects), 2, "恢复后的上下文里没有那块记忆，应该重新注入")
        self.assertEqual(injects[-1]["text"], block)
        self.assertEqual(self.texts(resumed_messages).count(block), 1)

        # 同一个项目里的新会话：历史是空的，但记忆从磁盘重新加载并注入
        new_log = self.store.create(model=CONFIG["model"])
        self.addCleanup(new_log.close)
        fresh = self.make_session(new_log)
        fresh_messages: list = []
        self.run_turn(fresh, fresh_messages, "新会话里问一句：缩进用哪种？")

        fresh_block = self.memory_block_text(fresh_messages)
        self.assertTrue(fresh_block)
        self.assertIn("缩进用 tab", fresh_block)
        self.assertEqual(len(self.memory_injects(new_log)), 1)
        self.assertEqual(len(fresh.memory.entries), 1)


class MemoryToolLoopTest(LoopCase):
    """真实门槛下的「明确要求记忆」：工具当场写，普通轮次继续攒着。"""

    low_trigger = False

    def test_memory_tool_writes_inside_the_turn(self) -> None:
        log = self.store.create(model=CONFIG["model"])
        self.addCleanup(log.close)
        session = self.make_session(log)
        memory_tool.bind(cli._memory_tool_handler(session))
        messages: list = []

        self.model.main_tool = {
            "name": "memory",
            "input": {
                "action": "save",
                "name": "缩进用 tab",
                "type": "user",
                "description": "用户要求 Python 缩进用 tab",
                "body": "写 Python 用 tab 缩进，不要用空格。",
            },
        }
        self.run_turn(session, messages, "记住：以后写 Python 用 tab 缩进，不要用空格。")

        entries = session.memory.entries
        self.assertEqual([entry.name for entry in entries], ["缩进用 tab"])
        self.assertEqual(entries[0].source_session, log.id)
        self.assertEqual(entries[0].source_turn, 1)
        self.assertEqual(
            session.memory.state.processed_through(log.id), 0, "当场写入不推进批量提取进度"
        )
        results = [
            block
            for message in messages
            for block in message.get("content") or []
            if isinstance(block, dict) and block.get("type") == "tool_result"
        ]
        self.assertTrue(any("已记住" in str(block.get("content")) for block in results))
        # 这一轮只有一条短对话：不到门槛，轮后不发提取请求
        self.assertEqual(self.model.of("extract"), [])

        # 下一轮：筛选命中，记忆追加进上下文
        self.model.select = "[0]"
        self.run_turn(session, messages, "缩进用哪种？")
        block = self.memory_block_text(messages)
        self.assertIn("缩进用 tab", block)
        self.assertEqual(self.memory_injects(log)[0]["turn"], 2)


class WaitingStatusTest(unittest.TestCase):
    """等待状态：交互终端覆盖一行；非交互只打普通文字，不出控制字符。"""

    def test_interactive_status_overwrites_one_line_and_clears(self) -> None:
        class FakeTTY(io.StringIO):
            def isatty(self) -> bool:
                return True

        out = FakeTTY()
        with patch.object(sys, "stdout", out):
            with cli._waiting("记忆筛选"):
                pass

        text = out.getvalue()
        self.assertIn("\r… 记忆筛选中 …", text)
        self.assertNotIn("\n", text)
        self.assertGreaterEqual(text.count("\r"), 2, "开始覆盖一行，结束再擦掉")

    def test_non_interactive_status_is_plain_text_on_stderr(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        with patch.object(sys, "stdout", out), patch.object(sys, "stderr", err):
            with cli._waiting("记忆提取"):
                pass

        self.assertEqual(out.getvalue(), "")
        self.assertIn("（记忆提取中…）", err.getvalue())
        self.assertNotIn("\r", err.getvalue())


if __name__ == "__main__":
    unittest.main()
