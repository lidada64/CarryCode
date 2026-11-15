"""子 agent：内存里的记录、线程、独立消息、状态和收尾。

一场会话一个 SubAgentManager，最多 MAX_CONCURRENT 个 worker 同时跑。
worker 复用主 agent 的 agent_loop 和同一份 Model（也就共用一把请求锁），
但消息、system、工具清单都是自己的一份，碰不到主对话和计划。

分工：

    subagents.py   记录、线程、等待与关闭、报告拼装
    agent_loop.py  worker 跑的循环（和主 agent 同一个）
    model.py       一次请求（主、子共用一把锁）
    tools/         四个管理工具只做参数校验，状态全在这里

线程模型：

    spawn 之后主线程立刻返回；worker 在自己的线程里跑，退出时 set 一下 done 事件。
    主线程只在两处等 worker：wait_agent 工具和回合收尾。等的时候不持锁——
    拿着锁等线程，worker 结束时拿不到锁就是死锁。

关闭：

    给 cancel 置位，worker 在「下一个请求之前」「等模型锁的时候」看它；
    已经在路上的同步请求没法强杀，只能等它返回或超时，所以 close 会一直等线程真的退出。
    线程是 daemon：正常退出前 close_all 会等它们收干净；真被强杀时也不拖着进程。

审批：

    worker 拿的是另一份 Permissions（asker=None）。读工作区里的文件和 Skill 根目录
    不问；需要问的（比如读别的工作区外路径）一律拒——后台线程不该抢终端的输入。
    白名单在 schema 和执行层各拦一次：模型伪造别的工具名也进不了 dispatch；
    load_skill 走单独一条路，只认这一轮的白名单视图。
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from . import agent_loop, skills
from .permissions import Permissions
from .skill_context import with_worker_skill_context
from .tools import TOOLS, dispatch, load_skill
from .tools.base import truncate_output

MAX_CONCURRENT = 3  # 同时最多几个 worker
# 一个 worker 最多几次模型请求。20 步在真实项目里很容易撞上：locate → 读几处 →
# 再定位，一个中等范围的调查就能用掉一半。放宽到 40，同时靠提示词把任务切小。
WORKER_MAX_STEPS = 40

# 交给主 agent 的报告上限。报告再长也进不了主上下文多少价值，
# 截到 4,000 字符（约 1,300 token），剩下的只是过程。
WORKER_MAX_REPORT_CHARS = 4_000

# worker 直接交给 dispatch 的只读工具。load_skill 单列一条：
# 它要用这一轮的白名单视图，不能用主 agent 的 loader。
WORKER_TOOL_NAMES = ("read_file", "glob", "grep")
WORKER_SKILL_TOOL = load_skill.NAME

# 子 agent 能加载的 Skill：和工具白名单一样，是一张手写的名单。
# 名字不存在不算错，启动不会失败，只记一条诊断（见 set_catalog）。
WORKER_SKILL_NAMES = ("repo-orientation",)

WORKER_SCHEMAS = [
    {"name": name, **TOOLS[name]["schema"]} for name in WORKER_TOOL_NAMES
] + [{"name": WORKER_SKILL_TOOL, **TOOLS[WORKER_SKILL_TOOL]["schema"]}]

STATUS_RUNNING = "running"
STATUS_COMPLETED = "completed"
STATUS_FAILED = "failed"
STATUS_CLOSED = "closed"
TERMINAL_STATUSES = (STATUS_COMPLETED, STATUS_FAILED, STATUS_CLOSED)

STATUS_LABELS = {
    STATUS_COMPLETED: "完成",
    STATUS_FAILED: "失败",
    STATUS_CLOSED: "已关闭",
}

DEFAULT_WAIT_MS = 30_000


def worker_system(workspace: str, catalog: skills.Catalog | None = None, rules_text: str = "") -> str:
    """worker 的 system：只读、只干交给它的那一件事、最后交一份带证据的短报告。

    catalog 是这一轮的白名单视图：只写名字和简介，正文由 load_skill 按需读。
    rules_text 是主 agent 这一轮的固定规则快照：子 agent 继承规则，但不因此
    获得任何新的执行能力——只读限制和工具白名单照旧。

    提示词刻意把范围压小：worker 的上下文、步数和单次输出都有上限，任务一宽
    就容易在总结阶段撞 max_tokens，或者到步数上限还没收尾。
    """
    inheritance = (
        f"\n以上规则也约束你的做法，但不改变你的只读限制和工具白名单。\n"
        if rules_text.strip()
        else ""
    )
    prompt = f"""你是 CarryCode 派出的只读子 agent，只做调查，不改代码。

当前环境：
- 工作区：{workspace}

规则：
1. 只查用户消息里交给你的那一件事，不要顺手扩大范围。
2. 任务看起来比预想的大时，先停下并汇报已经查到的、以及还要查什么；不要自己接着扩大范围。
3. 先用 glob / grep 定位，再用 read_file 的 offset / limit 读相关片段；不要整份读大文件，也不要在报告里复述工具输出。
4. 只能用 read_file、glob、grep 和 load_skill 拿证据；调不了 bash，也改不了文件、起不了别的子 agent。
5. 结论要落到证据上：写清文件路径、行号，必要时只引必要的那几行原文。
6. 最后给一份短报告：结论（最多 4 条）、证据（路径:行号）、还没搞清的地方；整份报告控制在 800 字以内。
7. 不要说改过任何文件——改代码是主 agent 的事。用中文写。
"""
    if rules_text.strip():
        prompt = f"{prompt}\n{rules_text}{inheritance}"
    view = catalog if catalog is not None else skills.Catalog()
    return with_worker_skill_context(prompt, view)


@dataclass
class _Record:
    """一个 worker 的全部状态。字段只在 manager 的锁里改，done 事件除外。"""

    agent_id: str
    task: str
    turn: int
    catalog: skills.Catalog = field(default_factory=skills.Catalog)
    rules_text: str = ""
    status: str = STATUS_RUNNING
    result: str = ""
    error: str = ""
    delivered: bool = False
    cancel: threading.Event = field(default_factory=threading.Event)
    done: threading.Event = field(default_factory=threading.Event)
    thread: threading.Thread | None = None


class SubAgentManager:
    def __init__(
        self,
        *,
        model: Any,
        permissions: Permissions,
        workspace: str | Path | None = None,
        stats: Any = None,
        emit: Callable[[str], None] | None = None,
        max_concurrent: int = MAX_CONCURRENT,
        max_steps: int = WORKER_MAX_STEPS,
    ) -> None:
        self._model = model
        self._permissions = _worker_permissions(permissions)
        self._workspace = str(workspace or Path.cwd())
        self._stats = stats
        self._emit_event = emit
        self._max_concurrent = max_concurrent
        self._max_steps = max_steps
        self._lock = threading.Lock()
        self._records: dict[str, _Record] = {}
        self._next_id = 0
        self._turn = 0
        self._worker_catalog = skills.worker_catalog(skills.Catalog(), WORKER_SKILL_NAMES)
        self._rules_text = ""
        self._reported_missing: set[str] = set()

    # ------------------------------------------------------------------
    # 回合：记录按「哪个主回合创建」归档，收尾时只交付本回合的
    # ------------------------------------------------------------------

    def begin_turn(self) -> int:
        """主 agent 开一个新回合，返回它的编号。之后 spawn 都记在这个回合名下。"""
        with self._lock:
            self._turn += 1
            return self._turn

    def set_catalog(self, catalog: skills.Catalog) -> None:
        """主 agent 这一轮刷新完目录后调用：本轮 worker 用同一份快照（白名单视图）。

        白名单里不存在的名字只报一次：默认名单是 repo-orientation，大多数项目
        没有它，不该每一轮都刷一行诊断。
        """
        worker_catalog = skills.worker_catalog(catalog, WORKER_SKILL_NAMES)
        with self._lock:
            self._worker_catalog = worker_catalog
            fresh = [
                problem
                for problem in worker_catalog.problems
                if problem not in self._reported_missing
            ]
            self._reported_missing.update(fresh)
        for problem in fresh:
            self._emit(f"⚠ Skill：{problem}")

    def set_rules(self, rules_text: str) -> None:
        """主 agent 这一轮的固定规则快照。本轮起的 worker 都用它，之后改规则不影响在跑的。"""
        with self._lock:
            self._rules_text = str(rules_text or "")

    # ------------------------------------------------------------------
    # 给工具用的四个动作
    # ------------------------------------------------------------------

    def spawn(self, task: str) -> dict[str, Any]:
        """起一个 worker 并立刻返回它的快照；任务为空或并发满了抛 ValueError。"""
        task = str(task or "").strip()
        if not task:
            raise ValueError("task 不能为空：说清楚要子 agent 查什么。")

        with self._lock:
            if self._running_locked() >= self._max_concurrent:
                raise ValueError(
                    f"最多 {self._max_concurrent} 个子 agent 同时跑；"
                    "等一个结束，或者先 close_agent。"
                )
            self._next_id += 1
            record = _Record(
                agent_id=f"agent_{self._next_id}",
                task=task,
                turn=self._turn,
                catalog=self._worker_catalog,
                rules_text=self._rules_text,
            )
            self._records[record.agent_id] = record
            snapshot = self._public(record)

        # 启动提示要赶在线程真的跑起来之前发，顺序才对得上
        self._emit(f"→ 启动子 agent {record.agent_id}：{task}")
        record.thread = threading.Thread(
            target=self._run,
            args=(record,),
            name=record.agent_id,
            daemon=True,
        )
        record.thread.start()
        return snapshot

    def records(self) -> list[dict[str, Any]]:
        """本会话创建过的全部 worker（含报告和错误），按创建顺序。"""
        with self._lock:
            return [self._public(record) for record in self._records.values()]

    def wait(
        self, agent_ids: list[str], timeout_ms: int = DEFAULT_WAIT_MS
    ) -> tuple[bool, list[dict[str, Any]]]:
        """等这些 worker 全停，最多 timeout_ms 毫秒。

        返回 (是不是超时, 快照列表)。超时不动它们；已经到终态的记录顺便记为已交付。
        """
        with self._lock:
            records = [self._require(agent_id) for agent_id in agent_ids]

        deadline = time.monotonic() + max(0, timeout_ms) / 1000
        timed_out = False
        for record in records:
            if record.done.is_set():
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0 or not record.done.wait(remaining):
                timed_out = True
                break

        with self._lock:
            for record in records:
                if record.status in TERMINAL_STATUSES:
                    record.delivered = True
            return timed_out, [self._public(record) for record in records]

    def close(self, agent_id: str) -> dict[str, Any]:
        """请求关闭并等它真的退出，返回最终状态；已经不跑了的直接返回。

        和 wait 一样算「交给主 agent 了」：close_agent 的返回值里就带着最终状态
        （已经跑完的还带着报告），回合收尾时不该再注入一遍。
        """
        with self._lock:
            record = self._require(agent_id)
        record.cancel.set()
        record.done.wait()
        with self._lock:
            if record.status in TERMINAL_STATUSES:
                record.delivered = True
            return self._public(record)

    # ------------------------------------------------------------------
    # 主回合收尾
    # ------------------------------------------------------------------

    def has_pending(self, turn: int) -> bool:
        """这个回合还有没交付的东西吗（还在跑的，或者跑完了但没交给主 agent 的）。"""
        with self._lock:
            return any(
                record.turn == turn and not record.delivered
                for record in self._records.values()
            )

    def await_turn(self, turn: int) -> list[dict[str, Any]]:
        """等这个回合的 worker 全停，取还没交付的终态记录（取过就记为已交付）。

        等的时候不持锁；Ctrl-C 会从这里穿过去，由调用方决定回滚和关闭。
        """
        with self._lock:
            records = [record for record in self._records.values() if record.turn == turn]
        for record in records:
            record.done.wait()
        return self._collect(records)

    def request_close_turn(self, turn: int) -> None:
        """只发关闭请求，不等：Ctrl-C 时用，别把中断卡在一个在途请求上。"""
        with self._lock:
            records = [record for record in self._records.values() if record.turn == turn]
        for record in records:
            record.cancel.set()

    def close_all(self) -> None:
        """请求关闭所有还在跑的 worker，并等它们真的退出。"""
        with self._lock:
            records = list(self._records.values())
        for record in records:
            record.cancel.set()
        for record in records:
            record.done.wait()

    def reset(self) -> None:
        """换一段新对话：先把 worker 停干净，再清空记录。"""
        self.close_all()
        with self._lock:
            self._records.clear()
            self._turn = 0

    # ------------------------------------------------------------------
    # 只读属性（工具用）
    # ------------------------------------------------------------------

    @property
    def max_concurrent(self) -> int:
        return self._max_concurrent

    @property
    def running_count(self) -> int:
        with self._lock:
            return self._running_locked()

    # ------------------------------------------------------------------
    # 内部：线程、请求、白名单、状态
    # ------------------------------------------------------------------

    def _run(self, record: _Record) -> None:
        try:
            prompt = worker_system(self._workspace, record.catalog, record.rules_text)
            messages: list[dict[str, Any]] = [
                {"role": "user", "content": [{"type": "text", "text": record.task}]}
            ]
            # worker 的中间文本也记一份：撞到步数上限时，至少还能把最后说过的内容交回去。
            seen_text = ""

            def on_text(text: str, final: bool) -> None:
                nonlocal seen_text
                if isinstance(text, str) and text.strip():
                    seen_text = text.strip()

            outcome = agent_loop.run_steps(
                messages,
                request=lambda msgs, system, tools: self._request(record, msgs, system, tools),
                system=lambda step: prompt,
                tools=WORKER_SCHEMAS,
                execute=lambda call: self._execute(record, call),
                max_steps=self._max_steps,
                on_text=on_text,
                cancel=record.cancel,
            )
            if outcome.code == 0:
                self._finish(
                    record,
                    STATUS_COMPLETED,
                    result=_clip_report(outcome.final_text.strip()),
                )
            elif outcome.stop_reason == "max_tokens" and outcome.final_text.strip():
                # 输出上限截断：已经写出来的部分仍然有用，标明截断后交回去
                self._finish(
                    record,
                    STATUS_COMPLETED,
                    result=_clip_report(
                        outcome.final_text.strip()
                        + "\n\n（报告被 max_tokens 截断，以上是已经写完的部分。）"
                    ),
                )
            elif outcome.exhausted and seen_text:
                # 步数用完但中途说过话：把最后一段当部分报告，别让主 agent 什么都拿不到
                self._finish(
                    record,
                    STATUS_COMPLETED,
                    result=_clip_report(
                        seen_text
                        + f"\n\n（到 {self._max_steps} 步上限才停下，以上是最后写出的内容，可能还没总结完。）"
                    ),
                )
            else:
                self._finish(record, STATUS_FAILED, error=outcome.problem or "子 agent 没跑完。")
        except BaseException as error:  # 取消、请求失败、线程里的意外
            if record.cancel.is_set():
                self._finish(record, STATUS_CLOSED)
            else:
                self._finish(record, STATUS_FAILED, error=f"{type(error).__name__}: {error}")
        finally:
            record.done.set()

    def _request(
        self,
        record: _Record,
        messages: list[dict[str, Any]],
        system: str,
        tools: list[dict[str, Any]],
    ) -> dict[str, Any]:
        """worker 的一次请求。取消事件跟着进 model.py，等锁的时候也能停。"""
        if self._stats is not None:
            self._stats.record_request("subagent")
        data = self._model.call(messages, system, tools, record.cancel)
        if self._stats is not None:
            self._stats.record_usage(data.get("usage"))
        return data

    def _execute(self, record: _Record, call: dict[str, Any]) -> dict[str, Any]:
        """执行层的白名单：模型伪造别的工具名，也到不了 dispatch。"""
        name = str(call.get("name") or "")
        if name == WORKER_SKILL_TOOL:
            result = self._load_skill(record, call)
        elif name not in WORKER_TOOL_NAMES:
            allowed = "、".join((*WORKER_TOOL_NAMES, WORKER_SKILL_TOOL))
            result = _tool_result(
                call, f"子 agent 只能用 {allowed}，不能用 {name or '这个工具'}。", True
            )
        else:
            result = dispatch(call, self._permissions)
        if self._stats is not None:
            self._stats.record_tool(name, bool(result["is_error"]))
        return result

    def _load_skill(self, record: _Record, call: dict[str, Any]) -> dict[str, Any]:
        """worker 的 load_skill：只查这一轮的白名单视图，再重新读盘。

        不走主 agent 的 loader：那是另一份目录（没有白名单），会绕开限制。
        """
        raw = call.get("input")
        args = raw if isinstance(raw, dict) else {}
        name = str(args.get("name") or "").strip()
        if not name:
            return _tool_result(call, "缺少 name：要加载哪个 Skill？看 system 里的白名单。", True)

        self._emit(f"→ {record.agent_id} load_skill：{name}")
        # 和 dispatch 里一样，先过一遍审批：现在它恒放行，但规矩只留一处
        decision = self._permissions.check(WORKER_SKILL_TOOL, args, TOOLS[WORKER_SKILL_TOOL])
        if not decision.allowed:
            self._emit(f"✗ {record.agent_id} Skill {name}：{decision.message}")
            return _tool_result(call, decision.message, True)

        try:
            loaded = skills.load_skill(record.catalog, name)
        except ValueError as error:
            self._emit(f"✗ {record.agent_id} Skill {name}：{error}")
            return _tool_result(call, str(error), True)

        self._emit(
            f"● {record.agent_id} Skill {loaded.skill.name}"
            f"（{loaded.skill.source_label}）：正文 {len(loaded.body)} 字符"
        )
        return _tool_result(call, load_skill.render(loaded), False)

    def _finish(self, record: _Record, status: str, *, result: str = "", error: str = "") -> None:
        with self._lock:
            if record.status != STATUS_RUNNING:
                return
            if record.cancel.is_set() and status != STATUS_CLOSED:
                # 关闭请求先到：哪怕它正好跑完了，也按关闭算，别给主 agent 交一份没人要的报告
                status, result, error = STATUS_CLOSED, "", ""
            record.status = status
            record.result = result
            record.error = error

        line = f"← {record.agent_id} {STATUS_LABELS[status]}"
        if status == STATUS_FAILED and error:
            # 终端只放一句摘要；完整错误在记录里，wait_agent / list_agents 拿得到
            brief = error if len(error) <= 120 else error[:120] + "…"
            line += f"：{brief}"
        self._emit(line)

    def _collect(self, records: list[_Record]) -> list[dict[str, Any]]:
        with self._lock:
            fresh = [
                record
                for record in records
                if record.status in TERMINAL_STATUSES and not record.delivered
            ]
            for record in fresh:
                record.delivered = True
            return [self._public(record) for record in fresh]

    def _require(self, agent_id: str) -> _Record:
        record = self._records.get(agent_id)
        if record is None:
            known = "、".join(self._records) or "（还没有）"
            raise ValueError(f"没有这个子 agent：{agent_id}。本会话创建过：{known}")
        return record

    def _running_locked(self) -> int:
        return sum(
            1 for record in self._records.values() if record.status == STATUS_RUNNING
        )

    @staticmethod
    def _public(record: _Record) -> dict[str, Any]:
        return {
            "agent_id": record.agent_id,
            "task": record.task,
            "status": record.status,
            "result": record.result,
            "error": record.error,
        }

    def _emit(self, line: str) -> None:
        if self._emit_event is None:
            return
        try:
            self._emit_event(line)
        except Exception:  # 终端输出出问题不该影响 worker
            pass


# ---------------------------------------------------------------------------
# 报告与权限：给人看的、给模型看的都是这一份
# ---------------------------------------------------------------------------


def format_reports(records: list[dict[str, Any]]) -> str:
    """把记录拼成报告。综合请求用它当输入，综合失败时也用它给人看。"""
    sections: list[str] = []
    for record in records:
        status = str(record.get("status") or "")
        lines = [
            f"### {record.get('agent_id', '')} · {STATUS_LABELS.get(status, status)}",
            f"任务：{record.get('task', '')}",
        ]
        if status == STATUS_COMPLETED:
            lines.append("报告：")
            lines.append(str(record.get("result") or "（没有写报告）"))
        elif status == STATUS_FAILED:
            lines.append(f"错误：{record.get('error') or '（没有错误信息）'}")
        else:
            lines.append("关闭请求之后没有再继续调查，没有报告。")
        sections.append("\n".join(lines))
    return "\n\n".join(sections)


def _clip_report(text: str) -> str:
    """报告进主上下文之前截到上限；截断要明说，不静默丢后半段。"""
    text = str(text or "").strip()
    if len(text) <= WORKER_MAX_REPORT_CHARS:
        return text
    return (
        text[:WORKER_MAX_REPORT_CHARS]
        + f"\n…（报告超过 {WORKER_MAX_REPORT_CHARS} 字符上限，后面的部分没有带回主 agent）"
    )


def _tool_result(call: dict[str, Any], text: str, is_error: bool) -> dict[str, Any]:
    """子 agent 直通路径的 tool_result：和 dispatch 一样压到上限内。"""
    return {
        "type": "tool_result",
        "tool_use_id": call.get("id", ""),
        "content": truncate_output(text),
        "is_error": is_error,
    }


def _worker_permissions(permissions: Permissions) -> Permissions:
    """worker 的那一份：同样的模式和边界，但没有人可以问（asker=None）。"""
    return Permissions(
        mode=permissions.mode,
        asker=None,
        workspace=permissions.workspace,
        allow_outside=permissions.allow_outside,
        read_roots=permissions.read_roots,
    )
