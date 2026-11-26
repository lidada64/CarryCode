"""模型 → 工具 → 模型的循环，主 agent 和子 agent 共用。

循环只认外面传进来的几样东西，自己不认识计划、不认识子 agent，也不 print：

    request(messages, system, tools) -> 响应    发一次请求（model.py 的 Model.call）
    system(step) -> str                         每一步的 system（主 agent 传整轮一份快照）
    tools                                       这次请求开放的工具说明
    execute(tool_use 块) -> tool_result 块      执行一个工具（审批、白名单都在这一层）
    on_text(text, final)                        模型说了话（final 表示这是收尾的那句）
    on_tools_done()                             一批工具跑完了（只影响排版）
    before_step(messages)                       每次请求之前的最后一个动作（可选）

before_step 是给会话层补动态上下文用的：主 agent 在这里检查计划快照还在不在。
调用点在上一批工具结果全部追加进历史之后、下一个请求之前，所以不会插进一组
tool_use / tool_result 中间；要追加的内容和上一条同角色时，由会话层自己合并。

取消只在这一层检查「下一个请求／下一个工具之前」：已经在路上的同步请求收不回来，
那由 model.py 和 subagents.py 负责。

收尾时主 agent 可能已经说完一句话、而子 agent 的报告还没到；这时那句话先压着不发
（on_text 的 final 分支由 __main__ 决定压不压），等报告收齐再用 synthesize() 请求
一次综合。synthesize 不带工具：它的活是写结论，不是接着干活。

用满步数时还有一条收尾路：conclude() 也不带工具，只让模型把已经查到的东西说完；
它不经过这里的主循环，避免"上限之外又放开工具"。

记录（可选）：主循环把“模型说了什么、哪个工具开始执行、返回了什么”交给一个
record 对象。默认没有记录器，子 agent 也不会被传进来——它们的过程只在内存里。
记录器写盘失败会立刻抛异常，循环就停在那一刻：不能假装已经保存，也不能
接着执行后面的工具。异常由调用方负责收尾（见 __main__.run_turn）。
"""

from __future__ import annotations

import threading
from dataclasses import dataclass
from typing import Any, Callable, Protocol

from .model import Closed
from .session_history import append_message, text_message


class Recorder(Protocol):
    """主循环愿意写下来的三件事。真正的实现把每件事变成一行 JSONL。"""

    def message(self, message: dict[str, Any], *, internal: str | None = None) -> None: ...

    def tool_start(self, call: dict[str, Any]) -> None: ...

    def tool_result(self, result: dict[str, Any]) -> None: ...


@dataclass(frozen=True)
class Outcome:
    """一轮跑完的结构化结果。

    kind 决定调用方怎么接：
        final       模型给出普通 final，这一轮正常结束
        failed      这一轮没给出有效结果（空回复、max_tokens、收尾失败……）
        exhausted   撞到步数上限
        cancelled   在外层请求停止后，于安全的边界停下

    code 是旧的退出码口径（0 完成 / 1 没跑完），入口显式从它转换。
    tool_calls 只数真正开始执行的工具；拒绝、未执行、没开始的调用都不算。
    problem 是给人看的那句话，空字符串表示没有出问题。
    """

    kind: str = "final"
    code: int = 0
    final_text: str = ""
    stop_reason: str = ""
    problem: str = ""
    exhausted: bool = False  # 是不是撞到步数上限才停的
    steps: int = 0
    tool_calls: int = 0


KINDS = ("final", "failed", "exhausted", "cancelled")

# 取消时给“还没开始”的调用补的结果：它不是工具返回，历史里必须留着这条占位，
# 否则 assistant 的 tool_use 没有配对，下一份请求直接不合法。
CANCELLED_RESULT = "已请求停止：这次工具调用没有开始执行（用户暂停或中断了这一轮）。"


def _cancelled(steps: int, tool_calls: int, text: str = "") -> Outcome:
    return Outcome(
        kind="cancelled",
        code=1,
        final_text=text,
        problem="（已请求停止：这一轮在安全的边界停下，已经开始的调用都留了结果）",
        steps=steps,
        tool_calls=tool_calls,
    )


def _is_cancelled(cancel: threading.Event | None) -> bool:
    return cancel is not None and cancel.is_set()


def run_steps(
    messages: list[dict[str, Any]],
    *,
    request: Callable[..., dict[str, Any]],
    system: Callable[[int], str],
    tools: list[dict[str, Any]],
    execute: Callable[[dict[str, Any]], dict[str, Any]],
    max_steps: int,
    on_text: Callable[[str, bool], None] | None = None,
    on_tools_done: Callable[[], None] | None = None,
    before_step: Callable[[list[dict[str, Any]]], None] | None = None,
    recover_context: Callable[[list[dict[str, Any]]], bool] | None = None,
    record: Recorder | None = None,
    cancel: threading.Event | None = None,
) -> Outcome:
    """在已有历史上跑一轮：模型 → 工具 → 模型 …，直到 stop_reason 不是 tool_use。

    每次请求前都现算一份 system；主 agent 传进来的是整轮同一份快照，所以同一回合
    里 system 不会因为计划变化而改变。before_step 在同样的位置被调用，用来补齐
    会话层认为必须出现在上下文里的动态内容（计划快照和 Goal 快照）。

    assistant 的原始 blocks（含 thinking 与 tool_use）原样入历史，
    DeepSeek 的 Anthropic 兼容端点要求这样回传。

    record 不为空时，assistant 消息在追加进历史、执行工具之前先交给它；
    每个工具执行前记 tool_start，返回后立刻记 tool_result。写失败就抛出去。

    cancel 置位后不再发起下一次请求、也不开始下一个工具调用；已经发出去的同步请求
    和已经开始执行的工具会让它们先返回。已经开始的调用都留了结果，没开始的调用
    补一条“没有执行”的占位，历史始终是配对完整的。
    """
    executed = 0
    recoveries = 0
    for step in range(max_steps):
        if _is_cancelled(cancel):
            return _cancelled(step, executed)
        if before_step is not None:
            before_step(messages)
        try:
            data = request(messages, system(step), tools)
        except Closed:
            if _is_cancelled(cancel):
                return _cancelled(step, executed)
            raise
        blocks = [block for block in data.get("content") or [] if isinstance(block, dict)]
        tool_calls = [block for block in blocks if block.get("type") == "tool_use"]
        text = _text_of(blocks)
        stop_reason = data.get("stop_reason")
        final = stop_reason != "tool_use"

        if stop_reason == "model_context_window_exceeded":
            safe_blocks = [block for block in blocks if block.get("type") != "tool_use"]
            if safe_blocks:
                message = {"role": "assistant", "content": safe_blocks}
                if record is not None:
                    record.message(message)
                append_message(messages, message)
            if recoveries < 2 and recover_context is not None:
                continuation = text_message("user", "上下文已满，请在压缩后继续完成任务。")
                if record is not None:
                    record.message(continuation, internal="recovery")
                append_message(messages, continuation)
                if recover_context(messages):
                    recoveries += 1
                    continue
            return Outcome(kind="failed", code=1, final_text=text, stop_reason=stop_reason,
                           problem="（上下文窗口已满，无法继续压缩）", steps=step + 1, tool_calls=executed)

        # 截断的工具调用可能不完整，不能执行或写入未配对的历史。
        if recoveries < 2 and (stop_reason == "max_tokens" or (not blocks and stop_reason != "tool_use")):
            recoveries += 1
            safe_blocks = [block for block in blocks if block.get("type") != "tool_use"]
            if safe_blocks:
                message = {"role": "assistant", "content": safe_blocks}
                if record is not None:
                    record.message(message)
                append_message(messages, message)
                if text and on_text is not None:
                    on_text(text, False)
            continuation = text_message("user", "上一次回答不完整，请从当前进度继续，完成任务所需的下一步。")
            if record is not None:
                record.message(continuation, internal="recovery")
            append_message(messages, continuation)
            continue

        if stop_reason == "pause_turn" and recoveries < 2:
            recoveries += 1
            if blocks:
                message = {"role": "assistant", "content": blocks}
                if record is not None:
                    record.message(message)
                append_message(messages, message)
            continue

        if stop_reason == "max_tokens":
            blocks = [block for block in blocks if block.get("type") != "tool_use"]

        # 空响应不制造无效的模型历史：没有 blocks 就什么都不追加。
        if blocks:
            if record is not None:
                record.message({"role": "assistant", "content": blocks})
            messages.append({"role": "assistant", "content": blocks})

        if text and on_text is not None:
            on_text(text, final)

        # 请求是在发出之后才收到停止请求的：响应已经发生，照实记下；但工具一个都
        # 不开始，给它们补上“没有执行”的结果，历史仍然配对完整。
        if _is_cancelled(cancel):
            if tool_calls:
                results = [_cancel_result(call) for call in tool_calls]
                for result in results:
                    if record is not None:
                        record.tool_result(result)
                messages.append({"role": "user", "content": results})
                if on_tools_done is not None:
                    on_tools_done()
            return _cancelled(step + 1, executed, text)

        # 边界只看 stop_reason：tool_use 表示「还要调工具」，其余都收尾。
        if final:
            if stop_reason == "pause_turn":
                return Outcome(kind="failed", code=1, final_text=text, stop_reason=stop_reason,
                               problem="（模型多次暂停，已停止本轮）", steps=step + 1, tool_calls=executed)
            if not text:
                return Outcome(
                    kind="failed",
                    code=1,
                    stop_reason=str(stop_reason),
                    problem=f"（没有文本，stop_reason={stop_reason}）",
                    steps=step + 1,
                    tool_calls=executed,
                )
            if stop_reason == "max_tokens":
                return Outcome(
                    kind="failed",
                    code=1,
                    final_text=text,
                    stop_reason=str(stop_reason),
                    problem="（输出被 max_tokens 截断，本轮不算完成）",
                    steps=step + 1,
                    tool_calls=executed,
                )
            return Outcome(
                kind="final",
                code=0,
                final_text=text,
                stop_reason=str(stop_reason),
                steps=step + 1,
                tool_calls=executed,
            )

        if not tool_calls:
            return Outcome(
                kind="failed",
                code=1,
                stop_reason=str(stop_reason),
                problem="（stop_reason=tool_use，但没有 tool_use 块）",
                steps=step + 1,
                tool_calls=executed,
            )

        results: list[dict[str, Any]] = []
        for index, call in enumerate(tool_calls):
            if _is_cancelled(cancel):
                # 还没开始的调用补占位结果：同一条 user 消息里保持 tool_use /
                # tool_result 一一配对，恢复历史时不会出现孤立的调用。
                for rest in tool_calls[index:]:
                    result = _cancel_result(rest)
                    if record is not None:
                        record.tool_result(result)
                    results.append(result)
                if results:
                    messages.append({"role": "user", "content": results})
                if on_tools_done is not None:
                    on_tools_done()
                return _cancelled(step + 1, executed)
            if record is not None:
                record.tool_start(call)
            # 计数点放在“实际开始执行”之前：失败、被拒的调用都算开始过；
            # 没写进 tool_start 的调用不算。
            executed += 1
            result = execute(call)
            if record is not None:
                record.tool_result(result)
            results.append(result)
        # 一轮里的所有 tool_result 必须放在同一条 user 消息里
        messages.append({"role": "user", "content": results})
        if on_tools_done is not None:
            on_tools_done()

    if _is_cancelled(cancel):
        return _cancelled(max_steps, executed)
    return Outcome(
        kind="exhausted",
        code=1,
        problem=f"到 {max_steps} 步上限，停止。",
        exhausted=True,
        steps=max_steps,
        tool_calls=executed,
    )


def _cancel_result(call: dict[str, Any]) -> dict[str, Any]:
    return {
        "type": "tool_result",
        "tool_use_id": call.get("id", ""),
        "content": CANCELLED_RESULT,
        "is_error": True,
    }


def _text_of(blocks: list[dict[str, Any]]) -> str:
    return "\n".join(
        block["text"]
        for block in blocks
        if block.get("type") == "text" and isinstance(block.get("text"), str)
    ).strip()


# ---------------------------------------------------------------------------
# 综合：把子 agent 的报告交给主 agent，写最终答复
# ---------------------------------------------------------------------------

REPORT_INTRO = (
    "下面是你派出去的子 agent 的结果。请基于它们给出最终答复："
    "查清楚的直接给结论，没查清的说明没查清；工具已经收起来了，不要再要求调用工具。"
)


def _push_user_text(messages: list[dict[str, Any]], text: str) -> tuple[dict[str, Any], bool, int]:
    """把一条 user 文本放进上下文；上一条也是 user 时并进去，保住角色交替。

    为什么会有“上一条也是 user”：用满步数时最后一条是工具结果的 user 消息，
    收尾请求紧接着加一条 user；两条连着不合法，所以并成一条。
    返回 (这条消息, 是否并入上一条, 并入前上一条的 block 数)——撤销靠后两个值还原。
    """
    message = {"role": "user", "content": [{"type": "text", "text": text}]}
    if messages and messages[-1].get("role") == "user":
        previous = messages[-1]
        content = list(previous.get("content") or [])
        previous["content"] = content + message["content"]
        return message, True, len(content)
    messages.append(message)
    return message, False, 0


def _withdraw_user_text(messages: list[dict[str, Any]], merged: bool, keep: int) -> None:
    """把 _push_user_text 放进去的那段撤掉（请求失败或答复没保留时用）。"""
    if merged and messages:
        messages[-1]["content"] = list(messages[-1].get("content") or [])[:keep]
    elif messages:
        messages.pop()


def synthesize(
    messages: list[dict[str, Any]],
    *,
    request: Callable[..., dict[str, Any]],
    system: str,
    report_text: str,
    record: Recorder | None = None,
    cancel: threading.Event | None = None,
) -> str:
    """把报告塞进上下文，再请求一次模型，返回最终答复文本（空字符串＝没综合成功）。

    这一次请求不开放工具：它的活是写结论，不是接着干活。
    回复里只要出现 tool_use 就当成没综合成功——工具已经收起来了，模型还要求调用，
    说明它没按约定收尾；这种回复也不能原样进历史，assistant 的 tool_use 没有配对的结果。
    被 max_tokens 截断的答复同样不算：半截结论不能当最终答复，抛给调用方去展示原始报告。

    记录要按“最后到底留没留”来写：临时加进去的 user 提示如果被撤掉，就一条都不记；
    成功留在历史里的请求和答复一起记。所以记录动作放在决定之后，不做撤销事件。

    cancel 置位时不发这次请求；请求在途时收到停止请求，就把临时提示撤掉、不保留
    半截综合结果。
    """
    if _is_cancelled(cancel):
        return ""
    intro, merged, keep = _push_user_text(messages, f"{REPORT_INTRO}\n\n{report_text}")
    try:
        data = request(messages, system, [])
    except BaseException:
        # 请求没成：临时提示从历史里撤掉，别留下无人回复的 user 消息
        _withdraw_user_text(messages, merged, keep)
        raise

    if _is_cancelled(cancel):
        _withdraw_user_text(messages, merged, keep)
        return ""

    blocks = [block for block in data.get("content") or [] if isinstance(block, dict)]
    text = _text_of(blocks)
    wants_tools = any(block.get("type") == "tool_use" for block in blocks)

    if wants_tools or not text:
        if not text:
            # 什么都没答出来：把临时提示也撤掉，别在历史里留一条没人回复的 user 消息。
            _withdraw_user_text(messages, merged, keep)
            return ""
        # 只留文字，别把没有结果的 tool_use 带进历史
        reply = {"role": "assistant", "content": [{"type": "text", "text": text}]}
        messages.append(reply)
        if record is not None:
            record.message(intro, internal="synthesize")
            record.message(reply)
        return ""

    reply = {"role": "assistant", "content": blocks}
    messages.append(reply)
    if record is not None:
        record.message(intro, internal="synthesize")
        record.message(reply)
    if data.get("stop_reason") == "max_tokens":
        raise RuntimeError("综合请求被 max_tokens 截断，没有给出完整答复。")
    return text


# ---------------------------------------------------------------------------
# 步数用完：再要一次收尾，把已经查到的东西说完
# ---------------------------------------------------------------------------

WRAP_UP_INTRO = (
    "这一轮的步数用完了，工具已经收起来。请基于上面已经执行和看到的内容给出结论："
    "查清楚的直接说，没查清的说明没查清；不要再要求调用工具。"
)


def conclude(
    messages: list[dict[str, Any]],
    *,
    request: Callable[..., dict[str, Any]],
    system: str,
    record: Recorder | None = None,
    cancel: threading.Event | None = None,
) -> str:
    """步数用完时的收尾请求：不带工具，只把已经查到的东西说完。

    成功时把这一问一答留在历史里；没答出来（空文本、还想要工具、被 max_tokens
    截断）就整段撤掉，不在历史里留一条没人回复的 user 消息。返回空字符串表示
    没拿到有效结论。记录只在成功时写一次，撤掉的那次什么都不留。

    cancel 置位时不发这次请求；请求在途时收到停止请求，同样整段撤掉。
    """
    if _is_cancelled(cancel):
        return ""
    intro, merged, keep = _push_user_text(messages, WRAP_UP_INTRO)
    try:
        data = request(messages, system, [])
    except BaseException:
        _withdraw_user_text(messages, merged, keep)
        raise

    if _is_cancelled(cancel):
        _withdraw_user_text(messages, merged, keep)
        return ""

    blocks = [block for block in data.get("content") or [] if isinstance(block, dict)]
    text = _text_of(blocks)
    wants_tools = any(block.get("type") == "tool_use" for block in blocks)

    if wants_tools or not text or data.get("stop_reason") == "max_tokens":
        _withdraw_user_text(messages, merged, keep)
        return ""

    reply = {"role": "assistant", "content": blocks}
    messages.append(reply)
    if record is not None:
        record.message(intro, internal="conclude")
        record.message(reply)
    return text

