"""调仓指令规划：目标权重 → 合法交易单位股数 → 先卖后买（迁移自 mini_quant/portfolio/orders.py）。"""

from typing import Any

import pandas as pd

from alphapilot.quant.contracts import OrderReason, RebalanceOrder
from alphapilot.quant.rules.board import board_rule, round_lot_buy
from alphapilot.quant.rules.costs import CostModel


def lot_ok(order: RebalanceOrder) -> bool:
    """检验单条调仓指令股数是否符合板块交易单位规则（清仓允许卖出零股）。"""
    rule = board_rule(order.symbol)
    if order.side == "BUY":
        return order.volume == round_lot_buy(order.volume, rule)
    if order.target_shares == 0:
        return order.volume == order.current_shares
    if rule.step == 1:
        return order.volume >= rule.min_lot
    return order.volume % rule.step == 0


class LotOrderPlanner:
    """按 A 股板块交易单位生成先卖后买的调仓指令（实现 quant.contracts.OrderPlanner）。"""

    def __init__(
        self,
        cost_model: CostModel | None = None,
        min_order_value: float = 0.0,
        cash_buffer: float = 0.003,
    ) -> None:
        self.cost = cost_model or CostModel()
        self.min_order_value = min_order_value
        self.cash_buffer = cash_buffer
        self.skipped: list[dict[str, Any]] = []

    def target_shares(self, target: pd.Series, prices: pd.Series, capital: float) -> pd.Series:
        investable = capital * (1.0 - self.cash_buffer)
        out: dict[str, int] = {}
        for code, w_val in target.items():
            sym = str(code)
            w = float(w_val)
            px_raw = prices.get(sym)
            px = float(px_raw) if px_raw is not None else float("nan")
            if w <= 0.0 or not (px > 0.0):
                out[sym] = 0
                continue
            out[sym] = round_lot_buy(w * investable / px, board_rule(sym))
        return pd.Series(out, dtype="int64")

    def plan(  # noqa: PLR0912
        self,
        target: pd.Series,
        current_shares: pd.Series,
        prices: pd.Series,
        capital: float,
    ) -> list[RebalanceOrder]:
        self.skipped = []
        tgt_shares = self.target_shares(target, prices, capital)
        held_idx = current_shares[current_shares > 0].index
        codes = tgt_shares.index.union(held_idx)
        sells: list[RebalanceOrder] = []
        buys: list[RebalanceOrder] = []
        for raw_code in codes:
            code = str(raw_code)
            cur = int(current_shares.get(code, 0))
            tgt = int(tgt_shares.get(code, 0))
            px = float(prices.get(code, float("nan")))
            rule = board_rule(code)
            delta = tgt - cur
            if delta == 0:
                continue
            if not (px > 0.0):
                self.skipped.append({"symbol": code, "reason": "no_valid_price"})
                continue
            if delta > 0:
                side = "BUY"
                vol = round_lot_buy(delta, rule)
            else:
                side = "SELL"
                vol = -delta
                if tgt > 0 and rule.step > 1:
                    vol = vol // rule.step * rule.step
                elif tgt > 0 and vol < rule.min_lot:
                    vol = 0
            if vol <= 0:
                self.skipped.append({"symbol": code, "reason": "below_min_lot"})
                continue
            value = vol * px
            if tgt > 0 and value < self.min_order_value:
                reason_msg = f"below_min_value:{value:.0f}<{self.min_order_value:.0f}"
                self.skipped.append({"symbol": code, "reason": reason_msg})
                continue
            fee = self.cost.total(value, is_sell=(side == "SELL"))
            if tgt == 0:
                reason = OrderReason.EXIT.value
            elif cur == 0:
                reason = OrderReason.ENTRY.value
            elif side == "BUY":
                reason = OrderReason.REBALANCE.value
            else:
                reason = OrderReason.TRIM.value
            order = RebalanceOrder(
                symbol=code,
                side=side,
                volume=int(vol),
                ref_price=px,
                current_shares=cur,
                target_shares=tgt,
                target_weight=float(target.get(code, 0.0)),
                est_value=value,
                est_fee=fee,
                reason=reason,
            )
            (sells if side == "SELL" else buys).append(order)
        return sells + buys


def orders_frame(orders: list[RebalanceOrder]) -> pd.DataFrame:
    cols = [
        "symbol",
        "side",
        "volume",
        "ref_price",
        "current_shares",
        "target_shares",
        "target_weight",
        "est_value",
        "est_fee",
        "reason",
    ]
    return pd.DataFrame([o.to_dict() for o in orders], columns=cols)


def realized_weights(shares: pd.Series, prices: pd.Series) -> pd.Series:
    v = shares * prices.reindex(shares.index)
    total = float(v.sum())
    return v / total if total > 0.0 else v
