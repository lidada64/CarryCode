"""计划快照：渲染、识别，以及判断这一份请求之前要不要补一份。

计划不进 system（system 只有稳定规则，见 prompt.py）。计划每一步都可能变，放进
system 会让同一回合里每份请求的开头都不一样。现在走消息：

    update_plan 的工具结果直接带回完整快照；
    工具之外的变化（压缩把快照压掉、恢复、回退、界面改动）由会话层在请求之前补齐。

两条规矩：

1. 判断「当前计划在上下文里是不是最新的」，看有效历史里最后一份快照，不看进程内
   「曾经发过」的标记：压缩换掉历史、中断后从文件重建，都会让那种标记失真。
2. 只追加，不改写已经发出去的内容。空计划只有在需要覆盖旧计划时才追加清空标记；
   本来就没有计划、上下文里也没有旧快照时，不占一行位置。

快照里带着稳定 ID、标题、状态和「以此最新快照为准」的标记。标记是给模型看的，
也是这里认快照的唯一依据：普通对话里不会自然出现这句话。
"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from .plan import PlanManager, format_plan

# 标记和标题：工具结果与会话层追加用同一份文字，认的时候也只认它。
SNAPSHOT_MARKER = "以此最新快照为准"
SNAPSHOT_HEADER = f"当前计划（{SNAPSHOT_MARKER}）："
CLEARED = f"当前计划已清空（{SNAPSHOT_MARKER}）。"


def render(todos: Sequence[dict[str, str]]) -> str:
    """当前计划的完整快照：稳定 ID、标题、状态、进度。空计划给清空标记。"""
    if not todos:
        return CLEARED
    return f"{SNAPSHOT_HEADER}\n{format_plan(list(todos))}"


def render_result(todos: Sequence[dict[str, str]], changed: bool) -> str:
    """update_plan 的工具结果。

    成功且真的改了：整份快照就是这条结果，不再往历史里另加一份。
    提交的和现状一样：明说没有变化，不伪造一次状态变化，也不产生第二份快照。
    清空：给清空标记，旧计划靠它作废。
    """
    if not todos:
        return CLEARED
    if not changed:
        done = sum(1 for todo in todos if todo.get("status") == "completed")
        return f"计划没有变化（{done}/{len(todos)} 已完成）。"
    return render(todos)


def latest(messages: Iterable[dict[str, Any]]) -> str | None:
    """有效历史里最后一份计划快照的正文；没有就返回 None。

    快照可能出现在两处：会话层追加的 user 文本块，或者 update_plan 的
    tool_result（它的 content 是一整段字符串）。两种都算。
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


def pending_snapshot(messages: Sequence[dict[str, Any]], plan: PlanManager) -> str | None:
    """这一份请求之前要不要补一份快照；要补就返回正文，否则 None。

    在每次请求之前调用（agent_loop 的 before_step），所以永远落在一批完整的
    tool_result 之后，不会插进 tool_use 和结果中间。
    """
    current = render(plan.snapshot())
    seen = latest(messages)
    if seen == current:
        return None
    if plan.is_empty and seen is None:
        return None
    return current


def is_snapshot(text: str) -> bool:
    """这一整段文字是不是一份计划快照。

    只认「整段就是快照」的 text 块：压缩摘要里顺带引用了快照的片段不算，
    否则恢复投影会把整段摘要当成内部上下文从对话视图里丢掉。
    """
    body = _snapshot_in(text)
    return body is not None and body == text.strip()


def _snapshot_in(text: str) -> str | None:
    """从一段文字里认出快照，返回从标题（或清空标记）开始的正文。

    工具结果可能在快照前面加一句话，所以从最后出现的位置切；只有完整的标题或
    清空标记才算，普通对话里提到「计划」不会被误认。
    """
    if not isinstance(text, str):
        return None
    index = text.rfind(SNAPSHOT_HEADER)
    if index >= 0:
        return text[index:].strip()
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
