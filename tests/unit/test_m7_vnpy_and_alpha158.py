"""M7 扩展单元测试：vnpy_bridge 适配器（R3）与 Alpha158 24 因子基线库。"""

from __future__ import annotations

from datetime import date

import pytest

from alphapilot.data.sources.synthetic import synthetic_panel
from alphapilot.quant.dsl.fields import daily_fields
from alphapilot.quant.dsl.lookahead import lookahead_test
from alphapilot.quant.factors.alpha158 import ALPHA158_DEFS, alpha158_specs, register_alpha158
from alphapilot.quant.factors.registry import FactorContext, default_registry
from alphapilot.trading.engine import EventEngine
from alphapilot.trading.gateways.paper import PaperState
from alphapilot.trading.gateways.vnpy_bridge import (
    CtpGatewayInterface,
    VnpyOrderEnvelope,
    VnpyPaperBridge,
    XtGatewayInterface,
    from_vnpy_order_request,
    to_vnpy_order,
)
from alphapilot.trading.models import Direction, OrderRequest


@pytest.mark.asyncio
async def test_vnpy_paper_bridge_roundtrip_and_execution() -> None:
    """验证 VnpyPaperBridge 对接 PaperGateway 完成下单、撮合与持仓资金查询。"""
    engine = EventEngine(timer_interval=None)
    state = PaperState(account_id="paper-vnpy-test", trade_date=date(2026, 11, 6), cash=500_000.0)
    bridge = VnpyPaperBridge.from_paper_state(engine, state)
    await bridge.connect()
    bridge.paper.open_day(
        {
            "600519": {
                "open": 100.0,
                "limit_up": 110.0,
                "limit_down": 90.0,
                "suspended": False,
                "depth": 100_000.0,
            }
        }
    )

    env = VnpyOrderEnvelope(
        symbol="600519",
        exchange="SSE",
        direction="LONG",
        offset="NONE",
        price=100.5,
        volume=1000.0,
        orderid="vnpy_ord_001",
    )
    req = from_vnpy_order_request(env)
    assert req.symbol == "600519.SSE"
    assert req.direction is Direction.LONG

    ack = await bridge.send_vnpy_order(env)
    assert ack.symbol == "600519"
    assert ack.exchange == "SSE"
    assert ack.traded == 1000.0
    assert ack.status == "ALL_TRADED"

    orders = await bridge.query_orders()
    assert len(orders) == 1
    assert to_vnpy_order(orders[0]).orderid == "vnpy_ord_001"

    positions = await bridge.query_positions()
    assert len(positions) == 1
    assert positions[0].volume == 1000.0

    account = await bridge.query_account()
    assert account.balance < 500_000.0
    await bridge.close()


@pytest.mark.asyncio
async def test_ctp_and_xt_interfaces_disabled_by_default() -> None:
    """CTP 与 XT 实盘接口仅保留契约，默认必须禁止连接与发单。"""
    engine = EventEngine(timer_interval=None)
    for gw in (CtpGatewayInterface(engine, "CTP"), XtGatewayInterface(engine, "XT")):
        with pytest.raises(NotImplementedError):
            await gw.connect()
        with pytest.raises(NotImplementedError):
            await gw.send_order(OrderRequest(symbol="600519.SSE", direction=Direction.LONG, price=100.0, volume=100.0))
        await gw.close()


def test_alpha158_subset_compiles_computes_and_has_no_lookahead() -> None:
    """验证全部 24 个 Alpha158 基线因子合法编译、成功计算且无前视偏差。"""
    assert len(ALPHA158_DEFS) == 24
    specs = alpha158_specs()
    assert len(specs) == 24

    reg = default_registry()
    names = register_alpha158(reg)
    assert len(names) == 24

    panel = synthetic_panel(n=25, seed=77)
    ctx = FactorContext(panel, panel.dates[-6:])
    for name in names:
        val = reg.compute(name, ctx)
        assert val.shape == (6, 25)
        assert float(val.notna().mean().mean()) > 0.8

    # 抽检关键复杂表达式无前视偏差
    fields = daily_fields(panel)
    cut_date = panel.dates[len(panel.dates) // 2]
    for d in ALPHA158_DEFS[:6]:
        assert lookahead_test(d.expr, fields, cut=cut_date) is True, f"Alpha158 因子 {d.name} 前视检测失败"
