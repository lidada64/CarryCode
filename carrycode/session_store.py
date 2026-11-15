"""会话文件：一个会话一个 JSONL，追加写，跨进程一把锁。

分工：

    session_store.py    会话目录、ID、锁、追加写、读取与格式校验（不认识模型和终端）
    session_history.py  把读出来的记录投影成模型 messages 和给人看的对话（不碰文件）
    __main__.py         装配：开会话、把循环里发生的事写下来、恢复后交给渲染

文件格式：每行一个 JSON 对象，公共字段 `v`（格式版本）和 `type`，
除首行会话头外都带 `turn`（会话内递增整数）。

    {"v":1,"type":"session","id":"...","cwd":"...","created_at":"..."}
    {"v":1,"type":"message","turn":1,"message":{"role":"user","content":[...]}}
    {"v":1,"type":"message","turn":1,"message":{"role":"assistant","content":[...]}}
    {"v":1,"type":"tool_start","turn":1,"tool_use_id":"a"}
    {"v":1,"type":"tool_result","turn":1,"result":{"type":"tool_result",...}}
    {"v":1,"type":"memory_inject","turn":1,"text":"[项目记忆] …","items":[{"id":"m-…","revision":1,"name":"…"}]}
    {"v":1,"type":"turn_end","turn":1,"outcome":"completed"}

记录类型的语义（消息怎么配对、展示成什么样）在 session_history.py；
这里只保证“写进去的行能被原样读回来”，以及坏了的时候说清楚第几行坏了。

两个不显然的决定：

- 锁是独立的 `<id>.lock` 文件加操作系统文件锁，不是看锁文件在不在。
  进程被杀时操作系统会释放锁，残留的锁文件不影响下一次打开；
  同一会话只能有一个写入者，第二个会被明确拒绝，而不是悄悄换一个新会话。
- 文件末尾如果是半行（进程在写一行的中途被杀），打开写入前会把它原样
  抄到 `<id>.jsonl.broken-tail`，再把主文件截到最后一个换行——绝不在半行后面接着写。
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import sys
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

# 格式版本。改动记录形状时加一，旧版本会被拒绝读取而不是猜着用。
SCHEMA_VERSION = 1

SESSION_TYPES = (
    "session",
    "message",
    "tool_start",
    "tool_result",
    "turn_end",
    "compact",
    "recovery",
    "memory_inject",
)
OUTCOMES = ("completed", "incomplete", "interrupted")
SYNTHETIC_STATES = ("unknown", "not_started")

# 会话 ID 就是文件名：只认这一种形状，别的一律拒绝，避免路径穿越。
SESSION_ID_RE = re.compile(r"^[0-9]{8}-[0-9]{6}-[0-9a-f]{8}$")

# 会话目录的环境变量覆盖：测试和演示要一个干净的目录，不去碰用户的家目录。
SESSION_DIR_ENV = "CARRYCODE_SESSION_DIR"


class SessionError(RuntimeError):
    """会话文件读写失败。消息直接给人看，要说清哪个文件、哪一行。"""


class SessionLocked(SessionError):
    """这个会话已经被另一个进程打开着。"""


class SessionCorrupt(SessionError):
    """文件内容不是合法的会话记录。"""


@dataclass(frozen=True)
class Record:
    """一行记录和它的行号。行号只用于报错，不写回文件。"""

    line: int
    data: dict[str, Any]


@dataclass(frozen=True)
class ReadResult:
    """一次读取的结果。

    truncated_tail 是文件末尾那半行原文（没解析成功），needs_newline 表示
    最后一行是完整 JSON 但少了换行。tail_offset 是半行开始处的字节位置。
    """

    records: list[Record]
    truncated_tail: str = ""
    needs_newline: bool = False
    tail_offset: int = 0


@dataclass(frozen=True)
class SessionSummary:
    """/sessions 要用的东西：不展开整份记录，只挑展示需要的。"""

    id: str
    path: Path
    created_at: str = ""
    first_prompt: str = ""
    turns: int = 0
    unfinished: bool = False
    problem: str = ""


# ---------------------------------------------------------------------------
# 目录与 ID
# ---------------------------------------------------------------------------


def default_root() -> Path:
    """会话根目录：默认在用户私有目录，测试和演示可以用环境变量换掉。"""
    override = os.environ.get(SESSION_DIR_ENV, "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".carrycode" / "sessions"


def normalize_path(path: str | Path) -> str:
    """工作目录的比较口径：绝对、展开、真实路径、大小写按平台归一。"""
    return os.path.normcase(os.path.realpath(os.path.abspath(str(path))))


def workspace_key(workspace: str | Path) -> str:
    """工作目录的稳定短哈希：同一个目录永远同一个名字，不同目录不互相看见。"""
    digest = hashlib.sha256(normalize_path(workspace).encode("utf-8")).hexdigest()
    return digest[:16]


def new_session_id(now: float | None = None) -> str:
    """可排序的会话 ID：本地时间 + 随机尾巴，避免同一秒内撞车。"""
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(now))
    return f"{stamp}-{uuid.uuid4().hex[:8]}"


# ---------------------------------------------------------------------------
# 记录构造：格式只在这里拼，写的人不用记字段名
# ---------------------------------------------------------------------------


def session_header(session_id: str, workspace: str | Path, model: str = "") -> dict[str, Any]:
    """首行：ID、规范化工作目录、创建时间。不放任何凭据。"""
    header: dict[str, Any] = {
        "type": "session",
        "id": session_id,
        "cwd": str(Path(workspace).resolve()),
        "created_at": datetime.now().astimezone().isoformat(timespec="seconds"),
    }
    if model:
        header["model"] = model
    return header


def message_record(turn: int, message: dict[str, Any], *, internal: str | None = None) -> dict[str, Any]:
    """一条完整的 API 消息（用户提问、assistant 原始 blocks、保留下来的收尾消息）。

    `internal` 标记这条消息是程序自己塞进上下文的（综合／收尾请求），
    展示时不当成用户聊天，但恢复模型上下文时必须原样保留。
    """
    record: dict[str, Any] = {"type": "message", "turn": turn, "message": copy.deepcopy(message)}
    if internal:
        record["internal"] = str(internal)
    return record


def tool_start_record(turn: int, call: dict[str, Any]) -> dict[str, Any]:
    """工具调用进入执行边界：写在真正执行它之前。只有 ID，入参在 assistant 消息里。"""
    return {"type": "tool_start", "turn": turn, "tool_use_id": str(call.get("id") or "")}


def tool_result_record(turn: int, result: dict[str, Any]) -> dict[str, Any]:
    """一条原始的 tool_result block。"""
    return {"type": "tool_result", "turn": turn, "result": copy.deepcopy(result)}


def turn_end_record(turn: int, outcome: str) -> dict[str, Any]:
    return {"type": "turn_end", "turn": turn, "outcome": outcome}


def recovery_record(turn: int, states: Iterable[tuple[str, str]]) -> dict[str, Any]:
    """恢复时补齐的合成结果：写明哪些调用没结果、当时是“未知”还是“没开始”。

    它不是真实的工具返回；下次恢复照这份清单重建，结果始终一致，也不会把
    “未知”升级成“已执行／未执行”的事实。turn_end(interrupted) 紧随其后。
    """
    return {
        "type": "recovery",
        "turn": turn,
        "synthetic": [
            {"tool_use_id": str(tool_use_id), "state": str(state)}
            for tool_use_id, state in states
        ],
    }


def compact_record(turn: int, messages: list[dict[str, Any]]) -> dict[str, Any]:
    """把模型可见历史替换成这份完整快照。"""
    return {"type": "compact", "turn": turn, "messages": copy.deepcopy(messages)}


def memory_inject_record(
    turn: int, text: str, items: Iterable[dict[str, Any]]
) -> dict[str, Any]:
    """一块追加进上下文的项目记忆：正文照抄，来源只记 id、修订号和名字。

    注入块的身份由记录结构决定，不靠用户可伪造的文本前缀。日志里保留实际正文和
    来源版本，追溯得到；恢复会话时只回放对话文字，记忆下一轮重新筛选。
    """
    return {
        "type": "memory_inject",
        "turn": turn,
        "text": str(text),
        "items": [
            {
                "id": str(item.get("id") or ""),
                "revision": int(item.get("revision") or 0),
                "name": str(item.get("name") or ""),
            }
            for item in items
        ],
    }


# ---------------------------------------------------------------------------
# 读取与校验
# ---------------------------------------------------------------------------


def read_records(path: str | Path) -> ReadResult:
    """按行读整份文件，顺带做格式校验。

    中间任何一行不是合法 JSON、版本不认识、缺字段，都抛 SessionCorrupt 并带上行号。
    只有“末尾半行”是例外：原文件不动，把这段文字交回去让调用方处理。
    """
    target = Path(path)
    try:
        raw = target.read_bytes()
    except OSError as error:
        raise SessionError(f"读不了会话文件 {target}：{error}") from None
    if not raw:
        raise SessionCorrupt(f"会话文件是空的：{target}")

    complete = raw.endswith(b"\n")
    parts = raw.split(b"\n")
    full = parts[:-1]  # 以换行结尾的完整行；最后一段要么是空串（文件以换行结尾）要么是半行
    tail = None if complete else parts[-1]

    records: list[Record] = []
    previous_turn = 0
    for index, chunk in enumerate(full, start=1):
        data = _parse_line(chunk, index, target)
        previous_turn = _check_record(data, index, target, previous_turn)
        records.append(Record(index, data))

    truncated = ""
    needs_newline = False
    tail_offset = len(raw)
    if tail is not None:
        line_no = len(full) + 1
        try:
            data = json.loads(tail.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            truncated = tail.decode("utf-8", "replace")
            tail_offset = len(raw) - len(tail)
        else:
            if not isinstance(data, dict):
                raise SessionCorrupt(f"{target} 第 {line_no} 行：一行必须是一个 JSON 对象")
            previous_turn = _check_record(data, line_no, target, previous_turn)
            records.append(Record(line_no, data))
            needs_newline = True

    if not records:
        raise SessionCorrupt(f"会话文件里没有一条完整记录：{target}")
    return ReadResult(records, truncated, needs_newline, tail_offset)


def _parse_line(chunk: bytes, line_no: int, path: Path) -> Any:
    try:
        return json.loads(chunk.decode("utf-8"))
    except UnicodeDecodeError:
        raise SessionCorrupt(f"{path} 第 {line_no} 行不是 UTF-8") from None
    except json.JSONDecodeError as error:
        raise SessionCorrupt(f"{path} 第 {line_no} 行不是合法 JSON：{error.msg}") from None


def _check_record(data: Any, line_no: int, path: Path, previous_turn: int) -> int:
    """检查公共字段，返回这一行的 turn（会话头返回上一轮的 turn）。"""
    if not isinstance(data, dict):
        raise SessionCorrupt(f"{path} 第 {line_no} 行：一条记录必须是一个 JSON 对象")
    version = data.get("v")
    if version != SCHEMA_VERSION or isinstance(version, bool):
        raise SessionCorrupt(
            f"{path} 第 {line_no} 行：不认识的格式版本 {version!r}（本程序只认 {SCHEMA_VERSION}）"
        )
    kind = data.get("type")
    if kind not in SESSION_TYPES:
        raise SessionCorrupt(f"{path} 第 {line_no} 行：不认识的记录类型 {kind!r}")
    if kind == "session":
        return previous_turn
    turn = data.get("turn")
    if not isinstance(turn, int) or isinstance(turn, bool) or turn < 1:
        raise SessionCorrupt(f"{path} 第 {line_no} 行：turn 必须是正整数，现在是 {turn!r}")
    if turn < previous_turn:
        raise SessionCorrupt(f"{path} 第 {line_no} 行：轮次倒退了（{turn} 在 {previous_turn} 之后）")
    return turn


def _check_new_record(record: dict[str, Any]) -> None:
    """写之前检查自己拼的记录：漏字段要在落盘前就报错。"""
    kind = record.get("type")
    if kind not in SESSION_TYPES or kind == "session":
        raise ValueError(f"不能追加这种记录：{kind!r}")
    turn = record.get("turn")
    if not isinstance(turn, int) or isinstance(turn, bool) or turn < 1:
        raise ValueError(f"记录缺合法的 turn：{turn!r}")
    if kind == "message":
        message = record.get("message")
        if not isinstance(message, dict) or message.get("role") not in ("user", "assistant"):
            raise ValueError("message 记录缺合法的 message.role")
        if not isinstance(message.get("content"), list):
            raise ValueError("message 记录缺 message.content 列表")
        internal = record.get("internal")
        if internal is not None and not isinstance(internal, str):
            raise ValueError("internal 标记必须是字符串")
    elif kind == "tool_start":
        if not record.get("tool_use_id"):
            raise ValueError("tool_start 记录缺 tool_use_id")
    elif kind == "tool_result":
        result = record.get("result")
        if not isinstance(result, dict) or result.get("type") != "tool_result":
            raise ValueError("tool_result 记录缺合法的 result block")
    elif kind == "turn_end":
        if record.get("outcome") not in OUTCOMES:
            raise ValueError(f"不认识的结束状态：{record.get('outcome')!r}")
    elif kind == "compact":
        if not isinstance(record.get("messages"), list):
            raise ValueError("compact 记录缺 messages 列表")
    elif kind == "memory_inject":
        if not isinstance(record.get("text"), str) or not record["text"].strip():
            raise ValueError("memory_inject 记录缺 text")
        items = record.get("items")
        if not isinstance(items, list):
            raise ValueError("memory_inject 记录缺 items 列表")
        for entry in items:
            if not isinstance(entry, dict) or not entry.get("id"):
                raise ValueError("memory_inject 记录里的条目缺 id")
            revision = entry.get("revision")
            if not isinstance(revision, int) or isinstance(revision, bool) or revision < 1:
                raise ValueError("memory_inject 记录里的修订号必须是正整数")
    elif kind == "recovery":
        entries = record.get("synthetic")
        if not isinstance(entries, list):
            raise ValueError("recovery 记录缺 synthetic 列表")
        for entry in entries:
            if not isinstance(entry, dict) or not entry.get("tool_use_id"):
                raise ValueError("recovery 记录里的条目缺 tool_use_id")
            if entry.get("state") not in SYNTHETIC_STATES:
                raise ValueError(f"recovery 记录里不认识的状态：{entry.get('state')!r}")


def _repair_tail(path: Path, result: ReadResult) -> str:
    """把末尾半行隔离到旁路文件，再把主文件截回最后一个换行。

    必须在持有写锁时调用：否则可能把另一个进程刚写的一行当成半行截掉。
    """
    if result.truncated_tail:
        sidecar = path.with_name(path.name + ".broken-tail")
        try:
            with open(sidecar, "a", encoding="utf-8", newline="\n") as handle:
                handle.write(result.truncated_tail + "\n")
                handle.flush()
                os.fsync(handle.fileno())
            with open(path, "r+b") as handle:
                handle.truncate(result.tail_offset)
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as error:
            raise SessionError(f"修不了会话文件末尾的半行 {path}：{error}") from None
        return result.truncated_tail
    if result.needs_newline:
        try:
            with open(path, "ab") as handle:
                handle.write(b"\n")
                handle.flush()
                os.fsync(handle.fileno())
        except OSError as error:
            raise SessionError(f"补不了会话文件末行的换行 {path}：{error}") from None
    return ""


def _header_of(records: list[Record], session_id: str, workspace: Path) -> dict[str, Any]:
    """首行必须是本会话的会话头，并且确实属于当前工作目录。"""
    header = records[0].data
    if header.get("type") != "session":
        raise SessionCorrupt(f"第 1 行不是会话头（type={header.get('type')!r}）")
    if header.get("id") != session_id:
        raise SessionCorrupt(
            f"会话头里的 ID（{header.get('id')!r}）和文件名（{session_id}）不一致"
        )
    cwd = header.get("cwd")
    if not isinstance(cwd, str) or not cwd:
        raise SessionCorrupt("会话头缺 cwd")
    if normalize_path(cwd) != normalize_path(workspace):
        raise SessionError(
            f"会话 {session_id} 属于工作目录 {cwd}，不是当前目录 {workspace}"
        )
    return header


# ---------------------------------------------------------------------------
# 跨进程锁：一个会话同一时间只有一个写入者
# ---------------------------------------------------------------------------


class _FileLock:
    """<id>.lock 上的操作系统文件锁。

    Windows 用 msvcrt 的字节区间锁，POSIX 用 flock；两边都是“进程没了自动释放”。
    锁文件留着不删：删掉会让“打开锁文件”和“加锁”之间出现空档。
    """

    def __init__(self, path: Path) -> None:
        self.path = path
        self._handle = None
        self._locked = False

    def acquire(self) -> None:
        try:
            handle = open(self.path, "a+b")
        except OSError as error:
            raise SessionError(f"打不开会话锁文件 {self.path}：{error}") from None
        try:
            # msvcrt 要锁至少一个字节，空文件先补一个；POSIX 不看文件大小。
            handle.seek(0, os.SEEK_END)
            if handle.tell() == 0:
                handle.write(b"0")
                handle.flush()
            handle.seek(0)
            _lock_handle(handle)
        except OSError:
            handle.close()
            raise SessionLocked(
                f"会话正被另一个进程占用（锁文件：{self.path}）。关掉那个 CarryCode 再试。"
            ) from None
        self._handle = handle
        self._locked = True

    def release(self) -> None:
        if self._handle is None:
            return
        try:
            if self._locked:
                self._handle.seek(0)
                _unlock_handle(self._handle)
        except OSError:
            pass
        try:
            self._handle.close()
        except OSError:
            pass
        self._handle = None
        self._locked = False


if sys.platform == "win32":  # pragma: no cover - 平台分支，两边各有测试覆盖
    import msvcrt

    def _lock_handle(handle) -> None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)

    def _unlock_handle(handle) -> None:
        msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)

else:  # pragma: no cover - 平台分支
    import fcntl

    def _lock_handle(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

    def _unlock_handle(handle) -> None:
        fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


# ---------------------------------------------------------------------------
# 会话文件：持锁的写入者
# ---------------------------------------------------------------------------


class SessionLog:
    """一个已打开的会话文件：持有写锁，只追加。

    生命周期就是锁的生命周期：close() 之后别的进程才能打开它。
    """

    def __init__(
        self,
        *,
        directory: Path,
        path: Path,
        header: dict[str, Any],
        lock: _FileLock,
        records: list[Record],
        repaired_tail: str = "",
    ) -> None:
        self.directory = directory
        self.path = path
        self.header = header
        self.repaired_tail = repaired_tail
        self._lock = lock
        self._next_turn = _last_turn(records) + 1
        self._written_turn = _last_turn(records)
        self._broken = ""
        # 跨进程靠文件锁，进程内靠这把普通锁：以后主线程和别的线程都可能写。
        self._write_lock = threading.Lock()
        try:
            self._append = open(path, "ab")
            self._offset = path.stat().st_size
        except OSError as error:
            lock.release()
            raise SessionError(f"打不开会话文件 {path}：{error}") from None

    # -- 读 ---------------------------------------------------------

    @property
    def id(self) -> str:
        return str(self.header["id"])

    @property
    def next_turn(self) -> int:
        return self._next_turn

    def begin_turn(self) -> int:
        """给下一轮分配轮次号。一轮里所有记录共用它。"""
        turn = self._next_turn
        self._next_turn += 1
        return turn

    def read(self) -> list[Record]:
        """重新读一遍磁盘（恢复、以及中断后对齐内存都用它）。"""
        with self._write_lock:
            return read_records(self.path).records

    # -- 写 ---------------------------------------------------------

    def append(self, record: dict[str, Any], *, sync: bool = True) -> None:
        """追加一条记录：先拼完整一行，再写、flush、fsync。

        返回之前这一行已经落盘；失败抛 SessionError，调用方必须停止后续工具。
        失败后会把文件截回上一行末尾再抛错——不然下一次追加就接在半行后面了。
        """
        with self._write_lock:
            self._append_now(record, sync=sync)

    def _append_now(self, record: dict[str, Any], *, sync: bool) -> None:
        if self._append is None:
            raise SessionError(f"会话文件已停止写入（{self.path}）：{self._broken}")
        data = {"v": SCHEMA_VERSION, **record}
        data["v"] = SCHEMA_VERSION  # 版本只由这里写，调用方带的 v 一律盖掉
        _check_new_record(data)
        turn = int(data["turn"])
        if turn < self._written_turn:
            raise ValueError(f"轮次倒退了：{turn} 在 {self._written_turn} 之后")
        encoded = (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        try:
            self._append.write(encoded)
            self._append.flush()
            if sync:
                os.fsync(self._append.fileno())
        except OSError as error:
            self._recover()
            raise SessionError(f"保存会话失败（{self.path}）：{error}") from None
        self._offset += len(encoded)
        self._written_turn = turn

    def _recover(self) -> None:
        """一次写失败之后，把文件截回上一行末尾，重新打开追加句柄。

        截断成功就还能继续写；截断也失败就把会话标记成停止写入——
        绝不在可能已经半行的文件后面接着追加。
        """
        try:
            self._append.close()
        except OSError:
            pass
        try:
            with open(self.path, "r+b") as handle:
                handle.truncate(self._offset)
                handle.flush()
                try:
                    os.fsync(handle.fileno())
                except OSError:
                    pass  # 截断本身已经完成，fsync 失败不影响文件结构
            self._append = open(self.path, "ab")
        except OSError as error:
            self._append = None
            self._broken = str(error)

    # -- 关闭 -------------------------------------------------------

    def close(self) -> None:
        with self._write_lock:
            if self._append is not None:
                try:
                    self._append.close()
                except OSError:
                    pass
                self._append = None
        self._lock.release()

    def __enter__(self) -> "SessionLog":
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()


def _last_turn(records: list[Record]) -> int:
    """已经写进文件的最后一个轮次号；空会话是 0。"""
    turns = [r.data["turn"] for r in records if r.data.get("type") != "session"]
    return max(turns, default=0)


# ---------------------------------------------------------------------------
# 会话目录：创建、打开、列出来
# ---------------------------------------------------------------------------


class SessionStore:
    """某个工作目录下的会话集合（<root>/<workspace-hash>/<id>.jsonl）。"""

    def __init__(self, workspace: str | Path, root: str | Path | None = None) -> None:
        self.workspace = Path(workspace)
        self.root = Path(root).expanduser() if root is not None else default_root()
        self.directory = self.root / workspace_key(self.workspace)

    # -- 创建 / 打开 ------------------------------------------------

    def create(self, *, model: str = "") -> SessionLog:
        """新会话：唯一文件名 + 独占创建，写会话头，持锁返回。"""
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError as error:
            raise SessionError(f"建不了会话目录 {self.directory}：{error}") from None

        for _attempt in range(5):
            session_id = new_session_id()
            path = self.directory / f"{session_id}.jsonl"
            lock = _FileLock(self.directory / f"{session_id}.lock")
            lock.acquire()
            try:
                descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            except FileExistsError:
                lock.release()
                continue
            except OSError as error:
                lock.release()
                raise SessionError(f"建不了会话文件 {path}：{error}") from None

            header = session_header(session_id, self.workspace, model)
            try:
                with os.fdopen(descriptor, "wb") as handle:
                    handle.write(_encode({"v": SCHEMA_VERSION, **header}))
                    handle.flush()
                    os.fsync(handle.fileno())
                return SessionLog(
                    directory=self.directory,
                    path=path,
                    header=header,
                    lock=lock,
                    records=[Record(1, {"v": SCHEMA_VERSION, **header})],
                )
            except OSError as error:
                lock.release()
                raise SessionError(f"写不了会话头 {path}：{error}") from None

        raise SessionError("建会话文件连续撞名，换一次再试")

    def open(self, session_id: str) -> SessionLog:
        """打开已有会话：先拿写锁，再读、校验；末尾半行会在持锁状态下修掉。"""
        path = self.path_of(session_id)
        lock = _FileLock(self.directory / f"{session_id}.lock")
        lock.acquire()
        try:
            result = read_records(path)
            header = _header_of(result.records, session_id, self.workspace)
            repaired = ""
            if result.truncated_tail or result.needs_newline:
                repaired = _repair_tail(path, result)
                result = read_records(path)
                header = _header_of(result.records, session_id, self.workspace)
        except BaseException:
            lock.release()
            raise
        return SessionLog(
            directory=self.directory,
            path=path,
            header=header,
            lock=lock,
            records=result.records,
            repaired_tail=repaired,
        )

    def path_of(self, session_id: str) -> Path:
        """ID → 文件。ID 形状不对直接拒，不去拼可疑的路径。"""
        if not isinstance(session_id, str) or not SESSION_ID_RE.match(session_id):
            raise SessionError(f"会话 ID 格式不对：{session_id!r}（可以在 /sessions 里看）")
        path = self.directory / f"{session_id}.jsonl"
        if not path.is_file():
            raise SessionError(f"当前工作目录下找不到会话 {session_id}（{self.directory}）")
        return path

    # -- 列出来 -----------------------------------------------------

    def list(self) -> list[SessionSummary]:
        """当前工作目录的会话，按 ID（也就是创建时间）从新到旧。

        列表不加锁：它只读首行和少量记录，可能撞上正在写入的会话，
        所以任何读不动的情况都收敛成一条带说明的摘要，而不是让 /sessions 崩掉。
        """
        try:
            paths = sorted(self.directory.glob("*.jsonl"))
        except OSError:
            return []
        summaries: list[SessionSummary] = []
        for path in paths:
            session_id = path.stem
            if not SESSION_ID_RE.match(session_id):
                continue
            summaries.append(self._summarize(path, session_id))
        summaries.sort(key=lambda item: item.id, reverse=True)
        return summaries

    def _summarize(self, path: Path, session_id: str) -> SessionSummary:
        try:
            result = read_records(path)
        except SessionError as error:
            return SessionSummary(id=session_id, path=path, problem=str(error))
        records = result.records
        header = records[0].data
        if header.get("type") != "session":
            return SessionSummary(id=session_id, path=path, problem="第一行不是会话头")
        if header.get("id") != session_id:
            return SessionSummary(id=session_id, path=path, problem="会话头和文件名对不上")
        turns = sorted({r.data["turn"] for r in records if r.data.get("type") != "session"})
        ended = {r.data["turn"] for r in records if r.data.get("type") == "turn_end"}
        unfinished = bool(turns) and turns[-1] not in ended
        problem = ""
        if result.truncated_tail:
            problem = "文件末尾有半行，恢复时会隔离"
        return SessionSummary(
            id=session_id,
            path=path,
            created_at=str(header.get("created_at") or ""),
            first_prompt=_first_prompt(records),
            turns=len(turns),
            unfinished=unfinished,
            problem=problem,
        )


def _first_prompt(records: list[Record]) -> str:
    """第一个用户问题（综合／收尾这类内部请求不算）。"""
    for record in records:
        data = record.data
        if data.get("type") != "message" or data.get("internal"):
            continue
        message = data.get("message") or {}
        if message.get("role") != "user":
            continue
        text = _text_of(message.get("content"))
        if text:
            return _clip(text, 60)
    return ""


def _text_of(content: Any) -> str:
    if not isinstance(content, list):
        return ""
    return " ".join(
        block["text"].strip()
        for block in content
        if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
    ).strip()


def _clip(text: str, limit: int) -> str:
    text = " ".join(text.split())
    if len(text) <= limit:
        return text
    return text[: limit - 1] + "…"


def _encode(data: dict[str, Any]) -> bytes:
    return (json.dumps(data, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
