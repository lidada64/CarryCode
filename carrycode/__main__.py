"""CarryCode 最小 agent loop（核心只用标准库；Skill 发现用 PyYAML）。

一轮任务：

    用户 → 模型 → stop_reason=tool_use → dispatch() 执行工具 → 结果回传 → 模型继续
    → 直到 stop_reason 不是 tool_use；这中间模型还可以派只读子 agent 去查事情，
      或者用 load_skill 读一份本地 Skill 的正文

每一轮都写进会话文件（一个会话一个 JSONL），退出后能接着聊：

    .\\run-carrycode.cmd                      # 进对话框，一行一条任务
    .\\run-carrycode.cmd --resume <id>        # 接着上次的会话聊（/sessions 里看 ID）
    python -m carrycode "看看这个目录"        # 一次性跑完就退出，结束时打印会话 ID

    对话框里：/help 看命令，/sessions 列会话，/resume <id> 恢复，
    /new 开新会话，/goal 看或管理跨回合目标，/memory 看项目记忆，
    /context 看上下文占用，/compact 立刻压一次，
    /exit 或 Ctrl-D 退出，Ctrl-C 中断当前轮

配置：先读仓库根的 .env，再用同名环境变量覆盖

    ANTHROPIC_API_KEY / ANTHROPIC_BASE_URL / ANTHROPIC_MODEL
    CARRYCODE_SESSION_DIR（可选）换一个会话目录，测试和演示用
    CARRYCODE_PLAIN_UI=1（可选）强制纯文本界面，不画常驻 Goal 栏

文件分工：

    __main__.py        入口：装配会话、主回合与收尾、对话框、终端输出、恢复
    model.py           一次请求：锁、超时、错误转换（load_config 也在这里）
    agent_loop.py      模型 → 工具 → 模型的循环（主 agent 和子 agent 共用）
    session_store.py   会话文件：目录、ID、跨进程锁、追加写、读取与校验
    session_history.py 记录 → 模型 messages + 给人看的对话（纯内存投影）
    compact.py         上下文压缩：窗口预算、用量估算、摘要生成
    subagents.py       子 agent：记录、线程、等待、关闭、报告拼装
    prompt.py          system 的具名 section 与组装（每回合组装一次，整轮复用）
    plan.py            计划状态：存和校验（PlanManager）
    plan_context.py    计划快照：渲染、认快照、判断下一次请求前要不要补
    goal.py            目标状态：GoalManager（规划门槛、完成校验、暂停/恢复）
    goal_context.py    Goal 快照、/goal 状态和终端常驻栏的呈现
    goal_runner.py     Goal 调度：自动续跑、空转保护、协作式暂停
    terminal.py        终端界面：常驻 Goal 栏、唯一输入线程、审批问答
    rules.py           固定规则：项目定位、CaAgent.md 发现与渲染（RuleManager）
    memory.py          项目记忆：存储、筛选、提取、整理、明确要求写入（MemoryManager）
    tools/memory.py    memory 工具：用户明确要求时主模型写记忆的入口
    skills.py          本地 Skill：扫描、校验、快照、按需加载（SkillManager）
    skill_context.py   Skill 目录那一段的措辞（主 / 子 agent 各一份）
    hooks.py           生命周期钩子：session_start / session_end
    render.py          回答的 markdown 渲染：rich 可用就排版，否则纯文本兜底
    permissions.py     审批：三档模式 + 边界 + 记忆（不 print、不 input）
    tools/base.py      公共件：路径、文本读写、参数兜底、共享常量（不 import 任何东西）
    tools/tool.py      花名册 + dispatch（不认识任何具体工具）
    tools/__init__.py  装配：装哪几个工具、按什么顺序（唯一能改顺序的地方）
    tools/<name>.py    单个工具：三件套 NAME / SCHEMA / run

工具清单在模块加载时装一次，之后不再改。普通回合 13 个工具；Goal 回合多两个
（get_goal / update_goal），schema 和 dispatch 两处都只在那时放开。这样每次请求
发出去的工具说明都一样，模型服务端的前缀缓存才认得出来；要改顺序或改说明，
等于让前缀失效，得当成一次有代价的变更来做。

system 每个回合开头组装一次（见 prompt.py）：身份、稳定规则、Goal 规矩（只有
Goal 回合有）、环境、项目规则、Skill 目录。同一回合内主步骤、收尾、综合都用
同一份，计划和 Goal 更新也不会改它；两者的状态都走消息里的快照。
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import threading
import time
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Iterator, TextIO

from . import (
    __version__,
    agent_loop,
    compact,
    goal_context,
    plan_context,
    prompt,
    session_history,
    session_store,
)
from .goal import GoalError, GoalManager
from .goal_runner import GoalRunner
from .hooks import SESSION_END, SESSION_START, Hooks
from .memory import EXTRACT_TRIGGER_TOKENS, EXTRACT_TRIGGER_TURNS, MemoryManager
from .memory_context import MAX_BLOCK_CHARS, Block, MemoryContext
from .model import MAX_TOKENS, Model, load_config
from .permissions import Permissions
from .plan import PlanManager, format_plan
from .render import clip_output, render_markdown, rich_available
from .rules import RuleManager, RulesSnapshot
from .session_history import History
from .session_report import SessionStats, make_session_report_hook
from .session_store import SessionError, SessionLog, SessionStore
from .skill_context import skill_section
from .skills import Catalog, SkillManager
from .subagents import MAX_CONCURRENT, SubAgentManager, format_reports
from .terminal import Terminal, goal_bar_enabled
from .tools import (
    GOAL_TOOL_SCHEMAS,
    TOOL_SCHEMAS,
    bind_agents,
    bind_goal,
    dispatch,
    load_skill,
    update_plan,
)
from .tools import memory as memory_tool

MAX_STEPS = 12  # 一回合最多 12 次模型请求：stop_reason 不是 tool_use 就停


# ---------------------------------------------------------------------------
# 终端输出：主线程和子 agent 线程都从这里走，行与行之间不会互相插进去
# ---------------------------------------------------------------------------

_OUTPUT_LOCK = threading.Lock()

# 交互对话框启动后指向这一场的 Terminal；run_turn 的测试和一次性任务没有它，
# 输出就走下面的默认路径（stdout / stderr，不加任何光标控制）。
_CURRENT_TERMINAL: Any = None


def _line(text: str = "", file: TextIO | None = None) -> None:
    """整行一次写出去。子 agent 在自己的线程里也调它，所以加锁。

    对话框里统一交给 Terminal：交互模式会把常驻 Goal 栏挪开再写回，
    非交互模式仍然按 stdout / stderr 分流（测试靠这个断言 stderr）。
    """
    terminal = _CURRENT_TERMINAL
    if terminal is not None:
        if terminal.interactive:
            terminal.write_line(text)
        elif file is not None:
            terminal.write_error(text)
        else:
            terminal.write_line(text)
        return
    stream = file or sys.stdout
    with _OUTPUT_LOCK:
        stream.write(text + "\n")
        stream.flush()


def _render(text: str) -> None:
    """渲染一段 markdown。和 _line 用同一把锁，状态行不会插进排版中间。"""
    terminal = _CURRENT_TERMINAL
    if terminal is not None:
        terminal.render(lambda: _render_now(text))
        return
    _render_now(text)


def _render_now(text: str) -> None:
    with _OUTPUT_LOCK:
        render_markdown(text)


@contextmanager
def _waiting(label: str) -> Iterator[None]:
    """等待记忆请求时显示状态：交互终端在常驻栏上方显示，非交互退化。

    交互终端由 Terminal 负责画和擦；非交互终端仍然只在 stderr 写一句可读的话，
    不输出 \\r 之类的控制字符。状态只影响观感，不改变请求、结果和统计。
    """
    terminal = _CURRENT_TERMINAL
    if terminal is not None and terminal.interactive:
        with terminal.status(f"{label}中"):
            yield
        return
    if terminal is not None:
        # 纯文本界面不做 \r 覆盖：一行普通文字，和现有非交互终端一致。
        _line(f"（{label}中…）", sys.stderr)
        yield
        return
    if sys.stdout.isatty():
        with _OUTPUT_LOCK:
            sys.stdout.write(f"\r… {label}中 …")
            sys.stdout.flush()
        try:
            yield
        finally:
            with _OUTPUT_LOCK:
                sys.stdout.write("\r" + " " * (len(label) + 10) + "\r")
                sys.stdout.flush()
        return
    _line(f"（{label}中…）", sys.stderr)
    yield


# ---------------------------------------------------------------------------
# 系统提示：每回合组装一次，整轮复用
# ---------------------------------------------------------------------------


def make_system(
    *,
    catalog: Catalog,
    rules: RulesSnapshot | None = None,
    workspace: Path | None = None,
    goal_mode: bool = False,
) -> prompt.Prompt:
    """给这一轮组装 system。输入全是快照，组装完就不再变。

    同一份快照重复组装逐字相同：主步骤、收尾、综合都用这一份对象，计划更新也
    不会改动它。下一轮要换内容（规则、Skill 目录、环境），重新调一次。
    goal_mode 只影响有没有 goal_rules 这一节；普通回合的 system 和以前逐字相同。
    """
    return prompt.main_prompt(
        prompt.Environment.current(workspace),
        max_concurrent=MAX_CONCURRENT,
        rules_text=rules.render() if rules is not None else "",
        skills_text=skill_section(catalog),
        goal_text=prompt.goal_rules() if goal_mode else "",
    )


# ---------------------------------------------------------------------------
# 一场会话：主 agent 和子 agent 共用这些对象
# ---------------------------------------------------------------------------


@dataclass
class Session:
    """入口装配好之后，主循环和子 agent 管理器拿的是同一份东西。

    store / record 是会话落盘那条线：record 是当前打开的会话文件（持锁），
    切到新会话或恢复时换一个；store 负责建和开。没有可写目录时两者都是 None，
    对话照常进行，只是不保存。
    """

    config: dict[str, str]
    model: Model
    permissions: Permissions
    plan: PlanManager
    skills: SkillManager
    subagents: SubAgentManager
    stats: SessionStats
    # 固定规则：每轮开头 refresh 一次，主步骤、收尾、子 agent 共用这一份快照。
    # 没有装配（测试只关心别的功能）时保持 None，这一轮就不带项目规则。
    rules: RuleManager | None = None
    # 项目记忆：条目在用户目录，按项目隔离。request 由入口在装配完成后注入。
    memory: MemoryManager | None = None
    # 当前 Goal：只活在进程内存里；会话切换、/new、退出都会清掉。
    goal: GoalManager | None = None
    # 终端界面：常驻 Goal 栏、输入线程、审批问答都走它。不是交互终端时为 None。
    terminal: Any = None
    # 这一轮收到停止请求时置位：审批等待和模型请求边界都看它。
    current_cancel: threading.Event | None = None
    # 注入集合：哪些记忆块还在当前上下文里、哪些版本已经发过。
    memory_context: MemoryContext = field(default_factory=MemoryContext)
    # 恢复出来的会话只带对话文字；中断后对齐内存时也要按这个视图重建，
    # 不能突然把旧工具调用和记忆注入块塞回来。
    restored_conversation: bool = False
    store: SessionStore | None = None
    record: SessionLog | None = None
    # 当前这一轮的会话轮次（会话文件里的 turn，不是子 agent 的计数）。
    # memory 工具核对来源时要用；不在轮次里调用工具时为 0。
    current_turn: int = 0
    # 上下文预算：窗口 - 输出预留。第一次用到时才算，测试里可以直接换成小窗口。
    budget: compact.Budget | None = None
    # 最近一次主 agent 请求的用量锚点。压缩之后必须清空：历史整份换过了，
    # 旧锚点不再对应任何现存内容，留着会把已用算错。
    context_anchor: compact.Anchor | None = None
    estimator: compact.Estimator = field(default_factory=compact.Estimator)

    def request(
        self,
        messages: list[dict[str, Any]],
        system: str,
        tools: list[dict[str, Any]],
        *,
        track_context: bool = True,
        purpose: str = "main",
    ) -> dict[str, Any]:
        """主 agent 的一次请求：顺手记账。子 agent 在自己的线程里记自己的。

        track_context 为假时不动上下文锚点和校准系数：摘要、记忆筛选与提取
        走的就是这条路，它们发的都是临时提示，不能拿来当「当前上下文有多大」的证据。
        purpose 只影响会话报告里的分项，不改变请求本身；同时记这次请求等了多久。
        """
        previous = self.context_anchor if track_context else None
        estimated = 0
        if previous is not None and previous.length <= len(messages):
            estimated = compact.base_estimate(messages[previous.length:])

        started = time.monotonic()
        try:
            with self.activity("等待模型响应"):
                data = self.model.call(messages, system, tools, self.current_cancel)
        finally:
            self.stats.record_request(purpose, time.monotonic() - started)
        self.stats.record_usage(data.get("usage"))

        if track_context:
            total = compact.usage_total(data.get("usage"))
            if previous is not None and total > previous.total:
                self.estimator.observe(estimated, total - previous.total)
            # 没有 usage 就不设锚点：宁可用估算，也不能拿 0 当真实值
            self.context_anchor = compact.Anchor(length=len(messages), total=total) if total else None
        return data

    def activity(self, label: str):
        """终端上显示“正在等什么”；没有交互终端时什么都不做。

        暂停请求发生在请求或工具在途的时候，界面靠这一行说清还在等哪一步，
        而不是让人以为已经停住了。
        """
        terminal = self.terminal
        if terminal is None or not getattr(terminal, "interactive", False):
            return nullcontext()
        try:
            return terminal.status(label)
        except Exception:
            return nullcontext()


class SessionRecorder:
    """把一轮里发生的事写进会话文件。

    agent_loop 只认 message / tool_start / tool_result 三个方法；
    恢复标记和结束状态由入口自己写。写失败抛 SessionError，循环就此停下——
    异常由 run_turn 收尾（保留已写下的部分，补上结束标记）。
    """

    def __init__(self, log: SessionLog, turn: int) -> None:
        self.log = log
        self.turn = turn

    def message(self, message: dict[str, Any], *, internal: str | None = None) -> None:
        self.log.append(session_store.message_record(self.turn, message, internal=internal))

    def tool_start(self, call: dict[str, Any]) -> None:
        self.log.append(session_store.tool_start_record(self.turn, call))

    def tool_result(self, result: dict[str, Any]) -> None:
        self.log.append(session_store.tool_result_record(self.turn, result))

    def memory(self, block: Block) -> None:
        """一块追加进上下文的项目记忆：正文和来源版本一起写进日志，追溯得到。"""
        self.log.append(
            session_store.memory_inject_record(self.turn, block.text, block.items)
        )

    def compact(self, messages: list[dict[str, Any]]) -> None:
        """把压缩后的完整历史写进会话文件。

        写失败抛 SessionError，调用方必须放弃这次压缩、也不能换内存里的历史：
        快照没落盘就等于没压过。
        """
        self.log.append(session_store.compact_record(self.turn, messages))

    def end(self, outcome: str) -> None:
        self.log.append(session_store.turn_end_record(self.turn, outcome))


# ---------------------------------------------------------------------------
# 给人看的零碎：调用说明、审批、提示符、抬头
# ---------------------------------------------------------------------------


def _describe_call(call: dict[str, Any]) -> str:
    """打印一行给人看的调用说明。"""
    name = str(call.get("name") or "")
    args = call.get("input") or {}
    if name == "bash":
        return f"bash: {args.get('command', '')}"
    if name.startswith("mcp__"):
        from .mcp import redact
        args = redact(args)
    detail = json.dumps(args, ensure_ascii=False)
    if len(detail) > 120:
        detail = detail[:120] + "…"
    return f"{name}: {detail}"


def _ask_permission(session: Session, request) -> str:
    """屏幕上问一次审批。只负责显示和读一个答案，判断全在 permissions.py。

    交互终端走 Terminal.ask：问题块写进对话区，输入行换成 [y/N]，回答由唯一的
    输入线程读；暂停请求可以取消这次等待（按拒绝处理，不当作批准）。
    非交互终端保持原来的 input()，没有第二个线程和它抢终端。
    """
    shown = "/".join("N" if option == "n" else option for option in request.options)
    lines = [request.question]
    lines.extend(f"  {line}" for line in request.lines)
    if "a" in request.options:
        lines.append(f"  a = 本会话不再问：{request.remember_label}")

    terminal = session.terminal
    if terminal is not None and getattr(terminal, "interactive", False):
        return terminal.ask(lines, request.options, cancel=session.current_cancel)

    _line()
    for line in lines:
        _line(line)
    try:
        answer = input(f"[{shown}] ").strip().lower()
    except EOFError:
        answer = "n"
    return answer or "n"


def _prompt() -> str:
    """输入提示符：控制台编码放不下 › 时退回 >。"""
    try:
        "› ".encode(sys.stdout.encoding or "utf-8")
    except (LookupError, UnicodeEncodeError):
        return "> "
    return "› "


def _print_header(session: Session) -> None:
    identifier = f"  ·  会话 {session.record.id}" if session.record is not None else ""
    _line(
        f"● {session.config['model']}  ·  {session.config['base_url']}"
        f"  ·  {session.permissions.mode}{identifier}"
    )


# ---------------------------------------------------------------------------
# 会话文件：建、开、恢复、写回恢复标记、把历史打印出来
# ---------------------------------------------------------------------------

OUTCOME_LABEL = {
    "completed": "完成",
    "incomplete": "未完成",
    "interrupted": "已中断",
    session_history.OUTCOME_UNFINISHED: "未完成",
}


def _start_new_session(session: Session) -> tuple[bool, str]:
    """建一条新会话并切过去；失败保留当前会话（不静默换个地方写）。

    返回 (是否成功, 失败原因)。不打印：启动和 /new 各有各的说法。
    """
    if session.store is None:
        return False, "没有可用的会话目录"
    try:
        log = session.store.create(model=session.config.get("model", ""))
    except SessionError as error:
        return False, str(error)
    old = session.record
    session.record = log
    if old is not None:
        old.close()
    return True, ""


def _open_history(session: Session, session_id: str) -> History | None:
    """打开指定会话并重建历史。成功才切换（先拿到新锁，再关旧锁）；失败不动当前会话。"""
    if session.store is None:
        _line("✗ 没有可用的会话目录，恢复不了会话", sys.stderr)
        return None
    if session.record is not None and session.record.id == session_id:
        _line("（这就是当前会话，不用恢复）")
        return None
    try:
        log = session.store.open(session_id)
    except SessionError as error:
        _line(f"✗ {error}", sys.stderr)
        return None
    try:
        tail_warning = ""
        if log.repaired_tail:
            tail_warning = (
                f"会话文件末尾原来有一行不完整，已隔离到 {log.path.name}.broken-tail 并忽略。"
            )
        history = session_history.rebuild(log.read(), tail_warning=tail_warning)
    except SessionError as error:
        log.close()
        _line(f"✗ {error}", sys.stderr)
        return None
    old = session.record
    session.record = log
    if old is not None:
        old.close()
    # 保留已经完成的工具调用及结果；未完成调用由重建器补上中断结果。
    session.memory_context.load(history.memory_blocks)
    session.context_anchor = None
    session.restored_conversation = False
    return history


def _resume_into(session: Session, messages: list[dict[str, Any]], session_id: str) -> bool:
    """恢复一条会话：换掉 messages、清空计划和子 agent，先显示历史再等用户输入。

    恢复历史消息及工具结果，不重新执行历史调用。
    """
    history = _open_history(session, session_id)
    if history is None:
        return False
    messages[:] = history.messages
    session.plan.reset()
    session.subagents.reset()
    _print_history(history, session.record.path if session.record is not None else None)
    for warning in history.warnings:
        _line(warning, sys.stderr)
    _persist_recovery(session.record, history)
    _line()
    return True


def _write_recovery(log: SessionLog, history: History) -> None:
    """把“这一轮是中断结束的”写回文件：合成结果的状态 + turn_end(interrupted)。

    只写一次：下次恢复看到 turn_end 就不会再写，历史也不会变。
    状态照抄恢复时推导出来的那份，不把“未知”升级成“已执行／未执行”的事实。
    """
    turn = history.unfinished_turn
    if turn is None:
        return
    # 只补写还没记过的状态：如果上次写 recovery 成功、写 turn_end 失败，
    # 这次重试只补结束标记，不能把同一个调用再标一遍（那会被当成结构损坏）。
    states = [
        (call.tool_use_id, call.state)
        for call in history.synthetic
        if call.turn == turn and not call.recorded
    ]
    if states:
        log.append(session_store.recovery_record(turn, states))
    log.append(session_store.turn_end_record(turn, "interrupted"))


def _persist_recovery(log: SessionLog | None, history: History) -> None:
    if log is None or history.unfinished_turn is None:
        return
    try:
        _write_recovery(log, history)
    except SessionError as error:
        _line(f"✗ 写不回恢复标记：{error}", sys.stderr)
        return
    _line("（未完成那一轮的恢复标记已写回会话文件：再次恢复结果相同，不会重复执行工具）")


def _print_history(history: History, path: Path | None = None, *, conversation_only: bool = True) -> None:
    """把恢复出来的对话打印一遍。

    conversation_only 为真时只显示用户问题、assistant 回答和轮次状态：
    thinking、工具调用与结果、内部提示、记忆注入、压缩标记都不展开。
    """
    identifier = str(history.header.get("id") or "?")
    created = _short_time(str(history.header.get("created_at") or ""))
    _line(f"● 恢复会话 {identifier} · {len(history.turns)} 轮 · 创建于 {created}")
    if path is not None:
        _line(f"（完整记录：{path}）")
    hidden = {"call", "result", "status", "internal", "memory", "compact"}
    if conversation_only:
        skipped = sum(
            1 for view in history.turns for item in view.items if item.kind in hidden
        )
        if skipped:
            _line(
                f"（{skipped} 条工具调用/结果、内部提示或记忆注入未在此展开）"
            )
    _line()
    if not history.turns:
        _line("（这个会话还没有内容）")
        return
    for view in history.turns:
        visible = [
            item
            for item in view.items
            if not (conversation_only and item.kind in hidden)
        ]
        _line(f"── 第 {view.turn} 轮 · {OUTCOME_LABEL.get(view.outcome, view.outcome)} ──")
        _line()
        if not visible:
            _line("（这一轮没有可回放的对话文字）")
            _line()
            continue
        for item in visible:
            _print_history_item(item)


def _print_history_item(item: session_history.DisplayItem) -> None:
    if item.kind == "user":
        _line(f"› {item.text}")
        _line()
    elif item.kind == "internal":
        label = {"synthesize": "综合", "conclude": "收尾", "goal": "Goal 续跑"}.get(
            item.name, "内部"
        )
        _line(f"（内部：{label}请求，页面上不展开，恢复模型上下文时保留）")
        _line()
    elif item.kind == "text":
        _render(item.text)
        _line()
    elif item.kind == "call":
        _line(f"→ {_describe_call({'name': item.name, 'input': item.args})}")
    elif item.kind == "result":
        mark = "失败" if item.is_error else "ok"
        _line(f"← {mark} · {len(item.text)} 字符")
        for output_line in clip_output(item.text).splitlines():
            _line(f"  {output_line}")
        _line()
    elif item.kind == "status":
        detail = session_history.STATUS_TEXT.get(item.state, item.state)
        _line(f"← {item.name} · {detail}", sys.stderr)
    elif item.kind == "compact":
        if item.state == "effective":
            _line("── 压缩快照（已生效：下面的模型上下文从这份快照重建）──")
        else:
            _line("── 压缩快照（未提交：恢复时没有采用）──")
        _line()
    elif item.kind == "memory":
        _line(f"（注入项目记忆：{item.text}）")
        _line()


def _short_time(value: str) -> str:
    try:
        return datetime.fromisoformat(value).astimezone().strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError):
        return (value or "")[:16]


def _print_sessions(session: Session) -> None:
    if session.store is None:
        _line("（没有可用的会话目录）")
        return
    summaries = session.store.list()
    if not summaries:
        _line("（当前工作目录还没有会话；直接输入任务就会新建一条）")
        _line()
        return
    for summary in summaries:
        current = "*" if session.record is not None and summary.id == session.record.id else " "
        status = "有问题" if summary.problem else ("未完成" if summary.unfinished else "完成")
        prompt = summary.first_prompt or "（还没有提问）"
        _line(
            f" {current} {summary.id}  {_short_time(summary.created_at)}"
            f"  {summary.turns} 轮  {status}  {prompt}"
        )
        if summary.problem:
            _line(f"     ! {summary.problem}", sys.stderr)
    _line("（/resume <id> 打开其中一条；只列当前工作目录下的会话）")
    _line()


def _print_saved_session(session: Session) -> None:
    log = session.record
    if log is None:
        return
    _line()
    _line(f"（会话 ID：{log.id}）")
    _line(f"（接着聊：python -m carrycode --resume {log.id}）")


# ---------------------------------------------------------------------------
# 上下文压缩：什么时候压、压完怎么说
# ---------------------------------------------------------------------------


def _budget(session: Session) -> compact.Budget:
    """算一次窗口预算。算完挂在 session 上：窗口不会在一场会话中途变。"""
    if session.budget is None:
        session.budget = compact.resolve_budget(
            session.config.get("model", ""),
            session.config.get("base_url", ""),
            MAX_TOKENS,
        )
    return session.budget


def _summary_request(session: Session) -> compact.SummaryRequest:
    """摘要请求：走同一把请求锁、同一份统计，但不碰上下文锚点。"""

    def request(messages, system, tools):
        return session.request(messages, system, tools, track_context=False, purpose="compact")

    return request


def _memory_request(session: Session):
    """记忆筛选／提取／整理的请求：不带工具、不碰锚点，报告里按用途分开记。"""

    def request(messages, system, tools, purpose="memory_select"):
        return session.request(messages, system, tools, track_context=False, purpose=purpose)

    return request


def _memory_tool_handler(session: Session):
    """memory 工具接进来的那一段：把参数交给当前会话的 MemoryManager。

    来源和轮次从会话现场取：当前正在写的那条用户消息已经落盘，工具写在轮次结束之前，
    不假设这一轮已经有 turn_end。没有会话文件时明确失败，不凭空编来源。
    """

    def remember(args: dict[str, Any]) -> tuple[str, bool]:
        manager = session.memory
        if manager is None:
            return "这一场没有装配项目记忆：这次没有写入。", True
        log = session.record
        return manager.remember(
            args,
            log=log,
            session_id=log.id if log is not None else "",
            turn=session.current_turn,
        )

    return remember


def _context_size(session: Session, messages: list[dict[str, Any]]) -> int:
    return compact.used(messages, session.context_anchor, session.estimator)


def _compress(
    session: Session,
    messages: list[dict[str, Any]],
    *,
    reactive: bool = False,
) -> tuple[list[dict[str, Any]] | None, int]:
    """压一次，返回 (新的消息列表, 压缩前的占用)。不落盘、不换内存。

    压不成时把锚点还原：摘要请求走的是临时内容，它会把锚点弄脏，
    但历史并没有变，旧锚点仍然有效。

    压完检查一次计划快照：摘要可能把最后一份压掉了，而计划还在内存里。补在
    尾段之后，跟着压缩快照一起落盘；调用方拿到的就是可以直接发给模型的历史。
    """
    before = _context_size(session, messages)
    anchor = session.context_anchor
    new = compact.compress(
        messages,
        _summary_request(session),
        _budget(session),
        session.estimator,
        # 旧注入不进摘要、也不留在尾段；本轮有效的块放在摘要后面
        strip_texts=session.memory_context.active_texts(messages),
        inject_text=session.memory_context.reinject_text(messages),
        reactive=reactive,
        on_retry=lambda: _line("（摘要输入过长，正在缩短旧工具输出后重试摘要）", sys.stderr),
    )
    if new is None:
        session.context_anchor = anchor
        return None, before
    _ensure_goal_visible(new, session)
    _ensure_plan_visible(new, session)
    return new, before


def maybe_compact(
    messages: list[dict[str, Any]],
    session: Session,
    recorder: SessionRecorder | None,
) -> bool:
    """轮次结束时的自动压缩。没到触发线、没有会话文件、压不成，都安静返回。"""
    if recorder is None or session.record is None:
        # 没有会话文件时不压：中断回滚的逻辑假设历史只增长，压缩会让它失效
        return False
    budget = _budget(session)
    if budget.effective <= 0:
        return False
    if _context_size(session, messages) < budget.effective * compact.TRIGGER_RATIO:
        return False

    new, before = _compress(session, messages)
    if new is None:
        _line("（上下文已过触发线，但这次没有压成，历史保持原样）", sys.stderr)
        return False

    recorder.compact(new)  # 写失败抛 SessionError，交给 run_turn 的中断路径
    messages[:] = new
    session.context_anchor = None
    # 新前缀里还看得见的注入块才算有效；被压掉的旧块不再算「已经注入」
    session.memory_context.rebase(messages)
    _line(f"（上下文压缩：{before:,} → {_context_size(session, messages):,} token）")
    return True


def _compact_now(session: Session, messages: list[dict[str, Any]]) -> bool:
    """手动 /compact：不看阈值，压完自己开一轮把快照写下去。

    单独占一轮是有原因的：压缩快照只有在它所在的轮次正常结束时才算数。
    写在对话框里、后面不跟 turn_end，快照就永远不会生效，而且不报错。
    """
    if session.record is None:
        _line("（没有会话文件，不压缩：压出来的快照没地方存，恢复时会对不上）", sys.stderr)
        return False

    new, before = _compress(session, messages)
    if new is None:
        _line("（这次没压成：消息太少，或者压完不够短）", sys.stderr)
        return False

    turn = session.record.begin_turn()
    try:
        session.record.append(session_store.compact_record(turn, new))
        session.record.append(session_store.turn_end_record(turn, "completed"))
    except SessionError as error:
        _line(f"✗ 压缩快照没写进会话文件：{error}", sys.stderr)
        return False

    messages[:] = new
    session.context_anchor = None
    session.memory_context.rebase(messages)
    _line(
        f"（上下文压缩：{before:,} → {_context_size(session, messages):,} token，"
        "快照已写入会话文件）"
    )
    return True


def _show_context(session: Session, messages: list[dict[str, Any]]) -> None:
    """/context：把窗口、已用、锚点和估算系数摊开，方便核对。"""
    budget = _budget(session)
    used = _context_size(session, messages)
    percent = used / budget.effective * 100 if budget.effective > 0 else 0.0
    _line(f"上下文 {used:,} / {budget.effective:,} token（{percent:.1f}%）")
    anchor = session.context_anchor
    if anchor is None:
        _line("  还没有锚点：以上全部是估算")
    else:
        _line(
            f"  锚点 {anchor.total:,}（上次请求发了 {anchor.length} 条消息）"
            f" · 其后新增估算 {max(0, used - anchor.total):,}"
        )
    _line(f"  窗口 {budget.window:,}（{budget.source}）· 输出预留 {budget.max_output:,}")
    _line(f"  估算系数 {session.estimator.ratio:.2f}（校准 {session.estimator.samples} 次）")
    for line in compact.describe(budget):
        _line(f"  {line}")
    _line()


# ---------------------------------------------------------------------------
# 主回合：模型 ↔ 工具；收尾时把子 agent 的报告收进来
# ---------------------------------------------------------------------------


def run_turn(
    messages: list[dict[str, Any]],
    task: str,
    session: Session,
    *,
    internal: str | None = None,
    goal_mode: bool = False,
    cancel: threading.Event | None = None,
) -> agent_loop.Outcome:
    """把一条任务追加进历史再跑，跑完做回合收尾，返回结构化的 Outcome。

    开跑之前先刷新 Skill 目录和项目规则，再用这两份快照组装这一轮的 system：
    主步骤、收尾、综合、这一轮起的子 agent 用的是同一份（子 agent 那份是白名单
    视图），中途改文件要到下一轮才生效。

    internal 标记程序自己追加的消息（Goal 续跑）：它照样进模型上下文和会话文件，
    但不是用户说过的真实输入，不作为会话标题，也不进恢复时的对话视图。

    goal_mode 会多给两件东西：system 里的 goal_rules 一节，以及 get_goal /
    update_goal 两个工具（schema 与 dispatch 两处都只在这一回合放开）。

    落盘顺序：用户提问先写进会话文件，写成功才发请求；之后 assistant 消息、每个
    tool_start / tool_result 边走边写。任何一次写失败都立刻停下，不让界面上的东西
    被误认为一定存住了。

    中断或请求出错时不再整轮丢弃：已经写下的部分留着，缺结果的工具补一条合成占位，
    再写 turn_end(interrupted)。内存里的 messages 直接从磁盘重建，所以“现场继续”
    和“下次恢复”看到的是同一份历史。没有会话文件（写不进去）时退回整轮回滚，
    因为没有恢复依据，留着半截历史只会让下一次请求失败。

    同时给这一轮起的子 agent 发关闭请求——只请求，不等，别把中断卡在在途请求上。
    计划不跟着回退：它不属于历史，被中断的那一轮里 update_plan 做过的改动留着，
    下一份请求之前会检查可见性，缺快照就补一份。

    cancel 是协作式停止信号：run_steps 在请求和工具边界检查它，取消时仍会走完
    记录和收尾，返回 kind="cancelled" 的 Outcome，不抛异常。
    """
    session.stats.turns += 1
    turn = session.subagents.begin_turn()
    catalog = session.skills.refresh()
    session.subagents.set_catalog(catalog)
    # 规则也在轮首取一份快照：主步骤、收尾、综合、这一轮起的子 agent 用的是同一份，
    # 中途改文件要到下一轮才生效。
    rules = session.rules.refresh() if session.rules is not None else None
    rules_text = rules.render() if rules is not None else ""
    session.subagents.set_rules(rules_text)
    # system 只组装这一次：同一回合内计划更新也不会改变它。
    system = make_system(catalog=catalog, rules=rules, goal_mode=goal_mode)

    log = session.record
    recorder = SessionRecorder(log, log.begin_turn()) if log is not None else None
    # memory 工具要核对来源：记下这一轮在会话文件里的编号（没有会话文件就是 0）。
    session.current_turn = recorder.turn if recorder is not None else 0
    previous_cancel = session.current_cancel
    session.current_cancel = cancel
    user_message = session_history.text_message("user", task)
    # 筛选用的“近期真实对话”是这一轮之前的历史，不含马上要追加的提问。
    recent = list(messages)

    mark = len(messages)
    try:
        # 先写用户提问：写不进去就不发请求，界面上没出现的东西也不算发生过。
        if recorder is not None:
            recorder.message(user_message, internal=internal)
        session_history.append_message(messages, user_message)
        # 提问之后、主请求之前：选这一轮相关的记忆，追加成一块（不改写历史）。
        _inject_memory(session, messages, task, recent, turn, recorder)
        outcome, held = _main_steps(
            messages, session, turn, system, recorder, goal_mode=goal_mode, cancel=cancel
        )
        # 压缩放在收尾之前：收尾可能还要再发一次请求，先压完那次请求会轻松些。
        # 停止请求之后不再发摘要请求：暂停收尾要尽快结束，历史保持原样。
        if outcome.kind != "cancelled":
            maybe_compact(messages, session, recorder)
        result = _wrap_up(
            messages,
            session,
            turn,
            outcome,
            held,
            system,
            recorder,
            cancel=cancel,
            goal_mode=goal_mode,
        )
        if recorder is not None:
            # 只有普通 final 才算这一轮完成；撞步数上限、被停止、没跑完都算不完整。
            finished = result.kind == "final" and result.code == 0
            recorder.end("completed" if finished else "incomplete")
        # 轮后提取放在结束标记之后：提取只看已经结束的轮次，看到的原文才是完整的。
        # 停止请求之后不再发提取请求，别把“暂停”拖成一次新的模型等待。
        if result.kind != "cancelled":
            _memory_after_turn(session, log)
        return result
    except BaseException:
        _abort_turn(messages, session, mark)
        session.subagents.request_close_turn(turn)
        raise
    finally:
        session.current_cancel = previous_cancel


def _ensure_goal_visible(messages: list[dict[str, Any]], session: Session) -> None:
    """请求之前补齐 Goal 快照：有效历史里最后一份不是当前状态时追加一份。

    和计划快照同一个调用点（agent_loop 的 before_step）：上一批 tool_result 已经
    全部进历史、下一个请求还没发，所以不会插进一组 tool_use / tool_result 中间。
    没有 Goal 时只在旧快照还在历史里时补一份“没有 Goal”的清除标记；本来就没提过
    Goal 的会话不会多出一行。
    """
    if session.goal is None:
        return
    text = goal_context.pending_snapshot(messages, session.goal)
    if text is None:
        return
    session_history.append_message(messages, session_history.text_message("user", text))


def _ensure_plan_visible(messages: list[dict[str, Any]], session: Session) -> None:
    """请求之前补齐计划快照：有效历史里最后一份不是当前状态时追加一份。

    调用点是 agent_loop 的 before_step，也就是上一批 tool_result 已经全部进历史、
    下一个请求还没发的时候，所以不会插进一组 tool_use / tool_result 中间。
    和上一条同角色时由 append_message 合并，保住 user / assistant 交替。

    只追加，不改写历史；空计划只有在需要覆盖旧快照时才补清空标记。
    """
    text = plan_context.pending_snapshot(messages, session.plan)
    if text is None:
        return
    session_history.append_message(messages, session_history.text_message("user", text))


def _inject_memory(
    session: Session,
    messages: list[dict[str, Any]],
    task: str,
    recent: list[dict[str, Any]],
    turn: int,
    recorder: SessionRecorder | None,
) -> None:
    """轮首筛选并追加记忆块。只追加新块，不改写已经发出去的历史。

    选不出来、没有新版本、预算不够都安静跳过；写记录失败要高抬贵手——
    那是会话文件的问题，走 run_turn 的中断路径。
    """
    if session.memory is None:
        return
    try:
        selected = session.memory.select(task, recent)
    except Exception as error:  # 筛选是辅助能力，失败就这一轮不注入
        _line(f"⚠ 记忆：筛选出错（{type(error).__name__}: {error}）", sys.stderr)
        return
    if not selected:
        return

    room = _injection_room(session, messages)
    if room <= 0:
        _line("（上下文接近上限，本轮不注入记忆）", sys.stderr)
        return
    block = session.memory_context.inject(messages, selected, turn=turn, room_chars=room)
    if block is None:
        return
    if recorder is not None:
        recorder.memory(block)
    session_history.append_message(
        messages, {"role": "user", "content": [{"type": "text", "text": block.text}]}
    )


def _injection_room(session: Session, messages: list[dict[str, Any]]) -> int:
    """这一轮还能往上下文里塞多少字符的记忆。

    留到触发线为止：再往里塞就该压缩了。按字符给因为注入的是文字；
    预算不够时宁可整条不注入，也不把条目截半。
    """
    budget = _budget(session)
    if budget.effective <= 0:
        return MAX_BLOCK_CHARS
    used = _context_size(session, messages)
    room_tokens = int(budget.effective * compact.TRIGGER_RATIO - used)
    if room_tokens <= 0:
        return 0
    return min(MAX_BLOCK_CHARS, int(room_tokens * compact.CHARS_PER_TOKEN))


def _memory_after_turn(session: Session, log: SessionLog | None) -> None:
    """轮后提取：失败只报，不把这一轮判成失败。"""
    if session.memory is None:
        return
    try:
        session.memory.after_turn(
            log=log,
            session_id=log.id if log is not None else "",
        )
    except Exception as error:  # 记忆是辅助能力，坏了也不能拖垮主流程
        _line(f"⚠ 记忆：轮后处理出错（{type(error).__name__}: {error}）", sys.stderr)


def _abort_turn(
    messages: list[dict[str, Any]],
    session: Session,
    mark: int,
) -> None:
    """中断/出错后把内存对齐到磁盘，并把这一轮标记成中断结束。

    读不出文件就什么都不动（别把原始错误盖掉）；写不进恢复标记也一样——
    原始异常还在往上抛，用户会看到那条。
    """
    log = session.record
    if log is None:
        del messages[mark:]
        return
    try:
        history = session_history.rebuild(log.read())
    except SessionError:
        return
    if session.restored_conversation:
        # 这一场是从恢复的对话视图接着聊的：对齐时也只用文字，别把旧工具块塞回来
        messages[:] = history.conversation
        session.memory_context.reset()
    else:
        messages[:] = history.messages
        session.memory_context.load(history.memory_blocks)
    # 历史刚被整份换过，旧锚点不再对应任何现存内容；注入集合跟着恢复出来的历史走
    session.context_anchor = None
    if history.unfinished_turn is None:
        return
    try:
        _write_recovery(log, history)
    except SessionError:
        pass


def _main_steps(
    messages: list[dict[str, Any]],
    session: Session,
    turn: int,
    system: prompt.Prompt,
    recorder: SessionRecorder | None = None,
    *,
    goal_mode: bool = False,
    cancel: threading.Event | None = None,
) -> tuple[agent_loop.Outcome, list[str]]:
    """主 agent 的常规回合：跑到模型收尾，或者用满 MAX_STEPS。

    system 是本回合开头组装的那一份快照：每次请求都原样发同一份，计划更新也不会
    改动它。计划和 Goal 快照在 before_step 里补进消息（缺了才补），所以同一回合里
    system 不变，变的是消息。

    goal_mode 时换成完整工具清单（多两个 Goal 工具），dispatch 也显式放行它们；
    普通回合两份清单都不给，模型看不到也调不到。

    模型准备收尾的那段文本先压着不发（held）：这一回合还有子 agent 没交报告的话，
    等收齐了再让它综合；没有的话当场就发。
    """
    held: list[str] = []
    schemas = GOAL_TOOL_SCHEMAS if goal_mode else TOOL_SCHEMAS

    def render_system(step: int) -> str:
        return system.render()

    def on_text(text: str, final: bool) -> None:
        if final and session.subagents.has_pending(turn):
            held.append(text)
            return
        _render(text)
        if not final:
            _line()

    def execute(call: dict[str, Any]) -> dict[str, Any]:
        name = str(call.get("name") or "")
        _line(f"→ {_describe_call(call)}")
        with session.activity(f"执行工具 {name or '?'}"):
            if goal_mode:
                # Goal 工具只在 Goal 回合放行；普通回合连 allow_goal 都不传。
                result = dispatch(call, session.permissions, allow_goal=True)
            else:
                result = dispatch(call, session.permissions)
        mark = "失败" if result["is_error"] else "ok"
        _line(f"← {mark} · {len(result['content'])} 字符")
        session.stats.record_tool(name, bool(result["is_error"]))
        return result

    def before_step(current: list[dict[str, Any]]) -> None:
        _ensure_goal_visible(current, session)
        _ensure_plan_visible(current, session)

    def recover_context(current):
        if recorder is None or session.record is None:
            return False
        _line("（上下文超限，正在压缩历史后重试）", sys.stderr)
        new, _ = _compress(session, current, reactive=True)
        if new is None:
            return False
        recorder.compact(new)
        current[:] = new
        session.context_anchor = None
        session.memory_context.rebase(current)
        return True

    def request_with_recovery(current, system_text, tools):
        from .model_errors import ModelRequestError, is_context_overflow

        try:
            return session.request(current, system_text, tools)
        except ModelRequestError as error:
            if not (is_context_overflow(error) or error.status == 413):
                raise
            if not recover_context(current):
                raise
            return session.request(current, system_text, tools)

    outcome = agent_loop.run_steps(
        messages,
        request=request_with_recovery,
        system=render_system,
        tools=schemas,
        execute=execute,
        max_steps=MAX_STEPS,
        on_text=on_text,
        on_tools_done=_line,
        before_step=before_step,
        recover_context=recover_context,
        record=recorder,
        cancel=cancel,
    )
    return outcome, held


def _wrap_up(
    messages: list[dict[str, Any]],
    session: Session,
    turn: int,
    outcome: agent_loop.Outcome,
    held: list[str],
    system: prompt.Prompt,
    recorder: SessionRecorder | None = None,
    *,
    cancel: threading.Event | None = None,
    goal_mode: bool = False,
) -> agent_loop.Outcome:
    """回合收尾：收子 agent 的报告，必要时再请求一次综合，返回结构化结果。

    - 请求停止：先把这一轮起的 worker 关掉、等它们退出，不综合、不保留半截报告；
    - Goal 回合撞到步数上限：这一轮收在这里，不再发“工具已经收起来”的收尾请求，
      下一轮由 GoalRunner 用续跑消息接着做；
    - 正常收尾、还有没交付的报告：等 worker 全停 → 报告注入历史 → 综合 → 发最终答复；
    - 用满步数、还有没交付的报告：额外给一次综合请求（同样不带工具）；
    - 用满步数、没有报告可收：再要一次不带工具的收尾请求，把已经查到的东西说完；
    - 综合/收尾没成：把原始报告摆出来，明说这一回合没完成，不假装综合成功；
    - 其它失败：等 worker 停、把报告摆出来，再报失败原因。

    综合和收尾请求用本轮同一份 system（不再重新组装，也不重新拼计划），
    本身也进会话文件（record），但只在它们真的留在历史里时写。
    """
    if outcome.kind == "cancelled":
        _close_turn_workers(session, turn)
        return outcome

    if not session.subagents.has_pending(turn):
        if outcome.exhausted:
            if goal_mode:
                # Goal 会在下一轮继续。这里再发一次“工具收起来、给结论”的请求，
                # 会把一条“这一轮结束了”的指令留在历史里，下一轮模型容易重新规划。
                # 界面上由 GoalRunner 统一说明“到步数上限，继续下一轮”。
                _show_held(held)
                return outcome
            answer = _conclude_turn(messages, session, system, recorder, cancel=cancel)
            if _stop_requested(cancel):
                return _stopped(outcome)
            if answer:
                _show_held(held)
                _line(
                    f"（到 {MAX_STEPS} 步上限，工具已经收起；"
                    "下面是基于已经做完的部分）",
                    sys.stderr,
                )
                _render(answer)
                return replace(outcome, code=0, final_text=answer)
        _show_held(held)
        if outcome.problem:
            _line(outcome.problem, sys.stderr)
        return outcome

    reports = session.subagents.await_turn(turn)
    if _stop_requested(cancel):
        return _stopped(outcome)
    if not reports:
        _show_held(held)
        if outcome.problem:
            _line(outcome.problem, sys.stderr)
        return outcome

    report_text = format_reports(reports)
    if outcome.code == 0 or outcome.exhausted:
        try:
            answer = agent_loop.synthesize(
                messages,
                request=session.request,
                system=system.render(),
                report_text=report_text,
                record=recorder,
                cancel=cancel,
            )
        except SessionError:
            # 保存失败要走 run_turn 的中断路径；不能当成“综合请求失败”吞掉
            raise
        except RuntimeError as error:
            _show_unfinished(held, report_text, f"综合请求失败：{error}")
            return replace(outcome, kind="failed", code=1, problem=str(error))
        if _stop_requested(cancel):
            return _stopped(outcome)
        if answer:
            _render(answer)
            return replace(outcome, code=0, final_text=answer)
        _show_unfinished(held, report_text, "模型没有给出有效答复")
        return replace(outcome, kind="failed", code=1, problem="综合没有给出有效答复")

    _show_unfinished(held, report_text, outcome.problem or "这一回合没跑完")
    return outcome


def _stop_requested(cancel: threading.Event | None) -> bool:
    return cancel is not None and cancel.is_set()


def _stopped(outcome: agent_loop.Outcome) -> agent_loop.Outcome:
    """把已经收尾的结果改写成 cancelled，保留步数和工具计数。"""
    return replace(
        outcome,
        kind="cancelled",
        code=1,
        problem="（已请求停止：这一轮在安全的边界停下，已经开始的调用都留了结果）",
    )


def _close_turn_workers(session: Session, turn: int) -> None:
    """停止时关掉这一轮起的子 agent 并等它们退出，报告不再合并。"""
    if not session.subagents.has_pending(turn):
        return
    _line("（正在关闭这一轮的子 agent，暂停前不再合并它们的报告）", sys.stderr)
    session.subagents.request_close_turn(turn)
    with session.activity("等待子 agent 退出"):
        session.subagents.await_turn(turn)


def _show_held(held: list[str]) -> None:
    """把压着的收尾文本发出去（只有原本该等报告、最后又没报告可等时才会用到）。"""
    for text in held:
        _render(text)
        _line()


def _conclude_turn(
    messages: list[dict[str, Any]],
    session: Session,
    system: prompt.Prompt,
    recorder: SessionRecorder | None = None,
    *,
    cancel: threading.Event | None = None,
) -> str:
    """步数用完、又没有子 agent 报告要收：再要一次不带工具的结论。

    请求失败或没拿到有效文本就返回空字符串，调用方照旧报"没跑完"。
    cancel 置位时不发这次请求；请求途中收到停止请求就整段撤掉。
    """
    try:
        return agent_loop.conclude(
            messages,
            request=session.request,
            system=system.render(),
            record=recorder,
            cancel=cancel,
        )
    except SessionError:
        raise  # 保存失败不在这里吞：交给 run_turn 收尾
    except RuntimeError as error:  # 收尾失败不该比"没结论"更糟
        _line(f"✗ 收尾请求失败：{error}", sys.stderr)
        return ""


def _show_unfinished(held: list[str], report_text: str, problem: str) -> None:
    """综合没成功：把手里有的东西原样摆出来，明确这一回合没完成。"""
    _line()
    _line(f"（本回合未完成：{problem}）", sys.stderr)
    if held:
        _line("（下面是综合之前模型说的话）", sys.stderr)
        for text in held:
            _render(text)
            _line()
    _line("（下面是子 agent 的原始报告）", sys.stderr)
    _render(report_text)
    _line()


# ---------------------------------------------------------------------------
# 一次性和对话框
# ---------------------------------------------------------------------------


def run(task: str, session: Session, messages: list[dict[str, Any]] | None = None) -> int:
    """一次性：跑完就退出（退出码 0 完成 / 1 没跑完）。"""
    return run_turn(messages if messages is not None else [], task, session).code


def _ensure_goal(session: Session) -> GoalManager:
    """没有就建一个 GoalManager 并接上工具；已经有就只重新 bind 一次。

    单独调 repl 的测试不会走 main() 的装配，所以这里兜底。bind 是幂等的。
    """
    if session.goal is None:
        session.goal = GoalManager(session.plan)
    bind_goal(
        session.goal,
        goal_context.render_get_result,
        goal_context.render_update_result,
    )
    return session.goal


def _goal_command(line: str, runner: GoalRunner) -> None:
    """/goal 一族命令。只打印结果，状态机全在 GoalRunner 和 GoalManager。"""
    body = line[len("/goal"):].strip()
    if not body or body == "status":
        _line(runner.format_goal())
        _line()
        return

    command, _, argument = body.partition(" ")
    command = command.strip()
    argument = argument.strip()

    if command == "pause":
        if not runner.goal.has_goal:
            _line("（当前没有 Goal。用 /goal <描述> 创建一个）")
        elif not runner.busy:
            _line("（Goal 现在没有在执行，/goal 查看状态）")
        else:
            reason = argument or "用户请求暂停。"
            runner.pause(reason, wait=True)
            if runner.goal.status == "completed":
                _line("● Goal 已经完成，保持完成状态。")
            else:
                stop_reason = (runner.goal.snapshot() or {}).get("stop_reason", "")
                _line(f"● Goal 已暂停：{stop_reason or reason}")
        _line()
        return

    if command == "resume":
        if argument:
            _line("用法：/goal resume（不接受其它参数）")
        elif runner.busy:
            _line("✗ 上一次执行还没完全退出：等它停下来再恢复。", sys.stderr)
        elif not runner.goal.has_goal:
            _line("✗ 没有 Goal：先 /goal <描述> 创建一个。", sys.stderr)
        else:
            status = runner.goal.status
            if status == "completed":
                _line("✗ 这个 Goal 已经完成：/goal clear 之后才能开始新的。", sys.stderr)
            elif status == "active":
                _line("（这个 Goal 正在执行，不需要恢复）")
            else:
                _line("● Goal 已恢复，继续执行。")
                try:
                    runner.resume()
                except GoalError as error:
                    _line(f"✗ {error}", sys.stderr)
        _line()
        return

    if command == "clear":
        if argument:
            _line("用法：/goal clear（不接受其它参数）")
        elif not runner.goal.has_goal:
            _line("（当前没有 Goal）")
        else:
            runner.clear(reason="Goal 已清除。", wait=True)
            _line("● Goal 已清除；计划和工作区改动保留。")
        _line()
        return

    if command == "status":
        _line("用法：/goal status（不接受其它参数）")
        _line()
        return

    if command in {"update", "edit", "add", "limit"}:
        _line("（第一版不支持修改目标原文：/goal clear 之后重新创建）")
        _line()
        return

    # 其余都当作新的目标描述：已有 Goal 时 GoalRunner 会先清除它。
    if runner.busy:
        _line("✗ 当前还有执行没结束：先 /goal pause，等它完全停下再创建新的。", sys.stderr)
        _line()
        return
    _line(f"● Goal 已创建：{body}")
    _line("（先 update_plan 再设完成标准；/goal pause 暂停，/goal 看状态）")
    try:
        runner.start(body)
    except GoalError as error:
        _line(f"✗ {error}", sys.stderr)
    _line()


def repl(
    session: Session,
    messages: list[dict[str, Any]] | None = None,
    history: History | None = None,
) -> int:
    """对话框：一行一条任务，历史一直留着，所以上下文能接着聊。

    历史只往下追加；system 每轮按当时的规则和 Skill 目录重新组装，快照没变时
    前面几轮的请求开头逐字相同，服务端的前缀缓存才可能接着用（不承诺命中）。

    计划和 Goal 都跟这一场会话绑在一起：/new 换新对话时一起清空；
    界面要显示进度就读 PlanManager / GoalRunner 的快照，不要去聊天记录里找。
    子 agent 也属于这一场会话：/new 前先把它们关干净，再清记录。

    交互终端里任务和 Goal 都在工作线程跑，输入线程继续读终端，所以执行期间还能
    /goal pause。非交互终端没有第二个线程可协调，任务同步跑完再读下一行；Goal
    的自动续跑也在当前线程里，暂停只能在两轮之间通过外部方法触发。

    history 不为空表示这是 --resume 进来的：先显示恢复出来的对话和中断提示，
    再把恢复标记写回文件，然后等用户输入。恢复本身不发请求、不执行工具。
    """
    global _CURRENT_TERMINAL

    if messages is None:
        messages = []

    goal = _ensure_goal(session)
    terminal = session.terminal or Terminal()
    session.terminal = terminal
    previous_terminal = _CURRENT_TERMINAL
    _CURRENT_TERMINAL = terminal

    def emit(text: str, error: bool = False) -> None:
        _line(text, sys.stderr if error else None)

    runner: GoalRunner | None = None

    def sync_footer() -> None:
        # 常驻栏只在交互终端绘制；纯文本模式通过 /goal 查看完整状态。
        if runner is not None and terminal.interactive and goal_bar_enabled():
            terminal.set_footer(runner.footer_lines(terminal.columns))
        else:
            terminal.set_footer([])

    def sync_prompt() -> None:
        base = _prompt()
        busy = runner is not None and runner.busy
        terminal.set_prompt(f"执行中 {base}" if busy else base)

    def sync_ui() -> None:
        sync_footer()
        sync_prompt()

    def on_interrupt() -> None:
        if runner is not None and runner.busy:
            runner.interrupt()
        else:
            _line("（想退出打 /exit，或按 Ctrl-D）")

    try:
        _print_header(session)
        if history is not None:
            _print_history(history, session.record.path if session.record is not None else None)
            for warning in history.warnings:
                _line(warning, sys.stderr)
            _persist_recovery(session.record, history)
            _line()
        _line("输入任务回车发送；/help 看命令，/exit 退出。")
        if not terminal.interactive and sys.stdin.isatty() and sys.stdout.isatty():
            _line("（当前使用纯文本界面；设置 CARRYCODE_TUI=1 可启用交互界面）")
        _line()

        # 先把终端定下来（_prepare 失败会退回纯文本），再决定 GoalRunner 用不用
        # 后台线程：后台模式必须和真正的交互终端配套，否则普通输入会和执行抢着读。
        terminal.set_prompt(_prompt())
        terminal.start()
        runner = GoalRunner(
            session=session,
            messages=messages,
            goal=goal,
            run_turn=run_turn,
            emit=emit,
            on_change=sync_ui,
            background=terminal.interactive,
        )
        terminal.on_interrupt = on_interrupt
        assert runner is not None  # 上面刚建好；这里只是让静态检查知道循环里它不为空
        sync_ui()

        while True:
            sync_prompt()
            try:
                line = terminal.read_line().strip()
            except EOFError:
                _line()
                return 0
            except KeyboardInterrupt:
                # 没关掉 processed input 的终端会把 Ctrl-C 变成这里的中断；
                # 交互终端通常由输入线程接管，这一条只是兜底。
                on_interrupt()
                continue

            if not line:
                continue
            if line in {"/exit", "/quit"}:
                runner.shutdown()
                return 0
            if line == "/help":
                _line("  /help       这条帮助")
                _line("  /plan       看当前计划（只读）")
                _line("  /goal       看当前 Goal：状态、完成标准、计划（只读）")
                _line("  /goal <描述> 创建并启动一个跨回合目标")
                _line("  /goal pause  暂停 Goal（正在跑的回合会到安全边界停下）")
                _line("  /goal resume 恢复已暂停或被阻塞的 Goal")
                _line("  /goal clear  清除 Goal；计划和工作区改动保留")
                _line("  /memory     看项目记忆目录：条数、来源、整理进度（只读）")
                _line("  /context    看上下文占用：窗口、已用、锚点、估算系数")
                _line("  /compact    立刻压缩一次上下文（快照写进会话文件）")
                _line("  /sessions   列出当前工作目录下的会话（ID、时间、第一个问题）")
                _line("  /resume ID  恢复一条会话：显示历史，接着往下聊")
                _line("  /new        开一段新会话（历史和计划清空，旧记录保留）")
                _line("  /exit       退出（Ctrl-D 也行）")
                _line(
                    f"  其它输入都当任务发给模型；每轮最多 {MAX_STEPS} 次模型请求。"
                    "普通回合用满后补一次收尾，Goal 回合直接续跑下一轮。"
                )
                _line(f"  子 agent 由模型自己用 spawn_agent 派，只读，最多 {MAX_CONCURRENT} 个同时跑。")
                _line("  本地 Skill 放在 .carrycode/skills/<名字>/SKILL.md，模型用 load_skill 按需读正文。")
                _line("  项目规则读 CaAgent.md（全局、项目根、子目录）；项目记忆存在 ~/.carrycode/memory/ 下。")
                _line(
                    "  用户明确说「记住」时模型用 memory 工具当场写入；普通对话按 "
                    f"{EXTRACT_TRIGGER_TURNS} 轮或 {EXTRACT_TRIGGER_TOKENS:,} token 的门槛批量提取。"
                )
                if goal_bar_enabled():
                    _line("  Goal 在对话里一直有效：底部常驻栏显示目标、状态和计划进度；/goal 看完整状态。")
                else:
                    _line("  Goal 在对话里一直有效：/goal 看完整状态；CARRYCODE_GOAL_BAR=1 可打开常驻栏。")
                _line("  交互界面默认启用；CARRYCODE_PLAIN_UI=1 可切换到纯文本。")
                _line("  每一轮都会写进会话文件；退出时会打印恢复用的 ID。")
                _line()
                sync_ui()
                continue

            if line == "/goal" or line.startswith("/goal "):
                _goal_command(line, runner)
                sync_ui()
                continue

            # 会话切换可以先把执行停下来；其它命令在忙的时候拒绝，
            # 免得读一份还在变的历史，或者把两个回合叠在一起。
            resume_id = line[len("/resume"):].strip() if line.startswith("/resume ") else ""
            switching = line == "/new" or bool(resume_id)
            if switching:
                if runner.busy:
                    runner.pause("切换会话前先停止当前执行。", wait=True)
            elif runner.busy:
                hint = (
                    "或用 /goal pause 暂停"
                    if runner.goal.has_goal
                    else "或按 Ctrl-C 中断"
                )
                _line(
                    f"（正在执行：等这一轮结束，{hint}；"
                    "/new、/resume <id>、/exit 会先停止当前执行）",
                    sys.stderr,
                )
                continue

            if line == "/plan":
                _line(format_plan(session.plan.snapshot()))
                _line()
                sync_ui()
                continue
            if line == "/memory":
                if session.memory is None:
                    _line("（这一场会话没有装配项目记忆）")
                else:
                    for item in session.memory.describe():
                        _line(item)
                _line()
                sync_ui()
                continue
            if line == "/context":
                _show_context(session, messages)
                continue
            if line == "/compact":
                _compact_now(session, messages)
                _line()
                continue
            if line == "/sessions":
                _print_sessions(session)
                continue
            if line == "/resume" or line.startswith("/resume "):
                parts = line.split(maxsplit=1)
                if len(parts) < 2 or not parts[1].strip():
                    _line("用法：/resume <会话 ID>（先用 /sessions 看有哪些）")
                    _line()
                    continue
                if _resume_into(session, messages, parts[1].strip()):
                    # 只有真的换成另一条会话才清 Goal；恢复失败保留当前目标和会话。
                    runner.clear(reason="恢复其它会话，Goal 已清除。")
                sync_ui()
                continue
            if line == "/new":
                runner.clear(reason="新会话开始，Goal 已清除。")
                started, problem = _start_new_session(session)
                session.subagents.reset()
                messages.clear()
                session.plan.reset()
                session.memory_context.reset()  # 注入集合清空；项目记忆本身不动
                session.restored_conversation = False
                session.context_anchor = None
                if started and session.record is not None:
                    _line(
                        f"（已开新会话 {session.record.id}：历史、计划和 Goal 都已清空，"
                        "还在跑的子 agent 也关掉了；旧会话的记录还在，接着输入任务）"
                    )
                else:
                    _line(
                        "（历史、计划和 Goal 已清空，还在跑的子 agent 也关掉了；"
                        f"但新会话没建起来（{problem}），这次的对话不会保存）"
                    )
                _line()
                sync_ui()
                continue

            try:
                runner.submit(line)
            except KeyboardInterrupt:
                _line(
                    "（已中断这一轮；已经执行的部分留在会话里，"
                    "接着输入会带上它们，退出后也能恢复）",
                    sys.stderr,
                )
            except GoalError as error:
                _line(f"✗ {error}", sys.stderr)
            except RuntimeError as error:
                _line(f"✗ {error}", sys.stderr)
            if not terminal.interactive:
                _line()
            sync_ui()
    finally:
        try:
            if runner is not None:
                runner.shutdown()
        finally:
            if runner is not None:
                runner.dispose()
            terminal.stop()
            terminal.on_interrupt = None
            session.terminal = None
            _CURRENT_TERMINAL = previous_terminal


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="carrycode",
        description="CarryCode - 最小 agent loop：普通回合 13 个工具，Goal 回合多 2 个，带对话框",
    )
    parser.add_argument("prompt", nargs="*", help="要交给模型的任务；不写就进对话框")
    parser.add_argument("--version", action="store_true", help="打印版本")
    parser.add_argument(
        "--resume",
        metavar="ID",
        help="恢复指定会话（ID 在 /sessions 里看）；不给任务就进对话框接着聊",
    )
    parser.add_argument("--yes", action="store_true", help="常规审批不问，直接执行（风险自负）")
    parser.add_argument("--readonly", action="store_true", help="只读：写和执行一律拒绝")
    parser.add_argument("--allow-outside", action="store_true", help="放开工作区边界（写和读都放）")
    return parser


def _shutdown(session: Session) -> None:
    """退出前把子 agent 收干净。close 是协作式的，在途请求可能要等它返回或超时。"""
    try:
        session.subagents.close_all()
    except KeyboardInterrupt:
        _line("（又按了一次 Ctrl-C：不再等子 agent，直接退出）", sys.stderr)


def _mcp_command(argv: list[str]) -> int:
    from .mcp import NAME, load_config, save_config, safe_endpoint, valid_url

    parser = argparse.ArgumentParser(prog="carrycode mcp")
    commands = parser.add_subparsers(dest="command", required=True)
    add = commands.add_parser("add")
    add.add_argument("name")
    add.add_argument("--url", required=True)
    add.add_argument("--bearer-token-env")
    commands.add_parser("list")
    remove = commands.add_parser("remove")
    remove.add_argument("name")
    args = parser.parse_args(argv)
    try:
        servers = load_config()
        if args.command == "list":
            for name, config in sorted(servers.items()):
                _line(f"{name}: {safe_endpoint(config['url'])}")
        elif args.command == "add":
            if not NAME.fullmatch(args.name) or not valid_url(args.url):
                raise ValueError("服务名只能包含字母、数字、下划线和连字符；URL 必须是 HTTP(S) 地址且不能含凭据或片段。")
            if args.name in servers:
                raise ValueError("服务名已存在；请先删除再添加。")
            entry = {"url": args.url}
            if args.bearer_token_env:
                if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", args.bearer_token_env):
                    raise ValueError("认证环境变量名称无效。")
                entry["bearerTokenEnv"] = args.bearer_token_env
            servers[args.name] = entry
            save_config(servers)
            _line(f"已添加 MCP 服务 {args.name}，下次启动生效。")
        else:
            if args.name not in servers:
                raise ValueError("服务不存在。")
            del servers[args.name]
            save_config(servers)
            _line(f"已删除 MCP 服务 {args.name}，下次启动生效。")
        return 0
    except (OSError, ValueError, KeyError, TypeError) as error:
        _line(f"MCP: {error}", sys.stderr)
        return 2


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if raw_argv and raw_argv[0] == "mcp":
        return _mcp_command(raw_argv[1:])
    args = build_parser().parse_args(argv)

    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")

    if args.version:
        _line(f"CarryCode {__version__}")
        return 0

    task = " ".join(args.prompt).strip()

    config = load_config()
    if not config["api_key"]:
        _line("缺少 ANTHROPIC_API_KEY：写进 CarryCode\\.env，或设为环境变量。", sys.stderr)
        return 2

    if args.yes and args.readonly:
        _line("--yes 和 --readonly 不能同时用。", sys.stderr)
        return 2

    mode = "readonly" if args.readonly else ("auto" if args.yes else "ask")

    # Skill 先装配：审批要拿它的两个根目录当只读范围，子 agent 要拿这一轮的快照。
    # 目录只活在内存里，每轮开跑前 refresh 一次（见 run_turn）。
    skills = SkillManager(workspace=Path.cwd(), emit=_line)
    load_skill.bind(skills.load)

    permissions = Permissions(
        mode=mode,
        # asker 要拿到 Session（审批要读当前 Cancel 事件），Session 装配完再挂上。
        asker=None,
        workspace=Path.cwd(),
        allow_outside=args.allow_outside,
        read_roots=skills.roots,
    )

    # 一场会话一个计划：agent loop、update_plan 工具、/plan 共用这一个实例，
    # 谁也不另外存一份。它只活在内存里，新会话从空清单开始；
    # 恢复会话时也只恢复 messages，计划从空清单重新开始（产品文档 S2 的决定）。
    plan = PlanManager()
    update_plan.bind(plan, plan_context.render_result)
    # 目标也只活在内存里。模型通过两个 Goal 工具改状态，界面通过订阅刷新常驻栏。
    goal = GoalManager(plan)
    bind_goal(goal, goal_context.render_get_result, goal_context.render_update_result)

    # 固定规则：项目根在构造时算一次。每轮开头 refresh，内容变了才在终端说一声。
    rules = RuleManager(workspace=Path.cwd(), emit=_line)
    # 项目记忆跟着项目根走：同一个项目的新会话、恢复的会话共用一份；
    # 记忆请求在 Session 装配好之后注入（要用它那把请求锁和那份统计）。
    # status 走终端的等待状态：交互覆盖一行，非交互打一句普通文字。
    memory = MemoryManager(project_root=rules.project_root[0], emit=_line, status=_waiting)

    stats = SessionStats(model=config["model"], workspace=str(Path.cwd()))
    model = Model(config)
    # 子 agent 和主 agent 共用这一份 Model（也就共用一把请求锁），
    # 状态行也从 _line 出去：整行、加锁，不跟主线程的渲染交错。
    subagents = SubAgentManager(
        model=model,
        permissions=permissions,
        workspace=Path.cwd(),
        stats=stats,
        emit=_line,
    )
    bind_agents(subagents)
    store = SessionStore(workspace=Path.cwd())
    session = Session(
        config=config,
        model=model,
        permissions=permissions,
        plan=plan,
        skills=skills,
        subagents=subagents,
        stats=stats,
        rules=rules,
        memory=memory,
        goal=goal,
        store=store,
    )
    # 审批等待要看这一轮有没有收到停止信号：Cancel 事件在 run_turn 里挂到 session 上。
    permissions.asker = lambda request: _ask_permission(session, request)
    memory.bind_request(_memory_request(session))
    # memory 工具只给主 agent：worker 的白名单里没有它，写记忆始终由主 agent 做。
    memory_tool.bind(_memory_tool_handler(session))

    hooks = Hooks()
    hooks.on(SESSION_END, make_session_report_hook())
    hooks.emit(SESSION_START, stats=stats)

    if not rich_available():
        _line(
            "（没装 rich：markdown 按纯文本显示；pip install rich 后重开即可渲染）",
            sys.stderr,
        )

    # 会话文件先准备好：--resume 打开指定的那条，否则直接开一条新的。
    # 开不出来就退化成“只在内存里聊”，并明确告诉用户这次不会保存。
    messages: list[dict[str, Any]] = []
    history: History | None = None
    if args.resume:
        history = _open_history(session, args.resume)
        if history is None:
            return 2
        # 保留旧工具调用和结果，不会重新执行它们。
        messages = history.messages
    else:
        started, problem = _start_new_session(session)
        if not started:
            _line(f"（本次对话不会保存：{problem}）", sys.stderr)

    from .mcp import Manager as McpManager
    mcp_manager = McpManager(lambda message: _line(message, sys.stderr))
    try:
        mcp_manager.start()
        if not task:
            # 没给任务就进对话框
            try:
                return repl(session, messages, history)
            except KeyboardInterrupt:
                _line()
                return 0

        _print_header(session)
        _line()
        if history is not None:
            _print_history(history, session.record.path if session.record is not None else None)
            for warning in history.warnings:
                _line(warning, sys.stderr)
            _persist_recovery(session.record, history)
            _line()
        try:
            return run(task, session, messages)
        except KeyboardInterrupt:
            _line("（已中断）", sys.stderr)
            return 130
        except RuntimeError as error:
            _line(f"✗ {error}", sys.stderr)
            return 1
    finally:
        mcp_manager.close()
        # 先收子 agent，再出报告：报告里的请求数把子 agent 的也算进去。
        # 正常退出、Ctrl-C、请求失败都算会话结束，报告只出一次，放在这里最省心。
        _print_saved_session(session)
        if session.record is not None:
            session.record.close()  # 正常退出释放写锁；进程被杀时由操作系统释放
        _shutdown(session)
        if session.goal is not None:
            session.goal.dispose()
        hooks.emit(SESSION_END, stats=stats)


if __name__ == "__main__":
    raise SystemExit(main())
