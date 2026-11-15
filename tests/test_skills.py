"""本地 Skill：frontmatter、优先级、冲突、上限、加载、白名单与终端事件。

全程用临时目录：测试不读真实的 ~/.carrycode，也不往那儿写。
两个样例在 tests/fixtures/skills 下，用的时候复制进临时根目录。

跑法（在 CarryCode 仓库根）：

    python -m unittest discover -s tests -t .
"""

from __future__ import annotations

import os
import shutil
import unittest
import uuid
from pathlib import Path
from unittest.mock import patch

from carrycode import skills
from carrycode.skill_context import (
    SKILL_RULES,
    WORKER_SKILL_RULES,
    skill_section,
    worker_skill_section,
)
from carrycode.tools import TOOLS
from carrycode.tools import load_skill as load_skill_tool

FIXTURES = Path(__file__).resolve().parent / "fixtures" / "skills"

# 临时根目录建在仓库里：沙箱下 tempfile 的 0o700 目录会被 ACL 拦住（见 .gitignore）
TMP_ROOT = Path(__file__).resolve().parent / ".tmp"


def write_skill(
    root: Path,
    name: str,
    *,
    description: str = "做一件小事",
    body: str = "# 步骤\n\n1. 先看一眼。\n",
    frontmatter: str | None = None,
) -> Path:
    """在 root/<name>/SKILL.md 写一个小 Skill，返回文件路径。"""
    directory = root / name
    directory.mkdir(parents=True, exist_ok=True)
    if frontmatter is None:
        text = f"---\nname: {name}\ndescription: {description}\n---\n\n{body}"
    else:
        text = frontmatter
    path = directory / "SKILL.md"
    path.write_text(text, encoding="utf-8")
    return path


class TempSkills(unittest.TestCase):
    """一场临时会话：workspace 和 home 都在 tests/.tmp 下。"""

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

    def scan(self) -> skills.Catalog:
        return skills.scan(workspace=self.workspace, home=self.home)

    def install_fixture(self, name: str, root: Path | None = None) -> Path:
        target = (root or self.project_root) / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copytree(FIXTURES / name, target)
        return target


class FrontmatterTest(TempSkills):
    def test_two_sample_skills_are_found_with_name_and_description(self):
        self.install_fixture("repo-orientation")
        self.install_fixture("code-review")
        catalog = self.scan()

        self.assertEqual(catalog.problems, ())
        self.assertEqual(catalog.names, ("code-review", "repo-orientation"))
        repo = catalog.find("repo-orientation")
        self.assertIsNotNone(repo)
        self.assertEqual(repo.source, skills.PROJECT)
        self.assertIn("references/checklist.md", repo.description)
        self.assertTrue(repo.path.is_file())
        self.assertEqual(repo.directory, (self.project_root / "repo-orientation").resolve())

    def test_name_falls_back_to_the_directory(self):
        write_skill(
            self.project_root,
            "notes",
            frontmatter="---\ndescription: 目录名当名字\n---\n\n# 正文\n",
        )
        skill = self.scan().find("notes")
        self.assertIsNotNone(skill)
        self.assertEqual(skill.description, "目录名当名字")

    def test_block_scalar_description_is_flattened(self):
        write_skill(
            self.project_root,
            "multi",
            frontmatter="---\nname: multi\ndescription: |\n  第一句。\n  第二句。\n---\n\n# 正文\n",
        )
        self.assertEqual(self.scan().find("multi").description, "第一句。 第二句。")

    def test_missing_description_is_reported_with_the_path(self):
        path = write_skill(
            self.project_root,
            "nodesc",
            frontmatter="---\nname: nodesc\n---\n\n# 正文\n",
        )
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any(str(path) in problem for problem in catalog.problems))
        self.assertTrue(any("description" in problem for problem in catalog.problems))

    def test_non_string_description_is_reported(self):
        write_skill(
            self.project_root,
            "number",
            frontmatter="---\nname: number\ndescription: 123\n---\n\n# 正文\n",
        )
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("必须是字符串" in problem for problem in catalog.problems))

    def test_unsafe_names_are_reported(self):
        for index, name in enumerate(("../evil", "a/b", "..", ".hidden/../x")):
            write_skill(
                self.project_root,
                f"bad{index}",
                frontmatter=f"---\nname: {name}\ndescription: 不安全\n---\n\n# 正文\n",
            )
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("名称不安全" in problem for problem in catalog.problems))

    def test_duplicate_key_is_reported(self):
        write_skill(
            self.project_root,
            "dup",
            frontmatter="---\nname: dup\nname: other\ndescription: 一\n---\n\n# 正文\n",
        )
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("写了两次" in problem for problem in catalog.problems))

    def test_broken_yaml_is_reported(self):
        write_skill(
            self.project_root,
            "broken",
            frontmatter="---\nname: broken\ndescription: [没有闭合\n---\n\n# 正文\n",
        )
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("解析失败" in problem for problem in catalog.problems))

    def test_missing_frontmatter_is_reported(self):
        write_skill(
            self.project_root,
            "plain",
            frontmatter="# 只有正文\n\n没有 frontmatter。\n",
        )
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("frontmatter" in problem for problem in catalog.problems))

    def test_unknown_fields_are_ignored(self):
        write_skill(
            self.project_root,
            "extra",
            frontmatter=(
                "---\nname: extra\ndescription: 有别的字段\n"
                "allowed-tools: [Bash]\ncontext: fork\n---\n\n# 正文\n"
            ),
        )
        catalog = self.scan()
        self.assertEqual(catalog.names, ("extra",))
        self.assertEqual(catalog.problems, ())

    def test_long_description_is_cut_and_reported(self):
        path = write_skill(self.project_root, "wordy", description="长" * 500)
        catalog = self.scan()
        skill = catalog.find("wordy")
        self.assertIsNotNone(skill)
        self.assertEqual(len(skill.description), skills.MAX_DESCRIPTION_CHARS + 1)
        self.assertTrue(skill.description.endswith("…"))
        self.assertTrue(any(str(path) in problem for problem in catalog.problems))
        self.assertTrue(any("description" in problem for problem in catalog.problems))

    def test_too_long_body_is_reported(self):
        write_skill(self.project_root, "huge", body="字" * (skills.MAX_SKILL_CHARS + 10))
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        joined = "\n".join(catalog.problems)
        self.assertIn("字符上限", joined)
        self.assertIn("references/", joined, "报错要告诉人怎么改")

    def test_oversized_file_is_reported_before_reading(self):
        directory = self.project_root / "blob"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_bytes(
            b"---\nname: blob\n---\n" + b"x" * skills.MAX_SKILL_BYTES
        )
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("KB" in problem for problem in catalog.problems))
        self.assertTrue(any("上限" in problem for problem in catalog.problems))

    def test_non_utf8_file_is_reported(self):
        directory = self.project_root / "latin"
        directory.mkdir(parents=True)
        (directory / "SKILL.md").write_bytes(b"---\nname: latin\ndescription: \xff\n---\n")
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("UTF-8" in problem for problem in catalog.problems))

    def test_directory_without_skill_md_is_ignored(self):
        (self.project_root / "empty" / "references").mkdir(parents=True)
        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertEqual(catalog.problems, ())

    def test_missing_pyyaml_disables_skills_without_crashing(self):
        self.install_fixture("code-review")
        with patch.object(skills, "yaml", None):
            catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("PyYAML" in problem for problem in catalog.problems))


class DiscoveryTest(TempSkills):
    def test_missing_roots_are_not_an_error(self):
        catalog = self.scan()
        self.assertEqual(catalog, skills.Catalog())

    def test_project_wins_over_user(self):
        write_skill(self.user_root, "review", description="用户级")
        write_skill(self.project_root, "review", description="项目级")

        catalog = self.scan()
        self.assertEqual(len(catalog.skills), 1)
        self.assertEqual(catalog.find("review").source, skills.PROJECT)
        self.assertEqual(catalog.find("review").description, "项目级")

    def test_duplicate_names_in_one_root_are_all_dropped(self):
        write_skill(
            self.project_root,
            "one",
            frontmatter="---\nname: dup\ndescription: 一\n---\n\n# 一\n",
        )
        write_skill(
            self.project_root,
            "two",
            frontmatter="---\nname: dup\ndescription: 二\n---\n\n# 二\n",
        )

        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("重名" in problem for problem in catalog.problems))

    def test_a_project_conflict_does_not_hide_the_user_skill(self):
        write_skill(
            self.project_root,
            "one",
            frontmatter="---\nname: dup\ndescription: 一\n---\n\n# 一\n",
        )
        write_skill(
            self.project_root,
            "two",
            frontmatter="---\nname: dup\ndescription: 二\n---\n\n# 二\n",
        )
        write_skill(self.user_root, "dup", description="用户级")

        catalog = self.scan()
        self.assertEqual(catalog.names, ("dup",))
        self.assertEqual(catalog.find("dup").source, skills.USER)
        self.assertTrue(any("重名" in problem for problem in catalog.problems))

    def test_skill_limit_reports_the_overflow(self):
        for index in range(3):
            write_skill(self.project_root, f"skill{index}")

        with patch.object(skills, "MAX_SKILLS", 2):
            catalog = self.scan()

        self.assertEqual(len(catalog.skills), 2)
        self.assertTrue(any("超过 2 个" in problem for problem in catalog.problems))

    def test_symlinked_directory_out_of_root_is_reported(self):
        outside = self.base / "outside-skill"
        outside.mkdir()
        (outside / "SKILL.md").write_text(
            "---\nname: escape\ndescription: 外边\n---\n\n# 正文\n", encoding="utf-8"
        )
        self.project_root.mkdir(parents=True)
        try:
            os.symlink(outside, self.project_root / "escape", target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest("这个系统不让普通用户建符号链接")

        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("根目录之外" in problem for problem in catalog.problems))

    def test_symlinked_skill_md_out_of_root_is_reported(self):
        outside = self.base / "outside.md"
        outside.write_text(
            "---\nname: escape\ndescription: 外边\n---\n\n# 正文\n", encoding="utf-8"
        )
        directory = self.project_root / "escape"
        directory.mkdir(parents=True)
        try:
            os.symlink(outside, directory / "SKILL.md")
        except (OSError, NotImplementedError):
            self.skipTest("这个系统不让普通用户建符号链接")

        catalog = self.scan()
        self.assertEqual(catalog.skills, ())
        self.assertTrue(any("SKILL.md" in problem for problem in catalog.problems))
        self.assertTrue(any("根目录之外" in problem for problem in catalog.problems))


class LoadTest(TempSkills):
    def test_load_returns_body_paths_and_no_frontmatter(self):
        self.install_fixture("repo-orientation")
        catalog = self.scan()

        loaded = skills.load_skill(catalog, "repo-orientation")
        self.assertTrue(loaded.body.startswith("# 仓库速览"))
        self.assertNotIn("description:", loaded.body)
        self.assertEqual(loaded.skill.source, skills.PROJECT)
        self.assertEqual(
            loaded.skill.directory, (self.project_root / "repo-orientation").resolve()
        )

    def test_load_reads_the_file_again(self):
        path = write_skill(self.project_root, "live")
        catalog = self.scan()
        path.write_text(
            "---\nname: live\ndescription: 新简介\n---\n\n# 新正文\n", encoding="utf-8"
        )

        loaded = skills.load_skill(catalog, "live")
        self.assertIn("新正文", loaded.body)
        self.assertNotIn("先看一眼", loaded.body)
        self.assertEqual(
            catalog.find("live").description, "做一件小事", "简介属于目录快照，下一轮才换"
        )

    def test_deleted_file_is_an_error_not_a_fallback(self):
        project = write_skill(self.project_root, "dup", description="项目级")
        write_skill(self.user_root, "dup", description="用户级")
        catalog = self.scan()

        project.unlink()
        with self.assertRaises(skills.SkillError) as caught:
            skills.load_skill(catalog, "dup")

        message = str(caught.exception)
        self.assertIn("SKILL.md", message)
        self.assertNotIn("用户级", message, "不该悄悄换成低优先级的那一个")

    def test_unknown_name_lists_what_is_available(self):
        self.install_fixture("code-review")
        with self.assertRaises(skills.SkillError) as caught:
            skills.load_skill(self.scan(), "nope")
        self.assertIn("code-review", str(caught.exception))

    def test_name_is_a_key_never_a_path(self):
        outside = self.base / "outside.md"
        outside.write_text("秘密\n", encoding="utf-8")
        self.install_fixture("code-review")
        catalog = self.scan()

        for name in ("..", "../outside", str(outside), "code-review/../x"):
            with self.assertRaises(skills.SkillError):
                skills.load_skill(catalog, name)

    def test_a_record_pointing_outside_the_root_is_refused(self):
        outside = self.base / "outside"
        outside.mkdir()
        path = outside / "SKILL.md"
        path.write_text(
            "---\nname: escape\ndescription: 外边\n---\n\n# 正文\n", encoding="utf-8"
        )
        self.project_root.mkdir(parents=True)
        fake = skills.Skill(
            name="escape",
            description="外边",
            root=self.project_root.resolve(),
            directory=outside,
            path=path,
            source=skills.PROJECT,
        )

        with self.assertRaises(skills.SkillError) as caught:
            skills.load_skill(skills.Catalog((fake,)), "escape")
        self.assertIn("不在根目录", str(caught.exception))

    def test_body_that_grew_past_the_limit_is_refused(self):
        path = write_skill(self.project_root, "grow")
        catalog = self.scan()
        path.write_text(
            "---\nname: grow\ndescription: d\n---\n\n" + "字" * (skills.MAX_SKILL_CHARS + 10),
            encoding="utf-8",
        )

        with self.assertRaises(skills.SkillError) as caught:
            skills.load_skill(catalog, "grow")
        self.assertIn("字符上限", str(caught.exception))

    def test_worker_catalog_refuses_skills_outside_the_whitelist(self):
        self.install_fixture("repo-orientation")
        self.install_fixture("code-review")
        catalog = self.scan()
        worker = skills.worker_catalog(catalog, ["repo-orientation"])

        self.assertEqual(worker.names, ("repo-orientation",))
        self.assertTrue(worker.restricted)
        self.assertEqual(
            skills.load_skill(worker, "repo-orientation").skill.name, "repo-orientation"
        )
        with self.assertRaises(skills.SkillError) as caught:
            skills.load_skill(worker, "code-review")
        self.assertIn("子 agent", str(caught.exception))
        self.assertIn("白名单", str(caught.exception))

    def test_missing_whitelist_names_become_problems(self):
        self.install_fixture("code-review")
        worker = skills.worker_catalog(self.scan(), ["repo-orientation"])
        self.assertEqual(worker.skills, ())
        self.assertTrue(any("repo-orientation" in problem for problem in worker.problems))


class ManagerTest(TempSkills):
    def make_manager(self) -> tuple[skills.SkillManager, list[str]]:
        events: list[str] = []
        manager = skills.SkillManager(
            workspace=self.workspace,
            home=self.home,
            emit=events.append,
        )
        return manager, events

    def test_roots_are_project_then_user(self):
        manager, _ = self.make_manager()
        self.assertEqual(
            manager.roots,
            (self.workspace / ".carrycode" / "skills", self.home / ".carrycode" / "skills"),
        )

    def test_refresh_reports_names_and_sources_but_no_body(self):
        self.install_fixture("repo-orientation")
        manager, events = self.make_manager()
        catalog = manager.refresh()

        self.assertEqual(catalog.names, ("repo-orientation",))
        joined = "\n".join(events)
        self.assertIn("● Skill 1 个", joined)
        self.assertIn("repo-orientation（项目级）", joined)
        self.assertNotIn("仓库速览清单", joined, "终端不打印正文")

    def test_empty_catalog_says_nothing(self):
        manager, events = self.make_manager()
        manager.refresh()
        self.assertEqual(events, [])

    def test_problems_are_reported_each_turn(self):
        write_skill(
            self.project_root,
            "broken",
            frontmatter="---\nname: broken\n---\n\n# 正文\n",
        )
        manager, events = self.make_manager()
        manager.refresh()
        manager.refresh()
        self.assertEqual(len([line for line in events if line.startswith("⚠")]), 2)

    def test_load_reports_success_and_failure(self):
        self.install_fixture("code-review")
        manager, events = self.make_manager()
        manager.refresh()
        events.clear()

        manager.load("code-review")
        self.assertTrue(any(line.startswith("● Skill code-review（项目级）：正文") for line in events))

        with self.assertRaises(skills.SkillError):
            manager.load("nope")
        self.assertTrue(any(line.startswith("✗ Skill nope：") for line in events))

    def test_the_next_refresh_sees_new_deleted_and_changed_skills(self):
        manager, _ = self.make_manager()
        self.assertEqual(manager.refresh().names, ())

        path = write_skill(self.project_root, "fresh", description="第一版")
        self.assertEqual(manager.refresh().names, ("fresh",))
        self.assertEqual(manager.catalog.find("fresh").description, "第一版")

        path.write_text(
            "---\nname: fresh\ndescription: 第二版\n---\n\n# 正文\n", encoding="utf-8"
        )
        self.assertEqual(manager.catalog.find("fresh").description, "第一版")
        self.assertEqual(manager.refresh().find("fresh").description, "第二版")

        path.unlink()
        self.assertEqual(manager.refresh().names, ())
        with self.assertRaises(skills.SkillError):
            manager.load("fresh")


class ContextTest(TempSkills):
    def test_empty_catalog_yields_an_empty_section(self):
        self.assertEqual(skill_section(skills.Catalog()), "")
        self.assertEqual(worker_skill_section(skills.Catalog()), "")

    def test_main_section_lists_descriptions_but_no_body(self):
        self.install_fixture("code-review")
        catalog = self.scan()

        section = skill_section(catalog)
        self.assertIn("code-review（项目级）", section)
        self.assertIn("审查一段改动", section)
        self.assertNotIn("# 代码审查", section, "启动时不注入正文")
        self.assertIn(SKILL_RULES, section)

    def test_a_body_only_change_keeps_the_catalog_section_identical(self):
        path = write_skill(self.project_root, "live", description="固定简介", body="# 第一版\n")
        manager = skills.SkillManager(workspace=self.workspace, home=self.home)
        first = skill_section(manager.refresh())

        path.write_text(
            "---\nname: live\ndescription: 固定简介\n---\n\n# 第二版\n", encoding="utf-8"
        )
        second = skill_section(manager.refresh())
        self.assertEqual(first, second, "只改正文不该改 system 里的目录")
        self.assertIn("第二版", manager.load("live").body, "加载时仍然读最新正文")

    def test_worker_section_states_the_whitelist(self):
        self.install_fixture("repo-orientation")
        self.install_fixture("code-review")
        worker = skills.worker_catalog(self.scan(), ["repo-orientation"])

        section = worker_skill_section(worker)
        self.assertIn("repo-orientation（项目级）", section)
        self.assertNotIn("code-review", section)
        self.assertIn(WORKER_SKILL_RULES, section)


class ToolTest(TempSkills):
    def setUp(self) -> None:
        super().setUp()
        load_skill_tool.bind(None)
        self.addCleanup(load_skill_tool.bind, None)

    def test_tool_is_registered_as_read_only(self):
        spec = TOOLS[load_skill_tool.NAME]
        self.assertEqual(spec["risk"], "read")
        self.assertEqual(spec["paths"], (), "name 是查表的键，不该交给审批层当路径")

    def test_unbound_tool_says_so(self):
        text, is_error = load_skill_tool.run({"name": "code-review"})
        self.assertTrue(is_error)
        self.assertIn("没接上", text)

    def test_missing_name_is_an_error(self):
        called: list[str] = []
        load_skill_tool.bind(called.append)
        text, is_error = load_skill_tool.run({"name": "  "})
        self.assertTrue(is_error)
        self.assertIn("name", text)
        self.assertEqual(called, [], "没给名字就不该去查目录")

    def test_success_returns_the_same_shape_as_the_worker_path(self):
        self.install_fixture("code-review")
        manager = skills.SkillManager(workspace=self.workspace, home=self.home)
        manager.refresh()
        load_skill_tool.bind(manager.load)

        text, is_error = load_skill_tool.run({"name": "code-review"})
        self.assertFalse(is_error)
        self.assertIn("SKILL: code-review", text)
        self.assertIn("SOURCE: 项目级（project）", text)
        self.assertIn(f"DIR: {(self.project_root / 'code-review').resolve()}", text)
        self.assertIn("# 代码审查", text)

    def test_unknown_name_is_a_normal_error_result(self):
        self.install_fixture("code-review")
        manager = skills.SkillManager(workspace=self.workspace, home=self.home)
        manager.refresh()
        load_skill_tool.bind(manager.load)

        text, is_error = load_skill_tool.run({"name": "not-there"})
        self.assertTrue(is_error)
        self.assertIn("code-review", text)


if __name__ == "__main__":
    unittest.main()
