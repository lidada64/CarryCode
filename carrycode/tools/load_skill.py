"""load_skill 工具：模型按需读一个 Skill 的正文。

工具层不许向上 import（架构约束），所以和 update_plan 走同一条路：
会话启动时 `bind(loader)`，把这一场会话的 SkillManager.load 接进来。

这里只做三件事：接参、交给 loader、把结果拼成一段给模型看的文本。
路径校验、大小限制、白名单都在 skills.py —— 工具是入口，不是规矩。
`render()` 是主 agent 和子 agent 共用的一份格式：两边看到的结果必须一样。
"""

from __future__ import annotations

from typing import Any, Callable

NAME = "load_skill"

# 只读文件：不碰工作区外的写，也不执行任何脚本。
# 所以写 read：审批不该为"读一份说明"弹窗，只读模式下也该能用。
RISK = "read"

PATHS = ()  # name 是查表的键，不是路径：不交给审批层当路径解析

SCHEMA = {
    "description": (
        "读出一个本地 Skill 的 SKILL.md 正文，然后按它说的做。"
        "系统提示里只有名字和简介，正文要单独读；用户点名某个 Skill、"
        "或任务与某条简介相符时先调它。正文里的相对路径以返回的 Skill 目录为起点。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "name": {
                "type": "string",
                "description": "Skill 名称，必须是系统提示里出现过的那个",
            },
        },
        "required": ["name"],
    },
}

# 收一个名字，返回 LoadedSkill；名字不存在或文件读不了时抛 ValueError
# （skills.SkillError 是它的子类，工具层不用认识那个类型）。
Loader = Callable[[str], Any]

NOT_BOUND = "Skill 还没接上（内部错误）：这一轮不要加载 Skill，直接做任务。"

_loader: Loader | None = None


def bind(loader: Loader | None) -> None:
    """把这一场会话的加载器接上；传 None 表示先不接（测试收尾用）。"""
    global _loader
    _loader = loader


def render(loaded: Any) -> str:
    """LoadedSkill → 给模型看的文本。主 agent 和子 agent 共用这一份。"""
    skill = loaded.skill
    return "\n".join(
        [
            f"SKILL: {skill.name}",
            f"SOURCE: {skill.source_label}（{skill.source}）",
            f"DIR: {skill.directory}",
            f"PATH: {skill.path}",
            "",
            loaded.body.strip(),
        ]
    )


def run(args: dict[str, Any]) -> tuple[str, bool]:
    if _loader is None:
        return NOT_BOUND, True

    name = str(args.get("name") or "").strip()
    if not name:
        return "缺少 name：要加载哪个 Skill？可用的见系统提示里的目录。", True

    try:
        loaded = _loader(name)
    except ValueError as error:  # 未知名字、越界、超限、文件读不了
        return str(error), True
    return render(loaded), False
