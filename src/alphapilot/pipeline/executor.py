"""执行层：MarketSnapshot、build_market、ExecutionReport 与 PaperExecutor（迁移自 mini_quant/execution/executor.py）。

修复 K11（T3）：MockExchange 注入 CostModel.total 真实扣费，现金对账与逐笔费用一致；
修复 K12（T4）：跨日持久化 RiskState，Kill-Switch 不会在次日静默重置。
"""

from __future__ import annotations

import asyncio
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import date
from typing import Any

import numpy as np
import pandas as pd

from alphapilot.core.clock import Clock, SystemClock
from alphapilot.data.panel import PanelDataSource
from alphapilot.quant.contracts import RebalanceOrder
from alphapilot.quant.rules.board import board_rule, limit_prices, round_lot_buy, round_price
from alphapilot.quant.rules.costs import CostModel
from alphapilot.trading.contracts import ContractRegistry, from_exchange_symbol, to_exchange_symbol
from alphapilot.trading.gateways.mock_exchange import MockExchange
from alphapilot.trading.models import Direction, TradeData
from alphapilot.trading.recovery import positions_to_map, reconcile_positions
from alphapilot.trading.risk import RiskConfig, RiskState
from alphapilot.trading.system import TradingSystem


@dataclass
class MarketSnapshot:
    """模拟开盘盘口快照（不复权价格，R3）。"""

    symbol: str
    open: float
    pre_close: float
    limit_up: float
    limit_down: float
    suspended: bool
    depth: float
    note: str = ""


def build_market(
    source: PanelDataSource,
    trade_date: date | pd.Timestamp | str,
    codes: Iterable[str],
    *,
    depth_ratio: float = 0.02,
    overrides: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, MarketSnapshot]:
    """用面板的下一交易日不复权开盘价构造模拟盘口。"""
    p = source.panel
    d = pd.Timestamp(trade_date)
    loc = p.dates.get_loc(d)
    if not isinstance(loc, (int, np.integer)):
        raise KeyError(f"日期不在面板交易日历中：{d}")
    i = int(loc)
    prev = p.dates[i - 1]
    out: dict[str, MarketSnapshot] = {}
    for code in codes:
        o_raw = p.open.at[d, code]
        vol_raw = p.volume.at[d, code]
        ft_raw, fp_raw = p.adj_factor.at[d, code], p.adj_factor.at[prev, code]
        pc_raw = p.close_ffill.at[prev, code]
        o_val = float(o_raw) if isinstance(o_raw, (int, float, np.number)) and pd.notna(o_raw) else float("nan")
        vol_val = float(vol_raw) if isinstance(vol_raw, (int, float, np.number)) and pd.notna(vol_raw) else float("nan")
        if (
            isinstance(pc_raw, (int, float, np.number))
            and isinstance(ft_raw, (int, float, np.number))
            and isinstance(fp_raw, (int, float, np.number))
            and pd.notna(pc_raw)
            and pd.notna(ft_raw)
            and pd.notna(fp_raw)
        ):
            ref = round_price(float(pc_raw) * float(fp_raw) / float(ft_raw))
            up, down = limit_prices(ref, board_rule(code, trade_date=d.date()).limit_pct)
        else:
            ref, up, down = float("nan"), float("nan"), float("nan")
        suspended = not (np.isfinite(o_val) and np.isfinite(vol_val) and vol_val > 0.0)
        depth = 0.0 if suspended else float(max(vol_val * depth_ratio // 100 * 100, 100))
        snap = MarketSnapshot(code, o_val, ref, up, down, suspended, depth)
        for k, v in (overrides or {}).get(code, {}).items():
            setattr(snap, k, v)
        out[code] = snap
    return out


@dataclass
class ExecutionReport:
    """单日执行报告（英文 snake_case 摘要键）。"""

    trade_date: pd.Timestamp | None
    fills: pd.DataFrame
    skipped: list[dict[str, Any]] = field(default_factory=list)
    extra: list[dict[str, Any]] = field(default_factory=list)
    position_diffs: list[dict[str, Any]] = field(default_factory=list)
    cash_expected: float = 0.0
    cash_actual: float = 0.0
    risk_events: list[str] = field(default_factory=list)
    risk_rejects: dict[str, int] = field(default_factory=dict)
    anomalies: list[str] = field(default_factory=list)

    @property
    def cash_diff(self) -> float:
        return self.cash_actual - self.cash_expected

    @property
    def reconciled(self) -> bool:
        return not self.position_diffs and abs(self.cash_diff) < 0.01

    def summary(self) -> dict[str, Any]:
        f = self.fills
        ordered_value = float((f["ordered"] * f["ref_price"]).sum()) if len(f) else 0.0
        filled_value = float(f["filled_value"].sum()) if len(f) else 0.0
        filled = f[f["filled"] > 0] if len(f) else f
        w = filled["filled_value"] if len(filled) else pd.Series(dtype=float)
        w_sum = float(w.sum()) if len(w) else 0.0
        return {
            "total_orders": len(f) + len(self.skipped),
            "sent_orders": len(f),
            "skipped_orders": len(self.skipped),
            "all_filled": int((f["status"] == "全部成交").sum()) if len(f) else 0,
            "part_filled": int(((f["filled"] > 0) & (f["filled"] < f["ordered"])).sum()) if len(f) else 0,
            "rejected": int(f["status"].isin(["拒单", "风控拒绝"]).sum()) if len(f) else 0,
            "fill_rate": filled_value / ordered_value if ordered_value > 0.0 else float("nan"),
            "arrival_bp": float((filled["arrival_bp"] * w).sum() / w_sum) if w_sum > 0.0 else float("nan"),
            "shortfall_bp": float((filled["shortfall_bp"] * w).sum() / w_sum) if w_sum > 0.0 else float("nan"),
            "total_fee": float(f["fee"].sum()) if len(f) else 0.0,
            "reconciled": self.reconciled,
        }


class PaperExecutor:
    """模拟盘执行器（替代 MiniTraderExecutor；支持 CostModel 全费用扣减 K11 与跨日 Kill-Switch K12）。"""

    def __init__(
        self,
        initial_cash: float,
        *,
        cost_model: CostModel | None = None,
        price_buffer: float = 0.003,
        risk_config: RiskConfig | None = None,
        risk_state: RiskState | None = None,
        contracts: ContractRegistry | None = None,
        clock: Clock | None = None,
        use_full_cost_model: bool = True,
    ) -> None:
        self.cost = cost_model or CostModel()
        self.price_buffer = price_buffer
        self.initial_cash = initial_cash
        self.risk_config = risk_config
        self.risk_state = risk_state or RiskState()
        self.contracts = contracts or ContractRegistry()
        self.clock = clock or SystemClock()
        self.use_full_cost_model = use_full_cost_model
        self._current_trade_date: date | None = None

        def _fee_fn(trade: TradeData) -> float:
            notional = trade.price * trade.volume
            return self.cost.total(
                notional,
                is_sell=(trade.direction is Direction.SHORT),
                as_of=self._current_trade_date,
            )

        self.exchange = MockExchange(
            initial_cash=initial_cash,
            commission_rate=self.cost.commission_rate,
            min_commission=self.cost.min_commission if use_full_cost_model else 0.0,
            clock=self.clock.now_utc,
            fee_fn=_fee_fn if use_full_cost_model else None,
            contracts=self.contracts,
        )
        self.day = 0

    def positions(self) -> pd.Series:
        pos = {from_exchange_symbol(p.symbol): int(p.volume) for p in self.exchange.query_positions() if p.volume > 0}
        return pd.Series(pos, dtype="int64")

    def cash(self) -> float:
        return float(self.exchange.query_account().balance)

    def equity(self, prices: pd.Series) -> float:
        pos = self.positions()
        return self.cash() + float((pos * prices.reindex(pos.index)).sum())

    def execute(
        self,
        orders: list[RebalanceOrder],
        market: dict[str, MarketSnapshot],
        *,
        inject_reject: set[str] | None = None,
        extra_requests: list[dict[str, Any]] | None = None,
        trade_date: date | pd.Timestamp | str | None = None,
        pipeline_run_id: str | None = None,
    ) -> ExecutionReport:
        return asyncio.run(
            self._run_day(
                orders,
                market,
                inject_reject or set(),
                extra_requests or [],
                trade_date,
                pipeline_run_id,
            )
        )

    def _risk_config(self, symbols: set[str]) -> RiskConfig:
        if self.risk_config is not None:
            return self.risk_config
        cap = max(self.initial_cash, 1.0)
        return RiskConfig(
            max_order_volume=10_000_000,
            max_order_notional=cap * 0.25,
            max_position=100_000_000,
            max_price_deviation=0.05,
            max_orders_per_window=10_000,
            order_window_sec=1.0,
            max_daily_loss=cap * 0.05,
            max_consecutive_rejects=3,
            symbol_whitelist=frozenset(symbols),
        )

    def _limit_price(self, side: str, snap: MarketSnapshot) -> float:
        if side == "BUY":
            return min(round_price(snap.open * (1.0 + self.price_buffer)), snap.limit_up)
        return max(round_price(snap.open * (1.0 - self.price_buffer)), snap.limit_down)

    def _precheck(self, order: RebalanceOrder, snap: MarketSnapshot | None) -> str:
        if snap is None:
            return "无行情"
        if snap.suspended or not (snap.open > 0.0):
            return "停牌，无法成交"
        if order.side == "BUY" and snap.open >= snap.limit_up - 1e-9:
            return "开盘涨停，买不进（次日重新评估，不追单）"
        if order.side == "SELL" and snap.open <= snap.limit_down + 1e-9:
            return "开盘跌停，卖不出（次日重新评估）"
        return ""

    async def _run_day(  # noqa: PLR0912, PLR0915, PLR0917
        self,
        orders: list[RebalanceOrder],
        market: dict[str, MarketSnapshot],
        inject_reject: set[str],
        extra_requests: list[dict[str, Any]],
        trade_date: date | pd.Timestamp | str | None,
        pipeline_run_id: str | None,
    ) -> ExecutionReport:
        self.day += 1
        td_ts: pd.Timestamp | None = pd.Timestamp(trade_date) if trade_date is not None else None
        self._current_trade_date = td_ts.date() if td_ts is not None else None
        ex = self.exchange
        symbols = {to_exchange_symbol(o.symbol) for o in orders} | {
            to_exchange_symbol(str(r["symbol"])) for r in extra_requests
        }
        system = TradingSystem(
            ex,
            self._risk_config(symbols),
            prefix=f"AP{self.day:02d}",
            timer_interval=None,
            risk_state=self.risk_state,
            contracts=self.contracts,
            clock=self.clock,
        )
        if self._current_trade_date is not None:
            system.risk.start_day(self._current_trade_date)

        await system.start()
        system.oms.positions.load(await system.gateway.query_positions())
        start_balance = ex.account.balance
        for sym in symbols:
            await system.gateway.subscribe(sym)
            snap = market.get(from_exchange_symbol(sym))
            if snap is not None and not snap.suspended and snap.open > 0.0:
                ex.set_market(
                    sym,
                    snap.open,
                    bid_volume=snap.depth,
                    ask_volume=snap.depth,
                    limit_up=snap.limit_up,
                    limit_down=snap.limit_down,
                )
        await system.engine.join()

        sent: list[tuple[RebalanceOrder, Any, Any, MarketSnapshot, str]] = []
        skipped: list[dict[str, Any]] = []
        buy_fee_rate = self.cost.commission_rate + (self.cost.transfer_fee_rate if self.use_full_cost_model else 0.0)
        buy_min_fee = self.cost.min_commission if self.use_full_cost_model else 0.0

        for phase in ("SELL", "BUY"):
            if phase == "BUY":
                await system.engine.join()
                system.account = await system.gateway.query_account()
            for o in [x for x in orders if x.side == phase]:
                snap = market.get(o.symbol)
                why = self._precheck(o, snap)
                if why or snap is None:
                    skipped.append({"symbol": o.symbol, "side": o.side, "volume": o.volume, "reason": why})
                    continue
                price = self._limit_price(o.side, snap)
                vol, note = o.volume, ""
                if o.side == "BUY":
                    avail = (await system.gateway.query_account()).available
                    need = price * vol * (1.0 + buy_fee_rate) + buy_min_fee
                    if need > avail:
                        budget = max(avail - buy_min_fee, 0.0)
                        vol = round_lot_buy(budget / (price * (1.0 + buy_fee_rate)), board_rule(o.symbol))
                        note = f"资金不足，缩量 {o.volume} → {vol}"
                        if vol <= 0:
                            skipped.append(
                                {"symbol": o.symbol, "side": o.side, "volume": o.volume, "reason": "资金不足"}
                            )
                            continue
                sym = to_exchange_symbol(o.symbol)
                if o.symbol in inject_reject:
                    ex.inject("reject")
                direction = Direction.LONG if o.side == "BUY" else Direction.SHORT
                coid = f"{pipeline_run_id}:{o.symbol}:{o.side}" if pipeline_run_id else ""
                req = system.new_request(sym, direction, price, vol, client_order_id=coid)
                res = await system.send_order(req)
                sent.append((o, req, res, snap, note))
            await system.engine.join()

        extra_results: list[dict[str, Any]] = []
        for r in extra_requests:
            sym = to_exchange_symbol(str(r["symbol"]))
            snap = market[str(r["symbol"])]
            direction = Direction.LONG if r["side"] == "BUY" else Direction.SHORT
            req = system.new_request(sym, direction, self._limit_price(str(r["side"]), snap), float(r["volume"]))
            res = await system.send_order(req)
            extra_results.append({**r, "outcome": res.outcome, "detail": res.detail})
        await system.engine.join()

        ex.settle()
        await system.engine.join()

        rows: list[dict[str, Any]] = []
        for o, req, res, snap, note in sent:
            order = system.oms.get_order(req.client_order_id)
            trades = [t for t in system.oms.trades if t.client_order_id == req.client_order_id]
            filled = sum(t.volume for t in trades)
            value = sum(t.volume * t.price for t in trades)
            avg = value / filled if filled else np.nan
            sign = 1.0 if o.side == "BUY" else -1.0
            if res.outcome == "risk_rejected":
                status_str, reason = "风控拒绝", res.detail
            elif order is not None:
                status_str, reason = order.status.value, order.reason or note
            else:
                status_str, reason = res.outcome, res.detail
            fee_total = (
                sum(
                    self.cost.total(
                        t.price * t.volume,
                        is_sell=(t.direction is Direction.SHORT),
                        as_of=self._current_trade_date,
                    )
                    for t in trades
                )
                if filled
                else 0.0
            )
            rows.append(
                {
                    "symbol": o.symbol,
                    "side": o.side,
                    "ordered": o.volume,
                    "sent": req.volume,
                    "limit_price": req.price,
                    "filled": int(filled),
                    "status": status_str,
                    "ref_price": o.ref_price,
                    "arrival": snap.open,
                    "avg_price": avg,
                    "filled_value": value,
                    "arrival_bp": sign * (avg / snap.open - 1.0) * 1e4 if filled else np.nan,
                    "shortfall_bp": sign * (avg / o.ref_price - 1.0) * 1e4 if filled else np.nan,
                    "fee": fee_total,
                    "reason": reason,
                    "coid": req.client_order_id,
                }
            )
        fills = pd.DataFrame(rows)

        remote = positions_to_map(await system.gateway.query_positions())
        diffs = reconcile_positions(system.oms.positions.to_volume_map(), remote)
        expected = start_balance
        for t in system.oms.trades:
            notional = t.price * t.volume
            fee = (
                self.cost.total(notional, is_sell=(t.direction is Direction.SHORT), as_of=self._current_trade_date)
                if self.use_full_cost_model
                else notional * self.cost.commission_rate
            )
            expected += -(notional + fee) if t.direction is Direction.LONG else (notional - fee)

        # K12: 写回跨日持久化的 RiskState
        self.risk_state = system.risk.snapshot_state()

        report = ExecutionReport(
            trade_date=td_ts,
            fills=fills,
            skipped=skipped,
            extra=extra_results,
            position_diffs=diffs,
            cash_expected=expected,
            cash_actual=float((await system.gateway.query_account()).balance),
            risk_events=list(system.risk.events),
            risk_rejects=dict(system.risk.reject_counts),
            anomalies=list(system.oms.anomalies),
        )
        await system.stop()
        return report
