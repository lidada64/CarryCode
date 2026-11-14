"""把模型输出的 markdown 渲染到终端。

有 rich 就用 `rich.markdown` 排版；没有就退化成纯文本——
标题用下划线、行内标记去掉、代码块缩进，全程不输出 ANSI，
所以老版 PowerShell 里也不会出现 `←[1m` 这种乱码。
"""

from __future__ import annotations

import re
import sys
from typing import TextIO

# 行内的 `**粗体**` 和 `` `代码` ``：没有 rich 时把标记去掉，留下文字。
_BOLD = re.compile(r"\*\*(.+?)\*\*")
_CODE = re.compile(r"`([^`]+)`")


def rich_available() -> bool:
    """rich 是可选件：装上就渲染，没装就走纯文本。"""
    try:
        import rich.markdown  # noqa: F401
    except ImportError:
        return False
    return True


def render_markdown(text: str, stream: TextIO | None = None) -> None:
    """渲染一段 markdown；空文本什么也不做。"""
    if not text:
        return
    out = stream or sys.stdout
    try:
        from rich.console import Console
        from rich.markdown import Markdown
    except ImportError:
        render_plain(text, out)
        return
    Console(file=out, highlight=False).print(Markdown(text))


def render_plain(text: str, stream: TextIO | None = None) -> None:
    """没有 rich 时的兜底：尽量保留结构，但不引入任何转义序列。"""
    out = stream or sys.stdout
    in_code = False
    for line in text.splitlines():
        if line.startswith("```"):
            in_code = not in_code
            continue
        if in_code:
            print(f"    {line}" if line else "", file=out)
            continue
        if line.startswith("# "):
            title = _strip_inline(line[2:])
            print(f"{title}\n{'=' * len(title)}", file=out)
        elif line.startswith("## "):
            title = _strip_inline(line[3:])
            print(f"{title}\n{'-' * len(title)}", file=out)
        else:
            print(_strip_inline(line), file=out)


def _strip_inline(line: str) -> str:
    line = _BOLD.sub(r"\1", line)
    return _CODE.sub(r"\1", line)


# ---------------------------------------------------------------------------
# 历史展示：工具结果原文可能很长，终端只放前几行，完整内容在会话文件里
# ---------------------------------------------------------------------------

CLIP_CHARS = 600
CLIP_LINES = 8


def clip_output(text: str, *, limit: int = CLIP_CHARS, lines: int = CLIP_LINES) -> str:
    """把一段长输出截成终端放得下的样子。

    只用于展示：会话文件里存的是完整原文，这里截掉的部分不写回任何地方。
    没超长就原样返回，免得正常结果也被加一句“已截断”。
    """
    if not text:
        return ""
    source = text.splitlines()
    truncated = len(source) > lines or len(text) > limit
    if not truncated:
        return text
    body = "\n".join(source[:lines])
    if len(body) > limit:
        body = body[:limit]
    return f"{body.rstrip()}\n…（已截断；完整原文 {len(text)} 字符，见会话文件）"
