"""风控引擎（迁移自 mini_trader/risk.py，支持跨日 Kill-Switch 状态持久化 T4/T5）。"""

from __future__ import annotations

import time
from collections import Counter, deque
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date

from alphapilot.core.errors import InvalidState
from alphapilot.trading.contracts import ContractRegistry, get_spec, required_funds
from alphapilot.trading.models import AccountData, Market, OrderData, OrderRequest, Status, TickData
from alphapilot.trading.positions import PositionBook, position_side


@dataclass
class RiskConfig:
    max_order_volume: float = 1_000
    max_order_notional: float = 500_000.0
    max_position: float = 5_000
    max_price_deviation: float = 0.05
    max_orders_per_window: int = 5
    order_window_sec: float = 1.0
    max_daily_loss: float = 20_000.0
    max_consecutive_rejects: int = 3
    max_tick_silence_sec: float = 5.0
    symbol_whitelist: frozenset[str] | None = None


@dataclass
class RiskState:
    """跨日持久化的 Kill-Switch 与风控状态（T4）。"""

    halted: bool = False
    halt_reason: str = ""
    halted_symbols: dict[str, str] = field(default_factory=dict)
    consecutive_rejects: int = 0
    daily_pnl: float = 0.0
    trade_date: date | None = None


@dataclass
class RiskResult:
    ok: bool
    rule: str = ""
    reason: str = ""


class RiskEngine:
    """事前 12 条规则 + 事中监控与 Kill Switch。"""

    RULES: tuple[str, ...] = (
        "kill_switch",
        "symbol_halt",
        "whitelist",
        "volume",
        "price_reference",
        "price_limit",
        "price_deviation",
        "notional",
        "position_limit",
        "funds",
        "available_position",
        "order_rate",
    )

    def __init__(
        self,
        config: RiskConfig | None = None,
        clock: Callable[[], float] = time.monotonic,
        *,
        initial_state: RiskState | None = None,
        contracts: ContractRegistry | None = None,
    ) -> None:
        self.cfg = config or RiskConfig()
        self.clock = clock
        self._contracts = contracts
        self.last_tick: dict[str, TickData] = {}
        self.last_tick_time: dict[str, float] = {}
        self.order_times: deque[float] = deque()

        st = initial_state or RiskState()
        self.halted: bool = st.halted
        self.halt_reason: str = st.halt_reason
        self.halted_symbols: dict[str, str] = dict(st.halted_symbols)
        self.consecutive_rejects: int = st.consecutive_rejects
        self.daily_pnl: float = st.daily_pnl
        self.trade_date: date | None = st.trade_date

        self._rejected_orders: set[str] = set()
        self.reject_counts: Counter[str] = Counter()
        self.halt_listeners: list[Callable[[str], None]] = []
        self.events: list[str] = []

    def snapshot_state(self) -> RiskState:
        """导出当前风控状态以供跨日持久化（T4）。"""
        return RiskState(
            halted=self.halted,
            halt_reason=self.halt_reason,
            halted_symbols=dict(self.halted_symbols),
            consecutive_rejects=self.consecutive_rejects,
            daily_pnl=self.daily_pnl,
            trade_date=self.trade_date,
        )

    def start_day(self, trade_date: date) -> None:
        """每日开盘重置日内盈亏计数（不清除跨日 Kill-Switch，T4/T5）。"""
        self.trade_date = trade_date
        self.daily_pnl = 0.0
        self.order_times.clear()

    def update_tick(self, tick: TickData) -> None:
        self.last_tick[tick.symbol] = tick
        self.last_tick_time[tick.symbol] = self.clock()

    def check_order(
        self,
        req: OrderRequest,
        account: AccountData | None = None,
        positions: PositionBook | None = None,
    ) -> RiskResult:
        for rule in self.RULES:
            reason: str = getattr(self, f"_rule_{rule}")(req, account, positions)
            if reason:
                self.reject_counts[rule] += 1
                return RiskResult(False, rule, reason)
        self.order_times.append(self.clock())
        return RiskResult(True)

    def _rule_kill_switch(
        self, _req: OrderRequest, _account: AccountData | None, _positions: PositionBook | None
    ) -> str:
        return f"交易已暂停（Kill Switch）：{self.halt_reason}" if self.halted else ""

    def _rule_symbol_halt(
        self, req: OrderRequest, _account: AccountData | None, _positions: PositionBook | None
    ) -> str:
        reason = self.halted_symbols.get(req.symbol)
        return f"{req.symbol} 已暂停交易：{reason}" if reason else ""

    def _rule_whitelist(self, req: OrderRequest, _account: AccountData | None, _positions: PositionBook | None) -> str:
        wl = self.cfg.symbol_whitelist
        return f"{req.symbol} 不在交易白名单中" if wl is not None and req.symbol not in wl else ""

    def _rule_volume(self, req: OrderRequest, _account: AccountData | None, _positions: PositionBook | None) -> str:
        if req.volume <= 0 or req.volume > self.cfg.max_order_volume:
            return f"数量 {req.volume:g} 超出范围 (0, {self.cfg.max_order_volume:g}]"
        return ""

    def _rule_price_reference(
        self, req: OrderRequest, _account: AccountData | None, _positions: PositionBook | None
    ) -> str:
        return "" if req.symbol in self.last_tick else "无参考价（没有收到行情），拒绝下单"

    def _rule_price_limit(
        self, req: OrderRequest, _account: AccountData | None, _positions: PositionBook | None
    ) -> str:
        tick = self.last_tick[req.symbol]
        if tick.limit_up and req.price > tick.limit_up:
            return f"价格 {req.price} 高于涨停价 {tick.limit_up}"
        if tick.limit_down and req.price < tick.limit_down:
            return f"价格 {req.price} 低于跌停价 {tick.limit_down}"
        return ""

    def _rule_price_deviation(
        self, req: OrderRequest, _account: AccountData | None, _positions: PositionBook | None
    ) -> str:
        ref = self.last_tick[req.symbol].last_price
        dev = req.price / ref - 1.0
        if abs(dev) > self.cfg.max_price_deviation:
            return f"价格偏离最新价 {dev:+.2%}，超过 ±{self.cfg.max_price_deviation:.0%}"
        return ""

    def _rule_notional(self, req: OrderRequest, _account: AccountData | None, _positions: PositionBook | None) -> str:
        notional = req.price * req.volume * get_spec(req.symbol, registry=self._contracts).size
        if notional > self.cfg.max_order_notional:
            return f"单笔金额 {notional:,.0f} 超过上限 {self.cfg.max_order_notional:,.0f}"
        return ""

    def _rule_position_limit(
        self, req: OrderRequest, _account: AccountData | None, positions: PositionBook | None
    ) -> str:
        pos_dir, closing = position_side(req.symbol, req.direction, req.offset, contracts=self._contracts)
        if closing or positions is None:
            return ""
        after = positions.get(req.symbol, pos_dir).volume + req.volume
        if after > self.cfg.max_position:
            return f"下单后持仓 {after:g} 将超过上限 {self.cfg.max_position:g}"
        return ""

    def _rule_funds(self, req: OrderRequest, account: AccountData | None, _positions: PositionBook | None) -> str:
        _, closing = position_side(req.symbol, req.direction, req.offset, contracts=self._contracts)
        if closing or account is None:
            return ""
        need = required_funds(req.symbol, req.price, req.volume, registry=self._contracts)
        if need > account.available:
            return f"资金不足：需要 {need:,.0f}，可用 {account.available:,.0f}"
        return ""

    def _rule_available_position(
        self, req: OrderRequest, _account: AccountData | None, positions: PositionBook | None
    ) -> str:
        pos_dir, closing = position_side(req.symbol, req.direction, req.offset, contracts=self._contracts)
        if not closing or positions is None:
            return ""
        spec = get_spec(req.symbol, registry=self._contracts)
        free = (
            positions.closable(req.symbol, pos_dir, req.offset)
            if spec.market is Market.FUTURES
            else positions.available(req.symbol, pos_dir)
        )
        if free < req.volume:
            note = "（T+1：今日买入部分不可卖）" if spec.t_plus_one else ""
            return f"可用持仓 {free:g} 少于委托量 {req.volume:g}{note}"
        return ""

    def _rule_order_rate(
        self, _req: OrderRequest, _account: AccountData | None, _positions: PositionBook | None
    ) -> str:
        now = self.clock()
        while self.order_times and now - self.order_times[0] > self.cfg.order_window_sec:
            self.order_times.popleft()
        if len(self.order_times) >= self.cfg.max_orders_per_window:
            return f"报单频率超限：{self.cfg.order_window_sec:g} 秒内已报 {len(self.order_times)} 笔"
        return ""

    def on_order_update(self, order: OrderData) -> None:
        if order.status is Status.REJECTED:
            if order.client_order_id in self._rejected_orders:
                return
            self._rejected_orders.add(order.client_order_id)
            self.consecutive_rejects += 1
            if self.consecutive_rejects >= self.cfg.max_consecutive_rejects:
                self.halt(f"连续拒单 {self.consecutive_rejects} 笔（最近原因：{order.reason}）")
        elif order.status in (Status.NOT_TRADED, Status.PART_TRADED, Status.ALL_TRADED):
            self.consecutive_rejects = 0

    def on_pnl(self, daily_pnl: float) -> None:
        self.daily_pnl = daily_pnl
        if daily_pnl <= -self.cfg.max_daily_loss:
            self.halt(f"日内亏损 {daily_pnl:,.0f} 触及上限 -{self.cfg.max_daily_loss:,.0f}")

    def check_market_data(self, symbols: list[str] | None = None, in_session: bool = True) -> list[str]:
        if not in_session:
            return []
        now = self.clock()
        watch = symbols if symbols is not None else list(self.last_tick_time)
        stale = [s for s in watch if now - self.last_tick_time.get(s, float("-inf")) > self.cfg.max_tick_silence_sec]
        for s in stale:
            self.halt_symbol(s, f"行情中断超过 {self.cfg.max_tick_silence_sec:g} 秒")
        if watch and len(stale) == len(watch):
            self.halt("全部标的行情中断，疑似网关断线")
        return stale

    def halt_symbol(self, symbol: str, reason: str) -> None:
        if symbol not in self.halted_symbols:
            self.halted_symbols[symbol] = reason
            self.events.append(f"暂停标的 {symbol}：{reason}")

    def halt(self, reason: str, notify: bool = True) -> None:
        if self.halted:
            return
        self.halted, self.halt_reason = True, reason
        self.events.append(f"KILL SWITCH：{reason}")
        if notify:
            for fn in self.halt_listeners:
                fn(reason)

    def resume(self, confirmed_by: str, reconciled: bool, *, raise_on_reject: bool = False) -> bool:
        """人工恢复：必须有确认人且已完成对账；raise_on_reject=True 时拒绝直接抛 InvalidState。"""
        if not self.halted:
            return True
        if not confirmed_by or not reconciled:
            msg = "恢复被拒绝：需要人工确认且完成对账"
            self.events.append(msg)
            if raise_on_reject:
                raise InvalidState(msg)
            return False
        self.events.append(f"交易已恢复（确认人：{confirmed_by}，原暂停原因：{self.halt_reason}）")
        self.halted, self.halt_reason = False, ""
        self.consecutive_rejects = 0
        self.halted_symbols.clear()
        return True

    def resume_symbol(self, symbol: str, confirmed_by: str) -> None:
        if self.halted_symbols.pop(symbol, None) is not None:
            self.events.append(f"恢复标的 {symbol}（确认人：{confirmed_by}）")
