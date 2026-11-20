"""update_goal 工具：模型设置完成标准、报告阻塞或报告完成。

目标原文和状态恢复不在这里：模型不能改目标，也不能把 paused / blocked 改回
active——恢复只有用户执行 /goal resume 这一条路。

和 update_plan 一样，工具只做三件事：接参、交给 GoalManager、把结果变成字符串。
校验一条都不在这里（属于 goal.py）；结果格式不在这里（属于 goal_context.py）。
"""

from __future__ import annotations

from typing import Any

from . import goal_bind

NAME = "update_goal"

# 只改会话内存里的 Goal 状态：不写文件、不跑命令，不该为它弹审批。
RISK = "read"

ACTIONS = ("set_criteria", "blocked", "completed")

SCHEMA = {
    "description": (
        "更新当前 Goal 的状态，只在 Goal 回合可用。三种动作："
        "set_criteria 提交完成标准（必须先调用 update_plan 提交一份非空计划）；"
        "blocked 报告无法继续（必须写清原因，让用户知道卡在哪）；"
        "completed 报告完成（所有 Todo 必须已完成，并给摘要和每条标准按顺序对应的"
        "非空检查说明）。不能创建 Goal、不能改目标原文、不能暂停或恢复 Goal。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": list(ACTIONS),
                "description": "要做哪件事；三种动作的其它参数见下面",
            },
            "criteria": {
                "type": "array",
                "description": "set_criteria：完成标准，至少一条，按可检查的顺序写",
                "items": {"type": "string"},
            },
            "reason": {
                "type": "string",
                "description": "blocked：为什么做不下去、需要用户提供什么",
            },
            "summary": {
                "type": "string",
                "description": "completed：一句话总结完成了什么",
            },
            "checks": {
                "type": "array",
                "description": "completed：按完成标准的顺序，每条给一条实际检查说明",
                "items": {"type": "string"},
            },
        },
        "required": ["action"],
    },
}


def run(args: dict[str, Any]) -> tuple[str, bool]:
    manager, _render_get, render_update = goal_bind.current()
    if manager is None or render_update is None:
        return goal_bind.NOT_BOUND, True

    action = args.get("action")
    if action not in ACTIONS:
        allowed = "、".join(ACTIONS)
        return f"action 不认识：{action!r}（允许：{allowed}）", True

    try:
        if action == "set_criteria":
            manager.set_criteria(args.get("criteria"))
        elif action == "blocked":
            manager.report_blocked(args.get("reason"))
        else:
            manager.report_completed(args.get("summary"), args.get("checks"))
    except ValueError as error:  # GoalError 是 ValueError 子类
        return str(error), True
    return render_update(manager, action), False
