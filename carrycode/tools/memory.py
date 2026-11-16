"""memory 工具：用户明确要求记住或修改长期记忆时，主模型唯一的写入口。

工具层不 import 记忆模块（架构约束：工具不能向上引用），所以行为从外面接进来：
会话启动时 `bind(remember)`，把「怎么写」交给这一场的 MemoryManager。换会话重新 bind。

工具只做三件事：接参、交给绑定进来的处理器、把结果变成字符串。
字段校验、来源核对、同名更新、写文件和进度都在记忆模块里，改规则只改一处。

没绑定、来源不对、存储失败都返回明确失败。模型的口头承诺不能当成已经记住：
用户看到「已记住」这句话，只能来自一次真的写成功。
"""

from __future__ import annotations

from typing import Any, Callable

NAME = "memory"

# 记忆写在用户目录下本项目自己的存储里，不经过工作区边界，也不该为它弹审批：
# 它和会话文件一样是程序自己的记录，不是用户的工作区文件。
RISK = "read"

SCHEMA = {
    "description": (
        "把用户明确要求长期记住的事写进项目记忆，或者改写已有的一条。"
        "只在用户明确说「记住」「以后都」「别再这样」这类话时调用；普通对话不用调，"
        "程序会在轮后按门槛自动提取。"
        "action=save：带 id 改那一条；不带 id 但名字和已有条目一样，就更新那一条；否则新增。"
        "不知道要改哪条时先 action=list 看现有条目和 id。"
        "来源是当前轮用户说过的话；结果里说「已记住 / 已更新」才算写成功，"
        "失败会说明原因，不要把口头答应当成记下了。"
    ),
    "input_schema": {
        "type": "object",
        "properties": {
            "action": {
                "type": "string",
                "enum": ["save", "list"],
                "description": "save 写入或更新；list 列出已有记忆和 id。默认 save。",
            },
            "id": {
                "type": "string",
                "description": "要更新的已有记忆 id（save 时可选）；新增不要填。",
            },
            "name": {
                "type": "string",
                "description": "短标题，最多 80 字；同一件事用同一个名字，同名会自动更新那一条。",
            },
            "type": {
                "type": "string",
                "enum": ["user", "feedback", "project", "reference"],
                "description": (
                    "user=你是谁；feedback=怎么做事；"
                    "project=正在发生什么；reference=东西在哪找"
                ),
            },
            "description": {
                "type": "string",
                "description": "一句话简介，最多 300 字。",
            },
            "body": {
                "type": "string",
                "description": "具体事实，必要时写原因和怎么用，最多 8000 字。",
            },
        },
        "required": ["action"],
    },
}

# 收一份参数，返回 (给模型看的文本, 是不是失败)。
Remember = Callable[[dict[str, Any]], tuple[str, bool]]

_remember: Remember | None = None


def bind(remember: Remember | None) -> None:
    """把这一场的写入入口接上；传 None 表示先不接（工具调用会明确失败）。"""
    global _remember
    _remember = remember


def run(args: dict[str, Any]) -> tuple[str, bool]:
    if _remember is None:
        return (
            "项目记忆还没接上（内部错误）：这次没有写入，也不要告诉用户已经记住。",
            True,
        )
    return _remember(args)
