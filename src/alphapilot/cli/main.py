"""命令行入口 `ap`（api.md §6）。

M0 只有骨架：全局选项、日志初始化、版本号，以及业务异常到退出码的映射。
各子命令随里程碑加入，放在 cli/<group>.py，用 app.add_typer 注册，避免这个文件越来越大。
"""

import json
import sys
from typing import Annotated

import typer

from alphapilot import __version__
from alphapilot.cli.admin import apikey_app, audit_app, db_app, runs_app, user_app
from alphapilot.cli.alt import alt_app
from alphapilot.cli.backtest import backtest_app
from alphapilot.cli.data import data_app
from alphapilot.cli.evals import eval_app
from alphapilot.cli.mcp import mcp_app
from alphapilot.cli.production import factor_app, monitor_app, trade_app
from alphapilot.cli.research import cmd_research
from alphapilot.cli.review import review_app
from alphapilot.cli.serve import cmd_serve, cmd_worker
from alphapilot.core.errors import AlphaPilotError, GuardrailError
from alphapilot.core.logging import configure_logging
from alphapilot.core.runtime import configure_threads
from alphapilot.core.settings import get_settings

EXIT_UNKNOWN = 1
EXIT_GUARDRAIL = 5

app = typer.Typer(
    name="ap",
    help="AlphaPilot：AI Agent 驱动、人工把关的 A 股量化研究与交易平台。",
    no_args_is_help=True,
)
app.add_typer(data_app, name="data")
app.add_typer(backtest_app, name="backtest")
app.add_typer(mcp_app, name="mcp")
app.add_typer(db_app, name="db")
app.add_typer(user_app, name="user")
app.add_typer(apikey_app, name="apikey")
app.add_typer(audit_app, name="audit")
app.add_typer(runs_app, name="runs")
app.add_typer(review_app, name="review")
app.add_typer(factor_app, name="factor")
app.add_typer(trade_app, name="trade")
app.add_typer(monitor_app, name="monitor")
app.add_typer(eval_app, name="eval")
app.add_typer(alt_app, name="alt")
app.command("research")(cmd_research)
app.command("serve")(cmd_serve)
app.command("worker")(cmd_worker)


@app.callback()
def root(
    ctx: typer.Context,
    json_output: Annotated[bool, typer.Option("--json", help="输出机器可读的 JSON。")] = False,
    verbose: Annotated[bool, typer.Option("--verbose", "-v", help="输出 DEBUG 级别的日志。")] = False,
) -> None:
    """全局选项。日志写 stderr，stdout 只放命令结果。"""
    configure_threads(4)
    settings = get_settings()
    if verbose:
        settings = settings.model_copy(update={"log_level": "DEBUG"})
    configure_logging(settings)
    ctx.obj = {"json": json_output}


@app.command()
def version(ctx: typer.Context) -> None:
    """显示版本号。"""
    if ctx.obj["json"]:
        print(json.dumps({"version": __version__}))
    else:
        print(__version__)


def exit_code_for(exc: AlphaPilotError) -> int:
    """业务异常 → 退出码（api.md §6）：护栏或预算问题（包括 SealedWindowError）为 5，其余为 1。"""
    return EXIT_GUARDRAIL if isinstance(exc, GuardrailError) else EXIT_UNKNOWN


def main() -> None:
    """脚本入口：把业务异常映射为退出码，不向用户展示 traceback。"""
    try:
        app()
    except AlphaPilotError as exc:
        print(f"错误：{exc}", file=sys.stderr)
        raise SystemExit(exit_code_for(exc)) from exc


if __name__ == "__main__":
    main()
