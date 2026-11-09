"""AlphaPilot：AI Agent 驱动、人工把关的 A 股量化研究与交易平台。

分层与依赖方向见 docs/architecture.md §5，由 import-linter 在 CI 中检查。
"""

from importlib.metadata import version

__version__ = version("alphapilot")
