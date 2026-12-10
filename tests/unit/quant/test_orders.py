"""调仓指令、组合约束与组合优化测试（迁移自 mini_quant/tests/test_orders.py）。"""

from dataclasses import replace

import numpy as np
import pandas as pd
import pytest

from alphapilot.core.errors import PipelineError
from alphapilot.quant.contracts import OrderReason, validate_orders
from alphapilot.quant.portfolio import (
    LotOrderPlanner,
    TopNPortfolio,
    gmv_weights,
    inverse_vol_weights,
    limit_turnover,
    lot_ok,
    one_way_turnover,
    risk_contribution,
    tangency_weights,
)
from alphapilot.quant.rules.costs import CostModel


def _planner(**kw: float) -> LotOrderPlanner:
    return LotOrderPlanner(CostModel(), cash_buffer=0.0, **kw)


def test_main_board_rounds_down_to_100() -> None:
    target = pd.Series({"600000": 0.05})
    orders = _planner().plan(target, pd.Series(dtype="int64"), pd.Series({"600000": 10.37}), 1_000_000)
    assert len(orders) == 1
    o = orders[0]
    assert o.side == "BUY"
    assert o.volume == 4800
    assert o.volume % 100 == 0
    assert o.est_value == pytest.approx(4800 * 10.37)
    assert o.est_fee == pytest.approx(CostModel().total(4800 * 10.37, is_sell=False))


def test_chinext_uses_100_lot() -> None:
    orders = _planner().plan(
        pd.Series({"300750": 0.1}), pd.Series(dtype="int64"), pd.Series({"300750": 183.0}), 1_000_000
    )
    assert orders[0].volume == 500


def test_star_market_min_200_then_step_1() -> None:
    prices = pd.Series({"688001": 100.0})
    small = _planner().plan(pd.Series({"688001": 0.015}), pd.Series(dtype="int64"), prices, 1_000_000)
    assert small == []
    ok = _planner().plan(pd.Series({"688001": 0.0253}), pd.Series(dtype="int64"), prices, 1_000_000)
    assert ok[0].volume == 253
    assert lot_ok(ok[0])


def test_exit_sells_all_including_odd_lot() -> None:
    current = pd.Series({"600000": 1_150})
    orders = _planner().plan(pd.Series(dtype=float), current, pd.Series({"600000": 10.0}), 1_000_000)
    assert orders[0].side == "SELL"
    assert orders[0].volume == 1_150
    assert orders[0].reason == OrderReason.EXIT.value
    assert lot_ok(orders[0])


def test_partial_reduction_rounds_to_lot() -> None:
    current = pd.Series({"600000": 10_000})
    orders = _planner().plan(pd.Series({"600000": 0.0555}), current, pd.Series({"600000": 10.0}), 1_000_000)
    o = orders[0]
    assert o.side == "SELL"
    assert o.target_shares == 5_500
    assert o.volume == 4_500
    assert o.volume % 100 == 0


def test_sells_come_before_buys() -> None:
    current = pd.Series({"600000": 5_000, "000001": 3_000})
    target = pd.Series({"600519": 0.5, "000002": 0.5})
    prices = pd.Series({"600000": 10.0, "000001": 12.0, "600519": 1500.0, "000002": 8.0})
    orders = _planner().plan(target, current, prices, 1_000_000)
    sides = [o.side for o in orders]
    assert sides == sorted(sides, key=lambda s: s != "SELL")
    assert sides[0] == "SELL"
    assert sides[-1] == "BUY"


def test_min_order_value_skips_small_adjustments_but_not_exits() -> None:
    current = pd.Series({"600000": 10_000, "000001": 100})
    target = pd.Series({"600000": 0.1025})
    prices = pd.Series({"600000": 10.0, "000001": 10.0})
    p = _planner(min_order_value=5_000)
    orders = p.plan(target, current, prices, 1_000_000)
    syms = {o.symbol: o for o in orders}
    assert "000001" in syms
    assert syms["000001"].volume == 100
    assert "600000" not in syms
    assert any(s["symbol"] == "600000" for s in p.skipped)


def test_cash_buffer_keeps_orders_affordable() -> None:
    target = pd.Series({f"6000{i:02d}": 0.05 for i in range(20)})
    prices = pd.Series(1.0, index=target.index)
    orders = LotOrderPlanner(CostModel(), cash_buffer=0.003).plan(target, pd.Series(dtype="int64"), prices, 100_000)
    validate_orders(orders, lot_ok, cash=100_000)
    without = LotOrderPlanner(CostModel(), cash_buffer=0.0).plan(target, pd.Series(dtype="int64"), prices, 100_000)
    with pytest.raises(PipelineError, match="资金不足"):
        validate_orders(without, lot_ok, cash=100_000)


def test_validate_orders_catches_bad_lot_and_order() -> None:
    target = pd.Series({"600000": 0.05})
    o = _planner().plan(target, pd.Series(dtype="int64"), pd.Series({"600000": 10.0}), 1_000_000)[0]
    with pytest.raises(PipelineError, match="交易单位"):
        validate_orders([replace(o, volume=4_950)], lot_ok, cash=1e9)
    sell = replace(o, side="SELL", volume=100, current_shares=100, target_shares=0)
    with pytest.raises(PipelineError, match="先卖后买"):
        validate_orders([o, replace(sell, symbol="000001")], lot_ok, cash=1e9)


def test_limit_turnover_caps_one_way_turnover() -> None:
    current = pd.Series(0.1, index=[f"S{i}" for i in range(10)])
    target = pd.Series(0.1, index=[f"S{i}" for i in range(5, 15)])
    w = limit_turnover(target, current, 0.2)
    assert one_way_turnover(w, current) == pytest.approx(0.2)
    assert float(w.sum()) == pytest.approx(1.0)


def test_topn_freezes_unsellable_names() -> None:
    scores = pd.Series(range(30), index=[f"S{i:02d}" for i in range(30)], dtype=float)
    current = pd.Series({"S00": 0.06, "S01": 0.94})
    sellable = pd.Series(True, index=scores.index)
    sellable["S00"] = False
    w = TopNPortfolio(n_top=20, max_weight=0.1).target_weights(scores, current, sellable=sellable)
    assert w["S00"] == pytest.approx(0.06)
    assert float(w.sum()) == pytest.approx(1.0)
    assert float(w.max()) <= 0.1 + 1e-9


def test_turnover_cap_holds_with_cash_in_account() -> None:
    scores = pd.Series(range(40), index=[f"S{i:02d}" for i in range(40)], dtype=float)
    current = pd.Series(0.043, index=[f"S{i:02d}" for i in range(20)])
    port = TopNPortfolio(n_top=20, max_weight=0.1, max_turnover=0.5)
    w = port.target_weights(scores, current)
    assert float(w.sum()) == pytest.approx(1.0)
    assert one_way_turnover(w, current / float(current.sum())) <= 0.5 + 1e-9


def test_optimize_weights_and_risk_contribution() -> None:
    sigma = np.array([[0.04, 0.01], [0.01, 0.09]], dtype=float)
    mu = np.array([0.08, 0.12], dtype=float)
    w_gmv = gmv_weights(sigma)
    w_tan = tangency_weights(mu, sigma, rf=0.02)
    w_iv = inverse_vol_weights(sigma)
    assert float(w_gmv.sum()) == pytest.approx(1.0)
    assert float(w_tan.sum()) == pytest.approx(1.0)
    assert w_iv[0] > w_iv[1]
    rc = risk_contribution(w_gmv, sigma)
    assert float(rc.sum()) == pytest.approx(float(np.sqrt(w_gmv @ sigma @ w_gmv)))
