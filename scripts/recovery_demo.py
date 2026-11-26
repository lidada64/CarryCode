"""直观查看 CarryCode 的错误兜底（不联网、不花 token）。

兜底分三层，这里按层各跑一遍：

    A  model.py       一次请求失败：重试、共享冷却、放弃
    B  agent_loop.py  模型答得不完整：丢掉截断的调用、续写、压缩后继续
    C  __main__.py    上下文超限：真的压缩历史、真的写快照，再重发一次

A 层走**真的 HTTP**：本地起一个假服务，按脚本回 429/529/500/坏 JSON/慢响应。
所以错误解析、重试等待、共享冷却都是线上同一套代码。
B、C 层把模型换成本进程里的假对象；循环、会话文件、压缩是投影和落盘都是真的。

每个场景都按同一顺序写：

    注入什么 → 代码怎么判定 → 实际做了什么 → 结果 → 没有兜底会怎样

最后一张判定表把所有场景收在一起；有任何一项不符，退出码是 1。

所有文件都在 CarryCode/.demo-recovery/ 下，每次运行先清空。

用法（在 CarryCode 仓库根）：

    .\\run-recovery-demo.cmd
    python scripts\\recovery_demo.py
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socket
import sys
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_ROOT))

from carrycode import agent_loop, compact, plan_context, session_store  # noqa: E402
from carrycode import __main__ as cli  # noqa: E402
from carrycode import model as model_module  # noqa: E402
from carrycode.model import Closed, Model  # noqa: E402
from carrycode.model_errors import ModelRequestError  # noqa: E402
from carrycode.permissions import Permissions  # noqa: E402
from carrycode.plan import PlanManager  # noqa: E402
from carrycode.session_report import SessionStats  # noqa: E402
from carrycode.skills import SkillManager  # noqa: E402
from carrycode.subagents import SubAgentManager  # noqa: E402
from carrycode.tools import bind_agents, load_skill, update_plan  # noqa: E402

DEMO_ROOT = REPO_ROOT / ".demo-recovery"
WORKSPACE = DEMO_ROOT / "workspace"
SESSIONS = DEMO_ROOT / "sessions"

# 窗口调小一点，压缩才看得出前后差别；输出预留仍然是 MAX_TOKENS。
DEMO_WINDOW = "20000"

# C 层压缩后要看到的摘要：真实摘要是模型写的，这里用一段固定的假摘要。
SUMMARY = (
    "1. 原始目标：把工作区里的文件逐个看一遍，说清各自负责什么。\n"
    "2. 已做的决定：先读 render.py 和 model.py，不急着改。\n"
    "3. 改过和读过的文件：carrycode/render.py、carrycode/model.py。\n"
    "4. 失败过的尝试：无。\n"
    "5. 用户的约束：只依赖标准库；不要动 tests/ 下的断言。\n"
    "6. 当前状态：前面几段的阅读记录已压缩，尚未开始改。\n"
    "7. 被压缩的范围：前面 4 条消息的阅读记录。"
)

# 种子历史里重复的正文：够长，压缩才值得做。
FILLER = (
    "这一轮在查渲染层的兜底：没有 rich 的时候标题用下划线、行内标记去掉、"
    "代码块缩进，全程不输出 ANSI。顺手记下几个待办：窗口预算按比例给，"
    "尾段保留不跟着窗口涨；压缩快照落盘之后才替换内存；恢复时只回放对话文字。"
)

PORT = 0  # main() 里填成假服务的端口


# ---------------------------------------------------------------------------
# 输出：和逐轮演示一样，先给结论，再给细节
# ---------------------------------------------------------------------------


def line(text: str = "") -> None:
    sys.stdout.write(text + "\n")
    sys.stdout.flush()


def rule(title: str) -> None:
    line()
    line("=" * 78)
    line(title)
    line("=" * 78)


class Expect:
    """把「期望 vs 实际」攒成一份说明；有一项不符，这个场景就算没通过。"""

    def __init__(self) -> None:
        self.problems: list[str] = []

    def true(self, condition: bool, message: str) -> None:
        if not condition:
            self.problems.append(message)

    @property
    def ok(self) -> bool:
        return not self.problems


@dataclass
class Scene:
    key: str
    title: str
    summary: str
    injected: str
    decision: str
    actions: list[str]
    result: str
    without: str
    ok: bool
    problems: list[str] = field(default_factory=list)


def scene(
    key: str,
    title: str,
    summary: str,
    expect: Expect,
    *,
    injected: str,
    decision: str,
    actions: list[str],
    result: str,
    without: str,
) -> Scene:
    item = Scene(
        key=key,
        title=title,
        summary=summary,
        injected=injected,
        decision=decision,
        actions=actions,
        result=result,
        without=without,
        ok=expect.ok,
        problems=expect.problems,
    )
    line()
    line(f"── {key} · {title}")
    line(f"   注入      {injected}")
    line(f"   代码判定  {decision}")
    for index, action in enumerate(actions):
        prefix = "   实际动作  " if index == 0 else "             "
        line(f"{prefix}{action}")
    line(f"   结果      {result}")
    line(f"   没有兜底  {without}")
    if item.ok:
        line("   判定      ✓ 通过")
    else:
        line("   判定      ✗ 没通过")
        for problem in item.problems:
            line(f"             · {problem}")
    return item


# ---------------------------------------------------------------------------
# 本地假服务：按脚本回 HTTP 错误
# ---------------------------------------------------------------------------


@dataclass
class Step:
    status: int = 200
    body: Any = None
    headers: dict[str, str] = field(default_factory=dict)
    raw: str | None = None
    delay: float = 0.0


class Stub:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._steps: deque[Step] = deque()

    def reset(self, steps: list[Step]) -> None:
        with self._lock:
            self._steps = deque(steps)

    def take(self) -> Step | None:
        with self._lock:
            return self._steps.popleft() if self._steps else None


STUB = Stub()


def error_body(
    error_type: str,
    message: str,
    *,
    code: str | None = None,
    request_id: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {"type": "error", "error": {"type": error_type, "message": message}}
    if code:
        payload["error"]["details"] = {"error_code": code}
    if request_id:
        payload["request_id"] = request_id
    return payload


def text_reply(text: str, stop_reason: str = "end_turn") -> dict[str, Any]:
    return {"content": [{"type": "text", "text": text}], "stop_reason": stop_reason}


class StubHandler(BaseHTTPRequestHandler):
    """一个极小的 Anthropic Messages 端点：只按脚本回，不理解请求内容。"""

    def do_POST(self) -> None:  # noqa: N802 - http.server 的命名约定
        length = int(self.headers.get("content-length") or 0)
        self.rfile.read(length)
        step = STUB.take() or Step(
            status=500,
            body=error_body("demo_error", "演示脚本用完了预定的响应"),
        )
        if step.delay:
            time.sleep(step.delay)
        body = step.raw.encode("utf-8") if step.raw is not None else json.dumps(
            step.body if step.body is not None else {}, ensure_ascii=False
        ).encode("utf-8")
        try:
            self.send_response(step.status)
            self.send_header("content-type", "application/json")
            for name, value in step.headers.items():
                self.send_header(name, value)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        except OSError:
            pass  # 客户端已经超时走人

    def log_message(self, *_args: object) -> None:
        pass


class TimedModel(Model):
    """记录每次真实 HTTP 尝试的时间点；重试逻辑本身一行没改。"""

    def __init__(self, config: dict[str, str]) -> None:
        super().__init__(config)
        self.attempts: list[dict[str, Any]] = []
        self.started = time.monotonic()

    def send(self, messages, system, tools):
        began = time.monotonic()
        at = began - self.started
        who = threading.current_thread().name
        try:
            data = super().send(messages, system, tools)
        except ModelRequestError as error:
            self.attempts.append({"at": at, "took": time.monotonic() - began, "thread": who, "error": error})
            raise
        self.attempts.append({"at": at, "took": time.monotonic() - began, "thread": who, "data": data})
        return data


def make_model(port: int | None = None) -> TimedModel:
    return TimedModel(
        {
            "api_key": "demo-key-not-real",
            "base_url": f"http://127.0.0.1:{port if port is not None else PORT}",
            "model": "demo-model",
        }
    )


def timeline(attempts: list[dict[str, Any]], *, since: float | None = None) -> list[str]:
    """把尝试列表变成「t+0.00 第 1 次 → 结果」这样的几行。"""
    if not attempts:
        return ["（一次请求都没发出去）"]
    base = attempts[0]["at"] if since is None else since
    lines = []
    for index, attempt in enumerate(attempts, 1):
        when = attempt["at"] - base
        if "data" in attempt:
            what = "200，拿到回答"
        else:
            what = str(attempt["error"])
        lines.append(f"t+{when:.2f} 第 {index} 次 → {what}")
    return lines


def free_port() -> int:
    """占一个端口再放掉：接下来连它一定是「没人监听」。"""
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


# ---------------------------------------------------------------------------
# A 层：一次请求失败（model.py）
# ---------------------------------------------------------------------------


def scene_a1() -> Scene:
    STUB.reset(
        [
            Step(
                status=529,
                body=error_body("overloaded_error", "Overloaded", request_id="req-a1"),
                headers={"retry-after": "0.2", "request-id": "req-a1"},
            ),
            Step(body=text_reply("这是第二次请求的回答。")),
        ]
    )
    model = make_model()
    started = time.monotonic()
    data = model.call([], "", [])
    elapsed = time.monotonic() - started
    expect = Expect()
    expect.true(len(model.attempts) == 2, f"期望 2 次请求，实际 {len(model.attempts)} 次")
    expect.true(bool(data.get("content")), "第二次请求没有拿到回答")
    expect.true(elapsed >= 0.19, f"没有按 Retry-After 等 0.2 秒（实际 {elapsed:.2f} 秒）")
    return scene(
        "A1",
        "529 过载：等 0.2 秒再发一次",
        "529 过载 → 等 0.2 秒重试 → 成功",
        expect,
        injected="HTTP 529 overloaded_error，Retry-After: 0.2，请求 ID req-a1",
        decision="5xx 可重试；服务给了 Retry-After，就按它等",
        actions=timeline(model.attempts),
        result=f"拿到回答，请求共 {len(model.attempts)} 次，这一轮照常结束（用时 {elapsed:.2f} 秒）",
        without="用户直接看到 HTTP 529，这一轮白跑",
    )


def scene_a2() -> Scene:
    STUB.reset(
        [
            Step(status=500, body=error_body("api_error", "Internal server error", request_id="req-a2")),
            Step(body=text_reply("退避之后拿到的回答。")),
        ]
    )
    model = make_model()
    started = time.monotonic()
    data = model.call([], "", [])
    elapsed = time.monotonic() - started
    gap = 0.0
    if len(model.attempts) == 2:
        gap = model.attempts[1]["at"] - model.attempts[0]["at"]
    expect = Expect()
    expect.true(len(model.attempts) == 2, f"期望 2 次请求，实际 {len(model.attempts)} 次")
    expect.true(gap >= 0.45, f"两次尝试只隔了 {gap:.2f} 秒，指数退避没有生效")
    expect.true(bool(data.get("content")), "第二次请求没有拿到回答")
    return scene(
        "A2",
        "500 服务端错误：没有 Retry-After 就退避",
        "500 → 退避约 0.5 秒 → 成功",
        expect,
        injected="HTTP 500 api_error，不带 Retry-After",
        decision="5xx 可重试；服务没给等待时间，用指数退避 + 随机抖动（首次约 0.5 秒）",
        actions=timeline(model.attempts),
        result=f"第二次成功，总共 {elapsed:.2f} 秒；用户只感觉这一次慢了一点",
        without="用户直接看到 HTTP 500，这一轮白跑",
    )


def scene_a3() -> Scene:
    STUB.reset(
        [
            Step(
                status=429,
                body=error_body("rate_limit_error", "Number of requests exceeded", request_id="req-a3"),
                headers={"retry-after": "0.8"},
            ),
            Step(body=text_reply("请求 A 的回答")),
            Step(body=text_reply("请求 B 的回答")),
        ]
    )
    model = make_model()
    answers: dict[str, Any] = {}
    failures: list[BaseException] = []

    def worker(label: str) -> None:
        try:
            answers[label] = model.call([], "", [])
        except BaseException as error:  # 演示里不该发生，发生了也要报出来
            failures.append(error)

    first = threading.Thread(target=worker, args=("请求 A",), name="请求 A")
    first.start()
    deadline = time.monotonic() + 2
    while not model.attempts and time.monotonic() < deadline:
        time.sleep(0.01)
    time.sleep(0.10)
    second = threading.Thread(target=worker, args=("请求 B",), name="请求 B")
    second.start()
    first.join(5)
    second.join(5)

    by_thread: dict[str, list[dict[str, Any]]] = {}
    for attempt in model.attempts:
        by_thread.setdefault(attempt["thread"], []).append(attempt)
    a = by_thread.get("请求 A", [])
    b = by_thread.get("请求 B", [])
    gap = b[0]["at"] - a[0]["at"] if a and b else 0.0
    expect = Expect()
    expect.true(not failures, f"有请求失败了：{failures}")
    expect.true(len(a) == 2, f"请求 A 期望 2 次尝试，实际 {len(a)} 次")
    expect.true(len(b) == 1, f"请求 B 期望 1 次尝试，实际 {len(b)} 次")
    expect.true(gap >= 0.6, f"请求 B 距 A 的失败只隔了 {gap:.2f} 秒，没有一起等冷却")
    expect.true(len(answers) == 2, "两个请求没有都拿到回答")

    ordered = sorted(model.attempts, key=lambda item: item["at"])
    actions = []
    for attempt in ordered:
        what = "200，拿到回答" if "data" in attempt else str(attempt["error"])
        actions.append(f"t+{attempt['at'] - ordered[0]['at']:.2f} {attempt['thread']} → {what}")
    actions.append(
        f"请求 B 比 A 的第一次尝试晚 {gap:.2f} 秒才发；冷却期内它没有发出任何请求"
    )
    return scene(
        "A3",
        "429 限流：进程里的请求共享一段冷却",
        "429 → 共享冷却，两个请求一起等 → 都成功",
        expect,
        injected="HTTP 429 rate_limit_error，Retry-After: 0.8；先起请求 A，0.1 秒后再起请求 B",
        decision="429 可重试，并且写入进程内共享冷却；拿到请求锁后先看冷却，还在冷却就等",
        actions=actions,
        result="A 重试成功，B 在冷却结束后才发、一次成功；这一轮不会被两次限流打穿",
        without="A 重试时可能又撞上限流，B 也跟着一起撞，两个请求互相拖累",
    )


def scene_a4() -> Scene:
    STUB.reset(
        [
            Step(
                status=429,
                body=error_body(
                    "rate_limit_error",
                    "You have reached your usage limit",
                    code="enforced_spend_limit_reached",
                    request_id="req-a4",
                ),
            )
        ]
    )
    model = make_model()
    started = time.monotonic()
    error: ModelRequestError | None = None
    try:
        model.call([], "", [])
    except ModelRequestError as caught:
        error = caught
    elapsed = time.monotonic() - started
    expect = Expect()
    expect.true(error is not None, "额度耗尽却没有报错")
    expect.true(len(model.attempts) == 1, f"额度耗尽不该重试，实际发了 {len(model.attempts)} 次")
    expect.true(
        error is not None and error.error_code == "enforced_spend_limit_reached",
        "错误码没有保留到 ModelRequestError 里",
    )
    expect.true(elapsed < 0.5, f"额度耗尽不该等待，实际用了 {elapsed:.2f} 秒")
    return scene(
        "A4",
        "429 额度耗尽：不重试",
        "429 额度耗尽 → 一次就报，不重试",
        expect,
        injected="HTTP 429，error_code=enforced_spend_limit_reached（额度用完）",
        decision="错误码是额度上限 → 直接判成不可重试，重试只会白等",
        actions=timeline(model.attempts),
        result=f"立刻把错误报给这一轮（用时 {elapsed:.2f} 秒），错误码原样留在异常里",
        without="重试两次、白等几十秒，最后还是同样的额度错误",
    )


def scene_a5() -> Scene:
    STUB.reset(
        [
            Step(
                status=400,
                body=error_body(
                    "invalid_request_error",
                    "messages: roles must alternate",
                    request_id="req-a5",
                ),
            )
        ]
    )
    model = make_model()
    error: ModelRequestError | None = None
    try:
        model.call([], "", [])
    except ModelRequestError as caught:
        error = caught
    expect = Expect()
    expect.true(error is not None and error.status == 400, "400 没有原样抛出来")
    expect.true(len(model.attempts) == 1, f"400 不该重试，实际发了 {len(model.attempts)} 次")
    return scene(
        "A5",
        "400 参数错误：不重试",
        "400 参数错误 → 一次就报",
        expect,
        injected="HTTP 400 invalid_request_error（请求本身不合法）",
        decision="4xx 里只有 408/409/429 可重试；400 不是临时故障，重发也一样",
        actions=timeline(model.attempts),
        result="错误原样抛给调用方，不浪费重试",
        without="同一份不合法的请求再发两次，结果一样，还多等一会儿",
    )


def scene_a6() -> Scene:
    STUB.reset(
        [
            Step(
                status=529,
                body=error_body("overloaded_error", "Overloaded", request_id="req-a6"),
                headers={"x-should-retry": "false", "request-id": "req-a6"},
            )
        ]
    )
    model = make_model()
    error: ModelRequestError | None = None
    try:
        model.call([], "", [])
    except ModelRequestError as caught:
        error = caught
    expect = Expect()
    expect.true(error is not None and error.status == 529, "529 没有原样抛出来")
    expect.true(len(model.attempts) == 1, f"服务说别重试，实际发了 {len(model.attempts)} 次")
    return scene(
        "A6",
        "服务端说「别重试」：听它的",
        "529 但服务说别重试 → 一次就报",
        expect,
        injected="HTTP 529 过载，但响应头 x-should-retry: false",
        decision="状态码本来可重试，但服务端明确标了 false → 不重试",
        actions=timeline(model.attempts),
        result="一次就报，等待和重试都省掉",
        without="无视服务端的标记硬重试，只会在它明确不想接的时候继续打",
    )


def scene_a7() -> Scene:
    STUB.reset(
        [
            Step(
                status=429,
                body=error_body("rate_limit_error", "Slow down", request_id="req-a7"),
                headers={"retry-after": "40"},
            )
        ]
    )
    model = make_model()
    started = time.monotonic()
    error: ModelRequestError | None = None
    try:
        model.call([], "", [])
    except ModelRequestError as caught:
        error = caught
    elapsed = time.monotonic() - started
    expect = Expect()
    expect.true(error is not None, "没有报错")
    expect.true(
        error is not None and "已超过自动重试等待上限" in str(error),
        "没有说明「等待超过上限」",
    )
    expect.true(len(model.attempts) == 1, f"不该再发请求，实际发了 {len(model.attempts)} 次")
    expect.true(elapsed < 0.5, f"不该真的等 40 秒（实际 {elapsed:.2f} 秒）")
    return scene(
        "A7",
        "服务要求等 40 秒：超过 30 秒上限就不等",
        "Retry-After 40 秒 → 超过上限，不等",
        expect,
        injected="HTTP 429，Retry-After: 40（超过 MAX_RETRY_WAIT = 30 秒）",
        decision="可重试，但这次等待会超出总等待预算 → 不睡，直接报",
        actions=timeline(model.attempts),
        result=f"立刻报错，并说明服务要求的等待超过了自动重试上限（用时 {elapsed:.2f} 秒）",
        without="进程原地睡 40 秒，用户以为卡死了，还可能睡完再失败",
    )


def scene_a8() -> Scene:
    STUB.reset(
        [
            Step(status=500, body=error_body("api_error", "Internal server error", request_id="req-a8")),
            Step(status=500, body=error_body("api_error", "Internal server error", request_id="req-a8")),
            Step(status=500, body=error_body("api_error", "Internal server error", request_id="req-a8")),
        ]
    )
    model = make_model()
    started = time.monotonic()
    error: ModelRequestError | None = None
    try:
        model.call([], "", [])
    except ModelRequestError as caught:
        error = caught
    elapsed = time.monotonic() - started
    expect = Expect()
    expect.true(error is not None and error.status == 500, "最后没有把 500 抛出来")
    expect.true(len(model.attempts) == 3, f"期望 1 次 + 2 次重试，实际 {len(model.attempts)} 次")
    expect.true(elapsed >= 1.4, f"两次重试间隔太短（总共 {elapsed:.2f} 秒）")
    return scene(
        "A8",
        "连续 500：重试两次后放弃",
        "连续 500 → 重试两次后放弃（共 3 次）",
        expect,
        injected="HTTP 500 × 3（MAX_RETRIES = 2）",
        decision="可重试，但重试次数用完了 → 把最后一次错误抛出去",
        actions=timeline(model.attempts),
        result=f"最终仍然失败，这一轮拿到的是带请求 ID 的 500（用时 {elapsed:.2f} 秒）",
        without="要么一次就放弃，要么无限重试把调用方挂住",
    )


def scene_a9() -> Scene:
    port = free_port()
    model = make_model(port)
    error: ModelRequestError | None = None
    try:
        model.call([], "", [])
    except ModelRequestError as caught:
        error = caught
    expect = Expect()
    expect.true(error is not None, "连不上却没有报错")
    expect.true(
        error is not None and error.cause_type == "connection",
        f"错误原因不是连接失败：{getattr(error, 'cause_type', None)}",
    )
    expect.true(len(model.attempts) == 3, f"期望 1 次 + 2 次重试，实际 {len(model.attempts)} 次")
    return scene(
        "A9",
        "连不上服务：重试两次后放弃",
        "连不上 → 重试两次后放弃（共 3 次）",
        expect,
        injected=f"127.0.0.1:{port} 没有服务在监听（连接被拒绝）",
        decision="连接类错误可重试 → 按指数退避重发",
        actions=timeline(model.attempts)
        + ["每次连接尝试本身要 2 秒左右（Windows 连本机空端口就是这样）；两次重试的等待仍是 0.5 / 1 秒"],
        result="三次都没连上，把「连不上某个地址」的原因报出来",
        without="一次连不上就报错，短暂的本地网络抖动也会让这一轮白跑",
    )


def scene_a10() -> Scene:
    STUB.reset(
        [
            Step(delay=0.45, body=text_reply("这一份会被超时丢掉")),
            Step(body=text_reply("超时重试之后拿到的回答。")),
        ]
    )
    model = make_model()
    original = model_module.REQUEST_TIMEOUT
    model_module.REQUEST_TIMEOUT = 0.25  # 单次请求超时压到 0.25 秒，演示才跑得完
    started = time.monotonic()
    data: dict[str, Any] = {}
    error: BaseException | None = None
    try:
        data = model.call([], "", [])
    except BaseException as caught:
        error = caught
    finally:
        model_module.REQUEST_TIMEOUT = original
    elapsed = time.monotonic() - started
    expect = Expect()
    expect.true(error is None, f"重试之后仍然失败：{error}")
    expect.true(len(model.attempts) == 2, f"期望超时 1 次 + 重试 1 次，实际 {len(model.attempts)} 次")
    expect.true(bool(data.get("content")), "重试没有拿到回答")
    return scene(
        "A10",
        "请求超时：重试一次就成功",
        "超时一次 → 重试成功",
        expect,
        injected="第一次请求在 0.25 秒内没返回（服务实际要 0.45 秒）",
        decision="超时可重试 → 退避约 0.5 秒后重发；第二次服务很快就答了",
        actions=timeline(model.attempts),
        result=f"用户拿到的是一份正常回答，不是「请求超时」（总共 {elapsed:.2f} 秒）",
        without="一次慢响应就让整轮失败，用户得重说一遍",
    )


def scene_a11() -> Scene:
    STUB.reset([Step(raw="这不是 JSON，只是服务端的一段坏响应")])
    model = make_model()
    error: ModelRequestError | None = None
    try:
        model.call([], "", [])
    except ModelRequestError as caught:
        error = caught
    expect = Expect()
    expect.true(error is not None, "坏响应却没有报错")
    expect.true(
        error is not None and error.cause_type == "invalid_response",
        f"错误原因不是 invalid_response：{getattr(error, 'cause_type', None)}",
    )
    expect.true(len(model.attempts) == 1, f"坏 JSON 当前不重试，实际发了 {len(model.attempts)} 次")
    return scene(
        "A11",
        "响应不是 JSON：不重试（当前行为）",
        "坏 JSON → 不重试",
        expect,
        injected="HTTP 200，正文不是 JSON",
        decision="解析失败记成 invalid_response；它不在可重试列表里 → 直接报",
        actions=timeline(model.attempts),
        result="把「返回的响应不是有效 JSON」报出来，不把坏响应当成正常回答",
        without="坏响应被当成空回答，这一轮悄悄失败，连原因都说不出",
    )


def scene_a12() -> Scene:
    STUB.reset(
        [
            Step(
                status=429,
                body=error_body("rate_limit_error", "Slow down", request_id="req-a12"),
                headers={"retry-after": "5"},
            )
        ]
    )
    model = make_model()
    cancel = threading.Event()
    timer = threading.Timer(0.15, cancel.set)
    timer.start()
    started = time.monotonic()
    error: BaseException | None = None
    try:
        model.call([], "", [], cancel)
    except BaseException as caught:
        error = caught
    finally:
        timer.cancel()
    elapsed = time.monotonic() - started
    expect = Expect()
    expect.true(isinstance(error, Closed), f"期望停下，实际：{type(error).__name__ if error else '没有报错'}")
    expect.true(len(model.attempts) == 1, f"停止后不该再发，实际发了 {len(model.attempts)} 次")
    expect.true(elapsed < 1.0, f"没有立刻停，等了 {elapsed:.2f} 秒")
    expect.true(
        error is not None and "等待模型重试时停止" in str(error),
        "停止原因不清楚",
    )
    return scene(
        "A12",
        "冷却等待中收到停止：立刻停",
        "冷却中按停止 → 立刻停，不重发",
        expect,
        injected="HTTP 429，Retry-After: 5；等待期间（0.15 秒后）按下停止",
        decision="等冷却时用可取消的等待；收到停止就抛 Closed，这次重试不发出",
        actions=[
            "t+0.00 第 1 次 → HTTP 429：Slow down（进入 5 秒冷却）",
            f"t+0.15 收到停止 → t+{elapsed:.2f} 返回，没有第 2 次请求",
        ],
        result=f"立即返回「已请求关闭」，总用时 {elapsed:.2f} 秒",
        without="停止要等满 5 秒冷却才生效，Ctrl-C 看起来失灵",
    )


# ---------------------------------------------------------------------------
# B 层：模型答得不完整（agent_loop.py）
# ---------------------------------------------------------------------------


def message_text(message: dict[str, Any]) -> str:
    content = message.get("content")
    if isinstance(content, str):
        return content
    if not isinstance(content, list):
        return ""
    return "\n".join(
        block.get("text", "")
        for block in content
        if isinstance(block, dict) and block.get("type") == "text"
    )


def run_script(
    replies: list[dict[str, Any]],
    *,
    recover=None,
    max_steps: int = 6,
) -> tuple[agent_loop.Outcome, list[dict[str, Any]], list[list[dict[str, Any]]], list[dict[str, Any]]]:
    """在假模型上跑真正的 run_steps：历史、续写、压缩回调都是真的。"""
    messages: list[dict[str, Any]] = [{"role": "user", "content": [{"type": "text", "text": "开始"}]}]
    queue = deque(replies)
    snapshots: list[list[dict[str, Any]]] = []
    executed: list[dict[str, Any]] = []

    def request(history, system, tools):
        snapshots.append(list(history))
        if not queue:
            return text_reply("（演示脚本用完了）")
        return queue.popleft()

    def execute(call):
        executed.append(call)
        return {"type": "tool_result", "tool_use_id": call.get("id", ""), "content": "ok"}

    outcome = agent_loop.run_steps(
        messages,
        request=request,
        system=lambda step: "演示 system",
        tools=[],
        execute=execute,
        max_steps=max_steps,
        recover_context=recover,
    )
    return outcome, messages, snapshots, executed


def scene_b1() -> Scene:
    outcome, messages, requests, executed = run_script(
        [
            {
                "stop_reason": "max_tokens",
                "content": [
                    {"type": "text", "text": "我先把目录读一遍"},
                    {"type": "tool_use", "id": "t1", "name": "bash", "input": {"command": "dir"}},
                ],
            },
            text_reply("完成了：目录里有三个文件。"),
        ]
    )
    continuation = message_text(requests[1][-1]) if len(requests) > 1 else ""
    still_called = any(
        isinstance(block, dict) and block.get("type") == "tool_use"
        for message in messages
        for block in message.get("content") or []
    )
    expect = Expect()
    expect.true(outcome.kind == "final", f"期望这一轮完成，实际 {outcome.kind}")
    expect.true(len(requests) == 2, f"期望 2 次请求，实际 {len(requests)} 次")
    expect.true(not executed, f"截断的工具调用不该执行，实际执行了 {len(executed)} 次")
    expect.true("上一次回答不完整" in continuation, "第 2 次请求里没有那句续写提示")
    expect.true(not still_called, "历史里还留着被截断的 tool_use")
    return scene(
        "B1",
        "max_tokens 截断：截断的工具不执行，续写",
        "max_tokens → 截断的调用不执行 → 续写完成",
        expect,
        injected="第 1 次响应 stop_reason=max_tokens，里面有一个可能不完整的 tool_use",
        decision="回答不完整 → 丢掉 tool_use（执行它等于执行半截命令），补一句续写提示",
        actions=[
            f"第 1 次 → max_tokens，文本 + 1 个 tool_use；实际执行 {len(executed)} 个工具",
            "历史里补一句「上一次回答不完整，请从当前进度继续，完成任务所需的下一步。」",
            "第 2 次 → end_turn，拿到完整回答",
        ],
        result=f"这一轮正常完成，工具执行 {len(executed)} 次",
        without="执行半截的 bash 命令；或者把不完整的回答当最终结果交出去",
    )


def scene_b2() -> Scene:
    outcome, messages, requests, executed = run_script(
        [
            {"stop_reason": "end_turn", "content": []},
            text_reply("刚才没说完，现在补上：目录里有三个文件。"),
        ]
    )
    assistant_messages = [message for message in messages if message.get("role") == "assistant"]
    continuation = message_text(requests[1][-1]) if len(requests) > 1 else ""
    expect = Expect()
    expect.true(outcome.kind == "final", f"期望这一轮完成，实际 {outcome.kind}")
    expect.true(len(requests) == 2, f"期望 2 次请求，实际 {len(requests)} 次")
    expect.true(len(assistant_messages) == 1, "空回复被记成了一条空的 assistant 消息")
    expect.true("上一次回答不完整" in continuation, "第 2 次请求里没有续写提示")
    return scene(
        "B2",
        "空回复：提示一句再继续",
        "空回复 → 补一句续写提示 → 完成",
        expect,
        injected="第 1 次响应 content 为空，stop_reason=end_turn",
        decision="没有文字 → 当成不完整；不往历史里塞空 assistant 消息，只补续写提示",
        actions=[
            "第 1 次 → 空 content；历史不追加空消息",
            "补一句续写提示 → 第 2 次 → end_turn",
        ],
        result="这一轮正常完成，历史里只有一条 assistant 消息",
        without="空回答被当最终结果，用户看到一片空白，或者历史里塞进空消息",
    )


def scene_b3() -> Scene:
    outcome, messages, requests, executed = run_script(
        [
            {"stop_reason": "pause_turn", "content": [{"type": "text", "text": "（模型暂停，稍后继续）"}]},
            text_reply("继续完成了。"),
        ]
    )
    paused = any(
        message.get("role") == "assistant" and "模型暂停" in message_text(message)
        for message in messages
    )
    expect = Expect()
    expect.true(outcome.kind == "final", f"期望这一轮完成，实际 {outcome.kind}")
    expect.true(len(requests) == 2, f"期望 2 次请求，实际 {len(requests)} 次")
    expect.true(paused, "暂停前的内容没有留在历史里")
    return scene(
        "B3",
        "pause_turn：直接继续，不打扰用户",
        "pause_turn → 直接继续 → 完成",
        expect,
        injected="第 1 次响应 stop_reason=pause_turn（服务端让这次回合先停一下）",
        decision="pause_turn 是服务端的「稍等」→ 原样带上内容，再请求一次",
        actions=[
            "第 1 次 → pause_turn，内容原样入历史",
            "不追加用户提示，直接第 2 次 → end_turn",
        ],
        result="用户只看到最后那句回答，暂停那段不出现在终端",
        without="把 pause_turn 当失败，这一轮白跑；或者当成完成，后半截丢了",
    )


def scene_b4() -> Scene:
    seen: list[int] = []

    def recover(history):
        seen.append(len(history))
        history[:] = [
            {"role": "user", "content": [{"type": "text", "text": "[摘要] 前面查到的：工作区有三个文件。"}]}
        ]
        return True

    outcome, messages, requests, executed = run_script(
        [
            {
                "stop_reason": "model_context_window_exceeded",
                "content": [{"type": "text", "text": "（上下文已满）"}],
            },
            text_reply("压缩后继续完成。"),
        ],
        recover=recover,
    )
    expect = Expect()
    expect.true(outcome.kind == "final", f"期望这一轮完成，实际 {outcome.kind}")
    expect.true(len(seen) == 1, f"期望压缩回调 1 次，实际 {len(seen)} 次")
    expect.true(len(requests) == 2, f"期望 2 次请求，实际 {len(requests)} 次")
    expect.true("摘要" in message_text(messages[0]), "第 2 次请求没有用压缩后的历史")
    return scene(
        "B4",
        "上下文窗口已满：压缩后继续",
        "上下文窗口已满 → 压缩后继续 → 完成",
        expect,
        injected="第 1 次响应 stop_reason=model_context_window_exceeded",
        decision="先留下已说出口的文字，补一句「上下文已满，请在压缩后继续」，调压缩回调",
        actions=[
            f"压缩回调拿到 {seen[0] if seen else 0} 条消息；换成 1 条摘要",
            "第 2 次请求带着压缩后的历史 → end_turn",
        ],
        result="同一轮在压缩后继续跑完，用户不用重说",
        without="这一轮直接失败；或者带着超限的历史硬发，再吃一次同样的错",
    )


def scene_b5() -> Scene:
    outcome, messages, requests, executed = run_script(
        [text_reply("写了一半", "max_tokens")] * 3
    )
    expect = Expect()
    expect.true(outcome.kind == "failed", f"期望这一轮按失败收，实际 {outcome.kind}")
    expect.true(len(requests) == 3, f"期望 1 次 + 2 次续写，实际 {len(requests)} 次")
    expect.true("max_tokens" in outcome.problem, "失败原因里没有说明是 max_tokens")
    return scene(
        "B5",
        "两次续写还截断：停下，并说明没完成",
        "两次续写还截断 → 按没完成报",
        expect,
        injected="连续 3 次响应都是 stop_reason=max_tokens（续写上限 2 次）",
        decision="续写次数用完 → 不再请求，按「输出被截断，本轮不算完成」收尾",
        actions=[
            "第 1 次截断 → 续写；第 2 次截断 → 续写（上限 2 次）",
            "第 3 次仍截断 → 不再续写，直接收尾",
        ],
        result=f"这一轮标成没完成：{outcome.problem}",
        without="无限续写，把同一段半截话反复发下去，token 花完也停不下来",
    )


# ---------------------------------------------------------------------------
# C 层：上下文超限（__main__.py，真会话 + 真压缩）
# ---------------------------------------------------------------------------


class MainModel:
    """C 层用的假模型：假装服务端报超限，其余请求正常回。"""

    def __init__(self, mode: str = "overflow_once") -> None:
        self.mode = mode
        self.overflow_sent = False
        self.main_calls = 0
        self.summary_calls = 0
        self.first_main_count = 0
        self.first_main_tokens = 0

    def call(self, messages, system, tools, cancel=None):
        if system == compact.SUMMARY_SYSTEM:
            self.summary_calls += 1
            return text_reply(SUMMARY)
        self.main_calls += 1
        if self.main_calls == 1:
            self.first_main_count = len(messages)
            self.first_main_tokens = compact.base_estimate(messages)
        if self.mode == "overflow_always" or (self.mode == "overflow_once" and not self.overflow_sent):
            self.overflow_sent = True
            raise ModelRequestError(
                "HTTP 400：prompt is too long（请求 ID：req-c1）",
                status=400,
                error_type="invalid_request_error",
                request_id="req-c1",
                detail="prompt is too long",
            )
        return text_reply("看完了：render.py 管渲染，model.py 管请求。")


def build_session(model) -> tuple[cli.Session, Any]:
    config = {"api_key": "demo-key-not-real", "base_url": "https://demo.invalid", "model": "demo-model"}
    permissions = Permissions(mode="auto", workspace=WORKSPACE)
    plan = PlanManager()
    update_plan.bind(plan, plan_context.render_result)
    skills = SkillManager(workspace=WORKSPACE / ".carrycode" / "empty", home=DEMO_ROOT / "empty-skills")
    load_skill.bind(skills.load)
    stats = SessionStats(model=config["model"], workspace=str(WORKSPACE))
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
    return session, log


def seed_history() -> list[dict[str, Any]]:
    """14 条普通对话：压缩时压掉头部 4 条，留下尾部 10 条。"""
    messages: list[dict[str, Any]] = []
    for index in range(7):
        messages.append(
            {"role": "user", "content": [{"type": "text", "text": f"第 {index} 段：{FILLER * 12}"}]}
        )
        messages.append(
            {"role": "assistant", "content": [{"type": "text", "text": f"第 {index} 段回答：{FILLER * 12}"}]}
        )
    return messages


def seed_stubborn_history() -> list[dict[str, Any]]:
    """11 条消息，但头部只有一句「嗯」：压缩省不下多少，会被整体放弃。"""
    messages: list[dict[str, Any]] = [{"role": "user", "content": [{"type": "text", "text": "嗯"}]}]
    for index in range(5):
        messages.append(
            {"role": "assistant", "content": [{"type": "text", "text": f"回答 {index}：{FILLER * 12}"}]}
        )
        messages.append(
            {"role": "user", "content": [{"type": "text", "text": f"下一段 {index}：{FILLER * 12}"}]}
        )
    return messages


def captured_block(captured: str) -> list[str]:
    rows = captured.rstrip().splitlines()
    return [f"│ {row}" for row in rows] if rows else ["（终端没有多出任何输出）"]


def scene_c1() -> Scene:
    model = MainModel()
    session, log = build_session(model)
    messages = seed_history()
    captured = io.StringIO()
    with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
        outcome = cli.run_turn(messages, "把这几个文件看一遍，说清各自负责什么。", session)
    records = session_store.read_records(log.path).records
    log.close()
    compacts = [record for record in records if record.data.get("type") == "compact"]
    snapshot = compacts[0].data["messages"] if compacts else []
    before_count = model.first_main_count
    before_tokens = model.first_main_tokens
    after_tokens = compact.base_estimate(snapshot) if snapshot else 0
    snapshot_line = compacts[0].line if compacts else "（没有）"
    tail_count = max(0, len(snapshot) - 1)
    expect = Expect()
    expect.true(outcome.kind == "final", f"期望这一轮完成，实际 {outcome.kind}")
    expect.true(
        "（上下文超限，正在压缩历史后重试）" in captured.getvalue(),
        "终端上没有出现那句超限提示",
    )
    expect.true(len(compacts) == 1, f"会话文件里期望 1 条 compact 记录，实际 {len(compacts)} 条")
    expect.true(len(snapshot) == 11, f"压缩快照期望 11 条，实际 {len(snapshot)} 条")
    expect.true(
        len(messages) == 12,
        f"这一轮结束后期望 12 条（压缩后 11 条 + 这次回答），实际 {len(messages)} 条",
    )
    expect.true(model.main_calls == 2, f"期望主请求 2 次，实际 {model.main_calls} 次")
    expect.true(model.summary_calls == 1, f"期望摘要请求 1 次，实际 {model.summary_calls} 次")
    return scene(
        "C1",
        "上下文超限：真压一次，再重发",
        "超限 → 写快照 + 重发 → 这一轮完成",
        expect,
        injected="假模型对这次主请求回 400 prompt is too long（等价于服务端判定超限）",
        decision="明确超限 → 先写 compact 快照落盘，再换内存历史，然后用同一份 system 重发一次",
        actions=[
            f"第 1 次主请求 → 400；当时历史 {before_count} 条 / 约 {before_tokens:,} token",
            f"压缩：{before_count} 条 → {len(snapshot)} 条 / 约 {after_tokens:,} token（摘要 + 尾部 {tail_count} 条）",
            f"会话文件：{log.path.name} 第 {snapshot_line} 行写入 compact 快照",
            "第 2 次主请求 → 用压缩后的历史重发 → end_turn",
            f"这一轮结束时历史 {len(messages)} 条（压缩后的 {len(snapshot)} 条 + 这次回答）",
            "终端上真实出现的输出：",
            *captured_block(captured.getvalue()),
        ],
        result="这一轮正常完成；用户只多看到一行提示，回答照常给出",
        without="400 直接抛给用户，这一轮作废；硬重发同一份超限历史只会再吃一次同样的错",
    )


def scene_c2() -> Scene:
    model = MainModel(mode="overflow_always")
    session, log = build_session(model)
    messages = seed_stubborn_history()
    before_count = len(messages)
    captured = io.StringIO()
    error: BaseException | None = None
    with contextlib.redirect_stdout(captured), contextlib.redirect_stderr(captured):
        try:
            cli.run_turn(messages, "接着改渲染层。", session)
        except BaseException as caught:
            error = caught
    records = session_store.read_records(log.path).records
    log.close()
    last = records[-1].data if records else {}
    expect = Expect()
    expect.true(error is not None, "压缩失败却没有报错")
    expect.true(isinstance(error, ModelRequestError), f"报出来的不是模型错误：{type(error).__name__}")
    expect.true(model.main_calls == 1, f"压不成不该再发主请求，实际发了 {model.main_calls} 次")
    expect.true(model.summary_calls == 0, f"压不成不该发摘要请求，实际发了 {model.summary_calls} 次")
    expect.true(
        "（上下文超限，正在压缩历史后重试）" in captured.getvalue(),
        "终端上没有出现那句超限提示",
    )
    expect.true(
        last.get("type") == "turn_end" and last.get("outcome") == "interrupted",
        f"会话文件没有把这一轮标成 interrupted：{last}",
    )
    expect.true(len(messages) == 1, f"出错后历史应回到磁盘状态（1 条），实际 {len(messages)} 条")
    return scene(
        "C2",
        "压缩救不了：明确报错，不假装成功",
        "压不成 → 明确报错，历史不动",
        expect,
        injected=f"{before_count} 条历史，但头部只有一句「嗯」；压缩省不下 20% → 整体放弃",
        decision="压缩是「要么成、要么不动」→ 返回 None，保留原历史，把超限错误抛回入口",
        actions=[
            "第 1 次主请求 → 400 超限",
            "准备压缩 → 头部内容太少，压不到最小缩减比例 → 放弃（不发摘要请求）",
            "原错误继续向上抛；会话文件补一条 turn_end(interrupted)",
        ],
        result=f"这一轮明确失败：{error}",
        without="压不成还硬发一次，只会再吃一次同样的 400；或者换上半截历史，让恢复对不上",
    )


# ---------------------------------------------------------------------------
# 装配与入口
# ---------------------------------------------------------------------------


def prepare() -> None:
    resolved = DEMO_ROOT.resolve()
    if REPO_ROOT.resolve() not in resolved.parents:
        raise SystemExit(f"拒绝清理不在仓库里的目录：{resolved}")
    shutil.rmtree(DEMO_ROOT, ignore_errors=True)
    WORKSPACE.mkdir(parents=True)
    SESSIONS.mkdir(parents=True)
    (WORKSPACE / "notes.txt").write_text(
        "演示工作区，删掉 .demo-recovery 不影响 CarryCode。\n", encoding="utf-8"
    )


def main() -> int:
    global PORT
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    prepare()
    os.environ[compact.WINDOW_ENV] = DEMO_WINDOW

    server = ThreadingHTTPServer(("127.0.0.1", 0), StubHandler)
    PORT = int(server.server_address[1])
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    scenes: list[Scene] = []
    try:
        rule("CarryCode 错误兜底演示")
        line("不联网、不花 token：A 层是本地假服务 + 真的 HTTP 客户端，B/C 层是进程里的假模型。")
        line("兜底分三层：")
        line("  A  model.py       一次请求失败：重试、共享冷却、放弃")
        line("  B  agent_loop.py  模型答得不完整：丢掉截断的调用、续写、压缩后继续")
        line("  C  __main__.py    上下文超限：真的压缩历史、真的写快照，再重发一次")
        line()
        line("每个场景都按同一顺序写：注入什么 → 代码怎么判定 → 实际做了什么 → 没有兜底会怎样。")
        line("跑完最后有一张判定表；哪项没通过，会写上期望和实际，退出码也会是 1。")

        rule("A 层：一次请求失败（model.py，真的 HTTP）")
        line("本地假服务按脚本回错误；错误解析、重试等待、共享冷却都是线上同一套代码。")
        scenes += [
            scene_a1(),
            scene_a2(),
            scene_a3(),
            scene_a4(),
            scene_a5(),
            scene_a6(),
            scene_a7(),
            scene_a8(),
            scene_a9(),
            scene_a10(),
            scene_a11(),
            scene_a12(),
        ]

        rule("B 层：模型答得不完整（agent_loop.py，进程里的假模型）")
        line("这一层没有 HTTP，只有「模型 → 工具 → 模型」的循环；历史、续写、压缩回调都是真的。")
        scenes += [scene_b1(), scene_b2(), scene_b3(), scene_b4(), scene_b5()]

        rule("C 层：上下文超限（__main__.py，真会话文件 + 真压缩）")
        line(f"这一层会真的写 compact 快照；跑完可以打开 {SESSIONS} 对照看。")
        scenes += [scene_c1(), scene_c2()]

        rule("总判定")
        for item in scenes:
            mark = "✓" if item.ok else "✗"
            line(f"  {mark}  {item.key:<3} {item.summary}")
        passed = sum(1 for item in scenes if item.ok)
        line()
        line(f"合计 {len(scenes)} 项：通过 {passed}，失败 {len(scenes) - passed}")
        line()
        line("怎么看这份结果：")
        line("  A 层用户通常没有感知，最多觉得某次请求慢了一点（在等冷却或退避）。")
        line("  B 层用户完全看不到，最后拿到的还是一份完整回答。")
        line("  C 层用户只多看到一行提示，这一轮照常跑完。")
        line("  判定全绿，说明这些故障下代码的选择和 docs/error-recovery-plan.md 一致。")
        line()
        line("想试别的：改 scripts/recovery_demo.py 里的脚本再跑（比如把 Retry-After 改成 40）。")
        line(f"演示文件保留在 {DEMO_ROOT}；删掉整个目录即可清理。")
    finally:
        server.shutdown()
        server.server_close()
        update_plan.bind(None)
        bind_agents(None)
        load_skill.bind(None)
    return 0 if scenes and all(item.ok for item in scenes) else 1


if __name__ == "__main__":
    raise SystemExit(main())
