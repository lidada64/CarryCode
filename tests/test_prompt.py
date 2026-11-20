"""prompt 组装：section 顺序、每段该有什么、同一份快照是否逐字相同。

这里不碰会话、不读盘：只验证“输入确定，输出就确定”，以及主 agent 和子 agent
拿到的确实是两套规则（子 agent 不该看到 bash、spawn_agent 那些说明）。
"""

from __future__ import annotations

import unittest

from carrycode import plan_context, prompt
from carrycode.skill_context import SKILL_RULES, WORKER_SKILL_RULES

ENV = prompt.Environment(workspace="C:/work", platform="win32", shell="cmd")
RULES = "### 1. 项目根（C:/work/CaAgent.md）\n提交之前先跑一遍单元测试。"
SKILLS = (
    "本地 Skill（只有名字和简介，需要时用 load_skill 读正文）：\n"
    "- code-review（项目级）：审查一段改动\n\n" + SKILL_RULES
)
WORKER_SKILLS = "可加载的 Skill（子 agent 白名单）：\n- repo-orientation（项目级）：熟悉仓库\n\n" + WORKER_SKILL_RULES


class MainPromptTest(unittest.TestCase):
    def make(self, **overrides) -> prompt.Prompt:
        options = {
            "max_concurrent": 3,
            "rules_text": RULES,
            "skills_text": SKILLS,
        }
        options.update(overrides)
        return prompt.main_prompt(ENV, **options)

    def test_section_order_is_fixed(self):
        self.assertEqual(self.make().names(), prompt.MAIN_SECTIONS)
        self.assertEqual(
            prompt.MAIN_SECTIONS,
            (
                "identity",
                "work_rules",
                "goal_rules",
                "environment",
                "project_rules",
                "skill_catalog",
            ),
        )

    def test_goal_rules_only_appear_in_goal_turns(self):
        normal = self.make().render()
        self.assertNotIn("当前在 Goal 回合", normal)
        goal = self.make(goal_text=prompt.goal_rules()).render()
        self.assertIn("当前在 Goal 回合", goal)
        self.assertIn("普通 final 只结束这一轮", goal)
        self.assertIn(plan_context.SNAPSHOT_MARKER, goal)
        # 三份快照各自稳定，不随组装次数变化
        self.assertEqual(goal, self.make(goal_text=prompt.goal_rules()).render())

    def test_identity_comes_first(self):
        text = self.make().render()
        self.assertTrue(text.startswith(prompt.IDENTITY))
        self.assertLess(text.index(prompt.IDENTITY), text.index("规则：\n1."))

    def test_rules_state_tools_permissions_plan_and_memory(self):
        text = self.make().render()
        for needle in (
            "与用户交流用中文",
            "read_file",
            "edit_file",
            "bash",
            "不要执行破坏性命令",
            "update_plan",
            "spawn_agent",
            "wait_agent",
            "项目记忆",
        ):
            self.assertIn(needle, text)

    def test_plan_usage_is_a_stable_rule_not_plan_state(self):
        text = self.make().render()
        self.assertIn(plan_context.SNAPSHOT_MARKER, text)
        self.assertNotIn("当前计划", text, "计划状态不进 system")
        self.assertNotIn("[ ]", text)
        self.assertNotIn("当前没有计划", text, "旧的空计划提示已经删掉")
        # 同一份快照里重复出现也不行：系统提示只留这套稳定规则
        self.assertEqual(text.count("update_plan"), 1)

    def test_environment_section_has_workspace_and_shell(self):
        text = self.make().render()
        self.assertIn("当前环境：", text)
        self.assertIn("C:/work", text)
        self.assertIn("win32", text)
        self.assertIn("cmd", text)

    def test_project_rules_sit_after_the_environment_and_before_skills(self):
        text = self.make().render()
        self.assertLess(text.index("当前环境："), text.index(RULES))
        self.assertLess(text.index(RULES), text.index("本地 Skill"))
        self.assertLess(text.index(RULES), text.index(SKILL_RULES))

    def test_empty_snapshots_drop_their_sections(self):
        bare = self.make(rules_text="", skills_text="")
        text = bare.render()
        self.assertNotIn(RULES, text)
        self.assertNotIn(SKILL_RULES, text)
        self.assertEqual(bare.names(), prompt.MAIN_SECTIONS, "section 位置固定，只是内容为空")

    def test_the_same_snapshot_renders_identically(self):
        first = self.make()
        second = self.make()
        self.assertEqual(first.render(), second.render())
        self.assertEqual(first.render(), first.render())

    def test_the_environment_is_part_of_the_snapshot(self):
        other = prompt.Environment(workspace="D:/other", platform="linux", shell="sh")
        text = prompt.main_prompt(other, max_concurrent=3).render()
        self.assertIn("D:/other", text)
        self.assertIn("linux", text)
        self.assertIn("sh", text)

    def test_the_concurrency_limit_comes_from_the_caller(self):
        self.assertIn("最多 2 个同时跑", self.make(max_concurrent=2).render())
        self.assertIn("最多 5 个同时跑", self.make(max_concurrent=5).render())


class WorkerPromptTest(unittest.TestCase):
    def make(self, **overrides) -> prompt.Prompt:
        options = {"rules_text": RULES, "skills_text": WORKER_SKILLS}
        options.update(overrides)
        return prompt.worker_prompt(prompt.Environment(workspace="C:/work"), **options)

    def test_section_order_is_fixed(self):
        self.assertEqual(self.make().names(), prompt.WORKER_SECTIONS)

    def test_worker_gets_its_own_role_and_limits(self):
        text = self.make().render()
        self.assertTrue(text.startswith(prompt.WORKER_IDENTITY))
        self.assertIn("只能用 read_file", text)
        self.assertIn("调不了 bash", text)
        self.assertIn("800 字", text)
        self.assertNotIn("spawn_agent", text, "worker 不该看到派子 agent 的说明")
        self.assertNotIn("update_plan", text, "worker 碰不到计划")
        self.assertNotIn("一次一条命令", text, "worker 没有 bash")

    def test_worker_environment_has_no_shell_line(self):
        text = self.make().render()
        self.assertIn("当前环境：", text)
        self.assertIn("工作区：C:/work", text)
        self.assertNotIn("系统：", text)

    def test_project_rules_carry_the_inheritance_note(self):
        text = self.make().render()
        self.assertLess(text.index(RULES), text.index(prompt.WORKER_RULES_NOTE))
        self.assertIn("不改变你的只读限制和工具白名单", text)

    def test_worker_skills_state_the_whitelist(self):
        text = self.make().render()
        self.assertIn("repo-orientation（项目级）", text)
        self.assertIn(WORKER_SKILL_RULES, text)

    def test_empty_snapshots_drop_their_sections(self):
        text = self.make(rules_text="", skills_text="").render()
        self.assertNotIn(RULES, text)
        self.assertNotIn(prompt.WORKER_RULES_NOTE, text, "没有规则就不必解释“规则也约束你”")
        self.assertNotIn(WORKER_SKILL_RULES, text)

    def test_the_same_snapshot_renders_identically(self):
        self.assertEqual(self.make().render(), self.make().render())


class EnvironmentTest(unittest.TestCase):
    def test_current_reports_workspace_platform_and_shell(self):
        env = prompt.Environment.current()
        self.assertTrue(env.workspace)
        self.assertTrue(env.platform)
        self.assertIn(env.shell, ("cmd", "sh"))

    def test_workspace_only_environment_is_just_one_line(self):
        self.assertEqual(
            prompt.Environment(workspace="C:/work").render(),
            "当前环境：\n- 工作区：C:/work",
        )


if __name__ == "__main__":
    unittest.main()
