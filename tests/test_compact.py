"""上下文压缩：窗口预算、用量估算、切口对齐、落盘与恢复。"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from carrycode import compact, plan_context, session_history, session_store
from carrycode import __main__ as cli
from carrycode.model import MAX_TOKENS
from carrycode.permissions import Permissions
from carrycode.plan import PlanManager
from carrycode.session_report import SessionStats
from carrycode.skills import SkillManager
from carrycode.subagents import SubAgentManager
from carrycode.tools import bind_agents, load_skill, update_plan

CONFIG = {"api_key": "sk-test", "base_url": "https://api.deepseek.com/anthropic", "model": "deepseek-flash"}
TMP_ROOT = Path(__file__).resolve().parent / ".tmp"
NO_SKILLS = TMP_ROOT / "no-skills"


def text_message(role: str, text: str) -> dict:
    return {"role": role, "content": [{"type": "text", "text": text}]}


def tool_call(tool_use_id: str) -> dict:
    return {
        "role": "assistant",
        "content": [{"type": "tool_use", "id": tool_use_id, "name": "read_file", "input": {"path": "a"}}],
    }


def tool_result(tool_use_id: str) -> dict:
    return {
        "role": "user",
        "content": [{"type": "tool_result", "tool_use_id": tool_use_id, "content": "内容"}],
    }


class WindowTest(unittest.TestCase):
    def test_known_model(self) -> None:
        self.assertEqual(compact.context_window("deepseek-flash"), (1_000_000, "模型表 deepseek-flash"))

    def test_unknown_model_falls_back(self) -> None:
        window, source = compact.context_window("some-model")
        self.assertEqual(window, compact.FALLBACK_WINDOW)
        self.assertIn("兜底", source)

    def test_claude_alias_on_deepseek_endpoint(self) -> None:
        window, _ = compact.context_window("claude-sonnet-4-5", "https://api.deepseek.com/anthropic")
        self.assertEqual(window, 1_000_000)

    def test_claude_direct(self) -> None:
        window, _ = compact.context_window("claude-sonnet-4-5", "https://api.anthropic.com")
        self.assertEqual(window, compact.CLAUDE_WINDOW)

    def test_env_override_wins(self) -> None:
        with patch.dict(os.environ, {compact.WINDOW_ENV: "4096"}):
            window, source = compact.context_window("deepseek-flash")
        self.assertEqual(window, 4096)
        self.assertIn("环境变量", source)

    def test_env_override_ignores_garbage(self) -> None:
        with patch.dict(os.environ, {compact.WINDOW_ENV: "不是数字"}):
            window, _ = compact.context_window("deepseek-flash")
        self.assertEqual(window, 1_000_000)

    def test_budget_subtracts_output(self) -> None:
        budget = compact.resolve_budget("deepseek-flash", "", MAX_TOKENS)
        self.assertEqual(budget.effective, budget.window - MAX_TOKENS)

    def test_tail_budget_does_not_scale_with_window(self) -> None:
        self.assertLessEqual(compact.tail_budget(992_000), compact.TAIL_MAX_TOKENS)
        self.assertEqual(compact.tail_budget(1_000), 50)


class UsageTest(unittest.TestCase):
    def test_three_fields_add_up(self) -> None:
        usage = {"input_tokens": 10, "cache_read_input_tokens": 90, "cache_creation_input_tokens": 5}
        self.assertEqual(compact.usage_total(usage), 105)

    def test_missing_or_bad_usage(self) -> None:
        self.assertEqual(compact.usage_total(None), 0)
        self.assertEqual(compact.usage_total({"input_tokens": "x"}), 0)
        self.assertEqual(compact.usage_total({"input_tokens": True}), 0)


class EstimatorTest(unittest.TestCase):
    def test_starts_neutral(self) -> None:
        estimator = compact.Estimator()
        self.assertEqual(estimator.ratio, 1.0)
        self.assertEqual(estimator.estimate([]), 0)

    def test_calibrates_toward_real_value(self) -> None:
        estimator = compact.Estimator()
        for _ in range(20):
            estimator.observe(1000, 2000)  # 真实是估算的两倍
        self.assertGreater(estimator.ratio, 1.5)
        self.assertGreater(estimator.samples, 0)

    def test_small_sample_is_ignored(self) -> None:
        estimator = compact.Estimator()
        estimator.observe(10, 1000)
        self.assertEqual(estimator.ratio, 1.0)
        self.assertEqual(estimator.samples, 0)

    def test_outlier_is_ignored(self) -> None:
        estimator = compact.Estimator()
        estimator.observe(1000, 100_000)  # 100 倍，明显离谱
        self.assertEqual(estimator.ratio, 1.0)


class UsedTest(unittest.TestCase):
    def test_without_anchor_is_pure_estimate(self) -> None:
        estimator = compact.Estimator()
        messages = [text_message("user", "x" * 300)]
        self.assertEqual(
            compact.used(messages, None, estimator),
            compact.base_estimate(messages),
        )

    def test_with_anchor_adds_tail(self) -> None:
        estimator = compact.Estimator()
        messages = [text_message("user", "x" * 300), text_message("assistant", "y" * 300)]
        anchor = compact.Anchor(length=1, total=5000)
        self.assertEqual(
            compact.used(messages, anchor, estimator),
            5000 + compact.base_estimate(messages[1:]),
        )

    def test_anchor_longer_than_history_is_survivable(self) -> None:
        estimator = compact.Estimator()
        messages = [text_message("user", "x")]
        self.assertEqual(compact.used(messages, compact.Anchor(length=99, total=42), estimator), 42)


class FindCutTest(unittest.TestCase):
    def test_never_starts_kept_range_with_orphan_tool_result(self) -> None:
        messages = [text_message("user", "任务")]
        for index in range(5):
            messages.append(tool_call(f"call-{index}"))
            messages.append(tool_result(f"call-{index}"))
        messages.append(text_message("user", "收尾"))
        # 预算 0 会让切口落在 len - MIN_KEEP_MESSAGES 上，正好切在某个 tool_result 上
        cut = compact.find_cut(messages, 0, compact.Estimator())

        self.assertGreater(cut, 0)
        self.assertFalse(compact._is_tool_result_only(messages[cut]))
        # 切口前面那条调用必须和切口处的消息成对，不能留孤立结果
        kept = messages[cut:]
        calls = {block["id"] for m in kept for block in m["content"] if block.get("type") == "tool_use"}
        results = {
            block["tool_use_id"] for m in kept for block in m["content"] if block.get("type") == "tool_result"
        }
        self.assertFalse(results - calls, "保留下来的工具结果必须有配对调用在同一个窗口里")

    def test_too_few_messages_yields_zero(self) -> None:
        messages = [text_message("user", "x" * 100) for _ in range(5)]
        self.assertEqual(compact.find_cut(messages, 0, compact.Estimator()), 0)


class CompressTest(unittest.TestCase):
    BUDGET = compact.Budget(window=10_000, max_output=1_000, effective=9_000, source="测试")

    def make_messages(self, turns: int) -> list[dict]:
        messages = []
        for index in range(turns):
            messages.append(text_message("user", f"任务 {index}：" + "x" * 900))
            messages.append(text_message("assistant", f"回答 {index}：" + "y" * 1900))
        return messages

    def test_successful_compression(self) -> None:
        messages = self.make_messages(7)
        calls: list = []

        def request(payload, system, tools):
            calls.append((payload, system, tools))
            return {"content": [{"type": "text", "text": "摘要正文"}]}

        result = compact.compress(messages, request, self.BUDGET, compact.Estimator())

        self.assertIsNotNone(result)
        assert result is not None
        self.assertEqual(result[0]["role"], "user")
        self.assertIn("[上下文压缩]", result[0]["content"][0]["text"])
        self.assertLess(
            compact.base_estimate(result),
            compact.base_estimate(messages) * 0.8,
        )
        # 摘要请求不带工具，而且是系统提示
        self.assertEqual(calls[0][2], [])
        self.assertEqual(calls[0][1], compact.SUMMARY_SYSTEM)

    def test_empty_summary_gives_up(self) -> None:
        messages = self.make_messages(7)
        result = compact.compress(
            messages,
            lambda payload, system, tools: {"content": [{"type": "text", "text": "   "}]},
            self.BUDGET,
            compact.Estimator(),
        )
        self.assertIsNone(result)

    def test_request_failure_gives_up(self) -> None:
        messages = self.make_messages(7)

        def boom(payload, system, tools):
            raise RuntimeError("HTTP 500")

        self.assertIsNone(compact.compress(messages, boom, self.BUDGET, compact.Estimator()))

    def test_too_few_messages_gives_up(self) -> None:
        messages = self.make_messages(3)
        self.assertIsNone(
            compact.compress(messages, lambda *args: {}, self.BUDGET, compact.Estimator())
        )

    def test_result_never_breaks_role_alternation(self) -> None:
        # 头部那条消息要够重，否则压完达不到最小缩减比例，compress 会直接放弃
        messages = [text_message("user", "任务：" + "x" * 6000)]
        for index in range(6):
            messages.append(tool_call(f"call-{index}"))
            messages.append(tool_result(f"call-{index}"))
        messages.append(text_message("assistant", "y" * 2000))

        result = compact.compress(
            messages,
            lambda payload, system, tools: {"content": [{"type": "text", "text": "摘要"}]},
            self.BUDGET,
            compact.Estimator(),
        )
        assert result is not None
        for previous, following in zip(result, result[1:]):
            self.assertNotEqual(previous["role"], following["role"], "相邻两条消息的角色不能相同")


class SummarizingModel:
    """普通请求回长文本，摘要请求回一段短摘要。"""

    def __init__(self) -> None:
        self.summary_requests = 0

    def call(self, messages, system, tools, cancel=None):
        if system == compact.SUMMARY_SYSTEM:
            self.summary_requests += 1
            return {"content": [{"type": "text", "text": "摘要：用户在反复追问同一件事。"}], "stop_reason": "end_turn"}
        return {
            "content": [{"type": "text", "text": "回答：" + "y" * 1900}],
            "stop_reason": "end_turn",
        }


class CompactionLoopTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / uuid.uuid4().hex
        self.base.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.workspace = Path.cwd()
        self.store = session_store.SessionStore(self.workspace, root=self.base / "sessions")
        self.log = self.store.create(model=CONFIG["model"])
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

    def make_session(self, model) -> cli.Session:
        subagents = SubAgentManager(
            model=model,
            permissions=self.permissions,
            workspace=self.workspace,
            stats=self.stats,
        )
        bind_agents(subagents)
        # 窗口调到很小，让阈值在几轮之内就能触发；尾段和最少保留条数照旧
        session = cli.Session(
            config=CONFIG,
            model=model,
            permissions=self.permissions,
            plan=self.plan,
            skills=self.skills,
            subagents=subagents,
            stats=self.stats,
            store=self.store,
            record=self.log,
            budget=compact.Budget(window=1_000, max_output=100, effective=1, source="测试"),
        )
        return session

    def run_turn_quietly(self, session: cli.Session, messages: list, task: str) -> int:
        with (
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            return cli.run_turn(messages, task, session).code

    def compact_records(self) -> list[dict]:
        return [
            record.data
            for record in session_store.read_records(self.log.path).records
            if record.data.get("type") == "compact"
        ]

    def test_auto_compaction_writes_snapshot_and_survives_rebuild(self) -> None:
        model = SummarizingModel()
        session = self.make_session(model)
        messages: list = []

        for index in range(10):
            self.run_turn_quietly(session, messages, "任务：" + "x" * 900)
            if self.compact_records():
                break

        records = self.compact_records()
        self.assertTrue(records, "跑这么多轮应该已经压过一次")
        self.assertEqual(model.summary_requests, len(records))

        compressed = messages
        # 压缩后的形状固定：一份摘要加最少保留的那几条
        self.assertLessEqual(len(compressed), compact.MIN_KEEP_MESSAGES + 1)
        self.assertEqual(records[-1]["messages"], compressed)

        # 恢复出来的历史必须和内存里正在用的完全一致
        history = session_history.rebuild(self.log.read())
        self.assertEqual(history.messages, compressed)
        self.assertEqual(compressed[0]["role"], "user")
        self.assertIn("[上下文压缩]", compressed[0]["content"][0]["text"])

    def test_compaction_keeps_the_current_plan_snapshot(self) -> None:
        model = SummarizingModel()
        session = self.make_session(model)
        todo = session.plan.update([{"title": "读入口", "status": "in_progress"}])[0]
        messages: list = []

        for _ in range(10):
            self.run_turn_quietly(session, messages, "任务：" + "x" * 900)
            if self.compact_records():
                break

        records = self.compact_records()
        self.assertTrue(records, "跑这么多轮应该已经压过一次")
        snapshot = records[-1]["messages"]
        dumped = json.dumps(snapshot, ensure_ascii=False)
        self.assertIn(plan_context.SNAPSHOT_HEADER, dumped, "压缩快照要带着当前计划一起落盘")
        self.assertIn(todo["id"], dumped)
        self.assertIsNone(
            plan_context.pending_snapshot(messages, session.plan),
            "压完之后当前计划已经在上下文里，下一个请求不必再补",
        )

        history = session_history.rebuild(self.log.read())
        self.assertEqual(history.messages, messages)
        self.assertNotIn(
            plan_context.SNAPSHOT_HEADER,
            json.dumps(history.conversation, ensure_ascii=False),
            "计划快照是内部上下文，恢复出来的对话文字里不该有它",
        )

    def test_manual_compaction_writes_its_own_finished_turn(self) -> None:
        model = SummarizingModel()
        session = self.make_session(model)
        # 窗口调大：这一条测的是手动压缩，别让自动触发抢先压一次
        session.budget = compact.Budget(window=100_000, max_output=1_000, effective=99_000, source="测试")
        messages: list = []

        for _ in range(7):
            self.run_turn_quietly(session, messages, "任务：" + "x" * 900)

        before = compact.base_estimate(messages)
        with contextlib.redirect_stdout(io.StringIO()), contextlib.redirect_stderr(io.StringIO()):
            done = cli._compact_now(session, messages)

        self.assertTrue(done)
        self.assertLess(compact.base_estimate(messages), before)

        records = session_store.read_records(self.log.path).records
        last_compact = [index for index, r in enumerate(records) if r.data.get("type") == "compact"]
        self.assertTrue(last_compact, "应该有 compact 记录")
        turn = records[last_compact[-1]].data["turn"]
        after = [r.data for r in records[last_compact[-1] + 1 :]]
        self.assertTrue(
            any(record.get("type") == "turn_end" and record.get("turn") == turn for record in after),
            "压缩那一轮必须有结束标记，否则快照永远不生效",
        )

    def test_no_session_file_means_no_compaction(self) -> None:
        model = SummarizingModel()
        session = self.make_session(model)
        session.record = None
        messages: list = []

        for _ in range(7):
            self.run_turn_quietly(session, messages, "任务：" + "x" * 900)

        self.assertEqual(self.compact_records(), [])
        self.assertEqual(model.summary_requests, 0)

    def test_anchor_is_cleared_after_compaction(self) -> None:
        model = SummarizingModel()
        session = self.make_session(model)
        session.context_anchor = compact.Anchor(length=0, total=10**6)
        messages: list = []

        for _ in range(8):
            self.run_turn_quietly(session, messages, "任务：" + "x" * 900)
            if self.compact_records():
                break

        self.assertTrue(self.compact_records())
        self.assertIsNone(session.context_anchor, "压缩之后旧锚点必须清掉")

    def test_repl_context_and_compact_commands(self) -> None:
        model = SummarizingModel()
        session = self.make_session(model)
        # 窗口调大，让 /compact 成为这次唯一的压缩入口
        session.budget = compact.Budget(window=100_000, max_output=1_000, effective=99_000, source="测试")
        messages: list = []
        for _ in range(7):
            self.run_turn_quietly(session, messages, "任务：" + "x" * 900)

        out, err = io.StringIO(), io.StringIO()
        with (
            patch("builtins.input", side_effect=["/context", "/compact", "/context", "/exit"]),
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(err),
        ):
            code = cli.repl(session, messages)

        text = out.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("/ 99,000 token", text, "/context 应该把可用输入打出来")
        self.assertIn("上下文压缩", text, "/compact 应该报出压缩前后的对比")
        self.assertTrue(self.compact_records(), "/compact 必须把快照写进会话文件")


if __name__ == "__main__":
    unittest.main()
