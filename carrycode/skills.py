"""本地 Skill：发现、校验、按需加载。

分工（和计划那一块同构，三个组件各管一件事）：

    skills.py            扫描、校验、快照、加载：SkillManager / Catalog
    skill_context.py     目录摘要那一段的措辞（skill_section / worker_skill_section）
    prompt.py            把这段放进 system 的固定位置
    tools/load_skill.py  模型读正文的入口（会话启动时 bind 进来）

两个根目录，只扫直接子目录，项目级优先：

    <workspace>/.carrycode/skills/<目录>/SKILL.md
    ~/.carrycode/skills/<目录>/SKILL.md

渐进式披露分三层：目录只给名字和简介；正文由 load_skill 在需要时读；
正文里引用的 references/、scripts/ 再由模型用 read_file / bash 按需访问。
目录每轮刷新一次，正文每次加载都重新读盘。

三条硬规矩：

1. 名字只用来查表，绝不拼路径——注册表查到哪一条就是哪一条。
2. 每次落盘读取都验证解析后的真实路径在根目录内；符号链接越界也算越界。
3. 超限就报错，不截断：半份 Skill 比没有更危险。

Skill 正文属于外部指令：它不能覆盖用户的要求，也不能绕过审批和权限。
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from .tools.base import is_within

try:  # Skill 是可选能力：没装 PyYAML 时整个模块停用，会话照常跑
    import yaml
except ImportError:
    yaml = None

PROJECT = "project"
USER = "user"

# 给人看的两句来源说明：终端事件、system 摘要、工具结果共用
SOURCE_LABELS = {PROJECT: "项目级", USER: "用户级"}

PROJECT_SKILLS = Path(".carrycode") / "skills"

# 目录摘要里一条简介的上限：超了只截显示，不丢 Skill（简介不是正文）
MAX_DESCRIPTION_CHARS = 400

# 一个 SKILL.md 的上限。字符数是正文预算（几千 tokens 的量级），
# 字节数是读盘前的第一道闸——先看大小，别把 200MB 的东西读进内存。
MAX_SKILL_CHARS = 10_000
MAX_SKILL_BYTES = 64 * 1024

# frontmatter 只该有两行；给 block scalar 的简介留一点余量
MAX_FRONTMATTER_BYTES = 8 * 1024

# 目录条数上限：system 里每行都要算 token，不设上限等于不设预算
MAX_SKILLS = 50

MAX_NAME_CHARS = 64

STR_TAG = "tag:yaml.org,2002:str"
FRONTMATTER_ENDINGS = ("---", "...")

MISSING_YAML = "没装 PyYAML，Skill 功能停用（pip install pyyaml 后重开）"

# 诊断、事件都要带"为什么"，不能只说一句"加载失败"
class SkillError(ValueError):
    """一个 Skill 用不了。消息直接给模型或人看，所以要说清哪个文件、为什么。"""


@dataclass(frozen=True)
class Skill:
    """目录里的一条记录。路径都解析过，名字只是查表的键。"""

    name: str
    description: str
    root: Path  # 它属于哪个 Skill 根目录（读盘时再验一次边界）
    directory: Path  # Skill 目录：正文里的相对路径从这儿算
    path: Path  # SKILL.md 的实际路径
    source: str  # PROJECT / USER

    @property
    def source_label(self) -> str:
        return SOURCE_LABELS.get(self.source, self.source)


@dataclass(frozen=True)
class LoadedSkill:
    """一次加载的结果：记录 + 去掉 frontmatter 的正文。"""

    skill: Skill
    body: str


@dataclass(frozen=True)
class Catalog:
    """一轮的目录快照：不可变，主 agent 和子 agent 各拿一份视图。

    restricted=True 表示这是子 agent 的白名单视图：它决定拒绝时怎么解释。
    """

    skills: tuple[Skill, ...] = ()
    problems: tuple[str, ...] = ()
    restricted: bool = False

    def find(self, name: str) -> Skill | None:
        for skill in self.skills:
            if skill.name == name:
                return skill
        return None

    @property
    def names(self) -> tuple[str, ...]:
        return tuple(skill.name for skill in self.skills)

    def summary(self) -> str:
        """给模型看的那几行：名字、来源、一句简介。不含正文。"""
        return "\n".join(
            f"- {skill.name}（{skill.source_label}）：{skill.description}"
            for skill in self.skills
        )

    def missing_message(self, name: str) -> str:
        """查不到这个名字时给模型的那句话：说清可用的是哪些。"""
        known = "、".join(self.names) or "（没有可用的 Skill）"
        if self.restricted:
            return f"子 agent 不能加载这个 Skill：{name}。白名单里可用的：{known}"
        return f"没有这个 Skill：{name}。本轮可用：{known}"


# ---------------------------------------------------------------------------
# 扫描：两个根目录 → 一份快照
# ---------------------------------------------------------------------------


def skill_roots(*, workspace: Path, home: Path | None = None) -> tuple[Path, Path]:
    """两个根目录，顺序就是优先级：项目级在前。两边用同一个相对路径。"""
    home_dir = Path(home) if home is not None else Path.home()
    return (Path(workspace) / PROJECT_SKILLS, home_dir / PROJECT_SKILLS)


def scan(*, workspace: Path, home: Path | None = None) -> Catalog:
    """扫一遍两个根目录。单个文件出问题只记诊断，不打断其它 Skill。"""
    if yaml is None:
        return Catalog(problems=(MISSING_YAML,))

    roots = skill_roots(workspace=workspace, home=home)
    problems: list[str] = []
    found: dict[str, Skill] = {}

    for source, root in ((PROJECT, roots[0]), (USER, roots[1])):
        skills, root_problems = _scan_root(root, source)
        problems.extend(root_problems)
        for skill in skills:
            # 项目级先到：同名时用户级让位，这就是"项目级覆盖用户级"
            found.setdefault(skill.name, skill)

    skills = tuple(found.values())
    if len(skills) > MAX_SKILLS:
        problems.append(
            f"Skill 超过 {MAX_SKILLS} 个：只收前 {MAX_SKILLS} 个，"
            f"另外 {len(skills) - MAX_SKILLS} 个没有进目录"
        )
        skills = skills[:MAX_SKILLS]
    return Catalog(skills, tuple(problems))


def _scan_root(root: Path, source: str) -> tuple[list[Skill], list[str]]:
    """扫一个根目录的直接子目录。根目录不存在是正常的，不是错误。"""
    if not root.exists():
        return [], []
    if not root.is_dir():
        return [], [f"{root}：Skill 根目录不是目录，跳过"]

    root_resolved = _resolved(root)
    try:
        children = sorted(root.iterdir(), key=lambda path: path.name)
    except OSError as error:
        return [], [f"{root}：列不出目录（{error}）"]

    groups: dict[str, list[Skill]] = {}
    problems: list[str] = []
    for child in children:
        directory = _resolved(child)
        if not is_within(root_resolved, directory):
            problems.append(f"{child}：指向 Skill 根目录之外（符号链接），跳过")
            continue
        if not directory.is_dir():
            continue
        skill_path = directory / "SKILL.md"
        if not skill_path.is_file():
            continue  # 不是 Skill 目录（比如 references/、.git），不算错误
        resolved_path = _resolved(skill_path)
        if not is_within(root_resolved, resolved_path):
            problems.append(f"{skill_path}：SKILL.md 指向 Skill 根目录之外（符号链接），跳过")
            continue
        try:
            skill, notes = _read_skill(
                resolved_path, directory, root_resolved, source, child.name
            )
        except SkillError as error:
            problems.append(str(error))
            continue
        problems.extend(notes)
        groups.setdefault(skill.name, []).append(skill)

    # 同一个根目录里重名：谁都别用，报出来让人改；不依赖目录遍历顺序
    skills: list[Skill] = []
    for name, items in groups.items():
        if len(items) > 1:
            paths = "、".join(str(item.path) for item in items)
            problems.append(f"{root}：{name} 重名（{paths}），这 {len(items)} 个都跳过")
            continue
        skills.append(items[0])
    return skills, problems


def _read_skill(
    path: Path, directory: Path, root: Path, source: str, directory_name: str
) -> tuple[Skill, list[str]]:
    """读一个 SKILL.md，返回记录和"能收但要说一声"的提示。

    directory_name 是根目录里看到的那个名字（可能是链接名），frontmatter
    没写 name 时用它，而不是解析后的真实目录名。
    """
    text = _read_text(path)
    parts = _split_frontmatter(text)
    if parts is None:
        raise SkillError(
            f"{path}：缺 YAML frontmatter（文件开头要有 --- 包住的 name/description）"
        )

    fields = _frontmatter_fields(parts[0], path)
    description = " ".join(fields.get("description", "").split())
    if not description:
        raise SkillError(
            f"{path}：frontmatter 里的 description 是空的，写一句这个 Skill 干什么"
        )

    notes: list[str] = []
    if len(description) > MAX_DESCRIPTION_CHARS:
        notes.append(
            f"{path}：description 有 {len(description)} 字符，"
            f"目录里只显示前 {MAX_DESCRIPTION_CHARS} 字符"
        )
        description = description[:MAX_DESCRIPTION_CHARS] + "…"

    name = fields.get("name") or directory_name
    _check_name(name, path)

    skill = Skill(
        name=name,
        description=description,
        root=root,
        directory=directory,
        path=path,
        source=source,
    )
    return skill, notes


def _split_frontmatter(text: str) -> tuple[str, str] | None:
    """把文本切成 (frontmatter, 正文)。没包、没闭合，都算没有 frontmatter。"""
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None
    for index in range(1, len(lines)):
        if lines[index].strip() in FRONTMATTER_ENDINGS:
            return "\n".join(lines[1:index]), "\n".join(lines[index + 1 :])
    return None


def _frontmatter_fields(frontmatter: str, path: Path) -> dict[str, str]:
    """只取 name / description 两个标量，其它字段第一版不消费。

    用 compose 而不是 safe_load：这里只需要两个字符串，没必要构造整棵对象树；
    节点层面读，别名炸弹（billion laughs）也放不出来——别名只是共享同一个节点。
    """
    if len(frontmatter.encode("utf-8")) > MAX_FRONTMATTER_BYTES:
        raise SkillError(f"{path}：frontmatter 超过 {MAX_FRONTMATTER_BYTES // 1024} KB")

    try:
        node = yaml.compose(frontmatter, Loader=yaml.SafeLoader)
    except yaml.YAMLError as error:
        raise SkillError(f"{path}：YAML frontmatter 解析失败：{_yaml_problem(error)}")

    if node is None:
        return {}
    if not isinstance(node, yaml.MappingNode):
        raise SkillError(f"{path}：frontmatter 必须是 key: value 形式")

    fields: dict[str, str] = {}
    for key_node, value_node in node.value:
        if not isinstance(key_node, yaml.ScalarNode) or key_node.tag != STR_TAG:
            continue  # 不是字符串键：不可能是 name / description
        key = key_node.value
        if key not in ("name", "description"):
            continue
        if key in fields:
            raise SkillError(f"{path}：frontmatter 里的 {key} 写了两次")
        if not isinstance(value_node, yaml.ScalarNode) or value_node.tag != STR_TAG:
            raise SkillError(f"{path}：frontmatter 里的 {key} 必须是字符串")
        fields[key] = value_node.value
    return fields


def _yaml_problem(error: Exception) -> str:
    """PyYAML 的报错带多行和箭头，压成一句话再给模型看。"""
    detail = " ".join(str(error).split())
    return detail if len(detail) <= 200 else detail[:200] + "…"


def _check_name(name: str, path: Path) -> None:
    """名字是查表的键，不是路径段；不安全的名字连记录都不建。"""
    if not name:
        raise SkillError(f"{path}：Skill 名称是空的")
    if len(name) > MAX_NAME_CHARS:
        raise SkillError(f"{path}：Skill 名称超过 {MAX_NAME_CHARS} 字符")
    if name in (".", "..") or "/" in name or "\\" in name:
        raise SkillError(
            f"{path}：Skill 名称不安全：{name!r}（不能是 . / ..，不能含路径分隔符）"
        )
    if any(ord(char) < 32 or ord(char) == 127 for char in name):
        raise SkillError(f"{path}：Skill 名称里有控制字符")


# ---------------------------------------------------------------------------
# 加载：目录是快照，正文每次现读
# ---------------------------------------------------------------------------


def load_skill(catalog: Catalog, name: str) -> LoadedSkill:
    """按本轮快照查名字，再从磁盘读正文。

    name 只用来查表：查不到就报错，不会退回去试别的路径，也不会因为
    扫描之后文件被删就改用同名的低优先级项。
    """
    name = str(name or "").strip()
    if not name:
        raise SkillError("缺少 name：要加载哪个 Skill？")

    skill = catalog.find(name)
    if skill is None:
        raise SkillError(catalog.missing_message(name))
    return _load_body(skill)


def _load_body(skill: Skill) -> LoadedSkill:
    directory = _resolved(skill.directory)
    if not is_within(skill.root, directory):
        raise SkillError(
            f"{skill.name}：Skill 目录已经不在根目录里了（{directory}），不再加载"
        )

    path = _resolved(skill.path)
    if not is_within(directory, path):
        raise SkillError(f"{skill.name}：SKILL.md 已经不在 Skill 目录里了（{path}）")
    if not path.is_file():
        raise SkillError(f"{skill.name}：SKILL.md 不在了（{path}），下一轮刷新后再试")

    text = _read_text(path)
    body = _body_of(text)
    if not body.strip():
        raise SkillError(f"{skill.name}：正文是空的（{path}）")
    return LoadedSkill(skill=skill, body=body)


def _read_text(path: Path) -> str:
    """按上限读文件。先看大小再读，别把大文件读进内存。"""
    try:
        size = path.stat().st_size
    except OSError as error:
        raise SkillError(f"{path}：读不了（{error}）")
    if size > MAX_SKILL_BYTES:
        raise SkillError(
            f"{path}：文件 {size // 1024} KB，超过 {MAX_SKILL_BYTES // 1024} KB 上限"
        )

    try:
        raw = path.read_bytes()
    except OSError as error:
        raise SkillError(f"{path}：读不了（{error}）")

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        raise SkillError(f"{path}：不是 UTF-8 文本")

    if len(text) > MAX_SKILL_CHARS:
        raise SkillError(
            f"{path}：{len(text)} 字符，超过 {MAX_SKILL_CHARS} 字符上限；"
            "把细节挪到 references/ 里，正文只留步骤"
        )
    return text


def _body_of(text: str) -> str:
    """去掉 frontmatter 的正文，顺手去掉首尾空行（frontmatter 后面总有一个空行）。"""
    parts = _split_frontmatter(text)
    return (text if parts is None else parts[1]).strip()


def worker_catalog(catalog: Catalog, names: Sequence[str]) -> Catalog:
    """子 agent 的白名单视图：目录摘要和 load_skill 都用它，两处判断不会走样。"""
    allowed = set(names)
    skills = tuple(skill for skill in catalog.skills if skill.name in allowed)
    kept = {skill.name for skill in skills}
    missing = [name for name in names if name not in kept]
    problems = tuple(f"子 agent 白名单里的 Skill 还不存在：{name}" for name in missing)
    return Catalog(skills=skills, problems=problems, restricted=True)


def _resolved(path: Path) -> Path:
    try:
        return Path(path).resolve()
    except OSError:
        return Path(path)


# ---------------------------------------------------------------------------
# 一场会话：目录每轮刷新，加载走这一轮的快照
# ---------------------------------------------------------------------------


class SkillManager:
    """主 agent 用的那一份：refresh() 换代，load() 读正文。

    emit 是终端事件出口（默认不打印任何东西）：
        ● Skill 2 个：…            这一轮发现的东西
        ⚠ Skill：…                 单个文件的问题
        ● Skill x（项目级）：正文 N 字符   加载成功
        ✗ Skill x：…               加载失败
    正文一个字都不打印。
    """

    def __init__(
        self,
        *,
        workspace: Path,
        home: Path | None = None,
        emit: Callable[[str], None] | None = None,
    ) -> None:
        self.workspace = Path(workspace)
        self.home = Path(home) if home is not None else Path.home()
        self._emit_event = emit
        self._catalog = Catalog()

    @property
    def roots(self) -> tuple[Path, Path]:
        """给审批用的两个只读根目录。"""
        return skill_roots(workspace=self.workspace, home=self.home)

    @property
    def catalog(self) -> Catalog:
        return self._catalog

    def refresh(self) -> Catalog:
        """换一份新快照：新文件、删掉的文件、改过的简介都在下一份里。"""
        catalog = scan(workspace=self.workspace, home=self.home)
        self._catalog = catalog
        self._report(catalog)
        return catalog

    def load(self, name: str) -> LoadedSkill:
        """按这一轮的快照查名字，再读盘。"""
        name = str(name or "").strip()
        try:
            loaded = load_skill(self._catalog, name)
        except SkillError as error:
            self._emit(f"✗ Skill {name or '（空）'}：{error}")
            raise
        self._emit(
            f"● Skill {loaded.skill.name}（{loaded.skill.source_label}）："
            f"正文 {len(loaded.body)} 字符"
        )
        return loaded

    def _report(self, catalog: Catalog) -> None:
        if catalog.skills:
            listing = "、".join(
                f"{skill.name}（{skill.source_label}）" for skill in catalog.skills
            )
            self._emit(f"● Skill {len(catalog.skills)} 个：{listing}")
        for problem in catalog.problems:
            self._emit(f"⚠ Skill：{problem}")

    def _emit(self, line: str) -> None:
        if self._emit_event is None:
            return
        try:
            self._emit_event(line)
        except Exception:  # 终端输出出问题不该影响这一轮
            pass
