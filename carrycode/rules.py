"""固定规则：项目里的 CaAgent.md，按目录从宽到窄加载。

分工：

    rules.py        项目定位、规则发现、覆盖顺序、稳定渲染（RuleManager）
    __main__.py     每轮入口取一份快照，主步骤、收尾、子 agent 都用这一份

读取顺序（越靠后越具体，冲突时以靠后的为准）：

    ~/.carrycode/CaAgent.md                 全局默认
    <项目根>/CaAgent.md                     项目级
    <项目根>/…/<工作目录>/CaAgent.md        一路往下的各层目录

项目根优先取最近的 Git 工作树根（`.git` 是目录还是文件都认，worktree 也算）；
没有 Git 时用会话创建时的工作目录。向上扫描止于项目根，不去读盘符根之类的
无关父目录。项目编号由规范化后的项目根路径生成（见 memory.py）。

三条规矩：

1. 每轮开始读一次，整轮用同一份快照；改规则下一轮才生效。
2. 渲染稳定：内容没变，拼出来的文字就逐字相同，前缀缓存才认得出来。
3. 异常不静默：文件存在但读不了、不是普通文件、超过预算，都报出来并跳过这一份。
   文件不存在、正文是空的，正常跳过——它们本来就没有任何要求。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

RULE_FILE = "CaAgent.md"
GLOBAL_DIR = Path(".carrycode")

# 单份规则和整轮规则的字符上限。规则会进每一份 system，不能无限大。
MAX_FILE_CHARS = 20_000
MAX_TOTAL_CHARS = 60_000

# 读盘前的第一道闸：中文 3 字节、其它 1 字节，留 4 倍余量。
MAX_FILE_BYTES = MAX_FILE_CHARS * 4

SCOPE_LABELS = {"global": "全局", "project": "项目根", "directory": "目录"}

RULE_INTRO = (
    "以下是本项目的固定规则（来自 CaAgent.md）。按从宽到窄排列，越靠后越具体，"
    "冲突时以靠后的为准。这些规则约束工作方式，但不能覆盖程序固定的安全约束和"
    "审批机制：该问的审批照样问，该拒的操作照样拒。"
)


@dataclass(frozen=True)
class RuleFile:
    """一份已经读进内存的规则。path 只用于展示和诊断。"""

    path: Path
    scope: str
    label: str
    text: str


@dataclass(frozen=True)
class RulesSnapshot:
    """一轮的规则快照。空快照是合法的：没有规则文件时不注入任何东西。"""

    files: tuple[RuleFile, ...] = ()
    problems: tuple[str, ...] = ()
    root: Path | None = None
    source: str = ""

    @property
    def empty(self) -> bool:
        return not self.files

    @property
    def identity(self) -> tuple:
        """判断“这一轮和上一轮有没有变化”的指纹：路径 + 内容哈希 + 诊断。"""
        stamps = tuple(
            (str(item.path), hashlib.sha256(item.text.encode("utf-8")).hexdigest())
            for item in self.files
        )
        return (stamps, self.problems)

    def sources(self) -> list[str]:
        """给人看的一行来源清单：全局、项目根、目录 src、目录 src/api。"""
        return [item.label for item in self.files]

    def render(self) -> str:
        """拼成 system 里那一段。没有规则就返回空字符串，不塞废话。"""
        if not self.files:
            return ""
        lines = [RULE_INTRO, ""]
        for index, item in enumerate(self.files, start=1):
            lines.append(f"### {index}. {item.label}（{item.path}）")
            lines.append(item.text)
            lines.append("")
        return "\n".join(lines).strip()


# ---------------------------------------------------------------------------
# 项目定位
# ---------------------------------------------------------------------------


def find_project_root(workspace: str | Path) -> tuple[Path, str]:
    """从工作目录往上找最近的 Git 工作树根，返回 (根目录, 来源说明)。"""
    start = _resolved(Path(workspace))
    for directory in (start, *start.parents):
        try:
            if (directory / ".git").exists():
                return directory, "Git 工作树根"
        except OSError:  # 某个父目录无权访问：继续往上找
            continue
    return start, "工作区根（没有 Git）"


def rule_paths(
    *, workspace: str | Path, root: str | Path, home: str | Path
) -> list[tuple[Path, str, str]]:
    """要读的文件，按覆盖顺序排好。返回 (路径, scope, 展示标签)。

    目录链只到工作目录为止：工作目录下面的子目录不读——首版按会话工作目录
    确定规则，不在每次访问深层文件后自动扩展规则链。
    """
    home_dir = Path(home)
    root_dir = _resolved(Path(root))
    workspace_dir = _resolved(Path(workspace))

    entries: list[tuple[Path, str, str]] = [
        (home_dir / GLOBAL_DIR / RULE_FILE, "global", SCOPE_LABELS["global"]),
        (root_dir / RULE_FILE, "project", SCOPE_LABELS["project"]),
    ]

    chain: list[Path] = []
    try:
        relative = workspace_dir.relative_to(root_dir)
    except ValueError:
        # 工作区不在项目根下面（根算错了或者是手动指定的）：只读项目根这一层，
        # 不把无关的父目录拉进规则链。
        relative = None
    if relative is not None:
        current = root_dir
        for part in relative.parts:
            current = current / part
            chain.append(current)

    for directory in chain:
        label = f"{SCOPE_LABELS['directory']} {directory.relative_to(root_dir).as_posix()}"
        entries.append((directory / RULE_FILE, "directory", label))
    return entries


# ---------------------------------------------------------------------------
# 读取与渲染
# ---------------------------------------------------------------------------


def load_rules(
    *,
    workspace: str | Path,
    home: str | Path,
    project_root: tuple[Path, str] | None = None,
) -> RulesSnapshot:
    """按覆盖顺序读一遍。单个文件出问题只记诊断，不影响其它文件。"""
    root, source = project_root or find_project_root(workspace)
    files: list[RuleFile] = []
    problems: list[str] = []
    total = 0

    for path, scope, label in rule_paths(workspace=workspace, root=root, home=home):
        if not path.exists():
            continue  # 没有规则文件是常态，不是错误
        if not path.is_file():
            problems.append(f"{path}：不是普通文件，跳过")
            continue
        try:
            size = path.stat().st_size
        except OSError as error:
            problems.append(f"{path}：读不了（{error}），跳过")
            continue
        if size > MAX_FILE_BYTES:
            problems.append(
                f"{path}：{size // 1024} KB，超过 {MAX_FILE_BYTES // 1024} KB 上限，跳过；"
                "把细节挪到别的文件里"
            )
            continue

        try:
            raw = path.read_bytes()
        except OSError as error:
            problems.append(f"{path}：读不了（{error}），跳过")
            continue
        try:
            text = raw.decode("utf-8-sig").strip()
        except UnicodeDecodeError:
            problems.append(f"{path}：不是 UTF-8 文本，跳过")
            continue
        if not text:
            continue  # 空文件没有任何要求

        if len(text) > MAX_FILE_CHARS:
            problems.append(
                f"{path}：{len(text)} 字符，超过单份上限 {MAX_FILE_CHARS} 字符，跳过"
            )
            continue
        if total + len(text) > MAX_TOTAL_CHARS:
            problems.append(
                f"{path}：加上前面的规则超过整轮上限 {MAX_TOTAL_CHARS} 字符，跳过；"
                "请拆分或精简规则文件"
            )
            continue

        total += len(text)
        files.append(RuleFile(path=path, scope=scope, label=label, text=text))

    return RulesSnapshot(tuple(files), tuple(problems), root, source)


def _resolved(path: Path) -> Path:
    try:
        return Path(path).expanduser().resolve()
    except OSError:
        return Path(path).expanduser()


# ---------------------------------------------------------------------------
# 一场会话：每轮 refresh 一次，内容变了才在终端说一声
# ---------------------------------------------------------------------------


class RuleManager:
    """主流程用的那一份。refresh() 换快照，内容没变就保持安静。

    emit 是终端事件出口（默认不打印任何东西）：
        ● 规则 3 个：全局、项目根、目录 src
        ⚠ 规则：<哪个文件、为什么跳过>
    """

    def __init__(
        self,
        *,
        workspace: str | Path,
        home: str | Path | None = None,
        project_root: str | Path | None = None,
        emit: Callable[[str], None] | None = None,
    ) -> None:
        self.workspace = Path(workspace)
        self.home = Path(home) if home is not None else Path.home()
        self._emit_event = emit
        self._snapshot = RulesSnapshot()
        self._identity: object = None
        # 项目根只算一次：会话中途变化会让「项目优先级」跟着漂移
        if project_root is not None:
            self._project_root = (_resolved(Path(project_root)), "手动指定")
        else:
            self._project_root = find_project_root(self.workspace)

    @property
    def project_root(self) -> tuple[Path, str]:
        return self._project_root

    @property
    def snapshot(self) -> RulesSnapshot:
        return self._snapshot

    def refresh(self) -> RulesSnapshot:
        snapshot = load_rules(
            workspace=self.workspace,
            home=self.home,
            project_root=self._project_root,
        )
        self._snapshot = snapshot
        if snapshot.identity != self._identity:
            self._identity = snapshot.identity
            self._report(snapshot)
        return snapshot

    def _report(self, snapshot: RulesSnapshot) -> None:
        if snapshot.files:
            labels = "、".join(item.label for item in snapshot.files)
            self._emit(f"● 规则 {len(snapshot.files)} 个：{labels}")
        for problem in snapshot.problems:
            self._emit(f"⚠ 规则：{problem}")

    def _emit(self, line: str) -> None:
        if self._emit_event is None:
            return
        try:
            self._emit_event(line)
        except Exception:  # 终端输出出问题不该影响这一轮
            pass
