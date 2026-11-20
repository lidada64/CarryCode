"""固定规则：项目定位、覆盖顺序、稳定渲染、每轮快照与异常诊断。"""

from __future__ import annotations

import contextlib
import io
import shutil
import tempfile
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from carrycode import agent_loop, plan_context, rules
from carrycode import __main__ as cli
from carrycode.permissions import Permissions
from carrycode.plan import PlanManager
from carrycode.session_report import SessionStats
from carrycode.skills import Catalog, SkillManager
from carrycode.subagents import SubAgentManager, worker_system
from carrycode.tools import bind_agents, load_skill, update_plan

TMP_ROOT = Path(__file__).resolve().parent / ".tmp"


def write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


class ProjectRootTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / f"rules-{uuid.uuid4().hex}"
        self.base.mkdir(parents=True)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)

    def test_nearest_git_directory_wins(self) -> None:
        root = self.base / "repo"
        nested = root / "src" / "pkg"
        nested.mkdir(parents=True)
        (root / ".git").mkdir()
        self.assertEqual(rules.find_project_root(nested), (root, "Git 工作树根"))

    def test_git_file_marks_a_worktree(self) -> None:
        root = self.base / "worktree"
        (root / "a").mkdir(parents=True)
        write(root / ".git", "gitdir: ../main/.git/worktrees/worktree\n")
        found, source = rules.find_project_root(root / "a")
        self.assertEqual(found, root)
        self.assertIn("Git", source)

    def test_without_any_git_uses_the_workspace(self) -> None:
        # 仓库内的临时目录会被外层仓库的 .git 认领，所以这条只在系统临时目录里测
        try:
            outside = Path(tempfile.mkdtemp(prefix="carrycode-rules-"))
            self.addCleanup(shutil.rmtree, outside, ignore_errors=True)
            workspace = outside / "workspace"
            workspace.mkdir()
        except OSError:
            self.skipTest("系统临时目录不可写")
        found, source = rules.find_project_root(workspace)
        self.assertEqual(found, workspace.resolve())
        self.assertIn("没有 Git", source)


class RuleChainTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / f"rules-{uuid.uuid4().hex}"
        self.home = self.base / "home"
        self.root = self.base / "repo"
        self.workspace = self.root / "src" / "api"
        self.workspace.mkdir(parents=True)
        (self.root / ".git").mkdir()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)

    def load(self):
        return rules.load_rules(
            workspace=self.workspace,
            home=self.home,
            project_root=(self.root, "Git 工作树根"),
        )

    def test_order_is_global_project_then_directories(self) -> None:
        write(self.home / ".carrycode" / "CaAgent.md", "全局：用中文回答。")
        write(self.root / "CaAgent.md", "项目：只用标准库。")
        write(self.root / "src" / "CaAgent.md", "src：测试放 tests/。")
        write(self.workspace / "CaAgent.md", "api：不要动公开接口。")

        snapshot = self.load()

        self.assertEqual(
            [item.text for item in snapshot.files],
            ["全局：用中文回答。", "项目：只用标准库。", "src：测试放 tests/。", "api：不要动公开接口。"],
        )
        self.assertEqual([item.label for item in snapshot.files], ["全局", "项目根", "目录 src", "目录 src/api"])
        rendered = snapshot.render()
        for text in ("全局：用中文回答。", "项目：只用标准库。", "src：测试放 tests/。", "api：不要动公开接口。"):
            self.assertIn(text, rendered)
        # 越靠后越具体：渲染顺序就是覆盖顺序
        self.assertLess(rendered.index("全局："), rendered.index("项目："))
        self.assertLess(rendered.index("项目："), rendered.index("src："))
        self.assertLess(rendered.index("src："), rendered.index("api："))
        self.assertEqual(snapshot.root, self.root)

    def test_missing_and_empty_files_are_normal(self) -> None:
        write(self.root / "CaAgent.md", "   \n\n")
        snapshot = self.load()
        self.assertTrue(snapshot.empty)
        self.assertEqual(snapshot.problems, ())
        self.assertEqual(snapshot.render(), "")

    def test_rendering_is_stable_for_unchanged_content(self) -> None:
        write(self.root / "CaAgent.md", "项目规则")
        first = self.load().render()
        second = self.load().render()
        self.assertEqual(first, second)

    def test_non_utf8_file_is_reported_and_skipped(self) -> None:
        bad = self.root / "CaAgent.md"
        bad.write_bytes(b"\xff\xfe\x00")
        write(self.workspace / "CaAgent.md", "子目录规则")
        snapshot = self.load()
        self.assertEqual([item.text for item in snapshot.files], ["子目录规则"])
        self.assertEqual(len(snapshot.problems), 1)
        self.assertIn("UTF-8", snapshot.problems[0])

    def test_oversized_file_is_reported_not_truncated(self) -> None:
        write(self.root / "CaAgent.md", "规则" * (rules.MAX_FILE_CHARS // 2 + 10))
        snapshot = self.load()
        self.assertTrue(snapshot.empty)
        self.assertTrue(any("上限" in problem for problem in snapshot.problems))

    def test_directory_entry_is_not_read_as_a_file(self) -> None:
        (self.root / "CaAgent.md").mkdir()
        snapshot = self.load()
        self.assertTrue(snapshot.empty)
        self.assertTrue(any("不是普通文件" in problem for problem in snapshot.problems))

    def test_workspace_outside_project_root_does_not_crash(self) -> None:
        write(self.root / "CaAgent.md", "项目规则")
        outside = self.base / "elsewhere"
        outside.mkdir()
        snapshot = rules.load_rules(
            workspace=outside, home=self.home, project_root=(self.root, "Git 工作树根")
        )
        # 工作区不在根下面：只读项目根那一层，不去猜别的目录
        self.assertEqual([item.text for item in snapshot.files], ["项目规则"])


class RuleManagerTest(unittest.TestCase):
    def setUp(self) -> None:
        self.base = TMP_ROOT / f"rules-{uuid.uuid4().hex}"
        self.home = self.base / "home"
        self.root = self.base / "repo"
        self.workspace = self.root / "src"
        self.workspace.mkdir(parents=True)
        (self.root / ".git").mkdir()
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)

    def test_refresh_picks_up_changes_next_turn(self) -> None:
        events: list[str] = []
        manager = rules.RuleManager(
            workspace=self.workspace, home=self.home, emit=events.append
        )
        self.assertTrue(manager.refresh().empty)
        self.assertEqual(events, [])

        write(self.root / "CaAgent.md", "第一版")
        self.assertEqual(manager.refresh().files[0].text, "第一版")

        write(self.root / "CaAgent.md", "第二版")
        self.assertEqual(manager.snapshot.files[0].text, "第一版", "快照在 refresh 之前不变")
        self.assertEqual(manager.refresh().files[0].text, "第二版")

    def test_terminal_reports_only_when_something_changed(self) -> None:
        events: list[str] = []
        write(self.root / "CaAgent.md", "项目规则")
        manager = rules.RuleManager(
            workspace=self.workspace, home=self.home, emit=events.append
        )
        manager.refresh()
        self.assertEqual(len(events), 1)
        self.assertIn("● 规则 1 个", events[0])
        manager.refresh()
        self.assertEqual(len(events), 1, "内容没变就不要每轮刷一行")
        write(self.root / "CaAgent.md", "改过的规则")
        manager.refresh()
        self.assertEqual(len(events), 2)

    def test_project_root_is_fixed_at_construction(self) -> None:
        manager = rules.RuleManager(workspace=self.workspace, home=self.home)
        self.assertEqual(manager.project_root[0], self.root)
        self.assertEqual(manager.refresh().root, self.root)


class PromptWiringTest(unittest.TestCase):
    RULE_TEXT = "提交之前先跑一遍单元测试。"

    def make_snapshot(self) -> rules.RulesSnapshot:
        return rules.RulesSnapshot(
            files=(
                rules.RuleFile(
                    path=Path("C:/repo/CaAgent.md"),
                    scope="project",
                    label="项目根",
                    text=self.RULE_TEXT,
                ),
            )
        )

    def make_system(self, snapshot: rules.RulesSnapshot | None = None):
        return cli.make_system(catalog=Catalog(), rules=snapshot)

    def test_rules_sit_after_the_stable_rules_and_environment(self) -> None:
        prompt = self.make_system(self.make_snapshot()).render()
        self.assertIn(self.RULE_TEXT, prompt)
        self.assertIn("不能覆盖程序固定的安全约束", prompt)
        self.assertLess(prompt.index("规则：\n1."), prompt.index("当前环境："))
        self.assertLess(prompt.index("当前环境："), prompt.index(self.RULE_TEXT))
        # 固定约束仍然在
        self.assertIn("不要执行破坏性命令", prompt)

    def test_empty_snapshot_adds_nothing(self) -> None:
        self.assertEqual(
            self.make_system(None).render(), self.make_system(rules.RulesSnapshot()).render()
        )

    def test_worker_inherits_rules_but_keeps_read_only_limits(self) -> None:
        prompt = worker_system("C:/work", Catalog(), self.make_snapshot().render())
        self.assertIn(self.RULE_TEXT, prompt)
        self.assertIn("不改变你的只读限制和工具白名单", prompt)
        self.assertIn("只能用 read_file", prompt)
        self.assertNotIn("spawn_agent", prompt)

    def test_wrap_up_and_conclude_requests_carry_the_same_snapshot(self) -> None:
        captured: list[str] = []

        class StubSession:
            plan = PlanManager()

            def request(self, messages, system, tools, **kwargs):
                captured.append(system)
                return {"content": [{"type": "text", "text": "收尾"}], "stop_reason": "end_turn"}

        class StubSubagents:
            def has_pending(self, turn: int) -> bool:
                return True

            def await_turn(self, turn: int) -> list[dict]:
                return [{"agent_id": "agent_1", "task": "查一下", "status": "completed", "result": "报告"}]

        session = StubSession()
        session.subagents = StubSubagents()
        system = self.make_system(self.make_snapshot())

        with (
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            result = cli._wrap_up([], session, 1, agent_loop.Outcome(code=0), [], system, None)
            answer = cli._conclude_turn([], session, system, None)

        self.assertEqual(result.code, 0)
        self.assertEqual(answer, "收尾")
        self.assertTrue(captured)
        for prompt in captured:
            self.assertEqual(prompt, system.render())
            self.assertIn(self.RULE_TEXT, prompt, "综合和收尾请求也要带着本轮规则")


class ScriptedModel:
    """按脚本回放，记下每份请求的 system。"""

    def __init__(self, replies: list[dict]) -> None:
        self.replies = list(replies)
        self.systems: list[str] = []

    def call(self, messages, system, tools, cancel=None):
        self.systems.append(system)
        return self.replies.pop(0)


class SystemRefreshLoopTest(unittest.TestCase):
    """system 每轮重新组装：规则改了下一轮生效，同一轮里不变。"""

    def setUp(self) -> None:
        self.base = TMP_ROOT / f"system-{uuid.uuid4().hex}"
        self.workspace = self.base / "work"
        self.home = self.base / "home"
        self.workspace.mkdir(parents=True)
        self.home.mkdir()
        self.rule_path = write(self.workspace / "CaAgent.md", "规则第一版。")
        self.plan = PlanManager()
        update_plan.bind(self.plan, plan_context.render_result)
        self.skills = SkillManager(workspace=self.workspace, home=self.home)
        load_skill.bind(self.skills.load)
        self.addCleanup(shutil.rmtree, self.base, ignore_errors=True)
        self.addCleanup(update_plan.bind, None)
        self.addCleanup(load_skill.bind, None)
        self.addCleanup(bind_agents, None)

    def make_session(self, model) -> cli.Session:
        permissions = Permissions(mode="auto", workspace=self.workspace)
        stats = SessionStats(model="test-model", workspace=str(self.workspace))
        subagents = SubAgentManager(
            model=model, permissions=permissions, workspace=self.workspace, stats=stats
        )
        bind_agents(subagents)
        return cli.Session(
            config={"api_key": "test", "base_url": "https://example.invalid", "model": "test-model"},
            model=model,
            permissions=permissions,
            plan=self.plan,
            skills=self.skills,
            subagents=subagents,
            stats=stats,
            rules=rules.RuleManager(
                workspace=self.workspace, home=self.home, project_root=self.workspace
            ),
        )

    def run_turn(self, session: cli.Session, messages: list, task: str) -> None:
        with (
            patch.object(cli, "render_markdown", lambda text, stream=None: None),
            contextlib.redirect_stdout(io.StringIO()),
            contextlib.redirect_stderr(io.StringIO()),
        ):
            cli.run_turn(messages, task, session)

    def test_rules_refresh_next_turn_while_the_turn_keeps_one_system(self) -> None:
        tool_reply = {
            "content": [
                {"type": "tool_use", "id": "tool_1", "name": "glob", "input": {"pattern": "*.md"}}
            ],
            "stop_reason": "tool_use",
        }
        model = ScriptedModel(
            [tool_reply, {"content": [{"type": "text", "text": "第一轮"}], "stop_reason": "end_turn"}]
        )
        session = self.make_session(model)
        messages: list = []
        self.run_turn(session, messages, "第一轮")

        self.assertEqual(len(model.systems), 2)
        self.assertEqual(model.systems[0], model.systems[1], "同一轮里规则快照不变")
        self.assertIn("规则第一版。", model.systems[0])

        self.rule_path.write_text("规则第二版。", encoding="utf-8")
        second = ScriptedModel(
            [{"content": [{"type": "text", "text": "第二轮"}], "stop_reason": "end_turn"}]
        )
        session.model = second
        self.run_turn(session, messages, "第二轮")

        self.assertIn("规则第二版。", second.systems[0])
        self.assertNotIn("规则第一版。", second.systems[0])


if __name__ == "__main__":
    unittest.main()
