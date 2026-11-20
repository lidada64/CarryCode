"""终端交互：prompt_toolkit 负责输入编辑和重绘，后台线程只提交状态与输出。"""
from __future__ import annotations

import asyncio
import os
import queue
import shutil
import sys
import threading
from contextlib import contextmanager
from typing import Any, Callable, Iterable, Iterator, TextIO

from prompt_toolkit import PromptSession
from prompt_toolkit.application import run_in_terminal
from prompt_toolkit.application.current import set_app
from prompt_toolkit.formatted_text import FormattedText
from prompt_toolkit.input import create_pipe_input
from prompt_toolkit.output import create_output
from prompt_toolkit.output.vt100 import Vt100_Output
from prompt_toolkit.data_structures import Size
from prompt_toolkit.styles import Style

PLAIN_ENV = "CARRYCODE_PLAIN_UI"
TUI_ENV = "CARRYCODE_TUI"
GOAL_BAR_ENV = "CARRYCODE_GOAL_BAR"
_EOF = object()

# 只使用终端标准色，不固定背景；无颜色时仍依靠文字和位置区分。
_STYLE = Style.from_dict({
    "goal-heading": "ansicyan bold",
    "goal-title": "bold",
    "goal-detail": "ansibrightblack",
    "status": "ansiyellow",
    "prompt": "ansicyan bold",
})


def _env_flag(name: str, default: bool) -> bool:
    value = os.environ.get(name, "").strip().lower()
    if value in {"1", "true", "yes", "on"}:
        return True
    if value in {"0", "false", "no", "off"}:
        return False
    return default


def tui_enabled() -> bool:
    return _env_flag(TUI_ENV, True)


def goal_bar_enabled() -> bool:
    return _env_flag(GOAL_BAR_ENV, True)


class Terminal:
    """唯一的输入循环将命令和审批回答分发到各自的队列。"""

    def __init__(self, *, stream: TextIO | None = None, error_stream: TextIO | None = None,
                 input_fn: Callable[[str], str] | None = None, interactive: bool | None = None,
                 char_source: Iterable[str] | None = None, width: int | None = None) -> None:
        self.stream = stream or sys.stdout
        self.error_stream = error_stream or sys.stderr
        self._input = input_fn or input
        self._source = char_source
        self._width = width
        self._interactive = _looks_interactive(self.stream, sys.stdin) if interactive is None else bool(interactive)
        self._lock = threading.RLock()
        self._footer: list[str] = []
        self._statuses: list[tuple[object, str]] = []
        self._prompt = "> "
        self._answer_prompt = ""
        self._pending: queue.Queue[str] | None = None
        self._commands: queue.Queue[Any] = queue.Queue()
        self._started = False
        self._stop = threading.Event()
        self._ready = threading.Event()
        self._reader: threading.Thread | None = None
        self._session: PromptSession | None = None
        self._pipe_context: Any = None
        self._pipe: Any = None
        self.on_interrupt: Callable[[], None] | None = None

    @property
    def interactive(self) -> bool:
        return self._interactive

    @property
    def columns(self) -> int:
        return self._width or shutil.get_terminal_size((80, 24)).columns

    def start(self) -> None:
        if self._started:
            return
        self._started = True
        if not self._interactive:
            return
        if self._source is not None:
            self._pipe_context = create_pipe_input()
            self._pipe = self._pipe_context.__enter__()
            threading.Thread(target=self._feed, name="carrycode-test-input", daemon=True).start()
        self._reader = threading.Thread(target=self._read_loop, name="carrycode-input", daemon=True)
        self._reader.start()
        if not self._ready.wait(5):
            self.stop()
            raise RuntimeError("交互终端启动超时")

    def _feed(self) -> None:
        try:
            for text in self._source or ():
                if self._stop.is_set():
                    break
                self._pipe.send_text(text)
        except (EOFError, OSError, ValueError):
            pass

    def stop(self) -> None:
        if not self._started:
            return
        self._stop.set()
        session = self._session
        if session is not None and session.app.loop is not None and session.app.is_running:
            session.app.loop.call_soon_threadsafe(lambda: session.app.exit(exception=EOFError()) if session.app.is_running else None)
        if self._reader is not None and self._reader is not threading.current_thread():
            self._reader.join(2)
        if self._pipe_context is not None:
            self._pipe_context.__exit__(None, None, None)
            self._pipe_context = None
        self._started = False

    def _message(self) -> FormattedText:
        with self._lock:
            items: list[tuple[str, str]] = []
            for index, line in enumerate(self._footer):
                style = ("class:goal-heading" if index == 0 else
                         "class:goal-title" if index == 1 else "class:goal-detail")
                items.append((style, line + "\n"))
            if self._statuses:
                items.append(("class:status", f"  {self._statuses[-1][1]}…\n"))
            items.append(("class:prompt", self._answer_prompt or self._prompt))
            return FormattedText(items)

    def _refresh(self) -> None:
        session = self._session
        if session is not None:
            session.app.invalidate()

    def set_footer(self, lines: Iterable[str]) -> None:
        with self._lock:
            self._footer = [str(line) for line in lines if str(line).strip()]
        self._refresh()

    def set_prompt(self, prompt: str) -> None:
        with self._lock:
            self._prompt = str(prompt)
        self._refresh()

    @contextmanager
    def status(self, label: str) -> Iterator[None]:
        token = object()
        with self._lock:
            self._statuses.append((token, str(label)))
        self._refresh()
        try:
            yield
        finally:
            with self._lock:
                self._statuses = [item for item in self._statuses if item[0] is not token]
            self._refresh()

    def _run_output(self, callback: Callable[[], None]) -> None:
        session = self._session
        app = session.app if session is not None else None
        if not self._interactive or app is None or not app.is_running or app.loop is None:
            with self._lock:
                callback()
            return

        async def emit() -> None:
            with set_app(app):
                await run_in_terminal(callback)

        if threading.current_thread() is self._reader:
            app.loop.create_task(emit())
        else:
            future = asyncio.run_coroutine_threadsafe(emit(), app.loop)
            future.result()

    def write_line(self, text: str = "") -> None:
        self.write_block(str(text) + "\n")

    def write_error(self, text: str = "") -> None:
        if self._interactive:
            self.write_line(text)
        else:
            with self._lock:
                self.error_stream.write(str(text) + "\n")
                self.error_stream.flush()

    def write_block(self, text: str) -> None:
        if not text:
            return
        body = str(text)
        if not body.endswith("\n"):
            body += "\n"
        def write() -> None:
            self.stream.write(body)
            self.stream.flush()
        self._run_output(write)

    def render(self, callback: Callable[[], None]) -> None:
        self._run_output(callback)

    def read_line(self) -> str:
        if not self._interactive:
            return self._input(self._prompt)
        item = self._commands.get()
        if item is _EOF:
            raise EOFError
        return str(item)

    def ask(self, lines: list[str], options: tuple[str, ...], *, cancel: threading.Event | None = None) -> str:
        if not self._interactive:
            raise RuntimeError("非交互终端不走 Terminal.ask")
        if cancel is not None and cancel.is_set():
            return "n"
        pending: queue.Queue[str] = queue.Queue(maxsize=1)
        with self._lock:
            if self._pending is not None:
                raise RuntimeError("已有审批正在等待")
            self._pending = pending
            shown = "/".join("N" if option == "n" else option for option in options)
            self._answer_prompt = f"[{shown}] "
        self.write_block("\n".join(lines))
        self._refresh()
        try:
            while True:
                try:
                    return pending.get(timeout=0.05)
                except queue.Empty:
                    if cancel is not None and cancel.is_set():
                        self.write_line("（已取消这次等待：按拒绝处理；恢复后会重新询问）")
                        return "n"
        finally:
            with self._lock:
                if self._pending is pending:
                    self._pending = None
                    self._answer_prompt = ""
            self._refresh()

    def _read_loop(self) -> None:
        try:
            kwargs: dict[str, Any] = {}
            if self._pipe is not None:
                kwargs["input"] = self._pipe
            if self._source is not None:
                kwargs["output"] = Vt100_Output(self.stream, lambda: Size(rows=24, columns=self.columns), term="xterm", enable_cpr=False)
            else:
                # 显式输出对象，避免 TERM=dumb 时 prompt_toolkit 换成另一个
                # 不支持动态状态和 pre_run 的简化应用。
                kwargs["output"] = create_output(stdout=self.stream)
            self._session = PromptSession(message=self._message, style=_STYLE, **kwargs)
            def ready() -> None:
                self._ready.set()
                if self._stop.is_set():
                    self._session.app.exit(exception=EOFError())
            while not self._stop.is_set():
                try:
                    line = self._session.prompt(pre_run=ready)
                except KeyboardInterrupt:
                    if self.on_interrupt is not None:
                        self.on_interrupt()
                    continue
                except EOFError:
                    break
                with self._lock:
                    pending = self._pending
                    if pending is not None and line.strip() != "/goal pause":
                        self._pending = None
                        self._answer_prompt = ""
                    else:
                        pending = None
                if pending is not None:
                    pending.put(line)
                else:
                    self._commands.put(line)
        except Exception as error:
            self.write_error(f"（终端输入出错：{type(error).__name__}: {error}）")
        finally:
            self._ready.set()
            self._commands.put(_EOF)


def _looks_interactive(stream: TextIO, stdin: Any) -> bool:
    if _env_flag(PLAIN_ENV, False) or not tui_enabled():
        return False
    try:
        return bool(stream.isatty() and stdin is not None and stdin.isatty())
    except Exception:
        return False
