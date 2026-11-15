"""直观体验 CarryCode 的会话保存与恢复（不联网、不花 token）。

做法：起一个本地假模型（返回 Anthropic 兼容的 JSON），然后用**真正的**
`python -m carrycode` 跑几个互相独立的进程：

    第 1 步  进程 A：对话框里聊两轮，工具真的读目录、读文件 → 退出时保存
    第 2 步  进程 B：一轮正在执行 bash 时被强杀 → 会话停在半轮（没有 turn_end）
    第 3 步  进程 C：--resume 恢复 B 的会话 → 打印历史、标出“结果未知”，写回恢复标记
    第 4 步  进程 D：再恢复一次 B → 记录数不变（恢复是幂等的）
    第 5 步  进程 E：--resume 恢复 A 的会话 → 两轮完整对话原样回来
    第 6 步  把被强杀那条会话的 JSONL 逐行打出来，对照记录类型

所有文件都在 CarryCode/.demo/ 下：会话目录、演示工作区、种子文件。
每次运行会先把 .demo 清空（只删这个目录），跑完保留，方便自己翻。

用法（在 CarryCode 仓库根）：

    .\\run-session-demo.cmd
    python scripts\\session_demo.py
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
DEMO_ROOT = REPO_ROOT / ".demo"
WORKSPACE = DEMO_ROOT / "workspace"
SESSIONS = DEMO_ROOT / "sessions"

TASK_ONE = "看看这个目录里有什么文件"
TASK_TWO = "读一下 hello.py 的前三行"
TASK_CRASH = "跑个命令，慢慢等它结束"
# 演示“执行到一半被杀”：命令睡 30 秒，足够父进程看到 tool_start 再动手。
SLEEP_COMMAND = 'python -c "import time; time.sleep(30)"'

HELLO_PY = (
    "def greet(name):\n"
    '    return f"你好，{name}！"\n'
    "\n"
    "\n"
    'if __name__ == "__main__":\n'
    '    print(greet("世界"))\n'
)
NOTES_TXT = "演示用的临时工作区。\n删掉整个 .demo 目录不会影响 CarryCode。\n"
# 子 agent 白名单里写着一个 Skill 名字；放一份最小的，启动诊断就不会再提醒。
SKILL_MD = """---
name: repo-orientation
description: 演示用的本地 Skill；与会话持久化无关，只是让启动诊断安静下来。
---

# 演示 Skill

这份文件不是演示重点：它只说明本地 Skill 目录也能出现在演示工作区里。
"""

ANNOTATIONS = {
    "session": "会话头：ID、工作目录、创建时间（不含任何凭据）",
    "message": "一条完整的 API 消息：用户提问，或 assistant 的原始 blocks",
    "tool_start": "工具开始执行的标记：写在真正执行之前",
    "tool_result": "工具的真实结果（原文，不是终端上那行摘要）",
    "turn_end": "这一轮结束：completed / incomplete / interrupted",
    "recovery": "恢复时补的合成结果：明确写着“未知”或“未执行”",
    "compact": "压缩快照（第一版没有生成入口，只是预留格式）",
}


# ---------------------------------------------------------------------------
# 本地假模型：只认这次演示用到的几句话
# ---------------------------------------------------------------------------


def _text_reply(text: str) -> dict:
    return {"content": [{"type": "text", "text": text}], "stop_reason": "end_turn"}


def _tool_reply(tool_id: str, name: str, arguments: dict) -> dict:
    return {
        "content": [{"type": "tool_use", "id": tool_id, "name": name, "input": arguments}],
        "stop_reason": "tool_use",
    }


def reply_for(messages: list[dict]) -> dict:
    """按对话走到哪一步决定回什么。够演示用，不当通用模型。"""
    last = messages[-1] if messages else {}
    blocks = last.get("content") if isinstance(last.get("content"), list) else []
    results = [block for block in blocks if isinstance(block, dict) and block.get("type") == "tool_result"]
    if results:
        tool_id = results[0].get("tool_use_id")
        if tool_id == "demo_glob":
            return _text_reply("目录里有 `hello.py` 和 `notes.txt` 两个文件。")
        if tool_id == "demo_read":
            return _text_reply(
                "`hello.py` 的前三行是：\n\n```python\ndef greet(name):\n"
                '    return f"你好，{name}！"\n```'
            )
        # 走到这里说明 sleep 命令竟然跑完了；演示里子进程会先被杀掉。
        return _text_reply("命令跑完了。")

    text = "".join(
        block.get("text", "")
        for block in blocks
        if isinstance(block, dict) and block.get("type") == "text"
    )
    if "等它" in text or "慢慢" in text:
        return _tool_reply("demo_sleep", "bash", {"command": SLEEP_COMMAND})
    if "前三行" in text:
        return _tool_reply("demo_read", "read_file", {"path": "hello.py", "limit": 3})
    return _tool_reply("demo_glob", "glob", {"pattern": "*"})


class StubModel(BaseHTTPRequestHandler):
    """一个极小的 Anthropic Messages 端点，只实现 /v1/messages。"""

    def do_POST(self) -> None:  # noqa: N802 - http.server 的命名约定
        length = int(self.headers.get("content-length") or 0)
        try:
            payload = json.loads(self.rfile.read(length) or b"{}")
        except json.JSONDecodeError:
            payload = {}
        body = json.dumps(reply_for(payload.get("messages") or []), ensure_ascii=False).encode("utf-8")
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *_args: object) -> None:
        pass  # 不打印每个请求


# ---------------------------------------------------------------------------
# 演示步骤
# ---------------------------------------------------------------------------


def _section(title: str) -> None:
    print()
    print("=" * 76)
    print(title)
    print("=" * 76)


def _prepare_demo_dir() -> None:
    """清空并重建 .demo（只删这个目录，删之前再确认一次路径）。"""
    resolved = DEMO_ROOT.resolve()
    if REPO_ROOT.resolve() not in resolved.parents:
        raise SystemExit(f"拒绝清理不在仓库里的目录：{resolved}")
    if DEMO_ROOT.exists():
        shutil.rmtree(DEMO_ROOT)
    WORKSPACE.mkdir(parents=True)
    SESSIONS.mkdir(parents=True)
    (WORKSPACE / "hello.py").write_text(HELLO_PY, encoding="utf-8")
    (WORKSPACE / "notes.txt").write_text(NOTES_TXT, encoding="utf-8")
    skill_dir = WORKSPACE / ".carrycode" / "skills" / "repo-orientation"
    skill_dir.mkdir(parents=True)
    (skill_dir / "SKILL.md").write_text(SKILL_MD, encoding="utf-8")


def _child_env(port: int) -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    python_path = os.pathsep.join(part for part in (str(REPO_ROOT), existing) if part)
    env.update(
        {
            # 模型换成本地假服务：不会碰真模型，也不需要 API key
            "ANTHROPIC_API_KEY": "demo-key-not-real",
            "ANTHROPIC_BASE_URL": f"http://127.0.0.1:{port}",
            "ANTHROPIC_MODEL": "demo-model",
            # 会话放进演示目录，不碰用户自己的 ~/.carrycode
            "CARRYCODE_SESSION_DIR": str(SESSIONS),
            "PYTHONPATH": python_path,
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }
    )
    return env


def _run_cli(args: list[str], env: dict[str, str], *, stdin_text: str | None = None):
    options: dict = {}
    if stdin_text is None:
        options["stdin"] = subprocess.DEVNULL
    else:
        options["input"] = stdin_text
    return subprocess.run(
        [sys.executable, "-u", "-m", "carrycode", *args],
        cwd=str(WORKSPACE),
        env=env,
        # stderr 并进 stdout：终端里本来就是交错出现的，分开打印会打乱顺序
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        **options,
    )


def _session_files() -> dict[str, Path]:
    """会话目录再按工作区哈希分一层：<root>/<hash>/<id>.jsonl。"""
    return {path.stem: path for path in SESSIONS.glob("*/*.jsonl")}


def _path_of(session_id: str) -> Path:
    matches = list(SESSIONS.glob(f"*/{session_id}.jsonl"))
    if not matches:
        raise SystemExit(f"演示失败：找不到会话文件 {session_id}")
    return matches[0]


def _record_count(path: Path) -> int:
    return len([line for line in path.read_text(encoding="utf-8").splitlines() if line.strip()])


def _print_child_output(result: subprocess.CompletedProcess) -> None:
    if result.stdout.strip():
        print(_clean(result.stdout.rstrip()))


def _clean(text: str) -> str:
    """控制台编码放不下 '›' 之类的装饰字符时，先换成人人都能显示的写法。"""
    return text.replace("›", ">")


def _kill_tree(process: subprocess.Popen) -> None:
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            capture_output=True,
        )
    else:
        try:
            os.killpg(os.getpgid(process.pid), signal.SIGKILL)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=10)
    except subprocess.TimeoutExpired:
        process.kill()


def phase_one(env: dict[str, str]) -> str:
    _section("第 1 步：真正的 CLI 聊两轮，然后退出（进程 A）")
    print("模型换成了本地假服务；工具（glob / read_file）是真的在演示工作区里跑。")
    print(f"工作区：{WORKSPACE}")
    print()

    before = set(_session_files())
    result = _run_cli([], env, stdin_text=f"{TASK_ONE}\n{TASK_TWO}\n/exit\n")
    _print_child_output(result)
    if result.returncode != 0:
        raise SystemExit(f"演示失败：进程 A 退出码 {result.returncode}")

    new = set(_session_files()) - before
    if len(new) != 1:
        raise SystemExit(f"演示失败：期望新建 1 条会话，实际 {len(new)} 条")
    session_id = new.pop()
    print()
    print(f"【发生了什么】进程 A 已经把两轮对话写进 {_session_files()[session_id].name}：")
    print("  用户提问、assistant 原文、工具开始标记、工具结果、轮次结束各是一行。")
    print("  进程退出后锁释放，文件留下来等下一次打开。")
    return session_id


def phase_two(env: dict[str, str]) -> str:
    _section("第 2 步：一轮执行到一半，进程被强杀（进程 B）")
    print("这一轮会调用 bash 跑一条会睡 30 秒的命令。")
    print("进程 B 刚记下“工具开始执行”，父进程就把整个进程树杀掉——模拟断电/崩溃。")
    print()

    before = set(_session_files())
    process = subprocess.Popen(
        [sys.executable, "-u", "-m", "carrycode", "--yes", TASK_CRASH],
        cwd=str(WORKSPACE),
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        encoding="utf-8",
        errors="replace",
        start_new_session=(os.name != "nt"),
    )

    found: Path | None = None
    deadline = time.time() + 40
    while time.time() < deadline:
        for session_id in set(_session_files()) - before:
            path = _session_files()[session_id]
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            if '"type":"tool_start"' in text:
                found = path
                break
        if found is not None or process.poll() is not None:
            break
        time.sleep(0.05)

    if found is None:
        _kill_tree(process)
        output = process.communicate(timeout=10)[0]
        print(_clean(output.rstrip()))
        raise SystemExit("演示失败：没等到 tool_start（子进程可能提前退出了）")

    # 给真正的命令一点时间跑起来：记录写下去之后才执行，这里等它进入执行状态再杀。
    time.sleep(0.5)
    _kill_tree(process)
    output = process.communicate(timeout=10)[0]
    print(_clean(output.rstrip()))
    print()
    print("【发生了什么】进程 B 被直接杀掉，没来得及做任何收尾：")
    print("  文件里有用户提问、assistant 的 tool_use、以及“工具开始执行”，但没有结果、没有 turn_end。")
    print("  工具那行命令确实已经开始运行——这正是“结果未知、可能已产生副作用”的场景。")
    return found.stem


def phase_three(env: dict[str, str], session_id: str) -> None:
    _section(f"第 3 步：--resume 恢复被强杀的那条会话（进程 C）")
    path = _path_of(session_id)
    before = _record_count(path)
    print(f"恢复命令：python -m carrycode --resume {session_id}")
    print("（stdin 直接关掉：只恢复、显示，不发请求也不执行工具）")
    print()

    result = _run_cli(["--resume", session_id], env)
    _print_child_output(result)
    if result.returncode != 0:
        raise SystemExit(f"演示失败：恢复进程退出码 {result.returncode}")

    after = _record_count(path)
    print()
    print(f"【发生了什么】历史恢复出来了：上下文只回放用户问题和 assistant 回答，")
    print("  没有结果的工具调用不会拼回消息里，也不会假装成功或失败。")
    print(f"  恢复本身只读不执行；同时把恢复标记写回文件：记录数 {before} → {after}（多了 recovery 和 turn_end）。")
    if after > before:
        print("  新写回的行：")
        for raw in path.read_text(encoding="utf-8").splitlines()[before:]:
            print(f"    {raw}")
    print("  下次再恢复，结果就固定了，也不会重复执行工具。")
    print("  （每个进程退出都会打一份本次运行的会话报告；这里“0 次请求”正好说明恢复没发过模型请求。）")


def phase_four(env: dict[str, str], session_id: str) -> None:
    _section("第 4 步：再恢复一次，验证幂等（进程 D）")
    path = _path_of(session_id)
    before = _record_count(path)
    result = _run_cli(["--resume", session_id], env)
    _print_child_output(result)
    after = _record_count(path)
    print()
    if after != before:
        raise SystemExit(f"演示失败：第二次恢复又写了记录（{before} → {after}）")
    print(f"【发生了什么】记录数还是 {after} 行：同一份历史恢复两次，结果一模一样。")


def phase_five(env: dict[str, str], session_id: str) -> None:
    _section("第 5 步：--resume 恢复第 1 步那条完整会话（进程 E）")
    result = _run_cli(["--resume", session_id], env)
    _print_child_output(result)
    if result.returncode != 0:
        raise SystemExit(f"演示失败：恢复进程退出码 {result.returncode}")
    print()
    print("【发生了什么】两轮对话、工具调用和真实结果都回来了，顺序和当时一样。")
    print("  恢复后可以直接输入新任务接着聊（这里 stdin 关了，所以到此退出）。")


def phase_six(session_id: str) -> None:
    _section("第 6 步：会话文件长什么样（被强杀的那条）")
    path = _path_of(session_id)
    print(f"文件：{path}")
    print("一行一条 JSON，按发生顺序追加：")
    print()
    for raw in path.read_text(encoding="utf-8").splitlines():
        if not raw.strip():
            continue
        data = json.loads(raw)
        kind = data.get("type", "?")
        print(f"  {kind:<12} {ANNOTATIONS.get(kind, '')}")
        preview = raw if len(raw) <= 170 else raw[:167] + "…"
        print(f"    {preview}")
    print()
    print("注：assistant 的 thinking 也在记录里；恢复模型上下文时会保留，")
    print("    但展示历史时不打印，所以上面的对话里看不到它。")


def main() -> int:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(errors="replace")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(errors="replace")

    _section("CarryCode 会话保存 / 中断 / 恢复演示")
    print("不联网、不花 token：模型是本地假服务，CLI 和工具都是真的。")

    _prepare_demo_dir()
    server = ThreadingHTTPServer(("127.0.0.1", 0), StubModel)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    port = server.server_address[1]
    env = _child_env(port)

    try:
        complete_id = phase_one(env)
        crashed_id = phase_two(env)
        phase_three(env, crashed_id)
        phase_four(env, crashed_id)
        phase_five(env, complete_id)
        phase_six(crashed_id)
    except KeyboardInterrupt:
        print("\n（中断了演示）", file=sys.stderr)
        return 130
    finally:
        server.shutdown()
        server.server_close()

    _section("自己动手")
    print("1) 恢复上面任意一条会话（用你自己的 .env 和模型接着聊）：")
    print(f"     cd {WORKSPACE}")
    print(f'     $env:CARRYCODE_SESSION_DIR = "{SESSIONS}"    # PowerShell')
    print(f'     set "CARRYCODE_SESSION_DIR={SESSIONS}"      # 或者 cmd')
    print(f"     ..\\..\\run-carrycode.cmd --resume {complete_id}")
    print(f"     ..\\..\\run-carrycode.cmd --resume {crashed_id}")
    print("   第一条是两轮完整对话；第二条被强杀过，恢复后标成“已中断”。")
    print("   必须设 CARRYCODE_SESSION_DIR：演示会话在 .demo\\sessions，不设就会去 ~/.carrycode\\sessions 找。")
    print("   进去以后 /sessions 能看到这两条；再输入新任务，就是接着恢复出来的历史聊。")
    print("   从别处直接跑 python -m carrycode 的话，记得先装好包或设置 PYTHONPATH。")
    print("   注意：那条 bash 命令在演示里真的开始跑过，恢复后它会提示你先检查工作区。")
    print()
    print("2) 默认的会话目录（真实使用时）在：")
    print(f"     {Path.home() / '.carrycode' / 'sessions'}")
    print("   本演示用 CARRYCODE_SESSION_DIR 把会话放进了 .demo/sessions，没有碰真实目录。")
    print()
    print(f"3) 演示文件保留在：{DEMO_ROOT}")
    print("   删掉整个 .demo 目录即可清理；下次运行会重新建一份。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
