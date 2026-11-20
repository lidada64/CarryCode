"""Skill 在真循环里的样子：system 目录、load_skill → read_file 链路、子 agent 白名单。

假模型只按脚本回放：这里验证的是管线接对了没有，不是模型会不会自己选 Skill。
终端输出捕获下来数事件；正文不许出现在 system 里，也不许出现在终端事件里。

跑法（在 CarryCode 仓库根）：

    python -m unittest discover -s tests -t .
"""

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
from carrycode import plan_context
from carrycode.permissions import Permissions, Request
from carrycode.plan import PlanManager
from carrycode.session_report import SessionStats
from carrycode.skills import SkillManager
from carrycode.subagents import SubAgentManager
from carrycode.tools import bind_agents, load_skill as load_skill_tool, update_plan

CONFIG = {"api_key": "test", "base_url": "https://example.invalid", "model": "test-model"}
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "skills"

# 临时根目录建在仓库里：沙箱下 tempfile 的 0o700 目录会被 ACL 拦住（见 .gitignore）
TMP_ROOT = Path(__file__).resolve().parent / ".tmp"


def text_reply(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def call_reply(name: str, args: dict, tool_id: str = "tool_1") -> dict:
    return {
        "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": args}],
        "stop_reason": "tool_use",
    }


class FakeModel:
    """按脚本回放，记下每次请求（副本），顺带给出 tool_result 的读法。"""

    def __init__(self, replies: list[dict]) -> None:
        self.replies = list(replies)
        self.calls: list[dict] = []

    def call(self, messages, system, tools, cancel=None):
        self.calls.append(
            {
                "messages": copy.deepcopy(messages),
                "system": system,
                "tools": list(tools),
            }
        )
        return self.replies.pop(0)

    def tool_result(self, call_index: int) -> dict:
        return self.calls[call_index]["messages"][-1]["content"][0]


class SkillTurnFixture(unittest.TestCase):
    """一场临时会话：workspace、home、Skill 目录全在 tests/.tmp 下。"""

    def setUp(self) -> None:
        self.base = TMP_ROOT / uuid.uuid4().hex
        self.base.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.workspace = self.base / "work"
        self.home = self.base / "home"
        self.workspace.mkdir()
        self.home.mkdir()
        self.project_root = self.workspace / ".carrycode" / "skills"
        self.user_root = self.home / ".carrycode" / "skills"
        self.asked: list[Request] = []
        self.events: list[str] = []
        self.skills = SkillManager(
            workspace=self.workspace, home=self.home, emit=self.events.append
        )
        self.permissions = Permissions(
            mode="ask",
            asker=self.ask,
            workspace=self.workspace,
            read_roots=self.skills.roots,
        )
        self.plan = PlanManager()
        update_plan.bind(self.plan, plan_context.render_result)
        self.stats = SessionStats(model=CONFIG["model"], workspace=str(self.workspace))

    def tearDown(self) -> None:
        update_plan.bind(None)
        bind_agents(None)
        load_skill_tool.bind(None)

    def ask(self, request: Request) -> str:
        """一律拒绝并记下来：只读路径不该走到这里。"""
        self.asked.append(request)
        return "n"

    def install_fixture(self, name: str, root: Path | None = None) -> Path:
        target = (root or self.project_root) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(FIXTURES / name, target)
        return target

    def make_session(self, main_model, worker_model=None) -> cli.Session:
        bind_agents(None)
        worker_model = worker_model or FakeModel([])
        subagents = SubAgentManager(
            model=worker_model,
            permissions=self.permissions,
            workspace=self.workspace,
            stats=self.stats,
            emit=self.events.append,
        )
        bind_agents(subagents)
        load_skill_tool.bind(self.skills.load)
        return cli.Session(
            config=CONFIG,
            model=main_model,
            permissions=self.permissions,
            plan=self.plan,
            skills=self.skills,
            subagents=subagents,
            stats=self.stats,
        )

    def run_turn(self, session: cli.Session, task: str = "做点事") -> dict:
        messages: list = []
        shown: list[str] = []
        out = io.StringIO()

        def fake_render(text, stream=None):
            shown.append(text)

        with (
            patch.object(cli, "render_markdown", fake_render),
            contextlib.redirect_stdout(out),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = cli.run_turn(messages, task, session)
        return {"code": result.code, "kind": result.kind, "messages": messages, "shown": shown, "stdout": out.getvalue()}


class CatalogInPromptTest(SkillTurnFixture):
    def test_system_lists_names_and_descriptions_but_never_the_body(self):
        self.install_fixture("repo-orientation")
        model = FakeModel([text_reply("看完了")])
        result = self.run_turn(self.make_session(model))

        self.assertEqual(result["code"], 0)
        system = model.calls[0]["system"]
        self.assertIn("repo-orientation（项目级）", system)
        self.assertIn("references/checklist.md", system)
        self.assertNotIn("# 仓库速览", system, "启动时不注入正文")
        self.assertIn("load_skill", system)

        joined = "\n".join(self.events)
        self.assertIn("● Skill 1 个：repo-orientation（项目级）", joined)
        self.assertNotIn("仓库速览清单", joined, "终端不打印正文")

    def test_the_next_turn_picks_up_a_new_skill(self):
        first = FakeModel([text_reply("先没有 Skill")])
        session = self.make_session(first)
        self.run_turn(session, task="第一轮")
        self.assertNotIn("repo-orientation", first.calls[0]["system"])

        self.install_fixture("repo-orientation")
        second = FakeModel([text_reply("第二轮")])
        session.model = second
        self.run_turn(session, task="第二轮")
        self.assertIn("repo-orientation（项目级）", second.calls[0]["system"])


class LoadChainTest(SkillTurnFixture):
    def test_load_skill_then_read_the_referenced_file(self):
        repo = self.install_fixture("repo-orientation")
        checklist = repo / "references" / "checklist.md"
        model = FakeModel(
            [
                call_reply("load_skill", {"name": "repo-orientation"}),
                call_reply("read_file", {"path": str(checklist)}),
                text_reply("按清单看完了"),
            ]
        )
        result = self.run_turn(self.make_session(model), task="熟悉一下仓库")

        self.assertEqual(result["code"], 0)
        loaded = model.tool_result(1)["content"]
        self.assertIn("SKILL: repo-orientation", loaded)
        self.assertIn(f"DIR: {repo.resolve()}", loaded)
        self.assertIn("references/checklist.md", loaded)
        self.assertFalse(model.tool_result(1)["is_error"])
        self.assertFalse(model.tool_result(2)["is_error"], "Skill 目录里的附属文件要读得到")
        self.assertIn("仓库速览清单", model.tool_result(2)["content"])
        self.assertEqual(self.asked, [], "读 Skill 目录不该弹审批")

        self.assertTrue(any("● Skill repo-orientation（项目级）" in line for line in self.events))

    def test_unknown_skill_is_a_normal_tool_error(self):
        self.install_fixture("repo-orientation")
        model = FakeModel(
            [
                call_reply("load_skill", {"name": "not-there"}),
                text_reply("没有这个 Skill，直接做"),
            ]
        )
        result = self.run_turn(self.make_session(model))

        self.assertEqual(result["code"], 0)
        failed = model.tool_result(1)
        self.assertTrue(failed["is_error"])
        self.assertIn("repo-orientation", failed["content"])
        self.assertTrue(any(line.startswith("✗ Skill not-there：") for line in self.events))

    def test_a_user_level_skill_and_its_references_are_readable(self):
        repo = self.install_fixture("repo-orientation", root=self.user_root)
        checklist = repo / "references" / "checklist.md"
        model = FakeModel(
            [
                call_reply("load_skill", {"name": "repo-orientation"}),
                call_reply("read_file", {"path": str(checklist)}),
                text_reply("读完了"),
            ]
        )
        result = self.run_turn(self.make_session(model))

        self.assertEqual(result["code"], 0)
        self.assertIn("仓库速览清单", model.tool_result(2)["content"])
        self.assertFalse(model.tool_result(2)["is_error"])
        self.assertEqual(self.asked, [], "Skill 根目录属于只读范围，不该弹审批")

    def test_writing_into_a_skill_directory_still_needs_approval(self):
        repo = self.install_fixture("repo-orientation", root=self.user_root)
        target = repo / "references" / "checklist.md"
        model = FakeModel(
            [
                call_reply("write_file", {"path": str(target), "content": "改一下"}),
                text_reply("被拒了就说明白"),
            ]
        )
        result = self.run_turn(self.make_session(model))

        self.assertEqual(result["code"], 0)
        denied = model.tool_result(1)
        self.assertTrue(denied["is_error"])
        self.assertIn("outside the workspace", denied["content"])
        self.assertEqual(target.read_text(encoding="utf-8").count("仓库速览清单"), 1)


class WorkerSkillTest(SkillTurnFixture):
    def test_worker_sees_only_the_whitelist_and_can_load_it(self):
        self.install_fixture("repo-orientation")
        self.install_fixture("code-review")
        worker = FakeModel(
            [
                call_reply("load_skill", {"name": "repo-orientation"}),
                text_reply("报告：按 Skill 查完了"),
            ]
        )
        main = FakeModel(
            [
                call_reply("spawn_agent", {"task": "熟悉仓库"}),
                text_reply("等子 agent 的报告。"),
                text_reply("综合结论：查完了。"),
            ]
        )
        result = self.run_turn(self.make_session(main, worker))

        self.assertEqual(result["code"], 0)
        self.assertEqual(len(worker.calls), 2)
        system = worker.calls[0]["system"]
        self.assertIn("repo-orientation（项目级）", system)
        self.assertNotIn("code-review", system, "白名单外的 Skill 不该出现在子 agent 目录里")
        self.assertIn("白名单", system)
        self.assertIn("load_skill", [tool["name"] for tool in worker.calls[0]["tools"]])
        self.assertIn("仓库速览", worker.tool_result(1)["content"])
        self.assertFalse(worker.tool_result(1)["is_error"])
        self.assertTrue(
            any(line.startswith("● agent_1 Skill repo-orientation（项目级）") for line in self.events)
        )

    def test_worker_cannot_load_a_skill_outside_the_whitelist(self):
        self.install_fixture("repo-orientation")
        self.install_fixture("code-review")
        worker = FakeModel(
            [
                call_reply("load_skill", {"name": "code-review"}),
                text_reply("报告：只能承认调不了那个 Skill"),
            ]
        )
        main = FakeModel(
            [
                call_reply("spawn_agent", {"task": "审查一下"}),
                text_reply("等报告。"),
                text_reply("结论：没读到。"),
            ]
        )
        result = self.run_turn(self.make_session(main, worker))

        self.assertEqual(result["code"], 0)
        denied = worker.tool_result(1)
        self.assertTrue(denied["is_error"])
        self.assertIn("子 agent", denied["content"])
        self.assertIn("白名单", denied["content"])
        self.assertNotIn(
            "# 代码审查",
            json.dumps(worker.calls, ensure_ascii=False),
            "被拦下的 Skill 正文不该出现在 worker 的历史里",
        )

    def test_worker_system_stays_quiet_without_a_whitelisted_skill(self):
        self.install_fixture("code-review")
        worker = FakeModel([text_reply("报告：没有可用的 Skill")])
        main = FakeModel(
            [
                call_reply("spawn_agent", {"task": "看一眼"}),
                text_reply("等报告。"),
                text_reply("结论：看完了。"),
            ]
        )
        self.run_turn(self.make_session(main, worker))

        self.assertNotIn("repo-orientation", worker.calls[0]["system"])
        self.assertNotIn("可加载的 Skill", worker.calls[0]["system"])
        self.assertTrue(
            any("repo-orientation" in line for line in self.events),
            "白名单里不存在的名字要留一条诊断",
        )


if __name__ == "__main__":
    unittest.main()
