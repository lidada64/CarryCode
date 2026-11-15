"""直观体验上下文压缩（不联网、不花 token）。

做法：用一个本地假模型跑**真正的** `run_turn` 和**真正的**会话文件，只把窗口调小，
让压缩在可接受的时间发生。全程不碰网络。

它会依次给你看五样东西：

    1. 每一轮结束时的上下文占用，以及越过触发线之后压缩前后的对比
    2. 会话文件里的记录序列，标出 compact 快照落在第几行、属于哪一轮
    3. 压缩后的历史长什么样：一条摘要加最近那几条消息
    4. 拿重建函数从会话文件里恢复一遍，逐字比对内存里的历史（应当完全一致）
    5. 恢复出来给人看的历史里，压缩标记出现在哪一轮

所有文件都在 CarryCode/.demo-compact/ 下，每次运行先清空这个目录。
跑完可以直接打开里面的 JSONL，对照终端上的输出看。

假模型不返回 usage，所以这里全程没有锚点，占用是纯估算；真实会话里锚点来自服务端。
窗口按比例调过，尾段预算和最少保留条数的关系跟真实窗口一致，所以压缩的幅度是真的。

用法（在 CarryCode 仓库根）：

    .\\run-compact-demo.cmd
    python scripts\\compact_demo.py
"""

from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from carrycode import compact, plan_context, session_history, session_store  # noqa: E402
from carrycode import __main__ as cli  # noqa: E402
from carrycode.permissions import Permissions  # noqa: E402
from carrycode.plan import PlanManager  # noqa: E402
from carrycode.session_report import SessionStats  # noqa: E402
from carrycode.skills import SkillManager  # noqa: E402
from carrycode.subagents import SubAgentManager  # noqa: E402
from carrycode.tools import bind_agents, load_skill, update_plan  # noqa: E402

DEMO_ROOT = REPO_ROOT / ".demo-compact"
WORKSPACE = DEMO_ROOT / "workspace"
SESSIONS = DEMO_ROOT / "sessions"

# 真实的 deepseek-flash 是 1M。演示调到 200K，跑几十轮就能看到一次压缩。
DEMO_WINDOW = "200000"
MAX_TURNS = 140
PROGRESS_EVERY = 20

TASK = "任务：把工作区里的文件逐个看一遍，说清各自负责什么，并挑出重复的地方。" + "细节" * 1400
REPLY = "回答：看完了。这里有三处重复的校验逻辑，建议合并到 validators.py。" + "结论" * 1400

SUMMARY = """1. 原始目标：把工作区里的文件逐个看一遍，说清各自负责什么，并挑出重复的地方。
2. 已做的决定：合并重复校验逻辑到 validators.py，不改动对外接口。
3. 改过和读过的文件：carrycode/render.py、carrycode/model.py、tests/test_render.py。
4. 失败过的尝试：直接删掉重复函数会让 test_render 报 AttributeError，已回退。
5. 用户的约束：只用标准库；不要动 tests/ 下的断言。
6. 当前状态：重复逻辑已定位，尚未开始合并。
7. 被压缩的范围：前面若干轮的工具读取与对话。文件内容不在上下文中，需要时重新读取。"""


def line(text: str = "") -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def rule(title: str) -> None:
    line()
    line("=" * 74)
    line(title)
    line("=" * 74)


class FakeModel:
    """普通请求回长文本，摘要请求回一段七段式摘要。"""

    def __init__(self) -> None:
        self.requests = 0
        self.summary_requests = 0

    def call(self, messages, system, tools, cancel=None):
        self.requests += 1
        if system == compact.SUMMARY_SYSTEM:
            self.summary_requests += 1
            return {"content": [{"type": "text", "text": SUMMARY}], "stop_reason": "end_turn"}
        return {"content": [{"type": "text", "text": REPLY}], "stop_reason": "end_turn"}


def usage_line(session: cli.Session, messages: list) -> str:
    budget = cli._budget(session)
    used = cli._context_size(session, messages)
    percent = used / budget.effective * 100 if budget.effective else 0.0
    return f"{used:>7,} / {budget.effective:,} token（{percent:5.1f}%）"


def record_annotation(kind: str) -> str:
    return {
        "session": "会话头：ID、工作目录、创建时间",
        "message": "一条完整消息",
        "tool_start": "工具开始执行",
        "tool_result": "工具结果原文",
        "turn_end": "这一轮结束",
        "compact": "★ 压缩快照：恢复就从这里重建",
        "recovery": "恢复时补的合成结果",
    }.get(kind, kind)


def main() -> int:
    shutil.rmtree(DEMO_ROOT, ignore_errors=True)
    WORKSPACE.mkdir(parents=True)
    SESSIONS.mkdir(parents=True)
    (WORKSPACE / "notes.txt").write_text("演示工作区，删掉 .demo-compact 无影响。\n", encoding="utf-8")
    os.environ[compact.WINDOW_ENV] = DEMO_WINDOW

    config = {"api_key": "demo", "base_url": "https://demo.invalid", "model": "deepseek-flash"}
    permissions = Permissions(mode="auto", workspace=WORKSPACE)
    plan = PlanManager()
    update_plan.bind(plan, plan_context.render_result)
    skills = SkillManager(workspace=WORKSPACE / ".carrycode/empty", home=DEMO_ROOT / "empty-skills")
    load_skill.bind(skills.load)
    stats = SessionStats(model=config["model"], workspace=str(WORKSPACE))
    model = FakeModel()
    subagents = SubAgentManager(model=model, permissions=permissions, workspace=WORKSPACE, stats=stats)
    bind_agents(subagents)
    store = session_store.SessionStore(WORKSPACE, root=SESSIONS)
    log = store.create(model=config["model"])
    session = cli.Session(
        config=config,
        model=model,
        permissions=permissions,
        plan=plan,
        skills=skills,
        subagents=subagents,
        stats=stats,
        store=store,
        record=log,
    )

    budget = cli._budget(session)
    rule("一、预算")
    line(f"窗口 {budget.window:,}（{budget.source}）· 输出预留 {budget.max_output:,}")
    line(f"可用输入 {budget.effective:,} · 触发线 {int(compact.TRIGGER_RATIO * 100)}% = "
         f"{int(budget.effective * compact.TRIGGER_RATIO):,} token")
    line(f"尾段预算 {compact.tail_budget(budget.effective):,} token · 最少保留 {compact.MIN_KEEP_MESSAGES} 条")
    line(f"会话文件 {log.path}")
    line()
    line("假模型不返回 usage，所以全程没有锚点，占用是纯估算。")

    # 回答太长，演示里不渲染；进度由本脚本自己打
    cli.render_markdown = lambda text, stream=None: None

    rule("二、一轮一轮跑，看占用怎么涨、压缩在哪一轮发生")
    line()
    line(f"{'轮次':>4}  {'上下文占用':<40}  消息条数")
    line("-" * 74)

    messages: list = []
    compactions: list[dict] = []
    first_compact_turn: int | None = None

    for index in range(1, MAX_TURNS + 1):
        before_count = len(messages)
        before_used = cli._context_size(session, messages)
        cli.run_turn(messages, TASK, session)
        after_used = cli._context_size(session, messages)

        if len(messages) < before_count:
            compactions.append({"turn": index, "before": before_count, "before_used": before_used})
            line(f"{index:>4}  {'→ 压缩：' + usage_line(session, messages):<40}  "
                 f"{before_count} → {len(messages)} 条")
            if first_compact_turn is None:
                first_compact_turn = index
        elif index % PROGRESS_EVERY == 0:
            line(f"{index:>4}  {usage_line(session, messages):<40}  {len(messages)} 条")

        if first_compact_turn is not None and index >= first_compact_turn + 2:
            break

    if not compactions:
        line("没有触发压缩：把 DEMO_WINDOW 调小，或把 MAX_TURNS 调大再试。")

    rule("三、会话文件里到底写了什么")
    records = session_store.read_records(log.path).records
    compact_positions = [position for position, record in enumerate(records) if record.data.get("type") == "compact"]
    line(f"共 {len(records)} 行，其中 compact 记录 {len(compact_positions)} 条。")
    if compact_positions:
        line("下面只打印压缩快照前后几行：")
        line()
        for position in compact_positions:
            for record in records[max(0, position - 2) : position + 3]:
                kind = str(record.data.get("type"))
                mark = "  ←" if kind == "compact" else ""
                line(f"  第 {record.line:>3} 行  turn {record.data.get('turn')!s:<3}  "
                     f"{kind:<12} {record_annotation(kind)}{mark}")
            line()

    rule("四、压缩快照长什么样")
    snapshots = [record.data["messages"] for record in records if record.data.get("type") == "compact"]
    if not snapshots:
        line("这次没有快照。")
    else:
        snapshot = snapshots[-1]
        line(f"压缩后保留 {len(snapshot)} 条消息，估计 {compact.base_estimate(snapshot):,} token")
        line()
        line("第一条（摘要消息，开头是自动加的说明）：")
        for text_line in snapshot[0]["content"][0]["text"].splitlines():
            line(f"   {text_line}")
        line()
        line(f"后面 {len(snapshot) - 1} 条是最近的消息，角色依次是：")
        line("   " + " → ".join(str(message.get("role")) for message in snapshot[1:]))

    rule("五、拿会话文件重建一遍，和内存里的历史逐字比对")
    history = session_history.rebuild(log.read())
    same = history.messages == messages
    line(f"重建出来 {len(history.messages)} 条，内存里 {len(messages)} 条，完全一致：{'是' if same else '否'}")
    markers = [
        (view.turn, item.state)
        for view in history.turns
        for item in view.items
        if item.kind == "compact"
    ]
    line(f"恢复出来给人看的历史里，压缩标记出现 {len(markers)} 处：{markers}")
    for warning in history.warnings:
        line(f"警告：{warning}")
    line()
    line("恢复时看到的最后几轮（压缩标记是一个占位行，旧消息不展开）：")
    for view in history.turns[-3:]:
        line(f"  ── 第 {view.turn} 轮 · {cli.OUTCOME_LABEL.get(view.outcome, view.outcome)} ──")
        for item in view.items:
            if item.kind == "compact":
                line("    ── 压缩快照（已生效：下面的模型上下文从这份快照重建）──")
            elif item.kind == "user":
                line(f"    › {item.text[:60]}…")
            elif item.kind == "text":
                line(f"    （回答）{item.text[:60]}…")

    rule("六、结论")
    line(f"压缩次数 {len(compactions)} · 摘要请求 {model.summary_requests} 次 · "
         f"全部模型请求 {model.requests} 次 · 跑了 {index} 轮")
    if compactions:
        first = compactions[0]
        line(f"第一次压缩在第 {first['turn']} 轮：{first['before']} 条消息 "
             f"（估计 {first['before_used']:,} token）压成 {len(snapshots[-1])} 条。")
    line(f"演示目录保留着，可以直接打开看：{log.path}")
    log.close()
    update_plan.bind(None)
    bind_agents(None)
    load_skill.bind(None)
    return 0 if same else 1


if __name__ == "__main__":
    raise SystemExit(main())
