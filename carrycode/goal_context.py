"""Goal 的呈现：给模型看的快照、给终端看的状态行、以及“上下文里有没有最新快照”。

分工和 plan_context.py 一样：

    goal.py            状态和校验
    goal_context.py    快照长什么样、认哪种文字是快照、下一次请求前要不要补
    tools/update_goal.py 模型改状态的入口，结果也用这里的渲染

为什么走消息而不是 system：Goal 的状态和计划每一步都可能变，放进 system 会让同一
回合的每份请求开头都不一样。这里只做两件事——

1. 快照是一整行文本，开头是固定标记，后面是 JSON。会出现在两个地方：
   update_goal / get_goal 的工具结果，或者会话层在请求之前追加的用户文本块。
2. 判断“最新快照在不在”只看有效历史里最后一份快照，不看进程内“曾经发过”的标记：
   压缩换掉历史、恢复、回退都会让那种标记失真。

快照是单行的原因：工具结果里可能同时有 Goal 快照和计划快照（get_goal 两个都返回），
单行让“从标记到行尾”就是完整的一份，不会把后面的计划文字算进来。
"""

from __future__ import annotations

import json
import unicodedata
from typing import Any, Iterable, Sequence

from .goal import STATUS_LABELS, GoalManager
from .plan import format_plan
from .plan_context import render as render_plan

# 标记和标题：工具结果与会话层追加用同一份文字，认的时候也只认它。
SNAPSHOT_MARKER = "以此最新快照为准"
SNAPSHOT_HEADER = f"当前 Goal（{SNAPSHOT_MARKER}）："
CLEARED = f"当前没有 Goal（{SNAPSHOT_MARKER}）。"


# ---------------------------------------------------------------------------
# 给模型看的快照
# ---------------------------------------------------------------------------


def render(snapshot: dict[str, Any] | None) -> str:
    """当前 Goal 的完整快照。没有 Goal 时给清除标记，用来作废旧快照。"""
    if snapshot is None:
        return CLEARED
    payload = {
        "id": snapshot.get("id", ""),
        "description": snapshot.get("description", ""),
        "status": snapshot.get("status", ""),
        "completion_criteria": list(snapshot.get("completion_criteria") or []),
        "needs_replan": bool(snapshot.get("needs_replan")),
        "plan_ready": bool(snapshot.get("plan_ready")),
        "stop_reason": snapshot.get("stop_reason") or "",
        "completion": snapshot.get("completion"),
    }
    return f"{SNAPSHOT_HEADER}{json.dumps(payload, ensure_ascii=False, separators=(',', ':'))}"


def render_get_result(manager: GoalManager) -> str:
    """get_goal 的结果：Goal 快照 + 计划快照。

    两份快照各带自己的标记，会话层分别认；没有 Goal 时也明确说没有，而不是空结果。
    """
    goal = manager.snapshot()
    parts = [render(goal)]
    if goal is not None:
        parts.append(render_plan(manager.plan.snapshot()))
    return "\n\n".join(parts)


def render_update_result(manager: GoalManager, action: str) -> str:
    """update_goal 成功之后的结果：一句确认 + 最新快照。

    快照放在最后：工具结果以它为准，会话层认的也是最后一份。
    """
    snapshot = manager.snapshot()
    label = {
        "set_criteria": "完成标准已更新",
        "blocked": "已报告阻塞",
        "completed": "已报告完成",
    }.get(action, "已更新")
    if snapshot is None:
        return f"Goal {label}，但当前没有 Goal 状态可读（内部错误）。"
    return f"Goal {label}。\n{render(snapshot)}"


def latest(messages: Iterable[dict[str, Any]]) -> str | None:
    """有效历史里最后一份 Goal 快照；没有就返回 None。

    快照可能出现在两处：会话层追加的 user 文本块，或者工具结果的字符串。
    两种都认，取最后出现的那一份。
    """
    for message in reversed(list(messages)):
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in reversed(content):
            found = _snapshot_in(_block_text(block))
            if found is not None:
                return found
    return None


def pending_snapshot(messages: Sequence[dict[str, Any]], manager: GoalManager) -> str | None:
    """这一份请求之前要不要补一份 Goal 快照；要补就返回正文。

    调用点在每次请求之前（agent_loop 的 before_step），落在一批完整 tool_result
    之后，不会拆开 tool_use 和结果。没有 Goal、上下文里也没有旧快照时什么都不加；
    Goal 被清除了、而历史里还留着旧快照时补一份清除标记。
    """
    snapshot = manager.snapshot()
    seen = latest(messages)
    current = render(snapshot)
    if seen == current:
        return None
    if snapshot is None and seen is None:
        return None
    return current


def is_snapshot(text: str) -> bool:
    """这一整段文字是不是一份 Goal 快照（含“没有 Goal”的清除标记）。

    只认“整段就是快照”：压缩摘要里引用了快照的片段不算，否则恢复投影会把整段
    摘要当成内部上下文从对话视图里丢掉。
    """
    body = _snapshot_in(text)
    return body is not None and body == text.strip()


def _snapshot_in(text: str) -> str | None:
    """从一段文字里认出快照，返回从标题（或清除标记）开始到行尾的那一行。

    标题后面必须是合法 JSON：用户或模型在普通对话里引用这句话时，不能把
    一整段无关文字认成当前状态。
    """
    if not isinstance(text, str):
        return None
    index = text.rfind(SNAPSHOT_HEADER)
    if index >= 0:
        line = text[index:].split("\n", 1)[0].strip()
        body = line[len(SNAPSHOT_HEADER):]
        try:
            json.loads(body)
        except (TypeError, ValueError):
            return None
        return line
    if CLEARED in text:
        return CLEARED
    return None


def _block_text(block: Any) -> str:
    """text 块取 text，tool_result 块取 content 字符串；其它块不算。"""
    if not isinstance(block, dict):
        return ""
    if block.get("type") == "text" and isinstance(block.get("text"), str):
        return block["text"]
    if block.get("type") == "tool_result" and isinstance(block.get("content"), str):
        return block["content"]
    return ""


# ---------------------------------------------------------------------------
# 给人看的：/goal 的完整状态、终端底部的常驻栏
# ---------------------------------------------------------------------------


def format_goal(manager: GoalManager, *, running: bool = False, pausing: bool = False) -> str:
    """/goal 的只读视图：目标、标准、状态、原因和计划。"""
    snapshot = manager.snapshot()
    if snapshot is None:
        return "当前没有 Goal。用 /goal <描述> 创建一个。"

    if pausing:
        state = "正在暂停"
    elif running and snapshot["status"] == "active":
        state = "进行中（正在执行）"
    else:
        state = STATUS_LABELS.get(snapshot["status"], snapshot["status"])

    lines = [f"Goal：{state}", f"目标：{snapshot['description']}"]
    criteria = snapshot.get("completion_criteria") or []
    if criteria:
        lines.append(f"完成标准（{len(criteria)} 条）：")
        lines.extend(f"  {index}. {item}" for index, item in enumerate(criteria, start=1))
    else:
        lines.append("完成标准：还没有设置")
    if snapshot.get("needs_replan"):
        lines.append("规划：还需要重新规划（先 update_plan，再 update_goal set_criteria）")
    elif not snapshot.get("plan_ready"):
        lines.append("规划：还没有在创建 Goal 之后更新过计划")
    else:
        lines.append("规划：已就绪")
    if snapshot.get("stop_reason"):
        lines.append(f"原因：{snapshot['stop_reason']}")
    completion = snapshot.get("completion")
    if isinstance(completion, dict):
        lines.append(f"完成摘要：{completion.get('summary') or '（没有摘要）'}")
        checks = completion.get("checks") or []
        if checks:
            lines.append("逐条检查：")
            lines.extend(f"  {index}. {item}" for index, item in enumerate(checks, start=1))
        if completion.get("checked_at"):
            lines.append(f"完成时间：{completion['checked_at']}")
    lines.append("")
    lines.append("当前计划：")
    lines.append(format_plan(manager.plan.snapshot()))
    return "\n".join(lines)


def footer_lines(
    manager: GoalManager,
    *,
    running: bool = False,
    pausing: bool = False,
    width: int = 80,
) -> list[str]:
    """终端底部的常驻 Goal 栏：状态和目标分行，跟着终端宽度截断。

    没有 Goal 时返回空列表（栏位整体消失）。先显示状态和进度，再显示目标；
    暂停／阻塞／完成等情况下附上原因或摘要。
    """
    snapshot = manager.snapshot()
    if snapshot is None:
        return []

    if pausing:
        state = "正在暂停"
    elif running and snapshot["status"] == "active":
        state = "执行中"
    else:
        state = STATUS_LABELS.get(snapshot["status"], snapshot["status"])

    todos = manager.plan.snapshot()
    done = sum(1 for todo in todos if todo.get("status") == "completed")
    progress = f"{done}/{len(todos)} 完成" if todos else "无计划"
    description = _one_line(str(snapshot.get("description") or ""))
    # 留一列，避免在部分终端刚好写满一行时发生自动换行。
    available = max(1, width - 1)
    head = f"◆ Goal  {state}  {progress}"
    lines = [_clip_display(head, available), _clip_display(f"  {description}", available)]

    detail = ""
    if snapshot["status"] == "completed":
        completion = snapshot.get("completion") or {}
        detail = str(completion.get("summary") or "")
    elif snapshot.get("stop_reason"):
        detail = str(snapshot["stop_reason"])
    elif snapshot.get("needs_replan"):
        detail = "计划或标准需要重新确认（/goal 查看详情）"
    if detail:
        lines.append(_clip_display(f"  {_one_line(detail)}", available))
    return lines


def _one_line(text: str) -> str:
    return " ".join(str(text or "").split())


def _clip_display(text: str, width: int) -> str:
    """按终端显示宽度截断：中文算两列，超出加省略号。"""
    limit = max(1, int(width))
    if _display_width(text) <= limit:
        return text
    budget = max(0, limit - 1)
    result: list[str] = []
    used = 0
    for char in text:
        step = _char_width(char)
        if used + step > budget:
            break
        result.append(char)
        used += step
    return "".join(result) + "…"


def _display_width(text: str) -> int:
    return sum(_char_width(char) for char in text)


def _char_width(char: str) -> int:
    return 2 if unicodedata.east_asian_width(char) in ("W", "F") else 1
