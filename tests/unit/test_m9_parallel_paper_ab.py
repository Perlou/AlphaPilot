"""M9 多策略版本并行模拟盘 A/B 对比单元测试：对齐统计、小样本功效警示与 FastAPI 路由契约。"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import date, timedelta
from typing import Any

import httpx
import pytest

from alphapilot.api.app import create_app
from alphapilot.api.deps import get_principal, get_session
from alphapilot.core.settings import Settings
from alphapilot.services.auth import Principal
from alphapilot.services.paper_ab_query import PaperAbQueryService, compute_ab_comparison


def _make_nav_series(
    start: date, daily_rets: list[float], *, unreconciled_idx: int | None = None
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    nav = 1.0
    for i, r in enumerate(daily_rets):
        if i > 0:
            nav *= 1.0 + r
        rows.append(
            {
                "trade_date": (start + timedelta(days=i)).isoformat(),
                "nav": nav,
                "bench_nav": 1.0 + 0.0002 * i,
                "daily_ret": r if i > 0 else 0.0,
                "fees": 12.5,
                "turnover": 0.15,
                "reconciled": i != unreconciled_idx,
            }
        )
    return rows


@pytest.mark.unit
def test_compute_ab_comparison_aligned_metrics_and_power_warnings() -> None:
    acct_a = {"id": "ab-test-a", "strategy_version_id": "sv_1", "strategy_version_seq": 1, "pin_strategy_version": True}
    acct_b = {"id": "ab-test-b", "strategy_version_id": "sv_2", "strategy_version_seq": 2, "pin_strategy_version": True}

    # 1. 无共同交易日 -> no_common_dates 警示
    empty = compute_ab_comparison(
        _make_nav_series(date(2026, 1, 1), [0.0, 0.01]),
        _make_nav_series(date(2026, 2, 1), [0.0, 0.01]),
        account_a=acct_a,
        account_b=acct_b,
    )
    assert empty["n_common_days"] == 0
    assert any(w["code"] == "no_common_dates" for w in empty["warnings"])

    # 2. 短样本（20 天 < 60 天）+ B 稳定跑赢 A + A 有 1 天未对账
    rets_a = [0.0] + [0.001 if i % 2 == 0 else -0.0005 for i in range(19)]
    rets_b = [0.0] + [r + (0.002 if i % 3 != 0 else 0.0005) for i, r in enumerate(rets_a[1:])]
    nav_a = _make_nav_series(date(2026, 3, 1), rets_a, unreconciled_idx=3)
    # 在 B 前面加一天非共同日期，验证严格取交集并重基准到 1.0
    nav_b = [
        {
            "trade_date": "2026-02-28",
            "nav": 0.9,
            "bench_nav": 0.95,
            "daily_ret": 0.0,
            "fees": 5.0,
            "turnover": 0.1,
            "reconciled": True,
        },
        *_make_nav_series(date(2026, 3, 1), rets_b),
    ]

    res = compute_ab_comparison(nav_a, nav_b, account_a=acct_a, account_b=acct_b)
    assert res["n_common_days"] == 20
    assert res["series"][0]["champion_nav"] == 1.0
    assert res["series"][0]["challenger_nav"] == 1.0
    assert res["series"][0]["spread_nav"] == 1.0
    assert res["spread_metrics"]["cum_excess_return"] > 0.0
    assert res["spread_metrics"]["information_ratio"] > 0.0
    assert res["spread_metrics"]["paired_t_stat"] > 0.0
    assert res["spread_metrics"]["daily_win_rate"] == 1.0
    codes = {w["code"] for w in res["warnings"]}
    assert {"low_statistical_power", "unreconciled_days_present"} <= codes

    # 3. 样本 >= 60 天且全部对账通过 -> 无警示
    long_a = _make_nav_series(date(2026, 1, 1), [0.0] + [0.0005] * 64)
    long_b = _make_nav_series(date(2026, 1, 1), [0.0] + [0.001] * 64)
    res_long = compute_ab_comparison(long_a, long_b, account_a=acct_a, account_b=acct_b)
    assert res_long["n_common_days"] == 65
    assert res_long["warnings"] == []


class _StubPaperAbService(PaperAbQueryService):
    async def list_strategy_versions(self, session: Any, *, limit: int = 50) -> dict[str, Any]:  # noqa: ARG002
        return {
            "items": [
                {"id": "sv_02", "seq": 2, "name": "mq-v2", "status": "active", "factor_set": []},
                {"id": "sv_01", "seq": 1, "name": "mq-v1", "status": "superseded", "factor_set": []},
            ]
        }

    async def list_experiments(self, session: Any, *, limit: int = 50) -> dict[str, Any]:  # noqa: ARG002
        return {
            "items": [
                {"id": "ab_01", "name": "v1 vs v2", "champion_account_id": "ab-1-a", "challenger_account_id": "ab-1-b"}
            ]
        }

    async def create_experiment(self, session: Any, **kwargs: Any) -> dict[str, Any]:  # noqa: ARG002
        return {
            "id": "ab_02",
            "name": kwargs["name"],
            "champion_account_id": "ab-2-a",
            "challenger_account_id": "ab-2-b",
            "champion_sv_id": kwargs["champion_sv_id"],
            "challenger_sv_id": kwargs["challenger_sv_id"],
            "mode": kwargs["mode"],
            "status": "active",
        }

    async def compare_accounts(
        self,
        session: Any,  # noqa: ARG002
        *,
        account_a: str,
        account_b: str,
        since: Any = None,  # noqa: ARG002
    ) -> dict[str, Any]:
        return {
            "champion": {"id": account_a},
            "challenger": {"id": account_b},
            "n_common_days": 10,
            "date_start": "2026-12-01",
            "date_end": "2026-12-15",
            "champion_metrics": {"cum_return": 0.01},
            "challenger_metrics": {"cum_return": 0.02},
            "spread_metrics": {"cum_excess_return": 0.01},
            "warnings": [{"code": "low_statistical_power", "message": "样本不足"}],
            "series": [],
        }


@pytest.mark.unit
async def test_fastapi_paper_ab_routes_rbac_and_contract() -> None:
    app = create_app(settings=Settings(env="test", offline=True), start_event_hub=False)
    app.state.container.paper_ab = _StubPaperAbService()

    async def _fake_session() -> AsyncIterator[object]:
        yield object()

    app.dependency_overrides[get_session] = _fake_session
    transport = httpx.ASGITransport(app=app)

    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # researcher 可读版本/实验/对比，但无权创建 A/B 实验（需要 approver）
        app.dependency_overrides[get_principal] = lambda: Principal(
            user_id="usr_r", username="r", display_name="R", role="researcher", auth_kind="api_key"
        )
        assert (await client.get("/api/v1/strategy-versions")).status_code == 200
        assert (await client.get("/api/v1/paper/ab")).status_code == 200
        r_cmp = await client.get("/api/v1/paper/compare?a=ab-1-a&b=ab-1-b")
        assert r_cmp.status_code == 200
        assert r_cmp.json()["n_common_days"] == 10

        r_forbid = await client.post(
            "/api/v1/paper/ab",
            json={"name": "test-ab", "champion_sv_id": "sv_01", "challenger_sv_id": "sv_02"},
        )
        assert r_forbid.status_code == 403

        # approver 可创建 A/B 实验（201）
        app.dependency_overrides[get_principal] = lambda: Principal(
            user_id="usr_a", username="a", display_name="A", role="approver", auth_kind="api_key"
        )
        r_ok = await client.post(
            "/api/v1/paper/ab",
            json={"name": "test-ab", "champion_sv_id": "sv_01", "challenger_sv_id": "sv_02", "mode": "replay"},
        )
        assert r_ok.status_code == 201
        assert r_ok.json()["id"] == "ab_02"
