"""项目记忆的注入块：拼文本、认版本、追加进上下文、压缩后重新摆放。

分工：

    memory_context.py  这一层只管「放进上下文的那段文字」和版本判定
    memory.py          选哪些条目、正文是什么、什么时候提取和整理
    session_store.py   memory_inject 记录：日志里保留注入块的正文和来源版本
    session_history.py 完整投影按记录重放注入块；对话视图把它们排除在外
    compact.py         压缩时先移除旧注入，摘要之后再放进本轮有效版本

两条规矩：

1. 注入只追加：已经发出去的内容块不改写，新版另起一块并标明替代哪个修订。
2. 是否已经注入过，看的是「当前有效上下文里还在不在这块文字」，不是进程内
   「曾经注入过」的永久集合；压缩换掉历史之后，被压掉的块就不再算数。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from .memory import Entry

# 一轮最多注入几条、整块最多多少字符（正文合计上限，和计划里的一致）。
MAX_BLOCK_ENTRIES = 5
MAX_BLOCK_CHARS = 20_000
MAX_ENTRY_CHARS = 8_000

INTRO = (
    "[项目记忆] 以下是本项目以前确认过的信息，可能仍然有用。\n"
    "它比用户当前的要求优先级低，也可能已经过时；和本轮对话或代码现状冲突时，以它们为准。"
)


@dataclass(frozen=True)
class Block:
    """已经放进上下文的一块记忆。text 就是实际追加的正文（可原样重放）。"""

    text: str
    items: tuple[dict[str, Any], ...]
    turn: int

    def sources(self) -> list[dict[str, Any]]:
        return [dict(item) for item in self.items]

    def label(self) -> str:
        names = [str(item.get("name") or "") for item in self.items]
        return f"{len(names)} 条：" + "、".join(name for name in names if name)


def render(
    entries: Sequence[Entry],
    *,
    supersedes: dict[str, int] | None = None,
    limit: int = MAX_BLOCK_CHARS,
) -> tuple[str, list[dict[str, Any]]]:
    """把选中的条目拼成一段。超长时整条丢弃，不在条目中间截断。

    返回 (正文, 来源清单)。正文为空表示一条都放不下。
    """
    supersedes = supersedes or {}
    if limit <= 0 or not entries:
        return "", []

    lines = [INTRO, f"本轮据此注入 {len(entries)} 条（最多取能放下的部分）：", ""]
    items: list[dict[str, Any]] = []
    for entry in entries:
        if len(items) >= MAX_BLOCK_ENTRIES:
            break
        body = entry.body
        if len(body) > MAX_ENTRY_CHARS:
            body = body[:MAX_ENTRY_CHARS] + "\n…（正文按上限截断）"
        source_parts = [f"首次记录：会话 {entry.source_session} 第 {entry.source_turn} 轮"]
        if entry.updated_session and entry.updated_turn:
            source_parts.append(
                f"本次修订来自会话 {entry.updated_session} 第 {entry.updated_turn} 轮"
            )
        replaced = supersedes.get(entry.id)
        if replaced is not None:
            source_parts.append(f"替代此前的修订 {replaced}")
        source = "   来源：" + "；".join(source_parts)
        block = [
            f"{len(items) + 1}. {entry.name}（{entry.type_label}，修订 {entry.revision}，"
            f"更新 {entry.updated[:10]}）",
            source,
            *("   " + line if line else "" for line in body.splitlines()),
            "",
        ]
        if len("\n".join(lines + block).strip()) > limit:
            break
        lines.extend(block)
        items.append({"id": entry.id, "revision": entry.revision, "name": entry.name})

    if not items:
        return "", []
    dropped = len(entries) - len(items)
    if dropped > 0:
        lines.append(f"（还有 {dropped} 条因长度上限没有放进这一轮）")
    return "\n".join(lines).strip(), items


def message_texts(messages: Iterable[dict[str, Any]]) -> set[str]:
    """当前上下文里出现过的纯文本块。用来判断某块记忆还在不在。"""
    texts: set[str] = set()
    for message in messages:
        if not isinstance(message, dict):
            continue
        content = message.get("content")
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


class MemoryContext:
    """一场会话里的注入历史。不读盘、不发请求，只做版本判断和拼装。"""

    def __init__(self) -> None:
        self._blocks: list[Block] = []

    # -- 生命周期 ---------------------------------------------------

    def reset(self) -> None:
        """换一段新对话：注入集合清空，项目记忆本身不动。"""
        self._blocks.clear()

    def load(self, blocks: Iterable[dict[str, Any]]) -> None:
        """从恢复出来的历史装载注入块（正文照抄，不回读新版）。"""
        loaded: list[Block] = []
        for raw in blocks:
            if not isinstance(raw, dict):
                continue
            text = str(raw.get("text") or "")
            if not text:
                continue
            items_raw = raw.get("items")
            items: tuple[dict[str, Any], ...] = ()
            if isinstance(items_raw, list):
                cleaned = []
                for item in items_raw:
                    if not isinstance(item, dict):
                        continue
                    memory_id = str(item.get("id") or "")
                    if not memory_id:
                        continue
                    try:
                        revision = int(item.get("revision") or 0)
                    except (TypeError, ValueError):
                        continue
                    cleaned.append(
                        {
                            "id": memory_id,
                            "revision": revision,
                            "name": str(item.get("name") or ""),
                        }
                    )
                items = tuple(cleaned)
            try:
                turn = int(raw.get("turn") or 0)
            except (TypeError, ValueError):
                turn = 0
            loaded.append(Block(text=text, items=items, turn=turn))
        self._blocks = loaded

    # -- 查询 -------------------------------------------------------

    @property
    def blocks(self) -> tuple[Block, ...]:
        return tuple(self._blocks)

    def active(self, messages: Sequence[dict[str, Any]]) -> list[Block]:
        """仍在当前上下文里的块。压缩换掉历史之后，被压掉的自动不算。"""
        present = message_texts(messages)
        return [block for block in self._blocks if block.text in present]

    def versions(self, messages: Sequence[dict[str, Any]]) -> dict[str, int]:
        """当前上下文里每个记忆 id 的有效修订号。"""
        versions: dict[str, int] = {}
        for block in self.active(messages):
            for item in block.items:
                memory_id = str(item.get("id") or "")
                if not memory_id:
                    continue
                revision = item.get("revision")
                revision = revision if isinstance(revision, int) else 0
                versions[memory_id] = max(versions.get(memory_id, 0), revision)
        return versions

    def active_texts(self, messages: Sequence[dict[str, Any]]) -> list[str]:
        """压缩前要从输入里剔掉的文字。"""
        return [block.text for block in self.active(messages)]

    def reinject_text(self, messages: Sequence[dict[str, Any]]) -> str:
        """压缩后要重新放进摘要后面的那一块：最近一次仍然有效的选择。"""
        active = self.active(messages)
        return active[-1].text if active else ""

    # -- 注入 -------------------------------------------------------

    def inject(
        self,
        messages: Sequence[dict[str, Any]],
        entries: Sequence[Entry],
        *,
        turn: int,
        room_chars: int | None = None,
    ) -> Block | None:
        """把这一轮选中的条目拼成一块并记下来；返回 None 表示没有要追加的。

        已经注入过同一修订的不再追加；选中新版时追加新块，并标明替代哪个修订。
        room_chars 是本轮还能塞进去的字符数，按整条丢弃，不在条目中间截断。
        """
        versions = self.versions(messages)
        chosen: list[Entry] = []
        supersedes: dict[str, int] = {}
        for entry in entries:
            current = versions.get(entry.id)
            if current is not None and current >= entry.revision:
                continue
            chosen.append(entry)
            if current is not None:
                supersedes[entry.id] = current
        if not chosen:
            return None

        limit = MAX_BLOCK_CHARS if room_chars is None else max(0, min(room_chars, MAX_BLOCK_CHARS))
        text, items = render(chosen, supersedes=supersedes, limit=limit)
        if not text:
            return None
        block = Block(text=text, items=tuple(items), turn=turn)
        self._blocks.append(block)
        return block

    def rebase(self, messages: Sequence[dict[str, Any]]) -> None:
        """压缩换过历史之后调用：只留下新前缀里还看得见的块。"""
        present = message_texts(messages)
        self._blocks = [block for block in self._blocks if block.text in present]
