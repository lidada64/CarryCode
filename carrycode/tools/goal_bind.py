"""get_goal / update_goal 两个 Goal 工具共用的接线。

和 update_plan、四个子 agent 管理工具走同一条路：工具层不许往上 import，所以
会话启动时 `bind(manager, render_get, render_update)` 把 GoalManager 和两段呈现
一起接进来，换会话重新 bind。

这里只存引用、给一句统一的报错。参数校验和状态转换全在 goal.py，
结果长什么样全在 goal_context.py。
"""

from __future__ import annotations

from typing import Any, Callable

# 没接上管理器时给模型的话：说清是内部状态，不鼓励它换条路乱试
NOT_BOUND = "Goal 状态还没接上（内部错误）：这一轮不要读取或修改 Goal，直接做任务。"

_manager: Any = None
_render_get: Callable[[Any], str] | None = None
_render_update: Callable[[Any, str], str] | None = None


def bind(
    manager: Any,
    render_get: Callable[[Any], str] | None = None,
    render_update: Callable[[Any, str], str] | None = None,
) -> None:
    """接上这一场会话的 GoalManager 与结果渲染器；传 None 表示先不接。"""
    global _manager, _render_get, _render_update
    if manager is None:
        _manager = None
        _render_get = None
        _render_update = None
        return
    if render_get is None or render_update is None:
        raise TypeError("bind(manager) 还需要两个结果渲染器：bind(manager, render_get, render_update)")
    _manager = manager
    _render_get = render_get
    _render_update = render_update


def current() -> tuple[Any, Callable[[Any], str] | None, Callable[[Any, str], str] | None]:
    return _manager, _render_get, _render_update
