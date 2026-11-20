"""跨回合的目标状态：用户定目标，模型只能规划、报告阻塞和报告完成。

分工（和计划一样，三个组件各管一件事）：

    goal.py            存、校验、状态转换：GoalManager
    goal_context.py    给模型看的快照、给终端看的状态行、可见性判断
    tools/get_goal.py  读当前 Goal 和计划
    tools/update_goal.py  设置完成标准、报告阻塞、报告完成

几条规矩：

    - 目标原文由用户给出，模型不能改写，也不能自己把 paused / blocked 恢复成
      active。恢复只有 /goal resume 这一条路。
    - 创建之后必须先调用 update_plan 提交一份非空计划，再设置完成标准。创建时
      已经存在的计划不算：GoalManager 记下创建那一刻的计划指纹，只有之后真的
      变了（PlanManager 的订阅回调）才算“已规划”。
    - completed 的结构校验：计划非空、所有 Todo 都 completed、完成标准非空、
      needs_replan 为假，并且每条标准按顺序对应一条非空检查说明。第一版只验证
      结构，不自动核对检查说明里的证据。
    - blocked 必须给原因。暂停只把 active 变成 paused；已经 completed 的目标不会
      被暂停改回去（暂停只阻止后续工作）。

只在进程内保存：重启、恢复会话都不恢复 Goal（会话记录里只有它留下的对话和历史）。
"""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Callable

from .plan import PlanManager

STATUSES = ("active", "paused", "blocked", "completed")
STATUS_LABELS = {
    "active": "进行中",
    "paused": "已暂停",
    "blocked": "已阻塞",
    "completed": "已完成",
}

# 目标原文和标准都会进上下文，不设上限等于让一条命令挤掉整段对话。
MAX_DESCRIPTION_CHARS = 2_000
MAX_CRITERIA = 20
MAX_CRITERION_CHARS = 500
MAX_CHECK_CHARS = 2_000
MAX_REASON_CHARS = 2_000

# 计划指纹：只认这三个字段。update_plan 提交一份和现状相同的清单时 PlanManager
# 也会通知，这里靠指纹把“没变”过滤掉，不伪造一次“已规划”。
PlanFingerprint = tuple[tuple[str, str, str], ...]


class GoalError(ValueError):
    """Goal 状态或参数不合法。消息直接给模型／用户看，要说清哪里不对、怎么改。"""


@dataclass
class Goal:
    """一条目标。字段只在 GoalManager 的锁里改。"""

    id: str
    description: str
    completion_criteria: list[str] = field(default_factory=list)
    status: str = "active"
    needs_replan: bool = True
    plan_ready: bool = False
    stop_reason: str = ""
    summary: str = ""
    checks: list[str] = field(default_factory=list)
    checked_at: str = ""
    created_at: str = ""
    updated_at: str = ""

    def snapshot(self) -> dict[str, Any]:
        """给模型／界面看的副本。checks 只在完成之后才有意义，也一并带上。"""
        completion = None
        if self.status == "completed":
            completion = {
                "summary": self.summary,
                "checks": list(self.checks),
                "checked_at": self.checked_at,
            }
        return {
            "id": self.id,
            "description": self.description,
            "status": self.status,
            "completion_criteria": list(self.completion_criteria),
            "needs_replan": self.needs_replan,
            "plan_ready": self.plan_ready,
            "stop_reason": self.stop_reason,
            "completion": completion,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }


class GoalManager:
    """这一场会话唯一的目标状态。改它只有 create / update / pause / resume / clear。"""

    def __init__(self, plan: PlanManager) -> None:
        self.plan = plan
        self._goal: Goal | None = None
        self._plan_seen: PlanFingerprint = ()
        self._listeners: list[Callable[[], None]] = []
        self._lock = threading.RLock()
        self._unsubscribe = plan.subscribe(self._plan_changed)

    # -- 读 ---------------------------------------------------------

    @property
    def status(self) -> str:
        with self._lock:
            return self._goal.status if self._goal is not None else ""

    @property
    def has_goal(self) -> bool:
        with self._lock:
            return self._goal is not None

    @property
    def goal(self) -> Goal | None:
        """当前目标的只读引用；要给外面改的数据一律走 snapshot()。"""
        with self._lock:
            return self._goal

    def snapshot(self) -> dict[str, Any] | None:
        with self._lock:
            return self._goal.snapshot() if self._goal is not None else None

    # -- 用户动作 ---------------------------------------------------

    def create(self, description: str) -> dict[str, Any]:
        """用户创建一条目标。已经有 Goal 时报错，由 /goal 命令先清除。"""
        text = _clean_text(description, "目标描述", MAX_DESCRIPTION_CHARS)
        with self._lock:
            if self._goal is not None:
                raise GoalError("已经有一个 Goal：先 /goal clear 再创建新的。")
            now = _now()
            self._goal = Goal(
                id=uuid.uuid4().hex[:8],
                description=text,
                created_at=now,
                updated_at=now,
            )
            # 创建这一刻的计划不算“已规划”：记下指纹，之后真的变了才算。
            self._plan_seen = _fingerprint(self.plan.snapshot())
            self._goal.plan_ready = False
            self._goal.needs_replan = True
            result = self._goal.snapshot()
        self._notify()
        return result

    def set_criteria(self, criteria: Any) -> dict[str, Any]:
        """模型提交完成标准。必须先有一份按现状更新过的非空计划。"""
        parsed = _parse_criteria(criteria)
        with self._lock:
            goal = self._require_active()
            if not goal.plan_ready or self.plan.is_empty:
                raise GoalError(
                    "还没有可用的计划：先调用 update_plan 提交一份非空计划，再设置完成标准。"
                )
            goal.completion_criteria = parsed
            goal.needs_replan = False
            goal.stop_reason = ""
            goal.updated_at = _now()
            result = goal.snapshot()
        self._notify()
        return result

    def report_blocked(self, reason: str) -> dict[str, Any]:
        """模型报告无法继续。必须给原因，让用户知道卡在哪。"""
        text = _clean_text(reason, "阻塞原因", MAX_REASON_CHARS)
        with self._lock:
            goal = self._require_active()
            goal.status = "blocked"
            goal.stop_reason = text
            goal.updated_at = _now()
            result = goal.snapshot()
        self._notify()
        return result

    def report_completed(self, summary: str, checks: Any) -> dict[str, Any]:
        """模型报告完成。结构校验全部通过才改状态；任何一条不对都不动现状。"""
        text = _clean_text(summary, "完成摘要", MAX_REASON_CHARS)
        parsed = _parse_checks(checks)
        with self._lock:
            goal = self._require_active()
            if goal.needs_replan or not goal.plan_ready:
                raise GoalError(
                    "计划还没准备好：先用 update_plan 提交非空计划，再设置完成标准。"
                )
            if not goal.completion_criteria:
                raise GoalError("还没有完成标准：先调用 update_goal set_criteria。")
            if self.plan.is_empty:
                raise GoalError("当前计划是空的：先提交一份包含全部剩余工作的计划。")
            unfinished = [
                todo.get("title") or todo.get("id") or "?"
                for todo in self.plan.snapshot()
                if todo.get("status") != "completed"
            ]
            if unfinished:
                raise GoalError(
                    "还有 Todo 没完成：" + "、".join(unfinished[:5]) + "。全部打勾之后再报告完成。"
                )
            if len(parsed) != len(goal.completion_criteria):
                raise GoalError(
                    f"检查说明要按顺序一条对一条标准：标准 {len(goal.completion_criteria)} 条，"
                    f"现在给了 {len(parsed)} 条。"
                )
            goal.status = "completed"
            goal.stop_reason = ""
            goal.summary = text
            goal.checks = parsed
            goal.checked_at = _now()
            goal.updated_at = goal.checked_at
            result = goal.snapshot()
        self._notify()
        return result

    def pause(self, reason: str = "用户请求暂停。") -> bool:
        """把 active 改成 paused；已经 completed 的保持完成，返回是否改了状态。

        执行失败、用户暂停、会话切换都走这里。completed 不能被“暂停”降级：
        那会让已经做完的目标又变成没做完。
        """
        text = str(reason or "").strip() or "用户请求暂停。"
        text = text[:MAX_REASON_CHARS]
        with self._lock:
            goal = self._goal
            if goal is None or goal.status == "completed":
                return False
            if goal.status == "paused" and goal.stop_reason == text:
                return False
            goal.status = "paused"
            goal.stop_reason = text[:MAX_REASON_CHARS]
            goal.updated_at = _now()
            changed = True
        self._notify()
        return changed

    def resume(self) -> dict[str, Any]:
        """用户恢复 paused / blocked 的目标。只有 /goal resume 走这条路。"""
        with self._lock:
            if self._goal is None:
                raise GoalError("没有 Goal：先 /goal <描述> 创建一个。")
            goal = self._goal
            if goal.status == "completed":
                raise GoalError("这个 Goal 已经完成：/goal clear 之后才能开始新的。")
            if goal.status == "active":
                raise GoalError("这个 Goal 正在执行，不需要恢复。")
            goal.status = "active"
            goal.stop_reason = ""
            if goal.plan_ready and self.plan.is_empty:
                # 计划在执行之外被清掉了：恢复后先重新规划，不能直接接着做。
                goal.plan_ready = False
                goal.needs_replan = True
            goal.updated_at = _now()
            result = goal.snapshot()
        self._notify()
        return result

    def clear(self) -> None:
        """清除目标。计划和工作区改动都不动，由调用方决定是否重置计划。"""
        with self._lock:
            if self._goal is None:
                return
            self._goal = None
            self._plan_seen = ()
        self._notify()

    # -- 订阅 -------------------------------------------------------

    def subscribe(self, listener: Callable[[], None]) -> Callable[[], None]:
        """状态一变就回调，终端靠它刷新常驻 Goal 栏。"""
        self._listeners.append(listener)

        def unsubscribe() -> None:
            if listener in self._listeners:
                self._listeners.remove(listener)

        return unsubscribe

    def dispose(self) -> None:
        """摘掉 PlanManager 的订阅。换会话／退出时用。"""
        self._unsubscribe()
        self._listeners.clear()

    # -- 内部 -------------------------------------------------------

    def _plan_changed(self) -> None:
        """PlanManager 的通知：只认真的变了的计划，并区分当前状态处理。

        - active：计划继续演进是正常的，只更新 plan_ready；计划被清空就要重新规划。
        - paused / blocked：计划变了，恢复后必须先重新审视计划和标准。
        - completed：目标已经结束，计划再怎么变都不把状态改回来。
        """
        with self._lock:
            goal = self._goal
            if goal is None:
                return
            current = _fingerprint(self.plan.snapshot())
            if current == self._plan_seen:
                return
            self._plan_seen = current
            goal.plan_ready = bool(current)
            if goal.status == "completed":
                goal.updated_at = _now()
                changed = True
            elif not current:
                goal.needs_replan = True
                if goal.status in ("paused", "blocked"):
                    goal.stop_reason = "计划被清空：恢复后先重新规划。"
                goal.updated_at = _now()
                changed = True
            elif goal.status in ("paused", "blocked"):
                goal.needs_replan = True
                goal.stop_reason = "计划已改变：恢复后重新审视计划与完成标准。"
                goal.updated_at = _now()
                changed = True
            else:
                goal.updated_at = _now()
                changed = True
        if changed:
            self._notify()

    def _require_active(self) -> Goal:
        if self._goal is None:
            raise GoalError("没有 Goal：先 /goal <描述> 创建一个。")
        if self._goal.status != "active":
            label = STATUS_LABELS.get(self._goal.status, self._goal.status)
            raise GoalError(f"Goal 现在是{label}，只有恢复执行之后才能更新。")
        return self._goal

    def _notify(self) -> None:
        for listener in list(self._listeners):
            try:
                listener()
            except Exception:
                # 界面刷新失败不能反过来影响状态机
                pass


# ---------------------------------------------------------------------------
# 校验与指纹：只在这里认识“什么算合法的目标”
# ---------------------------------------------------------------------------


def _clean_text(raw: Any, label: str, limit: int) -> str:
    if not isinstance(raw, str) or not raw.strip():
        raise GoalError(f"缺少{label}：写一段非空文字。")
    text = raw.strip()
    if len(text) > limit:
        raise GoalError(f"{label}最多 {limit} 字符，现在 {len(text)} 字符：压缩一下再说。")
    return text


def _parse_criteria(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise GoalError('criteria 必须是数组，例如 ["测试通过", "文档更新"]')
    if not raw:
        raise GoalError("完成标准不能为空：至少一条可检查的标准。")
    if len(raw) > MAX_CRITERIA:
        raise GoalError(f"完成标准最多 {MAX_CRITERIA} 条，现在有 {len(raw)} 条：合并几条。")
    parsed: list[str] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, str) or not item.strip():
            raise GoalError(f"第 {index} 条完成标准不是非空字符串。")
        text = item.strip()
        if len(text) > MAX_CRITERION_CHARS:
            raise GoalError(
                f"第 {index} 条完成标准超过 {MAX_CRITERION_CHARS} 字符：写短一点。"
            )
        parsed.append(text)
    return parsed


def _parse_checks(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise GoalError("checks 必须是数组：每条标准按顺序给一条检查说明。")
    parsed: list[str] = []
    for index, item in enumerate(raw, start=1):
        if not isinstance(item, str) or not item.strip():
            raise GoalError(f"第 {index} 条检查说明为空：写清实际检查到了什么。")
        text = item.strip()
        if len(text) > MAX_CHECK_CHARS:
            raise GoalError(
                f"第 {index} 条检查说明超过 {MAX_CHECK_CHARS} 字符：只写必要的结果。"
            )
        parsed.append(text)
    return parsed


def _fingerprint(todos: list[dict[str, str]]) -> PlanFingerprint:
    return tuple(
        (str(todo.get("id") or ""), str(todo.get("title") or ""), str(todo.get("status") or ""))
        for todo in todos
    )


def _now() -> str:
    return datetime.now().astimezone().isoformat(timespec="seconds")
