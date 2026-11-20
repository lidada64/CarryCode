"""把读出来的会话记录重建为两样东西：模型 messages 和给人看的对话。

分工：

    session_history.py  纯内存投影：配对工具调用、补齐中断占位、应用压缩快照
    session_store.py    记录从哪来（文件、锁、行号）
    __main__.py         投影出来后怎么显示、恢复标记怎么写回去

两样东西都只从同一份记录算出来，不建立第二个权威存储：

- messages 是完整投影：从最新的有效压缩快照开始，往后逐条重放，保留 tool_use / tool_result；
  没有结果的工具调用补一条**合成占位**（明确写着“未知”或“未执行”）。同一次进程里中断后
  对齐内存用它。
- turns 是给人看的只读视图：按文件顺序、按轮次，展示用户问题、assistant 文本、
  工具名与入参、工具结果原文、注入的项目记忆。thinking、内部收尾提示不打印，但留在记录里。
- conversation 只保留用户说过的文字和 assistant 可见的文字，去掉 tool_use / tool_result、
  thinking、内部提示、记忆注入块和计划快照。`--resume` / `/resume` 恢复的是这一份：
  旧工具调用不回放，避免把一长串过期证据塞回上下文，需要时重新执行。

几个不显然的规则：

- 展示永远从第一行读起；压缩快照在展示里只是一个标记，不展开快照里的旧消息。
- 压缩快照只有在它所在的轮次正常结束时才算数（completed / incomplete）；
  interrupted 或干脆没有 turn_end 的轮次里写下的快照，恢复时不采用。
- 合成的占位结果只用于恢复后的模型上下文，展示时标成“结果未知／未执行”，
  不会被当成真实的工具返回。
- memory_inject 记录在完整投影里按正文重放成一条 user 块（相邻 user 会合并），并进入
  History.memory_blocks；对话视图（conversation）不包含它。压缩快照生效时，只有快照里
  还留着的块继续有效。
- 计划快照是会话层在请求前补的动态上下文，不是用户说的话：完整投影按原样保留
  （模型下一次请求还要用），对话视图排除它。恢复后计划从空清单开始，旧快照不该
  被当成用户要求重新读一遍。
- Goal 快照和计划快照同理：它是程序按需追加的状态，不属于用户对话；压缩后重建
  对话视图时也要排除，否则恢复时会把“当前 Goal：…”当成用户说过的话。
"""

from __future__ import annotations

import copy
from dataclasses import dataclass, field
from typing import Any, Iterable

from .goal_context import is_snapshot as is_goal_snapshot
from .plan_context import is_snapshot
from .session_store import OUTCOMES, SYNTHETIC_STATES, Record, SessionError

UNKNOWN = "unknown"
NOT_STARTED = "not_started"
OUTCOME_UNFINISHED = "unfinished"

# 合成占位写进模型上下文的原文：说明这是恢复记录，不是真实的工具返回。
PLACEHOLDERS = {
    UNKNOWN: (
        "（恢复记录：这次工具调用在中断前已经开始执行，但结果没有保存下来——"
        "执行结果未知，可能已经对工作区产生副作用。继续之前请先检查工作区。）"
    ),
    NOT_STARTED: "（恢复记录：这次工具调用在中断前没有开始执行，没有产生任何副作用。）",
}

# 展示时给缺失结果的一行说明。
STATUS_TEXT = {
    UNKNOWN: "结果未知（中断前已经开始执行，可能已产生副作用）",
    NOT_STARTED: "未执行（中断前没有开始）",
}

# 压缩快照要想生效，它所在的轮次必须有这两种结束状态之一。
COMMITTED_OUTCOMES = ("completed", "incomplete")


class HistoryError(SessionError):
    """记录之间对不上（ID 重复、孤立结果、轮次倒退……）：停止恢复并报告。"""


@dataclass(frozen=True)
class DisplayItem:
    """展示视图里的一小段：用户问题、assistant 文本、工具调用、结果、状态、压缩标记。"""

    kind: str
    turn: int
    text: str = ""
    tool_use_id: str = ""
    name: str = ""
    args: dict[str, Any] = field(default_factory=dict)
    is_error: bool = False
    state: str = ""


@dataclass
class TurnView:
    turn: int
    outcome: str
    items: list[DisplayItem] = field(default_factory=list)


@dataclass(frozen=True)
class SyntheticCall:
    """恢复时补出来的工具结果：它是哪一轮、哪个调用、当时是什么状态。

    recorded 表示这个状态已经写在文件的 recovery 记录里；为 False 的是读取时现场推导的，
    入口可以把它们补写一次（只写一次，重试时不重复写）。
    """

    tool_use_id: str
    turn: int
    name: str
    state: str
    recorded: bool = False


@dataclass
class History:
    """一次读取的完整投影。"""

    header: dict[str, Any]
    messages: list[dict[str, Any]]
    turns: list[TurnView]
    synthetic: list[SyntheticCall]
    warnings: list[str]
    unfinished_turn: int | None
    # 仍然有效的注入块（正文 + 来源版本）。恢复时装载进 MemoryContext，
    # 让「哪些记忆版本已经在这个上下文里」跟着历史一起回来。
    memory_blocks: list[dict[str, Any]] = field(default_factory=list)
    # 只含对话文字的消息：用户问题 + assistant 可见回答，不含工具、thinking、
    # 内部提示和记忆注入块。--resume / /resume 恢复的是这一份。
    conversation: list[dict[str, Any]] = field(default_factory=list)


def rebuild(records: Iterable[Record], *, tail_warning: str = "") -> History:
    """把记录重建成 History。结构对不上就抛 HistoryError（带行号），不猜着继续。"""
    items = list(records)
    if not items:
        raise HistoryError("会话文件里没有记录")
    header = _header(items[0])

    ends: dict[int, str] = {}
    previous = 0
    for record in items[1:]:
        data = record.data
        turn = _turn_of(data, record.line)
        if turn < previous:
            raise HistoryError(f"第 {record.line} 行：轮次倒退了（{turn} 在 {previous} 之后）")
        previous = turn
        if data.get("type") == "turn_end":
            outcome = data.get("outcome")
            if outcome not in OUTCOMES:
                raise HistoryError(f"第 {record.line} 行：不认识的结束状态 {outcome!r}")
            ends[turn] = outcome

    builder = _Builder(ends)
    for record in items[1:]:
        builder.apply(record)
    return builder.finish(header, tail_warning=tail_warning)


def append_message(messages: list[dict[str, Any]], message: dict[str, Any]) -> None:
    """把一条消息追加进模型上下文，并保住 user / assistant 交替。

    中断后继续聊时，日志里会先出现“工具结果的 user 消息”，再出现“新的用户问题”，
    两条都是 user；直接追加就成了连续两条 user。这里把它们并成一条
    （tool_result 块在前、用户文本在后）——现场继续和下次恢复走同一条规则。
    """
    if not isinstance(message, dict):
        raise ValueError("消息必须是对象")
    role = message.get("role")
    content = message.get("content")
    if not isinstance(content, list):
        raise ValueError("消息的 content 必须是列表")
    if messages and messages[-1].get("role") == role:
        messages[-1]["content"] = list(messages[-1].get("content") or []) + copy.deepcopy(content)
        return
    messages.append({"role": role, "content": copy.deepcopy(content)})


def text_message(role: str, text: str) -> dict[str, Any]:
    """一条只有文字的 API 消息。"""
    return {"role": role, "content": [{"type": "text", "text": text}]}


# ---------------------------------------------------------------------------
# 内部：一边重放记录，一边攒展示条目和模型消息
# ---------------------------------------------------------------------------


@dataclass
class _Call:
    tool_use_id: str
    name: str
    started: bool = False
    result: dict[str, Any] | None = None
    state: str = ""


class _Builder:
    def __init__(self, ends: dict[int, str]) -> None:
        self.ends = ends
        self.messages: list[dict[str, Any]] = []
        self.turns: dict[int, TurnView] = {}
        self.seen: set[str] = set()
        self.pending: dict[str, _Call] = {}
        self.pending_order: list[str] = []
        self.pending_turn = 0
        self.resolved: set[str] = set()
        self.synthetic: list[SyntheticCall] = []
        self.warnings: list[str] = []
        self.last_turn = 0
        self.ignored_compacts: list[int] = []
        self.memory_blocks: list[dict[str, Any]] = []
        self.conversation: list[dict[str, Any]] = []

    # -- 一条记录进来 -------------------------------------------------

    def apply(self, record: Record) -> None:
        data = record.data
        line = record.line
        kind = data.get("type")
        if kind == "session":
            raise HistoryError(f"第 {line} 行：会话头只能出现在第一行")
        turn = _turn_of(data, line)
        if turn < self.last_turn:
            raise HistoryError(f"第 {line} 行：轮次倒退了（{turn} 在 {self.last_turn} 之后）")
        self.last_turn = turn

        if kind == "message":
            self._message(turn, line, data)
        elif kind == "tool_start":
            self._tool_start(line, data)
        elif kind == "tool_result":
            self._tool_result(line, data)
        elif kind == "turn_end":
            self._turn_end(turn, line, data)
        elif kind == "compact":
            self._compact(turn, line, data)
        elif kind == "recovery":
            self._recovery(line, data)
        elif kind == "memory_inject":
            self._memory_inject(turn, line, data)
        else:
            raise HistoryError(f"第 {line} 行：不认识的记录类型 {kind!r}")

    # -- 各种记录 -----------------------------------------------------

    def _message(self, turn: int, line: int, data: dict[str, Any]) -> None:
        message = data.get("message")
        if not isinstance(message, dict):
            raise HistoryError(f"第 {line} 行：message 记录缺 message 对象")
        role = message.get("role")
        content = message.get("content")
        if role not in ("user", "assistant"):
            raise HistoryError(f"第 {line} 行：不认识的 role {role!r}")
        if not isinstance(content, list):
            raise HistoryError(f"第 {line} 行：message.content 必须是列表")

        # 上一条 assistant 的工具调用还没结果，就不能再放新消息：先补齐占位。
        self._flush(force=True, line=line)
        append_message(self.messages, message)
        if not data.get("internal"):
            self._conversation_message(message)

        if role == "user":
            internal = data.get("internal")
            text = _text_of(content)
            if internal:
                # 内部请求只留个标记，不把那段提示当用户聊天展示。
                self._item(turn, DisplayItem(kind="internal", turn=turn, name=str(internal)))
            else:
                self._item(turn, DisplayItem(kind="user", turn=turn, text=text or "（空消息）"))
            return

        for block in content:
            if not isinstance(block, dict):
                raise HistoryError(f"第 {line} 行：assistant 的 content 里有非对象 block")
            kind = block.get("type")
            if kind == "text" and isinstance(block.get("text"), str):
                if block["text"].strip():
                    self._item(turn, DisplayItem(kind="text", turn=turn, text=block["text"]))
            elif kind == "tool_use":
                self._tool_use(turn, line, block)

    def _tool_use(self, turn: int, line: int, block: dict[str, Any]) -> None:
        tool_use_id = block.get("id")
        name = block.get("name")
        if not isinstance(tool_use_id, str) or not tool_use_id:
            raise HistoryError(f"第 {line} 行：assistant 的 tool_use 缺 ID，没法配对结果")
        if not isinstance(name, str) or not name:
            raise HistoryError(f"第 {line} 行：tool_use {tool_use_id} 缺工具名")
        if tool_use_id in self.seen:
            raise HistoryError(f"第 {line} 行：tool_use ID 重复：{tool_use_id}")
        arguments = block.get("input")
        self.seen.add(tool_use_id)
        self.pending[tool_use_id] = _Call(tool_use_id, name)
        self.pending_order.append(tool_use_id)
        self.pending_turn = turn
        self._item(
            turn,
            DisplayItem(
                kind="call",
                turn=turn,
                tool_use_id=tool_use_id,
                name=name,
                args=copy.deepcopy(arguments) if isinstance(arguments, dict) else {},
            ),
        )

    def _tool_start(self, line: int, data: dict[str, Any]) -> None:
        tool_use_id = data.get("tool_use_id")
        if not isinstance(tool_use_id, str) or not tool_use_id:
            raise HistoryError(f"第 {line} 行：tool_start 缺 tool_use_id")
        call = self.pending.get(tool_use_id)
        if call is None:
            raise HistoryError(f"第 {line} 行：工具开始记录没有对应的调用（{tool_use_id}）")
        if call.started:
            raise HistoryError(f"第 {line} 行：同一个调用有两条开始记录（{tool_use_id}）")
        call.started = True

    def _tool_result(self, line: int, data: dict[str, Any]) -> None:
        result = data.get("result")
        if not isinstance(result, dict):
            raise HistoryError(f"第 {line} 行：tool_result 记录缺 result 对象")
        tool_use_id = result.get("tool_use_id")
        if result.get("type") != "tool_result" or not isinstance(tool_use_id, str) or not tool_use_id:
            raise HistoryError(f"第 {line} 行：result 不是合法 tool_result block")
        call = self.pending.get(tool_use_id)
        if call is None:
            if tool_use_id in self.resolved:
                raise HistoryError(f"第 {line} 行：同一个调用有两条结果（{tool_use_id}）")
            raise HistoryError(f"第 {line} 行：工具结果没有对应的调用（{tool_use_id}）")
        if call.result is not None:
            raise HistoryError(f"第 {line} 行：同一个调用有两条结果（{tool_use_id}）")
        call.result = copy.deepcopy(result)
        self._item(
            self.pending_turn,
            DisplayItem(
                kind="result",
                turn=self.pending_turn,
                tool_use_id=tool_use_id,
                name=call.name,
                text=_result_text(result.get("content")),
                is_error=bool(result.get("is_error")),
            ),
        )
        if all(item.result is not None for item in self.pending.values()):
            self._flush(force=False, line=line)

    def _turn_end(self, turn: int, line: int, data: dict[str, Any]) -> None:
        outcome = data.get("outcome")
        if outcome not in OUTCOMES:
            raise HistoryError(f"第 {line} 行：不认识的结束状态 {outcome!r}")
        self._flush(force=True, line=line)
        view = self._view(turn)
        if view.outcome:
            raise HistoryError(f"第 {line} 行：这一轮已经有结束记录了")
        view.outcome = str(outcome)

    def _compact(self, turn: int, line: int, data: dict[str, Any]) -> None:
        snapshot = data.get("messages")
        if not isinstance(snapshot, list):
            raise HistoryError(f"第 {line} 行：压缩快照缺 messages 列表")
        if self.pending:
            raise HistoryError(f"第 {line} 行：压缩快照出现在工具批次中间，没法安全恢复")
        if self.ends.get(turn) in COMMITTED_OUTCOMES:
            self.messages = copy.deepcopy(snapshot)
            self.seen = _tool_ids(self.messages)
            self.resolved = set()
            # 快照里保留下来的记忆块才算还有效；被压掉的旧注入不再重放
            present = _texts(self.messages)
            memory_texts = {block["text"] for block in self.memory_blocks}
            self.memory_blocks = [
                block for block in self.memory_blocks if block["text"] in present
            ]
            # 对话视图也跟着换：摘要 + 尾段里的真实文字。记忆块和会话层补的计划快照
            # 都是内部上下文，不算用户说过的话。
            internal_texts = memory_texts | {
                text for text in present if is_snapshot(text) or is_goal_snapshot(text)
            }
            self.conversation = _conversation_from(
                self.messages, skip_texts=internal_texts
            )
            self._item(turn, DisplayItem(kind="compact", turn=turn, state="effective"))
        else:
            self.ignored_compacts.append(line)
            self._item(turn, DisplayItem(kind="compact", turn=turn, state="ignored"))

    def _memory_inject(self, turn: int, line: int, data: dict[str, Any]) -> None:
        """一块追加进上下文的项目记忆：原样重放，不按文本前缀猜身份。"""
        text = data.get("text")
        if not isinstance(text, str) or not text.strip():
            raise HistoryError(f"第 {line} 行：memory_inject 缺正文")
        items = data.get("items")
        if not isinstance(items, list):
            raise HistoryError(f"第 {line} 行：memory_inject 缺 items 列表")
        cleaned: list[dict[str, Any]] = []
        for item in items:
            if not isinstance(item, dict) or not item.get("id"):
                raise HistoryError(f"第 {line} 行：memory_inject 的条目缺 id")
            revision = item.get("revision")
            if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
                raise HistoryError(f"第 {line} 行：memory_inject 的修订号不合法")
            cleaned.append(
                {
                    "id": str(item["id"]),
                    "revision": revision,
                    "name": str(item.get("name") or ""),
                }
            )
        self._flush(force=True, line=line)
        append_message(
            self.messages, {"role": "user", "content": [{"type": "text", "text": text}]}
        )
        self.memory_blocks.append({"text": text, "items": cleaned, "turn": turn})
        names = "、".join(item["name"] or item["id"] for item in cleaned)
        self._item(
            turn,
            DisplayItem(kind="memory", turn=turn, text=f"{len(cleaned)} 条：{names}"),
        )

    def _recovery(self, line: int, data: dict[str, Any]) -> None:
        entries = data.get("synthetic")
        if not isinstance(entries, list):
            raise HistoryError(f"第 {line} 行：recovery 记录缺 synthetic 列表")
        for entry in entries:
            if not isinstance(entry, dict):
                raise HistoryError(f"第 {line} 行：recovery 的条目不是对象")
            tool_use_id = entry.get("tool_use_id")
            state = entry.get("state")
            if state not in SYNTHETIC_STATES:
                raise HistoryError(f"第 {line} 行：不认识的恢复状态 {state!r}")
            call = self.pending.get(tool_use_id)
            if call is None:
                raise HistoryError(f"第 {line} 行：恢复记录里的调用不存在或已经处理过（{tool_use_id}）")
            if call.result is not None:
                raise HistoryError(f"第 {line} 行：恢复记录里的调用已经有真实结果（{tool_use_id}）")
            if call.state:
                raise HistoryError(f"第 {line} 行：恢复记录重复标记了同一个调用（{tool_use_id}）")
            call.state = str(state)
            self.synthetic.append(
                SyntheticCall(str(tool_use_id), self.pending_turn, call.name, str(state), recorded=True)
            )

    # -- 收尾 ---------------------------------------------------------

    def finish(self, header: dict[str, Any], *, tail_warning: str = "") -> History:
        self._flush(force=True, line=0)
        unfinished = None
        if self.last_turn and self.ends.get(self.last_turn) is None:
            unfinished = self.last_turn

        turns = [
            TurnView(turn, self.turns[turn].outcome or OUTCOME_UNFINISHED, self.turns[turn].items)
            for turn in sorted(self.turns)
        ]

        warnings: list[str] = []
        if tail_warning:
            warnings.append(tail_warning)
        for line in self.ignored_compacts:
            warnings.append(
                f"第 {line} 行有一条压缩快照，但它所在的轮次没有正常结束：恢复时没有采用。"
            )
        if unfinished is not None:
            warnings.append(
                f"上一轮（第 {unfinished} 轮）没有结束标记：这是未完成轮次，"
                "工作区可能已经变化。继续之前先检查一下。"
            )
        for call in self.synthetic:
            if call.state == UNKNOWN:
                warnings.append(
                    f"工具 {call.name}（{call.tool_use_id}）在中断前已经开始执行，"
                    "但没有保存结果：结果未知，可能已经产生副作用。"
                )
            else:
                warnings.append(
                    f"工具 {call.name}（{call.tool_use_id}）在中断前没有开始执行：没有副作用。"
                )

        return History(
            header=header,
            messages=self.messages,
            turns=turns,
            synthetic=self.synthetic,
            warnings=warnings,
            unfinished_turn=unfinished,
            memory_blocks=self.memory_blocks,
            conversation=self.conversation,
        )

    # -- 小工具 -------------------------------------------------------

    def _conversation_message(self, message: dict[str, Any]) -> None:
        """把一条记录投影进对话视图：只留文字，丢掉工具、thinking 和空消息。"""
        for projected in _conversation_from([message]):
            append_message(self.conversation, projected)

    def _view(self, turn: int) -> TurnView:
        view = self.turns.get(turn)
        if view is None:
            view = TurnView(turn=turn, outcome="", items=[])
            self.turns[turn] = view
        return view

    def _item(self, turn: int, item: DisplayItem) -> None:
        self._view(turn).items.append(item)

    def _flush(self, *, force: bool, line: int = 0) -> None:
        """把待配对的工具结果组装成一条 user 消息；force 时给缺失的调用补占位。"""
        if not self.pending:
            return
        if not force and not all(item.result is not None for item in self.pending.values()):
            return

        blocks: list[dict[str, Any]] = []
        for tool_use_id in self.pending_order:
            call = self.pending[tool_use_id]
            if call.result is not None:
                blocks.append(call.result)
                continue
            state = call.state or (UNKNOWN if call.started else NOT_STARTED)
            if not call.state:
                # 没有恢复记录、也没有结果：现场推导出来的状态，不写回文件。
                self.synthetic.append(
                    SyntheticCall(tool_use_id, self.pending_turn, call.name, state)
                )
            blocks.append(
                {
                    "type": "tool_result",
                    "tool_use_id": tool_use_id,
                    "content": PLACEHOLDERS[state],
                    "is_error": True,
                }
            )
            self._item(
                self.pending_turn,
                DisplayItem(
                    kind="status",
                    turn=self.pending_turn,
                    tool_use_id=tool_use_id,
                    name=call.name,
                    state=state,
                ),
            )

        append_message(self.messages, {"role": "user", "content": blocks})
        self.resolved.update(self.pending)
        self.pending.clear()
        self.pending_order.clear()


# ---------------------------------------------------------------------------
# 零碎
# ---------------------------------------------------------------------------


def _header(record: Record) -> dict[str, Any]:
    header = record.data
    if header.get("type") != "session":
        raise HistoryError(f"第 {record.line} 行：第一行必须是会话头")
    if not isinstance(header.get("id"), str) or not header["id"]:
        raise HistoryError("会话头缺 ID")
    return header


def _turn_of(data: dict[str, Any], line: int) -> int:
    turn = data.get("turn")
    if not isinstance(turn, int) or isinstance(turn, bool) or turn < 1:
        raise HistoryError(f"第 {line} 行：turn 必须是正整数")
    return turn


def _text_of(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block["text"]
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ).strip()


def _result_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                parts.append(block["text"])
            elif isinstance(block, str):
                parts.append(block)
        return "\n".join(parts)
    return "" if content is None else str(content)


def _tool_ids(messages: list[dict[str, Any]]) -> set[str]:
    """一份 messages 里已经出现过的 tool_use ID，用来继续查重。"""
    identifiers: set[str] = set()
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if isinstance(block, dict) and block.get("type") == "tool_use":
                identifier = block.get("id")
                if isinstance(identifier, str):
                    identifiers.add(identifier)
    return identifiers


def _texts(messages: list[dict[str, Any]]) -> set[str]:
    """一份 messages 里的纯文本块。压缩快照换过历史后用它筛掉失效的注入块。"""
    texts: set[str] = set()
    for message in messages:
        content = message.get("content") if isinstance(message, dict) else None
        if not isinstance(content, list):
            continue
        for block in content:
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                texts.add(block["text"])
    return texts


def _conversation_from(
    messages: list[dict[str, Any]], *, skip_texts: set[str] | None = None
) -> list[dict[str, Any]]:
    """只留对话文字：用户问题、assistant 回答，其余块全部丢掉。

    跳过 skip_texts（记忆注入块的正文）；相邻同角色按既有规则合并。
    """
    skip = skip_texts or set()
    result: list[dict[str, Any]] = []
    for message in messages:
        if not isinstance(message, dict):
            continue
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        content = message.get("content")
        if not isinstance(content, list):
            continue
        blocks: list[dict[str, Any]] = []
        for block in content:
            if not isinstance(block, dict) or block.get("type") != "text":
                continue
            text = block.get("text")
            if not isinstance(text, str) or not text.strip():
                continue
            if text in skip:
                continue
            blocks.append({"type": "text", "text": text})
        if blocks:
            append_message(result, {"role": role, "content": blocks})
    return result
