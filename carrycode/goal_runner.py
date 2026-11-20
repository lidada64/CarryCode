"""Goal 调度：在一轮结束后决定继续、暂停还是结束。

位置：GoalRunner 在 `run_turn` 外层。它自己不跑模型、不认识工具，只做三件事：

1. 按 Goal 状态决定要不要再开一轮：active 就追加一条内部续跑消息；
2. 在暂停、失败、空转时把状态收干净，保证执行线程退出后再接受恢复／清除；
3. 把关：同一时间只有一个根回合在跑，暂停收尾期间不允许恢复、清除或开始新回合。

工作线程：
    交互终端里 start / resume / submit 会起一个线程，输入线程继续读终端；非交互
    环境（管道、测试）没有第二个线程可协调，就同步跑完再返回。两条路共用同一份
    状态机，区别只在 `background`。

停止：
    cancel 是协作式的：run_steps 在“下一个请求、下一个工具”之前检查；已经开始的
    模型请求和工具等它们返回。这里不设强制超时，也不假装已经停住；暂停命令可以
    等执行线程真的退出再返回（`wait=True`）。

空转保护：
    只数自动续跑的回合。初始用户回合不算；连续三个自动回合没有调用工具就暂停，
    防止模型一直礼貌地回“好的，我继续”却什么都不做。
"""

from __future__ import annotations

import threading
from typing import Any, Callable

from .goal import GoalError, GoalManager, STATUS_LABELS

# 内部续跑消息：会写进会话文件，但标记 internal="goal"，不算用户输入或会话标题。
CONTINUATION = (
    "继续执行当前 Goal：以最新的目标快照和计划为准，从下一个未完成的 Todo 接着做。"
    "已有计划条目带 id 原样保留，只在确实缺步骤时追加；不要重建整张计划，也不要复制已有条目。"
    "还缺信息就用 update_goal 报告 blocked；全部完成就用 update_goal 报告 completed。"
)

# 单轮撞到步数上限之后用这条，明确告诉模型是接着上一轮，而不是重新规划。
EXHAUSTED_CONTINUATION = (
    "上一轮到了单轮步数上限，计划和已经完成的工作都留在这里。"
    "先读取最新计划，从下一个未完成的 Todo 接着做；已有条目原样保留，只补真正缺少的步骤，"
    "不要重建整张计划，也不要复制已有条目。"
    "还缺信息就用 update_goal 报告 blocked；全部完成就用 update_goal 报告 completed。"
)

# 用户 /goal resume 之后用这条：恢复不是重新开始，计划应该沿用。
RESUME_CONTINUATION = (
    "用户恢复了当前 Goal。先读取最新目标和计划，从下一个未完成的 Todo 接着做。"
    "沿用已有计划：已有条目带 id 原样保留，只在确实缺步骤时追加；不要重建整张计划，也不要复制已有条目。"
    "还缺信息就用 update_goal 报告 blocked；全部完成就用 update_goal 报告 completed。"
)

# 连续几个“自动续跑且没有工具调用”的回合之后暂停。
EMPTY_TURN_LIMIT = 3

RunTurn = Callable[..., Any]


class GoalRunner:
    """一场会话里的 Goal 调度器。`run_turn` 由入口注入，避免和 __main__ 成环。"""

    def __init__(
        self,
        *,
        session: Any,
        messages: list[dict[str, Any]],
        goal: GoalManager,
        run_turn: RunTurn,
        emit: Callable[[str], None] | None = None,
        on_change: Callable[[], None] | None = None,
        background: bool = True,
    ) -> None:
        self.session = session
        self.messages = messages
        self.goal = goal
        self._run_turn = run_turn
        self._emit_event = emit
        self._on_change = on_change
        self._background = bool(background)
        self._lock = threading.RLock()
        self._thread: threading.Thread | None = None
        self._cancel: threading.Event | None = None
        self._active = False
        self._goal_running = False
        self._pausing = False
        self._pause_reason = ""
        self._last: Any = None
        # 同步模式和后台模式共用：执行线程还没退出时，wait_idle 等这个事件。
        self._idle = threading.Event()
        self._idle.set()
        # Goal 状态一变就刷新常驻栏：工具里 report_completed 也会立刻反映到界面。
        self._unsubscribe = goal.subscribe(self._notify)

    def dispose(self) -> None:
        """摘掉 Goal 订阅（退出／换会话）。"""
        self._unsubscribe()

    # ------------------------------------------------------------------
    # 状态（界面读这里，不要去猜线程）
    # ------------------------------------------------------------------

    @property
    def busy(self) -> bool:
        with self._lock:
            return self._active

    @property
    def goal_running(self) -> bool:
        with self._lock:
            return self._goal_running

    @property
    def pausing(self) -> bool:
        with self._lock:
            return self._pausing

    @property
    def last_result(self) -> Any:
        with self._lock:
            return self._last

    def footer_lines(self, width: int = 80) -> list[str]:
        from . import goal_context

        with self._lock:
            running = self._goal_running
            pausing = self._pausing
        return goal_context.footer_lines(
            self.goal, running=running, pausing=pausing, width=width
        )

    def format_goal(self) -> str:
        from . import goal_context

        with self._lock:
            running = self._goal_running
            pausing = self._pausing
        return goal_context.format_goal(self.goal, running=running, pausing=pausing)

    # ------------------------------------------------------------------
    # 用户动作
    # ------------------------------------------------------------------

    def start(self, description: str) -> None:
        """创建并启动一条 Goal；已有 Goal 时先清除（计划保留）。"""
        with self._lock:
            if self._active:
                raise GoalError("当前还有执行没结束：先 /goal pause，等它完全停下再创建新的。")
        if self.goal.has_goal:
            self.goal.clear()
        self.goal.create(description)
        # 第一回合就是用户给的描述：它是真实用户输入，不是 internal 续跑消息。
        try:
            self._launch(description, None)
        except BaseException:
            if self.goal.status == "active":
                self.goal.pause("启动执行失败。")
            raise

    def resume(self) -> None:
        """用户恢复 paused / blocked 的 Goal。执行线程必须已经退出。"""
        with self._lock:
            if self._active or self._pausing:
                raise GoalError("上一次执行还没完全退出：等它停下来再恢复。")
        self.goal.resume()
        try:
            self._launch(RESUME_CONTINUATION, "goal")
        except BaseException:
            if self.goal.status == "active":
                self.goal.pause("启动恢复失败。")
            raise

    def pause(self, reason: str = "用户请求暂停。", *, wait: bool = True) -> bool:
        """请求暂停：先改状态、再置取消信号，然后（可选）等执行线程退出。

        返回状态是否真的变了。已经 completed 的目标不会被降级；如果完成动作在
        暂停信号到达之前已经成功，它保持 completed。
        """
        with self._lock:
            active = self._active
            running = self._goal_running
            cancel = self._cancel
            self._pause_reason = reason
            if active:
                self._pausing = True
        if not active:
            return False

        changed = self.goal.pause(reason) if running else False
        if cancel is not None:
            cancel.set()
        self._notify()
        if running:
            self._emit("（正在暂停 Goal：已经开始的请求或工具会让它们先返回）", error=True)
        else:
            self._emit("（正在停止当前回合：已经开始的请求或工具会让它们先返回）", error=True)
        if wait:
            self.wait_idle()
            with self._lock:
                self._pausing = False
            self._notify()
        return changed

    def clear(self, *, reason: str = "Goal 已清除。", wait: bool = True) -> None:
        """停止并清除 Goal；计划和工作区改动都保留。

        只有 Goal 自己在执行时才需要先暂停。普通回合在跑时清的是内存里的目标状态，
        不必把这一轮一起打断；下一次请求之前会话层会补一份“没有 Goal”的标记。
        """
        with self._lock:
            goal_running = self._goal_running
        if goal_running:
            self.pause(reason, wait=wait)
        self.goal.clear()
        self._notify()

    def interrupt(self, reason: str = "用户按了 Ctrl+C。") -> str:
        """Ctrl+C：停止当前执行（Goal 会暂停），不是协作式的 /goal pause。"""
        with self._lock:
            active = self._active
            goal_running = self._goal_running
            cancel = self._cancel
        if not active:
            return "idle"
        if goal_running:
            self.goal.pause(reason)
            self.pause(reason, wait=False)
            self._emit("（正在中断当前回合：到下一个安全边界停下，Goal 会暂停）", error=True)
            return "goal"
        if cancel is not None:
            cancel.set()
        self._emit("（正在中断当前回合：到下一个安全边界停下）", error=True)
        return "turn"

    def shutdown(self) -> None:
        """退出／会话切换：停止调度，等执行线程真的退出。"""
        if self.busy:
            self.pause("会话结束，Goal 已暂停。", wait=True)
        elif self.goal.status == "active":
            # 调度器已经退出但目标还停在 active：别把它留给下一次恢复当作“在跑”。
            self.goal.pause("会话结束，Goal 已暂停。")
            self._notify()

    # ------------------------------------------------------------------
    # 普通任务：和 Goal 共用“一次只有一个根回合”的约束
    # ------------------------------------------------------------------

    def submit(self, task: str) -> Any:
        """跑一条普通任务。忙的时候抛 GoalError，由界面告诉用户先停。"""
        with self._lock:
            if self._active:
                raise GoalError("当前还有执行没结束：等这一轮跑完，或用 /goal pause 暂停。")
            self._active = True
            self._idle.clear()
            cancel = threading.Event()
            self._cancel = cancel
        self._notify()
        if not self._background:
            try:
                return self._run_normal(task, cancel)
            finally:
                self._finish_active()
        thread = threading.Thread(
            target=self._normal_thread, args=(task, cancel), name="carrycode-turn", daemon=True
        )
        with self._lock:
            self._thread = thread
        try:
            thread.start()
        except BaseException:
            self._finish_active()
            raise
        return None

    # ------------------------------------------------------------------
    # 内部：启动、循环、收尾
    # ------------------------------------------------------------------

    def _launch(self, task: str, internal: str | None) -> None:
        with self._lock:
            if self._active:
                raise GoalError("当前还有执行没结束：不能同时开第二个回合。")
            self._active = True
            self._idle.clear()
            self._goal_running = True
            self._pausing = False
            cancel = threading.Event()
            self._cancel = cancel
        self._notify()
        if not self._background:
            self._goal_guarded(task, internal, cancel)
            return
        thread = threading.Thread(
            target=self._goal_guarded,
            args=(task, internal, cancel),
            name="carrycode-goal",
            daemon=True,
        )
        with self._lock:
            self._thread = thread
        try:
            thread.start()
        except BaseException:
            if self.goal.status == "active":
                self.goal.pause("启动执行失败。")
            self._finish_active()
            raise

    def _goal_guarded(self, task: str, internal: str | None, cancel: threading.Event) -> None:
        """跑完整个 Goal 循环，并保证任何出口都不会留下一个 active 的僵尸目标。

        模型请求、工具执行或会话保存抛出的未处理错误在这里收成 paused，原因写进
        状态；后台线程里的意外也不会只留一条 traceback 就消失。
        """
        try:
            self._goal_loop(task, internal, cancel)
        except KeyboardInterrupt:
            reason = "用户中断。"
            self.goal.pause(reason)
            self._emit(f"✗ Goal 已暂停：{reason}", error=True)
        except Exception as error:
            reason = f"自动执行出错：{type(error).__name__}: {error}"
            self.goal.pause(reason)
            self._emit(f"✗ Goal 已暂停：{reason}", error=True)
        finally:
            if self.goal.status == "active":
                self.goal.pause("自动执行已异常结束。")
            self._finish_active()

    def _goal_loop(self, task: str, internal: str | None, cancel: threading.Event) -> None:
        """一轮接一轮地跑，直到 Goal 不再是 active 或者收到停止信号。

        单轮步数上限不是 Goal 的终点：这一轮收尾后换一条“接着做”的续跑消息再开
        一轮。只有 failed、取消、空转和显式的完成/阻塞才结束循环。
        """
        empty_turns = 0
        while True:
            exhausted_turn = False
            if cancel.is_set() or self.goal.status != "active":
                break
            result = self._run_turn(
                self.messages,
                task,
                self.session,
                internal=internal,
                goal_mode=True,
                cancel=cancel,
            )
            with self._lock:
                self._last = result
            status = self.goal.status

            # 完成／阻塞是模型显式报的，优先级最高：暂停请求晚到也不能把完成改回去。
            if status == "completed":
                self._announce("● Goal 已完成：" + _completion_text(self.goal))
                break
            if status == "blocked":
                self._announce("● Goal 已阻塞：" + (self.goal.snapshot() or {}).get("stop_reason", ""))
                break
            if status == "paused":
                break
            if getattr(result, "kind", "") == "cancelled":
                # 取消信号可能来自 Ctrl+C：状态还没改的话在这里补上。
                self.goal.pause(self._pause_reason or "已请求停止。")
                break
            if getattr(result, "kind", "") == "failed":
                reason = _stop_reason(result)
                self.goal.pause(reason)
                self._announce(f"● Goal 已暂停：{reason}", error=True)
                break
            if getattr(result, "kind", "") == "exhausted":
                # 12 步上限只是一轮的边界。已经做的工作都在计划和历史里，换一条
                # 续跑消息接着开下一轮；不要把它误当成 Goal 失败。
                exhausted_turn = True
                self._announce("（到单轮步数上限，这一轮收在这里，Goal 继续下一轮）")
            elif getattr(result, "kind", "") != "final":
                reason = _stop_reason(result) or "这一轮没有正常结束。"
                self.goal.pause(reason)
                self._announce(f"● Goal 已暂停：{reason}", error=True)
                break

            if internal is not None and getattr(result, "tool_calls", 0) == 0:
                empty_turns += 1
            else:
                empty_turns = 0
            if empty_turns >= EMPTY_TURN_LIMIT:
                reason = f"连续 {EMPTY_TURN_LIMIT} 个自动续跑回合没有调用工具，已暂停。"
                self.goal.pause(reason)
                self._announce(f"● Goal 已暂停：{reason}", error=True)
                break

            task = EXHAUSTED_CONTINUATION if exhausted_turn else CONTINUATION
            internal = "goal"

        # 循环正常退出时状态还停在 active 的，只可能是取消或外部改动：收成 paused。
        if self.goal.status == "active":
            self.goal.pause(self._pause_reason or "自动执行已停止。")
        self._notify()

    def _normal_thread(self, task: str, cancel: threading.Event) -> None:
        try:
            self._run_normal(task, cancel)
        finally:
            self._finish_active()

    def _run_normal(self, task: str, cancel: threading.Event) -> Any:
        try:
            result = self._run_turn(
                self.messages,
                task,
                self.session,
                internal=None,
                goal_mode=False,
                cancel=cancel,
            )
            with self._lock:
                self._last = result
            if getattr(result, "kind", "") == "cancelled":
                self._emit("（已中断这一轮：已经执行的部分留在会话里）", error=True)
            return result
        except RuntimeError as error:
            self._emit(f"✗ {error}", error=True)
            return None
        except Exception as error:  # 后台线程里的意外也要让人看到
            self._emit(f"✗ {type(error).__name__}: {error}", error=True)
            return None

    def _finish_active(self) -> None:
        with self._lock:
            self._active = False
            self._goal_running = False
            self._pausing = False
            self._cancel = None
            self._thread = None
            self._idle.set()
        self._notify()

    def wait_idle(self, timeout: float | None = None) -> bool:
        """等执行线程退出。返回是否真的空闲了。

        后台模式 join 线程；同步模式没有线程可 join，就等 _finish_active 置位的事件。
        从执行线程自己调用时直接返回 False——自己等自己会死锁。
        """
        with self._lock:
            thread = self._thread
            idle = self._idle
        if thread is None:
            return idle.wait(timeout)
        if thread is threading.current_thread():
            return False
        thread.join(timeout)
        return not thread.is_alive() and idle.is_set()

    # ------------------------------------------------------------------
    # 小零碎
    # ------------------------------------------------------------------

    def _announce(self, text: str, *, error: bool = False) -> None:
        self._emit(text, error=error)

    def _emit(self, text: str, *, error: bool = False) -> None:
        if self._emit_event is None:
            return
        try:
            self._emit_event(text)
        except Exception:
            pass

    def _notify(self) -> None:
        if self._on_change is None:
            return
        try:
            self._on_change()
        except Exception:
            pass


def _completion_text(goal: GoalManager) -> str:
    snapshot = goal.snapshot() or {}
    completion = snapshot.get("completion") or {}
    summary = str(completion.get("summary") or "").strip()
    return summary or "（没有完成摘要）"


def _stop_reason(result: Any) -> str:
    problem = str(getattr(result, "problem", "") or "").strip()
    kind = str(getattr(result, "kind", "") or "")
    if problem:
        return problem
    if kind == "exhausted":
        return "单轮用满步数上限。"
    if kind == "cancelled":
        return "执行被停止。"
    return "这一轮失败，自动执行已停止。"


def status_text(goal: GoalManager) -> str:
    """给人看的一行状态：没有 Goal 时返回空字符串。"""
    snapshot = goal.snapshot()
    if snapshot is None:
        return ""
    return STATUS_LABELS.get(snapshot["status"], snapshot["status"])
