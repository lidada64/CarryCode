"""update_plan 工具：接参、交给 PlanManager、结果就是最新快照。

工具本身不排版：结果由 bind 时接进来的 plan_context.render_result 生成，
成功带回完整清单（含 id 和「以此最新快照为准」标记），没变化就明说没变化。
"""

from __future__ import annotations

import unittest

from carrycode import plan_context
from carrycode.plan import PlanManager
from carrycode.tools import TOOLS, update_plan


class SchemaTest(unittest.TestCase):
    def test_registered_as_a_read_only_tool(self):
        spec = TOOLS["update_plan"]
        self.assertEqual(spec["risk"], "read")
        self.assertEqual(spec["paths"], ())

    def test_schema_states_the_whole_list_contract(self):
        schema = update_plan.SCHEMA["input_schema"]
        self.assertEqual(schema["required"], ["todos"])
        item = schema["properties"]["todos"]["items"]
        self.assertEqual(
            item["properties"]["status"]["enum"], ["pending", "in_progress", "completed"]
        )
        self.assertIn("完整", update_plan.SCHEMA["description"])
        self.assertIn("不要带 id", update_plan.SCHEMA["description"])
        self.assertIn("以它为准", update_plan.SCHEMA["description"])


class RunTest(unittest.TestCase):
    def setUp(self) -> None:
        self.plan = PlanManager()
        update_plan.bind(self.plan, plan_context.render_result)

    def tearDown(self) -> None:
        update_plan.bind(None)

    def test_returns_the_full_snapshot_with_ids(self):
        text, is_error = update_plan.run({"todos": [{"title": "读入口", "status": "pending"}]})
        self.assertFalse(is_error)
        self.assertIn(plan_context.SNAPSHOT_MARKER, text)
        self.assertIn("[ ] 读入口", text)
        self.assertIn(self.plan.snapshot()[0]["id"], text)

    def test_an_unchanged_submission_says_so(self):
        first, _ = update_plan.run({"todos": [{"title": "读入口", "status": "pending"}]})
        document = self.plan.snapshot()
        second, is_error = update_plan.run({"todos": document})
        self.assertFalse(is_error)
        self.assertIn("没有变化", second)
        self.assertNotIn(plan_context.SNAPSHOT_MARKER, second, "没变化不该多出一份快照")
        self.assertIn(self.plan.snapshot()[0]["id"], first)

    def test_clearing_returns_the_clear_marker(self):
        update_plan.run({"todos": [{"title": "读入口", "status": "pending"}]})
        text, is_error = update_plan.run({"todos": []})
        self.assertFalse(is_error)
        self.assertEqual(text, plan_context.CLEARED)
        self.assertTrue(self.plan.is_empty)

    def test_invalid_input_becomes_an_error_result(self):
        text, is_error = update_plan.run(
            {
                "todos": [
                    {"title": "a", "status": "in_progress"},
                    {"title": "b", "status": "in_progress"},
                ]
            }
        )
        self.assertTrue(is_error)
        self.assertIn("in_progress", text)
        self.assertNotIn(plan_context.SNAPSHOT_MARKER, text, "失败时不要伪造一份快照")
        self.assertTrue(self.plan.is_empty, "校验失败不该改到计划")

    def test_missing_todos_is_an_error_result(self):
        text, is_error = update_plan.run({})
        self.assertTrue(is_error)
        self.assertIn("todos", text)

    def test_unbound_tool_tells_the_model_to_move_on(self):
        update_plan.bind(None)
        text, is_error = update_plan.run({"todos": []})
        self.assertTrue(is_error)
        self.assertIn("没接上", text)

    def test_binding_without_a_renderer_is_a_programming_error(self):
        with self.assertRaises(TypeError):
            update_plan.bind(self.plan)


if __name__ == "__main__":
    unittest.main()
