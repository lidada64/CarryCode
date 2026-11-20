"""装配：决定装哪几个工具、按什么顺序。

这是唯一能改顺序的地方。顺序决定请求开头那段，
也就决定服务端记住的部分还能不能接着用——不要改成字母序，不要扫目录。

两份清单来自同一本册子：普通回合用 TOOL_SCHEMAS（不包含 goal_only 的工具），
Goal 回合用 GOAL_TOOL_SCHEMAS（完整清单）。两份都在加载时算一次，之后不再变。
"""

from __future__ import annotations

from . import (
    bash,
    close_agent,
    edit_file,
    get_goal,
    glob,
    grep,
    list_agents,
    load_skill,
    memory,
    read_file,
    spawn_agent,
    update_goal,
    update_plan,
    wait_agent,
    write_file,
)
from .agents import bind as bind_agents
from .goal_bind import bind as bind_goal
from .tool import TOOLS, build_schemas, dispatch, register

# 顺序 = 发给模型的顺序。新工具追加到末尾，不要插到中间。
# 四个管理工具只给主 agent：worker 的清单是 subagents.py 里单独裁的那三个只读工具
# 加一个按白名单加载的 load_skill。两个 Goal 工具也只给主 agent，而且只在 Goal 回合。
_MODULES = (
    bash,
    read_file,
    write_file,
    edit_file,
    glob,
    grep,
    update_plan,
    spawn_agent,
    list_agents,
    wait_agent,
    close_agent,
    load_skill,
    memory,
    get_goal,
    update_goal,
)

# 只在 Goal 回合开放的工具：普通清单里没有，dispatch 也要显式放行。
GOAL_TOOL_NAMES = ("get_goal", "update_goal")

for _module in _MODULES:
    register(
        _module.NAME,
        _module.SCHEMA,
        _module.run,
        # 四个可选声明，工具没写就用缺省值；缺省的 risk 是 write（要问）
        risk=getattr(_module, "RISK", "write"),
        paths=getattr(_module, "PATHS", ()),
        preview=getattr(_module, "preview", None),
        inspect=getattr(_module, "inspect", None),
        goal_only=_module.NAME in GOAL_TOOL_NAMES,
    )

TOOL_SCHEMAS = build_schemas()
GOAL_TOOL_SCHEMAS = build_schemas(include_goal=True)

__all__ = [
    "GOAL_TOOL_NAMES",
    "GOAL_TOOL_SCHEMAS",
    "TOOL_SCHEMAS",
    "TOOLS",
    "bind_agents",
    "bind_goal",
    "dispatch",
    "load_skill",
    "memory",
    "update_plan",
]
