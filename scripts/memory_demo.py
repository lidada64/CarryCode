"""直观体验固定规则与项目记忆（不联网、不花 token）。

做法和 compact_demo 一样：本地假模型，跑**真正的** `run_turn`、**真正的**会话文件
和**真正的**记忆目录，只把窗口按比例调小，让压缩在可接受的时间发生。

依次给你看七样东西：

    1. 规则发现：全局、项目根、子目录三份 CaAgent.md 的覆盖顺序
    2. 第一轮：用户明确要求记住 → 模型调 memory 工具当场写入 → 记忆文件和目录长什么样
    3. 第二轮：相关问题 → 模型筛选 → 注入块追加在用户提问后面（日志里也有记录）
    4. 继续跑，直到触发压缩：摘要后面仍然有记忆，恢复重建逐字一致
    5. 重启恢复：只带回对话文字，记忆下一轮重新筛选
    6. 同一项目里的新会话：记忆从磁盘重新加载并再次注入
    7. 目录结构、MEMORY.md 和 state.json

顺便能看到批量提取的门槛：第一轮明确写入不会推进提取进度，短对话要攒到 5 轮
（或者内容到 1,200 估算 token）才会发一次提取请求。

所有文件都在 CarryCode/.demo-memory/ 下，每次运行先清空这个目录。
跑完可以直接打开里面的 JSONL 和记忆文件对照着看。

假模型不返回 usage，所以这里全程没有锚点，占用是纯估算；真实会话里锚点来自服务端。
窗口按比例调过，尾段预算和最少保留条数的关系跟真实窗口一致，压缩的幅度是真的。

用法（在 CarryCode 仓库根）：

    .\\run-memory-demo.cmd
    python scripts\\memory_demo.py
"""

from __future__ import annotations

import json
import os
import shutil
import sys
from collections import Counter
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from carrycode import compact, memory, plan_context, session_history, session_store  # noqa: E402
from carrycode import __main__ as cli  # noqa: E402
from carrycode.permissions import Permissions  # noqa: E402
from carrycode.plan import PlanManager  # noqa: E402
from carrycode.rules import RuleManager  # noqa: E402
from carrycode.session_report import SessionStats  # noqa: E402
from carrycode.skills import SkillManager  # noqa: E402
from carrycode.subagents import SubAgentManager  # noqa: E402
from carrycode.tools import bind_agents, load_skill, update_plan
from carrycode.tools import memory as memory_tool  # noqa: E402

DEMO_ROOT = REPO_ROOT / ".demo-memory"
PROJECT = DEMO_ROOT / "project"
WORKSPACE = PROJECT / "src"
HOME = DEMO_ROOT / "home"
MEMORY_ROOT = DEMO_ROOT / "memory"
SESSIONS = DEMO_ROOT / "sessions"

# 真实的 deepseek-flash 是 1M。演示调到 9K，十几轮就能看到一次压缩。
DEMO_WINDOW = "9000"
MAX_TURNS = 16

TASK = "任务：把工作区里的文件逐个看一遍，说清各自负责什么。" + "细节" * 260
REPLY = "回答：看完了。这里有三处重复的校验逻辑，建议合并到 validators.py。" + "结论" * 700

SUMMARY = """1. 原始目标：把工作区里的文件逐个看一遍，说清各自负责什么。
2. 已做的决定：合并重复校验逻辑到 validators.py，不改对外接口。
3. 改过和读过的文件：carrycode/render.py、carrycode/model.py。
4. 失败过的尝试：直接删重复函数会让 test_render 报错，已回退。
5. 用户的约束：用 tab 缩进，行宽 100。
6. 当前状态：重复逻辑已定位，尚未开始合并。
7. 被压缩的范围：前面若干轮对话与工具读取。文件内容不在上下文里，需要时重新读取。"""

CHECKS: list[tuple[bool, str]] = []


def line(text: str = "") -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def rule(title: str) -> None:
    line()
    line("=" * 74)
    line(title)
    line("=" * 74)


def check(ok: bool, message: str) -> None:
    CHECKS.append((bool(ok), message))
    line(f"  [{'ok' if ok else '!!'}] {message}")


class FakeModel:
    """按 system 分派：主对话、筛选、提取、摘要各回各的，够把链路走通。

    main_tool 非空时，下一次主对话先回一个 tool_use，用来演示模型调 memory 工具。
    """

    def __init__(self) -> None:
        self.select = "[0]"
        self.extract = "[]"
        self.summary = SUMMARY
        self.main = REPLY
        self.main_tool: dict | None = None
        self.calls: Counter[str] = Counter()

    def call(self, messages, system, tools, cancel=None, purpose=None):
        if system == memory.SELECT_SYSTEM:
            kind, text = "select", self.select
        elif system == memory.EXTRACT_SYSTEM:
            kind, text = "extract", self.extract
        elif system == memory.CONSOLIDATE_SYSTEM:
            kind, text = "consolidate", "[]"
        elif system == compact.SUMMARY_SYSTEM:
            kind, text = "summary", self.summary
        else:
            kind, text = "main", self.main
        self.calls[kind] += 1
        if kind == "main" and self.main_tool is not None:
            tool = self.main_tool
            self.main_tool = None
            return {
                "content": [
                    {"type": "tool_use", "id": "demo-tool-1", "name": tool["name"], "input": tool["input"]}
                ],
                "stop_reason": "tool_use",
            }
        return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def make_session(model: FakeModel, log: session_store.SessionLog) -> cli.Session:
    permissions = Permissions(mode="auto", workspace=WORKSPACE)
    plan = PlanManager()
    update_plan.bind(plan, plan_context.render_result)
    skills = SkillManager(workspace=WORKSPACE, home=HOME / "skills")
    load_skill.bind(skills.load)
    stats = SessionStats(model="deepseek-flash", workspace=str(WORKSPACE))
    subagents = SubAgentManager(
        model=model, permissions=permissions, workspace=WORKSPACE, stats=stats
    )
    bind_agents(subagents)
    rules = RuleManager(
        workspace=WORKSPACE, home=HOME, project_root=PROJECT, emit=line
    )
    manager = memory.MemoryManager(
        project_root=PROJECT, root=MEMORY_ROOT, emit=line, status=cli._waiting
    )
    store = session_store.SessionStore(WORKSPACE, root=SESSIONS)
    session = cli.Session(
        config={"api_key": "demo", "base_url": "https://demo.invalid", "model": "deepseek-flash"},
        model=model,
        permissions=permissions,
        plan=plan,
        skills=skills,
        subagents=subagents,
        stats=stats,
        rules=rules,
        memory=manager,
        store=store,
        record=log,
        # 窗口按 DEMO_WINDOW 走；输出预留调到 1000，可用输入才有 8000
        budget=compact.resolve_budget("deepseek-flash", "", 1_000),
    )
    manager.bind_request(
        lambda messages, system, tools, purpose="memory": session.request(
            messages, system, tools, track_context=False, purpose=purpose
        )
    )
    # 主模型明确要求记住时走 memory 工具；逻辑仍在 MemoryManager 里
    memory_tool.bind(cli._memory_tool_handler(session))
    return session


def texts(messages: list) -> list[str]:
    result: list[str] = []
    for message in messages:
        for block in message.get("content") or []:
            if (
                isinstance(block, dict)
                and block.get("type") == "text"
                and isinstance(block.get("text"), str)
            ):
                result.append(block["text"])
    return result


def memory_text(messages: list) -> str:
    for text in texts(messages):
        if text.startswith("[项目记忆]"):
            return text
    return ""


def records(log: session_store.SessionLog) -> list[dict]:
    return [record.data for record in session_store.read_records(log.path).records]


def injects(log: session_store.SessionLog) -> list[dict]:
    return [record for record in records(log) if record.get("type") == "memory_inject"]


def run_turn(session: cli.Session, messages: list, task: str) -> None:
    # 回答太长，演示里不渲染；进度由本脚本自己打
    cli.render_markdown = lambda text, stream=None: None
    cli.run_turn(messages, task, session)


def main() -> int:
    # 老控制台（GBK）放不下的符号退回替代字符，别让演示因为一个圈点崩掉
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")
    shutil.rmtree(DEMO_ROOT, ignore_errors=True)
    (WORKSPACE / "sub").mkdir(parents=True)
    (PROJECT / ".git").mkdir()
    (HOME / ".carrycode").mkdir(parents=True)
    SESSIONS.mkdir(parents=True)
    (WORKSPACE / "notes.txt").write_text("演示工作区，删掉 .demo-memory 无影响。\n", encoding="utf-8")

    (HOME / ".carrycode" / "CaAgent.md").write_text(
        "全局：用中文回答，命令和路径保持原样。\n", encoding="utf-8"
    )
    (PROJECT / "CaAgent.md").write_text(
        "项目：只用标准库；提交前跑一遍单元测试。\n", encoding="utf-8"
    )
    (WORKSPACE / "CaAgent.md").write_text(
        "目录 src：改动前先读 tests/ 下的同名测试。\n", encoding="utf-8"
    )
    os.environ[compact.WINDOW_ENV] = DEMO_WINDOW

    model = FakeModel()
    store = session_store.SessionStore(WORKSPACE, root=SESSIONS)
    log = store.create(model="deepseek-flash")
    session = make_session(model, log)
    messages: list = []

    rule("一、规则发现：越具体的目录越优先")
    snapshot = session.rules.refresh()
    for item in snapshot.files:
        line(f"  [{item.label}] {item.path}")
        line(f"      {item.text}")
    check(
        [item.label for item in snapshot.files] == ["全局", "项目根", "目录 src"],
        "三份 CaAgent.md 按「全局 → 项目根 → 子目录」排列",
    )
    prompt = cli.make_system(catalog=session.skills.catalog, rules=snapshot).render()
    check(
        prompt.index("规则：\n1.") < prompt.index("全局：用中文回答")
        < prompt.index("目录 src：改动前先读"),
        "稳定规则在前，项目规则按「全局 → 项目根 → 子目录」排在环境后面",
    )

    rule("二、第一轮：用户明确要求记住 → memory 工具当场写入")
    model.main_tool = {
        "name": "memory",
        "input": {
            "action": "save",
            "name": "缩进用 tab",
            "type": "user",
            "description": "用户要求 Python 缩进用 tab",
            "body": "写 Python 用 tab 缩进，不要用空格。和现有代码保持一致。",
        },
    }
    line("> 记住：以后写 Python 用 tab 缩进，不要用空格。")
    run_turn(session, messages, "记住：以后写 Python 用 tab 缩进，不要用空格。")
    entries = session.memory.entries
    check(len(entries) == 1, "memory 工具在轮次结束之前就写入了 1 条记忆")
    check(model.calls["extract"] == 0, "还没到批量提取门槛：这一轮没有发提取请求")
    if entries:
        entry = entries[0]
        line()
        line(f"记忆 id {entry.id} · {entry.name}（{entry.type_label}，修订 {entry.revision}）")
        line(f"来源：会话 {entry.source_session} 第 {entry.source_turn} 轮")
        line("条目文件：")
        entry_text = session.memory.store.entry_path(entry.id).read_text(encoding="utf-8")
        for text_line in entry_text.splitlines():
            line(f"  {text_line}")
        line("MEMORY.md：")
        catalog_text = session.memory.store.catalog_path.read_text(encoding="utf-8")
        for text_line in catalog_text.splitlines():
            line(f"  {text_line}")
        check(
            entry.source_session == log.id and entry.source_turn == 1,
            "来源是当前轮已经落盘的用户消息，不是编出来的",
        )
        check(
            session.memory.state.processed_through(log.id) == 0,
            "明确写入不推进批量提取进度：那一轮还要按普通对话处理",
        )
        check(memory_text(messages) == "", "这一轮的请求已经发完，记忆不会倒着改写历史")

    rule("三、第二轮：相关问题触发筛选和注入")
    model.extract = "[]"
    line("> 第一次写代码，缩进用哪种？")
    run_turn(session, messages, "第一次写代码，缩进用哪种？")
    block = memory_text(messages)
    check(bool(block), "记忆被追加进上下文")
    if block:
        line()
        line("注入块（追加在本轮用户提问后面）：")
        for text_line in block.splitlines():
            line(f"  {text_line}")
    injected = injects(log)
    check(len(injected) == 1, "会话文件里有 1 条 memory_inject 记录")
    if injected:
        line()
        line("memory_inject 记录（来自会话文件）：")
        line("  " + json.dumps(injected[0], ensure_ascii=False)[:300])
        check(injected[0]["text"] == block, "记录里的正文就是实际发出去的那一块")
    main_system = cli.make_system(
        catalog=session.skills.catalog, rules=session.rules.snapshot
    ).render()
    check("缩进用 tab" not in main_system, "记忆正文不进主 system，只追加在消息里")

    rule("四、继续跑，直到压缩：摘要后面仍然有记忆")
    model.extract = "[]"
    compacts = []
    for index in range(3, MAX_TURNS + 1):
        before = compact.base_estimate(messages)
        run_turn(session, messages, TASK)
        found = [record for record in records(log) if record.get("type") == "compact"]
        if found:
            compacts = found
            after = compact.base_estimate(messages)
            line(f"  第 {index} 轮触发压缩：{before:,} → {after:,} 字符估算")
            break
    check(bool(compacts), "跑了十几轮之后压缩过一次")
    check(model.calls["extract"] >= 1, "攒够 5 个未处理轮次之后，批量提取发过请求")
    if compacts:
        first_texts = [b["text"] for b in messages[0]["content"]]
        check(first_texts[0].startswith("[上下文压缩]"), "压缩后第一条是摘要")
        memory_blocks = [text for text in first_texts if text.startswith("[项目记忆]")]
        check(len(memory_blocks) == 1, "摘要后面跟着一块项目记忆")
        check(bool(memory_blocks) and memory_blocks[0] == block, "重新放进去的是同一块正文")
        line()
        line("压缩后的第一条消息（摘要 + 记忆，只看开头几行）：")
        for text_line in first_texts[0].splitlines()[:4]:
            line(f"  {text_line}")
        if memory_blocks:
            for text_line in memory_blocks[0].splitlines()[:3]:
                line(f"  {text_line}")
        history = session_history.rebuild(log.read())
        check(history.messages == messages, "拿会话文件重建的历史和内存逐字一致")
        check(
            [b["text"] for b in history.memory_blocks] == [block],
            "恢复出来的有效注入块就是摘要后面那一块",
        )
        check(
            session.memory_context.versions(messages) == {entries[0].id: 1},
            "压缩后新的前缀里这一条仍然算已注入",
        )

    rule("五、重启恢复：只带回对话文字，记忆下一轮重新筛选")
    log.close()
    reopened = store.open(log.id)
    history = session_history.rebuild(reopened.read())
    reopened.close()
    current = store.create(model="deepseek-flash")
    resumed = make_session(model, current)
    resumed_messages: list = []
    line("恢复出来的历史（工具调用、结果和旧的记忆块都不回放）：")
    resumed_ok = cli._resume_into(resumed, resumed_messages, log.id)
    check(resumed_ok, "会话恢复成功")
    check(resumed_messages == history.conversation, "恢复的上下文只含交流文字")
    check(memory_text(resumed_messages) == "", "旧的记忆注入块没有被重新塞回上下文")
    line("> 恢复后问：缩进和行宽按什么来？")
    before_count = len(injects(resumed.record))
    run_turn(resumed, resumed_messages, "缩进和行宽按什么来？")
    after_count = len(injects(resumed.record))
    check(
        after_count == before_count + 1,
        "恢复后的上下文里没有那块记忆，下一轮重新筛选并注入",
    )
    check(memory_text(resumed_messages) == block, "重新放进去的还是同一块正文")
    resumed.record.close()

    rule("六、同一项目的新会话：记忆从磁盘重新加载")
    new_log = store.create(model="deepseek-flash")
    fresh = make_session(model, new_log)
    fresh_messages: list = []
    line("> 新会话：缩进用哪种？")
    run_turn(fresh, fresh_messages, "新会话：缩进用哪种？")
    fresh_block = memory_text(fresh_messages)
    check(bool(fresh_block), "新会话第一轮就注入了项目记忆")
    check(len(injects(new_log)) == 1, "新会话只写一条 memory_inject 记录")
    check(
        [entry.name for entry in fresh.memory.entries] == ["缩进用 tab"],
        "记忆条目来自项目目录，不是会话文件",
    )
    new_log.close()

    rule("七、项目目录：正文、目录、进度各管一件事")
    for path in sorted(MEMORY_ROOT.rglob("*")):
        if path.is_file():
            line(f"  {path.relative_to(DEMO_ROOT)}")
    state_path = fresh.memory.store.state_path
    if state_path.exists():
        line()
        line("state.json：")
        lines = state_path.read_text(encoding="utf-8").splitlines()
        for text_line in lines:
            line(f"  {text_line}")

    rule("八、结论")
    failed = [message for ok, message in CHECKS if not ok]
    line(f"检查 {len(CHECKS)} 项，通过 {len(CHECKS) - len(failed)} 项，失败 {len(failed)} 项")
    line(
        f"模型请求：主对话 {model.calls['main']} 次 · 筛选 {model.calls['select']} 次 · "
        f"提取 {model.calls['extract']} 次 · 摘要 {model.calls['summary']} 次"
    )
    line(
        f"批量提取门槛：5 个未处理轮次 或 {memory.EXTRACT_TRIGGER_TOKENS:,} 估算 token；"
        f"明确要求记忆由 memory 工具当场写入，不等门槛"
    )
    line(f"演示目录保留着，可以直接打开看：{DEMO_ROOT}")
    update_plan.bind(None)
    bind_agents(None)
    load_skill.bind(None)
    memory_tool.bind(None)
    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
