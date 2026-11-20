"""get_goal 工具：读当前 Goal 和共享计划。

只在 Goal 回合对主 agent 开放（schema 和 dispatch 两处都限制，见 tools/__init__.py）。
读本身不改任何状态，所以写 read：不弹审批，只读模式也能用。
"""

from __future__ import annotations

from typing import Any

from . import goal_bind

NAME = "get_goal"

# 只读内存里的 Goal 和计划，不碰文件、不执行命令。
RISK = "read"

SCHEMA = {
    "description": (
        "读取当前 Goal 和它的共享计划：目标原文、状态、完成标准、是否需要重新规划，"
        "以及最新计划。只在 Goal 回合可用。不确定当前状态时先读一次，不要凭记忆推断。"
    ),
    "input_schema": {"type": "object", "properties": {}},
}


def run(args: dict[str, Any]) -> tuple[str, bool]:
    manager, render_get, _render_update = goal_bind.current()
    if manager is None or render_get is None:
        return goal_bind.NOT_BOUND, True
    return render_get(manager), False
