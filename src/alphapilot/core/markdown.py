"""Markdown 报告写入工具（迁移自 mini_quant/monitor/markdown.py，不写死输出目录）。"""

from pathlib import Path


def write_markdown(path: Path, content: str) -> Path:
    """创建父目录并将 UTF-8 Markdown 文本写入指定路径。"""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target
