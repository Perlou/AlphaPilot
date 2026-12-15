"""M5 Playwright E2E 联调后端启动器（FastAPI + 进程内 FakeLLM Worker + 确定性合成面板）。

仅用于端到端自动化验收，不用于生产环境。
用法：
    DATABASE_URL=postgresql+asyncpg://... uv run python scripts/e2e_backend.py --port 18000
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import os
from typing import Any

import uvicorn
from pydantic import SecretStr
from tests.agent.conftest import compliant_report_draft, make_planted_panel
from tests.integration.conftest import seed_snapshot_and_split, seed_users

from alphapilot.api.app import create_app
from alphapilot.core.settings import Settings
from alphapilot.db.engine import (
    create_async_engine_ap,
    create_sync_engine,
    make_async_session_factory,
    make_sync_session_factory,
)
from alphapilot.llm import FakeProvider, FakeScript, LLMConfig, Provider
from alphapilot.services.checkpointer import open_async_checkpointer
from alphapilot.worker.handlers import ResearchJobHandler
from alphapilot.worker.runner import WorkerRunner


def _e2e_fake_script() -> FakeScript:
    return FakeScript(
        {
            "meta": {"name": "m5_e2e_fake", "knowledge_cutoff": "2026-08-13"},
            "planner": [
                {"tool_calls": [{"name": "data_describe", "args": {}}]},
                {
                    "submit": {
                        "hypotheses": [
                            {
                                "statement": "低波动股票长期风险调整收益更优",
                                "rationale": "高波动标的受散户追捧估值偏高，低波动组合更稳健",
                                "family": "volatility",
                                "expected_sign": 1,
                                "fields_hint": ["ret"],
                            },
                            {
                                "statement": "短期大幅反转在横截面上具备显著超额收益",
                                "rationale": "流动性冲击造成的短期超跌在后续交易日逐步均值回归",
                                "family": "reversal",
                                "expected_sign": 1,
                                "fields_hint": ["ret"],
                            },
                            {
                                "statement": "低换手率股票存在稳定的流动性折价溢价",
                                "rationale": "过度交易标的定价偏高，低换手标的长期超额收益显著",
                                "family": "liquidity",
                                "expected_sign": 1,
                                "fields_hint": ["turnover"],
                            },
                        ]
                    }
                },
            ],
            "coder": [
                {"json": {"expr": "-ts_std(ret, 20)", "explanation": "20日低波动"}},
                {"json": {"expr": "-ts_sum(ret, 5)", "explanation": "5日短期反转"}},
                {"json": {"expr": "-ts_mean(turnover, 20)", "explanation": "20日低换手"}},
                {"json": {"expr": "-ts_mean(turnover, 10)", "explanation": "10日低换手"}},
            ],
            "critic": [{"json": {"comments": [{"key": "*", "comment": "经济逻辑清晰，建议审慎复核留出集。"}]}}],
            "reporter": [{"json": compliant_report_draft("M5 端到端联调研究报告")}],
        }
    )


async def _run(host: str, port: int) -> None:
    db_url = os.environ.get("AP_DATABASE_URL") or os.environ["DATABASE_URL"]
    raw_jwt = os.environ.get("E2E_JWT_SECRET", "m5-e2e-jwt-secret-key-at-least-32-bytes-long")
    jwt_keys = raw_jwt if ":" in raw_jwt else f"v1:{raw_jwt}"
    settings = Settings(
        env="test",
        database_url=db_url,
        jwt_keys=SecretStr(jwt_keys),
        offline=True,
        cookie_secure=False,
    )
    snap_id, _split_id = seed_snapshot_and_split(db_url, is_synthetic=True)
    await seed_users(settings)

    panel = make_planted_panel(n_stocks=60, n_days=1200, seed=102, plant_lowvol=True, plant_lowturn=True)
    panel.snapshot_id = snap_id
    cached_panel = (panel, ["synthetic_data"])

    app = create_app(settings, start_event_hub=True)

    aeng = create_async_engine_ap(db_url, pool_size=4)
    asf = make_async_session_factory(aeng)
    seng = create_sync_engine(db_url, pool_size=4)
    ssf = make_sync_session_factory(seng)

    def _prov_factory(_cfg: LLMConfig, _rcfg: dict[str, Any]) -> dict[str, Provider]:
        return {"fake": FakeProvider(_e2e_fake_script())}

    async with open_async_checkpointer(db_url) as checkpointer:
        handler = ResearchJobHandler(
            settings=settings,
            async_sf=asf,
            sync_sf=ssf,
            checkpointer=checkpointer,
            panel_loader=lambda _sid: cached_panel,
            provider_factory=_prov_factory,
        )
        worker = WorkerRunner(
            database_url=db_url,
            session_factory=asf,
            handlers={"research.start": handler.handle, "research.resume": handler.handle},
            enable_reaper=False,
        )

        stop_worker = asyncio.Event()

        async def _worker_loop() -> None:
            while not stop_worker.is_set():
                try:
                    job = await worker.process_one()
                    if job is None:
                        await asyncio.sleep(0.25)
                except asyncio.CancelledError:
                    break
                except Exception as exc:
                    print(f"[e2e-worker] error: {exc}", flush=True)
                    await asyncio.sleep(0.5)

        worker_task = asyncio.create_task(_worker_loop())
        config = uvicorn.Config(app, host=host, port=port, log_level="warning")
        server = uvicorn.Server(config)
        print(f"[e2e-backend] listening on http://{host}:{port} (snap={snap_id})", flush=True)
        try:
            await server.serve()
        finally:
            stop_worker.set()
            worker_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await worker_task
            await aeng.dispose()
            seng.dispose()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=18000)
    args = parser.parse_args()
    asyncio.run(_run(args.host, args.port))


if __name__ == "__main__":
    main()
