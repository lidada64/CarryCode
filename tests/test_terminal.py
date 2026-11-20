"""交互界面：Goal、后台输出和审批共用一个输入循环。"""
from __future__ import annotations

import io
import os
import queue
import threading
import time
import unittest
from unittest.mock import patch

from carrycode.terminal import GOAL_BAR_ENV, TUI_ENV, Terminal, goal_bar_enabled, tui_enabled


class Feed:
    def __init__(self):
        self.queue = queue.Queue()
    def put(self, text):
        self.queue.put(text)
    def close(self):
        self.queue.put(None)
    def __iter__(self):
        while True:
            text = self.queue.get()
            if text is None:
                return
            yield text


class TerminalTest(unittest.TestCase):
    def make_terminal(self):
        feed = Feed()
        output = io.StringIO()
        terminal = Terminal(stream=output, interactive=True, char_source=feed, width=80)
        terminal.start()
        self.addCleanup(terminal.stop)
        self.addCleanup(feed.close)
        return terminal, output, feed

    def wait_for(self, predicate):
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            if predicate():
                return
            time.sleep(.01)
        self.fail("等待界面状态超时")

    def test_tui_and_goal_bar_are_enabled_by_default_and_can_be_disabled(self):
        with patch.dict(os.environ, {TUI_ENV: "", GOAL_BAR_ENV: ""}):
            self.assertTrue(tui_enabled())
            self.assertTrue(goal_bar_enabled())
        with patch.dict(os.environ, {TUI_ENV: "0", GOAL_BAR_ENV: "0"}):
            self.assertFalse(tui_enabled())
            self.assertFalse(goal_bar_enabled())

    def test_plain_mode_does_not_emit_ansi(self):
        out = io.StringIO()
        terminal = Terminal(stream=out, input_fn=lambda _: "hello", interactive=False)
        terminal.set_footer(["Goal"])
        terminal.write_line("hello")
        self.assertEqual(terminal.read_line(), "hello")
        self.assertNotIn("\x1b", out.getvalue())

    def test_goal_above_prompt_and_input_editing(self):
        terminal, out, feed = self.make_terminal()
        terminal.set_footer(["◆ Goal · 执行中 · 0/1 完成 · 修好登录"])
        self.assertIn("◆ Goal", str(terminal._message()))
        feed.put("abc\x7fd\r")
        self.assertEqual(terminal.read_line(), "abd")
        terminal.write_line("done")
        self.assertIn("done", out.getvalue())

    def test_goal_status_and_input_have_distinct_visual_roles(self):
        terminal = Terminal(stream=io.StringIO(), interactive=False)
        terminal.set_footer(["◆ Goal  执行中  1/2 完成", "  修好登录", "  等待确认"])
        with terminal.status("等待模型响应"):
            fragments = list(terminal._message())
        self.assertEqual([style for style, _ in fragments], [
            "class:goal-heading", "class:goal-title", "class:goal-detail",
            "class:status", "class:prompt",
        ])
        self.assertIn("等待模型响应", fragments[-2][1])

    def test_pause_command_during_approval_goes_to_command_queue(self):
        terminal, out, feed = self.make_terminal()
        cancel = threading.Event()
        answers = []
        thread = threading.Thread(target=lambda: answers.append(terminal.ask(["允许吗？"], ("y", "n"), cancel=cancel)))
        thread.start()
        self.wait_for(lambda: terminal._pending is not None)
        feed.put("/goal pause\r")
        self.assertEqual(terminal.read_line(), "/goal pause")
        cancel.set()
        thread.join(3)
        self.assertFalse(thread.is_alive())
        self.assertEqual(answers, ["n"])
        self.assertIsNone(terminal._pending)

    def test_answer_goes_to_approval_and_not_command_queue(self):
        terminal, out, feed = self.make_terminal()
        answers = []
        thread = threading.Thread(target=lambda: answers.append(terminal.ask(["允许吗？"], ("y", "n"))))
        thread.start()
        self.wait_for(lambda: terminal._pending is not None)
        feed.put("y\r")
        thread.join(3)
        self.assertEqual(answers, ["y"])
        feed.put("next\r")
        self.assertEqual(terminal.read_line(), "next")

    def test_overlapping_statuses_restore_by_identity(self):
        terminal = Terminal(stream=io.StringIO(), interactive=False)
        first = terminal.status("first")
        second = terminal.status("second")
        first.__enter__()
        second.__enter__()
        first.__exit__(None, None, None)
        self.assertIn("second", str(terminal._message()))
        second.__exit__(None, None, None)
        self.assertNotIn("second", str(terminal._message()))


if __name__ == "__main__":
    unittest.main()
