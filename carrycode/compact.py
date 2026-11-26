"""上下文压缩：窗口预算、用量估算、摘要生成。

分工：

    compact.py         窗口表、估算与自校准、余量、压缩（纯逻辑：不 print、不读盘）
    session_store.py   compact 记录怎么写、怎么校验（已有，不改）
    session_history.py compact 记录怎么生效（已有，不改）
    __main__.py        什么时候压、压完怎么提示、/compact 和 /context

压缩只有一种形状：一份摘要加最近一段。不保留头部原消息，所以切口只有一个。

三条不变式，改这个文件时别破坏：

1. 切口不能拆开 tool_use 和它的 tool_result。一条 user 消息里可能装着好几个结果，
   切在中间会让会话恢复时的配对检查直接报错。
2. 压缩结果必须比原来短；不满足就当没压过，返回 None，让调用方什么都不做。
3. 这里不写任何记录。写 compact 记录是 __main__ 的事，写失败也要能整体放弃。

项目记忆的注入块由调用方按结构化记录算出来，作为 strip_texts 传进来：它们不进摘要，
也不留在尾段；本轮有效的 inject_text 放在摘要之后、尾段之前。
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Callable, Iterable

from . import session_history

# 窗口按模型名查表。命中不了就用兜底值，并允许环境变量覆盖：
# 同一个模型名在不同端点上窗口可能不同（claude-sonnet 经 DeepSeek 端点映射到
# deepseek-flash 是 1M，直连 Anthropic 只有 200K），只看名字会算错。
WINDOW_ENV = "CARRYCODE_CONTEXT_WINDOW"
FALLBACK_WINDOW = 128_000

KNOWN_WINDOWS = {
    "deepseek-flash": 1_000_000,
    "deepseek-v4-flash": 1_000_000,
    "deepseek-v4-pro": 1_000_000,
}
CLAUDE_WINDOW = 200_000

# 估算：内容 JSON 长度除以这个数。对英文和代码接近真实，对中文会低估约一半，
# 偏差交给 Estimator 的自校准吸收。
CHARS_PER_TOKEN = 3.0
MIN_CALIBRATION_TOKENS = 500
CALIBRATION_SMOOTHING = 0.2

# 预算与阈值。全部按比例或绝对值给，换窗口不用改代码。
TRIGGER_RATIO = 0.85
TAIL_FRACTION = 0.05
TAIL_MAX_TOKENS = 50_000
MIN_KEEP_MESSAGES = 10
MIN_REDUCTION = 0.2
SUMMARY_MAX_TOKENS = 5_000

# 摊平时单条工具结果留多长，写进摘要提示词的那段
FLATTEN_TOOL_RESULT_CHARS = 500
FLATTEN_THINKING_CHARS = 200

SUMMARY_SYSTEM = "你是对话压缩器。只输出摘要正文，不要调用工具，不要输出解释。"


# ---------------------------------------------------------------------------
# 窗口与预算
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Budget:
    """一次会话的窗口预算。窗口和输出预留定下来，可用输入就定了。"""

    window: int
    max_output: int
    effective: int
    source: str


def context_window(model: str, base_url: str = "") -> tuple[int, str]:
    """返回 (窗口, 来源)。来源只是给人看的，用来核对有没有算错。"""
    override = os.environ.get(WINDOW_ENV)
    if override:
        try:
            value = int(override)
        except (TypeError, ValueError):
            value = 0
        if value > 0:
            return value, f"环境变量 {WINDOW_ENV}"

    name = (model or "").strip().lower()
    if name in KNOWN_WINDOWS:
        return KNOWN_WINDOWS[name], f"模型表 {name}"

    if name.startswith("claude"):
        if "deepseek" in (base_url or "").lower():
            return 1_000_000, "DeepSeek 端点的 claude 别名"
        return CLAUDE_WINDOW, "Claude 默认值"

    return FALLBACK_WINDOW, "未知模型兜底"


def resolve_budget(model: str, base_url: str, max_output: int) -> Budget:
    window, source = context_window(model, base_url)
    return Budget(
        window=window,
        max_output=max_output,
        effective=max(0, window - max_output),
        source=source,
    )


def tail_budget(effective: int) -> int:
    """压缩后保留多长一段尾巴。窗口再大也不跟着涨。"""
    return max(0, min(TAIL_MAX_TOKENS, int(effective * TAIL_FRACTION)))


# ---------------------------------------------------------------------------
# 用量：锚点 + 估算
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Anchor:
    """某一次请求的用量锚点：那次请求发了多少条消息，服务端报了多少输入 token。"""

    length: int
    total: int


def usage_total(usage: Any) -> int:
    """一次请求的输入总量。必须三个字段相加：input_tokens 不含缓存命中的部分。"""
    if not isinstance(usage, dict):
        return 0
    total = 0
    for key in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens"):
        value = usage.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            total += max(0, value)
    return total


def message_chars(message: Any) -> int:
    if not isinstance(message, dict):
        return 0
    try:
        return len(json.dumps(message.get("content"), ensure_ascii=False))
    except (TypeError, ValueError):
        return len(str(message.get("content")))


def base_estimate(messages: list[dict[str, Any]]) -> int:
    """不校准的粗估。校准要拿它和真实值比，所以别在外面套系数。"""
    return int(sum(message_chars(message) for message in messages) / CHARS_PER_TOKEN)


def text_tokens(text: str) -> int:
    """一段文字的粗估 token：和上下文估算同一口径，不乘校准系数。

    用来判断「还没提取的轮次攒到多大了」，不是计费量。
    """
    return int(len(text or "") / CHARS_PER_TOKEN)


class Estimator:
    """自校准的估算器。

    每次响应都会报真实输入总量，相邻两次锚点之差就是新增内容的实际 token 数。
    拿它和这期间的基础估算比一次，得到系数，平滑之后乘进下一次估算。
    样本太小时不采样，免得噪声占主导。
    """

    def __init__(self) -> None:
        self.ratio = 1.0
        self.samples = 0

    def estimate(self, messages: list[dict[str, Any]]) -> int:
        return int(base_estimate(messages) * self.ratio)

    def observe(self, estimated: int, actual: int) -> None:
        """estimated 必须是不带系数的 base_estimate，否则会自己乘自己。"""
        if estimated < MIN_CALIBRATION_TOKENS or actual <= 0:
            return
        sample = actual / estimated
        if not 0.2 <= sample <= 5.0:  # 明显离群的样本直接丢
            return
        self.ratio = (1 - CALIBRATION_SMOOTHING) * self.ratio + CALIBRATION_SMOOTHING * sample
        self.samples += 1


def used(messages: list[dict[str, Any]], anchor: Anchor | None, estimator: Estimator) -> int:
    """当前上下文占用 = 锚点总量 + 锚点之后新增消息的估算。

    没有锚点就只能全量估算。锚点的 length 比现有消息还多时说明历史被换过
    （压缩之后就应该是 None，这里只是防御），当成没有尾巴处理。
    """
    if anchor is None:
        return estimator.estimate(messages)
    tail = messages[anchor.length:] if anchor.length <= len(messages) else []
    return anchor.total + estimator.estimate(tail)


# ---------------------------------------------------------------------------
# 压缩
# ---------------------------------------------------------------------------


def _is_tool_result_only(message: Any) -> bool:
    """这条消息是不是「只装着工具结果」的 user 消息。

    如果是，它的 tool_use 在前一条消息里，从它这里切会把两者拆开。
    """
    if not isinstance(message, dict):
        return False
    blocks = message.get("content")
    if not isinstance(blocks, list) or not blocks:
        return False
    return all(isinstance(block, dict) and block.get("type") == "tool_result" for block in blocks)


def find_cut(
    messages: list[dict[str, Any]],
    budget: int,
    estimator: Estimator,
) -> int:
    """返回切口：messages[cut:] 留下，messages[:cut] 压掉。

    从尾部往前累加，攒到预算就停；最少保留 MIN_KEEP_MESSAGES 条（以条数为准，
    即使超出预算）；最后把切口往前挪到工具配对完整的位置。
    """
    total = 0
    cut = len(messages)
    for index in range(len(messages) - 1, -1, -1):
        tokens = estimator.estimate([messages[index]])
        if total + tokens > budget:
            break
        total += tokens
        cut = index

    cut = min(cut, max(0, len(messages) - MIN_KEEP_MESSAGES))

    while cut > 0 and _is_tool_result_only(messages[cut]):
        cut -= 1
    return cut


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            block["text"]
            for block in content
            if isinstance(block, dict) and isinstance(block.get("text"), str)
        ]
        return "\n".join(parts)
    if content is None:
        return ""
    return str(content)


def flatten(messages: list[dict[str, Any]], tool_result_limit: int = FLATTEN_TOOL_RESULT_CHARS) -> str:
    """把要压掉的那些消息摊平成纯文本，交给摘要模型。"""
    lines: list[str] = []
    for message in messages:
        role = message.get("role")
        blocks = message.get("content")
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            kind = block.get("type")
            if kind == "text":
                text = str(block.get("text") or "").strip()
                if text:
                    lines.append(f"[{role}] {text}")
            elif kind == "tool_use":
                arguments = json.dumps(block.get("input"), ensure_ascii=False)
                lines.append(f"[{role} 调用 {block.get('name')}] {arguments}")
            elif kind == "tool_result":
                body = _result_text(block.get("content"))
                if len(body) > tool_result_limit:
                    body = body[:tool_result_limit] + "…（截断）"
                mark = "失败" if block.get("is_error") else "ok"
                lines.append(f"[工具结果 {mark}] {body}")
            elif kind == "thinking":
                thought = str(block.get("thinking") or "").strip()
                if thought:
                    lines.append(f"[思考] {thought[:FLATTEN_THINKING_CHARS]}")
    return "\n\n".join(lines)


def build_prompt(conversation: str) -> str:
    return f"""把下面这段编程会话压成一份摘要。摘要会替换掉这段对话，之后模型只能看到摘要。

按这七段写，第一段最重要：

1. 原始目标：用户最初要求做什么。从最早的用户消息里取，即使它已经被压过一次，
   也要从旧摘要里接着抄下来，不能丢。
2. 已做的决定和理由。
3. 改过和读过的文件，带完整路径。
4. 失败过的尝试，带上错误原文。
5. 用户的约束和偏好（比如不要动测试、用哪个分支、命名习惯）。
6. 当前状态和剩余工作。
7. 被压缩的范围：多少条消息、其中有哪些工具调用。

规则：
- 不要编造没有发生的事。
- 路径、函数名、配置项、命令、错误原文要原样保留，不要概括。
- 宁可具体也不要含糊；这份摘要是之后唯一的记忆。
- 只输出摘要正文，不要输出标题以外的解释。

会话内容：

{conversation}"""


def summary_text(data: Any) -> str | None:
    """从响应里取出摘要正文。只认 text 块；空的就是失败。"""
    if not isinstance(data, dict):
        return None
    blocks = data.get("content")
    if not isinstance(blocks, list):
        return None
    parts = [
        str(block["text"]).strip()
        for block in blocks
        if isinstance(block, dict)
        and block.get("type") == "text"
        and isinstance(block.get("text"), str)
        and str(block["text"]).strip()
    ]
    joined = "\n".join(parts).strip()
    return joined or None


def _tool_ids(messages: list[dict[str, Any]]) -> tuple[set[str], set[str]]:
    calls: set[str] = set()
    results: set[str] = set()
    for message in messages:
        blocks = message.get("content")
        if not isinstance(blocks, list):
            continue
        for block in blocks:
            if not isinstance(block, dict):
                continue
            if block.get("type") == "tool_use":
                calls.add(str(block.get("id")))
            elif block.get("type") == "tool_result":
                results.add(str(block.get("tool_use_id")))
    return calls, results


def validate(old: list[dict[str, Any]], new: list[dict[str, Any]]) -> bool:
    """压缩结果的验收。任何一条不满足就当没压过。"""
    if not new:
        return False
    if new[0].get("role") != "user":
        return False
    if base_estimate(new) >= base_estimate(old) * (1 - MIN_REDUCTION):
        return False

    # 只禁止「新造出来的」孤立配对：原来就孤立的（比如半途的历史）不因为压缩而变多
    old_calls, old_results = _tool_ids(old)
    calls, results = _tool_ids(new)
    new_orphans = (calls - results) | (results - calls)
    old_orphans = (old_calls - old_results) | (old_results - old_calls)
    return not (new_orphans - old_orphans)


def build_summary_message(cut: int, total: int, text: str, note: str = "") -> dict[str, Any]:
    """摘要消息本身。

    开头写清「前面被压掉了、文件内容不在上下文里」，模型才知道该去重读，
    而不是照着印象猜。note 用来交代旧记忆注入块已经被移除。
    """
    header = (
        f"[上下文压缩] 前面 {cut} 条消息（改前共 {total} 条）已整理成下面这份摘要。\n"
        f"那些消息里的文件内容和命令输出已经不在当前上下文里，"
        f"需要时请重新读取或重新执行，不要凭印象推断。"
    )
    if note:
        header += "\n" + note
    return {
        "role": "user",
        "content": [{"type": "text", "text": header + "\n\n" + text}],
    }


def strip_memory(messages: list[dict[str, Any]], texts: Iterable[str]) -> list[dict[str, Any]]:
    """去掉指定的纯文本块（旧的项目记忆注入），其余消息原样保留。

    注入块的身份由调用方从记录结构算出来，这里只按完全相同的正文匹配，
    不做前缀猜测。一块都没去掉时返回原列表的浅副本。
    """
    wanted = {text for text in texts if isinstance(text, str) and text}
    if not wanted:
        return list(messages)
    result: list[dict[str, Any]] = []
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            result.append(message)
            continue
        kept = [
            block
            for block in content
            if not (
                isinstance(block, dict)
                and block.get("type") == "text"
                and block.get("text") in wanted
            )
        ]
        if len(kept) == len(content):
            result.append(message)
            continue
        if kept:
            result.append({"role": message.get("role"), "content": kept})
    return result


def _contains_text(messages: list[dict[str, Any]], texts: Iterable[str]) -> bool:
    """这份历史里有没有要剔除的注入块（用来在摘要里说明移除了旧注入）。"""
    wanted = {text for text in texts if isinstance(text, str) and text}
    if not wanted:
        return False
    for message in messages:
        content = message.get("content")
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "text" and block.get("text") in wanted:
                return True
    return False


SummaryRequest = Callable[[list[dict[str, Any]], str, list[dict[str, Any]]], Any]


def compress(
    messages: list[dict[str, Any]],
    request: SummaryRequest,
    budget: Budget,
    estimator: Estimator,
    *,
    strip_texts: Iterable[str] = (),
    inject_text: str = "",
    reactive: bool = False,
    on_retry: Callable[[], None] | None = None,
) -> list[dict[str, Any]] | None:
    """压一次。成功返回新的 messages 列表，任何一步不成返回 None。

    不写记录、不动传进来的列表：调用方先落盘，再替换内存。

    strip_texts 是旧的项目记忆注入块：它们不参与摘要，也不留在尾段里，
    免得同一批记忆同时出现在摘要、注入区和尾巴三处。
    inject_text 是本轮仍然有效的那一块，放在摘要之后、尾段之前。
    """
    base = strip_memory(messages, strip_texts)
    if len(base) <= MIN_KEEP_MESSAGES:
        return None

    cut = find_cut(base, tail_budget(budget.effective), estimator)
    if cut <= 0:
        return None

    head, tail = base[:cut], base[cut:]

    # 先算这次值不值得压。头部内容不够重时，压完不可能达到最小缩减比例，
    # 那就别花这一次摘要调用（否则每轮都会白试一次，直到消息攒够为止）。
    total_tokens = base_estimate(base)
    head_tokens = base_estimate(head)
    allowance = min(SUMMARY_MAX_TOKENS, max(100, head_tokens // 5))
    if head_tokens - allowance < total_tokens * MIN_REDUCTION:
        return None

    prompt = build_prompt(flatten(head))

    try:
        data = request(
            [{"role": "user", "content": [{"type": "text", "text": prompt}]}],
            SUMMARY_SYSTEM,
            [],
        )
    except (RuntimeError, OSError) as error:
        from .model_errors import ModelRequestError, is_context_overflow

        if not reactive or not isinstance(error, ModelRequestError) or not is_context_overflow(error):
            if reactive:
                raise
            return None
        smaller = build_prompt(flatten(head, tool_result_limit=256))
        if len(smaller) >= len(prompt):
            raise
        if on_retry is not None:
            on_retry()
        data = request(
            [{"role": "user", "content": [{"type": "text", "text": smaller}]}],
            SUMMARY_SYSTEM,
            [],
        )

    text = summary_text(data)
    if not text:
        return None

    # 摘要本身也要有上限，否则压完可能还是很大
    limit = SUMMARY_MAX_TOKENS * int(CHARS_PER_TOKEN)
    if len(text) > limit:
        text = text[:limit] + "\n…（摘要已按上限截断）"

    # 用 append_message 拼，保证「相邻同角色合并」这条规则和恢复时完全一致；
    # 直接拼会造出两条连着的 user 消息，恢复重建时被合并，两边就对不上了。
    note = ""
    if _contains_text(messages, strip_texts):
        if inject_text.strip():
            note = "（旧的项目记忆注入块已从压缩输入里移除；本轮仍然有效的记忆放在摘要后面。）"
        else:
            note = "（旧的项目记忆注入块已从压缩输入里移除；本轮没有需要重新放入的记忆。）"
    result: list[dict[str, Any]] = []
    session_history.append_message(result, build_summary_message(cut, len(base), text, note))
    if inject_text.strip():
        session_history.append_message(
            result, {"role": "user", "content": [{"type": "text", "text": inject_text}]}
        )
    for message in tail:
        session_history.append_message(result, message)

    if not validate(messages, result):
        return None
    return result


def describe(budget: Budget) -> list[str]:
    """给 /context 用的几行说明。放这里是为了和阈值定义待在一起。"""
    return [
        f"触发压缩 {int(TRIGGER_RATIO * 100)}% · 尾段预算 {tail_budget(budget.effective):,} token · "
        f"最少保留 {MIN_KEEP_MESSAGES} 条",
    ]
