"""手动实测脚本：对比 DeepSeek V4 在 json_object 与 strict_tool 两种结构化输出模式下的合法率（ROADMAP M3）。

用法（需本机设置 DEEPSEEK_API_KEY，CI 永不运行）：
    uv run python scripts/verify_deepseek_structured.py --runs 5
"""

from __future__ import annotations

import argparse
import asyncio
import os
from pathlib import Path
from typing import Any

from alphapilot.llm import (
    CallCtx,
    DeepSeekProvider,
    DraftOut,
    LLMCache,
    LLMRouter,
    Message,
    load_llm_config,
)


async def _benchmark(mode: str, n_runs: int) -> tuple[int, int]:
    cfg = load_llm_config(Path("configs/llm.yaml"), offline=False, filter_missing_keys=False)
    cfg.roles["coder"] = cfg.roles["coder"].model_copy(
        update={"chain": ["deepseek:deepseek-flash"], "structured": mode}  # type: ignore[arg-type]
    )
    ds = DeepSeekProvider(cfg.providers["deepseek"])
    router = LLMRouter(cfg, {"deepseek": ds}, cache=LLMCache(mode="off"))

    prompts = [
        "把“过去二十日收益率波动率越低未来收益越高”翻译为 DSL 表达式",
        "把“近五日累计收益下跌越多短期反弹越强”翻译为 DSL 表达式",
        "把“换手率均值越低流动性溢价越高”翻译为 DSL 表达式",
        "把“近十日成交额相对六十日均值放量滞涨则看空”翻译为 DSL 表达式",
        "把“近二十日最高价相对收盘价偏离度越大未来收益越弱”翻译为 DSL 表达式",
    ]

    ok = 0
    for i in range(n_runs):
        msgs = [
            Message(role="system", content="你是量化因子 DSL 编码员，只输出合法的单个因子表达式。"),
            Message(role="user", content=prompts[i % len(prompts)]),
        ]
        try:
            out, meta = await router.complete_structured(
                "coder",
                msgs,
                DraftOut,
                ctx=CallCtx(run_id=None, node="bench", role="coder", step=i),
            )
            ok += 1
            print(f"[{mode}] #{i + 1} OK attempts={meta.attempts} cost=${meta.cost_usd:.5f} expr={out.expr}")
        except Exception as exc:
            print(f"[{mode}] #{i + 1} FAIL: {exc}")
    return ok, n_runs


def main() -> None:
    parser = argparse.ArgumentParser(description="对比 DeepSeek V4 json_object 与 strict_tool 合法率")
    parser.add_argument("--runs", type=int, default=5, help="每种模式的测试次数")
    args: Any = parser.parse_args()

    if not os.environ.get("DEEPSEEK_API_KEY", "").strip():
        raise SystemExit("请先在环境变量中设置 DEEPSEEK_API_KEY 再运行本实测脚本。")

    for mode in ("json_object", "strict_tool"):
        ok, total = asyncio.run(_benchmark(mode, args.runs))
        print(f"=== 模式 {mode}: {ok}/{total} ({ok / max(1, total) * 100:.1f}%) ===")


if __name__ == "__main__":
    main()
